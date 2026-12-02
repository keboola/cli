"""Human output and warnings for the ``state/`` snapshots of a sync tree (#1065).

``sync pull`` in a ``syncState`` tree writes read-only snapshots of table
triggers, notification subscriptions and tokens; ``sync status`` and
``sync diff`` list them as not governed. See ``services/_sync_state.py``.
"""

from __future__ import annotations

from typing import Any

from rich.markup import escape


def emit_state_warnings(formatter: Any, result: dict[str, Any]) -> None:
    """Move ``state_warnings`` of a pull result to the command's ``warnings[]``.

    A source that could not be read (``STATE_SNAPSHOT_SKIPPED``) is a warning
    entry with ``file``, ``reason`` and ``error_code`` in ``--json``, and a
    warning line on stderr in human mode. An ``--all-projects`` result emits
    every project's entries, each with a ``project`` field.
    """
    _emit(formatter, result, "")
    for alias, project_result in (result.get("projects") or {}).items():
        if isinstance(project_result, dict):
            _emit(formatter, project_result, str(alias))


def _emit(formatter: Any, result: dict[str, Any], project: str) -> None:
    for entry in result.pop("state_warnings", None) or []:
        extra = {k: v for k, v in entry.items() if k not in ("code", "message")}
        if project:
            extra["project"] = project
        message = f"{project}: {entry['message']}" if project else entry["message"]
        formatter.warning(escape(message), code=entry["code"], **extra)


def print_state_written(formatter: Any, result: dict[str, Any]) -> None:
    """One line naming the snapshot files a pull wrote (human mode)."""
    written = (result.get("state") or {}).get("written") or []
    if written:
        formatter.console.print(
            f"  State snapshots (read-only, never pushed): {escape(', '.join(written))}"
        )


def print_not_governed(formatter: Any, result: dict[str, Any]) -> None:
    """List the snapshot files ``sync status`` / ``sync diff`` found (human mode)."""
    files = [item["path"] for item in result.get("not_governed") or []]
    if files:
        formatter.console.print(
            f"[dim]Not governed (read-only snapshots, sync push never applies them): "
            f"{escape(', '.join(files))}[/dim]"
        )
