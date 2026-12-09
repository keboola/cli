"""Tests for WorkspaceService - workspace lifecycle management.

Tests cover CRUD operations, table loading, SQL query execution,
create-from-transformation workflow, branch resolution, and
multi-project parallel listing.
"""

import re
from pathlib import Path
from unittest.mock import ANY, MagicMock

import httpx
import pytest

from helpers import setup_single_project, setup_two_projects
from keboola_agent_cli import client as client_module
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import WORKSPACE_LOAD_JOB_MAX_WAIT
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.services import workspace_service as workspace_service_module
from keboola_agent_cli.services._workspace_load_plan import plan_auto_load_type
from keboola_agent_cli.services.workspace_service import (
    WorkspaceService,
    _classify_qs_compatibility,
)

SAMPLE_TOKEN_VERIFY = TokenVerifyResponse(
    token_id="12345",
    token_description="Test Token",
    project_id=258,
    project_name="Production",
    owner_name="Production",
    default_backend="snowflake",
)

SAMPLE_TOKEN_VERIFY_BIGQUERY = TokenVerifyResponse(
    token_id="12345",
    token_description="Test Token",
    project_id=258,
    project_name="Production",
    owner_name="Production",
    default_backend="bigquery",
)

SAMPLE_WORKSPACE = {
    "id": 42,
    "readOnlyStorageAccess": True,
    "connection": {
        "backend": "snowflake",
        "host": "account.snowflakecomputing.com",
        "warehouse": "KEBOOLA_PROD",
        "database": "KEBOOLA_258",
        "schema": "WORKSPACE_42",
        "user": "KEBOOLA_WORKSPACE_42",
        "password": "s3cret!Passw0rd",
    },
    "created": "2025-09-10T14:00:00Z",
}

SAMPLE_WORKSPACE_NO_PASSWORD = {
    "id": 42,
    "connection": {
        "backend": "snowflake",
        "host": "account.snowflakecomputing.com",
        "warehouse": "KEBOOLA_PROD",
        "database": "KEBOOLA_258",
        "schema": "WORKSPACE_42",
        "user": "KEBOOLA_WORKSPACE_42",
    },
    "created": "2025-09-10T14:00:00Z",
}

SAMPLE_WORKSPACE_LIST = [
    {
        "id": 42,
        "name": "my-workspace",
        "connection": {
            "backend": "snowflake",
            "host": "account.snowflakecomputing.com",
            "schema": "WORKSPACE_42",
            "user": "KEBOOLA_WORKSPACE_42",
        },
        "created": "2025-09-10T14:00:00Z",
        "component": "keboola.snowflake-transformation",
        "configurationId": "123",
    },
    {
        "id": 99,
        "name": "",
        "connection": {
            "backend": "snowflake",
            "host": "account.snowflakecomputing.com",
            "schema": "WORKSPACE_99",
            "user": "KEBOOLA_WORKSPACE_99",
        },
        "created": "2025-09-11T08:30:00Z",
        "component": None,
        "configurationId": None,
    },
]

SAMPLE_BRANCHES = [
    {"id": 100, "name": "main", "isDefault": True},
    {"id": 200, "name": "feature-x", "isDefault": False},
]


class TestCreateWorkspace:
    """Tests for WorkspaceService.create_workspace()."""

    def test_create_workspace_success(self, tmp_config_dir: Path) -> None:
        """create_workspace returns workspace details including Snowflake key-pair credentials."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {
            "id": "cfg-123",
            "name": "test-ws",
        }
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(
            alias="prod", name="test-ws", backend="snowflake", read_only=True
        )

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert result["name"] == "test-ws"
        assert result["config_id"] == "cfg-123"
        assert result["governed"] is False
        assert result["backend"] == "snowflake"
        assert result["host"] == "account.snowflakecomputing.com"
        assert result["warehouse"] == "KEBOOLA_PROD"
        assert result["database"] == "KEBOOLA_258"
        assert result["schema"] == "WORKSPACE_42"
        assert result["user"] == "KEBOOLA_WORKSPACE_42"
        assert result["password"] == "s3cret!Passw0rd"
        assert result["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
        assert result["read_only"] is True
        assert "Save the private key" in result["message"]

        mock_client.create_sandbox_config.assert_called_once_with(
            name="test-ws",
            description="Created by kbagent CLI",
            branch_id=123,
        )
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=123,
            component_id="keboola.sandboxes",
            config_id="cfg-123",
            backend="snowflake",
            login_type="snowflake-person-keypair",
            public_key=ANY,
            read_only=None,
        )
        public_key = mock_client.create_config_workspace.call_args.kwargs["public_key"]
        assert public_key.startswith("-----BEGIN PUBLIC KEY-----")
        # close() called twice: once in _resolve_branch_id, once in create_workspace
        assert mock_client.close.call_count == 2

    @pytest.mark.parametrize(
        ("backend", "read_only"),
        [("snowflake", True), ("Snowflake", False), ("bigquery", False)],
        ids=["ro", "rw-cased", "bigquery"],
    )
    def test_create_workspace_governed(
        self, tmp_config_dir: Path, backend: str, read_only: bool
    ) -> None:
        """--governed asks for loginType governed, sends no key and returns no credentials."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-123", "name": "gov-ws"}
        mock_client.create_config_workspace.return_value = {
            "id": 77,
            "name": "gov-ws",
            "readOnlyStorageAccess": read_only,
            "connection": {
                "backend": backend.lower(),
                "host": "account.snowflakecomputing.com",
                "schema": "WORKSPACE_77",
                "user": "",
                "loginType": "governed",
            },
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.create_workspace(
            alias="prod", name="gov-ws", backend=backend, read_only=read_only, governed=True
        )

        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=123,
            component_id="keboola.sandboxes",
            config_id="cfg-123",
            backend=backend,
            login_type="governed",
            public_key=None,
            read_only=None if read_only else False,
        )
        assert result["governed"] is True
        assert result["login_type"] == "governed"
        assert result["read_only"] is read_only
        assert "private_key" not in result
        assert result["password"] == ""
        assert "no credentials" in result["message"]
        assert "Save the" not in result["message"]

    @pytest.mark.parametrize(
        ("delete_fails", "rolled_back", "config_trashed", "expected"),
        [
            (False, True, True, "It was deleted."),
            (True, False, False, "could not be deleted"),
        ],
        ids=["workspace-deleted", "workspace-delete-fails"],
    )
    def test_create_workspace_governed_that_comes_back_with_a_login_fails(
        self,
        tmp_config_dir: Path,
        delete_fails: bool,
        rolled_back: bool,
        config_trashed: bool,
        expected: str,
    ) -> None:
        """A workspace with credentials is no governed workspace: delete it, trash the config, fail."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE
        if delete_fails:
            mock_client.delete_workspace.side_effect = KeboolaApiError(
                message="boom", status_code=500, error_code=ErrorCode.API_ERROR
            )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError, match=expected) as excinfo:
            svc.create_workspace(alias="prod", name="ws", backend="snowflake", governed=True)

        assert excinfo.value.error_code == ErrorCode.API_ERROR
        assert excinfo.value.details["workspace_id"] == 42
        assert excinfo.value.details["workspace_rolled_back"] is rolled_back
        mock_client.delete_workspace.assert_called_once_with(42, branch_id=123)
        # Config is trashed only once the workspace is gone; a workspace that stays keeps its config.
        assert mock_client.delete_config.called is config_trashed

    @pytest.mark.parametrize(
        ("backend", "default_backend", "ui_mode", "expected"),
        [
            ("synapse", None, False, "only on Snowflake and BigQuery"),
            (None, "exasol", False, "only on Snowflake and BigQuery"),
            ("snowflake", None, True, "cannot be combined with --ui"),
            ("bigquery", None, True, "cannot be combined with --ui"),
        ],
        ids=["synapse", "detected-exasol", "ui", "ui-wins-over-backend"],
    )
    def test_create_workspace_governed_refused_before_anything_is_created(
        self,
        tmp_config_dir: Path,
        backend: str | None,
        default_backend: str | None,
        ui_mode: bool,
        expected: str,
    ) -> None:
        """An unsupported --governed combination is a usage error before a sandbox config exists."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.verify_token.return_value.default_backend = default_backend

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError, match=expected) as excinfo:
            svc.create_workspace(
                alias="prod", name="ws", backend=backend, ui_mode=ui_mode, governed=True
            )

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        mock_client.create_sandbox_config.assert_not_called()
        mock_client.create_config_workspace.assert_not_called()

    @pytest.mark.parametrize(
        ("requested", "stored"),
        [(False, False), (False, True), (True, True), (True, False)],
        ids=["no-read-only", "storage-overrides", "default-ro", "default-rw"],
    )
    def test_create_workspace_sends_read_only_and_reports_the_stored_value(
        self, tmp_config_dir: Path, requested: bool, stored: bool
    ) -> None:
        """--no-read-only reaches Storage, --read-only sends nothing; the result says what Storage stored (#835)."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-123", "name": "ws"}
        mock_client.create_config_workspace.return_value = {
            **SAMPLE_WORKSPACE,
            "readOnlyStorageAccess": stored,
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.create_workspace(
            alias="prod", name="ws", backend="snowflake", read_only=requested
        )

        sent = mock_client.create_config_workspace.call_args.kwargs["read_only"]
        assert sent is (None if requested else False)
        assert result["read_only"] is stored

    def test_create_workspace_no_read_only_with_ui_refused_before_anything_is_created(
        self, tmp_config_dir: Path
    ) -> None:
        """The Queue job cannot drop read-only access, so --no-read-only with --ui is a usage error."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError, match="cannot be combined with --ui") as excinfo:
            svc.create_workspace(
                alias="prod", name="ws", backend="snowflake", read_only=False, ui_mode=True
            )

        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        mock_client.create_sandbox_config.assert_not_called()
        mock_client.create_job.assert_not_called()

    def test_create_workspace_unknown_project(self, tmp_config_dir: Path) -> None:
        """create_workspace raises ConfigError for an unknown alias."""
        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store)

        with pytest.raises(ConfigError, match="Project 'nonexistent' not found"):
            svc.create_workspace(alias="nonexistent")

    def test_create_workspace_api_error(self, tmp_config_dir: Path) -> None:
        """create_workspace propagates KeboolaApiError from the client."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.side_effect = KeboolaApiError(
            message="Quota exceeded",
            error_code="QUOTA_EXCEEDED",
            status_code=403,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Quota exceeded"):
            svc.create_workspace(alias="prod")

    def test_create_workspace_in_dev_branch(self, tmp_config_dir: Path) -> None:
        """create_workspace uses active_branch_id for sandbox config endpoint."""
        mock_client = MagicMock()
        mock_client.create_sandbox_config.return_value = {
            "id": "cfg-456",
            "name": "branch-ws",
        }
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE

        store = ConfigStore(config_dir=tmp_config_dir)
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com",
                token="901-xxx",
                project_name="Production",
                project_id=258,
                active_branch_id=200,
            ),
        )
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="branch-ws", backend="snowflake")

        assert result["config_id"] == "cfg-456"
        # Sandbox config must be created in the dev branch
        mock_client.create_sandbox_config.assert_called_once_with(
            name="branch-ws",
            description="Created by kbagent CLI",
            branch_id=200,
        )
        # Config workspace must also use the dev branch
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=200,
            component_id="keboola.sandboxes",
            config_id="cfg-456",
            backend="snowflake",
            login_type="snowflake-person-keypair",
            public_key=ANY,
            read_only=None,
        )
        public_key = mock_client.create_config_workspace.call_args.kwargs["public_key"]
        assert public_key.startswith("-----BEGIN PUBLIC KEY-----")


class TestAutoDetectBackend:
    """Tests for automatic backend detection when --backend is omitted."""

    def test_create_workspace_snowflake_uses_person_keypair_login_type(
        self, tmp_config_dir: Path
    ) -> None:
        """Snowflake sandbox workspaces request the Query-Service-compatible login type."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws")

        assert result["backend"] == "snowflake"
        assert result["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
        call_kwargs = mock_client.create_config_workspace.call_args.kwargs
        assert call_kwargs["branch_id"] == 123
        assert call_kwargs["component_id"] == "keboola.sandboxes"
        assert call_kwargs["config_id"] == "cfg-1"
        assert call_kwargs["backend"] == "snowflake"
        assert call_kwargs["login_type"] == "snowflake-person-keypair"
        assert call_kwargs["public_key"].startswith("-----BEGIN PUBLIC KEY-----")

    def test_create_workspace_bigquery_requests_default_login_type(
        self, tmp_config_dir: Path
    ) -> None:
        """BigQuery sandbox workspaces request loginType ``default`` -- the only
        BigQuery loginType and the one the Query Service accepts (since v0.58.0,
        matching keboola-mcp-server). No key pair: BigQuery uses service-account
        credentials, not RSA keys."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY_BIGQUERY
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = {
            "id": 42,
            "connection": {
                "backend": "bigquery",
                "schema": "WORKSPACE_42",
            },
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws")

        assert result["backend"] == "bigquery"
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=123,
            component_id="keboola.sandboxes",
            config_id="cfg-1",
            backend="bigquery",
            login_type="default",
            public_key=None,
            read_only=None,
        )

    def test_create_workspace_auto_detects_snowflake(self, tmp_config_dir: Path) -> None:
        """create_workspace auto-detects snowflake backend from project."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws")

        assert result["backend"] == "snowflake"
        mock_client.verify_token.assert_called_once()
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=123,
            component_id="keboola.sandboxes",
            config_id="cfg-1",
            backend="snowflake",
            login_type="snowflake-person-keypair",
            public_key=ANY,
            read_only=None,
        )
        public_key = mock_client.create_config_workspace.call_args.kwargs["public_key"]
        assert public_key.startswith("-----BEGIN PUBLIC KEY-----")

    def test_create_workspace_auto_detects_bigquery(self, tmp_config_dir: Path) -> None:
        """create_workspace auto-detects bigquery backend from project."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY_BIGQUERY
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        bq_workspace = {
            "id": 42,
            "connection": {
                "backend": "bigquery",
                "schema": "WORKSPACE_42",
            },
        }
        mock_client.create_config_workspace.return_value = bq_workspace

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws")

        assert result["backend"] == "bigquery"
        mock_client.verify_token.assert_called_once()
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=123,
            component_id="keboola.sandboxes",
            config_id="cfg-1",
            backend="bigquery",
            login_type="default",
            public_key=None,
            read_only=None,
        )

    def test_explicit_backend_skips_auto_detect(self, tmp_config_dir: Path) -> None:
        """When --backend is passed explicitly, verify_token is NOT called."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws", backend="snowflake")

        assert result["backend"] == "snowflake"
        mock_client.verify_token.assert_not_called()

    def test_from_transformation_auto_detects_bigquery(self, tmp_config_dir: Path) -> None:
        """create_from_transformation auto-detects bigquery backend."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY_BIGQUERY
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "456",
            "configuration": {
                "storage": {
                    "input": {
                        "tables": [
                            {"source": "in.c-main.orders", "destination": "orders"},
                        ],
                    },
                },
            },
        }
        mock_client.create_config_workspace.return_value = {
            "id": 55,
            "connection": {
                "backend": "bigquery",
                "schema": "WORKSPACE_55",
                "password": "secret",
            },
        }
        mock_client.load_workspace_tables.return_value = {"id": 888, "status": "success"}

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_from_transformation(
            alias="prod",
            component_id="keboola.snowflake-transformation",
            config_id="456",
        )

        assert result["backend"] == "bigquery"
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=100,
            component_id="keboola.snowflake-transformation",
            config_id="456",
            backend="bigquery",
            login_type="default",
            public_key=None,
        )


class TestListWorkspacesSingleProject:
    """Tests for WorkspaceService.list_workspaces() with a single project."""

    def test_list_workspaces_single_project(self, tmp_config_dir: Path) -> None:
        """list_workspaces returns workspaces annotated with project alias."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.list_workspaces.return_value = SAMPLE_WORKSPACE_LIST

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])
        workspaces = result["workspaces"]
        errors = result["errors"]

        assert errors == []
        assert len(workspaces) == 2
        assert workspaces[0]["project_alias"] == "prod"
        assert workspaces[0]["id"] == 42
        assert workspaces[0]["name"] == "my-workspace"
        assert workspaces[0]["backend"] == "snowflake"
        assert workspaces[0]["component_id"] == "keboola.snowflake-transformation"
        assert workspaces[0]["config_id"] == "123"
        assert workspaces[1]["id"] == 99
        assert workspaces[1]["name"] == ""
        assert workspaces[1]["component_id"] == ""
        assert workspaces[1]["config_id"] == ""

    def test_list_workspaces_empty(self, tmp_config_dir: Path) -> None:
        """list_workspaces returns empty list when no workspaces exist."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.list_workspaces.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])
        assert result["workspaces"] == []
        assert result["errors"] == []


class TestListWorkspacesNameResolution:
    """Tests for workspace name resolution from sandbox configs."""

    def test_list_workspaces_resolves_user_given_names(self, tmp_config_dir: Path) -> None:
        """list_workspaces shows user-given name from sandbox config, not internal name."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 42,
                "name": "WORKSPACE_42",
                "connection": {"backend": "snowflake", "schema": "WORKSPACE_42"},
                "created": "2025-09-10T14:00:00Z",
                "component": "keboola.sandboxes",
                "configurationId": "cfg-100",
            },
            {
                "id": 99,
                "name": "WORKSPACE_99",
                "connection": {"backend": "snowflake", "schema": "WORKSPACE_99"},
                "created": "2025-09-11T08:30:00Z",
                "component": None,
                "configurationId": None,
            },
        ]
        mock_client.list_component_configs.return_value = [
            {"id": "cfg-100", "name": "my-debug-workspace"},
            {"id": "cfg-200", "name": "another-workspace"},
        ]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])
        workspaces = result["workspaces"]

        # Workspace with configurationId gets the user-given name
        assert workspaces[0]["name"] == "my-debug-workspace"
        # Workspace without configurationId falls back to internal name
        assert workspaces[1]["name"] == "WORKSPACE_99"

    def test_list_workspaces_falls_back_on_config_fetch_error(self, tmp_config_dir: Path) -> None:
        """list_workspaces shows internal name when sandbox config fetch fails."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 42,
                "name": "WORKSPACE_42",
                "connection": {"backend": "snowflake", "schema": "WORKSPACE_42"},
                "created": "2025-09-10T14:00:00Z",
                "component": "keboola.sandboxes",
                "configurationId": "cfg-100",
            },
        ]
        mock_client.list_component_configs.side_effect = KeboolaApiError(
            message="Forbidden", error_code="ACCESS_DENIED", status_code=403
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])
        # Falls back to internal name gracefully
        assert result["workspaces"][0]["name"] == "WORKSPACE_42"
        assert result["errors"] == []


class TestListWorkspacesMultiProject:
    """Tests for WorkspaceService.list_workspaces() with multiple projects."""

    def test_list_workspaces_multi_project(self, tmp_config_dir: Path) -> None:
        """list_workspaces aggregates workspaces from all projects."""

        def make_client(url: str, token: str) -> MagicMock:
            mock = MagicMock()
            mock.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
            if token == "901-xxx":
                mock.list_workspaces.return_value = SAMPLE_WORKSPACE_LIST
            else:
                mock.list_workspaces.return_value = [
                    {
                        "id": 200,
                        "connection": {
                            "backend": "snowflake",
                            "host": "dev.snowflakecomputing.com",
                            "schema": "WORKSPACE_200",
                            "user": "KEBOOLA_WORKSPACE_200",
                        },
                        "created": "2025-09-12T12:00:00Z",
                        "configurationId": {},
                    },
                ]
            return mock

        store = setup_two_projects(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=make_client,
        )

        result = svc.list_workspaces()
        workspaces = result["workspaces"]
        errors = result["errors"]

        assert errors == []
        assert len(workspaces) == 3

        dev_workspaces = [w for w in workspaces if w["project_alias"] == "dev"]
        prod_workspaces = [w for w in workspaces if w["project_alias"] == "prod"]
        assert len(dev_workspaces) == 1
        assert len(prod_workspaces) == 2


class TestListWorkspacesWithError:
    """Tests for error handling in WorkspaceService.list_workspaces()."""

    def test_list_workspaces_one_project_fails(self, tmp_config_dir: Path) -> None:
        """When one project fails, the other still returns results."""

        def make_client(url: str, token: str) -> MagicMock:
            mock = MagicMock()
            mock.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
            if token == "901-xxx":
                mock.list_workspaces.return_value = SAMPLE_WORKSPACE_LIST
            else:
                mock.list_workspaces.side_effect = KeboolaApiError(
                    message="Connection refused",
                    error_code="CONNECTION_ERROR",
                    status_code=0,
                    retryable=True,
                )
            return mock

        store = setup_two_projects(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=make_client,
        )

        result = svc.list_workspaces()
        workspaces = result["workspaces"]
        errors = result["errors"]

        assert len(workspaces) == 2
        assert all(w["project_alias"] == "prod" for w in workspaces)
        assert len(errors) == 1
        assert errors[0]["project_alias"] == "dev"
        assert errors[0]["error_code"] == "CONNECTION_ERROR"

    def test_list_workspaces_unexpected_error(self, tmp_config_dir: Path) -> None:
        """Unexpected exceptions are captured as UNEXPECTED_ERROR."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.list_workspaces.side_effect = RuntimeError("Something broke")

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])
        assert result["workspaces"] == []
        assert len(result["errors"]) == 1
        assert result["errors"][0]["error_code"] == "UNEXPECTED_ERROR"
        assert "Something broke" in result["errors"][0]["message"]


