"""Manifest project checks: a sync tree belongs to one project (CLI-31).

``sync pull``, ``sync diff`` and ``sync push`` take the target twice: the
manifest records ``project.id`` and ``apiHost``, and ``--project`` names an
alias. Without a check, a tree of project A used with ``--project B`` is
pulled over or pushed into B. Project IDs are unique only per stack, so the
host is compared too. ``sync init --adopt-existing`` has its own check here.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from ..constants import KEBOOLA_DIR_NAME, MANIFEST_FILENAME
from ..errors import ConfigError, KeboolaApiError, SyncInitError
from ..sync.dir_lock import sync_dir_lock
from ..sync.manifest import Manifest, load_manifest, save_manifest
from ._sync_owners import owners_next_step, write_example_owners_file

if TYPE_CHECKING:
    from ..models import ProjectConfig
    from .sync_service import SyncService


def _host(value: str) -> str:
    """Return the lowercase host of a stack URL or a bare ``apiHost``."""
    if "://" not in value:
        value = f"https://{value}"
    return urlparse(value).netloc.lower()


def verified_project_id(
    service: SyncService, alias: str, project: ProjectConfig, project_root: Path
) -> int:
    """Return the project ID of *project* from one token verification call.

    Raises:
        ConfigError: the call fails or returns no project ID.
    """
    client = service._client_factory(project.stack_url, project.token)
    try:
        with client:
            project_id = client.verify_token().project_id
    except KeboolaApiError as exc:
        raise ConfigError(
            f"Cannot check that {project_root} belongs to project '{alias}': "
            f"token verification failed ({exc.message}). Set a valid token with "
            f"'kbagent project edit --project {alias} --token-stdin'."
        ) from None
    if project_id is None:
        raise ConfigError(
            f"Cannot check that {project_root} belongs to project '{alias}': "
            "token verification returned no project ID."
        )
    return project_id


def load_project_manifest(
    service: SyncService,
    alias: str,
    project: ProjectConfig,
    project_root: Path,
) -> Manifest:
    """Load the manifest of *project_root* and refuse it if it belongs to another project.

    The stored ``project_id`` is used when present. Without it, the ID is read
    once from token verification; that call happens only when the hosts match.

    Raises:
        FileNotFoundError: *project_root* has no manifest.
        ConfigError: the manifest project ID or ``apiHost`` differs from the
            project, or the project ID cannot be read from the token.
    """
    manifest = load_manifest(project_root)
    tree_host = _host(manifest.project.api_host)
    project_host = _host(project.stack_url)
    project_id = project.project_id
    if project_id is None and tree_host == project_host:
        project_id = verified_project_id(service, alias, project, project_root)
    if tree_host == project_host and manifest.project.id == project_id:
        return manifest
    tree = f"project {manifest.project.id}"
    target = f"project {project_id}" if project_id is not None else "a project"
    if tree_host != project_host:
        tree += f" on {tree_host}"
        target += f" on {project_host}"
    raise ConfigError(
        f"Sync directory {project_root} belongs to {tree}, but --project '{alias}' "
        f"is {target}. Use the directory of project '{alias}', or copy configs "
        "between projects with 'kbagent sync clone'."
    )


def adopt_existing_manifest(
    service: SyncService,
    alias: str,
    project_root: Path,
    project: Any,
    sync_workspaces: bool | None = None,
    sync_snapshots: bool | None = None,
    pr_mode: bool | None = None,
) -> dict[str, Any]:
    """Validate and normalise an existing manifest written by kbc or kbagent.

    ``pr_mode`` ``True`` turns PR mode on (#1065), with git-branching,
    which it needs; ``False`` turns PR mode off (git-branching stays);
    ``None`` keeps it (spec A7).

    Idempotent: loads the manifest, confirms project_id matches the alias,
    then saves it back through kbagent's serialiser (fills missing optional
    fields with defaults, normalises camelCase keys, preserves all
    existing content).

    Raises:
        ConfigError: If the manifest's project_id doesn't match the alias.
    """
    # --pr-mode / --no-pr-mode rewrite the manifest, so they may drop the
    # beta key ``gitops`` (#1065); without either the key is refused.
    existing = load_manifest(project_root, drop_legacy_pr_mode=pr_mode is not None)

    client = service._client_factory(project.stack_url, project.token)
    with client:
        token_info = client.verify_token()

    if existing.project.id != token_info.project_id:
        raise ConfigError(
            f"Manifest project_id={existing.project.id} does not match alias "
            f"'{alias}' project_id={token_info.project_id}; refusing to overwrite. "
            "Check that --project points to the correct alias."
        )

    api_host = project.stack_url.replace("https://", "").rstrip("/")
    # None (flag left out) keeps the manifest's value; True / False set it (spec A7).
    if sync_workspaces is not None:
        existing.sync_workspaces = sync_workspaces
    if sync_snapshots is not None:
        existing.sync_snapshots = sync_snapshots
    if pr_mode:
        enable_pr_mode(existing, project_root)
    elif pr_mode is False:
        existing.pr_mode = False
    save_manifest(project_root, existing)
    # PR-mode trees get a commented OWNERS.yml example (W25); never overwritten.
    files_created = write_example_owners_file(project_root) if pr_mode else []

    result = {
        "status": "adopted",
        "project_id": token_info.project_id,
        "project_alias": alias,
        "api_host": api_host,
        "git_branching": existing.git_branching.enabled,
        "default_branch": existing.git_branching.default_branch,
        "sync_workspaces": existing.sync_workspaces,
        "sync_snapshots": existing.sync_snapshots,
        "pr_mode": existing.pr_mode,
        "files_created": files_created,
    }
    return owners_next_step(result, files_created)


def enable_pr_mode(manifest: Any, project_root: Path) -> None:
    """Turn on ``pr_mode`` and git-branching in *manifest* (a git repo is required)."""
    from ..sync.git_utils import get_default_branch, is_git_repo

    if not manifest.git_branching.enabled:
        if not is_git_repo(project_root):
            raise ConfigError("Git repository not found. Initialize git first: git init")
        manifest.git_branching.enabled = True
        manifest.git_branching.default_branch = get_default_branch(project_root)
    manifest.pr_mode = True


def init_missing_tree(service: SyncService, alias: str, project_root: Path) -> None:
    """``sync init`` *project_root* when it has no manifest yet (pull's auto-init, L5).

    Runs inside pull's directory lock, so two first pulls of one directory
    never both see "no manifest". A failed init is :class:`SyncInitError`.
    """
    if (project_root / KEBOOLA_DIR_NAME / MANIFEST_FILENAME).exists():
        return
    try:
        service.init_sync(alias, project_root)
    except Exception as exc:
        raise SyncInitError(exc) from exc


@contextmanager
def sync_tree_scope(directory: Path | None) -> Iterator[bool]:
    """Decide once whether *directory* is a sync tree, and lock it for the block (L5).

    Yields True for a folder that has ``.keboola/`` now: it is locked until the
    block ends (``SYNC_DIRECTORY_BUSY`` / ``ConfigError`` before the block).
    Yields False otherwise: a plain folder for the whole block -- not locked,
    and the caller must never read or write a manifest there, not even one a
    first `sync pull` creates meanwhile (#827 round 2). Used by
    ``config new --output-dir`` and ``config rename --directory``.
    """
    if directory is None or not (directory / KEBOOLA_DIR_NAME).is_dir():
        yield False
        return
    with sync_dir_lock(directory):
        yield True
