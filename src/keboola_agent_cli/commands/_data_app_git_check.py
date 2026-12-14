"""``data-app git-check``: read-only pre-check of a Git repository switch."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from ..errors import ConfigError, ErrorCode, KeboolaApiError, exit_code_for
from ._data_app_git_change import _target_and_auth
from ._helpers import (
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    read_password_stdin,
    read_text_arg,
)
from ._project_ref import PROJECT_HELP


def data_app_git_check(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str | None = typer.Option(
        None,
        "--app-id",
        help="Data Science numeric app id (required with --managed; optional with --git-repo).",
    ),
    git_repo: str | None = typer.Option(
        None,
        "--git-repo",
        help="External repository URL, without credentials. Mutually exclusive with --managed.",
    ),
    managed: bool = typer.Option(
        False,
        "--managed",
        help="Check switching to the Keboola-managed repository (requires --app-id).",
    ),
    git_branch: str | None = typer.Option(
        None,
        "--git-branch",
        help="Git branch to verify (checked only when the repository already has branches).",
    ),
    git_auth: str | None = typer.Option(
        None,
        "--git-auth",
        help="organization (default for --git-repo; HTTPS URL) or none (public repository).",
    ),
    git_username: str | None = typer.Option(
        None, "--git-username", help="Username for password authentication (HTTPS URL)."
    ),
    git_pat_file: Path | None = typer.Option(
        None,
        "--git-pat-file",
        help="Read the password or token from this file.",
        exists=True,
        readable=True,
        dir_okay=False,
    ),
    git_pat_stdin: bool = typer.Option(
        False, "--git-pat-stdin", help="Read the password or token from stdin."
    ),
    git_pat_env: str | None = typer.Option(
        None, "--git-pat-env", help="Name of the environment variable that holds the password."
    ),
    git_ssh_key_file: Path | None = typer.Option(
        None,
        "--git-ssh-key-file",
        help="Read the OpenSSH private key from this file (SSH URL).",
        exists=True,
        readable=True,
        dir_okay=False,
    ),
    git_ssh_key_stdin: bool = typer.Option(
        False, "--git-ssh-key-stdin", help="Read the OpenSSH private key from stdin."
    ),
) -> None:
    """Check, without changing anything, whether `data-app git-change` would be accepted.

    Reports every blocker at once (open or unreadable drafts, non-admin token,
    missing GitHub connection or App coverage, unsupported host, unreachable
    repository, missing branch) with who can fix it and how. Run this before
    copying code or confirming the deletion of a Keboola-managed repository.
    An empty target repository is allowed when there is code to copy (the branch
    is checked at `git-change`), but blocks the switch when a python-js app's
    Keboola-managed source repository is empty too (`source_repository_empty`).
    The probe mints a read token, so pending write-access approval on the GitHub
    App shows only on the first draft push. Read-only; secrets are sent once to
    the platform and scrubbed from any output.
    """
    from .data_app import _read_pat_from_env

    formatter = get_formatter(ctx)
    pat_given = git_pat_file is not None or git_pat_env is not None or git_pat_stdin
    ssh_given = git_ssh_key_file is not None or git_ssh_key_stdin
    sources = sum(v is not None for v in (git_pat_file, git_pat_env, git_ssh_key_file))
    sources += git_pat_stdin + git_ssh_key_stdin
    auth_type = _target_and_auth(
        git_repo, managed, git_auth, git_username, sources, ssh_given, pat_given
    )
    if managed and not app_id:
        raise typer.BadParameter(
            "--app-id is required with --managed: the check reads the app's drafts.",
            param_hint="--app-id",
        )
    password = None
    if git_pat_file is not None:
        password = read_text_arg(formatter, git_pat_file, label="--git-pat-file").strip()
    elif git_pat_env is not None:
        password = _read_pat_from_env(git_pat_env)
    elif git_pat_stdin:
        password = read_password_stdin("Git password or token: ")
    ssh_key = None
    if git_ssh_key_file is not None:
        ssh_key = read_text_arg(formatter, git_ssh_key_file, label="--git-ssh-key-file")
    elif git_ssh_key_stdin:
        ssh_key = read_text_arg(formatter, "-", label="--git-ssh-key-stdin")

    service = get_service(ctx, "data_app_git_service")
    try:
        result = service.check_data_app_git_repository(
            alias=project,
            target="managed" if managed else "external",
            app_id=app_id,
            repository=git_repo,
            branch=git_branch,
            auth_type=auth_type,
            username=git_username,
            password=password,
            ssh_key=ssh_key,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        error_code = getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        formatter.error(message=exc.message, error_code=error_code)
        raise typer.Exit(code=exit_code_for(error_code)) from None
    formatter.output(result, _print_check_result)


def _print_check_result(console: Console, result: dict) -> None:
    if result.get("can_change"):
        console.print(f"[bold green]Ready:[/bold green] {result.get('hint', '')}")
    else:
        console.print(f"[bold red]Blocked:[/bold red] {result.get('hint', '')}")
        for blocker in result.get("blockers") or []:
            console.print(f"  [bold]{blocker['reason']}[/bold]: {blocker['message']}")
            console.print(f"    [dim]Fix:[/dim] {blocker['fix']}")
    if result.get("source_repository_empty") is True:
        console.print("  [bold]Source repository:[/bold] empty (nothing to copy)")
    if result.get("repository_empty") is True:
        console.print("  [bold]Repository:[/bold] empty (readable)")
    elif result.get("branches"):
        console.print(f"  [bold]Branches:[/bold] {', '.join(result['branches'])}")
