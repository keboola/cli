"""Which Keboola branch a sync command targets (moved out of ``sync_service``).

``SyncService._resolve_branch_id`` delegates here; the docstring there holds
the priority order.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..config_store import ConfigStore
from ..errors import ConfigError
from ..sync.manifest import Manifest, load_manifest

if TYPE_CHECKING:
    from .sync_service import SyncService


def resolve_sync_branch_id(
    config_store: ConfigStore,
    alias: str,
    manifest: Manifest,
    project_root: Path,
    branch_override: int | None = None,
    unlinked_production: bool = False,
) -> int | None:
    """The branch id of a sync command; see ``SyncService._resolve_branch_id``.

    ``unlinked_production``: in a PR-mode tree (``prMode: true``) a git
    branch without a dev-branch link targets production, like a ``kbagent
    change`` branch. ``sync plan`` and ``sync validate`` pass it, so a pull
    request branch made with plain git (one that adds ``OWNERS.yml``, say) can
    be planned; pull and push keep refusing such a branch.
    """
    from ..effective_branch import record_branch, resolve_branch
    from ..sync.branch_mapping import load_branch_mapping
    from ..sync.git_utils import get_current_branch
    from ..sync.pr_mode import is_change_branch

    # CLI override beats every persisted source so a user can target a
    # dev branch from a clean git workspace without first running
    # `branch use` or `branch-link`.
    if branch_override is not None:
        return record_branch(config_store, alias, branch_override, "explicit")

    if manifest.git_branching.enabled:
        git_branch = get_current_branch(project_root)
        if git_branch:
            default_branch = manifest.git_branching.default_branch
            # A `kbagent change` branch of a PR-mode tree without a
            # dev-branch link works on production, like the PR-mode writes.
            is_default = (
                git_branch == default_branch
                or (unlinked_production and manifest.pr_mode)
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


def refuse_on_change_branch(
    service: SyncService,
    alias: str,
    project_root: Path,
    branch_override: int | None,
    command: str,
) -> None:
    """Refuse ``sync push`` / ``sync pull`` of production on a ``kbagent change`` branch.

    Such a branch reads the production tree (``sync plan``, ``diff``,
    ``validate``), but a push from it would put a change into production that
    nobody reviewed, and a pull would write production over the change. A
    linked dev branch or ``--branch DEV_ID`` is not production: allowed. CI
    runs on the base branch (or a detached HEAD), which is no change branch.

    Raises:
        KeboolaApiError: ``CHANGE_REFUSED``, before anything is read or written.
    """
    from ..sync.git_change import refused
    from ..sync.git_utils import get_current_branch
    from ..sync.pr_mode import is_change_branch
    from ._sync_schedules import is_default_branch

    manifest = load_manifest(project_root)
    if not manifest.pr_mode:
        return
    git_branch = get_current_branch(project_root)
    if not git_branch or not is_change_branch(manifest, project_root, git_branch):
        return
    target = service._resolve_branch_id(
        alias, manifest, project_root, branch_override=branch_override
    )
    if not is_default_branch(service, alias, target):
        return
    base = manifest.git_branching.default_branch or "main"
    why = (
        "would write this change to production before anyone reviewed it. Run `kbagent change "
        "finish`: it opens the pull request, and the apply workflow pushes it after the merge "
        "(`kbagent sync plan` shows what it will do)"
        if command == "sync push"
        else "would write production over the files of this change. Run `kbagent change finish`, "
        f"then pull on the base branch '{base}'"
    )
    raise refused(
        f"'{command}' on the change branch '{git_branch}' {why}.",
        branch=git_branch,
        base_branch=base,
    )


UNLINKED_PRODUCTION_CODE = "UNLINKED_BRANCH_PRODUCTION"


def unlinked_production_note(
    manifest: Manifest, project_root: Path, branch_override: int | None = None
) -> str:
    """Why ``sync plan`` / ``validate`` read production, when ``unlinked_production`` decided it.

    Empty unless the tree is in PR mode with git-branching, no ``--branch`` was
    given, and the current git branch is neither the base branch, a change
    branch nor in ``branch-mapping.json``: exactly the case that used to be
    "not linked to a Keboola branch". The text goes into the result
    (``chosen_by`` / a warning) so the user sees the assumption.
    """
    from ..sync.branch_mapping import load_branch_mapping
    from ..sync.git_utils import get_current_branch
    from ..sync.pr_mode import is_change_branch

    if branch_override is not None or not manifest.pr_mode or not manifest.git_branching.enabled:
        return ""
    git_branch = get_current_branch(project_root)
    if not git_branch or git_branch == manifest.git_branching.default_branch:
        return ""
    if is_change_branch(manifest, project_root, git_branch):
        return ""
    try:
        if load_branch_mapping(project_root).get(git_branch) is not None:
            return ""
    except FileNotFoundError:
        pass
    return f"unlinked git branch '{git_branch}' in a PR-mode tree -> production"
