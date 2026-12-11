"""A new schedule for a flow that already has one (#1065).

A code-first PR can add a ``keboola.scheduler`` config for a flow whose
existing schedule the tree does not track (its Drift PR was not merged yet).
Push then creates a second schedule and the flow runs twice. ``sync plan``
and ``sync validate`` read the project's scheduler configs once and name the
existing schedule.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..errors import ErrorCode, KeboolaApiError
from ._sync_models import SCHEDULER_COMPONENT_ID

DUPLICATE_SCHEDULE_CODE = ErrorCode.DUPLICATE_SCHEDULE.value


@dataclass(frozen=True)
class NewSchedule:
    """A schedule the tree would create.

    Attributes:
        config_id: Its placeholder id, if the file records one (else empty).
        path: Its config dir, relative to the branch dir.
        name: Its name.
        target: ``(componentId, configurationId)`` it starts.
    """

    config_id: str
    path: str
    name: str
    target: tuple[str, str]


def _body(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def schedules_by_target(
    client: Any, branch_id: int | None
) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The project's schedules (one listing), keyed by the config each one starts.

    Raises:
        KeboolaApiError: the listing failed (the caller reports it, not a crash).
    """
    try:
        listed = client.list_component_configs(SCHEDULER_COMPONENT_ID, branch_id=branch_id)
    except KeboolaApiError as exc:
        if exc.status_code == 404:  # no scheduler config in the project at all
            return {}
        raise
    found: dict[tuple[str, str], list[dict[str, str]]] = {}
    for cfg in listed:
        target = _body(cfg.get("configuration")).get("target")
        if not isinstance(target, dict):
            continue
        key = (str(target.get("componentId") or ""), str(target.get("configurationId") or ""))
        if all(key):
            found.setdefault(key, []).append(
                {"id": str(cfg.get("id", "")), "name": str(cfg.get("name", ""))}
            )
    return found


def second_schedules(
    new: list[NewSchedule], existing: dict[tuple[str, str], list[dict[str, str]]]
) -> list[dict[str, Any]]:
    """One finding per new schedule whose target already has a schedule in the project."""
    findings: list[dict[str, Any]] = []
    for schedule in new:
        others = [s for s in existing.get(schedule.target, []) if s["id"] != schedule.config_id]
        if not others:
            continue
        target = f"{schedule.target[0]}/{schedule.target[1]}"
        names = ", ".join(f"{s['name'] or s['id']} ({s['id']})" for s in others)
        findings.append(
            {
                "code": DUPLICATE_SCHEDULE_CODE,
                "component_id": SCHEDULER_COMPONENT_ID,
                "config_id": schedule.config_id,
                "path": schedule.path,
                "target": target,
                "existing_schedule_ids": [s["id"] for s in others],
                "message": (
                    f"{schedule.path} creates a second schedule for {target} "
                    f"(existing: {names}); the flow would be started by both. Pull the "
                    "existing schedule into the tree and edit it instead, or delete it."
                ),
            }
        )
    return findings
