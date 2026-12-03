"""The code-first project marker (#1065 W17): read, cache, write, and every write path.

The marker is Storage branch metadata ``KBC.kbagent.codeFirst`` on the default
branch. These tests cover the marker module, the CLI (a governed command
outside the tree refuses, any other write warns, reads never read it), the
REST surface (409 for governed routes, a warning header otherwise) and
``sync init --gitops`` / ``--no-gitops``.

The conftest fixture ``_no_code_first_marker`` stubs ``_fetch`` for every test;
the tests here replace it with :class:`FakeFetch`, which counts the reads.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from code_first_repo import FLOW_DIR, PROJECT_ID, STACK, git, make_repo, register_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.constants import CODE_FIRST_MARKER_KEY
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.permissions import FLAG_ESCALATIONS, OPERATION_REGISTRY
from keboola_agent_cli.services import code_first_marker as cfm
from keboola_agent_cli.services._config_sink import choose_sink
from keboola_agent_cli.services.code_first_marker import (
    MarkerLookup,
    ProjectMarker,
    apply_marker,
    lookup_marker,
    normalize_repo,
    read_marker,
    remove_marker,
    set_marker,
)
from keboola_agent_cli.services.config_service import ConfigService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.code_first import cli_invocation
from keboola_agent_cli.sync.manifest import load_manifest

# Captured at import, before the conftest fixture replaces the module attribute.
REAL_FETCH = cfm._fetch

runner = CliRunner()
MARKER = ProjectMarker(
    repo="github.com/acme/kbc",
    sync_dir="keboola",
    enabled_at="2026-12-01T10:00:00Z",
    enabled_by="kbagent",
)


class FakeFetch:
    """A ``_fetch`` stand-in that counts the reads."""

    def __init__(self, lookup: MarkerLookup) -> None:
        self.lookup = lookup
        self.calls = 0

    def __call__(self, project: Any, client_factory: Any) -> MarkerLookup:
        self.calls += 1
        return self.lookup


@pytest.fixture
def marked(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
    fake = FakeFetch(MarkerLookup(marker=MARKER, metadata_id="9"))
    monkeypatch.setattr(cfm, "_fetch", fake)
    return fake


@pytest.fixture
def unmarked(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
    fake = FakeFetch(MarkerLookup(marker=None))
    monkeypatch.setattr(cfm, "_fetch", fake)
    return fake


@pytest.fixture
def unknown(monkeypatch: pytest.MonkeyPatch) -> FakeFetch:
    fake = FakeFetch(MarkerLookup(marker=None, error="connection refused"))
    monkeypatch.setattr(cfm, "_fetch", fake)
    return fake


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    register_project(tmp_path / "cfg")
    return tmp_path / "cfg"


@pytest.fixture
def outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working directory that is in no sync tree."""
    plain = tmp_path / "elsewhere"
    plain.mkdir()
    monkeypatch.chdir(plain)
    return plain


def _project() -> ProjectConfig:
    return ProjectConfig(stack_url=STACK, token="901-test-token", project_id=PROJECT_ID)


def _metadata(value: str | None) -> list[dict[str, Any]]:
    return [
        {"id": "1", "key": "KBC.projectDescription", "value": "x"},
        {"id": "9", "key": CODE_FIRST_MARKER_KEY, "value": value},
    ]


