"""The local side of ``sync diff``: the tracked configs and rows of one branch tree.

Moved out of ``SyncService.diff`` unchanged (file-size budget, #1065 b5): the
manifest entries in the tree are read from disk with their baselines, ready for
``compute_changeset`` / ``compute_row_changeset``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..sync.branch_scope import UNKNOWN_BASE_HASH, UNKNOWN_BASE_KEY
from ..sync.manifest import Manifest, ManifestConfiguration
from ._sync_baseline import effective_stored_hash
from ._sync_companions import (
    companion_conflict,
    companion_diagnostics,
    local_unchanged,
    merge_with_remote,
)
from ._sync_deletes import source_deletions, track_source_deletions
from ._sync_in_sync import force_write
from ._sync_untracked import UntrackedRows, component_change_problem

if TYPE_CHECKING:
    from .sync_service import SyncService


@dataclass
class TrackedConfigs:
    """The tracked configs of a tree as ``sync diff`` reads them.

    Attributes:
        local_configs: One entry per readable config (``compute_changeset`` input).
        file_unchanged: Key -> every file of the config matches its pull state.
        override_hashes: Key -> the hash used for the local side instead of one
            computed from the data (the stored API hash of an unchanged config).
        stored_hashes: Key -> the baseline hash.
        warnings: Companion diagnostics.
        relabelled: Configs whose ``_config.yml`` names another component.
    """

    local_configs: list[dict[str, Any]] = field(default_factory=list)
    file_unchanged: dict[str, bool] = field(default_factory=dict)
    override_hashes: dict[str, str] = field(default_factory=dict)
    stored_hashes: dict[str, str] = field(default_factory=dict)
    warnings: list[dict[str, str]] = field(default_factory=list)
    relabelled: list[str] = field(default_factory=list)


def read_tracked_configs(
    service: SyncService,
    entries: list[ManifestConfiguration],
    tree_dir: Path,
    held_paths: set[str],
    remote_configs: dict[str, dict[str, Any]],
    remote_raw: dict[str, Any],
) -> TrackedConfigs:
    """Read the in-tree manifest entries.

    For files unchanged since pull, the stored ``pull_config_hash`` is used
    directly (avoids a lossy code-extraction roundtrip); for locally modified
    files the code is merged back for a real comparison.
    """
    out = TrackedConfigs()
    for cfg in entries:
        config_dir = tree_dir / cfg.path
        key = f"{cfg.component_id}/{cfg.id}"
        # Baseline hash, leniently upgraded for entries written before the
        # script-shape change (issue #686). Strict for versioned entries.
        # Read before the file: a local delete is three-way too (D1).
        out.stored_hashes[key] = stored_cfg_hash = effective_stored_hash(
            cfg.metadata,
            component_id=cfg.component_id,
            config_id=cfg.id,
            raw_remote=remote_raw.get(key),
            remote_local=remote_configs.get(key),
        )
        held = cfg.path in held_paths
        local_data = None if held else service._read_config_file(config_dir)
        if local_data is None:
            continue
        problem = component_change_problem(cfg.component_id, local_data, cfg.path)
        if problem:
            out.relabelled.append(problem)
        out.warnings += companion_diagnostics(config_dir, cfg.component_id, cfg.path, local_data)

        # Check if ANY file of this config changed since pull: _config.yml
        # and the companion set -- a new, deleted or edited companion (D2).
        is_unchanged = local_unchanged(service, config_dir, cfg.component_id, cfg.metadata)
        out.file_unchanged[key] = is_unchanged

        # A companion pull kept although the remote cleared it: no
        # baseline says which side is right, so a difference is a conflict.
        if companion_conflict(config_dir, cfg.metadata):
            stored_cfg_hash = UNKNOWN_BASE_HASH
        out.stored_hashes[key] = stored_cfg_hash

        if is_unchanged and stored_cfg_hash:
            # All files match pull state -- use stored API hash
            out.override_hashes[key] = stored_cfg_hash
        # Always merge for local_data (needed for deep_diff details)
        merge_with_remote(cfg.component_id, local_data, config_dir, remote_configs.get(key))
        force_write(out.override_hashes, key, cfg.metadata, local_data, remote_configs)

        out.local_configs.append(
            {
                "component_id": cfg.component_id,
                "config_id": cfg.id,
                "config_name": local_data.get("name", ""),
                "path": cfg.path,
                "data": local_data,
            }
        )
    return out


def add_tracked_rows(
    service: SyncService,
    rows: UntrackedRows,
    entries: list[ManifestConfiguration],
    manifest: Manifest,
    branch_id: int | None,
    tree_dir: Path,
    promote: bool,
    remote_rows: dict[str, dict[str, Any]],
    override_hashes: dict[str, str],
) -> None:
    """Add the rows of the in-tree manifest entries to *rows* (local rows, keys, bases).

    *entries* (``scope.in_tree``) already drops never-fetched parents (whose rows
    were never materialized either, so tracking them would plan remote row
    deletes -- issue #472) and parents tracked on another branch's tree (whose
    rows belong to that branch -- issue #649). *promote*: the tree is not the
    target branch's own (D7).
    """
    for cfg in entries:
        parent_dir = tree_dir / cfg.path
        if promote:
            deleted = source_deletions(manifest, cfg, branch_id)
            track_source_deletions(
                deleted, cfg, remote_rows, rows.tracked_row_keys, rows.base_hashes
            )
        for row in cfg.rows:
            row_key = f"{cfg.component_id}/{cfg.id}/rows/{row.id}"
            rows.tracked_row_keys.add(row_key)
            # The base first: a local delete of an unknown-base row must be
            # a conflict too, never a DELETE (D22).
            pch = row.metadata.get("pull_config_hash") if row.metadata else ""
            if pch:
                rows.base_hashes[row_key] = pch
            elif row.metadata.get(UNKNOWN_BASE_KEY):
                rows.base_hashes[row_key] = UNKNOWN_BASE_HASH  # D22: a difference conflicts
            row_dir = parent_dir / row.path
            row_local = service._read_config_file(row_dir)
            if row_local is None:
                # File missing -> "deleted" detected via tracked_row_keys.
                continue
            force_write(override_hashes, row_key, row.metadata, row_local, remote_rows)
            rows.local_rows.append(
                {
                    "component_id": cfg.component_id,
                    "parent_config_id": cfg.id,
                    "row_id": row.id,
                    "row_name": row_local.get("name", ""),
                    "path": row.path,
                    "data": row_local,
                }
            )
