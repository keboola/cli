"""Normalize data app tasks before writing a flow definition."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..client import KeboolaClient
from ..errors import ErrorCode, KeboolaApiError
from ._data_app_bodies import DATA_APP_COMPONENT_ID
from ._flow_config_check import FLOW_COMPONENT_ID

DATA_APP_CONTROL_COMPONENT_ID = "keboola.data-app-control"
_APP_ID_HINT = (
    f'Use "{DATA_APP_CONTROL_COMPONENT_ID}" with "configData.parameters.appId" set to '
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


@dataclass(frozen=True)
class DataAppTaskRewrite:
    task_id: Any
    config_id: Any
    app_id: str

    @property
    def warning(self) -> str:
        return (
            f"Task '{self.task_id}': rewrote {DATA_APP_COMPONENT_ID} (configId {self.config_id}) "
            f"to {DATA_APP_CONTROL_COMPONENT_ID} (appId {self.app_id})"
        )


@dataclass
class DataAppTaskNormalization:
    tasks: list[dict[str, Any]]
    rewrites: list[DataAppTaskRewrite] = field(default_factory=list)


def normalize_data_app_tasks(
    client: KeboolaClient, branch_id: int | None, tasks: list[dict[str, Any]]
) -> DataAppTaskNormalization:
    """Return normalized tasks without changing the caller's definition."""
    if not isinstance(tasks, list):
        return DataAppTaskNormalization(tasks)
    result = DataAppTaskNormalization([])
    for entry in tasks:
        task = entry.get("task") if isinstance(entry, dict) else None
        if not isinstance(task, dict):
            result.tasks.append(entry)
            continue

        component_id = task.get("componentId")
        if component_id == DATA_APP_COMPONENT_ID:
            task_id, config_id = entry.get("id"), task.get("configId")
            app_id = _data_app_id(client, branch_id, task_id, config_id)
            task = dict(
                task,
                componentId=DATA_APP_CONTROL_COMPONENT_ID,
                configData={"parameters": {"appId": app_id}},
            )
            task.pop("configId")
            result.rewrites.append(DataAppTaskRewrite(task_id, config_id, app_id))
        elif component_id == DATA_APP_CONTROL_COMPONENT_ID:
            config_data = task.get("configData")
            parameters = config_data.get("parameters") if isinstance(config_data, dict) else None
            if isinstance(parameters, dict) and (app_id := parameters.get("appId")):
                task = dict(
                    task,
                    configData=dict(config_data, parameters=dict(parameters, appId=str(app_id))),
                )
            elif not task.get("configId"):
                raise _invalid_task(
                    f'Task "{entry.get("id")}" uses "{DATA_APP_CONTROL_COMPONENT_ID}" without '
                    f'"configData.parameters.appId". {_APP_ID_HINT}'
                )
        result.tasks.append(dict(entry, task=task))
    return result


def normalize_flow_config(
    component_id: str,
    client: KeboolaClient,
    branch_id: int | None,
    configuration: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    if component_id != FLOW_COMPONENT_ID or "tasks" not in configuration:
        return configuration
    normalized = normalize_data_app_tasks(client, branch_id, configuration["tasks"])
    warnings.extend(rewrite.warning for rewrite in normalized.rewrites)
    return dict(configuration, tasks=normalized.tasks)
