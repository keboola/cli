"""Output formatting with JSON and Rich dual mode support."""

import json
import re
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any

from rich.console import Console
from rich.errors import StyleSyntaxError
from rich.markup import escape
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text

from .effective_branch import BranchTarget, recorded_targets
from .models import ENVELOPE_SCHEMA_VERSION, ErrorResponse, SuccessResponse
from .update_notice import pending_warnings


def force_utf8_when_redirected() -> None:
    """Make redirected stdout/stderr UTF-8, so output never depends on a codepage.

    Windows only in practice, and only when the stream is **not** a terminal --
    which is exactly the split that makes this safe. Since PEP 528, CPython
    writes to a real Windows console through the console API, so an interactive
    ``kbagent`` already reports ``encoding=utf-8`` and renders anything. The
    moment stdout is a pipe or a file, that path is gone and Python falls back
    to the locale encoding (cp1252 on a Czech machine), which cannot represent
    most of what Rich emits. Measured on Windows 11:

    ==================  ============  ==================
    stdout              ``encoding``  ``"\\u2194"``
    ==================  ============  ==================
    console             ``utf-8``     encodes
    pipe / file         ``cp1252``    ``UnicodeEncodeError``
    ==================  ============  ==================

    So ``kbagent semantic-layer --help`` and ``kbagent context`` crash with exit
    1 the moment their output is piped or redirected, and tables truncated by
    Rich emit a lone ``0x85`` for their ellipsis. That is the CLI's primary
    audience: scripts, CI, and AI agents capturing output.

    Issue #546 fixed the same class of bug for ``--json`` by writing bytes
    straight to ``sys.stdout.buffer`` (see :func:`write_machine_output`); this
    covers the human/Rich path, which cannot bypass the encoder because Rich
    owns the writes.

    Interactive terminals are deliberately left untouched -- they already work,
    and forcing UTF-8 bytes at a console whose codepage is cp852 would turn a
    working display into mojibake. Best effort throughout: a replaced or
    captured stream that cannot be reconfigured is simply left as it is.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                continue
            if (stream.encoding or "").replace("-", "").replace("_", "").lower() == "utf8":
                continue
            # Preserve the stream's existing error handler: the default is
            # `surrogateescape`, which is what round-trips undecodable bytes
            # from filenames back out unchanged.
            reconfigure(encoding="utf-8", errors=stream.errors or "strict")
        except (AttributeError, OSError, ValueError):
            # Not reconfigurable (pytest capture, a custom stream). The caller
            # is no worse off than before.
            continue


# The ``code`` of a ``warnings[]`` entry from ``OutputFormatter.warning()``.
WARNING_CODE = "WARNING"
# T12: a destructive command acts on the saved active project or branch.
TARGET_FROM_ACTIVE_CHOICE_CODE = "TARGET_FROM_ACTIVE_CHOICE"


def _envelope_warnings(warnings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The command's warnings after those the startup update check left (CLI-40)."""
    return [*pending_warnings(), *(warnings or [])]


def success_json(
    data: Any, warnings: list[dict[str, Any]] | None = None, exit_code: int = 0
) -> str:
    """The ``--json`` success envelope; ``targets`` and ``warnings`` only when not empty."""
    targets = [target.to_dict() for target in recorded_targets()]
    warnings = _envelope_warnings(warnings)
    response = SuccessResponse(
        schema_version=ENVELOPE_SCHEMA_VERSION,
        exit_code=exit_code,
        targets=targets or None,
        warnings=warnings or None,
        data=data,
    )
    empty = {key for key, value in (("targets", targets), ("warnings", warnings)) if not value}
    return response.model_dump_json(indent=2, exclude=empty or None)


# A Rich markup tag, with the backslashes before it (the pattern of rich.markup).
_MARKUP_TAG = re.compile(r"(\\*)\[([a-z#/@][^[]*?)]")


def _is_style_tag(tag: str) -> bool:
    """True for an opening tag that Rich reads as a style or a link."""
    if tag == "link" or tag.startswith("link="):
        return True
    try:
        Style.parse(tag)
    except StyleSyntaxError:
        return False
    return True


def _plain_text(message: str) -> str:
    """The message of a ``warnings[]`` entry: Rich markup removed, other brackets kept.

    Only real markup goes: a tag that parses as a Rich style, a ``[link=...]``
    tag, and a closing tag that matches an opened one. Any other bracketed
    text (``[in.c-main.x]``, ``[a, b]``, ``[0]``) stays as it is, so an
    unescaped table ID or backend message is not lost. An escaped ``\\[``
    (``rich.markup.escape``) comes out as ``[``.
    """
    parts: list[str] = []
    opened: list[str] = []
    position = 0
    for match in _MARKUP_TAG.finditer(message):
        escapes, tag = match.groups()
        parts.append(message[position : match.start()])
        position = match.end()
        backslashes, escaped = divmod(len(escapes), 2)
        parts.append("\\" * backslashes)
        if not escaped and _is_markup(tag, opened):
            continue
        parts.append(f"[{tag}]")
    parts.append(message[position:])
    return "".join(parts)


def _is_markup(tag: str, opened: list[str]) -> bool:
    """True when ``tag`` is Rich markup; ``opened`` tracks the open tags."""
    if tag.startswith("/"):
        name = tag[1:].strip()
        if not opened:
            return False
        if not name:
            opened.pop()
            return True
        for index in range(len(opened) - 1, -1, -1):
            if opened[index] == name:
                del opened[index]
                return True
        return False
    if not _is_style_tag(tag.strip()):
        return False
    opened.append(tag.partition("=")[0].strip() if tag.startswith("link") else tag.strip())
    return True


