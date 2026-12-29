"""Apply receipts and the recovery guard of a PR-mode ``sync push`` (#1065, W14).

The apply workflow pushes the base branch to production, then commits back
what the push rewrote (new IDs, ciphertext, manifest). When that commit-back
does not reach git -- branch protection, a conflicting commit, a cancelled
run -- the IDs of the configs the push created are lost, and the next apply
would create them a second time. Two records prevent that:

- the **receipt** file in the tree (:mod:`..sync.apply_receipt`), committed
  back with the state and uploaded as an artifact, and
- the **record** Keboola keeps of the last apply: branch metadata
  ``KBC.kbagent.applyReceipt`` on the default branch. It survives a lost
  commit-back, which is the whole point: the next run reads it.

Before its first write, every production push in a PR-mode tree (not a
``--dry-run``) reads the record. When the last apply did not finish (status
``started``: killed or crashed) or created configs or rows the tree does not
track (by id, or by a ``pending_creates`` record that ``sync recover`` wrote),
the push refuses with ``APPLY_RECOVERY_REQUIRED`` and names ``sync recover``.
It never creates anything twice.

A push with ``--change-description`` (the apply workflows) also writes a new
receipt and a new record: ``started`` before the first write, the outcome
after it (also when the push raises or is interrupted).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import APPLY_DESCRIPTION_MAX_CHARS
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync.branch_scope import find_branch_entry, is_production
from ..sync.manifest import Manifest, load_manifest
from . import _sync_apply_record as record_ops
from . import _sync_credentials as credentials
from ._change_actor import apply_attribution
from ._drift_github import GitHub
from ._sync_change_note import collect_link_writes
from ._sync_project_guard import load_project_manifest
from ._sync_push_update import RESOLVE_STEPS
from ._sync_schedules import ActivationLog, pending_activations, restore_pending_activations
from ._sync_unapplied import CONFLICT_HINT, HELD_TYPES, conflict_hint, owner_ids

if TYPE_CHECKING:
    from .sync_service import SyncService

logger = logging.getLogger(__name__)

RECOVER_COMMAND = record_ops.RECOVER_COMMAND
# Re-exported for callers of this module (the record lives in ._sync_apply_record).
RECORD_KEY = record_ops.RECORD_KEY
TreeIds = record_ops.TreeIds
RecoveryNeed = record_ops.RecoveryNeed
created_objects = record_ops.created_objects
compact_record = record_ops.compact_record
read_record = record_ops.read_record
write_record = record_ops.write_record
recovery_need = record_ops.recovery_need
recovery_error = record_ops.recovery_error


# --------------------------------------------------------------------------- #
# The push
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ReceiptRequest:
    """What the caller asked of one push (CLI options)."""

    alias: str
    project_root: Path
    branch_override: int | None
    change_description: str | None
    included_prs: Sequence[int] = ()
    # False for `sync reconcile`: it pushes a scratch copy of the base branch,
    # creates nothing and must run while an apply waits for recovery.
    guard: bool = True
    # Where the push reports the schedules it is about to update.
    activation_log: ActivationLog | None = None
    deletion_branch: str | None = None


def checked_push(
    service: SyncService,
    run: Callable[[], dict[str, Any]],
    request: ReceiptRequest,
    *,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    """Check local inputs before the first write, including the apply receipt."""
    root = request.project_root
    manifest = load_manifest(root)
    target = service._resolve_branch_id(request.alias, manifest, root, request.branch_override)
    branch = service._resolve_source_branch_path(manifest, root, target)
    if (
        force
        and not dry_run
        and request.guard
        and manifest.pr_mode
        and is_production(manifest, target)
        and credentials.deletion_dispatch()
    ):
        # Dispatch has no push event base. Use the same Storage checkpoint
        # as the recovery guard, before recording this attempt.
        return push_with_receipt(service, run, replace(request, deletion_branch=branch))
    verify = (
        partial(service.pull, request.alias, branch_override=target)
        if manifest.pr_mode and is_production(manifest, target)
        else None
    )
    with credentials.guard_push(root, branch, manifest, verify=verify) as warnings:
        result = run() if dry_run else push_with_receipt(service, run, request)
        if warnings:
            result.setdefault("warnings", []).extend(warnings)
        return result


def push_with_receipt(
    service: SyncService, run: Callable[[], dict[str, Any]], request: ReceiptRequest
) -> dict[str, Any]:
    """Run *run* (the real push) behind the recovery guard, recording a receipt.

    Outside a PR-mode tree, for a dev-branch target, or with ``guard`` off,
    *run* runs as before.
    """
    root = request.project_root
    manifest = load_manifest(root)
    if request.deletion_branch is not None and (not manifest.pr_mode or not request.guard):
        raise ConfigError("The PR-mode target changed. Recheck the deletion plan.")
    if not manifest.pr_mode or not request.guard:
        return run()
    branch_id = service._resolve_branch_id(
        request.alias, manifest, root, branch_override=request.branch_override
    )
    if not is_production(manifest, branch_id):
        if request.deletion_branch is not None:
            raise ConfigError("The deletion target changed. Recheck the plan.")
        return run()
    project = service.resolve_projects([request.alias])[request.alias]
    # A tree of another project is refused before any record is read or
    # written: it must never overwrite that project's record.
    manifest = load_project_manifest(service, request.alias, project, root)
    directory = record_ops.sync_directory(root)
    warnings: list[dict[str, Any]] = []
    with service._client_factory(project.stack_url, project.token) as client, ExitStack() as stack:
        # Only this sync directory's record (NB-8): another directory of the
        # same project keeps its own.
        record = read_record(client, directory, manifest.project.id)
        checkpoint = (
            (record or {}).get("source_sha") if (record or {}).get("status") == "ok" else None
        )
        if request.deletion_branch is not None:
            warnings = stack.enter_context(
                credentials.guard_push(
                    root,
                    request.deletion_branch,
                    manifest,
                    checkpoint=checkpoint,
                    verify=partial(service.pull, request.alias, branch_override=branch_id),
                )
            )
        need = recovery_need(record, manifest, branch_id)
        if need is not None and not need.by_name:
            # A created object that is gone from Keboola (deleted since, e.g.
            # by an accepted Drift PR) needs no recovery.
            need = record_ops.drop_absent(client, branch_id, need)
        if need is not None and record is not None:
            raise recovery_error(record, need)
        waiting = (record or {}).get("schedules_pending")
        restore_pending_activations(root, branch_id, waiting)
        if request.change_description is None:
            result = run()
        else:
            result = _run_recorded(
                client,
                run,
                request,
                manifest,
                branch_id,
                directory,
                waiting,
                checkpoint=checkpoint,
            )
    if warnings:
        result.setdefault("warnings", []).extend(warnings)
    _annotate_conflicts(result)
    return result


def _run_recorded(
    client: Any,
    run: Callable[[], dict[str, Any]],
    request: ReceiptRequest,
    before: Manifest,
    branch_id: int | None,
    directory: str,
    schedules_pending: Any = None,
    checkpoint: str | None = None,
) -> dict[str, Any]:
    root = request.project_root
    started = receipts.utc_now()
    sha = head_sha(root)
    last = receipts.last_successful(root) or {}
    receipt: dict[str, Any] = {
        "version": receipts.RECEIPT_FORMAT_VERSION,
        "receipt": receipts.receipt_name(started, sha),
        "project_id": before.project.id,
        "directory": directory,
        "source_sha": sha,
        "previous_source_sha": checkpoint or last.get("source_sha"),
        "actor": apply_attribution(request.change_description or ""),
        "included_prs": sorted(set(request.included_prs)),
        "change_description": (request.change_description or "")[:APPLY_DESCRIPTION_MAX_CHARS],
        "started_at": started.isoformat(),
        "finished_at": None,
        "status": receipts.STATUS_STARTED,
        "state_persisted": False,
        "configs": [],
        "created": [],
        "errors": [],
    }
    if request.deletion_branch is not None:
        login = os.environ.get("GITHUB_ACTOR", "")
        if re.fullmatch(r"[a-zA-Z0-9-]{1,39}(?:\[bot\])?", login):
            receipt["workflow_actor"] = login
    if schedules_pending:  # until this run has tried them itself (a killed one has not)
        receipt["schedules_pending"] = schedules_pending
    try:
        receipts.write_receipt(root, receipt)
    except ValueError as exc:  # a symbolic link in .keboola/receipts: nothing pushed
        raise ConfigError(f"The apply receipt cannot be written: {exc}.") from None
    # Before the first config write: a run killed from here on leaves `started`.
    write_record(client, compact_record(receipt))
    if request.activation_log is not None:
        # The schedules this push updates join the record before their update: a run
        # killed in between leaves them for the next apply.
        request.activation_log.record = partial(_record_schedules, client, receipt)
    # Listings are observations only. A later write may belong to another actor.
    before_versions = _versions(client, branch_id, receipt)
    try:
        with collect_link_writes() as links:
            result = run()
    except BaseException as exc:  # also KeyboardInterrupt: a cancelled CI run
        receipt["status"] = receipts.STATUS_FAILED
        receipt["errors"] = [_exception_item(exc)]
        # A push that raised part-way may have created something it never
        # recorded: recover by name, like a killed run (NB-1).
        receipt["unknown_outcome"] = (
            receipt["errors"][0]["error_code"] not in record_ops.NOTHING_WRITTEN_CODES
        )
        _close(client, receipt, root, before, branch_id)
        raise
    errors = list(result.get("errors") or [])
    # Each thing to apply that was not applied is an error: a failed write, an
    # unusable file, a conflict with Keboola. Then the next apply names the PR again.
    # What was never this apply's (another branch's files, `orphaned`) is none.
    receipt["status"] = receipts.STATUS_PARTIAL if errors else receipts.STATUS_OK
    receipt["errors"] = errors
    after_versions = _versions(client, branch_id, receipt)
    receipt["skipped_deletions"] = len(result.get("skipped_deletions") or [])
    # A push with nothing to apply leaves no receipt file (#1065 E2E O1): the
    # file is what the apply workflow commits back, and a no-op apply must
    # not add a state commit. The record in Keboola is still closed as `ok`.
    noop = result.get("status") == "no_changes" and not errors
    if noop:  # the record (not a file) is the start of the next apply's PR range (NB-4)
        receipt["no_op"] = True
    path = _close(
        client,
        receipt,
        root,
        before,
        branch_id,
        result,
        (before_versions, after_versions),
        keep_file=not noop,
        links=links,
    )
    result["receipt"] = {
        "path": str(path.relative_to(root).as_posix()) if path else None,
        "file_written": path is not None,
        "status": receipt["status"],
        "source_sha": sha,
        "included_prs": receipt["included_prs"],
        "created": len(receipt["created"]),
    }
    return result


def _record_schedules(client: Any, receipt: dict[str, Any], ids: list[str]) -> None:
    """Add *ids* to the ``schedules_pending`` of the ``started`` record."""
    earlier = receipt.get("schedules_pending")
    known = [str(i) for i in earlier] if isinstance(earlier, list) else []
    receipt["schedules_pending"] = sorted({*known, *ids})
    write_record(client, compact_record(receipt))


def _close(
    client: Any,
    receipt: dict[str, Any],
    root: Path,
    before: Manifest,
    branch_id: int | None,
    result: dict[str, Any] | None = None,
    versions: tuple[dict[str, int], dict[str, int]] | None = None,
    keep_file: bool = True,
    links: dict[str, list[int]] | None = None,
) -> Path | None:
    """Record the outcome in the file and in Keboola; a failure here never hides the push's.

    With *keep_file* false (a no-op apply) the ``started`` file is removed
    instead, unless the push created something after all.
    """
    receipt["finished_at"] = receipts.utc_now().isoformat()
    try:
        after = load_manifest(root)
    except Exception:  # an unreadable manifest: the record keeps `started` semantics
        logger.warning("The manifest could not be read after the push; creates not listed.")
        receipt["status"] = receipts.STATUS_STARTED
        after = None
    if after is not None:
        receipt["created"] = created_objects(before, after, branch_id)
        receipt["schedules_pending"] = pending_activations(after, branch_id)
    if result is not None and versions is not None:
        receipt["configs"] = config_items(result, versions, receipt["created"])
        receipt["versions"] = written_versions(receipt["configs"], receipt["created"], versions)
        if links:
            _extend_link_writes(receipt, links)
        deletions = [c for c in receipt["configs"] if c["change_type"] == "deleted"]
        for item in deletions:
            # The diff has no local file. Only the pre-push manifest still owns the ID.
            cfg = find_branch_entry(before, item["component_id"], item["config_id"], branch_id)
            if cfg and item["is_row"]:
                paths = [f"{cfg.path}/{r.path}" for r in cfg.rows if r.id == item["row_id"]]
                item["path"] = paths[0] if len(paths) == 1 else ""
            elif cfg:
                item["path"] = cfg.path
            item["origin"] = {
                "match": "unconfirmed",
                "reason": "lookup_failed",
                "pr": None,
                "actor": {"mode": "unknown"},
            }
        if deletions or (receipt.get("previous_source_sha") and receipt.get("configs")):
            from ..sync.branch_scope import branch_tree_path
            from ._sync_report_evidence import record_origins

            try:
                record_origins(root, receipt, branch_tree_path(before, None))
            except Exception:
                logger.warning("Cannot attribute this apply. Retaining the write evidence.")
        lost = unknown_creates(result, receipt["created"])
        if lost:
            receipt["unknown_creates"] = lost
            receipt["unknown_outcome"] = True
    # Keboola's record first: the `started` file of a no-op apply is removed only
    # when the manifest was read and the record is closed; else it stays as the
    # evidence the record points to (#1081 review NB-3).
    recorded = True
    try:
        write_record(client, compact_record(receipt))
    except Exception as exc:
        # The record still says `started`: the next push asks for recovery,
        # which is the safe side.
        logger.warning("The apply record could not be updated in Keboola: %s", exc)
        recorded = False
    path: Path | None = None
    if not keep_file and not receipt["created"] and after is not None and recorded:
        started = receipts.receipts_dir(root) / str(receipt["receipt"])
        try:
            if started.is_file() and not started.is_symlink():
                started.unlink()
        except OSError as exc:
            logger.warning("The no-op apply receipt could not be removed: %s", exc)
    else:
        try:
            path = receipts.write_receipt(root, receipt)
        except (OSError, ValueError) as exc:
            logger.warning("The apply receipt could not be written: %s", exc)
    return path


def _exception_item(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, KeyboardInterrupt):
        return {"error_code": ErrorCode.INTERRUPTED.value, "message": "The push was interrupted."}
    code = getattr(exc, "error_code", None)
    return {
        "error_code": str(getattr(code, "value", code) or type(exc).__name__),
        "message": str(getattr(exc, "message", "") or exc)[:500],
    }


def _versions(client: Any, branch_id: int | None, receipt: dict[str, Any]) -> dict[str, int]:
    """Current version of every config (one listing); empty, with a receipt warning, on failure."""
    try:
        listing = client.list_components_with_configs(branch_id=branch_id)
    except Exception as exc:  # best effort: a missing version only weakens drift's view
        message = getattr(exc, "message", None) or str(exc)
        receipt.setdefault("warnings", []).append(
            {"code": "VERSIONS_UNREADABLE", "message": f"Versions not recorded: {message}"}
        )
        return {}
    versions: dict[str, int] = {}
    for component in listing or []:
        for config in (component or {}).get("configurations") or []:
            version = config.get("version")
            if isinstance(version, int) and not isinstance(version, bool):
                versions[f"{component.get('id')}/{config.get('id')}"] = version
    return versions


def config_items(
    result: dict[str, Any],
    versions: tuple[dict[str, int], dict[str, int]],
    created: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One receipt item per config or row the push wrote or failed to write.

    A config created by this push has no id in its change (only a folder): the
    id comes from the created list, by component and path.
    """
    schedules = {
        str(s.get("config_id")): str(s.get("registration") or "")
        for s in result.get("schedules_activated") or []
        if isinstance(s, dict)
    }
    new_ids = {
        (str(c["component_id"]), str(c.get("path") or "")): str(c["config_id"])
        for c in created or []
        if not c.get("row_id")
    }
    items: list[dict[str, Any]] = []
    for change in result.get("pushed_details") or []:
        items.append(_item(change, versions, schedules, "", new_ids))
    for error in result.get("errors") or []:
        message = str(error.get("message") or "")
        items.append(_item(error, versions, schedules, message, new_ids))
    return items


