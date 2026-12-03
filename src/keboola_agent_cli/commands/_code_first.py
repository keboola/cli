"""Command-side pieces of code-first mode (#1065).

- the ``--direct`` / ``--reason`` options of the four governed commands
  (``flow schedule``, ``flow update``, ``config update``, ``transformation
  edit``) and the output of a write that landed in the local tree;
- the ``NOT_GOVERNED`` warning every other write command gets when it runs
  inside a code-first tree: it still writes to the API, and the warning makes
  that visible.
"""

from __future__ import annotations

from typing import Any

from rich.markup import escape

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..services.code_first_marker import MARKER_UNKNOWN_CODE
from ..sync.code_first import (
    BREAK_GLASS_CODE,
    CHANGE_DESCRIPTION_IGNORED_CODE,
    NOT_GOVERNED_CODE,
    cached_code_first_tree,
    current_dir,
    tree_matches_project,
)
from ._helpers import RefuseAtFile, text_input

DIRECT_HELP = (
    "In a code-first sync tree: write to the API now instead of the open change's "
    "files (break-glass). Needs --reason; logged to .keboola/break-glass.log."
)
REASON_HELP = "Why this write skips review (with --direct)."

REASON_FILE_HELP = "Read the reason from a file (- for stdin), instead of --reason."
# The callback of every `--reason` option: `@<existing file>` is refused and
# names --reason-file (spec I3).
REASON_CALLBACK = RefuseAtFile("--reason-file").callback

# The commands that write the tree in code-first mode, and the groups and
# commands whose writes are not Keboola project changes (kbagent's own
# configuration, the sync tree itself, local git).
GOVERNED_OPERATIONS = frozenset(
    {
        "flow.schedule",
        "flow.update",
        "config.update",
        "config.row-create",
        "config.row-update",
        "config.row-delete",
        "transformation.edit",
    }
)
# Write commands that write only local files unless the named flag is given.
_LOCAL_UNLESS = {"config.new": "push"}
_UNGOVERNED_EXEMPT_PREFIXES = (
    "change.",
    "sync.",
    "auth.",
    "permissions.",
    "agent.",
    "dev-portal.",
    "encrypt.",
)
_UNGOVERNED_EXEMPT = frozenset(
    {
        "init",
        "update",
        "serve",
        "project.add",
        "project.create",
        "project.edit",
        "project.remove",
        "project.use",
        "project.refresh",
        "branch.use",
        "branch.reset",
        # Runs start jobs; they change no configuration a PR could review.
        "job.run",
        "flow.run",
    }
)


def direct_reason(
    ctx: Any, operation: str, direct: bool, reason: str | None, reason_file: Any = None
) -> str | None:
    """The ``direct_reason`` a governed service takes: ``None`` unless ``--direct``.

    ``--direct`` bypasses review, so it is destructive-class
    (``<operation> --direct`` in ``FLAG_ESCALATIONS``) and checked against
    the permission policy here.

    Raises:
        KeboolaApiError: ``USAGE_ERROR`` for ``--reason`` without ``--direct``.
    """
    if direct:
        from ._helpers import check_cli_operation

        check_cli_operation(ctx, f"{operation} --direct")
    try:
        reason = text_input(reason, reason_file, label="--reason")
    except ValueError as exc:
        raise KeboolaApiError(
            message=str(exc), status_code=400, error_code=ErrorCode.INVALID_ARGUMENT
        ) from None
    if not direct:
        if reason is not None:
            raise KeboolaApiError(
                message="--reason / --reason-file go with --direct.",
                status_code=400,
                error_code=ErrorCode.USAGE_ERROR,
            )
        return None
    return reason or ""


def report_code_first(
    formatter: Any, result: dict[str, Any], *, change_description_given: bool = False
) -> bool:
    """Output a governed command's code-first result; ``False`` when the caller renders it.

    A break-glass write adds its ``BREAK_GLASS_WRITE`` warning and returns
    ``False``: the API result is rendered as usual, and so is a dry run. A
    local write is rendered here: the message ("production unchanged; N file(s) changed ...") and
    the changed files.
    """
    ungoverned = result.get("not_governed")
    if ungoverned:
        where = (
            f"{escape(ungoverned['directory'])} is a code-first tree"
            if ungoverned.get("directory")
            else f"the project is code first ({escape(str(ungoverned.get('repo')))})"
        )
        formatter.warning(
            f"Wrote to dev branch {ungoverned.get('branch_id')} directly: "
            f"{where}, and this write is not reviewed in a pull request.",
            code=NOT_GOVERNED_CODE,
            directory=ungoverned.get("directory"),
            branch_id=ungoverned.get("branch_id"),
        )
    glass = result.get("break_glass")
    if glass:
        logged = (
            f"Logged to {escape(glass['log'])}."
            if glass.get("log")
            else "Not logged: no code-first tree here; the change comes back as a Drift PR "
            f"in {escape(str(glass.get('repo')))}."
        )
        formatter.warning(
            f"Wrote to production directly (break-glass): {escape(glass['reason'])}. {logged}",
            code=BREAK_GLASS_CODE,
            log=glass.get("log"),
        )
    unknown = result.get("code_first_marker_unknown")
    if unknown:
        formatter.warning(
            "Could not read the project's code-first marker, so this write went to Keboola "
            f"without the code-first check: {escape(str(unknown))}",
            code=MARKER_UNKNOWN_CODE,
        )
    if result.get("sink") != "local" or result.get("dry_run"):
        return False
    if change_description_given:
        formatter.warning(
            "--change-description is not stored in the local files: the version that "
            "'sync push' creates after the merge gets push's own description.",
            code=CHANGE_DESCRIPTION_IGNORED_CODE,
        )
    if formatter.json_mode:
        formatter.output(result)
        return True
    formatter.success(escape(result["message"]))
    for path in result.get("files_changed", []):
        formatter.console.print(f"  {escape(path)}")
    for warning in result.get("warnings", []):
        if isinstance(warning, str):
            formatter.warning(escape(warning))
    return True


