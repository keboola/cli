"""What a PR-mode tree must never do silently (#1065, beta b4).

- ``sync push`` / ``sync pull`` on a ``kbagent change`` branch are refused
  before anything is read from or written to Keboola;
- a production push that holds a merged change back (a conflict with Keboola)
  reports it in ``errors[]`` and exits 1.

git is real; Keboola is a mock.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services.sync_service import SyncService
from pr_mode_repo import (
    EXTRACTOR_DIR,
    FLOW_DIR,
    TRANSFORMATION_DIR,
    git,
    make_repo,
    register_project,
    start_change,
)

DEV_ID = 4242
runner = CliRunner()


def _client(remote_url: str = "https://example.com") -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.list_dev_branches.return_value = [
        {"id": 1, "name": "Main", "isDefault": True},
        {"id": DEV_ID, "name": "dev", "isDefault": False},
    ]
    client.list_branch_metadata.return_value = []
    client.list_components_with_configs.return_value = [
        {
            "id": "keboola.ex-http",
            "type": "extractor",
            "configurations": [
                {
                    "id": "321",
                    "name": "API",
                    "description": "",
                    "version": 5,
                    "configuration": {"parameters": {"baseUrl": remote_url}},
                    "rows": [],
                }
            ],
        }
    ]
    return client


def _service(tmp_path: Path, client: MagicMock) -> SyncService:
    return SyncService(
        config_store=register_project(tmp_path / "cfg"), client_factory=lambda url, token: client
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


class TestChangeBranch:
    @pytest.mark.parametrize(
        "options",
        [
            {},
            {"activate_schedules": True},
            {"force": True},
            {"dry_run": True},
            {"change_description": "PR #1 abc by me: x"},
            {"branch_override": 0},
            {"branch_override": 1},  # production by its numeric ID
        ],
        ids=lambda options: "-".join(options) or "plain",
    )
    def test_push_is_refused_before_any_write(
        self, repo: Path, tmp_path: Path, options: dict[str, Any]
    ) -> None:
        start_change(repo)
        client = _client()
        with pytest.raises(KeboolaApiError) as exc:
            _service(tmp_path, client).push("demo", repo, **options)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "kbagent change finish" in exc.value.message
        client.list_components_with_configs.assert_not_called()
        client.update_config.assert_not_called()
        client.set_branch_metadata.assert_not_called()

    @pytest.mark.parametrize("theirs", [False, True])
    def test_pull_is_refused(self, repo: Path, tmp_path: Path, theirs: bool) -> None:
        start_change(repo)
        edited = repo / EXTRACTOR_DIR / "rows" / "users" / "_config.yml"
        edited.unlink()  # the change deletes a row: a pull would bring it back
        client = _client()
        with pytest.raises(KeboolaApiError) as exc:
            _service(tmp_path, client).pull("demo", repo, theirs=theirs)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "base branch 'main'" in exc.value.message
        client.list_components_with_configs.assert_not_called()
        assert not edited.exists()

    def test_a_linked_dev_branch_is_no_production(self, repo: Path, tmp_path: Path) -> None:
        start_change(repo, branch="linked")
        (repo / ".keboola" / "branch-mapping.json").write_text(
            json.dumps({"version": 1, "mappings": {"linked": {"id": DEV_ID, "name": "dev"}}}),
            encoding="utf-8",
        )
        service = _service(tmp_path, _client())
        service.push("demo", repo, dry_run=True)
        service.push("demo", repo, dry_run=True, branch_override=DEV_ID)

    def test_the_base_branch_and_cis_detached_checkout_push(
        self, repo: Path, tmp_path: Path
    ) -> None:
        start_change(repo)
        git(repo, "checkout", "-q", "main")
        service = _service(tmp_path, _client())
        service.push("demo", repo, dry_run=True)
        git(repo, "checkout", "-q", "--detach", "main")
        service.push("demo", repo, dry_run=True)

    def test_a_tree_without_pr_mode_is_unchanged(self, tmp_path: Path) -> None:
        plain = make_repo(tmp_path, pr_mode=False)
        _service(tmp_path, _client()).push("demo", plain, dry_run=True)

    def test_cli_exits_1_with_the_next_step(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        start_change(repo)
        register_project(tmp_path / "cfg")
        monkeypatch.chdir(repo)
        for command in ("push", "pull"):
            result = runner.invoke(
                app,
                ["--json", "--config-dir", str(tmp_path / "cfg"), "sync", command, "-p", "demo"],
            )
            assert result.exit_code == 1, result.output
            error = json.loads(result.stdout)["error"]
            assert error["code"] == "CHANGE_REFUSED"
            assert "change finish" in error["message"]


class TestHeldBackConflict:
    def _conflicting(self, repo: Path) -> None:
        """The merged change and Keboola both changed the extractor since the last pull."""
        path = repo / ".keboola" / "manifest.json"
        data = json.loads(path.read_text("utf-8"))
        entry = next(c for c in data["configurations"] if c["id"] == "321")
        entry["metadata"] = {
            "pull_hash": "old",
            "pull_config_hash": "old",
            "config_hash_version": 2,
        }
        entry["rows"] = []
        data["configurations"] = [entry]
        path.write_text(json.dumps(data), encoding="utf-8")
        for other in (FLOW_DIR, TRANSFORMATION_DIR, f"{EXTRACTOR_DIR}/rows"):
            shutil.rmtree(repo / other)

    def test_the_apply_names_it_and_exits_1(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._conflicting(repo)
        register_project(tmp_path / "cfg")
        monkeypatch.chdir(repo)
        client = _client(remote_url="https://changed-in-the-ui.example.com")
        service = _service(tmp_path, client)
        with patch("keboola_agent_cli.cli.SyncService", return_value=service):
            result = runner.invoke(
                app, ["--json", "--config-dir", str(tmp_path / "cfg"), "sync", "push", "-p", "demo"]
            )
        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)["data"]
        assert data["skipped_conflicts"] == 1
        held = [e for e in data["errors"] if e["error_code"] == "SYNC_CONFLICT"]
        assert [e["config_id"] for e in held] == ["321"]
        assert "sync reconcile" in held[0]["message"]
        client.update_config.assert_not_called()

    def test_without_pr_mode_it_is_only_counted(self, tmp_path: Path) -> None:
        plain = make_repo(tmp_path, pr_mode=False)
        self._conflicting(plain)
        result = _service(tmp_path, _client("https://changed-in-the-ui.example.com")).push(
            "demo", plain
        )
        assert result["skipped_conflicts"] == 1
        assert [e for e in result["errors"] if e.get("error_code") == "SYNC_CONFLICT"] == []
