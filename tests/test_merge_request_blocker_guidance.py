"""Guidance for the server merge blockers `review_not_requested` / `merge_in_progress`.

Connection (DMD-1988 T4) adds both to `mergeBlockers`. `merge-request detail` in
human mode explains them with one "Next" sentence, in the order and wording the
Keboola MCP server uses (DMD-2246); JSON is unchanged. Runs through the real HTTP
layer with server-shaped payloads.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.commands._merge_request_render import (
    blocker_guidance,
    detail_next_actions,
)
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.models import ProjectConfig

STACK = "https://connection.keboola.com"
TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
MR = f"{STACK}/v2/storage/merge-request/7"
VIEWER = {"isCreator": True, "hasApproved": False}
REVIEW = "This project requires approvals before a merge and no review has been requested yet"
RUNNING = "Another merge request of this project is being merged"


def _mr(state: str, derived: str, allowed: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "id": 7,
        "title": "T",
        "state": state,
        "derivedState": derived,
        "branches": {"branchFromId": 123},
        "viewer": VIEWER,
        "allowedActions": allowed,
        **extra,
    }


DEV_ALLOWED = ["request_review", "update", "resolve_conflicts"]
APPROVED_ALLOWED = ["request_changes", "merge", "update", "resolve_conflicts"]


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(KeboolaClient, "has_feature", lambda self, name: True)
    store = ConfigStore(config_dir=tmp_path)
    store.add_project("p", ProjectConfig(stack_url=STACK, token=TOKEN, project_id=1))
    return tmp_path


def _detail(config_dir, httpx_mock, payload: dict[str, Any], *, json_mode: bool) -> Any:
    httpx_mock.add_response(method="GET", url=MR, json=payload)
    httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[], is_optional=True)
    httpx_mock.add_response(
        method="GET",
        url=f"{STACK}/v2/storage/branch/123/changes/tables",
        json={"tablesTrackedSince": "2027-01-12T09:30:00+0100", "tables": []},
        is_optional=True,
    )
    args = ["--config-dir", str(config_dir)] + (["--json"] if json_mode else [])
    args += ["merge-request", "detail", "--project", "p", "--merge-request-id", "7"]
    return CliRunner().invoke(app, args)


def _flat(text: str) -> str:
    return " ".join(text.split())


class TestDetailOutput:
    def test_review_not_requested(self, config_dir, httpx_mock) -> None:
        payload = _mr("development", "in_development", DEV_ALLOWED)
        payload["mergeBlockers"] = ["review_not_requested"]
        result = _detail(config_dir, httpx_mock, payload, json_mode=False)
        assert result.exit_code == 0, result.output
        out = _flat(result.output)
        assert "review not requested (the project requires approvals)" in out
        assert f"Next: {REVIEW}; request a review (`merge-request request-review`)." in out
        assert out.count("`merge-request request-review`") == 1
        assert "Mergeable" not in out

    def test_merge_in_progress_does_not_offer_merge(self, config_dir, httpx_mock) -> None:
        payload = _mr("approved", "approved", APPROVED_ALLOWED, mergeBlockers=["merge_in_progress"])
        result = _detail(config_dir, httpx_mock, payload, json_mode=False)
        assert result.exit_code == 0, result.output
        out = _flat(result.output)
        assert "another merge request of this project is being merged" in out
        assert (
            f"Next: {RUNNING}; wait until it finishes, then merge this one again "
            "(`merge-request merge`)." in out
        )
        assert "Other actions:" in out
        assert "| `merge-request merge`" not in out and "`merge-request merge` |" not in out

    def test_json_is_unchanged(self, config_dir, httpx_mock) -> None:
        # A blocker is not a permission: `merge` stays in allowed_actions.
        payload = _mr("approved", "approved", APPROVED_ALLOWED, mergeBlockers=["merge_in_progress"])
        result = _detail(config_dir, httpx_mock, payload, json_mode=True)
        data = json.loads(result.stdout)["data"]
        assert data["merge_blockers"] == ["merge_in_progress"]
        assert data["mergeable"] is False
        assert "merge" in data["allowed_actions"]
        assert "next_step" not in data

    def test_without_server_blockers_nothing_changes(self, config_dir, httpx_mock) -> None:
        payload = _mr("development", "in_development", DEV_ALLOWED)
        result = _detail(config_dir, httpx_mock, payload, json_mode=False)
        out = _flat(result.output)
        assert REVIEW not in out and RUNNING not in out
        assert (
            "Next: `merge-request request-review` | `merge-request update` | "
            "`merge-request conflicts`" in out
        )


class TestOrder:
    @pytest.mark.parametrize(
        "blockers",
        [
            ["conflicts", "merge_in_progress"],
            ["approvals", "merge_in_progress"],
            ["state"],
            [],
        ],
    )
    def test_no_new_sentence(self, blockers) -> None:
        data = {"merge_blockers": blockers, "allowed_actions": APPROVED_ALLOWED}
        assert blocker_guidance(data) is None

    def test_review_not_requested_wins_over_merge_in_progress(self) -> None:
        data = {
            "merge_blockers": ["review_not_requested", "merge_in_progress"],
            "allowed_actions": DEV_ALLOWED,
        }
        guidance = blocker_guidance(data)
        assert guidance is not None and guidance.startswith(REVIEW)

    def test_actions_missing_from_allowed_actions_are_not_offered(self) -> None:
        review = {"merge_blockers": ["review_not_requested"], "allowed_actions": ["update"]}
        assert blocker_guidance(review) == (
            f"{REVIEW}; ask the author or a project admin to request a review."
        )
        running = {"merge_blockers": ["merge_in_progress"], "allowed_actions": ["update"]}
        assert blocker_guidance(running) == (
            f"{RUNNING}; this one can be merged after it finishes."
        )

    def test_rejected_prefix_with_reason(self) -> None:
        data = {
            "merge_blockers": ["review_not_requested"],
            "allowed_actions": DEV_ALLOWED,
            "derived_state": "rejected",
            "activityLog": [{"eventType": "changes_requested", "note": "fix the SQL"}],
        }
        assert blocker_guidance(data) == (
            f"Changes were requested (fix the SQL); address them on the branch first. {REVIEW}; "
            "request a review (`merge-request request-review`)."
        )
        data["activityLog"] = []
        data["allowed_actions"] = ["update"]
        assert blocker_guidance(data) == (
            f"Changes were requested; address them on the branch first. {REVIEW}; "
            "ask the author or a project admin to request a review."
        )

    def test_merge_dropped_only_under_merge_in_progress(self) -> None:
        running = {"merge_blockers": ["merge_in_progress"], "allowed_actions": APPROVED_ALLOWED}
        assert "merge-request merge" not in detail_next_actions(running)
        ready = {"merge_blockers": [], "allowed_actions": APPROVED_ALLOWED}
        assert "merge-request merge" in detail_next_actions(ready)