_TARGET_REASONS = {
    "explicit": "from the command line",
    "active_branch": "from 'kbagent branch use'",
    "git_mapping": "from .keboola/branch-mapping.json",
    "manifest": "from .keboola/manifest.json",
    "merge_request": "from the merge request",
    "data_app": "from the data app",
    "production": "",
}


def format_target_line(target: BranchTarget) -> str:
    """One human line that names the project and branch a command uses."""
    if target.branch_source == "production":
        where = (
            "production" if target.branch_id is None else f"production branch {target.branch_id}"
        )
    else:
        name = f" '{target.branch_name}'" if target.branch_name else ""
        where = f"branch {target.branch_id}{name}"
    notes = [_TARGET_REASONS[target.branch_source]] if _TARGET_REASONS[target.branch_source] else []
    active = target.active_id
    if active is not None and active != target.branch_id and target.branch_source != "explicit":
        name = f" '{target.active_name}'" if target.active_name else ""
        notes.append(f"active branch {active}{name} not used; pass --branch {active} to use it")
    suffix = f" ({'; '.join(notes)})" if notes else ""
    label = "Source" if target.role == "source" else "Target"
    return f"{label}: project '{target.project_alias}', {where}{suffix}"


def format_item_headline(*, failed: int, total: int, noun: str, summary: str) -> str:
    """The one closing line of a command that processes several items (HO2).

    ``Success: <summary>`` when no item failed, else ``Failed: N of M <noun>.``
    followed by the summary of what did succeed.
    """
    if failed:
        tail = f" {summary}" if summary else ""
        return f"[bold red]Failed:[/bold red] {failed} of {total} {noun}.{tail}"
    return f"[bold green]Success:[/bold green] {summary}"


def format_item_error(item: str, message: str) -> str:
    """The one line of a failed item of a multi-item command (HO2): ``Error: <item>: <message>``.

    Both parts are plain text; they are escaped here, so a caller passes them
    unescaped.
    """
    return f"[bold red]Error:[/bold red] {escape(str(item))}: {escape(str(message))}"


def write_machine_output(text: str) -> None:
    """Write a machine-readable line to stdout as UTF-8, whatever the console is.

    ``--json`` exists to be piped into another program, so its bytes must not
    depend on the terminal's active codepage. On a default Czech / Polish /
    Hungarian Windows console (cp1250), ``sys.stdout.write`` raised
    ``UnicodeEncodeError`` on any non-ASCII character in the payload -- an arrow
    in a flow name was enough to make ``kbagent --json flow list`` unusable
    (issue #546). Pydantic's ``model_dump_json`` emits raw non-ASCII, unlike
    ``json.dumps``, whose ``ensure_ascii`` default escapes it away.

    Writing through ``sys.stdout.buffer`` bypasses the text layer's encoder
    entirely, so the codepage never gets a say. The text layer is flushed first
    so anything already written through it keeps its place in the stream. A
    stdout with no binary buffer (captured or replaced streams) has no encoder
    to bypass, so the plain write is already correct there.
    """
    payload = text + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(payload)
        return
    sys.stdout.flush()
    buffer.write(payload.encode("utf-8"))
    buffer.flush()


