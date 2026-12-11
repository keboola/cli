"""The flows ``sync preview --run-flows`` must not run: they can act on a production app (#1065).

A ``keboola.data-app-control`` task names its data app by app ID. A push into
a dev branch remaps configuration IDs, not that ID, so the task keeps the
PRODUCTION app ID in the dev branch, and running the flow there would act on
the production app. A preview therefore never runs a flow with such a
task, directly or through the flows it runs. The push is not affected.

The answer comes from the local tree only. What the tree does not show (a
sub-flow it does not hold, a file that cannot be read) holds the flow too.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..constants import CONFIG_FILENAME
from ._data_app_bodies import DATA_APP_COMPONENT_ID
from ._flow_data_app_tasks import DATA_APP_CONTROL_COMPONENT_ID
from ._sync_local_files import load_config_yaml
from ._sync_models import FLOW_COMPONENT_ID, ORCHESTRATOR_COMPONENT_ID
from ._sync_tree import TreeConfig

_FLOWS = frozenset({FLOW_COMPONENT_ID, ORCHESTRATOR_COMPONENT_ID})
_DATA_APPS = frozenset({DATA_APP_COMPONENT_ID, DATA_APP_CONTROL_COMPONENT_ID})


def flow_hold_reason(config_dir: Path, configs: Iterable[TreeConfig]) -> str | None:
    """Why a preview must not run the flow in *config_dir*, or ``None`` when it may.

    Args:
        config_dir: The flow's config dir.
        configs: Every config of the same tree, to follow the flows it runs.
    """
    flows: dict[tuple[str, str], list[Path]] = {}
    for config in configs:
        if config.component_id in _FLOWS and config.config_id:
            flows.setdefault((config.component_id, config.config_id), []).append(config.config_dir)
    queue, seen = [config_dir], {config_dir}
    while queue:
        tasks = _enabled_tasks(queue.pop())
        if tasks is None:
            return (
                "the tasks of this flow, or of a flow it runs, cannot be read, so the preview "
                "cannot rule out a data app task, which would act on the production app"
            )
        for task in tasks:
            component_id = str(task.get("componentId") or "")
            if component_id in _DATA_APPS:
                return (
                    f"this flow, or a flow it runs, has a {component_id} task: it keeps the "
                    "production app ID in a dev branch, so the preview would act on the "
                    "production app"
                )
            if component_id not in _FLOWS:
                continue
            found = flows.get((component_id, str(task.get("configId") or "")))
            if not found:
                return (
                    f"this flow, or a flow it runs, runs {component_id}/"
                    f"{task.get('configId') or '(no configId)'}, which the tree does not hold, so "
                    "the preview cannot rule out a data app task, which would act on the "
                    "production app"
                )
            queue += [path for path in found if path not in seen]
            seen.update(found)
    return None


def _enabled_tasks(config_dir: Path) -> list[dict[str, Any]] | None:
    """The ``task`` of each enabled task of a flow; ``None`` when the file shows no task list."""
    data = load_config_yaml(config_dir / CONFIG_FILENAME).data
    body = data.get("_configuration_extra", {}) if data is not None else None
    tasks = body.get("tasks", []) if isinstance(body, dict) else None
    if not isinstance(tasks, list):
        return None
    return [
        entry["task"]
        for entry in tasks
        if isinstance(entry, dict)
        and entry.get("enabled", True) is not False
        and isinstance(entry.get("task"), dict)
    ]