def _item(
    change: dict[str, Any],
    versions: tuple[dict[str, int], dict[str, int]],
    schedules: dict[str, str],
    error: str,
    new_ids: dict[tuple[str, str], str],
) -> dict[str, Any]:
    component_id = str(change.get("component_id") or "")
    is_row = bool(change.get("is_row"))
    config_id = str((change.get("parent_config_id") if is_row else change.get("config_id")) or "")
    path = str(change.get("path") or "")
    if is_row and change.get("parent_path") and path.startswith("rows/"):
        path = f"{change['parent_path']}/{path}"
    if not is_row and change.get("change_type") == "added" and not error:
        config_id = new_ids.get((component_id, path), config_id)
    key = f"{component_id}/{config_id}"
    item: dict[str, Any] = {
        "component_id": component_id,
        "config_id": config_id,
        "path": path,
        "change_type": change.get("change_type") or "",
        "is_row": is_row,
        "version_before": versions[0].get(key),
        "version": versions[1].get(key),
        "error": error,
    }
    if is_row and item["change_type"] == "deleted":
        item["row_id"] = str(change.get("config_id") or "")
    if type(change.get("written_version")) is int:
        item["written_version"] = change["written_version"]
    if config_id in schedules and component_id == "keboola.scheduler":
        item["schedule"] = schedules[config_id]
    if error and change.get("error_code"):
        item["error_code"] = str(change["error_code"])
    if change.get("adopted_pending"):  # found by its pending id, not created (`sync recover`)
        item["adopted"] = True
    return item