class OutputFormatter:
    """Formats CLI output as either JSON (for machines/agents) or Rich (for humans).

    In JSON mode, all output goes to stdout as valid JSON.
    In human mode, Rich console is used for formatted tables and panels.
    """

    def __init__(
        self,
        json_mode: bool = False,
        no_color: bool = False,
        verbose: bool = False,
    ) -> None:
        self.json_mode = json_mode
        self.verbose = verbose
        is_tty = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
        force_terminal = None if is_tty and not no_color else False
        self.console = Console(
            no_color=no_color,
            force_terminal=force_terminal,
        )
        self.err_console = Console(
            stderr=True,
            no_color=no_color,
            force_terminal=force_terminal,
        )
        # JSON mode: the `warnings[]` of the envelope, and whether the
        # envelope is already on stdout (a later warning is then dropped).
        self.warnings: list[dict[str, Any]] = []
        self._document_written = False
        # The OPERATION_REGISTRY category of the running command, set by
        # root_command.LeafCommand before the command body runs (T12).
        self.command_category: str | None = None
        # JSON mode: a `--stream` command wrote NDJSON; stdout belongs to the stream.
        self._streaming = False

    @property
    def document_written(self) -> bool:
        """True once the JSON envelope is on stdout; stdout then holds no second document."""
        return self._document_written

    @property
    def streaming(self) -> bool:
        """True once a ``--stream`` command wrote its first NDJSON line (JSON mode)."""
        return self._streaming

    def stream_line(self, event: dict[str, Any]) -> None:
        """Write one NDJSON line of a ``--stream`` command (JSON mode).

        From the first line on, stdout belongs to the stream (O1): an error
        becomes one more NDJSON line, never a second JSON document.
        """
        # `ensure_ascii=False` keeps the event text readable, which means raw
        # non-ASCII reaches stdout -- so it must not go through the console's
        # encoder (issue #546). `write_machine_output` also flushes, which a
        # stream consumer depends on.
        write_machine_output(json.dumps(event, ensure_ascii=False))
        self._streaming = True

    def output(
        self,
        data: Any,
        human_formatter: Callable[[Console, Any], object] | None = None,
        exit_code: int = 0,
    ) -> None:
        """Output data in the appropriate format.

        Args:
            data: The data to output. In JSON mode, this is serialized directly.
                  In human mode, it's passed to human_formatter.
            human_formatter: A callable that takes (Console, data) and prints
                           human-friendly output. If None in human mode, prints repr.
            exit_code: The process exit code that follows this output (O4). A
                caller that exits non-zero after the output passes it, so the
                envelope's ``exit_code`` equals the process exit code.
        """
        if self.json_mode:
            self._warn_target_from_active_choice()
            write_machine_output(success_json(data, self.warnings, exit_code))
            self._document_written = True
        else:
            if human_formatter is not None:
                human_formatter(self.console, data)
            else:
                self.console.print(data)

    def error(
        self,
        message: str,
        error_code: str = "ERROR",
        project: str = "",
        retryable: bool = False,
        error_type: str = "",
        details: dict | None = None,
    ) -> None:
        """Output an error message.

        Args:
            message: Human-readable error description.
            error_code: Machine-readable error code.
            project: Project alias related to the error.
            retryable: Whether the operation can be retried.
            error_type: Broad error category. If empty, derived from error_code.
            details: Optional structured context (e.g. {"logTail": [...]}).
                When empty/None, the field is omitted from JSON output so
                consumers can key off presence.
        """
        if self.json_mode and self._streaming:
            # One NDJSON line at the end of the stream, in the shape of its events.
            self.stream_line({"event": "error", "data": {"code": error_code, "message": message}})
            return
        if self.json_mode:
            self._warn_target_from_active_choice()
            if not error_type:
                from .errors import map_error_code_to_type

                error_type = map_error_code_to_type(error_code)
            err = ErrorResponse(
                code=error_code,
                error_type=error_type,
                message=message,
                project=project,
                retryable=retryable,
                details=details if details else None,
            )
            error_envelope: dict[str, Any] = {
                "status": "error",
                "schema_version": ENVELOPE_SCHEMA_VERSION,
            }
            targets = [target.to_dict() for target in recorded_targets()]
            if targets:
                error_envelope["targets"] = targets
            warnings = _envelope_warnings(self.warnings)
            if warnings:
                error_envelope["warnings"] = warnings
            error_envelope["error"] = err.model_dump(exclude_none=True)
            write_machine_output(json.dumps(error_envelope, indent=2))
            self._document_written = True
        else:
            self.err_console.print(f"[bold red]Error:[/bold red] {message}")

    def success(self, message: str) -> None:
        """Output a success message.

        Args:
            message: The success message to display.
        """
        if self.json_mode:
            self._warn_target_from_active_choice()
            write_machine_output(success_json({"message": message}, self.warnings))
            self._document_written = True
        else:
            self.console.print(f"[bold green]Success:[/bold green] {message}")

    def item_headline(
        self, *, failed: int, total: int, noun: str, summary: str, to_stderr: bool = False
    ) -> None:
        """Print the closing headline of a multi-item command (human mode only, HO2).

        It goes to stdout, like :meth:`success`, so a command that printed a
        ``Success:`` line before keeps it on the same stream. *to_stderr* is
        for a command whose stdout is a document for another program
        (``sync plan --format markdown``), the HO2 exception.
        """
        if not self.json_mode:
            console = self.err_console if to_stderr else self.console
            console.print(
                format_item_headline(failed=failed, total=total, noun=noun, summary=summary)
            )

    def _warn_target_from_active_choice(self) -> None:
        """Warn when a destructive or admin command acts on the saved active project or branch (T12).

        Only in JSON mode, right before the envelope: ``--json`` is consent, so
        the command runs, and this entry is the notice that the target was not
        on the command line. The hint names the flag that makes it explicit.
        """
        if self.command_category not in ("destructive", "admin") or self._document_written:
            return
        seen: set[tuple[str, str, int | None]] = set()
        for target in recorded_targets():
            alias = target.project_alias
            if target.project_source == "active_project" and ("project", alias, None) not in seen:
                seen.add(("project", alias, None))
                self.warning(
                    f"Project '{escape(alias)}' comes from 'kbagent project use', "
                    "not from the command line.",
                    code=TARGET_FROM_ACTIVE_CHOICE_CODE,
                    hint=f"--project {alias}",
                )
            branch = ("branch", alias, target.branch_id)
            if target.branch_source == "active_branch" and branch not in seen:
                seen.add(branch)
                self.warning(
                    f"Branch {target.branch_id} of project '{escape(alias)}' comes from "
                    "'kbagent branch use', not from the command line.",
                    code=TARGET_FROM_ACTIVE_CHOICE_CODE,
                    hint=f"--branch {target.branch_id}",
                )

    def item_error(self, item: str, message: str) -> None:
        """Print one failed item on stdout, before the headline (human mode only, HO1, HO2)."""
        if not self.json_mode:
            self.console.print(format_item_error(item, message), soft_wrap=True)

    def report_target(self, target: BranchTarget) -> None:
        """Print the project and branch a command uses, on stderr (human mode only)."""
        if not self.json_mode:
            self.err_console.print(
                format_target_line(target),
                style="dim",
                markup=False,
                highlight=False,
                soft_wrap=True,
            )

    def warning(
        self,
        message: str,
        *,
        code: str = WARNING_CODE,
        hint: str | None = None,
        **extra: Any,
    ) -> None:
        """Print a warning to stderr, or add it to ``warnings[]`` in JSON mode.

        In JSON mode the entry is ``{"code", "message"}``, plus ``hint`` when
        given and every ``extra`` field (any JSON value), and it goes into the
        top-level ``warnings`` key of the next success or error envelope. The
        message loses its Rich markup there. A warning after the envelope is
        written is dropped: stdout holds one JSON document. Human mode prints
        only the message, on stderr.

        Callers should escape variable text (names, IDs, backend messages)
        with ``rich.markup.escape``: in human mode Rich reads an unescaped
        ``[in.c-main.x]`` as a tag and drops it. The JSON path does not
        depend on it: it removes only real Rich markup and keeps any other
        bracketed text (see :func:`_plain_text`).

        Args:
            message: The warning message (Rich markup allowed).
            code: Machine-readable code of the entry.
            hint: Optional next step for the caller.
            **extra: Further fields of the entry.
        """
        if not self.json_mode:
            self.err_console.print(f"[bold yellow]Warning:[/bold yellow] {message}")
            return
        if self._document_written:
            return
        entry: dict[str, Any] = {"code": code, "message": _plain_text(message)}
        if hint is not None:
            entry["hint"] = hint
        entry.update(extra)
        self.warnings.append(entry)


