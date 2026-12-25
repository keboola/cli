"""``kbagent sync doctor`` (#1065, PR mode): is the repository ready?

Declared here (file-size budget of ``commands/sync.py``) and mounted onto the
``sync`` group by :func:`register`, so its permission key is ``sync.doctor``.
Read-only and filesystem-local like ``sync ci-init`` (it also reads GitHub
through ``gh``): no ``kbagent serve`` route.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..sync.coverage import COVERAGE_LINE
from ._helpers import finish_items, get_formatter, get_service, resolve_project_alias_or_none
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors


class Workflow(StrEnum):
    CHECK = "check"
    DRIFT = "drift"
    DIGEST = "digest"
    PREVIEW = "preview"
    APPLY = "apply"
    DELETIONS = "apply-deletions"
    REJECT = "drift-reject"


_LABEL = {
    "pass": "[green]PASS[/green]",
    "warn": "[yellow]WARN[/yellow]",
    "fail": "[red]FAIL[/red]",
    "skip": "[dim]SKIP[/dim]",
}


def run_doctor(
    ctx: typer.Context,
    formatter: Any,
    directory: Path,
    project: str | None,
    environment: str | None = None,
    workflow: str | None = None,
) -> dict[str, Any]:
    """Run the doctor for *directory*; errors are reported and exit (``sync_errors``)."""
    alias = resolve_project_alias_or_none(ctx, formatter, project)
    service = get_service(ctx, "sync_doctor_service")
    with sync_errors(formatter):
        if workflow is not None:
            return service.run(directory, alias=alias, workflow=workflow)
        return service.run(directory, alias=alias, environment=environment)


def print_doctor(formatter: Any, report: dict[str, Any]) -> None:
    """Human view: one line per check, the fix under each WARN / FAIL / SKIP."""
    console = formatter.console
    if report.get("workflow"):
        console.print(f"Storage credential for {escape(report['workflow'])}")
    else:
        repo = report.get("repository") or "no GitHub repository"
        console.print(
            f"PR-mode doctor: {escape(report['directory'])} ({escape(repo)}, base branch "
            f"'{escape(report['base_branch'])}', environment '{escape(report['environment'])}')"
        )
        console.print(
            "KBAGENT_PREVIEW_VALUES=1 shares small table values with everyone who can read the private repository (off by default)."
        )
    for check in report["checks"]:
        console.print(
            f"  {_LABEL.get(check['status'], check['status'])} {escape(check['check'])}: "
            f"{escape(check['message'])}"
        )
        if check.get("fix") and check["status"] != "pass":
            console.print(f"       fix: {escape(check['fix'])}", style="dim")
    if not report.get("ok") and not report["summary"]["failed"]:
        skipped = ", ".join(report.get("skipped_checks") or []) or "the GitHub checks"
        console.print(
            f"\nNot fully checked (skipped: {skipped}): no failure found, but this is not a "
            "clean bill of health.",
            markup=False,
        )
    console.print(f"\n{COVERAGE_LINE}", style="dim", markup=False)


def doctor_headline(report: dict[str, Any]) -> str:
    """HO2 wording: ``<N> check(s) run, <details>.``"""
    s = report["summary"]
    return (
        f"{s['total']} check(s) run, {s['passed']} passed, {s['warnings']} warning(s), "
        f"{s['skipped']} skipped."
    )


def register(app: typer.Typer) -> None:
    """Mount ``doctor`` onto the ``sync`` group's app."""

    @app.command("doctor")
    def sync_doctor(
        ctx: typer.Context,
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Sync directory (contains .keboola/)"
        ),
        project: str | None = typer.Option(
            None,
            "--project",
            "-p",
            help=f"{PROJECT_HELP}. Without a project the token and marker checks are skipped",
        ),
        workflow: Workflow | None = typer.Option(
            None,
            "--workflow",
            help="Only verify the supplied project credential for check, drift, digest, preview, apply, apply-deletions or drift-reject.",
        ),
        environment: str | None = typer.Option(
            None,
            "--environment",
            help="GitHub Environment of the apply workflow (default: the one the workflow "
            "names, else keboola-production)",
        ),
    ) -> None:
        """Check that a PR-mode repository is ready: GitHub settings, workflows, project.

        Each check is PASS, WARN, FAIL or SKIP with the exact command that fixes
        it: secrets KBC_TOKEN and KBC_TOKEN_READONLY (names only, through gh),
        the recommended KBAGENT_PUSH_TOKEN, variable KBC_STORAGE_API_URL, the
        GitHub Environment and its required reviewers, "Allow GitHub Actions to
        create and approve pull requests", branch protection of the base branch
        and whether the github-actions bot can push, the workflow files against
        'sync ci-init' and the kbagent version they pin, the token's project
        against the manifest, and the project marker. Writes nothing. Exits 1
        when a check fails.
        """
        if workflow is not None and environment is not None:
            raise typer.BadParameter("--workflow and --environment cannot be combined.")
        formatter = get_formatter(ctx)
        report = run_doctor(ctx, formatter, directory, project, environment, workflow)
        finish_doctor(formatter, report)


def finish_doctor(
    formatter: Any, result: dict[str, Any], report: dict[str, Any] | None = None
) -> None:
    """Output *result* (the doctor report, or a result that carries it); exit 1 on a failed check.

    One HO2 headline; ``--json`` gets *result* as the envelope's data.
    """
    report = report or result
    summary = report["summary"]
    finish_items(
        formatter,
        result,
        failed=summary["failed"],
        total=summary["total"],
        noun="checks",
        summary=doctor_headline(report),
        render=lambda: print_doctor(formatter, report),
    )
