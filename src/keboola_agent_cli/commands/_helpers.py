"""Shared command-layer helpers to eliminate duplication across command files.

Provides common patterns used by all CLI commands:
- Context extraction (formatter, services)
- Exit code mapping for API errors
- Warning emission for multi-project operations
- Branch resolution for --branch flag
"""

import getpass
import json
import os
import secrets
import sys
from collections.abc import Callable, Iterable, Sequence, Sized
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
import yaml

from .. import telemetry
from ..config_store import ConfigStore
from ..constants import (
    ENV_KBAGENT_LEGACY_TOKEN,
    ENV_KBC_MANAGE_API_TOKEN,
    ENV_KBC_TOKEN,
    EXIT_PERMISSION_DENIED,
)
from ..errors import ConfigError, ErrorCode, KeboolaApiError, PermissionDeniedError, exit_code_for
from ..output import OutputFormatter
from ..permissions import FLAG_ESCALATIONS
from ..update_crossing import print_held_warning, refusal_for
from ._context_commands import ALIASES


def manage_token_if_available(*, allow_env: bool = False) -> str | None:
    """The Manage API token from a permitted source, or None when there is none.

    The one implementation of the Manage-token policy; :func:`resolve_manage_token`
    calls it. Default-deny: KBC_MANAGE_API_TOKEN is ignored unless
    ``allow_env=True`` (set by the top-level ``--allow-env-manage-token``
    flag). The change closes the AI-exfiltration risk where any subprocess
    running as the same user can read the env var; the default is "human at
    a TTY".

    Resolution order:
    1. ``KBC_MANAGE_API_TOKEN`` env var, IF ``allow_env`` is True. Otherwise
       the env var is ignored; the caller shows
       :func:`ignored_env_manage_token_warning`.
    2. Interactive prompt with hidden input (if stdin is a TTY).
    3. None, with nothing printed. ``project refresh`` uses this form: a
       project it cannot mint for is a per-project failure (#955).

    Args:
        allow_env: When True, restores the legacy env-var-first behaviour
            for the current invocation. Plumbed from the top-level
            ``--allow-env-manage-token`` flag via ``ctx.obj``.

    Returns:
        The Manage API token, or None when no source can supply one.
    """
    env_token = os.environ.get(ENV_KBC_MANAGE_API_TOKEN)
    if env_token and allow_env:
        return env_token

    is_tty = hasattr(sys.stdin, "isatty") and sys.stdin.isatty()
    if is_tty:
        return typer.prompt("Manage API token", hide_input=True)
    return None


def ignored_env_manage_token_warning(*, allow_env: bool = False) -> str | None:
    """The warning for a KBC_MANAGE_API_TOKEN that is set but not allowed, or None.

    :func:`manage_token_if_available` ignores such a variable silently; each
    caller shows this text before it asks for the token.
    """
    if os.environ.get(ENV_KBC_MANAGE_API_TOKEN) and not allow_env:
        return (
            f"Warning: {ENV_KBC_MANAGE_API_TOKEN} found in environment "
            "but ignored. Pass --allow-env-manage-token to opt in."
        )
    return None


def resolve_manage_token(*, allow_env: bool = False) -> str:
    """Resolve the Manage API token, or exit 2 when no source can supply one.

    :func:`manage_token_if_available` with the old ending: when it finds no
    token, an actionable error naming the opt-in flag and exit 2.

    Raises:
        typer.Exit: If no token can be resolved (exit code 2).
    """
    warning = ignored_env_manage_token_warning(allow_env=allow_env)
    if warning:
        typer.echo(warning, err=True)
    token = manage_token_if_available(allow_env=allow_env)
    if token is not None:
        return token
    typer.echo(
        "Error: No manage token available. Run interactively, or pass "
        f"--allow-env-manage-token to read {ENV_KBC_MANAGE_API_TOKEN} "
        "from env.",
        err=True,
    )
    raise typer.Exit(code=2)


def read_input_file(path: str | Path, *, label: str) -> str:
    """Read the text of a file option: a path, or ``-`` for stdin (spec rules I2, I6).

    Raises:
        ValueError: On a missing or unreadable file; the message names
            ``label`` (the file option) so the caller can print it at exit 2.
    """
    if str(path) == "-":
        return sys.stdin.read()
    file_path = Path(path)
    try:
        if not file_path.is_file():
            raise ValueError(f"{label}: file not found: {file_path}")
        return file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # a directory, a permission problem, a binary file -- a usage error, not a crash
        raise ValueError(f"{label}: cannot read file {file_path}: {exc}") from exc


def existing_file_or_dash(value: Path | None) -> Path | None:
    """Option callback: ``value`` is ``-`` (stdin) or an existing path.

    Replaces ``exists=True`` on an option with ``allow_dash=True``: Typer 0.29
    refuses ``-`` when both are set (keboola/cli#970).
    """
    if value is not None and str(value) != "-" and not value.exists():
        raise typer.BadParameter(f"File '{value}' does not exist.")
    return value


