"""The PR-mode tree's project is the default project of every command (#1065, W20).

CLI tests through `sync doctor` (whose service is replaced by a recorder, so no
API call is made) and `config detail` (whose service is a mock), plus the
service-level cascade of ``resolve_pinned_alias``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services.base import BaseService
from keboola_agent_cli.sync.pr_mode import cli_invocation, set_tree_alias, tree_alias
from pr_mode_repo import PROJECT_ID, STACK, make_repo, register_project

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("KBAGENT_PROJECT", raising=False)
    return repo


def _store(tmp_path: Path, *extra: tuple[str, int | None, str]) -> Path:
    """``demo`` is the tree's project; *extra* adds (alias, project_id, stack)."""
    config_dir = tmp_path / "cfg"
    store = register_project(config_dir)
    for alias, project_id, stack in extra:
        store.add_project(
            alias, ProjectConfig(stack_url=stack, token="901-other-token", project_id=project_id)
        )
    return config_dir


def _activate(config_dir: Path, alias: str) -> None:
    """`kbagent project use ALIAS`, without the CLI."""
    store = ConfigStore(config_dir=config_dir)
    config = store.load()
    config.default_project = alias
    store.save(config)


class _Recorder:
    """A SyncDoctorService that records the alias it was given."""

    aliases: ClassVar[list[str | None]] = []

    def __init__(self, config_store: Any) -> None:
        pass

    def run(self, directory: Path, *, alias: str | None = None, environment: Any = None) -> dict:
        _Recorder.aliases.append(alias)
        return {
            "directory": str(directory),
            "repository": None,
            "base_branch": "main",
            "environment": "e",
            "checks": [],
            "summary": {"total": 0, "passed": 0, "warnings": 0, "failed": 0, "skipped": 0},
            "ok": True,
        }


def _doctor(config_dir: Path, *args: str) -> Any:
    _Recorder.aliases = []
    with patch("keboola_agent_cli.cli.SyncDoctorService", _Recorder):
        return runner.invoke(
            app, ["--config-dir", str(config_dir), "--json", "sync", "doctor", *args]
        )


def _write(config_dir: Path, *args: str) -> tuple[Any, MagicMock]:
    """`flow delete` (destructive) with a mock FlowService: refused or reaches the service."""
    service = MagicMock()
    service.delete_flow.return_value = {"status": "deleted"}

    def build(config_store: Any) -> MagicMock:
        return service

    with patch("keboola_agent_cli.cli.FlowService", side_effect=build):
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(config_dir),
                "--json",
                "flow",
                "delete",
                "--flow-id",
                "1",
                "--yes",
                *args,
            ],
        )
    return result, service


def _codes(result: Any) -> set[str]:
    return {w.get("code") for w in json.loads(result.stdout).get("warnings") or []}


