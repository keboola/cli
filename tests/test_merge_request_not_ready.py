"""Which not-ready merge refusals are retryable (DMD-2246 follow-up).

Connection answers every not-ready merge with 409 `storage.mergeRequests.notReadyToMerge`
and one of three texts (MergeProcessor): the MR's state ("branch is in "in_review" state",
also after the project raised its required approvals), its count ("the merge request has
X of Y required approvals") or a lock ("another merge is in progress"). Only the lock
clears by itself. The merge runs through the real HTTP layer (httpx_mock).
"""

from __future__ import annotations

import importlib.util
from typing import Any

import pytest

from keboola_agent_cli.client import KeboolaClient
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services.merge_request_service import MergeRequestService

ALIAS = "prod"
STACK = "https://connection.keboola.com"
TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
MR = f"{STACK}/v2/storage/merge-request/7"
NOT_READY = "storage.mergeRequests.notReadyToMerge"
COUNT = "Cannot merge, the merge request has 1 of 2 required approvals."
IN_REVIEW = 'Cannot merge, branch is in "in_review" state.'
LOCK = "Cannot merge, another merge is in progress."


def _wire(state: str, **extra: Any) -> dict[str, Any]:
    return {"id": 7, "state": state, "branches": {"branchFromId": 123}, **extra}


@pytest.fixture
def store(tmp_path) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path)
    store.add_project(ALIAS, ProjectConfig(stack_url=STACK, token=TOKEN, project_id=1))
    return store


@pytest.fixture
def service(store, monkeypatch) -> MergeRequestService:
    monkeypatch.setattr("keboola_agent_cli.http_base.time.sleep", lambda *_: None)
    monkeypatch.setattr(KeboolaClient, "has_feature", lambda self, name: True)
    return MergeRequestService(
        config_store=store, client_factory=lambda url, token: KeboolaClient(url, token)
    )


def _refuse(httpx_mock, text: str, reread: dict[str, Any]) -> None:
    httpx_mock.add_response(method="GET", url=MR, json=_wire("approved"))
    httpx_mock.add_response(
        method="PUT", url=f"{MR}/merge", status_code=409, json={"error": text, "code": NOT_READY}
    )
    httpx_mock.add_response(method="GET", url=MR, json=reread)


def _refusal(service: MergeRequestService) -> KeboolaApiError:
    with pytest.raises(KeboolaApiError) as info:
        service.merge(ALIAS, 7)
    assert info.value.error_code == ErrorCode.MR_NOT_READY_TO_MERGE
    return info.value


@pytest.mark.parametrize(
    ("text", "reread"),
    [
        pytest.param(COUNT, _wire("approved"), id="count-text"),
        pytest.param(IN_REVIEW, _wire("in_review"), id="in-review"),
        pytest.param(LOCK, _wire("in_review"), id="in-review-beats-the-lock-text"),
        pytest.param(LOCK, _wire("approved", mergeBlockers=["approvals"]), id="server-blocker"),
    ],
)
def test_missing_approvals_is_not_retryable(service, httpx_mock, text, reread) -> None:
    error = _refusal_after(service, httpx_mock, text, reread)
    assert error.retryable is False
    assert text in error.message
    assert "transient" not in error.message
    assert "not approved yet" in error.message


def _refusal_after(service, httpx_mock, text, reread) -> KeboolaApiError:
    _refuse(httpx_mock, text, reread)
    error = _refusal(service)
    assert sum(r.method == "PUT" for r in httpx_mock.get_requests()) == 1
    return error


@pytest.mark.parametrize(
    "reread",
    [_wire("approved"), _wire("approved", mergeBlockers=[]), _wire("development")],
)
def test_a_lock_stays_retryable(service, httpx_mock, reread) -> None:
    error = _refusal_after(service, httpx_mock, LOCK, reread)
    assert error.retryable is True
    assert LOCK in error.message
    assert "transient" in error.message


def test_count_text_decides_when_the_reread_fails(service, httpx_mock) -> None:
    httpx_mock.add_response(method="GET", url=MR, json=_wire("approved"))
    httpx_mock.add_response(
        method="PUT", url=f"{MR}/merge", status_code=409, json={"error": COUNT, "code": NOT_READY}
    )
    httpx_mock.add_response(method="GET", url=MR, status_code=403, json={})
    assert _refusal(service).retryable is False


@pytest.mark.skipif(importlib.util.find_spec("fastapi") is None, reason="serve extras missing")
@pytest.mark.parametrize(("text", "retryable"), [(COUNT, False), (LOCK, True)])
def test_serve_reports_the_same(tmp_path, service, httpx_mock, text, retryable) -> None:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.server import create_app
    from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

    registry = ServiceRegistry.__new__(ServiceRegistry)
    registry.merge_request = service
    app = create_app(config_dir=str(tmp_path), auth_token="test-token")
    app.dependency_overrides[get_registry] = lambda: registry
    _refuse(httpx_mock, text, _wire("approved"))
    # serve reports each request as a Storage event; not what this test is about.
    httpx_mock.add_response(
        method="POST", url=f"{STACK}/v2/storage/events", json={}, is_optional=True, is_reusable=True
    )
    with TestClient(app) as client:
        res = client.post(
            f"/merge-requests/{ALIAS}/7/merge", headers={"Authorization": "Bearer test-token"}
        )
    assert res.status_code == 409, res.text
    body = res.json()
    error = body.get("error", body)
    assert error["code"] == ErrorCode.MR_NOT_READY_TO_MERGE
    assert error["retryable"] is retryable
    assert text in error["message"]
