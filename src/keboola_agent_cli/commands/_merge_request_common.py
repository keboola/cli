"""Shared machinery of the ``kbagent merge-request`` group.

Everything ``merge_request.py`` (reads) and ``_merge_request_writes.py``
(writes) have in common, in one place so the two command modules cannot drift:
the option declarations, the ONE error handler, target resolution, the
destructive-under-json rule and the auto-merge escalation, and the output
helpers. Design record: ``docs/merge-requests-layer1.md``.

Split out of ``merge_request.py`` when the group crossed the 800-code-line soft
ceiling (eleven commands at ~75 lines each, as the RFC predicted). A third
module rather than reads importing from writes or vice versa: both command
modules import from here and only ``merge_request.py`` imports the writes, so
there is no cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn

import typer
from rich.markup import escape

from ..effective_branch import record_branch, resolve_branch
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._helpers import (
    get_service,
    map_error_to_exit_code,
    resolve_project_alias,
)
from ._merge_request_render import (
    next_step_hints,
    removed_in_production_prefix,
    storage_changes_unavailable_line,
)
from ._project_ref import PROJECT_HELP

# -- Shared option declarations ------------------------------------------------
#
# Reused across commands so the help text and the flag names cannot drift
# between them. `--merge-request-id`: a merge request is the OBJECT the command
# acts on, hence `--<noun>-id` like --config-id/--table-id (the bare nouns
# --project/--branch are the CONTEXT you work in).

_PROJECT_OPT = typer.Option(None, "--project", "-p", help=PROJECT_HELP)
_MERGE_REQUEST_ID_OPT = typer.Option(
    None,
    "--merge-request-id",
    help=(
        "Merge request ID. Omit to use the merge request of --branch, or of the "
        "active branch (`branch use`)"
    ),
)
_BRANCH_OPT = typer.Option(
    None,
    "--branch",
    help=(
        "Dev branch ID whose merge request to use (default: the active branch set "
        "via `branch use`). Mutually exclusive with --merge-request-id"
    ),
)


# -- Error handling ---------------------------------------------------------------


def _handle_error(formatter: Any, exc: ConfigError | KeboolaApiError) -> NoReturn:
    """The group's ONE ``ConfigError``/``KeboolaApiError`` -> exit-code mapping.

    No command in this module has its own ``except``: eleven inline copies of
    the idiom are eleven places to flatten ``FeatureNotEnabledError`` (a
    ``ConfigError`` subclass carrying ``FEATURE_NOT_ENABLED``) into a bare
    ``CONFIG_ERROR``, which is what ``commands/config.py``'s
    ``_handle_config_service_error`` does and what a ``--json`` consumer cannot
    recover from. Same shape as that helper, corrected code lookup -- the
    pattern ``server/app.py``'s ConfigError handler already uses.
    """
    if isinstance(exc, ConfigError):
        formatter.error(
            message=exc.message,
            error_code=getattr(exc, "error_code", ErrorCode.CONFIG_ERROR),
        )
        raise typer.Exit(code=5) from None
    formatter.error(
        message=exc.message,
        error_code=exc.error_code,
        retryable=exc.retryable,
        details=exc.details,
    )
    if exc.error_code == ErrorCode.MR_MERGE_CONFLICT:
        _print_conflicting_configurations(formatter, exc.details)
    raise typer.Exit(code=map_error_to_exit_code(exc)) from None


def _print_conflicting_configurations(formatter: Any, details: dict[str, Any]) -> None:
    """Human render of the conflict list the merge 409 carries.

    ``details.api_error_params.errors`` lists the conflicting configurations
    -- kept on the error so the caller need not call `conflicts` again. It is
    BOUNDED (PR #703 review, O003): over a size cap the list is cut to a
    fixed number of entries, or dropped entirely, and either way
    ``details.api_error_params_truncated`` is set. A renderer that printed
    the list and stopped would show 20 conflicts to a user who has 300 --
    fix 20, merge again, 20 more, never the total. So the line naming the
    truncation is not optional, and it names no number (the cap is a Layer
    2 constant that may move). ``--json`` gets nothing extra: the marker is
    already in the envelope.
    """
    if formatter.json_mode:
        return
    params = details.get("api_error_params") or {}
    errors = params.get("errors") if isinstance(params, dict) else None
    entries = errors if isinstance(errors, list) else []
    for entry in entries:
        if isinstance(entry, dict):
            component = escape(str(entry.get("componentId", "?")))
            config = escape(str(entry.get("configurationId", "?")))
            formatter.err_console.print(f"  - {component}/{config}")
        else:
            formatter.err_console.print(f"  - {escape(str(entry))}")
    if details.get("api_error_params_truncated"):
        formatter.err_console.print(
            "  … list truncated -- run `merge-request conflicts` for the full set."
        )


def _usage_error(formatter: Any, message: str) -> NoReturn:
    formatter.error(message=message, error_code=ErrorCode.INVALID_ARGUMENT)
    raise typer.Exit(code=2)


# -- Target resolution -------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    """What a command operates on, and how that was decided.

    ``row`` is the service's enriched MR row (raw + ``derived_state`` +
    ``allowed_actions``). It is always present when the target was resolved
    from a branch (``find_merge_request_for_branch`` returns it for free) and
    fetched on demand (``need_row``) when the id was explicit -- one GET via
    ``get_merge_request_row``, never the three-call detail. Callers ask for
    it only when they render something from it (the merge prompt's title, the
    ``branch_from_id`` a result would otherwise lack) -- never to decide
    permissions, which are static.
    """

    alias: str
    merge_request_id: int
    row: dict[str, Any] | None
    branch_id: int | None
    resolved_from_branch: bool


def _branch_from_row(row: dict[str, Any] | None) -> int | None:
    raw = ((row or {}).get("branches") or {}).get("branchFromId")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _resolve_target(
    ctx: typer.Context,
    formatter: Any,
    *,
    project: str | None,
    merge_request_id: int | None,
    branch: int | None,
    need_row: bool,
) -> _Target:
    """Resolve which merge request a command operates on.

    1. ``--merge-request-id`` given -> that (``row`` fetched only if ``need_row``).
    2. Else ``resolve_branch()``: explicit ``--branch``, else ``active_branch_id``.
    3. On that branch, ``find_merge_request_for_branch()`` -> the MR (and its row).

    Both flags at once is exit 2, not silent precedence: they are two ways of
    naming one target, and a contradiction (MR 7 not being FROM branch 123) is
    exactly what a ``--json`` script would never notice. With neither and no
    active branch, the house wording: pass ``--branch`` or run ``branch use``.
    Service errors propagate -- the caller's ``except`` routes them through
    :func:`_handle_error` (a feature-less project surfaces here as
    ``FEATURE_NOT_ENABLED``, since the resolver runs the feature pre-flight on
    its no-match path).
    """
    if merge_request_id is not None and branch is not None:
        _usage_error(
            formatter,
            "Pass either --merge-request-id or --branch, not both -- they are two ways "
            "of naming the same merge request.",
        )
    alias = resolve_project_alias(ctx, formatter, project)
    service = get_service(ctx, "merge_request_service")

    config_store = get_service(ctx, "config_store")
    if merge_request_id is not None:
        row = service.get_merge_request_row(alias, merge_request_id) if need_row else None
        if row is not None:
            record_branch(
                config_store, alias, _branch_from_row(row), "merge_request", role="source"
            )
        return _Target(
            alias=alias,
            merge_request_id=merge_request_id,
            row=row,
            branch_id=_branch_from_row(row),
            resolved_from_branch=False,
        )

    branch_id = resolve_branch(config_store, alias, branch, required=True, role="source")
    if branch_id is None:
        formatter.error(
            message=(
                f"No merge request selected for project '{alias}': pass "
                "--merge-request-id, or --branch, or run `kbagent branch use` first."
            ),
            error_code=ErrorCode.CONFIG_ERROR,
        )
        raise typer.Exit(code=5)
    row = service.find_merge_request_for_branch(alias, branch_id)
    resolved_id = int(row["id"])
    if not formatter.json_mode:
        formatter.err_console.print(
            f"[bold blue]Info:[/bold blue] Resolved merge request #{resolved_id} "
            f"from branch {branch_id}"
        )
    return _Target(
        alias=alias,
        merge_request_id=resolved_id,
        row=row,
        branch_id=branch_id,
        resolved_from_branch=True,
    )


def _stamp_target(result: dict[str, Any], target: _Target) -> dict[str, Any]:
    """Add the target facts every ``--json`` result carries regardless of how
    the target was reached -- so a machine caller can always assert on what was
    actually operated upon. Never overwrites a key the service already set."""
    result.setdefault("merge_request_id", target.merge_request_id)
    # On the explicit-id path the target may not know the branch (no row was
    # fetched); most results carry it anyway -- the enriched row's
    # `branches.branchFromId`, the diff's `branch_id` -- so read it from there
    # before falling back, and never write a null beside a payload that says
    # 123 (two keys disagreeing about one fact).
    branch = target.branch_id
    if branch is None:
        branch = _branch_from_row(result)
    if branch is None and result.get("branch_id") is not None:
        branch = _coerce_int(result.get("branch_id"))
    result.setdefault("branch_from_id", branch)
    result.setdefault("resolved_from_branch", target.resolved_from_branch)
    return result


def _coerce_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# -- Destructive-under-json rule ---------------------------------------------------


def _require_explicit_target_under_json(
    formatter: Any,
    *,
    merge_request_id: int | None,
    branch: int | None,
    reason: str,
    suggested_id: int | None = None,
    hint: str | None = None,
) -> None:
    """A destructive command under ``--json`` requires an explicit target.

    Every destructive command in kbagent either prompts or is told its target;
    none relies on the prompt for machine safety (``--json`` implies consent
    in all 48 commands carrying ``--yes``). A bare ``--json merge-request
    merge`` would do neither -- the first command where nothing on the command
    line identifies what gets destroyed. Humans keep the active-branch
    fallback and get the prompt; a script, which received the id in its
    previous call's payload, names it.

    Which commands are destructive is a STATIC fact (OPERATION_REGISTRY), so
    this runs before any network call -- it never depends on a flag's value
    or on the MR's state.
    """
    if not formatter.json_mode or merge_request_id is not None or branch is not None:
        return
    if hint is None:
        hint = (
            f"--merge-request-id {suggested_id}"
            if suggested_id
            else "--merge-request-id or --branch"
        )
    _usage_error(
        formatter,
        f"{reason} Under --json a destructive operation needs an explicit target: pass {hint}.",
    )


# -- Output helpers ----------------------------------------------------------------


def _emit_warnings(formatter: Any, result: dict[str, Any]) -> None:
    """Render ``warnings[]`` -- the group's one soft-failure key -- in human mode.
    In ``--json`` the key is in the payload; a call after ``formatter.output`` adds
    nothing, a call before ``formatter.error`` adds to the envelope's ``warnings``."""
    for warning in result.get("warnings") or []:
        # Backend / exception text rides in here; an unbalanced `[/x]` would
        # raise MarkupError AFTER the irreversible operation succeeded.
        formatter.warning(escape(str(warning)))


