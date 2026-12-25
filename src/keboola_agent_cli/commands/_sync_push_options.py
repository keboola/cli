"""Options of ``sync push`` for PR mode (#1065).

Split out of ``commands/sync.py``, which is at its size ceiling.
"""

from __future__ import annotations

from pathlib import Path

import typer

from ._helpers import RefuseAtFile, check_cli_operation, text_input

CHANGE_DESCRIPTION = "--change-description"


class _ChangeDescriptionText(RefuseAtFile):
    """``--change-description``: refuses ``@<existing file>`` (spec I3) and blank text."""

    def callback(
        self, ctx: typer.Context, param: typer.CallbackParam, value: str | None
    ) -> str | None:
        value = super().callback(ctx, param, value)
        if value is not None and not value.strip():
            raise typer.BadParameter("must not be empty.", param_hint=CHANGE_DESCRIPTION)
        return value


CHANGE_DESCRIPTION_OPTION = typer.Option(
    None,
    CHANGE_DESCRIPTION,
    callback=_ChangeDescriptionText(f"{CHANGE_DESCRIPTION}-file").callback,
    help=(
        "Version changeDescription of every config and row this push creates or "
        "updates (e.g. 'PR #42 abc1234: Move revenue to 06:00'). Longer than "
        "65535 bytes is cut, keeping the start. Default: the fixed kbagent texts."
    ),
)

CHANGE_DESCRIPTION_FILE_OPTION = typer.Option(
    None,
    f"{CHANGE_DESCRIPTION}-file",
    allow_dash=True,
    help="Read the --change-description text from a UTF-8 file (- for stdin).",
)

ACTIVATE_SCHEDULES_OPTION = typer.Option(
    False,
    "--activate-schedules",
    help=(
        "After the push, activate the keboola.scheduler configs this push "
        "created or updated, and those whose activation failed in an earlier "
        "push, with the Scheduler service (a disabled one stays registered, "
        "paused). Any other schedule is left alone. A schedule not registered "
        "before is listed as new: an enabled one starts to run. Production "
        "branch only. Needs the flow.schedule permission and a token with the "
        "project role admin or share."
    ),
)


INCLUDED_PR_OPTION = typer.Option(
    None,
    "--included-pr",
    min=1,
    help=(
        "A pull request this push applies (repeat for each). Recorded in the apply "
        "receipt a PR-mode tree writes; `sync receipt prs` lists them."
    ),
)


def change_description_text(inline: str | None, file: Path | None) -> str | None:
    """The change description of a push, from ``--change-description[-file]``.

    Surrounding whitespace is removed (a file usually ends with a newline).

    Raises:
        typer.BadParameter: Both options given, an unreadable file, or a file
            with no text (``INVALID_ARGUMENT``, exit 2).
    """
    try:
        text = text_input(inline, file, label=CHANGE_DESCRIPTION)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if text is None:
        return None
    if not text.strip():
        raise typer.BadParameter("the file has no text.", param_hint=f"{CHANGE_DESCRIPTION}-file")
    return text.strip()


def check_schedule_permission(ctx: typer.Context, activate_schedules: bool) -> None:
    """``--activate-schedules`` registers schedules, as ``flow schedule`` does.

    A policy that denies ``flow.schedule`` therefore denies the option too
    (``PERMISSION_DENIED``, exit 6, dry run included), before anything is read.
    """
    if activate_schedules:
        check_cli_operation(ctx, "flow.schedule")
