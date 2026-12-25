"""Owners in the ``sync plan`` output (#1065, W25).

A separate module so the plan renderer only gains one call per format. Owner
names and GitHub handles come from ``OWNERS.yml`` in the pull request, so the
Markdown goes through the plan's own escaping: a handle is shown, never a
mention (no team is pinged by the plan comment).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def _owner_text(owner: dict[str, Any] | None) -> str:
    if not owner:
        return "no owner"
    service = f" / {owner['service']}" if owner.get("service") else ""
    return f"{owner['team']}{service}"


def ownership_lines(result: dict[str, Any], label: Callable[[dict[str, Any]], str]) -> list[str]:
    """Plain lines: owner per change, then the cross-team impact. Empty when not checked."""
    ownership = result.get("ownership") or {}
    if not ownership.get("checked"):
        return []
    lines = [f"{label(c)}: {_owner_text(c.get('owner'))}" for c in result.get("changes", [])]
    for cross in ownership.get("cross_team", []):
        flow_team = cross.get("flow_team") or "no owner"
        lines.append(
            f"cross-team: flow {cross['flow']} ({flow_team}) runs {cross['config']} "
            f"({cross['config_team']})"
        )
    return lines


def print_ownership(
    out: Any, result: dict[str, Any], label: Callable[[dict[str, Any]], str]
) -> None:
    """The ``Owners`` block of the text plan."""
    lines = ownership_lines(result, label)
    if not lines:
        return
    out.print("\nOwners (OWNERS.yml):", markup=False)
    for line in lines:
        out.print(f"  {line}", markup=False)


def ownership_markdown(
    result: dict[str, Any],
    label: Callable[[dict[str, Any]], str],
    cell: Callable[[Any], str],
    code: Callable[[Any], str],
    *,
    section: str = "owners",
) -> list[str]:
    """The ``#### Owners`` section of the plan comment (empty without an owners file)."""
    ownership = result.get("ownership") or {}
    if not ownership.get("checked"):
        return []
    changes = result.get("changes", [])
    cross = ownership.get("cross_team", []) if section != "owners" else []
    if section == "impact" or (section == "owners" and not any(c.get("owner") for c in changes)):
        changes = []
    if not changes and not cross:
        return []  # no heading over nothing (#1065)
    lines = ["#### Owners", ""] if changes else []
    for change in changes:
        owner = change.get("owner")
        handles = " ".join(owner.get("github") or []) if owner else ""
        reviewers = f" (reviewers: {cell(handles)})" if handles else ""
        lines.append(f"- {code(label(change))}: {cell(_owner_text(owner))}{reviewers}")
    if cross:
        lines += ["", "**Cross-team impact:** a flow of one team runs a changed config of another."]
        for item in cross:
            lines.append(
                f"- flow {code(item['flow'])} ({cell(item.get('flow_team') or 'no owner')}) "
                f"runs {code(item['config'])} ({cell(item['config_team'])})"
            )
    lines.append("")
    return lines
