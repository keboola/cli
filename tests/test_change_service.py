"""ChangeService: the code-first change lifecycle in a real temporary git repo (#1065)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from code_first_repo import FLOW_DIR, PROJECT_ID, git, make_repo, register_project
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.services import change_service as change_module
from keboola_agent_cli.services.change_service import ChangeService, compare_url
from keboola_agent_cli.sync import git_change


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


@pytest.fixture
def client() -> MagicMock:
    mock = MagicMock()
    mock.__enter__.return_value = mock
    return mock


@pytest.fixture
def service(tmp_path: Path, client: MagicMock) -> ChangeService:
    store = register_project(tmp_path / "cfg")
    return ChangeService(config_store=store, client_factory=lambda url, token: client)


@pytest.fixture(autouse=True)
def _no_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches the real gh; tests that need it patch the seam."""
    monkeypatch.setattr(change_module, "_gh_available", lambda: False)
    monkeypatch.delenv(change_module.ENV_CHANGE_TITLE, raising=False)


def _edit_flow(repo: Path, name: str = "Renamed") -> None:
    path = repo / FLOW_DIR / "_config.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["name"] = name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


class TestStart:
    def test_creates_branch_from_base_and_records_the_change(
        self, service: ChangeService, repo: Path
    ) -> None:
        base = git(repo, "rev-parse", "main")
        result = service.start(repo, "Run the orders flow hourly")

        assert result["branch"] == "run-the-orders-flow-hourly"
        assert git_change.current_branch(repo) == "run-the-orders-flow-hourly"
        change = git_change.open_change(repo)
        assert change is not None
        assert change.title == "Run the orders flow hourly"
        assert change.base_commit == base

    def test_env_var_overrides_title(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KBAGENT_CHANGE", "From the environment")
        result = service.start(repo, "From the argument")
        assert result["title"] == "From the environment"
        assert result["branch"] == "from-the-environment"

    def test_branch_name_collision_gets_suffix(self, service: ChangeService, repo: Path) -> None:
        git(repo, "branch", "fix-it")
        assert service.start(repo, "Fix it!")["branch"] == "fix-it-2"

    def test_refuses_inside_a_change(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "First")
        with pytest.raises(KeboolaApiError) as exc:
            service.start(repo, "Second")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "First" in exc.value.message

    def test_refuses_detached_head(self, service: ChangeService, repo: Path) -> None:
        git(repo, "checkout", "-q", "--detach")
        with pytest.raises(KeboolaApiError) as exc:
            service.start(repo, "X")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_refuses_dirty_files_outside_the_sync_tree(
        self, service: ChangeService, repo: Path
    ) -> None:
        (repo / "README.md").write_text("edited\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.start(repo, "X")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "README.md" in exc.value.details["paths"]
        assert git_change.current_branch(repo) == "main"

    def test_dirty_sync_files_come_along(self, service: ChangeService, repo: Path) -> None:
        _edit_flow(repo)
        service.start(repo, "Carry")
        assert "Renamed" in (repo / FLOW_DIR / "_config.yml").read_text(encoding="utf-8")

    def test_empty_title_is_invalid(self, service: ChangeService, repo: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            service.start(repo, "   ")
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_not_a_code_first_tree(self, tmp_path: Path, service: ChangeService) -> None:
        plain = make_repo(tmp_path / "plain", gitops=False)
        with pytest.raises(ConfigError, match="sync init --gitops"):
            service.start(plain, "X")

    def test_dev_branch_failure_is_a_warning_not_a_lost_change(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keboola_agent_cli.services.sync_service import SyncService

        def _fail(*_args: Any, **_kwargs: Any) -> None:
            raise ConfigError("stack unreachable")

        monkeypatch.setattr(SyncService, "branch_link", _fail)
        result = service.start(repo, "With branch", with_dev_branch=True)
        assert git_change.open_change(repo) is not None
        assert "sync branch-link" in result["warnings"][0]


class TestStatus:
    def test_no_change_open(self, service: ChangeService, repo: Path) -> None:
        result = service.status(repo)
        assert result["open"] is False
        assert result["branch"] == "main"

    def test_lists_changed_files_and_configs(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "Edit")
        _edit_flow(repo)
        (repo / "README.md").write_text("not part of the change\n", encoding="utf-8")
        result = service.status(repo)
        assert result["files_changed"] == [f"{FLOW_DIR}/_config.yml"]
        assert result["configs_changed"][0]["config_id"] == "555"


class TestFinish:
    def test_commits_only_the_sync_tree_and_pushes(
        self, service: ChangeService, repo: Path
    ) -> None:
        service.start(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, no_pr=True)

        assert result["committed"] is True
        assert git(repo, "log", "-1", "--format=%s") == "Rename flow"
        assert git(repo, "ls-remote", "origin", "rename-flow")
        assert git(repo, "status", "--porcelain") == ""

    def test_refuses_dirty_files_outside(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "Rename flow")
        _edit_flow(repo)
        (repo / "notes.txt").write_text("x", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"

    def test_refinish_reuses_commit_and_pull_request(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        calls: list[tuple[str, ...]] = []
        prs: list[dict[str, Any]] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return json.dumps(prs)
            prs.append({"number": 7, "url": "https://github.com/o/r/pull/7"})
            return "https://github.com/o/r/pull/7"

        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        service.start(repo, "Rename flow")
        _edit_flow(repo)
        first = service.finish(repo, draft=True)
        second = service.finish(repo)

        assert first["pull_request"] == {
            "status": "created",
            "url": "https://github.com/o/r/pull/7",
            "number": 7,
        }
        assert second["committed"] is False
        assert second["pull_request"]["status"] == "exists"
        creates = [c for c in calls if c[:2] == ("pr", "create")]
        assert len(creates) == 1
        assert "--draft" in creates[0]
        assert git(repo, "rev-list", "--count", "main..HEAD") == "1"

    def test_without_gh_prints_compare_url(self, service: ChangeService, repo: Path) -> None:
        git(repo, "remote", "set-url", "origin", "git@github.com:acme/data.git")
        git(repo, "remote", "set-url", "--push", "origin", str(repo.parent / "origin.git"))
        service.start(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo)
        assert result["pull_request"]["status"] == "not_created"
        assert result["pull_request"]["url"] == (
            "https://github.com/acme/data/compare/main...rename-flow?expand=1"
        )
        assert "gh" in result["warnings"][0]

    def test_nothing_to_finish(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "Empty")
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_refuses_without_an_open_change(self, service: ChangeService, repo: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_encrypts_plaintext_secrets_before_commit(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        client.encrypt_values.return_value = {"#parameters.#token": "KBC::ProjectSecure::abc"}
        service.start(repo, "Add secret")
        path = repo / FLOW_DIR / "_config.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["parameters"] = {"#token": "plain-value"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

        result = service.finish(repo, no_pr=True)

        assert result["secrets_encrypted_in"] == [f"{FLOW_DIR}/_config.yml"]
        client.encrypt_values.assert_called_once()
        assert client.encrypt_values.call_args.kwargs["project_id"] == PROJECT_ID
        assert client.encrypt_values.call_args.kwargs["component_id"] == "keboola.flow"
        committed = git(repo, "show", f"HEAD:{FLOW_DIR}/_config.yml")
        assert "plain-value" not in committed
        assert "KBC::ProjectSecure::abc" in committed

    def test_encryption_failure_commits_nothing(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        client.encrypt_values.side_effect = RuntimeError("down")
        service.start(repo, "Add secret")
        path = repo / FLOW_DIR / "_config.yml"
        path.write_text(
            path.read_text(encoding="utf-8").replace("parameters: {}", "parameters:\n  '#pw': x"),
            encoding="utf-8",
        )
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.ENCRYPTION_FAILED
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"


class TestAbort:
    def test_returns_to_base_and_deletes_branch(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "Throw away")
        _edit_flow(repo)
        (repo / FLOW_DIR / "new.txt").write_text("x", encoding="utf-8")
        result = service.abort(repo)

        assert result["status"] == "aborted"
        assert git_change.current_branch(repo) == "main"
        assert git(repo, "branch", "--list", "throw-away") == ""
        assert git(repo, "status", "--porcelain") == ""
        assert result["remote_branch_kept"] is False

    def test_keeps_unrelated_work(self, service: ChangeService, repo: Path) -> None:
        service.start(repo, "Throw away")
        (repo / "README.md").write_text("mine\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.abort(repo)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert (repo / "README.md").read_text(encoding="utf-8") == "mine\n"


class TestGitHelpers:
    @pytest.mark.parametrize(
        ("title", "slug"),
        [
            ("Run orders hourly!", "run-orders-hourly"),
            ("   ", "change"),
            ("Ünïcode ok", "n-code-ok"),
        ],
    )
    def test_slugify(self, title: str, slug: str) -> None:
        assert git_change.slugify(title) == slug

    @pytest.mark.parametrize(
        "remote",
        [
            "git@github.com:acme/data.git",
            "https://github.com/acme/data",
            "https://github.com/acme/data.git",
        ],
    )
    def test_compare_url(self, remote: str) -> None:
        assert compare_url(remote, "main", "x") == (
            "https://github.com/acme/data/compare/main...x?expand=1"
        )

    def test_compare_url_unknown_host(self) -> None:
        assert compare_url("https://gitlab.com/acme/data.git", "main", "x") is None
