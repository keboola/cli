"""Pure helpers for the ``sync clone`` composite (#426).

A clone copies a *reference* synced project tree into a fresh target, applies
declarative overrides, and re-points the manifest so a subsequent ``sync push``
CREATEs everything fresh in the target project. Cloning into a **fresh** target
project needs no id surgery: the reference's config ids do not exist in the
target remote, so the diff classifies every config as ``added`` and the push
assigns new ULIDs -- and because ``created_id_map`` is keyed by the reference id
(the manifest entry's id before writeback), push remaps the links between the
configs reference->ULID automatically: Phase C the transformation variables and
shared-code links, Phase D the flow and orchestrator task ``configId``s (and
``configRowIds``) and the schedule targets.

These functions are deliberately side-effecting but **pure of API calls**: they
only touch the on-disk tree + the in-memory manifest, so they are unit-testable
without a client. ``SyncService.clone_project`` orchestrates them and drives the
diff/push.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME, KEBOOLA_DIR_NAME, SNAPSHOTS_DIR_NAME
from .dir_lock import LOCK_DIR

# Duplicated here (not imported from sync_service) to avoid a circular import --
# clone.py is imported *by* sync_service.
VARIABLES_COMPONENT_ID = "keboola.variables"

# Default branch dir name when a config's branch is not listed in the manifest
# (non-git-branching projects pull a single "main/" tree).
_DEFAULT_BRANCH_DIR = "main"


def branch_path_map(manifest: Any) -> dict[int, str]:
    """Map ``branch_id -> on-disk branch dir name`` from the manifest branches."""
    return {b.id: b.path for b in manifest.branches}


def _read_yaml(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.write_text(
        yaml.dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8",
    )


def is_fresh_target(target_dir: Path) -> bool:
    """True iff *target_dir* does not exist, is empty, or holds nothing but its sync lock (L5).

    Clone takes the target's directory lock before it copies, and the lock
    lives in ``.keboola/lock/`` -- so a target that holds only that folder is
    still a fresh one, like an empty one (#827 round 2).
    """
    if not target_dir.is_dir():
        return not target_dir.exists()
    if not any(target_dir.iterdir()):
        return True
    keboola = target_dir / KEBOOLA_DIR_NAME
    if not keboola.is_dir():
        return False
    return [p.name for p in target_dir.iterdir()] == [KEBOOLA_DIR_NAME] and [
        p.name for p in keboola.iterdir()
    ] == [LOCK_DIR]


def copy_reference_tree(source_dir: Path, target_dir: Path) -> None:
    """Copy a reference project tree to a fresh target dir (incl. code files).

    The source's lock folder and its ``snapshots/`` snapshots are never copied,
    and the target's own lock (its clone holds it) is never replaced.

    Raises:
        FileExistsError: if ``target_dir`` holds anything but its lock (the
            caller decides whether an existing target means "already cloned,
            just push").
    """
    if not is_fresh_target(target_dir):
        raise FileExistsError(f"Target directory already exists: {target_dir}")
    source_root = source_dir.resolve()
    source_keboola = (source_dir / KEBOOLA_DIR_NAME).resolve()

    def skip(directory: str, names: list[str]) -> list[str]:
        here = Path(directory).resolve()
        if here == source_keboola:
            return [LOCK_DIR]
        # The source's ``snapshots/`` snapshots (#1065) describe the SOURCE
        # project's triggers, notifications and tokens; the target's own pull
        # writes its own, so they are never copied.
        if here == source_root and SNAPSHOTS_DIR_NAME in names:
            return [SNAPSHOTS_DIR_NAME]
        return []

    shutil.copytree(source_dir, target_dir, ignore=skip, dirs_exist_ok=True)
    # copytree copies the source's modes too: a read-only reference (a shared
    # copy this user cannot write) would give a clone that the push after the
    # copy cannot write. The clone is this user's own tree, so it gets the
    # owner's write bit back (on Windows this clears the read-only attribute).
    _make_owner_writable(target_dir)


def _make_owner_writable(root: Path) -> None:
    """Add the owner write bit to *root* and everything under it."""
    paths = [root]
    for folder, dirs, files in os.walk(root):
        paths.extend(Path(folder, name) for name in (*dirs, *files))
    for path in paths:
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        if not mode & stat.S_IWUSR:
            path.chmod(stat.S_IMODE(mode) | stat.S_IWUSR)


def repoint_manifest_project(
    manifest: Any,
    *,
    project_id: int,
    api_host: str,
    default_branch_id: int | None = None,
) -> None:
    """Re-point the manifest's project block at the clone's target project.

    When ``default_branch_id`` is given, the production branch id (the first
    manifest branch, which ``_resolve_branch_id`` uses as its fallback) is
    re-pointed onto the target project's default branch too. The copied
    manifest otherwise keeps the SOURCE project's branch id, which does not
    exist in the target; a fresh clone with no explicit ``--branch`` then
    resolves that stale id and diff/push fail with
    ``Branch id "..." does not exists`` (CLI-5).
    """
    manifest.project.id = project_id
    manifest.project.api_host = api_host
    if default_branch_id is not None and manifest.branches:
        manifest.branches[0].id = default_branch_id


def repoint_default_branch_configs(
    manifest: Any, *, source_default_branch_id: int | None, new_branch_id: int
) -> None:
    """Move source-default-branch configs onto the branch push resolves.

    Only configs that lived on the source's own default branch are re-pointed;
    dev-branch entries keep their branch id so their tree still resolves. Push
    matches a create placeholder on ``(branch_id, component_id, path)`` and
    resolves the target branch to ``new_branch_id``. Without this the match
    fails, a duplicate entry with no ``KBC.*`` metadata is appended, and the
    config folder (and other ``KBC.*`` manifest metadata) never reaches the
    target (CLI-9). ``new_branch_id`` must be what ``_resolve_branch_id`` returns for
    the target, normalized to ``0`` for production (``None``), so the writeback
    ``branch_id or 0`` comparison matches.
    """
    for cfg in manifest.configurations:
        if cfg.branch_id == source_default_branch_id:
            cfg.branch_id = new_branch_id


def drop_source_pull_marks(manifest: Any) -> None:
    """Drop the ``pull_hash`` the copied entries carry from the SOURCE project.

    ``pull_hash`` marks an entry as fetched from the remote it now points at.
    After the re-point it would claim that for the target, where none of these
    configs exists, and the diff would report each one as deleted on the
    target instead of new (``remote_deleted``, issue #792 H). The rows carry
    their own. Push stamps a fresh ``pull_hash`` when it creates each one.
    """
    for cfg in manifest.configurations:
        cfg.metadata.pop("pull_hash", None)
        for row in cfg.rows:
            if row.metadata:
                row.metadata.pop("pull_hash", None)


def _default_branch_dir(manifest: Any) -> str:
    """On-disk tree for an unregistered branch id -- the default branch's dir.

    Mirrors ``branch_scope.branch_tree_path``'s fallback (``branches[0].path``),
    NOT a hardcoded literal, so a non-``main`` default-branch dir (git-branching
    names it after the git default branch) still resolves correctly.
    """
    return manifest.branches[0].path if manifest.branches else _DEFAULT_BRANCH_DIR


def _config_dir(
    target_dir: Path, branch_map: dict[int, str], branch_id: int, path: str, default_dir: str
) -> Path:
    return target_dir / branch_map.get(branch_id, default_dir) / path


def _remap_bucket_in_table_id(table_id: Any, bucket_map: dict[str, str]) -> Any:
    """Rewrite the bucket prefix of a storage table id via ``bucket_map``.

    A table id is ``<stage>.<bucket>.<table>`` whose bucket id is
    ``<stage>.<bucket>``. A bucket-level reference (``in.c-foo``) is mapped
    whole; a table reference (``in.c-foo.users``) has only its bucket prefix
    swapped. Unmatched / non-string values pass through unchanged.
    """
    if not isinstance(table_id, str):
        return table_id
    for old, new in bucket_map.items():
        if table_id == old:
            return new
        if table_id.startswith(old + "."):
            return new + table_id[len(old) :]
    return table_id


def _rewrite_buckets_in_config(config_dir: Path, bucket_map: dict[str, str]) -> int:
    config_file = config_dir / CONFIG_FILENAME
    if not config_file.exists():
        return 0
    data = _read_yaml(config_file)
    rewrites = 0
    for section, key in (("input", "source"), ("output", "destination")):
        mapping = data.get(section)
        if not isinstance(mapping, dict):
            continue
        for table in mapping.get("tables") or []:
            if not isinstance(table, dict) or key not in table:
                continue
            new_value = _remap_bucket_in_table_id(table[key], bucket_map)
            if new_value != table[key]:
                table[key] = new_value
                rewrites += 1
    if rewrites:
        _write_yaml(config_file, data)
    return rewrites


def apply_bucket_map(target_dir: Path, manifest: Any, bucket_map: dict[str, str]) -> int:
    """Rewrite bucket ids in every config's storage input/output mappings.

    Returns the number of table references rewritten. A no-op when
    ``bucket_map`` is empty.
    """
    if not bucket_map:
        return 0
    branch_map = branch_path_map(manifest)
    default_dir = _default_branch_dir(manifest)
    rewrites = 0
    for cfg in manifest.configurations:
        rewrites += _rewrite_buckets_in_config(
            _config_dir(target_dir, branch_map, cfg.branch_id, cfg.path, default_dir), bucket_map
        )
        for row in cfg.rows:
            rewrites += _rewrite_buckets_in_config(
                _config_dir(target_dir, branch_map, cfg.branch_id, row.path, default_dir),
                bucket_map,
            )
    return rewrites


def _override_values_in_row(row_dir: Path, variable_values: dict[str, str]) -> int:
    config_file = row_dir / CONFIG_FILENAME
    if not config_file.exists():
        return 0
    data = _read_yaml(config_file)
    # keboola.variables rows hoist their ``values`` array to the YAML top level.
    values = data.get("values")
    if not isinstance(values, list):
        return 0
    overridden = 0
    for item in values:
        if isinstance(item, dict) and item.get("name") in variable_values:
            new_value = str(variable_values[item["name"]])
            if item.get("value") != new_value:
                item["value"] = new_value
                overridden += 1
    if overridden:
        _write_yaml(config_file, data)
    return overridden


def apply_variable_values(target_dir: Path, manifest: Any, variable_values: dict[str, str]) -> int:
    """Override ``keboola.variables`` row values by variable name.

    Returns the number of values overridden. A no-op when ``variable_values``
    is empty. Values are written as strings (the Keboola variables contract).
    """
    if not variable_values:
        return 0
    branch_map = branch_path_map(manifest)
    default_dir = _default_branch_dir(manifest)
    overridden = 0
    for cfg in manifest.configurations:
        if cfg.component_id != VARIABLES_COMPONENT_ID:
            continue
        for row in cfg.rows:
            overridden += _override_values_in_row(
                _config_dir(target_dir, branch_map, cfg.branch_id, row.path, default_dir),
                variable_values,
            )
    return overridden


def apply_instance_rename(target_dir: Path, manifest: Any, renames: dict[str, str]) -> int:
    """Rename config-path prefixes on disk and in the manifest.

    ``renames`` maps an old path prefix to a new one (e.g.
    ``{"extractor/keboola.ex-http/Acme": "extractor/keboola.ex-http/Globex"}``).
    For every config (and its rows) whose manifest ``path`` equals the prefix or
    starts with ``prefix + "/"``, the on-disk subtree is moved once and the
    manifest paths are rewritten. Returns the number of configs whose path
    changed. A no-op when ``renames`` is empty.
    """
    if not renames:
        return 0
    branch_map = branch_path_map(manifest)
    default_dir = _default_branch_dir(manifest)
    moved: set[tuple[str, str]] = set()
    renamed = 0
    for old, new in renames.items():
        for cfg in manifest.configurations:
            if not (cfg.path == old or cfg.path.startswith(old + "/")):
                continue
            branch_dir = branch_map.get(cfg.branch_id, default_dir)
            move_key = (branch_dir, old)
            if move_key not in moved:
                src = target_dir / branch_dir / old
                dst = target_dir / branch_dir / new
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                moved.add(move_key)
            cfg.path = new + cfg.path[len(old) :]
            for row in cfg.rows:
                if row.path == old or row.path.startswith(old + "/"):
                    row.path = new + row.path[len(old) :]
            renamed += 1
    return renamed
