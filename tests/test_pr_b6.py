"""PR mode regression checks for version-only drift, attribution and output verification."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from keboola_agent_cli.errors import KeboolaApiError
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
