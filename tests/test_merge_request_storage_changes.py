"""Storage changes of a merge request's source branch (DMD-3542).

`merge-request detail` reads `GET /v2/storage/branch/{id}/changes/tables` and
reports how the branch's tables differ from production. Warning only: the
section never changes `mergeable`, never fails the detail, and in human mode
its removedInProduction warnings open a Next line that recommends the merge.
Runs through the real HTTP layer with server-shaped payloads (RFC
storage-changes-v2, "API contract").
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.commands._merge_request_render import removed_in_production_prefix
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services._merge_request_storage_changes import (
    DELETED_IN_BRANCH_SENTENCE,
    NOT_TRACKED_SENTENCE,
    REMOVED_IN_PRODUCTION_SENTENCE,
    STORAGE_CHANGES_CAP,
    summarize,
)

STACK = "https://connection.keboola.com"
TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
MR = f"{STACK}/v2/storage/merge-request/7"
CHANGES = f"{STACK}/v2/storage/branch/123/changes/tables"
SINCE = "2027-01-12T09:30:00+0100"
VIEWER = {"isCreator": True, "hasApproved": False}
DEV_ALLOWED = ["request_review", "update", "resolve_conflicts"]
APPROVED_ALLOWED = ["request_changes", "merge", "update", "resolve_conflicts"]


def _entry(table_id: str, change_type: str) -> dict[str, Any]:
    bucket_id, _, name = table_id.rpartition(".")
    return {
        "id": table_id,
        "name": name,
        "displayName": name,
        "bucket": {"id": bucket_id, "name": bucket_id.split(".", 1)[1], "displayName": "x"},
        "changeType": change_type,
        "isTyped": True,
        "origin": "pulled",
        "summary": {"addedColumns": 1, "removedColumns": 0},
        "columns": [],
        "primaryKey": [],
    }


ALL_TYPES = {
    "tablesTrackedSince": SINCE,
    "tables": [
        _entry("in.c-a.new1", "new"),
        _entry("in.c-a.mod1", "modified"),
        _entry("in.c-a.gone_branch", "deleted"),
        _entry("in.c-a.gone_prod", "removedInProduction"),
        _entry("in.c-a.new2", "new"),
    ],
}


def _mr(state: str, derived: str, allowed: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "title": "T",
        "state": state,
        "derivedState": derived,
        "branches": {"branchFromId": 123, "branchIntoId": 1},
        "viewer": VIEWER,
        "allowedActions": allowed,
        **extra,
    }


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(KeboolaClient, "has_feature", lambda self, name: True)
    store = ConfigStore(config_dir=tmp_path)
    store.add_project("p", ProjectConfig(stack_url=STACK, token=TOKEN, project_id=1))
    return tmp_path


def _invoke(config_dir, *, json_mode: bool) -> Any:
    args = ["--config-dir", str(config_dir)] + (["--json"] if json_mode else [])
    args += ["merge-request", "detail", "--project", "p", "--merge-request-id", "7"]
    return CliRunner().invoke(app, args)


def _detail(
    config_dir, httpx_mock, mr: dict[str, Any], changes: Any = None, *, json_mode: bool, **kw: Any
) -> Any:
    httpx_mock.add_response(method="GET", url=MR, json=mr)
    httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[], is_optional=True)
    if changes is not None:
        httpx_mock.add_response(method="GET", url=CHANGES, json=changes, **kw)
    return _invoke(config_dir, json_mode=json_mode)


def _data(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["data"]


def _flat(text: str) -> str:
    return " ".join(text.split())


class TestSummarize:
    def test_all_four_types(self) -> None:
        section = summarize(ALL_TYPES)
        assert section["available"] is True
        assert section["unavailable_reason"] is None
        assert section["tracked"] is True
        assert section["tables_tracked_since"] == SINCE
        assert section["counts"] == {
            "new": 2,
            "modified": 1,
            "deleted": 1,
            "removedInProduction": 1,
        }
        assert section["tables"] == {
            "new": ["in.c-a.new1", "in.c-a.new2"],
            "modified": ["in.c-a.mod1"],
            "deleted": ["in.c-a.gone_branch"],
            "removedInProduction": ["in.c-a.gone_prod"],
        }
        assert section["truncated"] is False
        assert section["cap"] == STORAGE_CHANGES_CAP == 20
        assert section["warnings"] == [
            {
                "code": "TABLE_REMOVED_IN_PRODUCTION",
                "table_id": "in.c-a.gone_prod",
                "message": "Table in.c-a.gone_prod was pulled from production and later deleted "
                "there. The merged configurations will not find it in production.",
            },
            {
                "code": "TABLE_DELETED_IN_BRANCH",
                "table_id": "in.c-a.gone_branch",
                "message": "Table in.c-a.gone_branch was deleted in the branch. Merging does not "
                "delete it in production.",
            },
        ]

    def test_empty_tracked_branch(self) -> None:
        section = summarize({"tablesTrackedSince": SINCE, "tables": []})
        assert section["counts"] == {
            "new": 0,
            "modified": 0,
            "deleted": 0,
            "removedInProduction": 0,
        }
        assert section["warnings"] == []

    def test_untracked_branch(self) -> None:
        section = summarize({"tablesTrackedSince": None, "tables": [_entry("in.c-a.t", "new")]})
        assert section["tracked"] is False
        assert section["tables_tracked_since"] is None
        assert section["warnings"] == [
            {
                "code": "BRANCH_NOT_TRACKED",
                "table_id": None,
                "message": "This branch was created before removed tables were tracked, so tables "
                "removed in the branch or in production are not reported.",
            }
        ]
        assert section["warnings"][0]["message"] == NOT_TRACKED_SENTENCE

    def test_older_stack_without_the_key_is_unknown(self) -> None:
        # Before storage-changes v2 the response had no tablesTrackedSince key:
        # tracking is unknown, and the "created before tracking" sentence would be false.
        section = summarize({"tables": [_entry("in.c-a.t", "modified")]})
        assert section["available"] is True
        assert section["tracked"] is None
        assert section["tables_tracked_since"] is None
        assert section["warnings"] == []

    def test_unknown_change_type_is_kept_without_warning(self) -> None:
        section = summarize(
            {"tablesTrackedSince": SINCE, "tables": [_entry("in.c-a.x", "renamedSomehow")]}
        )
        assert section["counts"]["renamedSomehow"] == 1
        assert section["tables"]["renamedSomehow"] == ["in.c-a.x"]
        assert section["warnings"] == []

    def test_cap_keeps_full_counts(self) -> None:
        tables = [_entry(f"in.c-a.n{i}", "new") for i in range(25)]
        tables += [_entry(f"in.c-a.r{i}", "removedInProduction") for i in range(22)]
        section = summarize({"tablesTrackedSince": SINCE, "tables": tables})
        assert section["counts"]["new"] == 25
        assert len(section["tables"]["new"]) == 20
        assert section["counts"]["removedInProduction"] == 22
        assert len(section["tables"]["removedInProduction"]) == 20
        assert section["truncated"] is True
        # One warning per listed table: within the cap.
        assert len(section["warnings"]) == 20

    def test_warning_order_follows_the_endpoint(self) -> None:
        tables = [
            _entry("in.c-a.d1", "deleted"),
            _entry("in.c-a.r2", "removedInProduction"),
            _entry("in.c-a.r1", "removedInProduction"),
        ]
        section = summarize({"tablesTrackedSince": SINCE, "tables": tables})
        assert [w["table_id"] for w in section["warnings"]] == [
            "in.c-a.r2",
            "in.c-a.r1",
            "in.c-a.d1",
        ]

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            ([], "unexpected response: a list, not an object"),
            ({"tablesTrackedSince": SINCE}, "unexpected response: no list of tables"),
            ({"tablesTrackedSince": 5, "tables": []}, "unexpected response: tablesTrackedSince"),
        ],
    )
    def test_unexpected_payload_is_unavailable(self, payload: Any, reason: str) -> None:
        section = summarize(payload)
        assert section["available"] is False
        assert section["unavailable_reason"].startswith(reason)

    def test_sentences_are_the_approved_wording(self) -> None:
        assert REMOVED_IN_PRODUCTION_SENTENCE.format(id="T") == (
            "Table T was pulled from production and later deleted there. "
            "The merged configurations will not find it in production."
        )
        assert DELETED_IN_BRANCH_SENTENCE.format(id="T") == (
            "Table T was deleted in the branch. Merging does not delete it in production."
        )


class TestDetailJson:
    def test_section_is_in_the_detail(self, config_dir, httpx_mock) -> None:
        mr = _mr("approved", "approved", APPROVED_ALLOWED)
        data = _data(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=True))
        section = data["storage_changes"]
        assert section["available"] is True
        assert section["counts"]["removedInProduction"] == 1
        # Warning only: removedInProduction does not block.
        assert data["mergeable"] is True
        assert data["merge_blockers"] == []
        assert "merge" in data["allowed_actions"]

    @pytest.mark.parametrize("state", ["published", "canceled", "in_merge"])
    def test_not_read_for_a_terminal_merge_request(self, config_dir, httpx_mock, state) -> None:
        # No mock for CHANGES: pytest-httpx fails the test on any request to it.
        data = _data(_detail(config_dir, httpx_mock, _mr(state, state, []), json_mode=True))
        assert "storage_changes" in data
        assert data["storage_changes"] is None

    @pytest.mark.parametrize(
        ("status", "reason"),
        [
            (404, "HTTP 404: "),
            (403, "HTTP 403: "),
            (400, "HTTP 400: "),
        ],
    )
    def test_endpoint_error_never_fails_the_detail(
        self, config_dir, httpx_mock, status, reason
    ) -> None:
        httpx_mock.add_response(method="GET", url=MR, json=_mr("development", "x", DEV_ALLOWED))
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_response(
            method="GET", url=CHANGES, status_code=status, json={"error": "No route", "code": 1}
        )
        data = _data(_invoke(config_dir, json_mode=True))
        section = data["storage_changes"]
        assert section["available"] is False
        assert section["unavailable_reason"].startswith(reason)
        assert section["unavailable_error"]["status_code"] == status
        assert section["counts"] == {} and section["tables"] == {} and section["warnings"] == []

    def test_project_without_branched_storage_does_not_apply(self, config_dir, httpx_mock) -> None:
        # Connection's TableChangesRequireBranchedStorageException, as serialized.
        body = {
            "error": "Table changes are only available in projects with branched storage.",
            "code": "storage.tables.changesRequireBranchedStorage",
            "status": "error",
            "exceptionId": "exception-abc",
        }
        mr = _mr("approved", "approved", APPROVED_ALLOWED)
        httpx_mock.add_response(method="GET", url=MR, json=mr)
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_response(method="GET", url=CHANGES, status_code=400, json=body)
        section = _data(_invoke(config_dir, json_mode=True))["storage_changes"]
        assert section["available"] is False
        assert section["unavailable_reason"] == (
            "Storage Changes apply only to projects with branched storage."
        )
        assert section["unavailable_error"]["api_error_code"] == (
            "storage.tables.changesRequireBranchedStorage"
        )
        assert section["warnings"] == []

    def test_other_400_stays_a_failure(self, config_dir, httpx_mock) -> None:
        body = {
            "error": "Not on default branch",
            "code": "storage.tables.changesNotAvailableOnDefaultBranch",
        }
        httpx_mock.add_response(method="GET", url=MR, json=_mr("development", "x", DEV_ALLOWED))
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_response(method="GET", url=CHANGES, status_code=400, json=body)
        section = _data(_invoke(config_dir, json_mode=True))["storage_changes"]
        assert section["unavailable_reason"].startswith("HTTP 400: ")

    def test_network_error_never_fails_the_detail(
        self, config_dir, httpx_mock, monkeypatch
    ) -> None:
        monkeypatch.setattr("keboola_agent_cli.http_base.time.sleep", lambda *_: None)
        httpx_mock.add_response(method="GET", url=MR, json=_mr("development", "x", DEV_ALLOWED))
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_exception(
            httpx.ConnectError("refused"), method="GET", url=CHANGES, is_reusable=True
        )
        data = _data(_invoke(config_dir, json_mode=True))
        section = data["storage_changes"]
        assert section["available"] is False
        assert section["unavailable_reason"].startswith("network error: ")

    def test_no_source_branch(self, config_dir, httpx_mock) -> None:
        mr = _mr("development", "x", DEV_ALLOWED)
        mr["branches"] = {}
        data = _data(_detail(config_dir, httpx_mock, mr, json_mode=True))
        assert data["storage_changes"]["available"] is False
        assert data["storage_changes"]["unavailable_reason"] == (
            "the merge request names no source branch"
        )


class TestDetailHuman:
    def test_section(self, config_dir, httpx_mock) -> None:
        mr = _mr("development", "in_development", DEV_ALLOWED)
        out = _flat(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=False).output)
        assert (
            f"Storage changes (tracked since {SINCE}): 2 new, 1 modified, 1 deleted in branch, "
            "1 removed in production" in out
        )
        assert "New: in.c-a.new1, in.c-a.new2" in out
        assert "Removed in production: in.c-a.gone_prod" in out
        assert "Warning: Table in.c-a.gone_prod was pulled from production" in out
        assert "Warning: Table in.c-a.gone_branch was deleted in the branch." in out

    def test_no_merge_recommended_keeps_the_next_line(self, config_dir, httpx_mock) -> None:
        mr = _mr("development", "in_development", DEV_ALLOWED)
        out = _flat(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=False).output)
        assert (
            "Next: `merge-request request-review` | `merge-request update` | "
            "`merge-request conflicts`" in out
        )

    def test_merge_recommended_opens_with_the_warning(self, config_dir, httpx_mock) -> None:
        mr = _mr("approved", "approved", APPROVED_ALLOWED)
        out = _flat(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=False).output)
        assert (
            "Next: Table in.c-a.gone_prod was pulled from production and later deleted there. "
            "The merged configurations will not find it in production. "
            "`merge-request request-changes` | `merge-request merge`" in out
        )

    def test_merge_in_progress_sentence_gets_the_warning(self, config_dir, httpx_mock) -> None:
        mr = _mr("approved", "approved", APPROVED_ALLOWED, mergeBlockers=["merge_in_progress"])
        out = _flat(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=False).output)
        assert (
            "Next: Table in.c-a.gone_prod was pulled from production and later deleted there. "
            "The merged configurations will not find it in production. "
            "Another merge request of this project is being merged" in out
        )

    @pytest.mark.parametrize(
        "blockers", [["conflicts"], ["approvals"], ["state"], ["review_not_requested"], ["x"]]
    )
    def test_blocked_merge_gets_no_prefix(self, config_dir, httpx_mock, blockers) -> None:
        mr = _mr("approved", "approved", APPROVED_ALLOWED, mergeBlockers=blockers)
        out = _flat(_detail(config_dir, httpx_mock, mr, ALL_TYPES, json_mode=False).output)
        next_line = out[out.index("Next:") :]
        assert "was pulled from production" not in next_line
        # Still listed in the section.
        assert "Warning: Table in.c-a.gone_prod was pulled from production" in out

    def test_live_conflict_gets_no_prefix(self, config_dir, httpx_mock) -> None:
        mr = _mr("approved", "approved", APPROVED_ALLOWED)
        httpx_mock.add_response(method="GET", url=MR, json=mr)
        httpx_mock.add_response(
            method="GET",
            url=f"{MR}/conflicts",
            json=[{"componentId": "c", "configurationId": "1", "isDeleted": False}],
        )
        httpx_mock.add_response(method="GET", url=CHANGES, json=ALL_TYPES)
        out = _flat(_invoke(config_dir, json_mode=False).output)
        assert "was pulled from production" not in out[out.index("Next:") :]

    def test_deleted_only_does_not_touch_the_next_line(self, config_dir, httpx_mock) -> None:
        changes = {"tablesTrackedSince": SINCE, "tables": [_entry("in.c-a.d", "deleted")]}
        mr = _mr("approved", "approved", APPROVED_ALLOWED)
        out = _flat(_detail(config_dir, httpx_mock, mr, changes, json_mode=False).output)
        assert "Next: `merge-request request-changes` | `merge-request merge`" in out

    def test_unavailable(self, config_dir, httpx_mock) -> None:
        httpx_mock.add_response(method="GET", url=MR, json=_mr("development", "x", DEV_ALLOWED))
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_response(method="GET", url=CHANGES, status_code=404, json={"error": "Gone"})
        result = _invoke(config_dir, json_mode=False)
        assert result.exit_code == 0, result.output
        assert "Storage changes: unavailable (HTTP 404: " in _flat(result.output)

    def test_no_section_without_branched_storage(self, config_dir, httpx_mock) -> None:
        body = {"error": "x", "code": "storage.tables.changesRequireBranchedStorage"}
        httpx_mock.add_response(
            method="GET", url=MR, json=_mr("approved", "approved", APPROVED_ALLOWED)
        )
        httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
        httpx_mock.add_response(method="GET", url=CHANGES, status_code=400, json=body)
        result = _invoke(config_dir, json_mode=False)
        assert result.exit_code == 0, result.output
        out = _flat(result.output)
        assert "Storage changes" not in out
        assert "Next: `merge-request request-changes` | `merge-request merge`" in out

    def test_untracked(self, config_dir, httpx_mock) -> None:
        changes = {"tablesTrackedSince": None, "tables": []}
        mr = _mr("development", "in_development", DEV_ALLOWED)
        out = _flat(_detail(config_dir, httpx_mock, mr, changes, json_mode=False).output)
        assert "Storage changes (not tracked): 0 new, 0 modified" in out
        assert f"Warning: {NOT_TRACKED_SENTENCE}" in out


class TestNextLinePrefix:
    def _data(self, removed: int) -> dict[str, Any]:
        tables = [_entry(f"in.c-a.r{i}", "removedInProduction") for i in range(removed)]
        return {"storage_changes": summarize({"tablesTrackedSince": SINCE, "tables": tables})}

    def test_none_without_removed_tables(self) -> None:
        assert removed_in_production_prefix(self._data(0)) is None
        assert removed_in_production_prefix({"storage_changes": None}) is None

    def test_three_sentences_at_most(self) -> None:
        prefix = removed_in_production_prefix(self._data(3)) or ""
        assert prefix.count("was pulled from production") == 3
        assert "more tables" not in prefix

    def test_pointer_for_the_rest(self) -> None:
        prefix = removed_in_production_prefix(self._data(25)) or ""
        assert prefix.count("was pulled from production") == 3
        # The full count, not the capped list.
        assert prefix.endswith("22 more tables were removed in production: see Storage changes.")
