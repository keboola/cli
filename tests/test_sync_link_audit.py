"""PR-mode link writeback and commit-back regressions for #1135."""

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from formal_sync_fake import SQL, FakeStorage, Workspace, client_for
from keboola_agent_cli.commands._sync_report import _successful
from keboola_agent_cli.services._sync_apply_receipt import finalize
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


def workspace(tmp_config_dir: Path, root: Path, api: Storage) -> Workspace:
    ws = Workspace(tmp_config_dir, root, api)
    ws.init_and_pull()
    m = ws.root / ".keboola/manifest.json"
    d = json.loads(m.read_text())
    d.update(prMode=True, gitBranching={"enabled": True, "defaultBranch": "main"})
    m.write_text(json.dumps(d))
    git(ws.root, "init", "-qb", "main")
    ws.pull()
    commit(ws.root, "base")

    return ws


@pytest.mark.parametrize(
    "kind",
    [
        "flow",
        "race",
        "schedule",
        "variables",
        "shared_code",
        "existing_flow",
        "existing_schedule",
        "existing_variables",
        "existing_shared_code",
    ],
)
def test_link_put(tmp_path: Path, tmp_config_dir: Path, kind: str) -> None:
    existing = kind.startswith("existing_")
    kind = kind.removeprefix("existing_")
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
    ws = workspace(tmp_config_dir, tmp_path / "tree", api)

    def add(template: str, name: str, placeholder: str) -> Path:
        folder = ws.new_local_config(ws.dir_of(template), name)
        body = ws.read_yaml(folder)
        body.setdefault("_keboola", {})["config_id"] = placeholder
        ws.write_yaml(folder, body)
        return folder

    tr = (
        ws.dir_of(sql)
        if existing and kind in {"variables", "shared_code"}
        else add(sql, "Fresh", "tmp-tr")
    )
    if kind in {"variables", "shared_code"}:
        add(target, "NewSource", "tmp-source")
        data = ws.read_yaml(tr)
        data.setdefault("_configuration_extra", {})[kind + "_id"] = "tmp-source"
        ws.write_yaml(tr, data)
        name = "Orders" if existing else "Fresh"
    else:
        folder = (
            ws.dir_of(flow) if existing and kind == "flow" else add(flow, "FreshFlow", "tmp-flow")
        )
        data = ws.read_yaml(folder)
        data["_configuration_extra"]["tasks"][0]["task"]["configId"] = "tmp-tr"
        ws.write_yaml(folder, data)
        name = "Daily" if existing else "FreshFlow"
        if kind == "schedule":
            folder = ws.dir_of(target) if existing else add(target, "NewSchedule", "tmp-schedule")
            data = ws.read_yaml(folder)
            data["_configuration_extra"]["target"]["configurationId"] = "tmp-flow"
            ws.write_yaml(folder, data)
            name = "Nightly" if existing else "NewSchedule"
    if kind == "race":
        api.on("update_config", "before", lambda cid: api.ui_describe(cid, "human edit"))
    base = commit(ws.root, "pipeline (#5)")
    result = ws.service().push(
        alias="prod", project_root=ws.root, change_description=DESC, included_prs=[5]
    )
    assert not result["errors"]
    remote = next(c for c in api.configs.values() if c["name"] == name)
    assert remote["version"] == (3 if kind == "race" else 2)
    receipt = list_receipts(ws.root)[-1][1]
    key = f"{remote['component_id']}/{remote['id']}"
    expected = 1 if kind == "race" else 2
    assert receipt["versions"][key] == [int(existing), expected]
    if existing:
        assert api.updates_of(remote["id"]) == 1
    assert (
        next(c for c in receipt["configs"] if c["config_id"] == remote["id"])["written_version"]
        == expected
    )
    entry = ws.entry(remote["id"])
    assert entry is not None
    assert entry.metadata["observed_version"] == expected
    finalize(ws.root, True)
    state = commit(ws.root, f"kbagent: record sync push state for {base[:7]} [skip ci]")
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

    if kind != "race":
        check_next_pr(ws.root, ws.dir_of(remote["id"]), base, state, kind)


