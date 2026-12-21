"""Tests for ``data-app git-check`` (read-only pre-check of a Git repository switch).

Client: ``GET /v2/apps/{id}/drafts`` and ``POST /git/repository``; service: all 8
blocker reasons, multiple blockers at once, empty repo, managed target, create flow
without ``app_id``, bad arguments, secret scrubbing; CLI: flags, secret inputs,
JSON + human output, read-only permissions; serve: ``POST /data-apps/{project}/git-repo/check``.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import quote

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.data_science_client import DataScienceClient
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services.data_app_git_service import DataAppGitService

TEST_TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
APP_URL = "https://data-science.keboola.com/v2/apps/42"
DRAFTS_URL = "https://data-science.keboola.com/v2/apps/42/drafts"
BRANCHES_URL = "https://data-science.keboola.com/v2/apps/42/git-repo/branches"
PROBE_URL = "https://data-science.keboola.com/git/repository"
REPO_URL = "https://github.com/acme/dashboard"
SECRET = "s3cr3t+p@ss/do-not-leak"
SSH_SECRET = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAsecretkey\n-----END OPENSSH PRIVATE KEY-----"

runner = CliRunner()
fastapi_missing = importlib.util.find_spec("fastapi") is None


def _client() -> DataScienceClient:
    return DataScienceClient(stack_url="https://connection.keboola.com", token=TEST_TOKEN)


def _store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path)
    store.add_project(
        "prod",
        ProjectConfig(stack_url="https://connection.keboola.com", token=TEST_TOKEN),
    )
    return store


def _make_service(tmp_path: Path, ds_mock: MagicMock) -> DataAppGitService:
    store = _store(tmp_path)
    storage_mock = MagicMock()
    storage_mock.__enter__.return_value = storage_mock
    storage_mock.__exit__.return_value = None
    storage_mock.list_dev_branches.return_value = [{"id": 100, "isDefault": True}]
    return DataAppGitService(
        config_store=store,
        client_factory=lambda _url, _tok: storage_mock,
        ds_client_factory=lambda _url, _tok: ds_mock,
    )


class TestClientCheckGitRepository:
    def test_list_drafts_returns_list(self, httpx_mock) -> None:
        drafts = [{"id": "d-1", "gitBranch": "feat-a"}]
        httpx_mock.add_response(method="GET", url=DRAFTS_URL, json=drafts)
        with _client() as client:
            assert client.list_drafts("42") == drafts

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            (
                {"defaultBranch": "main", "branches": [{"name": "main"}, {"name": "dev"}]},
                ["main", "dev"],
            ),
            ({"defaultBranch": "main", "branches": []}, []),
        ],
    )
    def test_list_app_git_branches_returns_names(self, httpx_mock, response, expected) -> None:
        httpx_mock.add_response(method="GET", url=BRANCHES_URL, json=response)
        with _client() as client:
            assert client.list_app_git_branches("42") == expected

    @pytest.mark.parametrize(
        "response",
        [{}, {"defaultBranch": "main"}, {"branches": None}, {"branches": {}}, [], "oops"],
    )
    def test_list_app_git_branches_refuses_unexpected_response(self, httpx_mock, response) -> None:
        httpx_mock.add_response(method="GET", url=BRANCHES_URL, json=response)
        with _client() as client, pytest.raises(ValueError, match="branches"):
            client.list_app_git_branches("42")

    @pytest.mark.parametrize(
        ("auth", "expected_body"),
        [
            (
                {"type": "organization"},
                {"repository": REPO_URL, "branch": "main", "authType": "organization"},
            ),
            (
                {"type": "password", "username": "bot", "password": SECRET},
                {"repository": REPO_URL, "branch": "main", "username": "bot", "password": SECRET},
            ),
            (
                {"type": "sshKey", "sshKey": SSH_SECRET},
                {"repository": REPO_URL, "branch": "main", "sshKey": SSH_SECRET},
            ),
            (
                {"type": "none"},
                {"repository": REPO_URL, "branch": "main"},
            ),
        ],
    )
    def test_check_git_repository_payloads(self, httpx_mock, auth, expected_body) -> None:
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}, {"branch": "dev"}]}},
        )
        with _client() as client:
            branches = client.check_git_repository(REPO_URL, branch="main", auth=auth)
        assert branches == ["main", "dev"]
        assert json.loads(httpx_mock.get_requests()[0].content) == expected_body

    def test_check_git_repository_empty_repo(self, httpx_mock) -> None:
        httpx_mock.add_response(method="POST", url=PROBE_URL, json={"repository": {"branches": []}})
        with _client() as client:
            branches = client.check_git_repository(REPO_URL, auth={"type": "organization"})
        assert branches == []
        assert json.loads(httpx_mock.get_requests()[0].content) == {
            "repository": REPO_URL,
            "authType": "organization",
        }


class TestServiceGitCheck:
    def test_external_ready(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": True}
        ds.list_drafts.return_value = []
        ds.list_app_git_branches.return_value = ["main"]
        ds.check_git_repository.return_value = ["main", "staging"]

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            app_id="42",
            repository=REPO_URL,
            branch="main",
        )
        assert result["can_change"] is True
        assert result["blockers"] == []
        assert result["repository_empty"] is False
        assert result["source_repository_empty"] is False
        assert result["branches"] == ["main", "staging"]
        assert "No blocker found" in result["hint"]
        ds.list_app_git_branches.assert_called_once_with("42")
        ds.check_git_repository.assert_called_once_with(
            REPO_URL, branch="main", auth={"type": "organization"}
        )

    def test_empty_repo_is_not_a_blocker(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.check_git_repository.return_value = []

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            repository=REPO_URL,
            branch="main",
        )
        assert result["can_change"] is True
        assert result["blockers"] == []
        assert result["repository_empty"] is True
        assert result["branches"] == []
        assert "empty" in result["hint"].lower()
        ds.get_app.assert_not_called()
        ds.list_drafts.assert_not_called()

    def test_branch_not_found(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.check_git_repository.return_value = ["main", "develop"]

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            repository=REPO_URL,
            branch="release",
        )
        assert result["can_change"] is False
        assert result["repository_empty"] is False
        assert len(result["blockers"]) == 1
        assert result["blockers"][0]["reason"] == "branchNotFound"
        assert "release" in result["blockers"][0]["message"]
        assert "main, develop" in result["blockers"][0]["message"]

    def test_open_drafts_and_repo_blocker_reported_together(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": True}
        ds.list_drafts.return_value = [
            {"id": "d-1", "gitBranch": "feat-1"},
            {"id": "d-2", "gitBranch": "feat-2"},
        ]
        ds.check_git_repository.side_effect = KeboolaApiError(
            message='No GitHub connection for "acme" in organization "123".',
            status_code=400,
            error_code=ErrorCode.API_ERROR,
        )

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            app_id="42",
            repository=REPO_URL,
        )
        assert result["can_change"] is False
        reasons = [b["reason"] for b in result["blockers"]]
        assert reasons == ["openDrafts", "noGitHubConnection"]
        assert "d-1 (branch feat-1)" in result["blockers"][0]["message"]
        assert "d-2 (branch feat-2)" in result["blockers"][0]["message"]
        assert "connect-github" in result["blockers"][1]["fix"]

    def test_drafts_unknown_when_list_drafts_fails(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": False}
        ds.list_drafts.side_effect = RuntimeError("endpoint unavailable")
        ds.check_git_repository.return_value = ["main"]

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            app_id="42",
            repository=REPO_URL,
            branch="main",
        )
        assert result["can_change"] is False
        assert [b["reason"] for b in result["blockers"]] == ["draftsUnknown"]

    @pytest.mark.parametrize(
        ("status_code", "api_message", "expected_reason"),
        [
            (403, "Forbidden", "notAdmin"),
            (400, 'No GitHub connection for "acme" in organization "1".', "noGitHubConnection"),
            (400, "Found no GitHub connection for owner.", "noGitHubConnection"),
            (
                400,
                "The requested repository is not covered by this GitHub installation.",
                "repositoryNotCovered",
            ),
            (
                400,
                'No GitHub connection in this organization covers "acme/dashboard".',
                "repositoryNotCovered",
            ),
            (
                400,
                'No GitHub App is registered for "git.corp.local" on this stack.',
                "hostNotSupported",
            ),
            (
                400,
                "GitHub App on this stack cannot issue Git tokens for this host.",
                "hostNotSupported",
            ),
            (
                400,
                'Repository host "gitlab.com" cannot use "authType: organization".',
                "hostNotSupported",
            ),
            (400, "fatal: repository not found", "targetUnreachable"),
        ],
    )
    def test_probe_error_mapping(
        self, tmp_path: Path, status_code: int, api_message: str, expected_reason: str
    ) -> None:
        ds = MagicMock()
        ds.check_git_repository.side_effect = KeboolaApiError(
            message=api_message, status_code=status_code, error_code=ErrorCode.API_ERROR
        )

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            repository=REPO_URL,
        )
        assert result["can_change"] is False
        assert len(result["blockers"]) == 1
        assert result["blockers"][0]["reason"] == expected_reason
        assert result["blockers"][0]["fix"]

    @pytest.mark.parametrize("status_code", [404, 500])
    def test_non_blocker_status_is_reraised_with_secrets_scrubbed(
        self, tmp_path: Path, status_code: int
    ) -> None:
        ds = MagicMock()
        ds.check_git_repository.side_effect = KeboolaApiError(
            message=f"Server failed with {SECRET} and {quote(SECRET, safe='')}",
            status_code=status_code,
            error_code=ErrorCode.API_ERROR,
        )

        with pytest.raises(KeboolaApiError) as exc:
            _make_service(tmp_path, ds).check_data_app_git_repository(
                alias="prod",
                target="external",
                repository=REPO_URL,
                auth_type="password",
                username="bot",
                password=SECRET,
            )
        assert exc.value.status_code == status_code
        assert SECRET not in exc.value.message
        assert quote(SECRET, safe="") not in exc.value.message
        assert "[redacted]" in exc.value.message

    def test_secrets_scrubbed_from_blocker_message(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.check_git_repository.side_effect = KeboolaApiError(
            message=f"git clone failed: https://bot:{quote(SECRET, safe='')}@github.com/acme/dash ({SECRET})",
            status_code=400,
            error_code=ErrorCode.API_ERROR,
        )

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            repository=REPO_URL,
            auth_type="password",
            username="bot",
            password=SECRET,
        )
        serialized = json.dumps(result)
        assert SECRET not in serialized
        assert quote(SECRET, safe="") not in serialized
        assert "[redacted]" in serialized

    def test_managed_skips_drafts_when_already_managed(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": True}

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod", target="managed", app_id="42"
        )
        assert result["can_change"] is True
        assert result["blockers"] == []
        assert result["repository_empty"] is None
        ds.list_drafts.assert_not_called()
        ds.check_git_repository.assert_not_called()

    def test_managed_checks_drafts_when_external(self, tmp_path: Path) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": False}
        ds.list_drafts.return_value = [{"id": "d-9", "gitBranch": "wip"}]

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod", target="managed", app_id="42"
        )
        assert result["can_change"] is False
        assert [b["reason"] for b in result["blockers"]] == ["openDrafts"]
        ds.check_git_repository.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"target": "bogus", "app_id": "42"},
            {"target": "managed"},
            {"target": "managed", "app_id": "42", "repository": REPO_URL},
            {"target": "managed", "app_id": "42", "auth_type": "none"},
            {"target": "external"},
            {"target": "external", "repository": "https://user:pass@github.com/acme/dash"},
            {"target": "external", "repository": "https://token@github.com/acme/dash"},
            {"target": "external", "repository": "git@github.com:acme/dash.git"},
            {
                "target": "external",
                "repository": "ssh://git@github.com/acme/dash.git",
                "auth_type": "organization",
            },
            {"target": "external", "repository": REPO_URL, "auth_type": "password"},
            {"target": "external", "repository": REPO_URL, "auth_type": "sshKey"},
            {"target": "external", "repository": REPO_URL, "auth_type": "bogus"},
        ],
    )
    def test_bad_arguments_raise_invalid_argument(self, tmp_path: Path, kwargs: dict) -> None:
        ds = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:
            _make_service(tmp_path, ds).check_data_app_git_repository(alias="prod", **kwargs)
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        ds.get_app.assert_not_called()
        ds.check_git_repository.assert_not_called()

    @pytest.mark.parametrize(
        "app_record",
        [
            {"id": "42", "type": "r"},
            {"id": "42", "type": "python-js", "isDraft": True},
        ],
    )
    def test_unsupported_or_draft_app_refused(self, tmp_path: Path, app_record: dict) -> None:
        ds = MagicMock()
        ds.get_app.return_value = app_record
        with pytest.raises(KeboolaApiError) as exc:
            _make_service(tmp_path, ds).check_data_app_git_repository(
                alias="prod", target="external", app_id="42", repository=REPO_URL
            )
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    @pytest.mark.parametrize(
        ("source_branches", "target_branches", "expected_source_empty", "can_change"),
        [
            pytest.param([], ["main"], True, True, id="source_empty_target_has_branch"),
            pytest.param([], [], True, False, id="both_empty_blocks"),
            pytest.param(["main"], [], False, True, id="source_has_code_target_empty"),
            pytest.param(RuntimeError("boom"), ["main"], None, True, id="source_unreadable"),
            pytest.param(RuntimeError("boom"), [], None, True, id="source_unreadable_target_empty"),
        ],
    )
    def test_managed_source_empty_and_target_combinations(
        self,
        tmp_path: Path,
        source_branches,
        target_branches: list[str],
        expected_source_empty: bool | None,
        can_change: bool,
    ) -> None:
        ds = MagicMock()
        ds.get_app.return_value = {"id": "42", "type": "python-js", "hasManagedGitRepo": True}
        ds.list_drafts.return_value = []
        if isinstance(source_branches, Exception):
            ds.list_app_git_branches.side_effect = source_branches
        else:
            ds.list_app_git_branches.return_value = source_branches
        ds.check_git_repository.return_value = target_branches

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target="external",
            app_id="42",
            repository=REPO_URL,
        )
        assert result["can_change"] is can_change
        assert result["source_repository_empty"] is expected_source_empty
        assert result["repository_empty"] is (not target_branches)
        ds.list_app_git_branches.assert_called_once_with("42")
        if source_branches == [] and target_branches == []:
            assert [b["reason"] for b in result["blockers"]] == ["branchNotFound"]
            assert "no branch either" in result["blockers"][0]["message"]
            assert "Push a first commit" in result["blockers"][0]["fix"]
            assert "after the code is copied" not in result["hint"]
        elif source_branches == []:
            assert "nothing to copy" in result["hint"]
            assert "next deploy builds from the new repository" in result["hint"]
        elif target_branches == []:
            assert "after the code is copied" in result["hint"]

    @pytest.mark.parametrize(
        ("app_record", "app_id", "target"),
        [
            pytest.param(
                {"id": "42", "type": "streamlit", "hasManagedGitRepo": True},
                "42",
                "external",
                id="streamlit_app",
            ),
            pytest.param(
                {"id": "42", "type": "python-js", "hasManagedGitRepo": False},
                "42",
                "external",
                id="external_python_js",
            ),
            pytest.param(
                {"id": "42", "type": "python-js"},
                "42",
                "external",
                id="managed_unknown",
            ),
            pytest.param(None, None, "external", id="no_app_id"),
            pytest.param(
                {"id": "42", "type": "python-js", "hasManagedGitRepo": True},
                "42",
                "managed",
                id="target_managed",
            ),
        ],
    )
    def test_source_branches_not_read_when_not_applicable(
        self,
        tmp_path: Path,
        app_record: dict | None,
        app_id: str | None,
        target: str,
    ) -> None:
        ds = MagicMock()
        if app_record is not None:
            ds.get_app.return_value = app_record
        ds.list_drafts.return_value = []
        ds.check_git_repository.return_value = ["main"]

        result = _make_service(tmp_path, ds).check_data_app_git_repository(
            alias="prod",
            target=target,
            app_id=app_id,
            repository=REPO_URL if target == "external" else None,
        )
        assert result["source_repository_empty"] is None
        ds.list_app_git_branches.assert_not_called()


class TestCliGitCheck:
    def test_json_external_with_app_and_blockers(self, tmp_path: Path, httpx_mock) -> None:
        _store(tmp_path)
        httpx_mock.add_response(
            method="GET",
            url=APP_URL,
            json={"id": "42", "type": "python-js", "hasManagedGitRepo": True},
        )
        httpx_mock.add_response(
            method="GET",
            url=DRAFTS_URL,
            json=[{"id": "d-1", "gitBranch": "feature-x"}],
        )
        httpx_mock.add_response(
            method="GET",
            url=BRANCHES_URL,
            json={"defaultBranch": "main", "branches": [{"name": "main"}]},
        )
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            status_code=403,
            json={"error": "Forbidden"},
        )

        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "--json",
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--app-id",
                "42",
                "--git-repo",
                REPO_URL,
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["status"] == "ok"
        data = payload["data"]
        assert data["can_change"] is False
        assert [b["reason"] for b in data["blockers"]] == ["openDrafts", "notAdmin"]

    def test_human_output_ready_and_empty_repo(self, tmp_path: Path, httpx_mock) -> None:
        _store(tmp_path)
        httpx_mock.add_response(method="POST", url=PROBE_URL, json={"repository": {"branches": []}})

        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--git-repo",
                REPO_URL,
                "--git-branch",
                "main",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Ready:" in result.output
        assert "empty (readable)" in result.output

    def test_human_output_empty_managed_source(self, tmp_path: Path, httpx_mock) -> None:
        _store(tmp_path)
        httpx_mock.add_response(
            method="GET",
            url=APP_URL,
            json={"id": "42", "type": "python-js", "hasManagedGitRepo": True},
        )
        httpx_mock.add_response(method="GET", url=DRAFTS_URL, json=[])
        httpx_mock.add_response(
            method="GET",
            url=BRANCHES_URL,
            json={"defaultBranch": "main", "branches": []},
        )
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}]}},
        )

        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--app-id",
                "42",
                "--git-repo",
                REPO_URL,
                "--git-branch",
                "main",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Ready:" in result.output
        assert "Source repository: empty (nothing to copy)" in result.output

    def test_human_output_blocked(self, tmp_path: Path, httpx_mock) -> None:
        _store(tmp_path)
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            status_code=400,
            json={"error": 'No GitHub connection for "acme" in organization "1".'},
        )

        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--git-repo",
                REPO_URL,
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Blocked:" in result.output
        assert "noGitHubConnection" in result.output
        assert "Fix:" in result.output

    def test_allowed_under_deny_writes_and_deny_destructive(
        self, tmp_path: Path, httpx_mock
    ) -> None:
        _store(tmp_path)
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}]}},
        )

        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "--deny-writes",
                "--deny-destructive",
                "--json",
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--git-repo",
                REPO_URL,
                "--git-branch",
                "main",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["can_change"] is True

    def test_managed_without_app_id_is_bad_parameter(self, tmp_path: Path) -> None:
        _store(tmp_path)
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--managed",
            ],
        )
        assert result.exit_code == 2

    def test_pat_file_and_ssh_key_file_inputs(self, tmp_path: Path, httpx_mock) -> None:
        _store(tmp_path)
        pat_file = tmp_path / "pat.txt"
        pat_file.write_text(f"{SECRET}\n", encoding="utf-8")
        key_file = tmp_path / "id_ed25519"
        key_file.write_text(SSH_SECRET, encoding="utf-8")

        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}]}},
        )
        r1 = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "--json",
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--git-repo",
                REPO_URL,
                "--git-username",
                "bot",
                "--git-pat-file",
                str(pat_file),
            ],
        )
        assert r1.exit_code == 0, r1.output
        assert SECRET not in r1.output

        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}]}},
        )
        r2 = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path),
                "--json",
                "data-app",
                "git-check",
                "--project",
                "prod",
                "--git-repo",
                "git@github.com:acme/dashboard.git",
                "--git-ssh-key-file",
                str(key_file),
            ],
        )
        assert r2.exit_code == 0, r2.output
        assert SSH_SECRET not in r2.output
        reqs = httpx_mock.get_requests()
        assert json.loads(reqs[0].content)["password"] == SECRET
        assert json.loads(reqs[1].content)["sshKey"] == SSH_SECRET


@pytest.mark.skipif(fastapi_missing, reason="FastAPI not installed (server extra)")
class TestServeGitCheck:
    @pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
    def test_post_git_repo_check_route(self, tmp_path: Path, httpx_mock) -> None:
        from fastapi.testclient import TestClient

        from keboola_agent_cli.server import create_app

        _store(tmp_path)
        httpx_mock.add_response(
            method="POST",
            url=PROBE_URL,
            json={"repository": {"branches": [{"branch": "main"}]}},
        )
        client = TestClient(
            create_app(
                config_dir=str(tmp_path),
                auth_token="serve-tok",
                deny_writes=True,
                deny_destructive=True,
            )
        )
        resp = client.post(
            "/data-apps/prod/git-repo/check",
            headers={"Authorization": "Bearer serve-tok"},
            json={"target": "external", "repository": REPO_URL, "branch": "main"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["can_change"] is True
        assert body["branches"] == ["main"]

    def test_post_git_repo_check_forbids_extra_fields(self, tmp_path: Path) -> None:
        from fastapi.testclient import TestClient

        from keboola_agent_cli.server import create_app

        _store(tmp_path)
        client = TestClient(create_app(config_dir=str(tmp_path), auth_token="serve-tok"))
        resp = client.post(
            "/data-apps/prod/git-repo/check",
            headers={"Authorization": "Bearer serve-tok"},
            json={"target": "external", "repository": REPO_URL, "unexpected": True},
        )
        assert resp.status_code == 422
