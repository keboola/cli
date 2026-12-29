"""Sharing commands - cross-project bucket sharing and linking.

Enable data sharing between Keboola projects:
- share/unshare: control bucket visibility (needs your own user's privilege)
- link/unlink: create/remove linked buckets in target projects
- list: browse available shared buckets
"""

from typing import Any

import typer
from rich.console import Console

from ..constants import BUCKET_STAGES, DEFAULT_LINK_STAGE
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._all_projects import (
    FANOUT_PROJECT_HELP,
    AllProjectsOption,
    fanout_projects,
    finish_fanout,
)
from ._helpers import (
    _confirm_or_abort,
    check_cli_permission,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    split_multi,
)
from ._project_ref import PROJECT_DEFAULT

sharing_app = typer.Typer(
    help=(
        "Cross-project bucket sharing and linking.\n\n"
        "share/unshare need your own user's privilege (org membership). A "
        "browser-login project carries it; otherwise set KBC_MASTER_TOKEN_{ALIAS} "
        "or KBC_MASTER_TOKEN to the legacy Storage token of your own user "
        "account.\n\n"
        "list/link/unlink work with the regular project token."
    )
)


@sharing_app.callback(invoke_without_command=True)
def _sharing_permission_check(ctx: typer.Context) -> None:
    check_cli_permission(ctx, "sharing")


@sharing_app.command("list")
def sharing_list(
    ctx: typer.Context,
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=FANOUT_PROJECT_HELP,
    ),
    all_projects: AllProjectsOption = False,
) -> None:
    """List shared buckets available for linking.

    Shows buckets shared within your organization that can be linked
    into your projects. Uses the regular project token.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sharing_service")

    project = fanout_projects(ctx, formatter, project, all_projects)

    try:
        result = service.list_shared(aliases=project)
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def render() -> None:
        if not result["shared_buckets"]:
            formatter.console.print("[dim]No shared buckets found.[/dim]")
        else:
            from rich.table import Table

            buckets = result["shared_buckets"]
            table = Table(title="Shared Buckets")
            table.add_column("Source Project", style="bold")
            table.add_column("Bucket ID", style="cyan")
            table.add_column("Sharing Type", style="dim")
            table.add_column("Backend", style="dim")
            table.add_column("Tables", justify="right")
            table.add_column("Rows", justify="right")

            for b in buckets:
                table.add_row(
                    f"{b['source_project_name']} (#{b['source_project_id']})",
                    b["source_bucket_id"],
                    b["sharing"],
                    b["backend"],
                    str(len(b.get("tables", []))),
                    str(b["rows_count"]),
                )

            formatter.console.print(table)

    finish_fanout(formatter, result, result.get("errors", []), render)


@sharing_app.command("share")
def sharing_share(
    ctx: typer.Context,
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help=f"Project alias or ID that owns the bucket to share ({PROJECT_DEFAULT})",
    ),
    bucket_id: str = typer.Option(
        ...,
        "--bucket-id",
        help="Bucket ID to share (e.g. out.c-data).",
    ),
    sharing_type: str = typer.Option(
        ...,
        "--type",
        "-t",
        help=(
            "Sharing type: 'organization' (all org members), "
            "'organization-project' (all project members in org), "
            "'selected-projects' (specific projects, use --target-project), "
            "'selected-users' (specific users, use --target-user)."
        ),
    ),
    target_project: list[str] | None = typer.Option(
        None,
        "--target-project",
        help=(
            "Project alias or ID to share with (repeat for more projects; required for "
            "--type selected-projects)."
        ),
    ),
    target_user: list[str] | None = typer.Option(
        None,
        "--target-user",
        help="Email address (repeat for more users; required for --type selected-users).",
    ),
) -> None:
    """Enable sharing on a bucket.

    Needs your own user's privilege with organization membership. A browser-login
    project carries it; otherwise set the legacy Storage token of your own user
    account in an env var:

      KBC_MASTER_TOKEN_{ALIAS}  (project-specific, e.g. KBC_MASTER_TOKEN_PROD)
      KBC_MASTER_TOKEN          (global fallback)

    Falls back to the project's configured token if neither is set.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sharing_service")

    # Parse target lists
    parsed_projects: list[str] | None = None
    parsed_users: list[str] | None = None

    if sharing_type == "selected-projects":
        parsed_projects = split_multi(target_project, label="--target-project")
        if not parsed_projects:
            formatter.error(
                message="--target-project is required for --type selected-projects",
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2)

    if sharing_type == "selected-users":
        parsed_users = split_multi(target_user, label="--target-user")
        if not parsed_users:
            formatter.error(
                message="--target-user is required for --type selected-users",
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2)

    try:
        result = service.share(
            alias=project,
            bucket_id=bucket_id,
            sharing_type=sharing_type,
            target_projects=parsed_projects,
            target_users=parsed_users,
        )
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        formatter.success(result["message"])


