"""Code-first sink (#1065): governed writes land in the local tree, not the API.

Covers :mod:`services._config_sink` (the sink and its choice), the four
governed services in a code-first tree, ``--direct`` break-glass, and the
contract that a project without ``gitops`` behaves exactly as before.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from code_first_repo import (
    FLOW_DIR,
    TRANSFORMATION_DIR,
    git,
    make_repo,
    register_project,
    start_change,
)
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services._config_sink import LocalTreeSink, choose_sink
from keboola_agent_cli.services.config_service import ConfigService
from keboola_agent_cli.services.flow_service import FlowSchemaFetch, FlowService
from keboola_agent_cli.services.transformation_service import TransformationService
from keboola_agent_cli.sync import git_change
from keboola_agent_cli.sync.code_first import cli_invocation, find_code_first_tree

API_FLOW = {
    "id": "555",
    "name": "Remote flow",
    "description": "",
    "configuration": {"phases": [], "tasks": []},
}


@pytest.fixture(autouse=True)
def _as_cli_command() -> Iterator[None]:
    """These tests call the services the way a CLI command runs them (governed)."""
    with cli_invocation():
        yield


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def client() -> MagicMock:
    mock = MagicMock()
    mock.__enter__.return_value = mock
    mock.get_config_detail.return_value = API_FLOW
    mock.update_config.return_value = {"id": "555", "name": "Remote flow", "version": 2}
    return mock


@pytest.fixture
def store(tmp_path: Path) -> Any:
    return register_project(tmp_path / "cfg")


def _read(repo: Path, rel: str) -> dict[str, Any]:
    return yaml.safe_load((repo / rel / "_config.yml").read_text(encoding="utf-8"))


def _assert_api_untouched(client: MagicMock) -> None:
    client.update_config.assert_not_called()
    client.create_config.assert_not_called()
    client.get_config_detail.assert_not_called()


# ---------------------------------------------------------------------------
# choose_sink
# ---------------------------------------------------------------------------


class TestChooseSink:
    def test_refuses_on_the_base_branch(self, repo: Path, store: Any, client: MagicMock) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        with pytest.raises(KeboolaApiError) as exc:
            choose_sink(service, "demo", client, None, command="config update")
        assert exc.value.error_code == ErrorCode.USAGE_ERROR
        assert "kbagent change start" in exc.value.message

    def test_refuses_on_a_plain_branch_and_detached_head(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        git(repo, "checkout", "-q", "-b", "feature")
        with pytest.raises(KeboolaApiError):
            choose_sink(service, "demo", client, None, command="config update")
        git(repo, "checkout", "-q", "--detach")
        with pytest.raises(KeboolaApiError):
            choose_sink(service, "demo", client, None, command="config update")

    def test_dry_run_reads_the_tree_without_a_change(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        choice = choose_sink(service, "demo", client, None, command="x", dry_run=True)
        assert isinstance(choice.sink, LocalTreeSink)

    def test_inside_a_change_is_local(self, repo: Path, store: Any, client: MagicMock) -> None:
        start_change(repo)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        choice = choose_sink(service, "demo", client, None, command="x")
        assert choice.local is not None
        assert choice.local.change is not None and choice.local.change.title == "My change"

    def test_dev_branch_target_stays_remote(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        assert choose_sink(service, "demo", client, 999, command="x").sink is client

    def test_other_project_stays_remote(
        self, tmp_path: Path, repo: Path, client: MagicMock
    ) -> None:
        other = register_project(tmp_path / "cfg2", project_id=456)
        service = ConfigService(config_store=other, client_factory=lambda u, t: client)
        assert choose_sink(service, "demo", client, None, command="x").sink is client

    def test_no_gitops_stays_remote(
        self, tmp_path: Path, store: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = make_repo(tmp_path / "plain", gitops=False)
        monkeypatch.chdir(plain)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        assert choose_sink(service, "demo", client, None, command="x").sink is client

    def test_direct_logs_and_stays_remote(self, repo: Path, store: Any, client: MagicMock) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        choice = choose_sink(
            service, "demo", client, None, command="config update", direct_reason="hotfix\tnow"
        )
        assert choice.sink is client
        assert choice.break_glass is not None
        line = (repo / ".keboola" / "break-glass.log").read_text(encoding="utf-8").splitlines()
        fields = line[-1].split("\t")
        assert fields[1:] == ["config update", "hotfix now", "Tester <tester@example.com>"]

    def test_direct_without_reason_is_usage_error(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        with pytest.raises(KeboolaApiError) as exc:
            choose_sink(service, "demo", client, None, command="x", direct_reason="  ")
        assert exc.value.error_code == ErrorCode.USAGE_ERROR
        assert not (repo / ".keboola" / "break-glass.log").exists()


# ---------------------------------------------------------------------------
# LocalTreeSink
# ---------------------------------------------------------------------------


class TestLocalTreeSink:
    def _sink(self, repo: Path) -> LocalTreeSink:
        tree = find_code_first_tree(repo)
        assert tree is not None
        return LocalTreeSink(tree=tree, repo=git_change.toplevel(repo), change=None)

    def test_reads_the_local_file_in_api_shape(self, repo: Path) -> None:
        detail = self._sink(repo).get_config_detail("keboola.flow", "555")
        assert detail["name"] == "My flow"
        assert detail["configuration"]["phases"][0]["id"] == "p1"

    def test_missing_config_is_not_found(self, repo: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            self._sink(repo).get_config_detail("keboola.flow", "999")
        assert exc.value.error_code == ErrorCode.NOT_FOUND

    def test_update_keeps_footer_and_reports_changed_files(self, repo: Path) -> None:
        sink = self._sink(repo)
        sink.update_config("keboola.flow", "555", name="New", description="Text")
        data = _read(repo, FLOW_DIR)
        assert data["name"] == "New"
        assert data["_keboola"] == {"component_id": "keboola.flow", "config_id": "555"}
        assert (repo / FLOW_DIR / "_description.md").read_text(encoding="utf-8") == "Text"
        assert sink.files_changed == [f"{FLOW_DIR}/_config.yml", f"{FLOW_DIR}/_description.md"]

    def test_unchanged_write_changes_no_file(self, repo: Path) -> None:
        sink = self._sink(repo)
        sink.update_config("keboola.flow", "555", name="My flow")
        assert sink.files_changed == []

    def test_create_scaffolds_folder_without_id_and_suffixes_collisions(self, repo: Path) -> None:
        sink = self._sink(repo)
        first = sink.create_config("keboola.scheduler", name="Daily", configuration={"a": 1})
        second = sink.create_config("keboola.scheduler", name="Daily", configuration={"a": 2})
        assert first["path"] == "other/keboola.scheduler/daily"
        assert second["path"] == "other/keboola.scheduler/daily-2"
        assert _read(repo, "main/" + first["path"])["_keboola"] == {
            "component_id": "keboola.scheduler"
        }
        listed = sink.list_component_configs("keboola.scheduler")
        assert {c["id"] for c in listed} == {first["id"], second["id"]}
        sink.update_config("keboola.scheduler", first["id"], configuration={"a": 3})
        assert _read(repo, "main/" + first["path"])["_configuration_extra"] == {"a": 3}

    def test_local_id_cannot_escape_the_tree(self, repo: Path) -> None:
        with pytest.raises(KeboolaApiError):
            self._sink(repo).get_config_detail("keboola.flow", "local:../../.keboola")


# ---------------------------------------------------------------------------
# The four governed services
# ---------------------------------------------------------------------------


class TestGovernedServices:
    def test_config_update_writes_local_file_not_api(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        result = service.update_config(
            "demo",
            "keboola.flow",
            "555",
            set_paths=[("phases", [{"id": "p1", "name": "Renamed phase", "next": []}])],
            name="Renamed",
        )
        _assert_api_untouched(client)
        assert result["sink"] == "local"
        assert result["production_unchanged"] is True
        assert result["message"] == "production unchanged; 1 file(s) changed in change 'My change'"
        data = _read(repo, FLOW_DIR)
        assert data["name"] == "Renamed"
        assert data["_configuration_extra"]["phases"][0]["name"] == "Renamed phase"
        # The tasks the --set did not touch come from the LOCAL file.
        assert data["_configuration_extra"]["tasks"][0]["id"] == "t1"

    def test_config_update_keeps_secrets_plaintext_until_finish(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        result = service.update_config(
            "demo", "keboola.flow", "555", set_paths=[("parameters.#token", "secret")]
        )
        client.encrypt_values.assert_not_called()
        assert result["plaintext_written"] == []

    def test_config_update_refused_on_base_branch_writes_nothing(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        before = (repo / FLOW_DIR / "_config.yml").read_bytes()
        with pytest.raises(KeboolaApiError) as exc:
            service.update_config("demo", "keboola.flow", "555", name="X")
        assert exc.value.error_code == ErrorCode.USAGE_ERROR
        _assert_api_untouched(client)
        assert (repo / FLOW_DIR / "_config.yml").read_bytes() == before

    def test_config_update_direct_writes_api_and_logs(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        result = service.update_config(
            "demo", "keboola.flow", "555", name="X", direct_reason="incident 42"
        )
        client.update_config.assert_called_once()
        assert result["break_glass"]["reason"] == "incident 42"
        assert "incident 42" in (repo / ".keboola" / "break-glass.log").read_text("utf-8")

    def test_flow_schedule_creates_local_scheduler_and_upserts(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        scheduler = MagicMock()
        service = FlowService(
            config_store=store,
            client_factory=lambda u, t: client,
            scheduler_client_factory=lambda u, t: scheduler,
        )
        first = service.set_flow_schedule("demo", "555", "0 6 * * *")
        second = service.set_flow_schedule("demo", "555", "0 7 * * *")

        _assert_api_untouched(client)
        client.list_component_configs.assert_not_called()
        scheduler.activate_schedule.assert_not_called()
        assert first["status"] == "created"
        assert second["status"] == "updated"
        assert first["activated"] is False
        data = _read(repo, "main/other/keboola.scheduler/my-flow-schedule")
        assert data["name"] == "My flow (Schedule)"
        assert data["_configuration_extra"]["schedule"]["cronTab"] == "0 7 * * *"
        assert data["_configuration_extra"]["target"]["configurationId"] == "555"

    def test_flow_update_validates_against_local_body(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        service = FlowService(config_store=store, client_factory=lambda u, t: client)
        bad_tasks = [{"id": "t1", "name": "T", "phase": "missing", "task": {}, "enabled": True}]
        with (
            patch.object(
                FlowService, "_fetch_flow_schema", return_value=FlowSchemaFetch(None, "offline")
            ),
            pytest.raises(KeboolaApiError) as exc,
        ):
            service.update_flow("demo", "555", tasks=bad_tasks)
        assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION
        _assert_api_untouched(client)

        with patch.object(
            FlowService, "_fetch_flow_schema", return_value=FlowSchemaFetch(None, "offline")
        ):
            result = service.update_flow("demo", "555", name="Flow 2")
        assert result["sink"] == "local"
        assert _read(repo, FLOW_DIR)["name"] == "Flow 2"
        _assert_api_untouched(client)

    def test_transformation_edit_writes_local_sql(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        start_change(repo)
        service = TransformationService(config_store=store, client_factory=lambda u, t: client)
        result = service.edit(
            "demo",
            config_id="777",
            ops=[{"op": "str_replace", "search_for": "orders", "replace_with": "orders_active"}],
            change_description="Filter",
        )
        _assert_api_untouched(client)
        assert result["sink"] == "local"
        written = (repo / TRANSFORMATION_DIR).rglob("*")
        text = "".join(p.read_text("utf-8") for p in written if p.is_file())
        assert "orders_active" in text


class TestNotACliInvocation:
    """`kbagent serve` routes and SDK callers are never governed (D1)."""

    def test_service_call_outside_a_cli_command_goes_to_api(
        self, repo: Path, store: Any, client: MagicMock
    ) -> None:
        from keboola_agent_cli.sync import code_first

        start_change(repo)
        token = code_first._CLI_INVOCATION.set(False)
        try:
            service = ConfigService(config_store=store, client_factory=lambda u, t: client)
            result = service.update_config("demo", "keboola.flow", "555", name="X")
        finally:
            code_first._CLI_INVOCATION.reset(token)
        client.update_config.assert_called_once()
        assert "sink" not in result
        assert not (repo / ".keboola" / "break-glass.log").exists()

    def test_serve_is_not_a_governed_invocation(self) -> None:
        from keboola_agent_cli.root_command import is_governed_invocation

        assert is_governed_invocation("serve") is False
        assert is_governed_invocation("config.update") is True


class TestWithoutGitops:
    """Contract: a tree without `gitops` changes nothing for the governed commands."""

    def test_config_update_goes_to_api(
        self, tmp_path: Path, store: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(make_repo(tmp_path / "plain", gitops=False))
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        result = service.update_config("demo", "keboola.flow", "555", name="X")
        client.update_config.assert_called_once()
        assert "sink" not in result
        assert "break_glass" not in result

    def test_outside_any_tree(
        self, tmp_path: Path, store: Any, client: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        service = ConfigService(config_store=store, client_factory=lambda u, t: client)
        result = service.update_config("demo", "keboola.flow", "555", name="X")
        client.update_config.assert_called_once()
        assert "sink" not in result