def format_configs_table(console: Console, data: dict[str, Any]) -> None:
    """Render a Rich table of configurations grouped by project alias.

    Args:
        console: Rich Console instance.
        data: Dict with "configs" (list of config dicts) and "errors" (list of error dicts).
    """
    configs = data.get("configs", [])
    errors = data.get("errors", [])

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    if not configs:
        if not errors:
            console.print(
                "No configurations found. Use [bold]kbagent project add[/bold] to connect a project first."
            )
        else:
            console.print("No configurations retrieved (all projects failed).")
        return

    # Group configs by project alias
    projects_order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for cfg in configs:
        alias = cfg["project_alias"]
        if alias not in grouped:
            projects_order.append(alias)
            grouped[alias] = []
        grouped[alias].append(cfg)

    for alias in projects_order:
        project_configs = grouped[alias]
        table = Table(title=f"Configurations - {alias}")
        table.add_column("Component", style="bold cyan")
        table.add_column("Type", style="dim")
        table.add_column("Config ID", justify="right")
        table.add_column("Config Name")
        table.add_column("Folder", style="dim")
        table.add_column("Last Modified", style="dim")
        table.add_column("Modified By", style="dim")

        for cfg in project_configs:
            # Format last_modified to shorter form if present
            last_mod = cfg.get("last_modified", "")
            if last_mod and "T" in last_mod:
                last_mod = last_mod.split("T")[0]  # just date part

            table.add_row(
                cfg["component_id"],
                cfg["component_type"],
                cfg["config_id"],
                cfg["config_name"],
                cfg.get("folder", ""),
                last_mod,
                cfg.get("last_modified_by", ""),
            )

        console.print(table)
        console.print()


def format_config_detail(console: Console, data: dict[str, Any]) -> None:
    """Render detailed configuration information.

    Args:
        console: Rich Console instance.
        data: Configuration detail dict from the API.
    """
    alias = data.get("project_alias", "unknown")
    name = data.get("name", "Unknown")
    config_id = data.get("id", "")
    description = data.get("description", "")
    component_id = data.get("component_id", data.get("componentId", ""))

    header = f"Configuration Detail - {alias}"

    lines = [
        f"[bold]Name:[/bold] {name}",
        f"[bold]Config ID:[/bold] {config_id}",
        f"[bold]Component:[/bold] {component_id}",
    ]
    if description:
        lines.append(f"[bold]Description:[/bold] {description}")

    # Show configuration parameters if present
    configuration = data.get("configuration", {})
    if configuration:
        config_str = json.dumps(configuration, indent=2)
        lines.append(f"\n[bold]Configuration:[/bold]\n{config_str}")

    # keboola.sandboxes annotation (issue #304 bod #3): make explicit that
    # ``parameters.id`` is NOT the Storage workspace ID, and show the real
    # mapping resolved by the command layer.
    annotation = data.get("sandbox_annotation")
    if annotation:
        sb_id = annotation.get("sandbox_service_id")
        ws_id = annotation.get("storage_workspace_id")
        lines.append("\n[bold yellow]Sandbox / Workspace mapping:[/bold yellow]")
        lines.append(
            f"  [dim]parameters.id (sandbox-service):[/dim] {sb_id if sb_id is not None else '[dim](absent)[/dim]'}"
        )
        if ws_id is not None:
            lines.append(
                f"  [bold]Storage workspace ID:[/bold] [green]{ws_id}[/green]  "
                f"[dim](use with `kbagent workspace detail --workspace-id {ws_id}`)[/dim]"
            )
        else:
            lines.append(
                "  [bold]Storage workspace ID:[/bold] [dim]none[/dim] "
                "[yellow](no workspace currently backed by this config -- orphan sandbox)[/yellow]"
            )
        lines.append(f"  [dim]{annotation.get('note', '')}[/dim]")

    # Show rows if present
    rows = data.get("rows", [])
    if rows:
        lines.append(f"\n[bold]Rows:[/bold] {len(rows)} row(s)")
        for row in rows[:10]:  # Show at most 10 rows
            row_name = row.get("name", row.get("id", ""))
            lines.append(f"  - {row_name}")
        if len(rows) > 10:
            lines.append(f"  ... and {len(rows) - 10} more")

    panel = Panel("\n".join(lines), title=header, expand=False)
    console.print(panel)