@pytest.mark.parametrize(
    "case",
    [
        "state",
        "plain_new",
        "forged",
        "direct",
        "unconfirmed",
        "vars",
        "vars_rows",
        "shared",
        "forged_sql",
        "existing_shared",
        "existing_forged_sql",
        "existing_forged",
    ],
)
def test_commit_back(tmp_path: Path, tmp_config_dir: Path, case: str) -> None:
    api = Storage()
    sql = api.add("Orders")
    existing = case.startswith("existing_")
    case = case.removeprefix("existing_")
    shared = case in {"shared", "forged_sql"} or existing
    component = "keboola.shared-code" if shared else "keboola.variables"
    source = api.add(
        "Source",
        component_id=component,
        configuration={"componentId": SQL} if shared else {"variables": []},
    )
    api.create_config_row(
        component,
        source,
        name="values",
        configuration={"code_content": ["SELECT 0;"]} if shared else {"values": []},
    )
    if case == "vars_rows":
        api.create_config_row(SQL, sql, name="row", configuration={"parameters": {"x": 1}})
    root = tmp_path / "sync"
    ws = workspace(tmp_config_dir, root, api)
    folder = ws.dir_of(sql) if existing else ws.new_local_config(ws.dir_of(sql), "Fresh")
    body = ws.read_yaml(folder)
    if case != "state" and not existing:
        body["_keboola"]["config_id"] = "tmp-tr"
    if shared or case.startswith("vars"):
        linked = ws.new_local_config(ws.dir_of(source), "NewSource")
        data = ws.read_yaml(linked)
        data["_keboola"]["config_id"] = "tmp-source"
        ws.write_yaml(linked, data)
        row = next((linked / "rows").iterdir())
        data = ws.read_yaml(row)
        data["_keboola"]["row_id"] = "tmp-row"
        ws.write_yaml(row, data)
        extra = body.setdefault("_configuration_extra", {})
        if shared:
            extra.update(shared_code_id="tmp-source", shared_code_row_ids=["tmp-row"])
            ws.edit_sql(folder, "{{tmp-row}}\nSELECT 1;")
        else:
            extra["variables_id"] = "tmp-source"
    ws.write_yaml(folder, body)
    base = commit(root, "pipeline (#5)")
    result = ws.service().push(
        alias="prod", project_root=root, change_description=DESC, included_prs=[5]
    )
    assert not result["errors"]
    finalize(root, True)
    assert ws.read_yaml(folder)["_keboola"]["config_id"] != "tmp-tr"
    if shared:
        [row_id] = ws.read_yaml(folder)["_configuration_extra"]["shared_code_row_ids"]
        assert row_id != "tmp-row"
        script = folder / "transform.sql"
        assert "{{" + row_id + "}}" in script.read_text()
        if case == "forged_sql":
            script.write_text(script.read_text().replace("SELECT 1", "SELECT 2"))
    if case in {"direct", "forged"}:
        ws.edit_description(folder, "sneaky")
    title = f"kbagent: record sync push state for {base[:7]} [skip ci]"
    state = commit(root, "direct" if case == "direct" else title)
    check_next_pr(root, folder, base, state, case)


def check_next_pr(root: Path, folder: Path, base: str, state: str, case: str) -> None:
    (folder / "_description.md").write_text("second PR")
    head = commit(root, "change (#6)")
    current = {
        "source_sha": head,
        "previous_source_sha": base,
        "included_prs": [6],
        "configs": [{"path": folder.relative_to(root / "main").as_posix()}],
    }
    with patch(
        "keboola_agent_cli.services._sync_report_evidence._confirm",
        return_value=None
        if case == "unconfirmed"
        else {"actor": {"mode": "human"}, "pr_author": "padak"},
    ):
        record_origins(root, current, "main")
    (row,) = changes(current, "main", [])
    direct = case in {"direct", "forged", "forged_sql"}
    assert row["direct_commits"] == ([state] if direct else [])
    success = not direct and case != "unconfirmed"
    assert _successful({"status": "ok", "changes": [row]}) == success
    if success:
        assert row["pr"] == 6
        assert row["match"] == "unique_path"


@pytest.mark.parametrize("dispatch", [False, True])
@pytest.mark.parametrize("tampered", [False, True])
def test_credential_guard_state(
    tmp_path: Path,
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    dispatch: bool,
    tampered: bool,
) -> None:
    import hashlib

    from keboola_agent_cli.errors import KeboolaApiError
    from keboola_agent_cli.services import _sync_credentials as c
    from keboola_agent_cli.sync.manifest import load_manifest

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    api = Storage()
    sql = api.add("Orders")
    root = tmp_path / "sync"
    ws = workspace(tmp_config_dir, root, api)
    folder = ws.new_local_config(ws.dir_of(sql), "Fresh")
    body = ws.read_yaml(folder)
    body.setdefault("parameters", {})["password"] = "synthetic-public"
    ws.write_yaml(folder, body)
    path = folder / "_config.yml"
    # Authorize the canonical bytes reviewed in Git, including on CRLF checkouts.
    git(root, "config", "core.autocrlf", "true")
    policy = root / c.ALLOW
    policy.write_text(
        json.dumps(
            [
                {
                    "file": path.relative_to(root).as_posix(),
                    "key": "/parameters/password",
                    "sha256": hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
                    "reason": "public example",
                }
            ]
        )
    )
    source = commit(root, "fixture (#5)")
    result = ws.service().push(
        alias="prod", project_root=root, change_description=DESC, included_prs=[5]
    )
    assert not result["errors"]
    finalize(root, True)
    assert ws.read_yaml(folder)["_keboola"]["config_id"]
    if tampered:
        new = ws.read_yaml(folder)
        new["parameters"]["password"] = "synthetic-other"
        ws.write_yaml(folder, new)
    state = commit(root, f"kbagent: record sync push state for {source[:7]} [skip ci]")
    (root / "README.md").write_text("unrelated")
    commit(root, "docs (#6)")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"inputs": {}, "ref": "refs/heads/main"} if dispatch else {"before": state})
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    guard = c.guard_push(root, "main", load_manifest(root), checkpoint=source if dispatch else None)
    if tampered:
        with pytest.raises(KeboolaApiError), guard:
            pytest.fail("modified payload passed")
    else:
        with guard as warnings:
            assert "/parameters/password" in str(warnings)