def _extend_link_writes(receipt: dict[str, Any], links: dict[str, list[int]]) -> None:
    """Extend across confirmed link PUTs only. Leave row versions on their own items."""
    intervals = receipt["versions"]
    for key, writes in links.items():
        for version in writes:
            previous = intervals.get(key)
            if previous is None:
                intervals[key] = [version - 1, version]
            elif previous[1] == version - 1:
                previous[1] = version
    for item in receipt["configs"]:
        key = f"{item['component_id']}/{item['config_id']}"
        if key in links and not item["is_row"] and not item["error"] and not item.get("adopted"):
            item["written_version"] = links[key][-1]


def written_versions(
    items: list[dict[str, Any]],
    created: list[dict[str, Any]],
    versions: tuple[dict[str, int], dict[str, int]],
) -> dict[str, list[int]]:
    """Claim only contiguous confirmed parent writes, including row mutations."""
    created_keys = {
        f"{c['component_id']}/{c['config_id']}"
        for c in created
        if not c.get("is_row") and c.get("outcome") != "unknown"
    }
    out: dict[str, list[int]] = {}
    for item in items:
        if item.get("error") or not item["config_id"] or item.get("adopted"):
            continue
        key = f"{item['component_id']}/{item['config_id']}"
        high = item.get("written_version")
        if (
            key in created_keys
            and not item.get("is_row")
            and (versions[1].get(key) == 1 or item.get("written_version") == 1)
        ):
            high = 1
        if type(high) is int and high > 0:
            previous = out.get(key)
            low = previous[0] if previous and previous[1] == high - 1 else high - 1
            out[key] = [low, high]
    return out


