"""Risk class and run impact of the changes ``sync plan`` reports (#1065).

The risk class uses the permission registry's own vocabulary: a create or an
update is what a plain ``sync push`` does (``OPERATION_REGISTRY["sync.push"]``,
``write``), a delete is what only ``sync push --force`` does
(``FLAG_ESCALATIONS["sync.push --force"]``, ``destructive``). A change to a
flow or a schedule also "changes what runs".

The impact names the flows of the local tree whose tasks run a changed
config, and the schedules whose target is a changed or impacted flow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..permissions import FLAG_ESCALATIONS, OPERATION_REGISTRY
from ._sync_bindings import task_config_ref
from ._sync_models import FLOW_COMPONENT_ID, SCHEDULER_COMPONENT_ID

RISK_WRITE = OPERATION_REGISTRY["sync.push"]
RISK_DESTRUCTIVE = FLAG_ESCALATIONS["sync.push --force"]
RUNS_COMPONENTS = frozenset({FLOW_COMPONENT_ID, SCHEDULER_COMPONENT_ID})
ACTIONS = {"added": "create", "modified": "update", "deleted": "delete"}


@dataclass(frozen=True)
class RunConfig:
    """A flow or schedule of the local tree, with what it starts.

    Attributes:
        component_id: ``keboola.flow`` or ``keboola.scheduler``.
        config_id: Its ID (empty for a new config).
        name: Its name.
        path: Its config dir, relative to the branch dir.
        runs: ``(component_id, config_id)`` it starts: a flow's job tasks, a
            schedule's target.
    """

    component_id: str
    config_id: str
    name: str
    path: str
    runs: tuple[tuple[str, str], ...] = ()


@dataclass
class Impact:
    """What a set of changes does to the flows and schedules of the tree."""

    flows: list[dict[str, Any]] = field(default_factory=list)
    schedules: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"flows": self.flows, "schedules": self.schedules}


def classify(change: dict[str, Any]) -> dict[str, Any]:
    """*change* with ``action``, ``risk`` and ``changes_what_runs`` added."""
    change_type = change.get("change_type", "")
    return {
        **change,
        "action": ACTIONS.get(change_type, change_type),
        "risk": RISK_DESTRUCTIVE if change_type == "deleted" else RISK_WRITE,
        "changes_what_runs": change.get("component_id") in RUNS_COMPONENTS,
    }


def run_targets(component_id: str, configuration: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """The configs a flow (job tasks) or a schedule (its target) starts."""
    if component_id == SCHEDULER_COMPONENT_ID:
        target = configuration.get("target")
        if isinstance(target, dict) and target.get("componentId") and target.get("configurationId"):
            return ((str(target["componentId"]), str(target["configurationId"])),)
        return ()
    if component_id != FLOW_COMPONENT_ID:
        return ()
    tasks = configuration.get("tasks")
    refs = [task_config_ref(component_id, t) for t in tasks] if isinstance(tasks, list) else []
    return tuple(dict.fromkeys(ref for ref in refs if ref is not None))


def changed_ids(changes: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """``(component_id, config_id)`` of every changed config; a row change names its parent."""
    ids: set[tuple[str, str]] = set()
    for change in changes:
        config_id = (
            change.get("parent_config_id") if change.get("is_row") else change.get("config_id")
        )
        if config_id:
            ids.add((str(change.get("component_id", "")), str(config_id)))
    return ids


def _ref(config: RunConfig) -> dict[str, str]:
    return {
        "component_id": config.component_id,
        "config_id": config.config_id,
        "name": config.name,
        "path": config.path,
    }


def run_impact(changes: list[dict[str, Any]], run_configs: list[RunConfig]) -> Impact:
    """The flows that run a changed config, and the schedules that start a changed flow.

    A flow is impacted when it is changed itself or one of its job tasks runs
    a changed config; a schedule is impacted when its target is an impacted
    flow or another changed config.
    """
    changed = changed_ids(changes)
    impact = Impact()
    impacted_flows = {key for key in changed if key[0] == FLOW_COMPONENT_ID}
    for flow in run_configs:
        if flow.component_id != FLOW_COMPONENT_ID:
            continue
        hits = [f"{c}/{i}" for c, i in flow.runs if (c, i) in changed]
        if hits:
            impacted_flows.add((flow.component_id, flow.config_id))
            impact.flows.append({**_ref(flow), "runs_changed": hits})
    for schedule in run_configs:
        if schedule.component_id != SCHEDULER_COMPONENT_ID or not schedule.runs:
            continue
        target = schedule.runs[0]
        if target in impacted_flows or target in changed:
            reason = "changed" if target in changed else "runs a changed config"
            impact.schedules.append(
                {**_ref(schedule), "target": f"{target[0]}/{target[1]}", "target_is": reason}
            )
    return impact
