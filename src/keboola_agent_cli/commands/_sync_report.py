"""The ``kbagent sync report`` command (#1065, PR mode).

Lives in a private module because ``commands/sync.py`` is near the commands
hard ceiling (CONTRIBUTING.md file-size budgets). Mounted flat onto
``sync_app`` via :func:`register`, so the permission key stays
``sync.report``. Filesystem-local like ``sync status``: no ``kbagent serve``
route.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..services.sync_report_service import ReportOptions
from ..sync.coverage import COVERAGE_LINE
from ._helpers import finish_items, get_formatter, get_service, resolve_project_alias_or_none
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors
from ._sync_report_owners import ownership_markdown, print_ownership_text

DEFAULT_DAYS = 7
DEFAULT_STALE_DAYS = 90
# Ten years: far beyond any git history worth reporting, and far from datetime limits.
MAX_DAYS = 3650
# The sections read from Keboola: failures and untriggered flows.
KEBOOLA_SECTIONS = 2
# Long lists are cut in the human views; --json always carries every item.
TOP = 10


class ReportFormat(StrEnum):
    """Human output of ``sync report``."""

    text = "text"
    markdown = "markdown"


def _drift_check(drift: dict) -> str:
    checked = drift["last_success_at"] or drift["freshness"]
    warning = " (over 24 hours ago)" if drift["freshness"] == "stale" else ""
    if drift["freshness"] != "fresh":
        warning += ". Warning: run kbagent-drift.yml manually for an immediate check."
    return f"Last successful drift check: {checked}{warning}"


def _md(value: Any) -> str:
    """Text from git, GitHub or Keboola made safe for a markdown line or table cell.

    An author name or a commit subject may hold ``|`` (breaks a table row),
    backticks (open a code span) or a newline (ends the line).
    """
    text = " ".join(str(value if value is not None else "").split())
    for char in ("\\", "|", "`", "*", "_", "[", "]", "<", ">"):
        text = text.replace(char, f"\\{char}")
    return text


def _version_suffix(job: dict[str, Any], prefix: str) -> str:
    """`` version N`` for a job that recorded its configuration version, else nothing."""
    version = job.get("config_version")
    return "" if version is None else f"{prefix}{_md(version)}"


def _decision(row: dict[str, Any]) -> str:
    current = row.get("open_pr_url") or "pending rescan"
    return f"{row['path']} since {row['since']} · closed {row['closed_pr_url']} · current {current} · {row['next_step']}"


def render_markdown(report: dict[str, Any]) -> str:
    """The weekly digest: plain markdown, fit to commit to the repo or to post."""
    window = report["window"]
    activity = report["activity"]
    drift = report["drift"]
    glass = report["direct_writes"]
    failures = report["failures"]
    unowned = report["unowned"]
    lines = [
        f"# Sync report: last {window['days']} day(s)",
        "",
        f"Window: {window['from'][:16]} to {window['to'][:16]} UTC. "
        f"Project ID {report['project_id']}"
        + (f" ({_md(report['project_alias'])})" if report["project_alias"] else "")
        + ".",
        "",
        f"_{COVERAGE_LINE}_",
        "",
        "## Activity",
        "",
        f"_{activity['note']}_",
        "",
    ]
    if not activity.get("git_available", True):
        lines += ["Git history was not read.", ""]
    lines += [
        f"- Commits: {activity['commits']}",
        f"- Merged PRs: {len(activity['merged_prs'])}",
        f"- Configurations touched: {len(activity['configs_touched'])}",
        "",
    ]
    if pending := report.get("undecided_drift"):
        lines += ["## Undecided drift", "", *(f"- {_md(_decision(row))}" for row in pending), ""]
    if paths := report.get("existing_plaintext_credentials"):
        lines += [
            "## Existing plaintext credentials",
            "",
            *(f"- {_md(path)}" for path in paths),
            "",
        ]
    if stopped := report.get("stopped_before_production"):
        lines += ["## Stopped before production", ""]
        for pr in stopped:
            links = ", ".join(f"[{c['name']}]({c['run_url']})" for c in pr["failed_checks"])
            lines.append(
                f"- #{pr['number']} {_md(pr['title'])} · {_md(pr['author'])} · {pr['state']} · {links}"
            )
        lines.append("")
    if evidence := report.get("apply_evidence"):
        lines += [
            "## Applied changes",
            "",
            "Actor is self-declared. Apply status does not establish output correctness.",
            "",
            _totals(evidence),
            "",
            "| Change | Mode | Agent | Delegated by | Apply | Receipt |",
            "|---|---|---|---|---|---|",
        ]
        for item in sorted(evidence, key=_successful):
            for change in item.get("changes") or [None]:
                actor = change["actor"] if change else item["actor"]
                cells = [
                    _change_label(change) if change else item["description"],
                    actor.get("mode"),
                    actor.get("agent"),
                    actor.get("delegated_by"),
                    item["status"],
                    item["receipt"],
                ]
                lines.append("| " + " | ".join(_md(value or "unknown") for value in cells) + " |")
        lines.append("")
    if activity["authors"]:
        lines += ["| Author | Commits |", "| --- | ---: |"]
        lines += [f"| {_md(a['author'])} | {a['commits']} |" for a in activity["authors"][:TOP]]
        lines.append("")
    if activity["folders"]:
        lines += ["| Folder | Commits |", "| --- | ---: |"]
        lines += [f"| {_md(f['folder'])} | {f['commits']} |" for f in activity["folders"][:TOP]]
        lines.append("")
    for pr in activity["merged_prs"][:TOP]:
        tag = " (drift)" if pr["drift"] else ""
        lines.append(f"- #{pr['number']} {_md(pr['subject'])}{tag}")
    if activity["merged_prs"]:
        lines.append("")
    github = drift["github"]
    lines += [
        "## Drift",
        "",
        f"- {_drift_check(drift)}",
        f"- Drift commits: {drift['commits']}",
        f"- Drift PRs merged: {len(drift['merged_prs'])}",
    ]
    if github["checked"]:
        lines += [
            f"- Drift PRs open now: {github['open']}",
            (
                f"- Drift PRs opened / merged / closed unmerged in the window: "
                f"{github['opened_in_window']} / {github['merged_in_window']} / "
                f"{github['closed_unmerged_in_window']}"
            ),
        ]
    else:
        lines.append(f"- GitHub Drift PRs not counted: {_md(github.get('reason'))}")
    lines += ["", "## Direct writes", ""]
    if not glass["log_present"]:
        lines.append("No direct write log in this tree.")
    elif not glass["entries"]:
        lines.append("None in the window.")
    for entry in glass["entries"]:
        lines.append(
            f"- {entry['time'][:16]} {_md(entry.get('user') or '?')}: "
            f"{_md(entry.get('command') or '')} ({_md(entry.get('reason') or 'no reason given')})"
            f", outcome {_md(entry.get('outcome') or 'unknown')}"
        )
    lines += ["", "## Failures", ""]
    if not failures["checked"]:
        lines.append("Not checked (no project, or the job listing failed).")
    elif not failures["jobs"]:
        lines.append("No job ended in error in the window.")
    for job in failures["jobs"]:
        cause = f"PR #{job['pr']}" if job.get("pr") else _md(job.get("pr_reason") or "")
        lines.append(
            f"- Job {_md(job['job_id'])} {_md(job['component_id'])}/{_md(job['config_id'])}"
            f"{_version_suffix(job, ' version ')}: {cause}"
        )
    if failures.get("truncated"):
        lines.append("- (more failed jobs than one listing returns; older ones not shown)")
    lines += ["", *ownership_markdown(report, _md)]
    lines += ["", "## Unowned production", ""]
    lines.append(
        "Flows without an owner (no OWNERS.yml rule): "
        + (
            ", ".join(
                f"{_md(f['name'])} ({_md(f['config_id'])})" for f in unowned["ownerless_flows"]
            )
            or "none"
            if unowned.get("owners_checked")
            else "not checked (no valid OWNERS.yml)"
        )
        + "."
    )
    lines.append(
        "Flows without a trigger (no schedule, no table trigger): "
        + (
            ", ".join(
                f"{_md(f['name'])} ({_md(f['config_id'])})" for f in unowned["untriggered_flows"]
            )
            or "none"
            if unowned["triggers_checked"]
            else "not checked"
        )
        + " (cross-project triggers not checked)."
    )
    lines.append(
        f"Stale flows (no commit for {unowned['stale_days']} day(s) and no description): "
        + (
            ", ".join(f"{_md(f['name'])} ({_md(f['config_id'])})" for f in unowned["stale_flows"])
            or "none"
            if unowned["stale_flows_checked"]
            else "not checked"
        )
        + "."
    )
    return "\n".join(lines) + "\n"


def _print_text(formatter: Any, report: dict[str, Any]) -> None:
    """Human view: the same sections as the digest, styled for a terminal."""
    console = formatter.console
    window = report["window"]
    activity = report["activity"]
    console.print(
        f"[bold]Sync report[/bold] last {window['days']} day(s) "
        f"[dim]({escape(window['from'][:16])} to {escape(window['to'][:16])} UTC)[/dim]"
    )
    console.print(COVERAGE_LINE, style="dim", markup=False)
    console.print(f"\n[bold]Activity[/bold] [dim]{escape(activity['note'])}[/dim]")
    console.print(
        f"  {activity['commits']} commit(s), {len(activity['merged_prs'])} merged PR(s), "
        f"{len(activity['configs_touched'])} configuration(s) touched"
    )
    for author in activity["authors"][:TOP]:
        console.print(f"  {escape(author['author'])}: {author['commits']}")
    for folder in activity["folders"][:TOP]:
        console.print(f"  [dim]folder[/dim] {escape(folder['folder'])}: {folder['commits']}")
    if pending := report.get("undecided_drift"):
        console.print("[yellow]Undecided drift[/yellow]")
        for row in pending:
            console.print(escape(_decision(row)))
    if paths := report.get("existing_plaintext_credentials"):
        console.print("[yellow]Existing plaintext credentials[/yellow]")
        for path in paths:
            console.print(escape(path))
    if stopped := report.get("stopped_before_production"):
        console.print("[bold]Stopped before production[/bold]")
        for pr in stopped:
            links = "\n".join(f"  {item['name']} {item['run_url']}" for item in pr["failed_checks"])
            title = " ".join(pr["title"].split())
            console.print(
                f"#{pr['number']} {title} · {pr['author']} · {pr['state']}\n{links}",
                markup=False,
                highlight=False,
                emoji=False,
                soft_wrap=True,
            )
    evidence = report.get("apply_evidence", [])
    if evidence:
        console.print(_totals(evidence))
    for item in sorted(evidence, key=_successful):
        console.print(
            escape(
                f"Apply {item['status']} (self-declared actor) {item['description']} · {item['receipt']}"
            )
        )
        for change in item.get("changes", []):
            actor = change["actor"]
            console.print(
                escape(
                    f"  {_change_label(change)} · {actor['mode']} {actor.get('agent', '')} {actor.get('delegated_by', '')}"
                )
            )
    drift = report["drift"]
    github = drift["github"]
    console.print(
        f"\n[bold]Drift[/bold]  {drift['commits']} commit(s), "
        f"{len(drift['merged_prs'])} merged Drift PR(s)"
        + (f", {github['open']} open on GitHub" if github["checked"] else "")
    )
    console.print(_drift_check(drift))
    glass = report["direct_writes"]
    console.print(f"\n[bold]Direct writes[/bold]  {glass['count']}")
    for entry in glass["entries"][:TOP]:
        console.print(
            f"  {escape(entry['time'][:16])} {escape(str(entry.get('user') or '?'))}: "
            f"{escape(str(entry.get('command') or ''))} "
            f"[dim]({escape(str(entry.get('outcome') or 'unknown'))})[/dim]"
        )
    failures = report["failures"]
    console.print(
        "\n[bold]Failures[/bold]  "
        + (f"{len(failures['jobs'])} job(s) in error" if failures["checked"] else "not checked")
    )
    for job in failures["jobs"][:TOP]:
        cause = f"PR #{job['pr']}" if job.get("pr") else (job.get("pr_reason") or "")
        console.print(
            f"  {escape(job['job_id'])} {escape(job['component_id'])}/"
            f"{escape(job['config_id'])}{escape(_version_suffix(job, ' v'))}: {escape(cause)}"
        )
    print_ownership_text(console, report)
    unowned = report["unowned"]
    ownerless = unowned.get("ownerless_flows", [])
    console.print(
        "\n[bold]Unowned production[/bold]  "
        + (
            f"{len(ownerless)} flow(s) without an owner"
            if unowned.get("owners_checked")
            else "owners not checked (no valid OWNERS.yml)"
        )
        + f", {len(unowned['untriggered_flows'])} flow(s) without a trigger"
        + ("" if unowned["triggers_checked"] else " [dim](triggers not checked)[/dim]")
        + f", {len(unowned['stale_flows'])} stale flow(s)"
    )
    for title, flows in (
        ("no owner", ownerless),
        ("no trigger", unowned["untriggered_flows"]),
        ("stale", unowned["stale_flows"]),
    ):
        for flow in flows[:TOP]:
            console.print(
                f"  [dim]{title}[/dim] {escape(flow['name'])} ({escape(flow['config_id'])})"
            )


def register(app: typer.Typer) -> None:
    """Mount the ``report`` command onto ``app`` (the ``sync`` Typer group)."""

    @app.command("report")
    def sync_report(
        ctx: typer.Context,
        directory: Path = typer.Option(
            Path("."), "--directory", "-d", help="Sync directory (must contain .keboola/)"
        ),
        project: str | None = typer.Option(
            None,
            "--project",
            "-p",
            help=f"{PROJECT_HELP}. Without any project, only the git sections run.",
        ),
        days: int = typer.Option(
            DEFAULT_DAYS,
            "--days",
            min=1,
            max=MAX_DAYS,
            help="Window length in days, ending now",
        ),
        stale_days: int = typer.Option(
            DEFAULT_STALE_DAYS,
            "--stale-days",
            min=1,
            max=MAX_DAYS,
            help="A flow with no commit for this many days and no description is unowned",
        ),
        output_format: ReportFormat = typer.Option(
            ReportFormat.text,
            "--format",
            help="text (terminal) | markdown (a weekly digest to commit or post)",
        ),
    ) -> None:
        """Report who changes what, how often, and what breaks in a sync tree.

        Reads the git history of the sync directory (commits and merged PRs
        per author and folder, Drift PRs, flows nobody touched), the
        direct write log, and from Keboola the jobs that ended in error, each
        joined to the PR that made the configuration version it ran. Commit
        counts are activity, not productivity. Read-only.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_report_service")
        alias = resolve_project_alias_or_none(ctx, formatter, project)
        options = ReportOptions(
            project_root=directory.resolve(),
            alias=alias,
            days=days,
            stale_days=stale_days,
        )
        with sync_errors(formatter):
            report = service.build_report(options)

        for warning in report.pop("warnings", []):
            formatter.warning(escape(warning["message"]), code=warning["code"])
        errors = report.get("errors", [])
        if formatter.json_mode and output_format is ReportFormat.markdown:
            report["markdown"] = render_markdown(report)

        def render() -> None:
            if output_format is ReportFormat.markdown:
                formatter.console.print(
                    render_markdown(report),
                    markup=False,
                    highlight=False,
                    emoji=False,
                    soft_wrap=True,
                    end="",
                )
            else:
                _print_text(formatter, report)
            for err in errors:
                formatter.item_error(err["section"], f"{err['error_code']}: {err['message']}")

        if not errors:
            # A clean report ends without a headline: the markdown digest on
            # stdout stays a file that can be committed as it is.
            if formatter.json_mode:
                formatter.output(report)
            else:
                render()
            return
        # A failed Keboola read: the whole report first, then exit 1 (INV-3).
        # One section can have several entries (a version read per
        # configuration), so the headline counts sections, not entries.
        failed_sections = len({err["section"] for err in errors})
        finish_items(
            formatter,
            report,
            failed=failed_sections,
            total=KEBOOLA_SECTIONS,
            noun="Keboola report sections",
            summary=f"{KEBOOLA_SECTIONS - failed_sections} Keboola report section(s) read.",
            render=render,
        )


