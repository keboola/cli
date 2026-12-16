"""Service-layer tests for DataAppService.

Covers: input validation, the §9 redeploy contract, cleanup-in-finally,
the §8 pitfall #1 (transient stopped during initial deploy), encryption
round-trip, and password retrieval (auth gating, null password, UI URL).

The tests speak to a fully-mocked Data Science + Storage + Encryption
stack -- they verify orchestration, not HTTP shapes (those live in
test_data_science_client.py / test_e2e.py).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest

from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services._data_app_bodies import (
    _build_public_auth_block,
    _build_simple_auth_block,
)
from keboola_agent_cli.services.data_app_service import (
    DataAppService,
    _redact_git_block,
    _redact_storage_config,
    _secret_fingerprint,
)

TEST_TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_store(tmp_path: Path) -> ConfigStore:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    store = ConfigStore(config_dir=config_dir)
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TEST_TOKEN,
            project_name="prod",
            project_id=5725,
        ),
    )
    return store


def _make_service(
    store: ConfigStore,
    *,
    ds_mock: MagicMock | None = None,
    storage_mock: MagicMock | None = None,
    encrypt_mock: MagicMock | None = None,
) -> tuple[DataAppService, MagicMock, MagicMock, MagicMock]:
    if ds_mock is None:
        ds_mock = MagicMock()
        # No run history: a never-deployed app (a bare MagicMock would be truthy).
        ds_mock.list_app_runs.return_value = []
        ds_mock.create_deployment.return_value = {"id": "dep-1"}
    storage_mock = storage_mock or MagicMock()
    if encrypt_mock is None:
        encrypt_mock = MagicMock()
        encrypt_mock.encrypt.return_value = {"#password": "KBC::ProjectSecureGKMS::ciphertext-prod"}

    service = DataAppService(
        config_store=store,
        client_factory=lambda url, token: storage_mock,
        ds_client_factory=lambda url, token: ds_mock,
        encrypt_service=encrypt_mock,
    )
    return service, ds_mock, storage_mock, encrypt_mock


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestDataAppCreateValidation:
    """The service is the single source of truth for input shape."""

    def _create(self, service: DataAppService, **overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "alias": "prod",
            "name": "My App",
            "description": "",
            "slug": "my-app",
            "git_repo": "https://github.com/o/r",
            "git_public": False,
            "git_username": "user",
            "git_pat_plaintext": "ghp_xxxxxxxxxxxxxxxxxxxx",
            "auth": "password",
            "size": "tiny",
            "auto_suspend_after_seconds": 900,
            "type_": "python-js",
            "deploy": False,
            "wait": False,
            "dry_run": True,
        }
        kwargs.update(overrides)
        return service.create_data_app(**kwargs)

    def test_invalid_size(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, size="huge")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_invalid_type(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, type_="rust")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_invalid_auth(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, auth="oauth")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_invalid_slug(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, slug="UPPER")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_public_repo_rejects_credentials(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                git_public=True,
                git_username="user",
                git_pat_plaintext="x",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_private_repo_requires_username(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, git_username=None)
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_private_repo_requires_pat(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, git_pat_plaintext=None)
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_pat_modes_mutually_exclusive(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                git_pat_plaintext="ghp_x",
                git_pat_encrypted="KBC::ProjectSecureGKMS::abc",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_pre_encrypted_must_be_project_scoped(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                git_pat_plaintext=None,
                git_pat_encrypted="KBC::Encrypted::not-project-scoped",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_pre_encrypted_loose_project_prefix_rejected(self, tmp_path: Path) -> None:
        """A bare 'KBC::Project' prefix is no longer enough — validator now
        requires a known full prefix (Secure / SecureGKMS / SecureKMS)."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                git_pat_plaintext=None,
                git_pat_encrypted="KBC::ProjectAttacker::xyz",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_oversize_name_rejected(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, name="A" * 1000)
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_control_char_in_name_rejected(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, name="bad\x00name")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_control_char_in_git_username_rejected(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, git_username="user\nname")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_description_allows_markdown_newlines(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        result = self._create(service, description="line one\nline two\n\ttabbed")
        assert result["dry_run"] is True

    def test_managed_repo_rejects_external_url(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                use_managed_git_repo=True,
                git_repo="https://github.com/o/r",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_managed_repo_rejects_git_public(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                use_managed_git_repo=True,
                git_repo="",
                git_public=True,
                git_username=None,
                git_pat_plaintext=None,
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_managed_repo_rejects_credentials(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                use_managed_git_repo=True,
                git_repo="",
                git_username="user",
                git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_description_rejects_nul_byte(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, description="oops\x00")
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_git_repo_rejects_file_scheme(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, git_repo="file:///etc/passwd")
        assert excinfo.value.error_code == ErrorCode.DATA_APP_INVALID_GIT

    def test_git_repo_rejects_bare_ssh_syntax(self, tmp_path: Path) -> None:
        """``git@github.com:org/repo`` style. Some clients accept this but
        the data-app runner does not -- reject upfront."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(service, git_repo="git@github.com:org/repo")
        assert excinfo.value.error_code == ErrorCode.DATA_APP_INVALID_GIT

    def test_git_pat_plaintext_starting_with_kbc_rejected(self, tmp_path: Path) -> None:
        """A plaintext PAT that already looks like a ciphertext is almost
        certainly someone pasting an encrypted value into the wrong flag.
        Reject upfront so EncryptService's KBC:: short-circuit cannot
        ferry a stale ciphertext into Storage."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            self._create(
                service,
                git_pat_plaintext="KBC::ProjectSecureGKMS::accidentally-pasted",
            )
        assert excinfo.value.error_code == ErrorCode.DATA_APP_INVALID_GIT


# ---------------------------------------------------------------------------
# Create flow
# ---------------------------------------------------------------------------


class TestDataAppCreateAuthBlock:
    """The authorization block written into the Storage config must match the
    canonical shapes the platform's app-proxy expects.

    Source of truth: the public backend validator at
    keboola/job-queue-job-configuration
    ``src/JobDefinition/Configuration/Authorization/AppProxyDefinition.php``
    (when ``auth_required=false``, ``auth`` MUST NOT be set). The private
    keboola/ui repo's
    ``apps/kbc-ui/src/scripts/modules/data-apps/constants.ts``
    corroborates: it exports this exact shape as
    ``noneProxyAuthorization``.
    """

    PASSWORD_BLOCK: ClassVar[dict[str, Any]] = {
        "app_proxy": {
            "auth_providers": [{"id": "simpleAuth", "type": "password"}],
            "auth_rules": [
                {
                    "type": "pathPrefix",
                    "value": "/",
                    "auth_required": True,
                    "auth": ["simpleAuth"],
                }
            ],
        },
    }
    PUBLIC_BLOCK: ClassVar[dict[str, Any]] = {
        "app_proxy": {
            "auth_providers": [],
            "auth_rules": [{"type": "pathPrefix", "value": "/", "auth_required": False}],
        },
    }

    def _create_kwargs(self, **overrides: Any) -> dict[str, Any]:
        return {
            "alias": "prod",
            "name": "Public App",
            "description": "",
            "slug": "public-app",
            "git_repo": "https://github.com/o/r",
            "git_public": True,
            "auth": "public",
            "size": "tiny",
            "auto_suspend_after_seconds": 900,
            "type_": "python-js",
            "deploy": False,
            "wait": False,
            **overrides,
        }

    def test_auth_public_writes_canonical_none_block(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _ = _make_service(store)
        ds_mock.create_app.return_value = {"id": "10", "configId": "01CFG"}
        storage_mock.update_config.return_value = {"version": "2"}

        service.create_data_app(**self._create_kwargs(auth="public"))

        # Step 1 -- POST /apps shell config: authorization should be the
        # public block (no longer absent as in v0.27.0).
        post_call = ds_mock.create_app.call_args
        post_config = post_call.kwargs["config"]
        assert post_config["authorization"] == self.PUBLIC_BLOCK

        # Step 4 -- PUT Storage config: same public block.
        put_call = storage_mock.update_config.call_args
        put_body = put_call.kwargs["configuration"]
        assert put_body["authorization"] == self.PUBLIC_BLOCK

    def test_auth_password_unchanged(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _ = _make_service(store)
        ds_mock.create_app.return_value = {"id": "10", "configId": "01CFG"}
        storage_mock.update_config.return_value = {"version": "2"}

        service.create_data_app(
            **self._create_kwargs(
                auth="password",
                git_public=False,
                git_username="user",
                git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
            )
        )

        post_call = ds_mock.create_app.call_args
        assert post_call.kwargs["config"]["authorization"] == self.PASSWORD_BLOCK
        put_call = storage_mock.update_config.call_args
        assert put_call.kwargs["configuration"]["authorization"] == self.PASSWORD_BLOCK

    def test_dry_run_renders_public_block(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        result = service.create_data_app(**self._create_kwargs(auth="public", dry_run=True))
        post = result["requests"]["post_apps"]
        put = result["requests"]["put_storage_config"]
        assert post["config"]["authorization"] == self.PUBLIC_BLOCK
        assert put["authorization"] == self.PUBLIC_BLOCK

    def test_dry_run_branch_0_is_production(self, tmp_path: Path) -> None:
        """`--branch 0` renders branchId null, like production (CLI-43)."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        result = service.create_data_app(**self._create_kwargs(dry_run=True, branch_id=0))
        assert result["requests"]["post_apps"]["branchId"] is None

    def test_dry_run_dev_branch_renders_branch_id_string(self, tmp_path: Path) -> None:
        """The dry-run body matches the real request: a dev branch id is a string."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        result = service.create_data_app(**self._create_kwargs(dry_run=True, branch_id=12345))
        assert result["requests"]["post_apps"]["branchId"] == "12345"

    def test_invalid_auth_value_rejected(self, tmp_path: Path) -> None:
        # Use a clearly-invalid sentinel (NOT a future-supported provider
        # like 'oidc' / 'github' / 'gitlab' / 'jumpcloud') so this test
        # stays valid when those modes are added in a follow-up PR.
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as exc:
            service.create_data_app(**self._create_kwargs(auth="banana", dry_run=True))
        assert exc.value.error_code == ErrorCode.VALIDATION_ERROR


class TestDataAppCreate:
    def test_dry_run_makes_no_calls(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        result = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=True,
            wait=False,
            dry_run=True,
        )
        assert result["dry_run"] is True
        assert "post_apps" in result["requests"]
        assert "put_storage_config" in result["requests"]
        assert result["requests"]["post_deployments"] == {"configVersion": "<latest after PUT>"}
        ds_mock.assert_not_called()
        storage_mock.assert_not_called()
        encrypt_mock.encrypt.assert_not_called()

    def test_workspace_enabled_by_default(self, tmp_path: Path) -> None:
        """Storage access needs ``runtime.workspace.enabled: true``.

        Without it the app deploys, reports ``state=running`` and passes its
        health probe while ``WORKSPACE_ID`` / ``QUERY_SERVICE_URL`` are never
        injected -- a dead data path with no error surfaced anywhere but the
        container log. Default it on so the safe shape is the shape you get.
        """
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "1", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}

        result = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )

        body = storage_mock.update_config.call_args.kwargs["configuration"]
        assert body["runtime"]["workspace"] == {"enabled": True}
        # The workspace block is a SIBLING of backend, not a replacement.
        assert body["runtime"]["backend"]["size"] == "tiny"
        assert result["workspace"] is True

    def test_no_workspace_omits_the_block(self, tmp_path: Path) -> None:
        """``--no-workspace`` writes the pre-0.87.0 shape: backend only."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "1", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}

        result = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            workspace=False,
            deploy=False,
            wait=False,
            dry_run=False,
        )

        body = storage_mock.update_config.call_args.kwargs["configuration"]
        assert body["runtime"] == {"backend": {"size": "tiny"}}
        assert "workspace" not in body["runtime"]
        assert result["workspace"] is False

    def test_workspace_shows_in_dry_run_put_body(self, tmp_path: Path) -> None:
        """The dry-run preview must not lie about what the PUT will carry."""
        store = _make_store(tmp_path)
        service, _ds, _storage, _enc = _make_service(store)

        enabled = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=True,
            dry_run=True,
        )
        assert enabled["requests"]["put_storage_config"]["runtime"]["workspace"] == {
            "enabled": True
        }
        assert enabled["workspace"] is True

        disabled = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            workspace=False,
            deploy=True,
            dry_run=True,
        )
        assert "workspace" not in disabled["requests"]["put_storage_config"]["runtime"]
        assert disabled["workspace"] is False

    def test_happy_path_private_repo(self, tmp_path: Path) -> None:
        """Verifies POST -> encrypt -> PUT -> PATCH order and arguments."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)

        ds_mock.create_app.return_value = {
            "id": "43661269",
            "configId": "01kqj88t0vktxe0vfhk6ps5kzs",
            "state": "notDeployed",
            "url": "https://my-app-43661269.hub.us-east4.gcp.keboola.com",
        }
        storage_mock.update_config.return_value = {"version": "3"}

        result = service.create_data_app(
            alias="prod",
            name="My App",
            description="long form",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_branch="main",
            git_public=False,
            git_username="user",
            git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
            auth="password",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=True,
            wait=False,
            dry_run=False,
        )

        # 1. Shell created
        ds_mock.create_app.assert_called_once()
        create_kwargs = ds_mock.create_app.call_args.kwargs
        assert create_kwargs["type_"] == "python-js"
        assert create_kwargs["name"] == "My App"
        assert create_kwargs["description"] == ""  # description goes to Storage

        # 2. PAT encrypted under target project's KMS
        encrypt_mock.encrypt.assert_called_once_with(
            alias="prod",
            component_id="keboola.data-apps",
            input_data={"#password": "ghp_xxxxxxxxxxxxxxxxxxxx"},
        )

        # 3. Storage config written with parameters.id back-pointer
        storage_mock.update_config.assert_called_once()
        put_kwargs = storage_mock.update_config.call_args.kwargs
        body = put_kwargs["configuration"]
        assert body["parameters"]["id"] == "43661269"
        assert body["parameters"]["dataApp"]["slug"] == "my-app"
        assert body["parameters"]["dataApp"]["git"]["#password"].startswith("KBC::Project")
        assert body["parameters"]["dataApp"]["git"]["private"] is True
        assert body["runtime"]["backend"]["size"] == "tiny"
        assert "authorization" in body  # simpleAuth on by default

        # 4. A deployment pins the version step 3 wrote
        ds_mock.create_deployment.assert_called_once_with("43661269", config_version="3")
        assert result["deployment_id"] == "dep-1"

        assert result["app_id"] == "43661269"
        assert result["config_id"] == "01kqj88t0vktxe0vfhk6ps5kzs"
        assert result["url"].endswith("hub.us-east4.gcp.keboola.com")
        # Encrypted PAT is redacted in the returned dict for human display.
        assert result["git"]["#password"] == "<encrypted>"

    def test_no_deploy_skips_the_deployment(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "1", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}

        service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )
        ds_mock.create_deployment.assert_not_called()

    def test_managed_repo_happy_path(self, tmp_path: Path) -> None:
        """Managed repo: useManagedGitRepo on POST, NO git block in PUT,
        no encryption, deploy forced off even when caller asks for it."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {
            "id": "43676897",
            "configId": "01kvj0rwjr3g6tf10nc0xcvyyg",
            "hasManagedGitRepo": True,
        }
        storage_mock.update_config.return_value = {"version": "4"}

        result = service.create_data_app(
            alias="prod",
            name="Managed App",
            description="long form",
            slug="managed-app",
            git_repo="",
            git_public=False,
            git_username=None,
            git_pat_plaintext=None,
            use_managed_git_repo=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=True,  # caller asks to deploy; managed must force it off
            wait=True,
            dry_run=False,
        )

        # 1. POST /apps carries the managed flag.
        create_kwargs = ds_mock.create_app.call_args.kwargs
        assert create_kwargs["use_managed_git_repo"] is True

        # 2. No PAT encryption for a managed repo.
        encrypt_mock.encrypt.assert_not_called()

        # 3. Storage config omits parameters.dataApp.git entirely.
        body = storage_mock.update_config.call_args.kwargs["configuration"]
        assert body["parameters"]["dataApp"]["slug"] == "managed-app"
        assert "git" not in body["parameters"]["dataApp"]

        # 4. Deploy is forced off -- empty repo has nothing to run yet.
        ds_mock.create_deployment.assert_not_called()

        assert result["use_managed_git_repo"] is True
        assert result["deployed"] is False
        assert result["git"] == {}

    def test_managed_repo_dry_run(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        result = service.create_data_app(
            alias="prod",
            name="Managed App",
            description="",
            slug="managed-app",
            git_repo="",
            git_public=False,
            git_username=None,
            git_pat_plaintext=None,
            use_managed_git_repo=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=True,
            wait=False,
            dry_run=True,
        )
        assert result["dry_run"] is True
        assert result["use_managed_git_repo"] is True
        post = result["requests"]["post_apps"]
        assert post["useManagedGitRepo"] is True
        # PUT preview omits the git block; no deployment (no deploy).
        assert "git" not in result["requests"]["put_storage_config"]["parameters"]["dataApp"]
        assert result["requests"]["post_deployments"] == {}
        ds_mock.create_app.assert_not_called()
        storage_mock.update_config.assert_not_called()
        encrypt_mock.encrypt.assert_not_called()

    def test_public_repo_skips_encryption(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {"id": "1", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}

        service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="public",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )
        encrypt_mock.encrypt.assert_not_called()

    def test_cleanup_on_storage_put_failure(self, tmp_path: Path) -> None:
        """If PUT fails after POST, the orphan shell is deleted by default."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "999", "configId": "ulid"}
        storage_mock.update_config.side_effect = KeboolaApiError(
            message="boom",
            status_code=500,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

        with pytest.raises(KeboolaApiError):
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=True,
                auth="public",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                dry_run=False,
            )
        ds_mock.delete_app.assert_called_once_with("999")

    def test_keep_on_failure_skips_cleanup(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "999", "configId": "ulid"}
        storage_mock.update_config.side_effect = KeboolaApiError(
            message="boom",
            status_code=500,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

        with pytest.raises(KeboolaApiError):
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=True,
                auth="public",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                keep_on_failure=True,
                dry_run=False,
            )
        ds_mock.delete_app.assert_not_called()

    def test_encryption_failure_aborts_loud(self, tmp_path: Path) -> None:
        """The service refuses to write plaintext if the Encryption API
        does not return a project-scoped ciphertext."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {"id": "999", "configId": "ulid"}
        encrypt_mock.encrypt.return_value = {"#password": "not-a-ciphertext"}

        with pytest.raises(KeboolaApiError) as excinfo:
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=False,
                git_username="user",
                git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
                auth="password",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                dry_run=False,
            )
        assert excinfo.value.error_code == ErrorCode.ENCRYPTION_FAILED
        # Plaintext never reached Storage.
        storage_mock.update_config.assert_not_called()
        # Shell was cleaned up.
        ds_mock.delete_app.assert_called_once_with("999")


# ---------------------------------------------------------------------------
# Azure Key Vault ciphertext (issue #607)
# ---------------------------------------------------------------------------


class TestAzureKeyVaultCiphertext:
    """Azure stacks return project-scoped ciphertext under a Key Vault prefix.

    The Encryption API emits one project-scoped prefix per cloud:
    ``KBC::ProjectSecure::`` (AWS), ``KBC::ProjectSecureGKMS::`` (GCP) and
    ``KBC::ProjectSecureKV::`` (Azure Key Vault). Verified live against
    ``connection.north-europe.azure.keboola.com``. Before issue #607 the
    Azure prefix was missing from ``ENCRYPTED_PASSWORD_PREFIXES``, so every
    fail-closed check rejected a legitimately encrypted value with
    ``ENCRYPTION_FAILED`` -- private-repo data apps could not be created on
    Azure at all.
    """

    AZURE_CIPHERTEXT: ClassVar[str] = "KBC::ProjectSecureKV::fake-azure-ciphertext-for-tests"

    def test_create_accepts_azure_ciphertext(self, tmp_path: Path) -> None:
        """A ``KBC::ProjectSecureKV::`` PAT reaches Storage instead of aborting."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {"id": "43661269", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "3"}
        encrypt_mock.encrypt.return_value = {"#password": self.AZURE_CIPHERTEXT}

        service.create_data_app(
            alias="prod",
            name="My App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=False,
            git_username="user",
            git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
            auth="password",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )

        put_kwargs = storage_mock.update_config.call_args.kwargs
        git_block = put_kwargs["configuration"]["parameters"]["dataApp"]["git"]
        assert git_block["#password"] == self.AZURE_CIPHERTEXT
        ds_mock.delete_app.assert_not_called()

    def test_pre_encrypted_azure_ciphertext_accepted(self, tmp_path: Path) -> None:
        """``--git-pat-encrypted`` with an Azure ciphertext passes validation."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {"id": "1", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}
        # Mirror EncryptService: ``KBC::``-prefixed values short-circuit
        # and are returned unchanged instead of being re-encrypted.
        encrypt_mock.encrypt.side_effect = lambda **kwargs: dict(kwargs["input_data"])

        service.create_data_app(
            alias="prod",
            name="My App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=False,
            git_username="user",
            git_pat_plaintext=None,
            git_pat_encrypted=self.AZURE_CIPHERTEXT,
            auth="password",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )

        put_kwargs = storage_mock.update_config.call_args.kwargs
        git_block = put_kwargs["configuration"]["parameters"]["dataApp"]["git"]
        assert git_block["#password"] == self.AZURE_CIPHERTEXT

    def test_secrets_set_accepts_azure_ciphertext(self, tmp_path: Path) -> None:
        """``data-app secrets-set`` shares the whitelist and was broken too."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {
            "version": "4",
            "configuration": {"parameters": {"dataApp": {"secrets": {}}}},
        }
        storage_mock.update_config.return_value = {"version": "5"}
        encrypt_mock.encrypt.return_value = {"#API_KEY": self.AZURE_CIPHERTEXT}

        result = service.set_data_app_secrets(
            alias="prod",
            app_id="43661269",
            secrets={"#API_KEY": "plaintext-value"},
        )

        assert result["plaintext_written"] == []
        put_kwargs = storage_mock.update_config.call_args.kwargs
        stored = put_kwargs["configuration"]["parameters"]["dataApp"]["secrets"]
        assert stored["#API_KEY"] == self.AZURE_CIPHERTEXT

    def test_lookalike_prefix_still_rejected(self, tmp_path: Path) -> None:
        """Fail-closed preserved: only known project-scoped prefixes pass."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        ds_mock.create_app.return_value = {"id": "999", "configId": "ulid"}
        encrypt_mock.encrypt.return_value = {"#password": "KBC::ProjectSecureKVX::nope"}

        with pytest.raises(KeboolaApiError) as excinfo:
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=False,
                git_username="user",
                git_pat_plaintext="ghp_xxxxxxxxxxxxxxxxxxxx",
                auth="password",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                dry_run=False,
            )

        assert excinfo.value.error_code == ErrorCode.ENCRYPTION_FAILED
        storage_mock.update_config.assert_not_called()
        ds_mock.delete_app.assert_called_once_with("999")

    def test_component_scoped_azure_ciphertext_still_rejected(self, tmp_path: Path) -> None:
        """A component-scoped Azure ciphertext is not project-bound -- reject."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=False,
                git_username="user",
                git_pat_plaintext=None,
                git_pat_encrypted="KBC::ComponentSecureKV::not-project-scoped",
                auth="password",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                dry_run=True,
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_nonexistent_kms_prefix_rejected(self, tmp_path: Path) -> None:
        """``KBC::ProjectSecureKMS::`` is not a real cipher and must not pass.

        It sat in the whitelist from 0.27.0 until 0.85.1. The platform's cipher
        registry (keboola/keboola-operator
        ``internal/encryptor/wrapper/registry.go``) has no such prefix -- the
        AWS wrapper is *named* ``PrefixProjectKMS`` but emits plain
        ``KBC::ProjectSecure::``.
        """
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        with pytest.raises(KeboolaApiError) as excinfo:
            service.create_data_app(
                alias="prod",
                name="App",
                description="",
                slug="my-app",
                git_repo="https://github.com/o/r",
                git_public=False,
                git_username="user",
                git_pat_plaintext=None,
                git_pat_encrypted="KBC::ProjectSecureKMS::does-not-exist",
                auth="password",
                size="tiny",
                auto_suspend_after_seconds=900,
                type_="python-js",
                deploy=False,
                wait=False,
                dry_run=True,
            )
        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR

    def test_fingerprint_and_prefix_derived_for_azure(self, tmp_path: Path) -> None:
        """Metadata helpers recognise the Azure prefix (empty before #607)."""
        store = _make_store(tmp_path)
        service, *_ = _make_service(store)
        assert _secret_fingerprint(self.AZURE_CIPHERTEXT) == "fake-azu"
        assert service._derive_encryption_prefix(self.AZURE_CIPHERTEXT) == "KBC::ProjectSecureKV"


# ---------------------------------------------------------------------------
# Deploy / start / stop
# ---------------------------------------------------------------------------


class TestDataAppDeploy:
    def test_deploy_without_wait_reports_the_requested_deployment(self, tmp_path: Path) -> None:
        """`state` is still production's; the message says the new deployment is pending."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", **_serving("dep-0")}
        ds_mock.create_deployment.return_value = {"id": "dep-1"}

        result = service.deploy_data_app(alias="prod", app_id="42", config_version="3")

        assert result["state"] == "running"
        assert result["deployment_id"] == "dep-1"
        assert result["config_version"] == "3"
        assert "deployment dep-1 requested" in result["message"]
        assert "until the new one serves" in result["message"]
        ds_mock.get_deployment.assert_not_called()

    def test_deploy_reads_latest_storage_version(self, tmp_path: Path) -> None:
        """Deploy pins the latest Storage version."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {"version": 7}

        service.deploy_data_app(alias="prod", app_id="42")

        ds_mock.create_deployment.assert_called_once_with("42", config_version="7")

    def test_deploy_pins_explicit_version(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}

        service.deploy_data_app(alias="prod", app_id="42", config_version="3")

        # Service did NOT need to read Storage to derive a version
        storage_mock.get_config_detail.assert_not_called()
        ds_mock.create_deployment.assert_called_once_with("42", config_version="3")

    def test_deploy_never_sends_config_block(self, tmp_path: Path) -> None:
        """The deployment carries only the version; config lives in Storage."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {"version": "5"}

        service.deploy_data_app(alias="prod", app_id="42")
        kwargs = ds_mock.create_deployment.call_args.kwargs
        assert "config" not in kwargs

    def test_deploy_pure_managed_backfills_git_block_and_pins_new_version(
        self, tmp_path: Path
    ) -> None:
        """A managed-repo app with NO git block does not get a workspace just from
        omitting configVersion (CLI-15) -- provisioning is gated on
        parameters.dataApp.git being present in Storage config. Backfill it from
        the managed repo's URL and pin the resulting version."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},  # no git block
        }
        ds_mock.get_git_repo.return_value = {
            "sshUrl": None,
            "httpsUrl": "https://git.example.com/keboola/app-42.git",
            "isManagedGitRepo": True,
        }
        storage_mock.update_config.return_value = {"version": "5"}

        service.deploy_data_app(alias="prod", app_id="42")

        ds_mock.get_git_repo.assert_called_once_with("42")
        update_kwargs = storage_mock.update_config.call_args.kwargs
        git_block = update_kwargs["configuration"]["parameters"]["dataApp"]["git"]
        assert git_block == {
            "repository": "https://git.example.com/keboola/app-42.git",
            "branch": "main",
            "private": True,
        }
        # slug survives the merge -- we mutate the fetched config, not replace it
        assert update_kwargs["configuration"]["parameters"]["dataApp"]["slug"] == "x"

        patch_kwargs = ds_mock.create_deployment.call_args.kwargs
        assert patch_kwargs["config_version"] == "5"  # the newly-written version, pinned

    def test_deploy_pure_managed_falls_back_to_ssh_url(self, tmp_path: Path) -> None:
        """httpsUrl is preferred but sshUrl works when it's the only one set."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 1,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {
            "sshUrl": "ssh://git@git.example.com/keboola/app-42.git",
            "httpsUrl": None,
            "isManagedGitRepo": True,
        }
        storage_mock.update_config.return_value = {"version": "2"}

        service.deploy_data_app(alias="prod", app_id="42")

        update_kwargs = storage_mock.update_config.call_args.kwargs
        git_block = update_kwargs["configuration"]["parameters"]["dataApp"]["git"]
        assert git_block["repository"] == "ssh://git@git.example.com/keboola/app-42.git"

    def test_deploy_pure_managed_raises_when_git_repo_lookup_empty(self, tmp_path: Path) -> None:
        """Neither URL set on the git-repo lookup -- fail loudly rather than
        deploy with no source pointer."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 1,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {
            "sshUrl": None,
            "httpsUrl": None,
            "isManagedGitRepo": True,
        }

        with pytest.raises(KeboolaApiError):
            service.deploy_data_app(alias="prod", app_id="42")

        storage_mock.update_config.assert_not_called()
        ds_mock.create_deployment.assert_not_called()

    def test_deploy_pure_managed_raises_when_backfill_returns_no_version(
        self, tmp_path: Path
    ) -> None:
        """The backfill PUT returned no version -- falling back to the pre-backfill
        version would deploy the no-git-block config (the CLI-15 bug), so fail
        loudly instead of deploying."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {
            "sshUrl": None,
            "httpsUrl": "https://git.example.com/keboola/app-42.git",
            "isManagedGitRepo": True,
        }
        storage_mock.update_config.return_value = {}

        with pytest.raises(KeboolaApiError, match="did not return a version"):
            service.deploy_data_app(alias="prod", app_id="42")

        storage_mock.update_config.assert_called_once()
        ds_mock.create_deployment.assert_not_called()

    def test_deploy_pure_managed_result_reports_backfill(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        result = service.deploy_data_app(alias="prod", app_id="42")

        assert result["git_backfilled"] is True
        assert len(result["warnings"]) == 1
        assert "parameters.dataApp.git" in result["warnings"][0]
        assert "main" in result["warnings"][0]

    @pytest.mark.parametrize("branch", ["dev", "release/1.0"])
    def test_deploy_backfill_writes_and_reports_git_branch(
        self, tmp_path: Path, branch: str
    ) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        result = service.deploy_data_app(alias="prod", app_id="42", git_branch=branch)

        written = storage_mock.update_config.call_args.kwargs["configuration"]
        assert written["parameters"]["dataApp"]["git"]["branch"] == branch
        assert result["git_branch"] == branch
        assert f"branch {branch})" in result["warnings"][0]
        assert f"Push your code to {branch} " in result["warnings"][0]

    def test_deploy_backfill_defaults_to_main(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        result = service.deploy_data_app(alias="prod", app_id="42")

        ds_mock.list_app_runs.assert_called_once_with("42", limit=1)
        written = storage_mock.update_config.call_args.kwargs["configuration"]
        assert written["parameters"]["dataApp"]["git"]["branch"] == "main"
        assert result["git_branch"] == "main"

    def test_deploy_backfill_without_git_branch_fails_for_deployed_app(
        self, tmp_path: Path
    ) -> None:
        """An app with run history deployed before from the managed repo's own
        default branch, which no API returns. Writing main could repoint it for
        good, so deploy stops before any write and asks for --git-branch."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.list_app_runs.return_value = [{"state": "running"}]

        with pytest.raises(KeboolaApiError) as exc:
            service.deploy_data_app(alias="prod", app_id="42")

        assert exc.value.error_code == ErrorCode.VALIDATION_ERROR
        assert "--git-branch BRANCH" in exc.value.message
        ds_mock.get_git_repo.assert_not_called()
        storage_mock.update_config.assert_not_called()
        ds_mock.create_deployment.assert_not_called()

    def test_deploy_backfill_explicit_git_branch_skips_run_check(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.list_app_runs.return_value = [{"state": "running"}]
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        result = service.deploy_data_app(alias="prod", app_id="42", git_branch="master")

        ds_mock.list_app_runs.assert_not_called()
        written = storage_mock.update_config.call_args.kwargs["configuration"]
        assert written["parameters"]["dataApp"]["git"]["branch"] == "master"
        assert result["git_branch"] == "master"

    def test_deploy_git_branch_is_ignored_without_backfill(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        git_block = {"repository": "https://g/r", "branch": "main"}
        storage_mock.get_config_detail.return_value = {
            "version": 9,
            "configuration": {"parameters": {"dataApp": {"git": git_block}}},
        }

        result = service.deploy_data_app(alias="prod", app_id="42", git_branch="dev")

        storage_mock.update_config.assert_not_called()
        assert "git_branch" not in result
        assert "git_backfilled" not in result

    @pytest.mark.parametrize("git_branch", ["x" * 256, "", " "])
    def test_deploy_rejects_invalid_git_branch(self, tmp_path: Path, git_branch: str) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage_mock, _enc = _make_service(store)

        with pytest.raises(KeboolaApiError) as exc:
            service.deploy_data_app(alias="prod", app_id="42", git_branch=git_branch)

        assert exc.value.error_code == ErrorCode.VALIDATION_ERROR
        ds_mock.get_app.assert_not_called()

    def test_deploy_with_git_block_does_not_report_backfill(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 9,
            "configuration": {"parameters": {"dataApp": {"git": {"repository": "https://g/r"}}}},
        }

        result = service.deploy_data_app(alias="prod", app_id="42")

        assert "git_backfilled" not in result
        assert "warnings" not in result

    @pytest.mark.parametrize(
        "parameters",
        [[], {"dataApp": None}, {"dataApp": []}],
        ids=["parameters-list", "dataApp-null", "dataApp-list"],
    )
    def test_deploy_pure_managed_backfill_tolerates_non_dict_shapes(
        self, tmp_path: Path, parameters: Any
    ) -> None:
        """The read treats a non-dict parameters / dataApp as empty; the write must too."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": parameters},
        }
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        service.deploy_data_app(alias="prod", app_id="42")

        written = storage_mock.update_config.call_args.kwargs["configuration"]
        assert written["parameters"]["dataApp"]["git"]["repository"] == (
            "https://git.example.com/app-42.git"
        )

    def test_deploy_pure_managed_backfill_targets_deploy_branch(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 4,
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        ds_mock.get_git_repo.return_value = {"httpsUrl": "https://git.example.com/app-42.git"}
        storage_mock.update_config.return_value = {"version": "5"}

        service.deploy_data_app(alias="prod", app_id="42", branch_id=777)

        assert storage_mock.get_config_detail.call_args.kwargs["branch_id"] == 777
        assert storage_mock.update_config.call_args.kwargs["branch_id"] == 777

    def test_deploy_explicit_version_on_pure_managed_skips_backfill(self, tmp_path: Path) -> None:
        """An explicit --config-version bypasses resolve_effective_version entirely."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}

        result = service.deploy_data_app(alias="prod", app_id="42", config_version="3")

        ds_mock.get_git_repo.assert_not_called()
        storage_mock.update_config.assert_not_called()
        assert ds_mock.create_deployment.call_args.kwargs["config_version"] == "3"
        assert "git_backfilled" not in result

    def test_deploy_managed_with_git_block_pins_latest(self, tmp_path: Path) -> None:
        """Once a credential is wired (parameters.dataApp.git present), the source
        pointer lives in Storage, so the latest configVersion is pinned."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid", "hasManagedGitRepo": True}
        storage_mock.get_config_detail.return_value = {
            "version": 9,
            "configuration": {
                "parameters": {"dataApp": {"slug": "x", "git": {"repository": "https://g/r"}}}
            },
        }

        service.deploy_data_app(alias="prod", app_id="42")

        kwargs = ds_mock.create_deployment.call_args.kwargs
        assert kwargs["config_version"] == "9"  # pinned


class TestDataAppRuns:
    def test_normalizes_runs_and_failure_reason(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.list_app_runs.return_value = [
            {
                "id": "run-1",
                "state": "failed",
                "createdAt": "2026-06-20T10:00:00Z",
                "failureReason": {"reason": "StartupProbeFailed", "message": "clone failed"},
                "startupLogs": "Cloning into '/app'...",
            }
        ]
        result = service.list_app_runs("prod", "42", limit=3)
        assert result["count"] == 1
        run = result["runs"][0]
        assert run["state"] == "failed"
        assert run["failure_reason"]["reason"] == "StartupProbeFailed"
        ds_mock.list_app_runs.assert_called_once_with("42", limit=3)


class TestDataAppStartStop:
    def test_start_resumes_without_a_new_deployment(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.resume_app.return_value = {"state": "starting"}

        result = service.start_data_app(alias="prod", app_id="42")

        ds_mock.resume_app.assert_called_once_with("42")
        ds_mock.create_deployment.assert_not_called()
        assert result["state"] == "starting"

    def test_stop_suspends(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.suspend_app.return_value = {"state": "suspended"}

        result = service.stop_data_app(alias="prod", app_id="42", wait=True)

        ds_mock.suspend_app.assert_called_once_with("42")
        ds_mock.get_app.assert_not_called()
        assert result["state"] == "suspended"

    @pytest.mark.parametrize(("action", "call"), [("start", "resume_app"), ("stop", "suspend_app")])
    def test_409_asks_for_a_deploy_first(self, tmp_path: Path, action: str, call: str) -> None:
        """No deployment serves production: never deployed, or still on a /v1 start."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        getattr(ds_mock, call).side_effect = KeboolaApiError(
            message='App "42" has no App CRD — deploy it first.',
            status_code=409,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            getattr(service, f"{action}_data_app")(alias="prod", app_id="42")

        assert excinfo.value.status_code == 409
        assert f"Cannot {action} data app 42" in excinfo.value.message
        assert "kbagent data-app deploy" in excinfo.value.message

    def test_other_errors_pass_through(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        error = KeboolaApiError(
            message="Not Found", status_code=404, error_code=ErrorCode.NOT_FOUND, retryable=False
        )
        ds_mock.resume_app.side_effect = error

        with pytest.raises(KeboolaApiError) as excinfo:
            service.start_data_app(alias="prod", app_id="42")

        assert excinfo.value is error


# ---------------------------------------------------------------------------
# Poll loop -- writeup §8 pitfall #1
# ---------------------------------------------------------------------------


def _serving(deployment_id: str | None, state: str = "running") -> dict[str, Any]:
    return {"state": state, "production": {"actualDeploymentId": deployment_id}}


class TestDataAppPoll:
    def test_deploy_waits_until_the_new_deployment_serves(self, tmp_path: Path) -> None:
        """A running app still served by the previous deployment is not done."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.side_effect = [
            _serving("dep-0"),
            _serving("dep-0"),
            {**_serving("dep-1"), "url": "https://x.hub.example.com"},
        ]
        ds_mock.get_deployment.return_value = {"buildState": "ready", "runState": "starting"}

        with patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None):
            result = service._poll_until_terminal(
                ds_mock,
                "42",
                deployment_id="dep-1",
                timeout_seconds=60.0,
            )
        assert result["url"] == "https://x.hub.example.com"
        assert ds_mock.get_app.call_count == 3
        ds_mock.get_deployment.assert_called_with("42", "dep-1")

    @pytest.mark.parametrize(
        "deployment",
        [
            {"buildState": "ready", "runState": "failed"},
            {"buildState": "failed", "runState": "neverRun"},
        ],
    )
    def test_failed_deployment_raises(self, tmp_path: Path, deployment: dict[str, str]) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = _serving("dep-0")
        ds_mock.get_deployment.return_value = deployment

        with (
            patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None),
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            service._poll_until_terminal(
                ds_mock,
                "42",
                deployment_id="dep-1",
                timeout_seconds=60.0,
            )
        assert excinfo.value.error_code == ErrorCode.DATA_APP_BUILD_FAILED
        assert "dep-1" in excinfo.value.message

    def test_replaced_deployment_raises(self, tmp_path: Path) -> None:
        """A newer deploy took over production's desired slot; ours will never serve."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        app = _serving("dep-0")
        app["production"] |= {
            "desiredDeploymentId": "dep-2",
            "desiredCreatedAt": "2026-10-30T10:05:00+00:00",
        }
        ds_mock.get_app.return_value = app
        ds_mock.get_deployment.return_value = {
            "id": "dep-1",
            "createdAt": "2026-10-30T10:00:00+00:00",
            "buildState": "ready",
            "runState": "neverRun",
            "archived": False,
        }

        with pytest.raises(KeboolaApiError) as excinfo:
            service._poll_until_terminal(ds_mock, "42", deployment_id="dep-1", timeout_seconds=60.0)
        assert excinfo.value.error_code == ErrorCode.DATA_APP_BUILD_FAILED
        assert "a newer deployment dep-2 replaced it" in excinfo.value.message
        ds_mock.list_app_runs.assert_not_called()

    def test_archived_deployment_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = _serving("dep-0")
        ds_mock.get_deployment.return_value = {
            "id": "dep-1",
            "buildState": "ready",
            "runState": "stopped",
            "archived": True,
        }

        with pytest.raises(KeboolaApiError) as excinfo:
            service._poll_until_terminal(ds_mock, "42", deployment_id="dep-1", timeout_seconds=60.0)
        assert "deleted (archived)" in excinfo.value.message

    def test_older_desired_deployment_keeps_waiting(self, tmp_path: Path) -> None:
        """Production still names the previous rollout: ours is not replaced, only pending."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        pending = _serving("dep-0")
        pending["production"] |= {
            "desiredDeploymentId": "dep-0",
            "desiredCreatedAt": "2026-10-30T09:00:00+00:00",
        }
        ds_mock.get_app.side_effect = [pending, _serving("dep-1")]
        ds_mock.get_deployment.return_value = {
            "id": "dep-1",
            "createdAt": "2026-10-30T10:00:00+00:00",
            "buildState": "ready",
            "runState": "starting",
            "archived": False,
        }

        with patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None):
            result = service._poll_until_terminal(
                ds_mock, "42", deployment_id="dep-1", timeout_seconds=60.0
            )
        assert result["production"]["actualDeploymentId"] == "dep-1"
        assert ds_mock.get_app.call_count == 2

    def test_disabled_app_raises_on_start(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.side_effect = [_serving("dep-1", "starting"), _serving("dep-1", "disabled")]

        with (
            patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None),
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            service._poll_until_terminal(ds_mock, "42", timeout_seconds=60.0)
        assert excinfo.value.error_code == ErrorCode.DATA_APP_BUILD_FAILED
        ds_mock.get_deployment.assert_not_called()

    def test_timeout_raises(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = _serving(None, "starting")

        # time.monotonic returns 0 then 100 -> exceeds the 1-second deadline
        # immediately on the second iteration.
        with (
            patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None),
            patch(
                "keboola_agent_cli.services.data_app_service.time.monotonic",
                side_effect=[0.0, 100.0, 200.0],
            ),
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            service._poll_until_terminal(
                ds_mock,
                "42",
                timeout_seconds=1.0,
            )
        assert excinfo.value.error_code == ErrorCode.DATA_APP_DEPLOY_TIMEOUT

    def test_timeout_surfaces_run_failure_reason(self, tmp_path: Path) -> None:
        """On timeout, the latest run's failure_reason is fetched and appended to
        the error (with the run details attached)."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = _serving(None, "suspended")
        ds_mock.list_app_runs.return_value = [
            {
                "id": "run-1",
                "state": "failed",
                "failureReason": {
                    "reason": "StartupProbeFailed",
                    "message": (
                        "app_setup\nCloning into '/app'...\n"
                        "fatal: could not read Username for 'https://git.example.com'"
                    ),
                },
            }
        ]
        with (
            patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None),
            patch(
                "keboola_agent_cli.services.data_app_service.time.monotonic",
                side_effect=[0.0, 100.0, 200.0],
            ),
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            service._poll_until_terminal(ds_mock, "42", timeout_seconds=1.0)
        exc = excinfo.value
        assert exc.error_code == ErrorCode.DATA_APP_DEPLOY_TIMEOUT
        assert "StartupProbeFailed" in exc.message
        assert "could not read Username" in exc.message
        assert "data-app runs" in exc.message
        assert exc.details["failure_reason"]["reason"] == "StartupProbeFailed"

    def test_diagnostic_is_best_effort(self, tmp_path: Path) -> None:
        """A failing runs fetch must NOT mask the original timeout error."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.get_app.return_value = _serving(None, "starting")
        ds_mock.list_app_runs.side_effect = RuntimeError("network down")
        with (
            patch("keboola_agent_cli.services.data_app_service.time.sleep", lambda _: None),
            patch(
                "keboola_agent_cli.services.data_app_service.time.monotonic",
                side_effect=[0.0, 100.0, 200.0],
            ),
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            service._poll_until_terminal(ds_mock, "42", timeout_seconds=1.0)
        assert excinfo.value.error_code == ErrorCode.DATA_APP_DEPLOY_TIMEOUT


# ---------------------------------------------------------------------------
# Password retrieval
# ---------------------------------------------------------------------------


def _stub_password_app(
    ds_mock: MagicMock,
    storage_mock: MagicMock,
    *,
    authorization: dict[str, Any] | None,
    branch_id: Any = None,
    password: str | None = "deadbeefcafe",
) -> None:
    """A deployed app record, its Storage config (auth block) and its password."""
    ds_mock.get_app.return_value = {
        "id": 42,
        "configId": "cfg-1",
        "branchId": branch_id,
        "url": "https://app-42.hub.keboola.com",
    }
    configuration = {} if authorization is None else {"authorization": authorization}
    storage_mock.get_config_detail.return_value = {"id": "cfg-1", "configuration": configuration}
    ds_mock.get_app_password.return_value = {"password": password}


class TestDataAppPassword:
    def test_returns_metadata_and_password_apart(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(ds_mock, storage_mock, authorization=_build_simple_auth_block())

        result = service.get_data_app_password(alias="prod", app_id="42")

        assert result.password == "deadbeefcafe"
        assert result.metadata() == {
            "project_alias": "prod",
            "app_id": "42",
            "auth": "password",
            "app_url": "https://app-42.hub.keboola.com",
            "ui_url": (
                "https://connection.keboola.com/admin/projects/5725/branch/default/data-apps/cfg-1"
            ),
        }
        # Neither the metadata nor the repr carries the password.
        assert "deadbeefcafe" not in repr(result)
        assert "deadbeefcafe" not in str(result.metadata())
        # Only the project token: no Manage token argument any more.
        ds_mock.get_app_password.assert_called_once_with("42")
        storage_mock.get_config_detail.assert_called_once_with(
            "keboola.data-apps", "cfg-1", branch_id=None
        )
        ds_mock.close.assert_called_once()
        storage_mock.close.assert_called_once()

    @pytest.mark.parametrize(
        ("authorization", "auth_kind"),
        [
            (
                {"app_proxy": {"auth_providers": [{"id": "oidc", "type": "oidc"}]}},
                "oidc",
            ),
            (_build_public_auth_block(), "public"),
            (None, "missing"),
        ],
    )
    def test_non_password_auth_is_refused_before_the_password_call(
        self, tmp_path: Path, authorization: dict[str, Any] | None, auth_kind: str
    ) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(ds_mock, storage_mock, authorization=authorization)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_data_app_password(alias="prod", app_id="42")

        assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
        assert f"auth: {auth_kind}" in excinfo.value.message
        ds_mock.get_app_password.assert_not_called()
        ds_mock.close.assert_called_once()
        storage_mock.close.assert_called_once()

    def test_no_password_yet_is_not_found(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(
            ds_mock, storage_mock, authorization=_build_simple_auth_block(), password=None
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_data_app_password(alias="prod", app_id="42")

        assert excinfo.value.error_code == ErrorCode.NOT_FOUND
        assert "no password yet" in excinfo.value.message

    @pytest.mark.parametrize(
        ("branch_id", "config_branch", "ui_branch"),
        [(None, None, "default"), ("7788", 7788, "7788"), (7788, 7788, "7788")],
    )
    def test_ui_url_and_config_read_follow_the_app_branch(
        self, tmp_path: Path, branch_id: Any, config_branch: int | None, ui_branch: str
    ) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(
            ds_mock, storage_mock, authorization=_build_simple_auth_block(), branch_id=branch_id
        )

        result = service.get_data_app_password(alias="prod", app_id="42")

        assert result.ui_url == (
            f"https://connection.keboola.com/admin/projects/5725/branch/{ui_branch}/data-apps/cfg-1"
        )
        storage_mock.get_config_detail.assert_called_once_with(
            "keboola.data-apps", "cfg-1", branch_id=config_branch
        )

    def test_auth_is_read_from_a_configuration_echoed_as_json_string(self, tmp_path: Path) -> None:
        """Some Storage payloads echo ``configuration`` as a JSON string; the auth
        check must parse it, not crash on ``str.get`` or report ``missing``."""
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(ds_mock, storage_mock, authorization=_build_simple_auth_block())
        storage_mock.get_config_detail.return_value = {
            "id": "cfg-1",
            "configuration": json.dumps({"authorization": _build_simple_auth_block()}),
        }

        result = service.get_data_app_password(alias="prod", app_id="42")

        assert result.password == "deadbeefcafe"


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


class TestDataAppDelete:
    def test_delete_calls_data_science_delete(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        result = service.delete_data_app(alias="prod", app_id="42")
        ds_mock.delete_app.assert_called_once_with("42")
        assert result["deleted"] is True
        assert result["app_id"] == "42"


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------


INJECTED_START = "# ### INJECTED_CODE ####"
INJECTED_END = "# ### END_OF_INJECTED_CODE ####"
LEGACY_QUERY = 'url = f"{base}/v2/storage/branch/{branch}/workspaces/{workspace}/query"'


class TestDataAppDetail:
    @pytest.mark.parametrize(
        ("script", "expected"),
        [
            pytest.param({}, None, id="no-script"),
            pytest.param({"script": [LEGACY_QUERY]}, None, id="outside-block"),
            pytest.param(
                {"script": [INJECTED_START, LEGACY_QUERY, INJECTED_END]},
                "terminated",
                id="legacy",
            ),
            pytest.param(
                {"script": [INJECTED_START, LEGACY_QUERY]},
                "unterminated",
                id="missing-end",
            ),
            pytest.param(
                {"script": [INJECTED_START, LEGACY_QUERY, INJECTED_START, INJECTED_END]},
                "unterminated",
                id="next-block-does-not-close-legacy",
            ),
            pytest.param(
                {
                    "script": [
                        INJECTED_START,
                        'url = f"{query_service_url}/workspaces/{workspace}/queries"',
                        INJECTED_END,
                        LEGACY_QUERY,
                    ]
                },
                None,
                id="query-service",
            ),
            pytest.param(
                {
                    "script": [
                        INJECTED_START,
                        LEGACY_QUERY.replace("/query", "/sub/query"),
                        INJECTED_END,
                    ]
                },
                None,
                id="nested-path",
            ),
        ],
    )
    def test_detail_merges_data_science_and_storage(
        self, tmp_path: Path, script: dict[str, list[str]], expected: str | None
    ) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {
            "id": "42",
            "configId": "ulid",
            "state": "running",
            "url": "https://x.hub.example.com",
            "production": {"actualDeploymentId": "dep-1", "actualConfigVersion": "3"},
            "type": "python-js",
        }
        storage_mock.get_config_detail.return_value = {
            "version": 5,
            "name": "App",
            "description": "long",
            "configuration": {
                "parameters": {
                    "dataApp": {
                        "slug": "my-app",
                        "git": {
                            "repository": "https://github.com/o/r",
                            "private": True,
                            "username": "user",
                            "#password": "KBC::ProjectSecure::xyz",
                            "branch": "main",
                        },
                    },
                    "id": "42",
                    **script,
                },
                "runtime": {"backend": {"size": "tiny"}},
            },
        }
        result = service.get_data_app(alias="prod", app_id="42")

        assert result["app_id"] == "42"
        assert result["state"] == "running"
        assert result["config_version_storage"] == "5"
        assert result["config_version_deployed"] == "3"
        assert result["deployment_id"] == "dep-1"
        assert result["size"] == "tiny"
        assert result["slug"] == "my-app"
        # PAT redaction
        assert result["git"]["#password"] == "<encrypted>"
        # Plaintext repository / branch preserved.
        assert result["git"]["repository"] == "https://github.com/o/r"
        notice = result["deprecation_notice"]
        if expected is None:
            assert notice is None
        else:
            assert "/workspaces/{id}/query" in notice
            assert "kbagent config update" in notice
            assert "kbagent data-app deploy" in notice
            assert all(value in notice for value in ("SQL NULL", "booleans", "BYTES"))
            assert ("marker is missing" in notice) == (expected == "unterminated")
        assert result["raw"]["storage_config"]["configuration"]["parameters"].get(
            "script"
        ) == script.get("script")


# ---------------------------------------------------------------------------
# Misc helpers
# ---------------------------------------------------------------------------


class TestRedactGitBlock:
    def test_redacts_encrypted_password(self) -> None:
        block = {"#password": "KBC::Project::xyz", "username": "u"}
        out = _redact_git_block(block)
        assert out["#password"] == "<encrypted>"
        assert out["username"] == "u"

    def test_no_password_key_is_noop(self) -> None:
        block = {"username": "u", "repository": "https://x"}
        out = _redact_git_block(block)
        assert out == block


class TestRedactStorageConfig:
    def test_redacts_nested_password(self) -> None:
        cfg = {
            "id": "ulid",
            "version": 3,
            "configuration": {
                "parameters": {
                    "dataApp": {
                        "slug": "x",
                        "git": {
                            "repository": "https://github.com/o/r",
                            "#password": "KBC::ProjectSecureGKMS::deadbeef",
                            "username": "u",
                        },
                    }
                }
            },
        }
        out = _redact_storage_config(cfg)
        assert out["configuration"]["parameters"]["dataApp"]["git"]["#password"] == "<encrypted>"
        # Original input not mutated (function returns a deep-copy of the
        # affected branch).
        assert (
            cfg["configuration"]["parameters"]["dataApp"]["git"]["#password"]
            == "KBC::ProjectSecureGKMS::deadbeef"
        )

    def test_no_git_block_is_noop(self) -> None:
        cfg = {"id": "ulid", "configuration": {"parameters": {}}}
        out = _redact_storage_config(cfg)
        assert out == cfg

    def test_empty_dict_passes_through(self) -> None:
        assert _redact_storage_config({}) == {}


# ---------------------------------------------------------------------------
# List service — output key rename to `app_id` (v0.33.0)
# ---------------------------------------------------------------------------


class TestDataAppListOutputKeys:
    """Lock the v0.33.0 JSON output rename ``id`` -> ``app_id``.

    Prior to v0.33.0 ``list_data_apps`` emitted the data-app's own
    identifier as bare ``id``. The renamed key matches the ``--app-id``
    input flag and the rest of kbagent's CLI convention (e.g.
    ``config_id``, ``bucket_id``, ``table_id``).
    """

    def test_list_emits_app_id_key(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.list_apps.return_value = [
            {
                "id": "43661269",
                "configId": "01kqj88t0vktxe0vfhk6ps5kzs",
                "type": "python-js",
                "state": "running",
                "production": {"actualConfigVersion": "3"},
                "url": "https://x.hub.example.com",
            }
        ]
        storage_mock.list_component_configs.return_value = [
            {"id": "01kqj88t0vktxe0vfhk6ps5kzs", "name": "App"}
        ]

        result = service.list_data_apps(aliases=["prod"])

        assert result["errors"] == []
        assert len(result["apps"]) == 1
        app = result["apps"][0]
        assert app["app_id"] == "43661269"
        # Regression guard: pre-0.33.0 callers would have read ``app["id"]``.
        assert "id" not in app
        assert app["config_id"] == "01kqj88t0vktxe0vfhk6ps5kzs"
        assert app["name"] == "App"


class TestDataAppEnvelopesNoBareIdKey:
    """Regression guard: NO ``DataAppService`` envelope emits the legacy bare
    ``id`` key. The id key was renamed to ``app_id`` in v0.33.0; future
    edits that accidentally re-add ``"id":`` to any envelope must fail here.

    Covers every method whose return dict carries the data-app identifier:
    detail, create, deploy, start, stop, delete, password, secrets-* (set,
    list, get, remove). ``list_data_apps`` is covered by
    ``TestDataAppListOutputKeys``.
    """

    def test_detail_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"id": "42", "configId": "ulid", "state": "running"}
        storage_mock.get_config_detail.return_value = {"version": "3", "name": "App"}
        result = service.get_data_app(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_create_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.create_app.return_value = {"id": "42", "configId": "ulid"}
        storage_mock.update_config.return_value = {"version": "2"}
        result = service.create_data_app(
            alias="prod",
            name="App",
            description="",
            slug="my-app",
            git_repo="https://github.com/o/r",
            git_public=True,
            auth="password",
            size="tiny",
            auto_suspend_after_seconds=900,
            type_="python-js",
            deploy=False,
            wait=False,
            dry_run=False,
        )
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_deploy_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {"version": "3"}
        result = service.deploy_data_app(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_start_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.resume_app.return_value = {"state": "starting"}
        result = service.start_data_app(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_stop_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.suspend_app.return_value = {"state": "suspended"}
        result = service.stop_data_app(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_delete_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, _ds, _storage, _enc = _make_service(store)
        result = service.delete_data_app(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_password_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        _stub_password_app(ds_mock, storage_mock, authorization=_build_simple_auth_block())
        result = service.get_data_app_password(alias="prod", app_id="42").metadata()
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_secrets_set_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, encrypt_mock = _make_service(store)
        encrypt_mock.encrypt.return_value = {"#API_KEY": "KBC::ProjectSecureGKMS::xyz"}
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {
            "version": "5",
            "configuration": {"parameters": {"dataApp": {"slug": "x"}}},
        }
        storage_mock.update_config.return_value = {"version": "6"}
        result = service.set_data_app_secrets(
            alias="prod", app_id="42", secrets={"#API_KEY": "plaintext"}
        )
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_secrets_list_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {
            "version": "5",
            "configuration": {
                "parameters": {
                    "dataApp": {
                        "slug": "x",
                        "secrets": {"#FOO": "KBC::ProjectSecureGKMS::abc"},
                    }
                }
            },
        }
        result = service.list_data_app_secrets(alias="prod", app_id="42")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_secrets_get_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {
            "version": "5",
            "configuration": {
                "parameters": {
                    "dataApp": {
                        "slug": "x",
                        "secrets": {"#FOO": "KBC::ProjectSecureGKMS::abc"},
                    }
                }
            },
        }
        result = service.get_data_app_secret(alias="prod", app_id="42", key="#FOO")
        assert result["app_id"] == "42"
        assert "id" not in result

    def test_secrets_remove_envelope(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.get_app.return_value = {"configId": "ulid"}
        storage_mock.get_config_detail.return_value = {
            "version": "5",
            "configuration": {
                "parameters": {
                    "dataApp": {
                        "slug": "x",
                        "secrets": {"#FOO": "KBC::ProjectSecureGKMS::abc"},
                    }
                }
            },
        }
        storage_mock.update_config.return_value = {"version": "6"}
        result = service.remove_data_app_secrets(alias="prod", app_id="42", keys=["#FOO"])
        assert result["app_id"] == "42"
        assert "id" not in result


# ---------------------------------------------------------------------------
# data-app logs (service-layer)
# ---------------------------------------------------------------------------


class TestDataAppLogs:
    """Service-layer tests for DataAppService.get_app_logs.

    Verifies orchestration (kwarg passthrough, mutex guard, client cleanup
    in finally, envelope shape, project resolution) -- NOT HTTP shapes
    (those live in TestTailAppLogsClient below).
    """

    SAMPLE_LOGS = (
        "[TIMING] Starting: input_mapping_init\n"
        "[TIMING] Completed: input_mapping_init (took 0.031s)\n"
        "[TIMING] Starting: git_clone\n"
        "Cloning into '/app'...\n"
        "supervisord started with pid 1\n"
    )

    def test_logs_with_lines_passes_kwarg_to_client(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.return_value = self.SAMPLE_LOGS

        result = service.get_app_logs(alias="prod", app_id="42", lines=500)

        ds_mock.tail_app_logs.assert_called_once_with("42", lines=500, since=None)
        assert result["lines_requested"] == 500
        assert result["since_requested"] is None
        assert result["lines_returned"] == 5
        assert result["text"] == self.SAMPLE_LOGS
        assert result["app_id"] == "42"
        assert result["project_alias"] == "prod"
        ds_mock.close.assert_called_once()

    def test_logs_with_since_passes_kwarg_to_client(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.return_value = self.SAMPLE_LOGS

        result = service.get_app_logs(alias="prod", app_id="42", since="2026-05-21T13:00:00Z")

        ds_mock.tail_app_logs.assert_called_once_with(
            "42", lines=None, since="2026-05-21T13:00:00Z"
        )
        assert result["lines_requested"] is None
        assert result["since_requested"] == "2026-05-21T13:00:00Z"

    def test_logs_buffer_all_sends_no_params(self, tmp_path: Path) -> None:
        """``lines=None, since=None`` is the CLI's ``--lines 0`` semantics."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.return_value = self.SAMPLE_LOGS

        result = service.get_app_logs(alias="prod", app_id="42")

        ds_mock.tail_app_logs.assert_called_once_with("42", lines=None, since=None)
        assert result["lines_requested"] is None
        assert result["since_requested"] is None

    def test_logs_mutex_raises_invalid_argument(self, tmp_path: Path) -> None:
        """Both lines+since -> KeboolaApiError(INVALID_ARGUMENT) BEFORE client call."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_app_logs(alias="prod", app_id="42", lines=100, since="2026-05-21T13:00:00Z")

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "mutually exclusive" in excinfo.value.message
        ds_mock.tail_app_logs.assert_not_called()
        # No client created when the mutex guard fires; close is not called.
        ds_mock.close.assert_not_called()

    def test_logs_negative_lines_raises_invalid_argument(self, tmp_path: Path) -> None:
        """Service-layer guard for `kbagent serve` REST callers."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_app_logs(alias="prod", app_id="42", lines=-5)

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "positive integer" in excinfo.value.message
        ds_mock.tail_app_logs.assert_not_called()

    def test_logs_invalid_since_format_raises_invalid_argument(self, tmp_path: Path) -> None:
        """Service-layer guard rejects garbage --since before the round-trip."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_app_logs(alias="prod", app_id="42", since="yesterday")

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "ISO 8601" in excinfo.value.message
        ds_mock.tail_app_logs.assert_not_called()

    def test_logs_naive_since_raises_invalid_argument(self, tmp_path: Path) -> None:
        """Service-layer guard rejects naive (no-tz) --since before the round-trip."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_app_logs(alias="prod", app_id="42", since="2026-05-21T13:00:00")

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "timezone" in excinfo.value.message
        ds_mock.tail_app_logs.assert_not_called()

    def test_logs_empty_response_returns_zero_lines(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.return_value = ""

        result = service.get_app_logs(alias="prod", app_id="42", lines=100)

        assert result["lines_returned"] == 0
        assert result["text"] == ""

    def test_logs_http_error_propagates(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.side_effect = KeboolaApiError(
            message='App "42" is not running',
            status_code=400,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            service.get_app_logs(alias="prod", app_id="42", lines=100)

        assert excinfo.value.status_code == 400
        ds_mock.close.assert_called_once()  # finally block ran

    def test_logs_client_closed_on_exception(self, tmp_path: Path) -> None:
        """Client.close() must run even when tail_app_logs raises unexpectedly."""
        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)
        ds_mock.tail_app_logs.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError):
            service.get_app_logs(alias="prod", app_id="42", lines=100)

        ds_mock.close.assert_called_once()

    def test_logs_unknown_alias_raises_config_error(self, tmp_path: Path) -> None:
        """resolve_projects raises before any client is created."""
        from keboola_agent_cli.errors import ConfigError

        store = _make_store(tmp_path)
        service, ds_mock, _storage, _enc = _make_service(store)

        with pytest.raises(ConfigError):
            service.get_app_logs(alias="nonexistent", app_id="42", lines=100)

        ds_mock.tail_app_logs.assert_not_called()
        ds_mock.close.assert_not_called()


# ---------------------------------------------------------------------------
# data-app logs (client HTTP layer via httpx_mock)
# ---------------------------------------------------------------------------


class TestTailAppLogsClient:
    """Client-layer round-trip tests for DataScienceClient.tail_app_logs.

    Asserts URL composition, query-param encoding (notably ``+`` in
    timezone offsets), and plain-text body passthrough.
    """

    DATA_SCIENCE_BASE = "https://data-science.keboola.com"

    def test_tail_app_logs_with_lines_url_and_params(self, httpx_mock) -> None:
        from keboola_agent_cli.data_science_client import DataScienceClient

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps/42/logs/tail?lines=500",
            text="line1\nline2\nline3\n",
            status_code=200,
            headers={"content-type": "text/plain"},
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com",
            token="901-test-token",
        ) as client:
            text = client.tail_app_logs("42", lines=500)

        assert text == "line1\nline2\nline3\n"

    def test_tail_app_logs_with_since_url_encodes_plus(self, httpx_mock) -> None:
        """Timezone offset ``+00:00`` must be URL-encoded as ``%2B00%3A00``."""
        from keboola_agent_cli.data_science_client import DataScienceClient

        # httpx auto-encodes the params dict; assert against the encoded URL.
        httpx_mock.add_response(
            url=(
                f"{self.DATA_SCIENCE_BASE}/v2/apps/42/logs/tail"
                "?since=2026-05-21T13%3A00%3A00%2B00%3A00"
            ),
            text="",
            status_code=200,
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com",
            token="901-test-token",
        ) as client:
            text = client.tail_app_logs("42", since="2026-05-21T13:00:00+00:00")

        assert text == ""

    def test_tail_app_logs_no_params_sends_clean_url(self, httpx_mock) -> None:
        """Neither lines nor since -> URL with no query string."""
        from keboola_agent_cli.data_science_client import DataScienceClient

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps/42/logs/tail",
            text="full buffer\n",
            status_code=200,
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com",
            token="901-test-token",
        ) as client:
            text = client.tail_app_logs("42")

        assert text == "full buffer\n"


# ---------------------------------------------------------------------------
# data-app list pagination (client HTTP layer via httpx_mock) -- issue #798
# ---------------------------------------------------------------------------


class TestCreateAppClient:
    def test_branch_0_posts_branch_id_null(self, httpx_mock) -> None:
        """branch_id=0 (`--branch 0`) is production: branchId null, never 0 (CLI-43)."""
        from keboola_agent_cli.data_science_client import DataScienceClient

        httpx_mock.add_response(
            url="https://data-science.keboola.com/v2/apps",
            method="POST",
            json={"id": "10", "configId": "01CFG"},
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com", token="901-test-token"
        ) as client:
            client.create_app(type_="streamlit", name="app", description="", config={}, branch_id=0)

        body = json.loads(httpx_mock.get_requests()[0].content)
        assert body["branchId"] is None

    def test_dev_branch_posts_branch_id_as_string(self, httpx_mock) -> None:
        """A dev branch id goes out as a JSON string: the Data Science API
        answers HTTP 422 on a numeric ``branchId``."""
        from keboola_agent_cli.data_science_client import DataScienceClient

        httpx_mock.add_response(
            url="https://data-science.keboola.com/v2/apps",
            method="POST",
            json={"id": "10", "configId": "01CFG"},
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com", token="901-test-token"
        ) as client:
            client.create_app(
                type_="streamlit", name="app", description="", config={}, branch_id=12345
            )

        body = json.loads(httpx_mock.get_requests()[0].content)
        assert body["branchId"] == "12345"

    def test_no_branch_posts_branch_id_null(self, httpx_mock) -> None:
        """Production (no branch) stays ``branchId: null``."""
        from keboola_agent_cli.data_science_client import DataScienceClient

        httpx_mock.add_response(
            url="https://data-science.keboola.com/v2/apps",
            method="POST",
            json={"id": "10", "configId": "01CFG"},
        )

        with DataScienceClient(
            stack_url="https://connection.keboola.com", token="901-test-token"
        ) as client:
            client.create_app(type_="streamlit", name="app", description="", config={})

        body = json.loads(httpx_mock.get_requests()[0].content)
        assert body["branchId"] is None


class TestLifecycleClient:
    """Deploy, start and stop go through ``/v2`` endpoints, not a PATCH of the app."""

    BASE = "https://data-science.keboola.com/v2/apps/42"

    def _client(self):
        from keboola_agent_cli.data_science_client import DataScienceClient

        return DataScienceClient(stack_url="https://connection.keboola.com", token="901-test-token")

    def test_create_deployment_posts_the_pinned_version(self, httpx_mock) -> None:
        httpx_mock.add_response(
            url=f"{self.BASE}/deployments",
            method="POST",
            status_code=202,
            json={"id": "dep-1", "configVersion": "7", "runState": "pending"},
        )
        with self._client() as client:
            deployment = client.create_deployment("42", config_version="7")

        assert deployment["id"] == "dep-1"
        assert json.loads(httpx_mock.get_requests()[0].content) == {"configVersion": "7"}

    @pytest.mark.parametrize(
        ("method_name", "path", "http_method"),
        [
            ("get_app", "", "GET"),
            ("suspend_app", "/suspend", "POST"),
            ("resume_app", "/resume", "POST"),
        ],
    )
    def test_app_endpoints(self, httpx_mock, method_name: str, path: str, http_method: str) -> None:
        httpx_mock.add_response(
            url=f"{self.BASE}{path}", method=http_method, json={"id": "42", "state": "running"}
        )
        with self._client() as client:
            assert getattr(client, method_name)("42")["state"] == "running"

    def test_get_deployment(self, httpx_mock) -> None:
        httpx_mock.add_response(
            url=f"{self.BASE}/deployments/dep-1", json={"id": "dep-1", "runState": "running"}
        )
        with self._client() as client:
            assert client.get_deployment("42", "dep-1")["runState"] == "running"

    def test_delete_app(self, httpx_mock) -> None:
        httpx_mock.add_response(url=self.BASE, method="DELETE", status_code=202)
        with self._client() as client:
            client.delete_app("42")
        assert httpx_mock.get_requests()[0].method == "DELETE"


class TestListAppsPaginationClient:
    """``GET /apps`` is paginated and mixes workspaces with data apps.

    Before #798 ``list_apps`` fetched only the server's default first page, so
    a project whose first deployments were all workspaces (``keboola.sandboxes``)
    reported "No data apps found." even with 139 data apps further down.
    """

    DATA_SCIENCE_BASE = "https://data-science.keboola.com"

    @staticmethod
    def _client():
        from keboola_agent_cli.data_science_client import DataScienceClient

        return DataScienceClient(stack_url="https://connection.keboola.com", token="901-test-token")

    @staticmethod
    def _sandboxes(n: int, start: int = 0) -> list[dict[str, Any]]:
        return [
            {"id": str(start + i), "componentId": "keboola.sandboxes", "type": "snowflake"}
            for i in range(n)
        ]

    def test_single_short_page_makes_one_request(self, httpx_mock) -> None:
        from keboola_agent_cli.constants import DATA_SCIENCE_APPS_PAGE_SIZE as size

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset=0",
            json=[{"id": "1", "componentId": "keboola.data-apps"}],
        )
        with self._client() as client:
            apps = client.list_apps()

        assert [a["id"] for a in apps] == ["1"]
        assert len(httpx_mock.get_requests()) == 1

    def test_pages_until_short_page_and_returns_later_data_apps(self, httpx_mock) -> None:
        from keboola_agent_cli.constants import DATA_SCIENCE_APPS_PAGE_SIZE as size

        data_apps = [
            {"id": "d1", "componentId": "keboola.data-apps", "configId": "c1"},
            {"id": "d2", "componentId": "keboola.data-apps", "configId": "c2"},
        ]
        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset=0",
            json=self._sandboxes(size),
        )
        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset={size}",
            json=[*self._sandboxes(3, start=size), *data_apps],
        )
        with self._client() as client:
            apps = client.list_apps()

        assert len(apps) == size + 5
        assert [a["id"] for a in apps if a["componentId"] == "keboola.data-apps"] == ["d1", "d2"]
        assert [dict(r.url.params) for r in httpx_mock.get_requests()] == [
            {"limit": str(size), "offset": "0"},
            {"limit": str(size), "offset": str(size)},
        ]

    def test_exact_full_last_page_is_followed_by_empty_page(self, httpx_mock) -> None:
        from keboola_agent_cli.constants import DATA_SCIENCE_APPS_PAGE_SIZE as size

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset=0",
            json=self._sandboxes(size),
        )
        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset={size}",
            json=[],
        )
        with self._client() as client:
            apps = client.list_apps()

        assert len(apps) == size
        assert len(httpx_mock.get_requests()) == 2

    def test_page_cap_stops_a_server_that_ignores_offset(self, httpx_mock, caplog) -> None:
        httpx_mock.add_response(json=self._sandboxes(2), is_reusable=True)
        with (
            patch("keboola_agent_cli.data_science_client.DATA_SCIENCE_APPS_PAGE_SIZE", 2),
            patch("keboola_agent_cli.data_science_client.DATA_SCIENCE_APPS_MAX_PAGES", 3),
            caplog.at_level(logging.WARNING, logger="keboola_agent_cli.data_science_client"),
            self._client() as client,
        ):
            apps = client.list_apps()

        assert len(apps) == 6
        assert len(httpx_mock.get_requests()) == 3
        assert [
            r.getMessage()
            for r in caplog.records
            if r.name == "keboola_agent_cli.data_science_client"
        ] == ["GET /v2/apps: stopped after 3 pages of 2; the listing may be incomplete"]

    def test_error_on_a_later_page_raises_with_no_partial_result(self, httpx_mock) -> None:
        """A page that still fails after the client's retries fails the whole listing."""
        from keboola_agent_cli.constants import DATA_SCIENCE_APPS_PAGE_SIZE as size
        from keboola_agent_cli.constants import MAX_RETRIES

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset=0",
            json=self._sandboxes(size),
        )
        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset={size}",
            status_code=503,
            json={"error": "Service Unavailable"},
            is_reusable=True,
        )
        with (
            patch("keboola_agent_cli.http_base.time.sleep"),
            self._client() as client,
            pytest.raises(KeboolaApiError) as excinfo,
        ):
            client.list_apps()

        assert excinfo.value.status_code == 503
        assert len(httpx_mock.get_requests()) == 1 + MAX_RETRIES

    def test_sync_type_lookup_finds_a_data_app_on_page_two(self, httpx_mock) -> None:
        """``load_data_app_types`` (sync pull) reads the type through the paged listing."""
        from keboola_agent_cli.constants import DATA_SCIENCE_APPS_PAGE_SIZE as size
        from keboola_agent_cli.data_science_client import DataScienceClient
        from keboola_agent_cli.services._sync_data_app import load_data_app_types

        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset=0",
            json=self._sandboxes(size),
        )
        httpx_mock.add_response(
            url=f"{self.DATA_SCIENCE_BASE}/v2/apps?limit={size}&offset={size}",
            json=[
                {
                    "id": "d1",
                    "componentId": "keboola.data-apps",
                    "configId": "c1",
                    "type": "python-js",
                }
            ],
        )
        project = ProjectConfig(stack_url="https://connection.keboola.com", token=TEST_TOKEN)

        types = load_data_app_types(DataScienceClient, project, [{"id": "keboola.data-apps"}])

        assert types == {"c1": "python-js"}


class TestDataAppListFiltersWorkspaces:
    """``list_data_apps`` keeps only ``keboola.data-apps`` rows from the full listing."""

    def test_sandboxes_dropped_data_apps_kept(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        service, ds_mock, storage_mock, _enc = _make_service(store)
        ds_mock.list_apps.return_value = [
            *[
                {"id": str(i), "componentId": "keboola.sandboxes", "type": "snowflake"}
                for i in range(300)
            ],
            {"id": "d1", "componentId": "keboola.data-apps", "configId": "c1", "type": "python-js"},
        ]
        storage_mock.list_component_configs.return_value = [{"id": "c1", "name": "App"}]

        result = service.list_data_apps(aliases=["prod"])

        assert result["errors"] == []
        assert [a["app_id"] for a in result["apps"]] == ["d1"]
