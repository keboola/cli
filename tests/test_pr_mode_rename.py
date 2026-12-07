"""The rename of the 1.5.0 beta "code-first" / "gitops" mode to PR mode (#1065).

The old names are refused, never read as aliases: the removed CLI forms name
the new form, a manifest with the beta key ``gitops`` is CONFIG_ERROR, and
``sync init --pr-mode`` / ``--no-pr-mode`` delete a leftover beta marker
``KBC.kbagent.codeFirst``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.constants import LEGACY_PR_MODE_MARKER_KEY, PR_MODE_MARKER_KEY
from keboola_agent_cli.errors import ConfigError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.services.pr_mode_marker import remove_legacy_marker
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import LegacyPrModeManifestError, load_manifest
from pr_mode_repo import PROJECT_ID, make_repo, register_project

runner = CliRunner()


def _run(config_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config-dir", str(config_dir), *args])


def _to_beta_manifest(repo: Path) -> Path:
    """Rewrite the tree's manifest the way a 1.5.0 beta wrote it (``"gitops": true``)."""
    path = repo / ".keboola" / "manifest.json"
    raw = json.loads(path.read_text("utf-8"))
    raw.pop("prMode", None)
    raw["gitops"] = True
    path.write_text(json.dumps(raw, indent=4), "utf-8")
    return path


def _sync_client(entries: list[dict[str, Any]]) -> MagicMock:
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
    client.list_default_branch_metadata_once.return_value = entries
    client.list_branch_metadata.return_value = entries
    return client


def _sync_service(client: MagicMock) -> Any:
    def build(config_store: Any) -> SyncService:
        return SyncService(config_store=config_store, client_factory=lambda url, token: client)

    return patch("keboola_agent_cli.cli.SyncService", side_effect=build)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    register_project(tmp_path / "cfg")
    return tmp_path / "cfg"


class TestRemovedForms:
    @pytest.mark.parametrize(
        ("args", "replacement"),
        [
            (["sync", "init", "--project", "demo", "--gitops"], "--pr-mode"),
            (["sync", "init", "--project", "demo", "--no-gitops"], "--no-pr-mode"),
            (["sync", "gitops-status", "--project", "demo"], "sync pr-mode-status"),
            (["sync", "reconcile", "--project", "demo", "--from-pr", "42"], "--pr N"),
        ],
    )
    def test_beta_form_is_a_usage_error_naming_the_new_one(
        self, tmp_path: Path, args: list[str], replacement: str
    ) -> None:
        result = _run(tmp_path, "--json", *args)
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "USAGE_ERROR"
        assert "renamed in 1.5.0" in error["message"]
        assert replacement in error["message"]


class TestBetaManifest:
    def test_load_refuses_the_beta_key(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        _to_beta_manifest(repo)
        with pytest.raises(LegacyPrModeManifestError) as info:
            load_manifest(repo)
        assert isinstance(info.value, ConfigError)
        assert "prMode" in info.value.message
        assert "sync init --pr-mode --adopt-existing" in info.value.message

    def test_load_can_drop_the_beta_key(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        _to_beta_manifest(repo)
        assert load_manifest(repo, drop_legacy_pr_mode=True).pr_mode is False

    def test_write_command_in_a_beta_tree_is_config_error(
        self, tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        _to_beta_manifest(repo)
        monkeypatch.chdir(repo)
        with patch("keboola_agent_cli.cli.ConfigService") as service:
            result = _run(
                config_dir, "--json", "config", "update", "--project", "demo",
                "--component-id", "keboola.flow", "--config-id", "555", "--name", "New",
            )  # fmt: skip
        assert result.exit_code == 5, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "CONFIG_ERROR"
        assert "prMode" in error["message"]
        service.return_value.update_config.assert_not_called()

    def test_sync_init_pr_mode_rewrites_the_manifest_and_drops_the_old_marker(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        repo = make_repo(tmp_path)
        path = _to_beta_manifest(repo)
        client = _sync_client([{"id": "7", "key": LEGACY_PR_MODE_MARKER_KEY, "value": "{}"}])
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing", "--pr-mode",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["pr_mode"] is True
        assert data["marker"]["legacy_marker"] == {
            "key": LEGACY_PR_MODE_MARKER_KEY,
            "status": "removed",
        }
        raw = json.loads(path.read_text("utf-8"))
        assert raw["prMode"] is True and "gitops" not in raw
        client.delete_branch_metadata.assert_called_once_with("7", "default")
        written = client.set_branch_metadata.call_args.args[0][0][0]
        assert written == PR_MODE_MARKER_KEY

    def test_adopt_without_the_flag_keeps_refusing(self, tmp_path: Path, config_dir: Path) -> None:
        repo = make_repo(tmp_path)
        _to_beta_manifest(repo)
        client = _sync_client([])
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing",
            )  # fmt: skip
        assert result.exit_code == 5, result.output
        assert json.loads(result.stdout)["error"]["code"] == "CONFIG_ERROR"


class TestLegacyMarker:
    def test_absent_old_key_deletes_nothing(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.return_value = [
            {"id": "9", "key": PR_MODE_MARKER_KEY, "value": "{}"}
        ]
        assert remove_legacy_marker(client)["status"] == "absent"
        client.delete_branch_metadata.assert_not_called()

    def test_failed_read_is_reported_not_raised(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.side_effect = RuntimeError("down")
        result = remove_legacy_marker(client)
        assert result["status"] == "failed" and result["error"] == "down"
        client.delete_branch_metadata.assert_not_called()

    def test_no_pr_mode_also_removes_the_old_key(self, tmp_path: Path, config_dir: Path) -> None:
        repo = make_repo(tmp_path)
        client = _sync_client([{"id": "7", "key": LEGACY_PR_MODE_MARKER_KEY, "value": "{}"}])
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing", "--no-pr-mode",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        marker = json.loads(result.stdout)["data"]["marker"]
        assert marker["status"] == "absent"
        assert marker["legacy_marker"]["status"] == "removed"
        client.delete_branch_metadata.assert_called_once_with("7", "default")
