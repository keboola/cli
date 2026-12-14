"""``data-app git-*`` commands (sandboxes-service ``/apps/{id}/git-repo/*``).

Split out of ``data_app.py`` to respect the file-size budget
(CONTRIBUTING.md "File-size budgets"). The commands attach to the existing
``data-app`` Typer sub-app via :func:`register_git_commands`, called at the
bottom of ``data_app.py`` -- so they still surface as
``kbagent data-app git-*`` and the permission gate
(``data-app.<subcommand>``) and CLI command-sync checks see them unchanged.

``git-repo`` needs only the project storage token; managed credentials need an
admin storage token. ``git-credentials-create`` can also mint organization
GitHub HTTP tokens. See ``references/gotchas.md`` for the
deploy-once precondition. ``git-auth-set`` switches an *external* repo to
organization GitHub auth (it calls git-repo/change, like ``git-change``).
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console

from ..errors import ConfigError, ErrorCode, KeboolaApiError, exit_code_for
from ._data_app_git_change import data_app_git_change
from ._helpers import (
    _confirm_or_abort,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    read_text_arg,
)
from ._project_ref import PROJECT_HELP

# sandboxes-service git-repo credential enums (API contract literals).
_GIT_CRED_TYPES = ("ssh_key", "http_token")
_GIT_CRED_PERMISSIONS = ("readOnly", "readWrite")
_GIT_AUTH_TYPES = ("organization",)


def data_app_git_auth_set(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    git_auth: str = typer.Option(
        ...,
        "--git-auth",
        help="How the app clones its repo. Only 'organization' for now.",
    ),
    git_repo: str | None = typer.Option(
        None,
        "--git-repo",
        help=(
            "Replace the stored repository URL (an ssh:// or git@ URL must "
            "become https://HOST/OWNER/REPO for organization auth)."
        ),
    ),
    git_branch: str | None = typer.Option(
        None, "--git-branch", help="Replace the stored git branch (default: keep it)."
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="The app's own Storage branch; any other branch is refused. Omit it.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the git-repo/change request without sending it."
    ),
) -> None:
    """Switch a data app's external GitHub repo to organization auth.

    Sends the stored repository with auth organization to the git-repo/change
    endpoint (same as `data-app git-change --git-auth organization`); the
    service removes the stored username / #password / #sshKey. Needs an admin
    Storage token. Nothing is deployed:
    run `kbagent data-app deploy --wait` afterwards. A Keboola-managed repo is
    refused (it needs no credential), and so is a dev-mode app (the platform
    does not support organization auth in dev mode).
    """
    formatter = get_formatter(ctx)
    if git_auth not in _GIT_AUTH_TYPES:
        raise typer.BadParameter(
            f"--git-auth must be one of {', '.join(_GIT_AUTH_TYPES)} (got {git_auth!r}).",
            param_hint="--git-auth",
        )
    service = get_service(ctx, "data_app_git_service")
    try:
        result = service.set_data_app_git_auth(
            alias=project,
            app_id=app_id,
            git_auth=git_auth,
            git_repo=git_repo,
            git_branch=git_branch,
            branch_id=branch,
            dry_run=dry_run,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        error_code = getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        formatter.error(message=exc.message, error_code=error_code)
        raise typer.Exit(code=exit_code_for(error_code)) from None
    formatter.output(result, _print_git_auth_result)


def _print_git_auth_result(console: Console, result: dict) -> None:
    if result.get("dry_run"):
        console.print("[bold]DRY RUN -- nothing was written.[/bold]")
        console.print(result.get("request", {}))
    else:
        console.print(f"[bold green]Success:[/bold green] {result['message']}")
    console.print(f"  [bold]Git auth:[/bold] {result['git_auth_before']} -> {result['git_auth']}")
    console.print(f"  [bold]Repository:[/bold] {result['git'].get('repository', '')}")
    if result.get("removed_credentials"):
        removed = ", ".join(result["removed_credentials"])
        console.print(f"  [bold]Removed:[/bold] {removed}")
    if result.get("deploy_required") and not result.get("dry_run"):
        console.print(f"  [bold]Next:[/bold] {result['next_step']}")


def register_git_commands(app: typer.Typer) -> None:
    """Attach the ``data-app git-*`` commands to the data-app sub-app."""

    app.command("git-auth-set")(data_app_git_auth_set)
    app.command("git-change")(data_app_git_change)

    @app.command("git-repo")
    def data_app_git_repo(
        ctx: typer.Context,
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    ) -> None:
        """Show the clone URLs of a data app's configured git repository.

        Returns sshUrl / httpsUrl and whether the repo is *managed* by Keboola.
        External repositories have no managed credentials, but those using
        organization GitHub auth may support short-lived HTTP tokens.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "data_app_git_service")
        try:
            result = service.get_data_app_git_repo(alias=project, app_id=app_id)
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None

        formatter.output(
            result,
            lambda c, d: (
                c.print(
                    f"\n[bold]Git repository[/bold] (app {d['app_id']} in {d['project_alias']})"
                ),
                c.print(f"  [bold]Managed:[/bold] {d['is_managed_git_repo']}"),
                c.print(f"  [bold]SSH URL:[/bold] {d.get('ssh_url') or '-'}"),
                c.print(f"  [bold]HTTPS URL:[/bold] {d.get('https_url') or '-'}"),
            ),
        )

    @app.command("git-credentials")
    def data_app_git_credentials(
        ctx: typer.Context,
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
    ) -> None:
        """List the credentials of a data app's MANAGED git repository.

        Only applies to managed repos (the server returns 409 for external
        repos). The credential secret is never returned by this endpoint --
        it is shown once at create time only.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "data_app_git_service")
        try:
            result = service.list_data_app_git_credentials(alias=project, app_id=app_id)
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None

        def _human(c: Console, d: dict) -> None:
            credentials = d.get("credentials", [])
            if not credentials:
                c.print("[dim]No git credentials configured.[/dim]")
                return
            c.print(
                f"\n[bold]{d['count']} credential(s)[/bold] "
                f"(app {d['app_id']} in {d['project_alias']})"
            )
            for cred in credentials:
                c.print(
                    f"  [bold]{cred['id']}[/bold] "
                    f"[cyan]{cred.get('type', '')}[/cyan] "
                    f"[magenta]{cred.get('permissions', '')}[/magenta] "
                    f"{cred.get('name', '') or '(no name)'} "
                    f"[dim]owner={cred.get('owner_admin_id', '')} · "
                    f"{cred.get('created_at', '')}[/dim]"
                )

        formatter.output(result, _human)

    @app.command("git-credentials-create")
    def data_app_git_credentials_create(
        ctx: typer.Context,
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        app_id: str = typer.Option(..., "--app-id", help="Data Science numeric app id"),
        cred_type: str = typer.Option(
            ...,
            "--type",
            "-t",
            help="Credential type: ssh_key | http_token.",
        ),
        permissions: str = typer.Option(
            "readWrite",
            "--permissions",
            help="Access level: readOnly | readWrite.",
        ),
        public_key: str | None = typer.Option(
            None,
            "--public-key",
            help=(
                "SSH public key inline (required for --type ssh_key; "
                "mutually exclusive with --public-key-file)."
            ),
        ),
        public_key_file: Path | None = typer.Option(
            None,
            "--public-key-file",
            help="Read the SSH public key from this file (required for --type ssh_key).",
        ),
        name: str | None = typer.Option(
            None,
            "--name",
            "-n",
            help="Optional display label for the credential.",
        ),
        yes: bool = typer.Option(
            False,
            "--yes",
            "-y",
            help="Skip the confirmation prompt.",
        ),
    ) -> None:
        """Create a managed git credential or an organization GitHub HTTP token.

        Use --permissions readOnly for clone or fetch without push access.
        Managed credentials require an admin storage token; SSH credentials
        require a public key. HTTP token secrets cannot be retrieved again;
        tokens for organization GitHub repositories expire.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "data_app_git_service")

        if cred_type not in _GIT_CRED_TYPES:
            raise typer.BadParameter(
                f"--type must be one of {', '.join(_GIT_CRED_TYPES)} (got {cred_type!r}).",
                param_hint="--type",
            )
        if permissions not in _GIT_CRED_PERMISSIONS:
            raise typer.BadParameter(
                f"--permissions must be one of {', '.join(_GIT_CRED_PERMISSIONS)} "
                f"(got {permissions!r}).",
                param_hint="--permissions",
            )
        if public_key and public_key_file:
            raise typer.BadParameter(
                "--public-key and --public-key-file are mutually exclusive; pick one.",
                param_hint="--public-key",
            )

        resolved_public_key = public_key
        if public_key_file is not None:
            resolved_public_key = read_text_arg(
                formatter, public_key_file, label="--public-key-file"
            ).strip()

        if cred_type == "ssh_key" and not resolved_public_key:
            raise typer.BadParameter(
                "--type ssh_key requires --public-key or --public-key-file.",
                param_hint="--public-key",
            )
        if cred_type == "http_token" and resolved_public_key:
            raise typer.BadParameter(
                "--type http_token must not be given a public key.",
                param_hint="--public-key",
            )

        _confirm_or_abort(
            formatter,
            yes,
            f"Create a {cred_type} credential ({permissions}) for data app "
            f"{app_id} in '{project}'?",
        )

        try:
            result = service.create_data_app_git_credential(
                alias=project,
                app_id=app_id,
                type_=cred_type,
                permissions=permissions,
                public_key=resolved_public_key,
                name=name,
            )
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None

        def _human(c: Console, d: dict) -> None:
            cred = d.get("credential", {})
            c.print(f"[bold green]Success:[/bold green] {d['message']}")
            c.print(f"  [bold]ID:[/bold] {cred.get('id', '')}")
            c.print(f"  [bold]Type:[/bold] {cred.get('type', '')}")
            c.print(f"  [bold]Permissions:[/bold] {cred.get('permissions', '')}")
            if cred.get("name"):
                c.print(f"  [bold]Name:[/bold] {cred['name']}")
            if cred.get("username"):
                c.print(f"  [bold]Username:[/bold] {cred['username']}")
            if cred.get("expires_at"):
                c.print(f"  [bold]Expires:[/bold] {cred['expires_at']}")
            secret = cred.get("secret")
            if secret:
                c.print(
                    f"\n[bold yellow]One-time secret (won't be shown again):[/bold yellow] {secret}"
                )

        formatter.output(result, _human)