_JOB_STATUS_STYLES = {
    "success": "bold green",
    "error": "bold red",
    "processing": "bold blue",
    "cancelled": "bold yellow",
    "terminated": "bold yellow",
}


def format_jobs_table(console: Console, data: dict[str, Any]) -> None:
    """Render a Rich table of jobs grouped by project alias.

    Args:
        console: Rich Console instance.
        data: Dict with "jobs" (list of job dicts) and "errors" (list of error dicts).
    """
    jobs = data.get("jobs", [])
    errors = data.get("errors", [])

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    if not jobs:
        if not errors:
            console.print(
                "No jobs found. Use [bold]kbagent project add[/bold] to connect a project first."
            )
        else:
            console.print("No jobs retrieved (all projects failed).")
        return

    # Detect if jobs span multiple projects
    project_aliases = {job.get("project_alias", "unknown") for job in jobs}
    multi_project = len(project_aliases) > 1

    table = Table(title="Jobs")
    table.add_column("Project", style="bold magenta")
    table.add_column("Job ID", justify="right")
    table.add_column("Status")
    table.add_column("Component", style="bold cyan")
    table.add_column("Config ID", justify="right")
    table.add_column("Created", style="dim")
    table.add_column("Duration", justify="right")

    # Track previous alias for visual grouping (show alias only on change)
    prev_alias = None
    for job in jobs:
        alias = job.get("project_alias", "unknown")
        status = job.get("status", "unknown")
        style = _JOB_STATUS_STYLES.get(status, "")
        status_display = f"[{style}]{status}[/{style}]" if style else status

        duration = _format_duration(job)

        # In multi-project mode, show alias only on first row of each group
        if multi_project:
            display_alias = alias if alias != prev_alias else ""
        else:
            display_alias = alias if prev_alias is None else ""
        prev_alias = alias

        table.add_row(
            display_alias,
            str(job.get("id", "")),
            status_display,
            job.get("component", ""),
            str(job.get("config", job.get("configId", ""))),
            job.get("createdTime", ""),
            duration,
        )

    console.print(table)
    console.print()


def _format_duration(job: dict[str, Any]) -> str:
    """Format job duration from startTime/endTime or durationSeconds."""
    duration_sec = job.get("durationSeconds")
    if duration_sec is not None:
        return _seconds_to_human(int(duration_sec))

    start = job.get("startTime")
    end = job.get("endTime")
    if start and end:
        try:
            start_dt = datetime.fromisoformat(start)
            end_dt = datetime.fromisoformat(end)
            delta = int((end_dt - start_dt).total_seconds())
            return _seconds_to_human(delta)
        except (ValueError, TypeError):
            pass

    return "-"


def _seconds_to_human(seconds: int) -> str:
    """Convert seconds to a human-readable duration string."""
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins}m"


def format_job_detail(console: Console, data: dict[str, Any]) -> None:
    """Render detailed job information as a Rich panel.

    Args:
        console: Rich Console instance.
        data: Job detail dict from the Queue API with project_alias.
    """
    alias = data.get("project_alias", "unknown")
    job_id = data.get("id", "")
    status = data.get("status", "unknown")
    style = _JOB_STATUS_STYLES.get(status, "")
    status_display = f"[{style}]{status}[/{style}]" if style else status

    lines = [
        f"[bold]Job ID:[/bold] {job_id}",
        f"[bold]Project:[/bold] {alias}",
        f"[bold]Status:[/bold] {status_display}",
        f"[bold]Component:[/bold] {data.get('component', '')}",
        f"[bold]Config ID:[/bold] {data.get('config', data.get('configId', ''))}",
        f"[bold]Mode:[/bold] {data.get('mode', '')}",
        f"[bold]Type:[/bold] {data.get('type', '')}",
    ]

    # Timing
    created = data.get("createdTime", "")
    start = data.get("startTime", "")
    end = data.get("endTime", "")
    duration = _format_duration(data)

    if created:
        lines.append(f"[bold]Created:[/bold] {created}")
    if start:
        lines.append(f"[bold]Started:[/bold] {start}")
    if end:
        lines.append(f"[bold]Ended:[/bold] {end}")
    lines.append(f"[bold]Duration:[/bold] {duration}")

    # Branch and orchestration
    branch_id = data.get("branchId")
    if branch_id:
        lines.append(f"[bold]Branch ID:[/bold] {branch_id}")
    orch_job = data.get("orchestrationJobId")
    if orch_job:
        lines.append(f"[bold]Orchestration Job:[/bold] {orch_job}")

    # Provenance: the token that created the job is the one factual signal of
    # HOW a run started (a human's email vs a scheduler's or trigger's token).
    creator = data.get("token")
    if isinstance(creator, dict) and creator.get("description"):
        lines.append(f"[bold]Created by token:[/bold] {creator.get('description')}")

    # URL
    url = data.get("url", "")
    if url:
        lines.append(f"[bold]URL:[/bold] {url}")

    # Result message
    result = data.get("result", {})
    if isinstance(result, dict):
        message = result.get("message", "")
        if message:
            lines.append(f"\n[bold]Result Message:[/bold]\n{message}")

        error_info = result.get("error", {})
        if isinstance(error_info, dict) and error_info:
            error_type = error_info.get("type", "")
            if error_type:
                lines.append(f"[bold]Error Type:[/bold] {error_type}")

    trigger_hint = data.get("trigger_hint")
    if trigger_hint:
        lines.append(f"\n[dim]{trigger_hint}[/dim]")

    panel = Panel("\n".join(lines), title=f"Job Detail - {job_id}", expand=False)
    console.print(panel)