class TestGetWorkspace:
    """Tests for WorkspaceService.get_workspace()."""

    def test_get_workspace_success(self, tmp_config_dir: Path) -> None:
        """get_workspace returns workspace details without password."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = SAMPLE_WORKSPACE_NO_PASSWORD

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.get_workspace(alias="prod", workspace_id=42)

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert result["backend"] == "snowflake"
        assert result["host"] == "account.snowflakecomputing.com"
        assert result["schema"] == "WORKSPACE_42"
        assert result["user"] == "KEBOOLA_WORKSPACE_42"
        assert result["created"] == "2025-09-10T14:00:00Z"
        assert "password" not in result

        mock_client.get_workspace.assert_called_once_with(42, branch_id=123)
        # close() called twice: once in _resolve_branch_id, once in get_workspace
        assert mock_client.close.call_count == 2

    def test_get_workspace_not_found(self, tmp_config_dir: Path) -> None:
        """get_workspace propagates 404 KeboolaApiError."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.side_effect = KeboolaApiError(
            message="Workspace not found",
            error_code="NOT_FOUND",
            status_code=404,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Workspace not found"):
            svc.get_workspace(alias="prod", workspace_id=999)


class TestDeleteWorkspace:
    """Tests for WorkspaceService.delete_workspace()."""

    def test_delete_workspace_success(self, tmp_config_dir: Path) -> None:
        """delete_workspace calls the API and returns confirmation."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = {
            "component": "keboola.sandboxes",
            "configurationId": "cfg-123",
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.delete_workspace(alias="prod", workspace_id=42)

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert "deleted" in result["message"]
        mock_client.get_workspace.assert_called_once_with(42, branch_id=123)
        mock_client.delete_workspace.assert_called_once_with(42, branch_id=123)
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-123", branch_id=123
        )
        # close() called twice: once in _resolve_branch_id, once in delete_workspace
        assert mock_client.close.call_count == 2

    def test_delete_workspace_api_error(self, tmp_config_dir: Path) -> None:
        """delete_workspace propagates KeboolaApiError from delete call."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        # get_workspace fails (workspace lookup), but delete_workspace also fails
        mock_client.get_workspace.side_effect = KeboolaApiError(
            message="Workspace not found",
            error_code="NOT_FOUND",
            status_code=404,
            retryable=False,
        )
        mock_client.delete_workspace.side_effect = KeboolaApiError(
            message="Workspace not found",
            error_code="NOT_FOUND",
            status_code=404,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Workspace not found"):
            svc.delete_workspace(alias="prod", workspace_id=999)

    def test_delete_foreign_workspace_with_limited_token(self, tmp_config_dir: Path) -> None:
        """The Storage reach-rule 403 names the creator token and how to delete the workspace."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = {
            "component": "keboola.sandboxes",
            "configurationId": "cfg-123",
            "creatorToken": {"id": 555, "description": "someone else"},
        }
        mock_client.delete_workspace.side_effect = KeboolaApiError(
            message="Access denied (token: 901-...): The reach rule refuses this operation.",
            error_code=ErrorCode.ACCESS_DENIED,
            status_code=403,
            details={"api_error_code": "storage.tokens.customRoleReachRefused"},
        )
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            svc.delete_workspace(alias="prod", workspace_id=42)

        err = excinfo.value
        assert err.error_code == ErrorCode.ACCESS_DENIED
        assert err.status_code == 403
        assert "created by another token (creator token 555)" in err.message
        assert "canManageBuckets" in err.message
        assert "The reach rule refuses this operation." in err.message
        assert err.details["creator_token_id"] == 555
        assert err.details["workspace_id"] == 42
        assert err.details["api_error_code"] == "storage.tokens.customRoleReachRefused"
        assert err.retryable is False
        mock_client.delete_config.assert_not_called()

    def test_delete_foreign_workspace_creator_unknown(self, tmp_config_dir: Path) -> None:
        """A workspace the token cannot read: the message has no creator token, the hint stays."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.side_effect = _api_error(403, ErrorCode.ACCESS_DENIED)
        mock_client.delete_workspace.side_effect = KeboolaApiError(
            message="Access denied.",
            error_code=ErrorCode.ACCESS_DENIED,
            status_code=403,
            details={"api_error_code": "storage.tokens.customRoleReachRefused"},
        )
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            svc.delete_workspace(alias="prod", workspace_id=42)

        err = excinfo.value
        assert "Workspace 42 was created by another token. A token without" in err.message
        assert "creator token" not in err.message
        assert "ask a project administrator to delete it" in err.message
        assert err.details["creator_token_id"] is None
        mock_client.delete_config.assert_not_called()

    def test_delete_foreign_workspace_real_client_keeps_api_code(
        self, tmp_config_dir: Path, httpx_mock
    ) -> None:
        """Real client: the 403 body's ``code`` reaches the service as ``api_error_code``."""
        httpx_mock.add_response(
            url=re.compile(r".*/workspaces/42\?async=true$"),
            method="DELETE",
            status_code=403,
            json={
                "error": "The reach rule refuses this operation.",
                "code": "storage.tokens.customRoleReachRefused",
            },
        )
        real_client = client_module.KeboolaClient(
            stack_url="https://connection.keboola.com", token="901-x-y"
        )
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = {"creatorToken": {"id": 555}}
        mock_client.delete_workspace.side_effect = real_client.delete_workspace
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            svc.delete_workspace(alias="prod", workspace_id=42)
        real_client.close()

        err = excinfo.value
        assert err.error_code == ErrorCode.ACCESS_DENIED
        assert "(creator token 555)" in err.message
        assert err.details["api_error_code"] == "storage.tokens.customRoleReachRefused"

    def test_delete_workspace_other_403_unchanged(self, tmp_config_dir: Path) -> None:
        """A 403 with another API code is passed through as it was."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = {}
        original = _api_error(403, ErrorCode.ACCESS_DENIED)
        original.details = {"api_error_code": "accessDenied"}
        mock_client.delete_workspace.side_effect = original
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as excinfo:
            svc.delete_workspace(alias="prod", workspace_id=42)

        assert excinfo.value is original

    def test_delete_workspace_in_dev_branch(self, tmp_config_dir: Path) -> None:
        """delete_workspace uses active_branch_id for config deletion."""
        mock_client = MagicMock()
        mock_client.get_workspace.return_value = {
            "component": "keboola.sandboxes",
            "configurationId": "cfg-789",
        }

        store = ConfigStore(config_dir=tmp_config_dir)
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com",
                token="901-xxx",
                project_name="Production",
                project_id=258,
                active_branch_id=200,
            ),
        )
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.delete_workspace(alias="prod", workspace_id=42)

        assert result["workspace_id"] == 42
        mock_client.get_workspace.assert_called_once_with(42, branch_id=200)
        mock_client.delete_workspace.assert_called_once_with(42, branch_id=200)
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-789", branch_id=200
        )


def _drop_timeout() -> KeboolaApiError:
    """The client's wait timeout on a ``workspaceDrop`` job."""
    return KeboolaApiError(
        message="Storage workspace drop job 77 did not finish within 300s.",
        error_code=ErrorCode.STORAGE_JOB_TIMEOUT,
        status_code=504,
        retryable=False,
        details={"job_id": 77},
    )


def _not_found(message: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=message, error_code=ErrorCode.NOT_FOUND, status_code=404, retryable=False
    )


class TestDeleteWorkspaceDropTimeout:
    """A drop job that outlasts the wait must not leave the sandbox config behind."""

    @staticmethod
    def _service(tmp_config_dir: Path, mock_client: MagicMock) -> WorkspaceService:
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.get_workspace.return_value = {
            "component": "keboola.sandboxes",
            "configurationId": "cfg-123",
        }
        mock_client.delete_workspace.side_effect = _drop_timeout()
        return WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

    def test_timeout_trashes_config_and_reports_job(self, tmp_config_dir: Path) -> None:
        """The config goes to the trash; the error names the job and is not retryable."""
        mock_client = MagicMock()
        mock_client.get_config_detail.return_value = {"id": "cfg-123", "isDeleted": False}
        svc = self._service(tmp_config_dir, mock_client)

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.delete_workspace(alias="prod", workspace_id=42)

        exc = exc_info.value
        assert exc.error_code == ErrorCode.STORAGE_JOB_TIMEOUT
        assert exc.retryable is False
        assert exc.details["job_id"] == 77
        assert exc.details["workspace_id"] == 42
        assert exc.details["branch_id"] == 123
        assert exc.details["sandbox_config_id"] == "cfg-123"
        assert exc.details["sandbox_config_trashed"] is True
        assert "cleanup_command" not in exc.details
        assert "kbagent storage job-detail --project prod --job-id 77 --wait" in exc.message
        assert "workspace gc" in exc.message
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-123", branch_id=123
        )

    def test_timeout_with_failed_config_trash_names_cleanup(self, tmp_config_dir: Path) -> None:
        """A config that could not be trashed is named with the command that removes it."""
        mock_client = MagicMock()
        mock_client.get_config_detail.return_value = {"id": "cfg-123"}
        mock_client.delete_config.side_effect = KeboolaApiError(
            message="Service unavailable",
            error_code=ErrorCode.API_ERROR,
            status_code=503,
            retryable=True,
        )
        svc = self._service(tmp_config_dir, mock_client)

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.delete_workspace(alias="prod", workspace_id=42)

        exc = exc_info.value
        assert exc.error_code == ErrorCode.STORAGE_JOB_TIMEOUT
        assert exc.details["sandbox_config_trashed"] is False
        command = (
            "kbagent config delete --project prod --component-id keboola.sandboxes "
            "--config-id cfg-123 --branch 123"
        )
        assert exc.details["cleanup_command"] == command
        assert command in exc.message

    def test_rerun_never_deletes_a_trashed_config_again(self, tmp_config_dir: Path) -> None:
        """A re-run after the timeout finds the config in the trash and sends no DELETE.

        A second DELETE on a trashed configuration purges it permanently.
        """
        mock_client = MagicMock()
        mock_client.get_config_detail.side_effect = _not_found("Configuration not found")
        mock_client.list_deleted_configs.return_value = [{"id": "cfg-123"}]
        svc = self._service(tmp_config_dir, mock_client)
        mock_client.delete_workspace.side_effect = None

        svc.delete_workspace(alias="prod", workspace_id=42)

        mock_client.delete_workspace.assert_called_once_with(42, branch_id=123)
        mock_client.delete_config.assert_not_called()

    def test_timeout_on_non_sandbox_workspace_has_no_config_keys(
        self, tmp_config_dir: Path
    ) -> None:
        """A workspace without a sandbox config only gets the job hint."""
        mock_client = MagicMock()
        svc = self._service(tmp_config_dir, mock_client)
        mock_client.get_workspace.return_value = {
            "component": "keboola.snowflake-transformation",
            "configurationId": "tr-1",
        }

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.delete_workspace(alias="prod", workspace_id=42)

        assert exc_info.value.error_code == ErrorCode.STORAGE_JOB_TIMEOUT
        assert "sandbox_config_id" not in exc_info.value.details
        mock_client.delete_config.assert_not_called()


