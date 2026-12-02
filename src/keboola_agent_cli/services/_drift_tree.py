"""Working-tree operations of ``sync drift`` and ``sync reconcile`` (#1065).

Both commands act on SOME configs of a sync tree, while ``sync pull`` and
``sync push`` act on all of them. Instead of teaching pull and push a config
filter, they run on a scratch copy:

- :func:`copy_tree` copies a sync tree without ``.git`` and the lock.
- Drift: ``sync pull --theirs`` runs on a copy (the remote state of every
  config, as pull writes it), then :func:`apply_configs` moves the directories
  and manifest entries of ONE cascade's configs into the Drift PR's tree.
- Reconcile: :func:`reconcile_tree` builds a copy that holds ONLY the listed
  configs, each with its baseline set to the CURRENT remote state. ``sync diff``
  of that copy calls every difference a local change (``modified``), so
  ``sync push --force`` writes the base branch version over production with
  push's own encryption, row handling and ``If-Match`` precondition. Remote
  rows the base branch does not have are tracked with no local directory, so
  push deletes them; rows deleted in Keboola are untracked, so push re-creates
  them. A config disabled in Keboola whose file has no ``is_disabled`` key gets
  ``is_disabled: false`` in the copy, so push sends the enabled state.

The base checkout itself is never written by reconcile.
"""

from __future__ import annotations

import copy
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..constants import (
    CONFIG_FILENAME,
    CONFIG_HASH_VERSION,
    CONFIG_HASH_VERSION_KEY,
    FOLDER_METADATA_KEY,
    KEBOOLA_DIR_NAME,
)
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.config_format import api_config_to_local, api_row_to_local
from ..sync.diff_engine import config_hash
from ..sync.manifest import (
    Manifest,
    ManifestConfigRow,
    ManifestConfiguration,
    load_manifest,
    save_manifest,
)
from ._drift_model import split_key

LOCK_DIR = "lock"
# Row path of a remote-only row in a reconcile copy: no directory exists there,
# so the diff sees a tracked row deleted locally and push deletes it.
_REMOVED_ROW_DIR = "__kbagent_reconcile_absent__"


def copy_tree(source: Path, target: Path) -> None:
    """Copy a sync tree to ``target`` (which must not exist) without ``.git`` and the lock."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        skip = {".git"} & set(names)
        if Path(directory).name == KEBOOLA_DIR_NAME and LOCK_DIR in names:
            skip.add(LOCK_DIR)
        return skip

    shutil.copytree(source, target, ignore=ignore, symlinks=True)


def _production_entry(manifest: Manifest, key: str) -> ManifestConfiguration | None:
    component_id, config_id = split_key(key)
    return find_branch_entry(manifest, component_id, config_id, None)


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


@dataclass
class AppliedConfigs:
    """What :func:`apply_configs` wrote.

    Attributes:
        written: Keys whose remote state is now in the tree.
        removed: Keys removed from the tree (deleted in Keboola).
        skipped: ``{key, reason}`` for keys it could not write.
    """

    written: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def _nested(manifest: Manifest, path: str, tree: Path, skip: set[str]) -> set[Path]:
    """Directories of OTHER configs inside ``path`` (a transformation's ``variables``)."""
    prefix = f"{path.rstrip('/')}/"
    return {
        tree / c.path
        for c in manifest.configurations
        if c.path.startswith(prefix) and f"{c.component_id}/{c.id}" not in skip
    }


def _clear(directory: Path, keep: set[Path]) -> None:
    """Delete ``directory`` except the ``keep`` directories inside it (and their parents)."""
    if not directory.is_dir():
        return
    for child in directory.iterdir():
        if child in keep:
            continue
        if any(child in k.parents for k in keep):
            _clear(child, keep)
        elif child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    if not any(directory.iterdir()):
        directory.rmdir()


def copy_config_dir(source: Path, target: Path, skip: set[Path]) -> None:
    """Copy one config directory without the nested ``skip`` directories."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        return {name for name in names if Path(directory) / name in skip}

    shutil.copytree(source, target, ignore=ignore, symlinks=True, dirs_exist_ok=True)


def apply_configs(source_root: Path, target_root: Path, keys: list[str]) -> AppliedConfigs:
    """Copy the production state of ``keys`` from ``source_root`` into ``target_root``.

    ``source_root`` is a tree ``sync pull --theirs`` just wrote. For each key
    the target's directory and manifest entry are replaced by the source's; a
    key the source no longer tracks (deleted in Keboola) is removed from the
    target. Directories of other configs nested inside (a transformation's
    ``variables``) are left alone. A directory the target holds for ANOTHER
    config is never overwritten: that key is skipped.
    """
    source = load_manifest(source_root)
    target = load_manifest(target_root)
    source_tree = source_root / branch_tree_path(source, None)
    target_tree = target_root / branch_tree_path(target, None)
    result = AppliedConfigs()
    for key in keys:
        old = _production_entry(target, key)
        new = _production_entry(source, key)
        if new is not None:
            destination = target_tree / new.path
            taken = any(c is not old and c.path == new.path for c in target.configurations)
            if taken or not _inside(target_tree, destination):
                result.skipped.append({"config": key, "reason": f"path {new.path} is taken"})
                continue
        position = len(target.configurations)
        if old is not None:
            old_dir = target_tree / old.path
            if _inside(target_tree, old_dir):
                _clear(old_dir, _nested(target, old.path, target_tree, {key}))
            position = target.configurations.index(old)
            target.configurations.remove(old)
        if new is None:
            result.removed.append(key)
            continue
        destination = target_tree / new.path
        if destination.exists():
            _clear(destination, _nested(target, new.path, target_tree, {key}))
        copy_config_dir(
            source_tree / new.path, destination, _nested(source, new.path, source_tree, {key})
        )
        entry = copy.deepcopy(new)
        entry.branch_id = old.branch_id if old is not None else new.branch_id
        # In place of the old entry: the manifest diff of a Drift PR stays minimal.
        target.configurations.insert(position, entry)
        result.written.append(key)
    save_manifest(target_root, target)
    return result


def _remote_lookup(components: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    lookup: dict[str, dict[str, Any]] = {}
    for component in components:
        component_id = str(component.get("id", ""))
        for cfg in component.get("configurations", []) or []:
            lookup[f"{component_id}/{cfg.get('id', '')}"] = cfg
    return lookup


def remote_versions(components: list[dict[str, Any]]) -> dict[str, int | None]:
    """``component_id/config_id`` -> the configuration's current version in a listing."""
    out: dict[str, int | None] = {}
    for key, cfg in _remote_lookup(components).items():
        version = cfg.get("version")
        out[key] = version if isinstance(version, int) else None
    return out


def _enable_explicitly(config_file: Path) -> None:
    """Write ``is_disabled: false`` into a copy's file that has no ``is_disabled`` key."""
    data = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
    if isinstance(data, dict) and "is_disabled" not in data:
        data["is_disabled"] = False
        config_file.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )


