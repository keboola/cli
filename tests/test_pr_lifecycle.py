"""Replay TLC actions with real Git and sync services, fake GitHub and Storage."""

import json
from pathlib import Path

import pytest
from formal.sync.tla.trace import steps

from formal_sync_fake import client_for
from keboola_agent_cli.errors import KeboolaApiError
from keboola_agent_cli.services.sync_drift_service import (
    DriftOptions,
    ReconcileOptions,
    SyncDriftService,
)
from test_sync_drift import FakeGh
from test_sync_link_audit import Storage, git, workspace


def test_plain_close_trace(tmp_path: Path, tmp_config_dir: Path) -> None:
    trace = Path(__file__).resolve().parents[1] / "formal/sync/tla/plain_close.json"
    actions = [label.split("(")[0] for label, _ in steps(json.loads(trace.read_text()))]
    assert actions == ["Init", "Edit", "Scan", "CloseDrift"]
    api = Storage()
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
    assert ws.change_of(target) == "unchanged"