class TestResetPassword:
    """Tests for WorkspaceService.reset_password()."""

    def test_reset_password_success(self, tmp_config_dir: Path) -> None:
        """reset_password returns the new password."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.reset_workspace_password.return_value = {
            "password": "n3wS3cret!Pwd",
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.reset_password(alias="prod", workspace_id=42)

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert result["password"] == "n3wS3cret!Pwd"
        assert "Password reset" in result["message"]
        assert "Save the new password" in result["message"]

        mock_client.reset_workspace_password.assert_called_once_with(42, branch_id=123)
        # close() called twice: once in _resolve_branch_id, once in reset_password
        assert mock_client.close.call_count == 2


def _table_detail(
    backend: str = "snowflake",
    size_bytes: int | None = 2048,
    has_external_schema: bool = False,
    is_linked: bool = False,
    is_alias: bool = False,
    alias_columns_auto_sync: bool = True,
    alias_filter: dict | None = None,
) -> dict:
    """Build a Storage table-detail body with only the clone-relevant fields."""
    return {
        "id": "in.c-main.orders",
        "dataSizeBytes": size_bytes,
        "isAlias": is_alias,
        "aliasColumnsAutoSync": alias_columns_auto_sync,
        "aliasFilter": alias_filter,
        "bucket": {
            "backend": backend,
            "hasExternalSchema": has_external_schema,
            "isLinked": is_linked,
        },
    }


def _make_load_client(
    job_id: int = 777,
    workspace_backend: str = "snowflake",
    table_detail: dict | None = None,
) -> MagicMock:
    """Client mock wired for load_tables: branch, workspace backend, table detail."""
    mock_client = MagicMock()
    mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
    mock_client.get_workspace.return_value = {
        "id": 42,
        "connection": {"backend": workspace_backend},
    }
    mock_client.get_table_detail.return_value = (
        _table_detail() if table_detail is None else table_detail
    )
    mock_client.load_workspace_tables.return_value = {"id": job_id, "status": "success"}
    return mock_client


class TestPlanAutoLoadType:
    """Tests for the pure canClone mirror (services/_workspace_load_plan.py)."""

    def test_same_backend_snowflake_clones(self) -> None:
        plan = plan_auto_load_type("snowflake", "in.c-main.orders", _table_detail())
        assert plan.load_type == "CLONE"
        assert plan.clone_ineligible_reason is None
        assert plan.data_size_bytes == 2048

    def test_bigquery_same_backend_clones(self) -> None:
        plan = plan_auto_load_type(
            "bigquery", "in.c-main.orders", _table_detail(backend="bigquery")
        )
        assert plan.load_type == "CLONE"

    @pytest.mark.parametrize(
        ("workspace_backend", "detail", "expected_reason"),
        [
            (
                "bigquery",
                _table_detail(backend="snowflake"),
                "backend mismatch: table snowflake vs workspace bigquery",
            ),
            (
                "snowflake",
                _table_detail(has_external_schema=True),
                "external schema bucket",
            ),
            (
                "bigquery",
                _table_detail(backend="bigquery", is_linked=True),
                "linked bucket on BigQuery",
            ),
            (
                "snowflake",
                _table_detail(is_alias=True, alias_columns_auto_sync=False),
                "alias without column auto-sync",
            ),
            (
                "snowflake",
                _table_detail(is_alias=True, alias_filter={"column": "x", "values": ["1"]}),
                "filtered alias",
            ),
            (
                "redshift",
                _table_detail(backend="redshift"),
                "workspace backend redshift does not support clone",
            ),
        ],
    )
    def test_copy_fallback_reasons(
        self, workspace_backend: str, detail: dict, expected_reason: str
    ) -> None:
        plan = plan_auto_load_type(workspace_backend, "in.c-main.orders", detail)
        assert plan.load_type == "COPY"
        assert plan.clone_ineligible_reason == expected_reason

    def test_unfiltered_autosync_alias_still_clones(self) -> None:
        """An alias is only ineligible when it filters or drifts from its source."""
        plan = plan_auto_load_type(
            "snowflake",
            "in.c-main.alias",
            _table_detail(is_alias=True, alias_columns_auto_sync=True, alias_filter=None),
        )
        assert plan.load_type == "CLONE"

    def test_linked_bucket_clones_on_snowflake(self) -> None:
        """isLinked only blocks the clone on BigQuery."""
        plan = plan_auto_load_type("snowflake", "in.c-main.orders", _table_detail(is_linked=True))
        assert plan.load_type == "CLONE"

    @pytest.mark.parametrize("raw_size", ["4096", 4096])
    def test_data_size_accepts_numeric_string(self, raw_size: object) -> None:
        detail = {**_table_detail(), "dataSizeBytes": raw_size}
        assert plan_auto_load_type("snowflake", "t", detail).data_size_bytes == 4096

    @pytest.mark.parametrize("raw_size", [None, "not-a-number"])
    def test_data_size_unknown_stays_none(self, raw_size: object) -> None:
        """Unknown size must not become 0 -- that would disarm the guard."""
        detail = {**_table_detail(), "dataSizeBytes": raw_size}
        assert plan_auto_load_type("snowflake", "t", detail).data_size_bytes is None


class TestLoadTables:
    """Tests for WorkspaceService.load_tables()."""

    def test_load_tables_success(self, tmp_config_dir: Path) -> None:
        """load_tables builds table defs and returns job result."""
        mock_client = _make_load_client(job_id=777)

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        tables = ["in.c-main.orders", "in.c-main.customers"]
        result = svc.load_tables(alias="prod", workspace_id=42, tables=tables)

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert result["tables_loaded"] == 2
        assert result["table_ids"] == tables
        assert result["job_id"] == 777
        assert result["job_status"] == "success"
        assert "Loaded 2 table(s)" in result["message"]

        # Verify the table defs built from IDs
        call_args = mock_client.load_workspace_tables.call_args
        assert call_args[0][0] == 42  # workspace_id
        table_defs = call_args[0][1]
        assert len(table_defs) == 2
        assert table_defs[0] == {
            "source": "in.c-main.orders",
            "destination": "orders",
            "loadType": "CLONE",
        }
        assert table_defs[1] == {
            "source": "in.c-main.customers",
            "destination": "customers",
            "loadType": "CLONE",
        }
        assert call_args[1] == {
            "branch_id": 123,
            "preserve": False,
            "max_wait": WORKSPACE_LOAD_JOB_MAX_WAIT,
        }
        # close() called twice: once in _resolve_branch_id, once in load_tables
        assert mock_client.close.call_count == 2

    def test_load_tables_preserve_false(self, tmp_config_dir: Path) -> None:
        """load_tables passes preserve=False to client by default."""
        mock_client = _make_load_client(job_id=778)

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"])

        call_kwargs = mock_client.load_workspace_tables.call_args[1]
        assert call_kwargs["preserve"] is False

    def test_load_tables_preserve_true(self, tmp_config_dir: Path) -> None:
        """load_tables passes preserve=True to client when requested."""
        mock_client = _make_load_client(job_id=779)

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.load_tables(
            alias="prod", workspace_id=42, tables=["in.c-main.orders"], preserve=True
        )

        call_kwargs = mock_client.load_workspace_tables.call_args[1]
        assert call_kwargs["preserve"] is True
        assert result["job_id"] == 779

    def test_load_tables_auto_clone_result_shape(self, tmp_config_dir: Path) -> None:
        """The auto decision is reported per table in the result dict."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"])

        assert result["load_type_requested"] == "auto"
        assert result["tables"] == [
            {
                "table_id": "in.c-main.orders",
                "load_type": "clone",
                "data_size_bytes": 2048,
                "clone_ineligible_reason": None,
            }
        ]
        assert "1 clone" in result["message"]

    def test_load_tables_auto_falls_back_to_copy(self, tmp_config_dir: Path) -> None:
        """A table the backend cannot clone degrades to COPY, with a reason."""
        mock_client = _make_load_client(
            table_detail=_table_detail(backend="snowflake", has_external_schema=True)
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-ext.events"])

        assert result["tables"][0]["load_type"] == "copy"
        assert result["tables"][0]["clone_ineligible_reason"] == "external schema bucket"
        table_defs = mock_client.load_workspace_tables.call_args[0][1]
        assert table_defs[0]["loadType"] == "COPY"

    def test_load_tables_explicit_view_skips_table_detail(self, tmp_config_dir: Path) -> None:
        """An explicit clone/view is sent as asked -- no eligibility lookups."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(
            alias="prod", workspace_id=42, tables=["in.c-main.orders"], load_type="VIEW"
        )

        mock_client.get_table_detail.assert_not_called()
        mock_client.get_workspace.assert_not_called()
        assert result["load_type_requested"] == "view"
        assert mock_client.load_workspace_tables.call_args[0][1][0]["loadType"] == "VIEW"

    def test_load_tables_explicit_clone_skips_table_detail(self, tmp_config_dir: Path) -> None:
        """Explicit clone needs neither eligibility nor size -- nothing is guarded."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        svc.load_tables(
            alias="prod", workspace_id=42, tables=["in.c-main.orders"], load_type="clone"
        )

        mock_client.get_table_detail.assert_not_called()
        assert mock_client.load_workspace_tables.call_args[0][1][0]["loadType"] == "CLONE"

    def test_load_tables_explicit_copy_fetches_size(self, tmp_config_dir: Path) -> None:
        """Explicit COPY still fetches the detail -- the size guard needs it."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(
            alias="prod", workspace_id=42, tables=["in.c-main.orders"], load_type="copy"
        )

        mock_client.get_table_detail.assert_called_once_with("in.c-main.orders", branch_id=123)
        # Backend eligibility is irrelevant for an explicit request.
        mock_client.get_workspace.assert_not_called()
        assert result["tables"][0]["data_size_bytes"] == 2048
        assert result["tables"][0]["clone_ineligible_reason"] is None

    def test_load_tables_invalid_load_type(self, tmp_config_dir: Path) -> None:
        """An unknown load type is rejected before any project is resolved."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.load_tables(
                alias="prod", workspace_id=42, tables=["in.c-main.orders"], load_type="teleport"
            )

        assert exc_info.value.error_code == ErrorCode.INVALID_ARGUMENT
        mock_client.load_workspace_tables.assert_not_called()

    def test_load_tables_size_guard_refuses_without_force(self, tmp_config_dir: Path) -> None:
        """A big COPY with nobody to ask is refused, not started."""
        mock_client = _make_load_client(
            table_detail=_table_detail(backend="bigquery", size_bytes=5 * 1024**3)
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.huge"])

        assert exc_info.value.error_code == ErrorCode.WORKSPACE_LOAD_COPY_TOO_LARGE
        assert "in.c-main.huge" in exc_info.value.message
        assert "5.0 GB" in exc_info.value.message
        assert "--force" in exc_info.value.message
        mock_client.load_workspace_tables.assert_not_called()

    def test_load_tables_size_guard_force_proceeds(self, tmp_config_dir: Path) -> None:
        """--force skips the guard entirely (callback never consulted)."""
        mock_client = _make_load_client(
            table_detail=_table_detail(backend="bigquery", size_bytes=5 * 1024**3)
        )
        callback = MagicMock(return_value=False)

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(
            alias="prod",
            workspace_id=42,
            tables=["in.c-main.huge"],
            force=True,
            on_copy_guard=callback,
        )

        callback.assert_not_called()
        assert result["job_status"] == "success"

    def test_load_tables_size_guard_callback_approves(self, tmp_config_dir: Path) -> None:
        """An approving callback lets the oversized COPY run."""
        oversized = _table_detail(backend="bigquery", size_bytes=5 * 1024**3)
        mock_client = _make_load_client(table_detail=oversized)
        callback = MagicMock(return_value=True)

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(
            alias="prod",
            workspace_id=42,
            tables=["in.c-main.huge"],
            on_copy_guard=callback,
        )

        plans = callback.call_args[0][0]
        assert [plan.table_id for plan in plans] == ["in.c-main.huge"]
        assert plans[0].data_size_bytes == 5 * 1024**3
        assert result["job_status"] == "success"

    def test_load_tables_size_guard_callback_declines(self, tmp_config_dir: Path) -> None:
        """A declining callback produces the same structured refusal."""
        mock_client = _make_load_client(
            table_detail=_table_detail(backend="bigquery", size_bytes=5 * 1024**3)
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.load_tables(
                alias="prod",
                workspace_id=42,
                tables=["in.c-main.huge"],
                on_copy_guard=lambda plans: False,
            )

        assert exc_info.value.error_code == ErrorCode.WORKSPACE_LOAD_COPY_TOO_LARGE
        mock_client.load_workspace_tables.assert_not_called()

    def test_load_tables_size_guard_ignores_clone(self, tmp_config_dir: Path) -> None:
        """A huge table that CLONEs is never guarded -- clone moves no data."""
        mock_client = _make_load_client(
            table_detail=_table_detail(backend="snowflake", size_bytes=50 * 1024**3)
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        result = svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.huge"])

        assert result["tables"][0]["load_type"] == "clone"
        assert result["job_status"] == "success"

    def test_load_tables_timeout_passthrough(self, tmp_config_dir: Path) -> None:
        """An explicit timeout becomes the poller's budget."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"], timeout=900.0)

        assert mock_client.load_workspace_tables.call_args[1]["max_wait"] == 900.0

    def test_load_tables_timeout_none_uses_default(self, tmp_config_dir: Path) -> None:
        """Omitting timeout (None) still resolves to WORKSPACE_LOAD_JOB_MAX_WAIT."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"], timeout=None)

        assert (
            mock_client.load_workspace_tables.call_args[1]["max_wait"]
            == WORKSPACE_LOAD_JOB_MAX_WAIT
        )

    def test_load_tables_timeout_zero_rejected(self, tmp_config_dir: Path) -> None:
        """timeout=0.0 must NOT silently fall back to the 300s default.

        A direct service/SDK caller bypasses both the CLI's and the
        ``kbagent serve`` router's non-positive-timeout guards, so the
        service layer must reject it itself -- before any client call.
        """
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(ValueError, match="--timeout must be a positive number"):
            svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"], timeout=0.0)
        mock_client.load_workspace_tables.assert_not_called()

    @pytest.mark.parametrize("bad", [-5.0, float("nan"), float("inf")])
    def test_load_tables_timeout_negative_or_non_finite_rejected(
        self, tmp_config_dir: Path, bad: float
    ) -> None:
        """A negative or non-finite timeout is rejected the same way as zero."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(ValueError, match="--timeout must be a positive number"):
            svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"], timeout=bad)

        mock_client.load_workspace_tables.assert_not_called()

    def test_load_tables_timeout_explicit_positive_passthrough(self, tmp_config_dir: Path) -> None:
        """An explicit positive timeout still reaches the client verbatim."""
        mock_client = _make_load_client()

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"], timeout=42.0)

        assert mock_client.load_workspace_tables.call_args[1]["max_wait"] == 42.0

    def test_load_tables_api_error(self, tmp_config_dir: Path) -> None:
        """load_tables propagates KeboolaApiError when job fails."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.load_workspace_tables.side_effect = KeboolaApiError(
            message="Storage job failed",
            error_code="STORAGE_JOB_FAILED",
            status_code=500,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Storage job failed"):
            svc.load_tables(alias="prod", workspace_id=42, tables=["in.c-main.orders"])


class TestExecuteQuery:
    """Tests for WorkspaceService.execute_query()."""

    def test_execute_query_success(self, tmp_config_dir: Path) -> None:
        """Default path reads inline /results: structured columns+rows + csv_data."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-abc123"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [
                {
                    "id": "stmt-1",
                    "status": "completed",
                    "numberOfRows": 2,
                },
            ],
        }
        mock_client.get_query_results.return_value = {
            "status": "completed",
            "columns": [
                {"name": "col1", "type": "VARCHAR", "nullable": True},
                {"name": "col2", "type": "VARCHAR", "nullable": True},
            ],
            "data": [["a", "b"], ["c", "d"]],
            "numberOfRows": 2,
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(
            alias="prod",
            workspace_id=42,
            sql="SELECT * FROM orders LIMIT 5",
        )

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 42
        assert result["branch_id"] == 100  # main branch from SAMPLE_BRANCHES
        assert result["query_job_id"] == "qj-abc123"
        assert result["status"] == "completed"
        assert len(result["statements"]) == 1
        stmt = result["statements"][0]
        assert stmt["statement_id"] == "stmt-1"
        assert stmt["status"] == "completed"
        assert stmt["rows_affected"] == 2
        assert stmt["columns"] == [
            {"name": "col1", "type": "VARCHAR", "nullable": True},
            {"name": "col2", "type": "VARCHAR", "nullable": True},
        ]
        assert stmt["rows"] == [["a", "b"], ["c", "d"]]
        assert stmt["row_count"] == 2
        assert stmt["total_rows"] == 2
        assert stmt["truncated"] is False
        # csv_data synthesized from columns+rows for legacy consumers.
        assert stmt["csv_data"] == "col1,col2\na,b\nc,d\n"
        # Default path uses the fast inline endpoint, not the CSV export.
        # page_size = min(QUERY_RESULTS_PAGE_SIZE, limit) with the default limit.
        mock_client.get_query_results.assert_called_once_with(
            "qj-abc123",
            "stmt-1",
            offset=0,
            page_size=client_module.QUERY_RESULTS_PAGE_SIZE,
        )
        mock_client.export_query_results.assert_not_called()

        mock_client.submit_query.assert_called_once_with(
            branch_id=100,
            workspace_id=42,
            statements=["SELECT * FROM orders LIMIT 5"],
            transactional=False,
        )
        # close() called twice: once in _resolve_branch_id, once in execute_query
        assert mock_client.close.call_count == 2

    @pytest.mark.parametrize(
        ("status", "message", "explained"),
        [
            (403, "Row-level security does not allow this query", True),
            (403, "Access denied for another reason", False),
            (500, "Row-level security does not allow this query", False),
        ],
    )
    def test_execute_query_explains_a_row_level_security_refusal(
        self, tmp_config_dir: Path, status: int, message: str, explained: bool
    ) -> None:
        """Only Query Service's 403 for row-level security is turned into the governed-workspace error."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.side_effect = KeboolaApiError(
            message=f"Access denied (token: xxx): {message}",
            status_code=status,
            error_code=ErrorCode.ACCESS_DENIED,
        )
        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(config_store=store, client_factory=lambda url, token: mock_client)

        with pytest.raises(KeboolaApiError) as excinfo:
            svc.execute_query(alias="prod", workspace_id=42, sql="SELECT 1")

        if explained:
            assert "keboola|<adminId>" in excinfo.value.message
            assert "not one plain `SELECT`" in excinfo.value.message  # the second cause
            assert excinfo.value.details == {"workspace_id": 42}
            assert excinfo.value.error_code == ErrorCode.ACCESS_DENIED
        else:
            assert "keboola|<adminId>" not in excinfo.value.message

    def test_execute_query_full_uses_csv_export(self, tmp_config_dir: Path) -> None:
        """full=True takes the legacy CSV export path (complete result set)."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-full"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 5}],
        }
        mock_client.export_query_results.return_value = "col1,col2\na,b\nc,d\n"

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(
            alias="prod", workspace_id=42, sql="SELECT * FROM orders", full=True
        )

        stmt = result["statements"][0]
        assert stmt["csv_data"] == "col1,col2\na,b\nc,d\n"
        # Full export path carries no structured columns/rows.
        assert "columns" not in stmt
        assert "rows" not in stmt
        mock_client.export_query_results.assert_called_once_with("qj-full", "stmt-1")
        mock_client.get_query_results.assert_not_called()
        # close() twice: once in _resolve_branch_id, once in execute_query.
        assert mock_client.close.call_count == 2

    def test_execute_query_inline_pagination(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A --limit larger than one page walks offset until the limit is reached."""
        # Shrink the page size so a 4-row limit needs two /results calls.
        monkeypatch.setattr("keboola_agent_cli.client._transfer.QUERY_RESULTS_PAGE_SIZE", 2)
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-page"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 10}],
        }
        cols = [{"name": "id", "type": "INTEGER", "nullable": False}]
        mock_client.get_query_results.side_effect = [
            {"status": "completed", "columns": cols, "data": [[1], [2]], "numberOfRows": 10},
            {"status": "completed", "columns": cols, "data": [[3], [4]], "numberOfRows": 10},
        ]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(alias="prod", workspace_id=42, sql="SELECT id FROM big", limit=4)

        stmt = result["statements"][0]
        assert stmt["rows"] == [[1], [2], [3], [4]]
        assert stmt["row_count"] == 4
        assert stmt["total_rows"] == 10
        assert stmt["truncated"] is True  # 4 fetched < 10 total
        assert mock_client.get_query_results.call_count == 2
        mock_client.get_query_results.assert_any_call("qj-page", "stmt-1", offset=0, page_size=2)
        mock_client.get_query_results.assert_any_call("qj-page", "stmt-1", offset=2, page_size=2)
        assert mock_client.close.call_count == 2

    def test_execute_query_small_limit_keeps_valid_page_size(self, tmp_config_dir: Path) -> None:
        """A small --limit must NOT shrink pageSize below the API floor (100..100000).

        Regression: deriving pageSize from --limit (e.g. 5) made the Query Service
        reject the /results call with 400 'Invalid pageSize parameter, must be
        between 100 and 100000'. pageSize is now a fixed valid value; --limit only
        trims the accumulated rows locally.
        """
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-small"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 25}],
        }
        # One full page returns all 25 rows; the service must trim to --limit.
        mock_client.get_query_results.return_value = {
            "status": "completed",
            "columns": [{"name": "id", "type": "INTEGER", "nullable": False}],
            "data": [[i] for i in range(25)],
            "numberOfRows": 25,
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(alias="prod", workspace_id=42, sql="SELECT id FROM t", limit=5)

        stmt = result["statements"][0]
        assert stmt["row_count"] == 5  # trimmed locally
        assert stmt["total_rows"] == 25
        assert stmt["truncated"] is True
        # pageSize stays at the fixed valid value, NOT the small --limit.
        mock_client.get_query_results.assert_called_once_with(
            "qj-small",
            "stmt-1",
            offset=0,
            page_size=client_module.QUERY_RESULTS_PAGE_SIZE,
        )
        assert client_module.QUERY_RESULTS_PAGE_SIZE >= 100
        assert mock_client.close.call_count == 2

    def test_execute_query_with_active_branch(self, tmp_config_dir: Path) -> None:
        """execute_query uses active_branch_id when set."""
        mock_client = MagicMock()
        mock_client.submit_query.return_value = {"id": "qj-xyz"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [],
        }

        store = setup_single_project(tmp_config_dir)
        store.set_project_branch("prod", 200)

        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(
            alias="prod",
            workspace_id=42,
            sql="SELECT 1",
        )

        assert result["branch_id"] == 200
        # Should NOT call list_dev_branches when active branch is set
        mock_client.list_dev_branches.assert_not_called()
        mock_client.submit_query.assert_called_once_with(
            branch_id=200,
            workspace_id=42,
            statements=["SELECT 1"],
            transactional=False,
        )

    def test_execute_query_failure(self, tmp_config_dir: Path) -> None:
        """execute_query raises when query job fails."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-fail"}
        mock_client.wait_for_query_job.side_effect = KeboolaApiError(
            message="Query job failed: syntax error",
            error_code="QUERY_JOB_FAILED",
            status_code=500,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Query job failed"):
            svc.execute_query(alias="prod", workspace_id=42, sql="INVALID SQL")

    def test_execute_query_no_result_rows(self, tmp_config_dir: Path) -> None:
        """execute_query skips export for statements with zero result rows."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-ddl"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [
                {
                    "id": "stmt-ddl",
                    "status": "completed",
                    "resultRows": 0,
                },
            ],
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(
            alias="prod",
            workspace_id=42,
            sql="CREATE TABLE test (id INT)",
        )

        assert result["statements"][0]["rows_affected"] == 0
        assert "csv_data" not in result["statements"][0]
        mock_client.get_query_results.assert_not_called()
        mock_client.export_query_results.assert_not_called()

    def test_execute_query_inline_fetch_fails_gracefully(self, tmp_config_dir: Path) -> None:
        """A failed inline /results fetch must not sink the whole query."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-fetch-fail"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 10}],
        }
        mock_client.get_query_results.side_effect = KeboolaApiError(
            message="Results unavailable",
            error_code="QUERY_JOB_FAILED",
            status_code=500,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(alias="prod", workspace_id=42, sql="SELECT * FROM big")

        # Statement still reports status + row count, just without a data payload.
        stmt = result["statements"][0]
        assert result["status"] == "completed"
        assert stmt["rows_affected"] == 10
        assert "csv_data" not in stmt
        assert "rows" not in stmt
        assert mock_client.close.call_count == 2

    def test_execute_query_full_export_fails_gracefully(self, tmp_config_dir: Path) -> None:
        """A failed CSV export (full=True) must not sink the whole query."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-export-fail"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 10}],
        }
        mock_client.export_query_results.side_effect = KeboolaApiError(
            message="Export unavailable",
            error_code="EXPORT_ERROR",
            status_code=500,
            retryable=False,
        )

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(
            alias="prod", workspace_id=42, sql="SELECT * FROM big_table", full=True
        )

        # Should still succeed, just without csv_data
        assert result["status"] == "completed"
        assert "csv_data" not in result["statements"][0]
        assert mock_client.close.call_count == 2

    def test_execute_query_truncated_when_number_of_rows_missing(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If the Query Service omits numberOfRows, fall back to how the loop ended.

        Stopping at the --limit cap with a full last page (not exhausted) means
        there may be more rows, so `truncated` must be True even without a count.
        """
        monkeypatch.setattr("keboola_agent_cli.client._transfer.QUERY_RESULTS_PAGE_SIZE", 2)
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-nocount"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 2}],
        }
        # A full page (== page_size) with NO numberOfRows in the payload.
        mock_client.get_query_results.return_value = {
            "status": "completed",
            "columns": [{"name": "id"}],
            "data": [[1], [2]],
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.execute_query(alias="prod", workspace_id=42, sql="SELECT id FROM t", limit=2)

        stmt = result["statements"][0]
        assert stmt["total_rows"] is None
        assert stmt["truncated"] is True  # full last page, capped at limit -> maybe more

    def test_execute_query_stops_at_total_on_page_boundary(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When total_rows lands on a page boundary, do not spend a round-trip on
        the empty next page (NIT-1)."""
        monkeypatch.setattr("keboola_agent_cli.client._transfer.QUERY_RESULTS_PAGE_SIZE", 2)
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.submit_query.return_value = {"id": "qj-boundary"}
        mock_client.wait_for_query_job.return_value = {
            "status": "completed",
            "statements": [{"id": "stmt-1", "status": "completed", "numberOfRows": 2}],
        }
        # A full page (== page_size) that already covers numberOfRows.
        mock_client.get_query_results.return_value = {
            "status": "completed",
            "columns": [{"name": "id"}],
            "data": [[1], [2]],
            "numberOfRows": 2,
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        # limit (3) > total (2): without the early break this would make a 2nd
        # call to discover the empty page.
        result = svc.execute_query(alias="prod", workspace_id=42, sql="SELECT id FROM t", limit=3)

        stmt = result["statements"][0]
        assert stmt["row_count"] == 2
        assert stmt["truncated"] is False
        assert mock_client.get_query_results.call_count == 1  # no wasted round-trip


class TestRowsToCsv:
    """Tests for the module-level _rows_to_csv / _csv_cell helpers."""

    def test_none_becomes_empty_field(self) -> None:
        csv_str = workspace_service_module._rows_to_csv(
            [{"name": "a"}, {"name": "b"}], [["x", None]]
        )
        assert csv_str == "a,b\nx,\n"

    def test_dict_and_list_cells_serialize_as_compact_json(self) -> None:
        """VARIANT/ARRAY/OBJECT cells arrive as Python dict/list -- emit compact
        JSON (``{"k":"v"}``), not Python repr (``{'k': 'v'}``), to match the
        warehouse CSV export.
        """
        csv_str = workspace_service_module._rows_to_csv(
            [{"name": "payload"}, {"name": "tags"}],
            [[{"k": "v", "n": 1}, [1, 2, 3]]],
        )
        # csv.writer quotes fields containing commas.
        assert '"{""k"":""v"",""n"":1}"' in csv_str
        assert '"[1,2,3]"' in csv_str
        # No Python-repr artifacts (single quotes / spaces after colon).
        assert "'k'" not in csv_str
        assert "{'" not in csv_str


class TestCreateFromTransformation:
    """Tests for WorkspaceService.create_from_transformation()."""

    def test_create_from_transformation_success(self, tmp_config_dir: Path) -> None:
        """create_from_transformation reads config, creates workspace, loads tables."""
        mock_client = MagicMock()
        mock_client.verify_token.return_value = SAMPLE_TOKEN_VERIFY
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "456",
            "configuration": {
                "storage": {
                    "input": {
                        "tables": [
                            {"source": "in.c-main.orders", "destination": "orders"},
                            {"source": "in.c-main.products", "destination": "products"},
                        ],
                    },
                },
            },
        }
        mock_client.create_config_workspace.return_value = {
            "id": 55,
            "connection": {
                "backend": "snowflake",
                "host": "account.snowflakecomputing.com",
                "warehouse": "KEBOOLA_PROD",
                "database": "KEBOOLA_258",
                "schema": "WORKSPACE_55",
                "user": "KEBOOLA_WORKSPACE_55",
                "password": "ws-secret-pwd",
            },
        }
        mock_client.load_workspace_tables.return_value = {
            "id": 888,
            "status": "success",
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_from_transformation(
            alias="prod",
            component_id="keboola.snowflake-transformation",
            config_id="456",
        )

        assert result["project_alias"] == "prod"
        assert result["workspace_id"] == 55
        assert result["branch_id"] == 100
        assert result["component_id"] == "keboola.snowflake-transformation"
        assert result["config_id"] == "456"
        assert result["row_id"] is None
        assert result["backend"] == "snowflake"
        assert result["password"] == "ws-secret-pwd"
        assert result["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
        assert result["tables_loaded"] == ["in.c-main.orders", "in.c-main.products"]
        assert "2 table(s) loaded" in result["message"]
        assert "Save the private key" in result["message"]

        # Production: the config is read from the default branch the
        # workspace is created in (#807).
        mock_client.get_config_detail.assert_called_once_with(
            "keboola.snowflake-transformation",
            "456",
            branch_id=100,
        )
        mock_client.create_config_workspace.assert_called_once_with(
            branch_id=100,
            component_id="keboola.snowflake-transformation",
            config_id="456",
            backend="snowflake",
            login_type="snowflake-person-keypair",
            public_key=ANY,
        )
        public_key = mock_client.create_config_workspace.call_args.kwargs["public_key"]
        assert public_key.startswith("-----BEGIN PUBLIC KEY-----")
        mock_client.load_workspace_tables.assert_called_once()
        # close() called twice: once in _resolve_branch_id, once in create_from_transformation
        assert mock_client.close.call_count == 2

    def test_create_from_transformation_reads_config_from_active_branch(
        self, tmp_config_dir: Path
    ) -> None:
        """With an active dev branch, the config is read from that branch (#807).

        Reading it from production 404s on a branch-only transformation and
        loads production's input mapping for a transformation changed in the
        branch -- while the workspace itself is created in the branch.
        """
        mock_client = MagicMock()
        mock_client.get_config_detail.return_value = {
            "id": "456",
            "configuration": {
                "storage": {
                    "input": {
                        "tables": [{"source": "in.c-main.orders", "destination": "orders"}],
                    },
                },
            },
        }
        mock_client.create_config_workspace.return_value = {
            "id": 55,
            "connection": {"backend": "snowflake", "password": "p"},
        }
        mock_client.load_workspace_tables.return_value = {"id": 888, "status": "success"}

        store = ConfigStore(config_dir=tmp_config_dir)
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com",
                token="901-xxx",
                project_name="Production",
                project_id=258,
                active_branch_id=200,
            ),
        )
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_from_transformation(
            alias="prod",
            component_id="keboola.snowflake-transformation",
            config_id="456",
            backend="snowflake",
        )

        assert result["branch_id"] == 200
        mock_client.get_config_detail.assert_called_once_with(
            "keboola.snowflake-transformation",
            "456",
            branch_id=200,
        )
        assert mock_client.create_config_workspace.call_args.kwargs["branch_id"] == 200
        assert mock_client.load_workspace_tables.call_args.kwargs["branch_id"] == 200
        mock_client.list_dev_branches.assert_not_called()

    def test_create_from_transformation_with_row_id(self, tmp_config_dir: Path) -> None:
        """create_from_transformation extracts input tables from specific row."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "789",
            "configuration": {
                "storage": {"input": {"tables": []}},
            },
            "rows": [
                {
                    "id": "r1",
                    "configuration": {
                        "storage": {
                            "input": {
                                "tables": [
                                    {"source": "in.c-crm.contacts", "destination": "contacts"},
                                ],
                            },
                        },
                    },
                },
                {
                    "id": "r2",
                    "configuration": {
                        "storage": {
                            "input": {
                                "tables": [
                                    {"source": "in.c-crm.deals", "destination": "deals"},
                                ],
                            },
                        },
                    },
                },
            ],
        }
        mock_client.create_config_workspace.return_value = {
            "id": 66,
            "connection": {
                "backend": "snowflake",
                "host": "h",
                "warehouse": "w",
                "database": "d",
                "schema": "s",
                "user": "u",
                "password": "p",
            },
        }
        mock_client.load_workspace_tables.return_value = {"id": 900, "status": "success"}

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_from_transformation(
            alias="prod",
            component_id="keboola.snowflake-transformation",
            config_id="789",
            row_id="r2",
        )

        assert result["row_id"] == "r2"
        assert result["tables_loaded"] == ["in.c-crm.deals"]
        assert "1 table(s) loaded" in result["message"]

    def test_create_from_transformation_row_not_found(self, tmp_config_dir: Path) -> None:
        """create_from_transformation raises ConfigError when row_id not found."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "789",
            "configuration": {},
            "rows": [
                {"id": "r1", "configuration": {}},
            ],
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(ConfigError, match="Row 'r99' not found"):
            svc.create_from_transformation(
                alias="prod",
                component_id="keboola.snowflake-transformation",
                config_id="789",
                row_id="r99",
            )

    def test_create_from_transformation_no_input_tables(self, tmp_config_dir: Path) -> None:
        """create_from_transformation raises ConfigError when no input tables defined."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "456",
            "configuration": {
                "storage": {
                    "input": {
                        "tables": [],
                    },
                },
            },
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(ConfigError, match="No input tables found"):
            svc.create_from_transformation(
                alias="prod",
                component_id="keboola.snowflake-transformation",
                config_id="456",
            )

    def test_create_from_transformation_passes_columns_and_where(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """create_from_transformation passes through columns and where filters."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES
        mock_client.get_config_detail.return_value = {
            "id": "456",
            "configuration": {
                "storage": {
                    "input": {
                        "tables": [
                            {
                                "source": "in.c-main.orders",
                                "destination": "orders",
                                "columns": ["id", "amount"],
                                "where_column": "status",
                                "where_values": ["active"],
                            },
                        ],
                    },
                },
            },
        }
        mock_client.create_config_workspace.return_value = {
            "id": 77,
            "connection": {
                "backend": "snowflake",
                "host": "h",
                "warehouse": "w",
                "database": "d",
                "schema": "s",
                "user": "u",
                "password": "p",
            },
        }
        mock_client.load_workspace_tables.return_value = {"id": 901, "status": "success"}

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_from_transformation(
            alias="prod",
            component_id="keboola.snowflake-transformation",
            config_id="456",
        )

        # Verify the table defs include columns and where filters
        call_args = mock_client.load_workspace_tables.call_args
        table_defs = call_args[0][1]
        assert len(table_defs) == 1
        assert table_defs[0]["columns"] == ["id", "amount"]
        assert table_defs[0]["where_column"] == "status"
        assert table_defs[0]["where_values"] == ["active"]
        assert result["tables_loaded"] == ["in.c-main.orders"]


class TestResolveBranchId:
    """Tests for WorkspaceService._resolve_branch_id()."""

    def test_resolve_branch_id_uses_active_branch(self, tmp_config_dir: Path) -> None:
        """_resolve_branch_id returns active_branch_id when set."""
        store = setup_single_project(tmp_config_dir)
        store.set_project_branch("prod", 200)

        svc = WorkspaceService(config_store=store)
        project = store.get_project("prod")
        assert project is not None

        branch_id = svc._resolve_branch_id("prod", project)

        assert branch_id == 200

    def test_resolve_branch_id_fetches_main_branch(self, tmp_config_dir: Path) -> None:
        """_resolve_branch_id fetches main branch when no active branch set."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = SAMPLE_BRANCHES

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        project = store.get_project("prod")
        assert project is not None
        branch_id = svc._resolve_branch_id("prod", project)

        assert branch_id == 100  # main branch
        mock_client.list_dev_branches.assert_called_once()
        mock_client.close.assert_called_once()

    def test_resolve_branch_id_no_default_branch(self, tmp_config_dir: Path) -> None:
        """_resolve_branch_id raises ConfigError when no default branch found."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [
            {"id": 300, "name": "feature-only", "isDefault": False},
        ]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        project = store.get_project("prod")
        assert project is not None
        with pytest.raises(ConfigError, match="No default branch found"):
            svc._resolve_branch_id("prod", project)