class TestDefaultProject:
    def test_tree_project_wins_over_the_active_project(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        result = _doctor(config_dir)
        assert result.exit_code == 0, result.output
        assert _Recorder.aliases == ["demo"]
        targets = json.loads(result.stdout).get("targets") or []
        assert {t.get("project_source") for t in targets} <= {"pr_mode_tree"}

    def test_write_naming_another_project_is_refused(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        result, service = _write(config_dir, "--project", "other")
        assert result.exit_code == 5
        error = json.loads(result.stdout)["error"]
        assert error["code"] == ErrorCode.PROJECT_MISMATCH
        assert "other" in error["message"]
        assert service.mock_calls == []  # refused before the command ran

    def test_write_naming_another_project_id_is_refused(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        assert _write(config_dir, "--project", "999")[0].exit_code == 5

    def test_read_naming_another_project_runs_with_a_warning(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        result = _doctor(config_dir, "--project", "other")
        assert result.exit_code == 0, result.output
        assert _Recorder.aliases == ["other"]
        assert "PROJECT_OUTSIDE_TREE" in _codes(result)

    def test_read_warning_is_one_stderr_line_in_human_mode(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _Recorder.aliases = []
        with patch("keboola_agent_cli.cli.SyncDoctorService", _Recorder):
            result = runner.invoke(
                app, ["--config-dir", str(config_dir), "sync", "doctor", "--project", "other"]
            )
        assert result.exit_code == 0, result.output
        assert "another project than the PR-mode tree" in result.stderr
        assert "another project than the PR-mode tree" not in result.stdout

    def test_unsupported_delete_for_tree_project_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        result, service = _write(config_dir)
        assert result.exit_code == 1, result.output
        assert "PR_MODE_PROJECT" in result.stdout
        service.delete_flow.assert_not_called()

    def test_explicit_tree_project_is_fine(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        result = _doctor(config_dir, "--project", str(PROJECT_ID))
        assert result.exit_code == 0, result.output
        assert _Recorder.aliases == ["demo"]

    def test_env_naming_another_project_refuses_a_write_warns_a_read(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        monkeypatch.setenv("KBAGENT_PROJECT", "other")
        result, _ = _write(config_dir)
        assert result.exit_code == 5
        assert json.loads(result.stdout)["error"]["code"] == ErrorCode.PROJECT_MISMATCH
        read = _doctor(config_dir)
        assert read.exit_code == 0, read.output
        assert "PROJECT_OUTSIDE_TREE" in _codes(read)

    def test_env_naming_the_tree_project_keeps_env_source(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        monkeypatch.setenv("KBAGENT_PROJECT", "demo")
        result = _doctor(config_dir)
        assert result.exit_code == 0, result.output
        assert _Recorder.aliases == ["demo"]

    def test_project_on_another_stack_is_another_project(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(
            tmp_path, ("eu", PROJECT_ID, "https://connection.eu-central-1.keboola.com")
        )
        assert _write(config_dir, "--project", "eu")[0].exit_code == 5

    def test_project_without_id_is_never_refused(self, repo: Path, tmp_path: Path) -> None:
        config_dir = tmp_path / "cfg"
        ConfigStore(config_dir=config_dir).add_project(
            "headless", ProjectConfig(stack_url=STACK, token="901-x-token", project_id=None)
        )
        result = _doctor(config_dir, "--project", "headless")
        assert result.exit_code == 0, result.output
        assert _Recorder.aliases == ["headless"]

    def test_no_registered_tree_project_refuses_a_write_warns_a_read(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = tmp_path / "cfg"
        ConfigStore(config_dir=config_dir).add_project(
            "other", ProjectConfig(stack_url=STACK, token="901-x-token", project_id=999)
        )
        result, service = _write(config_dir)
        assert result.exit_code == 5
        assert "no registered project" in json.loads(result.stdout)["error"]["message"]
        assert service.mock_calls == []
        read = _doctor(config_dir)
        assert read.exit_code == 0, read.output
        assert "PROJECT_OUTSIDE_TREE" in _codes(read)

    def test_two_aliases_of_the_tree_project_use_the_active_one(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("demo2", PROJECT_ID, STACK))
        _activate(config_dir, "demo2")
        assert _doctor(config_dir).exit_code == 0
        assert _Recorder.aliases == ["demo2"]

    def test_two_aliases_without_a_choice_is_a_config_error(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("demo2", PROJECT_ID, STACK))
        _activate(config_dir, "")  # the first registered project became the active one
        result = _doctor(config_dir)
        assert result.exit_code == 5
        error = json.loads(result.stdout)["error"]
        assert error["code"] == ErrorCode.CONFIG_ERROR
        assert "demo, demo2" in error["message"]

    def test_outside_the_tree_nothing_changes(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        monkeypatch.chdir(tmp_path)
        result = _doctor(config_dir, "--directory", str(repo.parent / "nowhere"))
        assert _Recorder.aliases == ["other"], result.output

    def test_directory_option_selects_the_tree(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        monkeypatch.chdir(tmp_path)
        assert _doctor(config_dir, "--directory", str(repo)).exit_code == 0
        assert _Recorder.aliases == ["demo"]

    def test_non_pr_mode_tree_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = make_repo(tmp_path, pr_mode=False)
        monkeypatch.chdir(plain)
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        _doctor(config_dir)
        assert _Recorder.aliases == ["other"]


class TestFilledProject:
    def test_command_with_filled_project_gets_the_tree_project(
        self, repo: Path, tmp_path: Path
    ) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        service = MagicMock()
        service.get_config_detail.side_effect = RuntimeError("stop")  # alias is what matters

        def build(config_store: Any) -> MagicMock:
            return service

        with patch("keboola_agent_cli.cli.ConfigService", side_effect=build):
            runner.invoke(
                app,
                [
                    "--config-dir", str(config_dir), "--json", "config", "detail",
                    "--component-id", "keboola.flow", "--config-id", "555",
                ],
            )  # fmt: skip
        assert service.mock_calls, "the config service was not called"
        assert "demo" in str(service.mock_calls[0])
        assert "other" not in str(service.mock_calls[0])

    def test_project_commands_are_exempt(self, repo: Path, tmp_path: Path) -> None:
        config_dir = _store(tmp_path, ("other", 999, STACK))
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(config_dir),
                "--json",
                "project",
                "remove",
                "--project",
                "other",
                "--dry-run",
            ],
        )
        assert result.exit_code == 0, result.output


class TestResolvePinnedAlias:
    def test_tree_alias_only_inside_a_cli_invocation(self, tmp_path: Path) -> None:
        set_tree_alias("demo")  # outside: ignored (serve, direct service calls)
        assert tree_alias() is None
        with cli_invocation():
            set_tree_alias("demo")
            assert tree_alias() == "demo"
        assert tree_alias() is None

    def test_tree_alias_comes_before_active_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("KBAGENT_PROJECT", raising=False)
        config_dir = _store(tmp_path, ("other", 999, STACK))
        _activate(config_dir, "other")
        store = ConfigStore(config_dir=config_dir)
        service = BaseService(store)
        assert service.resolve_pinned_alias() == ("other", "active_project")
        with cli_invocation():
            set_tree_alias("demo")
            assert service.resolve_pinned_alias() == ("demo", "pr_mode_tree")
            assert service.resolve_pinned_alias("other") == ("other", "explicit")
