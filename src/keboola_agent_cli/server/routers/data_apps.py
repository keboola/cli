"""Data App endpoints (lifecycle, secrets, password)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from ...permissions import PermissionEngine
from ...services._data_app_writable_tables import DEFAULT_LIST_LIMIT
from ...services.base import resolve_fanout_aliases
from ..dependencies import ALL_PROJECTS_HELP, ServiceRegistry, get_permission_engine, get_registry
from ..response_meta import note_operation

router = APIRouter(prefix="/data-apps", tags=["data-apps"])


def _resolve_git_pat(git_pat_env: str | None, git_pat_file: str | None) -> str | None:
    """Resolve git PAT from env var name or file path to the actual token value."""
    if git_pat_env is not None:
        value = os.environ.get(git_pat_env, "")
        if not value:
            raise HTTPException(
                status_code=400,
                detail=f"Environment variable {git_pat_env!r} is unset or empty.",
            )
        return value
    if git_pat_file is not None:
        try:
            return Path(git_pat_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot read PAT file {git_pat_file!r}: {exc}",
            ) from exc
    return None


class DataAppCreate(BaseModel):
    name: str
    description: str = ""
    slug: str
    # Exactly one git source: an external git_repo URL OR use_managed_git_repo.
    # The service validates the mutex (and the rest of the flag matrix).
    git_repo: str = ""
    use_managed_git_repo: bool = False
    git_branch: str = "main"
    git_public: bool = False
    git_username: str | None = None
    git_pat_plaintext: str | None = None
    git_pat_encrypted: str | None = None
    # "organization": clone through the organization's GitHub App connection;
    # no credential is stored (mirrors `--git-auth` on the CLI).
    git_auth: str | None = None
    auth: str = "password"
    size: str = "tiny"
    auto_suspend_after_seconds: int = 900
    type: str = "python-js"
    # Storage access switch -- defaults ON, mirroring `--workspace` on the CLI.
    workspace: bool = True
    # Writable tables (`--writable-table`), checked before the app is created.
    writable_tables: list[str] | None = None
    branch_id: int | None = None
    deploy: bool = True
    wait: bool = False
    timeout_seconds: float = 600.0
    keep_on_failure: bool = False
    dry_run: bool = False


class SecretsSet(BaseModel):
    secrets: dict[str, str]
    branch_id: int | None = None
    allow_plaintext_on_encrypt_failure: bool = False
    dry_run: bool = False


class SecretsMerge(SecretsSet):
    """The body of the ``PATCH`` route: undeclared fields are refused (spec V5)."""

    model_config = ConfigDict(extra="forbid")


class SecretsRemove(BaseModel):
    keys: list[str]
    branch_id: int | None = None
    dry_run: bool = False


class WritableTablesChange(BaseModel):
    """The body of the writable-tables add / remove routes: undeclared fields are refused (V5)."""

    model_config = ConfigDict(extra="forbid")

    tables: list[str]
    branch_id: int | None = None
    dry_run: bool = False


class RepoValidate(BaseModel):
    git_repo: str
    git_branch: str = "main"
    git_public: bool = True
    git_pat_env: str | None = None
    git_pat_file: str | None = None
    type: str = "python-js"
    strict: bool = False


class GitAuthSet(BaseModel):
    """The body of ``PATCH .../git-auth``: undeclared fields are refused (spec V5)."""

    model_config = ConfigDict(extra="forbid")

    git_auth: str
    git_repo: str | None = None
    git_branch: str | None = None
    branch_id: int | None = None
    dry_run: bool = False


class GitRepoChange(BaseModel):
    """The body of ``POST .../git-repo/change``: undeclared fields are refused (spec V5)."""

    model_config = ConfigDict(extra="forbid")

    target: str
    repository: str | None = None
    branch: str | None = None
    entrypoint: str | None = None
    auth_type: str | None = None
    username: str | None = None
    password: str | None = None
    ssh_key: str | None = None
    dry_run: bool = False


class GitCredentialCreate(BaseModel):
    type: str
    permissions: str
    public_key: str | None = None
    name: str | None = None


@router.get("", summary="List data apps across projects")
def list_apps(
    project: list[str] | None = Query(None),
    branch_id: int | None = None,
    all_projects: bool = Query(False, description=ALL_PROJECTS_HELP),
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """List data apps in one or more projects. Mirrors `kbagent data-app list`."""
    aliases = resolve_fanout_aliases(registry.config_store, project, all_projects)
    return registry.data_app.list_data_apps(aliases=aliases, branch_id=branch_id)


@router.get("/{project}/{app_id}", summary="Get data app detail")
def detail(
    project: str,
    app_id: str,
    branch_id: int | None = None,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Fetch detail for a single data app. Mirrors `kbagent data-app detail`."""
    return registry.data_app.get_data_app(alias=project, app_id=app_id, branch_id=branch_id)


