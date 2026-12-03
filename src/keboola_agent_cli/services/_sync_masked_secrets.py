"""``sync push`` refuses a config whose ``#`` secret still holds the Drift PR mask (#1065).

``sync drift --open-pr`` replaces a plaintext ``#`` value pulled from production
with :data:`._drift_tree.MASK_PLACEHOLDER` so the secret is never committed.
Merging that Drift PR before the secret is set again would make push encrypt
and write the placeholder as the secret. Push therefore holds back every
change of such a config (the config and its rows) and reports one
``errors[]`` item per masked key; nothing is written for that config.
``sync validate`` (#1070) fails the same file in the PR check.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode
from ..sync.branch_scope import find_branch_entry
from ..sync.manifest import Manifest
from ._drift_tree import MASK_PLACEHOLDER
from ._sync_local_files import INVALID_CHANGE_TYPE

if TYPE_CHECKING:
    from ._sync_push_ops import PushPlan
    from .sync_service import SyncService


def _masked_keys(value: Any, path: str = "") -> list[str]:
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            if str(key).startswith("#") and item == MASK_PLACEHOLDER:
                found.append(child)
            else:
                found += _masked_keys(item, child)
        return found
    if isinstance(value, list):
        return [k for i, item in enumerate(value) for k in _masked_keys(item, f"{path}[{i}]")]
    return []


def _config_dir(change: dict[str, Any], manifest: Manifest, branch_id: int | None) -> str:
    """The directory (relative to its tree) of the config a change belongs to."""
    if not change.get("is_row"):
        return str(change.get("path") or "")
    parent_id = str(change.get("parent_config_id") or "")
    entry = find_branch_entry(manifest, str(change.get("component_id")), parent_id, branch_id)
    if entry is None and parent_id:
        entry = find_branch_entry(manifest, str(change.get("component_id")), parent_id, None)
    return entry.path if entry is not None else str(change.get("parent_path") or "")


def hold_masked_secrets(
    service: SyncService,
    manifest: Manifest,
    project_root: Path,
    branch_id: int | None,
    plan: PushPlan,
) -> list[dict[str, str]]:
    """Remove the changes of configs holding the mask from ``plan``; their ``errors[]`` items."""
    tree = project_root / service._resolve_source_branch_path(manifest, project_root, branch_id)
    by_dir: dict[str, list[dict[str, Any]]] = {}
    for change in plan.changes:
        if change.get("change_type") in ("added", "modified"):
            by_dir.setdefault(_config_dir(change, manifest, branch_id), []).append(change)
    errors: list[dict[str, str]] = []
    held: set[str] = set()
    for directory, changes in by_dir.items():
        if not directory:
            continue
        for file in sorted((tree / directory).rglob(CONFIG_FILENAME)):
            text = file.read_text(encoding="utf-8", errors="replace")
            if MASK_PLACEHOLDER not in text:
                continue
            try:
                keys = _masked_keys(yaml.safe_load(text)) or ["(unparsed)"]
            except yaml.YAMLError:
                keys = ["(unparsed)"]
            first = changes[0]
            config_id = str(first.get("parent_config_id") or first.get("config_id") or "")
            relative = file.relative_to(project_root).as_posix()
            held.add(directory)
            errors += [
                {
                    "change_type": INVALID_CHANGE_TYPE,
                    "component_id": str(first.get("component_id") or ""),
                    "config_id": config_id,
                    "path": relative,
                    "error_code": ErrorCode.SYNC_LOCAL_FILE_INVALID.value,
                    "message": (
                        f"{relative}: {key} holds the placeholder sync drift writes for a "
                        "plaintext secret. Nothing is pushed for this configuration. Set the "
                        "secret again as an encrypted value (in Keboola, then `sync pull`, or "
                        "with `kbagent encrypt values`) and commit it."
                    ),
                }
                for key in keys
            ]
    if held:
        keys = {_key(c) for d in held for c in by_dir[d]} - {""}
        plan.changes[:] = [
            c for c in plan.changes if _key(c) not in keys and not any(c in by_dir[d] for d in held)
        ]
    return errors


def _key(change: dict[str, Any]) -> str:
    """``component_id/config_id`` of the config a change belongs to ('' for a new config)."""
    config_id = change.get("parent_config_id") if change.get("is_row") else change.get("config_id")
    return f"{change.get('component_id')}/{config_id}" if config_id else ""