def _successful(item: dict) -> bool:
    return item.get("status") == "ok" and not any(
        c.get("direct_commits")
        or c.get("match") == "unconfirmed"
        or c["has_error"]
        or c["history_status"] == "mismatch"
        or c["output_verification"] == "failed"
        for c in item.get("changes", [])
    )


def _totals(items: list[dict]) -> str:
    partial = sum(i["status"] == "partial" for i in items)
    return f"Applies {len(items)} · partial {partial} · exceptions {sum(not _successful(i) for i in items)}"


def _change_label(change: dict) -> str:
    prs = ", ".join(f"#{pr}" for pr in change["candidate_prs"]) or "?"
    check = f"history {change['history_status']} · data {change['output_verification']}"
    if change.get("history_reason"):
        check = f"{change['history_reason']} · data {change['output_verification']}"
    if change["change_type"] == "deleted":
        prs = (
            f"PR #{change['pr']}"
            if change["pr"]
            else f"PR unconfirmed ({change.get('reason') or change['match']})"
        )
        prs += f" · PR author {change.get('pr_author') or 'unknown'} · workflow started by {change.get('workflow_actor') or 'unknown'}"
        target = f"config {change['config_id']}"
        if change["is_row"]:
            target += f" row {change['row_id'] or '?'}"
        if change["has_error"]:
            return f"{target} deletion failed · {prs}"
        if not change["is_row"]:
            return f"{target} v{change['version_before']} · {change['history_reason']} · {prs}"
        return f"{target} deleted · parent v{change['version_before']} → {change['written_version'] or '?'} · {check} · {prs}"
    job = change["verification"].get("job_id")
    if job:
        check += f" job {job}"
    if later := change.get("confirmed_later"):
        check += f" GitHub confirmed #{later['pr']} after apply"
    if change["has_error"]:
        check += " WRITE ERROR"
    for sha in change["direct_commits"]:
        check += f" direct {sha[:12]}"
    return f"{check} · {prs} ({change['match']}) {change['config_id']} {change['change_type']} v{change['version_before']} → {change['written_version'] or '?'}"
