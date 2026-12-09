"""``data-app git-change``: switch an app between managed and external Git."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from ..errors import ConfigError, ErrorCode, KeboolaApiError, exit_code_for
from ..services._data_app_git_change import deploy_command
from ._helpers import (
    _confirm_or_abort,
    check_cli_operation,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    read_password_stdin,
    read_text_arg,
)
from ._project_ref import PROJECT_HELP

_GIT_CHANGE_AUTH = ("organization", "none")


def _bad(message: str, hint: str) -> typer.BadParameter:
    return typer.BadParameter(message, param_hint=hint)


def _target_and_auth(
    git_repo: str | None,
    managed: bool,
    git_auth: str | None,
    username: str | None,
    secret_sources: int,
    ssh_given: bool,
    pat_given: bool,
) -> str | None:
    """Validate the flag combination; return the auth type (None keeps the stored one)."""
    if managed == (git_repo is not None):
        raise _bad("Pass exactly one of --git-repo URL or --managed.", "--git-repo")
    if git_auth is not None and git_auth not in _GIT_CHANGE_AUTH:
        raise _bad(f"--git-auth must be one of {', '.join(_GIT_CHANGE_AUTH)}.", "--git-auth")
    if secret_sources > 1:
        raise _bad(
            "--git-pat-file, --git-pat-env, --git-pat-stdin, --git-ssh-key-file and --git-ssh-key-stdin "
            "are mutually exclusive.",
            "--git-pat-file",
        )
    if bool(username) != pat_given:
        raise _bad(
            "--git-username and one of --git-pat-file/--git-pat-env/--git-pat-stdin go together.",
            "--git-username",
        )
    credentialed = pat_given or ssh_given
    if managed and (git_auth is not None or credentialed):
        raise _bad("--managed takes no authentication.", "--managed")
    if git_auth is not None and credentialed:
        raise _bad("--git-auth cannot be combined with a password or an SSH key.", "--git-auth")
    if git_auth is not None:
        return git_auth
    if pat_given:
        return "password"
    return "sshKey" if ssh_given else None


def data_app_git_change(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    git_repo: str | None = typer.Option(
        None,
        "--git-repo",
        help="External repository URL, without credentials. Mutually exclusive with --managed.",
    ),
    managed: bool = typer.Option(
        False,
        "--managed",
        help="Use the Keboola-managed repository (a new empty one when the app has none).",
    ),
    git_branch: str | None = typer.Option(
        None, "--git-branch", help="Git branch (default: keep the stored one). It must exist."
    ),
    entrypoint: str | None = typer.Option(
        None, "--entrypoint", help="Streamlit entrypoint file (default: keep the stored one)."
    ),
    git_auth: str | None = typer.Option(
        None,
        "--git-auth",
        help="organization (Keboola GitHub connection, HTTPS URL) or none (public repository).",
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
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the request, secrets masked, without changing the app."
    ),
    deploy: bool = typer.Option(
        False, "--deploy", help="After the change, deploy the new configuration version."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Switch a data app between a Keboola-managed and an external Git repository.

    Writes the new repository into the app's configuration after the service
    checked that the branch is readable. It never copies code (clone the old
    repository with `git clone --mirror` and push it first) and does not deploy
    unless you pass --deploy. After a switch away from the Keboola-managed
    repository, that repository will be deleted and its credentials stop working
    at once: copy the code first, then update every reference to it (local
    clones, remotes, CI, scripts). Omitted --git-branch / --entrypoint / auth
    keep the stored values. Needs an admin Storage token. The password and SSH key
    are read from a file, stdin or an environment variable, never from argv.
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

    destination = "the Keboola-managed repository" if managed else git_repo
    if deploy:
        check_cli_operation(ctx, "data-app.deploy")

    app_branch: int | None = None

    def confirm(leaves_managed: bool, branch_id: int | None) -> None:
        nonlocal app_branch
        app_branch = branch_id
        message = (
            f"Switch the Git repository of data app {app_id} in '{project}' to {destination}? "
            "No code is copied."
        )
        if leaves_managed:
            message += (
                " The app leaves its Keboola-managed repository: that repository will be "
                "deleted and its credentials stop working at once. Copy the code first."
            )
        _confirm_or_abort(formatter, yes, message)

    service = get_service(ctx, "data_app_git_service")
    try:
        result = service.change_data_app_git_repository(
            alias=project,
            app_id=app_id,
            target="managed" if managed else "external",
            repository=git_repo,
            branch=git_branch,
            entrypoint=entrypoint,
            auth_type=auth_type,
            username=git_username,
            password=password,
            ssh_key=ssh_key,
            dry_run=dry_run,
            confirm=confirm,
        )
        if deploy and not dry_run:
            result = result | _deploy(ctx, project, app_id, result, app_branch)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        error_code = getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        formatter.error(message=exc.message, error_code=error_code)
        raise typer.Exit(code=exit_code_for(error_code)) from None
    formatter.output(result, _print_change_result)


def _deploy(
    ctx: typer.Context, project: str, app_id: str, switched: dict, app_branch: int | None
) -> dict:
    """Deploy the new version; after ``unchanged`` the latest one, as the user asked."""
    version = switched.get("config_version")
    done = (
        f"The repository was changed (config version {version})"
        if version
        else "The Git settings were already in place"
    )
    try:
        deployment = get_service(ctx, "data_app_service").deploy_data_app(
            alias=project, app_id=app_id, config_version=version, branch_id=app_branch
        )
    except KeboolaApiError as exc:
        raise KeboolaApiError(
            message=(
                f"{done}, but the deployment failed: {exc.message} Deploy it with "
                f"`{deploy_command(project, app_id, version, app_branch)}`."
            ),
            status_code=exc.status_code,
            error_code=exc.error_code,
            retryable=exc.retryable,
            details=(exc.details or {})
            | {"config_version": version, "warnings": switched["warnings"]},
        ) from None
    outcome = (
        "Git repository changed. No code was copied."
        if version
        else "Nothing changed in the Git settings."
    )
    return {
        "deployment": deployment,
        "deploy_required": False,
        "next_step": None,
        "message": f"{outcome} The deployment was started.",
    }


def _print_change_result(console: Console, result: dict) -> None:
    deployment = result.get("deployment")
    if result["status"] == "dry_run":
        console.print(f"[bold]{result['message']}[/bold]")
        console.print(result["request"])
        _print_warnings(console, result)
        return
    if result["status"] == "unchanged":
        console.print(f"[bold]{result['message']}[/bold]")
        if deployment:
            console.print(f"  [bold]Deployment:[/bold] {deployment.get('deployment_id', '-')}")
        return
    console.print(f"[bold green]Success:[/bold green] {result['message']}")
    url = result.get("https_url") or result.get("ssh_url") or "-"
    console.print(f"  [bold]Repository:[/bold] {url}")
    console.print(f"  [bold]Managed:[/bold] {result['is_managed_git_repo']}")
    console.print(f"  [bold]Branch:[/bold] {result.get('branch') or '-'}")
    console.print(f"  [bold]Git auth:[/bold] {result.get('git_auth') or '-'}")
    console.print(f"  [bold]Config version:[/bold] {result['config_version']}")
    _print_warnings(console, result)
    if deployment:
        console.print(f"  [bold]Deployment:[/bold] {deployment.get('deployment_id', '-')}")
    elif result.get("next_step"):
        console.print(f"  [bold]Next:[/bold] {result['next_step']}")


def _print_warnings(console: Console, result: dict) -> None:
    for warning in result.get("warnings") or []:
        console.print(f"  [bold yellow]Warning:[/bold yellow] {warning['message']}")
