"""Data-app Writable Tables commands -- writable-tables-list / -add / -remove.

Writable tables are the ``direct-grant`` entries of ``storage.output.tables``
in a data app's Storage config: at deploy time the platform grants the app's
workspace direct write access to them. The logic lives in
``services/_data_app_writable_tables.py`` (mixed into ``DataAppService``);
these commands attach to the ``data-app`` Typer sub-app through
:func:`register_writable_tables_commands`, called at the bottom of
``data_app.py``.
"""

from __future__ import annotations

from typing import Any

import typer

from ..effective_branch import resolve_branch
from ..output import OutputFormatter
from ..services._data_app_writable_tables import DEFAULT_LIST_LIMIT, unique_table_ids
from ._helpers import (
    _confirm_or_abort,
    get_formatter,
    get_service,
    handle_service_call,
    split_multi,
)
from ._project_ref import PROJECT_HELP

_APP_ID_HELP = "Data Science numeric app id"
_BRANCH_HELP = "Storage branch ID for the linked config (defaults to production)."
_TABLE_HELP = (
    "Table ID <stage>.<bucket>.<table>, for example in.c-app.results. "
    "Repeat the option once per table."
)


def _emit_warnings(formatter: OutputFormatter, result: dict[str, Any]) -> None:
    """Each D6 / conflict warning: on stderr in human mode, in ``warnings[]`` with --json."""
    for warning in result.get("warnings") or []:
        formatter.warning(warning["message"], code=warning["code"], hint=warning.get("hint"))
        if warning.get("hint") and not formatter.json_mode:
            formatter.err_console.print(f"  Fix: {warning['hint']}", highlight=False)


def _print_change(formatter: OutputFormatter, result: dict[str, Any]) -> None:
    console = formatter.console
    prefix = (
        "[bold]Dry run:[/bold]" if result.get("dry_run") else "[bold green]Success:[/bold green]"
    )
    console.print(f"{prefix} {result['message']}", highlight=False)
    for table in result["tables"]:
        console.print(f"  {table['destination']}: {table['status']}", highlight=False)
    if result.get("next_step"):
        formatter.err_console.print(f"[dim]Next: {result['next_step']}[/dim]", highlight=False)


def data_app_writable_tables_list(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help=_APP_ID_HELP),
    branch: int | None = typer.Option(None, "--branch", help=_BRANCH_HELP),
    limit: int = typer.Option(
        DEFAULT_LIST_LIMIT,
        "--limit",
        "-L",
        min=1,
        help=f"Check at most N writable tables (one table read each). Default: {DEFAULT_LIST_LIMIT}.",
    ),
) -> None:
    """List the writable tables of a data app, with whether each exists and can be granted.

    A writable table is a 'direct-grant' entry of storage.output.tables: at
    deploy time the platform grants the app's workspace write access to it.
    A missing table is skipped by the platform; an alias table or a
    read-only, linked or external-schema bucket fails the whole deploy.
    """
    formatter = get_formatter(ctx)
    branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
    service = get_service(ctx, "data_app_service")
    result = handle_service_call(
        ctx,
        service.list_writable_tables,
        alias=project,
        app_id=app_id,
        branch_id=branch,
        limit=limit,
    )
    _emit_warnings(formatter, result)
    if formatter.json_mode:
        formatter.output(result)
        return
    console = formatter.console
    if not result["writable_tables"]:
        console.print("No writable tables on this data app.")
        return
    console.print(
        f"{result['count']} writable table(s) on data app {result['app_id']} "
        f"in {result['project_alias']}:",
        highlight=False,
    )
    for entry in result["writable_tables"]:
        note = f"  ({entry['problem']})" if entry.get("problem") else ""
        console.print(f"  {entry['destination']}{note}", highlight=False)
    if result["has_more"]:
        console.print(f"[dim]Showing {result['limit']}; raise --limit for the rest.[/dim]")


def data_app_writable_tables_add(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help=_APP_ID_HELP),
    table: list[str] = typer.Option(..., "--table", help=_TABLE_HELP),
    branch: int | None = typer.Option(None, "--branch", help=_BRANCH_HELP),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Check the tables and show the proposed config without writing."
    ),
) -> None:
    """Add writable tables: the app may write to them after the next deploy.

    Each table must exist, must not be an alias, and must be in a bucket that
    is not read-only, linked or an external schema (the platform never creates
    a table). The app needs
    Storage access (runtime.workspace.enabled) and must not be governed.
    Never deploys: run 'kbagent data-app deploy' afterwards.
    """
    formatter = get_formatter(ctx)
    table_ids = split_multi(table, label="--table")
    branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
    service = get_service(ctx, "data_app_service")
    result = handle_service_call(
        ctx,
        service.add_writable_tables,
        alias=project,
        app_id=app_id,
        table_ids=table_ids,
        branch_id=branch,
        dry_run=dry_run,
    )
    _emit_warnings(formatter, result)
    formatter.output(result, lambda _c, d: _print_change(formatter, d))


def data_app_writable_tables_remove(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help=_APP_ID_HELP),
    table: list[str] = typer.Option(..., "--table", help=_TABLE_HELP),
    branch: int | None = typer.Option(None, "--branch", help=_BRANCH_HELP),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the proposed config without writing."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Remove writable tables: the app loses write access at the next deploy.

    Checks only the table ID format, so it also removes a table that was
    dropped or whose bucket became read-only or linked. A table that is not
    a writable table of the app is reported as unchanged (exit 0).
    """
    formatter = get_formatter(ctx)
    table_ids = handle_service_call(ctx, unique_table_ids, split_multi(table, label="--table"))
    branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
    service = get_service(ctx, "data_app_service")
    if not dry_run:
        _confirm_or_abort(
            formatter,
            yes,
            f"Remove {len(table_ids)} writable table(s) from data app {app_id} in '{project}'? "
            "The app loses write access to them at the next deploy.",
        )
    result = handle_service_call(
        ctx,
        service.remove_writable_tables,
        alias=project,
        app_id=app_id,
        table_ids=table_ids,
        branch_id=branch,
        dry_run=dry_run,
    )
    _emit_warnings(formatter, result)
    formatter.output(result, lambda _c, d: _print_change(formatter, d))


def register_writable_tables_commands(app: typer.Typer) -> None:
    """Attach the data-app writable-tables-* commands to the data-app sub-app."""
    app.command("writable-tables-list")(data_app_writable_tables_list)
    app.command("writable-tables-add")(data_app_writable_tables_add)
    app.command("writable-tables-remove")(data_app_writable_tables_remove)
