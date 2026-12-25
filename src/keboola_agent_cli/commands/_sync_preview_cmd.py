"""``kbagent sync preview`` and ``sync preview-delete`` (#1065 W24, PR mode).

Thin CLI layer over :class:`services.sync_preview_service.SyncPreviewService`.
Lives in a private module because ``commands/sync.py`` is near its size
ceiling. Mounted onto ``sync_app`` via :func:`register`, so the permission
keys are ``sync.preview`` and ``sync.preview-delete``. Filesystem-local like
``sync push``: no ``kbagent serve`` route.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..constants import PREVIEW_DEFAULT_TIMEOUT_SECONDS, PREVIEW_MIN_JOB_SECONDS
from ..services.sync_preview_service import PreviewOptions
from ..sync.ci_templates_preview import PREVIEW_MARKER
from ._helpers import (
    _confirm_or_abort,
    finish_items,
    get_formatter,
    get_service,
    resolve_project_alias,
)
from ._project_ref import PROJECT_HELP
from ._sync_check_render import _cell, _code
from ._sync_errors import sync_errors

DIRECTORY_HELP = "Sync directory (must contain .keboola/); a checkout of the pull request"
PR_HELP = "Pull request number; the dev branch is kbagent-pr-<N>"
REPO_HELP = (
    "Repository OWNER/NAME stamped on the preview branch (CI: $GITHUB_REPOSITORY); "
    "default: the git origin remote of --directory"
)


class PreviewFormat(StrEnum):
    """Human output of ``sync preview``."""

    TEXT = "text"
    MARKDOWN = "markdown"


def _duration(seconds: Any) -> str:
    if not isinstance(seconds, int | float):
        return "-"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def _tables(job: dict[str, Any], *, markdown: bool = False) -> str:
    parts = []
    for table in job["tables"]:
        rows = table["rows_count"]
        if markdown:
            parts.append(_code(table["table_id"]))
            continue
        name = table["table_id"]
        before = table.get("production_rows")
        parts.append(
            f"{name} {before if before is not None else 'unknown'} -> {rows if rows is not None else 'unknown'}"
        )
    return ", ".join(parts) or "-"


# What the PR comment says about a failed item. Never the raw message: a job
# error can quote source data, and the comment is readable by everyone who can
# read the repository, Keboola access or not. --json and the terminal keep it.
_COMMENT_TEXT = {
    "QUEUE_JOB_FAILED": "the job failed; see the job in Keboola",
    "QUEUE_JOB_TIMEOUT": "still running or not started when the preview's time ran out",
}
_COMMENT_DEFAULT = "see the job in Keboola, or the workflow run log"


def _comment_reason(error: dict[str, Any], job_status: str) -> str:
    if error.get("verification") == "failed":
        return "The output differs from the expected result."
    if error.get("verification"):
        return "The expected result could not be verified."
    if job_status == "not_pushed":
        return "not written to the preview branch (a conflict or a remote change): not run"
    return _COMMENT_TEXT.get(str(error.get("error_code")), _COMMENT_DEFAULT)


def preview_markdown(result: dict[str, Any]) -> str:
    """The pull request comment: starts with :data:`PREVIEW_MARKER`, ends with a newline.

    Everything from the pull request (names) is shown as text, never markup,
    and no job or push error message is copied in (see ``_COMMENT_TEXT``).
    """
    branch = result["branch"]
    lines = [PREVIEW_MARKER]
    status = result["status"]
    job_details = []
    if status in ("no_changes", "nothing_to_run"):
        lines.append(
            "No changed configuration to run: no dev branch was created."
            if status == "nothing_to_run"
            else "No configuration differs from the base branch: nothing to preview."
        )
    elif status == "dry_run":
        replaces = ", ".join(map(str, branch["replaces"])) or "none"
        lines.append(
            f"Dry run: would create dev branch {_code(branch['name'])} (replacing: {replaces}) "
            "and run:"
        )
        lines += [f"- {_code(label)}" for label in result["planned"]]
    else:
        where = _code(branch["name"]) + (f" (ID {branch['id']})" if branch["id"] else "")
        summary = result["summary"]
        lines += [
            "The preview failed." if result["errors"] else "The preview ran successfully.",
            "",
        ]
        comparisons = []
        multiple = sum(len(job["tables"]) for job in result["jobs"]) > 1
        for job in result["jobs"]:
            for table in job["tables"]:
                before = table.get("production_rows")
                after = table["rows_count"]
                lines += [
                    (
                        f"**{_cell(table['table_id'])}** — rows (production -> preview): "
                        f"{before if before is not None else 'unknown'} -> {after if after is not None else 'unknown'}"
                    ),
                    "",
                ]
                if table.get("reason"):
                    lines += [table["reason"], ""]
                if values := table.get("values"):
                    comparisons += [
                        *([f"Values in {_cell(table['table_id'])}", ""] if multiple else []),
                        "| Result | " + " | ".join(map(_cell, values["columns"])) + " |",
                        "|" + "---|" * (len(values["columns"]) + 1),
                    ]
                    comparisons.extend(
                        "| "
                        + " | ".join(_cell(cell).replace(" -&gt; ", " -> ") for cell in row)
                        + " |"
                        for row in values["rows"]
                    )
                    comparisons.append("")
        lines += comparisons
        job_details = [
            f"On {where}, {summary['succeeded']} of {summary['jobs']} jobs succeeded."
            if summary["jobs"] != 1
            else f"Dev branch {where}",
            "",
            "| Configuration | Status | Duration | Output tables | Job |",
            "|---|---|---|---|---|",
        ]
        statuses = {}
        for job in result["jobs"]:
            statuses[job["config"]] = job["status"]
            job_id = _cell(job["job_id"] or "-")
            link = f"[{job_id}]({job['url']})" if job["url"] else job_id
            name = _cell(job["name"] or job["config"])
            job_details.append(
                f"| {name} | {_cell(job['status'])} | {_duration(job['duration_seconds'])} "
                f"| {_tables(job, markdown=True)} | {link} |"
            )
        if result["errors"]:
            lines.append("")
        for error in result["errors"]:
            reason = _comment_reason(error, statuses.get(error["config"], ""))
            lines.append(f"- {_code(error['config'])}: {_cell(error['error_code'])}: {reason}")
    for check in result.get("verifications") or (
        [result["verification"]] if result.get("verification") else []
    ):
        lines += [
            "",
            f"Output verified for job {_code(check['job_id'])}, {check['rows']} rows matched.",
        ]
    for warning in result.get("warnings") or []:
        lines += ["", f"**{_cell(warning['code'])}**: {_cell(warning['message'])}"]
    if result["skipped"]:
        lines += ["", "Not run:"]
        lines += [f"- {_code(s['config'])}: {_cell(s['reason'])}" for s in result["skipped"]]
    if lines[-1]:
        lines.append("")
    lines += [
        "<details><summary>Jobs and preview notes</summary>",
        "",
        *job_details,
        "",
        *(f"_{note}_" for note in result["notes"]),
        "",
        "</details>",
    ]
    return "\n".join(lines) + "\n"


def _print_preview(formatter: Any, result: dict[str, Any]) -> None:
    console = formatter.console
    branch = result["branch"]
    if result["status"] == "dry_run":
        replaces = ", ".join(map(str, branch["replaces"])) or "none"
        console.print(f"Would create dev branch {branch['name']} (replacing: {replaces}) and run:")
        for label in result["planned"]:
            console.print(f"  {escape(label)}")
    for job in result["jobs"]:
        console.print(
            f"  {escape(job['name'] or job['config'])}: {job['status']} "
            f"{_duration(job['duration_seconds'])} {escape(_tables(job))} {escape(job['url'])}"
        )
        for table in job["tables"]:
            if table.get("reason"):
                console.print(table["reason"], markup=False)
            if values := table.get("values"):
                console.print(" | ".join(["Result", *values["columns"]]), markup=False)
                for row in values["rows"]:
                    console.print(" | ".join(row), markup=False)
    for skipped in result["skipped"]:
        console.print(
            f"  [dim]not run: {escape(skipped['config'])} ({escape(skipped['reason'])})[/dim]"
        )
    for warning in result.get("warnings") or []:
        formatter.warning(escape(warning["message"]), code=warning["code"])
    for error in result["errors"]:
        formatter.item_error(error["config"], f"{error['error_code']}: {error['message']}")


def _preview_summary(result: dict[str, Any]) -> str:
    status = result["status"]
    if status == "dry_run":
        return f"{len(result['planned'])} config(s) would run in {result['branch']['name']}."
    if status in ("no_changes", "nothing_to_run"):
        return "0 config(s) run: nothing to preview."
    summary = result["summary"]
    return f"{summary['jobs']} job(s) run in {result['branch']['name']}: {summary['succeeded']} succeeded."


def register(app: typer.Typer) -> None:
    """Mount ``preview`` and ``preview-delete`` onto ``app`` (the ``sync`` group)."""

    @app.command("preview")
    def sync_preview(
        ctx: typer.Context,
        pr: int = typer.Option(..., "--pr", min=1, help=PR_HELP),
        project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        repo: str | None = typer.Option(None, "--repo", help=REPO_HELP),
        values: bool = typer.Option(
            False,
            "--values",
            help="Include small table values for all repository readers (private GitHub only).",
        ),
        verify_output_file: Path | None = typer.Option(
            None,
            "--verify-output",
            help="Check one small output against a trusted JSON contract (table_id, columns, rows).",
        ),
        run_flows: bool = typer.Option(
            False,
            "--run-flows",
            help="Also run changed flows (a flow can start extractors and writers)",
        ),
        timeout: int = typer.Option(
            PREVIEW_DEFAULT_TIMEOUT_SECONDS,
            "--timeout",
            min=PREVIEW_MIN_JOB_SECONDS,
            help="Seconds all jobs together may take; a job still running keeps running",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Name the branch and the configs that would run, write nothing"
        ),
        output_format: PreviewFormat = typer.Option(
            PreviewFormat.TEXT,
            "--format",
            help=(
                "text (default) or markdown: a pull-request comment that starts with the "
                f"line '{PREVIEW_MARKER}'. --json returns the same data structured"
            ),
        ),
    ) -> None:
        """Run a pull request's changed transformations in a Keboola dev branch.

        Deletes the dev branch kbagent-pr-<N> an earlier preview of this
        repository and PR left (only a branch carrying kbagent's stamp; refused
        while it has running jobs), creates it again, pushes a copy of the tree
        into it ('sync push --branch', never deleting; the working tree is not
        changed) and runs the changed transformations there one after another
        (flows too with --run-flows; extractors and writers never). Reports each
        job's status, duration and the row counts of the tables it wrote. A job
        still running at --timeout keeps running (never killed) and the rest are
        not started. Writes Keboola and costs job time. Exits 1 when a job failed.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_preview_service")
        alias = resolve_project_alias(ctx, formatter, project)
        options = PreviewOptions(
            project_root=directory.resolve(),
            alias=alias,
            pr=pr,
            repo=repo,
            run_flows=run_flows,
            verify_output_file=verify_output_file,
            values=values,
            timeout=float(timeout),
            dry_run=dry_run,
        )
        with sync_errors(formatter):
            result = service.preview(options)

        def render() -> None:
            if output_format == PreviewFormat.MARKDOWN:
                formatter.console.print(
                    preview_markdown(result), markup=False, highlight=False, soft_wrap=True, end=""
                )
            else:
                _print_preview(formatter, result)

        failed = len(result["errors"])
        finish_items(
            formatter,
            result,
            failed=failed,
            total=max(len(result["jobs"]), failed),
            noun="jobs",
            summary=_preview_summary(result),
            render=render,
            headline_to_stderr=output_format == PreviewFormat.MARKDOWN,
        )

    @app.command("preview-delete")
    def sync_preview_delete(
        ctx: typer.Context,
        pr: int = typer.Option(..., "--pr", min=1, help=PR_HELP),
        project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        repo: str | None = typer.Option(None, "--repo", help=REPO_HELP),
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Git checkout whose origin names the repository"
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Name the branch that would be deleted, delete nothing"
        ),
        yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
    ) -> None:
        """Delete the preview dev branch kbagent-pr-<N> of a closed pull request.

        Deletes only dev branches named exactly kbagent-pr-<N> that carry
        kbagent's stamp for this repository and PR, never the default branch;
        an unstamped one is refused (PREVIEW_BRANCH_FOREIGN) and kept. Refused
        (PREVIEW_BRANCH_BUSY) while a job runs in it:
        kbagent never kills jobs. A missing branch is not an error (status
        not_found), so it can run on every pull request close.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_preview_service")
        alias = resolve_project_alias(ctx, formatter, project)
        if not dry_run:
            _confirm_or_abort(
                formatter,
                yes,
                f"Delete the preview dev branch kbagent-pr-{pr} of project '{alias}'?",
            )
        with sync_errors(formatter):
            result = service.delete_preview(
                alias, pr, repo=repo, directory=directory.resolve(), dry_run=dry_run
            )
        if formatter.json_mode:
            formatter.output(result)
            return
        ids = ", ".join(map(str, result["branch_ids"]))
        if result["status"] == "not_found":
            formatter.success(f"No preview branch {result['branch_name']}: nothing to delete.")
        elif result["status"] == "dry_run":
            formatter.console.print(f"Would delete {result['branch_name']} (ID {ids}).")
        else:
            formatter.success(f"Deleted the preview branch {result['branch_name']} (ID {ids}).")
