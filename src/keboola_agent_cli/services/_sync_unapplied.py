"""Local changes a PR-mode apply did not bring to Keboola (#1065).

``sync push`` leaves some local changes out without failing: it lists them
(``skipped``, ``orphaned``, a warning) or does not see them at all. In a
PR-mode tree a push to production is the apply of a reviewed merge, and an
apply is never green when a merged change did not reach Keboola. So there
:func:`unapplied_errors` turns each of them into an ``errors[]`` item. Any
other push keeps its behavior.

Left out on purpose (the apply stays green): a deletion that waits for
``--force`` (the workflow lists it), a change made in Keboola only (drift),
a component in ``ignoredComponents``, and files that are no configuration.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode
from ..sync.branch_scope import (
    REASON_STALE_TREE,
    find_branch_entry,
    is_production,
    pending_removal_paths,
)
from ..sync.diff_engine import ConfigChange
from ..sync.manifest import Manifest, ManifestConfiguration, under_pending
from ._sync_companions import (
    COMPANION_UNREADABLE_CODE,
    DESCRIPTION_SHADOWED_CODE,
    config_locally_modified,
)
from ._sync_diff_report import DiffSides
from ._sync_local_files import INVALID_CHANGE_TYPE, LOCAL_FILE_INVALID_CODE
from ._sync_push_ops import PushPlan
from ._sync_secret_edits import secret_pairs
from ._sync_workspace import effective_ignored_components

if TYPE_CHECKING:
    from .sync_service import SyncService

# ``change_type`` of the errors[] items (none of them is a refused create).
HELD_CONFLICT = "conflict"
HELD_REMOTE_DELETED = "remote_deleted"
HELD_SECRET = "secret_edit"
HELD_TYPES = frozenset({HELD_CONFLICT, HELD_REMOTE_DELETED, HELD_SECRET})

# ``sync diff`` result key: edits of encrypted values it cannot put into ``changes``.
SECRET_EDITS_KEY = "secret_edits"

# A config changed on both sides never goes into a Drift PR (`sync drift` calls it
# DRIFT_CONFLICT), so the two ways out are the two commands below.
CONFLICT_HINT = "Changed in Keboola after review, so this merged change was not applied."


def conflict_way_out(component_id: str, config_id: str) -> str:
    """The two ways out of a conflict, with the config's real ids (#1065 b5 D4)."""
    return (
        f"To keep git's version, run `kbagent sync reconcile --component-id {component_id} "
        f"--config-id {config_id}` on an up-to-date checkout of the base branch (it overwrites "
        "the change made in Keboola). To keep Keboola's version, revert the merged change in a "
        "pull request; the next Drift PR then brings Keboola's version, and you can change it "
        "again."
    )


def conflict_hint(component_id: str, config_id: str) -> str:
    """What an apply says about a merged change it held back as a conflict."""
    return f"{CONFLICT_HINT} {conflict_way_out(component_id, config_id)}"


def owner_ids(change: dict[str, Any]) -> tuple[str, str]:
    """``(component_id, config_id)`` of the configuration a change or error item is about."""
    config_id = change.get("parent_config_id") if change.get("is_row") else change.get("config_id")
    return str(change.get("component_id") or ""), str(config_id or "")


def unapplied_errors(
    service: SyncService,
    plan: PushPlan,
    diff_result: dict[str, Any],
    manifest: Manifest,
    project_root: Path,
    branch_id: int | None,
) -> list[dict[str, Any]]:
    """Report held conflicts on any PR-mode target, plus production-only checks."""
    if not manifest.pr_mode:
        return []
    if not is_production(manifest, branch_id):
        return [
            _held(
                change,
                HELD_CONFLICT,
                f"{_label(change)} was not applied to dev branch {branch_id}. "
                "Save the local edit, inspect the remote version and reapply on a fresh baseline.",
            )
            for change in plan.skipped
            if change.get("change_type") == "conflict"
        ]
    tree = service._resolve_source_branch_path(manifest, project_root, branch_id)
    items: list[dict[str, Any]] = []
    for change in plan.skipped:
        if change.get("change_type") == "conflict":
            items.append(_held(change, HELD_CONFLICT, _conflict_message(change)))
        elif change.get("change_type") == "remote_deleted" and _edited(
            service, change, manifest, project_root / tree, branch_id
        ):
            items.append(_held(change, HELD_REMOTE_DELETED, _deleted_message(change, plan.skipped)))
    items += secret_edit_errors(diff_result)
    for orphan in diff_result.get("orphaned") or []:
        if orphan.get("reason") == REASON_STALE_TREE:
            items.append(_invalid(orphan, f"{tree}/{orphan['path']}", str(orphan.get("hint"))))
    for warning in diff_result.get("companion_warnings") or []:
        if warning.get("code") in (COMPANION_UNREADABLE_CODE, DESCRIPTION_SHADOWED_CODE):
            items.append(_invalid(warning, f"{tree}/{warning['path']}", warning["message"]))
    for path in unread_config_files(manifest, project_root / tree, tree):
        items.append(
            _invalid(
                {},
                f"{tree}/{path}",
                "push does not read it: a folder under rows/ must be <config>/rows/<row>, and "
                "<config> must be a configuration. Move or delete it.",
            )
        )
    return items


