"""The configurations of one synced branch tree, read from disk only.

Shared by ``sync validate`` and ``sync plan`` (#1065). Both need the configs
``sync diff`` / ``sync push`` read -- the in-tree manifest entries plus the
untracked ``_config.yml`` directories of the same tree -- without a network
call, so ``sync validate --offline`` works with no token at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import CONFIG_FILENAME
from ..sync.branch_scope import entry_tree, pending_removal_paths, promoted_from
from ..sync.manifest import Manifest, ManifestConfiguration, under_pending
from . import _sync_workspace as sql_workspaces
from ._sync_companions import local_unchanged

if TYPE_CHECKING:
    from .sync_service import SyncService

ROWS_DIR = "rows"
# The component of a config dir that neither the manifest nor its footer names.
UNKNOWN_COMPONENT = "unknown"


@dataclass(frozen=True)
class TreeConfig:
    """One configuration directory of the tree.

    Attributes:
        component_id: The component (``unknown`` when neither the manifest nor
            the file's ``_keboola`` footer names it).
        config_id: The configuration ID; empty for a new config with no ID yet.
        path: The config dir, relative to the branch dir.
        config_dir: The absolute config dir.
        entry: Its manifest entry; ``None`` for an untracked directory.
    """

    component_id: str
    config_id: str
    path: str
    config_dir: Path
    entry: ManifestConfiguration | None = None

    @property
    def key(self) -> str:
        """``component/config`` (the path stands in for a config with no ID)."""
        return f"{self.component_id}/{self.config_id or self.path}"


@dataclass
class LocalTree:
    """The configs of one branch tree.

    Attributes:
        branch_path: The branch dir, relative to the project root.
        configs: The config dirs that have a ``_config.yml``.
        deleted: Manifest entries of this tree whose ``_config.yml`` is gone
            (a local delete that ``sync push --force`` would send).
        entries: The in-tree manifest entries, for :func:`check_local_files`.
    """

    branch_path: str
    configs: list[TreeConfig] = field(default_factory=list)
    deleted: list[ManifestConfiguration] = field(default_factory=list)
    entries: list[ManifestConfiguration] = field(default_factory=list)

    def ids(self) -> set[tuple[str, str]]:
        """``(component_id, config_id)`` of every config present in the tree."""
        return {(c.component_id, c.config_id) for c in self.configs if c.config_id}


def read_local_tree(
    service: SyncService, manifest: Manifest, project_root: Path, branch_path: str
) -> LocalTree:
    """Collect the configs of *branch_path*: in-tree entries, then untracked dirs.

    Ignored components and directories a pull has not finished deleting are
    left out, exactly as ``sync diff`` leaves them out.
    """
    tree = LocalTree(branch_path=branch_path)
    ignored = sql_workspaces.effective_ignored_components(manifest)
    pending = pending_removal_paths(manifest, branch_path)
    branch_dir = project_root / branch_path
    seen: set[str] = set()
    # A promote entry shares its source entry's directory: read it once.
    ordered = sorted(manifest.configurations, key=lambda c: promoted_from(c) is not None)
    for cfg in ordered:
        if entry_tree(manifest, cfg) != branch_path or cfg.component_id in ignored:
            continue
        if not cfg.path or cfg.path in seen or under_pending(cfg.path, pending):
            continue
        seen.add(cfg.path)
        tree.entries.append(cfg)
        config_dir = branch_dir / cfg.path
        if not (config_dir / CONFIG_FILENAME).is_file():
            # Never fetched (no pull_hash) is not a delete (issue #472).
            if cfg.metadata.get("pull_hash"):
                tree.deleted.append(cfg)
            continue
        tree.configs.append(TreeConfig(cfg.component_id, cfg.id, cfg.path, config_dir, cfg))
    for added in service._find_untracked_configs(
        project_root, manifest, only_branch_path=branch_path
    ):
        path = added["path"]
        if path in seen or added.get("component_id") in ignored:
            continue
        seen.add(path)
        tree.configs.append(
            TreeConfig(
                str(added.get("component_id") or UNKNOWN_COMPONENT),
                str(added.get("config_id") or ""),
                path,
                branch_dir / path,
            )
        )
    return tree


def row_files(config: TreeConfig) -> list[Path]:
    """The row ``_config.yml`` files of a config dir.

    ``rows/<row>/_config.yml``, plus every row the manifest tracks at another
    path: ``rows/`` itself (an empty row name, pulled by an older kbagent), or
    ``values/<row>`` in a tree ``kbc`` made.
    """
    found = set((config.config_dir / ROWS_DIR).glob(f"*/{CONFIG_FILENAME}"))
    if config.entry is not None:
        found |= {config.config_dir / r.path / CONFIG_FILENAME for r in config.entry.rows}
    return sorted(p for p in found if p.is_file())


def is_changed(service: SyncService, config: TreeConfig) -> bool:
    """True when the config differs from its manifest baseline (offline).

    An untracked dir is new, so changed. A tracked one is changed when its
    ``_config.yml`` or a companion file differs from the pull state (the
    check ``sync status`` makes), when a tracked row's file differs from its
    ``pull_hash``, or when a row dir is not in the manifest.
    """
    entry = config.entry
    if entry is None:
        return True
    if not local_unchanged(service, config.config_dir, entry.component_id, entry.metadata):
        return True
    rows: dict[str, Any] = {Path(row.path).as_posix(): row for row in entry.rows}
    for row_file in row_files(config):
        row_path = row_file.parent.relative_to(config.config_dir).as_posix()
        row = rows.get(row_path)
        pull_hash = row.metadata.get("pull_hash", "") if row is not None else ""
        if not pull_hash or service._file_hash(row_file) != pull_hash:
            return True
    # A tracked row whose dir is gone is a local delete.
    return any(not (config.config_dir / r.path / CONFIG_FILENAME).is_file() for r in entry.rows)