def _run(config_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config-dir", str(config_dir), *args])


# ---------------------------------------------------------------------------
# The marker module
# ---------------------------------------------------------------------------


class TestMarkerValue:
    def test_round_trip(self) -> None:
        assert ProjectMarker.parse(MARKER.to_json()) == MARKER

    def test_unreadable_value_is_still_a_marker(self) -> None:
        marker = ProjectMarker.parse("not json")
        assert marker.valid is False and marker.repo == ""

    @pytest.mark.parametrize(
        "value",
        [
            '{"repo": "<img src=x onerror=1> @everyone", "sync_dir": "."}',
            '{"repo": "https://github.com/acme/kbc.git", "sync_dir": "."}',
            '{"repo": "github.com/acme/kbc", "sync_dir": "../../etc"}',
            '{"repo": "github.com/acme/kbc", "sync_dir": ".", "extra": "x"}',
            '{"repo": "github.com/acme/kbc", "sync_dir": ".", "enabled_by": "Ann <a@b.c>"}',
            '{"repo": "github.com/acme/kbc", "sync_dir": ".", "enabled_at": "yesterday"}',
            '{"repo": 7, "sync_dir": "."}',
            '["github.com/acme/kbc"]',
            '{"repo": "github.com/acme/kbc", "sync_dir": "' + "a" * 3000 + '"}',
        ],
    )
    def test_untrusted_values_are_never_kept(self, value: str) -> None:
        marker = ProjectMarker.parse(value)
        assert marker.valid is False
        assert marker.to_dict()["repo"] == "" and marker.to_dict()["sync_dir"] == ""
        assert marker.where() == "a marker whose value is not valid"

    def test_invalid_marker_text_never_reaches_a_message(
        self, config_dir: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        evil = ProjectMarker.parse('{"repo": "[red]@everyone<script>", "sync_dir": "."}')
        monkeypatch.setattr(cfm, "_fetch", FakeFetch(MarkerLookup(marker=evil)))
        service = MagicMock()
        service.set_config_metadata.return_value = {"key": "a", "value": "b"}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            result = _run(config_dir, "--json", *SET_METADATA)
        assert "@everyone" not in result.stdout and "script" not in result.stdout
        assert "NOT_GOVERNED" in result.stdout

    def test_lookup_finds_the_key_and_its_id(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.return_value = _metadata(MARKER.to_json())
        lookup = lookup_marker(client)
        assert lookup.known and lookup.marker == MARKER and lookup.metadata_id == "9"

    @pytest.mark.parametrize("value", [None, ""])
    def test_empty_value_is_no_marker(self, value: str | None) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.return_value = _metadata(value)
        assert lookup_marker(client) == MarkerLookup(marker=None)

    def test_failed_read_is_unknown_not_an_exception(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.side_effect = KeboolaApiError(
            message="Storage is down", status_code=503, error_code=ErrorCode.API_ERROR
        )
        lookup = lookup_marker(client)
        assert not lookup.known and lookup.marker is None
        assert "Storage is down" in (lookup.error or "")

    def test_non_list_answer_is_unknown(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.return_value = {"error": "x"}
        assert not lookup_marker(client).known

    def test_fetch_uses_the_bounded_read_and_closes_the_client(self) -> None:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.list_default_branch_metadata_once.return_value = _metadata(MARKER.to_json())
        lookup = REAL_FETCH(_project(), lambda url, token: client)
        assert lookup.marker == MARKER
        client.list_branch_metadata.assert_not_called()
        client.__exit__.assert_called_once()

    def test_fetch_with_a_client_that_cannot_be_built_is_unknown(self) -> None:
        def broken(url: str, token: str) -> Any:
            raise KeboolaApiError(
                message="session expired", status_code=401, error_code=ErrorCode.SESSION_EXPIRED
            )

        assert REAL_FETCH(_project(), broken).error == "session expired"

    @pytest.mark.parametrize(
        "url",
        [
            "https://x-access-token:ghs_secret@github.com/Acme/KBC.git\n",
            "https://github.com/acme/kbc",
            "https://github.com/acme/kbc.git?x=1#frag",
            "git@github.com:acme/kbc.git",
            "ssh://git@github.com:22/acme/kbc.git",
            "git+ssh://git@GitHub.com/acme/kbc/",
        ],
    )
    def test_remotes_of_one_repository_normalize_to_one_value(self, url: str) -> None:
        assert normalize_repo(url) == "github.com/acme/kbc"

    @pytest.mark.parametrize(
        "url", ["/tmp/origin.git", "C:/repos/kbc", "C:\\repos\\kbc", "file:///tmp/x", "", "kbc"]
    )
    def test_a_local_path_is_no_repository(self, url: str) -> None:
        assert normalize_repo(url) == ""

    def test_subgroups_are_kept(self) -> None:
        assert normalize_repo("https://gitlab.com/g/sub/kbc.git") == "gitlab.com/g/sub/kbc"


class TestBoundedClientRead:
    def test_one_attempt_and_the_short_timeout(self, httpx_mock: Any) -> None:
        httpx_mock.add_response(method="GET", status_code=503, json={"error": "down"})
        client = KeboolaClient(stack_url=STACK, token="901-test-token")
        try:
            with pytest.raises(KeboolaApiError):
                client.list_default_branch_metadata_once()
        finally:
            client.close()
        requests = httpx_mock.get_requests()
        assert len(requests) == 1  # no retry, no backoff
        assert requests[0].url.path == "/v2/storage/branch/default/metadata"
        assert requests[0].extensions["timeout"]["read"] == 5.0


class TestCache:
    def test_one_read_per_process(self, marked: FakeFetch) -> None:
        for _ in range(3):
            assert read_marker(_project(), MagicMock()).marker == MARKER
        assert marked.calls == 1

    def test_a_failed_read_is_cached_too(self, unknown: FakeFetch) -> None:
        read_marker(_project(), MagicMock())
        read_marker(_project(), MagicMock())
        assert unknown.calls == 1

    def test_a_failed_read_is_kept_only_30_seconds(
        self, unknown: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(cfm.time, "monotonic", lambda: now[0])
        read_marker(_project(), MagicMock())
        now[0] += cfm.CODE_FIRST_MARKER_FAILURE_CACHE_SECONDS + 1
        read_marker(_project(), MagicMock())
        assert unknown.calls == 2

    def test_a_good_read_outlives_the_failure_period(
        self, marked: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(cfm.time, "monotonic", lambda: now[0])
        read_marker(_project(), MagicMock())
        now[0] += cfm.CODE_FIRST_MARKER_FAILURE_CACHE_SECONDS + 1
        read_marker(_project(), MagicMock())
        assert marked.calls == 1

    def test_single_flight_one_read_for_concurrent_callers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        release = threading.Event()
        calls: list[int] = []

        def slow(project: Any, factory: Any) -> MarkerLookup:
            calls.append(1)
            release.wait(5)
            return MarkerLookup(marker=MARKER)

        monkeypatch.setattr(cfm, "_fetch", slow)
        results: list[MarkerLookup] = []
        threads = [
            threading.Thread(target=lambda: results.append(read_marker(_project(), MagicMock())))
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for _ in range(100):  # wait until the first read is in flight
            if calls:
                break
            threading.Event().wait(0.01)
        release.set()
        for thread in threads:
            thread.join(5)
        assert len(calls) == 1
        assert len(results) == 8 and all(r.marker == MARKER for r in results)

    def test_reread_after_the_cache_period(
        self, marked: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(cfm.time, "monotonic", lambda: now[0])
        read_marker(_project(), MagicMock())
        now[0] += cfm.CODE_FIRST_MARKER_CACHE_SECONDS + 1
        read_marker(_project(), MagicMock())
        assert marked.calls == 2

    def test_projects_are_cached_apart(self, marked: FakeFetch) -> None:
        read_marker(_project(), MagicMock())
        other = ProjectConfig(stack_url=STACK, token="901-other", project_id=999)
        read_marker(other, MagicMock())
        assert marked.calls == 2


class TestSetAndRemove:
    def _client(self, entries: list[dict[str, Any]]) -> MagicMock:
        client = MagicMock()
        client.list_default_branch_metadata_once.return_value = entries
        return client

    def test_writes_a_new_marker(self) -> None:
        client = self._client([])
        result = set_marker(client, MARKER)
        assert result["status"] == "written"
        key, value = client.set_branch_metadata.call_args.args[0][0]
        assert key == CODE_FIRST_MARKER_KEY and json.loads(value)["repo"] == MARKER.repo

    def test_same_tree_is_unchanged_and_keeps_enabled_at(self) -> None:
        client = self._client(_metadata(MARKER.to_json()))
        again = ProjectMarker(repo=MARKER.repo, sync_dir=MARKER.sync_dir, enabled_at="later")
        assert set_marker(client, again)["status"] == "unchanged"
        client.set_branch_metadata.assert_not_called()

    def test_another_tree_is_replaced_and_reported(self) -> None:
        client = self._client(_metadata(MARKER.to_json()))
        other = ProjectMarker(repo="github.com/acme/other", sync_dir=".")
        result = set_marker(client, other)
        assert result["status"] == "replaced"
        assert result["previous"]["repo"] == MARKER.repo

    def test_failed_write_is_reported_not_raised(self) -> None:
        client = self._client([])
        client.set_branch_metadata.side_effect = KeboolaApiError(
            message="forbidden", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )
        assert set_marker(client, MARKER) == {
            "status": "failed",
            "value": None,
            "error": "forbidden",
        }

    def test_remove_deletes_the_entry_by_id(self) -> None:
        client = self._client(_metadata(MARKER.to_json()))
        assert remove_marker(client)["status"] == "removed"
        client.delete_branch_metadata.assert_called_once_with("9", "default")

    def test_remove_without_marker_is_absent(self) -> None:
        client = self._client([])
        assert remove_marker(client)["status"] == "absent"
        client.delete_branch_metadata.assert_not_called()

    def test_remove_when_the_read_fails_deletes_nothing(self) -> None:
        client = MagicMock()
        client.list_default_branch_metadata_once.side_effect = RuntimeError("down")
        assert remove_marker(client)["status"] == "failed"
        client.delete_branch_metadata.assert_not_called()

    def test_apply_marker_describes_the_git_tree(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        git(repo, "remote", "set-url", "origin", "https://tok:secret@GitHub.com/Acme/KBC.git")
        client = self._client([])
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        result = apply_marker(lambda url, token: client, _project(), repo, True)
        assert result["status"] == "written"
        value = result["value"]
        # Normalized host/owner/repo, no credentials; nothing personal recorded.
        assert value["repo"] == "github.com/acme/kbc"
        assert value["sync_dir"] == "."
        assert value["enabled_by"] == "kbagent"
        written = client.set_branch_metadata.call_args.args[0][0][1]
        assert "secret" not in written and "Tester" not in written

    def test_apply_marker_outside_git_fails_softly(self, tmp_path: Path) -> None:
        result = apply_marker(lambda url, token: MagicMock(), _project(), tmp_path, True)
        assert result["status"] == "failed"


# ---------------------------------------------------------------------------
# A governed command outside the tree (choose_sink)
# ---------------------------------------------------------------------------


class TestChooseSinkOutsideTree:
    def _service(self, config_dir: Path, client: MagicMock) -> ConfigService:
        from keboola_agent_cli.config_store import ConfigStore

        return ConfigService(
            config_store=ConfigStore(config_dir=config_dir), client_factory=lambda u, t: client
        )

    def _choose(self, service: ConfigService, client: Any, **kwargs: Any) -> Any:
        options: dict[str, Any] = {"command": "config update", "start": None}
        options.update(kwargs)
        branch_id = options.pop("branch_id", None)
        with cli_invocation():
            return choose_sink(service, "demo", client, branch_id, **options)

    def test_marked_production_write_is_refused(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:
            self._choose(self._service(config_dir, client), client)
        assert exc.value.error_code == ErrorCode.CODE_FIRST_PROJECT
        assert MARKER.repo in exc.value.message and "--direct" in exc.value.message
        assert exc.value.details["marker"]["sync_dir"] == "keboola"

    def test_direct_with_reason_writes_and_logs_nothing_here(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        choice = self._choose(self._service(config_dir, client), client, direct_reason="incident")
        assert choice.sink is client
        choice.close()
        assert not (outside / ".keboola").exists()
        annotated = choice.annotate({})
        assert annotated["break_glass"]["log"] is None
        assert annotated["break_glass"]["repo"] == MARKER.where()

    def test_dry_run_never_reads_the_marker(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        choice = self._choose(self._service(config_dir, client), client, dry_run=True)
        assert choice.sink is client and marked.calls == 0

    def test_unreadable_marker_fails_open_with_a_warning_key(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        client = MagicMock()
        choice = self._choose(self._service(config_dir, client), client)
        assert choice.sink is client
        assert choice.annotate({})["code_first_marker_unknown"] == "connection refused"

    def test_unmarked_project_writes_as_before(
        self, config_dir: Path, outside: Path, unmarked: FakeFetch
    ) -> None:
        client = MagicMock()
        choice = self._choose(self._service(config_dir, client), client)
        assert choice.sink is client and choice.annotate({}) == {}

    def test_dev_branch_write_is_not_refused_but_not_governed(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}, {"id": 7}]
        choice = self._choose(self._service(config_dir, client), client, branch_id=7)
        assert choice.annotate({})["not_governed"]["branch_id"] == 7

    def test_default_branch_id_counts_as_production(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        with pytest.raises(KeboolaApiError):
            self._choose(self._service(config_dir, client), client, branch_id=1)

    def test_inside_the_tree_of_the_project_the_marker_is_not_read(
        self, tmp_path: Path, config_dir: Path, marked: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        monkeypatch.chdir(repo)
        client = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:  # the tree's own rule: no open change
            self._choose(self._service(config_dir, client), client)
        assert exc.value.error_code == ErrorCode.USAGE_ERROR
        assert marked.calls == 0

    def test_non_gitops_tree_of_a_marked_project_is_outside(
        self, tmp_path: Path, config_dir: Path, marked: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(make_repo(tmp_path, gitops=False))
        client = MagicMock()
        with pytest.raises(KeboolaApiError) as exc:
            self._choose(self._service(config_dir, client), client)
        assert exc.value.error_code == ErrorCode.CODE_FIRST_PROJECT

    def test_sdk_or_direct_service_call_is_not_checked(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        choice = choose_sink(
            self._service(config_dir, client), "demo", client, None, command="config update"
        )
        assert choice.sink is client and marked.calls == 0


# ---------------------------------------------------------------------------
# The CLI end to end
# ---------------------------------------------------------------------------


def _config_service(client: MagicMock) -> Any:
    def build(config_store: Any) -> ConfigService:
        return ConfigService(config_store=config_store, client_factory=lambda url, token: client)

    return patch("keboola_agent_cli.cli.ConfigService", side_effect=build)


def _write_client() -> MagicMock:
    client = MagicMock()
    client.update_config.return_value = {"id": "555", "name": "X", "version": 3}
    return client


CONFIG_UPDATE = (
    "config", "update", "--project", "demo", "--component-id", "keboola.flow",
    "--config-id", "555", "--name", "X",
)  # fmt: skip
SET_METADATA = (
    "config", "set-metadata", "--project", "demo", "--component-id", "keboola.flow",
    "--config-id", "555", "--key", "a", "--value", "b",
)  # fmt: skip


class TestCli:
    def test_governed_command_outside_the_tree_is_refused(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = _write_client()
        with _config_service(client):
            result = _run(config_dir, "--json", *CONFIG_UPDATE)
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "CODE_FIRST_PROJECT"
        assert MARKER.repo in error["message"]
        # #1065 E2E O5: the envelope names the project, like the REST error body.
        assert error["project"] == "demo"
        client.update_config.assert_not_called()

    def test_direct_reason_outside_the_tree_writes_with_break_glass(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = _write_client()
        with _config_service(client):
            result = _run(
                config_dir, "--json", *CONFIG_UPDATE, "--direct", "--reason", "incident 7"
            )
        assert result.exit_code == 0, result.output
        client.update_config.assert_called_once()
        codes = [w["code"] for w in json.loads(result.stdout).get("warnings", [])]
        assert "BREAK_GLASS_WRITE" in codes

    def test_unknown_marker_writes_and_says_so(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        client = _write_client()
        with _config_service(client):
            result = _run(config_dir, "--json", *CONFIG_UPDATE)
        assert result.exit_code == 0, result.output
        client.update_config.assert_called_once()
        codes = [w["code"] for w in json.loads(result.stdout).get("warnings", [])]
        assert codes.count("CODE_FIRST_MARKER_UNKNOWN") == 1

    def test_other_write_outside_the_tree_warns_once_per_process(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        service = MagicMock()
        service.set_config_metadata.return_value = {"key": "a", "value": "b"}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            results = [_run(config_dir, "--json", *SET_METADATA) for _ in range(3)]
        for result in results:
            assert result.exit_code == 0, result.output
            warnings = json.loads(result.stdout).get("warnings") or []
            governed = [w for w in warnings if w["code"] == "NOT_GOVERNED"]
            assert len(governed) == 1
            assert governed[0]["repo"] == MARKER.repo
        assert marked.calls == 1

    def test_write_without_project_uses_the_active_project(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        service = MagicMock()
        service.set_config_metadata.return_value = {"key": "a", "value": "b"}
        args = [a for a in SET_METADATA if a not in ("--project", "demo")]
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            result = _run(config_dir, "--json", *args)
        warnings = json.loads(result.stdout).get("warnings") or []
        governed = [w for w in warnings if w["code"] == "NOT_GOVERNED"]
        assert [w["project"] for w in governed] == ["demo"]

    def test_clone_into_a_marked_target_project_warns_for_it(
        self, config_dir: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        register_project(config_dir, alias="other", project_id=999)

        def by_project(project: Any, factory: Any) -> MarkerLookup:
            marked = project.project_id == 999
            return MarkerLookup(marker=MARKER if marked else None)

        monkeypatch.setattr(cfm, "_fetch", by_project)
        service = MagicMock()
        service.clone_config.return_value = {"status": "created"}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            result = _run(
                config_dir, "--json", "config", "clone", "--project", "demo",
                "--component-id", "keboola.flow", "--config-id", "555", "--name", "Copy",
                "--target-project", "other",
            )  # fmt: skip
        warnings = [
            w
            for w in json.loads(result.stdout).get("warnings") or []
            if w["code"] == "NOT_GOVERNED"
        ]
        assert [w["project"] for w in warnings] == ["other"]

    def test_failed_marker_read_never_blocks_a_write(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        service = MagicMock()
        service.set_config_metadata.return_value = {"key": "a", "value": "b"}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            result = _run(config_dir, "--json", *SET_METADATA)
        assert result.exit_code == 0, result.output
        assert "NOT_GOVERNED" not in result.stdout
        service.set_config_metadata.assert_called_once()

    def test_reads_never_read_the_marker(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        service = MagicMock()
        service.list_configs.return_value = {"configs": [], "errors": []}
        with patch("keboola_agent_cli.cli.ConfigService", return_value=service):
            _run(config_dir, "--json", "config", "list", "--project", "demo")
        assert unknown.calls == 0

    def test_exempt_commands_never_read_the_marker(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        # `job run` starts a job; it changes no configuration a PR could review.
        service = MagicMock()
        service.run_job.return_value = {"id": "1", "status": "created"}
        with patch("keboola_agent_cli.cli.JobService", return_value=service):
            _run(
                config_dir, "--json", "job", "run", "--project", "demo",
                "--component-id", "keboola.flow", "--config-id", "555",
            )  # fmt: skip
        assert marked.calls == 0


# ---------------------------------------------------------------------------
# sync init --gitops / --no-gitops and sync gitops-status
# ---------------------------------------------------------------------------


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


class TestSyncInit:
    def test_gitops_writes_the_marker(self, tmp_path: Path, config_dir: Path) -> None:
        repo = make_repo(tmp_path, gitops=False)
        client = _sync_client([])
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing", "--gitops",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["marker"]["status"] == "written"
        assert load_manifest(repo).gitops is True
        client.set_branch_metadata.assert_called_once()

    def test_no_gitops_turns_it_off_and_removes_the_marker(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        repo = make_repo(tmp_path)
        client = _sync_client(_metadata(MARKER.to_json()))
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing", "--no-gitops",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["marker"]["status"] == "removed"
        assert load_manifest(repo).gitops is False
        assert load_manifest(repo).git_branching.enabled is True
        client.delete_branch_metadata.assert_called_once_with("9", "default")

    def test_without_the_flag_the_marker_is_untouched(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        repo = make_repo(tmp_path)
        client = _sync_client(_metadata(MARKER.to_json()))
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert "marker" not in json.loads(result.stdout)["data"]
        assert load_manifest(repo).gitops is True
        client.set_branch_metadata.assert_not_called()
        client.delete_branch_metadata.assert_not_called()

    def test_failed_marker_write_is_a_warning_not_a_failure(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        repo = make_repo(tmp_path, gitops=False)
        client = _sync_client([])
        client.set_branch_metadata.side_effect = KeboolaApiError(
            message="forbidden", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "init", "--project", "demo", "--directory",
                str(repo), "--adopt-existing", "--gitops",
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["data"]["marker"]["status"] == "failed"
        assert "CODE_FIRST_MARKER_NOT_WRITTEN" in [w["code"] for w in payload["warnings"]]
        assert load_manifest(repo).gitops is True

    def test_no_gitops_is_blocked_by_deny_destructive(
        self, tmp_path: Path, config_dir: Path
    ) -> None:
        repo = make_repo(tmp_path)
        client = _sync_client(_metadata(MARKER.to_json()))
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "--deny-destructive", "sync", "init", "--project",
                "demo", "--directory", str(repo), "--adopt-existing", "--no-gitops",
            )  # fmt: skip
        assert result.exit_code == 6, result.output
        client.delete_branch_metadata.assert_not_called()
        assert load_manifest(repo).gitops is True

    def test_permission_classes(self) -> None:
        assert OPERATION_REGISTRY["sync.gitops-status"] == "read"
        assert FLAG_ESCALATIONS["sync.init --gitops"] == "write"
        assert FLAG_ESCALATIONS["sync.init --no-gitops"] == "destructive"


class TestGitopsStatus:
    def test_marked_project_and_matching_tree(self, tmp_path: Path, config_dir: Path) -> None:
        repo = make_repo(tmp_path)
        git(repo, "remote", "set-url", "origin", "git@github.com:acme/kbc.git")
        # Stored from the HTTPS form; the SSH remote of this clone still matches.
        here = ProjectMarker(repo="github.com/acme/kbc", sync_dir=".")
        client = _sync_client(_metadata(here.to_json()))
        with _sync_service(client):
            result = _run(
                config_dir, "--json", "sync", "gitops-status", "--project", "demo",
                "--directory", str(repo),
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["code_first"] is True
        assert data["tree"]["gitops"] is True
        assert data["tree"]["matches_marker"] is True

    def test_unmarked_project(self, tmp_path: Path, config_dir: Path, outside: Path) -> None:
        client = _sync_client([])
        with _sync_service(client):
            result = _run(config_dir, "sync", "gitops-status", "--project", "demo")
        assert result.exit_code == 0, result.output
        assert "is not code first" in result.stdout

    def test_read_failure_is_an_error(self, config_dir: Path, outside: Path) -> None:
        client = _sync_client([])
        client.list_branch_metadata.side_effect = KeboolaApiError(
            message="down", status_code=503, error_code=ErrorCode.API_ERROR
        )
        with _sync_service(client):
            result = _run(config_dir, "--json", "sync", "gitops-status", "--project", "demo")
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"]["code"] == "API_ERROR"


# ---------------------------------------------------------------------------
# kbagent serve
# ---------------------------------------------------------------------------

if importlib.util.find_spec("fastapi") is not None:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.server import create_app
    from keboola_agent_cli.server.response_meta import WARNINGS_HEADER

AUTH = {"Authorization": "Bearer test-token"}


def _serve(config_dir: Path, client: MagicMock) -> Any:
    application = create_app(config_dir=str(config_dir), auth_token="test-token")
    for service in vars(application.state.registry).values():
        for name in list(getattr(service, "__dict__", {})):
            if name.endswith("client_factory"):
                setattr(service, name, lambda *_a, **_k: client)
    return application


def _send(application: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    with TestClient(application, raise_server_exceptions=False) as http:
        return http.request(method, path, headers=AUTH, **kwargs)


@pytest.mark.skipif(importlib.util.find_spec("fastapi") is None, reason="needs the server extra")
class TestServe:
    def test_governed_route_answers_409(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = _write_client()
        res = _send(
            _serve(config_dir, client), "PATCH", "/configs/demo/keboola.flow/555",
            json={"name": "X"},
        )  # fmt: skip
        assert res.status_code == 409, res.text
        assert res.json()["error"]["code"] == "CODE_FIRST_PROJECT"
        client.update_config.assert_not_called()

    def test_governed_route_ignores_the_server_working_directory(
        self, tmp_path: Path, config_dir: Path, marked: FakeFetch, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Even a server started inside the code-first tree never writes its files.
        monkeypatch.chdir(make_repo(tmp_path))
        client = _write_client()
        res = _send(
            _serve(config_dir, client), "PATCH", "/configs/demo/keboola.flow/555",
            json={"name": "X"},
        )  # fmt: skip
        assert res.status_code == 409
        assert (tmp_path / "repo" / FLOW_DIR / "_config.yml").read_text("utf-8").count("My flow")

    def test_unmarked_project_route_writes(
        self, config_dir: Path, outside: Path, unmarked: FakeFetch
    ) -> None:
        client = _write_client()
        res = _send(
            _serve(config_dir, client), "PATCH", "/configs/demo/keboola.flow/555",
            json={"name": "X"},
        )  # fmt: skip
        assert res.status_code == 200, res.text
        client.update_config.assert_called_once()

    def test_unknown_marker_never_blocks_a_route(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        client = _write_client()
        application = _serve(config_dir, client)
        for _ in range(2):
            res = _send(application, "PATCH", "/configs/demo/keboola.flow/555", json={"name": "X"})
            assert res.status_code == 200, res.text
        assert unknown.calls == 1  # cached: one bounded attempt, not one per request

    def test_other_write_route_gets_a_warning_header(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        client.set_config_metadata.return_value = [{"key": "a", "value": "b"}]
        client.list_dev_branches.return_value = [{"id": 1, "isDefault": True}]
        res = _send(
            _serve(config_dir, client), "PUT", "/configs/demo/keboola.flow/555/metadata/a",
            json={"value": "b"},
        )  # fmt: skip
        assert res.status_code == 200, res.text
        warnings = json.loads(res.headers.get(WARNINGS_HEADER, "[]"))
        assert [w["code"] for w in warnings].count("NOT_GOVERNED") == 1

    def test_unknown_marker_on_a_governed_route_says_so(
        self, config_dir: Path, outside: Path, unknown: FakeFetch
    ) -> None:
        client = _write_client()
        res = _send(
            _serve(config_dir, client), "PATCH", "/configs/demo/keboola.flow/555",
            json={"name": "X"},
        )  # fmt: skip
        assert res.status_code == 200, res.text
        codes = [w["code"] for w in json.loads(res.headers.get(WARNINGS_HEADER, "[]"))]
        assert codes.count("CODE_FIRST_MARKER_UNKNOWN") == 1

    def test_project_in_the_json_body_is_checked(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        res = _send(
            _serve(config_dir, MagicMock()), "POST", "/components/keboola.ex-http/actions/test",
            json={"project": "demo", "config_data": {}},
        )  # fmt: skip
        warnings = json.loads(res.headers.get(WARNINGS_HEADER, "[]"))
        assert [w["project"] for w in warnings if w["code"] == "NOT_GOVERNED"] == ["demo"]

    def test_clone_target_project_in_the_body_is_checked(
        self, config_dir: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        register_project(config_dir, alias="other", project_id=999)

        def by_project(project: Any, factory: Any) -> MarkerLookup:
            return MarkerLookup(marker=MARKER if project.project_id == 999 else None)

        monkeypatch.setattr(cfm, "_fetch", by_project)
        client = MagicMock()
        client.get_config_detail.return_value = {
            "id": "555", "name": "f", "configuration": {}, "rows": [],
        }  # fmt: skip
        client.create_config.return_value = {"id": "9", "name": "Copy", "version": 1}
        application = _serve(config_dir, client)
        res = _send(
            application, "POST", "/configs/demo/keboola.flow/555/clone",
            json={"name": "Copy", "target_project": "other"},
        )  # fmt: skip
        assert res.status_code == 200, res.text
        warnings = json.loads(res.headers.get(WARNINGS_HEADER, "[]"))
        assert [w["project"] for w in warnings if w["code"] == "NOT_GOVERNED"] == ["other"]
        # A dry run in the body writes nothing: no warning.
        res = _send(
            application, "POST", "/configs/demo/keboola.flow/555/clone",
            json={"name": "Copy", "target_project": "other", "dry_run": True},
        )  # fmt: skip
        assert res.status_code == 200, res.text
        assert "NOT_GOVERNED" not in res.headers.get(WARNINGS_HEADER, "")

    def test_route_without_a_project_uses_the_active_project(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        res = _send(_serve(config_dir, MagicMock()), "POST", "/workspaces/gc")
        warnings = json.loads(res.headers.get(WARNINGS_HEADER, "[]"))
        assert [w["project"] for w in warnings if w["code"] == "NOT_GOVERNED"] == ["demo"]

    def test_read_route_never_reads_the_marker(
        self, config_dir: Path, outside: Path, marked: FakeFetch
    ) -> None:
        client = MagicMock()
        client.get_config_detail.return_value = {"id": "555", "name": "x", "configuration": {}}
        _send(_serve(config_dir, client), "GET", "/configs/demo/keboola.flow/555")
        assert marked.calls == 0
