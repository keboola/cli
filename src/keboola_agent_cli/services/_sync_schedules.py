"""``sync push --activate-schedules``: reconcile the Scheduler service (#1065, W03).

A ``keboola.scheduler`` configuration in Storage does nothing on its own: the
Scheduler service keeps its own mirror of every schedule and refreshes it only
when the configuration is activated (``POST /schedules``). ``sync push``
writes the Storage configuration, so a schedule pushed from git never fires
until someone activates it. With the option, push does that after the writes:

* every ``keboola.scheduler`` configuration **this push created or updated**
  is activated, whatever its ``schedule.state``: the service applies the
  configuration's own state, so a ``disabled`` one stays registered but paused
  -- the platform's (and the UI's) pause, keboola/connection
  ``ScheduleStateApplier``;
* a schedule an earlier push wrote but did not activate (the activation
  failed, or the push was cancelled first) is activated too;
* a scheduler configuration that push deletes (``--force``) is deregistered
  (``DELETE /configurations/{id}``, a 404 = not registered) BEFORE its
  Storage delete, like ``flow schedule-remove``; when that fails the
  configuration is not deleted (an errors[] item), so the next push retries
  instead of leaving a schedule that fires for a deleted config.

A component in the manifest's ``ignoredComponents`` (or always ignored) is out
of scope, as for diff: an ignored ``keboola.scheduler`` is never touched.

A schedule the push did not touch is never registered nor re-applied: a merge
changes production only by what the pull request showed (#1065). What is still
to activate is a mark in the manifest entry (``schedule_activation_pending``):
:meth:`ScheduleSync.begin` sets it before an update is sent,
:meth:`ScheduleSync.mark_written` for everything written, and
:meth:`ScheduleSync.reconcile` clears it after the activation, so a failed
activation or a cancelled run leaves it for the next push. A PR-mode apply
also keeps the ids in its record in Keboola (``schedules_pending``), for the
run whose commit-back never reached git.

The service reads the configuration from Storage at activation time, so the
last write wins, never a stale copy. Push lists the scheduler configurations
once after the writes to skip ids Storage does not have and to report names
and states; a dry run reads the local files instead.

Activating a tracked config that is not registered yet starts it (an enabled
one fires), so every result -- the dry run first of all -- says for each
activation whether it is ``new`` or ``existing``. Push reads ``GET /schedules``
once (the Scheduler service lists what is registered, by ``configurationId``;
it has no paging and returns at most 1,000 items, so a full page or a failed
read makes the answer ``unknown`` with a ``warnings[]`` entry
``SCHEDULE_LIST_UNAVAILABLE``). ``schedules_summary`` counts ``new``,
``already_registered`` (updated), ``unknown`` and
``deregistered``.

A schedule whose target is a configuration created in the same push gets the
new id written by the run-target backfill (Phase D) before this runs. When that
backfill failed (``schedule_target_link`` error) or is still pending from an
earlier push (manifest ``link_pending``), the schedule is NOT activated -- it
would run a configuration id that does not exist -- and gets an errors[] item;
the next push sets the link and activates it.

Production only: the Scheduler service is branch-unaware (it reads the
default branch), so ``--activate-schedules`` on a dev branch (by the API's
``isDefault``, not the manifest) is refused with ``INVALID_ARGUMENT`` before
anything is written. The option is always explicit: the manifest's ``pr_mode``
flag does not turn it on (spec S8). Every failure is an ``errors[]`` item
(exit 1), never a warning.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import ErrorCode, KeboolaApiError
from ..scheduler_client import SchedulerClient
from ..sync.branch_scope import same_branch
from ..sync.ci_token_rights import SCHEDULE_RIGHTS
from ..sync.config_format import local_config_to_api
from ..sync.manifest import Manifest, ManifestConfiguration, load_manifest, save_manifest
from ._sync_apply_record import UNKNOWN_OUTCOME_CODES
from ._sync_models import LINK_PENDING_KEY, SCHEDULE_PENDING_KEY, SCHEDULER_COMPONENT_ID
from ._sync_moves import relocate
from ._sync_workspace import effective_ignored_components
from .base import find_default_branch_id, make_session_aware_client_factory

if TYPE_CHECKING:
    from .sync_service import SyncService

logger = logging.getLogger(__name__)

# Builds the Scheduler service client of a project (stack URL, token).
SchedulerClientFactory = Callable[[str, str], SchedulerClient]


def scheduler_factory(config_store: Any) -> SchedulerClientFactory:
    """The default Scheduler client factory of ``SyncService`` (session-aware)."""
    return make_session_aware_client_factory(config_store, SchedulerClient)


ACTIVATION_CHANGE = "schedule_activation"
TARGET_LINK_CHANGE = "schedule_target_link"
LIST_UNAVAILABLE = "SCHEDULE_LIST_UNAVAILABLE"
# GET /schedules has no paging; a page this long may be cut (keboola/connection
# SchedulerApiConfig::LIST_PAGE_LIMIT), so the registrations are then unknown.
SCHEDULE_LIST_PAGE_LIMIT = 1000


def schedule_state(configuration: Any) -> str:
    """``schedule.state`` of a scheduler configuration body, ``""`` when absent."""
    if not isinstance(configuration, dict):
        return ""
    schedule = configuration.get("schedule")
    if not isinstance(schedule, dict):
        return ""
    return str(schedule.get("state") or "")


def _is_scheduler_config(change: dict[str, Any]) -> bool:
    return change.get("component_id") == SCHEDULER_COMPONENT_ID and not change.get("is_row")


def _deleted_entry(change: dict[str, Any]) -> dict[str, str]:
    """A ``schedules_deregistered`` entry for a scheduler config push deletes."""
    return {
        "config_id": str(change.get("config_id", "")),
        "name": str(change.get("config_name") or ""),
        "reason": "deleted",
    }


def _updated_schedules(changes: list[dict[str, Any]]) -> set[str]:
    """The ids of the scheduler configs *changes* updates."""
    return {
        str(c.get("config_id", ""))
        for c in changes
        if c.get("change_type") == "modified" and _is_scheduler_config(c)
    }


def _set_pending(entry: ManifestConfiguration, pending: bool) -> bool:
    """Set or clear the activation mark of *entry*; True when that changed it."""
    if bool(entry.metadata.get(SCHEDULE_PENDING_KEY)) == pending:
        return False
    if pending:
        entry.metadata[SCHEDULE_PENDING_KEY] = True
    else:
        entry.metadata.pop(SCHEDULE_PENDING_KEY, None)
    return True


def pending_activations(manifest: Manifest, branch_id: int | None) -> list[str]:
    """The schedules of *branch_id* that wait for their activation (for the apply record)."""
    return sorted(
        entry.id
        for entry in manifest.configurations
        if entry.component_id == SCHEDULER_COMPONENT_ID
        and entry.metadata.get(SCHEDULE_PENDING_KEY)
        and same_branch(manifest, entry.branch_id, branch_id)
    )


def restore_pending_activations(project_root: Path, branch_id: int | None, ids: Any) -> None:
    """Mark the schedules an apply record says were never activated.

    The tree normally holds the marks itself; they are missing when the
    commit-back of that apply never reached git. An id the tree does not track
    is ignored (*ids* comes from the record: anything else than a list is none).
    """
    wanted = {str(i) for i in ids} if isinstance(ids, list) else set()
    if not wanted:
        return
    manifest = load_manifest(project_root)
    changed = False
    for entry in manifest.configurations:
        if (
            entry.component_id == SCHEDULER_COMPONENT_ID
            and entry.id in wanted
            and same_branch(manifest, entry.branch_id, branch_id)
        ):
            changed |= _set_pending(entry, True)
    if changed:
        save_manifest(project_root, manifest)


def explain_denied(exc: Exception) -> Exception:
    """*exc*, with what the Scheduler service wants when it refused the token.

    The service checks the token's project ROLE (keboola/platform-libraries
    ``CanModifySchedules``), so no permission of a limited token helps.
    """
    if not isinstance(exc, KeboolaApiError) or exc.error_code != ErrorCode.ACCESS_DENIED:
        return exc
    return KeboolaApiError(
        message=f"{exc.message.rstrip('. ')}. {SCHEDULE_RIGHTS}",
        status_code=exc.status_code,
        error_code=exc.error_code,
        retryable=exc.retryable,
    )


@dataclass
class ScheduleSync:
    """One push's schedule reconciliation; built only when it is switched on."""

    service: SyncService
    alias: str
    branch_id: int | None
    activated: list[dict[str, str]] = field(default_factory=list)
    deregistered: list[dict[str, str]] = field(default_factory=list)
    ignored: frozenset[str] = frozenset()
    # Config ids registered with the Scheduler service before this push;
    # ``None`` = could not be read (every activation is then ``unknown``).
    registered: set[str] | None = None
    # Set by ``begin``: entries whose target link an earlier push left pending,
    # and entries ``begin`` itself marked (not pending before this push).
    unlinked: set[str] = field(default_factory=set)
    premarked: set[str] = field(default_factory=set)

    # ---- what is to be activated ---------------------------------------

    def begin(self, manifest: Manifest, changes: list[dict[str, Any]]) -> bool:
        """Before the first write: mark the schedules *changes* updates; True = save it.

        Saved before the write, the mark survives a run that is killed between
        the update and its activation (a later diff finds nothing to push). A
        created schedule needs none: its create checkpoint records
        ``link_pending``, or the next push adopts it as new.
        """
        updated = _updated_schedules(changes)
        for entry in self._tracked(manifest):
            if entry.metadata.get(LINK_PENDING_KEY):
                self.unlinked.add(entry.id)
            if entry.id in updated and _set_pending(entry, True):
                self.premarked.add(entry.id)
        return bool(self.premarked)

    def mark_written(
        self,
        manifest: Manifest,
        pushed: list[dict[str, Any]],
        errors: list[dict[str, Any]],
    ) -> bool:
        """After the writes: mark what this push wrote; True when the manifest changed.

        *pushed* is the push's ``pushed_details``. A created schedule is found by
        its folder (its change carries no id). An update that failed loses the
        mark :meth:`begin` set, and the next push sends it -- unless its PUT may
        have landed (*errors*: a timeout, a 5xx): then no later diff shows it.
        """
        updated = _updated_schedules(pushed)
        paths = {
            str(c.get("path", ""))
            for c in pushed
            if c.get("change_type") == "added" and _is_scheduler_config(c)
        }
        unsure = _updated_schedules(
            [e for e in errors if str(e.get("error_code") or "") in UNKNOWN_OUTCOME_CODES]
        )
        changed = False
        for entry in self._tracked(manifest):
            if entry.id in updated or entry.path in paths or entry.id in self.unlinked:
                changed |= _set_pending(entry, True)
            elif entry.id in self.premarked - unsure:
                changed |= _set_pending(entry, False)
        return changed

    # ---- before a Phase A delete -------------------------------------

    def deregister_before_delete(self, change: dict[str, Any]) -> None:
        """Deregister a scheduler config push is about to delete.

        Raises when the Scheduler service refuses: the caller records the
        change as failed and does not delete the Storage configuration.
        """
        if not _is_scheduler_config(change):
            return
        config_id = str(change.get("config_id", ""))
        # Diff never plans a delete for an ignored component; kept as a guard.
        if SCHEDULER_COMPONENT_ID in self.ignored:
            return
        try:
            with self._scheduler_client() as scheduler:
                self._remove(scheduler, config_id)
        except KeboolaApiError as exc:
            raise KeboolaApiError(
                message=(
                    f"Schedule {config_id} could not be deregistered from the Scheduler "
                    f"service, so its configuration was not deleted: {explain_denied(exc)}"
                ),
                status_code=exc.status_code,
                error_code=exc.error_code,
                retryable=exc.retryable,
            ) from exc
        self.deregistered.append(_deleted_entry(change))

    # ---- dry run -------------------------------------------------------

    def preview(
        self,
        result: dict[str, Any],
        changes: list[dict[str, Any]],
        manifest: Manifest,
        tree_dir: Path,
    ) -> None:
        """Fill *result* with what the real push would activate / deregister.

        Reads the local files of the pushed tree (*tree_dir*): the state push
        would write. A tracked config whose file is gone is left out.
        """
        ignored = SCHEDULER_COMPONENT_ID in effective_ignored_components(manifest)
        deletes = {
            str(c.get("config_id", "")): c
            for c in changes
            if c.get("change_type") == "deleted" and _is_scheduler_config(c) and not ignored
        }
        deleted = set(deletes)
        updated = _updated_schedules(changes)
        local: list[tuple[str, str]] = [
            (entry.id, entry.path)
            for entry in self._tracked(manifest)
            if entry.id not in deleted
            and (
                entry.id in updated
                or entry.metadata.get(SCHEDULE_PENDING_KEY)
                or entry.metadata.get(LINK_PENDING_KEY)
            )
        ]
        local += [
            (str(c.get("config_id", "")), str(c.get("path", "")))
            for c in changes
            if c.get("change_type") == "added" and _is_scheduler_config(c) and not ignored
        ]
        planned: list[tuple[str, str, str]] = []
        for config_id, rel_path in sorted(local):
            data = self.service._read_config_file(tree_dir / rel_path) if rel_path else None
            if data is None:
                continue
            name, _description, configuration = local_config_to_api(data)
            planned.append((config_id, name, schedule_state(configuration)))
        if planned:
            with self._scheduler_client() as scheduler:
                self._read_registered(scheduler, result)
        for config_id, name, state in planned:
            self._note(config_id, name, state)
        for config_id in sorted(deleted):
            self.deregistered.append(_deleted_entry(deletes[config_id]))
        self.report(result)

    # ---- after the writes ----------------------------------------------

    def reconcile(self, result: dict[str, Any], manifest: Manifest) -> bool:
        """Activate the marked schedules whose target link is set; True = save the manifest."""
        errors: list[dict[str, str]] = result.setdefault("errors", [])
        marked = [e for e in self._tracked(manifest) if e.metadata.get(SCHEDULE_PENDING_KEY)]
        broken = {
            str(e.get("config_id", ""))
            for e in errors
            if e.get("change_type") == TARGET_LINK_CHANGE
            and e.get("component_id") == SCHEDULER_COMPONENT_ID
        }
        held = {e.id for e in marked if e.metadata.get(LINK_PENDING_KEY) or e.id in broken}
        changed = False
        if marked:
            remote = self._list_remote(errors)
            if remote is not None:
                self._apply(remote, {e.id for e in marked}, held, result)
                done = {entry["config_id"] for entry in self.activated}
                for entry in marked:
                    if entry.id in done:
                        changed |= _set_pending(entry, False)
        self.report(result)
        return changed

    def report(self, result: dict[str, Any]) -> None:
        result["schedules_activated"] = list(self.activated)
        result["schedules_deregistered"] = list(self.deregistered)
        # Only ``new`` ones start something that did not run before;
        # ``already_registered`` ones were registered before and are updated.
        counts = {"existing": 0, "new": 0, "unknown": 0}
        for entry in self.activated:
            counts[entry["registration"]] += 1
        result["schedules_summary"] = {
            "new": counts["new"],
            "already_registered": counts["existing"],
            "unknown": counts["unknown"],
            "deregistered": len(self.deregistered),
        }

    # ---- helpers ---------------------------------------------------------

    def _tracked(self, manifest: Manifest) -> list[ManifestConfiguration]:
        # The same scope as diff: an ignored scheduler component is not synced,
        # so its schedules are left as they are (no activation, no deregistration).
        if SCHEDULER_COMPONENT_ID in effective_ignored_components(manifest):
            return []
        return [
            entry
            for entry in manifest.configurations
            if entry.component_id == SCHEDULER_COMPONENT_ID
            and same_branch(manifest, entry.branch_id, self.branch_id)
        ]

    def _project(self) -> Any:
        return self.service.resolve_projects([self.alias])[self.alias]

    def _scheduler_client(self) -> Any:
        project = self._project()
        return self.service._scheduler_client_factory(project.stack_url, project.token)

    def _list_remote(self, errors: list[dict[str, str]]) -> dict[str, dict[str, Any]] | None:
        project = self._project()
        try:
            with self.service._client_factory(project.stack_url, project.token) as client:
                listing = client.list_component_configs(
                    SCHEDULER_COMPONENT_ID, branch_id=self.branch_id
                )
        except KeboolaApiError as exc:
            if exc.error_code == ErrorCode.NOT_FOUND:
                return {}
            self.service._record_push_error(
                errors, ACTIVATION_CHANGE, SCHEDULER_COMPONENT_ID, "*", exc
            )
            return None
        return {str(cfg.get("id", "")): cfg for cfg in listing if isinstance(cfg, dict)}

    def _apply(
        self,
        remote: dict[str, dict[str, Any]],
        tracked: set[str],
        held: set[str],
        result: dict[str, Any],
    ) -> None:
        errors: list[dict[str, str]] = result["errors"]
        # A tracked id missing from Storage is a create that failed (already an
        # errors[] item) or a config deleted since: nothing to activate.
        present = [config_id for config_id in sorted(tracked) if config_id in remote]
        for config_id in present:
            if config_id in held:
                self.service._record_push_error(
                    errors,
                    ACTIVATION_CHANGE,
                    SCHEDULER_COMPONENT_ID,
                    config_id,
                    KeboolaApiError(
                        f"Schedule {config_id} was not activated: its target is a "
                        "configuration whose new id is not written into the schedule yet. "
                        "Run `kbagent sync push` again; it sets the link and activates it.",
                        error_code=ErrorCode.LINK_UNRESOLVED,
                    ),
                )
        targets = [remote[config_id] for config_id in present if config_id not in held]
        if not targets:
            return
        with self._scheduler_client() as scheduler:
            # Before activating: which of them are already registered.
            self._read_registered(scheduler, result)
            for cfg in targets:
                config_id = str(cfg.get("id", ""))
                try:
                    scheduler.activate_schedule(config_id)
                except Exception as exc:
                    # Broad on purpose: a malformed 2xx answer (JSON decode
                    # error) must be an errors[] item too, never a crash after
                    # the Storage writes already happened.
                    self.service._record_push_error(
                        errors,
                        ACTIVATION_CHANGE,
                        SCHEDULER_COMPONENT_ID,
                        config_id,
                        explain_denied(exc),
                    )
                    continue
                state = schedule_state(cfg.get("configuration"))
                self._note(config_id, str(cfg.get("name", "")), state)

    def _note(self, config_id: str, name: str, state: str) -> None:
        """An activated schedule.

        ``state`` says whether it fires or is paused; ``registration`` whether it
        was registered before this push (``existing``), is registered by it
        (``new``: an enabled one starts to run), or could not be told (``unknown``).
        """
        if self.registered is None:
            registration = "unknown"
        else:
            registration = "existing" if config_id in self.registered else "new"
        self.activated.append(
            {"config_id": config_id, "name": name, "state": state, "registration": registration}
        )

    def _read_registered(self, scheduler: Any, result: dict[str, Any]) -> None:
        """Read ``GET /schedules`` once; on failure leave ``registered`` unknown."""
        try:
            listing = scheduler.list_schedules()
        except Exception as exc:
            self._unknown(result, f"the Scheduler service could not be read: {exc}")
            return
        if not isinstance(listing, list):
            self._unknown(result, "the Scheduler service answered with no list")
            return
        if len(listing) >= SCHEDULE_LIST_PAGE_LIMIT:
            self._unknown(
                result,
                f"the Scheduler service returned {len(listing)} schedules, its page limit, "
                "so the list may be cut",
            )
            return
        self.registered = {
            str(item.get("configurationId", "")) for item in listing if isinstance(item, dict)
        }

    def _unknown(self, result: dict[str, Any], reason: str) -> None:
        result.setdefault("warnings", []).append(
            {
                "code": LIST_UNAVAILABLE,
                "change_type": "schedule_registration_unknown",
                "component_id": SCHEDULER_COMPONENT_ID,
                "message": (
                    f"Cannot tell which schedules are already registered: {reason}. "
                    "Every activation is listed with registration 'unknown'; an enabled "
                    "schedule that was not registered starts to run when it is activated."
                ),
            }
        )

    @staticmethod
    def _remove(scheduler: Any, config_id: str) -> None:
        try:
            scheduler.remove_schedule(config_id)
        except KeboolaApiError as exc:
            if exc.error_code != ErrorCode.NOT_FOUND:
                raise
            logger.debug("Schedule %s was not registered with the Scheduler service", config_id)


