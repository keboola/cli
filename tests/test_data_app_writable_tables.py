"""Tests for data-app Writable Tables (``storage.output.tables``, ``direct-grant``).

Service: shapes of ``storage`` (missing / ``[]`` / ``{"output": []}`` / full) keep
every other key bit-identical; idempotent add sends no PUT; remove of the last
entry leaves ``tables: []``; the D1 checks on add and create; remove checks only
the ID format and never reads a table or bucket; warnings; dry runs.
CLI: envelopes, exit codes, the remove confirmation. Server: the three routes and
the create field.
"""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.effective_branch import record_targets
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import PermissionPolicy, ProjectConfig
from keboola_agent_cli.permissions import OPERATION_REGISTRY
from keboola_agent_cli.services.data_app_service import DataAppService

_HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None
TEST_TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
TABLE = "out.c-app.results"
OTHER = "out.c-app.audit"
DEFAULT_BRANCH = 1
DEV_BRANCH = 123
OTHER_DEV_BRANCH = 456
PROD_DEPLOY = "kbagent data-app deploy --project prod --app-id 42 --branch 0 --wait"
DEV_DEPLOY = f"kbagent data-app deploy --project prod --app-id 42 --branch {DEV_BRANCH} --wait"
runner = CliRunner()


def _store(tmp_path: Path) -> ConfigStore:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    store = ConfigStore(config_dir=config_dir)
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TEST_TOKEN,
            project_name="prod",
            project_id=5725,
        ),
    )
    return store


def _not_found(what: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=f"Resource not found: {what}", status_code=404, error_code=ErrorCode.NOT_FOUND
    )


def _service(
    tmp_path: Path,
    configuration: Any,
    *,
    buckets: dict[str, dict[str, Any]] | None = None,
    tables: set[str] | None = None,
    aliases: dict[str, dict[str, Any]] | None = None,
    app_branch: str | None = None,
    store: ConfigStore | None = None,
) -> tuple[DataAppService, MagicMock, MagicMock]:
    """A service whose app has ``configuration``; ``buckets`` / ``tables`` exist in Storage.

    ``aliases`` maps a table ID in ``tables`` to the alias keys of its table detail.
    ``app_branch``: the ``branchId`` of the app record (none = production). The
    project has the default branch ``DEFAULT_BRANCH`` and the dev branches
    ``DEV_BRANCH`` and ``OTHER_DEV_BRANCH``.
    """
    aliases = aliases or {}
    buckets = {"out.c-app": {"id": "out.c-app"}} if buckets is None else buckets
    tables = {TABLE, OTHER} if tables is None else tables
    ds = MagicMock()
    ds.get_app.return_value = {"id": "42", "configId": "cfg-1"}
    if app_branch is not None:
        ds.get_app.return_value["branchId"] = app_branch
    storage = MagicMock()
    storage.list_dev_branches.return_value = [
        {"id": str(DEFAULT_BRANCH), "isDefault": True},
        {"id": str(DEV_BRANCH), "isDefault": False},
        {"id": str(OTHER_DEV_BRANCH), "isDefault": False},
    ]
    storage.get_config_detail.return_value = {
        "id": "cfg-1",
        "version": "7",
        "configuration": copy.deepcopy(configuration),
    }

    def bucket_detail(bucket_id: str, branch_id: int | None = None) -> dict[str, Any]:
        if bucket_id not in buckets:
            raise _not_found(bucket_id)
        return buckets[bucket_id]

    def table_detail(table_id: str, branch_id: int | None = None) -> dict[str, Any]:
        if table_id not in tables:
            raise _not_found(table_id)
        return {"id": table_id, **aliases.get(table_id, {})}

    storage.get_bucket_detail.side_effect = bucket_detail
    storage.get_table_detail.side_effect = table_detail
    storage.update_config.return_value = {"version": "8"}
    service = DataAppService(
        config_store=store or _store(tmp_path),
        client_factory=lambda url, token: storage,
        ds_client_factory=lambda url, token: ds,
        encrypt_service=MagicMock(),
    )
    return service, ds, storage


def _full_config() -> dict[str, Any]:
    return {
        "parameters": {
            "id": "42",
            "dataApp": {"slug": "app", "secrets": {"#KEY": "KBC::ProjectSecure::x"}},
        },
        "runtime": {"backend": {"size": "tiny"}, "workspace": {"enabled": True}},
        "authorization": {"app_proxy": {"auth_providers": [], "auth_rules": []}},
        "storage": {
            "input": {"tables": [{"source": "in.c-main.src", "destination": "src.csv"}]},
            "output": {
                "default_bucket": "out.c-app",
                "tables": [
                    {"source": "out.csv", "destination": "out.c-app.copy", "incremental": True},
                    {"destination": OTHER, "unload_strategy": "direct-grant"},
                ],
            },
        },
    }


def _put_body(storage: MagicMock) -> dict[str, Any]:
    storage.update_config.assert_called_once()
    return storage.update_config.call_args.kwargs["configuration"]


def _entry(table_id: str) -> dict[str, str]:
    return {"destination": table_id, "unload_strategy": "direct-grant"}


# ---------------------------------------------------------------------------
# add -- shapes and bit-identical siblings
# ---------------------------------------------------------------------------


_WORKSPACE = {"runtime": {"workspace": {"enabled": True}}}


@pytest.mark.parametrize(
    "configuration",
    [
        _WORKSPACE,
        {**_WORKSPACE, "storage": []},
        {**_WORKSPACE, "storage": {"output": []}},
        {**_WORKSPACE, "storage": {"output": {"tables": "garbage"}}},
    ],
    ids=["missing", "empty-list", "output-list", "tables-not-list"],
)
def test_add_normalises_odd_storage_shapes(tmp_path: Path, configuration: Any) -> None:
    service, _ds, storage = _service(tmp_path, configuration)
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    body = _put_body(storage)
    assert body["storage"] == {"output": {"tables": [_entry(TABLE)]}}
    assert body["runtime"] == configuration["runtime"]
    assert result["status"] == "updated"
    assert result["tables"] == [{"destination": TABLE, "status": "added"}]
    assert result["deploy_required"] is True
    assert result["next_step"] == PROD_DEPLOY


def test_add_keeps_every_other_key_bit_identical(tmp_path: Path) -> None:
    original = _full_config()
    service, _ds, storage = _service(tmp_path, original)
    service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    body = _put_body(storage)
    expected = copy.deepcopy(original)
    expected["storage"]["output"]["tables"].append(_entry(TABLE))
    assert body == expected
    kwargs = storage.update_config.call_args.kwargs
    assert kwargs["change_description"] == (
        f"Add writable table(s) via kbagent data-app writable-tables-add: {TABLE}"
    )
    assert "merge" not in kwargs


@pytest.mark.parametrize("action", ["add", "remove"])
def test_json_string_configuration_keeps_every_other_key(tmp_path: Path, action: str) -> None:
    """Storage may echo ``configuration`` as a JSON string; the PUT must not drop any key."""
    original = _full_config()
    if action == "remove":
        original["storage"]["output"]["tables"].append(_entry(TABLE))
    service, _ds, storage = _service(tmp_path, json.dumps(original))
    getattr(service, f"{action}_writable_tables")(alias="prod", app_id="42", table_ids=[TABLE])
    expected = copy.deepcopy(original)
    if action == "add":
        expected["storage"]["output"]["tables"].append(_entry(TABLE))
    else:
        expected["storage"]["output"]["tables"].pop()
    assert _put_body(storage) == expected
    assert _put_body(storage)["parameters"]["dataApp"]["secrets"] == {
        "#KEY": "KBC::ProjectSecure::x"
    }


