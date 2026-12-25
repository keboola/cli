"""The per-team / per-service section of ``sync report`` (#1065, W25).

Kept apart from :mod:`._sync_report` (file-size budget). Rows come from
``report["ownership"]``, built from ``OWNERS.yml``; an empty team is the
activity and failures no rule owns.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from rich.markup import escape

UNOWNED_LABEL = "(no owner)"


def _team(row: dict[str, Any]) -> str:
    return row.get("team") or UNOWNED_LABEL


def ownership_markdown(report: dict[str, Any], md: Callable[[Any], str]) -> list[str]:
    """``## Teams and services`` lines of the digest."""
    ownership = report.get("ownership") or {}
    lines = ["## Teams and services", ""]
    if not ownership.get("checked"):
        reason = ownership.get("reason") or "no OWNERS.yml"
        return [*lines, f"Not checked ({md(reason)}).", ""]
    lines += [f"_{md(ownership.get('note', ''))}_", ""]
    rows = ownership.get("services", [])
    if not rows:
        return [*lines, "No commits or failed jobs in the window.", ""]
    lines += ["| Team | Service | Config commits | Failed jobs |", "| --- | --- | ---: | ---: |"]
    lines += [
        f"| {md(_team(r))} | {md(r.get('service') or '-')} | {r['config_commits']} | {r['failures']} |"
        for r in rows
    ]
    return [*lines, ""]


def print_ownership_text(console: Any, report: dict[str, Any]) -> None:
    """Terminal view of the same section."""
    ownership = report.get("ownership") or {}
    if not ownership.get("checked"):
        reason = ownership.get("reason") or "no OWNERS.yml"
        console.print(f"\n[bold]Teams[/bold] [dim]not checked ({escape(reason)})[/dim]")
        return
    console.print("\n[bold]Teams[/bold]")
    for row in ownership.get("teams", []):
        console.print(
            f"  {escape(_team(row))}: {row['config_commits']} config commit(s), {row['failures']} failed job(s)"
        )
