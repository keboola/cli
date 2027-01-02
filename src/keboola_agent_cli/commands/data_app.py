"""Data-app commands -- create, list, detail, deploy, start, stop, delete, password, logs.

Thin CLI layer that delegates to :class:`DataAppService`. The underlying
Keboola Data Science API is not idempotent and has several footguns
(version pinning, cross-project KMS, rollout state); the service encodes
them. The command layer's job is argument
parsing, mutual-exclusion validation, dual JSON / human output, and
exit-code mapping.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

from ..constants import DEFAULT_JOB_RUN_TIMEOUT
from ..effective_branch import resolve_branch
from ..errors import ConfigError, ErrorCode, KeboolaApiError, exit_code_for
from ._all_projects import (
    FANOUT_PROJECT_HELP,
    AllProjectsOption,
    fanout_projects,
    finish_fanout,
)
from ._data_app_git import register_git_commands
from ._data_app_password import (
    CopyOption,
    PasswordFlags,
    RevealOption,
    check_password_flags,
    deploy_blocker,
    output_with_password,
    password_after_deploy,
    register_password_command,
)
from ._data_app_runtime import register_secrets_commands
from ._data_app_writable_tables import register_writable_tables_commands
from ._helpers import (
    _confirm_or_abort,
    check_cli_operation,
    check_cli_permission,
    emit_api_error,
    existing_file_or_dash,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    read_input_file,
    split_multi,
)
from ._project_ref import PROJECT_HELP
from ._url_copy import LINK_STYLE

# Canonical Keboola help-doc references appended to each --help epilog so
# operators have a one-click path to the rule a flag enforces.
_REF_PYTHON_JS = "https://help.keboola.com/data-apps/python-js/"
_REF_STORAGE_ACCESS = "https://help.keboola.com/data-apps/storage-access/"


data_app_app = typer.Typer(help="Keboola data-app lifecycle (create, deploy, manage)")


@data_app_app.callback(invoke_without_command=True)
def _data_app_permission_check(ctx: typer.Context) -> None:
    check_cli_permission(ctx, "data-app")


def _print_data_app_table(formatter, result: dict) -> None:
    """Compact human-readable list of data apps across projects."""
    apps = result.get("apps", [])
    if not apps:
        formatter.console.print("[dim]No data apps found.[/dim]")
        return
    for app in apps:
        formatter.console.print(
            f"  [bold]{app['app_id']}[/bold] "
            f"[cyan]{app.get('name', '')}[/cyan] "
            f"({app.get('type', '?')}) "
            f"state=[yellow]{app.get('state', '?')}[/yellow] "
            f"v{app.get('config_version', '?')} "
            f"in [magenta]{app['project_alias']}[/magenta]"
        )
        if app.get("url"):
            formatter.console.print(f"      [dim]{app['url']}[/dim]")


def _read_pat_from_env(env_var: str) -> str:
    value = os.environ.get(env_var, "")
    if not value:
        raise typer.BadParameter(
            f"Environment variable {env_var} is unset or empty.",
            param_hint="--git-pat-env",
        )
    return value


def _read_pat_from_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise typer.BadParameter(
            f"Cannot read PAT file {path}: {exc}",
            param_hint="--git-pat-file",
        ) from exc


# ---------------------------------------------------------------------------
# data-app list
# ---------------------------------------------------------------------------


@data_app_app.command("list")
def data_app_list(
    ctx: typer.Context,
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=FANOUT_PROJECT_HELP,
    ),
    all_projects: AllProjectsOption = False,
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Storage branch ID for the config-name lookup (defaults to production).",
    ),
) -> None:
    """List data apps across one or more registered projects."""
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")

    project = fanout_projects(ctx, formatter, project, all_projects)

    try:
        if project and len(project) == 1:
            branch = resolve_branch(
                ctx.obj["config_store"],
                project[0],
                branch,
                ignore_active_branch=True,
            )
        result = service.list_data_apps(aliases=project, branch_id=branch)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def render() -> None:
        _print_data_app_table(formatter, result)

    finish_fanout(formatter, result, result.get("errors", []), render)


# ---------------------------------------------------------------------------
# data-app detail
# ---------------------------------------------------------------------------


@data_app_app.command("detail")
def data_app_detail(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Storage branch ID for the linked config (defaults to production).",
    ),
) -> None:
    """Show merged Data Science + Storage detail for one data app."""
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")
    try:
        branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
        result = service.get_data_app(alias=project, app_id=app_id, branch_id=branch)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    formatter.output(
        result,
        lambda c, d: (
            c.print(f"\n[bold]Data app:[/bold] {d.get('name', '')} ({d['app_id']})"),
            c.print(f"  [bold]Project:[/bold] {d['project_alias']}"),
            c.print(f"  [bold]Slug:[/bold] {d.get('slug', '')}"),
            c.print(f"  [bold]Type:[/bold] {d.get('type', '')}"),
            c.print(f"  [bold]State:[/bold] [yellow]{d.get('state', '?')}[/yellow]"),
            c.print(
                f"  [bold]Config version:[/bold] storage="
                f"{d.get('config_version_storage', '?')}, "
                f"deployed={d.get('config_version_deployed', '?')}"
            ),
            c.print(f"  [bold]Size:[/bold] {d.get('size', '')}"),
            c.print(f"  [bold]Auto-suspend:[/bold] {d.get('auto_suspend_after_seconds', '?')}s"),
            c.print(
                f"  [bold]Open the app:[/bold] "
                f"[{LINK_STYLE}]{escape(d.get('url') or '')}[/{LINK_STYLE}]",
                highlight=False,
                soft_wrap=True,
            ),
            c.print(f"  [bold]Git:[/bold] {d.get('git', {})}"),
        ),
    )


# ---------------------------------------------------------------------------
# data-app create
# ---------------------------------------------------------------------------


def _print_create_result(console: Console, result: dict[str, Any]) -> None:
    """Human output of `data-app create` (the --json output is the result dict)."""
    if result.get("dry_run"):
        # Writable tables are read to check them, so only then is "no API calls" untrue.
        done = "nothing was written" if result.get("writable_tables") else "no API calls were made"
        console.print(f"[bold]DRY RUN -- {done}.[/bold]")
        console.print(result["requests"])
    else:
        console.print(f"[bold green]Success:[/bold green] {result.get('message', '')}")
        console.print(f"  [bold]App ID:[/bold] {result['app_id']}")
        console.print(f"  [bold]Config ID:[/bold] {result['config_id']}")
        if result.get("use_managed_git_repo"):
            console.print(
                "  [bold]Managed git repo:[/bold] yes (`data-app git-repo` shows its URL)"
            )
        if result.get("git_auth"):
            console.print(f"  [bold]Git auth:[/bold] {result['git_auth']} (no credential stored)")
        if result.get("workspace"):
            # Report what we WROTE, not what the platform will do with it.
            # kbagent sets the key; whether the runtime honours it is the
            # platform's call, so "requested" is the honest verb here.
            console.print(
                "  [bold]Storage access:[/bold] requested (runtime.workspace.enabled=true)"
            )
        else:
            # --no-workspace is the footgun shape: say it out loud
            # so a dead data path is never a silent surprise at runtime.
            console.print(
                "  [bold yellow]Storage access:[/bold yellow] DISABLED "
                "(--no-workspace) -- WORKSPACE_ID / QUERY_SERVICE_URL will "
                "not be injected; an app that reads Storage will serve no data"
            )
        if result.get("url"):
            console.print(
                f"  [bold]Open the app:[/bold] "
                f"[{LINK_STYLE}]{escape(result['url'])}[/{LINK_STYLE}]",
                highlight=False,
                soft_wrap=True,
            )
        console.print(f"  [bold]State:[/bold] {result.get('state', '?')}")


@data_app_app.command("create")
def data_app_create(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    name: str = typer.Option(..., "--name", "-n", help="Display name shown in the Keboola UI"),
    description: str = typer.Option(
        "",
        "--description",
        help="Long-form description (markdown). Mutually exclusive with --description-file.",
    ),
    description_file: Path | None = typer.Option(
        None,
        "--description-file",
        help="Read description from a file (- for stdin). Mutually exclusive with --description.",
        readable=True,
        allow_dash=True,
        callback=existing_file_or_dash,
    ),
    slug: str = typer.Option(
        ..., "--slug", help="URL slug (lowercase alphanumeric, hyphens; 2-64 chars)"
    ),
    git_repo: str = typer.Option(
        "",
        "--git-repo",
        help=(
            "External git repository URL to deploy from. Required unless "
            "--use-managed-git-repo is set (mutually exclusive with it)."
        ),
    ),
    use_managed_git_repo: bool = typer.Option(
        False,
        "--use-managed-git-repo",
        help=(
            "Provision an empty Keboola-managed git repository for the app "
            "instead of cloning an external one. Mints code via "
            "`data-app git-credentials-create`, then push + deploy. "
            "Mutually exclusive with --git-repo and all --git-* auth flags."
        ),
    ),
    git_branch: str = typer.Option("main", "--git-branch", help="Git branch to clone"),
    git_public: bool = typer.Option(
        False,
        "--git-public/--no-git-public",
        help="Mark the repository as public (no credentials needed).",
    ),
    git_username: str | None = typer.Option(
        None,
        "--git-username",
        help="GitHub username (required for a private repo, unless --git-auth organization).",
    ),
    git_auth: str | None = typer.Option(
        None,
        "--git-auth",
        help=(
            "'organization': clone a private GitHub repo through the Keboola "
            "organization's GitHub App connection; no PAT is stored. Needs an "
            "https:// GitHub URL. Mutually exclusive with --git-public, "
            "--git-username, the --git-pat-* flags and --use-managed-git-repo."
        ),
    ),
    git_pat_env: str | None = typer.Option(
        None,
        "--git-pat-env",
        help="Environment variable containing the plaintext PAT (recommended).",
    ),
    git_pat_file: Path | None = typer.Option(
        None,
        "--git-pat-file",
        help="File containing the plaintext PAT.",
        exists=True,
        readable=True,
        dir_okay=False,
    ),
    git_pat_encrypted: str | None = typer.Option(
        None,
        "--git-pat-encrypted",
        help=(
            "Pre-encrypted PAT (KBC::Project... ciphertext). Must be encrypted "
            "against THIS project's KMS -- ciphertext does not cross projects."
        ),
    ),
    auth: str = typer.Option(
        "password",
        "--auth",
        help="Authentication mode: 'password' (simpleAuth) or 'public' (no auth gate).",
    ),
    size: str = typer.Option("tiny", "--size", help="Runtime size: tiny, small, medium, or large."),
    auto_suspend: int = typer.Option(
        900,
        "--auto-suspend",
        help="Auto-suspend after N seconds idle (0 disables).",
    ),
    type_: str = typer.Option(
        "python-js",
        "--type",
        "-t",
        help="Runtime type. Default 'python-js' covers Python AND Node apps.",
    ),
    workspace: bool = typer.Option(
        True,
        "--workspace/--no-workspace",
        help=(
            "Grant the app Storage access by writing "
            "runtime.workspace.enabled=true (default). This is what makes the "
            "platform inject WORKSPACE_ID / QUERY_SERVICE_URL / "
            "KBC_WORKSPACE_MANIFEST_PATH -- without it an app that reads "
            "Storage deploys and reports running while serving no data. Pass "
            "--no-workspace only for an app that never touches Storage."
        ),
    ),
    writable_table: list[str] | None = typer.Option(
        None,
        "--writable-table",
        help=(
            "Table the app may write to (writable table, 'direct-grant'). Repeat once per "
            "table. It must exist in a bucket that is not read-only, linked or an external "
            "schema; checked before the app is created. Needs --workspace."
        ),
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Keboola dev branch ID (defaults to production).",
    ),
    no_deploy: bool = typer.Option(
        False,
        "--no-deploy",
        help="Skip the deploy step; create the app + Storage config only.",
    ),
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Block until the deployment serves production (or fails). Default: no wait.",
    ),
    timeout: float = typer.Option(
        DEFAULT_JOB_RUN_TIMEOUT,
        "--timeout",
        help=f"Maximum seconds to wait for state == running, with --wait. "
        f"Default: {DEFAULT_JOB_RUN_TIMEOUT:g}.",
    ),
    keep_on_failure: bool = typer.Option(
        False,
        "--keep-on-failure",
        help="Keep the orphan app if PUT or initial deploy fails (forensics).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the three request bodies without creating or changing anything. "
        "With --writable-table it reads each table and its bucket to check them.",
    ),
    copy: CopyOption = False,
    reveal: RevealOption = False,
) -> None:
    """Create a Keboola data app end-to-end (POST + encrypt + PUT + deploy).

    A private GitHub repo needs either --git-username plus a PAT, or
    --git-auth organization (no credential stored; the token is minted from
    the organization's GitHub App connection at deploy time).

    With --wait on a password-auth app, the password is delivered once the app
    runs, as in `data-app password`: a c-to-copy prompt in a terminal,
    --copy / --reveal elsewhere. The password itself is never printed
    without --reveal.
    """
    formatter = get_formatter(ctx)
    if writable_table:
        # The writable tables are the same grants `writable-tables-add` writes.
        check_cli_operation(ctx, "data-app.writable-tables-add")
    flags = PasswordFlags(copy=copy, reveal=reveal)
    blocker = deploy_blocker(
        wait=wait, no_deploy=no_deploy, use_managed_git_repo=use_managed_git_repo
    )
    flags = check_password_flags(ctx, flags, deploy_blocker=blocker)
    branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
    service = get_service(ctx, "data_app_service")

    # Mutual exclusion: --description vs --description-file
    if description and description_file:
        formatter.error(
            message="Specify either --description or --description-file, not both.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2)
    effective_description = description
    if description_file is not None:
        try:
            effective_description = read_input_file(description_file, label="--description-file")
        except ValueError as exc:
            formatter.error(
                message=str(exc),
                error_code=ErrorCode.READ_ERROR,
            )
            raise typer.Exit(code=exit_code_for(ErrorCode.READ_ERROR)) from None

    # Source-of-code selection: exactly one of an external --git-repo or a
    # Keboola --use-managed-git-repo. Catch the two obvious mistakes at the CLI
    # boundary with a clean usage error (the service re-checks the full flag
    # matrix defensively for non-CLI callers).
    if use_managed_git_repo and git_repo:
        formatter.error(
            message="--use-managed-git-repo is mutually exclusive with --git-repo.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2)
    if not use_managed_git_repo and not git_repo:
        formatter.error(
            message="One of --git-repo or --use-managed-git-repo is required.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2)

    # Mutual exclusion of git PAT input modes (CLI layer).
    pat_inputs_set = sum(1 for v in (git_pat_env, git_pat_file, git_pat_encrypted) if v is not None)
    if pat_inputs_set > 1:
        formatter.error(
            message=(
                "Specify exactly one of --git-pat-env / --git-pat-file / "
                "--git-pat-encrypted; they are mutually exclusive."
            ),
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2)

    # Resolve PAT plaintext if needed (env / file). Encrypted form passes
    # through; service validates the prefix.
    pat_plaintext: str | None = None
    if git_pat_env is not None:
        pat_plaintext = _read_pat_from_env(git_pat_env)
    elif git_pat_file is not None:
        pat_plaintext = _read_pat_from_file(git_pat_file)

    try:
        result = service.create_data_app(
            alias=project,
            name=name,
            description=effective_description,
            slug=slug,
            git_repo=git_repo,
            git_branch=git_branch,
            git_public=git_public,
            git_username=git_username,
            git_pat_plaintext=pat_plaintext,
            git_pat_encrypted=git_pat_encrypted,
            use_managed_git_repo=use_managed_git_repo,
            git_auth=git_auth,
            auth=auth,
            size=size,
            auto_suspend_after_seconds=auto_suspend,
            type_=type_,
            workspace=workspace,
            writable_tables=split_multi(writable_table, label="--writable-table"),
            branch_id=branch,
            deploy=not no_deploy,
            wait=wait,
            timeout_seconds=timeout,
            keep_on_failure=keep_on_failure,
            dry_run=dry_run,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    lookup = password_after_deploy(
        formatter, service, result, flags, alias=project, waited=not blocker
    )
    output_with_password(formatter, result, lookup, flags, human=_print_create_result)


# ---------------------------------------------------------------------------
# data-app deploy / start / stop
# ---------------------------------------------------------------------------


def _print_lifecycle_result(console: Console, result: dict[str, Any]) -> None:
    console.print(f"[bold green]Success:[/bold green] {result.get('message', '')}")


def _run_lifecycle(
    ctx: typer.Context,
    service_method: str,
    *,
    project: str,
    app_id: str,
    wait: bool,
    timeout: float,
    extra: dict | None = None,
    delivery: PasswordFlags | None = None,
) -> None:
    """Run deploy / start / stop. ``delivery`` (deploy only) turns on the
    password delivery after ``--wait`` (see ``_data_app_password``)."""
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")
    method = getattr(service, service_method)
    kwargs = {"alias": project, "app_id": app_id, "wait": wait, "timeout_seconds": timeout}
    if extra:
        kwargs.update(extra)
    try:
        result = method(**kwargs)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    flags = delivery or PasswordFlags()
    lookup = password_after_deploy(
        formatter, service, result, flags, alias=project, waited=wait and delivery is not None
    )
    output_with_password(formatter, result, lookup, flags, human=_print_lifecycle_result)


@data_app_app.command("deploy")
def data_app_deploy(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    config_version: str | None = typer.Option(
        None,
        "--config-version",
        help="Pin a specific Storage config version (defaults to latest).",
    ),
    wait: bool = typer.Option(
        False, "--wait", help="Block until running or error. Default: no wait."
    ),
    timeout: float = typer.Option(
        DEFAULT_JOB_RUN_TIMEOUT,
        "--timeout",
        help=f"Max seconds to wait, with --wait. Default: {DEFAULT_JOB_RUN_TIMEOUT:g}.",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Storage branch for reading the latest version (defaults to production).",
    ),
    git_branch: str | None = typer.Option(
        None,
        "--git-branch",
        help=(
            "Git branch to clone. Used only when deploy writes the git block of a "
            "pure managed repo; otherwise it has no effect. Without it, deploy writes "
            "main for a never-deployed app and stops with an error for a deployed one."
        ),
    ),
    copy: CopyOption = False,
    reveal: RevealOption = False,
) -> None:
    """Deploy the latest Storage config version as a new production deployment.

    With --wait on a password-auth app, the password is delivered once the app
    runs, as in `data-app password`: a c-to-copy prompt in a terminal (the
    command then ends after Enter or 120 s), --copy / --reveal elsewhere.
    """
    flags = PasswordFlags(copy=copy, reveal=reveal)
    flags = check_password_flags(ctx, flags, deploy_blocker=deploy_blocker(wait=wait))
    branch = resolve_branch(ctx.obj["config_store"], project, branch, ignore_active_branch=True)
    _run_lifecycle(
        ctx,
        "deploy_data_app",
        project=project,
        app_id=app_id,
        wait=wait,
        timeout=timeout,
        extra={"config_version": config_version, "branch_id": branch, "git_branch": git_branch},
        delivery=flags,
    )


@data_app_app.command("start")
def data_app_start(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    wait: bool = typer.Option(
        False, "--wait", help="Block until running or error. Default: no wait."
    ),
    timeout: float = typer.Option(
        DEFAULT_JOB_RUN_TIMEOUT,
        "--timeout",
        help=f"Max seconds to wait, with --wait. Default: {DEFAULT_JOB_RUN_TIMEOUT:g}.",
    ),
) -> None:
    """Wake a suspended or disabled data app at the deployment production serves."""
    _run_lifecycle(
        ctx,
        "start_data_app",
        project=project,
        app_id=app_id,
        wait=wait,
        timeout=timeout,
    )


@data_app_app.command("stop")
def data_app_stop(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    wait: bool = typer.Option(
        False, "--wait", help="No effect: the app is suspended when the call returns."
    ),
    timeout: float = typer.Option(
        DEFAULT_JOB_RUN_TIMEOUT,
        "--timeout",
        help=f"Max seconds to wait, with --wait. Default: {DEFAULT_JOB_RUN_TIMEOUT:g}.",
    ),
) -> None:
    """Suspend a data app; the next request to its URL wakes it (URL and config kept)."""
    _run_lifecycle(
        ctx,
        "stop_data_app",
        project=project,
        app_id=app_id,
        wait=wait,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# data-app delete
# ---------------------------------------------------------------------------


@data_app_app.command("delete")
def data_app_delete(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip the confirmation prompt.",
    ),
) -> None:
    """Delete the app: stop its deployments and move the Storage config to the trash."""
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")

    _confirm_or_abort(
        formatter,
        yes,
        f"Delete data app {app_id} in '{project}'? "
        "The app cannot be restored, and its deployments are stopped. "
        "The Storage config moves to the trash; restoring it does not restore the app.",
    )

    try:
        result = service.delete_data_app(alias=project, app_id=app_id)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    formatter.output(
        result,
        lambda c, d: c.print(f"[bold green]Success:[/bold green] {d['message']}"),
    )


# ---------------------------------------------------------------------------
# data-app logs (Data Science /apps/{id}/logs/tail)
# ---------------------------------------------------------------------------


@data_app_app.command("logs")
def data_app_logs(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    lines: int | None = typer.Option(
        None,
        "--lines",
        help=(
            "Tail the last N lines (default 500 when neither --lines nor "
            "--since is set). Pass 0 to fetch the full current container "
            "buffer (no server-side cap). Mutually exclusive with --since."
        ),
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help=(
            "Fetch lines since this ISO 8601 timestamp WITH timezone "
            "(e.g. '2026-05-21T13:00:00Z' or '2026-05-21T13:00:00+00:00'). "
            "Mutually exclusive with --lines."
        ),
    ),
) -> None:
    """Tail the container logs for a deployed data app.

    Returns the full container stdout/stderr buffer including the spin-up
    trace ([TIMING] git_clone, uv install, supervisord, runtime stack
    traces). App must be running or recently-stopped -- never-started
    apps return HTTP 400 "App X is not running"; recover with
    ``kbagent data-app start`` or ``data-app deploy``.

    Auth: project Storage token only. No Manage token required.

    Note: the log buffer can echo runtime secrets the app printed to
    stdout/stderr (tracebacks, debug os.environ dumps). Consider secret
    hygiene before piping --json output into AI agent context.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")

    # Command-layer validations (UX-level usage errors -> exit 2). The
    # service has its own mutex guard for `kbagent serve` / programmatic
    # callers; see DataAppService.get_app_logs.
    if lines is not None and since is not None:
        formatter.error(
            message="--lines and --since are mutually exclusive; pass exactly one.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2) from None

    if lines is not None and lines < 0:
        formatter.error(
            message="--lines must be 0 (full buffer) or a positive integer.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2) from None

    if since is not None:
        try:
            parsed = datetime.fromisoformat(since)
        except ValueError as exc:
            formatter.error(
                message=(f"--since must be ISO 8601 (e.g. '2026-05-21T13:00:00Z'): {exc}"),
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2) from None
        if parsed.tzinfo is None:
            formatter.error(
                message=(
                    "--since must include a timezone (e.g. 'Z' or '+00:00'); "
                    "the server rejects naive datetimes."
                ),
                error_code=ErrorCode.USAGE_ERROR,
            )
            raise typer.Exit(code=2) from None

    # Translate the CLI sentinels into the service kwargs:
    #   - neither set        -> apply default lines=500
    #   - lines=0            -> opt-in to full buffer (no params sent)
    #   - lines>0 or since=Y -> pass through verbatim
    if lines is None and since is None:
        lines_arg: int | None = 500
    elif lines == 0:
        lines_arg = None
    else:
        lines_arg = lines

    try:
        result = service.get_app_logs(
            alias=project,
            app_id=app_id,
            lines=lines_arg,
            since=since,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def _print_logs(c: Console, d: dict) -> None:
        c.print(
            f"\n[bold]Logs[/bold] for data app [cyan]{escape(str(d['app_id']))}[/cyan] "
            f"in [magenta]{escape(d['project_alias'])}[/magenta] "
            f"([dim]{d['lines_returned']} lines[/dim])"
        )
        # ``markup=False`` so literal [TIMING], [INFO], etc. in the log
        # payload are not interpreted as Rich tags. ``highlight=False``
        # disables Rich's auto-highlighter for URLs / IPs / timestamps
        # in log lines (false positives that just add visual noise).
        # ``end=""`` because the server includes a trailing newline.
        c.print(d["text"], markup=False, highlight=False, end="")

    formatter.output(result, _print_logs)


@data_app_app.command("runs")
def data_app_runs(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    limit: int = typer.Option(5, "--limit", "-L", help="Max runs to return (newest first)."),
) -> None:
    """List a data app's recent deployment attempts (runs), newest first.

    Unlike ``data-app logs`` (which needs a running container), ``runs`` works on
    never-started / failed apps and surfaces the ``failure_reason`` +
    ``startup_logs`` the platform records for each attempt -- including
    setup-phase failures (e.g. a git-clone error during ``app_setup``) that
    produce no container logs. This is the way to find out *why* a deployment
    failed without the app ever serving.

    Auth: project Storage token only.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "data_app_service")
    try:
        result = service.list_app_runs(project, app_id, limit=limit)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def _human(c: Console, d: dict) -> None:
        runs = d.get("runs", [])
        if not runs:
            c.print("[dim]No runs found.[/dim]")
            return
        c.print(
            f"\n[bold]{d['count']} run(s)[/bold] for data app "
            f"[cyan]{escape(str(d['app_id']))}[/cyan] in "
            f"[magenta]{escape(d['project_alias'])}[/magenta]"
        )
        for r in runs:
            state = r.get("state", "")
            color = "green" if state in ("running", "finished") else "red"
            c.print(
                f"  [{color}]{state}[/{color}] {r.get('id', '')} (created {r.get('created_at')})"
            )
            fr = r.get("failure_reason")
            if fr:
                reason = fr.get("reason", "") if isinstance(fr, dict) else str(fr)
                message = fr.get("message", "") if isinstance(fr, dict) else ""
                c.print(f"    [red]reason:[/red] {escape(reason)}")
                if message:
                    c.print(f"    [dim]{escape(message)}[/dim]", markup=True, highlight=False)

    formatter.output(result, _human)


# ---------------------------------------------------------------------------
# data-app validate-repo
# ---------------------------------------------------------------------------


@data_app_app.command("validate-repo")
def data_app_validate_repo(
    ctx: typer.Context,
    git_repo: str = typer.Option(
        ..., "--git-repo", help="GitHub repo URL (https://github.com/owner/repo)."
    ),
    git_branch: str = typer.Option(
        "main", "--git-branch", help="Git ref to validate (default: main)."
    ),
    git_public: bool = typer.Option(
        True,
        "--git-public/--no-git-public",
        help="Public repo (no PAT). Use --no-git-public for private repos and pass --git-pat-env / --git-pat-file.",
    ),
    git_pat_env: str | None = typer.Option(
        None,
        "--git-pat-env",
        help="Read GitHub PAT from this env var (recommended; no argv leak).",
    ),
    git_pat_file: Path | None = typer.Option(
        None,
        "--git-pat-file",
        help="Read GitHub PAT from this file.",
        exists=True,
        readable=True,
        dir_okay=False,
    ),
    type_: str = typer.Option(
        "python-js",
        "--type",
        "-t",
        help="Repo layout to validate against. Currently only 'python-js' is supported; other types tracked as follow-up.",
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Treat WARN findings as failures (exit 1)."
    ),
) -> None:
    """Pre-flight check that a git repo follows the Keboola data-app Golden Rule.

    Walks the repo via GitHub Contents + Trees API and validates the
    documented structure (keboola-config/ tree, pyproject.toml, no
    'pip install' in setup.sh, requires-python at-or-below the runtime
    pin, etc.). Each check emits BLOCKING / WARN / OK with a citation
    to the help-doc anchor that defines the rule.

    The repo is read anonymously or with YOUR PAT only. Organization GitHub
    auth (`create --git-auth organization`) is never used here: validate such
    a repo with a PAT that can read it.

    Reference: https://help.keboola.com/data-apps/python-js/
    """

    formatter = get_formatter(ctx)
    service = get_service(ctx, "repo_validate_service")

    if git_pat_env and git_pat_file:
        formatter.error(
            message="--git-pat-env and --git-pat-file are mutually exclusive.",
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2) from None

    pat_supplied = git_pat_env is not None or git_pat_file is not None
    if pat_supplied and git_public:
        # The default --git-public means "anonymous fetch"; sending a PAT
        # with it is a contradiction (the resulting 404 would lead to a
        # 'private repo -- pass --git-pat-env' message recommending the
        # flag the user already passed). Fail loud instead.
        formatter.error(
            message=(
                "--git-pat-env / --git-pat-file requires --no-git-public; the "
                "default --git-public flag opts into an anonymous fetch and "
                "would silently drop the PAT."
            ),
            error_code=ErrorCode.USAGE_ERROR,
        )
        raise typer.Exit(code=2) from None

    pat: str | None = None
    if git_pat_env is not None:
        pat = _read_pat_from_env(git_pat_env)
    elif git_pat_file is not None:
        pat = _read_pat_from_file(git_pat_file)

    try:
        result = service.validate_repo(
            git_repo=git_repo,
            git_branch=git_branch,
            git_public=git_public,
            git_pat=pat,
            type_=type_,
            strict=strict,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    # validate-repo's own exit code: BLOCKING (or strict-WARN) -> 1.
    exit_code = 1 if result.get("is_failure") else 0
    if formatter.json_mode:
        formatter.output(result, exit_code=exit_code)
    else:
        verdict_colour = (
            "red"
            if result["verdict"] == "BLOCKING"
            else "yellow"
            if result["verdict"] == "WARN"
            else "green"
        )
        formatter.console.print(
            f"\n[bold {verdict_colour}]{result['verdict']}[/bold {verdict_colour}] "
            f"-- {result['blocking_count']} BLOCKING, "
            f"{result['warn_count']} WARN, {result['ok_count']} OK"
        )
        for check in result["checks"]:
            sev = check["severity"]
            colour = "red" if sev == "BLOCKING" else "yellow" if sev == "WARN" else "green"
            line = f"  [{colour}]{sev:<8}[/{colour}] {check['name']}"
            if check.get("message"):
                line += f" -- {check['message']}"
            formatter.console.print(line)
        formatter.console.print(f"\n[dim]{result['message']}[/dim]")

    if exit_code:
        # No structured error after the output: the validate-repo result is
        # itself the answer, and the verdict line conveyed it in human mode.
        raise typer.Exit(code=exit_code)


# Attach the data-app git-*, secrets-* and password commands. They live in
# _data_app_git.py / _data_app_runtime.py / _data_app_password.py to keep this
# module under the file-size budget (CONTRIBUTING.md "File-size budgets"); they
# still register as `kbagent data-app git-*` / `secrets-*` / `password` on this
# sub-app.
register_git_commands(data_app_app)
register_secrets_commands(data_app_app)
register_writable_tables_commands(data_app_app)
register_password_command(data_app_app)