@pytest.mark.parametrize("configuration", ["not json", "[1]", "null", 5, [1]])
def test_unreadable_configuration_raises_and_writes_nothing(
    tmp_path: Path, configuration: Any
) -> None:
    service, _ds, storage = _service(tmp_path, configuration)
    with pytest.raises(KeboolaApiError) as exc:
        service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert exc.value.error_code == ErrorCode.API_ERROR
    assert exc.value.retryable is False
    assert "42" in exc.value.message and "cfg-1" in exc.value.message
    assert "Nothing was written" in exc.value.message
    storage.update_config.assert_not_called()


@pytest.mark.parametrize("configuration", [None, []], ids=["null", "php-empty-object"])
def test_empty_configuration_is_an_empty_object(tmp_path: Path, configuration: Any) -> None:
    service, _ds, storage = _service(tmp_path, configuration)
    service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert _put_body(storage) == {"storage": {"output": {"tables": [_entry(TABLE)]}}}


def test_add_existing_entry_is_unchanged_without_put(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _full_config())
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[OTHER, OTHER])
    storage.update_config.assert_not_called()
    assert result["status"] == "unchanged"
    assert result["tables"] == [{"destination": OTHER, "status": "unchanged"}]
    assert result["deploy_required"] is False
    assert "next_step" not in result


@pytest.mark.parametrize(
    ("buckets", "tables"),
    [(None, set()), ({"out.c-app": {"id": "out.c-app", "isReadOnly": True}}, {TABLE})],
    ids=["table-dropped", "bucket-read-only"],
)
def test_add_existing_entry_of_an_ungrantable_table_is_unchanged_without_probe(
    tmp_path: Path, buckets: Any, tables: set[str]
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration, buckets=buckets, tables=tables)
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert result["status"] == "unchanged"
    assert result["tables"] == [{"destination": TABLE, "status": "unchanged"}]
    storage.update_config.assert_not_called()
    storage.get_bucket_detail.assert_not_called()
    storage.get_table_detail.assert_not_called()


def test_add_conflict_with_other_strategy_warns(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _full_config(), tables={"out.c-app.copy"})
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=["out.c-app.copy"])
    storage.update_config.assert_not_called()
    assert result["tables"] == [{"destination": "out.c-app.copy", "status": "conflict"}]
    assert [w["code"] for w in result["warnings"]] == ["TABLE_ALREADY_MAPPED"]


def test_add_appends_in_order_and_dedupes(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE, tables={TABLE, OTHER})
    service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE, OTHER, TABLE])
    assert _put_body(storage)["storage"]["output"]["tables"] == [_entry(TABLE), _entry(OTHER)]


def test_add_warns_when_workspace_off_and_governed(tmp_path: Path) -> None:
    configuration = {"runtime": {"workspace": {"rlsPolicies": ["p1"]}}}
    service, _ds, _storage = _service(tmp_path, configuration)
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    codes = [w["code"] for w in result["warnings"]]
    assert codes == ["WORKSPACE_NOT_ENABLED", "GOVERNED_APP_REFUSES_WRITES"]
    hint = result["warnings"][0]["hint"]
    config_part, deploy_part = hint.split(" then ")
    assert config_part.endswith(
        "--config-id cfg-1 --branch 0 --merge --set 'runtime.workspace.enabled=true'"
    )
    assert deploy_part == PROD_DEPLOY
    assert result["next_step"] == deploy_part


def test_dev_branch_app_follow_up_commands_name_its_branch(tmp_path: Path) -> None:
    service, _ds, _storage = _service(tmp_path, {}, app_branch=str(DEV_BRANCH))
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert result["next_step"] == DEV_DEPLOY
    hint = result["warnings"][0]["hint"]
    assert (
        f"--config-id cfg-1 --branch {DEV_BRANCH} --merge --set 'runtime.workspace.enabled=true'"
        in hint
    )
    assert hint.endswith(f"then {DEV_DEPLOY}")


def test_list_workspace_hint_names_the_apps_branch(tmp_path: Path) -> None:
    service, _ds, _storage = _service(tmp_path, {}, app_branch=str(DEV_BRANCH))
    result = service.list_writable_tables(alias="prod", app_id="42")
    hint = result["warnings"][0]["hint"]
    assert f"--config-id cfg-1 --branch {DEV_BRANCH} --merge" in hint
    assert hint.endswith(DEV_DEPLOY)


def test_add_mixed_names_only_added_tables_in_change_description(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _full_config(), tables={TABLE, "out.c-app.copy"})
    result = service.add_writable_tables(
        alias="prod", app_id="42", table_ids=[TABLE, "out.c-app.copy"]
    )
    statuses = {t["destination"]: t["status"] for t in result["tables"]}
    assert statuses == {TABLE: "added", "out.c-app.copy": "conflict"}
    assert storage.update_config.call_args.kwargs["change_description"] == (
        f"Add writable table(s) via kbagent data-app writable-tables-add: {TABLE}"
    )


def test_add_conflict_only_says_why_not_added(tmp_path: Path) -> None:
    service, _ds, _storage = _service(tmp_path, _full_config(), tables={"out.c-app.copy"})
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=["out.c-app.copy"])
    assert result["status"] == "unchanged"
    assert result["message"] == (
        "No change: not added because already mapped in storage.output.tables with another "
        "unload strategy: out.c-app.copy (see the TABLE_ALREADY_MAPPED warning)."
    )


# ---------------------------------------------------------------------------
# add / remove -- conditional PUT, branch, errors
# ---------------------------------------------------------------------------


def _precondition_failed() -> KeboolaApiError:
    return KeboolaApiError(
        message="Precondition failed", status_code=412, error_code=ErrorCode.API_ERROR
    )


def _access_denied() -> KeboolaApiError:
    return KeboolaApiError(message="Forbidden", status_code=403, error_code=ErrorCode.ACCESS_DENIED)


