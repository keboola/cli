"""Apply receipts, the recovery guard and ``sync recover`` (#1065, W14).

The push itself is replaced by a callable that does what a real push leaves
behind (a manifest that tracks the configs it created, a result dict), so each
test states the outcome it starts from: a coalesced run, a partial failure, a
cancelled run, a commit-back that never reached git. git is real where the PR
range is read; ``gh`` and the Keboola client are fakes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import APPLY_RECORD_MAX_ITEMS
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services import _sync_apply_receipt as apply_ops
from keboola_agent_cli.services import _sync_apply_record as record_ops
from keboola_agent_cli.services import _sync_receipt_prs as receipt_prs
from keboola_agent_cli.services._drift_scan import git_originated, pick_versions
from keboola_agent_cli.services._sync_apply_receipt import (
    CONFLICT_HINT,
    RECORD_KEY,
    ReceiptRequest,
    push_with_receipt,
    recovery_need,
)
from keboola_agent_cli.services._sync_apply_record import AppliedVersions
from keboola_agent_cli.services._sync_models import PENDING_CREATES_KEY
from keboola_agent_cli.services._sync_schedules import ActivationLog
from keboola_agent_cli.services.sync_receipt_service import SyncReceiptService
from keboola_agent_cli.services.sync_report_service import _PR_IN_DESCRIPTION
from keboola_agent_cli.sync import apply_receipt as receipts
from keboola_agent_cli.sync.manifest import (
    Manifest,
    ManifestConfiguration,
    load_manifest,
    save_manifest,
)

TOKEN = "901-receipt-fakeTestToken"
PROJECT_ID = 258
ORDERS = "extractor/keboola.ex-db/orders"
NEW = "extractor/keboola.ex-db/new-orders"
runner = CliRunner()
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def _manifest(pr_mode: bool = True, extra: list[dict[str, Any]] | None = None) -> Manifest:
    return Manifest.model_validate(
        {
            "version": 2,
            "project": {"id": PROJECT_ID, "apiHost": "connection.keboola.com"},
            "naming": {},
            "prMode": pr_mode,
            "branches": [{"id": 1, "path": "main"}],
            "configurations": [
                {"branchId": 1, "componentId": "keboola.ex-db", "id": "201", "path": ORDERS},
                *(extra or []),
            ],
        }
    )


def _tree(root: Path, pr_mode: bool = True) -> Path:
    save_manifest(root, _manifest(pr_mode))
    for path in (ORDERS, NEW):
        (root / "main" / path).mkdir(parents=True, exist_ok=True)
        (root / "main" / path / "_config.yml").write_text("version: 2\nname: x\n", "utf-8")
    return root


class FakeClient:
    """Branch metadata in a dict; one listing; context manager like KeboolaClient."""

    def __init__(
        self,
        record: dict[str, Any] | None = None,
        fail_write: bool = False,
        listing: list[dict[str, Any]] | None = None,
    ) -> None:
        self.metadata: dict[str, str] = {}
        if record is not None:
            self.metadata[RECORD_KEY] = json.dumps(record)
        self.fail_write = fail_write
        self.writes: list[dict[str, Any]] = []
        self.listing = listing or []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def list_branch_metadata(self, branch_id: Any = "default") -> list[dict[str, Any]]:
        assert branch_id == "default"
        return [{"key": k, "value": v} for k, v in self.metadata.items()]

    def set_branch_metadata(self, entries: list[tuple[str, str]], branch_id: Any = "default"):
        if self.fail_write:
            raise KeboolaApiError("forbidden", status_code=403, error_code=ErrorCode.ACCESS_DENIED)
        for key, value in entries:
            self.metadata[key] = value
            self.writes.append(json.loads(value))
        return []

    def list_components_with_configs(self, branch_id: Any = None) -> list[dict[str, Any]]:
        return self.listing

    @property
    def record(self) -> dict[str, Any] | None:
        raw = self.metadata.get(RECORD_KEY)
        return json.loads(raw) if raw else None


@needs_git
@pytest.mark.parametrize("row,confirmed", [(False, True), (True, True), (False, False)])
def test_dispatched_deletion_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: bool, confirmed: bool
) -> None:
    from keboola_agent_cli.services import _sync_report_evidence as evidence
    from tests.pr_mode_repo import EXTRACTOR_DIR, git, make_repo

    root = make_repo(tmp_path)
    folder = EXTRACTOR_DIR + ("/rows/users" if row else "")
    git(root, "rm", "-qr", folder)
    git(root, "commit", "-qm", "Remove API data (#71)")
    removal = git(root, "rev-parse", "HEAD")
    git(root, "commit", "--allow-empty", "-qm", "Unrelated (#72)")
    checkpoint = git(root, "rev-parse", "HEAD")
    before = load_manifest(root)
    client = FakeClient(
        listing=[{"id": "keboola.ex-http", "configurations": [{"id": "321", "version": 2}]}]
    )
    monkeypatch.setenv("GITHUB_ACTOR", "operator")
    request = ReceiptRequest(
        "prod",
        root,
        None,
        "deletions started by operator in run https://github.com/acme/demo/actions/runs/99",
        deletion_branch="main",
    )

    def push() -> dict[str, Any]:
        after = load_manifest(root)
        cfg = next(c for c in after.configurations if c.id == "321")
        change: dict[str, Any] = {
            "change_type": "deleted",
            "component_id": cfg.component_id,
            "config_id": cfg.id,
            "path": "",
        }
        if row:
            change.update(
                is_row=True, parent_config_id=cfg.id, config_id=cfg.rows.pop().id, written_version=3
            )
            client.listing[0]["configurations"][0]["version"] = 3
        else:
            after.configurations.remove(cfg)
            client.listing = []
        save_manifest(root, after)
        return {"status": "ok", "pushed_details": [change]}

    real_run = evidence._run

    def answer(runner: Any, args: list[str], cwd: Path) -> subprocess.CompletedProcess:
        if args[0] != "gh":
            return real_run(runner, args, cwd)
        assert args[:4] == ["gh", "pr", "view", "71"]
        data = {
            "mergedAt": "2026-12-01T10:00:00Z",
            "mergeCommit": {"oid": removal if confirmed else checkpoint},
            "title": "[human] Remove API data",
            "author": {"login": "alice", "name": "Alice"},
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(data))

    monkeypatch.setattr(evidence, "_run", answer)
    result = apply_ops._run_recorded(
        client, push, request, before, None, ".", checkpoint=checkpoint
    )
    saved = json.loads((root / result["receipt"]["path"]).read_text())
    assert saved["workflow_actor"] == "operator"
    assert saved["included_prs"] == []
    (item,) = saved["configs"]
    assert item["path"] == folder.removeprefix("main/")
    assert item["version_before"] == 2 and item["config_id"] == "321"
    (reported,) = evidence.changes(saved, "main", [])
    assert reported["workflow_actor"] == "operator"
    if confirmed:
        assert reported["pr"] == 71 and reported["pr_sha"] == removal
        assert reported["pr_author"] == "alice"
    else:
        assert reported["pr"] is None and reported["pr_author"] is None
        assert reported["match"] == "unconfirmed" and reported["reason"] == "merge_unverified"
    if row:
        assert reported["row_id"] == "r1" and reported["written_version"] == 3
        assert "history_reason" not in reported
    else:
        assert (
            reported["history_reason"]
            == "Configuration deleted. Its Keboola version history cannot be read."
        )


class FakeService:
    """What push_with_receipt needs of SyncService."""

    def __init__(self, client: FakeClient, branch_id: int | None = None) -> None:
        self.client = client
        self.branch_id = branch_id
        self._client_factory = lambda url, token: client

    def _resolve_branch_id(self, alias: str, manifest: Any, root: Path, branch_override=None):
        return branch_override if branch_override is not None else self.branch_id

    def resolve_projects(self, aliases: list[str]) -> dict[str, Any]:
        return {
            a: SimpleNamespace(
                stack_url="https://connection.keboola.com", token=TOKEN, project_id=PROJECT_ID
            )
            for a in aliases
        }


def _svc(client: Any, branch_id: int | None = None) -> Any:
    return cast(Any, FakeService(client, branch_id))


def _creates(root: Path, *ids: str) -> None:
    """What a push that created *ids* leaves on disk (the manifest checkpoints them)."""
    manifest = load_manifest(root)
    for config_id in ids:
        manifest.configurations.append(
            ManifestConfiguration.model_validate(
                {"branchId": 1, "componentId": "keboola.ex-db", "id": config_id, "path": NEW}
            )
        )
    save_manifest(root, manifest)


def _push(root: Path, created: tuple[str, ...] = (), result: dict[str, Any] | None = None):
    calls: list[int] = []

    def run() -> dict[str, Any]:
        calls.append(1)
        if created:
            _creates(root, *created)
        return result or {
            "status": "pushed",
            "errors": [],
            "pushed_details": [
                {
                    "change_type": "added",
                    "component_id": "keboola.ex-db",
                    "config_id": "",
                    "path": NEW,
                }
            ],
        }

    return run, calls


def _request(root: Path, description: str | None = "PR #41 abc1234 by alice: x", prs=(41,)):
    return ReceiptRequest("prod", root, None, description, tuple(prs))


# --------------------------------------------------------------------------- #
# The receipt and the record
# --------------------------------------------------------------------------- #


class TestReceipt:
    def test_tree_without_pr_mode_runs_the_push_untouched(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc", pr_mode=False)
        client = MagicMock()
        run, calls = _push(root)
        push_with_receipt(_svc(client), run, _request(root))
        assert calls == [1]
        client.assert_not_called()
        assert not receipts.receipts_dir(root).exists()

    def test_dev_branch_target_is_not_guarded_or_recorded(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(record={"status": "started", "receipt": "r"})
        run, calls = _push(root)
        push_with_receipt(_svc(client, branch_id=999), run, _request(root))
        assert calls == [1]
        assert client.writes == []

    def test_successful_apply_writes_receipt_and_record(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            listing=[{"id": "keboola.ex-db", "configurations": [{"id": "abc", "version": 1}]}]
        )
        run, _ = _push(root, created=("abc",))
        result = push_with_receipt(_svc(client), run, _request(root, prs=(42, 41, 41)))
        # Started before the push, then the outcome.
        assert [w["status"] for w in client.writes] == ["started", "ok"]
        assert client.writes[0]["created"] == []
        record = client.record
        assert record is not None
        assert record["created"] == [
            {"component_id": "keboola.ex-db", "config_id": "abc", "path": NEW}
        ]
        assert record["included_prs"] == [41, 42]
        assert record["change_description"] == "PR #41 abc1234 by alice: x"
        path = root / result["receipt"]["path"]
        data = json.loads(path.read_text("utf-8"))
        assert data["status"] == "ok" and data["state_persisted"] is False
        assert data["configs"][0]["change_type"] == "added"
        assert result["receipt"]["created"] == 1
        # The tree tracks what it created: the next push is not held back.
        assert recovery_need(record, load_manifest(root), None) is None

    def test_adopted_config_carries_its_id_and_version(self, tmp_path: Path) -> None:
        """#1065 E2E O3: an adopted config is in the receipt with its id, not ''/null."""
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            listing=[{"id": "keboola.ex-db", "configurations": [{"id": "xyz", "version": 1}]}]
        )
        adopted = {
            "status": "pushed",
            "created": 0,
            "adopted": 1,
            "errors": [],
            "pushed_details": [
                {
                    "change_type": "added",
                    "component_id": "keboola.ex-db",
                    "config_id": "xyz",
                    "path": NEW,
                    "adopted_pending": True,
                }
            ],
        }
        run, _ = _push(root, result=adopted)
        result = push_with_receipt(_svc(client), run, _request(root))
        data = json.loads((root / result["receipt"]["path"]).read_text("utf-8"))
        (item,) = data["configs"]
        assert item["config_id"] == "xyz"
        assert item["version"] == 1
        assert item["adopted"] is True

    def test_no_op_apply_leaves_no_receipt_file(self, tmp_path: Path) -> None:
        """#1065 E2E O1: a push with nothing to apply adds no file, so no state commit."""
        root = _tree(tmp_path / "kbc")
        client = FakeClient()
        noop = {"status": "no_changes", "created": 0, "updated": 0, "deleted": 0, "errors": []}
        run, _ = _push(root, result=noop)
        result = push_with_receipt(_svc(client), run, _request(root))
        assert result["receipt"]["path"] is None
        assert result["receipt"]["file_written"] is False
        assert receipts.list_receipts(root) == []
        # Keboola's record is still closed, so the next push is not held back.
        assert [w["status"] for w in client.writes] == ["started", "ok"]

    def test_no_op_keeps_the_file_when_the_record_cannot_be_closed(self, tmp_path: Path) -> None:
        """#1081 review NB-3: the record is written first; a failed close keeps the evidence."""
        root = _tree(tmp_path / "kbc")
        client = FakeClient()

        def run() -> dict[str, Any]:
            client.fail_write = True  # the `started` write passed; the close fails
            return {"status": "no_changes", "errors": []}

        result = push_with_receipt(_svc(client), run, _request(root))
        assert result["receipt"]["file_written"] is True
        assert len(receipts.list_receipts(root)) == 1

    def test_no_op_keeps_the_file_when_the_manifest_is_unreadable(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")

        def run() -> dict[str, Any]:
            (root / ".keboola" / "manifest.json").write_text("{not json", encoding="utf-8")
            return {"status": "no_changes", "errors": []}

        result = push_with_receipt(_svc(FakeClient()), run, _request(root))
        assert result["receipt"]["file_written"] is True
        assert [d["status"] for _p, d in receipts.list_receipts(root)] == ["started"]

    def test_no_op_is_marked_in_the_record(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()
        run, _ = _push(root, result={"status": "no_changes", "errors": []})
        push_with_receipt(_svc(client), run, _request(root))
        assert client.record is not None and client.record["no_op"] is True

    def test_receipt_names_are_unique_within_one_second(self) -> None:
        now = receipts.utc_now()
        names = {receipts.receipt_name(now, "a" * 40) for _ in range(20)}
        assert len(names) == 20
        assert all(receipts.is_receipt_name(n) for n in names)
        assert receipts.is_receipt_name("20261203T155817Z-b0a8e70bc090.json")  # older form

    def test_no_op_with_errors_keeps_its_receipt(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        failed = {"status": "no_changes", "errors": [{"error_code": "SYNC_LOCAL_FILE_INVALID"}]}
        run, _ = _push(root, result=failed)
        result = push_with_receipt(_svc(FakeClient()), run, _request(root))
        assert result["receipt"]["file_written"] is True
        assert [d["status"] for _p, d in receipts.list_receipts(root)] == ["partial"]

    def test_partial_failure_records_errors_and_marks_conflicts(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            listing=[{"id": "keboola.ex-db", "configurations": [{"id": "201", "version": 7}]}]
        )
        failed = {
            "change_type": "modified",
            "component_id": "keboola.ex-db",
            "config_id": "201",
            "message": "keboola.ex-db/201 was not updated: it changed in Keboola after this push read it",
            "error_code": "SYNC_CONFLICT",
        }
        run, _ = _push(root, result={"status": "pushed", "errors": [failed], "pushed_details": []})
        result = push_with_receipt(_svc(client), run, _request(root))
        assert result["receipt"]["status"] == "partial"
        data = json.loads((root / result["receipt"]["path"]).read_text("utf-8"))
        (item,) = data["configs"]
        assert item["config_id"] == "201" and item["version"] == 7
        assert item["error_code"] == "SYNC_CONFLICT" and item["error"]
        # W15: in PR mode a 412 names the two ways out (a Drift PR never brings it).
        assert result["errors"][0]["message"].startswith(CONFLICT_HINT)
        # A partial apply whose state reached git does not block the retry.
        assert recovery_need(client.record, load_manifest(root), None) is None
        run2, calls = _push(root)
        push_with_receipt(_svc(client), run2, _request(root, prs=(43,)))
        assert calls == [1]

    def test_cancelled_run_records_what_it_created_and_reraises(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()

        def run() -> dict[str, Any]:
            _creates(root, "abc")  # checkpointed before the cancel arrived
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            push_with_receipt(_svc(client), run, _request(root))
        record = client.record
        assert record is not None and record["status"] == "failed"
        assert [c["config_id"] for c in record["created"]] == ["abc"]
        (_path, data) = receipts.latest(root) or (None, {})
        assert data["errors"][0]["error_code"] == "INTERRUPTED"

    def test_record_that_cannot_be_written_stops_before_any_push(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        run, calls = _push(root)
        with pytest.raises(KeboolaApiError) as exc:
            push_with_receipt(_svc(FakeClient(fail_write=True)), run, _request(root))
        assert calls == []
        assert exc.value.error_code == ErrorCode.ACCESS_DENIED
        assert "canManageDevBranches" in exc.value.message
        assert "kbagent token create" in exc.value.message

    def test_a_killed_run_leaves_the_schedules_it_was_updating(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()
        log = ActivationLog()
        seen: list[Any] = []

        def run() -> dict[str, Any]:
            assert log.record is not None and client.record is not None
            log.record(["s1"])  # before the first PUT; the runner dies after it
            seen.append((client.record["status"], client.record["schedules_pending"]))
            return {"status": "no_changes", "errors": []}

        request = ReceiptRequest("prod", root, None, "PR #1 a by b: c", activation_log=log)
        push_with_receipt(_svc(client), run, request)
        assert seen == [("started", ["s1"])]

    def test_unactivated_schedules_survive_a_lost_commit_back(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        manifest = _manifest(
            extra=[{"branchId": 1, "componentId": "keboola.scheduler", "id": "s1", "path": "s/a"}]
        )
        save_manifest(root, manifest)
        client = FakeClient()

        def failed_activation() -> dict[str, Any]:
            tree = load_manifest(root)
            tree.configurations[-1].metadata["schedule_activation_pending"] = True
            save_manifest(root, tree)
            return {"status": "pushed", "errors": [], "pushed_details": []}

        push_with_receipt(_svc(client), failed_activation, _request(root))
        assert client.record is not None and client.record["schedules_pending"] == ["s1"]

        save_manifest(root, manifest)  # the commit-back never reached git
        seen: list[Any] = []

        def killed() -> dict[str, Any]:
            assert client.record is not None
            seen.append(client.record["schedules_pending"])  # a killed run keeps it
            seen.append(load_manifest(root).configurations[-1].metadata)
            tree = load_manifest(root)
            tree.configurations[-1].metadata.pop("schedule_activation_pending")
            save_manifest(root, tree)
            return {"status": "pushed", "errors": [], "pushed_details": []}

        push_with_receipt(_svc(client), killed, _request(root))
        assert seen == [["s1"], {"schedule_activation_pending": True}]
        assert client.record is not None and "schedules_pending" not in client.record

    def test_without_change_description_only_the_guard_runs(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()
        run, calls = _push(root)
        push_with_receipt(_svc(client), run, _request(root, description=None, prs=()))
        assert calls == [1] and client.writes == []
        assert not receipts.receipts_dir(root).exists()


# --------------------------------------------------------------------------- #
# The recovery guard
# --------------------------------------------------------------------------- #


ABC_LISTING = [{"id": "keboola.ex-db", "configurations": [{"id": "abc", "version": 1}]}]


class TestRecoveryGuard:
    def test_rejected_commit_back_refuses_the_next_push(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(listing=ABC_LISTING)
        before = load_manifest(root)
        run, _ = _push(root, created=("abc",))
        push_with_receipt(_svc(client), run, _request(root))
        # The commit-back never reached git: the next run checks out the old tree.
        save_manifest(root, before)
        run2, calls = _push(root, created=("dup",))
        with pytest.raises(KeboolaApiError) as caught:
            push_with_receipt(_svc(client), run2, _request(root, prs=(43,)))
        assert calls == []  # nothing pushed, nothing created twice
        exc = caught.value
        assert exc.error_code == ErrorCode.APPLY_RECOVERY_REQUIRED
        assert exc.details["missing"][0]["config_id"] == "abc"
        assert "sync recover" in exc.message
        assert client.record is not None and client.record["status"] == "ok"  # not overwritten

    def test_killed_run_refuses_until_recovered(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            record={"status": "started", "receipt": "x.json", "source_sha": "f" * 40}
        )
        run, calls = _push(root)
        with pytest.raises(KeboolaApiError) as caught:
            push_with_receipt(_svc(client), run, _request(root))
        assert calls == [] and "did not finish" in caught.value.message

    def test_recover_reaching_git_lets_the_push_run(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        record = {
            "status": "ok",
            "receipt": "x.json",
            "created": [{"component_id": "keboola.ex-db", "config_id": "abc", "path": NEW}],
        }
        manifest = load_manifest(root)
        assert recovery_need(record, manifest, None) is not None
        # A pending_creates record (what `sync recover` writes) is enough.
        manifest.branches[0].metadata[PENDING_CREATES_KEY] = {f"keboola.ex-db/{NEW}": "abc"}
        assert recovery_need(record, manifest, None) is None
        save_manifest(root, manifest)
        run, calls = _push(root)
        push_with_receipt(_svc(FakeClient(record=record)), run, _request(root))
        assert calls == [1]

    def test_truncated_record_needs_recovery(self, tmp_path: Path) -> None:
        manifest = _manifest()
        need = recovery_need({"status": "ok", "truncated": True}, manifest, None)
        assert need is not None

    def test_record_lists_at_most_the_cap(self) -> None:
        created = [
            {"component_id": "c", "config_id": str(i)} for i in range(APPLY_RECORD_MAX_ITEMS + 5)
        ]
        record = apply_ops.compact_record({"created": created, "status": "ok"})
        assert len(record["created"]) == APPLY_RECORD_MAX_ITEMS and record["truncated"]


# --------------------------------------------------------------------------- #
# `sync recover`
# --------------------------------------------------------------------------- #


def _store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path / "config")
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TOKEN,
            project_name="Prod",
            project_id=PROJECT_ID,
        ),
    )
    return store


class FakeSync:
    def __init__(self, diff: dict[str, Any] | None = None) -> None:
        self.diff_result = diff or {"changes": []}

    def _resolve_branch_id(self, alias: str, manifest: Any, root: Path, override: Any) -> None:
        return None

    def diff(self, alias: str, project_root: Path, branch_override: Any = None) -> dict[str, Any]:
        return self.diff_result


def _recover_service(tmp_path: Path, client: FakeClient, sync: FakeSync | None = None):
    return SyncReceiptService(
        config_store=_store(tmp_path),
        client_factory=lambda url, token: cast(Any, client),
        sync_service=sync or FakeSync(),
    )


class TestRecover:
    def test_listed_creates_become_pending_creates(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            record={
                "status": "ok",
                "receipt": "20261203T100000Z-abcdef123456.json",
                "source_sha": "abcdef123456",
                "created": [
                    {"component_id": "keboola.ex-db", "config_id": "abc", "path": NEW},
                    {"component_id": "keboola.ex-db", "config_id": "gone", "path": "missing/dir"},
                    {
                        "component_id": "keboola.ex-db",
                        "config_id": "201",
                        "path": ORDERS,
                        "row_id": "r9",
                        "row_path": "rows/r9",
                    },
                ],
            },
            listing=[
                {
                    "id": "keboola.ex-db",
                    "configurations": [
                        {"id": "abc"},
                        {"id": "gone"},
                        {"id": "201", "rows": [{"id": "r9"}]},
                    ],
                }
            ],
        )
        service = _recover_service(tmp_path, client)
        dry = service.recover("prod", root, dry_run=True)
        assert dry["status"] == "dry_run"
        assert PENDING_CREATES_KEY not in load_manifest(root).branches[0].metadata
        result = service.recover("prod", root)
        assert result["status"] == "recovered"
        assert {i["action"] for i in result["items"]} == {"adopt", "missing_folder"}
        manifest = load_manifest(root)
        assert manifest.branches[0].metadata[PENDING_CREATES_KEY] == {f"keboola.ex-db/{NEW}": "abc"}
        entry = next(e for e in manifest.configurations if e.id == "201")
        assert entry.metadata[PENDING_CREATES_KEY] == {"rows/r9": "r9"}
        record = client.record
        assert record is not None and record["status"] == "recovered"
        # The folder that is gone is not required any more; the rest is tracked now.
        assert recovery_need(record, manifest, None) is None

    def test_killed_run_is_matched_by_name_since_it_started(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        listing = [
            {
                "id": "keboola.ex-db",
                "configurations": [
                    {"id": "old", "name": "new-orders", "created": "2026-12-01T10:00:00+0000"},
                    {"id": "abc", "name": "new-orders", "created": "2026-12-03T10:05:00+0000"},
                    {"id": "201", "name": "orders", "created": "2026-12-03T10:06:00+0000"},
                ],
            }
        ]
        client = FakeClient(
            record={
                "status": "started",
                "receipt": "r.json",
                "started_at": "2026-12-03T10:00:00+00:00",
            },
            listing=listing,
        )
        diff = {
            "changes": [
                {"change_type": "added", "component_id": "keboola.ex-db", "config_id": "",
                 "config_name": "new-orders", "path": NEW},
                {"change_type": "added", "component_id": "keboola.ex-db", "config_id": "",
                 "config_name": "never-created", "path": "extractor/keboola.ex-db/x"},
            ]
        }  # fmt: skip
        result = _recover_service(tmp_path, client, FakeSync(diff)).recover("prod", root)
        actions = {i["path"]: (i["action"], i.get("config_id")) for i in result["items"]}
        assert actions[NEW] == ("adopt", "abc")
        assert actions["extractor/keboola.ex-db/x"][0] == "not_created"
        pending = load_manifest(root).branches[0].metadata[PENDING_CREATES_KEY]
        assert pending == {f"keboola.ex-db/{NEW}": "abc"}
        assert client.record is not None and client.record["status"] == "recovered"

    def test_two_candidates_are_never_guessed(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        same = [
            {"id": i, "name": "new-orders", "created": "2026-12-03T10:05:00+0000"}
            for i in ("a", "b")
        ]
        client = FakeClient(
            record={"status": "started", "receipt": "r.json", "started_at": "2026-12-03T10:00:00Z"},
            listing=[{"id": "keboola.ex-db", "configurations": same}],
        )
        diff = {"changes": [{"change_type": "added", "component_id": "keboola.ex-db",
                             "config_name": "new-orders", "path": NEW}]}  # fmt: skip
        result = _recover_service(tmp_path, client, FakeSync(diff)).recover("prod", root)
        assert result["status"] == "blocked"
        assert result["errors"][0]["error_code"] == "SYNC_CONFLICT"
        assert client.writes == []  # the record still asks for recovery
        assert PENDING_CREATES_KEY not in load_manifest(root).branches[0].metadata

    def test_nothing_to_recover(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        result = _recover_service(tmp_path, FakeClient()).recover("prod", root)
        assert result["status"] == "nothing_to_recover" and result["items"] == []

    def test_refuses_a_tree_without_pr_mode(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc", pr_mode=False)
        with pytest.raises(ConfigError):
            _recover_service(tmp_path, FakeClient()).recover("prod", root)


# --------------------------------------------------------------------------- #
# Which PRs an apply includes; finalize
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return out.stdout.strip()


class FakeGh:
    """Real git, fake ``gh pr view`` and ``gh api .../commits/<sha>/pulls``."""

    def __init__(
        self,
        views: dict[int, dict[str, Any]] | None = None,
        fail: bool = False,
        view_failures: int = 0,
        pulls: dict[str, list[dict[str, Any]]] | None = None,
        view_error: str = "HTTP 502 Bad Gateway",
    ) -> None:
        self.view_error = view_error
        self.views = views or {}
        self.fail = fail  # every gh call fails (signed out)
        self.view_failures = view_failures  # the first N `gh pr view` calls fail
        self.pulls = pulls  # None: `gh api` fails too
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] != "gh":
            return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check=False is in kwargs
        self.calls.append(args)
        if args[1] == "api":
            if self.pulls is None:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 403")
            sha = args[2].split("/commits/")[1].split("/")[0]
            return subprocess.CompletedProcess(args, 0, json.dumps(self.pulls.get(sha, [])), "")
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", "run gh auth login")
        if self.view_failures:
            self.view_failures -= 1
            return subprocess.CompletedProcess(args, 1, "", self.view_error)
        view = self.views.get(int(args[3]), {})
        return subprocess.CompletedProcess(args, 0, json.dumps(view), "")


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(receipt_prs, "sleep", slept.append)
    return slept


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _tree(repo / "kbc")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pull")
    return repo


def _ok_receipt(root: Path, sha: str) -> None:
    receipts.write_receipt(
        root,
        {
            "receipt": receipts.receipt_name(receipts.utc_now(), sha),
            "status": "ok",
            "source_sha": sha,
        },
    )


VIEWS = {
    41: {"number": 41, "title": "Move  revenue\nto 06:00", "author": {"login": "alice"}},
    42: {"number": 42, "title": "Fix orders", "author": {"login": "bob"}},
}


@needs_git
class TestIncludedPrs:
    def test_two_rapid_merges_are_named_in_one_description(self, repo: Path) -> None:
        root = repo / "kbc"
        _ok_receipt(root, _git(repo, "rev-parse", "HEAD"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "kbagent: record sync push state for abc [skip ci]")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Merge pull request #41 from acme/a")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(VIEWS)
        ).included_prs(root)
        assert [p["number"] for p in result["prs"]] == [41, 42]
        head = _git(repo, "rev-parse", "HEAD")
        assert result["change_description"] == (
            f"PRs #41, #42 {head[:7]} by alice, bob: Move revenue to 06:00; Fix orders"
        )
        assert result["warnings"] == []
        # The coalesced description is apply-written: drift never reverts it.
        assert git_originated(result["change_description"])
        match = _PR_IN_DESCRIPTION.search(result["change_description"])
        assert match is not None and match.group("login") == "alice, bob"

    def test_single_pr_keeps_the_established_form(self, repo: Path) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(VIEWS)
        ).included_prs(repo / "kbc")
        head = _git(repo, "rev-parse", "HEAD")
        assert result["change_description"] == f"PR #42 {head[:7]} by bob: Fix orders"

    def test_shallow_history_reads_only_head(self, repo: Path) -> None:
        _ok_receipt(repo / "kbc", "0" * 40)  # a commit this checkout does not have
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(VIEWS)
        ).included_prs(repo / "kbc")
        assert [p["number"] for p in result["prs"]] == [42]
        assert result["warnings"][0]["code"] == "RECEIPT_RANGE_UNKNOWN"

    def test_without_gh_the_squash_commit_gives_the_title_never_the_author(
        self, repo: Path
    ) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(fail=True)
        ).included_prs(repo / "kbc")
        head = _git(repo, "rev-parse", "HEAD")
        # #1081 review B-1/NB-1: git author data is free text, never the PR author.
        assert result["change_description"] == f"PR #42 {head[:7]} by unknown: Fix orders"
        assert [w["code"] for w in result["warnings"]] == ["GH_UNAVAILABLE", "PR_INFO_FALLBACK"]
        assert result["prs"][0]["source"] == "commit"

    def test_gh_pr_view_is_retried(self, repo: Path, _no_sleep: list[float]) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        gh = FakeGh(VIEWS, view_failures=2)
        result = SyncReceiptService(ConfigStore(config_dir=repo / "cfg"), runner=gh).included_prs(
            repo / "kbc"
        )
        assert result["prs"][0] == {
            "number": 42,
            "login": "bob",
            "title": "Fix orders",
            "source": "gh_pr_view",
        }
        assert result["warnings"] == []
        assert len(_no_sleep) == 2

    def test_not_found_is_not_retried(self, repo: Path, _no_sleep: list[float]) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        gh = FakeGh(VIEWS, view_failures=5, view_error="HTTP 404: Not Found")
        SyncReceiptService(ConfigStore(config_dir=repo / "cfg"), runner=gh).included_prs(
            repo / "kbc"
        )
        assert _no_sleep == []
        assert len([c for c in gh.calls if c[1] == "pr"]) == 1

    def test_signed_out_gh_is_not_called_again(self, repo: Path, _no_sleep: list[float]) -> None:
        _ok_receipt(repo / "kbc", _git(repo, "rev-parse", "HEAD"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "state")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Merge pull request #41 from a/x")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        gh = FakeGh(fail=True)
        result = SyncReceiptService(ConfigStore(config_dir=repo / "cfg"), runner=gh).included_prs(
            repo / "kbc"
        )
        assert [p["number"] for p in result["prs"]] == [41, 42]
        assert _no_sleep == []
        # One `gh pr view`, then no gh call at all (no `gh api` either).
        assert gh.calls == [["gh", "pr", "view", "41", "--json", "number,title,author,body"]]

    @pytest.mark.parametrize("legacy", [False, True])
    def test_actor_from_pr_through_receipt_to_report(self, repo: Path, legacy: bool) -> None:
        from datetime import UTC, datetime

        from keboola_agent_cli.services.change_service import _pr_body
        from keboola_agent_cli.services.sync_report_service import _apply_evidence

        title = "[autonomous:claude:padak] Orders"
        view = {
            "number": 41,
            "title": title if legacy else "Orders",
            "author": {"login": "alice"},
            "body": "" if legacy else _pr_body(title, [], summary="Count paid orders."),
        }
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Merge pull request #41 from a/x")
        gh = FakeGh({41: view})
        root = repo / "kbc"
        description = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=gh
        ).included_prs(root)["change_description"]
        assert description.endswith("by alice: " + title)
        client = FakeClient(
            listing=[{"id": "keboola.ex-db", "configurations": [{"id": "abc", "version": 1}]}]
        )
        run, _ = _push(root, created=("abc",))
        result = push_with_receipt(_svc(client), run, _request(root, description))
        saved = json.loads((root / result["receipt"]["path"]).read_text())
        (row,) = _apply_evidence(root, datetime(2000, 1, 1, tzinfo=UTC), load_manifest(root), gh)
        assert (
            row["actor"]
            == saved["actor"]
            == {
                "mode": "autonomous",
                "agent": "claude",
                "delegated_by": "padak",
                "source": "self_declared",
            }
        )

    def test_empty_gh_answer_falls_back_to_the_github_api(self, repo: Path) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Merge pull request #18 from x/y")
        head = _git(repo, "rev-parse", "HEAD")
        pulls = {head: [{"number": 18, "title": "v5 schedule flow A", "user": {"login": "padak"}}]}
        # gh pr view exits 0 with no author or title: the E2E case had no warning at all.
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(pulls=pulls)
        ).included_prs(repo / "kbc")
        assert result["change_description"] == f"PR #18 {head[:7]} by padak: v5 schedule flow A"
        codes = [w["code"] for w in result["warnings"]]
        assert codes == ["GH_UNAVAILABLE", "PR_INFO_FALLBACK"]
        assert result["prs"][0]["source"] == "github_api"

    def test_merge_commit_owner_is_not_the_author(self, repo: Path) -> None:
        _git(
            repo,
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "Merge pull request #18 from keboola/v5-schedule",
            "-m",
            "v5 schedule flow A",
        )
        head = _git(repo, "rev-parse", "HEAD")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(fail=True)
        ).included_prs(repo / "kbc")
        # `keboola` owns the head repository; it did not write the PR (B-1).
        assert result["change_description"] == f"PR #18 {head[:7]} by unknown: v5 schedule flow A"

    def test_squash_noreply_email_is_not_trusted(self, repo: Path) -> None:
        _git(
            repo,
            "-c",
            "user.email=12345+alice@users.noreply.github.com",
            "-c",
            "user.name=Alice A",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "Fix orders (#42)",
        )
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(fail=True)
        ).included_prs(repo / "kbc")
        assert result["prs"][0]["login"] == ""
        assert result["prs"][0]["title"] == "Fix orders"

    def test_titles_and_logins_are_cleaned_and_capped(self, repo: Path) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        evil = {
            42: {
                "number": 42,
                "title": "Fix\x1b[31m \u202eorders\u202c\n" + "x" * 500,
                "author": {"login": "bob\u200f" + "y" * 300},
            }
        }
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(evil)
        ).included_prs(repo / "kbc")
        pr = result["prs"][0]
        assert not any(ord(ch) < 32 or ch in "\u202e\u202c\u200f" for ch in pr["title"])
        assert pr["title"].startswith("Fix [31m orders ")
        assert len(pr["title"]) == 200
        assert len(pr["login"]) == 100 and "\u200f" not in pr["login"]
        assert "\x1b" not in result["change_description"]

    def test_unknown_only_when_no_source_has_the_author(self, repo: Path) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Merge pull request #18 from x")
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh(fail=True)
        ).included_prs(repo / "kbc")
        assert " by unknown: " in result["change_description"]
        assert result["prs"][0]["source"] == "none"

    def test_record_of_a_no_op_apply_starts_the_range(self, repo: Path) -> None:
        """#1081 review NB-4 / Devin: a no-op apply leaves only Keboola's record."""
        root = repo / "kbc"
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Docs (#9)")
        no_op_sha = _git(repo, "rev-parse", "HEAD")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#41)")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix users (#42)")
        directory = record_ops.sync_directory(root)
        client = FakeClient()
        client.metadata[record_ops.record_key(directory)] = json.dumps(
            {"status": "ok", "source_sha": no_op_sha, "directory": directory, "no_op": True}
        )
        store = ConfigStore(config_dir=repo / "cfg")
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com", token="901-t", project_id=PROJECT_ID
            ),
        )
        service = SyncReceiptService(
            store,
            client_factory=lambda url, token: client,  # ty: ignore[invalid-argument-type]
            runner=FakeGh(VIEWS),
        )
        result = service.included_prs(root)
        # Not HEAD only (the first no-op left no file), and not #9 again.
        assert [p["number"] for p in result["prs"]] == [41, 42]
        assert result["since_sha"] == no_op_sha

    def test_unreadable_record_is_a_warning(self, repo: Path) -> None:
        root = repo / "kbc"
        _git(repo, "commit", "-q", "--allow-empty", "-m", "Fix orders (#42)")
        store = ConfigStore(config_dir=repo / "cfg")
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com", token="901-t", project_id=PROJECT_ID
            ),
        )

        def broken(url: str, token: str) -> Any:
            raise KeboolaApiError("down", status_code=503, error_code=ErrorCode.API_ERROR)

        result = SyncReceiptService(
            store, client_factory=broken, runner=FakeGh(VIEWS)
        ).included_prs(root)
        assert result["warnings"][0]["code"] == "RECEIPT_RECORD_UNREAD"
        assert [p["number"] for p in result["prs"]] == [42]

    def test_no_pr_describes_the_commit(self, repo: Path) -> None:
        result = SyncReceiptService(
            ConfigStore(config_dir=repo / "cfg"), runner=FakeGh()
        ).included_prs(repo / "kbc")
        assert result["prs"] == []
        assert (
            result["change_description"].startswith("Commit ")
            and "by Dev: pull" in result["change_description"]
        )

    def test_head_sha_outside_git_is_empty(self, tmp_path: Path) -> None:
        assert apply_ops.head_sha(tmp_path) == ""