class TestIssue304WorkspaceListEnrichment:
    """Tests for the fields added to `list_workspaces` to close issue #304."""

    def test_list_exposes_login_type_and_qs_compatible(self, tmp_config_dir: Path) -> None:
        """Each workspace entry carries login_type, read_only, qs_compatible."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 1,
                "name": "compat",
                "connection": {
                    "backend": "snowflake",
                    "host": "h",
                    "schema": "S1",
                    "user": "U1",
                    "loginType": "snowflake-service-keypair",
                },
                "readOnlyStorageAccess": True,
                "created": "2026-05-18T00:00:00Z",
                "component": "keboola.sandboxes",
                "configurationId": "cfg-1",
            },
            {
                "id": 2,
                "name": "legacy-rw",
                "connection": {
                    "backend": "snowflake",
                    "host": "h",
                    "schema": "S2",
                    "user": "U2",
                    "loginType": "default",
                },
                "readOnlyStorageAccess": False,
                "created": "2026-05-18T00:00:00Z",
                "component": "keboola.snowflake-transformation",
                "configurationId": "cfg-2",
            },
            {
                "id": 3,
                "name": "person-keypair",
                "connection": {
                    "backend": "snowflake",
                    "host": "h",
                    "schema": "S3",
                    "user": "U3",
                    "loginType": "snowflake-person-keypair",
                },
                "readOnlyStorageAccess": True,
                "created": "2026-05-18T00:00:00Z",
                "component": "keboola.sandboxes",
                "configurationId": "cfg-3",
            },
        ]
        mock_client.list_component_configs.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"])

        workspaces = result["workspaces"]
        assert len(workspaces) == 3
        compat = next(w for w in workspaces if w["id"] == 1)
        legacy = next(w for w in workspaces if w["id"] == 2)
        person_keypair = next(w for w in workspaces if w["id"] == 3)

        assert compat["login_type"] == "snowflake-service-keypair"
        assert compat["read_only"] is True
        assert compat["qs_compatible"] is True

        assert person_keypair["login_type"] == "snowflake-person-keypair"
        assert person_keypair["read_only"] is True
        assert person_keypair["qs_compatible"] is True

        assert legacy["login_type"] == "default"
        assert legacy["read_only"] is False
        # ``default`` is intentionally OFF the whitelist (legacy 2016 ws,
        # confirmed broken with Query Service via "JWT token is invalid")
        assert legacy["qs_compatible"] is False

    @pytest.mark.parametrize(
        ("login_type", "backend", "expected"),
        [
            ("governed", "snowflake", True),
            ("governed", "Snowflake", True),
            ("governed", "bigquery", False),
            ("default", "bigquery", True),
            ("default", "snowflake", False),
        ],
    )
    def test_classify_qs_compatibility(self, login_type: str, backend: str, expected: bool) -> None:
        """A governed Snowflake workspace is read through Query Service; the BigQuery set is separate."""
        assert _classify_qs_compatibility(login_type, backend) is expected

    def test_qs_compatible_filter_requires_both_compat_and_ro(self, tmp_config_dir: Path) -> None:
        """`qs_compatible_only=True` drops workspaces that are compat-but-RW or RO-but-unknown."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            # Hit: compat + RO
            {
                "id": 1,
                "name": "data-app-ready",
                "connection": {
                    "backend": "snowflake",
                    "loginType": "snowflake-service-keypair",
                },
                "readOnlyStorageAccess": True,
            },
            # Miss: compat but RW
            {
                "id": 2,
                "name": "compat-but-rw",
                "connection": {
                    "backend": "snowflake",
                    "loginType": "snowflake-person-sso",
                },
                "readOnlyStorageAccess": False,
            },
            # Miss: RO but legacy loginType
            {
                "id": 3,
                "name": "ro-but-legacy",
                "connection": {
                    "backend": "snowflake",
                    "loginType": "default",
                },
                "readOnlyStorageAccess": True,
            },
            # Miss: governed and RO -- still qs_compatible, but a Storage-token query is refused
            {
                "id": 4,
                "name": "governed",
                "connection": {"backend": "snowflake", "loginType": "governed"},
                "readOnlyStorageAccess": True,
            },
        ]
        mock_client.list_component_configs.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"], qs_compatible_only=True)
        everything = svc.list_workspaces(aliases=["prod"])

        assert [w["id"] for w in result["workspaces"]] == [1]
        governed = next(w for w in everything["workspaces"] if w["id"] == 4)
        assert governed["qs_compatible"] is True

    def test_explicit_branch_id_propagated_to_client(self, tmp_config_dir: Path) -> None:
        """When the command layer passes branch_id, the client call uses it verbatim."""
        mock_client = MagicMock()
        mock_client.list_workspaces.return_value = []
        mock_client.list_component_configs.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        svc.list_workspaces(aliases=["prod"], branch_id=42)

        mock_client.list_workspaces.assert_called_once_with(branch_id=42)
        # `_resolve_branch_id` MUST NOT be invoked when caller supplied a branch
        mock_client.list_dev_branches.assert_not_called()

    def test_explicit_branch_with_multi_project_raises(self, tmp_config_dir: Path) -> None:
        """A branch ID is per-project; multi-project + branch_id is a usage bug."""
        store = setup_two_projects(tmp_config_dir)
        svc = WorkspaceService(config_store=store)

        with pytest.raises(ConfigError, match="branch_id requires exactly one alias"):
            svc.list_workspaces(branch_id=99)