def test_put_carries_the_version_read(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert storage.update_config.call_args.kwargs["expected_version"] == 7


def test_put_without_numeric_version_has_no_precondition(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    storage.get_config_detail.return_value = {"id": "cfg-1", "configuration": _WORKSPACE}
    service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert "expected_version" not in storage.update_config.call_args.kwargs


def test_412_with_a_changed_remote_raises_config_changed(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    storage.update_config.side_effect = _precondition_failed()
    read = storage.get_config_detail.return_value
    remote = {"id": "cfg-1", "version": "8", "configuration": {"runtime": {}}}
    storage.get_config_detail.side_effect = [read, remote]
    with pytest.raises(KeboolaApiError) as excinfo:
        service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert excinfo.value.error_code == ErrorCode.CONFIG_CHANGED
    assert excinfo.value.retryable is True
    assert "at version 7" in excinfo.value.message
    storage.update_config.assert_called_once()


def test_412_with_the_sent_body_on_the_remote_is_done(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    storage.update_config.side_effect = _precondition_failed()
    sent = copy.deepcopy(_WORKSPACE) | {"storage": {"output": {"tables": [_entry(TABLE)]}}}
    read = storage.get_config_detail.return_value
    storage.get_config_detail.side_effect = [
        read,
        {"id": "cfg-1", "version": "8", "configuration": sent},
    ]
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert result["status"] == "updated"
    assert result["config_version_after"] == "8"
    storage.update_config.assert_called_once()


def test_412_with_the_sent_body_returned_as_a_json_string_is_done(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    storage.update_config.side_effect = _precondition_failed()
    sent = copy.deepcopy(_WORKSPACE) | {"storage": {"output": {"tables": [_entry(TABLE)]}}}
    read = storage.get_config_detail.return_value
    storage.get_config_detail.side_effect = [
        read,
        {"id": "cfg-1", "version": "8", "configuration": json.dumps(sent)},
    ]
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert result["status"] == "updated"
    assert result["config_version_after"] == "8"
    storage.update_config.assert_called_once()


def _change(service: DataAppService, action: str) -> dict[str, Any]:
    if action == "add":
        return service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    return service.remove_writable_tables(alias="prod", app_id="42", table_ids=[OTHER])


@pytest.mark.parametrize("action", ["add", "remove"])
def test_put_sends_only_the_configuration(tmp_path: Path, action: str) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    _change(service, action)
    kwargs = storage.update_config.call_args.kwargs
    assert kwargs.get("name") is None
    assert kwargs.get("description") is None
    assert kwargs.get("is_disabled") is None


@pytest.mark.parametrize("action", ["add", "remove"])
def test_412_read_back_compares_only_the_configuration(tmp_path: Path, action: str) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    storage.update_config.side_effect = _precondition_failed()
    tables = [_entry(OTHER), _entry(TABLE)] if action == "add" else []
    sent = copy.deepcopy(_WORKSPACE) | {"storage": {"output": {"tables": tables}}}
    remote = {
        "id": "cfg-1",
        "version": "8",
        "name": "My app",
        "description": "Sales dashboard",
        "isDisabled": True,
        "configuration": sent,
    }
    storage.get_config_detail.side_effect = [storage.get_config_detail.return_value, remote]
    result = _change(service, action)
    assert result["status"] == "updated"
    assert result["config_version_after"] == "8"


@pytest.mark.parametrize("passed", [None, DEV_BRANCH], ids=["omitted", "same-branch"])
@pytest.mark.parametrize("action", ["add", "remove"])
def test_apps_branch_reaches_reads_put_and_next_step(
    tmp_path: Path, action: str, passed: int | None
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration, app_branch=str(DEV_BRANCH))
    if action == "add":
        result = service.add_writable_tables(
            alias="prod", app_id="42", table_ids=[TABLE], branch_id=passed
        )
        assert storage.get_bucket_detail.call_args.kwargs["branch_id"] == DEV_BRANCH
        assert storage.get_table_detail.call_args.kwargs["branch_id"] == DEV_BRANCH
    else:
        result = service.remove_writable_tables(
            alias="prod", app_id="42", table_ids=[OTHER], branch_id=passed
        )
    assert storage.get_config_detail.call_args.kwargs["branch_id"] == DEV_BRANCH
    assert storage.update_config.call_args.kwargs["branch_id"] == DEV_BRANCH
    assert result["next_step"] == DEV_DEPLOY


def _call(service: DataAppService, action: str, branch_id: int | None, dry_run: bool) -> Any:
    if action == "list":
        return service.list_writable_tables(alias="prod", app_id="42", branch_id=branch_id)
    method = service.add_writable_tables if action == "add" else service.remove_writable_tables
    return method(
        alias="prod", app_id="42", table_ids=[OTHER], branch_id=branch_id, dry_run=dry_run
    )


@pytest.mark.parametrize(
    ("app_branch", "passed", "where"),
    [
        (None, DEV_BRANCH, "the production branch"),
        (str(DEV_BRANCH), OTHER_DEV_BRANCH, f"branch {DEV_BRANCH}"),
        (str(DEV_BRANCH), 0, f"branch {DEV_BRANCH}"),
        (str(DEV_BRANCH), DEFAULT_BRANCH, f"branch {DEV_BRANCH}"),
    ],
    ids=["prod-app-dev-branch", "dev-app-other-dev", "dev-app-zero", "dev-app-default-id"],
)
@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry-run"])
@pytest.mark.parametrize("action", ["add", "remove", "list"])
def test_other_branch_is_refused_before_any_read_or_write(
    tmp_path: Path, action: str, dry_run: bool, app_branch: str | None, passed: int, where: str
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration, app_branch=app_branch)
    with pytest.raises(KeboolaApiError) as excinfo:
        _call(service, action, passed, dry_run)
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert excinfo.value.message == (
        f"Data app 42 is configured in {where}, not in branch {passed}. Writable tables "
        "are read and changed in the app's own branch: omit --branch."
    )
    storage.get_config_detail.assert_not_called()
    storage.get_bucket_detail.assert_not_called()
    storage.get_table_detail.assert_not_called()
    storage.update_config.assert_not_called()


@pytest.mark.parametrize("passed", [None, 0, DEFAULT_BRANCH], ids=["omitted", "zero", "default-id"])
@pytest.mark.parametrize("action", ["add", "remove"])
def test_production_app_accepts_production_and_deploys_with_branch_0(
    tmp_path: Path, action: str, passed: int | None
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    if action == "add":
        result = service.add_writable_tables(
            alias="prod", app_id="42", table_ids=[TABLE], branch_id=passed
        )
        assert storage.get_table_detail.call_args.kwargs["branch_id"] is None
    else:
        result = service.remove_writable_tables(
            alias="prod", app_id="42", table_ids=[OTHER], branch_id=passed
        )
    assert storage.get_config_detail.call_args.kwargs["branch_id"] is None
    assert storage.update_config.call_args.kwargs["branch_id"] is None
    assert result["next_step"] == PROD_DEPLOY


def test_app_record_naming_the_default_branch_is_production(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE, app_branch=str(DEFAULT_BRANCH))
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE], branch_id=0)
    assert storage.update_config.call_args.kwargs["branch_id"] is None
    assert result["next_step"] == PROD_DEPLOY


@pytest.mark.parametrize(
    ("app_branch", "passed", "expected"),
    [
        (None, None, [(None, "production")]),
        (str(DEV_BRANCH), None, [(DEV_BRANCH, "data_app")]),
        (str(DEV_BRANCH), DEV_BRANCH, [(DEV_BRANCH, "explicit")]),
    ],
    ids=["production", "dev-omitted", "dev-typed"],
)
@pytest.mark.parametrize("action", ["add", "remove", "list"])
def test_target_is_the_apps_branch_not_the_active_branch(
    tmp_path: Path,
    action: str,
    app_branch: str | None,
    passed: int | None,
    expected: list[tuple[int | None, str]],
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    store = _store_with_active_branch(tmp_path)
    service, _ds, _storage = _service(tmp_path, configuration, app_branch=app_branch, store=store)
    recorded: list[Any] = []
    with record_targets(recorded.append):
        _call(service, action, passed, dry_run=True)
    assert [(t.branch_id, t.branch_source) for t in recorded] == expected
    assert all(t.active_id is None for t in recorded)


@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("action", ["add", "remove"])
def test_put_error_other_than_412_is_raised_unchanged(
    tmp_path: Path, action: str, status: int
) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    error = KeboolaApiError(
        message="PUT failed", status_code=status, error_code=ErrorCode.API_ERROR
    )
    storage.update_config.side_effect = error
    with pytest.raises(KeboolaApiError) as excinfo:
        if action == "add":
            service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
        else:
            service.remove_writable_tables(alias="prod", app_id="42", table_ids=[OTHER])
    assert excinfo.value is error
    assert excinfo.value.status_code == status
    assert excinfo.value.error_code == ErrorCode.API_ERROR
    storage.get_config_detail.assert_called_once()


def test_create_probes_writable_tables_on_the_branch(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, {})
    service.create_data_app(**_create_kwargs(writable_tables=[TABLE], branch_id=123, dry_run=True))
    assert storage.get_bucket_detail.call_args.kwargs["branch_id"] == 123
    assert storage.get_table_detail.call_args.kwargs["branch_id"] == 123


def test_list_probes_writable_tables_on_the_apps_branch(tmp_path: Path) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration, app_branch=str(DEV_BRANCH))
    service.list_writable_tables(alias="prod", app_id="42")
    assert storage.get_config_detail.call_args.kwargs["branch_id"] == DEV_BRANCH
    assert storage.get_bucket_detail.call_args.kwargs["branch_id"] == DEV_BRANCH
    assert storage.get_table_detail.call_args.kwargs["branch_id"] == DEV_BRANCH


@pytest.mark.parametrize("probe", ["get_bucket_detail", "get_table_detail"])
@pytest.mark.parametrize("action", ["add", "list"])
def test_non_404_probe_errors_are_raised(tmp_path: Path, probe: str, action: str) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    getattr(storage, probe).side_effect = _access_denied()
    with pytest.raises(KeboolaApiError) as excinfo:
        if action == "add":
            service.add_writable_tables(alias="prod", app_id="42", table_ids=[OTHER])
        else:
            service.list_writable_tables(alias="prod", app_id="42")
    assert excinfo.value.error_code == ErrorCode.ACCESS_DENIED
    storage.update_config.assert_not_called()


def test_dry_run_preview_redacts_secrets(tmp_path: Path) -> None:
    secret = "KBC::ProjectSecure::plain-ciphertext"
    configuration = _full_config()
    configuration["parameters"]["dataApp"]["secrets"] = {"#KEY": secret}
    configuration["parameters"]["dataApp"]["git"] = {"#password": secret}
    service, _ds, _storage = _service(tmp_path, configuration)
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE], dry_run=True)
    preview = result["put_storage_config_preview"]
    assert secret not in json.dumps(preview)
    assert "#KEY" in preview["configuration"]["parameters"]["dataApp"]["secrets"]


def test_add_dry_run_reads_and_checks_but_does_not_put(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE)
    result = service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE], dry_run=True)
    storage.update_config.assert_not_called()
    storage.get_table_detail.assert_called_once()
    assert result["dry_run"] is True
    preview = result["put_storage_config_preview"]["configuration"]
    assert preview["storage"]["output"]["tables"] == [_entry(TABLE)]


