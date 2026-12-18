"""Review fixes of the apply receipts and recovery (#1079: B-1, NB-1/2/7/8/9, Devin findings).

Each test fails on the code before the fix. Fakes come from
``test_sync_apply_receipt``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest

from keboola_agent_cli.constants import APPLY_RECORD_MAX_CHARS
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.services import _sync_apply_receipt as apply_ops
from keboola_agent_cli.services import _sync_apply_record as record_ops
from keboola_agent_cli.services._drift_scan import pick_versions
from keboola_agent_cli.services._sync_apply_receipt import push_with_receipt, recovery_need
from keboola_agent_cli.services._sync_models import PENDING_CREATES_KEY
from keboola_agent_cli.services._sync_push_ops import PushPlan
from keboola_agent_cli.services._sync_unapplied import unapplied_errors
from keboola_agent_cli.sync import apply_receipt as receipts
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

from .test_sync_apply_receipt import (
    NEW,
    ORDERS,
    PROJECT_ID,
    FakeClient,
    FakeSync,
    _push,
    _recover_service,
    _request,
    _svc,
    _tree,
)

STARTED = "2026-12-03T10:00:00+00:00"


def _killed(listing: list[dict[str, Any]]) -> FakeClient:
    return FakeClient(
        record={"status": "started", "receipt": "r.json", "started_at": STARTED},
        listing=listing,
    )


ADDED_NEW = {
    "changes": [
        {"change_type": "added", "component_id": "keboola.ex-db", "config_id": "",
         "config_name": "new-orders", "path": NEW},
    ]
}  # fmt: skip


def _configs(*configs: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"id": "keboola.ex-db", "configurations": list(configs)}]


class TestRecoverWindow:
    @pytest.mark.parametrize("created", ["2026-12-03T09:59:59+00:00", "2026-12-03T09:59:00+00:00"])
    def test_a_config_created_just_before_the_runner_start_is_adopted(
        self, tmp_path: Path, created: str
    ) -> None:
        # B-1: server second precision and clock skew put `created` before `started`.
        root = _tree(tmp_path / "kbc")
        client = _killed(_configs({"id": "abc", "name": "new-orders", "created": created}))
        result = _recover_service(tmp_path, client, FakeSync(ADDED_NEW)).recover("prod", root)
        (item,) = result["items"]
        assert item["action"] == "adopt" and item["config_id"] == "abc"
        assert "heuristic" in item["message"]

    def test_a_config_older_than_the_window_is_never_adopted(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = _killed(
            _configs({"id": "old", "name": "new-orders", "created": "2026-12-03T09:40:00+00:00"})
        )
        result = _recover_service(tmp_path, client, FakeSync(ADDED_NEW)).recover("prod", root)
        assert [i["action"] for i in result["items"]] == ["not_created"]

    def test_a_config_without_a_creation_time_is_never_guessed(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = _killed(_configs({"id": "x", "name": "new-orders"}))
        result = _recover_service(tmp_path, client, FakeSync(ADDED_NEW)).recover("prod", root)
        assert result["status"] == "blocked"
        assert client.writes == []


class TestRecoverRows:
    ROW: ClassVar[dict[str, Any]] = {
        "changes": [
            {"change_type": "added", "component_id": "keboola.ex-db", "config_id": "",
             "is_row": True, "parent_config_id": "201", "parent_path": ORDERS,
             "config_name": "r", "path": "rows/r"},
        ]
    }  # fmt: skip

    def _rows(self, *rows: dict[str, Any]) -> list[dict[str, Any]]:
        return _configs({"id": "201", "name": "orders", "rows": list(rows)})

    def test_a_row_older_than_the_run_is_not_adopted(self, tmp_path: Path) -> None:
        # NB-2: rows were adopted by name with no time window.
        root = _tree(tmp_path / "kbc")
        client = _killed(self._rows({"id": "r1", "name": "r", "created": "2025-01-01T00:00:00Z"}))
        result = _recover_service(tmp_path, client, FakeSync(self.ROW)).recover("prod", root)
        assert [i["action"] for i in result["items"]] == ["not_created"]

    def test_a_row_created_in_the_run_is_adopted(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = _killed(self._rows({"id": "r1", "name": "r", "created": "2026-12-03T10:01:00Z"}))
        result = _recover_service(tmp_path, client, FakeSync(self.ROW)).recover("prod", root)
        (item,) = result["items"]
        assert item["action"] == "adopt" and item["row_id"] == "r1"
        entry = next(e for e in load_manifest(root).configurations if e.id == "201")
        assert entry.metadata[PENDING_CREATES_KEY] == {"rows/r": "r1"}

    def test_a_row_without_a_creation_time_blocks(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = _killed(self._rows({"id": "r1", "name": "r"}))
        result = _recover_service(tmp_path, client, FakeSync(self.ROW)).recover("prod", root)
        assert result["status"] == "blocked"


class TestUnknownOutcome:
    def test_a_lost_answer_without_a_recorded_id_keeps_the_guard_armed(
        self, tmp_path: Path
    ) -> None:
        # NB-1: a data-app create timed out (its id is the Data Science API's).
        root = _tree(tmp_path / "kbc")
        client = FakeClient()
        lost = {
            "change_type": "added",
            "component_id": "keboola.data-apps",
            "config_id": "",
            "message": "Read timeout",
            "error_code": "TIMEOUT",
        }
        run, _ = _push(root, result={"status": "pushed", "errors": [lost], "pushed_details": []})
        push_with_receipt(_svc(client), run, _request(root))
        record = client.record
        assert record is not None and record["unknown_outcome"] is True
        need = recovery_need(record, load_manifest(root), None)
        assert need is not None and need.by_name
        run2, calls = _push(root)
        with pytest.raises(KeboolaApiError) as caught:
            push_with_receipt(_svc(client), run2, _request(root))
        assert caught.value.error_code == ErrorCode.APPLY_RECOVERY_REQUIRED and calls == []

    def test_a_lost_answer_with_a_recorded_id_is_listed_as_unknown(self, tmp_path: Path) -> None:
        # #926: the id was saved before the POST; the receipt names it, outcome unknown.
        root = _tree(tmp_path / "kbc")
        client = FakeClient(listing=_configs({"id": "planned"}))
        lost = {
            "change_type": "added",
            "component_id": "keboola.ex-db",
            "config_id": "",
            "message": "Read timeout",
            "error_code": "TIMEOUT",
        }

        def run() -> dict[str, Any]:
            manifest = load_manifest(root)
            manifest.branches[0].metadata[PENDING_CREATES_KEY] = {f"keboola.ex-db/{NEW}": "planned"}
            save_manifest(root, manifest)
            return {"status": "pushed", "errors": [lost], "pushed_details": []}

        push_with_receipt(_svc(client), run, _request(root))
        record = client.record
        assert record is not None and not record.get("unknown_outcome")
        (item,) = record["created"]
        assert item["config_id"] == "planned" and item["outcome"] == "unknown"
        # The commit-back lost it: the guard stays armed.
        manifest = load_manifest(root)
        manifest.branches[0].metadata.pop(PENDING_CREATES_KEY)
        save_manifest(root, manifest)
        run2, calls = _push(root)
        with pytest.raises(KeboolaApiError):
            push_with_receipt(_svc(client), run2, _request(root))
        assert calls == []

    def test_a_push_that_raised_part_way_needs_recovery_by_name(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()

        def run() -> dict[str, Any]:
            raise KeboolaApiError("Gateway timeout", 504, ErrorCode.API_ERROR)

        with pytest.raises(KeboolaApiError):
            push_with_receipt(_svc(client), run, _request(root))
        record = client.record
        assert record is not None and record["status"] == "failed" and record["unknown_outcome"]

    def test_an_encryption_failure_wrote_nothing(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient()

        def run() -> dict[str, Any]:
            raise KeboolaApiError("no", 400, ErrorCode.ENCRYPTION_FAILED)

        with pytest.raises(KeboolaApiError):
            push_with_receipt(_svc(client), run, _request(root))
        assert client.record is not None and not client.record.get("unknown_outcome")


class TestDriftVersions:
    def test_a_ui_edit_described_as_a_pr_is_still_drift(self, tmp_path: Path) -> None:
        # NB-7: with receipts, `PR #1 ...` typed in the UI is no longer git's.
        root = tmp_path / "kbc"
        receipts.write_receipt(
            root,
            {"receipt": "20261203T100000Z-aaaaaaa.json", "status": "ok",
             "versions": {"keboola.ex-db/201": [3, 4]}},
        )  # fmt: skip
        applied = record_ops.applied_versions(FakeClient(), root)
        history = [
            {"version": 5, "changeDescription": "PR #1 abc1234 by mallory: nothing to see"},
            {"version": 4, "changeDescription": "PR #41 abc1234 by alice: real apply"},
        ]
        pick = pick_versions(history, 3, None, applied, "keboola.ex-db/201")
        assert [v["version"] for v in pick.picked] == [5]
        # Without receipts the legacy description rule still applies.
        legacy = record_ops.applied_versions(FakeClient(), tmp_path / "empty")
        assert pick_versions(history, 3, None, legacy, "keboola.ex-db/201").picked == []

    def test_the_record_covers_an_apply_whose_commit_back_was_lost(self, tmp_path: Path) -> None:
        client = FakeClient(record={"status": "ok", "versions": {"c/1": [0, 2]}})
        applied = record_ops.applied_versions(client, tmp_path)
        assert applied.active and applied.holds("c/1", 2) and not applied.holds("c/1", 3)

    def test_the_receipt_excludes_concurrent_ui_write(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")

        class Listing(FakeClient):
            calls = 0

            def list_components_with_configs(self, branch_id: Any = None) -> Any:
                Listing.calls += 1
                version = 3 if Listing.calls == 1 else 5
                return _configs({"id": "201", "version": version})

        client = Listing()
        change = {"change_type": "modified", "component_id": "keboola.ex-db", "config_id": "201"}
        run, _ = _push(root, result={"status": "pushed", "errors": [], "pushed_details": [change]})
        push_with_receipt(_svc(client), run, _request(root))
        assert client.record is not None
        assert client.record["versions"] == {}
        client = Listing()
        Listing.calls = 0
        change["written_version"] = 4
        push_with_receipt(_svc(client), run, _request(root))
        assert client.record["versions"] == {"keboola.ex-db/201": [3, 4]}


class TestRecordScope:
    def test_another_directory_has_its_own_record(self) -> None:
        # NB-8: two sync directories of one project never share a record.
        assert record_ops.record_key(".") == record_ops.RECORD_KEY
        assert record_ops.record_key("a") != record_ops.record_key("b")
        client = FakeClient()
        record_ops.write_record(client, {"directory": "a", "status": "started"})
        assert record_ops.read_record(client, "a") is not None
        assert record_ops.read_record(client, "b") is None
        assert record_ops.read_record(client, ".") is None

    def test_a_record_of_another_project_is_not_this_trees(self) -> None:
        client = FakeClient(record={"status": "started", "project_id": 999})
        assert record_ops.read_record(client, ".", PROJECT_ID) is None

    def test_a_tree_of_another_project_writes_no_record(self, tmp_path: Path) -> None:
        # Devin 4786817277: the project check runs before any record is written.
        root = _tree(tmp_path / "kbc")
        manifest = load_manifest(root)
        manifest.project.id = 999
        save_manifest(root, manifest)
        client = FakeClient()
        run, calls = _push(root)
        with pytest.raises(ConfigError):
            push_with_receipt(_svc(client), run, _request(root))
        assert client.writes == [] and calls == []


class TestRecordSize:
    def test_a_huge_apply_still_fits_one_metadata_value(self) -> None:
        # NB-9: Storage refuses a metadata value over 65535 characters.
        created = [
            {"component_id": "keboola.ex-db", "config_id": "x" * 40 + str(i), "path": "p" * 200}
            for i in range(5000)
        ]
        versions = {f"keboola.ex-db/{'y' * 40}{i}": [i, i + 1] for i in range(5000)}
        record = record_ops.compact_record(
            {"created": created, "versions": versions, "change_description": "é" * 5000}
        )
        assert len(record_ops.encode_record(record)) <= APPLY_RECORD_MAX_CHARS < 65535
        assert record["truncated"] and record["versions_truncated"]
        need = recovery_need({**record, "status": "ok"}, load_manifest_stub(), None)
        assert need is not None and need.by_name

    def test_a_too_large_record_write_stops_before_the_push(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        client = FakeClient(fail_write=True)
        run, calls = _push(root)
        with pytest.raises(KeboolaApiError):
            push_with_receipt(_svc(client), run, _request(root))
        assert calls == []


def load_manifest_stub() -> Any:
    from .test_sync_apply_receipt import _manifest

    return _manifest()


class TestDevinFindings:
    def test_recover_never_adopts_a_data_app(self, tmp_path: Path) -> None:
        # 4786817584: push cannot adopt a data app by a pending id.
        root = _tree(tmp_path / "kbc")
        client = FakeClient(
            record={
                "status": "ok",
                "receipt": "r.json",
                "created": [{"component_id": "keboola.data-apps", "config_id": "app", "path": NEW}],
            },
            listing=[{"id": "keboola.data-apps", "configurations": [{"id": "app"}]}],
        )
        result = _recover_service(tmp_path, client).recover("prod", root)
        assert result["status"] == "blocked"
        (item,) = result["items"]
        assert item["action"] == "manual" and "data app" in item["message"]
        assert PENDING_CREATES_KEY not in load_manifest(root).branches[0].metadata
        assert client.writes == []

    def test_reconcile_pushes_skip_the_guard(self, tmp_path: Path) -> None:
        # 4786818203: a reconcile scratch tree must not be judged by the guard.
        root = _tree(tmp_path / "kbc")
        client = FakeClient(record={"status": "started", "receipt": "r.json"})
        run, calls = _push(root)
        request = apply_ops.ReceiptRequest("prod", root, None, None, (), guard=False)
        push_with_receipt(_svc(client), run, request)
        assert calls == [1]

    def test_a_created_config_deleted_since_needs_no_recovery(self, tmp_path: Path) -> None:
        # 4786818455: accepted by a Drift PR, gone from Keboola and from the tree.
        root = _tree(tmp_path / "kbc")
        record = {
            "status": "ok",
            "receipt": "r.json",
            "created": [{"component_id": "keboola.ex-db", "config_id": "abc", "path": NEW}],
        }
        run, calls = _push(root)
        push_with_receipt(_svc(FakeClient(record=record, listing=[])), run, _request(root))
        assert calls == [1]

    def test_a_listing_failure_keeps_the_guard_armed(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        record = {
            "status": "ok",
            "receipt": "r.json",
            "created": [{"component_id": "keboola.ex-db", "config_id": "abc", "path": NEW}],
        }
        client = FakeClient(record=record)
        client.list_components_with_configs = MagicMock(  # type: ignore[method-assign]
            side_effect=KeboolaApiError("down", 503, ErrorCode.API_ERROR)
        )
        run, calls = _push(root)
        with pytest.raises(KeboolaApiError):
            push_with_receipt(_svc(client), run, _request(root))
        assert calls == []

    def test_a_held_back_conflict_makes_the_apply_partial(self, tmp_path: Path) -> None:
        # 4786818733: a conflict skip left the PR's edit unapplied.
        root = _tree(tmp_path / "kbc")
        plan = PushPlan(
            changes=[],
            skipped=[
                {"change_type": "conflict", "component_id": "c", "config_id": "1", "path": "x/y"},
                {"change_type": "remote_modified", "component_id": "c", "config_id": "2"},
            ],
            skipped_deletions=[],
        )
        assert plan.report()["skipped_conflicts"] == 1

        def unapplied(tree: Path, branch_id: int | None) -> list[dict[str, Any]]:
            service = MagicMock()
            service._resolve_source_branch_path.return_value = "main"
            return unapplied_errors(service, plan, {}, load_manifest(tree), tree, branch_id)

        errors = unapplied(root, None)
        assert [(e["config_id"], e["error_code"]) for e in errors] == [("1", "SYNC_CONFLICT")]
        # A stale dev branch must not report success or suggest production reconcile.
        dev_errors = unapplied(root, 4242)
        assert [e["error_code"] for e in dev_errors] == ["SYNC_CONFLICT"]
        assert "dev branch 4242" in dev_errors[0]["message"]
        assert "reconcile" not in dev_errors[0]["message"]
        assert unapplied(_tree(tmp_path / "plain", False), None) == []
        client = FakeClient()
        result = {"status": "no_changes", "errors": errors, "skipped_conflicts": 1}
        run, _ = _push(root, result=result)
        out = push_with_receipt(_svc(client), run, _request(root))
        assert out["receipt"]["status"] == "partial"
        assert "sync reconcile" in out["errors"][0]["message"]
        assert receipts.last_successful(root) is None  # the PR is named again next time
        data = json.loads((root / out["receipt"]["path"]).read_text("utf-8"))
        assert [c["config_id"] for c in data["configs"]] == ["1"]  # the job summary names it

    def test_another_branchs_files_do_not_make_the_apply_partial(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        result = {
            "status": "pushed",
            "errors": [],
            "pushed_details": [],
            "orphaned": [{"component_id": "c", "config_id": "1"}],
        }
        run, _ = _push(root, result=result)
        out = push_with_receipt(_svc(FakeClient()), run, _request(root))
        assert out["receipt"]["status"] == "ok"

    def test_finalize_writes_only_the_file_it_read(self, tmp_path: Path) -> None:
        # 4786819676: the JSON names another destination; it is never written.
        root = _tree(tmp_path / "kbc")
        name = "20261203T100000Z-abcdef1.json"
        receipts.write_receipt(root, {"receipt": name, "status": "ok"})
        path = receipts.receipts_dir(root) / name
        data = json.loads(path.read_text("utf-8"))
        data["receipt"] = "../manifest.json"
        path.write_text(json.dumps(data), "utf-8")
        before = (root / ".keboola" / "manifest.json").read_bytes()
        result = apply_ops.finalize(root, True, name)
        assert result["status"] == "updated"
        assert json.loads(path.read_text("utf-8"))["state_persisted"] is True
        assert (root / ".keboola" / "manifest.json").read_bytes() == before

    def test_finalize_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        name = "20261203T100000Z-abcdef1.json"
        receipts.write_receipt(root, {"receipt": name, "status": "ok"})
        path = receipts.receipts_dir(root) / name
        before = path.read_bytes()
        result = apply_ops.finalize(root, True, name, dry_run=True)
        assert result["status"] == "dry_run" and result["would_change"] is True
        assert path.read_bytes() == before

    def test_a_symlinked_receipt_is_never_written(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "kbc")
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"receipt": "x", "status": "ok"}), "utf-8")
        directory = receipts.receipts_dir(root)
        directory.mkdir(parents=True)
        link = directory / "20261203T100000Z-abcdef1.json"
        try:
            link.symlink_to(outside)
        except OSError:
            pytest.skip("symbolic links are not available")
        with pytest.raises(ValueError):
            receipts.write_receipt(root, {"receipt": link.name, "status": "ok"})
        with pytest.raises(ConfigError):
            apply_ops.finalize(root, True, link.name)
        assert json.loads(outside.read_text("utf-8"))["receipt"] == "x"


def test_created_ids_of_a_partial_push_are_recorded(tmp_path: Path) -> None:
    root = _tree(tmp_path / "kbc")
    client = FakeClient(listing=_configs({"id": "abc", "version": 1}))
    run, _ = _push(root, created=("abc",))
    push_with_receipt(_svc(client), run, _request(root))
    data = (receipts.latest(root) or (None, {}))[1]
    (item,) = data["configs"]
    assert item["config_id"] == "abc" and item["version"] == 1
    assert data["versions"] == {"keboola.ex-db/abc": [0, 1]}
