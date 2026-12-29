"""``kbagent sync branch-link`` / ``branch-unlink`` / ``branch-status``.

Thin CLI layer over the git-branching methods of
:class:`services.sync_service.SyncService`.

Lives in a private module because ``commands/sync.py`` is at the commands
hard ceiling (``make loc-check``). Mounted onto ``sync_app`` via
:func:`register` at the place the commands used to be defined, so the
permission keys stay ``sync.branch-*`` and ``kbagent sync --help`` keeps its
order.
"""

from __future__ import annotations

from pathlib import Path

import typer

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._helpers import emit_api_error, get_formatter, get_service, map_error_to_exit_code
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors


def register(sync_app: typer.Typer) -> None:
    """Mount the ``sync branch-*`` commands on ``sync_app``."""

    @sync_app.command("branch-link")
    def sync_branch_link(
        ctx: typer.Context,
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Project root directory"
        ),
        branch_id: int | None = typer.Option(
            None, "--branch-id", help="Link to existing Keboola branch by ID"
        ),
        branch_name: str | None = typer.Option(
            None, "--branch-name", help="Create/find branch with this name"
        ),
    ) -> None:
        """Link the current git branch to a Keboola development branch.

        Creates a new Keboola dev branch if one doesn't exist with the same name
        as the current git branch.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_service")
        project_root = directory.resolve()

        try:
            result = service.branch_link(
                alias=project,
                project_root=project_root,
                branch_id=branch_id,
                branch_name=branch_name,
            )
        except FileNotFoundError as exc:
            formatter.error(message=str(exc), error_code=ErrorCode.NOT_INITIALIZED)
            raise typer.Exit(code=1) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None

        if formatter.json_mode:
            formatter.output(result)
        else:
            status = result["status"]
            if status == "already_linked":
                formatter.console.print(
                    f"Already linked: {result['git_branch']} -> "
                    f"Keboola branch {result['keboola_branch_id']} ({result['keboola_branch_name']})"
                )
            else:
                formatter.success(
                    f"Linked {result['git_branch']} -> "
                    f"Keboola branch {result['keboola_branch_id']} ({result['keboola_branch_name']})"
                )

    @sync_app.command("branch-unlink")
    def sync_branch_unlink(
        ctx: typer.Context,
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Project root directory"
        ),
    ) -> None:
        """Remove the branch mapping for the current git branch.

        Does NOT delete the Keboola branch itself.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_service")
        project_root = directory.resolve()

        with sync_errors(formatter):
            result = service.branch_unlink(project_root=project_root)

        if formatter.json_mode:
            formatter.output(result)
        else:
            if result["status"] == "not_linked":
                formatter.console.print(f"Branch '{result['git_branch']}' is not linked.")
            else:
                formatter.success(
                    f"Unlinked {result['git_branch']} from Keboola branch {result['keboola_branch_id']}"
                )

    @sync_app.command("branch-status")
    def sync_branch_status(
        ctx: typer.Context,
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Project root directory"
        ),
    ) -> None:
        """Show the branch mapping status for the current git branch."""
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_service")
        project_root = directory.resolve()

        with sync_errors(formatter):
            result = service.branch_status(project_root=project_root)

        if formatter.json_mode:
            formatter.output(result)
        else:
            if not result.get("git_branching"):
                formatter.console.print("Git-branching mode is not enabled.")
                return

            git_branch = result.get("git_branch", "unknown")
            if result.get("linked"):
                if result.get("is_production"):
                    formatter.console.print(
                        f"Branch: {git_branch}\nKeboola: production\nStatus: [green]Linked[/green]"
                    )
                else:
                    formatter.console.print(
                        f"Branch: {git_branch}\n"
                        f"Keboola: {result['keboola_branch_id']} ({result['keboola_branch_name']})\n"
                        f"Status: [green]Linked[/green]"
                    )
            else:
                formatter.console.print(
                    f"Branch: {git_branch}\n"
                    f"Keboola: (none)\n"
                    f"Status: [red]Not linked[/red]\n\n"
                    f"Run 'kbagent sync branch-link --project ALIAS' to link."
                )