# --------------------------------------------------------------------------- #
# The items
# --------------------------------------------------------------------------- #


def _label(change: dict[str, Any]) -> str:
    owner = change.get("parent_config_id") if change.get("is_row") else ""
    parts = (change.get("component_id"), owner, change.get("config_id") or change.get("path"))
    return "/".join(str(part) for part in parts if part)


def _held(change: dict[str, Any], change_type: str, message: str) -> dict[str, Any]:
    item = {
        key: change[key]
        for key in ("component_id", "config_id", "parent_config_id", "is_row", "path")
        if key in change
    }
    return item | {
        "change_type": change_type,
        "error_code": ErrorCode.SYNC_CONFLICT.value,
        "message": message,
    }


def _invalid(record: dict[str, Any], path: str, why: str) -> dict[str, Any]:
    return {
        "change_type": INVALID_CHANGE_TYPE,
        "component_id": str(record.get("component_id") or "unknown"),
        "config_id": str(record.get("config_id") or ""),
        "path": path,
        "error_code": LOCAL_FILE_INVALID_CODE,
        "message": f"{path} was not applied: {why}",
    }


def _conflict_message(change: dict[str, Any]) -> str:
    """Why a conflict was held back: its own reason, or the edit on both sides."""
    detail = str((change.get("details") or [""])[0])
    own_reason = (
        change.get("refused_delete")
        or change.get("ambiguous_move")
        or change.get("identity_conflict")
        or (change.get("is_row") and detail.startswith("row id "))
    )
    if own_reason:
        return f"{_label(change)} was not applied: {detail}"
    return f"{_label(change)} was not applied. {conflict_hint(*owner_ids(change))}"


def _deleted_message(change: dict[str, Any], skipped: list[dict[str, Any]]) -> str:
    component_id = change.get("component_id")
    config_id = change.get("parent_config_id") if change.get("is_row") else change.get("config_id")
    parent_gone = any(
        c.get("change_type") == "remote_deleted"
        and not c.get("is_row")
        and (c.get("component_id"), c.get("config_id")) == (component_id, config_id)
        for c in skipped
    )
    keep = (
        f"restore the configuration (`kbagent config restore --component-id {component_id} "
        f"--config-id {config_id}`) and run the apply again"
        if parent_gone
        else "add it in a pull request as a new row (a new folder, without row_id in its "
        "_config.yml): a deleted row cannot be restored"
    )
    return (
        f"{_label(change)} was not applied: "
        f"{'its configuration' if change.get('is_row') and parent_gone else 'it'} was deleted in "
        f"Keboola after review. To keep it, {keep}. To accept the deletion, merge the Drift PR "
        "that removes it."
    )


def secret_edit_errors(diff_result: dict[str, Any]) -> list[dict[str, Any]]:
    """One ``errors[]`` item per edit of only an encrypted value that push holds back.

    ``sync plan`` reports them too, so the pull request check is red before
    the apply would be.
    """
    return [
        _held(edit, HELD_SECRET, _secret_message(edit))
        for edit in diff_result.get(SECRET_EDITS_KEY) or []
    ]


def _secret_message(edit: dict[str, Any]) -> str:
    component_id, config_id = owner_ids(edit)
    return (
        f"{_label(edit)} was not applied: only an encrypted value differs from Keboola "
        f"({', '.join(edit['keys'])}), and Keboola's value is not the one this file had at the "
        "last pull or push (it was changed in Keboola too, for example rotated in the UI), or "
        "the file changed in other ways as well. To use git's value, change something else in "
        "the same file too (its description, for example) in a pull request: push then sends "
        "the whole file; or, when Keboola's value was changed there, run `kbagent sync reconcile "
        f"--component-id {component_id} --config-id {config_id}` on an up-to-date checkout of "
        "the base branch (it overwrites Keboola's value with git's). To use Keboola's value, "
        "copy it from Keboola into the file."
    )


def _edited(
    service: SyncService,
    change: dict[str, Any],
    manifest: Manifest,
    tree_dir: Path,
    branch_id: int | None,
) -> bool:
    """True when the files of a config or row deleted in Keboola differ from its baseline.

    Compared by the bytes recorded at the last pull or push. Without a
    baseline (a new row, a file never pulled) the local side counts as edited.
    """
    owner = change.get("parent_config_id") if change.get("is_row") else change.get("config_id")
    entry = find_branch_entry(manifest, str(change.get("component_id")), str(owner), branch_id)
    if entry is None:
        return True
    if not change.get("is_row"):
        return not entry.metadata.get("pull_hash") or config_locally_modified(
            service, tree_dir / entry.path, entry.component_id, entry.metadata
        )
    path = str(change.get("path") or "")
    row = next((r for r in entry.rows if r.path == path), None)
    return row is None or _file_edited(service, tree_dir / entry.path / path, row.metadata)


