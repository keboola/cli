"""The project of a PR-mode tree is the default project of every command (#1065, W20).

Run inside a PR-mode tree (``prMode: true``), a command that takes one
target ``--project``:

- without ``--project`` uses the tree's project (the registered alias whose
  stack and project ID match the manifest; ``project_source``
  ``pr_mode_tree``). It wins over the saved choice (``project use``) and
  the sole project; ``KBAGENT_PROJECT`` keeps its place but must name the
  tree's project;
- with ``--project`` (or ``KBAGENT_PROJECT``) naming another project: a
  write, destructive or admin command is refused with ``PROJECT_MISMATCH``
  (exit 5) before it runs; a read runs, with a ``PROJECT_OUTSIDE_TREE``
  warning (one stderr line in human mode, ``warnings[]`` under ``--json``).

The tree is found from ``--directory`` when the command has one, else from the
working directory. Commands that manage kbagent's own setup (``project``,
``auth``, ``org`` ...) are left alone. A project registered without a project
ID cannot be told apart offline, so it is never refused.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import typer

from ..constants import ENV_KBAGENT_PROJECT
from ..errors import ConfigError, ErrorCode, ProjectMismatchError
from ..models import AppConfig
from ..project_ref import resolve_project_ref
from ..sync.pr_mode import (
    PrModeTree,
    cached_pr_mode_tree,
    current_dir,
    find_pr_mode_tree,
    set_tree_alias,
    tree_matches_project,
)
from ._project_ref import target_project_param

# The warning a read gets when it names a project other than the tree's.
PROJECT_OUTSIDE_TREE_CODE = "PROJECT_OUTSIDE_TREE"
# kbagent's own setup: their --project names a registration, not a target.
_EXEMPT_PREFIXES = ("project.", "auth.", "org.", "permissions.", "agent.", "dev-portal.")


def _uses_project(operation: str, params: dict[str, Any]) -> bool:
    """False for a run whose ``--project`` is not used: ``sync ci-init`` writes files
    from the manifest; only its ``--verify`` step (not with ``--dry-run``) reads a project."""
    if operation == "sync.ci-init":
        return bool(params.get("verify")) and not params.get("dry_run")
    return True


def _start(ctx: Any) -> Path | None:
    directory = ctx.params.get("directory")
    return directory if isinstance(directory, Path) else current_dir()


def _where(tree: PrModeTree) -> str:
    project = tree.manifest.project
    return f"project {project.id} on {project.api_host}"


def _mismatch(tree: PrModeTree, named: str, alias: str) -> ProjectMismatchError:
    return ProjectMismatchError(
        f"{tree.root} is the PR-mode tree of {_where(tree)}, but {named} names project "
        f"'{alias}', another project. Run the command outside the tree, or drop --project to "
        "use the tree's project."
    )


def _check_named(tree: PrModeTree, config: AppConfig, aliases: list[str], named: str) -> None:
    for alias in aliases:
        project = config.projects.get(alias)
        if project is not None and tree_matches_project(tree, project) is False:
            raise _mismatch(tree, named, alias)


def _default_alias(tree: PrModeTree, config: AppConfig, ctx: Any) -> str | None:
    """The tree's registered alias; ``None`` to leave the usual chain to it."""
    matching = [a for a, p in config.projects.items() if tree_matches_project(tree, p) is True]
    if len(matching) == 1:
        return matching[0]
    if matching:
        if config.default_project in matching:
            return config.default_project
        raise ConfigError(
            f"Several registered projects are the PR-mode tree's {_where(tree)}: "
            f"{', '.join(sorted(matching))}. Pass --project, or run 'kbagent project use ALIAS'."
        )
    unknown = any(tree_matches_project(tree, p) is None for p in config.projects.values())
    if unknown or not config.projects or ctx.params.get("offline"):
        return None
    raise ProjectMismatchError(
        f"{tree.root} is the PR-mode tree of {_where(tree)}, and no registered project is "
        "that project. Register it ('kbagent project add --alias ALIAS --url URL "
        "--token-stdin'), or run the command outside the tree."
    )


def apply_tree_project(
    ctx: Any, command: Any, formatter: Any, config_store: Any, *, legacy_ok: bool = False
) -> None:
    """Check ``--project`` against the PR-mode tree and set the tree's default project.

    A read that names another project gets a ``PROJECT_OUTSIDE_TREE``
    warning instead of the refusal (the command category is set on the
    formatter before this runs).

    Raises:
        typer.Exit: 5 with ``PROJECT_MISMATCH`` for a write, destructive or
            admin command (or ``CONFIG_ERROR`` for an ambiguous registration).
    """
    if config_store is None or command.operation.startswith(_EXEMPT_PREFIXES):
        return
    param = target_project_param(command)
    if param is None or not _uses_project(command.operation, ctx.params):
        return
    start = _start(ctx)
    if start is None:
        tree = None
    elif legacy_ok:  # `sync init`: a 1.5.0 beta tree keeps its project (#1065)
        tree = find_pr_mode_tree(start, legacy_ok=True)
    else:
        tree = cached_pr_mode_tree(start)
    if tree is None:
        return
    try:
        config = config_store.load()
        value = ctx.params.get(param.name)
        named = [v for v in (value if isinstance(value, list | tuple) else [value]) if v]
        env = os.environ.get(ENV_KBAGENT_PROJECT)
        if named:
            _check_named(tree, config, named, "--project")
        elif ctx.params.get("all_projects"):
            return
        elif env:
            try:
                alias = resolve_project_ref(config.projects, env)
            except ConfigError:
                return  # the command reports a bad KBAGENT_PROJECT itself
            _check_named(tree, config, [alias], ENV_KBAGENT_PROJECT)
        else:
            set_tree_alias(_default_alias(tree, config, ctx))
    except ProjectMismatchError as exc:
        if getattr(formatter, "command_category", "write") != "read":
            formatter.error(message=exc.message, error_code=ErrorCode.PROJECT_MISMATCH)
            raise typer.Exit(code=5) from None
        # A read of another project changes nothing: it runs, and says so.
        formatter.warning(
            f"Reading another project than the PR-mode tree's: {exc.message}",
            code=PROJECT_OUTSIDE_TREE_CODE,
            directory=str(tree.root),
        )
    except ConfigError as exc:
        formatter.error(
            message=exc.message, error_code=getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        )
        raise typer.Exit(code=5) from None
