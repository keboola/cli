"""Read-only snapshots in sync (#1065): ``syncSnapshots``, ``snapshots/*.json``.

With the manifest key ``syncSnapshots`` a ``sync pull`` writes table triggers,
notification subscriptions and Storage tokens under ``snapshots/``. The files must
be byte-stable (no churn between pulls), carry no secret, and never be applied
by push. Every API call goes to a ``MagicMock(spec=KeboolaClient)``.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from helpers import setup_single_project, setup_two_projects
from keboola_agent_cli.cli import app
from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.services._sync_snapshots import (
    SNAPSHOT_SKIPPED,
    render_snapshot,
    shape_token,
    webhook_fingerprint,
)
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

BRANCH_ID = 12345
SECRET_TOKEN_VALUE = "258-1234-SECRETsecretSECRETsecretSECRET"
WEBHOOK_URL = "https://hooks.example.com:8443/services/T000/B000/XyZsecretPathPart?token=qsecret"

VERIFY_TOKEN = TokenVerifyResponse(
    token_id="tok-001",
    token_description="kbagent-cli",
    project_id=258,
    project_name="Production",
    owner_name="My Org",
)

# Shapes taken from the Storage API (GET /v2/storage/triggers, /tokens) and the
# Notification Service swagger (GET /project-subscriptions).
TRIGGERS: list[dict[str, Any]] = [
    {
        "id": "102",
        "runWithTokenId": 5001,
        "component": "keboola.flow",
        "configurationId": "987",
        "coolDownPeriodMinutes": 30,
        "lastRun": "2026-11-30T10:00:00+0100",
        "creatorToken": {"id": 5000, "description": "petr@example.com"},
        "tables": [{"tableId": "in.c-main.orders"}, {"tableId": "in.c-main.customers"}],
    },
    {
        "id": "9",
        "runWithTokenId": 5001,
        "component": "orchestration",
        "configurationId": "12",
        "coolDownPeriodMinutes": 5,
        "lastRun": None,
        "creatorToken": {"id": 5000, "description": "petr@example.com"},
        "tables": [{"tableId": "in.c-main.events"}],
    },
]
SUBSCRIPTIONS: list[dict[str, Any]] = [
    {
        "id": "77",
        "event": "job-failed",
        "filters": [
            {"field": "job.configuration.id", "value": "987"},
            {"field": "branch.id", "value": "12345"},
            {"field": "job.component.id", "value": "keboola.flow"},
        ],
        "recipient": {"channel": "webhook", "url": WEBHOOK_URL},
    },
    {
        "id": "5",
        "event": "job-succeeded",
        "filters": [],
        "recipient": {"channel": "email", "address": "ops@example.com"},
        "expiresAt": "2027-01-01T00:00:00+00:00",
    },
]
TOKENS: list[dict[str, Any]] = [
    {
        "id": "5001",
        "token": SECRET_TOKEN_VALUE,
        "description": "flow runner",
        "created": "2026-01-01T00:00:00+0100",
        "refreshed": "2026-06-01T00:00:00+0100",
        "expires": None,
        "isExpired": False,
        "isMasterToken": False,
        "canManageBuckets": False,
        "canManageTokens": False,
        "canReadAllFileUploads": True,
        "bucketPermissions": {"out.c-main": "write", "in.c-main": "read"},
        "componentAccess": ["keboola.flow", "keboola.ex-http"],
        "uri": "https://connection.keboola.com/v2/storage/tokens/5001",
        "lastUsed": "2026-12-01T08:00:00+0100",
        "creatorToken": {"id": 5000, "description": "petr@example.com"},
    },
    {
        "id": "5000",
        "description": "petr@example.com",
        "created": "2025-01-01T00:00:00+0100",
        "refreshed": "2025-01-01T00:00:00+0100",
        "expires": None,
        "isExpired": False,
        "isMasterToken": True,
        "canManageBuckets": True,
        "canManageTokens": True,
        "canReadAllFileUploads": True,
        "bucketPermissions": {},
    },
]


def _client() -> MagicMock:
    client = MagicMock(spec=KeboolaClient)
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    client.verify_token.return_value = VERIFY_TOKEN
    client.list_dev_branches.return_value = [{"id": BRANCH_ID, "name": "Main", "isDefault": True}]
    client.list_components_with_configs.return_value = []
    client.list_triggers.return_value = copy.deepcopy(TRIGGERS)
    client.list_project_subscriptions.return_value = copy.deepcopy(SUBSCRIPTIONS)
    # GET /v2/storage/tokens/verify of the acting token: a master token.
    client.get_project_info.return_value = {
        "id": "5000",
        "isMasterToken": True,
        "canManageTokens": True,
    }
    client.list_tokens_payload.return_value = copy.deepcopy(TOKENS)
    return client


def _svc(store: Any, client: MagicMock) -> SyncService:
    return SyncService(config_store=store, client_factory=lambda url, token: client)


def _init(tmp_config_dir: Path, root: Path, *, sync_snapshots: bool) -> Any:
    store = setup_single_project(tmp_config_dir)
    _svc(store, _client()).init_sync(alias="prod", project_root=root, sync_snapshots=sync_snapshots)
    return store


def _pull(store: Any, root: Path, client: MagicMock, **kwargs: Any) -> dict[str, Any]:
    return _svc(store, client).pull(
        alias="prod", project_root=root, no_storage=True, no_jobs=True, **kwargs
    )


def _snapshot(root: Path, name: str) -> dict[str, Any]:
    return json.loads((root / "snapshots" / name).read_text(encoding="utf-8"))


class TestManifestKey:
    def test_key_written_only_when_on(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        off, on = tmp_path / "off", tmp_path / "on"
        off.mkdir()
        on.mkdir()
        _init(tmp_config_dir, off, sync_snapshots=False)
        store = setup_single_project(tmp_path / "cfg2")
        result = _svc(store, _client()).init_sync(
            alias="prod", project_root=on, sync_snapshots=True
        )

        assert result["sync_snapshots"] is True
        assert "syncSnapshots" not in json.loads((off / ".keboola" / "manifest.json").read_text())
        assert json.loads((on / ".keboola" / "manifest.json").read_text())["syncSnapshots"] is True

    def test_adopt_existing_on_keep_off(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """Spec A7: --with-snapshots turns the key on, --no-with-snapshots off, omitted keeps it."""
        root = tmp_path / "project"
        root.mkdir()
        store = _init(tmp_config_dir, root, sync_snapshots=False)

        result = _svc(store, _client()).init_sync(
            alias="prod", project_root=root, adopt_existing=True, sync_snapshots=True
        )
        assert result["status"] == "adopted"
        assert load_manifest(root).sync_snapshots is True

        _svc(store, _client()).init_sync(alias="prod", project_root=root, adopt_existing=True)
        assert load_manifest(root).sync_snapshots is True

        result = _svc(store, _client()).init_sync(
            alias="prod", project_root=root, adopt_existing=True, sync_snapshots=False
        )
        assert result["sync_snapshots"] is False
        assert load_manifest(root).sync_snapshots is False
        manifest_file = root / ".keboola" / "manifest.json"
        assert "syncSnapshots" not in json.loads(manifest_file.read_text())

    def test_adopt_can_turn_workspaces_off(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = setup_single_project(tmp_config_dir)
        _svc(store, _client()).init_sync(alias="prod", project_root=root, sync_workspaces=True)

        _svc(store, _client()).init_sync(alias="prod", project_root=root, adopt_existing=True)
        assert load_manifest(root).sync_workspaces is True
        _svc(store, _client()).init_sync(
            alias="prod", project_root=root, adopt_existing=True, sync_workspaces=False
        )
        assert load_manifest(root).sync_workspaces is False


class TestPull:
    def test_off_by_default_nothing_fetched_or_written(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=False)
        client = _client()

        result = _pull(store, tmp_path, client)

        assert not (tmp_path / "snapshots").exists()
        assert "snapshots" not in result
        assert "snapshot_warnings" not in result
        client.list_triggers.assert_not_called()
        client.list_project_subscriptions.assert_not_called()
        client.list_tokens_payload.assert_not_called()

    def test_writes_three_snapshots(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)

        result = _pull(store, tmp_path, _client())

        assert sorted(result["snapshots"]["written"]) == [
            "snapshots/notifications.json",
            "snapshots/table-triggers.json",
            "snapshots/tokens.json",
        ]
        triggers = _snapshot(tmp_path, "table-triggers.json")
        assert triggers["governed"] is False
        assert triggers["production_only"] is True
        assert "Production only" in triggers["note"]
        assert [t["id"] for t in triggers["items"]] == ["9", "102"]  # numeric order
        assert triggers["items"][1]["tables"] == ["in.c-main.customers", "in.c-main.orders"]
        assert all("lastRun" not in t for t in triggers["items"])

    def test_token_secret_and_volatile_fields_stripped(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())

        raw = (tmp_path / "snapshots" / "tokens.json").read_text(encoding="utf-8")
        assert SECRET_TOKEN_VALUE not in raw
        tokens = json.loads(raw)["items"]
        assert [t["id"] for t in tokens] == ["5000", "5001"]
        runner = tokens[1]
        assert "token" not in runner
        assert "lastUsed" not in runner and "isExpired" not in runner and "uri" not in runner
        assert runner["bucketPermissions"] == {"in.c-main": "read", "out.c-main": "write"}
        assert runner["componentAccess"] == ["keboola.ex-http", "keboola.flow"]
        assert runner["canReadAllFileUploads"] is True

    def test_webhook_url_replaced_by_fingerprint_email_kept(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())

        raw = (tmp_path / "snapshots" / "notifications.json").read_text(encoding="utf-8")
        assert "XyZsecretPathPart" not in raw and "qsecret" not in raw
        subs = json.loads(raw)["items"]
        assert [s["id"] for s in subs] == ["5", "77"]
        assert subs[0]["recipient"] == {"channel": "email", "address": "ops@example.com"}
        webhook = subs[1]["recipient"]
        assert webhook["url_scheme"] == "https"
        assert webhook["url_host"] == "hooks.example.com:8443"
        assert webhook["url_sha256"] == hashlib.sha256(WEBHOOK_URL.encode()).hexdigest()[:12]
        assert [f["field"] for f in subs[1]["filters"]] == [
            "branch.id",
            "job.component.id",
            "job.configuration.id",
        ]

    def test_second_pull_byte_identical_despite_volatile_changes(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())
        before = {p.name: p.read_bytes() for p in (tmp_path / "snapshots").iterdir()}

        client = _client()
        # Another order, a trigger that fired, a token that was used.
        client.list_triggers.return_value = list(reversed(copy.deepcopy(TRIGGERS)))
        client.list_triggers.return_value[0]["lastRun"] = "2026-12-02T09:00:00+0100"
        client.list_tokens_payload.return_value = list(reversed(copy.deepcopy(TOKENS)))
        client.list_tokens_payload.return_value[1]["lastUsed"] = "2026-12-02T09:00:00+0100"
        client.list_project_subscriptions.return_value = list(
            reversed(copy.deepcopy(SUBSCRIPTIONS))
        )
        result = _pull(store, tmp_path, client)

        after = {p.name: p.read_bytes() for p in (tmp_path / "snapshots").iterdir()}
        assert after == before
        assert result["snapshots"]["written"] == []
        assert len(result["snapshots"]["unchanged"]) == 3

    def test_real_change_rewrites_the_file(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())

        client = _client()
        client.list_tokens_payload.return_value[0]["canManageTokens"] = True
        result = _pull(store, tmp_path, client)

        assert result["snapshots"]["written"] == ["snapshots/tokens.json"]
        assert _snapshot(tmp_path, "tokens.json")["items"][1]["canManageTokens"] is True

    def test_api_error_on_tokens_is_a_warning_and_keeps_the_old_file(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())
        old_tokens = (tmp_path / "snapshots" / "tokens.json").read_bytes()

        client = _client()
        client.list_tokens_payload.side_effect = KeboolaApiError(
            "You don't have access to the resource.", 403, ErrorCode.ACCESS_DENIED
        )
        client.list_triggers.return_value = []
        result = _pull(store, tmp_path, client)

        assert result["status"] == "pulled"
        [warning] = result["snapshot_warnings"]
        assert warning["code"] == SNAPSHOT_SKIPPED
        assert warning["file"] == "snapshots/tokens.json"
        assert warning["error_code"] == ErrorCode.ACCESS_DENIED
        assert "access" in warning["reason"]
        assert result["snapshots"]["skipped"] == ["snapshots/tokens.json"]
        assert (tmp_path / "snapshots" / "tokens.json").read_bytes() == old_tokens
        assert _snapshot(tmp_path, "table-triggers.json")["items"] == []

    def test_no_snapshots_skips_for_one_run(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()

        result = _pull(store, tmp_path, client, no_snapshots=True)

        assert "snapshots" not in result
        assert not (tmp_path / "snapshots").exists()
        client.list_tokens_payload.assert_not_called()
        assert load_manifest(tmp_path).sync_snapshots is True

    def test_dry_run_fetches_and_writes_nothing(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()

        _pull(store, tmp_path, client, dry_run=True)

        assert not (tmp_path / "snapshots").exists()
        client.list_triggers.assert_not_called()


class TestPartialTokenListing:
    """A token without canManageTokens gets 200 with only itself, not 403 (live-tested)."""

    def test_scoped_token_skips_tokens_json_and_keeps_the_old_file(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())
        old_tokens = (tmp_path / "snapshots" / "tokens.json").read_bytes()

        client = _client()
        client.get_project_info.return_value = {
            "id": "5001",
            "isMasterToken": False,
            "canManageTokens": False,
        }
        # What the Storage API really answers to such a token: 200, itself only.
        client.list_tokens_payload.return_value = [copy.deepcopy(TOKENS[0])]
        result = _pull(store, tmp_path, client)

        [warning] = result["snapshot_warnings"]
        assert warning["code"] == SNAPSHOT_SKIPPED
        assert warning["file"] == "snapshots/tokens.json"
        assert warning["error_code"] == ErrorCode.ACCESS_DENIED
        assert "canManageTokens" in warning["reason"]
        assert (tmp_path / "snapshots" / "tokens.json").read_bytes() == old_tokens
        client.list_tokens_payload.assert_not_called()

    def test_listing_of_only_the_caller_without_grant_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Second guard: the verify call says it may list, the listing says otherwise."""
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()
        client.get_project_info.return_value = {"id": "5001", "canManageTokens": True}
        client.list_tokens_payload.return_value = [copy.deepcopy(TOKENS[0])]

        result = _pull(store, tmp_path, client)

        assert [w["file"] for w in result["snapshot_warnings"]] == ["snapshots/tokens.json"]
        assert not (tmp_path / "snapshots" / "tokens.json").exists()

    def test_one_token_project_with_a_master_token_is_written(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()
        client.list_tokens_payload.return_value = [copy.deepcopy(TOKENS[1])]

        result = _pull(store, tmp_path, client)

        assert "snapshot_warnings" not in result
        assert [t["id"] for t in _snapshot(tmp_path, "tokens.json")["items"]] == ["5000"]


class TestNonListPayload:
    """A payload that is not a list never empties a snapshot (live-tested)."""

    @pytest.mark.parametrize("payload", [{"items": [1]}, {"data": []}, None])
    @pytest.mark.parametrize(
        ("method", "file"),
        [
            ("list_triggers", "snapshots/table-triggers.json"),
            ("list_project_subscriptions", "snapshots/notifications.json"),
            ("list_tokens_payload", "snapshots/tokens.json"),
        ],
    )
    def test_warning_and_old_file_kept(
        self, tmp_config_dir: Path, tmp_path: Path, payload: Any, method: str, file: str
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())
        old = (tmp_path / file).read_bytes()

        client = _client()
        getattr(client, method).return_value = payload
        result = _pull(store, tmp_path, client)

        [warning] = result["snapshot_warnings"]
        assert warning["file"] == file
        assert warning["error_code"] == ErrorCode.INVALID_FORMAT
        assert "expected a list" in warning["reason"]
        assert (tmp_path / file).read_bytes() == old


class TestNotViaPr:
    def test_status_and_diff_list_snapshots(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())

        status = _svc(store, _client()).status(project_root=tmp_path)
        diff = _svc(store, _client()).diff(alias="prod", project_root=tmp_path)

        paths = [item["path"] for item in status["not_via_pr"]]
        assert paths == [
            "snapshots/table-triggers.json",
            "snapshots/notifications.json",
            "snapshots/tokens.json",
        ]
        assert {item["status"] for item in status["not_via_pr"]} == {"read_only_snapshot"}
        assert diff["not_via_pr"] == status["not_via_pr"]
        assert diff["summary"]["not_via_pr"] == 3
        # Nothing for push to do: the snapshots are not configurations.
        assert diff["changes"] == []
        assert diff["summary"]["added"] == 0

    def test_absent_without_snapshot_files(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=False)
        _pull(store, tmp_path, _client())

        status = _svc(store, _client()).status(project_root=tmp_path)
        diff = _svc(store, _client()).diff(alias="prod", project_root=tmp_path)

        assert "not_via_pr" not in status
        assert "not_via_pr" not in diff
        assert "not_via_pr" not in diff["summary"]

    def test_not_listed_once_sync_snapshots_is_off(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Files left from an earlier opt-in are not reported after the key is removed."""
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())
        manifest = load_manifest(tmp_path)
        manifest.sync_snapshots = False
        save_manifest(tmp_path, manifest)

        status = _svc(store, _client()).status(project_root=tmp_path)
        diff = _svc(store, _client()).diff(alias="prod", project_root=tmp_path)

        assert (tmp_path / "snapshots" / "tokens.json").is_file()
        assert "not_via_pr" not in status
        assert "not_via_pr" not in diff
        assert "not_via_pr" not in diff["summary"]


class TestSourceFailures:
    """Any failure of one source skips that file only (review NB-3)."""

    @pytest.mark.parametrize(
        ("method", "exc", "error_code", "file"),
        [
            (
                "list_project_subscriptions",
                ConfigError("Notification service is not available on this stack."),
                ErrorCode.CONFIG_ERROR,
                "snapshots/notifications.json",
            ),
            (
                "list_triggers",
                httpx.ConnectError("connection refused"),
                ErrorCode.CONNECTION_ERROR,
                "snapshots/table-triggers.json",
            ),
            (
                "list_tokens_payload",
                KeyError("tokens"),
                ErrorCode.UNKNOWN_ERROR,
                "snapshots/tokens.json",
            ),
            (
                "list_tokens_payload",
                TypeError("'NoneType' object is not subscriptable"),
                ErrorCode.UNKNOWN_ERROR,
                "snapshots/tokens.json",
            ),
        ],
    )
    def test_failure_is_a_warning_and_the_pull_continues(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        method: str,
        exc: Exception,
        error_code: ErrorCode,
        file: str,
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()
        getattr(client, method).side_effect = exc

        result = _pull(store, tmp_path, client)

        assert result["status"] == "pulled"
        [warning] = result["snapshot_warnings"]
        assert warning["code"] == SNAPSHOT_SKIPPED
        assert warning["file"] == file
        assert warning["error_code"] == error_code
        assert warning["reason"]
        assert result["snapshots"]["skipped"] == [file]
        assert not (tmp_path / file).exists()
        assert len(result["snapshots"]["written"]) == 2

    def test_a_shape_error_while_rendering_is_a_warning(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A payload that breaks the shaping (not the request) is skipped too."""
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()
        with patch(
            "keboola_agent_cli.services._sync_snapshots.render_snapshot",
            side_effect=TypeError("bad payload"),
        ):
            result = _pull(store, tmp_path, client)

        assert result["status"] == "pulled"
        assert {w["file"] for w in result["snapshot_warnings"]} == {
            "snapshots/table-triggers.json",
            "snapshots/notifications.json",
            "snapshots/tokens.json",
        }
        assert {w["error_code"] for w in result["snapshot_warnings"]} == {ErrorCode.UNKNOWN_ERROR}


class TestShaping:
    def test_fingerprint_drops_userinfo_and_handles_bad_port(self) -> None:
        fp = webhook_fingerprint("https://user:pw@Example.COM/hook?k=v")
        assert fp["url_host"] == "example.com"
        assert "pw" not in json.dumps(fp)
        bad = webhook_fingerprint("https://example.com:notaport/x")
        assert bad["url_scheme"] == "https"
        assert len(bad["url_sha256"]) == 12

    def test_token_allowlist_drops_unknown_fields(self) -> None:
        row = shape_token({"id": "1", "token": "x", "someFutureSecret": "y", "admin": {"id": 1}})
        assert "token" not in row and "someFutureSecret" not in row and "admin" not in row

    def test_render_is_deterministic_and_skips_non_dict_items(self) -> None:
        a = render_snapshot("tokens", [TOKENS[0], "junk", TOKENS[1]], shape_token)
        b = render_snapshot("tokens", [TOKENS[1], TOKENS[0]], shape_token)
        assert a == b
        assert a.endswith(b"\n") and b"\r\n" not in a


class TestCli:
    def _invoke(self, store: Any, svc: Any, *args: str) -> Any:
        with (
            patch("keboola_agent_cli.cli.ConfigStore", return_value=store),
            patch(
                "keboola_agent_cli.cli.ProjectService",
                return_value=ProjectService(config_store=store),
            ),
            patch("keboola_agent_cli.cli.SyncService", return_value=svc),
        ):
            return CliRunner().invoke(app, list(args))

    def test_init_with_snapshots_flag(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = setup_single_project(tmp_config_dir)
        svc = MagicMock()
        svc.init_sync.return_value = {
            "status": "initialized",
            "project_id": 258,
            "project_alias": "prod",
            "api_host": "connection.keboola.com",
            "git_branching": False,
            "default_branch": "main",
            "sync_workspaces": False,
            "sync_snapshots": True,
            "files_created": [],
        }
        result = self._invoke(
            store,
            svc,
            "--json",
            "sync",
            "init",
            "--project",
            "prod",
            "--directory",
            str(tmp_path),
            "--with-snapshots",
        )
        assert result.exit_code == 0, result.output
        assert svc.init_sync.call_args.kwargs["sync_snapshots"] is True
        text = self._invoke(
            store,
            svc,
            "sync",
            "init",
            "--project",
            "prod",
            "--directory",
            str(tmp_path),
            "--with-snapshots",
        )
        assert "Snapshots: enabled (snapshots/, read-only)" in text.output

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [((), None), (("--no-with-snapshots",), False), (("--with-snapshots",), True)],
    )
    def test_init_snapshots_off_form(
        self, tmp_config_dir: Path, tmp_path: Path, flags: tuple[str, ...], expected: Any
    ) -> None:
        store = setup_single_project(tmp_config_dir)
        svc = MagicMock()
        svc.init_sync.return_value = {
            "status": "adopted",
            "project_id": 258,
            "project_alias": "prod",
            "api_host": "connection.keboola.com",
            "git_branching": False,
            "default_branch": "main",
            "sync_workspaces": False,
            "sync_snapshots": bool(expected),
            "files_created": [],
        }
        result = self._invoke(
            store,
            svc,
            "--json",
            "sync",
            "init",
            "--project",
            "prod",
            "--directory",
            str(tmp_path),
            "--adopt-existing",
            *flags,
        )
        assert result.exit_code == 0, result.output
        assert svc.init_sync.call_args.kwargs["sync_snapshots"] is expected

    def test_pull_403_lands_in_envelope_warnings(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        client = _client()
        client.list_tokens_payload.side_effect = KeboolaApiError(
            "Forbidden", 403, ErrorCode.ACCESS_DENIED
        )
        result = self._invoke(
            store,
            _svc(store, client),
            "--json",
            "sync",
            "pull",
            "--project",
            "prod",
            "--directory",
            str(tmp_path),
            "--no-storage",
            "--no-jobs",
        )

        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        [warning] = [w for w in envelope["warnings"] if w["code"] == SNAPSHOT_SKIPPED]
        assert warning["file"] == "snapshots/tokens.json"
        assert "snapshot_warnings" not in envelope["data"]
        assert "snapshots/notifications.json" in envelope["data"]["snapshots"]["written"]

    def test_pull_no_snapshots_flag_reaches_service(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = setup_single_project(tmp_config_dir)
        svc = MagicMock()
        svc.pull.return_value = {
            "status": "pulled",
            "project_alias": "prod",
            "branch_dir": "main",
            "configs_pulled": 0,
            "rows_pulled": 0,
            "files_written": 0,
            "details": [],
        }
        result = self._invoke(
            store,
            svc,
            "--json",
            "sync",
            "pull",
            "--project",
            "prod",
            "--directory",
            str(tmp_path),
            "--no-snapshots",
        )
        assert result.exit_code == 0, result.output
        assert svc.pull.call_args.kwargs["no_snapshots"] is True


def _two_project_clients() -> dict[str, MagicMock]:
    """One fake client per token of ``setup_two_projects`` (prod 258, dev 7012)."""
    clients: dict[str, MagicMock] = {}
    for token, project_id in (("901-xxx", 258), ("7012-yyy", 7012)):
        client = _client()
        client.verify_token.return_value = VERIFY_TOKEN.model_copy(
            update={"project_id": project_id}
        )
        clients[token] = client
    return clients


def _two_project_svc(store: Any, clients: dict[str, MagicMock]) -> SyncService:
    return SyncService(config_store=store, client_factory=lambda url, token: clients[token])


def _init_two(tmp_path: Path) -> tuple[Any, dict[str, MagicMock]]:
    store = setup_two_projects(tmp_path / "cfg")
    clients = _two_project_clients()
    svc = _two_project_svc(store, clients)
    for alias in ("prod", "dev"):
        root = tmp_path / "trees" / alias
        root.mkdir(parents=True)
        svc.init_sync(alias=alias, project_root=root, sync_snapshots=True)
    return store, clients


class TestAllProjects:
    """``sync pull --all-projects`` (review NB-1)."""

    def test_no_snapshots_reaches_every_worker(self, tmp_path: Path) -> None:
        store, clients = _init_two(tmp_path)

        data = _two_project_svc(store, clients).pull_all(
            tmp_path / "trees", no_storage=True, no_jobs=True, no_snapshots=True
        )

        assert data["summary"]["success"] == 2, data
        for client in clients.values():
            client.list_tokens_payload.assert_not_called()
            client.list_triggers.assert_not_called()
        assert not list((tmp_path / "trees").rglob("snapshots"))
        assert all("snapshots" not in r for r in data["projects"].values())

    def test_snapshots_written_per_project_without_no_snapshots(self, tmp_path: Path) -> None:
        store, clients = _init_two(tmp_path)

        data = _two_project_svc(store, clients).pull_all(
            tmp_path / "trees", no_storage=True, no_jobs=True
        )

        assert data["summary"]["success"] == 2, data
        for alias in ("prod", "dev"):
            assert (tmp_path / "trees" / alias / "snapshots" / "tokens.json").is_file()

    def test_cli_passes_no_snapshots_to_pull_all(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = setup_two_projects(tmp_config_dir)
        svc = MagicMock()
        svc.pull_all.return_value = {
            "projects": {},
            "summary": {"total": 0, "success": 0, "failed": 0},
        }
        with (
            patch("keboola_agent_cli.cli.ConfigStore", return_value=store),
            patch("keboola_agent_cli.cli.SyncService", return_value=svc),
        ):
            result = CliRunner().invoke(
                app,
                ["--json", "sync", "pull", "--all-projects", "-d", str(tmp_path), "--no-snapshots"],
            )

        assert result.exit_code == 0, result.output
        assert svc.pull_all.call_args.kwargs["no_snapshots"] is True

    def test_per_project_warnings_in_envelope(self, tmp_path: Path) -> None:
        store, clients = _init_two(tmp_path)
        clients["7012-yyy"].list_tokens_payload.side_effect = KeboolaApiError(
            "Forbidden", 403, ErrorCode.ACCESS_DENIED
        )
        svc = _two_project_svc(store, clients)
        with (
            patch("keboola_agent_cli.cli.ConfigStore", return_value=store),
            patch("keboola_agent_cli.cli.SyncService", return_value=svc),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "--json",
                    "sync",
                    "pull",
                    "--all-projects",
                    "-d",
                    str(tmp_path / "trees"),
                    "--no-storage",
                    "--no-jobs",
                ],
            )

        assert result.exit_code == 0, result.output
        envelope = json.loads(result.output)
        skipped = [w for w in envelope["warnings"] if w["code"] == SNAPSHOT_SKIPPED]
        assert [(w["project"], w["file"]) for w in skipped] == [("dev", "snapshots/tokens.json")]
        assert skipped[0]["message"].startswith("dev: ")
        assert all("snapshot_warnings" not in r for r in envelope["data"]["projects"].values())


def _symlink(link: Path, target: Path, *, is_dir: bool) -> None:
    """Create a symlink, or skip where the OS does not allow one (Windows without rights)."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


class TestSymlinks:
    """``Snapshots.write`` never writes through a link (Devin review)."""

    def test_snapshots_dir_symlink_is_refused(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "tree"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        store = _init(tmp_config_dir, root, sync_snapshots=True)
        _symlink(root / "snapshots", outside, is_dir=True)

        result = _pull(store, root, _client())

        assert result["status"] == "pulled"
        assert list(outside.iterdir()) == []
        assert result["snapshots"]["written"] == []
        assert sorted(w["file"] for w in result["snapshot_warnings"]) == [
            "snapshots/notifications.json",
            "snapshots/table-triggers.json",
            "snapshots/tokens.json",
        ]
        assert all("symbolic link" in w["reason"] for w in result["snapshot_warnings"])
        assert {w["error_code"] for w in result["snapshot_warnings"]} == {ErrorCode.CONFIG_ERROR}

    def test_snapshot_file_symlink_is_refused(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "tree"
        root.mkdir()
        victim = tmp_path / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        store = _init(tmp_config_dir, root, sync_snapshots=True)
        (root / "snapshots").mkdir()
        _symlink(root / "snapshots" / "tokens.json", victim, is_dir=False)

        result = _pull(store, root, _client())

        assert victim.read_text(encoding="utf-8") == "keep me"
        assert (root / "snapshots" / "tokens.json").is_symlink()
        [warning] = result["snapshot_warnings"]
        assert warning["file"] == "snapshots/tokens.json"
        assert "symbolic link" in warning["reason"]
        assert sorted(result["snapshots"]["written"]) == [
            "snapshots/notifications.json",
            "snapshots/table-triggers.json",
        ]

    def test_write_leaves_no_temp_files(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_snapshots=True)
        _pull(store, tmp_path, _client())

        assert sorted(p.name for p in (tmp_path / "snapshots").iterdir()) == [
            "notifications.json",
            "table-triggers.json",
            "tokens.json",
        ]