# ---------------------------------------------------------------------------
# add -- D1 refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table_id", "buckets", "tables", "fragment"),
    [
        ("not-a-table", None, None, "Invalid table ID"),
        ("out..t", None, None, "Invalid table ID"),
        ("out.c-app.missing", None, None, "the table does not exist"),
        ("out.c-gone.t", {}, set(), "does not exist"),
        ("out.c-app.t", {"out.c-app": {"sourceBucket": {"id": "x"}}}, {"out.c-app.t"}, "linked"),
        ("out.c-app.t", {"out.c-app": {"isReadOnly": True}}, {"out.c-app.t"}, "read-only"),
        ("out.c-app.t", {"out.c-app": {"hasExternalSchema": True}}, {"out.c-app.t"}, "external"),
    ],
    ids=[
        "format",
        "empty-part",
        "missing-table",
        "missing-bucket",
        "linked",
        "read-only",
        "external",
    ],
)
def test_add_refuses_ungrantable_tables(
    tmp_path: Path, table_id: str, buckets: Any, tables: Any, fragment: str
) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE, buckets=buckets, tables=tables)
    with pytest.raises(KeboolaApiError) as excinfo:
        service.add_writable_tables(alias="prod", app_id="42", table_ids=[table_id])
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert fragment in excinfo.value.message
    storage.update_config.assert_not_called()


@pytest.mark.parametrize(
    ("alias_keys", "fragment"),
    [
        ({"isAlias": True, "sourceTable": {"id": "in.c-src.t"}}, "an alias of in.c-src.t"),
        ({"isAlias": True}, "the table is an alias, and an alias is read-only"),
    ],
    ids=["with-source", "without-source"],
)
def test_add_refuses_alias_table(tmp_path: Path, alias_keys: dict[str, Any], fragment: str) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE, aliases={TABLE: alias_keys})
    with pytest.raises(KeboolaApiError) as excinfo:
        service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert fragment in excinfo.value.message
    storage.update_config.assert_not_called()


# The D1 refusals hold for a dry run too: the check runs before the preview.
_D1_DRY_RUN_CASES = [
    pytest.param({"tables": {OTHER}}, "the table does not exist", id="missing-table"),
    pytest.param(
        {"aliases": {TABLE: {"isAlias": True, "sourceTable": {"id": "in.c-src.t"}}}},
        "an alias of in.c-src.t",
        id="alias-table",
    ),
    pytest.param(
        {"buckets": {"out.c-app": {"isReadOnly": True}}}, "read-only bucket", id="read-only"
    ),
]


@pytest.mark.parametrize(("setup", "fragment"), _D1_DRY_RUN_CASES)
def test_add_dry_run_refuses_ungrantable_tables(
    tmp_path: Path, setup: dict[str, Any], fragment: str
) -> None:
    service, _ds, storage = _service(tmp_path, _WORKSPACE, **setup)
    with pytest.raises(KeboolaApiError) as excinfo:
        service.add_writable_tables(alias="prod", app_id="42", table_ids=[TABLE], dry_run=True)
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert fragment in excinfo.value.message
    storage.update_config.assert_not_called()


# ---------------------------------------------------------------------------
# remove
# ---------------------------------------------------------------------------


def test_remove_keeps_siblings_and_order(tmp_path: Path) -> None:
    original = _full_config()
    original["storage"]["output"]["tables"].append(_entry(TABLE))
    service, _ds, storage = _service(tmp_path, original)
    result = service.remove_writable_tables(
        alias="prod", app_id="42", table_ids=[OTHER, "out.c-app.copy"]
    )
    expected = copy.deepcopy(original)
    expected["storage"]["output"]["tables"] = [
        expected["storage"]["output"]["tables"][0],
        _entry(TABLE),
    ]
    assert _put_body(storage) == expected
    assert result["status"] == "updated"
    assert result["tables"] == [
        {"destination": OTHER, "status": "removed"},
        {"destination": "out.c-app.copy", "status": "unchanged"},
    ]
    assert storage.update_config.call_args.kwargs["change_description"] == (
        f"Remove writable table(s) via kbagent data-app writable-tables-remove: {OTHER}"
    )


@pytest.mark.parametrize(
    "entry",
    [
        {"source": "copy.csv", "destination": "out.c-app.copy"},
        {"destination": "out.c-app.copy", "unload_strategy": "other-strategy"},
    ],
    ids=["no-strategy", "other-strategy"],
)
def test_remove_keeps_entry_with_another_strategy(tmp_path: Path, entry: dict[str, Any]) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [entry]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    result = service.remove_writable_tables(alias="prod", app_id="42", table_ids=["out.c-app.copy"])
    storage.update_config.assert_not_called()
    assert result["status"] == "unchanged"
    assert result["tables"] == [{"destination": "out.c-app.copy", "status": "unchanged"}]
    preview = service.remove_writable_tables(
        alias="prod", app_id="42", table_ids=["out.c-app.copy"], dry_run=True
    )["put_storage_config_preview"]["configuration"]
    assert preview["storage"] == configuration["storage"]