def _rebaseline(metadata: dict[str, Any], remote_hash: str) -> dict[str, Any]:
    """Baseline = the remote state; no file hash, so the local files always count as edited."""
    kept = {k: v for k, v in metadata.items() if k == FOLDER_METADATA_KEY}
    kept["pull_config_hash"] = remote_hash
    kept[CONFIG_HASH_VERSION_KEY] = CONFIG_HASH_VERSION
    return kept


def reconcile_tree(
    project_root: Path,
    target_root: Path,
    keys: list[str],
    components: list[dict[str, Any]],
) -> list[str]:
    """Build a copy of ``project_root`` with only ``keys``, rebaselined to the remote.

    Args:
        project_root: The base branch checkout (read only).
        target_root: Where the copy goes (must not exist).
        keys: Configs to reconcile; each must be tracked in ``project_root``
            and exist in ``components``.
        components: The production listing (``list_components_with_configs``).

    Returns:
        The keys the copy holds.
    """
    manifest = load_manifest(project_root)
    tree = branch_tree_path(manifest, None)
    remote = _remote_lookup(components)
    target_root.mkdir(parents=True)
    copy_tree(project_root / KEBOOLA_DIR_NAME, target_root / KEBOOLA_DIR_NAME)
    entries: list[ManifestConfiguration] = []
    for key in keys:
        entry = _production_entry(manifest, key)
        cfg = remote.get(key)
        if entry is None or cfg is None:
            continue
        component_id, config_id = split_key(key)
        source_dir = project_root / tree / entry.path
        target_dir = target_root / tree / entry.path
        if not _inside(project_root / tree, source_dir) or not source_dir.is_dir():
            continue
        nested = _nested(manifest, entry.path, project_root / tree, set())
        copy_config_dir(source_dir, target_dir, nested)
        clone = copy.deepcopy(entry)
        clone.metadata = _rebaseline(
            entry.metadata, config_hash(api_config_to_local(component_id, cfg, config_id))
        )
        if cfg.get("isDisabled") and (target_dir / CONFIG_FILENAME).is_file():
            _enable_explicitly(target_dir / CONFIG_FILENAME)
        remote_rows = {str(r.get("id", "")): r for r in cfg.get("rows", []) or []}
        rows: list[ManifestConfigRow] = []
        for row in entry.rows:
            remote_row = remote_rows.pop(row.id, None)
            if remote_row is None:
                continue  # deleted in Keboola: untracked here, so push re-creates it
            row_clone = copy.deepcopy(row)
            row_clone.metadata = {
                "pull_config_hash": config_hash(api_row_to_local(remote_row, component_id))
            }
            row_file = target_dir / row.path / CONFIG_FILENAME
            if remote_row.get("isDisabled") and row_file.is_file():
                _enable_explicitly(row_file)
            rows.append(row_clone)
        for row_id, remote_row in remote_rows.items():
            rows.append(
                ManifestConfigRow(
                    id=row_id,
                    path=f"{_REMOVED_ROW_DIR}/{row_id}",
                    metadata={
                        "pull_config_hash": config_hash(api_row_to_local(remote_row, component_id))
                    },
                )
            )
        clone.rows = rows
        entries.append(clone)
    copied = load_manifest(target_root)
    copied.configurations = entries
    copied.pending_removals = []
    save_manifest(target_root, copied)
    return [f"{e.component_id}/{e.id}" for e in entries]
