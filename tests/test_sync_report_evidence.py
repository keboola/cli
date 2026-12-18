"""Receipt membership alone cannot attribute a configuration or prove its data."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from keboola_agent_cli.services._sync_report_evidence import Revision, changes, history


def test_batch_with_workflow_only_merge(tmp_path: Path) -> None:
    raw = "\0a\0b d\0Merge pull request #86 from fork/x\0[autonomous:codex:padak] Test\0\nmain/sql/a/x.sql\0\0b\0c\0CI (#89)\0\0\0c\0z\0[human] Change (#88)\0\0\nmain/sql/ab/y.sql\0"
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, raw))
    receipt = {
        "source_sha": "a",
        "previous_source_sha": "z",
        "included_prs": [86, 88, 89],
        "configs": [{"path": "sql/a", "written_version": 2}, {"path": "sql/ab", "error": "failed"}],
    }
    first, second = changes(receipt, "main", history(tmp_path, runner))
    runner.assert_called_once()
    assert first["pr"] == 86 and first["pr_sha"] == "a"
    assert first["actor"] == {"mode": "unknown"}
    assert first["output_verification"] == "unverified"
    assert second["pr"] == 88 and second["actor"]["mode"] == "unknown"
    assert second["has_error"] and second["written_version"] is None


@pytest.mark.parametrize(
    ("prs", "parent", "path", "reason"),
    [
        ([86, 88], "b", "sql/a", "ambiguous"),
        ([86, 88], "wrong", "sql/a", "incomplete_history"),
        ([86, 88, 89], "b", "sql/a", "incomplete_history"),
        ([86], "b", "", "unsupported_path"),
        ([86], "b", "sql/c", "no_match"),
        ([None], "b", "sql/a", "incomplete_history"),
    ],
)
def test_unresolved(prs: list, parent: str, path: str, reason: str) -> None:
    revs = [
        Revision("a", [parent], 86, "[human] A", ["main/sql/a/x"]),
        Revision("b", ["c"], 88, "[human] B", ["main/sql/a/y"]),
    ]
    (row,) = changes(
        {
            "source_sha": "a",
            "previous_source_sha": "c" if len(prs) > 1 else "b",
            "included_prs": prs,
            "configs": [{"path": path}],
        },
        "main",
        revs,
    )
    assert row["match"] == reason
    assert row["actor"] == {"mode": "unknown"} and row["pr"] is None
    if reason == "ambiguous":
        assert row["candidate_prs"] == [86, 88]


def test_timeout_or_invalid_history(tmp_path: Path) -> None:
    assert not history(tmp_path, Mock(side_effect=subprocess.TimeoutExpired("git", 1)))
    assert not history(tmp_path, Mock(return_value=subprocess.CompletedProcess([], 0, "\0short\0")))


def test_direct_commit_before_the_only_pr_is_not_hidden() -> None:
    revs = [
        Revision("a", ["b"], 5, "[human] Change", ["main/sql/a/x"]),
        Revision("b", ["c"], None, "direct edit", ["main/sql/a/y"]),
    ]
    receipt = {
        "source_sha": "a",
        "previous_source_sha": "c",
        "included_prs": [5],
        "configs": [{"path": "sql/a"}],
    }
    (row,) = changes(receipt, "main", revs)
    assert row["match"] == "ambiguous" and row["direct_commits"] == ["b"]
    assert row["pr"] is None and row["actor"]["mode"] == "unknown"


@pytest.mark.parametrize("oid", ["a", "other"])
def test_origin_must_match_github_merge(tmp_path: Path, oid: str) -> None:
    from keboola_agent_cli.services._sync_report_evidence import record_origins

    raw = "\0a\0b\0[human] Change (#5)\0\0\nmain/sql/a/x\0"
    response = (
        '{"mergedAt":"2026-01-01","mergeCommit":{"oid":"'
        + oid
        + '"},"title":"[autonomous:codex:owner] SQL"}'
    )
    runner = Mock(side_effect=[subprocess.CompletedProcess([], 0, s) for s in (raw, response)])
    receipt = {
        "source_sha": "a",
        "previous_source_sha": "b",
        "included_prs": [5],
        "configs": [{"path": "sql/a"}],
    }
    record_origins(tmp_path, receipt, "main", runner)
    (row,) = changes(receipt, "main", [])
    assert row["pr"] == (5 if oid == "a" else None)
    assert row["actor"]["mode"] == ("autonomous" if oid == "a" else "unknown")


def test_digest_keeps_all_exceptions_and_shows_data_failure() -> None:
    from keboola_agent_cli.commands._sync_report import _change_label, _successful, _totals

    evidence = [{"status": "ok"} for _ in range(13)] + [{"status": "partial"} for _ in range(7)]
    assert _totals(evidence) == "Applies 20 · partial 7 · exceptions 7"
    assert all(r["status"] == "partial" for r in sorted(evidence, key=_successful)[:7])
    (row,) = changes(
        {
            "configs": [
                {
                    "written_version": 3,
                    "verification": {
                        "job_id": "123",
                        "config_version": 3,
                        "job_version": "3",
                        "branch_id": "1",
                        "status": "failed",
                        "checked_at": "2026-01-01",
                    },
                }
            ]
        },
        "main",
        [],
    )
    assert not _successful({"status": "ok", "changes": [row]})
    assert "failed job 123" in _change_label(row)
    row["has_error"] = True
    assert "WRITE ERROR" in _change_label(row)


@pytest.mark.parametrize("actual", [3, 4, None])
def test_row_parent_only_advances_one_version(actual: int | None) -> None:
    from keboola_agent_cli.services._sync_push_rows import _confirm_row_version

    phase = Mock()
    parent = Mock(metadata={"observed_version": 2}, id="cfg", component_id="c", branch_id=1)
    phase.branch_id = 1
    phase.manifest.configurations = [parent]
    phase.manifest.branches = [Mock(id=1)]
    phase.client.get_config_detail.return_value = {"version": actual}
    change = {"component_id": "c"}
    _confirm_row_version(phase, change, "cfg")
    assert parent.metadata["observed_version"] == (3 if actual == 3 else 2)
    assert change.get("written_version") == (3 if actual == 3 else None)


def test_history_disagreement_is_an_exception() -> None:
    from keboola_agent_cli.commands._sync_report import _successful
    from keboola_agent_cli.services.sync_report_service import _VersionLookup

    client = Mock()
    client.get_config_version.return_value = {"version": 4, "changeDescription": "external"}
    receipt = {
        "status": "ok",
        "description": "PR #4",
        "changes": [
            {
                "written_version": 4,
                "component_id": "c",
                "config_id": "1",
                "has_error": False,
                "output_verification": "passed",
            }
        ],
    }
    _VersionLookup(client).check_writes([receipt])
    assert not _successful(receipt)
    client.get_config_version.assert_called_once_with("c", "1", 4, branch_id=None)


def test_guard_checks_effective_branch_and_preserves_no_branch_commands() -> None:
    from unittest.mock import patch

    from keboola_agent_cli.commands._pr_mode import _guard_config_write

    store = Mock()
    project = Mock()
    with (
        patch("keboola_agent_cli.effective_branch.resolve_branch", return_value=42) as resolve,
        patch(
            "keboola_agent_cli.services._config_sink_marker.unsupported_write_blocked",
            return_value=False,
        ) as blocked,
    ):
        _guard_config_write(
            Mock(), "config.state-set", {"branch": None, "project": "p"}, store, project
        )
        resolve.assert_called_once_with(store, "p", None)
        blocked.assert_called_once_with("config.state-set", 42, store, project)
        _guard_config_write(Mock(), "config.restore", {"project": "p"}, store, project)
        blocked.assert_called_with("config.restore", None, store, project)


@pytest.mark.parametrize(
    "oid, candidate, confirmed", [("a", 5, True), ("other", 5, False), ("a", 6, False)]
)
def test_late_confirmation_keeps_apply_exception(
    tmp_path: Path, oid: str, candidate: int, confirmed: bool
) -> None:
    from keboola_agent_cli.commands._sync_report import _change_label, _successful
    from keboola_agent_cli.services._sync_report_evidence import confirm_later

    raw = "\0a\0b\0[human] Change (#5)\0\0\nmain/sql/a/x\0"
    response = (
        '{"mergedAt":"2026-01-01","mergeCommit":{"oid":"' + oid + '"},"title":"[human] Edited"}'
    )
    runner = Mock(side_effect=[subprocess.CompletedProcess([], 0, s) for s in (raw, response)])
    origin = {"match": "unconfirmed", "candidate_prs": [candidate], "actor": {"mode": "unknown"}}
    receipt = {"configs": [{"path": "sql/a", "origin": origin}] * 2}
    rows = changes(receipt, "main", [])
    entry = {
        "changes": rows,
        "status": "ok",
        "source_sha": "a",
        "previous_source_sha": "b",
        "prs": [5],
    }
    confirm_later(tmp_path, "main", [entry], runner)
    assert runner.call_count == (2 if candidate == 5 else 1)
    assert not _successful(entry)
    for row in rows:
        assert row["actor"] == {"mode": "unknown"} and row["pr"] is None
        assert row.get("confirmed_later") == ({"pr": 5, "pr_sha": "a"} if confirmed else None)
        assert ("after apply" in _change_label(row)) == confirmed
    assert "confirmed_later" not in origin
