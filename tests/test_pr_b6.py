"""PR mode regression checks for version-only drift, attribution and output verification."""

import json
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import OutputContract, ProjectConfig
from keboola_agent_cli.services._change_actor import (
    apply_attribution,
    attributed_title,
    attribution,
)
from keboola_agent_cli.services._drift_scan import drifted_configs
from keboola_agent_cli.services._sync_receipt_prs import describe
from keboola_agent_cli.services._verify_output import load_contract, verify_output


def test_reverted_edit_still_needs_review() -> None:
    report = {"version_advances": {"c/1": {"previous": 2, "current": 4, "path": "orders"}}}
    assert drifted_configs(report).drifted["c/1"].path == "orders"
    assert drifted_configs(
        {**report, "changes": [{"component_id": "c", "config_id": "1", "change_type": "modified"}]}
    ).conflicts == ["c/1"]


def test_actor_roundtrip() -> None:
    title = attributed_title("Orders", "autonomous:codex:owner")
    pr = {"number": 22, "login": "runner", "title": title}
    actor = apply_attribution(describe("abc1256", [pr], "", ""))
    assert (
        actor
        == attribution(title)
        == {
            "mode": "autonomous",
            "agent": "codex",
            "delegated_by": "owner",
            "source": "self_declared",
        }
    )
    assert apply_attribution(describe("abc1256", [pr, pr], "", ""))["mode"] == "unknown"
    assert attribution("Orders")["mode"] == "unknown"
    with pytest.raises(KeboolaApiError):
        attributed_title("Orders", "autonomous:codex")


@pytest.mark.parametrize(
    ("csv", "ok"),
    [
        ("a,b\nDE,60\nCZ,100\n", True),
        ("a,b\nCZ,160\n", False),
        ("a,b\nDE,60\nCZ,100\nCZ,100\n", False),
        ("a,b\nCZ,200\nDE,120\n", False),
        ("a,c\nCZ,100\nDE,60\n", False),
    ],
)
def test_output(tmp_path: Path, csv: str, ok: bool) -> None:
    path = tmp_path / "contract.json"
    path.write_text(
        json.dumps(
            {
                "table_id": "out.c-test.sales",
                "columns": ["a", "b"],
                "rows": [["CZ", "100"], ["DE", "60"]],
            }
        )
    )
    contract = load_contract(path)
    storage = Mock()

    def export(*args: object, output_path: str, **kwargs: object) -> None:
        assert kwargs["branch_id"] == 42 and kwargs["limit"] == 3
        Path(output_path).write_text(csv)

    storage.download_table.side_effect = export

    def check(tables: list[str]) -> dict[str, object]:
        return verify_output(
            storage,
            contract,
            alias="test",
            branch_id=42,
            job_id="1",
            status="success",
            tables=tables,
        )

    with pytest.raises(KeboolaApiError):
        check([])
    storage.download_table.assert_not_called()
    if ok:
        assert check([contract.table_id])["rows"] == 2
    else:
        with pytest.raises(KeboolaApiError, match="differ"):
            check([contract.table_id])
    assert not Path(storage.download_table.call_args.kwargs["output_path"]).exists()


def test_output_timeout_does_not_invite_a_second_job() -> None:
    storage = Mock()
    storage.download_table.side_effect = KeboolaApiError(
        message="Export timeout",
        error_code=ErrorCode.TIMEOUT,
        retryable=True,
        details={"request_id": "abc"},
    )
    contract = OutputContract(table_id="out.c-test.sales", columns=["total"], rows=[["42"]])
    with pytest.raises(KeboolaApiError, match="Job 123 succeeded") as caught:
        verify_output(
            storage,
            contract,
            alias="test",
            branch_id=42,
            job_id="123",
            status="success",
            tables=[contract.table_id],
        )
    error = caught.value
    assert error.error_code == ErrorCode.TIMEOUT
    assert error.retryable is False
    assert error.project == "test"
    assert error.details == {"job_id": "123", "verification": "unverified", "request_id": "abc"}
    storage.download_table.assert_called_once()


@pytest.mark.parametrize(("requested", "verified"), [("0", True), ("789", False)])
def test_job_run_verifies_production_named_as_branch_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: str, verified: bool
) -> None:
    """Branch 0 is production, whose job carries the default branch's real ID."""
    store = ConfigStore(config_dir=tmp_path / "config")
    store.add_project(
        "prod",
        ProjectConfig(stack_url="https://connection.keboola.com", token="901-1-fake", project_id=1),
    )
    contract = tmp_path / "contract.json"
    contract.write_text('{"table_id":"out.c-a.t","columns":["zeme"],"rows":[["CZ"]]}')
    jobs, storage = MagicMock(), MagicMock()
    jobs.run_job.return_value = {
        "id": "555",
        "status": "success",
        "config": "100",
        "branchId": "1291862",
        "result": {"output": {"tables": [{"id": "out.c-a.t"}]}},
    }
    storage.download_table.side_effect = lambda *_, output_path, **__: Path(output_path).write_text(
        "zeme\nCZ\n"
    )
    monkeypatch.setattr("keboola_agent_cli.cli.JobService", lambda **_: jobs)
    monkeypatch.setattr("keboola_agent_cli.cli.StorageService", lambda **_: storage)
    args = ["--json", "--config-dir", str(store.config_dir), "job", "run", "--project", "prod"]
    args += ["--component-id", "keboola.snowflake-transformation", "--config-id", "100", "--wait"]
    result = CliRunner().invoke(
        app, [*args, "--branch", requested, "--verify-output", str(contract)]
    )
    body = json.loads(result.stdout)
    if verified:
        assert result.exit_code == 0, result.output
        assert body["data"]["verification"]["status"] == "passed"
    else:  # the job ran, so the error must name it
        assert result.exit_code == 2
        assert body["error"]["details"]["job_id"] == "555"
