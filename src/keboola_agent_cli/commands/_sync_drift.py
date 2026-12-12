"""``kbagent sync drift``, ``sync reconcile`` and ``sync drift-merge`` (#1065, PR mode).

Lives in a private module because ``commands/sync.py`` is near the commands
hard ceiling. Mounted flat onto ``sync_app`` via :func:`register`, so the
permission keys are ``sync.drift``, ``sync.reconcile`` and
``sync.drift-merge``. Filesystem-local like ``sync push``: no ``kbagent
serve`` route.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..constants import DRIFT_DEFAULT_GAP_MINUTES, DRIFT_MAX_GAP_MINUTES
from ..errors import ErrorCode
from ..services.sync_drift_service import DriftOptions, ReconcileOptions
from ._helpers import (
    _confirm_or_abort,
    check_cli_operation,
    finish_items,
    get_formatter,
    get_service,
    resolve_project_alias,
)
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors

DEFAULT_GAP_MINUTES = DRIFT_DEFAULT_GAP_MINUTES
# One week: a longer quiet period is not a cascade any more.
MAX_GAP_MINUTES = DRIFT_MAX_GAP_MINUTES

DIRECTORY_HELP = "Sync directory (must contain .keboola/); a checkout of the base branch"


def _emit_warnings(formatter: Any, result: dict[str, Any]) -> None:
    for warning in result.pop("warnings", []) or []:
        formatter.warning(escape(warning["message"]), code=warning["code"])


def _print_drift(formatter: Any, result: dict[str, Any]) -> None:
    console = formatter.console
    summary = result["summary"]
    held = summary.get("in_open_prs") or {}
    if not result["cascades"] and held:
        for number, keys in held.items():
            console.print(f"{len(keys)} config(s) already in open Drift PR #{number}.")
    elif not result["cascades"] and result.get("conflicts"):
        console.print("No Drift PR to open: the configs below are conflicts.")
    elif not result["cascades"]:
        console.print("[green]No drift.[/green] Production matches the base branch tree.")
    else:
        console.print(
            f"[bold]Drift[/bold]  {summary['changes']} change(s) in {summary['configs']} "
            f"config(s), {summary['cascades']} cascade(s) "
            f"[dim](gap {result['gap_minutes']} min)[/dim]"
        )
    for cascade in result["cascades"]:
        joins = f" -> PR #{cascade['pr']}" if cascade["pr"] else ""
        console.print(f"\n  [bold]{escape(cascade['title'])}[/bold]{joins}")
        for change in cascade["changes"]:
            when = (change["time"] or "time unknown")[:16].replace("T", " ")
            version = "deleted" if change["kind"] == "remote_deleted" else f"v{change['version']}"
            console.print(
                f"    {escape(change['config'])} {version} {escape(change['author'] or '?')} "
                f"{when} {escape(change['change_description'] or '')}"
            )
    for pr in result["prs"]:
        target = f"#{pr['pr']}" if pr.get("pr") else ""
        console.print(
            f"\n  {escape(pr['action'])} {escape(pr['branch'])} {target} {escape(pr.get('url') or '')}"
        )


def _print_reconcile(formatter: Any, result: dict[str, Any]) -> None:
    for item in result["configs"]:
        console = formatter.console
        if item["action"] == "refused":
            continue
        verb = "would overwrite" if result["status"] == "dry_run" else item["action"]
        console.print(
            f"  {escape(item['config'])}: {verb} (production version {item['remote_version']})"
        )
    refreshed = (result.get("baseline") or {}).get("refreshed") or []
    if refreshed:
        base = str(result.get("source") or "origin/<base>").split("@", 1)[0].removeprefix("origin/")
        console = formatter.console
        console.print(
            f"  Baseline refreshed for {escape(', '.join(refreshed))} in this directory's "
            f".keboola/manifest.json. Get it into {escape(base)} so the drift check sees it: the "
            "drift-reject workflow commits it back; on your machine carry it in a change "
            "('kbagent change create', then 'kbagent change finish')."
        )
    for error in result["errors"]:
        formatter.item_error(
            error.get("config") or "?", f"{error['error_code']}: {error['message']}"
        )


def register(app: typer.Typer) -> None:
    """Mount ``drift``, ``reconcile`` and ``drift-merge`` onto ``app`` (the ``sync`` group)."""

    @app.command("drift")
    def sync_drift(
        ctx: typer.Context,
        project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        gap_minutes: int = typer.Option(
            DEFAULT_GAP_MINUTES,
            "--gap-minutes",
            min=1,
            max=MAX_GAP_MINUTES,
            help="A change this many minutes or more after the previous one starts a new Drift PR",
        ),
        open_pr: bool = typer.Option(
            False,
            "--open-pr",
            help="Push kbagent-drift/... branches and open or update Drift PRs (needs git and gh)",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="With --open-pr: print the branches and PRs, change nothing"
        ),
    ) -> None:
        """Find changes made in Keboola outside git and group them into Drift PRs.

        Compares production with the base branch tree, reads each drifted
        configuration's version history (author, time, change description)
        and groups the changes into cascades: a change --gap-minutes or more
        after the previous one starts a new cascade, a config already in an
        open Drift PR joins it. Without --open-pr it only reports. With
        --open-pr it writes each cascade's remote state to a branch
        kbagent-drift/<date>-<n> and opens or updates its PR (label
        kbagent-drift). Never writes Keboola.
        """
        formatter = get_formatter(ctx)
        if dry_run and not open_pr:
            formatter.error(
                message="--dry-run needs --open-pr: without it sync drift only reads.",
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2)
        service = get_service(ctx, "sync_drift_service")
        alias = resolve_project_alias(ctx, formatter, project)
        options = DriftOptions(
            project_root=directory.resolve(),
            alias=alias,
            gap_minutes=gap_minutes,
            open_pr=open_pr,
            dry_run=dry_run,
        )
        with sync_errors(formatter):
            result = service.drift(options)
        _emit_warnings(formatter, result)
        errors = result["errors"]
        conflicts = result.get("conflicts") or []
        if not errors and not conflicts:
            if formatter.json_mode:
                formatter.output(result)
            else:
                _print_drift(formatter, result)
            return

        def render() -> None:
            _print_drift(formatter, result)
            for error in errors:
                formatter.item_error(error["branch"], f"{error['error_code']}: {error['message']}")
            for conflict in conflicts:
                formatter.item_error(conflict["config"], conflict["message"])

        # A conflict fails the run while it lasts, so the scheduled workflow is red (b5 D3).
        finish_items(
            formatter,
            result,
            failed=len(errors) + len(conflicts),
            total=len(errors) + len(conflicts) + len(result["prs"]),
            noun="items",
            summary=f"{len(result['prs'])} Drift PR(s) opened or updated.",
            render=render,
        )

    # CI-only (#1065, W20): the drift-reject workflow runs it. Hidden from the
    # default help; `kbagent context sync` documents it under "CI".
    @app.command("reconcile", hidden=True)
    def sync_reconcile(
        ctx: typer.Context,
        project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        component_id: str | None = typer.Option(
            None,
            "--component-id",
            help="Component of the one config to write back (with --config-id); "
            "default: every config of --pr",
        ),
        config_id: str | None = typer.Option(
            None,
            "--config-id",
            help="ID of the one config to write back (with --component-id)",
        ),
        pr: int | None = typer.Option(
            None,
            "--pr",
            min=1,
            help="Drift PR whose block names the configs and the versions they must still have",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Check the versions and print the plan, write nothing"
        ),
        yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
    ) -> None:
        """Write the base branch version of configs over production (rejects drift).

        A config is overwritten only while production still holds the version
        the Drift PR was built from (--pr); a newer version stops that
        config with SYNC_CONFLICT. The write is `sync push --force` limited to
        these configs (encryption, rows, If-Match). Configs added or deleted
        in Keboola are not deleted or restored. Overwrites production.
        """
        formatter = get_formatter(ctx)
        if bool(component_id) != bool(config_id):
            formatter.error(
                message="--component-id and --config-id name one config together; give both.",
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2)
        service = get_service(ctx, "sync_drift_service")
        alias = resolve_project_alias(ctx, formatter, project)
        options = ReconcileOptions(
            project_root=directory.resolve(),
            alias=alias,
            configs=(f"{component_id}/{config_id}",) if component_id and config_id else (),
            pr=pr,
            dry_run=dry_run,
        )
        with sync_errors(formatter):
            plan = service.plan_reconcile(options)
        for warning in plan.warnings:
            # Escaped for Rich only: in --json an escape would leave a backslash.
            text = warning["message"] if formatter.json_mode else escape(warning["message"])
            formatter.warning(text, code=warning["code"])
        if plan.writes_schedules:  # activates them, like `sync push --activate-schedules`
            check_cli_operation(ctx, "flow.schedule")
        if dry_run or not plan.ready:
            result = plan.to_dict(dry_run=dry_run)
        else:
            listed = ", ".join(plan.ready)
            rows = sum(len(r) for r in plan.removed_rows.values())
            deleted = f" and delete {rows} row(s) added in Keboola" if rows else ""
            _confirm_or_abort(
                formatter,
                yes,
                f"Overwrite {len(plan.ready)} production config(s) with origin/"
                f"{plan.repo.base}{deleted}: {listed}?",
            )
            with sync_errors(formatter):
                result = service.apply_reconcile(plan)
        _emit_warnings(formatter, result)
        failed = len(result["errors"])
        done = result["summary"].get("reconciled", result["summary"].get("ready", 0))
        verb = "would be overwritten" if dry_run else "overwritten"
        finish_items(
            formatter,
            result,
            failed=failed,
            total=len(result["configs"]),
            noun="configs",
            summary=f"{done} config(s) {verb}.",
            render=lambda: _print_reconcile(formatter, result),
        )

    # CI-only like `reconcile` (hidden; documented in `kbagent context sync`).
    @app.command("drift-merge", hidden=True)
    def sync_drift_merge(
        ctx: typer.Context,
        pr: list[int] = typer.Option(
            ...,
            "--pr",
            min=1,
            help="Drift PR number; repeat. The first one receives the others",
        ),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Check the PRs and print the result, change nothing"
        ),
    ) -> None:
        """Combine Drift PRs into the first one and close the others.

        Writes the other PRs' configs into the first PR's branch, unites the
        kbagent-drift blocks and closes the others with a link to the first.
        Refused (SYNC_CONFLICT) when one config carries two different base
        versions. Never writes Keboola.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_drift_service")
        with sync_errors(formatter):
            result = service.drift_merge(directory.resolve(), list(pr), dry_run=dry_run)
        _emit_warnings(formatter, result)
        if formatter.json_mode:
            formatter.output(result)
            return
        closed = ", ".join(f"#{n}" for n in result["closed"])
        if result["status"] == "dry_run":
            formatter.console.print(
                f"Would merge {closed} into #{result['target']}: {escape(result['title'])}"
            )
        else:
            formatter.success(
                f"Merged {closed} into #{result['target']}: {escape(result['title'])} "
                f"{escape(result['url'])}"
            )