def unknown_creates(result: dict[str, Any], created: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Creates whose answer was lost and whose id this push did not record beforehand (NB-1).

    A config or row create records its id in ``pending_creates`` before the
    POST (#926): it is listed in *created* with ``outcome: "unknown"``, and the
    next push reads that id and adopts the object if the POST landed. A create
    without such a record (a data app, whose id the Data Science API chooses)
    may exist under an id nobody knows: it makes the outcome unknown.
    """
    pending: dict[str, int] = {}
    for item in created:
        if item.get("outcome") == "unknown":
            component_id = str(item["component_id"])
            pending[component_id] = pending.get(component_id, 0) + 1
    lost: list[dict[str, Any]] = []
    for error in result.get("errors") or []:
        if error.get("change_type") != "added":
            continue
        code = str(error.get("error_code") or "")
        if code not in record_ops.UNKNOWN_OUTCOME_CODES:
            continue
        component_id = str(error.get("component_id") or "")
        if pending.get(component_id, 0) > 0:
            pending[component_id] -= 1
            continue
        lost.append(
            {
                "component_id": component_id,
                "config_id": str(error.get("config_id") or ""),
                "error_code": code,
            }
        )
    return lost


def _annotate_conflicts(result: dict[str, Any]) -> None:
    """In PR mode a conflict means: changed in Keboola after review (W15).

    The steps push itself gives (`sync pull --theirs`, push again) are for a
    tree without pull requests, so the hint replaces them. A refused create
    (its recorded id changed, `sync recover`) keeps its own message, and so does a
    change the plan held back (:mod:`._sync_unapplied`).
    """
    for error in result.get("errors") or []:
        change_type = error.get("change_type")
        if change_type in HELD_TYPES or (
            change_type == "added" and not error.get("parent_config_id")
        ):
            continue
        if str(error.get("error_code") or "") == ErrorCode.SYNC_CONFLICT.value:
            message = str(error.get("message") or "").replace(RESOLVE_STEPS, "")
            if CONFLICT_HINT not in message:
                hint = conflict_hint(*owner_ids(error))
                error["message"] = f"{hint} {message}".strip()


def head_sha(root: Path) -> str:
    """The full sha of HEAD of the repository holding *root*; '' outside git."""
    try:
        return GitHub(root).run(["git", "rev-parse", "HEAD"]).strip()
    except KeboolaApiError:
        return ""


# --------------------------------------------------------------------------- #
# `sync receipt finalize`
# --------------------------------------------------------------------------- #


def finalize(
    project_root: Path, persisted: bool, name: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Set ``state_persisted`` on receipt *name* (default: the newest; local file only).

    The apply workflow runs it right before the commit-back commit (the file
    reaches git only with the state, so ``true`` there is accurate) and again
    with ``persisted=False`` when that commit could not be pushed, before the
    receipt is uploaded as an artifact.
    """
    if name is not None:
        found = receipts.by_name(project_root, name)
        if found is None:
            raise ConfigError(f"No receipt {name!r} in {receipts.receipts_dir(project_root)}.")
    else:
        found = receipts.latest(project_root)
    if found is None:
        return {"status": "no_receipt", "receipt": None, "state_persisted": None}
    path, data = found
    changed = data.get("state_persisted") is not persisted
    if dry_run:
        return {
            "status": "dry_run",
            "would_change": changed,
            "receipt": path.name,
            "state_persisted": persisted,
        }
    if changed:
        data["state_persisted"] = persisted
        # Written back to the file that was validated and read, never to a
        # destination named inside its JSON.
        try:
            receipts.write_receipt(project_root, data, name=path.name)
        except ValueError as exc:
            raise ConfigError(f"The receipt {path.name} was not updated: {exc}.") from None
    return {
        "status": "updated" if changed else "unchanged",
        "receipt": path.name,
        "state_persisted": persisted,
    }
