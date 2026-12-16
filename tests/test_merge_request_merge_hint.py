"""Every Next line that recommends `merge-request merge` leads with the
removed-in-production warning, as `merge-request detail` does (DMD-3594).

`conflicts` with none left, `resolve`, and the writes that list the allowed
actions. Through the real HTTP layer: pytest-httpx fails a test on a request
that is not mocked, so a missing CHANGES mock proves that no read was made.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from test_merge_request_storage_changes import (
    ALL_TYPES,
    APPROVED_ALLOWED,
    CHANGES,
    DEV_ALLOWED,
    MR,
    SINCE,
    STACK,
    _entry,
    _flat,
    _mr,
    config_dir,  # noqa: F401 -- fixture
)

WARNING = (
    "Table in.c-a.gone_prod was pulled from production and later deleted there. "
    "The merged configurations will not find it in production."
)
CONFLICTS_NEXT = "`merge-request merge` -- nothing blocks it on the conflict side"
RESOLVE_NEXT = "`merge-request conflicts` for what is left, then `merge-request merge`"
ACTIONS_NEXT = (
    "`merge-request request-changes` | `merge-request merge` | "
    "`merge-request update` | `merge-request conflicts`"
)
NO_REMOVED = {"tablesTrackedSince": SINCE, "tables": [_entry("in.c-a.d", "deleted")]}
NOT_BRANCHED = {"error": "x", "code": "storage.tables.changesRequireBranchedStorage"}
DIFF_URL = f"{STACK}/v2/storage/branch/123/components/c/configs/1/diff"
REBASE_URL = f"{STACK}/v2/storage/branch/123/components/c/configs/1/rebase"


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch) -> None:
    monkeypatch.setattr("keboola_agent_cli.http_base.time.sleep", lambda *_: None)


def _approved(state: str = "approved") -> dict[str, Any]:
    return _mr(state, "approved", APPROVED_ALLOWED)


def _mock_conflicts(httpx_mock, mr: dict[str, Any]) -> list[str]:
    httpx_mock.add_response(method="GET", url=MR, json=mr, is_optional=True)
    httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
    return ["conflicts"]


def _mock_resolve(httpx_mock, mr: dict[str, Any] | None) -> list[str]:
    side = {
        "version": 3,
        "isDeleted": False,
        "diff": {
            "name": "n",
            "description": None,
            "isDisabled": False,
            "configuration": {},
            "rows": [],
        },
    }
    if mr is not None:
        httpx_mock.add_response(method="GET", url=MR, json=mr, is_reusable=True)
    httpx_mock.add_response(
        method="GET",
        url=f"{MR}/conflicts",
        json=[{"componentId": "c", "configurationId": "1", "isDeleted": False}],
    )
    httpx_mock.add_response(method="GET", url=DIFF_URL, json={"ours": side, "theirs": side})
    httpx_mock.add_response(url=REBASE_URL, json={"id": "1", "version": 4})
    return ["resolve", "--component-id", "c", "--config-id", "1", "--take", "ours"]


def _mock_request_review(httpx_mock, mr: dict[str, Any]) -> list[str]:
    httpx_mock.add_response(method="PUT", url=f"{MR}/request-review", json=mr)
    return ["request-review"]


def _mock_create(httpx_mock, mr: dict[str, Any]) -> list[str]:
    httpx_mock.add_response(
        method="GET",
        url=f"{STACK}/v2/storage/dev-branches",
        json=[{"id": 1, "isDefault": True}, {"id": 123, "isDefault": False}],
    )
    httpx_mock.add_response(method="POST", url=f"{STACK}/v2/storage/merge-request", json=mr)
    return ["create", "--title", "T", "--branch", "123"]


PLACES = [
    pytest.param(_mock_conflicts, CONFLICTS_NEXT, id="conflicts"),
    pytest.param(_mock_resolve, RESOLVE_NEXT, id="resolve"),
    pytest.param(_mock_request_review, ACTIONS_NEXT, id="request-review"),
    pytest.param(_mock_create, ACTIONS_NEXT, id="create"),
]


def _run(config_dir, args: list[str], *, json_mode: bool = False) -> Any:  # noqa: F811
    command = [*args, "--project", "p"]
    if args[0] != "create":
        command += ["--merge-request-id", "7"]
    root = ["--config-dir", str(config_dir)] + (["--json"] if json_mode else [])
    return CliRunner().invoke(app, [*root, "merge-request", *command])


def _next(result: Any) -> str:
    assert result.exit_code == 0, result.output
    out = _flat(result.output)
    return out[out.index("Next:") :]


FIVE_REMOVED = {
    "tablesTrackedSince": SINCE,
    "tables": [_entry(f"in.c-a.r{i}", "removedInProduction") for i in range(5)],
}


def test_detail_points_to_its_own_section(config_dir, httpx_mock) -> None:  # noqa: F811
    httpx_mock.add_response(method="GET", url=MR, json=_approved())
    httpx_mock.add_response(method="GET", url=f"{MR}/conflicts", json=[])
    httpx_mock.add_response(method="GET", url=CHANGES, json=FIVE_REMOVED)
    line = _next(_run(config_dir, ["detail"]))
    assert f"2 more tables were removed in production: see Storage changes. {ACTIONS_NEXT}" in line


@pytest.mark.parametrize(("mock", "line"), PLACES)
class TestMergeHint:
    def test_more_than_three_point_to_detail(self, config_dir, httpx_mock, mock, line) -> None:  # noqa: F811
        args = mock(httpx_mock, _approved())
        httpx_mock.add_response(method="GET", url=CHANGES, json=FIVE_REMOVED)
        out = _next(_run(config_dir, args))
        assert out.count("was pulled from production") == 3
        pointer = "2 more tables were removed in production: see `merge-request detail`."
        assert f"{pointer} {line}" in out

    def test_leads_with_the_warning(self, config_dir, httpx_mock, mock, line) -> None:  # noqa: F811
        args = mock(httpx_mock, _approved())
        httpx_mock.add_response(method="GET", url=CHANGES, json=ALL_TYPES)
        assert _next(_run(config_dir, args)).startswith(f"Next: {WARNING} {line}")

    @pytest.mark.parametrize(
        "changes",
        [
            {"json": NO_REMOVED},
            {"json": {"tables": []}},
            {"status_code": 400, "json": NOT_BRANCHED},
        ],
        ids=["none-removed", "no-tracking-key", "not-branched"],
    )
    def test_unchanged_line(self, config_dir, httpx_mock, mock, line, changes) -> None:  # noqa: F811
        args = mock(httpx_mock, _approved())
        httpx_mock.add_response(method="GET", url=CHANGES, **changes)
        result = _run(config_dir, args)
        assert _next(result).startswith(f"Next: {line}")
        assert "Storage changes" not in _flat(result.output)

    @pytest.mark.parametrize("status", [403, 404])
    def test_failed_read_is_said_before_the_line(
        self,
        config_dir,  # noqa: F811
        httpx_mock,
        mock,
        line,
        status,
    ) -> None:
        args = mock(httpx_mock, _approved())
        httpx_mock.add_response(
            method="GET", url=CHANGES, status_code=status, json={"error": "denied"}
        )
        result = _run(config_dir, args)
        assert _next(result).startswith(f"Next: {line}")
        assert f"Storage changes: unavailable (HTTP {status}: " in _flat(result.output)

    def test_network_error_keeps_exit_0(self, config_dir, httpx_mock, mock, line) -> None:  # noqa: F811
        args = mock(httpx_mock, _approved())
        httpx_mock.add_exception(httpx.ConnectError("refused"), url=CHANGES, is_reusable=True)
        result = _run(config_dir, args)
        assert _next(result).startswith(f"Next: {line}")
        assert "Storage changes: unavailable (network error: " in _flat(result.output)

    def test_json_makes_no_extra_call(self, config_dir, httpx_mock, mock, line) -> None:  # noqa: F811
        args = mock(httpx_mock, _approved())
        result = _run(config_dir, args, json_mode=True)
        assert result.exit_code == 0, result.output
        assert "storage_changes" not in json.loads(result.stdout)["data"]
        assert CHANGES not in {str(r.url) for r in httpx_mock.get_requests()}


class TestNoRead:
    def test_no_merge_in_the_list(self, config_dir, httpx_mock) -> None:  # noqa: F811
        args = _mock_request_review(httpx_mock, _mr("in_review", "in_review", DEV_ALLOWED))
        assert "merge-request merge" not in _next(_run(config_dir, args))

    def test_merge_request_no_longer_open(self, config_dir, httpx_mock) -> None:  # noqa: F811
        args = _mock_conflicts(httpx_mock, _mr("published", "merged", []))
        assert _next(_run(config_dir, args)) == f"Next: {CONFLICTS_NEXT}"

    def test_conflicts_left(self, config_dir, httpx_mock) -> None:  # noqa: F811
        httpx_mock.add_response(method="GET", url=MR, json=_approved())
        httpx_mock.add_response(
            method="GET",
            url=f"{MR}/conflicts",
            json=[{"componentId": "c", "configurationId": "1", "isDeleted": False}],
        )
        assert "`merge-request diff" in _next(_run(config_dir, ["conflicts"]))


class TestResolveReadsTheStateAfterItsWrite:
    """The auto-merge scheduler may take an armed MR right after the last resolve."""

    def test_state_after_the_rebase_decides(self, config_dir, httpx_mock) -> None:  # noqa: F811
        def answer(request: httpx.Request) -> httpx.Response:
            rebased = bool(httpx_mock.get_requests(url=REBASE_URL))
            return httpx.Response(200, json=_approved(state="in_merge") if rebased else _approved())

        args = _mock_resolve(httpx_mock, None)
        httpx_mock.add_callback(answer, method="GET", url=MR, is_reusable=True)
        # No CHANGES mock: in_merge is not an open state, so nothing is read.
        assert _next(_run(config_dir, args)) == f"Next: {RESOLVE_NEXT}"

    def test_failed_re_read_keeps_the_result(self, config_dir, httpx_mock) -> None:  # noqa: F811
        def answer(request: httpx.Request) -> httpx.Response:
            if httpx_mock.get_requests(url=REBASE_URL):
                return httpx.Response(403, json={"error": "denied"})
            return httpx.Response(200, json=_approved())

        args = _mock_resolve(httpx_mock, None)
        httpx_mock.add_callback(answer, method="GET", url=MR, is_reusable=True)
        result = _run(config_dir, args)
        assert _next(result) == f"Next: {RESOLVE_NEXT}"
        out = _flat(result.output)
        assert "Success: Resolved c/1" in out
        assert "Storage changes: unavailable (HTTP 403: " in out