_SHARING_TYPE_STYLES = {
    "organization": "bold cyan",
    "organization-project": "bold green",
    "data-science": "bold magenta",
}


def _project_label(alias: str, project_id: int, project_name: str) -> Text:
    """Create a styled project label. Unknown projects shown as dimmed #id."""
    if alias:
        return Text(alias, style="bold")
    label = Text(f"#{project_id}", style="dim")
    if project_name:
        label.append(f" ({project_name})", style="dim")
    return label


def format_lineage_table(console: Console, data: dict[str, Any]) -> None:
    """Render cross-project lineage data as Rich tables.

    Args:
        console: Rich Console instance.
        data: Dict with "edges", "shared_buckets", "linked_buckets", "summary", "errors".
    """
    edges = data.get("edges", [])
    shared_buckets = data.get("shared_buckets", [])
    linked_buckets = data.get("linked_buckets", [])
    summary = data.get("summary", {})
    errors = data.get("errors", [])

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    # Render summary
    _render_lineage_summary(console, summary)

    # Render edges table if available
    if edges:
        _render_edges_table(console, edges)
    elif shared_buckets or linked_buckets:
        # No edges but buckets exist -- show details
        if shared_buckets:
            _render_shared_buckets_table(console, shared_buckets)
        if linked_buckets:
            _render_linked_buckets_table(console, linked_buckets)
    elif not errors:
        console.print("\nNo bucket sharing detected across queried projects.")


def _render_lineage_summary(console: Console, summary: dict[str, Any]) -> None:
    """Render a summary line for lineage results."""
    shared = summary.get("total_shared_buckets", 0)
    linked = summary.get("total_linked_buckets", 0)
    edge_count = summary.get("total_edges", 0)
    queried = summary.get("projects_queried", 0)

    console.print(
        f"\nFound [bold]{shared}[/bold] shared bucket(s) with "
        f"[bold]{edge_count}[/bold] link(s) across "
        f"[bold]{queried}[/bold] project(s)."
    )
    if linked:
        console.print(f"  [dim]{linked} linked bucket(s) detected.[/dim]")
    console.print()


def _render_edges_table(console: Console, edges: list[dict[str, Any]]) -> None:
    """Render the main edges table showing data flow between projects."""
    table = Table(title="Data Flow Edges")
    table.add_column("Source Project", style="bold magenta")
    table.add_column("Source Bucket", style="cyan")
    table.add_column("Sharing Type", style="dim")
    table.add_column("Target Project", style="bold magenta")
    table.add_column("Target Bucket", style="cyan")

    for edge in edges:
        source_label = _project_label(
            edge.get("source_project_alias", ""),
            edge.get("source_project_id", 0),
            edge.get("source_project_name", ""),
        )
        target_label = _project_label(
            edge.get("target_project_alias", ""),
            edge.get("target_project_id", 0),
            edge.get("target_project_name", ""),
        )
        sharing_type = edge.get("sharing_type", "")
        style = _SHARING_TYPE_STYLES.get(sharing_type, "")
        sharing_display = Text(sharing_type, style=style) if style else Text(sharing_type)

        table.add_row(
            source_label,
            edge.get("source_bucket_id", ""),
            sharing_display,
            target_label,
            edge.get("target_bucket_id", ""),
        )

    console.print(table)
    console.print()


def _render_shared_buckets_table(console: Console, shared_buckets: list[dict[str, Any]]) -> None:
    """Render a table of shared buckets (no linked targets found)."""
    table = Table(title="Shared Buckets (no linked targets found)")
    table.add_column("Project", style="bold magenta")
    table.add_column("Bucket ID", style="cyan")
    table.add_column("Bucket Name")
    table.add_column("Sharing Type", style="dim")

    for sb in shared_buckets:
        table.add_row(
            sb.get("project_alias", ""),
            sb.get("bucket_id", ""),
            sb.get("bucket_name", ""),
            sb.get("sharing_type", ""),
        )

    console.print(table)
    console.print()


def _render_linked_buckets_table(console: Console, linked_buckets: list[dict[str, Any]]) -> None:
    """Render a table of linked buckets (incoming links)."""
    table = Table(title="Linked Buckets (incoming)")
    table.add_column("Project", style="bold magenta")
    table.add_column("Bucket ID", style="cyan")
    table.add_column("Source Bucket", style="dim")
    table.add_column("Source Project", style="dim")
    table.add_column("Read-only", justify="center")

    for lb in linked_buckets:
        readonly = "[green]yes[/green]" if lb.get("is_readonly") else "[dim]no[/dim]"
        table.add_row(
            lb.get("project_alias", ""),
            lb.get("bucket_id", ""),
            lb.get("source_bucket_id", ""),
            lb.get("source_project_name", ""),
            readonly,
        )

    console.print(table)
    console.print()