def finish_schedules(
    schedules: ScheduleSync | None,
    result: dict[str, Any],
    changes: list[dict[str, Any]],
    manifest: Manifest,
    project_root: Path,
    *,
    diff_result: dict[str, Any],
    dry_run: bool,
) -> None:
    """The reconciliation of a push that returns before its writes.

    A dry run lists what the real run would do; a push with nothing to write
    still activates what an earlier push left to activate. The
    dry run reads each file at the path the diff found (a moved folder is read
    at its new place, as the real push does); the moves are applied to a copy,
    never saved.
    """
    if schedules is None:
        return
    if not dry_run:
        # Read again: the push may have saved moved folders since *manifest* was read.
        manifest = load_manifest(project_root)
        if schedules.reconcile(result, manifest):
            save_manifest(project_root, manifest)
        return
    manifest = manifest.model_copy(deep=True)
    relocate(manifest, diff_result)
    service = schedules.service
    branch_path = service._resolve_source_branch_path(manifest, project_root, schedules.branch_id)
    schedules.preview(result, changes, manifest, project_root / branch_path)


def prepare_schedule_sync(
    service: SyncService,
    alias: str,
    manifest: Manifest,
    branch_id: int | None,
    requested: bool,
) -> ScheduleSync | None:
    """The reconciliation of one push, or ``None`` when it is off.

    *requested* is ``--activate-schedules``. It is the only switch: the
    manifest's ``pr_mode`` flag does not turn it on (spec S8, owner decision).

    Raises:
        KeboolaApiError: ``INVALID_ARGUMENT`` when ``--activate-schedules``
            was given for a dev branch, before anything is written.
    """
    if not requested:
        return None
    if not is_default_branch(service, alias, branch_id):
        raise KeboolaApiError(
            message=(
                f"--activate-schedules works only for a push to the production branch; "
                f"this push targets dev branch {branch_id}. The Scheduler service "
                "reads only the default branch, so a dev-branch schedule cannot be "
                "activated. Push without --activate-schedules, or push to production."
            ),
            status_code=400,
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
        )
    return ScheduleSync(
        service=service,
        alias=alias,
        branch_id=branch_id,
        ignored=effective_ignored_components(manifest),
    )