def _hint_next(formatter: Any, text: str) -> None:
    """The one-line next step every command ends with in human mode. Rich-only:
    ``--json`` consumers have ``allowed_actions`` as data on every result."""
    if not formatter.json_mode:
        formatter.console.print(f"[dim]Next:[/dim] {text}")


def _hint_merge(
    formatter: Any,
    service: Any,
    alias: str,
    merge_request_id: int,
    text: str,
    row: dict[str, Any] | None = None,
) -> None:
    """A Next line that recommends `merge-request merge`: the removed-in-production
    warnings come first, as in `merge-request detail` (DMD-3594). ``--json`` prints
    no Next line, so it must not pay for the read either."""
    if formatter.json_mode:
        return
    section = service.storage_changes_for_merge_hint(alias, merge_request_id, row)
    unavailable = storage_changes_unavailable_line(section)
    if unavailable:  # else a missing warning would read as "no table was removed"
        formatter.console.print(unavailable)
    # These commands print no Storage changes section, so the full list is in `detail`.
    prefix = removed_in_production_prefix(
        {"storage_changes": section}, full_list="`merge-request detail`"
    )
    _hint_next(formatter, f"{prefix} {text}" if prefix else text)


def _hint_from_actions(
    formatter: Any, service: Any, alias: str, merge_request_id: int, result: dict[str, Any]
) -> None:
    """``allowed_actions`` of a write's own answer as the Next line."""
    actions = result.get("allowed_actions") or []
    hints = next_step_hints(actions)
    if not hints:
        return
    text = " | ".join(f"`{h}`" for h in hints)
    if "merge" in actions:
        _hint_merge(formatter, service, alias, merge_request_id, text, row=result)
    else:
        _hint_next(formatter, text)


def _print_row_success(formatter: Any, result: dict[str, Any], headline: str) -> None:
    def render(c: Any, d: dict[str, Any]) -> None:
        # derived_state is wire-controlled once DMD-1988 serialises it (derive_state
        # returns the server field verbatim) -- escape like every other wire string.
        state = escape(str(d.get("derived_state") or d.get("state") or "").replace("_", " "))
        c.print(f"[bold green]Success:[/bold green] {headline} -- state: {state}")

    formatter.output(result, render)
