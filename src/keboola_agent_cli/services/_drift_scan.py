"""Which configs drifted and which of their versions are drift (``sync drift``, #1065).

Pure functions over a ``sync diff`` result and a configuration's version
history; no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ._drift_model import DriftChange, parse_time, split_key

if TYPE_CHECKING:
    from ._sync_apply_record import AppliedVersions

# Change descriptions of the versions the PR-mode workflows write (`sync ci-init`
# templates, sync/ci_templates.py, #1067): the apply workflow sends
# `PR #N <sha> by <login>: <title>` (`sync push --change-description`, #1069) and the
# manual deletions workflow `deletions started by <actor> in run <url>`. Such a
# version came from git, so it is not drift. Both workflows commit back, so the
# last-commit cutoff is the primary rule; the prefixes catch what it misses.
# An apply that includes several merged PRs writes `PRs #41, #42 <sha> by ...` (W14).
APPLY_DESCRIPTION = re.compile(r"^PRs? #\d+\b")
DELETIONS_DESCRIPTION_PREFIX = "deletions started by "
# `sync reconcile` writes these (``_drift_reconcile.reconcile_note``): a rejected
# Drift PR puts the base branch back, which is git's state, not drift.
RECONCILE_DESCRIPTION = "kbagent sync reconcile"
DRIFT_REJECTED_PREFIX = "Drift rejected: "

# Change types that mean the base branch tree itself differs from its baseline.
_LOCAL_CHANGES = frozenset({"modified", "added", "deleted", "conflict"})


def git_originated(description: Any, legacy: bool = True, *, trust_reconcile: bool = True) -> bool:
    """True for a change description a PR-mode workflow writes (not drift).

    With *legacy* off (a tree with apply receipts, W14) the apply form
    ``PR #N ...`` no longer counts: anyone can type it in the UI, and the
    receipts name the versions an apply wrote (:func:`pick_versions`).
    """
    text = str(description or "").lstrip()
    if legacy and APPLY_DESCRIPTION.match(text):
        return True
    if trust_reconcile and text.startswith((DRIFT_REJECTED_PREFIX, RECONCILE_DESCRIPTION)):
        return True
    return text.startswith((DELETIONS_DESCRIPTION_PREFIX, "deletions approved by "))


@dataclass
class DriftedConfig:
    """A config that differs in production: ``kind``, its name and its directory."""

    kind: str
    name: str = ""
    path: str = ""
    version_only: bool = False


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
    for key, advance in (diff.get("version_advances") or {}).items():
        result.drifted.setdefault(
            key, DriftedConfig(kind="remote_modified", path=advance["path"], version_only=True)
        )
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
    history: list[dict[str, Any]],
    recorded: int | None,
    since: datetime | None,
    applied: AppliedVersions | None = None,
    key: str = "",
    rejected: set[int] | None = None,
) -> VersionPick:
    """Versions newer than the open PR's ``recorded`` one, else than git's last commit ``since``.

    With neither cutoff only the newest version is considered. Versions a
    PR-mode workflow wrote are never drift: with apply receipts
    (*applied* active) exactly the ``(key, version)`` pairs they record (NB-7),
    without them the legacy ``PR #N`` change description.
    With a manifest version, only verified rejections in *rejected* count.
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
    legacy = applied is None or not applied.active

    def from_git(version: dict[str, Any]) -> bool:
        if applied is not None and applied.holds(key, version.get("version")):
            return True
        if rejected is not None and as_int(version.get("version")) in rejected:
            return True
        return git_originated(
            version.get("changeDescription"), legacy, trust_reconcile=rejected is None
        )

    picked = [v for v in candidates if not from_git(v)]
    return VersionPick(
        picked=picked,
        git_only=bool(candidates) and not picked,
        newest=as_int(history[0].get("version")) if history else None,
    )


def deleted_version(
    client: Any,
    component_id: str,
    config_id: str,
    branch_id: int,
    trash: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """The newest version of a config deleted in Keboola (author, time, description).

    The version history first; when it answers nothing for a trashed config,
    the trash listing (one call per component, cached in ``trash``), whose
    ``currentVersion`` is the version that deleted it. ``{}`` only when both
    are unreadable.
    """
    from ..errors import KeboolaApiError

    try:
        history = client.list_config_versions(component_id, config_id, branch_id=branch_id, limit=1)
    except KeboolaApiError:
        history = []
    if isinstance(history, list) and history and isinstance(history[0], dict):
        return history[0]
    if component_id not in trash:
        try:
            listed = client.list_deleted_configs(component_id, branch_id=branch_id)
        except KeboolaApiError:
            listed = []
        trash[component_id] = [c for c in listed or [] if isinstance(c, dict)]
    for cfg in trash[component_id]:
        if str(cfg.get("id")) != config_id:
            continue
        raw = cfg.get("currentVersion")
        current: dict[str, Any] = raw if isinstance(raw, dict) else {}
        version = {
            k: cfg.get(k)
            for k in ("version", "created", "creatorToken", "changeDescription", "name")
        }
        version.update({k: v for k, v in current.items() if v})
        return version
    return {}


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