def format_branches_table(console: Console, data: dict[str, Any]) -> None:
    """Render a Rich table of development branches grouped by project alias.

    Args:
        console: Rich Console instance.
        data: Dict with "branches" (list of branch dicts) and "errors" (list of error dicts).
    """
    branches = data.get("branches", [])
    errors = data.get("errors", [])

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    if not branches:
        if not errors:
            console.print(
                "No branches found. Use [bold]kbagent project add[/bold] to connect a project first."
            )
        else:
            console.print("No branches retrieved (all projects failed).")
        return

    active_branches = data.get("active_branches", {})

    table = Table(title="Development Branches")
    table.add_column("Project", style="bold magenta")
    table.add_column("Branch ID", justify="right")
    table.add_column("Name", style="bold cyan")
    table.add_column("Default", justify="center")
    table.add_column("Active", justify="center")
    table.add_column("Description", style="dim", max_width=40)
    table.add_column("Created", style="dim")

    prev_alias = None
    for branch in branches:
        alias = branch.get("project_alias", "unknown")
        is_default = branch.get("isDefault", False)
        default_display = "[green]yes[/green]" if is_default else "[dim]no[/dim]"

        branch_id = branch.get("id")
        active_id = active_branches.get(alias)
        # Compare as int to handle potential type mismatch from API
        is_active = (
            branch_id is not None and active_id is not None and int(branch_id) == int(active_id)
        )
        active_display = "[bold green]>>>[/bold green]" if is_active else ""

        display_alias = alias if alias != prev_alias else ""
        prev_alias = alias

        table.add_row(
            display_alias,
            str(branch.get("id", "")),
            branch.get("name", ""),
            default_display,
            active_display,
            branch.get("description", ""),
            branch.get("created", ""),
        )

    console.print(table)
    console.print()


def format_branch_metadata_table(console: Console, data: dict[str, Any]) -> None:
    """Render branch metadata entries as a Rich table.

    Args:
        console: Rich Console instance.
        data: Dict with project_alias, branch_id, and metadata (list of entries).
    """
    entries = data.get("metadata", [])
    alias = data.get("project_alias", "unknown")
    branch_id = data.get("branch_id", "default")

    if not entries:
        console.print(
            f"No metadata on branch [bold]{branch_id}[/bold] of project "
            f"[bold magenta]{alias}[/bold magenta]."
        )
        return

    table = Table(title=f"Branch Metadata  -  project: {alias}  -  branch: {branch_id}")
    table.add_column("ID", justify="right", style="dim")
    table.add_column("Key", style="bold cyan")
    table.add_column("Value", max_width=60)
    table.add_column("Provider", style="dim")
    table.add_column("Timestamp", style="dim")

    for entry in entries:
        value = str(entry.get("value", ""))
        if "\n" in value:
            first_line = value.splitlines()[0]
            value = f"{first_line} [dim](+{len(value.splitlines()) - 1} more lines)[/dim]"
        table.add_row(
            str(entry.get("id", "")),
            str(entry.get("key", "")),
            value,
            str(entry.get("provider", "")),
            str(entry.get("timestamp", "")),
        )

    console.print(table)


def format_doctor_panel(console: Console, data: dict[str, Any]) -> None:
    """Render doctor check results as a Rich panel with colored status indicators.

    Args:
        console: Rich Console instance.
        data: Dict with "checks" list and "summary" dict from DoctorService.
    """
    status_icons = {
        "pass": "[bold green]PASS[/bold green]",
        "fail": "[bold red]FAIL[/bold red]",
        "warn": "[bold yellow]WARN[/bold yellow]",
    }

    checks = data.get("checks", [])
    lines = [
        f"  {status_icons.get(c['status'], '[dim]SKIP[/dim]')}  {c['name']}: {c['message']}"
        for c in checks
    ]

    summary = data.get("summary", {})
    parts = [f"{summary.get('total', 0)} checks"]
    if summary.get("passed"):
        parts.append(f"[green]{summary['passed']} passed[/green]")
    if summary.get("failed"):
        parts.append(f"[red]{summary['failed']} failed[/red]")
    if summary.get("warnings"):
        parts.append(f"[yellow]{summary['warnings']} warnings[/yellow]")

    lines.append("")
    lines.append(f"  Summary: {', '.join(parts)}")

    console.print(Panel("\n".join(lines), title="kbagent doctor", expand=False))


def format_workspaces_table(console: Console, data: dict[str, Any]) -> None:
    """Render a Rich table of workspaces grouped by project alias.

    Args:
        console: Rich Console instance.
        data: Dict with "workspaces" and "errors" lists.
    """
    workspaces = data.get("workspaces", [])
    errors = data.get("errors", [])

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    if not workspaces:
        if not errors:
            console.print(
                "No workspaces found. Use [bold]kbagent workspace create[/bold] to create one."
            )
        else:
            console.print("No workspaces retrieved (all projects failed).")
        return

    table = Table(title="Workspaces")
    table.add_column("Project", style="bold magenta")
    table.add_column("ID", justify="right")
    table.add_column("Name", style="bold cyan")
    table.add_column("Backend")
    table.add_column("Schema")
    # Login type + RO + QS surface the three Query-Service compatibility signals
    # that were previously invisible to data-app developers (issue #304).
    # Width-clamped because ``snowflake-service-keypair`` is the longest known
    # value; clamp leaves room for the wider table on standard terminals.
    table.add_column("Login Type", max_width=24)
    table.add_column("RO", justify="center")
    table.add_column("QS", justify="center")
    table.add_column("Token", max_width=32)
    table.add_column("Created", style="dim")
    table.add_column("Last activity", style="dim")

    prev_alias = None
    for ws in workspaces:
        alias = ws.get("project_alias", "unknown")
        display_alias = alias if alias != prev_alias else ""
        prev_alias = alias

        login_type = ws.get("login_type", "") or "[dim]?[/dim]"
        ro_cell = "[green]yes[/green]" if ws.get("read_only") else "no"
        if ws.get("qs_compatible") is True:
            qs_cell = "[green]yes[/green]"
        elif ws.get("login_type"):
            # We have a loginType but it is not on the confirmed whitelist.
            # Yellow rather than red: the policy varies per stack (see
            # snowflake-legacy-service in constants.py) and we do not want to
            # actively discourage a workspace that might in fact work.
            qs_cell = "[yellow]?[/yellow]"
        else:
            qs_cell = "[dim]?[/dim]"

        table.add_row(
            display_alias,
            str(ws.get("workspace_id", ws.get("id", ""))),
            ws.get("name", ""),
            ws.get("backend", ""),
            ws.get("schema", ""),
            login_type,
            ro_cell,
            qs_cell,
            ws.get("creator_token_description") or "",
            ws.get("created", ""),
            ws.get("last_activity_at") or "",
        )

    console.print(table)
    console.print(
        "[dim]RO = read-only storage access. QS = Query Service compatible "
        "(yes = confirmed whitelist, ? = loginType not on confirmed list, "
        "may still work). See `kbagent workspace list --qs-compatible` to "
        "filter to data-app-ready workspaces.[/dim]"
    )
    console.print()