def is_default_branch(service: SyncService, alias: str, branch_id: int | None) -> bool:
    """True when *branch_id* is the project's default branch, by the API.

    ``None`` / ``0`` spell production. A numeric id is compared with the
    ``isDefault`` branch Storage reports -- never with the manifest's first
    branch, which ``sync clone --branch`` sets to a dev branch to keep the
    copied files in place. One ``list_dev_branches`` call, made only when the
    reconciliation is on and before any write.
    """
    if not branch_id:
        return True
    project = service.resolve_projects([alias])[alias]
    with service._client_factory(project.stack_url, project.token) as client:
        default_id = find_default_branch_id(client.list_dev_branches())
    return default_id is not None and branch_id == default_id


# --- A second schedule for an already scheduled flow (sync validate / plan) ---
#
# A PR-mode PR can add a ``keboola.scheduler`` config for a flow whose
# existing schedule the tree does not track (its Drift PR was not merged yet).
# Push then creates a second schedule and the flow runs twice. ``sync plan``
# and ``sync validate`` read the project's scheduler configs once and name the
# existing schedule.

DUPLICATE_SCHEDULE_CODE = ErrorCode.DUPLICATE_SCHEDULE.value


@dataclass(frozen=True)
class NewSchedule:
    """A schedule the tree would create.

    Attributes:
        config_id: Its placeholder id, if the file records one (else empty).
        path: Its config dir, relative to the branch dir.
        name: Its name.
        target: ``(componentId, configurationId)`` it starts.
    """

    config_id: str
    path: str
    name: str
    target: tuple[str, str]


