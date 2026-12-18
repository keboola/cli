"""How the kbagent self-reinstall is actually executed (issue #528).

Both self-update entry points -- the startup hook in :mod:`.auto_update` and
the explicit ``kbagent update`` command -- ultimately run one install command.
*Where* that command runs is a correctness question, not a detail:

``uv tool install`` replaces the files of the tool environment the running
kbagent comes from. With ``--force`` it **removes** the environment and then
creates a fresh venv at the same path (``uv-tool/src/lib.rs``:
``create_environment`` -> *"Remove any existing environment"* -> ``create_venv``).
Without ``--force`` (the self-update command) it uninstalls every package of
the environment (``--reinstall``) and then installs the new ones.
Neither is atomic or rollback-able. On POSIX that is harmless --
unlinking a file another process holds open leaves that process's inode intact,
so a running kbagent survives having its own venv replaced under it. On Windows
it is fatal: uv's trampoline (``kbagent.exe``) loads the tool venv's interpreter
DLL **in-process**, so those files are locked; the removal deletes everything it
can, hits a locked file, and aborts -- leaving a gutted venv. Upstream tracks the
same failure as astral-sh/uv#11930.

This module therefore provides two things:

* :func:`run_install` -- a subprocess runner that **never kills the installer**.
  ``subprocess.run(timeout=...)`` terminates the child on timeout, which on
  Windows is ``TerminateProcess`` -- a hard kill of uv mid-write produces exactly
  the same gutted venv as a lock failure. When the deadline passes we stop
  *waiting*; we do not stop *uv*.
* :func:`request_deferred_update` -- schedules the install to run from a detached
  helper **after** every kbagent process has exited, so nothing holds the target
  environment open. The result is reported by the next kbagent startup.

The helper is a PowerShell one-liner: Windows PowerShell 5.1 is an in-box OS
component on every supported Windows 10/11 edition, and ``ExecutionPolicy``
governs script *files*, not ``-Command`` strings, so no policy can block it.
Its script text is built by pure functions so the exact contract is unit-testable
on POSIX CI.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PureWindowsPath

import platformdirs

from .constants import (
    DEFERRED_UPDATE_ABANDONED_MARKER,
    DEFERRED_UPDATE_EXIT_FILENAME,
    DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT,
    DEFERRED_UPDATE_LOG_FILENAME,
    DEFERRED_UPDATE_LOG_MAX_BYTES,
    DEFERRED_UPDATE_MARKER_FILENAME,
    DEFERRED_UPDATE_MAX_WAIT_SECONDS,
    DEFERRED_UPDATE_OUTPUT_MAX_CHARS,
    DEFERRED_UPDATE_POLL_SECONDS,
    DEFERRED_UPDATE_PROCESS_NAME,
    DEFERRED_UPDATE_STALE_SECONDS,
    ENV_DEFER_UPDATE,
)

logger = logging.getLogger(__name__)

# Windows-only process-creation flags. Absent on POSIX, where the detached
# helper path is never taken; `getattr` keeps the module importable there.
#
# `CREATE_NO_WINDOW`, and deliberately NOT `DETACHED_PROCESS` (issue #571). The
# two read as synonyms -- "run this hidden in the background" -- but differ in
# the one way that matters: `DETACHED_PROCESS` gives the child no console *at
# all*, and `powershell.exe` is a console application whose host cannot start
# without one. It exits 0, in under a second, having executed nothing.
#
# Zero, silently, is the worst shape this failure can take. `Popen` returns a
# live-looking handle, the marker is already written, and the single-flight
# guard then suppresses every retry for the full 24-hour staleness window while
# each launch keeps printing "Updating in the background". Nothing is corrupted
# -- it fails safe -- but the update never arrives and nobody is told.
#
# Measured on one Windows 11 box, back to back, fresh install of the same wheel
# per trial, only this flag changed:
#
#     DETACHED_PROCESS   0/3 updated, no exit file, helper never visible in
#                        the process list across 46 s of 1.5 s sampling
#     CREATE_NO_WINDOW   3/3 updated, exit file and full install log written
#
# `CREATE_NO_WINDOW` still creates a console, it just never shows it.
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

# Fallback location of the in-box Windows PowerShell, used when PATH lookup
# fails (a stripped PATH in a service context, a broken shell profile).
_WINDOWS_POWERSHELL_RELATIVE = r"System32\WindowsPowerShell\v1.0\powershell.exe"
_WINDOWS_UPDATE_POLL_MS = 200
_WINDOWS_UPDATE_IDLE_SECONDS = 5
_WINDOWS_UV_ENTRYPOINT_CONFLICT = (
    "Executable already exists: kbagent.exe (use `--force` to overwrite)"
)


class InstallStatus(Enum):
    """Terminal state of one install-command execution.

    ``STILL_RUNNING`` is deliberately not a failure: the installer outran our
    patience, not our expectations. We stopped waiting and left it working.
    """

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STILL_RUNNING = "still_running"


@dataclass(frozen=True)
class InstallRun:
    """Outcome of running one install command, plus whatever it printed."""

    status: InstallStatus
    exit_code: int | None
    output: str
    log_path: Path


@dataclass(frozen=True)
class DeferredUpdateRequest:
    """Everything the detached helper needs; nothing it can re-derive."""

    from_version: str
    target_version: str
    install_command: tuple[str, ...]
    recovery_command: str | None
    #: ``install_command`` in copy link mode, run once only when the first
    #: install fails on a uv hardlink error (issue #786). ``None`` = no retry.
    hardlink_retry_command: tuple[str, ...] | None = None
    #: A major crossing asked for with ``kbagent update --major`` (CLI-40).
    #: Written to the marker so the next major can tell it from the automatic
    #: crossing at the migration date.
    major_flag: bool = False


class DeferredUpdateStatus(Enum):
    """What became of a previously scheduled deferred update."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABANDONED = "abandoned"
    LOST = "lost"


