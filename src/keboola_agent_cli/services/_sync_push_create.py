"""Bookkeeping of the configs one ``sync push`` creates (extracted from sync_service.py).

After ``push_create`` POSTed a config, :func:`record_created_config` records the
new id in the manifest and saves it at once (D25) -- before the local file is
written back, before any baseline is computed. Only then the local bookkeeping
follows, and the id maps the row pass and the link backfill need are kept.

The checkpoint matters most on the promote path (``push --branch DEV`` with no
``dev/`` tree, so ``main/`` is the source): the source files keep their own ids
there (D19), so the manifest entry is the only local record that a config was
created on the dev branch. A crash between that create and the end of the push
used to leave nothing behind, and the retry created the config again. A
checkpoint that cannot be written stops the push (:class:`ManifestCheckpointError`):
nothing else is sent.

A create whose answer is lost is not created again (#926). The Storage API
accepts the id of a new config (``configurationId``) and of a new row
(``rowId``). Push chooses the id, records it in the manifest
(``pending_creates``) and saves the manifest BEFORE the POST
(:func:`plan_create`). When the answer is lost -- a read timeout, a killed
process, a checkpoint that cannot be written -- the record stays. The next
push reads that id on the target: an object found there is the one the earlier
POST created, and push tracks it instead of creating a second one. A data app
is created by the Data Science API, which chooses the id, so it is not covered.
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import CONFIG_FILENAME, CONFIG_HASH_VERSION, CONFIG_HASH_VERSION_KEY
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.branch_scope import (
    PROMOTED_FROM_KEY,
    PromotedFrom,
    branch_tree_path,
    find_branch_entry,
    same_branch,
)
from ..sync.config_format import api_config_to_local
from ..sync.diff_engine import config_hash
from ..sync.manifest import Manifest, save_manifest
from ._sync_baseline import apply_stamp, config_baseline
from ._sync_companions import merge_with_remote, record_companions
from ._sync_disabled import record_disabled
from ._sync_link_pending import carries_transformation_link
from ._sync_models import (
    AMBIGUOUS_CONFIG_PLACEHOLDER_KEY,
    AMBIGUOUS_ROW_PLACEHOLDERS_KEY,
    CREATED_FROM_KEY,
    LINK_PENDING_KEY,
    PENDING_CREATES_KEY,
    REBIND_PENDING_KEY,
    RUN_TARGET_COMPONENTS,
    CreatedConfig,
    CreateOutcome,
)
from ._sync_untracked import register_adopted_rows
from ._sync_writeback import (
    link_promote_entries,
    link_promote_rows,
    propagate_kbc_metadata,
    writeback_after_push,
    writeback_create_config_in_manifest,
)

if TYPE_CHECKING:
    from .sync_service import SyncService

logger = logging.getLogger(__name__)


class ManifestCheckpointError(ConfigError):
    """The manifest could not be saved right after a create; push stops (D25).

    Not an ordinary per-item error: every later write would widen the gap
    between what exists remotely and what the manifest records.
    """


def is_fatal_push_error(exc: Exception) -> bool:
    """True for a push error that must stop the push instead of being collected.

    An encryption failure (a partial push would leave a plaintext secret
    somewhere) and a create the manifest could not record (D25).
    """
    if isinstance(exc, ManifestCheckpointError):
        return True
    return isinstance(exc, KeboolaApiError) and exc.error_code in {
        ErrorCode.ENCRYPTION_FAILED,
        ErrorCode.SYNC_PLAINTEXT_SECRET,
    }


def checkpoint_manifest(
    project_root: Path,
    manifest: Manifest,
    created: str,
    *,
    promote_branch_id: int | None = None,
    planned: bool = False,
) -> None:
    """Save the manifest after the create of *created*, or stop the push.

    On the promote path (*promote_branch_id*) the source file keeps its
    source id, so only the manifest knew the new id: the message names the
    pull that tracks the created config in the branch's own tree instead.

    With *planned* the save comes BEFORE the POST and records the id the
    create will send (#926): a failed save stops the push with nothing created.
    """
    try:
        save_manifest(project_root, manifest)
    except OSError as exc:
        if planned:
            raise ManifestCheckpointError(
                f"The manifest could not be saved ({exc}) before the create of {created}. "
                "Nothing was created for it. Push stopped before any further write. Fix the "
                "cause (permissions, disk space) and run the push again."
            ) from exc
        if promote_branch_id is not None:
            recovery = (
                f"{created} exists on dev branch {promote_branch_id}, but main/ keeps the "
                f"source id, so the next `push --branch {promote_branch_id}` would create it "
                f"again. Fix the cause (permissions, disk space), then run "
                f"`kbagent sync pull --branch {promote_branch_id}`: it tracks the created "
                f"config in that branch's own tree, and later pushes to the branch read it."
            )
        else:
            recovery = (
                f"Fix the cause (permissions, disk space) before the next push: the next "
                f"push does not create {created} again only when the manifest records it "
                f"or its local file carries its id."
            )
        raise ManifestCheckpointError(
            f"{created} was created, but the manifest could not be saved ({exc}). Push "
            f"stopped before any further write. {recovery}"
        ) from exc


_ULID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"


def new_object_id() -> str:
    """A new config or row id: a lowercase ULID, the form the Storage API generates itself."""
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    return "".join(_ULID_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


@dataclass(frozen=True)
class PlannedCreate:
    """The id one create sends, and what an earlier push already created under it (#926).

    Attributes:
        object_id: The config or row id of the POST.
        existing: The object the target already has under that id: an earlier
            push created it and never saw the answer. ``None`` = send the POST.
    """

    object_id: str
    existing: dict[str, Any] | None = None


def plan_create(
    holder: dict[str, Any],
    key: str,
    *,
    read: Callable[[str], dict[str, Any]],
    checkpoint: Callable[..., None],
    what: str,
) -> PlannedCreate:
    """Choose the id of a create and record it before the POST (#926).

    *holder* is the manifest metadata that keeps the records
    (``pending_creates``): a branch's for configs, a config entry's for its
    rows. A new record is saved (*checkpoint*) before this returns, so the id
    is on disk before the POST leaves.

    A record that is already there is a create an earlier push sent without
    recording its result. *read* reads that id on the target:

    - 404: the earlier POST did not create it. The same id is sent again.
    - found at version 1: the earlier POST created it, and nothing changed it
      since. It is returned as ``existing``, and the caller tracks it. When the
      local file changed since that POST, the caller sends it as an update
      (:func:`differs_from_local`).
    - found at another version: it changed on the remote since, so no
      baseline is known. The create is refused, and the record stays.
    """
    records = holder.setdefault(PENDING_CREATES_KEY, {})
    recorded = records.get(key)
    if not recorded:
        planned = new_object_id()
        records[key] = planned
        checkpoint(what, planned=True)
        return PlannedCreate(planned)
    try:
        existing = read(str(recorded))
    except KeboolaApiError as exc:
        if exc.status_code != HTTPStatus.NOT_FOUND:
            raise
        return PlannedCreate(str(recorded))
    if existing.get("version") != 1:
        raise KeboolaApiError(
            message=(
                f"{what} was not created: an earlier push already created it as {recorded} "
                "(its answer was lost), and it changed on the remote since. Run `kbagent "
                "sync pull` for this branch: it fetches that object into its own folder. "
                "Move your changes there and delete this folder."
            ),
            status_code=0,
            error_code=ErrorCode.SYNC_CONFLICT,
            retryable=False,
        )
    return PlannedCreate(str(recorded), existing)


def differs_from_local(
    existing: dict[str, Any],
    *,
    name: str,
    description: str,
    configuration: dict[str, Any],
    is_disabled: bool,
) -> bool:
    """True when an adopted object (#926) differs from the payload the create would send.

    Version 1 means nobody changed the object since the earlier push created
    it, so the local file wins: the caller sends the payload as an update.
    """
    return (
        existing.get("name") != name
        or (existing.get("description") or "") != (description or "")
        or existing.get("configuration") != configuration
        or bool(existing.get("isDisabled")) != is_disabled
    )


def tally_create(
    pushed_details: list[dict[str, Any]],
    change: dict[str, Any],
    outcome: CreateOutcome,
    created: int,
) -> int:
    """Record one config create of a push; the ``created`` count after it.

    A config found again by its pending id (#926, ``sync recover``) is
    adopted, not created: its ``pushed_details`` entry carries the real id and
    ``adopted_pending: true`` (the push counts those in ``adopted``), so the summary and
    the apply receipt never report it as created with an empty id (#1065 E2E O3).
    """
    if not outcome.recovered:
        pushed_details.append(change)
        return created + 1
    config_id = str(outcome.result.get("id") or "")
    pushed_details.append({**change, "config_id": config_id, "adopted_pending": True})
    return created


def mark_pending_adoptions(
    report: dict[str, Any],
    manifest: Manifest,
    branch_id: int | None,
    remote_raw: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Say what push does with a new folder that has a ``pending_creates`` id (#926).

    After ``sync recover`` (or a create whose answer was lost) the folder is
    still untracked, so the diff calls it ``added``. Push then reads the
    recorded id (:func:`plan_create`); the diff already holds the remote
    listing, so it says the same (#1065 E2E O3, #1081 review NB-5):

    - the id is in Keboola at version 1: ``adopt: true`` (plan ``adopt``), and
      the config leaves ``remote_only`` -- it is this folder, not one to pull;
    - the id is in Keboola at another version (changed since, e.g. in the UI):
      push refuses it with ``SYNC_CONFLICT``; ``pending_create_conflict`` holds
      that message, so plan and dry run list it as a refused create; the config
      stays in ``remote_only``, so ``sync drift`` still sees the edit;
    - the id is not in Keboola: a create under that id (``pending_create_id``).
    """
    records = (pending_config_creates(manifest, branch_id) or {}).get(PENDING_CREATES_KEY) or {}
    if not records:
        return report
    adopting: set[tuple[str, str]] = set()
    for change in report.get("changes") or []:
        if change.get("is_row") or change.get("change_type") != "added":
            continue
        component_id = str(change.get("component_id"))
        recorded = records.get(f"{component_id}/{change.get('path', '')}")
        if not recorded:
            continue
        change["pending_create_id"] = str(recorded)
        remote = remote_raw.get(f"{component_id}/{recorded}")
        if remote is None:
            continue
        if remote.get("version") == 1:
            change["adopt"] = True
            adopting.add((component_id, str(recorded)))
            continue
        # The create push makes refuses it (`plan_create`): `create_refusals`
        # reports it in plan and dry run with the same code and fix.
        change["pending_create_conflict"] = (
            f"Config {component_id} at {change.get('path', '')} was not created: an earlier "
            f"push already created it as {recorded}, and it changed in Keboola since (version "
            f"{remote.get('version')}). Run `kbagent sync pull` for this branch: it fetches that "
            "object into its own folder. Move your changes there and delete this folder."
        )
    summary = report.get("summary")
    if isinstance(summary, dict):
        summary["adopt"] = len(adopting)
    if adopting and report.get("remote_only"):
        report["remote_only"] = [
            r
            for r in report["remote_only"]
            if (str(r.get("component_id")), str(r.get("config_id"))) not in adopting
        ]
        if isinstance(summary, dict):
            summary["remote_only"] = len(report["remote_only"])
    return report


def settle_create(holder: dict[str, Any], key: str) -> None:
    """Drop the record of a create whose result the manifest now holds (#926)."""
    records = holder.get(PENDING_CREATES_KEY) or {}
    records.pop(key, None)
    if not records:
        holder.pop(PENDING_CREATES_KEY, None)


def pending_config_creates(manifest: Manifest, branch_id: int | None) -> dict[str, Any] | None:
    """The metadata of *branch_id* that holds its config ``pending_creates``, or ``None``."""
    for branch in manifest.branches:
        if same_branch(manifest, branch.id, branch_id):
            return branch.metadata
    return None


def prune_pending_creates(manifest: Manifest, target: CreateTarget) -> None:
    """Drop the ``pending_creates`` records that no create needs any more (#926).

    A record goes when its folder is gone from the source tree, or when the
    manifest already tracks an object at that path: the POST answer arrived,
    the checkpoint after it failed, and a later writeback (a pull) recorded it.
    """
    tree = target.project_root / target.branch_path
    entries = [
        e for e in manifest.configurations if same_branch(manifest, e.branch_id, target.branch_id)
    ]
    tracked = {f"{e.component_id}/{e.path}" for e in entries}
    holder = pending_config_creates(manifest, target.branch_id)
    for key in list((holder or {}).get(PENDING_CREATES_KEY) or {}):
        gone = not (tree / key.split("/", 1)[1] / CONFIG_FILENAME).is_file()
        if holder is not None and (gone or key in tracked):
            settle_create(holder, key)
    for entry in entries:
        tracked_rows = {row.path for row in entry.rows}
        for row_path in list(entry.metadata.get(PENDING_CREATES_KEY) or {}):
            gone = not (tree / entry.path / row_path / CONFIG_FILENAME).is_file()
            if gone or row_path in tracked_rows:
                settle_create(entry.metadata, row_path)


@dataclass
class CreateLedger:
    """What one push created, for the row pass and the link backfill.

    Attributes:
        created_id_map: ``(component_id, placeholder id)`` -> new id, captured
            before the manifest writeback overwrites a placeholder entry.
        promoted_id_map: ``(component_id, source-branch id)`` -> new id of a
            tracked config created on a branch that lacks it (promote path).
            Its rows still name the source id.
        created_configs: The configs created outside the promote path, for
            the link backfill (Phase C/D), which rewrites their local files.
            Promote creates are remapped in memory instead (D24).
    """

    created_id_map: dict[tuple[str, str], str] = field(default_factory=dict)
    promoted_id_map: dict[tuple[str, str], str] = field(default_factory=dict)
    created_configs: list[CreatedConfig] = field(default_factory=list)
    # ``(component_id, config dir path)`` -> new id of every config this push
    # created: the identity of a new config's rows until then (D7). Two new
    # directories of one component both have the empty id.
    created_by_path: dict[tuple[str, str], str] = field(default_factory=dict)
    # ``(component_id, config dir path)`` -> the placeholder its file id is,
    # for an untracked new config dir; decided once, before any create.
    placeholders: dict[tuple[str, str], str] = field(default_factory=dict)
    # ``(component_id, config dir path)`` -> the warning of a dir whose file id
    # another new dir claims too: neither maps.
    ambiguous: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)

    # Placeholder-claim warnings of new rows (their creates have no hook).
    row_warnings: list[dict[str, Any]] = field(default_factory=list)
    # ``(component_id, config dir path)`` of a NEW config -> the row
    # placeholders its row dirs share: recorded on its entry when it is created.
    ambiguous_rows: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    # ``(component_id, config id)`` of a config an earlier push created and
    # this push only recovered (#926) -> the version it saw then (None: none).
    recovered_versions: dict[tuple[str, str], int | None] = field(default_factory=dict)
    # ``(component_id, config dir path)`` of a new config whose create failed
    # in this push -> its error code, for the rows under it (round 1, item 5).
    failed_creates: dict[tuple[str, str], str] = field(default_factory=dict)
    # The same by the placeholder id the config carried (a clone keeps the
    # reference id until the create succeeds): its rows name that id.
    failed_create_ids: dict[tuple[str, str], str] = field(default_factory=dict)

    def record_failed_create(
        self, component_id: str, config_path: str, placeholder: str, exc: Exception
    ) -> None:
        """Remember a failed create by folder and by placeholder id, with its code."""
        code = str(getattr(exc, "error_code", "") or ErrorCode.UNEXPECTED_ERROR)
        self.failed_creates[(component_id, config_path)] = code
        if placeholder:
            self.failed_create_ids[(component_id, placeholder)] = code

    def failed_parent_code(self, change: dict[str, Any]) -> str | None:
        """The create code of a row change's parent when that create failed in this push.

        The parent is named by its folder (a new config dir) or by a
        placeholder id that never got mapped to a created config (a clone).
        """
        component_id = change["component_id"]
        parent_config_id = change.get("parent_config_id", "")
        if parent_config_id:
            mapped = self.parent_id(component_id, parent_config_id) != parent_config_id
            if mapped:
                return None
            return self.failed_create_ids.get((component_id, parent_config_id))
        return self.failed_creates.get((component_id, change.get("parent_path", "")))

    def uncreated_claims(self) -> set[tuple[str, str]]:
        """``(component_id, placeholder)`` planned for a new dir this push did not create."""
        return {
            (component_id, placeholder)
            for (component_id, path), placeholder in self.placeholders.items()
            if (component_id, path) not in self.created_by_path
        }

    def claimed_ids(self, component_id: str) -> set[str]:
        """Every placeholder this push planned for a new *component_id* dir, mapped or not."""
        mapped = {p for (comp, _), p in self.placeholders.items() if comp == component_id}
        return mapped | {
            str(w["placeholder"]) for (comp, _), w in self.ambiguous.items() if comp == component_id
        }

    @classmethod
    def plan(
        cls,
        service: SyncService,
        manifest: Manifest,
        changes: list[dict[str, Any]],
        target: CreateTarget,
    ) -> CreateLedger:
        """The ledger of a push, with the placeholder of each untracked new config and row (Astra).

        A file id is a placeholder only when no entry of the manifest owns it
        -- as its current id or as the ``created_from_id`` of a config an
        earlier push created from it -- so a copy still carrying a created
        config's placeholder never steals it. Decided before any create, so
        the push's own creates cannot change the answer. Two new dirs carrying
        the same free id: neither maps, and both creates report it. Rows the
        same way, scoped by their parent (:func:`_plan_rows`).
        """
        ledger = cls()
        prune_pending_creates(manifest, target)
        if target.branch_path != branch_tree_path(manifest, target.branch_id):
            return ledger  # the promote path maps by source ids (D24)
        owned = {(e.component_id, e.id) for e in manifest.configurations} | {
            (e.component_id, str(e.metadata[CREATED_FROM_KEY]))
            for e in manifest.configurations
            if e.metadata.get(CREATED_FROM_KEY)
        }
        tracked = {
            (e.component_id, e.path)
            for e in manifest.configurations
            if same_branch(manifest, e.branch_id, target.branch_id)
        }
        claims: dict[tuple[str, str], list[str]] = {}
        for change in changes:
            key = (change["component_id"], change.get("path", ""))
            if change.get("is_row") or change["change_type"] != "added" or key in tracked:
                continue
            data = service._read_config_file(target.project_root / target.branch_path / key[1])
            file_id = str(((data or {}).get("_keboola") or {}).get("config_id") or "")
            if file_id and (key[0], file_id) not in owned:
                claims.setdefault((key[0], file_id), []).append(key[1])
        for (component_id, file_id), paths in claims.items():
            if len(paths) == 1:
                ledger.placeholders[(component_id, paths[0])] = file_id
                continue
            for path in paths:
                ledger.ambiguous[(component_id, path)] = _ambiguity_warning(
                    component_id, path, file_id, paths, "config folders"
                )
        ledger.row_warnings = _plan_rows(service, manifest, changes, target, ledger.ambiguous_rows)
        return ledger

    def created_here(self, component_id: str, config_id: str) -> bool:
        """True iff this push created *component_id* / *config_id* (the row precheck, R3).

        A config recovered from an earlier push's lost answer is not: someone
        may have edited it since (review round 1, item 2).
        """
        if (component_id, config_id) in self.recovered_versions:
            return False
        made = (self.created_id_map, self.promoted_id_map, self.created_by_path)
        return any(
            comp == component_id and new_id == config_id
            for ids in made
            for (comp, _), new_id in ids.items()
        )

    def parent_id(self, component_id: str, parent_config_id: str) -> str:
        """The id a row change's parent has on the target after this push's creates."""
        key = (component_id, parent_config_id)
        return self.created_id_map.get(key, self.promoted_id_map.get(key, parent_config_id))

    def row_parent(self, change: dict[str, Any]) -> str:
        """The target id of a row change's parent; raises when its parent was not created.

        A row under a new config directory names that directory
        (``parent_path``, empty ``parent_config_id``): its parent is the config
        this push created there. When that create failed, or never happened,
        the row is skipped with a dependency error -- the next push creates
        the parent and then the row.
        """
        component_id = change["component_id"]
        parent_config_id = change.get("parent_config_id", "")
        parent_path = change.get("parent_path", "")
        if parent_path and not parent_config_id:
            new_id = self.created_by_path.get((component_id, parent_path))
            if not new_id:
                raise KeboolaApiError(
                    message=(
                        f"Row {parent_path}/{change.get('path', '')} was not created: its "
                        f"config {component_id} at {parent_path} was not created in this push "
                        f"(see its error). The next 'kbagent sync push' creates both."
                    ),
                    status_code=0,
                    error_code=ErrorCode.PARENT_CONFIG_NOT_TRACKED,
                )
            return new_id
        return self.parent_id(component_id, parent_config_id)


@dataclass(frozen=True)
class CreateTarget:
    """Where one push writes: the source tree it reads and the branch it writes to."""

    project_root: Path
    branch_path: str
    branch_id: int | None


def record_created_config(
    service: SyncService,
    client: Any,
    ledger: CreateLedger,
    *,
    manifest: Manifest,
    target: CreateTarget,
    component_id: str,
    source_config_id: str,
    config_path_str: str,
    outcome: CreateOutcome,
    warnings: list[dict[str, Any]],
    errors: list[dict[str, str]],
) -> str:
    """Record one created config, checkpoint, then write back and stamp; return its id.

    *source_config_id* is the id the diff change carried: the source-tree
    config a promote push created on the target, or ``""`` for a new config.
    On the promote path the entry records ``promoted_from`` (D13) and, when
    its payload references other configs, ``rebind_pending`` (D24) -- both in
    the first checkpoint, so a crash right after leaves them on disk.
    """
    result = outcome.result
    new_id = str(result.get("id", ""))
    branch_id = target.branch_id
    promote = target.branch_path != branch_tree_path(manifest, branch_id)
    writeback = writeback_create_config_in_manifest(
        manifest=manifest,
        component_id=component_id,
        branch_id=branch_id,
        config_path_str=config_path_str,
        new_id=new_id,
        file_hash="",
        cfg_hash="",
        extra_hashes={},
    )
    entry = writeback.entry
    if manifest.pr_mode and type(result.get("version")) is int:
        entry.metadata["observed_version"] = result["version"]
    if promote:
        association = PromotedFrom(target.branch_path, source_config_id)
        entry.metadata[PROMOTED_FROM_KEY] = association.as_metadata()
        if outcome.pending_refs:
            entry.metadata[REBIND_PENDING_KEY] = outcome.pending_refs
    else:
        # Also in the create's own checkpoint (D9): the placeholder it was
        # created from, and -- for a flow, orchestration or schedule -- that its
        # references are not rewritten yet; Phase D clears the flag.
        placeholder = writeback.previous_id or ledger.placeholders.get(
            (component_id, config_path_str), ""
        )
        if placeholder and placeholder != new_id:
            entry.metadata[CREATED_FROM_KEY] = placeholder
        ambiguity = ledger.ambiguous.get((component_id, config_path_str))
        if ambiguity:
            entry.metadata[AMBIGUOUS_CONFIG_PLACEHOLDER_KEY] = ambiguity["placeholder"]
            warnings.append(ambiguity)
        shared = ledger.ambiguous_rows.get((component_id, config_path_str))
        if shared:  # in the create's own checkpoint: a retry must not forget it
            entry.metadata[AMBIGUOUS_ROW_PLACEHOLDERS_KEY] = sorted(shared)
        if component_id in RUN_TARGET_COMPONENTS or carries_transformation_link(
            component_id, outcome.configuration
        ):
            entry.metadata[LINK_PENDING_KEY] = True
        # In the create's own checkpoint: a crash right after it never leaves
        # a promote entry unlinked (risk 76).
        link_promote_entries(
            manifest,
            tree=target.branch_path,
            component_id=component_id,
            path=config_path_str,
            config_id=new_id,
        )
        link_promote_rows(manifest, tree=target.branch_path, source=entry)
    holder = pending_config_creates(manifest, branch_id)
    if holder is not None:  # the entry records the create now (#926)
        settle_create(holder, f"{component_id}/{config_path_str}")
    try:
        checkpoint_manifest(
            target.project_root,
            manifest,
            f"{component_id}/{new_id}",
            promote_branch_id=branch_id if promote else None,
        )
    except ManifestCheckpointError as fatal:
        # Best effort: outside the promote path the file then carries the id,
        # and the next push adopts it instead of creating it again. A failure
        # here (the same full disk) must never replace the fatal error: the
        # push still stops, the secondary failure is only noted on it.
        try:
            writeback_after_push(
                service,
                outcome.pristine_data,
                outcome.config_dir,
                outcome.file_config_id,
                outcome.configuration,
                component_id=component_id,
            )
        except Exception as secondary:
            logger.warning(
                "Writing the created id into %s failed: %s", outcome.config_dir, secondary
            )
            fatal.add_note(f"The local file could not be updated either: {secondary}")
        raise fatal from fatal.__cause__

    ledger.created_by_path[(component_id, config_path_str)] = new_id
    if outcome.recovered:
        # The row precheck expects the version the recovery read (or our own
        # update after it) saw; an edit made since blocks the rows (item 2).
        version = outcome.result.get("version")
        ledger.recovered_versions[(component_id, new_id)] = (
            version if isinstance(version, int) and not isinstance(version, bool) else None
        )
    writeback_after_push(
        service,
        outcome.pristine_data,
        outcome.config_dir,
        outcome.file_config_id,
        outcome.configuration,
        component_id=component_id,
        warnings=warnings,
    )
    hashes = service._compute_config_hashes(outcome.config_dir, component_id)
    stamp = config_baseline(
        client, component_id=component_id, config_id=new_id, branch_id=branch_id, response=result
    )
    if stamp.warning is not None:
        warnings.append(stamp.warning)
    entry.metadata["pull_hash"] = hashes.file_hash
    entry.metadata["pull_config_hash"] = stamp.cfg_hash
    record_companions(entry.metadata, hashes.extra_hashes)
    record_disabled(entry.metadata, disabled=hashes.disabled)
    apply_stamp(entry.metadata, stamp)

    if not promote and entry.metadata.get(CREATED_FROM_KEY):
        ledger.created_id_map[(component_id, str(entry.metadata[CREATED_FROM_KEY]))] = new_id
    elif writeback.previous_id:
        ledger.created_id_map[(component_id, writeback.previous_id)] = new_id
    elif source_config_id:
        ledger.promoted_id_map[(component_id, source_config_id)] = new_id
    if not promote:
        ledger.created_configs.append(
            CreatedConfig(
                component_id=component_id, config_id=new_id, config_dir=outcome.config_dir
            )
        )
    metadata_error = propagate_kbc_metadata(client, entry, branch_id)
    if metadata_error is not None:
        # The config IS on the remote; only the follow-up metadata POST
        # failed. Accumulate like any other per-change error so the rest of
        # the push continues, and surface the original cause in the envelope.
        errors.append(
            {
                "change_type": "metadata_propagation",
                "component_id": component_id,
                "config_id": new_id,
                "message": metadata_error,
            }
        )
    return new_id


def register_adopted_parent(
    service: SyncService,
    client: Any,
    *,
    manifest: Manifest,
    target: CreateTarget,
    component_id: str,
    config_id: str,
    config_path: str,
) -> None:
    """Track an adopted config so a new row can be created under it (D8).

    The directory carries the id of an existing remote config but has no
    manifest entry. Its new row needs a tracked parent. The parent is
    registered only when its files equal the remote config right now -- then
    the remote IS the baseline, exactly what a pull would record -- with its
    existing rows tracked under an unknown base. A parent that differs has no
    baseline that says which side changed it (a conflict), so the row waits:
    ``sync pull`` first.
    """
    if find_branch_entry(manifest, component_id, config_id, target.branch_id) is not None:
        return
    config_dir = target.project_root / target.branch_path / config_path
    local = service._read_config_file(config_dir)
    remote = None
    if target.branch_path == branch_tree_path(manifest, target.branch_id) and local is not None:
        remote = client.get_config_detail(
            component_id=component_id, config_id=config_id, branch_id=target.branch_id
        )
    if local is not None and isinstance(remote, dict):
        remote_local = api_config_to_local(component_id, remote, config_id)
        merge_with_remote(component_id, local, config_dir, remote_local)
        remote_hash = config_hash(remote_local)
        if config_hash(local) == remote_hash:
            hashes = service._compute_config_hashes(config_dir, component_id)
            entry = writeback_create_config_in_manifest(
                manifest=manifest,
                component_id=component_id,
                branch_id=target.branch_id,
                config_path_str=config_path,
                new_id=config_id,
                file_hash=hashes.file_hash,
                cfg_hash=remote_hash,
                extra_hashes=hashes.extra_hashes,
            ).entry
            entry.metadata[CONFIG_HASH_VERSION_KEY] = CONFIG_HASH_VERSION
            record_companions(entry.metadata, hashes.extra_hashes)
            record_disabled(entry.metadata, disabled=hashes.disabled)
            register_adopted_rows(entry, config_dir)
            return
    raise KeboolaApiError(
        message=(
            f"Cannot create a row under {component_id}/{config_id} ({config_path}): the "
            f"directory is not tracked in the manifest and differs from that config on the "
            f"remote, so its baseline is unknown. Run 'kbagent sync pull' first."
        ),
        status_code=0,
        error_code=ErrorCode.PARENT_CONFIG_NOT_TRACKED,
    )


def _ambiguity_warning(
    component_id: str, path: str, placeholder: str, paths: list[str], what: str
) -> dict[str, Any]:
    return {
        "code": "PLACEHOLDER_AMBIGUOUS",
        "component_id": component_id,
        "path": path,
        "placeholder": placeholder,
        "message": (
            f"{len(paths)} new {what} carry the id {placeholder!r} "
            f"({', '.join(sorted(paths))}); none of them is linked by it. "
            "Give each its own id, or set the links by hand."
        ),
    }


def _plan_rows(
    service: SyncService,
    manifest: Manifest,
    changes: list[dict[str, Any]],
    target: CreateTarget,
    new_parent_ambiguity: dict[tuple[str, str], set[str]],
) -> list[dict[str, Any]]:
    """Decide, once and before any create, which new row dirs a placeholder maps to (Astra).

    A new row dir (no target identity yet) under a tracked config or a new
    config dir may carry a row id in its file. It is that row's placeholder,
    scoped to the parent, only when nothing under that parent owns it -- a
    row's current id or the ``created_from_id`` an earlier push recorded --
    and no other new dir under the parent carries it too. The decision is
    written into the change's ``source_row_id``, the one identity both the
    push's in-memory row map and the row's durable ``created_from_id`` read,
    so the two can never disagree.

    An ambiguous placeholder is recorded on the parent's entry
    (``ambiguous_row_placeholders``; a new parent's in *new_parent_ambiguity*
    until its create records it) and never mapped again while any row file
    of the parent carries it -- a partial push leaves one carrier, which
    must not become the row by default. Each push warns about it until the
    user removes the id from every row file. Returns the warnings.
    """
    warnings = _settle_recorded_ambiguity(service, manifest, target)
    blocked = {
        (e.component_id, f"id:{e.id}", str(p))
        for e in manifest.configurations
        if same_branch(manifest, e.branch_id, target.branch_id)
        for p in e.metadata.get(AMBIGUOUS_ROW_PLACEHOLDERS_KEY) or []
    }
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    owned: set[tuple[str, str, str]] = set()
    for change in changes:
        if not change.get("is_row") or change["change_type"] != "added" or change["config_id"]:
            continue
        component_id = change["component_id"]
        parent_id = change.get("parent_config_id", "")
        parent_path = change.get("parent_path", "")
        if parent_path and not parent_id:
            scope = f"path:{parent_path}"
            row_file = target.project_root / target.branch_path / parent_path / change["path"]
            data = service._read_config_file(row_file) or {}
            placeholder = str((data.get("_keboola") or {}).get("row_id") or "")
        else:
            scope = f"id:{parent_id}"
            placeholder = str(change.get("source_row_id") or "")
            entry = find_branch_entry(manifest, component_id, parent_id, target.branch_id)
            for row in entry.rows if entry is not None else []:
                owned.add((component_id, scope, row.id))
                source = (row.metadata or {}).get(CREATED_FROM_KEY)
                if source:
                    owned.add((component_id, scope, str(source)))
        change["source_row_id"] = ""
        if placeholder:
            groups.setdefault((component_id, scope, placeholder, parent_path), []).append(change)
    for (component_id, scope, placeholder, parent_path), group in groups.items():
        if (component_id, scope, placeholder) in owned | blocked:
            continue  # owned, or once ambiguous, under this parent: never claimed
        if len(group) == 1:
            group[0]["source_row_id"] = placeholder
            continue
        paths = [f"{parent_path or scope}/{c['path']}" for c in group]
        warnings.extend(
            _ambiguity_warning(component_id, path, placeholder, paths, "row folders")
            for path in paths
        )
        if parent_path:
            new_parent_ambiguity.setdefault((component_id, parent_path), set()).add(placeholder)
        else:
            entry = find_branch_entry(manifest, component_id, scope[3:], target.branch_id)
            if entry is not None:
                recorded = set(entry.metadata.get(AMBIGUOUS_ROW_PLACEHOLDERS_KEY) or [])
                entry.metadata[AMBIGUOUS_ROW_PLACEHOLDERS_KEY] = sorted(recorded | {placeholder})
    return warnings


def _settle_recorded_ambiguity(
    service: SyncService, manifest: Manifest, target: CreateTarget
) -> list[dict[str, Any]]:
    """Drop a recorded ambiguous row placeholder no row file carries; warn about the rest."""
    warnings: list[dict[str, Any]] = []
    for entry in manifest.configurations:
        recorded = entry.metadata.get(AMBIGUOUS_ROW_PLACEHOLDERS_KEY)
        if not recorded or not same_branch(manifest, entry.branch_id, target.branch_id):
            continue
        rows_dir = target.project_root / target.branch_path / entry.path / "rows"
        carried: dict[str, list[str]] = {}
        for row_dir in sorted(rows_dir.iterdir()) if rows_dir.is_dir() else []:
            data = service._read_config_file(row_dir) or {}
            row_id = str((data.get("_keboola") or {}).get("row_id") or "")
            carried.setdefault(row_id, []).append(f"{entry.path}/rows/{row_dir.name}")
        kept = sorted(str(p) for p in recorded if str(p) in carried)
        if kept:
            entry.metadata[AMBIGUOUS_ROW_PLACEHOLDERS_KEY] = kept
        else:
            entry.metadata.pop(AMBIGUOUS_ROW_PLACEHOLDERS_KEY, None)
        for placeholder in kept:
            warnings.extend(
                _ambiguity_warning(
                    entry.component_id, path, placeholder, carried[placeholder], "row folders"
                )
                for path in carried[placeholder]
            )
    return warnings