# Declared before POST /{project}: that route would otherwise take /validate-repo
# as a project alias and the validate-repo route would never match.
@router.post("/validate-repo", summary="Validate a data app git repo")
def validate_repo(
    body: RepoValidate, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Validate that a git repo is a deployable data app. Mirrors `kbagent data-app validate-repo`."""
    git_pat = _resolve_git_pat(body.git_pat_env, body.git_pat_file)
    return registry.repo_validate.validate_repo(
        git_repo=body.git_repo,
        git_branch=body.git_branch,
        git_public=body.git_public,
        git_pat=git_pat,
        type_=body.type,
        strict=body.strict,
    )


@router.post("/{project}", summary="Create a data app")
def create(
    project: str,
    body: DataAppCreate,
    registry: ServiceRegistry = Depends(get_registry),
    engine: PermissionEngine = Depends(get_permission_engine),
) -> dict[str, Any]:
    """Create a new data app, optionally deploy and wait. Mirrors `kbagent data-app create`."""
    if body.writable_tables:
        # The writable tables are the same grants `writable-tables-add` writes.
        engine.check_or_raise("data-app.writable-tables-add")
        note_operation("data-app.writable-tables-add")
    return registry.data_app.create_data_app(
        alias=project,
        name=body.name,
        description=body.description,
        slug=body.slug,
        git_repo=body.git_repo,
        git_branch=body.git_branch,
        git_public=body.git_public,
        git_username=body.git_username,
        git_pat_plaintext=body.git_pat_plaintext,
        git_pat_encrypted=body.git_pat_encrypted,
        use_managed_git_repo=body.use_managed_git_repo,
        git_auth=body.git_auth,
        auth=body.auth,
        size=body.size,
        auto_suspend_after_seconds=body.auto_suspend_after_seconds,
        type_=body.type,
        workspace=body.workspace,
        writable_tables=body.writable_tables,
        branch_id=body.branch_id,
        deploy=body.deploy,
        wait=body.wait,
        timeout_seconds=body.timeout_seconds,
        keep_on_failure=body.keep_on_failure,
        dry_run=body.dry_run,
    )


@router.post("/{project}/{app_id}/deploy", summary="Deploy a data app version")
def deploy(
    project: str,
    app_id: str,
    config_version: int | None = None,
    wait: bool = False,
    timeout_seconds: float = 600.0,
    branch_id: int | None = None,
    git_branch: str | None = None,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Deploy the configured version of a data app. Mirrors `kbagent data-app deploy`."""
    return registry.data_app.deploy_data_app(
        alias=project,
        app_id=app_id,
        config_version=str(config_version) if config_version is not None else None,
        wait=wait,
        timeout_seconds=timeout_seconds,
        branch_id=branch_id,
        git_branch=git_branch,
    )


@router.post("/{project}/{app_id}/start", summary="Start a data app")
def start(
    project: str,
    app_id: str,
    wait: bool = False,
    timeout_seconds: float = 600.0,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Start a deployed data app. Mirrors `kbagent data-app start`."""
    return registry.data_app.start_data_app(
        alias=project, app_id=app_id, wait=wait, timeout_seconds=timeout_seconds
    )


@router.post("/{project}/{app_id}/stop", summary="Stop a data app")
def stop(
    project: str,
    app_id: str,
    wait: bool = False,
    timeout_seconds: float = 600.0,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Stop a running data app. Mirrors `kbagent data-app stop`."""
    return registry.data_app.stop_data_app(
        alias=project, app_id=app_id, wait=wait, timeout_seconds=timeout_seconds
    )


@router.delete("/{project}/{app_id}", summary="Delete a data app")
def delete(
    project: str, app_id: str, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Delete a data app and its configuration. Mirrors `kbagent data-app delete`."""
    return registry.data_app.delete_data_app(alias=project, app_id=app_id)


@router.get(
    "/{project}/{app_id}/password",
    summary="Get data app password metadata (password only with reveal=true)",
)
def password(
    project: str,
    app_id: str,
    reveal: bool = False,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Password metadata of a password-protected data app. Mirrors `kbagent data-app password`.

    Needs only the project token. The server cannot use the caller's
    clipboard, so by default the response leaves the password out
    (`password_delivered_to: null`) and `ui_url` names the Keboola UI page
    that shows it. `reveal=true` adds `password`
    (`password_delivered_to: "response"`).
    """
    lookup = registry.data_app.get_data_app_password(alias=project, app_id=app_id)
    if not reveal:
        hint = lookup.ui_hint()
        return {
            **lookup.metadata(),
            "password_delivered_to": None,
            "message": f"The password of data app {lookup.app_id} is not in this response. {hint}",
        }
    return {
        **lookup.metadata(),
        "password_delivered_to": "response",
        "message": f"The password of data app {lookup.app_id} is in `password`.",
        "password": lookup.password,
    }


@router.get("/{project}/{app_id}/logs", summary="Tail data app container logs")
def logs(
    project: str,
    app_id: str,
    lines: int | None = None,
    since: str | None = None,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Tail container logs for a data app. Mirrors `kbagent data-app logs`.

    Query params ``lines`` and ``since`` are mutually exclusive (the
    service raises ``KeboolaApiError(INVALID_ARGUMENT)`` if both are
    set). ``since`` must be ISO 8601 WITH timezone.

    Default-behavior asymmetry (deliberate): the CLI applies a 500-line
    default when neither ``--lines`` nor ``--since`` is set (terminal
    UX: predictable output for an operator at a tty). The REST route
    and the service preserve the raw API contract: ``lines=None,
    since=None`` returns the full current container buffer. REST
    consumers (data-app dashboards, monitoring agents) typically want
    the whole buffer; pass ``?lines=N`` for a cap that matches the CLI.

    Note: the response ``text`` field can echo runtime secrets the app
    printed to stdout/stderr; the envelope is reproduced verbatim with
    no masking. Callers consuming this over SSE / scheduled-agent
    persisted runs should consider secret hygiene.
    """
    return registry.data_app.get_app_logs(alias=project, app_id=app_id, lines=lines, since=since)


@router.get("/{project}/{app_id}/secrets", summary="List data app secrets")
def secrets_list(
    project: str,
    app_id: str,
    branch_id: int | None = None,
    show_fingerprint: bool = False,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """List secret keys configured on a data app. Mirrors `kbagent data-app secrets-list`."""
    return registry.data_app.list_data_app_secrets(
        alias=project,
        app_id=app_id,
        branch_id=branch_id,
        show_fingerprint=show_fingerprint,
    )


@router.get("/{project}/{app_id}/secrets/{key:path}", summary="Get a single data app secret")
def secrets_get(
    project: str,
    app_id: str,
    key: str,
    branch_id: int | None = None,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Read a single secret value on a data app. Mirrors `kbagent data-app secrets-get`."""
    return registry.data_app.get_data_app_secret(
        alias=project, app_id=app_id, key=key, branch_id=branch_id
    )


@router.patch("/{project}/{app_id}/secrets", summary="Set data app secrets")
def secrets_merge(
    project: str,
    app_id: str,
    body: SecretsMerge,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Set or update the given secrets on a data app; the others stay.

    Mirrors `kbagent data-app secrets-set`.
    """
    return _set_secrets(project, app_id, body, registry)


def _set_secrets(
    project: str, app_id: str, body: SecretsSet, registry: ServiceRegistry
) -> dict[str, Any]:
    return registry.data_app.set_data_app_secrets(
        alias=project,
        app_id=app_id,
        secrets=body.secrets,
        branch_id=body.branch_id,
        allow_plaintext_on_encrypt_failure=body.allow_plaintext_on_encrypt_failure,
        dry_run=body.dry_run,
    )


@router.post("/{project}/{app_id}/secrets/remove", summary="Remove data app secrets")
def secrets_remove(
    project: str,
    app_id: str,
    body: SecretsRemove,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Remove one or more secrets from a data app. Mirrors `kbagent data-app secrets-remove`."""
    return registry.data_app.remove_data_app_secrets(
        alias=project,
        app_id=app_id,
        keys=body.keys,
        branch_id=body.branch_id,
        dry_run=body.dry_run,
    )


@router.get("/{project}/{app_id}/writable-tables", summary="List data app writable tables")
def writable_tables_list(
    project: str,
    app_id: str,
    branch_id: int | None = None,
    limit: int = Query(DEFAULT_LIST_LIMIT, ge=1),
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """List the writable tables of a data app. Mirrors `kbagent data-app writable-tables-list`."""
    return registry.data_app.list_writable_tables(
        alias=project, app_id=app_id, branch_id=branch_id, limit=limit
    )


@router.post("/{project}/{app_id}/writable-tables", summary="Add data app writable tables")
def writable_tables_add(
    project: str,
    app_id: str,
    body: WritableTablesChange,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Add writable tables to a data app. Mirrors `kbagent data-app writable-tables-add`."""
    return registry.data_app.add_writable_tables(
        alias=project,
        app_id=app_id,
        table_ids=body.tables,
        branch_id=body.branch_id,
        dry_run=body.dry_run,
    )


@router.post(
    "/{project}/{app_id}/writable-tables/remove", summary="Remove data app writable tables"
)
def writable_tables_remove(
    project: str,
    app_id: str,
    body: WritableTablesChange,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Remove writable tables from a data app. Mirrors `kbagent data-app writable-tables-remove`."""
    return registry.data_app.remove_writable_tables(
        alias=project,
        app_id=app_id,
        table_ids=body.tables,
        branch_id=body.branch_id,
        dry_run=body.dry_run,
    )


@router.get("/{project}/{app_id}/git-repo", summary="Get a data app's git repository")
def git_repo(
    project: str, app_id: str, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Show clone URLs of the app's configured git repo. Mirrors `kbagent data-app git-repo`.

    Returns 409 until the app has been deployed at least once (the git block is
    synced from the Storage config into the Data Science app record at deploy
    time).
    """
    return registry.data_app_git.get_data_app_git_repo(alias=project, app_id=app_id)


@router.get("/{project}/{app_id}/git-repo/credentials", summary="List managed git credentials")
def git_credentials(
    project: str, app_id: str, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """List credentials of the app's MANAGED git repo. Mirrors `kbagent data-app git-credentials`.

    The credential secret is never returned here; needs an admin storage token.
    """
    return registry.data_app_git.list_data_app_git_credentials(alias=project, app_id=app_id)


@router.post("/{project}/{app_id}/git-repo/credentials", summary="Create a managed git credential")
def git_credentials_create(
    project: str,
    app_id: str,
    body: GitCredentialCreate,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Mint a git credential for the app's MANAGED git repo.

    Mirrors `kbagent data-app git-credentials-create`. For ``type=http_token``
    the response carries a one-time ``secret``. Needs an admin storage token;
    external repos return 409.
    """
    return registry.data_app_git.create_data_app_git_credential(
        alias=project,
        app_id=app_id,
        type_=body.type,
        permissions=body.permissions,
        public_key=body.public_key,
        name=body.name,
    )


@router.patch("/{project}/{app_id}/git-auth", summary="Switch a data app to organization git auth")
def git_auth_set(
    project: str,
    app_id: str,
    body: GitAuthSet,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Set ``authType: organization`` and drop the stored git credentials in one write.

    Mirrors `kbagent data-app git-auth-set`. Never deploys; run the deploy
    route afterwards.
    """
    return registry.data_app_git.set_data_app_git_auth(
        alias=project,
        app_id=app_id,
        git_auth=body.git_auth,
        git_repo=body.git_repo,
        git_branch=body.git_branch,
        branch_id=body.branch_id,
        dry_run=body.dry_run,
    )


@router.post("/{project}/{app_id}/git-repo/change", summary="Change a data app's git repository")
def git_repo_change(
    project: str,
    app_id: str,
    body: GitRepoChange,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Switch the app between a managed and an external git repository.

    Mirrors `kbagent data-app git-change` (without `--deploy`). Never copies
    code and never deploys; needs an admin storage token. `dry_run` returns
    the request with secrets masked.
    """
    return registry.data_app_git.change_data_app_git_repository(
        alias=project,
        app_id=app_id,
        target=body.target,
        repository=body.repository,
        branch=body.branch,
        entrypoint=body.entrypoint,
        auth_type=body.auth_type,
        username=body.username,
        password=body.password,
        ssh_key=body.ssh_key,
        dry_run=body.dry_run,
    )


@router.get("/{project}/{app_id}/runs", summary="List a data app's deployment attempts")
def runs(
    project: str,
    app_id: str,
    limit: int = 5,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """List recent deployment attempts (runs) with failure reasons.

    Mirrors `kbagent data-app runs`. Each run carries `failure_reason` +
    `startup_logs`, including setup-phase failures (e.g. a git-clone error) that
    produce no container logs; works on never-started / failed apps where the
    logs endpoint returns HTTP 400.
    """
    return registry.data_app.list_app_runs(project, app_id, limit=limit)