def _loads(text: str, *, label: str, allow_yaml: bool) -> Any:
    loads: Callable[[str], Any] = yaml.safe_load if allow_yaml else json.loads
    try:
        return loads(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{label}: invalid {'YAML' if allow_yaml else 'JSON'}: {exc}") from exc


def parse_json_arg(
    raw: str, *, label: str, allow_yaml: bool = False, file_option: str | None = None
) -> Any:
    """Parse the inline JSON (or YAML) text of a structured option (spec rule I1).

    A structured option ``--X`` takes the text inline; its sibling ``--X-file``
    reads it from a file or stdin (``parse_json_file_arg``). ``@path`` and
    ``-`` are not read here: 0.x took them, so they get an error that names
    ``file_option`` (default ``<label>-file``). ``allow_yaml`` parses the text
    as YAML, a superset of JSON (``flow new/update/validate --definition``).

    Raises:
        ValueError: On malformed text, ``@path`` or ``-``; the message names
            ``label`` (the option) so the caller can print it at exit 2 as-is.
    """
    kind = "YAML or JSON" if allow_yaml else "JSON"
    if raw == "-" or raw.startswith("@"):
        file_flag = file_option or f"{label}-file"
        target = "stdin" if raw == "-" else raw[1:]
        raise ValueError(
            f"{label} takes {kind} text, got {raw!r}. To read {target}, use "
            f"{file_flag} {'-' if raw == '-' else raw[1:]}."
        )
    return _loads(raw, label=label, allow_yaml=allow_yaml)


def parse_json_file_arg(path: str | Path, *, label: str, allow_yaml: bool = False) -> Any:
    """Read and parse the file of a ``--X-file`` structured option; ``-`` is stdin (I1).

    Raises:
        ValueError: On a missing or unreadable file or malformed content; the
            message names ``label`` (the file option).
    """
    return _loads(read_input_file(path, label=label), label=label, allow_yaml=allow_yaml)


def structured_input(
    inline: str | None,
    file: str | Path | None,
    *,
    label: str,
    allow_yaml: bool = False,
    file_option: str | None = None,
) -> Any:
    """The value of a structured option pair ``--X`` / ``--X-file`` (spec rule I1).

    Returns ``None`` when neither is given.

    Raises:
        ValueError: When both are given, or on bad input; the message names
            the options.
    """
    file_flag = file_option or f"{label}-file"
    if inline is not None and file is not None:
        raise ValueError(f"{label} and {file_flag} are mutually exclusive; pass one of them.")
    if file is not None:
        return parse_json_file_arg(file, label=file_flag, allow_yaml=allow_yaml)
    if inline is not None:
        return parse_json_arg(inline, label=label, allow_yaml=allow_yaml, file_option=file_flag)
    return None


def text_input(inline: str | None, file: str | Path | None, *, label: str) -> str | None:
    """The value of a text option pair ``--X`` / ``--X-file`` (spec rule I2).

    Returns ``None`` when neither is given.

    Raises:
        ValueError: When both are given, or the file cannot be read.
    """
    file_flag = f"{label}-file"
    if inline is not None and file is not None:
        raise ValueError(f"{label} and {file_flag} are mutually exclusive; pass one of them.")
    if file is not None:
        return read_input_file(file, label=file_flag)
    return inline


def split_multi(values: Iterable[str] | None, *, label: str) -> list[str]:
    """The values of a repeatable ID or fixed-value option (spec rule A4).

    One value per occurrence: ``--x a --x b`` gives ``["a", "b"]``. Whitespace
    around a value is removed, an empty value is dropped, and a value given
    twice is kept once, in first-seen order. A value that contains a comma is
    ``BadParameter`` (``INVALID_ARGUMENT``, exit 2) whose message names
    ``label`` and says to repeat the option: 0.x took ``--x a,b``. Do not use it
    for a free-form option (JSON, ``KEY=VALUE``, SQL, text), where a comma is
    part of the value.
    """
    parts = [value.strip() for value in values or ()]
    with_comma = next((part for part in parts if "," in part), None)
    if with_comma is not None:
        raise typer.BadParameter(comma_value_message(label, with_comma))
    return list(dict.fromkeys(part for part in parts if part))


def comma_value_message(label: str, value: str) -> str:
    """The A4 refusal of a comma in one value of ``label``."""
    return (
        f"{label} takes one value per occurrence, got {value!r}. "
        f"Repeat {label} once per value: {label} A {label} B."
    )


def split_int_multi(values: Iterable[str] | None, *, label: str) -> list[int]:
    """``split_multi`` for integer IDs; a value that is not an integer raises ``ValueError``."""
    parts = split_multi(values, label=label)
    bad = [part for part in parts if not (part.isascii() and part.isdigit())]
    if bad:
        raise ValueError(f"{label} takes integer IDs, got: {', '.join(bad)}")
    return [int(part) for part in parts]


def read_text_arg(formatter: OutputFormatter, path: str | Path, *, label: str) -> str:
    """Read a UTF-8 file option (``-`` is stdin); a bad file is ``INVALID_ARGUMENT`` naming ``label``."""
    try:
        return read_input_file(path, label=label)
    except ValueError as exc:
        formatter.error(message=str(exc), error_code=ErrorCode.INVALID_ARGUMENT)
        raise typer.Exit(code=2) from None


def _is_file(path: str) -> bool:
    """``Path.is_file`` that answers False where it would raise (a name too long)."""
    try:
        return Path(path).is_file()
    except (OSError, ValueError):
        return False


class RefuseAtFile:
    """Option callback for free text that refuses ``@<existing file>`` (spec rule I3).

    Without it, ``--description @notes.md`` stores the literal text ``@notes.md``.
    The refusal is ``INVALID_ARGUMENT`` (exit 2) with a hint that names the
    file option of the command, also for the case where the text itself starts
    with ``@``. ``@`` followed by anything that is not a file (a relative path
    is relative to the current directory) stays text. Use it as
    ``typer.Option(..., callback=RefuseAtFile("--file").callback)``;
    ``scripts/check_cli_spec.py`` finds the free-text options without it.
    """

    def __init__(self, file_option: str) -> None:
        self.file_option = file_option

    def callback(
        self, ctx: typer.Context, param: typer.CallbackParam, value: str | None
    ) -> str | None:
        if value is not None and value.startswith("@") and _is_file(value[1:]):
            get_formatter(ctx).error(
                message=(
                    f"{param.opts[0]} got {value!r}, the name of an existing file (relative "
                    f"to the current directory). Use {self.file_option} {value[1:]} to read "
                    f"the file. To store the text {value!r} itself, write it to a file and "
                    f"pass that file with {self.file_option}."
                ),
                error_code=ErrorCode.INVALID_ARGUMENT,
            )
            raise typer.Exit(code=2)
        return value


def read_password_stdin(label: str = "Password: ") -> str:
    """Read a secret from stdin.

    TTY -> getpass (hidden, line-based, Enter to confirm).
    Pipe/redirected -> read to EOF, strip whitespace.
    Using `sys.stdin.read()` unconditionally would hang interactively
    until the user sent EOF (Ctrl-D); getpass on TTY fixes that.

    Shared by `auth login-password --password-stdin`, `dev-portal identity
    add/edit --password-stdin` and `project add/edit --token-stdin` -- the
    same input contract, so one helper rather than a private copy per
    command module. ``label`` is the prompt shown on a TTY.
    """
    if sys.stdin.isatty():
        return getpass.getpass(label).strip()
    return sys.stdin.read().strip()


def _read_token_file(path: Path) -> str:
    """Read a Storage API token out of a file, and check the file's mode."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise typer.BadParameter(
            f"Cannot read token file {path}: {exc}",
            param_hint="--token-file",
        ) from exc
    if not token:
        raise typer.BadParameter(f"Token file {path} is empty.", param_hint="--token-file")
    # Windows reports fabricated POSIX bits (an ordinary file reads as ~0o666),
    # so the mode check would warn on every use. Skip it there, as
    # auth/state_store.py and services/doctor_service.py already do.
    if os.name != "nt":
        try:
            mode = path.stat().st_mode & 0o777
        except OSError:  # pragma: no cover - the read above already succeeded
            mode = 0
        if mode & 0o077:
            typer.echo(
                f"Warning: {path} is accessible to other users (mode {mode:04o}). "
                "A token file should be 0600.",
                err=True,
            )
    return token


def _require_single_line(token: str, param_hint: str) -> str:
    """Refuse a token that holds a line break or another control character.

    A Storage token is one printable line. When the value is several lines --
    a whole file or ``.env`` piped in by mistake -- the HTTP layer fails with
    an error that quotes the entire header value ("Illegal header value b'...'"),
    and nothing catches it, so the traceback would print the token and
    everything piped in with it. Refusing here keeps the value out of that
    message: the error names the flag, never the value. An empty or blank
    value is refused too, so an unset variable piped in does not reach the API.
    """
    if not token.strip():
        raise typer.BadParameter("The token is empty.", param_hint=param_hint)
    if not token.isprintable():
        raise typer.BadParameter(
            "The token contains a line break or another control character. "
            "Pass the token alone, on one line.",
            param_hint=param_hint,
        )
    return token


# Shared declarations for the token-input flags. `project add` and `project
# edit` offer the same set, and one definition keeps their help text from
# drifting apart -- `project.py` is already over its soft size ceiling.
#
# The Storage API token is the LEGACY way to connect a project: `auth login`
# (PKCE browser login) is the primary flow. The token options live in their
# own "Legacy" help panel and every one is marked [LEGACY]; passing any of
# them without --legacy-token (or KBAGENT_LEGACY_TOKEN=1) still works in
# this release but prints a deprecation warning (see resolve_storage_token_input).
LEGACY_PANEL = "Legacy"

LEGACY_TOKEN_OPTION = typer.Option(
    False,
    "--legacy-token",
    help="[LEGACY] Acknowledge that this command takes a legacy Storage API token "
    "(--token / --token-stdin / --token-file / --token-env / KBC_TOKEN). Prefer "
    "'kbagent auth login --stack URL --register-projects' (PKCE browser login, "
    "--device-code on a headless host) instead; set KBAGENT_LEGACY_TOKEN=1 to opt in "
    "once for CI. A future release will require this flag for token input.",
    envvar=ENV_KBAGENT_LEGACY_TOKEN,
)

TOKEN_STDIN_OPTION = typer.Option(
    False,
    "--token-stdin",
    help="[LEGACY] Read the token from stdin instead of --token. On a TTY this is a "
    "hidden prompt (Enter to confirm); on a pipe it reads until EOF (e.g. "
    "`printf '%s' \"$TOKEN\" | kbagent project edit --project P --token-stdin`). "
    "The token stays out of your shell history and out of a process listing.",
    rich_help_panel=LEGACY_PANEL,
)

TOKEN_FILE_OPTION = typer.Option(
    None,
    "--token-file",
    help="[LEGACY] Read the token from this file. kbagent deletes the file after the "
    "command succeeds -- pass --keep-token-file to keep it. Deleting a file removes "
    "the directory entry, not the bytes on disk. Give the file mode 0600.",
    exists=True,
    readable=True,
    dir_okay=False,
    rich_help_panel=LEGACY_PANEL,
)

TOKEN_ENV_OPTION = typer.Option(
    None,
    "--token-env",
    help="[LEGACY] Read the token from the environment variable with this name, e.g. "
    "`--token-env CI_KBC_TOKEN`. kbagent reads no variable unless you name it. "
    "Use this in CI, where the runner sets the variable from a secret.",
    rich_help_panel=LEGACY_PANEL,
)

KEEP_TOKEN_FILE_OPTION = typer.Option(
    False,
    "--keep-token-file",
    help="[LEGACY] Keep the --token-file file instead of deleting it. Use this for a "
    "read-only mount, or for a file you read more than once.",
    rich_help_panel=LEGACY_PANEL,
)

LEGACY_TOKEN_DEPRECATION_CODE = "LEGACY_TOKEN_DEPRECATED"


def legacy_token_deprecation_warning(
    formatter: OutputFormatter, *, command: str, source: str
) -> None:
    """Warn that a legacy Storage API token was used without --legacy-token.

    Phase 1 of the token demotion: every token source still works, but the
    caller must pass --legacy-token (or set KBAGENT_LEGACY_TOKEN=1); without
    it this warning goes to stderr in human mode and to the ``warnings[]``
    envelope in --json mode -- stdout stays clean either way. A later release
    turns the missing flag into an error.
    """
    formatter.warning(
        f"Legacy Storage API token via {source} on '{command}' is deprecated. "
        "Prefer 'kbagent auth login --stack URL --register-projects' (PKCE browser "
        "login; --device-code on a headless host). Pass --legacy-token (or set "
        "KBAGENT_LEGACY_TOKEN=1) to keep using a token; a future release will "
        "require it.",
        code=LEGACY_TOKEN_DEPRECATION_CODE,
        source=source,
    )


def token_came_from_command_line(ctx: typer.Context, param_name: str = "token") -> bool:
    """Report whether a parameter's value was typed on the command line.

    `--token` and its `envvar=` reach the command in one parameter, and only
    the typed one is in the shell history, so the warning has to tell them
    apart. Click records the origin, but Typer bundles its own copy of Click
    (`typer._click`), so the `ParameterSource` enum a running context returns
    is a different class from `click.core.ParameterSource`. Comparing the two
    with `==` is always False, which switches the warning off without a word.
    Match on the member name, which is the same in both copies.

    An unknown origin counts as the command line: a missing warning defeats
    the point of the flag, while a spare one costs the reader a line.
    """
    source = ctx.get_parameter_source(param_name)
    return source is None or source.name == "COMMANDLINE"


def resolve_storage_token_input(
    *,
    token: str | None,
    token_stdin: bool = False,
    token_file: Path | None = None,
    token_env: str | None = None,
    keep_token_file: bool = False,
    required: bool,
    token_from_cli: bool = True,
    legacy_opt_in: bool = False,
    on_legacy_source: Callable[[str], None] | None = None,
) -> str | None:
    """Resolve a Storage API token from exactly one permitted source.

    The point of every source other than ``--token`` is that the value
    never reaches the command line, where it lands in the shell history,
    in the kbagent REPL history file, and in a process listing.

    Resolution order -- the four explicit sources are mutually exclusive:

    1. ``--token-stdin`` -- hidden prompt on a TTY, read to EOF on a pipe.
    2. ``--token-file`` -- read the file. Call ``discard_token_file()``
       after the command succeeds to delete it.
    3. ``--token-env`` -- read the named environment variable.
    4. ``token`` -- the ``--token`` value. For ``project add`` this also
       carries ``KBC_TOKEN``, because Typer merges the flag and the envvar
       into one parameter. Such a value is implicit, so it does not count
       as an explicit source and it gets no shell-history warning; the
       caller reports the difference through ``token_from_cli``.
    5. Nothing given -- prompt on a TTY when ``required`` is True, and
       exit 2 when there is no TTY. A caller whose token is optional
       (``project edit``) passes ``required=False`` and gets ``None``.

    Args:
        token: Value of ``--token``, or of the envvar the caller declares.
        token_stdin: ``--token-stdin`` was passed.
        token_file: Path from ``--token-file``.
        token_env: Variable name from ``--token-env``.
        keep_token_file: ``--keep-token-file`` was passed. Validated here
            because it is meaningless without ``--token-file``; the flag
            itself is acted on by ``discard_token_file()``.
        required: The command cannot continue without a token.
        token_from_cli: ``token`` came from the command line, not from the
            environment. Keeps the shell-history warning truthful.
        legacy_opt_in: ``--legacy-token`` (or KBAGENT_LEGACY_TOKEN=1) was
            passed. Without it, every resolved token source reports a
            deprecation through ``on_legacy_source`` (phase 1 of the legacy
            token demotion: still works, warns).
        on_legacy_source: Called with the source that produced the token
            (``--token-stdin``, ``--token-file``, ``--token-env``, ``--token``,
            ``KBC_TOKEN``, ``interactive prompt``) whenever a token was read
            and ``legacy_opt_in`` is False. Usually
            :func:`legacy_token_deprecation_warning` bound to the formatter.

    Returns:
        The token, or ``None`` when nothing was given and ``required`` is
        False.

    Raises:
        typer.BadParameter: More than one explicit source, an unreadable or
            empty file, an unset or empty named variable, an empty or blank
            value from any source (``--token ""`` included), a value with a
            line break or another control character, or ``--keep-token-file``
            without ``--token-file``.
        typer.Exit: ``required`` is True and there is nothing to read
            (exit code 2).
    """
    if keep_token_file and token_file is None:
        raise typer.BadParameter(
            "--keep-token-file applies only together with --token-file.",
            param_hint="--keep-token-file",
        )

    given = [
        flag
        for flag, present in (
            ("--token", token is not None and token_from_cli),
            ("--token-stdin", token_stdin),
            ("--token-file", token_file is not None),
            ("--token-env", token_env is not None),
        )
        if present
    ]
    if len(given) > 1:
        raise typer.BadParameter(
            f"Specify exactly one of {' / '.join(given)}.",
            param_hint=given[0],
        )

    def _report(source: str, value: str) -> str:
        if not legacy_opt_in and on_legacy_source is not None:
            on_legacy_source(source)
        return value

    if token_stdin:
        return _report(
            "--token-stdin",
            _require_single_line(read_password_stdin(label="Storage API token: "), "--token-stdin"),
        )

    if token_file is not None:
        return _report(
            "--token-file", _require_single_line(_read_token_file(token_file), "--token-file")
        )

    if token_env is not None:
        value = os.environ.get(token_env, "")
        if not value:
            raise typer.BadParameter(
                f"Environment variable {token_env} is unset or empty.",
                param_hint="--token-env",
            )
        return _report(f"--token-env {token_env}", _require_single_line(value, "--token-env"))

    if token is not None:
        _require_single_line(token, "--token")
        if token_from_cli and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            typer.echo(
                "Warning: the token you passed with --token is now in your shell "
                "history. Delete that history entry, or invalidate the token. "
                "Use --token-stdin to keep the next one out of the history.",
                err=True,
            )
        return _report("--token" if token_from_cli else ENV_KBC_TOKEN, token)

    if not required:
        return None

    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        return _report(
            "interactive prompt",
            typer.prompt("Storage API token", hide_input=True),
        )

    typer.echo(
        "Error: No token available. Prefer 'kbagent auth login --stack URL "
        "--register-projects' (browser login). To connect a project with a legacy "
        "Storage API token instead, pass --token-stdin, --token-file, "
        f"--token-env, or --token together with --legacy-token (or set "
        f"{ENV_KBAGENT_LEGACY_TOKEN}=1), or set {ENV_KBC_TOKEN}.",
        err=True,
    )
    raise typer.Exit(code=2)


def discard_token_file(path: Path | None, *, keep: bool = False, dry_run: bool = False) -> None:
    """Delete the ``--token-file`` after the command that read it succeeded.

    The file carries the token to kbagent; it is not a store. Deleting it
    at read time would cost the user the file every time the token failed
    verification, and deleting it during ``--dry-run`` would make a preview
    destructive. So the caller invokes this only on the success path.

    A failed unlink is a warning, not an error. A read-only mount (a
    Kubernetes secret, a CI volume) is a legitimate setup, and the command
    has already done its work by this point.

    ``unlink`` removes the directory entry; it does not scrub the bytes. On
    a copy-on-write filesystem or an SSD the content can survive.
    """
    if path is None:
        return
    if dry_run:
        typer.echo(f"Note: {path} was kept (--dry-run). It still holds the token.", err=True)
        return
    if keep:
        typer.echo(
            f"Warning: {path} still holds the token (--keep-token-file). Delete it yourself.",
            err=True,
        )
        return
    try:
        path.unlink()
    except OSError as exc:
        typer.echo(
            f"Warning: could not delete {path} ({exc}). It still holds the token.",
            err=True,
        )
        return
    typer.echo(f"Deleted the token file {path}.", err=True)


def get_formatter(ctx: typer.Context) -> OutputFormatter:
    """Retrieve the OutputFormatter from the Typer context."""
    return ctx.obj["formatter"]


def get_service(ctx: typer.Context, key: str) -> Any:
    """Retrieve a service from the Typer context."""
    return ctx.obj[key]


def map_error_to_exit_code(exc: KeboolaApiError) -> int:
    """Map a KeboolaApiError to a CLI exit code.

    The exit code comes from ``ERROR_CODE_TABLE`` in ``errors.py`` (spec rule
    E1), and ``docs/error-codes.md`` lists it per code. A code that is not an
    ``ErrorCode`` member exits 1, like ``UNKNOWN_ERROR``.
    """
    telemetry.note_command_error(str(exc))
    return exit_code_for(exc.error_code)


def emit_api_error(formatter: OutputFormatter, exc: KeboolaApiError, *, project: str = "") -> None:
    """Print a KeboolaApiError with its code, message, ``retryable`` and ``details``.

    The one way a command handler reports an API error. A handler that passes
    only the code and the message prints ``retryable: false`` for a retryable
    error, and the agent context tells agents to retry on ``retryable``.
    ``tests/test_error_forwarding.py`` fails on a handler that drops them.
    """
    formatter.error(
        error_code=exc.error_code,
        message=exc.message,
        project=project or getattr(exc, "project", "") or "",
        retryable=exc.retryable,
        details=exc.details,
    )


def service_error_exit_code(exc: ConfigError | KeboolaApiError) -> int:
    """The CLI exit code for a service error: config 5, a bad option value 2, else by error code."""
    if isinstance(exc, ConfigError):
        return 5
    if exc.error_code == ErrorCode.INVALID_ARGUMENT:
        return 2
    return map_error_to_exit_code(exc)


def handle_service_call[T](
    ctx: typer.Context, func: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    """Run a service call; a ``ConfigError`` / ``KeboolaApiError`` becomes a formatted error + exit."""
    formatter = get_formatter(ctx)
    try:
        return func(*args, **kwargs)
    except ConfigError as exc:
        formatter.error(
            message=exc.message,
            error_code=getattr(exc, "error_code", ErrorCode.CONFIG_ERROR),
        )
        raise typer.Exit(code=service_error_exit_code(exc)) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=service_error_exit_code(exc)) from None


def item_failure_exit_code(failed: int) -> int | None:
    """Map the number of failed items of a multi-item operation to a CLI exit code.

    Commands that keep going after one item fails (a config in ``sync push``,
    a project in ``org setup``, a row in ``project invite --file``) used to
    collect those failures into the result and still exit 0 -- so a run where
    every item failed was indistinguishable from a clean one by exit code
    alone, and a script could not tell success from total failure (issue #745).

    Returns ``None`` when ``failed`` is 0, else 1: the convention already used
    by the bulk storage commands (``storage delete-table``, ``file-tag``,
    ``describe-migrate``). Like :func:`map_error_to_exit_code` it only maps;
    the caller raises ``typer.Exit`` AFTER the result has been emitted, so
    JSON callers still receive the full payload with the per-item errors. A
    ``--dry-run`` that reports a failed item exits 1 like the real run.
    """
    if not failed:
        return None
    telemetry.note_command_error(f"{failed} item(s) failed")
    return 1


def finish_items(
    formatter: OutputFormatter,
    result: Any,
    *,
    failed: int,
    total: int,
    noun: str,
    summary: str,
    render: Callable[[], object] | None = None,
    headline_to_stderr: bool = False,
) -> None:
    """End a command that processes several items: output, one headline, exit code.

    The one way to end such a command (HO2, E4): ``--json`` gets the envelope
    with ``exit_code``; human mode gets ``render()`` (the per-item lines) and
    then one headline, ``Success: <summary>`` or ``Failed: N of M <noun>.``
    The command exits 1 when an item failed. ``noun`` is plural ("tables").

    One wording for every summary (HO2): ``<N> <noun>(s) <what happened>``,
    with details after a comma and a closing period, for example
    ``2 table(s) deleted.`` or ``3 config(s) pushed: 1 created, 2 updated, 0 deleted.``
    A dry run says ``would be <...>``.
    The fan-out reads end through ``_all_projects.finish_fanout``, which
    counts failed projects (E4: ``PAYG_NOT_AVAILABLE`` is not a failure).
    ``headline_to_stderr`` is the HO2 exception for a command whose stdout is
    a document another program reads (``sync plan --format markdown``).
    """
    code = item_failure_exit_code(failed)
    if formatter.json_mode:
        formatter.output(result, exit_code=code or 0)
    else:
        if render is not None:
            render()
        formatter.item_headline(
            failed=failed, total=total, noun=noun, summary=summary, to_stderr=headline_to_stderr
        )
    if code:
        raise typer.Exit(code=code)


def finish_bulk(
    formatter: OutputFormatter,
    result: dict[str, Any],
    done: Sized,
    noun: str,
    done_as: str,
    render: Callable[[], object],
) -> None:
    """:func:`finish_items` for a bulk command whose result lists its failures in ``failed``.

    ``done`` holds the items that succeeded; ``noun`` is singular ("table"),
    ``done_as`` what happened to them ("deleted", "would be deleted"), so the
    headline reads ``Success: 2 table(s) deleted.`` or
    ``Failed: 1 of 3 tables. 2 table(s) deleted.``
    """
    failed = len(result["failed"])
    finish_items(
        formatter,
        result,
        failed=failed,
        total=len(done) + failed,
        noun=f"{noun}s",
        summary=f"{len(done)} {noun}(s) {done_as}.",
        render=render,
    )


def _is_help_request(ctx: typer.Context) -> bool:
    """Check if the current invocation is a --help request.

    The group callback fires before Click parses subcommand arguments,
    so --help for a subcommand (e.g. 'branch delete --help') is still
    in sys.argv at this point. We allow help through even for blocked commands.

    Also respects Click's resilient_parsing mode (tab completions).
    """
    import sys

    if "--help" in sys.argv or "-h" in sys.argv:
        return True
    return bool(ctx.resilient_parsing)


def check_cli_permission(ctx: typer.Context, group_name: str) -> None:
    """Check CLI command permissions using the active policy.

    Called from sub-app callbacks. Constructs operation name as
    '{group_name}.{subcommand}' and checks against the permission engine.
    Always allows --help through (no API calls made).

    Args:
        ctx: Typer context (must have permission_engine in obj).
        group_name: The sub-app name (e.g., 'branch', 'config').
    """
    if _is_help_request(ctx):
        return

    subcommand = ctx.invoked_subcommand
    if subcommand is None:
        return

    operation = f"{group_name}.{subcommand}"
    # The policy first: a write that it denies must not use up the one
    # refusal after a major update.
    engine = ctx.obj.get("permission_engine")
    if engine is not None and engine.active:
        check_cli_operation(ctx, operation)

    refuse_first_write_after_major_update(ctx, operation)


def refuse_first_write_after_major_update(ctx: typer.Context, operation: str) -> None:
    """Refuse the first write or destructive command after a major update (#791 row 28).

    The startup check records an update to a higher major that the user did
    not start with ``kbagent update --major`` in a state file
    (:mod:`..update_crossing`). The first write or destructive command that
    claims the file exits 6 with ``UPDATED_ACROSS_MAJOR``. Every later
    command runs.
    """
    refusal = refusal_for(operation)
    if refusal is None:
        print_held_warning()
        return
    get_formatter(ctx).error(
        message=refusal["message"],
        error_code=ErrorCode.UPDATED_ACROSS_MAJOR,
        retryable=True,
        details=refusal["details"],
    )
    raise typer.Exit(code=EXIT_PERMISSION_DENIED)


def check_cli_operation(ctx: typer.Context, operation: str) -> None:
    """Check one named operation against the active policy.

    Use for a check the group callback cannot express, where a flag carries a
    higher risk class than its command (see `permissions.FLAG_ESCALATIONS`).
    The callback has already cleared the bare command by the time a command
    body runs, so this is an additional gate, not a replacement.

    A command calls this exactly when the escalating flag (or an inherited
    organization scope) applies, so it also raises the command category that
    the ``TARGET_FROM_ACTIVE_CHOICE`` warning reads (spec T12).
    """
    if FLAG_ESCALATIONS.get(operation) == "destructive":
        get_formatter(ctx).command_category = "destructive"
    engine = ctx.obj.get("permission_engine")
    if engine is None or not engine.active:
        return

    try:
        engine.check_or_raise(operation)
    except PermissionDeniedError as exc:
        formatter = get_formatter(ctx)
        formatter.error(message=exc.message, error_code=ErrorCode.PERMISSION_DENIED)
        raise typer.Exit(code=EXIT_PERMISSION_DENIED) from None


def resolve_project_alias(
    ctx: typer.Context,
    formatter: OutputFormatter,
    explicit: str | None,
) -> str:
    """Resolve the effective project alias for a single-project operation.

    Precedence (first match wins):
    1. ``explicit`` (typically the CLI ``--project`` flag)
    2. ``KBAGENT_PROJECT`` env var
    3. Persisted pin (``config.default_project`` set by ``kbagent project use``)
    4. Sole registered project when exactly one exists (convenience)
    5. Exit code 5 with a CONFIG_ERROR if none of the above resolves

    Use this from write/destructive command paths where implicit fan-out
    (``resolve_projects(None)`` returning every project) would be surprising
    or unsafe. Read paths should keep their existing fan-out behavior.

    Args:
        ctx: Typer context (must contain ``project_service``).
        formatter: Output formatter for structured error emission.
        explicit: The value of the CLI --project flag, or None.

    Returns:
        The resolved project alias (guaranteed to be registered).
    """
    from ..errors import ConfigError as _ConfigError

    service = get_service(ctx, "project_service")
    try:
        alias, _source = service.resolve_pinned_alias(explicit=explicit)
    except _ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    return alias


# T15: a branch ID belongs to one project, so --branch with several projects is refused.
BRANCH_ONE_PROJECT_MESSAGE = (
    "--branch needs one project: a branch ID belongs to one project, so it cannot be "
    "used with several --project values or with --all-projects"
)


def resolve_project_alias_or_none(
    ctx: typer.Context, formatter: OutputFormatter, explicit: str | None
) -> str | None:
    """Like :func:`resolve_project_alias`, but None when the T1 chain finds no project.

    For a command that has an offline answer without a project (`flow schema
    --full`, `flow validate`, spec T17): no registered project, or several and
    none active, is None. A wrong choice (an unknown alias, a bad
    ``KBAGENT_PROJECT``) is still ``CONFIG_ERROR`` with exit 5.
    """
    from ..errors import ConfigError as _ConfigError
    from ..services.base import NoImplicitProjectError

    service = get_service(ctx, "project_service")
    try:
        alias, _source = service.resolve_pinned_alias(explicit=explicit)
    except NoImplicitProjectError:
        return None
    except _ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    return alias


def is_interactive_terminal() -> bool:
    """True when a person can see a prompt on stderr and answer it on stdin."""
    return bool(
        hasattr(sys.stdin, "isatty")
        and sys.stdin.isatty()
        and hasattr(sys.stderr, "isatty")
        and sys.stderr.isatty()
    )


CONFIRMATION_HINT = (
    "Run the command again with --yes to confirm. "
    "AI agents: ask the user before you retry with --yes."
)


def _confirm_or_abort(formatter: OutputFormatter, yes: bool, question: str) -> None:
    """The shared safety prompt (spec S4).

    ``--yes`` and ``--json`` skip it: both mean consent. On a terminal the
    question goes to stderr, and a declined prompt prints ``Aborted.`` and
    exits 0 (E6). Without a terminal nobody can answer, and an open stdin
    pipe must not answer for the user (D6): the command refuses with
    ``CONFIRMATION_REQUIRED`` and exit 2, and the message names ``--yes``.
    """
    if yes or formatter.json_mode:
        return
    if not is_interactive_terminal():
        formatter.error(
            message=f"{ErrorCode.CONFIRMATION_REQUIRED.value}: {question} "
            f"There is no terminal to answer it. {CONFIRMATION_HINT}",
            error_code=ErrorCode.CONFIRMATION_REQUIRED,
        )
        raise typer.Exit(code=2)
    if not typer.confirm(question, err=True):
        formatter.console.print("Aborted.")
        raise typer.Exit(code=0)


# The ``code`` of a ``warnings[]`` entry for a deprecated form (spec C3, O3).
DEPRECATED_CODE = "DEPRECATED"


@dataclass(frozen=True)
class Deprecation:
    """One deprecated or removed command-line form (spec C3).

    ``replacement`` is the form to use instead, or None when the old form
    has no effect and the caller only drops it. ``remove_after`` is the ISO
    date after which a minor release may remove a deprecated form.
    ``removed_in`` is the version that removed the form: the form is an
    error, and the error says ``message``. ``other_names`` are further option
    names of the form, such as its short flag.
    """

    message: str
    hint: str
    replacement: str | None
    remove_after: str | None = None
    removed_in: str | None = None
    other_names: tuple[str, ...] = ()


# C3: every deprecated or removed form, keyed by its command path and option,
# by its command path and the metavar of a removed positional argument
# ("stream delete SOURCE_ID"), or by its command path alone for a removed
# command. A key of a group and an option ("agent --id") covers every command
# of the group. A removed form stays here, so that its error can name the
# replacement. 1.0.0 removed the forms that 0.x and the 1.0 pre-releases kept
# for compatibility (#791).
DEPRECATIONS: dict[str, Deprecation] = {
    "stream delete --force": Deprecation(
        message="stream delete --force was removed in 1.0.0. Use --yes to skip the confirmation.",
        hint="--yes",
        replacement="--yes",
        removed_in="1.0.0",
    ),
    "semantic-layer import --yes": Deprecation(
        message="semantic-layer import --yes was removed in 1.0.0. It had no effect: omit it.",
        hint="omit --yes (skip on conflict is the default)",
        replacement=None,
        removed_in="1.0.0",
        other_names=("-y",),
    ),
    # T17: --project names the target project on every other command; here the
    # value is the alias of the new project.
    "project add --project": Deprecation(
        message="project add --project was removed in 1.0.0. Use --alias for the alias of "
        "the new project.",
        hint="--alias",
        replacement="--alias",
        removed_in="1.0.0",
        other_names=("-p",),
    ),
    "project create --project": Deprecation(
        message="project create --project was removed in 1.0.0. Use --alias for the alias of "
        "the new project.",
        hint="--alias",
        replacement="--alias",
        removed_in="1.0.0",
        other_names=("-p",),
    ),
    # T4: "all projects" is spelled --all-projects on every command.
    "project refresh --all": Deprecation(
        message="project refresh --all was removed in 1.0.0. Use --all-projects.",
        hint="--all-projects",
        replacement="--all-projects",
        removed_in="1.0.0",
    ),
    # A3: an identifier option names its object.
    "merge-request --id": Deprecation(
        message="--id was removed in 1.0.0. Use --merge-request-id.",
        hint="--merge-request-id",
        replacement="--merge-request-id",
        removed_in="1.0.0",
    ),
    "agent --id": Deprecation(
        message="--id was removed in 1.0.0. Use --task-id.",
        hint="--task-id",
        replacement="--task-id",
        removed_in="1.0.0",
    ),
    "semantic-layer reference-data get --id": Deprecation(
        message="--id was removed in 1.0.0. Use --reference-data-id.",
        hint="--reference-data-id",
        replacement="--reference-data-id",
        removed_in="1.0.0",
    ),
    "semantic-layer reference-data delete --id": Deprecation(
        message="--id was removed in 1.0.0. Use --reference-data-id.",
        hint="--reference-data-id",
        replacement="--reference-data-id",
        removed_in="1.0.0",
    ),
    # I2: a file option is --file or --<field>-file.
    "storage describe-batch --from-file": Deprecation(
        message="--from-file was removed in 1.0.0. Use --file.",
        hint="--file",
        replacement="--file",
        removed_in="1.0.0",
    ),
    "project invite --from-csv": Deprecation(
        message="--from-csv was removed in 1.0.0. Use --file.",
        hint="--file",
        replacement="--file",
        removed_in="1.0.0",
    ),
    # A1: --not-null is a flag in the storage group (add-column).
    "storage create-table --not-null": Deprecation(
        message="--not-null was removed in 1.0.0. Use --not-null-column.",
        hint="--not-null-column",
        replacement="--not-null-column",
        removed_in="1.0.0",
    ),
    # A3: an identifier is an option, not a positional argument.
    "stream detail SOURCE_ID": Deprecation(
        message="The positional SOURCE_ID was removed in 1.0.0. Use --source-id.",
        hint="--source-id",
        replacement="--source-id",
        removed_in="1.0.0",
    ),
    "stream delete SOURCE_ID": Deprecation(
        message="The positional SOURCE_ID was removed in 1.0.0. Use --source-id.",
        hint="--source-id",
        replacement="--source-id",
        removed_in="1.0.0",
    ),
    **{
        f"agent {command} TASK_ID": Deprecation(
            message="The positional TASK_ID was removed in 1.0.0. Use --task-id.",
            hint="--task-id",
            replacement="--task-id",
            removed_in="1.0.0",
        )
        for command in ("show", "update", "delete", "run", "runs")
    },
    **{
        f"agent {command} TASK_ID": Deprecation(
            message="The positional TASK_ID and RUN_ID were removed in 1.0.0. Use --task-id "
            "and --run-id.",
            hint="--task-id and --run-id",
            replacement="--task-id",
            removed_in="1.0.0",
        )
        for command in ("run-detail", "run-events")
    },
    "branch merge": Deprecation(
        message="branch merge was removed in 1.0.0. It only printed the merge URL of the "
        "Keboola UI. Merge a dev branch with `kbagent merge-request`, or in the Keboola UI.",
        hint="kbagent merge-request",
        replacement="merge-request",
        removed_in="1.0.0",
    ),
    # S1: the verb names the effect; the command cancels a pending request.
    "semantic-layer scope request-delete": Deprecation(
        message="semantic-layer scope request-delete was removed in 1.0.0. Use "
        "`kbagent semantic-layer scope request-cancel`.",
        hint="kbagent semantic-layer scope request-cancel",
        replacement="semantic-layer scope request-cancel",
        removed_in="1.0.0",
    ),
    # A4: a list option has a singular name and takes one value per occurrence.
    **{
        f"{command} {old}": Deprecation(
            message=f"{old} was removed in 1.0.0. Use {new}, once per value: {new} A {new} B.",
            hint=new,
            replacement=new,
            removed_in="1.0.0",
        )
        for command, old, new in (
            ("org setup", "--project-ids", "--project-id"),
            ("sharing share", "--target-project-ids", "--target-project"),
            ("sharing share", "--target-users", "--target-user"),
            ("semantic-layer add constraint", "--metrics", "--metric"),
            ("semantic-layer edit constraint", "--new-metrics", "--new-metric"),
            ("semantic-layer build", "--tables", "--table-id"),
            ("semantic-layer import", "--types", "--type"),
            ("semantic-layer promote", "--types", "--type"),
            ("workspace load", "--tables", "--table-id"),
            ("storage download-table", "--columns", "--column"),
            ("storage unload-table", "--columns", "--column"),
            ("token list", "--columns", "--column"),
        )
    },
    # I1, I2, I6: input from files. The main input file is --file; a JSON, YAML
    # or text value is --<field> inline and --<field>-file PATH (- = stdin).
    **{
        f"lineage {command} --load": Deprecation(
            message="--load was removed in 1.0.0. Use --file.",
            hint="--file",
            replacement="--file",
            removed_in="1.0.0",
            other_names=("-l",),
        )
        for command in ("show", "info", "server")
    },
    **{
        f"{command} {old}": Deprecation(
            message=f"{old} was removed in 1.0.0. Use {new} TEXT, or {new}-file PATH "
            f"(- reads stdin).",
            hint=f"{new} or {new}-file",
            replacement=new,
            removed_in="1.0.0",
        )
        for command, new in (
            ("storage describe-bucket", "--description"),
            ("storage describe-table", "--description"),
            ("project description-set", "--description"),
            ("branch metadata-set", "--value"),
        )
        for old in ("--text", "--file", "--stdin")
    },
    "workspace query --file": Deprecation(
        message="--file was removed in 1.0.0. Use --sql-file PATH (- reads stdin).",
        hint="--sql-file",
        replacement="--sql-file",
        removed_in="1.0.0",
    ),
    **{
        f"{command} {old}": Deprecation(
            message=f"{old} was removed in 1.0.0. Use {new} with inline {kind}, or "
            f"{new}-file PATH (- reads stdin).",
            hint=f"{new} or {new}-file",
            replacement=new,
            removed_in="1.0.0",
        )
        for command, old, new, kind in (
            ("agent create", "--from-file", "--definition", "JSON"),
            ("agent test", "--from-file", "--definition", "JSON"),
            ("flow new", "--file", "--definition", "YAML or JSON"),
            ("flow update", "--file", "--definition", "YAML or JSON"),
            ("flow validate", "--file", "--definition", "YAML or JSON"),
            ("encrypt values", "--input", "--values", "JSON"),
        )
    },
    # #1065: the 1.5.0 betas named PR mode "code-first" / "gitops". The
    # renamed forms are refused (no alias), and the error names the new form.
    "sync init --gitops": Deprecation(
        message="sync init --gitops was renamed in 1.5.0. Use --pr-mode (PR mode).",
        hint="--pr-mode",
        replacement="--pr-mode",
        removed_in="1.5.0",
    ),
    "sync init --no-gitops": Deprecation(
        message="sync init --no-gitops was renamed in 1.5.0. Use --no-pr-mode.",
        hint="--no-pr-mode",
        replacement="--no-pr-mode",
        removed_in="1.5.0",
    ),
    "sync gitops-status": Deprecation(
        message="sync gitops-status was renamed in 1.5.0. Use 'kbagent sync pr-mode-status'.",
        hint="sync pr-mode-status",
        replacement="sync pr-mode-status",
        removed_in="1.5.0",
    ),
    "sync reconcile --from-pr": Deprecation(
        message="sync reconcile --from-pr was renamed in 1.5.0. Use --pr N.",
        hint="--pr",
        replacement="--pr",
        removed_in="1.5.0",
    ),
    "data-app secrets-set --secrets-file": Deprecation(
        message="--secrets-file was removed in 1.0.0. Use --secret-file PATH (- reads stdin).",
        hint="--secret-file",
        replacement="--secret-file",
        removed_in="1.0.0",
    ),
    "GET /branches/{project}/merge-url": Deprecation(
        message="GET /branches/{project}/merge-url was removed in 1.0.0. Merge a dev branch "
        "with the /merge-requests routes, or in the Keboola UI.",
        hint="/merge-requests",
        replacement="/merge-requests",
        removed_in="1.0.0",
    ),
    "POST /org/refresh refresh_all": Deprecation(
        message="The refresh_all field of POST /org/refresh was removed in 1.0.0. Use "
        "all_projects.",
        hint="all_projects",
        replacement="all_projects",
        removed_in="1.0.0",
    ),
    # V9: `kbagent serve` partial updates moved from PUT to PATCH. A REST form
    # is keyed "METHOD /path".
    "PUT /semantic-layer/items/{kind}/{name}": Deprecation(
        message="PUT /semantic-layer/items/{kind}/{name} was removed in 1.0.0. Use PATCH.",
        hint="PATCH /semantic-layer/items/{kind}/{name}",
        replacement="PATCH /semantic-layer/items/{kind}/{name}",
        removed_in="1.0.0",
    ),
    "PUT /merge-requests/{project}/{merge_request_id}": Deprecation(
        message="PUT /merge-requests/{project}/{merge_request_id} was removed in 1.0.0. Use PATCH.",
        hint="PATCH /merge-requests/{project}/{merge_request_id}",
        replacement="PATCH /merge-requests/{project}/{merge_request_id}",
        removed_in="1.0.0",
    ),
    "PUT /data-apps/{project}/{app_id}/secrets": Deprecation(
        message="PUT /data-apps/{project}/{app_id}/secrets was removed in 1.0.0. Use PATCH.",
        hint="PATCH /data-apps/{project}/{app_id}/secrets",
        replacement="PATCH /data-apps/{project}/{app_id}/secrets",
        removed_in="1.0.0",
    ),
    # Only the merge was removed: PUT with `replace: true` stays the full replace.
    "PUT /configs/{project}/{component_id}/{config_id}/variables": Deprecation(
        message="PUT .../variables without replace: true was removed in 1.0.0. Use PATCH to "
        "merge, or PUT with replace: true to replace all variables.",
        hint="PATCH /configs/{project}/{component_id}/{config_id}/variables",
        replacement="PATCH /configs/{project}/{component_id}/{config_id}/variables",
        removed_in="1.0.0",
    ),
}


def removed_form(path: Sequence[str], option: str | None = None) -> Deprecation | None:
    """The removed form that a command path, or a command path and an option, names (C3).

    ``path`` is the command path without the root, as typed (a hidden alias
    group such as ``mr`` counts as its group). Without ``option``, ``path``
    names a removed command. With it, the longest key wins, so a key of a
    group covers the commands of the group.
    """
    names = [ALIASES.get(path[0], path[0]), *path[1:]] if path else []
    if option is None:
        entry = DEPRECATIONS.get(" ".join(names))
        return entry if entry is not None and entry.removed_in else None
    for end in range(len(names), 0, -1):
        prefix = " ".join(names[:end])
        for form, entry in DEPRECATIONS.items():
            command, _, name = form.rpartition(" ")
            if entry.removed_in and command == prefix and option in (name, *entry.other_names):
                return entry
    return None


def removed_argument(path: Sequence[str]) -> Deprecation | None:
    """The removed positional argument of a command path (C3), keyed "<path> <METAVAR>"."""
    names = [ALIASES.get(path[0], path[0]), *path[1:]] if path else []
    prefix = " ".join(names)
    for form, entry in DEPRECATIONS.items():
        command, _, name = form.rpartition(" ")
        if entry.removed_in and command == prefix and name.isupper():
            return entry
    return None


def deprecation_entry(form: str) -> tuple[str, dict[str, Any]]:
    """The message and the extra fields of the ``DEPRECATED`` warning of ``form``."""
    entry = DEPRECATIONS[form]
    when = (
        f"It can be removed after {entry.remove_after}."
        if entry.remove_after
        else "It keeps working for at least 28 days."
    )
    extra = {
        "hint": entry.hint,
        "replacement": entry.replacement,
        "remove_after": entry.remove_after,
    }
    return f"{entry.message} {when}", extra


def warn_deprecated(formatter: OutputFormatter, form: str) -> None:
    """Add the ``DEPRECATED`` warning of a ``DEPRECATIONS`` entry (one stderr line in human mode)."""
    message, extra = deprecation_entry(form)
    formatter.warning(message, code=DEPRECATED_CODE, **extra)


def deprecated_option(form: str, *param_decls: str, renamed_to: str | None = None) -> Any:
    """A hidden option for a deprecated form in ``DEPRECATIONS`` (spec C3).

    The vendored click has no option-level ``deprecated``. The callback adds the
    ``DEPRECATED`` warning when the caller gives the option. Without
    ``renamed_to`` it is a flag, and the command reads its value (for an alias,
    ``yes = yes or force``). With ``renamed_to`` it is the old name of an option
    with a value: the callback passes the value on as the default of the
    parameter ``renamed_to``. Click processes the given options first, so that
    parameter, when the caller left it out, takes this value, also when it is
    required.
    """
    if form not in DEPRECATIONS or DEPRECATIONS[form].removed_in:
        raise KeyError(f"{form!r} has no DEPRECATIONS entry of a deprecated form")

    def _warn(ctx: typer.Context, value: Any) -> Any:
        formatter = (ctx.obj or {}).get("formatter")
        if value and formatter is not None and not ctx.resilient_parsing:
            warn_deprecated(formatter, form)
        if value and renamed_to is not None:
            ctx.default_map = {**(ctx.default_map or {}), renamed_to: value}
        return value

    default = None if renamed_to is not None else False
    return typer.Option(default, *param_decls, hidden=True, callback=_warn)


_CONFIRM_CODE_LENGTH = 4


def require_random_code_confirmation(action_description: str) -> None:
    """Require the user to type a random hex code to confirm a high-risk action.

    Stops an AI agent from approving production-affecting writes (Developer
    Portal updates, permission policy changes) by mistake: without a real
    terminal the action is refused. This is friction, not a hard lockout: a
    process that runs as the same OS user can get around it (issue #271
    sec-09, docs/adr/0002-sec-09-config-privilege-separation.md).

    Behaviour:
    - No TTY -> raise typer.Exit(EXIT_PERMISSION_DENIED).
    - TTY + correct code -> return None (caller proceeds).
    - TTY + wrong code / EOF / interrupt -> raise typer.Exit(EXIT_PERMISSION_DENIED).

    Args:
        action_description: Short verb phrase shown in the prompt
            (e.g. "patch keboola.ex-foo", "update permission policy").
    """
    is_tty = hasattr(sys.stdin, "isatty") and sys.stdin.isatty()
    if not is_tty:
        sys.stderr.write(
            f"\nRefusing to {action_description}: this action requires a "
            "real terminal so a human can type the confirmation code. "
            "There is no --yes bypass by design.\n"
        )
        raise typer.Exit(code=EXIT_PERMISSION_DENIED)

    code = secrets.token_hex(_CONFIRM_CODE_LENGTH)
    sys.stderr.write(f"\nTo {action_description}, type this code: {code}\n")
    sys.stderr.write("Confirmation: ")
    sys.stderr.flush()

    try:
        user_input = input().strip()
    except (EOFError, KeyboardInterrupt):
        raise typer.Exit(code=EXIT_PERMISSION_DENIED) from None

    if user_input != code:
        sys.stderr.write("Confirmation failed. Aborting.\n")
        raise typer.Exit(code=EXIT_PERMISSION_DENIED)


def resolve_identity_alias(ctx: typer.Context, explicit: str | None) -> str:
    """Resolve the dev-portal identity alias for this invocation.

    Order: explicit --identity flag > default from config > error.
    """
    if explicit:
        return explicit
    config_store: ConfigStore = get_service(ctx, "config_store")
    default = config_store.load().default_dev_portal_identity
    if not default:
        raise typer.BadParameter(
            "No Developer Portal identity selected. Pass --identity <alias>, "
            "or set a default via `kbagent dev-portal identity use <alias>`."
        )
    return default


def get_dev_portal_service(ctx: typer.Context):
    """Build a DeveloperPortalService bound to the current ConfigStore."""
    from ..dev_portal_client import DeveloperPortalClient
    from ..services.dev_portal_service import DeveloperPortalService

    config_store: ConfigStore = get_service(ctx, "config_store")
    return DeveloperPortalService(
        config_store=config_store,
        client_factory=lambda identity: DeveloperPortalClient(identity),
    )
