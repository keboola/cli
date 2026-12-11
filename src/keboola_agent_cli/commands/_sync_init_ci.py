"""``kbagent sync init --pr-mode --ci`` (#1065, W20): set a PR-mode repository up in one go.

After ``sync init`` this runs, in order and with their own permission keys,
``sync pull`` (the tree's files), ``sync ci-init`` (the workflows, default
options and ``--runs-on``) and ``sync doctor``. A step that fails stops the run and says which
steps are done, so the user goes on with the next one by hand. Lives here for
the file-size budget of ``commands/sync.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..errors import ConfigError, ErrorCode, KeboolaApiError, SyncConflictError, SyncInitError
from ..services.sync_ci_service import ci_init
from ._helpers import emit_api_error, get_service, map_error_to_exit_code
from ._sync_ci_init import warn_shared_runner
from ._sync_doctor import finish_doctor


def _stop(formatter: Any, done: list[str], step: str, exc: Exception) -> None:
    """Report the failed step, name the steps that are done and the one to run next."""
    finished = ", ".join(done)
    hint = f" Done: {finished}. Run 'kbagent sync {step}' after fixing it." if done else ""
    if isinstance(exc, KeboolaApiError):
        exc.message = f"sync {step} failed: {exc.message}{hint}"
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    if isinstance(exc, FileNotFoundError):
        code, exit_code = ErrorCode.NOT_INITIALIZED, 1
    elif isinstance(exc, ConfigError):
        code, exit_code = getattr(exc, "error_code", ErrorCode.CONFIG_ERROR), 5
    else:
        code, exit_code = ErrorCode.INIT_ERROR, 1
    message = getattr(exc, "message", None) or str(exc)
    formatter.error(message=f"sync {step} failed: {message}{hint}", error_code=code)
    raise typer.Exit(code=exit_code) from None


def run_init_ci(
    ctx: typer.Context,
    formatter: Any,
    init_result: dict[str, Any],
    project_root: Path,
    runs_on: Sequence[str] | None = None,
) -> None:
    """Pull, write the workflows and run the doctor after a successful ``sync init``.

    The caller checked the permission keys of all three steps before ``init``.
    """
    alias = init_result["project_alias"]
    done = ["init"]
    try:
        pulled = get_service(ctx, "sync_service").pull(alias=alias, project_root=project_root)
    except (ConfigError, KeboolaApiError, SyncInitError, SyncConflictError, OSError) as exc:
        _stop(formatter, done, "pull", exc)
        return
    done.append("pull")
    try:
        workflows = ci_init(project_root, runs_on=runs_on).to_dict()
    except (ConfigError, KeboolaApiError, FileNotFoundError) as exc:
        _stop(formatter, done, "ci-init", exc)
        return
    done.append("ci-init")
    warn_shared_runner(formatter, workflows["runs_on"])
    try:
        report = get_service(ctx, "sync_doctor_service").run(project_root, alias=alias)
    except (ConfigError, FileNotFoundError) as exc:
        _stop(formatter, done, "doctor", exc)
        return
    result = {"init": init_result, "pull": pulled, "ci_init": workflows, "doctor": report}
    if not formatter.json_mode:
        _print_steps(formatter, init_result, pulled, workflows, project_root)
    finish_doctor(formatter, result, report)


def _print_steps(
    formatter: Any,
    init: dict[str, Any],
    pulled: dict[str, Any],
    workflows: dict[str, Any],
    root: Path,
) -> None:
    console = formatter.console
    console.print(
        f"Initialized PR-mode sync for project '{escape(init['project_alias'])}' "
        f"(ID: {init['project_id']}) in {escape(str(root))}"
    )
    console.print(
        f"Pulled {pulled.get('configs_pulled', 0)} configurations "
        f"({pulled.get('rows_pulled', 0)} rows)."
    )
    for entry in workflows["files"]:
        console.print(f"Workflow {escape(entry['path'])}: {escape(entry['status'])}")
    console.print(f"Workflow runner: {', '.join(workflows['runs_on'])}")
    console.print(
        "Next: commit the tree and the workflows to the base branch, then fix what the "
        "doctor reports.\n",
        markup=False,
    )