@sharing_app.command("unshare")
def sharing_unshare(
    ctx: typer.Context,
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help=f"Project alias or ID that owns the shared bucket ({PROJECT_DEFAULT})",
    ),
    bucket_id: str = typer.Option(
        ...,
        "--bucket-id",
        help="Bucket ID to stop sharing (e.g. out.c-data).",
    ),
) -> None:
    """Disable sharing on a bucket.

    Fails if other projects still have linked buckets pointing to it.

    Needs the same privilege as 'sharing share' (see its --help for env var details).
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sharing_service")

    try:
        result = service.unshare(alias=project, bucket_id=bucket_id)
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        formatter.success(result["message"])


@sharing_app.command("link")
def sharing_link(
    ctx: typer.Context,
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help=f"Target project alias or ID where the linked bucket will be created ({PROJECT_DEFAULT})",
    ),
    source_project_id: int = typer.Option(
        ...,
        "--source-project-id",
        help="ID of the project that owns the shared bucket.",
    ),
    bucket_id: str = typer.Option(
        ...,
        "--bucket-id",
        help="Source bucket ID to link (e.g. out.c-data).",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        "-n",
        help="Display name for the linked bucket. Auto-generated if omitted.",
    ),
    stage: str = typer.Option(
        DEFAULT_LINK_STAGE,
        "--stage",
        help="Stage for the linked bucket in the target project: 'in' or 'out'.",
    ),
) -> None:
    """Link a shared bucket into a project.

    Creates a read-only linked bucket in the target project that mirrors
    the source bucket's tables. Uses the regular project token
    (no extra privilege needed).

    The linked bucket lands in the 'in' stage unless --stage says otherwise;
    the source bucket's own stage is never inherited automatically, so an
    out.* source still links to in.* by default.

    Use 'sharing list' to discover available shared buckets.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sharing_service")

    if stage.lower() not in BUCKET_STAGES:
        formatter.error(
            message=f"Invalid stage '{stage}'. Must be one of: {', '.join(BUCKET_STAGES)}.",
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    try:
        result = service.link(
            alias=project,
            source_project_id=source_project_id,
            source_bucket_id=bucket_id,
            name=name,
            stage=stage,
        )
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        formatter.success(result["message"])


def _print_unlink_result(console: Console, data: dict[str, Any]) -> None:
    """Human output of `sharing unlink`, also for `--dry-run`."""
    label = (
        "[bold blue]Dry run:[/bold blue]"
        if data.get("dry_run")
        else "[bold green]Success:[/bold green]"
    )
    console.print(f"{label} {data['message']}")


@sharing_app.command("unlink")
def sharing_unlink(
    ctx: typer.Context,
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help=f"Project alias or ID containing the linked bucket ({PROJECT_DEFAULT})",
    ),
    bucket_id: str = typer.Option(
        ...,
        "--bucket-id",
        help="Linked bucket ID to remove (e.g. in.c-shared-data).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Check that the bucket is a linked bucket and show what would be deleted",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
) -> None:
    """Remove a linked bucket from a project (destructive).

    Deletes the linked bucket and the tables it shows in this project. Does
    not affect the source bucket or other projects that have linked it.
    Uses the regular project token.
    """
    formatter = get_formatter(ctx)
    if not dry_run:
        _confirm_or_abort(
            formatter,
            yes,
            f"Delete linked bucket '{bucket_id}' from project {project}?",
        )
    service = get_service(ctx, "sharing_service")

    try:
        result = service.unlink(alias=project, bucket_id=bucket_id, dry_run=dry_run)
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None

    formatter.output(result, _print_unlink_result)


@sharing_app.command("edges")
def sharing_edges(
    ctx: typer.Context,
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=FANOUT_PROJECT_HELP,
    ),
    all_projects: AllProjectsOption = False,
) -> None:
    """Show cross-project data flow edges via bucket sharing.

    Lists how data flows between projects through shared and linked buckets.
    Each edge represents a source bucket shared to a target project.

    For column-level lineage, use `lineage build` + `lineage show`.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "lineage_service")

    project = fanout_projects(ctx, formatter, project, all_projects)

    try:
        result = service.get_lineage(aliases=project)
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def render() -> None:
        from ..output import format_lineage_table

        format_lineage_table(formatter.console, result)

    finish_fanout(formatter, result, result.get("errors", []), render)
