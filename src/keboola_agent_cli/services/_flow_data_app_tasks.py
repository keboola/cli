"""Normalize data app tasks before writing a flow definition."""

from __future__ import annotations

from typing import Any

from ..client import KeboolaClient
from ..errors import ErrorCode, KeboolaApiError
from ._data_app_bodies import DATA_APP_COMPONENT_ID

_CONTROL_COMPONENT_ID = "keboola.data-app-control"
_APP_ID_HINT = (
    f'Use "{_CONTROL_COMPONENT_ID}" with "configData.parameters.appId" set to '
    "the data app ID from `kbagent data-app list`."
)


def _invalid_task(message: str) -> KeboolaApiError:
    return KeboolaApiError(
        error_code=ErrorCode.INVALID_FLOW_DEFINITION,
        message=f"Flow definition is invalid: {message}",
        status_code=400,
    )


def _data_app_id(client: KeboolaClient, branch_id: int | None, task_id: Any, config_id: Any) -> str:
    if not config_id:
        raise _invalid_task(f'Data app task "{task_id}" has no "configId". {_APP_ID_HINT}')
    try:
        config = client.get_config_detail(
            DATA_APP_COMPONENT_ID, str(config_id), branch_id=branch_id
        )
    except KeboolaApiError as exc:
        if exc.status_code != 404:
            raise
        raise _invalid_task(
            f'Data app task "{task_id}" references missing data app configuration "{config_id}". '
            + _APP_ID_HINT
        ) from exc
    app_id = ((config.get("configuration") or {}).get("parameters") or {}).get("id")
    if not app_id:
        raise _invalid_task(
            f'Data app configuration "{config_id}" (task "{task_id}") has no app ID '
            f'("parameters.id"). {_APP_ID_HINT}'
        )
    return str(app_id)


def normalize_data_app_tasks(
    client: KeboolaClient, branch_id: int | None, tasks: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return normalized tasks without changing the caller's definition."""
    if not isinstance(tasks, list):
        return tasks
    normalized = []
    for entry in tasks:
        task = entry.get("task") if isinstance(entry, dict) else None
        if not isinstance(task, dict):
            normalized.append(entry)
            continue

        component_id = task.get("componentId")
        if component_id == DATA_APP_COMPONENT_ID:
            app_id = _data_app_id(client, branch_id, entry.get("id"), task.get("configId"))
            task = dict(
                task,
                componentId=_CONTROL_COMPONENT_ID,
                configData={"parameters": {"appId": app_id}},
            )
            task.pop("configId")
        elif component_id == _CONTROL_COMPONENT_ID:
            config_data = task.get("configData")
            parameters = config_data.get("parameters") if isinstance(config_data, dict) else None
            if isinstance(parameters, dict) and (app_id := parameters.get("appId")):
                task = dict(
                    task,
                    configData=dict(config_data, parameters=dict(parameters, appId=str(app_id))),
                )
            elif not task.get("configId"):
                raise _invalid_task(
                    f'Task "{entry.get("id")}" uses "{_CONTROL_COMPONENT_ID}" without '
                    f'"configData.parameters.appId". {_APP_ID_HINT}'
                )
        normalized.append(dict(entry, task=task))
    return normalized
