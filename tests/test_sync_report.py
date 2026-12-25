"""Tests for ``kbagent sync report`` (#1065, PR mode).

The git sections run against a real temporary repository with crafted
history (dates, authors, merge and squash commits); Keboola is a mocked
client; ``gh`` is a fake runner, so no test needs the network or GitHub.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.commands._sync_report import render_markdown
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services._sync_report_sources import (
    read_direct_writes,
    read_drift_prs,
    read_git_history,
)
from keboola_agent_cli.services.sync_report_service import ReportOptions, SyncReportService

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
TOKEN = "901-report-fakeTestToken"
PROJECT_ID = 258
TREE = "main"
FLOW_A = "extractor/keboola.flow/flow-a"  # stale, no description, no trigger
FLOW_B = "other/keboola.flow/flow-b"  # has a description
FLOW_C = "other/keboola.flow/flow-c"  # committed recently
EXTRACTOR = "extractor/keboola.ex-db/orders"

runner = CliRunner()


def _git(repo: Path, *args: str, when: datetime | None = None, author: str = "Alice") -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com",
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": f"{author.lower()}@example.com",
    }
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _commit(
    repo: Path, files: dict[str, str], message: str, when: datetime, author: str = "Alice"
) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, when=when, author=author)


def _manifest(project_id: int = PROJECT_ID) -> dict[str, Any]:
    configs = [
        {"branchId": 1, "componentId": "keboola.flow", "id": "101", "path": FLOW_A},
        {"branchId": 1, "componentId": "keboola.flow", "id": "102", "path": FLOW_B},
        {"branchId": 1, "componentId": "keboola.flow", "id": "103", "path": FLOW_C},
        {"branchId": 1, "componentId": "keboola.ex-db", "id": "201", "path": EXTRACTOR},
    ]
    return {
        "version": 2,
        "project": {"id": project_id, "apiHost": "connection.keboola.com"},
        "naming": {},
        "branches": [{"id": 1, "path": TREE}],
        "configurations": configs,
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo whose sync tree is the subdirectory ``kbc/``, with crafted history."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    tree = "kbc"
    old = NOW - timedelta(days=200)
    _commit(
        repo,
        {
            f"{tree}/.keboola/manifest.json": json.dumps(_manifest()),
            f"{tree}/{TREE}/{FLOW_A}/_config.yml": "name: Flow A\n",
            f"{tree}/{TREE}/{FLOW_B}/_config.yml": "name: Flow B\ndescription: Owned\n",
            f"{tree}/{TREE}/{FLOW_C}/_config.yml": "name: Flow C\n",
            f"{tree}/{TREE}/{EXTRACTOR}/_config.yml": "name: Orders\n",
        },
        "initial pull",
        old,
    )
    _commit(repo, {"README.md": "outside the sync tree\n"}, "docs", NOW - timedelta(days=1))
    _commit(
        repo,
        {f"{tree}/{TREE}/{EXTRACTOR}/_config.yml": "name: Orders v2\n"},
        "Tune orders extractor (#12)",
        NOW - timedelta(days=2),
        author="Bob",
    )
    _commit(
        repo,
        {f"{tree}/{TREE}/{FLOW_C}/_config.yml": "name: Flow C v2\n"},
        "edit flow c",
        NOW - timedelta(days=3),
    )
    # A Drift PR merged with a merge commit.
    _git(repo, "checkout", "-q", "-b", "kbagent-drift/orders")
    _commit(
        repo,
        {f"{tree}/{TREE}/{EXTRACTOR}/rows/r1/_config.yml": "name: r1\n"},
        "drift: orders changed in the UI",
        NOW - timedelta(days=1, hours=2),
        author="kbagent-bot",
    )
    _git(repo, "checkout", "-q", "main")
    _git(
        repo,
        "merge",
        "-q",
        "--no-ff",
        "kbagent-drift/orders",
        "-m",
        "Merge pull request #13 from acme/kbagent-drift/orders",
        when=NOW - timedelta(days=1, hours=1),
        author="Carol",
    )
    return repo / tree


def _no_gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    if args[0] == "gh":
        raise FileNotFoundError("gh")
    return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check comes in kwargs


def _gh_answers(prs: list[dict[str, Any]]):
    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] == "gh":
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(prs), stderr="")
        return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check comes in kwargs

    return run


def _store(tmp_path: Path, project_id: int = PROJECT_ID) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path / "config")
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TOKEN,
            project_name="Prod",
            project_id=project_id,
        ),
    )
    return store


def _client(jobs: list[dict[str, Any]] | None = None) -> MagicMock:
    client = MagicMock()
    client.list_jobs.return_value = jobs or []
    client.list_component_configs.return_value = [
        {
            "id": "s1",
            "configuration": {"target": {"componentId": "keboola.flow", "configurationId": "102"}},
        }
    ]
    client.list_triggers.return_value = [
        {"id": "t1", "component": "keboola.flow", "configurationId": "103"},
        # Same config id, another component: does not start flow 101.
        {"id": "t2", "component": "keboola.ex-db", "configurationId": "101"},
    ]
    client.get_config_version.return_value = {"version": 1, "changeDescription": ""}
    return client


def _service(store: ConfigStore, client: MagicMock, run: Any = _no_gh) -> SyncReportService:
    return SyncReportService(
        config_store=store, client_factory=lambda url, token: client, runner=run, now=lambda: NOW
    )


def _options(root: Path, alias: str | None = "prod", days: int = 7) -> ReportOptions:
    return ReportOptions(project_root=root, alias=alias, days=days, stale_days=90)


class TestGitSections:
    def test_activity_per_author_folder_and_config(self, repo: Path, tmp_path: Path) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        activity = report["activity"]
        # The README commit is outside the sync tree; the 200-day-old pull is outside the window.
        assert activity["commits"] == 3
        assert {(a["author"], a["commits"]) for a in activity["authors"]} == {
            ("Alice", 1),
            ("Bob", 1),
            ("kbagent-bot", 1),
        }
        assert {f["folder"]: f["commits"] for f in activity["folders"]} == {
            "extractor": 2,
            "other": 1,
        }
        touched = {c["config_id"]: c["commits"] for c in activity["configs_touched"]}
        assert touched == {"201": 2, "103": 1}
        assert "not productivity" in activity["note"]

    def test_merged_prs_from_merge_and_squash_commits(self, repo: Path, tmp_path: Path) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        prs = {pr["number"]: pr for pr in report["activity"]["merged_prs"]}
        assert set(prs) == {12, 13}
        assert prs[13]["drift"] is True
        assert prs[12]["drift"] is False
        assert report["drift"]["commits"] == 1
        assert report["drift"]["merged_prs"] == [13]

    def test_window_excludes_older_commits(self, repo: Path, tmp_path: Path) -> None:
        history = read_git_history(repo, NOW - timedelta(days=1, hours=12))
        subjects = {c.subject for c in history.commits}
        assert subjects == {"drift: orders changed in the UI"}
        assert [m.pr_number for m in history.merges] == [13]

    def test_not_a_git_repo_degrades_with_warning(self, tmp_path: Path) -> None:
        root = tmp_path / "plain"
        (root / ".keboola").mkdir(parents=True)
        (root / ".keboola" / "manifest.json").write_text(json.dumps(_manifest()))
        report = _service(_store(tmp_path), _client()).build_report(_options(root))
        codes = {w["code"] for w in report["warnings"]}
        assert "GIT_HISTORY_UNAVAILABLE" in codes
        assert report["activity"]["git_available"] is False
        assert report["activity"]["commits"] == 0
        assert report["unowned"]["stale_flows_checked"] is False

    def test_stale_flows_need_no_commit_and_no_description(
        self, repo: Path, tmp_path: Path
    ) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        stale = report["unowned"]["stale_flows"]
        # B has a description, C was committed 3 days ago; only A is unowned.
        assert [(f["config_id"], f["name"]) for f in stale] == [("101", "Flow A")]
        assert stale[0]["last_commit"].startswith("2026-05")

    def test_shallow_clone_reports_no_staleness(self, repo: Path, tmp_path: Path) -> None:
        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if args[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(args, 0, stdout="true\n", stderr="")
            return _no_gh(args, **kwargs)

        report = _service(_store(tmp_path), _client(), run).build_report(_options(repo))
        assert "GIT_SHALLOW_CLONE" in {w["code"] for w in report["warnings"]}
        assert report["unowned"]["stale_flows_checked"] is False
        assert report["unowned"]["stale_flows"] == []

    def test_failed_last_commit_read_is_unknown_not_stale(self, repo: Path, tmp_path: Path) -> None:
        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if any(a.endswith("%cI") for a in args):
                raise subprocess.TimeoutExpired(args, 60)
            return _no_gh(args, **kwargs)

        report = _service(_store(tmp_path), _client(), run).build_report(_options(repo))
        assert "STALE_FLOWS_UNKNOWN" in {w["code"] for w in report["warnings"]}
        assert report["unowned"]["stale_flows"] == []
        assert report["unowned"]["stale_flows_checked"] is False

    def test_last_commit_dates_in_one_git_call(self, repo: Path, tmp_path: Path) -> None:
        calls: list[list[str]] = []

        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            calls.append(args)
            return _no_gh(args, **kwargs)

        _service(_store(tmp_path), _client(), run).build_report(_options(repo))
        assert sum(any(a.endswith("%cI") for a in c) for c in calls) == 1

    def test_inherited_git_dir_is_ignored(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "nowhere"))
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert report["activity"]["commits"] == 3

    def test_config_no_longer_in_manifest_still_counts(self, repo: Path, tmp_path: Path) -> None:
        gone = f"{TREE}/extractor/keboola.ex-old/gone/_config.yml"
        _commit(repo.parent, {f"kbc/{gone}": "name: gone\n"}, "add old", NOW - timedelta(hours=5))
        (repo / gone).unlink()
        _commit(repo.parent, {}, "drop old", NOW - timedelta(hours=4))
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        touched = {
            (c["component_id"], c["config_id"], c["path"]): c["commits"]
            for c in report["activity"]["configs_touched"]
        }
        assert touched[("keboola.ex-old", "", f"{TREE}/extractor/keboola.ex-old/gone")] == 2

    def test_markdown_escapes_table_and_subject_text(self, repo: Path, tmp_path: Path) -> None:
        _commit(
            repo.parent,
            {f"kbc/{TREE}/{EXTRACTOR}/_config.yml": "name: Orders v3\n"},
            "Fix a | b `x` (#14)",
            NOW - timedelta(hours=3),
            author="Eve | Ops",
        )
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        text = render_markdown(report)
        assert "| Eve \\| Ops | 1 |" in text
        assert "- #14 Fix a \\| b \\`x\\` (#14)" in text

    def test_coverage_line_heads_the_report(self, repo: Path, tmp_path: Path) -> None:
        # W19: the coverage matrix in one line, "auditable by convention", never "enforced".
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert "auditable by convention" in report["coverage"]
        text = render_markdown(report)
        header = text.split("## Activity", 1)[0]
        assert report["coverage"] in header
        assert "not enforced" in header

    def test_description_file_counts_as_description(self, repo: Path, tmp_path: Path) -> None:
        (repo / TREE / FLOW_A / "_description.md").write_text("Owner: data team\n")
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert report["unowned"]["stale_flows"] == []


@pytest.mark.parametrize(
    "hours,state", [(1, "fresh"), (24, "fresh"), (25, "stale"), (None, "never")]
)
def test_last_successful_drift(repo: Path, tmp_path: Path, hours: int | None, state: str) -> None:
    checked = NOW - timedelta(hours=hours) if hours is not None else None

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[:3] == ["gh", "run", "list"]:
            assert args[args.index("--workflow") + 1] == "kbagent-drift.yml"
            assert args[args.index("--status") + 1] == "success"
            runs = (
                [{"updatedAt": checked.isoformat().replace("+00:00", "Z"), "conclusion": "success"}]
                if checked
                else []
            )
            return subprocess.CompletedProcess(args, 0, json.dumps(runs))
        return _no_gh(args, **kwargs)

    report = _service(_store(tmp_path), _client(), run).build_report(_options(repo, days=1))
    assert report["drift"]["last_success_at"] == (checked.isoformat() if checked else None)
    assert report["drift"]["freshness"] == state
    codes = {w["code"] for w in report["warnings"] if w["code"].startswith("DRIFT_")}
    assert codes == (set() if state == "fresh" else {f"DRIFT_{state.upper()}"})
    assert not report["errors"]


def test_old_deletion_explains_earlier_versions(repo: Path, tmp_path: Path) -> None:
    from keboola_agent_cli.sync.apply_receipt import receipt_name, write_receipt

    for hours, change in [
        (2, {"change_type": "modified", "written_version": 2}),
        (
            1,
            {
                "change_type": "deleted",
                "path": "",
                "version_before": 2,
                "origin": {"match": "unsupported_path", "pr": None, "actor": {"mode": "unknown"}},
            },
        ),
    ]:
        when = NOW - timedelta(hours=hours)
        write_receipt(
            repo,
            {
                "receipt": receipt_name(when, "a" * 40),
                "status": "ok",
                "project_id": PROJECT_ID,
                "finished_at": when.isoformat(),
                "configs": [{"component_id": "keboola.ex-db", "config_id": "201", **change}],
            },
        )
    client = _client()
    report = _service(_store(tmp_path), client).build_report(_options(repo))
    deletion, earlier = [apply["changes"][0] for apply in report["apply_evidence"]]
    assert deletion["pr"] is None and deletion["workflow_actor"] is None
    assert deletion["history_reason"] == earlier["history_reason"]
    client.get_config_version.assert_not_called()


class TestDriftPrs:
    def test_missing_gh_is_a_warning(self, repo: Path, tmp_path: Path) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert report["drift"]["freshness"] == "unknown"
        assert report["drift"]["last_success_at"] is None
        assert "DRIFT_UNKNOWN" in {w["code"] for w in report["warnings"]}
        assert report["drift"]["github"] == {"checked": False, "reason": "gh is not installed"}
        assert "GH_UNAVAILABLE" in {w["code"] for w in report["warnings"]}

    def test_gh_failure_is_a_warning(self, tmp_path: Path) -> None:
        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(
                args, 4, stdout="", stderr="gh auth login required\n"
            )

        counts = read_drift_prs(tmp_path, NOW, run)
        assert counts.checked is False
        assert counts.unavailable_reason == "gh auth login required"

    def test_limit_reached_is_flagged(self, tmp_path: Path) -> None:
        prs = [{"number": n, "state": "MERGED"} for n in range(500)]
        counts = read_drift_prs(tmp_path, NOW, _gh_answers(prs))
        assert counts.limit_reached is True

    def test_counts_by_state_in_window(self, tmp_path: Path) -> None:
        recent = (NOW - timedelta(days=2)).isoformat()
        old = (NOW - timedelta(days=30)).isoformat()
        prs = [
            {"number": 1, "state": "OPEN", "createdAt": recent, "closedAt": None, "mergedAt": None},
            {
                "number": 2,
                "state": "MERGED",
                "createdAt": old,
                "closedAt": recent,
                "mergedAt": recent,
            },
            {
                "number": 3,
                "state": "CLOSED",
                "createdAt": recent,
                "closedAt": recent,
                "mergedAt": None,
            },
            {"number": 4, "state": "CLOSED", "createdAt": old, "closedAt": old, "mergedAt": None},
        ]
        counts = read_drift_prs(tmp_path, NOW - timedelta(days=7), _gh_answers(prs))
        assert (counts.open, counts.opened_in_window) == (1, 2)
        assert (counts.merged_in_window, counts.closed_unmerged_in_window) == (1, 1)


class TestDirectWrites:
    def test_missing_log_is_empty(self, tmp_path: Path) -> None:
        log = read_direct_writes(tmp_path, NOW)
        assert (log.present, log.entries, log.invalid_lines) == (False, [], 0)

    def test_window_and_invalid_lines(self, tmp_path: Path) -> None:
        (tmp_path / ".keboola").mkdir()
        lines = [
            json.dumps(
                {
                    "time": "2026-12-01T10:00:00Z",
                    "command": "config update",
                    "reason": "outage",
                    "user": "ann",
                    "outcome": "ok",
                }
            ),
            json.dumps(
                {
                    "time": "2026-12-02T10:00:00",
                    "command": "sync push",
                    "reason": "fix",
                    "user": "bo",
                }
            ),
            json.dumps(
                {"time": "2026-10-01T10:00:00Z", "command": "old", "reason": "x", "user": "c"}
            ),
            "not json",
            json.dumps({"command": "no time"}),
            "",
        ]
        (tmp_path / ".keboola" / "direct-writes.log").write_text("\n".join(lines))
        log = read_direct_writes(tmp_path, NOW - timedelta(days=7))
        assert [e["user"] for e in log.entries] == ["ann", "bo"]
        assert [e["outcome"] for e in log.entries] == ["ok", None]
        assert log.invalid_lines == 2

    def test_unreadable_log_is_a_warning(self, repo: Path, tmp_path: Path) -> None:
        (repo / ".keboola" / "direct-writes.log").mkdir()  # opening a directory fails
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert "DIRECT_WRITES_LOG_UNREADABLE" in {w["code"] for w in report["warnings"]}
        assert report["direct_writes"]["entries"] == []

    def test_invalid_lines_warn_in_report(self, repo: Path, tmp_path: Path) -> None:
        (repo / ".keboola" / "direct-writes.log").write_text("{broken\n")
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert "DIRECT_WRITES_LOG_INVALID_LINES" in {w["code"] for w in report["warnings"]}
        assert report["direct_writes"]["log_present"] is True


def _job(
    job_id: str,
    version: Any,
    days_ago: float,
    config: str = "201",
    ended_days_ago: float | None = None,
) -> dict[str, Any]:
    ended = days_ago if ended_days_ago is None else ended_days_ago
    return {
        "endTime": (NOW - timedelta(days=ended)).isoformat(),
        "id": job_id,
        "status": "error",
        "component": "keboola.ex-db",
        "config": config,
        "branchId": 1,
        "createdTime": (NOW - timedelta(days=days_ago)).isoformat(),
        # The Queue API keeps the version a job ran in result.configVersion,
        # never at the top level (verified on a live project in review).
        "result": {"message": "boom", "configVersion": version},
    }


_VERSIONS = {
    5: {
        "version": 5,
        "changeDescription": "PR #42 abc1234 by alice: Tune",
        "creatorToken": {"description": "ci"},
    },
    4: {
        "version": 4,
        "changeDescription": "Edited in the UI",
        "creatorToken": {"description": "bob@x"},
    },
}


def _version_by_number(component: str, config: str, version: int, **_: Any) -> dict[str, Any]:
    return _VERSIONS[version]


class TestFailures:
    def test_failed_job_joined_to_pr(self, repo: Path, tmp_path: Path) -> None:
        client = _client([_job("j1", "5", 1), _job("j2", 4, 2), _job("j-old", 3, 30)])
        client.get_config_version.side_effect = _version_by_number
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        jobs = {j["job_id"]: j for j in report["failures"]["jobs"]}
        assert set(jobs) == {"j1", "j2"}
        assert (jobs["j1"]["pr"], jobs["j1"]["pr_commit"], jobs["j1"]["pr_author"]) == (
            42,
            "abc1234",
            "alice",
        )
        assert jobs["j1"]["config_version"] == "5"
        assert jobs["j2"]["pr"] is None
        assert jobs["j2"]["pr_reason"] == "the version's change description names no PR"
        assert jobs["j2"]["version_author"] == "bob@x"
        # One direct read per version, on the job's branch.
        assert sorted(c.args[2] for c in client.get_config_version.call_args_list) == [4, 5]
        assert all(c.kwargs["branch_id"] == 1 for c in client.get_config_version.call_args_list)
        assert report["errors"] == []

    def test_top_level_config_version_is_only_a_fallback(self, repo: Path, tmp_path: Path) -> None:
        job = _job("j1", 4, 1)
        job["configVersion"] = 5  # ignored: result.configVersion is what ran
        client = _client([job])
        client.get_config_version.side_effect = _version_by_number
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert report["failures"]["jobs"][0]["config_version"] == 4

    def test_same_version_read_once(self, repo: Path, tmp_path: Path) -> None:
        client = _client([_job("j1", 5, 1), _job("j2", 5, 2)])
        client.get_config_version.side_effect = _version_by_number
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert [j["pr"] for j in report["failures"]["jobs"]] == [42, 42]
        client.get_config_version.assert_called_once()

    def test_job_created_before_window_but_failed_inside_counts(
        self, repo: Path, tmp_path: Path
    ) -> None:
        client = _client([_job("j-long", 5, 10, ended_days_ago=1)])
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert [j["job_id"] for j in report["failures"]["jobs"]] == ["j-long"]
        assert client.list_jobs.call_args.kwargs["sort_by"] == "endTime"

    def test_deleted_config_is_a_reason_not_an_error(self, repo: Path, tmp_path: Path) -> None:
        client = _client([_job("j1", 5, 1)])
        client.get_config_version.side_effect = KeboolaApiError(
            message="Configuration not found", status_code=404, error_code=ErrorCode.NOT_FOUND
        )
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        job = report["failures"]["jobs"][0]
        assert job["pr"] is None
        assert "no longer exists" in job["pr_reason"]
        assert report["errors"] == []

    def test_version_read_failure_is_a_report_error(self, repo: Path, tmp_path: Path) -> None:
        client = _client([_job("j1", 5, 1), _job("j2", 4, 2)])
        client.get_config_version.side_effect = KeboolaApiError(
            message="Server error", status_code=500, error_code=ErrorCode.API_ERROR
        )
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert all("could not be read" in j["pr_reason"] for j in report["failures"]["jobs"])
        # One entry per configuration; its other versions are not read after a failure.
        assert [e["section"] for e in report["errors"]] == ["failures"]
        client.get_config_version.assert_called_once()

    def test_version_payload_not_an_object_is_a_report_error(
        self, repo: Path, tmp_path: Path
    ) -> None:
        client = _client([_job("j1", 5, 1)])
        client.get_config_version.return_value = ["unexpected"]
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert report["errors"][0]["error_code"] == "API_ERROR"
        assert "could not be read" in report["failures"]["jobs"][0]["pr_reason"]

    def test_version_read_budget(self, repo: Path, tmp_path: Path) -> None:
        jobs = [_job(f"j{i}", 1, 1, config=f"c{i}") for i in range(60)]
        client = _client(jobs)
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert client.get_config_version.call_count == 50
        reasons = [j["pr_reason"] or "" for j in report["failures"]["jobs"]]
        assert sum("not looked up" in r for r in reasons) == 10
        assert "VERSION_READ_BUDGET_REACHED" in {w["code"] for w in report["warnings"]}

    def test_job_without_config_or_version(self, repo: Path, tmp_path: Path) -> None:
        no_config = {**_job("j1", 5, 1), "config": None}
        no_version = _job("j2", None, 1)
        report = _service(_store(tmp_path), _client([no_config, no_version])).build_report(
            _options(repo)
        )
        jobs = {j["job_id"]: j for j in report["failures"]["jobs"]}
        assert jobs["j1"]["pr_reason"] == "the job ran no stored configuration"
        assert jobs["j2"]["pr_reason"] == "the job records no configuration version"
        assert jobs["j2"]["config_version"] is None
        # No "vNone" / "version :" in the human views.
        text = render_markdown(report)
        assert "version None" not in text
        assert "version :" not in text

    def test_job_listing_failure_is_a_report_error(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_jobs.side_effect = KeboolaApiError(
            message="Invalid token", status_code=401, error_code=ErrorCode.INVALID_TOKEN
        )
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert report["failures"]["checked"] is False
        assert report["errors"][0]["section"] == "failures"


class TestUntriggeredFlows:
    def test_flows_without_schedule_or_trigger(self, repo: Path, tmp_path: Path) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        unowned = report["unowned"]
        # 102 has a schedule, 103 a table trigger.
        assert [f["config_id"] for f in unowned["untriggered_flows"]] == ["101"]
        assert unowned["triggers_checked"] is True
        assert unowned["cross_project_triggers_checked"] is False

    def test_trigger_listing_failure_is_a_report_error(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_triggers.side_effect = KeboolaApiError(
            message="Forbidden", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )
        report = _service(_store(tmp_path), client).build_report(_options(repo))
        assert report["unowned"]["triggers_checked"] is False
        assert report["errors"][0]["section"] == "untriggered_flows"


class TestProject:
    def test_no_project_skips_keboola_sections(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        report = _service(_store(tmp_path), client).build_report(_options(repo, alias=None))
        assert "NO_PROJECT" in {w["code"] for w in report["warnings"]}
        assert report["failures"]["checked"] is False
        client.list_jobs.assert_not_called()

    def test_tree_of_another_project_is_refused(self, repo: Path, tmp_path: Path) -> None:
        with pytest.raises(ConfigError):
            _service(_store(tmp_path, project_id=999), _client()).build_report(_options(repo))


class TestCli:
    def _invoke(self, tmp_path: Path, *args: str) -> Any:
        config_dir = tmp_path / "empty-config"
        config_dir.mkdir(exist_ok=True)
        return runner.invoke(
            app, ["--config-dir", str(config_dir), *args], env={"KBAGENT_PROJECT": None}
        )

    def test_json_without_project(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            tmp_path, "--json", "sync", "report", "-d", str(repo), "--days", "400"
        )
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.stdout)
        codes = {w["code"] for w in envelope["warnings"]}
        assert "NO_PROJECT" in codes
        assert envelope["data"]["activity"]["commits"] >= 4
        assert "markdown" not in envelope["data"]

    def test_markdown_digest(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(tmp_path, "sync", "report", "-d", str(repo), "--format", "markdown")
        assert result.exit_code == 0, result.output
        assert result.stdout.startswith("# Sync report: last 7 day(s)")
        assert "## Unowned production" in result.stdout
        # Warnings go to stderr, so the digest on stdout stays committable.
        assert "Warning" not in result.stdout

    def test_json_markdown_carries_digest(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            tmp_path, "--json", "sync", "report", "-d", str(repo), "--format", "markdown"
        )
        assert json.loads(result.stdout)["data"]["markdown"].startswith("# Sync report")

    def test_missing_manifest(self, tmp_path: Path) -> None:
        result = self._invoke(tmp_path, "--json", "sync", "report", "-d", str(tmp_path))
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"]["code"] == "NOT_INITIALIZED"

    def test_days_must_be_positive(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(tmp_path, "sync", "report", "-d", str(repo), "--days", "0")
        assert result.exit_code == 2

    def test_days_has_an_upper_bound(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(tmp_path, "sync", "report", "-d", str(repo), "--days", "99999")
        assert result.exit_code == 2

    def test_report_errors_exit_1_after_output(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        client = _client()
        client.list_jobs.side_effect = KeboolaApiError(
            message="Invalid token", status_code=401, error_code=ErrorCode.INVALID_TOKEN
        )
        service = _service(store, client)
        monkeypatch.setattr(
            "keboola_agent_cli.cli.SyncReportService", lambda **_: service, raising=False
        )
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(store.config_dir),
                "--json",
                "sync",
                "report",
                "-d",
                str(repo),
                "-p",
                "prod",
            ],
        )
        assert result.exit_code == 1, result.output
        envelope = json.loads(result.stdout)
        assert envelope["exit_code"] == 1
        assert envelope["data"]["errors"][0]["section"] == "failures"

    def test_headline_counts_failed_sections(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _store(tmp_path)
        client = _client([_job(f"j{i}", 5, 1, config=f"c{i}") for i in range(3)])
        client.get_config_version.side_effect = KeboolaApiError(
            message="Server error", status_code=500, error_code=ErrorCode.API_ERROR
        )
        service = _service(store, client)
        monkeypatch.setattr(
            "keboola_agent_cli.cli.SyncReportService", lambda **_: service, raising=False
        )
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(store.config_dir),
                "sync",
                "report",
                "-d",
                str(repo),
                "-p",
                "prod",
            ],
        )
        assert result.exit_code == 1, result.output
        # Three version-read errors are ONE failed section of two.
        assert "Failed: 1 of 2 Keboola report sections. 1 Keboola report section(s) read." in (
            " ".join(result.stdout.split())
        )


class TestOwnership:
    """W25: OWNERS.yml groups the report per team and splits unowned production."""

    def _owners(self, repo: Path) -> None:
        (repo / "OWNERS.yml").write_text(
            "version: 1\n"
            "rules:\n"
            "  - path: extractor\n"
            "    team: ingest\n"
            "    service: CRM\n"
            "  - path: other/keboola.flow/flow-b\n"
            "    team: platform\n",
            encoding="utf-8",
        )

    def test_without_owners_file_nothing_is_called_ownerless(
        self, repo: Path, tmp_path: Path
    ) -> None:
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert report["ownership"]["checked"] is False
        assert report["unowned"]["owners_checked"] is False
        assert report["unowned"]["ownerless_flows"] == []
        text = render_markdown(report)
        assert "Flows without an owner (no OWNERS.yml rule): not checked" in text
        assert "## Teams and services" in text

    def test_per_team_section_and_split_unowned(self, repo: Path, tmp_path: Path) -> None:
        self._owners(repo)
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        teams = {row["team"]: row for row in report["ownership"]["teams"]}
        # The extractor (201, 2 commits) belongs to ingest; flow C (103) to nobody.
        assert teams["ingest"]["config_commits"] == 2
        assert teams[""]["config_commits"] == 1
        unowned = report["unowned"]
        # Flow A lives under extractor/ (ingest), flow B has its own rule.
        assert [f["config_id"] for f in unowned["ownerless_flows"]] == ["103"]
        # The trigger check is unchanged and reported apart.
        assert [f["config_id"] for f in unowned["untriggered_flows"]] == ["101"]
        text = render_markdown(report)
        assert "Flows without an owner (no OWNERS.yml rule): Flow C v2 (103)." in text
        assert "Flows without a trigger (no schedule, no table trigger): Flow A (101)" in text
        assert "| ingest | CRM | 2 | 0 |" in text

    def test_invalid_owners_file_is_a_warning(self, repo: Path, tmp_path: Path) -> None:
        (repo / "OWNERS.yml").write_text("rules: 3\n", encoding="utf-8")
        report = _service(_store(tmp_path), _client()).build_report(_options(repo))
        assert "OWNERS_FILE_INVALID" in {w["code"] for w in report["warnings"]}
        assert report["ownership"]["checked"] is False
        assert report["errors"] == []


def test_stopped_before_production(repo: Path, tmp_path: Path) -> None:
    url = "https://github.com/acme/demo/actions/runs/812"
    check = {
        "workflowName": "kbagent preview",
        "name": "output-check",
        "conclusion": "FAILURE",
        "detailsUrl": url + "/job/45",
        "completedAt": "2026-12-02T18:00:00Z",
    }
    pr = {
        "number": 104,
        "state": "CLOSED",
        "title": "Wrong total",
        "headRefOid": "a" * 40,
        "author": {"login": "padak"},
        "files": [{"path": "kbc/main/sql/a.sql"}],
        "statusCheckRollup": [check],
    }
    prs = [
        pr,
        dict(pr, number=105, state="OPEN"),
        dict(pr, number=106, state="MERGED"),
        dict(pr, number=107, files=[{"path": "kbc2/a"}]),
        dict(pr, number=108, statusCheckRollup=[dict(check, workflowName="other")]),
        dict(pr, number=109, statusCheckRollup=[dict(check, completedAt="2025-01-01T00:00:00Z")]),
    ]
    result = _service(_store(tmp_path), _client(), _gh_answers(prs)).build_report(_options(repo))
    stopped = result["stopped_before_production"]
    assert [p["number"] for p in stopped] == [104, 105]
    assert stopped[0]["failed_checks"] == [{"name": "output-check", "run_url": url}]
    assert "Stopped before production" in render_markdown(result)
    assert url in render_markdown(result)


def test_stopped_access_denied_is_not_an_error(repo: Path, tmp_path: Path) -> None:
    def denied(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] == "gh":
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="forbidden")
        return _no_gh(args, **kwargs)

    report = _service(_store(tmp_path), _client(), denied).build_report(_options(repo))
    assert report["stopped_before_production"] == []
    assert not report["errors"]
    assert report["drift"]["freshness"] == "unknown"
    assert "DRIFT_UNKNOWN" in {w["code"] for w in report["warnings"]}
    assert any("Stopped PR" in w["message"] for w in report["warnings"])


@pytest.mark.parametrize("bad_field", ["url", "title", "completedAt"])
def test_malformed_stopped_pr_is_isolated(repo: Path, tmp_path: Path, bad_field: str) -> None:
    check = {
        "workflowName": "kbagent check",
        "name": "check",
        "conclusion": "FAILURE",
        "detailsUrl": "https://github.com/acme/demo/actions/runs/43/job/12",
        "completedAt": "2026-12-02T18:00:00Z",
    }
    pr = {
        "number": 101,
        "title": "Bad data",
        "state": "OPEN",
        "author": {"login": "dev"},
        "files": [{"path": "kbc/main/sql/b"}],
        "statusCheckRollup": [check],
        "headRefOid": "a" * 40,
    }
    broken: dict[str, Any] = dict(pr, number=102, statusCheckRollup=[check.copy()])
    if bad_field == "url":
        broken["statusCheckRollup"][0]["detailsUrl"] = "https://example.org/other"
    elif bad_field == "title":
        del broken["title"]
    else:
        del broken["statusCheckRollup"][0]["completedAt"]
    report = _service(
        _store(tmp_path), _client(), _gh_answers([pr, broken, dict(pr, number=103)])
    ).build_report(_options(repo))
    assert [row["number"] for row in report["stopped_before_production"]] == [101, 103]
    assert any("#102" in w["message"] for w in report["warnings"])
    assert all(w["code"] != "GH_UNAVAILABLE" for w in report["warnings"])


@pytest.mark.parametrize(
    "workflow,job",
    [
        ("kbagent check", "check"),
        ("kbagent preview", "preview"),
        ("kbagent preview", "output-check"),
        ("kbagent preview cleanup", "preview"),
    ],
)
def test_namespaced_check_keeps_report_output(
    repo: Path, tmp_path: Path, workflow: str, job: str
) -> None:
    url = "https://github.com/acme/demo/actions/runs/123"
    check = {
        "workflowName": workflow,
        "name": job,
        "conclusion": "FAILURE",
        "detailsUrl": url,
        "completedAt": "2026-12-02T18:00:00Z",
    }
    pr = {
        "number": 1,
        "title": "Demo",
        "state": "OPEN",
        "author": {"login": "dev"},
        "files": [{"path": "kbc/file"}],
        "statusCheckRollup": [check],
        "headRefOid": "b" * 40,
    }
    prs = [pr, dict(pr, number=2, statusCheckRollup=[dict(check, name="kbagent-" + job)])]
    result = _service(_store(tmp_path), _client(), _gh_answers(prs)).build_report(_options(repo))
    assert [row["failed_checks"] for row in result["stopped_before_production"]] == [
        [{"name": job, "run_url": url}]
    ] * 2


@pytest.mark.parametrize(
    "event", [None, {"schedule": "0 6 * * 1"}, {"inputs": {}, "ref": "refs/heads/main"}]
)
def test_credential_guard_report(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any] | None
) -> None:
    import hashlib

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if event:
        source = repo.parent / "event.json"
        source.write_text(json.dumps(event))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))

    from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

    m = load_manifest(repo)
    m.pr_mode = True
    path = repo / TREE / EXTRACTOR / "_config.yml"
    path.write_text("parameters: {password: synthetic-hidden}")
    next(c for c in m.configurations if c.id == "201").metadata["pull_hash"] = hashlib.sha256(
        path.read_bytes()
    ).hexdigest()
    save_manifest(repo, m)
    report = _service(_store(tmp_path), _client()).build_report(_options(repo))
    assert "/parameters/password" in str(report["existing_plaintext_credentials"])
    assert "existing plaintext credentials" in render_markdown(report).lower()
    assert "synthetic-hidden" not in str(report) + render_markdown(report)
