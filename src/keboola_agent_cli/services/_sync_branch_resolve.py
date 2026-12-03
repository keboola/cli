"""Which Keboola branch a sync command targets (moved out of ``sync_service``).

``SyncService._resolve_branch_id`` delegates here; the docstring there holds
the priority order.
"""

from __future__ import annotations

from pathlib import Path

from ..config_store import ConfigStore
from ..errors import ConfigError
from ..sync.manifest import Manifest


def resolve_sync_branch_id(
    config_store: ConfigStore,
    alias: str,
    manifest: Manifest,
    project_root: Path,
    branch_override: int | None = None,
    *,
    unlinked_production: bool = False,
) -> int | None:
    """The branch id of a sync command; see ``SyncService._resolve_branch_id``.

    ``unlinked_production``: in a code-first tree (``gitops: true``) a git
    branch without a dev-branch link targets production, like a ``kbagent
    change`` branch. ``sync plan`` and ``sync validate`` pass it, so a pull
    request branch made with plain git (one that adds ``OWNERS.yml``, say) can
    be planned; pull and push keep refusing such a branch.
    """
    from ..effective_branch import record_branch, resolve_branch
    from ..sync.branch_mapping import load_branch_mapping
    from ..sync.code_first import is_change_branch
    from ..sync.git_utils import get_current_branch

    # CLI override beats every persisted source so a user can target a
    # dev branch from a clean git workspace without first running
    # `branch use` or `branch-link`.
    if branch_override is not None:
        return record_branch(config_store, alias, branch_override, "explicit")

    if manifest.git_branching.enabled:
        git_branch = get_current_branch(project_root)
        if git_branch:
            default_branch = manifest.git_branching.default_branch
            # A `kbagent change` branch of a code-first tree without a
            # dev-branch link works on production, like the governed writes.
            is_default = (
                git_branch == default_branch
                or (unlinked_production and manifest.gitops)
                or is_change_branch(manifest, project_root, git_branch)
            )
            try:
                mapping = load_branch_mapping(project_root)
            except FileNotFoundError:
                # Mapping missing -- auto-recover for the default branch
                # so the user is never locked out of production.
                if is_default:
                    return record_branch(config_store, alias, None, "production")
                raise ConfigError(
                    f"Git branch '{git_branch}' is not linked to a Keboola "
                    f"branch (branch-mapping.json missing). "
                    f"Run 'kbagent sync branch-link --project ALIAS' first."
                ) from None
            entry = mapping.get(git_branch)
            if entry is not None:
                # entry.keboola_id is None for production (default branch)
                return record_branch(config_store, alias, entry.keboola_id, "git_mapping")
            # No entry for current branch -- default branch is always production
            if is_default:
                return record_branch(config_store, alias, None, "production")
            raise ConfigError(
                f"Git branch '{git_branch}' is not linked to a Keboola branch. "
                f"Run 'kbagent sync branch-link --project ALIAS' first."
            )

    # Non git-branching: use active_branch_id or manifest fallback
    fallback = manifest.branches[0].id if manifest.branches else None
    return resolve_branch(config_store, alias, None, manifest_branch_id=fallback)