@pytest.mark.parametrize("diverged", [False, True])
@pytest.mark.parametrize("forged", [False, True])
def test_credential_drift_unrelated_round6(
    forged: bool,
    tmp_path: Path,
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    diverged: bool,
) -> None:
    from keboola_agent_cli.errors import KeboolaApiError
    from keboola_agent_cli.sync import apply_receipt
    from keboola_agent_cli.sync.manifest import load_manifest

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    api = Storage()
    target = api.add("Orders", component_id="keboola.ex-db", configuration={"parameters": {"v": 1}})
    other = api.add("Other")
    root = tmp_path / "sync"
    ws = workspace(tmp_config_dir, root, api)
    initial = git(root, "rev-parse", "HEAD")
    apply_receipt.write_receipt(
        root,
        {"status": "ok", "source_sha": initial, "project_id": load_manifest(root).project.id},
        apply_receipt.receipt_name(apply_receipt.utc_now(), initial),
    )
    commit(root, "state")
    api.configs[target]["configuration"]["parameters"]["password"] = "public-test-marker"
    api.configs[target]["version"] += 1
    ws.pull()
    before = commit(root, "accepted drift")
    if forged:
        apply_receipt.write_receipt(
            root,
            {"status": "ok", "source_sha": before, "project_id": load_manifest(root).project.id},
            f"20991231T235959Z-{before}.json",
        )
        before = commit(root, "untrusted receipt")
    ws.edit_description(ws.dir_of(other), "unrelated")
    commit(root, "unrelated")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"before": before}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    if diverged:
        api.configs[target]["configuration"]["parameters"]["v"] = 2
        api.configs[target]["version"] += 1
        with pytest.raises(KeboolaApiError, match="suspected credential"):
            ws.service().push("prod", root, force=True, guard_apply=False)
        assert api.configs[other]["version"] == 1
    else:
        result = ws.service().push("prod", root, force=True, guard_apply=False)
        assert "/parameters/password" in str(result["warnings"])
        assert api.configs[other]["version"] == 2
        assert api.configs[target]["version"] == 2


@pytest.mark.parametrize("diverged", [False, True])
@pytest.mark.parametrize("sibling", [True, False])
def test_verified_link_push(
    sibling: bool,
    tmp_path: Path,
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    diverged: bool,
) -> None:
    import os

    from formal_sync_fake import sql_configuration
    from keboola_agent_cli.errors import KeboolaApiError

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    api = Storage()
    target = api.add("Legacy", script=["SELECT 1 WHERE password = 'public-example'"])
    other = api.add("Other")
    root = tmp_path / "sync"
    ws = workspace(tmp_config_dir, root, api)
    link = ws.dir_of(target) / "transform.sql"
    shared = root / "shared.sql"
    if not sibling:
        git(root, "config", "core.symlinks", "true")
        link.rename(shared)
        link.symlink_to(os.path.relpath(shared, link.parent))
    before = git(root, "rev-parse", "HEAD") if sibling else commit(root, "legacy linked script")
    ws.edit_description(ws.dir_of(other), "unrelated")
    if sibling:
        ws.edit_description(ws.dir_of(target), "mapping change")
    commit(root, "unrelated")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"before": before}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    if diverged:
        api.configs[target]["configuration"] = sql_configuration(["SELECT 2"])
        api.configs[target]["version"] += 1
        with pytest.raises(KeboolaApiError, match="suspected credential"):
            ws.service().push("prod", root, force=True, guard_apply=False)
        assert api.configs[other]["version"] == 1
    else:
        result = ws.service().push("prod", root, force=True, guard_apply=False)
        assert "transform.sql" in str(result["warnings"])
        assert api.configs[other]["version"] == 2
