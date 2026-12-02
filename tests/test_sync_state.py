"""Read-only state snapshots in sync (#1065): ``syncState``, ``state/*.json``.

With the manifest key ``syncState`` a ``sync pull`` writes table triggers,
notification subscriptions and Storage tokens under ``state/``. The files must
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

from typer.testing import CliRunner

from helpers import setup_single_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.services._sync_state import (
    STATE_SNAPSHOT_SKIPPED,
    render_snapshot,
    shape_token,
    webhook_fingerprint,
)
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import load_manifest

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
    client.list_tokens.return_value = copy.deepcopy(TOKENS)
    return client


def _svc(store: Any, client: MagicMock) -> SyncService:
    return SyncService(config_store=store, client_factory=lambda url, token: client)


def _init(tmp_config_dir: Path, root: Path, *, sync_state: bool) -> Any:
    store = setup_single_project(tmp_config_dir)
    _svc(store, _client()).init_sync(alias="prod", project_root=root, sync_state=sync_state)
    return store


def _pull(store: Any, root: Path, client: MagicMock, **kwargs: Any) -> dict[str, Any]:
    return _svc(store, client).pull(
        alias="prod", project_root=root, no_storage=True, no_jobs=True, **kwargs
    )


def _state(root: Path, name: str) -> dict[str, Any]:
    return json.loads((root / "state" / name).read_text(encoding="utf-8"))


class TestManifestKey:
    def test_key_written_only_when_on(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        off, on = tmp_path / "off", tmp_path / "on"
        off.mkdir()
        on.mkdir()
        _init(tmp_config_dir, off, sync_state=False)
        store = setup_single_project(tmp_path / "cfg2")
        result = _svc(store, _client()).init_sync(alias="prod", project_root=on, sync_state=True)

        assert result["sync_state"] is True
        assert "syncState" not in json.loads((off / ".keboola" / "manifest.json").read_text())
        assert json.loads((on / ".keboola" / "manifest.json").read_text())["syncState"] is True

    def test_adopt_existing_turns_key_on_never_off(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _init(tmp_config_dir, root, sync_state=False)

        result = _svc(store, _client()).init_sync(
            alias="prod", project_root=root, adopt_existing=True, sync_state=True
        )
        assert result["status"] == "adopted"
        assert load_manifest(root).sync_state is True

        _svc(store, _client()).init_sync(alias="prod", project_root=root, adopt_existing=True)
        assert load_manifest(root).sync_state is True


class TestPull:
    def test_off_by_default_nothing_fetched_or_written(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=False)
        client = _client()

        result = _pull(store, tmp_path, client)

        assert not (tmp_path / "state").exists()
        assert "state" not in result
        assert "state_warnings" not in result
        client.list_triggers.assert_not_called()
        client.list_project_subscriptions.assert_not_called()
        client.list_tokens.assert_not_called()

    def test_writes_three_snapshots(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)

        result = _pull(store, tmp_path, _client())

        assert sorted(result["state"]["written"]) == [
            "state/notifications.json",
            "state/table-triggers.json",
            "state/tokens.json",
        ]
        triggers = _state(tmp_path, "table-triggers.json")
        assert triggers["governed"] is False
        assert triggers["production_only"] is True
        assert "Production only" in triggers["note"]
        assert [t["id"] for t in triggers["items"]] == ["9", "102"]  # numeric order
        assert triggers["items"][1]["tables"] == ["in.c-main.customers", "in.c-main.orders"]
        assert all("lastRun" not in t for t in triggers["items"])

    def test_token_secret_and_volatile_fields_stripped(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())

        raw = (tmp_path / "state" / "tokens.json").read_text(encoding="utf-8")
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
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())

        raw = (tmp_path / "state" / "notifications.json").read_text(encoding="utf-8")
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
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())
        before = {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()}

        client = _client()
        # Another order, a trigger that fired, a token that was used.
        client.list_triggers.return_value = list(reversed(copy.deepcopy(TRIGGERS)))
        client.list_triggers.return_value[0]["lastRun"] = "2026-12-02T09:00:00+0100"
        client.list_tokens.return_value = list(reversed(copy.deepcopy(TOKENS)))
        client.list_tokens.return_value[1]["lastUsed"] = "2026-12-02T09:00:00+0100"
        client.list_project_subscriptions.return_value = list(
            reversed(copy.deepcopy(SUBSCRIPTIONS))
        )
        result = _pull(store, tmp_path, client)

        after = {p.name: p.read_bytes() for p in (tmp_path / "state").iterdir()}
        assert after == before
        assert result["state"]["written"] == []
        assert len(result["state"]["unchanged"]) == 3

    def test_real_change_rewrites_the_file(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())

        client = _client()
        client.list_tokens.return_value[0]["canManageTokens"] = True
        result = _pull(store, tmp_path, client)

        assert result["state"]["written"] == ["state/tokens.json"]
        assert _state(tmp_path, "tokens.json")["items"][1]["canManageTokens"] is True

    def test_403_on_tokens_is_a_warning_and_keeps_the_old_file(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())
        old_tokens = (tmp_path / "state" / "tokens.json").read_bytes()

        client = _client()
        client.list_tokens.side_effect = KeboolaApiError(
            "You don't have access to the resource.", 403, ErrorCode.ACCESS_DENIED
        )
        client.list_triggers.return_value = []
        result = _pull(store, tmp_path, client)

        assert result["status"] == "pulled"
        [warning] = result["state_warnings"]
        assert warning["code"] == STATE_SNAPSHOT_SKIPPED
        assert warning["file"] == "state/tokens.json"
        assert warning["error_code"] == ErrorCode.ACCESS_DENIED
        assert "access" in warning["reason"]
        assert result["state"]["skipped"] == ["state/tokens.json"]
        assert (tmp_path / "state" / "tokens.json").read_bytes() == old_tokens
        assert _state(tmp_path, "table-triggers.json")["items"] == []

    def test_no_state_skips_for_one_run(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        client = _client()

        result = _pull(store, tmp_path, client, no_state=True)

        assert "state" not in result
        assert not (tmp_path / "state").exists()
        client.list_tokens.assert_not_called()
        assert load_manifest(tmp_path).sync_state is True

    def test_dry_run_fetches_and_writes_nothing(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        client = _client()

        _pull(store, tmp_path, client, dry_run=True)

        assert not (tmp_path / "state").exists()
        client.list_triggers.assert_not_called()


class TestNotGoverned:
    def test_status_and_diff_list_snapshots(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        _pull(store, tmp_path, _client())

        status = _svc(store, _client()).status(project_root=tmp_path)
        diff = _svc(store, _client()).diff(alias="prod", project_root=tmp_path)

        paths = [item["path"] for item in status["not_governed"]]
        assert paths == [
            "state/table-triggers.json",
            "state/notifications.json",
            "state/tokens.json",
        ]
        assert {item["status"] for item in status["not_governed"]} == {
            "not governed: read-only snapshot"
        }
        assert diff["not_governed"] == status["not_governed"]
        assert diff["summary"]["not_governed"] == 3
        # Nothing for push to do: the snapshots are not configurations.
        assert diff["changes"] == []
        assert diff["summary"]["added"] == 0

    def test_absent_without_snapshot_files(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=False)
        _pull(store, tmp_path, _client())

        status = _svc(store, _client()).status(project_root=tmp_path)
        diff = _svc(store, _client()).diff(alias="prod", project_root=tmp_path)

        assert "not_governed" not in status
        assert "not_governed" not in diff
        assert "not_governed" not in diff["summary"]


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

    def test_init_with_state_flag(self, tmp_config_dir: Path, tmp_path: Path) -> None:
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
            "sync_state": True,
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
            "--with-state",
        )
        assert result.exit_code == 0, result.output
        assert svc.init_sync.call_args.kwargs["sync_state"] is True

    def test_pull_403_lands_in_envelope_warnings(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        store = _init(tmp_config_dir, tmp_path, sync_state=True)
        client = _client()
        client.list_tokens.side_effect = KeboolaApiError("Forbidden", 403, ErrorCode.ACCESS_DENIED)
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
        [warning] = [w for w in envelope["warnings"] if w["code"] == STATE_SNAPSHOT_SKIPPED]
        assert warning["file"] == "state/tokens.json"
        assert "state_warnings" not in envelope["data"]
        assert "state/notifications.json" in envelope["data"]["state"]["written"]

    def test_pull_no_state_flag_reaches_service(self, tmp_config_dir: Path, tmp_path: Path) -> None:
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
            "--no-state",
        )
        assert result.exit_code == 0, result.output
        assert svc.pull.call_args.kwargs["no_state"] is True
