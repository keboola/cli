"""Human output for the remote-only rows of ``sync diff`` and the rows a push delete covers.

Split out of ``commands/sync.py``, which is at its size ceiling (sync group 3).
The never-fetched / orphaned warnings moved here too (#1065).
``remote_only_rows[]`` lists rows added on the remote (in the UI) under a
config the tree tracks (D5); a ``deleted`` config change lists the rows its
DELETE removes with it as ``covered_rows`` (D3).
"""

from __future__ import annotations

from typing import Any

from rich.markup import escape

from ..constants import SYNC_ORPHAN_PREVIEW_LIMIT
from ..sync.branch_scope import REASON_PROMOTED


def has_remote_only(result: dict[str, Any]) -> bool:
    """True iff a diff result lists a remote-only config or row."""
    return bool(result.get("remote_only") or result.get("remote_only_rows"))


def print_remote_only_rows(formatter: Any, result: dict[str, Any]) -> None:
    """Print the remote-only rows of a diff result (``sync pull`` fetches them)."""
    rows = result.get("remote_only_rows") or []
    if not rows:
        return
    formatter.console.print(
        f"[bold]Remote-only rows ({len(rows)} new, run 'sync pull' to fetch):[/bold]"
    )
    for row in rows:
        label = escape(f"{row['component_id']}/{row['parent_config_id']}/{row['row_name']}")
        formatter.console.print(f"  [cyan]+ NEW ROW {label}[/cyan]")


def covered_suffix(change: dict[str, Any]) -> str:
    """`` (with N rows)`` for a config delete that removes its rows too, else ``""``."""
    covered = change.get("covered_rows") or []
    return f" (with {len(covered)} row{'s' if len(covered) != 1 else ''})" if covered else ""


def print_moves(formatter: Any, result: dict[str, Any]) -> None:
    """Print the hand-moved config dirs of a diff or push result (#792 I).

    A move is no change of its own, so a pure move would otherwise read as
    "No differences."; an ambiguous move says what to do.
    """
    for move in result.get("moves") or []:
        label = escape(f"{move['component_id']}/{move['config_id']}")
        formatter.console.print(
            f"  > MOVED {label}: {escape(move['moved_from'])} -> {escape(move['moved_to'])}"
        )
    for item in result.get("ambiguous_moves") or []:
        formatter.console.print(f"  [yellow]! AMBIGUOUS MOVE {escape(item['message'])}[/yellow]")
    for item in result.get("identity_conflicts") or []:
        formatter.console.print(f"  [yellow]! IDENTITY CONFLICT {escape(item['message'])}[/yellow]")


def format_never_fetched(formatter: Any, never_fetched: list[dict]) -> None:
    """Warn about manifest entries that were registered but never materialized."""
    if not never_fetched:
        return
    formatter.console.print(
        f"\n  [yellow]Warning: {len(never_fetched)} manifest entr"
        f"{'y was' if len(never_fetched) == 1 else 'ies were'} registered but "
        f"never fetched (no local files). They are excluded from push planning "
        f"-- run 'kbagent sync pull' to materialize them:[/yellow]"
    )
    for item in never_fetched:
        formatter.console.print(
            f"    ? {item.get('component_id')}/{item.get('config_id')}  "
            f"[dim]{item.get('path', '')}[/dim]"
        )


def format_orphaned(formatter: Any, orphaned: list[dict]) -> None:
    """Warn about configs excluded because they belong to another branch's tree.

    ``sync pull --branch <dev>`` re-targets the whole manifest, so this list is
    project-sized in the case that matters (issue #649) -- print a preview and
    collapse the tail into a count.
    """
    promoted = [item for item in orphaned if item.get("reason") == REASON_PROMOTED]
    if promoted:
        formatter.console.print(
            f"\n  [dim]{len(promoted)} config dir(s) of this tree are also tracked on the "
            f"branch they were promoted to with 'sync push --branch'; nothing to do.[/dim]"
        )
    orphaned = [item for item in orphaned if item.get("reason") != REASON_PROMOTED]
    if not orphaned:
        return
    formatter.console.print(
        f"\n  [yellow]Warning: {len(orphaned)} config(s) belong to a different branch "
        f"than the one being synced. They are excluded from the diff and from push "
        f"planning -- run 'kbagent sync pull' to re-target the manifest to this "
        f"branch, or remove the stale directory:[/yellow]"
    )
    for item in orphaned[:SYNC_ORPHAN_PREVIEW_LIMIT]:
        formatter.console.print(
            f"    ? {item.get('component_id')}/{item.get('config_id')}  "
            f"[dim]{item.get('path', '')} -- {item.get('hint', '')}[/dim]"
        )
    remaining = len(orphaned) - SYNC_ORPHAN_PREVIEW_LIMIT
    if remaining > 0:
        formatter.console.print(f"    [dim]... and {remaining} more[/dim]")
