"""``kbagent sync pr-mode-status`` and the marker warnings of ``sync init`` (#1065 W17).

Declared here (file-size budget of ``commands/sync.py``) and mounted onto the
``sync`` group by :func:`register`, so it shares the group's permission
namespace (``sync.pr-mode-status``) and ``--help``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..services.pr_mode_marker import MARKER_NOT_WRITTEN_CODE, MARKER_REPLACED_CODE
from ._helpers import get_formatter, get_service
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors


def sync_pr_mode_status(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    directory: Path = typer.Option(
        Path("."),
        "--directory",
        "-d",
        help="Sync directory to compare with the marker (default: the current folder)",
    ),
) -> None:
    """Show whether a project is in PR mode: its marker, and whether this tree is the one.

    The marker (Storage branch metadata KBC.kbagent.prMode on the default
    branch) is written by 'sync init --pr-mode' and removed by
    'sync init --adopt-existing --no-pr-mode'. Every kbagent write outside the
    marked tree reads it: PR-mode commands refuse (PR_MODE_PROJECT), other
    writes get a NOT_GOVERNED warning. A guard rail, not security.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sync_service")
    with sync_errors(formatter):
        result = service.pr_mode_status(project, directory.resolve())
    if formatter.json_mode:
        formatter.output(result)
        return
    marker = result["marker"]
    if marker is None:
        formatter.success(
            f"Project '{escape(result['project_alias'])}': PR mode off "
            f"(no {result['marker_key']} marker)."
        )
    else:
        formatter.success(f"Project '{escape(result['project_alias'])}': PR mode on.")
        if not marker.get("valid", True):
            formatter.warning(
                "Its marker value is not valid, so nothing of it is shown. Set it again with "
                "'kbagent sync init --adopt-existing --pr-mode' in the PR-mode tree."
            )
            return
        formatter.console.print(f"  Repository: {escape(marker['repo'] or '(none recorded)')}")
        formatter.console.print(f"  Sync directory: {escape(marker['sync_dir'])}")
        formatter.console.print(
            f"  Enabled: {escape(marker['enabled_at'])} by {escape(marker['enabled_by'])}"
        )
    tree = result["tree"]
    if tree is not None:
        state = "PR mode on" if tree["pr_mode"] else "PR mode off"
        formatter.console.print(f"  Local tree: {escape(tree['directory'])} ({state})")
        if "matches_marker" in tree:
            formatter.console.print(
                "  This tree is the marked one."
                if tree["matches_marker"]
                else "  This tree is NOT the marked one."
            )


def warn_marker(formatter: Any, marker: dict[str, Any] | None) -> None:
    """The warnings of the project marker step of ``sync init``."""
    if not marker:
        return
    if marker.get("status") == "failed":
        formatter.warning(
            "The PR-mode project marker was not changed: "
            f"{escape(str(marker.get('error')))}. The local tree is set up; run the same "
            "'sync init --adopt-existing' command again to retry.",
            code=MARKER_NOT_WRITTEN_CODE,
        )
    elif marker.get("status") == "replaced":
        previous = marker.get("previous") or {}
        formatter.warning(
            "The project's PR-mode marker named another tree "
            f"({escape(str(previous.get('repo')))}, {escape(str(previous.get('sync_dir')))}); "
            "it now names this one.",
            code=MARKER_REPLACED_CODE,
            previous=previous,
        )
    legacy = marker.get("legacy_marker") or {}
    if legacy.get("status") == "failed" and marker.get("status") != "failed":
        formatter.warning(
            f"The old beta marker {escape(str(legacy.get('key')))} could not be checked or "
            f"deleted: {escape(str(legacy.get('error')))}. Run the same 'sync init "
            "--adopt-existing' command again to retry.",
            code=MARKER_NOT_WRITTEN_CODE,
        )


def register(app: typer.Typer) -> None:
    """Mount ``pr-mode-status`` onto the ``sync`` group's app."""
    app.command("pr-mode-status")(sync_pr_mode_status)
