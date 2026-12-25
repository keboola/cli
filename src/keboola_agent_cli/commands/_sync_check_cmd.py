"""``kbagent sync validate`` and ``kbagent sync plan`` -- the PR checks of a synced tree (#1065).

Thin CLI layer over :class:`services.sync_check_service.SyncCheckService`.
Lives in a private module because ``commands/sync.py`` is near its size
ceiling (``make loc-check``). Mounted onto ``sync_app`` via :func:`register`,
so the permission keys stay ``sync.validate`` / ``sync.plan``.

Both are read-class and filesystem-local (like ``sync diff``): no ``kbagent
serve`` route.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

import typer

from ..sync.pr_mode import find_pr_mode_tree
from ..sync.secrets import mask_secret_values, plaintext_secret_values
from ._helpers import finish_items, get_formatter, get_service, resolve_project_alias_or_none
from ._project_ref import PROJECT_DEFAULT, PROJECT_HELP
from ._sync_check_render import (
    plan_markdown,
    plan_summary,
    print_plan,
    print_validate,
    validate_summary,
)
from ._sync_errors import sync_errors

DIRECTORY_HELP = "Project root directory (must contain .keboola/)"
BRANCH_HELP = (
    "Dev branch ID: check that branch's tree. Overrides the manifest / 'branch use' "
    "active branch for this invocation"
)


class PlanFormat(StrEnum):
    """Human output of ``sync plan``."""

    TEXT = "text"
    MARKDOWN = "markdown"


def _project_root(directory: Path, alias: str | None) -> Path:
    from .sync import _resolve_project_root

    return _resolve_project_root(directory, alias)


def register(app: typer.Typer) -> None:
    """Mount ``validate`` and ``plan`` onto ``app`` (the ``sync`` Typer group)."""

    @app.command("validate")
    def sync_validate(
        ctx: typer.Context,
        project: str | None = typer.Option(
            None,
            "--project",
            "-p",
            help=(
                f"Project alias or ID ({PROJECT_DEFAULT}). Without any project, "
                "validate runs offline"
            ),
        ),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        branch: int | None = typer.Option(None, "--branch", help=BRANCH_HELP),
        changed: bool = typer.Option(
            False,
            "--changed",
            help=(
                "Check only configs whose local files differ from the manifest baseline "
                "(and configs not in the manifest yet). Offline comparison"
            ),
        ),
        strict: bool = typer.Option(
            False,
            "--strict",
            help=(
                "Make component schema findings errors: a body or row that does not match "
                "its schema (CONFIG_SCHEMA_INVALID) and a schema that cannot be read "
                "(SCHEMA_UNAVAILABLE). Other warnings stay warnings; a component that "
                "publishes no schema is only noted"
            ),
        ),
        offline: bool = typer.Option(
            False,
            "--offline",
            help=(
                "Skip every check that needs the network (component schemas, the live "
                "flow schema, schedule targets in the project); the result lists them"
            ),
        ),
    ) -> None:
        """Validate the local files of a synced tree before they are pushed.

        Runs the checks the write commands run, on every config of the tree
        (or, with --changed, the changed ones): each _config.yml is a valid
        sync file; a keboola.flow definition passes the flow checks; the body
        matches its component's JSON schema; a keboola.scheduler config has a
        valid cron expression, timezone and an existing target; no '#' key
        holds a plaintext secret; SQL statements the transformation runtime
        would skip (SELECT) are warnings. Writes nothing. Exits 1 when any
        error is found -- meant as the CI check of a PR-mode pull request.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_check_service")
        # The project (and its active branch / git mapping) picks the tree in
        # every mode -- a local lookup; --offline only skips network checks.
        alias = resolve_project_alias_or_none(ctx, formatter, project)
        project_root = _project_root(directory, alias)
        with sync_errors(formatter):
            result = service.validate(
                project_root,
                alias=alias,
                branch_override=branch,
                changed_only=changed,
                strict=strict,
                offline=offline,
            )
        summary = result["summary"]
        finish_items(
            formatter,
            result,
            failed=summary["failed"],
            total=summary["configs"],
            noun="configs",
            summary=validate_summary(result),
            render=lambda: print_validate(formatter, result),
        )

    @app.command("plan")
    def sync_plan(
        ctx: typer.Context,
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        branch: int | None = typer.Option(None, "--branch", help=BRANCH_HELP),
        output_format: PlanFormat = typer.Option(
            PlanFormat.TEXT,
            "--format",
            help=(
                "text (default) or markdown: a pull-request comment that starts with the "
                "line '<!-- kbagent-sync-plan -->'. --json returns the same data structured"
            ),
        ),
    ) -> None:
        """Show what 'sync push' would do, with the risk of each change.

        Computed like 'sync push --dry-run' (the same diff and push planning),
        but read-only: it needs no write permission and writes nothing. Each
        change gets a risk class (create / update = write, delete = destructive)
        and flows or schedules are flagged as changing what runs. The impact
        lists the flows of the tree that run a changed config and the schedules
        that start a changed flow. Deletions a plain push holds back (they need
        --force), conflicts and remote changes are listed separately. Exits 1
        when a config is held back by an error (an invalid local file).
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_check_service")
        project_root = _project_root(directory, project)
        with sync_errors(formatter):
            result = service.plan(project, project_root, branch_override=branch)

        def comment() -> str:
            # Defense in depth (the renderer prints key paths, never values): a
            # plaintext `#` value of the tree never reaches a PR comment.
            return mask_secret_values(
                plan_markdown(result, pr_mode=find_pr_mode_tree(project_root) is not None),
                plaintext_secret_values(project_root),
            )

        if formatter.json_mode and output_format == PlanFormat.MARKDOWN:
            # One plan run gives CI both the comment and the data (sync pr-labels --file).
            result["markdown"] = comment()

        def render() -> None:
            if output_format == PlanFormat.MARKDOWN:
                # stdout carries exactly the document (it ends with a newline).
                formatter.console.print(
                    comment(), markup=False, highlight=False, soft_wrap=True, end=""
                )
            else:
                print_plan(formatter, result)

        errors = len(result["errors"])
        finish_items(
            formatter,
            result,
            failed=errors,
            # Items: the planned changes and the configs held back by an error
            # (an invalid file is not a change).
            total=len(result["changes"]) + errors,
            noun="items",
            summary=plan_summary(result),
            render=render,
            # CI pipes stdout into the PR comment: only the document goes there.
            headline_to_stderr=output_format == PlanFormat.MARKDOWN,
        )