class TestIssue304ResolveSandboxWorkspaceId:
    """Tests for ``resolve_sandbox_workspace_id`` (issue #304 bod #3)."""

    def test_resolves_matching_workspace(self, tmp_config_dir: Path) -> None:
        """A keboola.sandboxes config ID maps back to the workspace pointing at it."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 7777,
                "component": "keboola.snowflake-transformation",
                "configurationId": "cfg-other",
            },
            {
                "id": 9999,
                "component": "keboola.sandboxes",
                "configurationId": "cfg-target",
            },
        ]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        assert svc.resolve_sandbox_workspace_id("prod", "cfg-target") == 9999

    def test_returns_none_for_orphan_config(self, tmp_config_dir: Path) -> None:
        """No workspace currently backs the config -> None (not raise)."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 7777,
                "component": "keboola.sandboxes",
                "configurationId": "cfg-other",
            },
        ]

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        assert svc.resolve_sandbox_workspace_id("prod", "cfg-orphan") is None

    def test_uses_explicit_branch(self, tmp_config_dir: Path) -> None:
        """Caller-supplied branch_id is passed to list_workspaces."""
        mock_client = MagicMock()
        mock_client.list_workspaces.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        svc.resolve_sandbox_workspace_id("prod", "cfg-1", branch_id=555)

        mock_client.list_workspaces.assert_called_once_with(branch_id=555)
        mock_client.list_dev_branches.assert_not_called()


