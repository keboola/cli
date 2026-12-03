"""Which configs drifted and which of their versions are drift (``sync drift``, #1065).

Pure functions over a ``sync diff`` result and a configuration's version
history; no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ._drift_model import DriftChange, parse_time, split_key

# Change descriptions of the versions the code-first workflows write (`sync ci-init`
# templates, sync/ci_templates.py, #1067): the apply workflow sends
# `PR #N <sha> by <login>: <title>` (`sync push --change-description`, #1069) and the
# manual deletions workflow `deletions approved by <actor> in run <url>`. Such a
# version came from git, so it is not drift. Both workflows commit back, so the
# last-commit cutoff is the primary rule; the prefixes catch what it misses.
APPLY_DESCRIPTION = re.compile(r"^PR #\d+\b")
DELETIONS_DESCRIPTION_PREFIX = "deletions approved by "

# Change types that mean the base branch tree itself differs from its baseline.
_LOCAL_CHANGES = frozenset({"modified", "added", "deleted", "conflict"})


def git_originated(description: Any) -> bool:
    """True for a change description a code-first workflow writes (not drift)."""
    text = str(description or "").lstrip()
    return bool(APPLY_DESCRIPTION.match(text)) or text.startswith(DELETIONS_DESCRIPTION_PREFIX)


@dataclass
class DriftedConfig:
    """A config that differs in production: ``kind``, its name and its directory."""

    kind: str
    name: str = ""
    path: str = ""


@dataclass
class DriftedConfigs:
    """Drifted configs by key, and the keys that changed on both sides."""

    drifted: dict[str, DriftedConfig] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)


def _key(change: dict[str, Any]) -> str:
    component_id = str(change.get("component_id") or "")
    config_id = str(
        (change.get("parent_config_id") if change.get("is_row") else change.get("config_id")) or ""
    )
    return f"{component_id}/{config_id}" if component_id and config_id else ""


def drifted_configs(diff: dict[str, Any]) -> DriftedConfigs:
    """Drifted configs of a ``sync diff`` result.

    ``remote_modified`` / ``remote_deleted`` configs and rows (a row counts on
    its config), ``remote_only`` configs (``remote_added``) and remote-only rows
    are drift. A config that ALSO differs locally (the config or any of its
    rows: a merged PR not applied yet) is a conflict: a Drift PR writes the
    whole config, so it would carry production over those git edits.
    """
    result = DriftedConfigs()
    local: set[str] = set()
    for change in diff.get("changes") or []:
        key = _key(change)
        if not key:
            continue
        change_type = change.get("change_type")
        if change_type in _LOCAL_CHANGES:
            local.add(key)
            if change_type == "conflict":
                result.drifted.setdefault(key, DriftedConfig(kind="remote_modified"))
            continue
        if change_type not in ("remote_modified", "remote_deleted"):
            continue
        info = result.drifted.setdefault(key, DriftedConfig(kind="remote_modified"))
        if not change.get("is_row"):
            info.kind = str(change_type)
            info.name = str(change.get("config_name") or "")
            info.path = str(change.get("path") or "")
    for item in diff.get("remote_only") or []:
        key = f"{item.get('component_id')}/{item.get('config_id')}"
        result.drifted.setdefault(
            key, DriftedConfig(kind="remote_added", name=str(item.get("config_name") or ""))
        )
    for item in diff.get("remote_only_rows") or []:
        key = f"{item.get('component_id')}/{item.get('parent_config_id')}"
        result.drifted.setdefault(key, DriftedConfig(kind="remote_modified"))
    result.conflicts = [k for k in result.drifted if k in local]
    for key in result.conflicts:
        del result.drifted[key]
    return result


@dataclass
class VersionPick:
    """The versions of one config that are drift.

    Attributes:
        picked: Drift versions, newest first.
        git_only: The history was read and every newer version came from git:
            not drift (distinct from an unreadable history).
        newest: The newest version number (None for an empty history).
    """

    picked: list[dict[str, Any]] = field(default_factory=list)
    git_only: bool = False
    newest: int | None = None


def as_int(value: Any) -> int | None:
    """``value`` when it is a real int (not a bool), else None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def pick_versions(
    history: list[dict[str, Any]], recorded: int | None, since: datetime | None
) -> VersionPick:
    """Versions newer than the open PR's ``recorded`` one, else than git's last commit ``since``.

    With neither cutoff only the newest version is considered. Versions a
    code-first workflow wrote are never drift.
    """
    candidates: list[dict[str, Any]] = []
    for version in history:
        number = as_int(version.get("version"))
        if recorded is not None:
            if number is None or number <= recorded:
                continue
        elif since is not None:
            created = parse_time(version.get("created"))
            if created is None or created <= since:
                continue
        elif candidates:
            break
        candidates.append(version)
    picked = [v for v in candidates if not git_originated(v.get("changeDescription"))]
    return VersionPick(
        picked=picked,
        git_only=bool(candidates) and not picked,
        newest=as_int(history[0].get("version")) if history else None,
    )


def make_change(key: str, info: DriftedConfig, version: dict[str, Any]) -> DriftChange:
    """A :class:`DriftChange` from one version dict (empty: no history)."""
    ref = split_key(key)
    token = version.get("creatorToken")
    author = token.get("description") if isinstance(token, dict) else ""
    return DriftChange(
        component_id=ref.component_id,
        config_id=ref.config_id,
        kind=info.kind,
        config_name=str(version.get("name") or info.name or ""),
        version=as_int(version.get("version")),
        author=str(author or ""),
        time=parse_time(version.get("created")),
        change_description=str(version.get("changeDescription") or ""),
    )
