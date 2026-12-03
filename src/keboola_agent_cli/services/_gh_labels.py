"""GitHub labels kbagent puts on its pull requests and issues (#1065, W21).

Every kbagent pull request is labelled for leadership visibility:

- ``kbagent-change`` (a change PR) or ``kbagent-drift`` (a Drift PR; set by
  ``sync drift``, never by the labelling here);
- ``risk:write`` / ``risk:destructive`` from the plan (a delete, also one
  that a plain push holds back, is destructive);
- ``area:<component type>`` per component type touched (``extractor``,
  ``writer``, ``transformation``, ``application``, ``other``).

``risk:*`` and ``area:*`` are kbagent's namespaces: a re-label removes
those that no longer apply. Labels are created on first use; two runs that
create the same label at once both succeed (``already exists`` is success),
and an existing label's color and description are left as the repository
set them.

Every call goes through a ``gh`` runner (``args`` without the leading
``gh``) that raises :class:`KeboolaApiError` on failure, so the change
service and the GitHub service share this code.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ..errors import KeboolaApiError
from ..sync.config_format import COMPONENT_TYPE_MAP

GhRun = Callable[[list[str]], str]

CHANGE_LABEL = "kbagent-change"
DIGEST_LABEL = "kbagent-digest"
RISK_PREFIX = "risk:"
AREA_PREFIX = "area:"
RISK_WRITE = "risk:write"
RISK_DESTRUCTIVE = "risk:destructive"
AREAS = frozenset(COMPONENT_TYPE_MAP.values())


@dataclass(frozen=True)
class LabelSpec:
    """Color and description a label is created with."""

    color: str
    description: str


_SPECS = {
    CHANGE_LABEL: LabelSpec("0e8a16", "Code-first change to Keboola (kbagent change)"),
    DIGEST_LABEL: LabelSpec("5319e7", "kbagent weekly digest"),
    RISK_WRITE: LabelSpec("fbca04", "Merging writes to Keboola (create or update)"),
    RISK_DESTRUCTIVE: LabelSpec("b60205", "Merging deletes in Keboola (needs sync push --force)"),
}
_AREA_SPEC = LabelSpec("c5def5", "Component type this PR changes")


def spec_for(name: str) -> LabelSpec:
    """The spec a label is created with; ``area:*`` share one."""
    return _SPECS.get(name, _AREA_SPEC)


def ensure_label(run: GhRun, name: str) -> None:
    """Create ``name`` unless it exists; a concurrent create by another run is success."""
    spec = spec_for(name)
    try:
        run(["label", "create", name, "--color", spec.color, "--description", spec.description])
    except KeboolaApiError as exc:
        text = f"{exc.message} {(exc.details or {}).get('stderr', '')}".lower()
        if "already exists" not in text:
            raise


def area_of(path: str) -> str | None:
    """The component type of a tree-relative config path (``extractor/...``), if known."""
    head = path.strip("/").split("/", 1)[0]
    return head if head in AREAS else None


def areas(paths: Iterable[str]) -> set[str]:
    """``area:<type>`` labels for tree-relative config paths."""
    return {f"{AREA_PREFIX}{a}" for a in (area_of(p) for p in paths) if a}


def risk_label(plan: dict[str, Any]) -> str | None:
    """``risk:destructive`` when the plan deletes (also held back), ``risk:write`` when it writes."""
    changes = plan.get("changes", [])
    deletes = plan.get("skipped_deletions", [])
    if deletes or any(c.get("risk") == "destructive" for c in changes):
        return RISK_DESTRUCTIVE
    if changes or plan.get("refused_creates"):
        return RISK_WRITE
    return None


@dataclass(frozen=True)
class LabelUpdate:
    """What a re-label adds and removes."""

    add: list[str]
    remove: list[str]


def label_update(current: Iterable[str], wanted: Iterable[str]) -> LabelUpdate:
    """Add what is wanted and missing; remove kbagent's ``risk:`` / ``area:`` labels not wanted."""
    have, want = set(current), set(wanted)
    stale = {name for name in have - want if name.startswith((RISK_PREFIX, AREA_PREFIX))}
    return LabelUpdate(add=sorted(want - have), remove=sorted(stale))


def apply_labels(run: GhRun, number: int, update: LabelUpdate) -> None:
    """Create the added labels, then one ``gh pr edit`` adding and removing."""
    if not update.add and not update.remove:
        return
    for name in update.add:
        ensure_label(run, name)
    args = ["pr", "edit", str(number)]
    if update.add:
        args += ["--add-label", ",".join(update.add)]
    if update.remove:
        args += ["--remove-label", ",".join(update.remove)]
    run(args)