class TestIssue304GetWorkspaceEnrichment:
    """Tests for the fields added to `get_workspace` to close issue #304."""

    def test_detail_exposes_login_type_and_qs_compatible(self, tmp_config_dir: Path) -> None:
        """`get_workspace` returns login_type / read_only / qs_compatible."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.get_workspace.return_value = {
            "id": 42,
            "component": "keboola.sandboxes",
            "configurationId": "cfg-42",
            "connection": {
                "backend": "snowflake",
                "host": "h",
                "schema": "S",
                "user": "U",
                "warehouse": "W",
                "database": "D",
                "loginType": "snowflake-person-sso",
            },
            "readOnlyStorageAccess": True,
            "created": "2026-05-18T00:00:00Z",
        }

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.get_workspace(alias="prod", workspace_id=42)

        assert result["login_type"] == "snowflake-person-sso"
        assert result["read_only"] is True
        assert result["qs_compatible"] is True
        assert result["component_id"] == "keboola.sandboxes"
        assert result["config_id"] == "cfg-42"


class TestBigQueryQueryServiceSupport:
    """BigQuery Query-Service compatibility added in v0.58.0.

    Verified live against project 9621 on connection.keboola.com: BigQuery
    workspaces carry loginType ``default`` and the Query Service runs SELECTs
    against them. The fix makes qs_compatibility backend-aware so BigQuery's
    ``default`` is whitelisted while Snowflake's legacy ``default`` stays off.
    """

    def test_classify_bigquery_default_is_compatible(self) -> None:
        from keboola_agent_cli.services.workspace_service import _classify_qs_compatibility

        assert _classify_qs_compatibility("default", "bigquery") is True
        # Backend match is case-insensitive.
        assert _classify_qs_compatibility("default", "BigQuery") is True

    def test_classify_snowflake_default_stays_incompatible(self) -> None:
        """Regression guard: Snowflake legacy ``default`` must NOT inherit the
        BigQuery whitelist -- it is rejected with 'JWT token is invalid'."""
        from keboola_agent_cli.services.workspace_service import _classify_qs_compatibility

        assert _classify_qs_compatibility("default", "snowflake") is False

    def test_classify_bigquery_rejects_snowflake_login_types(self) -> None:
        """Backends do not share login types: a Snowflake loginType is not on
        the BigQuery whitelist."""
        from keboola_agent_cli.services.workspace_service import _classify_qs_compatibility

        assert _classify_qs_compatibility("snowflake-person-sso", "bigquery") is False

    def test_login_type_for_bigquery_backend_is_default(self) -> None:
        from keboola_agent_cli.services.workspace_service import (
            _workspace_login_type_for_backend,
        )

        assert _workspace_login_type_for_backend("bigquery") == "default"
        assert _workspace_login_type_for_backend("BigQuery") == "default"

    def test_login_type_for_snowflake_and_unknown_backend(self) -> None:
        from keboola_agent_cli.services.workspace_service import (
            _workspace_login_type_for_backend,
        )

        assert _workspace_login_type_for_backend("snowflake") == "snowflake-person-keypair"
        assert _workspace_login_type_for_backend("exasol") is None

    def test_list_marks_bigquery_default_workspace_compatible(self, tmp_config_dir: Path) -> None:
        """End-to-end through the service: a BigQuery ``default`` RO workspace
        is qs_compatible (mirrors the real project-9621 shape)."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        mock_client.list_workspaces.return_value = [
            {
                "id": 7,
                "name": "bq-ro",
                "connection": {
                    "backend": "bigquery",
                    "schema": "WORKSPACE_7",
                    "user": '{"type":"service_account","project_id":"sapi-9621"}',
                    "loginType": "default",
                },
                "readOnlyStorageAccess": True,
                "component": "keboola.sandboxes",
                "configurationId": "cfg-7",
            },
        ]
        mock_client.list_component_configs.return_value = []

        store = setup_single_project(tmp_config_dir)
        svc = WorkspaceService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = svc.list_workspaces(aliases=["prod"], qs_compatible_only=True)

        ids = [w["id"] for w in result["workspaces"]]
        assert ids == [7]
        assert result["workspaces"][0]["qs_compatible"] is True