def _body(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def schedules_by_target(
    client: Any, branch_id: int | None
) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The project's schedules (one listing), keyed by the config each one starts.

    Raises:
        KeboolaApiError: the listing failed (the caller reports it, not a crash).
    """
    try:
        listed = client.list_component_configs(SCHEDULER_COMPONENT_ID, branch_id=branch_id)
    except KeboolaApiError as exc:
        if exc.status_code == 404:  # no scheduler config in the project at all
            return {}
        raise
    found: dict[tuple[str, str], list[dict[str, str]]] = {}
    for cfg in listed:
        target = _body(cfg.get("configuration")).get("target")
        if not isinstance(target, dict):
            continue
        key = (str(target.get("componentId") or ""), str(target.get("configurationId") or ""))
        if all(key):
            found.setdefault(key, []).append(
                {"id": str(cfg.get("id", "")), "name": str(cfg.get("name", ""))}
            )
    return found


def second_schedules(
    new: list[NewSchedule], existing: dict[tuple[str, str], list[dict[str, str]]]
) -> list[dict[str, Any]]:
    """One finding per new schedule whose target already has a schedule in the project."""
    findings: list[dict[str, Any]] = []
    for schedule in new:
        others = [s for s in existing.get(schedule.target, []) if s["id"] != schedule.config_id]
        if not others:
            continue
        target = f"{schedule.target[0]}/{schedule.target[1]}"
        names = ", ".join(f"{s['name'] or s['id']} ({s['id']})" for s in others)
        findings.append(
            {
                "code": DUPLICATE_SCHEDULE_CODE,
                "component_id": SCHEDULER_COMPONENT_ID,
                "config_id": schedule.config_id,
                "path": schedule.path,
                "target": target,
                "existing_schedule_ids": [s["id"] for s in others],
                "message": (
                    f"{schedule.path} creates a second schedule for {target} "
                    f"(existing: {names}); the flow would be started by both. Pull the "
                    "existing schedule into the tree and edit it instead, or delete it."
                ),
            }
        )
    return findings
