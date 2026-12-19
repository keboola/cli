"""Replay TLC actions with real Git and sync services, fake GitHub and Storage."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from formal.sync.tla.trace import steps

from formal_sync_fake import client_for
from keboola_agent_cli.commands._sync_report import render_markdown
from keboola_agent_cli.errors import KeboolaApiError
from keboola_agent_cli.services.sync_drift_service import (
    DriftOptions,
    ReconcileOptions,
    SyncDriftService,
)
from keboola_agent_cli.services.sync_report_service import ReportOptions, SyncReportService
from test_sync_drift import FakeGh
from test_sync_link_audit import Storage, git, workspace


def test_plain_close_trace(tmp_path: Path, tmp_config_dir: Path) -> None:
    trace = Path(__file__).resolve().parents[1] / "formal/sync/tla/plain_close.json"
    actions = [label.split("(")[0] for label, _ in steps(json.loads(trace.read_text()))]
    assert actions == ["Init", "Edit", "Scan", "CloseDrift"]

    class UIStorage(Storage):
        def list_config_versions(self, component_id: str, config_id: str, **kw: Any) -> list:
            rows = super().list_config_versions(component_id, config_id, **kw)
            for row in rows:
                if row["version"] > 1:
                    row.update(changeDescription="UI", creatorToken={"description": "human"})
            return rows

    api = UIStorage()
    target = api.add("Orders")
    api.add("Inventory")
    root = tmp_path / "repo"
    ws = workspace(tmp_config_dir, root, api)
    origin = tmp_path / "origin.git"
    git(root, "init", "-q", "--bare", str(origin))
    git(root, "remote", "add", "origin", str(origin))
    git(root, "push", "-q", "origin", "main")
    gh = FakeGh()
    service = SyncDriftService(
        config_store=ws.store, client_factory=lambda *_: client_for(api), runner=gh
    )
    for act in actions[1:]:
        if act == "Edit":
            api.ui_edit(target, ["SELECT 42"])
        if act == "Scan":
            result = service.drift(DriftOptions(project_root=root, alias="prod", open_pr=True))
            assert not result["errors"]
            assert len(result["prs"]) == 1
            gh.views[42] = {
                "number": 42,
                "state": "CLOSED",
                "mergedAt": None,
                "headRefName": result["prs"][0]["branch"],
                "baseRefName": "main",
                "isCrossRepository": False,
                "body": gh.bodies[-1],
                "labels": [{"name": "kbagent-drift"}],
                "files": [
                    {"path": (ws.dir_of(target) / "_config.yml").relative_to(root).as_posix()}
                ],
            }
        if act == "CloseDrift":
            with pytest.raises(KeboolaApiError, match="kbagent-reject"):
                service.plan_reconcile(ReconcileOptions(project_root=root, alias="prod", pr=42))
    assert ws.change_of(target) == "remote_modified"
    gh.views[42].update(closedAt="2025-01-02T00:00:00Z", url="https://github.com/acme/kbc/pull/42")
    gh.head_prs = [{"number": 42}]
    opts = DriftOptions(project_root=root, alias="prod", open_pr=True)
    again = service.drift(opts)
    assert not again["errors"]
    gh.prs = [
        {
            **gh.views[42],
            "number": 77,
            "headRefName": again["prs"][0]["branch"],
            "body": gh.bodies[-1],
            "url": "https://github.com/acme/kbc/pull/77",
            "reviews": [],
            "state": "OPEN",
            "closedAt": None,
        }
    ]
    assert service.drift(opts)["summary"]["in_open_prs"]["77"]
    api.ui_edit(target, ["SELECT 43"])
    update = service.drift(opts)
    assert not update["errors"]
    assert gh.made("pr", "edit", "77")
    assert len(gh.made("pr", "create")) == 2
    gh.prs[0]["body"] = gh.bodies[-1]
    gh.prs.append(gh.views[42])
    report = SyncReportService(ws.store, lambda *_: client_for(api), runner=gh)
    options = ReportOptions(root, "prod", 7, 30)
    with patch.object(report, "_remote_sections"):
        data = report.build_report(options)
        (row,) = data["undecided_drift"]
        assert row["path"] == ws.dir_of(target).relative_to(root).as_posix()
        assert row["since"] == gh.views[42]["closedAt"]
        assert row["closed_pr_url"] == gh.views[42]["url"]
        assert row["open_pr_url"] == gh.prs[0]["url"]
        md = render_markdown(data)
        assert "Undecided drift" in md and "kbagent-reject" in md and row["closed_pr_url"] in md
        ws.pull()
        assert not report.build_report(options)["undecided_drift"]


def test_accepted_edit_trace(tmp_path: Path, tmp_config_dir: Path) -> None:
    """A later reviewed edit may replace the now accepted UI value."""
    trace = Path(__file__).resolve().parents[1] / "formal/sync/tla/accepted_edit.json"
    api = Storage()
    target = api.add("Orders")
    api.add("Inventory")
    root = tmp_path / "repo"
    ws = workspace(tmp_config_dir, root, api)
    git(root, "init", "-q", "--bare", str(tmp_path / "origin.git"))
    git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(root, "push", "-q", "origin", "main")
    service = SyncDriftService(ws.store, client_factory=lambda *_: client_for(api), runner=FakeGh())
    branch = ""
    for label, _state in steps(json.loads(trace.read_text())):
        match label.split("(")[0]:
            case "Edit":
                api.ui_edit(target, ["SELECT 42"])
            case "Scan":
                branch = service.drift(DriftOptions(project_root=root, alias="prod", open_pr=True))[
                    "prs"
                ][0]["branch"]
            case "Accept":
                git(root, "merge", "--ff-only", f"origin/{branch}")
            case "Merge":
                ws.edit_description(ws.dir_of(target), "Reviewed after drift")
                git(root, "commit", "-qam", "Reviewed follow-up")
            case "Begin":
                result = ws.service().push(
                    alias="prod",
                    project_root=root,
                    change_description="PR #1 abc1234 by user: reviewed edit",
                    included_prs=[1],
                )
                assert not result["errors"]
    assert api.configs[target]["description"] == "Reviewed after drift"
    assert ws.change_of(target) == "unchanged"