def test_remove_last_entry_leaves_empty_list(tmp_path: Path) -> None:
    configuration = {"storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    service.remove_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert _put_body(storage) == {"storage": {"output": {"tables": []}}}


def test_remove_absent_table_is_unchanged(tmp_path: Path) -> None:
    service, _ds, storage = _service(tmp_path, {"storage": []})
    result = service.remove_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    storage.update_config.assert_not_called()
    assert result["status"] == "unchanged"
    assert result["tables"] == [{"destination": TABLE, "status": "unchanged"}]


@pytest.mark.parametrize(
    ("buckets", "tables"),
    [
        (None, set()),
        ({}, set()),
        ({"out.c-app": {"sourceBucket": {"id": "x"}, "isReadOnly": True}}, {TABLE}),
    ],
    ids=["missing-table", "missing-bucket", "linked-read-only-bucket"],
)
def test_remove_reads_no_table_or_bucket(tmp_path: Path, buckets: Any, tables: Any) -> None:
    configuration = {"storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration, buckets=buckets, tables=tables)
    result = service.remove_writable_tables(alias="prod", app_id="42", table_ids=[TABLE])
    assert result["tables"] == [{"destination": TABLE, "status": "removed"}]
    storage.get_table_detail.assert_not_called()
    storage.get_bucket_detail.assert_not_called()


def test_remove_refuses_bad_id_format(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    with pytest.raises(KeboolaApiError) as excinfo:
        service.remove_writable_tables(alias="prod", app_id="42", table_ids=["a.b"])
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    ds.get_app.assert_not_called()
    storage.update_config.assert_not_called()


def test_remove_dry_run_does_not_put(tmp_path: Path) -> None:
    configuration = {"storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    result = service.remove_writable_tables(
        alias="prod", app_id="42", table_ids=[TABLE], dry_run=True
    )
    storage.update_config.assert_not_called()
    assert result["dry_run"] is True
    assert result["put_storage_config_preview"]["configuration"]["storage"] == {
        "output": {"tables": []}
    }


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def test_list_reports_exists_grantable_and_flags(tmp_path: Path) -> None:
    configuration = _full_config()
    configuration["storage"]["output"]["tables"] += [
        _entry("out.c-app.gone"),
        _entry("in.c-linked.t"),
    ]
    configuration["runtime"]["workspace"]["clsPolicies"] = ["c1"]
    buckets = {"out.c-app": {}, "in.c-linked": {"sourceBucket": {"id": "s"}}}
    service, _ds, _storage = _service(
        tmp_path, configuration, buckets=buckets, tables={OTHER, "in.c-linked.t"}
    )
    result = service.list_writable_tables(alias="prod", app_id="42")
    rows = {row["destination"]: row for row in result["writable_tables"]}
    assert list(rows) == [OTHER, "out.c-app.gone", "in.c-linked.t"]
    assert rows[OTHER]["exists"] is True and rows[OTHER]["grantable"] is True
    assert rows["out.c-app.gone"]["exists"] is False
    assert rows["in.c-linked.t"]["grantable"] is False
    assert result["storage_access_enabled"] is True
    assert result["governed"] is True
    assert result["other_output_tables"] == [
        {"destination": "out.c-app.copy", "unload_strategy": None}
    ]
    assert result["has_more"] is False
    assert [w["code"] for w in result["warnings"]] == ["GOVERNED_APP_REFUSES_WRITES"]


@pytest.mark.parametrize("storage_value", [None, [], {"output": []}, {"output": {"tables": {}}}])
def test_list_tolerates_odd_shapes(tmp_path: Path, storage_value: Any) -> None:
    configuration = {} if storage_value is None else {"storage": storage_value}
    service, _ds, _storage = _service(tmp_path, configuration)
    result = service.list_writable_tables(alias="prod", app_id="42")
    assert result["writable_tables"] == []
    assert result["storage_access_enabled"] is False
    assert [w["code"] for w in result["warnings"]] == ["WORKSPACE_NOT_ENABLED"]


def test_list_reports_alias_table_as_not_grantable(tmp_path: Path) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(TABLE)]}}}
    alias_keys = {"isAlias": True, "sourceTable": {"id": "in.c-src.t"}}
    service, _ds, _storage = _service(tmp_path, configuration, aliases={TABLE: alias_keys})
    result = service.list_writable_tables(alias="prod", app_id="42")
    assert result["writable_tables"] == [
        {
            "destination": TABLE,
            "exists": True,
            "grantable": False,
            "problem": "table is an alias of in.c-src.t",
        }
    ]


def test_list_reports_missing_table_as_not_grantable(tmp_path: Path) -> None:
    configuration = {**_WORKSPACE, "storage": {"output": {"tables": [_entry(TABLE)]}}}
    service, _ds, _storage = _service(tmp_path, configuration, tables=set())
    result = service.list_writable_tables(alias="prod", app_id="42")
    assert result["writable_tables"] == [
        {
            "destination": TABLE,
            "exists": False,
            "grantable": False,
            "problem": "table does not exist",
        }
    ]


def test_list_limit_sets_has_more(tmp_path: Path) -> None:
    configuration = {"storage": {"output": {"tables": [_entry(TABLE), _entry(OTHER)]}}}
    service, _ds, storage = _service(tmp_path, configuration)
    result = service.list_writable_tables(alias="prod", app_id="42", limit=1)
    assert len(result["writable_tables"]) == 1
    assert result["count"] == 2 and result["has_more"] is True
    assert storage.get_table_detail.call_count == 1


# ---------------------------------------------------------------------------
# create --writable-table
# ---------------------------------------------------------------------------


def _create_kwargs(**overrides: Any) -> dict[str, Any]:
    return {
        "alias": "prod",
        "name": "App",
        "description": "",
        "slug": "my-app",
        "git_repo": "https://github.com/o/r",
        "git_public": True,
        "deploy": False,
        **overrides,
    }


def test_create_writes_writable_tables_into_put_body(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    ds.create_app.return_value = {"id": "10", "configId": "cfg-1"}
    result = service.create_data_app(**_create_kwargs(writable_tables=[TABLE, TABLE]))
    body = _put_body(storage)
    assert body["storage"] == {"output": {"tables": [_entry(TABLE)]}}
    assert body["runtime"]["workspace"] == {"enabled": True}
    assert result["writable_tables"] == [TABLE]


def test_create_without_writable_tables_has_no_storage_key(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    ds.create_app.return_value = {"id": "10", "configId": "cfg-1"}
    service.create_data_app(**_create_kwargs())
    assert "storage" not in _put_body(storage)
    storage.get_bucket_detail.assert_not_called()


def test_create_dry_run_carries_writable_tables(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    result = service.create_data_app(**_create_kwargs(writable_tables=[TABLE], dry_run=True))
    ds.create_app.assert_not_called()
    storage.update_config.assert_not_called()
    assert result["requests"]["put_storage_config"]["storage"] == {
        "output": {"tables": [_entry(TABLE)]}
    }
    assert result["writable_tables"] == [TABLE]


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"workspace": False}, "Drop --no-workspace"),
        ({}, "the table does not exist"),
    ],
    ids=["no-workspace", "missing-table"],
)
def test_create_refuses_before_post_apps(
    tmp_path: Path, overrides: dict[str, Any], fragment: str
) -> None:
    service, ds, storage = _service(tmp_path, {}, tables=set())
    with pytest.raises(KeboolaApiError) as excinfo:
        service.create_data_app(**_create_kwargs(writable_tables=[TABLE], **overrides))
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert fragment in excinfo.value.message
    ds.create_app.assert_not_called()
    storage.update_config.assert_not_called()