def is_exempt(operation: str) -> bool:
    """True for a governed command and for writes that are not Keboola project changes."""
    return (
        operation in GOVERNED_OPERATIONS
        or operation in _UNGOVERNED_EXEMPT
        or operation.startswith(_UNGOVERNED_EXEMPT_PREFIXES)
    )


def _object_label(params: dict[str, Any]) -> str:
    """The object a command acts on, from its ``*_id`` options (``http``: its PATH)."""
    parts: list[str] = [str(params["path"])] if isinstance(params.get("path"), str) else []
    for key, value in params.items():
        if not key.endswith("_id") or value in (None, (), []):
            continue
        shown = ",".join(map(str, value)) if isinstance(value, list | tuple) else str(value)
        parts.append(f"{key.removesuffix('_id').replace('_', '-')} {shown}")
    return ", ".join(parts)


def warn_not_governed(
    formatter: Any, config_store: Any, operation: str, category: str, params: dict[str, Any]
) -> None:
    """Add ``NOT_GOVERNED`` when a write runs inside a code-first tree of its project.

    Only for write and destructive commands, not for a ``--dry-run``; the tree
    lookup is cached for the command, so the sink does not read it again.

    Never raises: a broken config or manifest is left to the command, which
    reports it itself.
    """
    if category not in ("write", "destructive") or is_exempt(operation):
        return
    if params.get("dry_run"):
        return  # a preview writes nothing
    flag = _LOCAL_UNLESS.get(operation)
    if flag is not None and not params.get(flag):
        return  # only local files (`config new` without --push, #1065 E2E O2)
    cwd = current_dir()
    tree = cached_code_first_tree(cwd) if cwd is not None else None
    alias = params.get("project")
    project = None
    if isinstance(alias, str) and alias and config_store is not None:
        try:
            project = config_store.load().projects.get(alias)
        except ConfigError:
            return
    # A write into a second project (`config clone --target-project`) is checked
    # against that project's marker too, from any folder (#1065 W17).
    target_alias = params.get("target_project")
    if isinstance(target_alias, str) and target_alias and target_alias != alias:
        target_project = _registered(config_store, target_alias)
        _warn_marked_project(
            formatter, config_store, operation, params, target_alias, target_project
        )
    if tree is None or (project is not None and tree_matches_project(tree, project) is False):
        # Outside the project's code-first tree: the project marker (#1065 W17).
        _warn_marked_project(formatter, config_store, operation, params, alias, project)
        return
    command = operation.replace(".", " ")
    target = _object_label(params)
    formatter.warning(
        f"'kbagent {escape(command)}'{' on ' + escape(target) if target else ''} writes "
        f"to Keboola directly: {escape(str(tree.root))} is a code-first tree, and this "
        "write is not reviewed in a pull request.",
        code=NOT_GOVERNED_CODE,
        operation=operation,
        object=target or None,
        directory=str(tree.root),
    )


def _registered(config_store: Any, alias: str) -> Any:
    try:
        return config_store.load().projects.get(alias) if config_store is not None else None
    except ConfigError:
        return None


def _warn_marked_project(
    formatter: Any,
    config_store: Any,
    operation: str,
    params: dict[str, Any],
    alias: Any,
    project: Any,
) -> None:
    """``NOT_GOVERNED`` for a write to a project whose code-first marker is set.

    One marker read per process (cached); a failed read adds nothing, so it
    never blocks the write or slows it beyond one bounded attempt. A command
    without a resolved project (no ``--project`` option, or a fan-out) is not
    checked: ``LeafCommand`` fills ``--project`` from the active project before
    this runs, so every single-project command has one.
    """
    if project is None or config_store is None:
        return
    from ..services.base import make_client_factory
    from ..services.code_first_marker import read_marker

    marker = read_marker(project, make_client_factory(config_store)).marker
    if marker is None:
        return
    command = operation.replace(".", " ")
    target = _object_label(params)
    formatter.warning(
        f"'kbagent {escape(command)}'{' on ' + escape(target) if target else ''} writes "
        f"to Keboola directly: project '{escape(str(alias))}' is code "
        f"first ({escape(marker.where())}), and this write is not reviewed in a pull request.",
        code=NOT_GOVERNED_CODE,
        operation=operation,
        object=target or None,
        directory=None,
        project=alias,
        repo=marker.repo,
        sync_dir=marker.sync_dir,
    )
