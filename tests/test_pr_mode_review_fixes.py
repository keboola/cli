"""Review findings on the PR-mode rename (#1065, PR #1093), one regression test each.

1. ``sync ci-init`` refuses a pin older than the renamed commands, and ``sync
   doctor`` never suggests repeating such a pin.
2. The team view skips a 1.5.0 beta tree and names it, instead of failing.
3. ``sync init --adopt-existing --pr-mode`` in a beta tree uses the tree's
   project, not another active project.
4. A persisted policy pattern with a 1.5.0 beta operation name keeps applying.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import AppConfig, ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.permissions import (
    PermissionEngine,
    PermissionPolicy,
    find_inert_patterns,
    find_legacy_patterns,
)
from keboola_agent_cli.services.doctor_service import DoctorService
from keboola_agent_cli.services.sync_ci_service import (
    PR_MODE_TEMPLATES_MIN_VERSION,
    ci_init,
    supports_pr_mode_templates,
)
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.services.team_view_service import (
    LEGACY_TREE_CODE,
    TeamViewService,
    find_trees,
)
from keboola_agent_cli.sync.manifest import load_manifest
from pr_mode_repo import PROJECT_ID, STACK, make_repo, register_project

runner = CliRunner()


def _to_beta_manifest(repo: Path) -> None:
    path = repo / ".keboola" / "manifest.json"
    raw = json.loads(path.read_text("utf-8"))
    raw.pop("prMode", None)
    raw["gitops"] = True
    path.write_text(json.dumps(raw, indent=4), "utf-8")


# --------------------------------------------------------------------------- #
# 1. ci-init pin floor
# --------------------------------------------------------------------------- #


class TestTemplatePinFloor:
    @pytest.mark.parametrize("version", ["1.5.0b1", "1.5.0b2", "1.4.1", "1.0.0"])
    def test_pin_below_the_rename_is_invalid_argument(self, tmp_path: Path, version: str) -> None:
        repo = make_repo(tmp_path)
        with pytest.raises(KeboolaApiError) as info:
            ci_init(repo, kbagent_version=version, dry_run=True)
        assert info.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert PR_MODE_TEMPLATES_MIN_VERSION in info.value.message
        assert info.value.details == {"option": "--kbagent-version"}

    @pytest.mark.parametrize("version", [PR_MODE_TEMPLATES_MIN_VERSION, "1.5.0rc1", "1.5.0"])
    def test_pin_from_the_rename_is_accepted(self, tmp_path: Path, version: str) -> None:
        repo = make_repo(tmp_path)
        assert ci_init(repo, kbagent_version=version, dry_run=True).kbagent_version == version

    def test_betas_before_the_rename_are_not_supported(self) -> None:
        assert not supports_pr_mode_templates("1.5.0b2")
        assert supports_pr_mode_templates("1.5.0b3")
        assert not supports_pr_mode_templates("not-a-version")


# --------------------------------------------------------------------------- #
# 2. Team view with a beta tree
# --------------------------------------------------------------------------- #


class TestTeamViewBetaTree:
    def test_find_trees_skips_a_beta_tree_and_reports_it(self, tmp_path: Path) -> None:
        good = make_repo(tmp_path / "analytics")
        beta = make_repo(tmp_path / "legacy")
        _to_beta_manifest(beta)
        legacy: list[Path] = []
        # make_repo puts each tree one level below its argument.
        assert find_trees(tmp_path / "analytics", legacy) == [good]
        assert find_trees(tmp_path / "legacy", legacy) == []
        assert legacy == [beta]

    def test_overview_without_a_usable_tree_names_the_repair(self, tmp_path: Path) -> None:
        beta = make_repo(tmp_path)
        _to_beta_manifest(beta)
        service = TeamViewService(ConfigStore(tmp_path / "cfg"), start_dir=lambda: beta)
        data = service.overview(7)
        assert data["available"] is False
        assert str(beta) in data["reason"] and "--adopt-existing --pr-mode" in data["reason"]
        assert service.report(7)["markdown"] is None

    def test_overview_with_a_usable_tree_warns_about_the_beta_one(self, tmp_path: Path) -> None:
        good = make_repo(tmp_path / "a")
        beta = make_repo(tmp_path / "b")
        _to_beta_manifest(beta)
        service = TeamViewService(ConfigStore(tmp_path / "cfg"), start_dir=lambda: tmp_path)
        with (
            patch("keboola_agent_cli.services.team_view_service.find_trees") as found,
            patch.object(TeamViewService, "_build", return_value={"available": True}),
        ):

            def fake_find(start: Path, legacy: list[Path] | None = None) -> list[Path]:
                if legacy is not None:
                    legacy.append(beta)
                return [good]

            found.side_effect = fake_find
            data = service.overview(7)
        [warning] = data["warnings"]
        assert warning["code"] == LEGACY_TREE_CODE and str(beta) in warning["message"]


# --------------------------------------------------------------------------- #
# 3. The repair keeps the tree's project
# --------------------------------------------------------------------------- #


def _sync_client() -> MagicMock:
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
    client.list_default_branch_metadata_once.return_value = []
    return client


def test_repair_in_a_beta_tree_uses_the_trees_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = register_project(tmp_path / "cfg")
    # Another project, made the active one: it must not take over the repair.
    store.add_project(
        "sandbox", ProjectConfig(stack_url=STACK, token="901-other-token", project_id=999)
    )
    config = store.load()
    config.default_project = "sandbox"
    store.save(config)
    repo = make_repo(tmp_path)
    _to_beta_manifest(repo)
    monkeypatch.chdir(repo)
    used: list[str] = []
    client = _sync_client()

    def build(config_store: Any) -> SyncService:
        service = SyncService(config_store=config_store, client_factory=lambda u, t: client)
        real = service.init_sync

        def init_sync(alias: str, *args: Any, **kwargs: Any) -> Any:
            used.append(alias)
            return real(alias, *args, **kwargs)

        service.init_sync = init_sync  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
        return service

    with patch("keboola_agent_cli.cli.SyncService", side_effect=build):
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "init",
             "--adopt-existing", "--pr-mode"],
        )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert used == ["demo"]
    assert load_manifest(repo).pr_mode is True


# --------------------------------------------------------------------------- #
# 4. Beta operation names in a persisted policy
# --------------------------------------------------------------------------- #


class TestLegacyPolicyPatterns:
    @pytest.mark.parametrize(
        ("old", "operation"),
        [
            ("sync.init --gitops", "sync.init --pr-mode"),
            ("sync.init --no-gitops", "sync.init --no-pr-mode"),
        ],
    )
    def test_a_persisted_beta_deny_still_denies(self, old: str, operation: str) -> None:
        engine = PermissionEngine(PermissionPolicy(mode="allow", deny=[old]))
        assert engine.is_allowed(operation) is False
        assert engine.is_allowed("sync.pull") is True

    def test_a_persisted_beta_allow_still_allows(self) -> None:
        engine = PermissionEngine(
            PermissionPolicy(mode="deny", allow=["cli:read", "sync.init --no-gitops"])
        )
        assert engine.is_allowed("sync.init --no-pr-mode") is True

    def test_beta_names_are_reported_not_inert(self) -> None:
        policy = PermissionPolicy(mode="allow", deny=["sync.init --no-gitops"])
        assert find_inert_patterns(policy) == []
        assert find_legacy_patterns(policy) == {"sync.init --no-gitops": "sync.init --no-pr-mode"}

    def test_doctor_warns_about_the_old_name(self) -> None:
        config = AppConfig(
            permissions=PermissionPolicy(mode="allow", deny=["sync.init --no-gitops"])
        )
        result = DoctorService._check_inert_permission_patterns(config)
        assert result["status"] == "warn"
        assert "sync.init --no-pr-mode" in result["message"]

    def test_permissions_show_names_the_old_pattern(self, tmp_path: Path) -> None:
        store = ConfigStore(tmp_path / "cfg")
        config = store.load()
        config.permissions = PermissionPolicy(mode="allow", deny=["sync.init --gitops"])
        store.save(config)
        result = runner.invoke(
            app, ["--config-dir", str(tmp_path / "cfg"), "--json", "permissions", "show"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["legacy_patterns"] == {"sync.init --gitops": "sync.init --pr-mode"}