def test_create_dry_run_refuses_no_workspace_before_any_read(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    with pytest.raises(KeboolaApiError) as excinfo:
        service.create_data_app(
            **_create_kwargs(writable_tables=[TABLE], workspace=False, dry_run=True)
        )
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert "Drop --no-workspace" in excinfo.value.message
    ds.create_app.assert_not_called()
    storage.update_config.assert_not_called()
    storage.get_bucket_detail.assert_not_called()
    storage.get_table_detail.assert_not_called()


@pytest.mark.parametrize(
    "buckets",
    [{}, {"out.c-app": {"sourceBucket": {"id": "x"}}}, {"out.c-app": {"isReadOnly": True}}],
    ids=["missing-bucket", "linked", "read-only"],
)
def test_create_refuses_bad_bucket_before_post_apps(tmp_path: Path, buckets: Any) -> None:
    service, ds, _storage = _service(tmp_path, {}, buckets=buckets)
    with pytest.raises(KeboolaApiError) as excinfo:
        service.create_data_app(**_create_kwargs(writable_tables=[TABLE]))
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    ds.create_app.assert_not_called()


def test_create_refuses_alias_table_before_post_apps(tmp_path: Path) -> None:
    alias_keys = {"isAlias": True, "sourceTable": {"id": "in.c-src.t"}}
    service, ds, storage = _service(tmp_path, {}, aliases={TABLE: alias_keys})
    with pytest.raises(KeboolaApiError) as excinfo:
        service.create_data_app(**_create_kwargs(writable_tables=[TABLE]))
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert "an alias of in.c-src.t" in excinfo.value.message
    ds.create_app.assert_not_called()
    storage.update_config.assert_not_called()


@pytest.mark.parametrize(("setup", "fragment"), _D1_DRY_RUN_CASES)
def test_create_dry_run_refuses_ungrantable_tables(
    tmp_path: Path, setup: dict[str, Any], fragment: str
) -> None:
    service, ds, storage = _service(tmp_path, {}, **setup)
    with pytest.raises(KeboolaApiError) as excinfo:
        service.create_data_app(**_create_kwargs(writable_tables=[TABLE], dry_run=True))
    assert excinfo.value.error_code == ErrorCode.VALIDATION_ERROR
    assert fragment in excinfo.value.message
    ds.create_app.assert_not_called()
    storage.update_config.assert_not_called()


def test_create_refuses_bad_id_before_any_read(tmp_path: Path) -> None:
    service, ds, storage = _service(tmp_path, {})
    with pytest.raises(KeboolaApiError):
        service.create_data_app(**_create_kwargs(writable_tables=["nope"]))
    storage.get_bucket_detail.assert_not_called()
    ds.create_app.assert_not_called()


# ---------------------------------------------------------------------------
# Permission classes
# ---------------------------------------------------------------------------

_ROUTE = "/data-apps/{project}/{app_id}/writable-tables"


def test_permission_classes() -> None:
    assert OPERATION_REGISTRY["data-app.writable-tables-list"] == "read"
    assert OPERATION_REGISTRY["data-app.writable-tables-add"] == "write"
    assert OPERATION_REGISTRY["data-app.writable-tables-remove"] == "destructive"


@pytest.mark.skipif(not _HAS_FASTAPI, reason="FastAPI not installed")
def test_route_permissions() -> None:
    from keboola_agent_cli.server.route_permissions import ROUTE_OPERATIONS

    assert ROUTE_OPERATIONS[("GET", _ROUTE)] == "data-app.writable-tables-list"
    assert ROUTE_OPERATIONS[("POST", _ROUTE)] == "data-app.writable-tables-add"
    assert ROUTE_OPERATIONS[("POST", f"{_ROUTE}/remove")] == "data-app.writable-tables-remove"


def _deny(store: ConfigStore, *patterns: str) -> ConfigStore:
    config = store.load()
    config.permissions = PermissionPolicy(mode="allow", deny=list(patterns))
    store.save(config)
    return store


def _policy_store(tmp_path: Path) -> ConfigStore:
    """The config dir `_client` serves, without the project `_client` adds."""
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    return ConfigStore(config_dir=config_dir)


def _store_with_active_branch(tmp_path: Path) -> ConfigStore:
    store = _store(tmp_path)
    config = store.load()
    config.projects["prod"].active_branch_id = 456
    store.save(config)
    return store


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _invoke(args: list[str], store: ConfigStore, service: MagicMock | DataAppService):
    with (
        patch("keboola_agent_cli.cli.ConfigStore") as mock_store,
        patch("keboola_agent_cli.cli.DataAppService") as mock_service,
    ):
        mock_store.return_value = store
        mock_service.return_value = service
        return runner.invoke(app, args)


def _change_result(status: str = "updated", **extra: Any) -> dict[str, Any]:
    return {
        "project_alias": "prod",
        "app_id": "42",
        "config_id": "cfg-1",
        "tables": [{"destination": TABLE, "status": "added"}],
        "warnings": [
            {
                "code": "WORKSPACE_NOT_ENABLED",
                "message": "Storage access is off.",
                "hint": "kbagent config update ...",
            }
        ],
        "status": status,
        "deploy_required": status == "updated",
        "message": "1 writable table(s) added.",
        **extra,
    }


BASE = ["data-app"]
APP = ["--project", "prod", "--app-id", "42"]


class TestCli:
    def test_add_json_envelope_and_warnings(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = _change_result()
        args = ["--json", *BASE, "writable-tables-add", *APP, "--table", TABLE, "--table", OTHER]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        body = json.loads(result.stdout)
        assert body["data"]["status"] == "updated"
        assert body["warnings"][0]["code"] == "WORKSPACE_NOT_ENABLED"
        assert body["warnings"][0]["hint"] == "kbagent config update ..."
        kwargs = mock.add_writable_tables.call_args.kwargs
        assert kwargs["table_ids"] == [TABLE, OTHER]
        assert kwargs["branch_id"] is None
        assert kwargs["dry_run"] is False

    def test_add_dry_run_is_passed_to_the_service(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = _change_result(dry_run=True, warnings=[])
        args = [*BASE, "writable-tables-add", *APP, "--table", TABLE, "--dry-run"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert mock.add_writable_tables.call_args.kwargs["dry_run"] is True

    def test_add_refuses_comma_in_table(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = ["--json", *BASE, "writable-tables-add", *APP, "--table", f"{TABLE},{OTHER}"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "INVALID_ARGUMENT"
        assert "--table" in error["message"]
        mock.add_writable_tables.assert_not_called()

    def test_remove_refuses_comma_in_table(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = ["--json", *BASE, "writable-tables-remove", *APP, "--table", f"{TABLE},{OTHER}"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "INVALID_ARGUMENT"
        assert "--table" in error["message"]
        mock.remove_writable_tables.assert_not_called()

    def test_add_validation_error_exits_2(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.side_effect = KeboolaApiError(
            message="Cannot add writable table x: the table does not exist",
            status_code=0,
            error_code=ErrorCode.VALIDATION_ERROR,
        )
        args = ["--json", *BASE, "writable-tables-add", *APP, "--table", TABLE]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout)["error"]["code"] == "VALIDATION_ERROR"

    def test_add_human_output(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = _change_result(
            next_step="kbagent data-app deploy --project prod --app-id 42 --wait"
        )
        args = [*BASE, "writable-tables-add", *APP, "--table", TABLE]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert f"{TABLE}: added" in result.stdout
        assert "Storage access is off." in result.stderr
        assert "kbagent data-app deploy" in result.stderr

    def test_remove_bad_format_refused_before_prompt(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = [*BASE, "writable-tables-remove", *APP, "--table", "a.b"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        assert "VALIDATION_ERROR" in result.stderr or "Invalid table ID" in result.stderr
        mock.remove_writable_tables.assert_not_called()

    def test_remove_without_terminal_refuses(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = [*BASE, "writable-tables-remove", *APP, "--table", TABLE]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        assert "CONFIRMATION_REQUIRED" in result.stderr
        mock.remove_writable_tables.assert_not_called()

    def test_remove_declined_writes_nothing(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = [*BASE, "writable-tables-remove", *APP, "--table", TABLE]
        with (
            patch("keboola_agent_cli.commands._helpers.is_interactive_terminal", return_value=True),
            patch("typer.confirm", return_value=False),
        ):
            result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert "Aborted." in result.stdout
        mock.remove_writable_tables.assert_not_called()

    def test_remove_yes_runs(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.remove_writable_tables.return_value = _change_result(
            tables=[{"destination": TABLE, "status": "removed"}], warnings=[]
        )
        args = ["--json", *BASE, "writable-tables-remove", *APP, "--table", TABLE, "--yes"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["tables"][0]["status"] == "removed"
        assert mock.remove_writable_tables.call_args.kwargs["dry_run"] is False

    def test_remove_yes_runs_without_json_or_terminal(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.remove_writable_tables.return_value = _change_result(
            tables=[{"destination": TABLE, "status": "removed"}], warnings=[]
        )
        args = [*BASE, "writable-tables-remove", *APP, "--table", TABLE, "--yes"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert "CONFIRMATION_REQUIRED" not in result.stderr
        assert f"{TABLE}: removed" in result.stdout
        mock.remove_writable_tables.assert_called_once()
        assert mock.remove_writable_tables.call_args.kwargs["dry_run"] is False

    def test_remove_dry_run_skips_prompt(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.remove_writable_tables.return_value = _change_result(dry_run=True, warnings=[])
        args = [*BASE, "writable-tables-remove", *APP, "--table", TABLE, "--dry-run"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert mock.remove_writable_tables.call_args.kwargs["dry_run"] is True

    def test_list_json(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.list_writable_tables.return_value = {
            "project_alias": "prod",
            "app_id": "42",
            "config_id": "cfg-1",
            "storage_access_enabled": True,
            "governed": False,
            "writable_tables": [
                {"destination": TABLE, "exists": True, "grantable": True, "problem": None}
            ],
            "count": 1,
            "limit": 100,
            "has_more": False,
            "other_output_tables": [],
            "warnings": [],
        }
        args = ["--json", *BASE, "writable-tables-list", *APP, "--limit", "5"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["writable_tables"][0]["destination"] == TABLE
        assert mock.list_writable_tables.call_args.kwargs["limit"] == 5

    @staticmethod
    def _list_result(
        writable_tables: list[dict[str, Any]], *, has_more: bool = False, **extra: Any
    ) -> dict[str, Any]:
        return {
            "project_alias": "prod",
            "app_id": "42",
            "config_id": "cfg-1",
            "storage_access_enabled": True,
            "governed": False,
            "writable_tables": writable_tables,
            "count": len(writable_tables),
            "limit": 2,
            "has_more": has_more,
            "other_output_tables": [],
            "warnings": [],
            **extra,
        }

    @pytest.mark.parametrize("has_more", [False, True], ids=["complete", "has-more"])
    def test_list_human_output(self, tmp_path: Path, has_more: bool) -> None:
        mock = MagicMock()
        mock.list_writable_tables.return_value = self._list_result(
            [
                {"destination": TABLE, "exists": True, "grantable": True, "problem": None},
                {
                    "destination": OTHER,
                    "exists": False,
                    "grantable": False,
                    "problem": "the table does not exist",
                },
            ],
            has_more=has_more,
        )
        args = [*BASE, "writable-tables-list", *APP, "--limit", "2"]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert "2 writable table(s) on data app 42 in prod:" in lines
        assert f"  {TABLE}" in lines
        assert f"  {OTHER}  (the table does not exist)" in lines
        assert ("Showing 2; raise --limit for the rest." in result.stdout) is has_more

    def test_list_human_output_empty(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.list_writable_tables.return_value = self._list_result([])
        result = _invoke([*BASE, "writable-tables-list", *APP], _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert "No writable tables on this data app." in result.stdout
        assert "writable table(s) on data app" not in result.stdout

    _BRANCH_HINT = (
        "kbagent config update --project prod --component-id keboola.data-apps "
        "--config-id cfg-1 --branch 123 --merge --set 'runtime.workspace.enabled=true'"
    )

    def _hinted_warning(self) -> list[dict[str, str]]:
        return [
            {
                "code": "WORKSPACE_NOT_ENABLED",
                "message": "Storage access is off.",
                "hint": self._BRANCH_HINT,
            }
        ]

    def test_add_human_prints_fix_line_on_stderr(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = _change_result(warnings=self._hinted_warning())
        args = [*BASE, "writable-tables-add", *APP, "--table", TABLE]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert f"  Fix: {self._BRANCH_HINT}" in result.stderr.splitlines()
        assert "Fix:" not in result.stdout

    def test_list_human_prints_fix_line_on_stderr(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.list_writable_tables.return_value = self._list_result(
            [], warnings=self._hinted_warning()
        )
        result = _invoke([*BASE, "writable-tables-list", *APP], _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert f"  Fix: {self._BRANCH_HINT}" in result.stderr.splitlines()

    def test_add_json_has_hint_in_warnings_not_fix_line(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = _change_result(warnings=self._hinted_warning())
        args = ["--json", *BASE, "writable-tables-add", *APP, "--table", TABLE]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["warnings"][0]["hint"] == self._BRANCH_HINT
        assert "Fix:" not in result.stderr

    @pytest.mark.parametrize(
        ("writable_tables", "header"),
        [([], "DRY RUN -- no API calls were made."), ([TABLE], "DRY RUN -- nothing was written.")],
        ids=["without-writable-tables", "with-writable-tables"],
    )
    def test_create_dry_run_header(
        self, tmp_path: Path, writable_tables: list[str], header: str
    ) -> None:
        mock = MagicMock()
        mock.create_data_app.return_value = {
            "dry_run": True,
            "requests": {},
            "writable_tables": writable_tables,
            "message": "m",
        }
        args = [*BASE, "create", "--project", "prod", "--name", "App", "--slug", "my-app"]
        args += ["--git-repo", "https://github.com/o/r", "--git-public", "--dry-run"]
        for table_id in writable_tables:
            args += ["--writable-table", table_id]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert header in result.stdout

    def test_create_passes_writable_tables(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.create_data_app.return_value = {"dry_run": True, "requests": {}, "message": "m"}
        args = [
            "--json",
            *BASE,
            "create",
            "--project",
            "prod",
            "--name",
            "App",
            "--slug",
            "my-app",
            "--git-repo",
            "https://github.com/o/r",
            "--git-public",
            "--writable-table",
            TABLE,
            "--writable-table",
            OTHER,
            "--dry-run",
        ]
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert mock.create_data_app.call_args.kwargs["writable_tables"] == [TABLE, OTHER]

    @pytest.mark.parametrize(
        ("command", "method", "extra"),
        [
            ("writable-tables-list", "list_writable_tables", []),
            ("writable-tables-add", "add_writable_tables", ["--table", TABLE]),
            ("writable-tables-remove", "remove_writable_tables", ["--table", TABLE, "--yes"]),
        ],
    )
    @pytest.mark.parametrize(("branch_args", "branch_id"), [([], None), (["--branch", "123"], 123)])
    def test_active_branch_is_not_applied(
        self,
        tmp_path: Path,
        command: str,
        method: str,
        extra: list[str],
        branch_args: list[str],
        branch_id: int | None,
    ) -> None:
        mock = MagicMock()
        getattr(mock, method).return_value = _change_result()
        args = ["--json", *BASE, command, *APP, *extra, *branch_args]
        result = _invoke(args, _store_with_active_branch(tmp_path), mock)
        assert result.exit_code == 0, result.output
        assert getattr(mock, method).call_args.kwargs["branch_id"] == branch_id

    @staticmethod
    def _create_args(*extra: str) -> list[str]:
        return [
            "--json",
            *BASE,
            "create",
            "--project",
            "prod",
            "--name",
            "App",
            "--slug",
            "my-app",
            "--git-repo",
            "https://github.com/o/r",
            "--git-public",
            *extra,
        ]

    @pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["write", "dry-run"])
    def test_create_writable_table_needs_add_permission(
        self, tmp_path: Path, dry_run: list[str]
    ) -> None:
        mock = MagicMock()
        store = _deny(_store(tmp_path), "data-app.writable-tables-add")
        result = _invoke(self._create_args("--writable-table", TABLE, *dry_run), store, mock)
        assert result.exit_code == 6, result.output
        assert json.loads(result.stdout)["error"]["code"] == "PERMISSION_DENIED"
        mock.create_data_app.assert_not_called()

    def test_create_refuses_comma_in_writable_table(self, tmp_path: Path) -> None:
        mock = MagicMock()
        args = self._create_args("--writable-table", f"{TABLE},{OTHER}", "--dry-run")
        result = _invoke(args, _store(tmp_path), mock)
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "INVALID_ARGUMENT"
        assert "--writable-table" in error["message"]
        mock.create_data_app.assert_not_called()

    def test_create_without_writable_table_ignores_add_permission(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.create_data_app.return_value = {"dry_run": True, "requests": {}, "message": "m"}
        store = _deny(_store(tmp_path), "data-app.writable-tables-add")
        result = _invoke(self._create_args("--dry-run"), store, mock)
        assert result.exit_code == 0, result.output
        mock.create_data_app.assert_called_once()

    def test_create_dry_run_refuses_no_workspace(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        service, ds, storage = _service(tmp_path, {}, store=store)
        args = self._create_args("--writable-table", TABLE, "--no-workspace", "--dry-run")
        result = _invoke(args, store, service)
        assert result.exit_code == 2, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "Drop --no-workspace" in error["message"]
        ds.create_app.assert_not_called()
        storage.get_bucket_detail.assert_not_called()
        storage.get_table_detail.assert_not_called()


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

AUTH = {"Authorization": "Bearer test-token"}
_CREATE_BODY = {"name": "App", "slug": "my-app", "git_repo": "https://github.com/o/r"}


def _client(tmp_path: Path, data_app: MagicMock) -> Any:
    from fastapi.testclient import TestClient

    from keboola_agent_cli.server import create_app
    from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

    registry = ServiceRegistry.__new__(ServiceRegistry)
    registry.data_app = data_app
    registry.config_store = _store(tmp_path)
    server = create_app(config_dir=str(tmp_path / "config"), auth_token="test-token")
    server.dependency_overrides[get_registry] = lambda: registry
    return TestClient(server)


@pytest.mark.skipif(not _HAS_FASTAPI, reason="FastAPI not installed")
class TestServer:
    def test_list_route(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.list_writable_tables.return_value = {"writable_tables": []}
        with _client(tmp_path, mock) as client:
            res = client.get(
                "/data-apps/prod/42/writable-tables",
                params={"branch_id": 3, "limit": 7},
                headers=AUTH,
            )
        assert res.status_code == 200, res.text
        mock.list_writable_tables.assert_called_once_with(
            alias="prod", app_id="42", branch_id=3, limit=7
        )

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/data-apps/prod/42/writable-tables", "add_writable_tables"),
            ("/data-apps/prod/42/writable-tables/remove", "remove_writable_tables"),
        ],
    )
    def test_change_routes_honour_dry_run(self, tmp_path: Path, path: str, method: str) -> None:
        mock = MagicMock()
        getattr(mock, method).return_value = {"dry_run": True}
        with _client(tmp_path, mock) as client:
            res = client.post(path, json={"tables": [TABLE], "dry_run": True}, headers=AUTH)
        assert res.status_code == 200, res.text
        getattr(mock, method).assert_called_once_with(
            alias="prod", app_id="42", table_ids=[TABLE], branch_id=None, dry_run=True
        )

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("/data-apps/prod/42/writable-tables", "add_writable_tables"),
            ("/data-apps/prod/42/writable-tables/remove", "remove_writable_tables"),
        ],
    )
    def test_change_routes_forward_branch_id(self, tmp_path: Path, path: str, method: str) -> None:
        mock = MagicMock()
        getattr(mock, method).return_value = {"status": "updated"}
        with _client(tmp_path, mock) as client:
            res = client.post(path, json={"tables": [TABLE], "branch_id": 123}, headers=AUTH)
        assert res.status_code == 200, res.text
        getattr(mock, method).assert_called_once_with(
            alias="prod", app_id="42", table_ids=[TABLE], branch_id=123, dry_run=False
        )

    def test_change_route_refuses_extra_fields(self, tmp_path: Path) -> None:
        mock = MagicMock()
        with _client(tmp_path, mock) as client:
            res = client.post(
                "/data-apps/prod/42/writable-tables",
                json={"tables": [TABLE], "merge": True},
                headers=AUTH,
            )
        assert res.status_code == 422, res.text
        mock.add_writable_tables.assert_not_called()

    def test_create_forwards_writable_tables(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.create_data_app.return_value = {"app_id": "9"}
        with _client(tmp_path, mock) as client:
            res = client.post(
                "/data-apps/prod",
                json={
                    "name": "App",
                    "slug": "my-app",
                    "git_repo": "https://github.com/o/r",
                    "writable_tables": [TABLE],
                },
                headers=AUTH,
            )
        assert res.status_code == 200, res.text
        assert mock.create_data_app.call_args.kwargs["writable_tables"] == [TABLE]

    def test_create_writable_tables_needs_add_permission(self, tmp_path: Path) -> None:
        mock = MagicMock()
        _deny(_policy_store(tmp_path), "data-app.writable-tables-add")
        with _client(tmp_path, mock) as client:
            res = client.post(
                "/data-apps/prod", json={**_CREATE_BODY, "writable_tables": [TABLE]}, headers=AUTH
            )
        assert res.status_code == 403, res.text
        assert res.json()["error"]["code"] == "PERMISSION_DENIED"
        mock.create_data_app.assert_not_called()

    def test_create_without_writable_tables_ignores_add_permission(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.create_data_app.return_value = {"app_id": "9"}
        _deny(_policy_store(tmp_path), "data-app.writable-tables-add")
        with _client(tmp_path, mock) as client:
            res = client.post("/data-apps/prod", json=_CREATE_BODY, headers=AUTH)
        assert res.status_code == 200, res.text
        mock.create_data_app.assert_called_once()

    def test_deny_destructive_blocks_remove_not_add(self, tmp_path: Path) -> None:
        mock = MagicMock()
        mock.add_writable_tables.return_value = {"status": "updated"}
        _deny(_policy_store(tmp_path), "cli:destructive")
        body = {"tables": [TABLE]}
        with _client(tmp_path, mock) as client:
            removed = client.post(
                "/data-apps/prod/42/writable-tables/remove", json=body, headers=AUTH
            )
            added = client.post("/data-apps/prod/42/writable-tables", json=body, headers=AUTH)
        assert removed.status_code == 403, removed.text
        assert removed.json()["error"]["code"] == "PERMISSION_DENIED"
        mock.remove_writable_tables.assert_not_called()
        assert added.status_code == 200, added.text
        mock.add_writable_tables.assert_called_once()
