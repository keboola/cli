"""Unit tests for FlowService (conditional flows only)."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import MagicMock

import pytest

from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services.flow_service import (
    FLOW_COMPONENT_ID,
    FlowService,
    _parse_configuration,
    get_bundled_flow_schema,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mock_config_store(projects: dict) -> MagicMock:
    cs = MagicMock()
    config = MagicMock()
    config.projects = {
        alias: MagicMock(stack_url=v["url"], token=v["token"], active_branch_id=None)
        for alias, v in projects.items()
    }
    config.max_parallel_workers = 10
    cs.load.return_value = config
    cs.get_project.side_effect = lambda alias: config.projects.get(alias)
    return cs


# A minimal keboola.flow configurationSchema for tests -- enough to exercise the
# structural-validation path without touching the network.
_FLOW_SCHEMA: dict = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "required": ["phases", "tasks"],
    "properties": {
        "phases": {"type": "array"},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["job", "notification", "variable"]}
                        },
                    }
                },
            },
        },
    },
}


def _make_ai_client(schema: dict | None = _FLOW_SCHEMA, raise_exc: Exception | None = None):
    """Build a mock AiServiceClient returning a keboola.flow component detail."""
    ai = MagicMock()
    if raise_exc is not None:
        ai.get_component_detail.side_effect = raise_exc
    else:
        ai.get_component_detail.return_value = {
            "componentId": FLOW_COMPONENT_ID,
            "componentName": "Conditional Flow",
            "componentType": "other",
            "configurationSchema": schema or {},
        }
    return ai


def _make_scheduler_client() -> MagicMock:
    """Build a mock SchedulerClient usable as a context manager."""
    scheduler = MagicMock()
    scheduler.__enter__.return_value = scheduler
    return scheduler


def _make_flow_service(
    mock_client: MagicMock,
    projects: dict | None = None,
    ai_client: MagicMock | None = None,
    scheduler_client: MagicMock | None = None,
) -> FlowService:
    if projects is None:
        projects = {"prod": {"url": "https://connection.keboola.com", "token": "tok"}}
    cs = _mock_config_store(projects)
    ai = ai_client if ai_client is not None else _make_ai_client()
    scheduler = scheduler_client if scheduler_client is not None else _make_scheduler_client()
    return FlowService(
        config_store=cs,
        client_factory=lambda url, token: mock_client,
        ai_client_factory=lambda url, token: ai,
        scheduler_client_factory=lambda url, token: scheduler,
    )


def _valid_body():
    phases = [
        {"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]},
    ]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "p1",
            "task": {"type": "job", "componentId": "c", "configId": "1", "mode": "run"},
        },
    ]
    return phases, tasks


# ---------------------------------------------------------------------------
# Helpers unit tests
# ---------------------------------------------------------------------------


class TestParseConfiguration:
    def test_dict_passthrough(self):
        body = {"phases": [1, 2], "tasks": [3]}
        assert _parse_configuration(body) == body

    def test_json_string_parsed(self):
        assert _parse_configuration('{"phases": []}') == {"phases": []}

    def test_invalid_json_returns_empty(self):
        assert _parse_configuration("not-json") == {}

    def test_none_returns_empty(self):
        assert _parse_configuration(None) == {}


# ---------------------------------------------------------------------------
# Component constant
# ---------------------------------------------------------------------------


def test_component_id_constant():
    assert FLOW_COMPONENT_ID == "keboola.flow"


# ---------------------------------------------------------------------------
# create_flow
# ---------------------------------------------------------------------------


def test_create_flow_rejects_invalid_definition():
    client = MagicMock()
    svc = _make_flow_service(client)
    # task references a phase that does not exist -> semantic error
    phases = [{"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]}]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "ghost",
            "task": {"type": "job", "componentId": "c", "configId": "1", "mode": "run"},
        }
    ]
    with pytest.raises(KeboolaApiError) as exc:
        svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION


def test_create_flow_uses_keboola_flow_component():
    client = MagicMock()
    client.create_config.return_value = {"id": "999", "name": "F"}
    svc = _make_flow_service(client)
    phases, tasks = _valid_body()
    result = svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert client.create_config.call_args.kwargs["component_id"] == "keboola.flow"
    assert result["id"] == "999"


@pytest.mark.parametrize("component_key", ["componentId", "component_id"])
def test_create_infers_job_type_without_mutating_definition(component_key: str) -> None:
    client = MagicMock()
    client.create_config.return_value = {"id": "999"}
    svc = _make_flow_service(client, ai_client=_make_ai_client(get_bundled_flow_schema()))
    phases, tasks = _valid_body()
    tasks[0]["task"] = {component_key: "c", "configId": "1", "mode": "run", "extra": True}
    original = deepcopy(tasks)
    svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)

    assert tasks == original
    inner = client.create_config.call_args.kwargs["configuration"]["tasks"][0]["task"]
    assert inner == {
        "type": "job",
        "componentId": "c",
        "configId": "1",
        "mode": "run",
        "extra": True,
    }


def test_create_flow_attaches_unreachable_warnings():
    client = MagicMock()
    client.create_config.return_value = {"id": "999", "name": "F"}
    svc = _make_flow_service(client)
    phases = [
        {"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]},
        # unreachable: only reaches itself (a phase nothing goes to would be a
        # second first phase, which is an error)
        {"id": "island", "name": "Island", "next": [{"id": "self", "goto": "island"}]},
    ]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "p1",
            "task": {"type": "job", "componentId": "c", "configId": "1", "mode": "run"},
        },
        {
            "id": "t2",
            "name": "T2",
            "phase": "island",
            "task": {"type": "job", "componentId": "c", "configId": "2", "mode": "run"},
        },
    ]
    result = svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert any("island" in w for w in result["warnings"])


def test_create_flow_full_validation_rejects_bad_structure():
    # Live schema present -> structural validation catches the bad task type.
    client = MagicMock()
    client.create_config.return_value = {"id": "999", "name": "F"}
    svc = _make_flow_service(client)
    phases = [{"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]}]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "p1",
            "task": {"type": "nonsense", "componentId": "c", "configId": "1", "mode": "run"},
        }
    ]
    with pytest.raises(KeboolaApiError) as exc:
        svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION
    client.create_config.assert_not_called()


def test_create_flow_schema_fetch_failure_degrades_to_semantic_only():
    # AI Service raises -> structural validation skipped, semantic checks run,
    # write proceeds with a warning. The bad task type slips through (no schema).
    client = MagicMock()
    client.create_config.return_value = {"id": "999", "name": "F"}
    ai = _make_ai_client(
        raise_exc=KeboolaApiError("boom", status_code=500, error_code="NETWORK_ERROR")
    )
    svc = _make_flow_service(client, ai_client=ai)
    phases = [{"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]}]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "p1",
            "task": {"type": "nonsense", "componentId": "c", "configId": "1", "mode": "run"},
        }
    ]
    result = svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert result["id"] == "999"
    assert any("structural schema validation skipped" in w for w in result["warnings"])


def test_create_flow_empty_schema_degrades_to_semantic_only():
    client = MagicMock()
    client.create_config.return_value = {"id": "999", "name": "F"}
    ai = _make_ai_client(schema={})  # empty configurationSchema
    svc = _make_flow_service(client, ai_client=ai)
    phases, tasks = _valid_body()
    result = svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert result["id"] == "999"
    assert any("structural schema validation skipped" in w for w in result["warnings"])


def test_create_flow_fetch_failure_still_rejects_semantic_errors():
    # Even without a schema, a semantic error must still reject the write.
    client = MagicMock()
    ai = _make_ai_client(raise_exc=RuntimeError("network down"))
    svc = _make_flow_service(client, ai_client=ai)
    phases = [{"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]}]
    tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "ghost",  # semantic error
            "task": {"type": "job", "componentId": "c", "configId": "1", "mode": "run"},
        }
    ]
    with pytest.raises(KeboolaApiError) as exc:
        svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION


def test_fetch_flow_schema_success():
    svc = _make_flow_service(MagicMock())
    fetch = svc.fetch_flow_schema("prod")
    assert fetch.reason is None
    assert fetch.schema and fetch.schema["required"] == ["phases", "tasks"]


def test_fetch_flow_schema_empty_returns_reason():
    svc = _make_flow_service(MagicMock(), ai_client=_make_ai_client(schema={}))
    fetch = svc.fetch_flow_schema("prod")
    assert fetch.schema is None
    assert fetch.reason and "configurationSchema" in fetch.reason


def test_fetch_flow_schema_error_returns_reason():
    ai = _make_ai_client(raise_exc=KeboolaApiError("nope", status_code=404, error_code="NOT_FOUND"))
    svc = _make_flow_service(MagicMock(), ai_client=ai)
    fetch = svc.fetch_flow_schema("prod")
    assert fetch.schema is None
    assert fetch.reason == "nope"
    assert fetch.error is not None and fetch.error.error_code == "NOT_FOUND"


def test_fetch_flow_schema_timeout_keeps_the_api_error():
    """A network failure stays a network error for the caller, never NOT_FOUND."""
    timeout = KeboolaApiError("timed out", error_code=ErrorCode.TIMEOUT, retryable=True)
    svc = _make_flow_service(MagicMock(), ai_client=_make_ai_client(raise_exc=timeout))
    fetch = svc.fetch_flow_schema("prod")
    assert fetch.schema is None
    assert fetch.error is timeout


def test_fetch_flow_schema_empty_has_no_api_error():
    svc = _make_flow_service(MagicMock(), ai_client=_make_ai_client(schema={}))
    assert svc.fetch_flow_schema("prod").error is None


# ---------------------------------------------------------------------------
# update_flow (merge-aware validation)
# ---------------------------------------------------------------------------


def test_update_flow_validates_merged_body():
    client = MagicMock()
    # Current remote body has valid phases; update supplies only tasks that break it.
    client.get_config_detail.return_value = {
        "configuration": {
            "phases": [{"id": "p1", "name": "P1", "next": [{"id": "n", "goto": None}]}],
            "tasks": [],
        }
    }
    svc = _make_flow_service(client)
    bad_tasks = [
        {
            "id": "t1",
            "name": "T1",
            "phase": "ghost",
            "task": {"type": "job", "componentId": "c", "configId": "1", "mode": "run"},
        }
    ]
    with pytest.raises(KeboolaApiError) as exc:
        svc.update_flow(alias="prod", config_id="5", tasks=bad_tasks)
    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION


def test_update_normalizes_an_implicit_job_from_the_existing_definition() -> None:
    client = MagicMock()
    client.update_config.return_value = {"id": "5"}
    svc = _make_flow_service(client, ai_client=_make_ai_client(get_bundled_flow_schema()))
    phases, tasks = _valid_body()
    del tasks[0]["task"]["type"]
    expected = {**tasks[0]["task"], "type": "job"}
    current = {"phases": phases, "tasks": tasks, "extra": True}
    original = deepcopy(current)
    client.get_config_detail.return_value = {"configuration": current}

    svc.update_flow(alias="prod", config_id="5", phases=phases)

    assert current == original
    written = client.update_config.call_args.kwargs["configuration"]
    assert written["tasks"][0]["task"] == expected
    assert written["extra"] is True


@pytest.mark.parametrize("operation", ["create", "update"])
def test_bad_condition_hint_prevents_a_write(operation: str) -> None:
    client = MagicMock()
    svc = _make_flow_service(client, ai_client=_make_ai_client(get_bundled_flow_schema()))
    phases, tasks = _valid_body()
    phases[0]["next"].insert(
        0, {"id": "bad", "goto": None, "condition": {"type": "operator", "operator": "BAD"}}
    )
    client.get_config_detail.return_value = {"configuration": {"phases": phases, "tasks": tasks}}
    with pytest.raises(KeboolaApiError) as exc:
        if operation == "create":
            svc.create_flow(alias="prod", name="F", phases=phases, tasks=tasks)
        else:
            svc.update_flow(alias="prod", config_id="5", phases=phases)
    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION
    assert "phases[0].next[0].condition: invalid condition 'operator' operator 'BAD'" in str(
        exc.value
    )
    assert "Allowed operators:" in str(exc.value)
    client.create_config.assert_not_called()
    client.update_config.assert_not_called()


def test_update_flow_uses_keboola_flow_component():
    client = MagicMock()
    client.update_config.return_value = {"id": "5", "name": "renamed"}
    svc = _make_flow_service(client)
    result = svc.update_flow(alias="prod", config_id="5", name="renamed")
    assert client.update_config.call_args.kwargs["component_id"] == "keboola.flow"
    assert result["id"] == "5"


# ---------------------------------------------------------------------------
# list_flows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["create", "replace_tasks", "replace_implicit_tasks"])
def test_flow_write_normalizes_legacy_data_app_tasks(operation):
    phases, tasks = _valid_body()
    tasks[0]["task"].update(componentId="keboola.data-apps", configId=321, delay=5)
    if operation == "replace_implicit_tasks":
        job = tasks[0]["task"]
        job["component_id"] = job.pop("componentId")
        del job["type"]
    original = dict(tasks[0]["task"])
    client = MagicMock()
    client.create_config.return_value = {"id": "flow-1"}
    client.update_config.return_value = {"id": "flow-1"}
    service = _make_flow_service(client)
    app_config = {"configuration": {"parameters": {"id": 456}}}

    if operation == "create":
        client.get_config_detail.return_value = app_config
        result = service.create_flow("prod", "App flow", phases=phases, tasks=tasks, branch_id=42)
        persist = client.create_config
    else:
        client.get_config_detail.side_effect = iter(
            [{"configuration": {"phases": phases, "tasks": tasks}}, app_config]
        )
        result = service.update_flow("prod", "flow-1", branch_id=42, tasks=tasks)
        persist = client.update_config

    client.get_config_detail.assert_called_with("keboola.data-apps", "321", branch_id=42)
    persist.assert_called_once()
    assert persist.call_args.kwargs["configuration"]["tasks"] == [
        {
            **tasks[0],
            "task": {
                "type": "job",
                "componentId": "keboola.data-app-control",
                "mode": "run",
                "delay": 5,
                "configData": {"parameters": {"appId": "456"}},
            },
        }
    ]
    assert tasks[0]["task"] == original
    assert result["warnings"] == [
        "Task 't1': rewrote keboola.data-apps (configId 321) to keboola.data-app-control (appId 456)"
    ]


def test_flow_phase_update_preserves_existing_legacy_data_app_task():
    phases, tasks = _valid_body()
    tasks[0]["task"].update(componentId="keboola.data-apps", configId="321")
    client = MagicMock()
    client.get_config_detail.return_value = {"configuration": {"phases": phases, "tasks": tasks}}
    client.update_config.return_value = {"id": "flow-1"}
    updated_phases = [{**phases[0], "name": "Renamed phase"}, *phases[1:]]

    result = _make_flow_service(client).update_flow(
        "prod", "flow-1", branch_id=42, phases=updated_phases
    )

    client.get_config_detail.assert_called_once_with("keboola.flow", "flow-1", branch_id=42)
    assert client.update_config.call_args.kwargs["configuration"] == {
        "phases": updated_phases,
        "tasks": tasks,
    }
    assert result["warnings"] == []


def test_data_app_task_lookup_propagates_non_404_error():
    phases, tasks = _valid_body()
    tasks[0]["task"].update(componentId="keboola.data-apps", configId="321")
    client = MagicMock()
    error = KeboolaApiError(message="unavailable", status_code=503, retryable=True)
    client.get_config_detail.side_effect = error

    with pytest.raises(KeboolaApiError) as exc:
        _make_flow_service(client).create_flow("prod", "App flow", phases=phases, tasks=tasks)

    assert exc.value is error
    client.create_config.assert_not_called()


def test_flow_metadata_update_does_not_look_up_tasks():
    client = MagicMock()
    client.update_config.return_value = {"id": "flow-1"}
    result = _make_flow_service(client).update_flow("prod", "flow-1", name="Renamed")

    client.get_config_detail.assert_not_called()
    assert client.update_config.call_args.kwargs["configuration"] is None
    assert result["warnings"] == []


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (
            {"configData": {"parameters": {"appId": 456, "skipRestart": True}}},
            {"configData": {"parameters": {"appId": "456", "skipRestart": True}}},
        ),
        ({"configId": "control-config"}, {"configId": "control-config"}),
    ],
)
def test_create_flow_preserves_data_app_control_task_options(reference, expected):
    phases, tasks = _valid_body()
    job = {"type": "job", "componentId": "keboola.data-app-control", "mode": "run"}
    tasks[0]["task"] = {**job, **reference}
    client = MagicMock()
    service = _make_flow_service(client)

    service.create_flow("prod", "App flow", phases=phases, tasks=tasks)

    assert client.create_config.call_args.kwargs["configuration"]["tasks"][0]["task"] == {
        **job,
        **expected,
    }
    assert tasks[0]["task"] == {**job, **reference}
    client.get_config_detail.assert_not_called()


@pytest.mark.parametrize(
    ("component_id", "config_id", "lookup", "message"),
    [
        ("keboola.data-apps", None, None, 'has no "configId"'),
        (
            "keboola.data-apps",
            "321",
            KeboolaApiError(error_code=ErrorCode.NOT_FOUND, message="missing", status_code=404),
            'missing data app configuration "321"',
        ),
        ("keboola.data-apps", "321", {"configuration": {}}, "has no app ID"),
        ("keboola.data-app-control", None, None, 'without "configData.parameters.appId"'),
    ],
)
def test_create_flow_rejects_unresolved_data_app_tasks(component_id, config_id, lookup, message):
    phases, tasks = _valid_body()
    tasks[0]["task"].update(componentId=component_id, configId=config_id)
    client = MagicMock()
    if isinstance(lookup, KeboolaApiError):
        client.get_config_detail.side_effect = lookup
    else:
        client.get_config_detail.return_value = lookup
    service = _make_flow_service(client)

    with pytest.raises(KeboolaApiError, match=message) as exc:
        service.create_flow("prod", "App flow", phases=phases, tasks=tasks)

    assert exc.value.error_code == ErrorCode.INVALID_FLOW_DEFINITION
    client.create_config.assert_not_called()
    client.close.assert_called_once()


def test_list_flows_reports_legacy_orchestrator_count():
    client = MagicMock()

    def list_configs(component_id, branch_id=None):
        if component_id == "keboola.flow":
            return [{"id": "1", "name": "CF"}]
        if component_id == "keboola.orchestrator":
            return [{"id": "9", "name": "Old"}, {"id": "10", "name": "Old2"}]
        return []

    client.list_component_configs.side_effect = list_configs
    svc = _make_flow_service(client)
    result = svc.list_flows(aliases=["prod"])
    assert result["legacy_orchestrator_count"] == 2
    assert all(f["component_id"] == "keboola.flow" for f in result["flows"])


def test_list_flows_legacy_count_zero_when_orchestrator_404():
    client = MagicMock()

    def list_configs(component_id, branch_id=None):
        if component_id == "keboola.flow":
            return [{"id": "1", "name": "CF"}]
        raise KeboolaApiError(message="nope", status_code=404, error_code="NOT_FOUND")

    client.list_component_configs.side_effect = list_configs
    svc = _make_flow_service(client)
    result = svc.list_flows(aliases=["prod"])
    assert result["legacy_orchestrator_count"] == 0
    assert len(result["flows"]) == 1


# ---------------------------------------------------------------------------
# delete_flow / detail
# ---------------------------------------------------------------------------


def test_delete_flow_uses_keboola_flow_component():
    client = MagicMock()
    svc = _make_flow_service(client)
    result = svc.delete_flow(alias="prod", config_id="5")
    assert client.delete_config.call_args.kwargs["component_id"] == "keboola.flow"
    assert result["component_id"] == "keboola.flow"
    assert result["status"] == "deleted"


def test_delete_flow_already_in_trash_sends_no_second_delete():
    """A repeated flow delete must not purge the trashed flow.

    The first delete moved the flow to the trash, so the GET answers 404 and
    the trash listing holds it. A second DELETE would purge it for good.
    """
    client = MagicMock()
    client.get_config_detail.side_effect = KeboolaApiError(
        message="not found", status_code=404, error_code="NOT_FOUND"
    )
    client.list_deleted_configs.return_value = [{"id": "5", "name": "CF"}]
    svc = _make_flow_service(client)
    result = svc.delete_flow(alias="prod", config_id="5")
    assert result["status"] == "already_in_trash"
    assert result["component_id"] == "keboola.flow"
    client.delete_config.assert_not_called()


def test_delete_flow_missing_raises_not_found_without_delete():
    client = MagicMock()
    client.get_config_detail.side_effect = KeboolaApiError(
        message="not found", status_code=404, error_code="NOT_FOUND"
    )
    client.list_deleted_configs.return_value = []
    svc = _make_flow_service(client)
    with pytest.raises(KeboolaApiError) as exc_info:
        svc.delete_flow(alias="prod", config_id="5")
    assert exc_info.value.error_code == ErrorCode.NOT_FOUND
    client.delete_config.assert_not_called()


def test_get_flow_detail_uses_keboola_flow_component():
    client = MagicMock()
    client.get_config_detail.return_value = {
        "id": "5",
        "name": "CF",
        "configuration": {"phases": [{"id": "p1"}], "tasks": []},
    }
    svc = _make_flow_service(client)
    result = svc.get_flow_detail(alias="prod", config_id="5")
    assert client.get_config_detail.call_args[0][0] == "keboola.flow"
    assert result["component_id"] == "keboola.flow"
    assert result["phase_count"] == 1


# ---------------------------------------------------------------------------
# schedules
# ---------------------------------------------------------------------------


def test_set_flow_schedule_targets_keboola_flow():
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = []
    client.create_config.return_value = {"id": "77"}
    svc = _make_flow_service(client)
    result = svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *")
    # scheduler config created with target.componentId == keboola.flow
    cfg = client.create_config.call_args.kwargs["configuration"]
    assert cfg["target"]["componentId"] == "keboola.flow"
    assert result["component_id"] == "keboola.flow"


def test_set_flow_schedule_activates_created_config():
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = []
    client.create_config.return_value = {"id": "77"}
    scheduler = _make_scheduler_client()
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *")
    # activation targets the scheduler config id, not the flow id
    scheduler.activate_schedule.assert_called_once_with("77")
    assert result["activated"] is True
    assert result["warnings"] == []


def test_set_flow_schedule_activates_updated_config():
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = [
        {
            "id": "88",
            "configuration": {
                "target": {"componentId": "keboola.flow", "configurationId": "5"},
            },
        }
    ]
    client.update_config.return_value = {"id": "88"}
    scheduler = _make_scheduler_client()
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *")
    assert result["status"] == "updated"
    scheduler.activate_schedule.assert_called_once_with("88")
    assert result["activated"] is True


def test_set_flow_schedule_disabled_still_calls_scheduler_service():
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = []
    client.create_config.return_value = {"id": "77"}
    scheduler = _make_scheduler_client()
    svc = _make_flow_service(client, scheduler_client=scheduler)
    svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *", enabled=False)
    scheduler.activate_schedule.assert_called_once_with("77")


def test_set_flow_schedule_activation_failure_warns_not_raises():
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = []
    client.create_config.return_value = {"id": "77"}
    scheduler = _make_scheduler_client()
    scheduler.activate_schedule.side_effect = KeboolaApiError(
        message="Access denied",
        status_code=403,
        error_code=ErrorCode.ACCESS_DENIED,
        retryable=False,
    )
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *")
    assert result["status"] == "created"
    assert result["activated"] is False
    assert len(result["warnings"]) == 1
    assert "may not reflect" in result["warnings"][0]


def test_set_flow_schedule_activation_non_api_error_warns_not_raises():
    """A malformed 2xx response (e.g. activate_schedule raising json.JSONDecodeError
    while parsing the body) must degrade to a warning too, not crash the command --
    the Storage config was already written successfully at that point."""
    client = MagicMock()
    client.get_config_detail.return_value = {"name": "CF"}
    client.list_component_configs.return_value = []
    client.create_config.return_value = {"id": "77"}
    scheduler = _make_scheduler_client()
    scheduler.activate_schedule.side_effect = ValueError("Expecting value: line 1 column 1")
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.set_flow_schedule(alias="prod", config_id="5", cron_tab="0 6 * * *")
    assert result["status"] == "created"
    assert result["activated"] is False
    assert len(result["warnings"]) == 1
    assert "may not reflect" in result["warnings"][0]


def test_remove_flow_schedule_filters_keboola_flow():
    client = MagicMock()
    client.list_component_configs.return_value = [
        {
            "id": "77",
            "configuration": {
                "target": {"componentId": "keboola.flow", "configurationId": "5"},
            },
        }
    ]
    svc = _make_flow_service(client)
    result = svc.remove_flow_schedule(alias="prod", config_id="5")
    assert result["deleted_count"] == 1
    assert result["component_id"] == "keboola.flow"


def test_remove_flow_schedule_deregisters_from_scheduler_service():
    client = MagicMock()
    client.list_component_configs.return_value = [
        {
            "id": "77",
            "configuration": {
                "target": {"componentId": "keboola.flow", "configurationId": "5"},
            },
        }
    ]
    scheduler = _make_scheduler_client()
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.remove_flow_schedule(alias="prod", config_id="5")
    scheduler.remove_schedule.assert_called_once_with("77")
    assert result["deleted_count"] == 1
    assert result["warnings"] == []


def test_remove_flow_schedule_tolerates_missing_service_registration():
    client = MagicMock()
    client.list_component_configs.return_value = [
        {
            "id": "77",
            "configuration": {
                "target": {"componentId": "keboola.flow", "configurationId": "5"},
            },
        }
    ]
    scheduler = _make_scheduler_client()
    scheduler.remove_schedule.side_effect = KeboolaApiError(
        message="Schedule not found",
        status_code=404,
        error_code=ErrorCode.NOT_FOUND,
        retryable=False,
    )
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.remove_flow_schedule(alias="prod", config_id="5")
    assert result["deleted_count"] == 1
    assert result["warnings"] == []


def test_remove_flow_schedule_service_failure_warns_but_deletes_config():
    client = MagicMock()
    client.list_component_configs.return_value = [
        {
            "id": "77",
            "configuration": {
                "target": {"componentId": "keboola.flow", "configurationId": "5"},
            },
        }
    ]
    scheduler = _make_scheduler_client()
    scheduler.remove_schedule.side_effect = KeboolaApiError(
        message="Access denied",
        status_code=403,
        error_code=ErrorCode.ACCESS_DENIED,
        retryable=False,
    )
    svc = _make_flow_service(client, scheduler_client=scheduler)
    result = svc.remove_flow_schedule(alias="prod", config_id="5")
    assert result["deleted_count"] == 1
    assert len(result["warnings"]) == 1
    client.delete_config.assert_called_once()


def _two_flow_schedules() -> list[dict]:
    target = {"target": {"componentId": "keboola.flow", "configurationId": "5"}}
    return [{"id": "77", "configuration": target}, {"id": "78", "configuration": target}]


def test_remove_flow_schedule_reports_a_failed_delete_next_to_a_deleted_one():
    """One of two deletes fails: the failure is in errors[], not dropped (#745)."""
    client = MagicMock()
    client.list_component_configs.return_value = _two_flow_schedules()
    client.delete_config.side_effect = [
        None,
        KeboolaApiError(message="boom", status_code=500, error_code="API_ERROR", retryable=True),
    ]
    svc = _make_flow_service(client, scheduler_client=_make_scheduler_client())
    result = svc.remove_flow_schedule(alias="prod", config_id="5")
    assert result["deleted_schedule_ids"] == ["77"]
    assert result["errors"] == [{"schedule_id": "78", "error": "boom"}]


def test_remove_flow_schedule_raises_when_every_delete_failed():
    client = MagicMock()
    client.list_component_configs.return_value = _two_flow_schedules()
    client.delete_config.side_effect = KeboolaApiError(
        message="boom", status_code=500, error_code="API_ERROR", retryable=True
    )
    svc = _make_flow_service(client, scheduler_client=_make_scheduler_client())
    with pytest.raises(KeboolaApiError) as exc_info:
        svc.remove_flow_schedule(alias="prod", config_id="5")
    assert exc_info.value.error_code == ErrorCode.SCHEDULE_DELETE_FAILED
    assert exc_info.value.message == "Failed to delete schedules: 77: boom; 78: boom"


class TestGetFlowTriggers:
    """`flow triggers` must report BOTH mechanisms, and admit what it skipped (#714)."""

    @staticmethod
    def _client(triggers: list[dict], schedules: list[dict] | None = None) -> MagicMock:
        client = MagicMock()
        client.list_component_configs.return_value = schedules or []
        client.list_triggers.return_value = triggers
        return client

    @staticmethod
    def _table_trigger(config_id: str = "500", trigger_id: str = "3") -> dict:
        """A trigger in the exact shape the Storage API's own controller documents."""
        return {
            "id": trigger_id,
            "runWithTokenId": 123,
            "component": "orchestration",
            "configurationId": config_id,
            "lastRun": "2026-08-28T05:36:00+0200",
            "creatorToken": {"id": 1, "description": "dev@keboola.com"},
            "coolDownPeriodMinutes": 720,
            "tables": [{"tableId": "out.c-bucket.TABLE"}],
        }

    def test_table_trigger_is_reported(self) -> None:
        """The whole point: a flow driven by a table trigger is no longer invisible."""
        client = self._client([self._table_trigger()])
        service = _make_flow_service(client)

        result = service.get_flow_triggers("prod", "500")

        assert len(result["table_triggers"]) == 1
        trigger = result["table_triggers"][0]
        assert trigger["trigger_id"] == "3"
        assert trigger["tables"] == ["out.c-bucket.TABLE"]
        assert trigger["cool_down_period_minutes"] == 720
        assert trigger["last_run"] == "2026-08-28T05:36:00+0200"

    def test_no_triggers_is_reported_as_not_fully_checked(self) -> None:
        """An empty result must never read as "this flow has no trigger"."""
        service = _make_flow_service(self._client([]))

        result = service.get_flow_triggers("prod", "500")

        assert result["table_triggers"] == []
        assert result["cron_schedules"] == []
        # Not an empty list -- "checked, found none" and "not covered" lead to
        # opposite conclusions about whether the flow is safe to leave alone.
        assert result["cross_project_triggers_checked"] is False

    def test_triggers_for_other_configs_are_filtered_out(self) -> None:
        """The server filter is sent but not trusted -- narrow again locally.

        The Notification Service accepts `?event=` and ignores it (#600); an
        unnarrowed response here would attribute another flow's trigger to
        this one.
        """
        client = self._client(
            [
                self._table_trigger(config_id="999", trigger_id="7"),
                self._table_trigger(config_id="500", trigger_id="3"),
            ]
        )
        service = _make_flow_service(client)

        result = service.get_flow_triggers("prod", "500")

        assert [t["trigger_id"] for t in result["table_triggers"]] == ["3"]

    def test_numeric_configuration_id_still_matches(self) -> None:
        """Trigger ids are strings in the response, flow ids numeric on some stacks."""
        trigger = self._table_trigger()
        trigger["configurationId"] = 500
        service = _make_flow_service(self._client([trigger]))

        result = service.get_flow_triggers("prod", "500")

        assert len(result["table_triggers"]) == 1

    def test_configuration_id_is_sent_to_the_api(self) -> None:
        """Send the server-side filter too -- narrowing locally is the backstop."""
        client = self._client([])
        service = _make_flow_service(client)

        service.get_flow_triggers("prod", "500")

        client.list_triggers.assert_called_once_with(configuration_id="500")

    def test_cron_schedules_are_included_alongside(self) -> None:
        """One call answers the whole question, not just the half kbagent had."""
        schedules = [
            {
                "id": "sched-1",
                "name": "Nightly",
                "configuration": {
                    "target": {"componentId": FLOW_COMPONENT_ID, "configurationId": "500"},
                    "schedule": {"cronTab": "0 6 * * *", "timezone": "UTC", "state": "enabled"},
                },
            }
        ]
        client = self._client([self._table_trigger()], schedules=schedules)
        service = _make_flow_service(client)

        result = service.get_flow_triggers("prod", "500")

        assert [c["cron_tab"] for c in result["cron_schedules"]] == ["0 6 * * *"]
        assert len(result["table_triggers"]) == 1

    def test_table_triggers_are_never_advertised_as_branch_scoped(self) -> None:
        """The Storage route is declared isAvailableInBranch: false."""
        service = _make_flow_service(self._client([self._table_trigger()]))

        result = service.get_flow_triggers("prod", "500", branch_id=42)

        assert result["table_triggers_branch_scoped"] is False
        assert result["branch_id"] == 42

    def test_missing_triggers_endpoint_degrades_to_empty(self) -> None:
        """A stack without the resource must not break the cron half."""
        client = self._client([])
        client.list_triggers.side_effect = KeboolaApiError(
            message="not found", status_code=404, error_code=ErrorCode.NOT_FOUND
        )
        service = _make_flow_service(client)

        result = service.get_flow_triggers("prod", "500")

        assert result["table_triggers"] == []

    def test_other_trigger_api_errors_propagate(self) -> None:
        """A 500 is not "no triggers" -- silently swallowing it recreates #714."""
        client = self._client([])
        client.list_triggers.side_effect = KeboolaApiError(
            message="boom", status_code=500, error_code=ErrorCode.API_ERROR
        )
        service = _make_flow_service(client)

        with pytest.raises(KeboolaApiError):
            service.get_flow_triggers("prod", "500")
