"""Git-repository introspection + managed-repo credential management for data apps.

Split out of ``data_app_service.py`` to respect the file-size budget
(CONTRIBUTING.md "File-size budgets"): the lifecycle service was already over
its hard ceiling, so this distinct concern (the sandboxes-service
``/apps/{id}/git-repo/*`` surface) lives in its own service.

See :class:`~keboola_agent_cli.data_science_client.DataScienceClient` for the
response-shape gotchas. Three functional groups:

* Repo introspection (git-repo) -- works for any configured repo (managed or
  external); needs only the project storage token. Returns 409 until the app has
  been deployed at least once (the git block is synced from the Storage config
  into the Data Science app record at deploy time).
* Credential management (credentials GET + POST) -- only for a *managed* git
  repo (``app.managedGitRepoId`` set); apps created via
  ``data-app create --git-repo <url>`` are external, so these return 409. Needs
  an admin storage token.
* Repository switch (``git-change``) -- managed <-> external through sandboxes-service
  ``POST /apps/{id}/git-repo/change`` (see ``_data_app_git_change``).
* Git auth switch (``git-auth-set``) -- moves an *external* repo to organization
  auth through the same ``git-repo/change`` request (see ``_data_app_git_source``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ..data_science_client import DataScienceClient
from ..effective_branch import BranchSource, record_branch
from ..errors import ErrorCode, KeboolaApiError
from ._data_app_bodies import (
    DATA_APP_COMPONENT_ID,
    _coerce_config_dict,
    _redact_git_block,
)
from ._data_app_git_change import (
    build_change_body,
    change_result,
    deploy_command,
    dry_run_result,
    managed_deletion_warning,
    map_change_error,
)
from ._data_app_git_check import (
    branch_not_found_blocker,
    build_check_result,
    collect_secrets,
    drafts_unknown_blocker,
    empty_target_and_source_blocker,
    map_git_check_blocker,
    open_drafts_blocker,
    scrub_api_error,
    validate_app_for_check,
    validate_git_check_args,
)
from ._data_app_git_source import (
    GIT_AUTH_ORGANIZATION,
    VALID_GIT_AUTH_TYPES,
    GitAuthSwitch,
    describe_git_auth,
    plan_organization_switch,
)
from ._data_app_password import app_branch_id
from .base import (
    BaseService,
    ClientFactory,
    find_default_branch_id,
    make_session_aware_client_factory,
)

DataScienceClientFactory = Any  # Callable[[str, str], DataScienceClient]
logger = logging.getLogger(__name__)


class DataAppGitService(BaseService):
    """Service for the data-app git-repo endpoints (sandboxes-service)."""

    def __init__(
        self,
        config_store: Any,
        client_factory: ClientFactory | None = None,
        ds_client_factory: DataScienceClientFactory | None = None,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
        self._ds_client_factory = ds_client_factory or make_session_aware_client_factory(
            config_store, DataScienceClient
        )

    def get_data_app_git_repo(self, alias: str, app_id: str) -> dict[str, Any]:
        """Return the clone URLs of a data app's configured git repository."""
        projects = self.resolve_projects([alias])
        project = projects[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        try:
            repo = ds_client.get_git_repo(app_id)
        finally:
            ds_client.close()
        return {
            "project_alias": alias,
            "app_id": str(app_id),
            "ssh_url": repo.get("sshUrl"),
            "https_url": repo.get("httpsUrl"),
            "is_managed_git_repo": bool(repo.get("isManagedGitRepo", False)),
        }

    def list_data_app_git_credentials(self, alias: str, app_id: str) -> dict[str, Any]:
        """List the credentials of a data app's MANAGED git repository.

        The ``secret`` is never returned by this endpoint. A 409 from the
        server (no managed git repo) propagates as a ``KeboolaApiError`` the
        command layer maps to a non-zero exit.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        try:
            payload = ds_client.list_git_credentials(app_id)
        finally:
            ds_client.close()
        raw = payload.get("credentials", []) if isinstance(payload, dict) else []
        credentials = [self._normalize_git_credential(c) for c in raw if isinstance(c, dict)]
        return {
            "project_alias": alias,
            "app_id": str(app_id),
            "credentials": credentials,
            "count": len(credentials),
        }

    def create_data_app_git_credential(
        self,
        *,
        alias: str,
        app_id: str,
        type_: str,
        permissions: str,
        public_key: str | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Create a credential for a data app's MANAGED git repository.

        Validates the ``type_`` / ``public_key`` combination locally (the same
        mutex the command layer enforces with a clean exit-2) so the
        ``kbagent serve`` route does not round-trip a bare 400. The one-time
        ``secret`` is returned only for ``http_token``. A 409 (no managed git
        repo) propagates as a ``KeboolaApiError``.
        """
        if type_ not in ("ssh_key", "http_token"):
            raise KeboolaApiError(
                message=("git credential 'type' must be 'ssh_key' or 'http_token'."),
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
                retryable=False,
            )
        if permissions not in ("readOnly", "readWrite"):
            raise KeboolaApiError(
                message=("git credential 'permissions' must be 'readOnly' or 'readWrite'."),
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
                retryable=False,
            )
        if type_ == "ssh_key" and not public_key:
            raise KeboolaApiError(
                message="git credential type 'ssh_key' requires a public key.",
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
                retryable=False,
            )
        if type_ == "http_token" and public_key:
            raise KeboolaApiError(
                message=("git credential type 'http_token' must not carry a public key."),
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
                retryable=False,
            )
        projects = self.resolve_projects([alias])
        project = projects[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        try:
            created = ds_client.create_git_credential(
                app_id,
                type_=type_,
                permissions=permissions,
                public_key=public_key,
                name=name,
            )
        finally:
            ds_client.close()
        credential = self._normalize_git_credential(created)
        secret = created.get("secret") if isinstance(created, dict) else None
        if secret:
            # Keep the one-time secret on the normalized credential so the
            # command layer can surface it; it is never retrievable again.
            credential["secret"] = secret
        message = f"Created {type_} credential for data app {app_id} in '{alias}'." + (
            " The one-time secret is shown below and cannot be retrieved again." if secret else ""
        )
        return {
            "project_alias": alias,
            "app_id": str(app_id),
            "credential": credential,
            "message": message,
        }

    def change_data_app_git_repository(
        self,
        *,
        alias: str,
        app_id: str,
        target: str,
        repository: str | None = None,
        branch: str | None = None,
        entrypoint: str | None = None,
        auth_type: str | None = None,
        username: str | None = None,
        password: str | None = None,
        ssh_key: str | None = None,
        dry_run: bool = False,
        confirm: Callable[[bool, int | None], None] | None = None,
    ) -> dict[str, Any]:
        """Switch a data app between a Keboola-managed and an external Git repository.

        Omitted ``branch`` / ``entrypoint`` / auth keep the stored value. The
        service checks that the target is readable, writes the configuration and
        revokes credentials of a managed repository the app left; it never
        copies code and never deploys. ``status`` is ``unchanged`` on a 204.
        Secrets go to the service only and are not part of the result. The app
        is read first: ``confirm`` is told whether it leaves a managed repository
        and which dev branch it is configured in (``None`` is production),
        and ``dry_run`` returns the request with secrets masked and changes nothing.
        """
        body = build_change_body(
            target=target,
            repository=repository,
            branch=branch,
            entrypoint=entrypoint,
            auth_type=auth_type,
            username=username,
            password=password,
            ssh_key=ssh_key,
        )
        project = self.resolve_projects([alias])[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        try:
            app = ds_client.get_app(str(app_id))
            app_branch = app_branch_id(app)
            with self._client_factory(project.stack_url, project.token) as storage_client:
                dev_branch = self._record_app_branch(alias, storage_client, app_branch)
            leaves_managed = target == "external" and bool(app.get("hasManagedGitRepo"))
            warnings = [managed_deletion_warning()] if leaves_managed else []
            if dry_run:
                return dry_run_result(alias, str(app_id), body, warnings)
            if confirm is not None:
                confirm(leaves_managed, dev_branch)
            try:
                raw = ds_client.change_git_repo(str(app_id), body)
            except KeboolaApiError as exc:
                raise map_change_error(exc, warnings=warnings) from None
        finally:
            ds_client.close()
        return change_result(alias, str(app_id), raw, warnings)

    def check_data_app_git_repository(
        self,
        *,
        alias: str,
        target: str,
        app_id: str | None = None,
        repository: str | None = None,
        branch: str | None = None,
        auth_type: str | None = None,
        username: str | None = None,
        password: str | None = None,
        ssh_key: str | None = None,
    ) -> dict[str, Any]:
        """Read-only pre-check of whether ``data-app git-change`` would be accepted.

        Changes nothing. Reports every blocker at once (open or unreadable drafts,
        non-admin token, missing GitHub connection or App coverage, unsupported
        host, unreachable repository, missing branch). For a python-js app in a
        Keboola-managed repository with ``target="external"``, also reports
        ``source_repository_empty`` and blocks an empty target when the managed
        source has no branch either (never set for Streamlit apps; an unreadable
        source never blocks the switch). Secrets are sent once to
        ``POST /git/repository`` and scrubbed from any message.
        """
        auth = validate_git_check_args(
            target=target,
            app_id=app_id,
            repository=repository,
            auth_type=auth_type,
            username=username,
            password=password,
            ssh_key=ssh_key,
        )
        project = self.resolve_projects([alias])[alias]
        blockers: list[dict[str, str]] = []
        branches: list[str] = []
        repository_empty: bool | None = None
        source_repository_empty: bool | None = None
        app: dict[str, Any] | None = None
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        try:
            if app_id is not None:
                app = ds_client.get_app(str(app_id))
                validate_app_for_check(app, str(app_id))
                app_branch = app_branch_id(app)
                if app_branch is not None:
                    with self._client_factory(project.stack_url, project.token) as storage_client:
                        self._record_app_branch(alias, storage_client, app_branch)
                else:
                    record_branch(self._config_store, alias, None, "data_app", fixed=True)
                if not (target == "managed" and bool(app.get("hasManagedGitRepo"))):
                    try:
                        drafts: list[dict[str, Any]] | None = ds_client.list_drafts(str(app_id))
                    except Exception:
                        logger.exception("Failed to list drafts of data app %s", app_id)
                        drafts = None
                    if drafts:
                        blockers.append(open_drafts_blocker(drafts))
                    elif drafts is None:
                        blockers.append(drafts_unknown_blocker())

            if (
                target == "external"
                and app_id is not None
                and app is not None
                and app.get("type") == "python-js"
                and app.get("hasManagedGitRepo") is True
            ):
                try:
                    source_repository_empty = not ds_client.list_app_git_branches(str(app_id))
                except Exception:
                    logger.warning(
                        "Could not read the branches of the managed repository of data app %s",
                        app_id,
                        exc_info=True,
                    )

            if target == "external":
                assert repository is not None
                assert auth is not None
                secrets = collect_secrets(password, ssh_key)
                try:
                    branches = ds_client.check_git_repository(repository, branch=branch, auth=auth)
                except KeboolaApiError as exc:
                    blocker = map_git_check_blocker(exc, repository=repository, secrets=secrets)
                    if blocker is None:
                        raise scrub_api_error(exc, secrets) from None
                    blockers.append(blocker)
                else:
                    repository_empty = not branches
                    if repository_empty and source_repository_empty:
                        blockers.append(empty_target_and_source_blocker())
                    elif not repository_empty and branch and branch not in branches:
                        blockers.append(branch_not_found_blocker(branch, branches))
        finally:
            ds_client.close()

        return build_check_result(
            alias=alias,
            app_id=app_id,
            target=target,
            repository=repository,
            blockers=blockers,
            repository_empty=repository_empty,
            source_repository_empty=source_repository_empty,
            branches=branches,
        )

    def _record_app_branch(
        self,
        alias: str,
        storage_client: Any,
        app_branch: int | None,
        requested: int | None = None,
    ) -> int | None:
        """Report the app's branch and return it, or ``None`` for production.

        The app record names the default branch by its ID too.
        """
        source: BranchSource = "explicit" if requested == app_branch else "data_app"
        if app_branch is not None:
            try:
                if app_branch == find_default_branch_id(storage_client.list_dev_branches()):
                    source = "production"
            except KeboolaApiError:
                pass
        record_branch(self._config_store, alias, app_branch, source, fixed=True)
        return None if source == "production" else app_branch

    def set_data_app_git_auth(
        self,
        *,
        alias: str,
        app_id: str,
        git_auth: str,
        git_repo: str | None = None,
        git_branch: str | None = None,
        branch_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Switch an external-repo data app to organization GitHub auth.

        Reads the stored git block from the app's own branch (a ``branch_id``
        that names another branch is refused) and sends the same repository with
        ``auth.type: organization`` to ``POST git-repo/change``; the service
        drops the stored credentials in its own write. An app already on
        organization auth with the same repo and branch, or a 204, is
        ``status: unchanged``. Never deploys: the running container keeps the
        old config until ``data-app deploy``.
        """
        if git_auth not in VALID_GIT_AUTH_TYPES:
            raise KeboolaApiError(
                message=(
                    f"Invalid --git-auth '{git_auth}'. Valid values: "
                    f"{', '.join(VALID_GIT_AUTH_TYPES)}."
                ),
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
                retryable=False,
            )
        project = self.resolve_projects([alias])[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        storage_client = self._client_factory(project.stack_url, project.token)
        try:
            config_id, envelope = self._load_external_app_config(
                alias, ds_client, storage_client, str(app_id), branch_id
            )
            body = _coerce_config_dict(envelope.get("configuration"))
            switch = plan_organization_switch(body, repo=git_repo, branch=git_branch)
            result = self._git_auth_result(alias, str(app_id), config_id, switch)
            if not switch.changed:
                return result | {"status": "unchanged", "deploy_required": False}
            request = build_change_body(
                target="external",
                repository=str(switch.after["repository"]),
                branch=git_branch,
                entrypoint=None,
                auth_type=GIT_AUTH_ORGANIZATION,
                username=None,
                password=None,
                ssh_key=None,
            )
            if dry_run:
                return result | {
                    "status": "dry_run",
                    "dry_run": True,
                    "request": request,
                    "message": "Dry run -- nothing was sent. This is the git-repo/change request.",
                }
            try:
                raw = ds_client.change_git_repo(str(app_id), request)
            except KeboolaApiError as exc:
                raise map_change_error(exc, command="git-auth-set") from None
        finally:
            ds_client.close()
            storage_client.close()
        if raw is None:
            return result | {
                "status": "unchanged",
                "deploy_required": False,
                "message": "Nothing changed: the app already uses this Git repository setting.",
            }
        return result | {
            "status": "switched",
            "config_version_before": str(envelope.get("version", "") or ""),
            "config_version_after": str(raw.get("configVersion", "") or ""),
            "next_step": deploy_command(
                alias, str(app_id), str(raw.get("configVersion", "") or "")
            ),
        }

    def _load_external_app_config(
        self,
        alias: str,
        ds_client: Any,
        storage_client: Any,
        app_id: str,
        branch_id: int | None,
    ) -> tuple[str, dict[str, Any]]:
        """Return ``(config_id, storage_envelope)`` of an app that clones an external repo."""
        app = ds_client.get_app(app_id)
        app_branch = app_branch_id(app)
        self._refuse_other_branch(storage_client, app_id, app_branch, branch_id)
        self._record_app_branch(alias, storage_client, app_branch, branch_id)
        self._refuse_organization_auth_for(app, app_id)
        config_id = str(app.get("configId") or "")
        if not config_id:
            raise KeboolaApiError(
                message=f"Data app {app_id} has no associated configId",
                status_code=500,
                error_code=ErrorCode.API_ERROR,
                retryable=False,
            )
        envelope = storage_client.get_config_detail(
            DATA_APP_COMPONENT_ID, config_id, branch_id=app_branch
        )
        return config_id, envelope if isinstance(envelope, dict) else {}

    @staticmethod
    def _refuse_other_branch(
        storage_client: Any, app_id: str, app_branch: int | None, requested: int | None
    ) -> None:
        """The service writes only the app's own branch, whatever the caller names.

        ``requested`` 0 is production, and so is the ID of the default branch.
        """
        if requested is None or requested == app_branch:
            return
        if requested == 0 or app_branch is None:
            default_id = find_default_branch_id(storage_client.list_dev_branches())
            production = (None, default_id)
            if app_branch in production and (requested == 0 or requested == default_id):
                return
        where = "the production branch" if app_branch is None else f"branch {app_branch}"
        raise KeboolaApiError(
            message=(
                f"Data app {app_id} is configured in {where}, not in branch {requested}. "
                "The change always writes the app's own branch: omit --branch."
            ),
            status_code=0,
            error_code=ErrorCode.VALIDATION_ERROR,
            retryable=False,
        )

    @staticmethod
    def _refuse_organization_auth_for(app: dict[str, Any], app_id: str) -> None:
        """Refuse an app the backend would not deploy with organization auth.

        Checked before any write: switching such an app would remove its working
        credential and leave a config the next deploy rejects.
        """
        if app.get("hasManagedGitRepo"):
            reason = (
                "uses a Keboola-managed git repository; organization GitHub auth "
                "applies only to an external GitHub repo. To move the app to an "
                "external repository, use `kbagent data-app git-change --git-repo URL "
                "--git-auth organization`."
            )
        elif app.get("mode") == "dev":
            reason = (
                "runs in dev mode, and the platform does not support organization "
                "GitHub auth in dev mode. Its credentials are left unchanged."
            )
        else:
            return
        raise KeboolaApiError(
            message=f"Data app {app_id} {reason}",
            status_code=0,
            error_code=ErrorCode.VALIDATION_ERROR,
            retryable=False,
        )

    @staticmethod
    def _git_auth_result(
        alias: str, app_id: str, config_id: str, switch: GitAuthSwitch
    ) -> dict[str, Any]:
        next_step = f"kbagent data-app deploy --project {alias} --app-id {app_id} --wait"
        return {
            "project_alias": alias,
            "app_id": app_id,
            "config_id": config_id,
            "git_auth_before": describe_git_auth(switch.before),
            "git_auth": describe_git_auth(switch.after),
            "removed_credentials": switch.removed_credentials,
            "git": _redact_git_block(switch.after),
            "deploy_required": True,
            "next_step": next_step,
            "message": (
                "No change: the app already clones through organization GitHub auth."
                if not switch.changed
                else "Git auth set to organization; the stored credentials are removed. "
                "The running container keeps the old config until you redeploy."
            ),
        }

    @staticmethod
    def _normalize_git_credential(raw: dict[str, Any]) -> dict[str, Any]:
        """Translate a sandboxes-service credential record to snake_case.

        Deliberately omits ``secret`` -- callers that need the one-time secret
        read it from the raw create response, never from this map.
        """
        return {
            "id": raw.get("id", ""),
            "type": raw.get("type", ""),
            "name": raw.get("name", ""),
            "permissions": raw.get("permissions", ""),
            "owner_admin_id": raw.get("ownerAdminId", ""),
            "created_at": raw.get("createdAt", ""),
        }
