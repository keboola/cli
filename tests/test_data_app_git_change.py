"""Tests for ``data-app git-change`` (sandboxes-service ``POST /v2/apps/{id}/git-repo/change``).

Client: 204 and the appBusy retry; service: body building, 409 reason
messages; CLI: confirm prompt, secrets, ``--deploy``; serve route.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.data_science_client import DataScienceClient
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services.config_service import ConfigService
from keboola_agent_cli.services.data_app_git_service import DataAppGitService
from keboola_agent_cli.services.job_service import JobService
from keboola_agent_cli.services.project_service import ProjectService

TEST_TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
CHANGE_URL = "https://data-science.keboola.com/v2/apps/42/git-repo/change"
DEPLOY_URL = "https://data-science.keboola.com/v2/apps/42/deployments"
SECRET = "s3cr3t-pass-do-not-leak"
SSH_SECRET = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAsecretkey\n-----END OPENSSH PRIVATE KEY-----"
OK_RESULT = {
    "httpsUrl": "https://github.com/acme/dash",
    "sshUrl": None,
    "isManagedGitRepo": False,
    "branch": "main",
    "authType": "organization",
    "configVersion": "7",
}

runner = CliRunner()


def _busy(reason: str = "appBusy") -> dict:
    return {"error": "The app is busy.", "context": {"reason": reason}}


@pytest.fixture
def no_sleep():
    with patch("keboola_agent_cli.data_science_client.time.sleep") as sleep:
        yield sleep


def _client() -> DataScienceClient:
    return DataScienceClient(stack_url="https://connection.keboola.com", token=TEST_TOKEN)


class TestClientChange:
    def test_200_returns_body_and_posts_target(self, httpx_mock) -> None:
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        with _client() as client:
            result = client.change_git_repo("42", {"target": "managed"})
        assert result == OK_RESULT
        assert json.loads(httpx_mock.get_requests()[0].content) == {"target": "managed"}

    def test_204_returns_none(self, httpx_mock) -> None:
        httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=204)
        with _client() as client:
            assert client.change_git_repo("42", {"target": "managed"}) is None

    def test_409_reason_is_in_error_details(self, httpx_mock) -> None:
        httpx_mock.add_response(
            method="POST", url=CHANGE_URL, status_code=409, json=_busy("openDrafts")
        )
        with _client() as client, pytest.raises(KeboolaApiError) as exc:
            client.change_git_repo("42", {"target": "managed"})
        assert exc.value.details["api_error_reason"] == "openDrafts"

    @pytest.mark.parametrize("reason", ["appBusy", "configurationChanged"])
    def test_retries_busy_then_succeeds(self, httpx_mock, no_sleep, reason) -> None:
        httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=409, json=_busy(reason))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=409, json=_busy(reason))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        with _client() as client:
            assert client.change_git_repo("42", {"target": "managed"}) == OK_RESULT
        assert len(httpx_mock.get_requests()) == 3
        assert no_sleep.call_count == 2

    def test_gives_up_after_bounded_retries(self, httpx_mock, no_sleep) -> None:
        for _ in range(4):
            httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=409, json=_busy())
        with _client() as client, pytest.raises(KeboolaApiError) as exc:
            client.change_git_repo("42", {"target": "managed"})
        assert exc.value.details["api_error_reason"] == "appBusy"
        assert len(httpx_mock.get_requests()) == 4

    def test_other_409_is_not_retried(self, httpx_mock, no_sleep) -> None:
        httpx_mock.add_response(
            method="POST", url=CHANGE_URL, status_code=409, json=_busy("branchNotFound")
        )
        with _client() as client, pytest.raises(KeboolaApiError):
            client.change_git_repo("42", {"target": "managed"})
        assert len(httpx_mock.get_requests()) == 1
        no_sleep.assert_not_called()

    def test_deployment_retries_app_busy(self, httpx_mock, no_sleep) -> None:
        httpx_mock.add_response(method="POST", url=DEPLOY_URL, status_code=409, json=_busy())
        httpx_mock.add_response(method="POST", url=DEPLOY_URL, status_code=202, json={"id": "d1"})
        with _client() as client:
            assert client.create_deployment("42", config_version="3") == {"id": "d1"}
        assert len(httpx_mock.get_requests()) == 2

    def test_deployment_does_not_retry_configuration_changed(self, httpx_mock, no_sleep) -> None:
        httpx_mock.add_response(
            method="POST", url=DEPLOY_URL, status_code=409, json=_busy("configurationChanged")
        )
        with _client() as client, pytest.raises(KeboolaApiError):
            client.create_deployment("42", config_version="3")
        assert len(httpx_mock.get_requests()) == 1

    def test_credential_create_retries_app_busy(self, httpx_mock, no_sleep) -> None:
        url = "https://data-science.keboola.com/v2/apps/42/git-repo/credentials"
        httpx_mock.add_response(method="POST", url=url, status_code=409, json=_busy())
        httpx_mock.add_response(method="POST", url=url, status_code=201, json={"id": "c1"})
        with _client() as client:
            created = client.create_git_credential("42", type_="http_token", permissions="readOnly")
        assert created == {"id": "c1"}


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


def _service(store: ConfigStore, ds: MagicMock) -> DataAppGitService:
    return DataAppGitService(
        config_store=store,
        client_factory=lambda url, token: MagicMock(),
        ds_client_factory=lambda url, token: ds,
    )


def _conflict(reason: str | None) -> KeboolaApiError:
    details = {"api_error_reason": reason} if reason else {}
    return KeboolaApiError(
        message="API error 409 from server: boom",
        status_code=409,
        error_code=ErrorCode.API_ERROR,
        retryable=False,
        details=details,
    )


class TestServiceChange:
    def test_external_with_password_builds_body_and_maps_result(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.return_value = OK_RESULT | {"authType": "password"}
        result = _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod",
            app_id="42",
            target="external",
            repository="https://github.com/acme/dash",
            branch="release",
            entrypoint="app.py",
            auth_type="password",
            username="bot",
            password=SECRET,
        )
        body = ds.change_git_repo.call_args.args[1]
        assert body == {
            "target": "external",
            "repository": "https://github.com/acme/dash",
            "branch": "release",
            "entrypoint": "app.py",
            "auth": {"type": "password", "username": "bot", "password": SECRET},
        }
        assert result["status"] == "changed"
        assert result["git_auth"] == "password"
        assert result["config_version"] == "7"
        assert result["branch"] == "main"
        assert result["https_url"] == "https://github.com/acme/dash"
        assert result["is_managed_git_repo"] is False
        assert SECRET not in json.dumps(result)

    def test_omitted_fields_are_not_sent(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.return_value = OK_RESULT
        _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod", app_id="42", target="managed"
        )
        assert ds.change_git_repo.call_args.args[1] == {"target": "managed"}

    def test_ssh_key_auth_body(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.return_value = OK_RESULT | {"authType": "sshKey"}
        result = _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod",
            app_id="42",
            target="external",
            repository="git@github.com:acme/dash.git",
            auth_type="sshKey",
            ssh_key=SSH_SECRET,
        )
        auth = ds.change_git_repo.call_args.args[1]["auth"]
        assert auth == {"type": "sshKey", "sshKey": SSH_SECRET}
        assert "AAAAsecretkey" not in json.dumps(result)

    def test_204_is_unchanged(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.return_value = None
        result = _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod", app_id="42", target="managed"
        )
        assert result["status"] == "unchanged"
        assert "nothing changed" in result["message"].lower()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"target": "external"},
            {"target": "managed", "repository": "https://github.com/a/b"},
            {"target": "managed", "auth_type": "none"},
            {"target": "other"},
            {"target": "external", "repository": "https://x/a/b", "auth_type": "password"},
            {"target": "external", "repository": "https://x/a/b", "auth_type": "sshKey"},
            {"target": "external", "repository": "https://x/a/b", "auth_type": "bogus"},
        ],
    )
    def test_invalid_combinations_fail_before_any_call(self, tmp_path, kwargs) -> None:
        ds = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:
            _service(_make_store(tmp_path), ds).change_data_app_git_repository(
                alias="prod", app_id="42", **kwargs
            )
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        ds.change_git_repo.assert_not_called()

    @pytest.mark.parametrize(
        ("reason", "needle"),
        [
            ("openDrafts", "draft"),
            ("targetUnreachable", "reach"),
            ("branchNotFound", "branch"),
            ("appBusy", "busy"),
            ("configurationChanged", "changed"),
            ("configurationNotFound", "configuration"),
            ("managedRepositoryNotFound", "external"),
        ],
    )
    def test_each_409_reason_has_its_own_message(self, tmp_path, reason, needle) -> None:
        ds = MagicMock()
        ds.change_git_repo.side_effect = _conflict(reason)
        with pytest.raises(KeboolaApiError) as exc:
            _service(_make_store(tmp_path), ds).change_data_app_git_repository(
                alias="prod", app_id="42", target="managed"
            )
        assert exc.value.status_code == 409
        assert exc.value.details["reason"] == reason
        assert needle in exc.value.message.lower()
        assert "boom" in exc.value.message

    def test_409_without_reason_keeps_server_message(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.side_effect = _conflict(None)
        with pytest.raises(KeboolaApiError) as exc:
            _service(_make_store(tmp_path), ds).change_data_app_git_repository(
                alias="prod", app_id="42", target="managed"
            )
        assert "boom" in exc.value.message

    def test_403_gets_admin_hint(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.side_effect = KeboolaApiError(
            message="Access denied: nope",
            status_code=403,
            error_code=ErrorCode.ACCESS_DENIED,
            retryable=False,
        )
        with pytest.raises(KeboolaApiError) as exc:
            _service(_make_store(tmp_path), ds).change_data_app_git_repository(
                alias="prod", app_id="42", target="managed"
            )
        assert "admin" in exc.value.message.lower()


def _invoke(args: list[str], *, store: ConfigStore, git_service, data_app_service=None, stdin=None):
    with (
        patch("keboola_agent_cli.cli.ConfigStore") as MockStore,
        patch("keboola_agent_cli.cli.ProjectService") as MockProj,
        patch("keboola_agent_cli.cli.ConfigService") as MockCfg,
        patch("keboola_agent_cli.cli.JobService") as MockJob,
        patch("keboola_agent_cli.cli.DataAppGitService") as MockGit,
        patch("keboola_agent_cli.cli.DataAppService") as MockApp,
    ):
        MockStore.return_value = store
        MockProj.return_value = ProjectService(config_store=store)
        MockCfg.return_value = ConfigService(config_store=store)
        MockJob.return_value = JobService(config_store=store)
        MockGit.return_value = git_service
        MockApp.return_value = data_app_service or MagicMock()
        return runner.invoke(app, args, input=stdin)


def _changed(**extra) -> dict:
    return {
        "project_alias": "prod",
        "app_id": "42",
        "status": "changed",
        "https_url": "https://github.com/acme/dash",
        "ssh_url": None,
        "is_managed_git_repo": False,
        "branch": "main",
        "git_auth": "organization",
        "config_version": "7",
        "message": "Git repository changed.",
    } | extra


BASE = ["--json", "data-app", "git-change", "--project", "prod", "--app-id", "42"]


class TestCli:
    def test_switch_managed_to_external_json(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed()
        result = _invoke(
            [
                *BASE,
                "--git-repo",
                "https://github.com/acme/dash",
                "--git-auth",
                "organization",
                "--yes",
            ],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["data"]["status"] == "changed"
        kwargs = git.change_data_app_git_repository.call_args.kwargs
        assert kwargs["target"] == "external"
        assert kwargs["repository"] == "https://github.com/acme/dash"
        assert kwargs["auth_type"] == "organization"

    def test_managed_flag_targets_managed(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(is_managed_git_repo=True)
        result = _invoke(
            [*BASE, "--managed", "--yes"], store=_make_store(tmp_path), git_service=git
        )
        assert result.exit_code == 0, result.output
        assert git.change_data_app_git_repository.call_args.kwargs["target"] == "managed"

    def test_204_prints_nothing_changed_and_exits_0(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(
            status="unchanged", message="Nothing changed."
        )
        result = _invoke(
            ["data-app", "git-change", "--project", "prod", "--app-id", "42", "--managed", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 0, result.output
        assert "nothing changed" in result.output.lower()

    def test_open_drafts_conflict_exits_nonzero_with_message(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.side_effect = KeboolaApiError(
            message="The app has open drafts. Publish or delete them first.",
            status_code=409,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
            details={"reason": "openDrafts"},
        )
        result = _invoke(
            [*BASE, "--managed", "--yes"], store=_make_store(tmp_path), git_service=git
        )
        assert result.exit_code != 0
        assert "open drafts" in result.output

    def test_without_yes_and_no_terminal_refuses(self, tmp_path) -> None:
        git = MagicMock()
        result = _invoke(
            ["data-app", "git-change", "--project", "prod", "--app-id", "42", "--managed"],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 2
        assert "--yes" in result.output
        git.change_data_app_git_repository.assert_not_called()

    def test_password_from_stdin_never_reaches_output(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(git_auth="password")
        result = _invoke(
            [
                *BASE,
                "--git-repo",
                "https://github.com/acme/dash",
                "--git-username",
                "bot",
                "--git-pat-stdin",
                "--yes",
            ],
            store=_make_store(tmp_path),
            git_service=git,
            stdin=SECRET + "\n",
        )
        assert result.exit_code == 0, result.output
        kwargs = git.change_data_app_git_repository.call_args.kwargs
        assert kwargs["auth_type"] == "password"
        assert kwargs["username"] == "bot"
        assert kwargs["password"] == SECRET
        assert SECRET not in result.output

    def test_ssh_key_file_is_read(self, tmp_path) -> None:
        key = tmp_path / "id"
        key.write_text(SSH_SECRET)
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(git_auth="sshKey")
        result = _invoke(
            [
                *BASE,
                "--git-repo",
                "git@github.com:acme/dash.git",
                "--git-ssh-key-file",
                str(key),
                "--yes",
            ],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 0, result.output
        kwargs = git.change_data_app_git_repository.call_args.kwargs
        assert kwargs["auth_type"] == "sshKey"
        assert kwargs["ssh_key"].startswith("-----BEGIN OPENSSH")
        assert "AAAAsecretkey" not in result.output

    @pytest.mark.parametrize(
        "extra",
        [
            [],
            ["--managed", "--git-repo", "https://github.com/a/b"],
            ["--managed", "--git-auth", "none"],
            [
                "--git-repo",
                "https://github.com/a/b",
                "--git-auth",
                "organization",
                "--git-username",
                "u",
            ],
            ["--git-repo", "https://github.com/a/b", "--git-auth", "bogus"],
            ["--git-repo", "https://github.com/a/b", "--git-username", "u"],
        ],
    )
    def test_bad_flag_combinations_exit_2(self, tmp_path, extra) -> None:
        git = MagicMock()
        result = _invoke([*BASE, *extra, "--yes"], store=_make_store(tmp_path), git_service=git)
        assert result.exit_code == 2, result.output
        git.change_data_app_git_repository.assert_not_called()

    def test_deploy_runs_after_change_with_new_config_version(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed()
        apps = MagicMock()
        apps.deploy_data_app.return_value = {"app_id": "42", "deployment_id": "d9"}
        result = _invoke(
            [*BASE, "--managed", "--deploy", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
            data_app_service=apps,
        )
        assert result.exit_code == 0, result.output
        kwargs = apps.deploy_data_app.call_args.kwargs
        assert kwargs["config_version"] == "7"
        assert kwargs["alias"] == "prod"
        assert json.loads(result.output)["data"]["deployment"]["deployment_id"] == "d9"

    def test_deploy_skipped_when_nothing_changed(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(status="unchanged")
        apps = MagicMock()
        result = _invoke(
            [*BASE, "--managed", "--deploy", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
            data_app_service=apps,
        )
        assert result.exit_code == 0, result.output
        apps.deploy_data_app.assert_not_called()

    def test_deploy_failure_after_change_is_reported_and_exits_nonzero(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed()
        apps = MagicMock()
        apps.deploy_data_app.side_effect = KeboolaApiError(
            message="deploy boom", status_code=500, error_code=ErrorCode.API_ERROR, retryable=False
        )
        result = _invoke(
            [*BASE, "--managed", "--deploy", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
            data_app_service=apps,
        )
        assert result.exit_code != 0
        assert "deploy boom" in result.output
        assert "config_version" in result.output or "7" in result.output


class TestServe:
    @staticmethod
    def _client(tmp_path: Path, git: MagicMock):
        from fastapi.testclient import TestClient

        from keboola_agent_cli.server import create_app
        from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

        registry = ServiceRegistry.__new__(ServiceRegistry)
        registry.config_store = _make_store(tmp_path)
        registry.data_app_git = git
        serve_app = create_app(config_dir=str(tmp_path), auth_token="test-token")
        serve_app.dependency_overrides[get_registry] = lambda: registry
        return TestClient(serve_app)

    def test_route_forwards_body(self, tmp_path: Path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed()
        with self._client(tmp_path, git) as client:
            res = client.post(
                "/data-apps/prod/42/git-repo/change",
                headers={"Authorization": "Bearer test-token"},
                json={
                    "target": "external",
                    "repository": "https://github.com/acme/dash",
                    "auth_type": "password",
                    "username": "bot",
                    "password": SECRET,
                },
            )
        assert res.status_code == 200, res.text
        kwargs = git.change_data_app_git_repository.call_args.kwargs
        assert kwargs["alias"] == "prod"
        assert kwargs["target"] == "external"
        assert kwargs["password"] == SECRET
        assert SECRET not in res.text

    def test_route_refuses_undeclared_fields(self, tmp_path: Path) -> None:
        git = MagicMock()
        with self._client(tmp_path, git) as client:
            res = client.post(
                "/data-apps/prod/42/git-repo/change",
                headers={"Authorization": "Bearer test-token"},
                json={"target": "managed", "bogus": 1},
            )
        assert res.status_code == 422
        git.change_data_app_git_repository.assert_not_called()

    def test_permission_is_write(self) -> None:
        from keboola_agent_cli.permissions import OPERATION_REGISTRY

        assert OPERATION_REGISTRY["data-app.git-change"] == "write"


def test_git_auth_set_refusal_for_managed_app_names_git_change(tmp_path: Path) -> None:
    ds = MagicMock()
    ds.get_app.return_value = {"id": "42", "hasManagedGitRepo": True, "configId": "c1"}
    with pytest.raises(KeboolaApiError) as exc:
        _service(_make_store(tmp_path), ds).set_data_app_git_auth(
            alias="prod", app_id="42", git_auth="organization"
        )
    assert "git-change" in exc.value.message


class TestDryRunAndSshEnv:
    def test_service_dry_run_redacts_secrets_and_sends_nothing(self, tmp_path) -> None:
        ds = MagicMock()
        result = _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod",
            app_id="42",
            target="external",
            repository="https://github.com/acme/dash",
            auth_type="password",
            username="bot",
            password=SECRET,
            dry_run=True,
        )
        ds.change_git_repo.assert_not_called()
        assert result["status"] == "dry_run"
        assert result["request"]["auth"] == {
            "type": "password",
            "username": "bot",
            "password": "***",
        }
        assert SECRET not in json.dumps(result)

    def test_cli_dry_run_needs_no_confirmation(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = {
            "status": "dry_run",
            "request": {"target": "managed"},
            "message": "Dry run.",
        }
        result = _invoke(
            [
                "data-app",
                "git-change",
                "--project",
                "prod",
                "--app-id",
                "42",
                "--managed",
                "--dry-run",
            ],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 0, result.output
        assert git.change_data_app_git_repository.call_args.kwargs["dry_run"] is True

    def test_ssh_key_from_stdin(self, tmp_path) -> None:
        git = MagicMock()
        git.change_data_app_git_repository.return_value = _changed(git_auth="sshKey")
        result = _invoke(
            [*BASE, "--git-repo", "git@github.com:a/b.git", "--git-ssh-key-stdin", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
            stdin=SSH_SECRET,
        )
        assert result.exit_code == 0, result.output
        assert git.change_data_app_git_repository.call_args.kwargs["ssh_key"] == SSH_SECRET


@pytest.mark.parametrize(
    "kwargs", [{"target": "managed"}, {"target": "external", "repository": "https://h/o/r"}]
)
def test_app_without_git_section_is_sent_straight_to_the_service(tmp_path, kwargs) -> None:
    ds = MagicMock()
    ds.get_git_repo.side_effect = _conflict(None)
    ds.change_git_repo.return_value = OK_RESULT
    result = _service(_make_store(tmp_path), ds).change_data_app_git_repository(
        alias="prod", app_id="42", **kwargs
    )
    assert result["status"] == "changed"
    ds.get_app.assert_not_called()


MANAGED_WARNING = "The Keboola-managed repository will be deleted"


class TestManagedRepositoryDeletionWarning:
    def _switch(
        self,
        tmp_path,
        ds,
        target: str = "external",
        repository: str | None = "https://github.com/acme/dash",
        dry_run: bool = False,
    ) -> dict:
        return _service(_make_store(tmp_path), ds).change_data_app_git_repository(
            alias="prod", app_id="42", target=target, repository=repository, dry_run=dry_run
        )

    def test_leaving_a_managed_repository_warns(self, tmp_path) -> None:
        ds = MagicMock()
        ds.get_git_repo.return_value = {"isManagedGitRepo": True}
        ds.change_git_repo.return_value = OK_RESULT
        result = self._switch(tmp_path, ds)
        assert [w["code"] for w in result["warnings"]] == ["MANAGED_REPOSITORY_WILL_BE_DELETED"]
        message = result["warnings"][0]["message"]
        assert MANAGED_WARNING in message
        assert "Update every reference" in message
        assert "local clones, remotes, CI, scripts" in message

    def test_external_to_external_has_no_warning(self, tmp_path) -> None:
        ds = MagicMock()
        ds.get_git_repo.return_value = {"isManagedGitRepo": False}
        ds.change_git_repo.return_value = OK_RESULT
        assert self._switch(tmp_path, ds)["warnings"] == []

    def test_switch_to_managed_has_no_warning_and_reads_nothing(self, tmp_path) -> None:
        ds = MagicMock()
        ds.change_git_repo.return_value = OK_RESULT
        result = self._switch(tmp_path, ds, target="managed", repository=None)
        assert result["warnings"] == []
        ds.get_git_repo.assert_not_called()

    def test_unreadable_repository_does_not_block_the_switch(self, tmp_path) -> None:
        ds = MagicMock()
        ds.get_git_repo.side_effect = _conflict(None)
        ds.change_git_repo.return_value = OK_RESULT
        result = self._switch(tmp_path, ds)
        assert result["status"] == "changed"
        assert result["warnings"] == []

    def test_nothing_changed_has_no_warning(self, tmp_path) -> None:
        ds = MagicMock()
        ds.get_git_repo.return_value = {"isManagedGitRepo": True}
        ds.change_git_repo.return_value = None
        result = self._switch(tmp_path, ds)
        assert result["status"] == "unchanged"
        assert result["warnings"] == []

    def test_dry_run_reads_nothing(self, tmp_path) -> None:
        ds = MagicMock()
        result = self._switch(tmp_path, ds, dry_run=True)
        assert result["status"] == "dry_run"
        ds.get_git_repo.assert_not_called()

    def test_human_output_shows_the_warning(self, tmp_path) -> None:
        git = MagicMock()
        warning = {"code": "MANAGED_REPOSITORY_WILL_BE_DELETED", "message": MANAGED_WARNING + "."}
        git.change_data_app_git_repository.return_value = _changed(warnings=[warning])
        result = _invoke(
            [
                "data-app",
                "git-change",
                "--project",
                "prod",
                "--app-id",
                "42",
                "--git-repo",
                "https://github.com/acme/dash",
                "--yes",
            ],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert result.exit_code == 0, result.output
        assert MANAGED_WARNING in result.output

    def test_json_output_carries_the_warning(self, tmp_path) -> None:
        git = MagicMock()
        warning = {"code": "MANAGED_REPOSITORY_WILL_BE_DELETED", "message": MANAGED_WARNING + "."}
        git.change_data_app_git_repository.return_value = _changed(warnings=[warning])
        result = _invoke(
            [*BASE, "--git-repo", "https://github.com/acme/dash", "--yes"],
            store=_make_store(tmp_path),
            git_service=git,
        )
        assert json.loads(result.output)["data"]["warnings"] == [warning]
