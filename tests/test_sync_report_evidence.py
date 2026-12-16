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