class TestFinalize:
    def test_sets_state_persisted_on_the_named_receipt(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        _ok_receipt(root, "a" * 40)
        (_p, data) = receipts.latest(root) or (None, {})
        result = apply_ops.finalize(root, True, data["receipt"])
        assert result["status"] == "updated"
        assert (receipts.latest(root) or (None, {}))[1]["state_persisted"] is True
        assert apply_ops.finalize(root, True)["status"] == "unchanged"
        assert apply_ops.finalize(root, False)["state_persisted"] is False

    def test_unknown_or_unsafe_name_is_refused(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        with pytest.raises(ConfigError):
            apply_ops.finalize(root, True, "../manifest.json")

    def test_no_receipt(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        assert apply_ops.finalize(root, True)["status"] == "no_receipt"

    def test_last_successful_skips_partial_and_started(self, tmp_path: Path) -> None:
        root = tmp_path / "kbc"
        for minute, status in ((1, "ok"), (2, "partial"), (3, "started")):
            receipts.write_receipt(
                root, {"receipt": f"20261203T10{minute:02d}00Z-{minute:07d}.json", "status": status,
                       "source_sha": f"{minute:07d}"},
            )  # fmt: skip
        last = receipts.last_successful(root)
        assert last is not None and last["source_sha"] == "0000001"


# --------------------------------------------------------------------------- #
# Drift and report read the receipts
# --------------------------------------------------------------------------- #


class TestDriftIgnoresApplies:
    def test_a_version_an_apply_wrote_is_not_drift(self) -> None:
        history = [
            {"version": 5, "changeDescription": "Commit abc1234 by Dev: direct push"},
            {"version": 4, "changeDescription": "PRs #41, #42 abc1234 by alice, bob: x; y"},
        ]
        plain = pick_versions(history, recorded=3, since=None)
        assert [v["version"] for v in plain.picked] == [5]
        applied = AppliedVersions(active=True)
        applied.add({"c/1": [3, 5]})
        pick = pick_versions(history, recorded=3, since=None, applied=applied, key="c/1")
        assert pick.picked == [] and pick.git_only

    def test_report_parses_several_prs(self) -> None:
        match = _PR_IN_DESCRIPTION.search("PRs #41, #42 abc1234 by alice, bob: x")
        assert match is not None
        assert match.group("number") == "41" and match.group("sha") == "abc1234"
        single = _PR_IN_DESCRIPTION.search("PR #12 abc1234 by dev: apply")
        assert single is not None and single.group("login") == "dev"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _invoke(store_dir: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config-dir", str(store_dir), *args])


class TestCli:
    def test_finalize_json(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        _ok_receipt(root, "a" * 40)
        out = _invoke(tmp_path / "cfg", "--json", "sync", "receipt", "finalize", "-d", str(root))
        assert out.exit_code == 0, out.output
        assert json.loads(out.stdout)["data"]["state_persisted"] is True
        out = _invoke(
            tmp_path / "cfg", "--json", "sync", "receipt", "finalize", "--not-persisted",
            "--receipt", "20991231T000000Z-0000000.json", "-d", str(root),
        )  # fmt: skip
        assert out.exit_code == 5

    def test_recover_ambiguous_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        service = MagicMock()
        service.recover.return_value = {
            "status": "blocked", "receipt": "r.json", "source_sha": "abc", "record_status": "started",
            "items": [{"action": "ambiguous", "component_id": "c", "path": "p", "message": "two"}],
            "errors": [{"error_code": "SYNC_CONFLICT", "message": "two"}], "summary": {},
        }  # fmt: skip
        monkeypatch.setattr(
            "keboola_agent_cli.cli.SyncReceiptService", lambda **_: service, raising=False
        )
        out = _invoke(store.config_dir, "sync", "recover", "-p", "prod", "-d", str(tmp_path))
        assert out.exit_code == 1, out.output
        assert service.recover.call_args.kwargs == {"dry_run": False}

    def test_push_passes_the_included_prs(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        mock_sync = MagicMock()
        mock_sync.push.return_value = {
            "status": "no_changes",
            "created": 0,
            "updated": 0,
            "deleted": 0,
            "errors": [],
        }
        with patch("keboola_agent_cli.cli.SyncService", return_value=mock_sync):
            out = _invoke(
                store.config_dir, "--json", "sync", "push", "-p", "prod", "-d", str(tmp_path),
                "--included-pr", "41", "--included-pr", "42",
            )  # fmt: skip
        assert out.exit_code == 0, out.output
        assert mock_sync.push.call_args.kwargs["included_prs"] == [41, 42]

    def test_permissions_are_registered(self) -> None:
        from keboola_agent_cli.permissions import OPERATION_REGISTRY

        assert OPERATION_REGISTRY["sync.recover"] == "write"
        assert OPERATION_REGISTRY["sync.receipt.prs"] == "read"
        assert OPERATION_REGISTRY["sync.receipt.finalize"] == "write"
