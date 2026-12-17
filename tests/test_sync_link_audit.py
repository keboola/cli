"""PR-mode link writeback and commit-back regressions for #1135."""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from formal_sync_fake import SQL, FakeStorage, Workspace, client_for
from keboola_agent_cli.commands._sync_report import _successful
from keboola_agent_cli.services._sync_report_evidence import changes, record_origins
from keboola_agent_cli.services.sync_drift_service import DriftOptions, SyncDriftService
from keboola_agent_cli.sync.apply_receipt import list_receipts

FLOW = "keboola.flow"
SCHEDULE = "keboola.scheduler"
DESC = "PR #5 abc1234 by user: add pipeline"


class Storage(FakeStorage):
    def list_branch_metadata(self, **kw: Any) -> list:
        return []

    def set_branch_metadata(self, *args: Any, **kw: Any) -> list:
        return []

    def list_config_versions(self, component_id: str, config_id: str, **kw: Any) -> list:
        return [
            {
                "version": n,
                "created": f"2030-01-01T00:00:0{n}Z",
                "changeDescription": "UI" if n == 2 else DESC,
                "creatorToken": {"description": "human" if n == 2 else "ci-token"},
            }
            for n in range(self.configs[config_id]["version"], 0, -1)
        ]


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=root,
        text=True,
    ).strip()


def commit(root: Path, message: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("kind", ["flow", "race", "schedule", "variables", "shared_code"])
def test_link_put(tmp_path: Path, tmp_config_dir: Path, kind: str) -> None:
    api = Storage()
    sql = api.add("Orders")
    flow = api.add(
        "Daily",
        component_id=FLOW,
        configuration={
            "phases": [{"id": "p1", "name": "p", "next": []}],
            "tasks": [
                {
                    "id": "t1",
                    "name": "t",
                    "phase": "p1",
                    "enabled": True,
                    "task": {"type": "job", "componentId": SQL, "configId": sql, "mode": "run"},
                }
            ],
        },
    )
    if kind == "schedule":
        target = api.add(
            "Nightly",
            component_id=SCHEDULE,
            configuration={
                "target": {"componentId": FLOW, "configurationId": flow, "mode": "run"},
                "schedule": {"cronTab": "0 3 * * *", "timezone": "UTC", "state": "disabled"},
            },
        )
    if kind in {"variables", "shared_code"}:
        target = api.add(
            "Source",
            component_id="keboola.variables" if kind == "variables" else "keboola.shared-code",
            configuration={"variables": []} if kind == "variables" else {"componentId": SQL},
        )
    ws = Workspace(tmp_config_dir, tmp_path / "tree", api)
    ws.init_and_pull()
    m = ws.root / ".keboola/manifest.json"
    d = json.loads(m.read_text())
    d.update(prMode=True, gitBranching={"enabled": True, "defaultBranch": "main"})
    m.write_text(json.dumps(d))
    git(ws.root, "init", "-qb", "main")
    ws.pull()
    commit(ws.root, "base")

    def add(template: str, name: str, placeholder: str) -> Path:
        folder = ws.new_local_config(ws.dir_of(template), name)
        body = ws.read_yaml(folder)
        body.setdefault("_keboola", {})["config_id"] = placeholder
        ws.write_yaml(folder, body)
        return folder

    tr = add(sql, "Fresh", "tmp-tr")
    if kind in {"variables", "shared_code"}:
        add(target, "NewSource", "tmp-source")
        data = ws.read_yaml(tr)
        data.setdefault("_configuration_extra", {})[kind + "_id"] = "tmp-source"
        ws.write_yaml(tr, data)
        name = "Fresh"
    else:
        folder = add(flow, "FreshFlow", "tmp-flow")
        data = ws.read_yaml(folder)
        data["_configuration_extra"]["tasks"][0]["task"]["configId"] = "tmp-tr"
        ws.write_yaml(folder, data)
        name = "FreshFlow"
        if kind == "schedule":
            folder = add(target, "NewSchedule", "tmp-schedule")
            data = ws.read_yaml(folder)
            data["_configuration_extra"]["target"]["configurationId"] = "tmp-flow"
            ws.write_yaml(folder, data)
            name = "NewSchedule"
    if kind == "race":
        api.on("update_config", "before", lambda cid: api.ui_describe(cid, "human edit"))
    commit(ws.root, "pipeline (#5)")
    result = ws.service().push(
        alias="prod", project_root=ws.root, change_description=DESC, included_prs=[5]
    )
    assert not result["errors"]
    remote = next(c for c in api.configs.values() if c["name"] == name)
    assert remote["version"] == (3 if kind == "race" else 2)
    receipt = list_receipts(ws.root)[-1][1]
    key = f"{remote['component_id']}/{remote['id']}"
    expected = 1 if kind == "race" else 2
    assert receipt["versions"][key] == [0, expected]
    assert (
        next(c for c in receipt["configs"] if c["config_id"] == remote["id"])["written_version"]
        == expected
    )
    entry = ws.entry(remote["id"])
    assert entry is not None
    assert entry.metadata["observed_version"] == expected
    commit(ws.root, "state")
    drift = SyncDriftService(
        config_store=ws.store, client_factory=lambda u, t: client_for(api)
    ).drift(DriftOptions(project_root=ws.root, alias="prod"))
    assert drift["summary"]["configs"] == int(kind == "race")
    if kind == "race":
        assert any(
            change["change_description"] == "UI"
            for group in drift["cascades"]
            for change in group["changes"]
        )


@pytest.mark.parametrize("case", ["state", "forged", "direct", "unconfirmed"])
def test_commit_back(tmp_path: Path, case: str) -> None:
    git(tmp_path, "init", "-qb", "main")
    root = tmp_path / "sync"
    file = root / "main/sql/a/_config.yml"
    file.parent.mkdir(parents=True)
    file.write_text('name: "orders"\n_keboola:\n  component_id: c\n')
    base = commit(tmp_path, "base")
    name = f"20261216T123000Z-{base[:12]}-abcdef.json"
    receipt = root / ".keboola/receipts" / name
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        json.dumps(
            {
                "source_sha": base,
                "receipt": name,
                "state_persisted": True,
                "created": [{"component_id": "c", "path": "sql/a", "config_id": "new"}],
            }
        )
    )
    title = f"kbagent: record sync push state for {base[:7]} [skip ci]"
    value = "changed" if case in {"direct", "forged"} else "orders"
    file.write_text(f"name: {value}\n_keboola:\n  component_id: c\n  config_id: new\n")
    state = commit(tmp_path, "direct" if case == "direct" else title)
    file.with_name("transform.sql").write_text("SELECT 1")
    head = commit(tmp_path, "change (#5)")
    current = {
        "source_sha": head,
        "previous_source_sha": base,
        "included_prs": [5],
        "configs": [{"path": "sql/a"}],
    }
    with patch(
        "keboola_agent_cli.services._sync_report_evidence._confirm",
        return_value=None if case == "unconfirmed" else {"mode": "human"},
    ):
        record_origins(root, current, "main")
    (row,) = changes(current, "main", [])
    assert row["direct_commits"] == ([state] if case in {"direct", "forged"} else [])
    assert _successful({"status": "ok", "changes": [row]}) == (case == "state")
    if case == "state":
        assert row["pr"] == 5