@dataclass(frozen=True)
class ClassifiedExit:
    """What the helper's exit file meant, and the code behind it if any."""

    status: DeferredUpdateStatus
    exit_code: int | None


@dataclass(frozen=True)
class DeferredUpdateReport:
    """A finished deferred update, ready to be reported to the user once."""

    status: DeferredUpdateStatus
    from_version: str
    target_version: str
    exit_code: int | None
    recovery_command: str | None
    log_path: Path
    #: The marker of the major gate said ``kbagent update --major`` (CLI-40).
    #: False for a marker of an older client, which has no such key.
    major_flag: bool = False
    #: This process moved the marker away before it read it, so no other
    #: process reports the same update (#791 row 28). False when the state
    #: directory did not allow the move: the report is still shown, but the
    #: first-run refusal of a major update is not recorded from it.
    claimed: bool = False


def state_dir() -> Path:
    """Directory holding deferred-update bookkeeping files.

    The global config directory, matching the version cache in
    :mod:`.auto_update` -- deferred state must outlive the process that
    scheduled it and must be found by an unrelated later invocation.
    """
    return Path(platformdirs.user_config_dir("keboola-agent-cli"))


def _marker_path() -> Path:
    return state_dir() / DEFERRED_UPDATE_MARKER_FILENAME


def _exit_path() -> Path:
    return state_dir() / DEFERRED_UPDATE_EXIT_FILENAME


def log_path() -> Path:
    """Path the installer's combined output is appended to."""
    return state_dir() / DEFERRED_UPDATE_LOG_FILENAME


