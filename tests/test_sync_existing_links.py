"""Existing consumers of same-push creates, using the full diff/push/writeback path."""

from pathlib import Path
from typing import Any

import pytest

from formal_sync_fake import SQL, FakeStorage, Workspace, timeout_error
from keboola_agent_cli.errors import ErrorCode

FLOW = "keboola.flow"
SCHEDULE = "keboola.scheduler"
VAR = "keboola.variables"
CODE = "keboola.shared-code"


def fresh(ws: Workspace, template: str, placeholder: str, name: str = "Fresh") -> Path:
    folder = ws.new_local_config(ws.dir_of(template), name)
    data = ws.read_yaml(folder)
    data["_keboola"]["config_id"] = placeholder
    ws.write_yaml(folder, data)
    for row in (folder / "rows").glob("*"):
        data = ws.read_yaml(row)
        data["_keboola"]["row_id"] = "tmp-row"
        ws.write_yaml(row, data)
    return folder


def task(target: str) -> dict[str, Any]:
    return {"type": "job", "componentId": SQL, "configId": target, "mode": "run"}


def fail_create(name: str) -> None:
    raise timeout_error()


@pytest.mark.parametrize(
    "case", ["flow", "schedule", "variables", "shared_code", "flow_rows", "failed", "race", "live"]
)
def test_existing_link(tmp_path: Path, tmp_config_dir: Path, case: str) -> None:
    api = FakeStorage()
    sql = api.add("Orders")
    flow = api.add(
        "Daily",
        component_id=FLOW,
        configuration={
            "phases": [{"id": "p", "name": "p", "next": []}],
            "tasks": [{"id": "t", "name": "t", "phase": "p", "enabled": True, "task": task(sql)}],
        },
    )
    source, consumer = sql, flow
    if case == "schedule":
        source = flow
        consumer = api.add(
            "Nightly",
            component_id=SCHEDULE,
            configuration={
                "target": {"componentId": FLOW, "configurationId": flow, "mode": "run"},
                "schedule": {"cronTab": "0 3 * * *", "timezone": "UTC", "state": "disabled"},
            },
        )
    if case in {"variables", "shared_code"}:
        consumer = sql
        source = api.add(
            "Source",
            component_id=VAR if case == "variables" else CODE,
            configuration={"variables": []} if case == "variables" else {"componentId": SQL},
        )
    if case in {"flow_rows", "shared_code", "variables"}:
        api.create_config_row(
            api.configs[source]["component_id"],
            source,
            name="row",
            configuration={
                "flow_rows": {"parameters": {"x": 1}},
                "shared_code": {"code_content": ["SELECT 0;"]},
                "variables": {"values": []},
            }[case],
        )
    ws = Workspace(tmp_config_dir, tmp_path / "tree", api)
    ws.init_and_pull()
    if case == "live":
        # A previous push owned this placeholder. It now names a real config.
        live = "123456"
        fresh(ws, sql, live, "Other")
        assert not ws.push()["errors"]
        api.add("External", config_id=live)
        ws.pull()
    new = fresh(ws, source, "tmp-new")
    folder = ws.dir_of(consumer)
    data = ws.read_yaml(folder)
    extra = data.setdefault("_configuration_extra", {})
    if case == "schedule":
        extra["target"]["configurationId"] = "tmp-new"
    elif case == "variables":
        extra["variables_id"] = "tmp-new"
    elif case == "shared_code":
        extra.update(shared_code_id="tmp-new", shared_code_row_ids=["tmp-row"])
        ws.edit_sql(folder, "{{tmp-row}}\nSELECT 2;")
    else:
        job = extra["tasks"][0]["task"]
        job["configId"] = "tmp-new"
        if case == "flow_rows":
            job["configRowIds"] = ["tmp-row"]
        if case == "live":
            extra["tasks"].append(
                {"id": "t2", "name": "other", "phase": "p", "enabled": True, "task": task(live)}
            )
    ws.write_yaml(folder, data)
    if case == "failed":
        api.on("create_config", "before", fail_create)
    if case == "race":
        api.on("create_config", "after", lambda _: api.ui_describe(consumer, "UI edit"))
    result = ws.push()
    if case == "race":
        assert any(e.get("error_code") == ErrorCode.SYNC_CONFLICT for e in result["errors"])
        assert api.configs[consumer]["description"] == "UI edit"
        assert api.updates_of(consumer) == 0
        assert ws.read_yaml(folder) == data
        return
    if case == "failed":
        assert result["errors"]
        assert api.updates_of(consumer) == 0
        assert ws.read_yaml(folder) == data
        result = ws.push()
    assert not result["errors"]
    assert api.updates_of(consumer) == 1
    assert api.update_kwargs[0]["expected_version"] == 1
    target = ws.read_yaml(new)["_keboola"]["config_id"]
    assert target in api.configs
    if case in {"flow_rows", "shared_code", "variables"}:
        row_id = api.configs[target]["rows"][0]["id"]
        assert row_id != "tmp-row"
    for cfg in (
        api.configs[consumer]["configuration"],
        ws.read_yaml(folder)["_configuration_extra"],
    ):
        if case == "schedule":
            assert cfg["target"]["configurationId"] == target
        elif case == "variables":
            assert cfg["variables_id"] == target
            assert cfg["variables_values_id"] == row_id
        elif case == "shared_code":
            assert cfg["shared_code_id"] == target
            assert cfg["shared_code_row_ids"] == [row_id]
            for script in ("\n".join(api.script(consumer)), (folder / "transform.sql").read_text()):
                assert "{{" + row_id + "}}" in script
                assert "SELECT 2" in script
        else:
            assert cfg["tasks"][0]["task"]["configId"] == target
            if case == "flow_rows":
                assert cfg["tasks"][0]["task"]["configRowIds"] == [row_id]
            if case == "live":
                assert cfg["tasks"][1]["task"]["configId"] == live
    assert ws.push()["status"] == "no_changes"
    assert not ws.diff()["changes"]