def format_query_results(console: Console, data: dict[str, Any]) -> None:
    """Render SQL query results.

    Shows query status plus, per statement, a Rich table built from the
    structured ``columns``/``rows`` returned by the fast inline path. Falls back
    to a CSV preview when only ``csv_data`` is present (the ``--full`` export
    path, which returns a CSV string without structured columns).

    Args:
        console: Rich Console instance.
        data: Dict with query execution results.
    """
    alias = data.get("project_alias", "unknown")
    workspace_id = data.get("workspace_id", "")
    status = data.get("status", "unknown")

    console.print(
        Panel(
            f"[bold]Project:[/bold] {alias}\n"
            f"[bold]Workspace:[/bold] {workspace_id}\n"
            f"[bold]Status:[/bold] {status}",
            title=f"Query Results - Workspace {workspace_id}",
            expand=False,
        )
    )

    statements = data.get("statements", [])
    for i, stmt in enumerate(statements):
        console.print(
            f"\n[bold]Statement {i + 1}:[/bold] "
            f"{stmt.get('status', 'unknown')} ・ {stmt.get('rows_affected', 0)} rows"
        )
        _render_statement_result(console, stmt)


def _render_statement_result(console: Console, stmt: dict[str, Any]) -> None:
    """Render a single statement's result set (structured table or CSV preview)."""
    columns = stmt.get("columns")
    rows = stmt.get("rows")
    if columns and rows is not None:
        table = Table(show_lines=False)
        for col in columns:
            table.add_column(str(col.get("name", "")))
        for row in rows:
            table.add_row(*["" if value is None else str(value) for value in row])
        console.print(table)
        if stmt.get("truncated"):
            total = stmt.get("total_rows")
            shown = stmt.get("row_count", len(rows))
            suffix = f" of {total}" if total is not None else ""
            console.print(
                f"  [dim]Showing first {shown}{suffix} rows. "
                f"Use --full for the complete result set.[/dim]"
            )
        return

    # Fallback: --full export path returns a CSV string with no structured columns.
    csv_data = stmt.get("csv_data", "")
    if not csv_data:
        return
    csv_lines = csv_data.strip().split("\n")
    preview_count = min(len(csv_lines), 11)  # header + 10 rows
    console.print("  [bold]Results:[/bold]")
    for csv_line in csv_lines[:preview_count]:
        console.print(f"    {csv_line}")
    if len(csv_lines) > preview_count:
        console.print(f"    ... ({len(csv_lines) - preview_count} more rows)")


def format_search_results(console: Console, data: dict[str, Any]) -> None:
    """Render search results as a Rich table with match locations.

    Args:
        console: Rich Console instance.
        data: Dict with "matches", "errors", and "stats".
    """
    matches = data.get("matches", [])
    stats = data.get("stats", {})

    # A failed project is an `Error:` line from finish_fanout (HO2), not part of the table.

    if not matches:
        console.print(
            f"No matches found. Searched {stats.get('configs_searched', 0)} "
            f"configurations across {stats.get('projects_searched', 0)} project(s)."
        )
        return

    table = Table(title="Search Results")
    table.add_column("Project", style="bold cyan")
    table.add_column("Component", style="dim")
    table.add_column("Config ID", justify="right")
    table.add_column("Config Name")
    table.add_column("Hits", justify="right", style="bold yellow")
    table.add_column("Match Locations", style="dim", max_width=60)

    for match in matches:
        locations = match.get("match_locations", [])
        # Show first 3 locations, truncate the rest
        display_locations = ", ".join(locations[:3])
        if len(locations) > 3:
            display_locations += f", ... (+{len(locations) - 3})"

        table.add_row(
            match["project_alias"],
            match["component_id"],
            match["config_id"],
            match["config_name"],
            str(match.get("match_count", len(locations))),
            display_locations,
        )

    console.print(table)
    console.print(
        f"\n[bold]{stats.get('matches_found', 0)}[/bold] matching config(s) "
        f"in {stats.get('configs_searched', 0)} searched "
        f"across {stats.get('projects_searched', 0)} project(s)."
    )