def should_defer() -> bool:
    """Whether the install must run out-of-process rather than inline.

    Windows by default, because there the in-place venv removal performed by
    ``uv tool install`` cannot survive the running process holding it open.
    ``KBAGENT_DEFER_UPDATE`` forces the decision either way -- ``1`` to exercise
    the deferred path on POSIX (how CI covers it end to end), ``0`` as an escape
    hatch for a Windows user who would rather take the in-place risk.
    """
    raw = os.environ.get(ENV_DEFER_UPDATE, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return os.name == "nt"


def run_install(command: tuple[str, ...], *, timeout: float) -> InstallRun:
    """Run an install command, waiting at most ``timeout`` -- and never killing it.

    ``subprocess.run(..., timeout=...)`` kills the child when the deadline
    passes. For a package installer that is the worst possible response: uv is
    then terminated part-way through recreating a venv, which leaves the same
    half-deleted environment a Windows file lock would (issue #528). Here the
    deadline only bounds *our* waiting; the installer keeps running and finishes
    the transaction it started.

    Output goes to :func:`log_path` rather than a pipe, for the same reason --
    ``PIPE`` would deadlock once the OS buffer filled and we stopped reading,
    and a child we intend to outlive must not be writing into a pipe whose
    reader is gone.

    Args:
        command: Full argv of the installer.
        timeout: Seconds to wait before giving up on the wait (not on the child).

    Returns:
        :class:`InstallRun` describing the outcome and the captured output.
    """
    destination = log_path()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.debug("Could not create the update log directory", exc_info=True)

    # Where this run's own output begins. The log is shared -- the Windows
    # deferred helper appends to it too -- so reporting the tail of the whole
    # file would attribute someone else's transcript to this command.
    start_offset = _roll_log_if_oversized(destination)

    try:
        with destination.open("a", encoding="utf-8", errors="replace") as sink:
            process = subprocess.Popen(
                list(command),
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
            try:
                exit_code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return InstallRun(
                    status=InstallStatus.STILL_RUNNING,
                    exit_code=None,
                    output=_tail(destination, start=start_offset),
                    log_path=destination,
                )
    except OSError as exc:
        return InstallRun(
            status=InstallStatus.FAILED,
            exit_code=None,
            output=str(exc),
            log_path=destination,
        )

    return InstallRun(
        status=InstallStatus.SUCCEEDED if exit_code == 0 else InstallStatus.FAILED,
        exit_code=exit_code,
        output=_tail(destination, start=start_offset),
        log_path=destination,
    )


def _roll_log_if_oversized(path: Path) -> int:
    """Bound the shared log, and return the offset this run should read from.

    Returns 0 when the file was rolled or does not exist yet, otherwise its
    current size -- everything past that point is what this run writes.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return 0
    if size < DEFERRED_UPDATE_LOG_MAX_BYTES:
        return size
    try:
        path.unlink()
    except OSError:
        logger.debug("Could not roll the oversized update log", exc_info=True)
        return size
    return 0


def _tail(path: Path, *, start: int = 0, max_chars: int = DEFERRED_UPDATE_OUTPUT_MAX_CHARS) -> str:
    """Return what was appended from ``start``, or "" if unreadable.

    Read as bytes and decoded here rather than via ``read_text`` so the offset
    is exact and a byte range split mid-character cannot raise -- the child may
    still be writing while we read.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            payload = handle.read()
    except OSError:
        return ""
    return payload.decode("utf-8", errors="replace")[-max_chars:].strip()


def quote_for_powershell(value: str) -> str:
    """Wrap ``value`` in a PowerShell single-quoted literal.

    Single quotes are the only PowerShell string form with no escape sequences
    at all -- no ``$`` expansion, no backtick escapes -- so a Windows path full
    of backslashes passes through untouched. The one character needing care is
    the quote itself, which is escaped by doubling.
    """
    return "'" + value.replace("'", "''") + "'"


def _hardlink_retry_lines(request: DeferredUpdateRequest) -> list[str]:
    """PowerShell lines that retry the install once in copy link mode (issue #786).

    They run only when the first install failed and its output carries uv's
    hardlink error (case-sensitive ``-cmatch``, so uv's successful-fallback
    warning does not count). A host that can hardlink keeps uv's faster
    default. Both outputs go to the same log, with a notice between them.
    """
    if request.hardlink_retry_command is None:
        return []
    quoted_retry = " ".join(quote_for_powershell(part) for part in request.hardlink_retry_command)
    failure_text = quote_for_powershell(DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT)
    notice = quote_for_powershell(
        "kbagent: the install failed on a hardlink error; retrying with --link-mode copy"
    )
    return [
        f"  if (($code -ne 0) -and ($output -cmatch [regex]::Escape({failure_text}))) {{",
        f"    $output += {notice} + [Environment]::NewLine",
        f"    $output += (& {quoted_retry} 2>&1 | Out-String -Width 4096)",
        "    $code = $LASTEXITCODE",
        "  }",
    ]


def _force_retry_lines(request: DeferredUpdateRequest) -> list[str]:
    command = request.install_command
    if (
        command[1:3] != ("tool", "install")
        or PureWindowsPath(command[0]).name.casefold() not in {"uv", "uv.exe"}
        or "--force" in command
    ):
        return []
    # This conflict leaves no working install. Keep the ordinary in-place
    # update for other failures; force would rebuild (and could lose) the venv.
    retry = request.hardlink_retry_command or command
    argv = " ".join(quote_for_powershell(part) for part in (*retry[:3], "--force", *retry[3:]))
    conflict = quote_for_powershell(_WINDOWS_UV_ENTRYPOINT_CONFLICT)
    notice = quote_for_powershell("kbagent: the executable already exists; retrying with --force")
    return [
        f"  if (($code -ne 0) -and ($output -cmatch [regex]::Escape({conflict}))) {{",
        f"    $output += {notice} + [Environment]::NewLine",
        f"    $output += (& {argv} 2>&1 | Out-String -Width 4096)",
        "    $code = $LASTEXITCODE",
        "  }",
    ]


def build_waiter_script(
    request: DeferredUpdateRequest,
    *,
    pid: int,
    exit_file: Path,
    install_log: Path,
    max_wait_seconds: int = DEFERRED_UPDATE_MAX_WAIT_SECONDS,
    poll_milliseconds: int = _WINDOWS_UPDATE_POLL_MS,
    idle_seconds: int = _WINDOWS_UPDATE_IDLE_SECONDS,
    process_name: str = DEFERRED_UPDATE_PROCESS_NAME,
    abandoned_marker: str = DEFERRED_UPDATE_ABANDONED_MARKER,
) -> str:
    """Build the PowerShell program the detached helper runs.

    It waits twice, deliberately. ``Wait-Process -Id`` covers the process that
    scheduled the update even when it is not named ``kbagent`` (``python -m
    keboola_agent_cli``); the ``Get-Process -Name`` loop then covers every
    *other* kbagent still holding the environment open, which is the case the
    PID wait cannot see. Require a quiet window across multiple samples, so a
    short gap between calls does not start the install. This cannot stop a
    caller from launching again after the helper starts the install.

    If the helper does not observe sustained idleness within the wait budget,
    it installs **nothing** and records that it gave up. The update can retry
    on a later run.

    The installer's output is appended through ``UTF8Encoding($false)`` rather
    than a ``*>>`` redirection. Windows PowerShell 5.1 writes redirections as
    **UTF-16LE with a BOM**, which made the shared install log unreadable as the
    UTF-8 every other writer and reader of that file assumes -- caught by the
    Windows CI job, which is the only place the helper actually executes.

    Returns:
        A self-contained script suitable for ``powershell.exe -Command``.
    """
    quoted_argv = " ".join(quote_for_powershell(part) for part in request.install_command)
    exit_literal = quote_for_powershell(str(exit_file))
    log_literal = quote_for_powershell(str(install_log))
    name_literal = quote_for_powershell(process_name)
    abandoned_literal = quote_for_powershell(abandoned_marker)

    return "\n".join(
        [
            f"$exitFile = {exit_literal}",
            f"$logFile = {log_literal}",
            "try {",
            "  $timer = [System.Diagnostics.Stopwatch]::StartNew()",
            f"  Wait-Process -Id {pid} -Timeout {max_wait_seconds} -ErrorAction SilentlyContinue",
            "  $idleSince = $null",
            "  $idle = $false",
            f"  while ($timer.Elapsed.TotalSeconds -lt {max_wait_seconds}) {{",
            f"    if (Get-Process -Name {name_literal} -ErrorAction SilentlyContinue) {{",
            "      $idleSince = $null",
            "    } elseif ($null -eq $idleSince) {",
            "      $idleSince = $timer.Elapsed.TotalSeconds",
            f"    }} elseif (($timer.Elapsed.TotalSeconds - $idleSince) -ge {idle_seconds}) {{",
            "      $idle = $true",
            "      break",
            "    }",
            f"    Start-Sleep -Milliseconds {poll_milliseconds}",
            "  }",
            "  if (-not $idle) {",
            f"    Set-Content -LiteralPath $exitFile -Value {abandoned_literal}",
            "    exit 0",
            "  }",
            # -Width keeps Out-String from wrapping uv's output at the default
            # console width and mangling long requirement lines in the log.
            f"  $output = (& {quoted_argv} 2>&1 | Out-String -Width 4096)",
            # Captured before anything else runs, so nothing can clobber it.
            "  $code = $LASTEXITCODE",
            *_hardlink_retry_lines(request),
            *_force_retry_lines(request),
            (
                "  [System.IO.File]::AppendAllText("
                "$logFile, $output, (New-Object System.Text.UTF8Encoding $false))"
            ),
            "  Set-Content -LiteralPath $exitFile -Value ([string]$code)",
            "} catch {",
            (
                "  [System.IO.File]::AppendAllText("
                "$logFile, ($_ | Out-String -Width 4096), (New-Object System.Text.UTF8Encoding $false))"
            ),
            "  Set-Content -LiteralPath $exitFile -Value 'failed'",
            "}",
        ]
    )


def build_posix_waiter_script(
    request: DeferredUpdateRequest,
    *,
    pid: int,
    exit_file: Path,
    install_log: Path,
    max_wait_seconds: int = DEFERRED_UPDATE_MAX_WAIT_SECONDS,
    poll_seconds: int = DEFERRED_UPDATE_POLL_SECONDS,
    process_name: str = DEFERRED_UPDATE_PROCESS_NAME,
    abandoned_marker: str = DEFERRED_UPDATE_ABANDONED_MARKER,
) -> str:
    """Build the ``sh`` program of the detached helper on Linux and macOS (CLI-40).

    POSIX installs inline everywhere else (replacing an open file is safe
    there), but a major crossing must not run under a live kbagent: the
    current command finishes on the old major, and a running ``kbagent serve``
    holds the install. The contract is the PowerShell helper's: wait for the
    scheduling PID, then for every other kbagent; give up after
    ``max_wait_seconds`` and record ``abandoned_marker`` without installing.

    Other kbagent processes of the same user are found by ``pgrep -u``:
    ``-x kbagent`` (Linux names a script after its file) and ``-f`` on the
    entry point, a Python interpreter followed by a path ending in
    ``/bin/kbagent`` (macOS names the process after the interpreter). The path
    may contain spaces (``/Users/First Last/.local/bin/kbagent``). A command
    line without a Python interpreter or without ``/bin/kbagent`` does not count. The ``[/]``
    bracket keeps the pattern from matching this script's own command line.
    Without ``pgrep`` only the scheduling process is waited for.
    """
    argv = " ".join(shlex.quote(part) for part in request.install_command)
    exact = shlex.quote(process_name)
    entry_point = shlex.quote(f"[Pp]ython[^ ]* .*[/]bin[/]{process_name}( |$)")
    others = (
        f'{{ pgrep -u "$(id -u)" -x {exact} || pgrep -u "$(id -u)" -f {entry_point}; }}'
        " >/dev/null 2>&1"
    )
    return "\n".join(
        [
            f"exit_file={shlex.quote(str(exit_file))}",
            f"log_file={shlex.quote(str(install_log))}",
            f"deadline=$(( $(date +%s) + {max_wait_seconds} ))",
            f'while kill -0 {pid} 2>/dev/null && [ "$(date +%s)" -lt "$deadline" ]; do',
            f"  sleep {poll_seconds}",
            "done",
            f'while {others} && [ "$(date +%s)" -lt "$deadline" ]; do',
            f"  sleep {poll_seconds}",
            "done",
            f"if kill -0 {pid} 2>/dev/null || {others}; then",
            f'  printf "%s\\n" {shlex.quote(abandoned_marker)} > "$exit_file"',
            "  exit 0",
            "fi",
            f"out=$({argv} 2>&1)",
            "code=$?",
            'printf "%s\\n" "$out" >> "$log_file"',
            *_posix_hardlink_retry_lines(request),
            'printf "%s\\n" "$code" > "$exit_file"',
        ]
    )


def _posix_hardlink_retry_lines(request: DeferredUpdateRequest) -> list[str]:
    """``sh`` lines that retry the install once after a uv hardlink error (#786).

    The same contract as :func:`_hardlink_retry_lines`. Today the retry
    command is built only on Windows (``_uv_link_mode_args``), so on Linux and
    macOS these lines are emitted only when a caller passes one.
    """
    if request.hardlink_retry_command is None:
        return []
    retry = " ".join(shlex.quote(part) for part in request.hardlink_retry_command)
    failure_text = shlex.quote(DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT)
    notice = shlex.quote(
        "kbagent: the install failed on a hardlink error; retrying with --link-mode copy"
    )
    return [
        f'if [ "$code" -ne 0 ] && printf "%s" "$out" | grep -qF -- {failure_text}; then',
        f'  printf "%s\\n" {notice} >> "$log_file"',
        f"  out=$({retry} 2>&1)",
        "  code=$?",
        '  printf "%s\\n" "$out" >> "$log_file"',
        "fi",
    ]


def resolve_posix_shell() -> str | None:
    """``/bin/sh`` for the POSIX helper; None on Windows or when it is missing."""
    if os.name == "nt":
        return None
    return "/bin/sh" if Path("/bin/sh").is_file() else None


def resolve_powershell() -> str | None:
    """Locate an interpreter for the detached helper.

    Prefers in-box Windows PowerShell, falling back to PowerShell 7 (``pwsh``)
    and finally to the absolute ``System32`` path for the case where PATH has
    been stripped. ``None`` means we must not schedule anything -- the caller
    then tells the user the exact command instead of risking an in-place
    install.
    """
    for candidate in ("powershell", "pwsh"):
        found = shutil.which(candidate)
        if found:
            return found
    # `os.environ` upper-cases its keys on Windows, so the canonical spelling
    # of `%SystemRoot%` here is the all-caps one.
    system_root = os.environ.get("SYSTEMROOT")
    if system_root:
        fallback = Path(system_root) / _WINDOWS_POWERSHELL_RELATIVE
        if fallback.is_file():
            return str(fallback)
    return None


def build_helper_command(powershell: str, script: str) -> list[str]:
    """Build the argv that launches the waiter script detached from any console."""
    return [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        script,
    ]


def is_update_pending() -> bool:
    """Whether a scheduled deferred update is still waiting to run.

    Single-flight guard: every kbagent startup evaluates the same update, so
    without this a handful of shells opened in a row would each spawn their own
    helper and they would race each other into the very corruption this module
    exists to prevent.
    """
    marker = _read_marker()
    if marker is None:
        return False
    if _exit_path().is_file():
        return False
    return not _marker_is_stale(marker)


def _marker_is_stale(marker: dict) -> bool:
    try:
        return (time.time() - float(marker["requested_at"])) > DEFERRED_UPDATE_STALE_SECONDS
    except (KeyError, TypeError, ValueError):
        return True


def _read_marker() -> dict | None:
    path = _marker_path()
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pending_update_target() -> str | None:
    """The target version of a deferred update that is still waiting, or None."""
    if not is_update_pending():
        return None
    marker = _read_marker()
    target = marker.get("target_version") if marker else None
    return str(target) if target else None


def request_deferred_update(request: DeferredUpdateRequest) -> bool:
    """Schedule ``request`` to be installed once no kbagent process is left.

    Writes the marker *before* spawning, so a helper that dies immediately still
    leaves evidence a later run can report rather than a silent no-op.

    Returns:
        True when a helper was spawned (or one is already pending). False when
        scheduling is impossible -- no PowerShell, unwritable state directory --
        which the caller must surface as "run this command yourself", never as a
        reason to fall back to an in-place install.
    """
    if is_update_pending():
        # Single flight. A waiting helper for ANOTHER target is not this
        # request: report it as not scheduled (callers check
        # `pending_update_target()` first to say why).
        return pending_update_target() == request.target_version

    exit_file = _exit_path()
    install_log = log_path()
    # PowerShell on Windows only. On Linux and macOS the `sh` helper is used
    # even when `pwsh` is installed: its process lookup is the POSIX one.
    if os.name == "nt":
        powershell = resolve_powershell()
        if powershell is None:
            logger.debug("No PowerShell interpreter found; cannot defer the update")
            return False
        helper = build_helper_command(
            powershell,
            build_waiter_script(
                request, pid=os.getpid(), exit_file=exit_file, install_log=install_log
            ),
        )
    else:
        posix_shell = resolve_posix_shell()
        if posix_shell is None:
            logger.debug("No /bin/sh found; cannot defer the update")
            return False
        helper = [
            posix_shell,
            "-c",
            build_posix_waiter_script(
                request, pid=os.getpid(), exit_file=exit_file, install_log=install_log
            ),
        ]

    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        exit_file.unlink(missing_ok=True)
        _marker_path().write_text(
            json.dumps(
                {
                    "requested_at": time.time(),
                    "pid": os.getpid(),
                    "from_version": request.from_version,
                    "target_version": request.target_version,
                    "recovery_command": request.recovery_command,
                    # Read by the first run of the next major (#791 step 3).
                    "major_flag": request.major_flag,
                }
            ),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("Could not persist the deferred-update marker", exc_info=True)
        return False

    try:
        subprocess.Popen(
            helper,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP,
            # POSIX: its own session, so closing the terminal does not kill it.
            start_new_session=os.name != "nt",
        )
    except OSError:
        logger.debug("Could not spawn the deferred-update helper", exc_info=True)
        _marker_path().unlink(missing_ok=True)
        return False

    return True


def collect_finished_deferred_update() -> DeferredUpdateReport | None:
    """Consume the result of a previously scheduled deferred update.

    Called once per startup. Clears the bookkeeping files so a result is
    reported exactly once, whatever it was.

    Returns:
        A report when a scheduled update has reached a terminal state, or None
        when nothing was scheduled or the helper is still waiting.
    """
    marker = _read_marker()
    if marker is None:
        return None

    exit_file = _exit_path()
    reported = exit_file.is_file()
    raw_exit: str | None = None
    if reported:
        try:
            raw_exit = exit_file.read_text(encoding="utf-8").strip()
        except OSError:
            # The helper reported, we just cannot read it. That is a failure to
            # surface, not a helper that vanished.
            logger.debug("Could not read the deferred-update exit file", exc_info=True)
    elif not _marker_is_stale(marker):
        return None  # helper is still waiting for kbagent to exit

    claim = claim_file(_marker_path())
    if claim is ClaimResult.LOST:
        return None  # another kbagent process took this report
    if claim is ClaimResult.CLAIMED:
        # Read the marker again: the moved copy is the one this process owns.
        marker = read_claimed_json(_marker_path()) or marker
    _clear_deferred_state()

    classified = _classify_exit(raw_exit, helper_reported=reported)
    return DeferredUpdateReport(
        status=classified.status,
        from_version=str(marker.get("from_version") or "unknown"),
        target_version=str(marker.get("target_version") or "unknown"),
        exit_code=classified.exit_code,
        recovery_command=marker.get("recovery_command"),
        log_path=log_path(),
        major_flag=marker.get("major_flag") is True,
        claimed=claim is ClaimResult.CLAIMED,
    )


def _classify_exit(raw_exit: str | None, *, helper_reported: bool) -> ClassifiedExit:
    """Map the helper's exit file to a status.

    Anything that is neither a clean exit code nor the explicit "gave up"
    marker counts as a failure -- an unparseable result is exactly the case
    where the user needs the recovery command, so it must not be optimistic.

    Args:
        raw_exit: Contents of the exit file, or None when there was nothing
            readable there.
        helper_reported: Whether an exit file existed at all. A helper that
            wrote something unreadable FAILED; one that never wrote at all is
            LOST (killed, or the machine rebooted mid-wait).
    """
    if raw_exit is None:
        return ClassifiedExit(
            DeferredUpdateStatus.FAILED if helper_reported else DeferredUpdateStatus.LOST, None
        )
    if raw_exit == DEFERRED_UPDATE_ABANDONED_MARKER:
        return ClassifiedExit(DeferredUpdateStatus.ABANDONED, None)
    try:
        exit_code = int(raw_exit)
    except ValueError:
        return ClassifiedExit(DeferredUpdateStatus.FAILED, None)
    if exit_code == 0:
        return ClassifiedExit(DeferredUpdateStatus.SUCCEEDED, 0)
    return ClassifiedExit(DeferredUpdateStatus.FAILED, exit_code)


class ClaimResult(Enum):
    """Outcome of :func:`claim_file`."""

    CLAIMED = "claimed"  # this process moved the file away and owns its content
    LOST = "lost"  # the file was gone: another process claimed it first
    FAILED = "failed"  # the file is there but could not be moved (read-only directory)


def _claimed_name(path: Path) -> str:
    return f"{path.name}.{os.getpid()}.claimed"


def claim_file(path: Path) -> ClaimResult:
    """Move ``path`` to a name of this process, so at most one process owns it.

    ``os.replace`` is atomic within one directory: of several processes that
    try at the same time, at most one succeeds. On POSIX exactly one succeeds
    and the others find the file gone. On Windows a move or a read that runs at
    the same time as another process can fail with a sharing violation; then
    nobody is refused (fail open).
    The moved copy keeps the content for the winner to read and delete.
    """
    try:
        os.replace(path, path.with_name(_claimed_name(path)))
    except FileNotFoundError:
        return ClaimResult.LOST
    except OSError:
        logger.debug("Could not claim %s", path, exc_info=True)
        return ClaimResult.FAILED
    return ClaimResult.CLAIMED


def read_claimed_json(path: Path) -> dict | None:
    """Read the copy of ``path`` this process claimed, then delete it. None when unreadable."""
    claimed = path.with_name(_claimed_name(path))
    data = _read_json(claimed)
    try:
        claimed.unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not delete %s", claimed, exc_info=True)
    return data


def remove_stale_claims(names: tuple[str, ...]) -> None:
    """Delete claimed copies of ``names`` older than one day, best effort.

    A process that crashed between :func:`claim_file` and the delete in
    :func:`read_claimed_json` leaves its copy behind. Any error is ignored.
    """
    cutoff = time.time() - DEFERRED_UPDATE_STALE_SECONDS
    try:
        for name in names:
            for leftover in state_dir().glob(f"{name}.*.claimed"):
                try:
                    if leftover.stat().st_mtime < cutoff:
                        leftover.unlink(missing_ok=True)
                except OSError:
                    logger.debug("Could not remove %s", leftover, exc_info=True)
    except OSError:
        logger.debug("Could not list leftover claims", exc_info=True)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _clear_deferred_state() -> None:
    """Remove the marker and exit files; the log is kept for diagnosis."""
    for path in (_marker_path(), _exit_path()):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not clear deferred-update state at %s", path, exc_info=True)