def test_ambiguous_link_stays_held_until_real_id(tmp_path: Path, tmp_config_dir: Path) -> None:
    api = FakeStorage()
    sql = api.add("Orders")
    flow = api.add(
        "Daily",
        component_id=FLOW,
        configuration={
            "phases": [{"id": "p", "name": "p", "next": []}],
            "tasks": [{"id": "t", "name": "t", "phase": "p", "enabled": True, "task": task(sql)}],
        },
    )
    ws = Workspace(tmp_config_dir, tmp_path / "tree", api)
    ws.init_and_pull()
    first = fresh(ws, sql, "tmp-new")
    second = fresh(ws, sql, "tmp-new", "Other")
    folder = ws.dir_of(flow)
    data = ws.read_yaml(folder)
    job = data["_configuration_extra"]["tasks"][0]["task"]
    job["configId"] = "tmp-new"
    ws.write_yaml(folder, data)

    for attempt in (1, 2):
        result = ws.push()
        assert any(e.get("error_code") == ErrorCode.LINK_UNRESOLVED for e in result["errors"]), (
            attempt
        )
        assert api.updates_of(flow) == 0
        assert ws.read_yaml(folder) == data
    chosen = ws.read_yaml(second)["_keboola"]["config_id"]
    assert chosen != ws.read_yaml(first)["_keboola"]["config_id"]
    job["configId"] = chosen
    ws.write_yaml(folder, data)
    assert not ws.push()["errors"]
    assert api.configs[flow]["configuration"]["tasks"][0]["task"]["configId"] == chosen
    assert ws.push()["status"] == "no_changes"
    assert not ws.diff()["changes"]


def test_mixed_non_pr_push(tmp_path: Path, tmp_config_dir: Path) -> None:
    import shutil

    api = FakeStorage()
    source = api.add("Source", component_id=VAR, configuration={"variables": []})
    api.create_config_row(VAR, source, name="row", configuration={"values": []})
    consumer = api.add("Consumer")
    removed = api.add("Obsolete")
    ws = Workspace(tmp_config_dir, tmp_path / "tree", api, push_force=True)
    ws.init_and_pull()
    assert not ws.manifest().pr_mode
    new = fresh(ws, source, "tmp-target")
    folder = ws.dir_of(consumer)
    data = ws.read_yaml(folder)
    data.setdefault("_configuration_extra", {}).update(
        variables_id="tmp-target", variables_values_id="tmp-row"
    )
    ws.write_yaml(folder, data)
    shutil.rmtree(ws.dir_of(removed))
    result = ws.push()
    assert not result["errors"]
    assert api.configs[removed]["state"] == "trashed" and not api.purged
    target = ws.read_yaml(new)["_keboola"]["config_id"]
    row = api.configs[target]["rows"][0]["id"]
    assert target != "tmp-target" and row != "tmp-row"
    for cfg in [
        api.configs[consumer]["configuration"],
        ws.read_yaml(folder)["_configuration_extra"],
    ]:
        assert cfg["variables_id"] == target and cfg["variables_values_id"] == row
    assert api.updates_of(consumer) == 1
    assert ws.push()["status"] == "no_changes"
    assert not ws.diff()["changes"]