def _file_edited(service: SyncService, folder: Path, metadata: dict[str, Any]) -> bool:
    baseline = metadata.get("pull_hash")
    return not baseline or service._file_hash(folder / CONFIG_FILENAME) != baseline


# --------------------------------------------------------------------------- #
# Files push never reads
# --------------------------------------------------------------------------- #


def unread_config_files(manifest: Manifest, tree_dir: Path, tree: str) -> list[str]:
    """The ``_config.yml`` folders under a ``rows`` folder that no config owns, relative to *tree*.

    Diff finds new configurations everywhere but under ``rows/`` and new rows
    only under a configuration. A folder that is neither is never read.
    """
    if not tree_dir.is_dir():
        return []
    ignored = effective_ignored_components(manifest)
    pending = pending_removal_paths(manifest, tree)
    configs = {entry.path for entry in manifest.configurations}
    rows = {f"{entry.path}/{row.path}" for entry in manifest.configurations for row in entry.rows}
    unread: list[str] = []
    for config_file in sorted(tree_dir.rglob(CONFIG_FILENAME)):
        parts = config_file.parent.relative_to(tree_dir).parts
        path = "/".join(parts)
        if "rows" not in parts or path in configs or path in rows:
            continue
        if under_pending(path, pending) or any(part in ignored for part in parts):
            continue
        owner = parts[:-2] if len(parts) >= 3 and parts[-2] == "rows" else ()
        if "/".join(owner) in configs:
            continue  # a new row of a tracked configuration
        if (
            owner
            and "rows" not in owner
            and (tree_dir.joinpath(*owner) / CONFIG_FILENAME).is_file()
        ):
            continue  # a row of a new configuration
        unread.append(path)
    return unread


# --------------------------------------------------------------------------- #
# Edits of encrypted values (for ``sync diff``)
# --------------------------------------------------------------------------- #


def note_secret_edits(
    report: dict[str, Any],
    service: SyncService,
    manifest: Manifest,
    tree_dir: Path,
    entries: list[ManifestConfiguration],
    changes: list[ConfigChange],
    sides: DiffSides,
) -> None:
    """Add ``secret_edits`` to a ``sync diff`` *report* of a PR-mode tree.

    Diff compares every encrypted value as one placeholder (a value encrypted
    twice never has the same ciphertext), so an edit of only an encrypted
    value is in no change and push would skip it without a word. It is listed
    when the file differs from its baseline and an encrypted value differs
    from the one in Keboola. A config or row push sends anyway is left out,
    an edit proven to be git's too (``_sync_secret_edits``: it is a
    ``modified`` change by now), so what is listed is the edit whose side is
    not known.
    """
    if not manifest.pr_mode:
        return
    sent = {
        (c.is_row, c.component_id, c.parent_config_id if c.is_row else "", c.config_id)
        for c in changes
        if c.change_type in ("modified", "conflict", "remote_deleted")
    }
    by_key = {(e.component_id, e.id): e for e in entries}
    edits: list[dict[str, Any]] = []
    for item in sides.local_configs:
        component_id, config_id = item["component_id"], item["config_id"]
        entry = by_key.get((component_id, config_id))
        remote = sides.remote_configs.get(f"{component_id}/{config_id}")
        if entry is None or remote is None or (False, component_id, "", config_id) in sent:
            continue
        keys = _changed_secrets(item["data"], remote)
        if keys and config_locally_modified(
            service, tree_dir / entry.path, component_id, entry.metadata
        ):
            edits.append(
                {"component_id": component_id, "config_id": config_id, "path": entry.path}
                | {"keys": keys}
            )
    for item in sides.local_rows:
        component_id, parent = item["component_id"], item.get("parent_config_id", "")
        row_id = item.get("row_id", "")
        entry = by_key.get((component_id, parent))
        remote = sides.remote_rows.get(f"{component_id}/{parent}/rows/{row_id}")
        if entry is None or remote is None or (True, component_id, parent, row_id) in sent:
            continue
        keys = _changed_secrets(item["data"], remote)
        row = next((r for r in entry.rows if r.id == row_id), None)
        if (
            keys
            and row is not None
            and row.metadata.get("pull_hash")
            and _file_edited(service, tree_dir / entry.path / row.path, row.metadata)
        ):
            edits.append(
                {"component_id": component_id, "config_id": row_id, "path": row.path}
                | {"is_row": True, "parent_config_id": parent, "keys": keys}
            )
    if edits:
        report[SECRET_EDITS_KEY] = edits


def _changed_secrets(local: Any, remote: Any) -> list[str]:
    """Key paths whose values are both encrypted and differ (never the values)."""
    return [path for path, _local, _remote in secret_pairs(local, remote)]
