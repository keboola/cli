"""Code-first team view (#1065, owner decision D9): model, service, report and routes.

The model rules are tested on plain inputs; the service with a fake ``gh`` /
``git`` runner and fake ``sync report`` / ``sync doctor`` services; the
routes through ``create_app``.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from code_first_repo import make_repo
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError
from keboola_agent_cli.services import _team_view_model as model
from keboola_agent_cli.services._team_view_github import GhResult, normalize_pr, pr_kind
from keboola_agent_cli.services._team_view_report import render_report
from keboola_agent_cli.services.team_view_service import (
    TeamViewService,
    _record_receipt,
    _Tree,
    find_trees,
)
from keboola_agent_cli.sync.manifest import load_manifest
from keboola_agent_cli.sync.owners import TreeConfigRef, parse_owners

NOW = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
REPO = "https://github.com/acme/data"


def _iso(delta: timedelta) -> str:
    return (NOW - delta).isoformat().replace("+00:00", "Z")


def _pr(number: int, **over: Any) -> dict[str, Any]:
    """A normalized PR (as ``normalize_pr`` returns it)."""
    base = {
        "number": number,
        "title": f"Change {number}",
        "url": f"{REPO}/pull/{number}",
        "author": "alice",
        "author_name": "Alice A",
        "author_bot": False,
        "state": "MERGED",
        "draft": False,
        "kind": "change",
        "labels": ["kbagent-change"],
        "risk": "write",
        "areas": ["other"],
        "created_at": _iso(timedelta(days=3)),
        "merged_at": _iso(timedelta(days=2)),
        "closed_at": _iso(timedelta(days=2)),
        "merged_by": "alice",
        "merge_sha": f"sha{number}",
        "review_decision": None,
        "reviews": [],
        "review_requests": [],
        "checks": "passing",
        "head_ref": f"change-{number}",
    }
    return {**base, **over}


def _receipt(prs: list[int], status: str = "ok", **over: Any) -> dict[str, Any]:
    return {
        "included_prs": prs,
        "status": status,
        "source_sha": f"sha{prs[-1]}",
        "finished_at": _iso(timedelta(days=2)),
        "state_persisted": True,
        "configs": [
            {
                "component_id": "keboola.flow",
                "config_id": "42",
                "path": "other/keboola.flow/orders",
                "change_type": "modified",
                "version_before": 3,
                "version": 4,
                "error": "",
            }
        ],
        "errors": [],
        **over,
    }


OWNERS = parse_owners(
    {
        "version": 1,
        "teams": {"analytics": {"github": ["@alice", "@bob"]}, "ops": {"github": ["@acme/ops"]}},
        "rules": [{"path": "other/keboola.flow/**", "team": "analytics", "service": "Flows"}],
    },
    Path("OWNERS.yml"),
)


def _inputs(**over: Any) -> model.TeamInputs:
    base: dict[str, Any] = {
        "now": NOW,
        "since": NOW - timedelta(days=28),
        "owners": OWNERS,
        "ui_base": "https://connection.keboola.com/admin/projects/7",
    }
    return model.TeamInputs(**{**base, **over})


# --------------------------------------------------------------------------- #
# github normalization
# --------------------------------------------------------------------------- #


def test_normalize_pr_maps_logins_labels_and_checks() -> None:
    raw = {
        "number": 5,
        "title": "Drift: 1 change",
        "author": {"login": "app/github-actions", "is_bot": True},
        "state": "OPEN",
        "labels": [
            {"name": "kbagent-drift"},
            {"name": "risk:write"},
            {"name": "risk:destructive"},
            {"name": "area:writer"},
        ],
        "reviews": [{"author": {"login": "bob"}, "state": "APPROVED", "submittedAt": "x"}],
        "reviewRequests": [{"login": "carol"}, {"name": "ops-team"}],
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
        "mergeCommit": None,
        "headRefName": "kbagent-drift/2026-12-03-1",
    }
    pr = normalize_pr(raw)
    assert pr["author"] == "github-actions" and pr["author_bot"] is True
    assert pr["kind"] == "drift"
    assert pr["risk"] == "destructive"
    assert pr["areas"] == ["writer"]
    assert pr["reviews"] == [{"login": "bob", "state": "APPROVED", "submitted_at": "x"}]
    assert pr["review_requests"] == ["carol", "ops-team"]
    assert pr["checks"] == "failing"
    assert pr["merge_sha"] is None


def test_pr_kind_by_label_and_branch() -> None:
    assert pr_kind(["kbagent-change"], "x") == "change"
    assert pr_kind([], "kbagent-drift/1") == "drift"
    assert pr_kind([], "feature") == "other"


# --------------------------------------------------------------------------- #
# changes: PR -> receipt -> versions -> jobs
# --------------------------------------------------------------------------- #


def test_merged_pr_joins_its_receipt_versions_and_owner() -> None:
    inputs = _inputs(prs=[_pr(1), _pr(2)], receipts=[("r1.json", _receipt([1, 2]))],
                     apply_runs=GhResult(items=[{"headSha": "sha2", "status": "completed",
                                                 "conclusion": "success", "url": "run-url",
                                                 "createdAt": _iso(timedelta(days=2))}]))  # fmt: skip
    changes = {c["number"]: c for c in model.build_changes(inputs)}
    apply = changes[1]["apply"]
    assert apply["status"] == "ok"
    assert apply["coalesced_with"] == [2]
    assert apply["run_url"] == "run-url"
    version = apply["configs"][0]
    assert (version["version_before"], version["version"]) == (3, 4)
    assert version["url"].endswith("/components/keboola.flow/42")
    assert changes[1]["teams"] == ["analytics"] and changes[1]["services"] == ["Flows"]


def test_apply_status_without_receipt() -> None:
    run = {"headSha": "sha1", "status": "completed", "conclusion": "success", "createdAt": "x"}
    failed = {**run, "headSha": "sha2", "conclusion": "failure"}
    prs = [
        _pr(1),
        _pr(2),
        _pr(3),  # merged two days ago, no run, no receipt
        _pr(4, merged_at=_iso(timedelta(minutes=10))),
        _pr(5, kind="other", labels=[]),
    ]
    inputs = _inputs(prs=prs, apply_runs=GhResult(items=[run, failed]))
    status = {c["number"]: c["apply"]["status"] for c in model.build_changes(inputs)}
    assert status == {1: "no_receipt", 2: "run_failed", 3: "not_applied", 4: "pending",
                      5: "not_applicable"}  # fmt: skip


def test_apply_status_unknown_when_runs_were_not_read() -> None:
    inputs = _inputs(prs=[_pr(3)], apply_runs=GhResult(unavailable_reason="gh is not installed"))
    assert model.build_changes(inputs)[0]["apply"]["status"] == "unknown"


def test_period_filter_keeps_open_and_recent_prs() -> None:
    old = _pr(1, created_at=_iso(timedelta(days=60)), merged_at=_iso(timedelta(days=59)),
              closed_at=_iso(timedelta(days=59)))  # fmt: skip
    open_old = _pr(2, state="OPEN", created_at=_iso(timedelta(days=60)), merged_at=None,
                   closed_at=None)  # fmt: skip
    numbers = [c["number"] for c in model.build_changes(_inputs(prs=[old, open_old, _pr(3)]))]
    assert numbers == [3, 2]


def test_failed_job_is_a_possible_link_to_its_pr() -> None:
    report = {"failures": {"checked": True, "jobs": [
        {"job_id": "900", "component_id": "keboola.flow", "config_id": "42", "pr": 1,
         "message": "boom", "created": _iso(timedelta(days=1))}]}}  # fmt: skip
    inputs = _inputs(prs=[_pr(1)], receipts=[("r.json", _receipt([1]))], report=report)
    changes = model.build_changes(inputs)
    job = changes[0]["jobs_after"][0]
    assert job["possible_link"] is True
    assert job["url"].endswith("/queue/900")
    items = model.build_attention(inputs, changes, [])
    assert [i["kind"] for i in items] == ["job_failed_after_change"]
    assert "possible link" in items[0]["title"]


# --------------------------------------------------------------------------- #
# needs attention
# --------------------------------------------------------------------------- #


def test_attention_items_ranked_by_severity_then_age() -> None:
    prs = [
        _pr(1, state="OPEN", merged_at=None, closed_at=None, created_at=_iso(timedelta(days=5))),
        _pr(2, state="OPEN", merged_at=None, closed_at=None, checks="failing",
            created_at=_iso(timedelta(hours=5))),
        _pr(3, state="OPEN", kind="drift", merged_at=None, closed_at=None,
            title="Drift: 1 change by alice@\u200bacme.com", created_at=_iso(timedelta(days=9))),
        _pr(4),  # merged, not applied
        _pr(5, state="OPEN", merged_at=None, closed_at=None, created_at=_iso(timedelta(days=5)),
            review_decision="APPROVED"),
        _pr(6, state="OPEN", merged_at=None, closed_at=None, created_at=_iso(timedelta(days=5)),
            draft=True),
        _pr(7),
    ]  # fmt: skip
    inputs = _inputs(prs=prs, receipts=[("r.json", _receipt([7], status="partial"))],
                     identities={"alice@acme.com": "alice"},
                     tree_configs=[TreeConfigRef("keboola.ex-http", "extractor/keboola.ex-http/api")])  # fmt: skip
    changes = model.build_changes(inputs)
    items = model.build_attention(inputs, changes, [])
    kinds = [(i["kind"], i.get("pr")) for i in items]
    assert kinds == [
        ("merged_not_applied", 4),
        ("apply_failed", 7),
        ("open_drift_pr", 3),
        ("waiting_for_review", 1),
        ("failed_checks", 2),
        ("configs_without_owner", None),
    ]
    drift = items[2]
    assert drift["people"] == ["alice"]
    assert all(link["url"] for link in items[0]["links"])


def test_started_receipt_needs_recovery() -> None:
    inputs = _inputs(prs=[_pr(1)], receipts=[("r.json", _receipt([1], status="started"))])
    items = model.build_attention(inputs, model.build_changes(inputs), [])
    assert items[0]["kind"] == "apply_recovery_required"
    assert items[0]["severity"] == "high"


def test_keboola_record_needing_recovery_is_an_item() -> None:
    inputs = _inputs(apply_record={"status": "started", "finished_at": _iso(timedelta(hours=2))})
    assert [i["kind"] for i in model.build_attention(inputs, [], [])] == ["apply_recovery_required"]


def test_break_glass_follow_up_is_the_first_pr_opened_after_it() -> None:
    report = {"break_glass": {"entries": [
        {"time": _iso(timedelta(days=4)), "command": "flow update", "reason": "outage",
         "user": "Alice <alice@acme.com>", "outcome": "ok"},
        {"time": _iso(timedelta(hours=1)), "command": "config update", "reason": "hotfix",
         "user": "Bob <bob@acme.com>", "outcome": "ok"},
    ]}}  # fmt: skip
    inputs = _inputs(
        prs=[_pr(1)],
        receipts=[("r.json", _receipt([1]))],
        report=report,
        identities={"alice@acme.com": "alice"},
    )
    changes = model.build_changes(inputs)
    glass = model.break_glass_entries(inputs, changes)
    assert glass[0]["follow_up_pr"] == 1 and glass[0]["login"] == "alice"
    assert glass[1]["follow_up_pr"] is None and glass[1]["login"] == "bob@acme.com"
    items = model.build_attention(inputs, changes, glass)
    assert [i["kind"] for i in items] == ["break_glass_without_pr"]
    assert items[0]["people"] == ["bob@acme.com"]


def test_no_owners_file_reports_no_unowned_configs() -> None:
    inputs = _inputs(owners=None, tree_configs=[TreeConfigRef("c", "x/c/y")])
    assert model.unowned_configs(inputs) is None


# --------------------------------------------------------------------------- #
# controls: unknown is never green
# --------------------------------------------------------------------------- #


def _drift_run(age: timedelta, conclusion: str = "success") -> GhResult:
    return GhResult(items=[{"createdAt": _iso(age), "status": "completed",
                            "conclusion": conclusion, "url": "u"}])  # fmt: skip


def test_controls_unknown_when_doctor_did_not_run() -> None:
    controls = model.build_controls(_inputs(doctor_reason="sync doctor failed: boom",
                                            drift_runs=_drift_run(timedelta(minutes=30))))  # fmt: skip
    assert controls[0]["status"] == "ok"
    assert {c["status"] for c in controls[1:]} == {"unknown"}
    assert all(c["message"] == "sync doctor failed: boom" for c in controls[1:])


def test_doctor_statuses_map_and_unreadable_warn_is_unknown() -> None:
    doctor = {"checks": [
        {"check": "environment", "status": "fail", "message": "no required reviewers"},
        {"check": "branch_protection", "status": "warn", "message": "Cannot read the protection"},
        {"check": "secrets", "status": "pass", "message": "ok"},
        {"check": "project_marker", "status": "warn", "message": "no marker"},
        {"check": "last_apply", "status": "skip", "message": "no project"},
    ]}  # fmt: skip
    status = {c["name"]: c["status"] for c in model.build_controls(_inputs(doctor=doctor))}
    assert status["environment"] == "fail"
    assert status["branch_protection"] == "unknown"
    assert status["secrets"] == "ok"
    assert status["project_marker"] == "warn"
    assert status["last_apply"] == "unknown"
    assert status["workflows"] == "unknown"  # not in the doctor answer


@pytest.mark.parametrize(
    ("runs", "hourly", "expected"),
    [
        (_drift_run(timedelta(hours=1)), True, "ok"),
        (_drift_run(timedelta(hours=5)), True, "unknown"),
        (_drift_run(timedelta(hours=5)), False, "ok"),
        (_drift_run(timedelta(hours=30)), False, "unknown"),
        (_drift_run(timedelta(hours=1), "failure"), True, "fail"),
        (GhResult(), True, "unknown"),
        (GhResult(unavailable_reason="no gh"), True, "unknown"),
    ],
)
def test_drift_control(runs: GhResult, hourly: bool, expected: str) -> None:
    controls = model.build_controls(_inputs(drift_runs=runs, drift_hourly=hourly))
    assert controls[0]["status"] == expected


# --------------------------------------------------------------------------- #
# people
# --------------------------------------------------------------------------- #


def test_people_by_name_without_rank_or_effort() -> None:
    prs = [
        _pr(1, reviews=[{"login": "bob", "state": "APPROVED", "submitted_at": _iso(timedelta(days=2))},
                        {"login": "alice", "state": "COMMENTED", "submitted_at": _iso(timedelta(days=2))}]),
        _pr(2, state="OPEN", merged_at=None, closed_at=None),
        _pr(3, author="github-actions", author_bot=True, author_name=None, kind="drift",
            title="Drift: 2 changes by alice@\u200bacme.com", merged_by="bob"),
    ]  # fmt: skip
    inputs = _inputs(prs=prs, receipts=[("r.json", _receipt([1]))],
                     identities={"alice@acme.com": "alice"})  # fmt: skip
    changes = model.build_changes(inputs)
    people = {p["login"]: p for p in model.build_people(inputs, changes, [])}
    assert list(people) == ["alice", "bob", "github-actions"]  # bots last, by name
    alice = people["alice"]
    assert [r["number"] for r in alice["open"]] == [2]
    assert [r["number"] for r in alice["shipped"]] == [1]
    assert alice["outcomes"] == {"ok": 1}
    assert alice["reviews"] == []  # own PR
    assert alice["drift"][0]["roles"] == ["changed in Keboola UI"]
    assert alice["teams"] == ["analytics"] and alice["services"] == ["Flows"]
    bob = people["bob"]
    assert [r["pr"] for r in bob["reviews"]] == [1]
    assert bob["drift"][0]["roles"] == ["accepted (merged)"]
    assert people["github-actions"]["bot"] is True
    for person in people.values():
        assert not {"rank", "score", "commits", "lines"} & set(person)


def test_email_login_strips_invisible_characters() -> None:
    ids = {"petr@keboola.com": "padak"}
    assert model.email_login("Drift: 4 changes by petr@\u200bkeboola.com (17:47)", ids) == "padak"
    assert model.email_login("Petr <PETR@keboola.com>", ids) == "padak"
    assert model.email_login("Drift by unknown", ids) is None


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #


def _payload(inputs: model.TeamInputs) -> dict[str, Any]:
    changes = model.build_changes(inputs)
    glass = model.break_glass_entries(inputs, changes)
    return {
        "as_of": NOW.isoformat(),
        "repository": "acme/data",
        "window": {"days": 28, "from": inputs.since.isoformat(), "to": NOW.isoformat()},
        "coverage": "Coverage line.",
        "sources": model.build_sources(inputs),
        "controls": model.build_controls(inputs),
        "attention": model.build_attention(inputs, changes, glass),
        "people": model.build_people(inputs, changes, glass),
        "changes": changes,
        "break_glass": glass,
    }


def test_report_links_every_pr_and_says_unknown() -> None:
    inputs = _inputs(prs=[_pr(1), _pr(4)], receipts=[("r.json", _receipt([1]))],
                     prs_reason=None, doctor_reason="sync doctor failed: x")  # fmt: skip
    text = render_report(_payload(inputs))
    assert f"[#1]({REPO}/pull/1)" in text and f"[#4]({REPO}/pull/4)" in text
    assert "| UNKNOWN |" in text
    assert "sync doctor \\\\(controls\\\\): sync doctor failed: x" in text
    assert "PR \\#4 merged but not applied" in text
    assert "### Alice A (@alice)" in text


# --------------------------------------------------------------------------- #
# service
# --------------------------------------------------------------------------- #


def test_find_trees_takes_code_first_trees_only(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "a")
    make_repo(tmp_path / "b", gitops=False)
    assert find_trees(repo) == [repo]
    # make_repo puts the tree in <dir>/repo: one level below tmp_path / "a".
    assert find_trees(tmp_path / "a") == [repo]
    assert find_trees(tmp_path / "b") == []  # gitops: false
    assert find_trees(tmp_path / "missing") == []


def test_record_receipt_is_used_only_when_no_local_file() -> None:
    record = {"receipt": "r2.json", "included_prs": [41], "status": "ok", "configs": 0}
    assert _record_receipt(record, [("r2.json", {})]) == []
    [(name, receipt)] = _record_receipt(record, [("r1.json", {})])
    assert name == "r2.json" and receipt["included_prs"] == [41]
    assert receipt["configs"] == [] and receipt["source"] == "keboola_record"


class _FakeReport:
    def __init__(self) -> None:
        self.calls = 0

    def build_report(self, options: Any) -> dict[str, Any]:
        self.calls += 1
        return {"activity": {"git_available": True, "commits": 2}, "failures": {"checked": False},
                "break_glass": {"entries": []}, "warnings": []}  # fmt: skip


class _FakeDoctor:
    def run(self, directory: Path, alias: str | None = None) -> dict[str, Any]:
        return {"repository": "acme/data", "checks": [{"check": "environment", "status": "pass",
                                                       "message": "ok"}]}  # fmt: skip


def _runner(prs: list[dict[str, Any]]) -> Any:
    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(prs), stderr="")
        if args[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    return run


def test_overview_reads_once_then_caches(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    raw = {"number": 9, "title": "Add flow", "author": {"login": "alice"}, "state": "OPEN",
           "labels": [{"name": "kbagent-change"}], "createdAt": _iso(timedelta(days=1)),
           "url": f"{REPO}/pull/9"}  # fmt: skip
    report = _FakeReport()
    service = TeamViewService(
        ConfigStore(tmp_path / "cfg"),
        runner=_runner([raw]),
        now=lambda: NOW,
        start_dir=lambda: repo,
        report_service=report,
        doctor_service=_FakeDoctor(),
    )
    first = service.overview(28)
    assert first["available"] is True and first["cached"] is False
    assert first["repository_url"] == "https://github.com/acme/data"
    assert first["project"] is None  # no registered project: Keboola parts unknown
    assert {s["name"]: s["status"] for s in first["sources"]}["keboola_jobs"] == "unknown"
    assert [c["number"] for c in first["changes"]] == [9]
    assert [p["login"] for p in first["people"]] == ["alice"]
    assert any(w["code"] == "NO_PROJECT" for w in first["warnings"])
    assert service.overview(28)["cached"] is True
    assert report.calls == 1
    assert service.overview(28, refresh=True)["cached"] is False
    assert report.calls == 2
    markdown = service.report(28)["markdown"]
    assert "[#9](" in markdown


def test_overview_without_tree_is_not_available(tmp_path: Path) -> None:
    service = TeamViewService(ConfigStore(tmp_path / "cfg"), start_dir=lambda: tmp_path)
    data = service.overview(7)
    assert data["available"] is False and str(tmp_path) in data["reason"]
    assert service.report(7)["markdown"] is None


def test_overview_when_gh_is_missing_marks_github_unknown(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] == "gh":
            raise FileNotFoundError("gh")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    service = TeamViewService(ConfigStore(tmp_path / "cfg"), runner=run, now=lambda: NOW,
                              start_dir=lambda: repo, report_service=_FakeReport(),
                              doctor_service=_FakeDoctor())  # fmt: skip
    data = service.overview(7)
    sources = {s["name"]: s for s in data["sources"]}
    assert sources["github_prs"]["status"] == "unknown"
    assert sources["github_prs"]["detail"] == "gh is not installed"
    assert data["controls"][0]["status"] == "unknown"  # drift runs unknown, never ok


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

_HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None


class _FakeTeamView:
    def overview(self, days: int, refresh: bool = False) -> dict[str, Any]:
        return {"available": True, "days": days, "refresh": refresh}

    def report(self, days: int, refresh: bool = False) -> dict[str, Any]:
        return {"available": True, "markdown": f"# {days}"}


@pytest.mark.skipif(not _HAS_FASTAPI, reason="FastAPI not installed")
def test_routes_are_read_only_and_validate_days(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.permissions import OPERATION_REGISTRY
    from keboola_agent_cli.server import create_app
    from keboola_agent_cli.server.route_permissions import ROUTE_OPERATIONS

    app = create_app(config_dir=str(tmp_path / "cfg"), auth_token="t")
    app.state.registry.team_view = _FakeTeamView()
    auth = {"Authorization": "Bearer t"}
    with TestClient(app) as client:
        res = client.get("/code-first/overview?days=7&refresh=true", headers=auth)
        assert res.status_code == 200, res.text
        assert res.json() == {"available": True, "days": 7, "refresh": True}
        assert client.get("/code-first/report?days=90", headers=auth).json()["markdown"] == "# 90"
        assert client.get("/code-first/overview?days=0", headers=auth).status_code == 422
        assert client.post("/code-first/overview", headers=auth).status_code == 405
    for path in ("/code-first/overview", "/code-first/report"):
        assert OPERATION_REGISTRY[ROUTE_OPERATIONS[("GET", path)]] == "read"


@pytest.mark.skipif(not _HAS_FASTAPI, reason="FastAPI not installed")
def test_routes_denied_by_a_deny_policy(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.models import PermissionPolicy
    from keboola_agent_cli.permissions import PermissionEngine
    from keboola_agent_cli.server import create_app

    engine = PermissionEngine(PermissionPolicy(mode="allow", deny=["sync.report"]))
    app = create_app(config_dir=str(tmp_path / "cfg"), auth_token="t", permission_engine=engine)
    app.state.registry.team_view = _FakeTeamView()
    with TestClient(app) as client:
        res = client.get("/code-first/overview", headers={"Authorization": "Bearer t"})
    assert res.status_code == 403


# --------------------------------------------------------------------------- #
# review fixes (#1086)
# --------------------------------------------------------------------------- #


def test_merged_change_without_run_is_unknown_when_run_history_is_cut() -> None:
    runs = GhResult(items=[{"headSha": "other", "status": "completed", "conclusion": "success"}],
                    limit_reached=True)  # fmt: skip
    inputs = _inputs(prs=[_pr(3)], apply_runs=runs)
    changes = model.build_changes(inputs)
    assert changes[0]["apply"]["status"] == "unknown"
    assert model.build_attention(inputs, changes, []) == []


def test_no_op_record_counts_as_applied() -> None:
    record = {"receipt": "r9.json", "source_sha": "sha9", "included_prs": [9], "status": "ok",
              "no_op": True}  # fmt: skip
    inputs = _inputs(prs=[_pr(9)], receipts=_record_receipt(record, []))
    apply = model.build_changes(inputs)[0]["apply"]
    assert apply["status"] == "ok" and apply["no_op"] is True
    assert apply["source"] == "keboola_record"


def test_drift_pr_credits_every_author_it_names() -> None:
    title = "Drift: 3 changes by alice@\u200bacme.com, bob@\u200bacme.com +1 more (17:00 UTC)"
    ids = {"alice@acme.com": "alice"}
    assert model.email_logins(title, ids) == ["alice", "bob@acme.com"]
    inputs = _inputs(prs=[_pr(4, kind="drift", author="github-actions", title=title,
                               merged_by="carol")], identities=ids)  # fmt: skip
    changes = model.build_changes(inputs)
    people = {p["login"]: p for p in model.build_people(inputs, changes, [])}
    assert people["alice"]["drift"][0]["roles"] == ["changed in Keboola UI"]
    assert people["bob@acme.com"]["drift"][0]["roles"] == ["changed in Keboola UI"]
    assert people["carol"]["drift"][0]["roles"] == ["accepted (merged)"]


def test_merge_only_person_gets_an_entry() -> None:
    inputs = _inputs(prs=[_pr(1, merged_by="sam")], receipts=[("r.json", _receipt([1]))])
    people = {p["login"]: p for p in model.build_people(inputs, model.build_changes(inputs), [])}
    assert [r["number"] for r in people["sam"]["merged_for_others"]] == [1]
    assert people["sam"]["shipped"] == []  # merging is not shipping
    assert people["alice"]["merged_for_others"] == []


def test_report_counts_applied_separately_from_merged() -> None:
    inputs = _inputs(prs=[_pr(1), _pr(2)],
                     receipts=[("r1.json", _receipt([1])), ("r2.json", _receipt([2], status="failed"))])  # fmt: skip
    text = render_report(_payload(inputs))
    assert "- Changes merged: 2 (" in text
    assert f"- Of those, confirmed applied to Keboola: 1 ([#1]({REPO}/pull/1))" in text
    assert "analytics: 2 change(s) merged" in text and "1 confirmed applied" in text


def test_report_escapes_user_text_so_nothing_remote_loads() -> None:
    evil = "Drift: ![x](https://evil.example/p.png) <img src=https://evil.example/i>"
    inputs = _inputs(prs=[_pr(5, kind="drift", state="OPEN", merged_at=None, closed_at=None,
                               title=evil, author_name="[Al](https://evil.example)")])  # fmt: skip
    text = render_report(_payload(inputs))
    assert "![x](" not in text
    assert "<img" not in text.replace("\\<img", "")  # only the escaped form
    assert "\\!\\[x\\]\\(https://evil.example/p.png\\)" in text
    assert "[Al](" not in text


def _subtree(tmp_path: Path) -> _Tree:
    repo = make_repo(tmp_path)
    return _Tree(repo / "data", repo, load_manifest(repo), None)


def test_prs_outside_a_subdirectory_tree_are_dropped(tmp_path: Path) -> None:
    files = {
        "10": "data/other/keboola.flow/x/_config.yml\n",
        "11": "website/index.html\n",
        "12": ".github/workflows/kbagent-apply.yml\n",
    }

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        number = args[3].split("/")[-2] if args[:2] == ["gh", "api"] else ""
        if number in files:
            return subprocess.CompletedProcess(args, 0, stdout=files[number], stderr="")
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="HTTP 502")

    service = TeamViewService(ConfigStore(tmp_path / "cfg"), runner=run, now=lambda: NOW)
    prs = [_pr(n, kind="other", labels=[]) for n in (10, 11, 12, 13)] + [_pr(14)]
    inputs = _inputs(prs=prs)
    warnings: list[dict[str, str]] = []
    kept = service._scope_to_tree(_subtree(tmp_path), inputs, warnings)
    assert [(p["number"], p.get("scope")) for p in kept] == [
        (10, None),
        (12, None),
        (13, "unknown"),
        (14, None),
    ]
    assert [w["code"] for w in warnings] == ["PR_SCOPE_UNKNOWN"]


def test_root_tree_keeps_every_pr(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    service = TeamViewService(ConfigStore(tmp_path / "cfg"), runner=_runner([]), now=lambda: NOW)
    tree = _Tree(repo, repo, load_manifest(repo), None)
    inputs = _inputs(prs=[_pr(1, kind="other", labels=[])])
    assert service._scope_to_tree(tree, inputs, []) == inputs.prs


@pytest.mark.parametrize(
    ("record", "local", "warned"),
    [
        ({"receipt": "r2.json", "source_sha": "s2", "status": "ok"}, [], True),
        ({"receipt": "r2.json", "source_sha": "s2", "status": "ok", "no_op": True}, [], False),
        (
            {"receipt": "r2.json", "source_sha": "s2", "status": "ok"},
            [("other-name.json", {"source_sha": "s2"})],
            False,
        ),
        ({"receipt": "r2.json", "source_sha": "s2", "status": "started"}, [], False),
    ],
)
def test_missing_receipt_warning_uses_sha_and_no_op(
    tmp_path: Path, record: dict[str, Any], local: list[Any], warned: bool
) -> None:
    repo = make_repo(tmp_path)
    service = TeamViewService(ConfigStore(tmp_path / "cfg"), runner=_runner([]), now=lambda: NOW)
    tree = _Tree(repo, None, load_manifest(repo), None)
    inputs = _inputs(apply_record=record, receipts=local + _record_receipt(record, local))
    codes = [w["code"] for w in service._staleness(tree, inputs)]
    assert ("RECEIPTS_BEHIND_KEBOOLA" in codes) is warned


def test_unreadable_project_registry_is_a_warning_not_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    service = TeamViewService(ConfigStore(tmp_path / "cfg"), runner=_runner([]), now=lambda: NOW)
    tree = _Tree(repo, repo, load_manifest(repo), "demo")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise ConfigError("config.json is corrupt")

    monkeypatch.setattr(service, "resolve_projects", boom)
    warnings: list[dict[str, str]] = []
    assert service._project_info(tree, warnings) is None
    assert warnings[0]["code"] == "PROJECT_UNREADABLE"
    monkeypatch.setattr(service._config_store, "load", boom)
    warnings = []
    assert service._alias_for(tree.manifest, warnings) is None
    assert warnings[0]["code"] == "PROJECT_UNREADABLE"