class TestCreateWorkspaceUiMode:
    """Tests for the ``--ui`` (Queue job) path of create_workspace() (issue #755)."""

    @staticmethod
    def _dev_branch_store(tmp_config_dir: Path) -> ConfigStore:
        store = ConfigStore(config_dir=tmp_config_dir)
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com",
                token="901-xxx",
                project_name="Production",
                project_id=258,
                active_branch_id=200,
            ),
        )
        return store

    def test_ui_mode_passes_dev_branch_to_queue_job(self, tmp_config_dir: Path) -> None:
        """The sandbox job must run on the branch the config was created in.

        Before the fix the job was queued without branchId, so the Queue
        resolved the config on the default branch and answered
        400 "Cannot resolve job parameters: Configuration ... not found".
        """
        mock_client = MagicMock()
        mock_client.create_sandbox_config.return_value = {"id": "cfg-ui", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "1019482", "branchId": "200"}
        mock_client.list_config_workspaces.return_value = [SAMPLE_WORKSPACE]
        mock_client.reset_workspace_password.return_value = {"password": "reset-pw"}

        svc = WorkspaceService(
            config_store=self._dev_branch_store(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        assert result["ui_mode"] is True
        assert result["workspace_id"] == 42
        assert result["password"] == "reset-pw"
        mock_client.create_job.assert_called_once_with(
            component_id="keboola.sandboxes",
            config_id="cfg-ui",
            config_data={"parameters": {"task": "create", "type": "snowflake", "shared": False}},
            branch_id=200,
        )
        mock_client.wait_for_queue_job.assert_called_once_with("1019482")
        # The lookup uses the branch we resolved, never the job's echo of it
        mock_client.list_config_workspaces.assert_called_once_with(
            branch_id=200,
            component_id="keboola.sandboxes",
            config_id="cfg-ui",
        )
        mock_client.delete_config.assert_not_called()
        # The password reset targets the dev branch the workspace lives in
        mock_client.reset_workspace_password.assert_called_once_with(42, branch_id=200)
        assert "warnings" not in result

    def test_ui_mode_failed_password_reset_is_a_warning(self, tmp_config_dir: Path) -> None:
        """A failed reset must not pass as success with a silent empty password."""
        mock_client = MagicMock()
        mock_client.create_sandbox_config.return_value = {"id": "cfg-ui", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "j1", "branchId": "200"}
        mock_client.list_config_workspaces.return_value = [SAMPLE_WORKSPACE]
        mock_client.reset_workspace_password.side_effect = KeboolaApiError(
            message="Workspace not found", status_code=404, error_code=ErrorCode.NOT_FOUND
        )

        svc = WorkspaceService(
            config_store=self._dev_branch_store(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        assert result["password"] == ""
        assert result["warnings"] == [
            (
                "Workspace 42 was created, but its password could not be reset (Workspace not "
                "found). Get a password with 'kbagent workspace password --project prod "
                "--workspace-id 42'."
            )
        ]
        mock_client.delete_config.assert_not_called()

    def test_ui_mode_passes_default_branch_to_queue_job(self, tmp_config_dir: Path) -> None:
        """On the default branch the resolved production branch id is forwarded too."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-ui", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "j1", "branchId": None}
        mock_client.list_config_workspaces.return_value = [SAMPLE_WORKSPACE]
        mock_client.reset_workspace_password.return_value = {"password": "pw"}

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        assert mock_client.create_job.call_args.kwargs["branch_id"] == 123
        # A null branchId echo from the Queue must not crash the lookup (int(None))
        assert mock_client.list_config_workspaces.call_args.kwargs["branch_id"] == 123

    def test_ui_mode_no_workspace_rolls_back_sandbox_config(self, tmp_config_dir: Path) -> None:
        """A successful job with no Storage workspace behind it is the #755 main-branch case.

        The keboola.sandboxes ``create`` task no longer provisions
        Snowflake/BigQuery workspaces; the error must say so, name the job,
        and the config created for the attempt must be trashed so nothing
        accumulates in the project.
        """
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-orphan", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "1019482", "branchId": "123"}
        mock_client.list_config_workspaces.return_value = []

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        exc = exc_info.value
        assert exc.error_code == ErrorCode.WORKSPACE_NOT_FOUND
        assert exc.retryable is False
        assert "1019482" in exc.message
        assert "no longer provisions" in exc.message
        assert "cfg-orphan" in exc.message
        assert "moved to the trash" in exc.message
        assert exc.details["job_id"] == "1019482"
        assert exc.details["sandbox_config_id"] == "cfg-orphan"
        assert exc.details["sandbox_config_rolled_back"] is True
        assert exc.details["branch_id"] == 123
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-orphan", branch_id=123
        )
        mock_client.reset_workspace_password.assert_not_called()

    def test_ui_mode_job_failure_rolls_back_sandbox_config(self, tmp_config_dir: Path) -> None:
        """A Queue rejection (e.g. the old 400 on a dev branch) also trashes the config."""
        mock_client = MagicMock()
        mock_client.create_sandbox_config.return_value = {"id": "cfg-400", "name": "ui-ws"}
        mock_client.create_job.side_effect = KeboolaApiError(
            message='Cannot resolve job parameters: Configuration "cfg-400" not found',
            status_code=400,
            error_code=ErrorCode.API_ERROR,
        )

        svc = WorkspaceService(
            config_store=self._dev_branch_store(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        exc = exc_info.value
        assert exc.status_code == 400
        assert "Cannot resolve job parameters" in exc.message
        assert exc.details["sandbox_config_rolled_back"] is True
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-400", branch_id=200
        )

    def test_ui_mode_rollback_failure_is_reported_not_swallowed(self, tmp_config_dir: Path) -> None:
        """When the cleanup itself fails the original error still wins, but the
        user is told which config is left behind and how to remove it."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-stuck", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "j9", "branchId": "123"}
        mock_client.list_config_workspaces.return_value = []
        mock_client.delete_config.side_effect = KeboolaApiError(
            message="Storage is read-only", status_code=403, error_code=ErrorCode.API_ERROR
        )

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        exc = exc_info.value
        assert exc.error_code == ErrorCode.WORKSPACE_NOT_FOUND
        assert exc.details["sandbox_config_rolled_back"] is False
        assert exc.details["sandbox_config_cleanup_error"] == "Storage is read-only"
        assert "could not be cleaned up" in exc.message
        assert (
            "remove it with 'kbagent config delete --project prod --component-id "
            "keboola.sandboxes --config-id cfg-stuck --branch 123'." in exc.message
        )

    def test_headless_failure_rolls_back_sandbox_config(self, tmp_config_dir: Path) -> None:
        """The headless path gets the same guarantee: a failed Storage workspace
        create must not leave the freshly created sandbox config behind."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-h", "name": "ws"}
        mock_client.create_config_workspace.side_effect = KeboolaApiError(
            message="Quota exceeded", status_code=403, error_code=ErrorCode.API_ERROR
        )

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError, match="Quota exceeded") as exc_info:
            svc.create_workspace(alias="prod", name="ws", backend="snowflake")

        assert exc_info.value.details["sandbox_config_rolled_back"] is True
        mock_client.delete_config.assert_called_once_with(
            "keboola.sandboxes", "cfg-h", branch_id=123
        )

    def test_ui_mode_job_timeout_keeps_sandbox_config(self, tmp_config_dir: Path) -> None:
        """A Queue job that outran the wait may still create the workspace.

        Trashing the config then would orphan that workspace, so the config
        is kept and the error says why, names the job and how to check.
        """
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-slow", "name": "ui-ws"}
        mock_client.create_job.return_value = {"id": "j77", "branchId": "123"}
        mock_client.wait_for_queue_job.side_effect = KeboolaApiError(
            message="Queue job j77 did not complete within 300s",
            status_code=504,
            error_code=ErrorCode.QUEUE_JOB_TIMEOUT,
            retryable=True,
        )

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ui-ws", backend="snowflake", ui_mode=True)

        exc = exc_info.value
        assert exc.error_code == ErrorCode.QUEUE_JOB_TIMEOUT
        assert exc.details["sandbox_config_rolled_back"] is False
        assert exc.details["sandbox_config_kept_reason"] == "outcome_unknown"
        assert exc.details["sandbox_config_id"] == "cfg-slow"
        assert exc.details["job_id"] == "j77"
        assert "the outcome of job j77 is unknown" in exc.message
        assert "kbagent workspace list --project prod" in exc.message
        assert (
            "remove the config with 'kbagent config delete --project prod --component-id "
            "keboola.sandboxes --config-id cfg-slow --branch 123'." in exc.message
        )
        mock_client.delete_config.assert_not_called()

    def test_headless_request_timeout_keeps_sandbox_config(self, tmp_config_dir: Path) -> None:
        """A read timeout on the workspace POST: the server may have created it."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-t", "name": "ws"}
        mock_client.create_config_workspace.side_effect = KeboolaApiError(
            message="Request timed out", status_code=0, error_code=ErrorCode.TIMEOUT
        )

        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ws", backend="snowflake")

        exc = exc_info.value
        assert exc.details["sandbox_config_rolled_back"] is False
        assert exc.details["sandbox_config_kept_reason"] == "outcome_unknown"
        assert "job_id" not in exc.details
        assert "the outcome of the workspace create request is unknown" in exc.message
        mock_client.delete_config.assert_not_called()


def _api_error(status_code: int, error_code: ErrorCode, retryable: bool = False) -> KeboolaApiError:
    return KeboolaApiError(
        message=f"{error_code} ({status_code})",
        status_code=status_code,
        error_code=error_code,
        retryable=retryable,
    )


class TestCreatedWorkspacePassword:
    """The workspaceCreate job may omit the secret; password logins get a reset."""

    @staticmethod
    def _password(
        mock_client: MagicMock, ws_data: dict, backend: str, key_pair: bool = False
    ) -> workspace_service_module.WorkspacePassword:
        return workspace_service_module._created_workspace_password(
            mock_client,
            ws_data,
            key_pair=MagicMock() if key_pair else None,
            backend=backend,
            branch_id=123,
            alias="prod",
        )

    def test_password_in_job_result_is_used_as_is(self) -> None:
        mock_client = MagicMock()

        secret = self._password(mock_client, SAMPLE_WORKSPACE, backend="redshift")

        assert secret.password == "s3cret!Passw0rd"
        assert secret.warning is None
        mock_client.reset_workspace_password.assert_not_called()

    def test_missing_password_is_reset(self) -> None:
        mock_client = MagicMock()
        mock_client.reset_workspace_password.return_value = {"password": "fresh"}

        secret = self._password(mock_client, SAMPLE_WORKSPACE_NO_PASSWORD, backend="redshift")

        assert secret.password == "fresh"
        assert secret.warning is None
        mock_client.reset_workspace_password.assert_called_once_with(42, branch_id=123)

    @pytest.mark.parametrize(
        ("backend", "key_pair"),
        [("snowflake", True), ("bigquery", False), ("BigQuery", False)],
        ids=["key-pair", "bigquery", "bigquery-case"],
    )
    def test_no_reset_when_no_password_is_expected(self, backend: str, key_pair: bool) -> None:
        mock_client = MagicMock()

        secret = self._password(
            mock_client, SAMPLE_WORKSPACE_NO_PASSWORD, backend=backend, key_pair=key_pair
        )

        assert secret.password == ""
        assert secret.warning is None
        mock_client.reset_workspace_password.assert_not_called()

    def test_failed_reset_becomes_a_warning(self) -> None:
        mock_client = MagicMock()
        mock_client.reset_workspace_password.side_effect = _api_error(403, ErrorCode.ACCESS_DENIED)

        secret = self._password(mock_client, SAMPLE_WORKSPACE_NO_PASSWORD, backend="redshift")

        assert secret.password == ""
        assert secret.warning is not None
        assert "kbagent workspace password --project prod --workspace-id 42" in secret.warning

    def test_create_workspace_surfaces_reset_password(self, tmp_config_dir: Path) -> None:
        """End to end through the service: the reset password reaches the result."""
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_config_workspace.return_value = SAMPLE_WORKSPACE_NO_PASSWORD
        mock_client.reset_workspace_password.return_value = {"password": "fresh"}
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        result = svc.create_workspace(alias="prod", name="ws", backend="redshift")

        assert result["password"] == "fresh"
        assert "warnings" not in result


class TestCreateWorkspaceOutcomeRule:
    """Which step-2 errors trash the sandbox config and which keep it (#755).

    Definite failure (rolled back): the create POST was refused (4xx) or
    proven undelivered (connect error, connect/pool timeout raised
    ``retryable=True``), or the --ui job failed or finished with no workspace.
    Unknown outcome (kept): a 5xx, a read/write timeout or RETRY_EXHAUSTED on
    the create POST, and any other error after the --ui job was queued.
    """

    @staticmethod
    def _client() -> MagicMock:
        mock_client = MagicMock()
        mock_client.list_dev_branches.return_value = [{"id": 123, "isDefault": True}]
        mock_client.create_sandbox_config.return_value = {"id": "cfg-1", "name": "ws"}
        mock_client.create_job.return_value = {"id": "j1", "branchId": "123"}
        mock_client.list_config_workspaces.return_value = []
        return mock_client

    @staticmethod
    def _create(tmp_config_dir: Path, mock_client: MagicMock, ui_mode: bool) -> KeboolaApiError:
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )
        with pytest.raises(KeboolaApiError) as exc_info:
            svc.create_workspace(alias="prod", name="ws", backend="snowflake", ui_mode=ui_mode)
        return exc_info.value

    @pytest.mark.parametrize(
        ("error", "rolled_back"),
        [
            pytest.param(_api_error(502, ErrorCode.API_ERROR), False, id="5xx-kept"),
            pytest.param(_api_error(0, ErrorCode.RETRY_EXHAUSTED, True), False, id="retry-kept"),
            pytest.param(_api_error(0, ErrorCode.TIMEOUT), False, id="read-timeout-kept"),
            pytest.param(_api_error(400, ErrorCode.API_ERROR), True, id="4xx-rolled-back"),
            pytest.param(
                _api_error(0, ErrorCode.CONNECTION_ERROR, True), True, id="connect-rolled-back"
            ),
            pytest.param(
                _api_error(0, ErrorCode.TIMEOUT, True), True, id="connect-timeout-rolled-back"
            ),
        ],
    )
    @pytest.mark.parametrize("ui_mode", [False, True], ids=["headless", "ui"])
    def test_create_post_error(
        self, tmp_config_dir: Path, error: KeboolaApiError, rolled_back: bool, ui_mode: bool
    ) -> None:
        """The create POST (headless workspace or --ui job) follows the POST rule."""
        mock_client = self._client()
        post = mock_client.create_job if ui_mode else mock_client.create_config_workspace
        post.side_effect = error

        exc = self._create(tmp_config_dir, mock_client, ui_mode)

        assert exc.details["sandbox_config_rolled_back"] is rolled_back
        assert mock_client.delete_config.called is rolled_back
        assert "job_id" not in exc.details

    @pytest.mark.parametrize(
        ("wait_error", "list_error", "rolled_back"),
        [
            pytest.param(
                _api_error(500, ErrorCode.QUEUE_JOB_FAILED), None, True, id="job-failed-rolled-back"
            ),
            pytest.param(None, None, True, id="no-workspace-rolled-back"),
            pytest.param(
                _api_error(504, ErrorCode.QUEUE_JOB_TIMEOUT, True), None, False, id="wait-timeout"
            ),
            pytest.param(
                _api_error(0, ErrorCode.CONNECTION_ERROR, True), None, False, id="poll-connect"
            ),
            pytest.param(_api_error(503, ErrorCode.API_ERROR), None, False, id="poll-5xx"),
            pytest.param(_api_error(404, ErrorCode.NOT_FOUND), None, False, id="poll-4xx"),
            pytest.param(
                None, _api_error(0, ErrorCode.CONNECTION_ERROR, True), False, id="lookup-connect"
            ),
            pytest.param(None, _api_error(502, ErrorCode.API_ERROR), False, id="lookup-5xx"),
        ],
    )
    def test_error_after_job_was_queued(
        self,
        tmp_config_dir: Path,
        wait_error: KeboolaApiError | None,
        list_error: KeboolaApiError | None,
        rolled_back: bool,
    ) -> None:
        """After the job exists, only a failed job or an empty lookup is definite."""
        mock_client = self._client()
        mock_client.wait_for_queue_job.side_effect = wait_error
        if list_error is not None:
            mock_client.list_config_workspaces.side_effect = list_error

        exc = self._create(tmp_config_dir, mock_client, ui_mode=True)

        assert exc.details["job_id"] == "j1"
        assert exc.details["sandbox_config_rolled_back"] is rolled_back
        assert mock_client.delete_config.called is rolled_back
        if not rolled_back:
            assert exc.details["sandbox_config_kept_reason"] == "outcome_unknown"
            assert "the outcome of job j1 is unknown" in exc.message

    @pytest.mark.parametrize(
        ("error", "rolled_back"),
        [
            pytest.param(
                _api_error(500, ErrorCode.STORAGE_JOB_FAILED), True, id="job-failed-rolled-back"
            ),
            pytest.param(_api_error(504, ErrorCode.STORAGE_JOB_TIMEOUT), False, id="timeout-kept"),
            pytest.param(_api_error(503, ErrorCode.API_ERROR), False, id="poll-5xx-kept"),
        ],
    )
    def test_headless_error_after_storage_job_was_queued(
        self, tmp_config_dir: Path, error: KeboolaApiError, rolled_back: bool
    ) -> None:
        """A failed workspaceCreate job is definite; a timed-out or unreadable one is not."""
        error.details["job_id"] = 7
        mock_client = self._client()
        mock_client.create_config_workspace.side_effect = error

        exc = self._create(tmp_config_dir, mock_client, ui_mode=False)

        assert exc.details["sandbox_config_rolled_back"] is rolled_back
        assert mock_client.delete_config.called is rolled_back
        if not rolled_back:
            assert "the outcome of job 7 is unknown" in exc.message

    def test_headless_failed_poll_keeps_config_end_to_end(
        self, tmp_config_dir: Path, httpx_mock, monkeypatch
    ) -> None:
        """Real client: a 404 on the job poll is unknown (job exists), not a refused POST."""
        monkeypatch.setattr("keboola_agent_cli.client._core.time.sleep", lambda _s: None)
        base = "https://connection.keboola.com/v2/storage"
        httpx_mock.add_response(
            url=f"{base}/branch/123/components/keboola.sandboxes/configs/cfg-1/workspaces?async=true",
            method="POST",
            json={"id": 7, "status": "waiting"},
            status_code=202,
        )
        httpx_mock.add_response(
            url=f"{base}/jobs/7", method="GET", json={"error": "nope"}, status_code=404
        )
        real_client = client_module.KeboolaClient(
            stack_url="https://connection.keboola.com", token="901-x-y"
        )
        mock_client = self._client()
        mock_client.create_config_workspace.side_effect = real_client.create_config_workspace

        exc = self._create(tmp_config_dir, mock_client, ui_mode=False)
        real_client.close()

        assert exc.details["job_id"] == 7
        assert exc.details["sandbox_config_rolled_back"] is False
        mock_client.delete_config.assert_not_called()

    def test_transport_error_after_send_keeps_config(self, tmp_config_dir: Path) -> None:
        """A dropped connection mid-POST is not mapped by ``_request``; the config stays."""
        mock_client = self._client()
        mock_client.create_config_workspace.side_effect = httpx.ReadError("connection reset")
        svc = WorkspaceService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=lambda url, token: mock_client,
        )

        with pytest.raises(httpx.ReadError):
            svc.create_workspace(alias="prod", name="ws", backend="snowflake")

        mock_client.delete_config.assert_not_called()
