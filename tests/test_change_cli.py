"""CLI of code-first mode (#1065): `change`, `sync init --gitops`, governed and ungoverned writes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from code_first_repo import FLOW_DIR, PROJECT_ID, git, make_repo, register_project, start_change
from keboola_agent_cli.cli import app
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.services import change_service as change_module
from keboola_agent_cli.services.config_service import ConfigService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import load_manifest

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(change_module, "_gh_available", lambda: False)
    return repo


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    register_project(tmp_path / "cfg")
    return tmp_path / "cfg"


def _run(config_dir: Path, *args: str, **kwargs: Any) -> Any:
    return runner.invoke(app, ["--config-dir", str(config_dir), *args], **kwargs)


class TestChangeCommands:
    def test_start_status_finish_abort_json(self, repo: Path, config_dir: Path) -> None:
        started = _run(config_dir, "--json", "change", "create", "Rename the flow")
        assert started.exit_code == 0, started.output
        assert json.loads(started.stdout)["data"]["branch"] == "rename-the-flow"

        (repo / FLOW_DIR / "_config.yml").write_text(
            (repo / FLOW_DIR / "_config.yml").read_text("utf-8").replace("My flow", "Renamed"),
            encoding="utf-8",
        )
        status = json.loads(_run(config_dir, "--json", "change", "detail").stdout)["data"]
        assert status["open"] is True
        assert status["files_changed"] == [f"{FLOW_DIR}/_config.yml"]

        finished = _run(config_dir, "--json", "change", "finish", "--no-pr", "--skip-checks")
        assert finished.exit_code == 0, finished.output
        assert json.loads(finished.stdout)["data"]["committed"] is True

        aborted = _run(config_dir, "--json", "change", "delete")
        assert aborted.exit_code == 0, aborted.output
        assert git(repo, "branch", "--show-current") == "main"

    def test_abort_without_terminal_needs_yes(self, repo: Path, config_dir: Path) -> None:
        start_change(repo)
        result = _run(config_dir, "change", "delete", input="y\n")
        assert result.exit_code == 2
        assert "CONFIRMATION_REQUIRED" in result.output
        assert git(repo, "branch", "--show-current") == "my-change"

    def test_abort_dry_run_changes_nothing(self, repo: Path, config_dir: Path) -> None:
        start_change(repo)
        result = _run(config_dir, "--json", "change", "delete", "--dry-run")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["status"] == "dry_run"
        assert git(repo, "branch", "--show-current") == "my-change"

    def test_with_dev_branch_checks_branch_link_permission(
        self, repo: Path, config_dir: Path
    ) -> None:
        import typer

        def deny(_ctx: Any, operation: str) -> None:
            assert operation == "sync.branch-link"
            raise typer.Exit(code=6)

        with patch("keboola_agent_cli.commands.change.check_cli_operation", side_effect=deny):
            result = _run(config_dir, "change", "create", "X", "--with-dev-branch")
        assert result.exit_code == 6
        assert git(repo, "branch", "--show-current") == "main"

    def test_start_refused_inside_change_exits_1(self, repo: Path, config_dir: Path) -> None:
        start_change(repo)
        result = _run(config_dir, "--json", "change", "create", "Again")
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"]["code"] == "CHANGE_REFUSED"

    def test_outside_code_first_tree_is_config_error(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        result = _run(config_dir, "--json", "change", "detail")
        assert result.exit_code == 5
        assert json.loads(result.stdout)["error"]["code"] == "CONFIG_ERROR"


def _config_service(client: MagicMock) -> Any:
    """Build the real ConfigService of the CLI with a mock API client."""

    def build(config_store: Any) -> ConfigService:
        return ConfigService(config_store=config_store, client_factory=lambda url, token: client)

    return patch("keboola_agent_cli.cli.ConfigService", side_effect=build)


class TestGovernedCommands:
    def test_config_update_on_base_branch_is_usage_error(
        self, repo: Path, config_dir: Path
    ) -> None:
        mock_client = MagicMock()
        with _config_service(mock_client):
            result = _run(
                config_dir,
                "--json",
                "config",
                "update",
                "--project",
                "demo",
                "--component-id",
                "keboola.flow",
                "--config-id",
                "555",
                "--name",
                "X",
            )
        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout)["error"]["code"] == "USAGE_ERROR"
        mock_client.update_config.assert_not_called()

    def test_config_update_in_change_reports_local_write(
        self, repo: Path, config_dir: Path
    ) -> None:
        start_change(repo)
        mock_client = MagicMock()
        with _config_service(mock_client):
            result = _run(
                config_dir,
                "config",
                "update",
                "--project",
                "demo",
                "--component-id",
                "keboola.flow",
                "--config-id",
                "555",
                "--name",
                "Renamed",
            )
        assert result.exit_code == 0, result.output
        assert "production unchanged; 1 file(s) changed in change 'My change'" in result.stdout
        mock_client.update_config.assert_not_called()

    def test_json_local_write_is_one_document(self, repo: Path, config_dir: Path) -> None:
        start_change(repo)
        mock_client = MagicMock()
        with _config_service(mock_client):
            result = _run(
                config_dir, "--json", "config", "update", "--project", "demo",
                "--component-id", "keboola.transformation-x", "--config-id", "555",
                "--name", "X",
            )  # fmt: skip
        # Not tracked under that component: NOT_FOUND, still one JSON document.
        json.loads(result.stdout)
        with _config_service(mock_client):
            result = _run(
                config_dir, "--json", "config", "update", "--project", "demo",
                "--component-id", "keboola.flow", "--config-id", "555", "--name", "X",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["sink"] == "local"

    def test_reason_at_existing_file_is_refused(
        self, repo: Path, config_dir: Path, tmp_path: Path
    ) -> None:
        note = tmp_path / "why.txt"
        note.write_text("incident 42", encoding="utf-8")
        result = _run(
            config_dir, "--json", "flow", "update", "--project", "demo", "--flow-id", "555",
            "--name", "X", "--direct", "--reason", f"@{note}",
        )  # fmt: skip
        assert result.exit_code == 2
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "INVALID_ARGUMENT"
        assert "--reason-file" in error["message"]

    def test_reason_file_is_read(self, tmp_path: Path) -> None:
        from keboola_agent_cli.commands._code_first import direct_reason

        note = tmp_path / "why.txt"
        note.write_text("incident 42\n", encoding="utf-8")
        ctx = MagicMock()
        assert "incident 42" in (direct_reason(ctx, "config.update", True, None, note) or "")

    def test_reason_and_reason_file_together_is_invalid(self, tmp_path: Path) -> None:
        from keboola_agent_cli.commands._code_first import direct_reason
        from keboola_agent_cli.errors import KeboolaApiError

        note = tmp_path / "why.txt"
        note.write_text("x", encoding="utf-8")
        ctx = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:
            direct_reason(ctx, "config.update", True, "inline", note)
        assert exc.value.error_code == "INVALID_ARGUMENT"

    def test_reason_without_direct_is_usage_error(self, repo: Path, config_dir: Path) -> None:
        result = _run(
            config_dir,
            "--json",
            "flow",
            "update",
            "--project",
            "demo",
            "--flow-id",
            "555",
            "--name",
            "X",
            "--reason",
            "why",
        )
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "USAGE_ERROR"


class TestNotGoverned:
    def _set_metadata(self, config_dir: Path) -> Any:
        service = MagicMock()
        service.set_config_metadata.return_value = {"key": "a", "value": "b"}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            return _run(
                config_dir,
                "--json",
                "config",
                "set-metadata",
                "--project",
                "demo",
                "--component-id",
                "keboola.flow",
                "--config-id",
                "555",
                "--key",
                "a",
                "--value",
                "b",
                "--branch",
                "0",
            )

    def test_other_write_in_code_first_tree_warns(self, repo: Path, config_dir: Path) -> None:
        result = self._set_metadata(config_dir)
        warnings = json.loads(result.stdout).get("warnings") or []
        governed = [w for w in warnings if w["code"] == "NOT_GOVERNED"]
        assert len(governed) == 1
        assert governed[0]["operation"] == "config.set-metadata"
        assert "config 555" in governed[0]["object"]

    def test_no_warning_without_gitops(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(make_repo(tmp_path / "plain", gitops=False))
        result = self._set_metadata(config_dir)
        warnings = json.loads(result.stdout).get("warnings") or []
        assert not [w for w in warnings if w["code"] == "NOT_GOVERNED"]

    def test_read_command_does_not_warn(self, repo: Path, config_dir: Path) -> None:
        result = _run(config_dir, "--json", "change", "detail")
        assert "NOT_GOVERNED" not in result.stdout


class TestNewWarnings:
    def test_http_write_is_not_governed(self, repo: Path, tmp_path: Path) -> None:
        from keboola_agent_cli.commands._code_first import warn_not_governed

        formatter = MagicMock()
        warn_not_governed(formatter, None, "http.patch", "write", {"path": "/configs/demo/x/1"})
        kwargs = formatter.warning.call_args.kwargs
        assert kwargs["code"] == "NOT_GOVERNED"
        assert kwargs["object"] == "/configs/demo/x/1"

    def test_change_description_on_a_local_write_warns(self) -> None:
        from keboola_agent_cli.commands._code_first import report_code_first

        formatter = MagicMock()
        formatter.json_mode = True
        result = {"sink": "local", "message": "m", "files_changed": []}
        assert report_code_first(formatter, result, change_description_given=True)
        assert formatter.warning.call_args.kwargs["code"] == "CHANGE_DESCRIPTION_IGNORED"

    def test_finish_dry_run_human_plan(self, repo: Path, config_dir: Path) -> None:
        start_change(repo)
        (repo / FLOW_DIR / "_config.yml").write_text(
            (repo / FLOW_DIR / "_config.yml").read_text("utf-8").replace("My flow", "X"),
            encoding="utf-8",
        )
        result = _run(config_dir, "change", "finish", "--dry-run", "--skip-checks")
        assert result.exit_code == 0, result.output
        assert "Dry run" in result.stdout
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"


class TestNotGovernedRules:
    """The rules of the NOT_GOVERNED check, without a command run."""

    def _warnings(self, operation: str, params: dict[str, Any], tmp_path: Path) -> list[Any]:
        from keboola_agent_cli.commands._code_first import warn_not_governed

        formatter = MagicMock()
        store = register_project(tmp_path / "cfg-rules")
        warn_not_governed(formatter, store, operation, "write", params)
        return formatter.warning.call_args_list

    def test_dry_run_and_runs_are_exempt(self, repo: Path, tmp_path: Path) -> None:
        assert self._warnings("config.delete", {"project": "demo", "dry_run": True}, tmp_path) == []
        assert self._warnings("job.run", {"project": "demo"}, tmp_path) == []
        assert self._warnings("flow.run", {"project": "demo"}, tmp_path) == []
        assert len(self._warnings("config.delete", {"project": "demo"}, tmp_path)) == 1

    def test_config_new_scaffold_is_local(self, repo: Path, tmp_path: Path) -> None:
        """#1065 E2E O2: `config new` without --push writes only local files."""
        params = {"project": "demo", "component_id": "keboola.flow", "push": False}
        assert self._warnings("config.new", params, tmp_path) == []
        assert len(self._warnings("config.new", {**params, "push": True}, tmp_path)) == 1

    def test_deleted_cwd_does_not_crash(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keboola_agent_cli.commands import _code_first

        monkeypatch.setattr(_code_first, "current_dir", lambda: None)
        assert self._warnings("config.delete", {"project": "demo"}, tmp_path) == []

    def test_direct_is_destructive_class(self) -> None:
        from keboola_agent_cli.permissions import FLAG_ESCALATIONS, OPERATION_REGISTRY

        for operation in ("config.update", "flow.update", "flow.schedule", "transformation.edit"):
            assert FLAG_ESCALATIONS[f"{operation} --direct"] == "destructive"
        assert OPERATION_REGISTRY["change.delete"] == "destructive"

    def test_dev_branch_write_reports_not_governed(self) -> None:
        from keboola_agent_cli.commands._code_first import report_code_first

        formatter = MagicMock()
        result = {"not_governed": {"directory": "/tree", "branch_id": 7}}
        assert report_code_first(formatter, result) is False
        assert formatter.warning.call_args.kwargs["code"] == "NOT_GOVERNED"


class TestSyncInitGitops:
    def _service(self, config_dir: Path) -> SyncService:
        from keboola_agent_cli.config_store import ConfigStore

        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.verify_token.return_value = TokenVerifyResponse(
            token_id="1",
            token_description="t",
            project_id=PROJECT_ID,
            project_name="P",
            owner_name="O",
        )
        client.list_dev_branches.return_value = [{"id": 1, "name": "Main", "isDefault": True}]
        return SyncService(
            config_store=ConfigStore(config_dir=config_dir),
            client_factory=lambda url, token: client,
        )

    def test_init_gitops_enables_git_branching(self, tmp_path: Path, config_dir: Path) -> None:
        root = tmp_path / "fresh"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        result = self._service(config_dir).init_sync("demo", root, gitops=True)
        manifest = load_manifest(root)
        assert result["gitops"] is True
        assert manifest.gitops is True
        assert manifest.git_branching.enabled is True

    def test_adopt_existing_turns_gitops_on(self, tmp_path: Path, config_dir: Path) -> None:
        root = make_repo(tmp_path, gitops=False)
        self._service(config_dir).init_sync("demo", root, adopt_existing=True, gitops=True)
        assert load_manifest(root).gitops is True

    def test_manifest_without_gitops_keeps_no_key(self, tmp_path: Path, config_dir: Path) -> None:
        root = make_repo(tmp_path, gitops=False)
        self._service(config_dir).init_sync("demo", root, adopt_existing=True)
        raw = json.loads((root / ".keboola" / "manifest.json").read_text("utf-8"))
        assert "gitops" not in raw
        # No OWNERS.yml example without code-first mode (W25).
        assert not (root / "OWNERS.yml").exists()

    def test_init_gitops_writes_the_owners_example(self, tmp_path: Path, config_dir: Path) -> None:
        root = tmp_path / "fresh"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        result = self._service(config_dir).init_sync("demo", root, gitops=True)
        owners = root / "OWNERS.yml"
        assert str(owners) in result["files_created"]
        # All comments: a valid, empty owners file until someone fills it in.
        assert yaml.safe_load(owners.read_text("utf-8")) is None
        # #1065 E2E D1: the caller is told the new file has to reach git.
        assert "Commit OWNERS.yml" in result["next_step"]

    def test_adopt_gitops_keeps_an_existing_owners_file(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        root = make_repo(tmp_path, gitops=False)
        (root / "OWNERS.yml").write_text("version: 1\nrules: []\n", encoding="utf-8")
        result = self._service(config_dir).init_sync("demo", root, adopt_existing=True, gitops=True)
        assert result["files_created"] == []
        assert "next_step" not in result
        assert (root / "OWNERS.yml").read_text("utf-8") == "version: 1\nrules: []\n"
