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
from ._sync_models import FLOW_COMPONENT_ID, SCHEDULER_COMPONENT_ID

RISK_WRITE = OPERATION_REGISTRY["sync.push"]
RISK_DESTRUCTIVE = FLAG_ESCALATIONS["sync.push --force"]
RUNS_COMPONENTS = frozenset({FLOW_COMPONENT_ID, SCHEDULER_COMPONENT_ID})
IMPACT_SCOPE = "local_tree"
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
        # The impact is read from the flows and schedules of the local tree
        # only: a flow or schedule that exists only in Keboola is not seen.
        return {"scope": IMPACT_SCOPE, "flows": self.flows, "schedules": self.schedules}


def classify(change: dict[str, Any]) -> dict[str, Any]:
    """*change* with ``action``, ``risk`` and ``changes_what_runs`` added."""
    change_type = change.get("change_type", "")
    return {
        **change,
        # A create push adopts by a pending id (`sync recover`, #926) is "adopt".
        "action": "adopt"
        if change_type == "added" and change.get("pending_create_id")
        else ACTIONS.get(change_type, change_type),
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
    refs = [flow_task_target(t) for t in tasks] if isinstance(tasks, list) else []
    return tuple(dict.fromkeys(ref for ref in refs if ref is not None))


def flow_task_target(task_entry: Any) -> tuple[str, str] | None:
    """The ``(componentId, configId)`` a keboola.flow task runs, or None.

    A flow task runs a config when its ``task`` has a ``componentId`` and a
    ``configId`` and its ``type`` is ``job`` -- or missing: flows the UI
    saves leave ``type`` out of job tasks (a live project had 90 of its 102
    job tasks without it). ``notification`` and ``variable`` tasks run nothing.
    """
    task = task_entry.get("task") if isinstance(task_entry, dict) else None
    if not isinstance(task, dict) or task.get("type") not in (None, "", "job"):
        return None
    component, config_id = task.get("componentId"), task.get("configId")
    if not isinstance(component, str) or not component or config_id in (None, ""):
        return None
    return component, str(config_id)


def changed_ids(changes: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """``(component_id, config_id)`` of every changed config; a row change names its parent."""
    ids: set[tuple[str, str]] = set()
    for change in changes:
        if change.get("is_row"):
            config_id = change.get("parent_config_id")
        else:
            # A new config is named by its placeholder (`_keboola.config_id`).
            config_id = change.get("config_id") or change.get("placeholder_id")
        if config_id:
            ids.add((str(change.get("component_id", "")), str(config_id)))
    return ids


def _ref(config: RunConfig) -> dict[str, str]:
    """A flow or schedule of the impact; ``label`` names a new one (no id yet) by its path."""
    return {
        "label": f"{config.component_id}/{config.config_id or config.path}",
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
    flows = [f for f in run_configs if f.component_id == FLOW_COMPONENT_ID]
    reported: dict[tuple[str, str], dict[str, Any]] = {}
    # A flow can run another flow: repeat until no new flow is impacted, so a
    # parent of an impacted flow is impacted too. Each round adds a flow or
    # stops, so it ends after at most len(flows) rounds (cycles included).
    grew = True
    while grew:
        grew = False
        for flow in flows:
            hits = [f"{c}/{i}" for c, i in flow.runs if (c, i) in changed | impacted_flows]
            key = (flow.component_id, flow.config_id)
            if hits and key not in reported:
                reported[key] = {**_ref(flow), "runs_changed": hits}
                grew = grew or key not in impacted_flows
                impacted_flows.add(key)
            elif hits:
                reported[key]["runs_changed"] = hits
    impact.flows = list(reported.values())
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
