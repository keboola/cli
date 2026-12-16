"""Tests for `kbagent rls subject`: the service, the CLI output and the REST route."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.auth.sentinel import make_session_token
from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.permissions import OPERATION_REGISTRY
from keboola_agent_cli.services.rls_subject_service import NO_SUBJECT_MESSAGE, RlsSubjectService

runner = CliRunner()
STACK_URL = "https://connection.keboola.com"
TEST_TOKEN = "999-token-abc"


def _store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path / "cfg")
    store.add_project(
        "prod",
        ProjectConfig(stack_url=STACK_URL, token=TEST_TOKEN, project_name="Prod", project_id=1234),
    )
    return store


def _verify(admin_id: int | None, admin_name: str | None = None) -> TokenVerifyResponse:
    return TokenVerifyResponse(
        token_id="901",
        token_description="jane@example.com",
        project_id=1234,
        project_name="Prod",
        owner_name="Prod",
        admin_id=admin_id,
        admin_name=admin_name,
    )


def _service(tmp_path: Path, verify: TokenVerifyResponse) -> tuple[RlsSubjectService, MagicMock]:
    client = MagicMock()
    client.__enter__.return_value = client
    client.verify_token.return_value = verify
    factory = MagicMock(return_value=client)
    return RlsSubjectService(config_store=_store(tmp_path), client_factory=factory), factory


class TestService:
    def test_admin_token_gives_keboola_subject(self, tmp_path: Path) -> None:
        service, factory = _service(tmp_path, _verify(4321, "Jane Doe"))

        result = service.get_subject("prod")

        factory.assert_called_once_with(STACK_URL, TEST_TOKEN)
        assert result == {
            "alias": "prod",
            "project_id": 1234,
            "token_id": "901",
            "token_description": "jane@example.com",
            "user_id": 4321,
            "user_name": "Jane Doe",
            "subject": "keboola|4321",
            "message": None,
        }

    def test_token_without_user_has_no_subject(self, tmp_path: Path) -> None:
        service, _ = _service(tmp_path, _verify(None))

        result = service.get_subject("prod")

        assert result["subject"] is None
        assert result["user_id"] is None
        assert result["message"] == NO_SUBJECT_MESSAGE

    def test_session_project_verifies_with_the_session_bearer(
        self, tmp_path: Path, httpx_mock: Any
    ) -> None:
        store = ConfigStore(config_dir=tmp_path / "cfg")
        store.add_project(
            "session",
            ProjectConfig(stack_url=STACK_URL, token=make_session_token(1234), project_id=1234),
        )
        provider = MagicMock()
        provider.get_access_token.return_value = "kbc_at_session"
        httpx_mock.add_response(
            url=f"{STACK_URL}/v2/storage/tokens/verify",
            method="GET",
            json={
                "id": "901",
                "description": "jane@example.com",
                "owner": {"id": 1234, "name": "Prod"},
                "admin": {"id": 4321, "name": "Jane Doe"},
            },
        )

        with patch(
            "keboola_agent_cli.auth.token_provider.get_session_token_provider",
            return_value=provider,
        ):
            result = RlsSubjectService(config_store=store).get_subject("session")

        request = httpx_mock.get_request()
        assert request.headers["Authorization"] == "Bearer kbc_at_session"
        assert request.headers["X-KBC-ProjectId"] == "1234"
        assert "X-StorageApi-Token" not in request.headers
        assert result["subject"] == "keboola|4321"
        assert result["user_name"] == "Jane Doe"
        assert result["message"] is None

    def test_unknown_alias_is_a_config_error(self, tmp_path: Path) -> None:
        service, factory = _service(tmp_path, _verify(4321))

        with pytest.raises(ConfigError, match="nope"):
            service.get_subject("nope")
        factory.assert_not_called()


def _run(tmp_path: Path, args: list[str], service: MagicMock) -> Any:
    with (
        patch("keboola_agent_cli.cli.ConfigStore") as mock_store,
        patch("keboola_agent_cli.cli.RlsSubjectService") as mock_service,
    ):
        mock_store.return_value = _store(tmp_path)
        mock_service.return_value = service
        return runner.invoke(app, args)


def _result(subject: str | None) -> dict[str, Any]:
    return {
        "alias": "prod",
        "project_id": 1234,
        "token_id": "901",
        "token_description": "jane@example.com",
        "user_id": 4321 if subject else None,
        "user_name": "Jane Doe" if subject else None,
        "subject": subject,
        "message": None if subject else NO_SUBJECT_MESSAGE,
    }


class TestCli:
    def test_json_shape(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.return_value = _result("keboola|4321")

        res = _run(tmp_path, ["--json", "rls", "subject", "--project", "prod"], service)

        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["status"] == "ok"
        assert payload["data"] == _result("keboola|4321")
        service.get_subject.assert_called_once_with("prod")

    def test_human_prints_only_the_subject_on_stdout(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.return_value = _result("keboola|4321")

        res = _run(tmp_path, ["rls", "subject", "--project", "prod"], service)

        assert res.exit_code == 0, res.output
        assert res.stdout.strip() == "keboola|4321"
        assert "Jane Doe (ID 4321)" in res.stderr

    def test_token_without_user_explains_and_exits_0(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.return_value = _result(None)

        res = _run(tmp_path, ["rls", "subject", "--project", "prod"], service)

        assert res.exit_code == 0, res.output
        assert res.stdout.strip() == ""
        assert "no RLS subject" in res.stderr

    def test_token_without_user_json(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.return_value = _result(None)

        res = _run(tmp_path, ["--json", "rls", "subject", "--project", "prod"], service)

        assert res.exit_code == 0, res.output
        data = json.loads(res.stdout)["data"]
        assert data["subject"] is None
        assert data["message"] == NO_SUBJECT_MESSAGE

    def test_invalid_token_is_an_auth_error(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.side_effect = KeboolaApiError(
            message="Invalid token", status_code=401, error_code=ErrorCode.INVALID_TOKEN
        )

        res = _run(tmp_path, ["--json", "rls", "subject", "--project", "prod"], service)

        assert res.exit_code == 3
        assert json.loads(res.stdout)["error"]["code"] == ErrorCode.INVALID_TOKEN

    def test_is_a_read(self) -> None:
        assert OPERATION_REGISTRY["rls.subject"] == "read"

    def test_allowed_under_deny_writes(self, tmp_path: Path) -> None:
        service = MagicMock()
        service.get_subject.return_value = _result("keboola|4321")

        res = _run(
            tmp_path, ["--json", "--deny-writes", "rls", "subject", "--project", "prod"], service
        )

        assert res.exit_code == 0, res.output


@pytest.mark.skipif(importlib.util.find_spec("fastapi") is None, reason="FastAPI not installed")
def test_rest_route_is_not_captured_by_the_policy_detail_route(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.server import create_app
    from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

    registry = ServiceRegistry.__new__(ServiceRegistry)
    registry.rls_subject = MagicMock()
    registry.rls_subject.get_subject.return_value = _result("keboola|4321")
    registry.rls = MagicMock()
    server = create_app(config_dir=str(tmp_path), auth_token="test-token")
    server.dependency_overrides[get_registry] = lambda: registry

    with TestClient(server) as client:
        res = client.get("/rls/prod/subject", headers={"Authorization": "Bearer test-token"})

    assert res.status_code == 200, res.text
    assert res.json() == _result("keboola|4321")
    registry.rls_subject.get_subject.assert_called_once_with("prod")
    registry.rls.get_policy.assert_not_called()
