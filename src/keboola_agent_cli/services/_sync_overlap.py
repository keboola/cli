"""Overlap checks of a code-first change (#1065, W15): ``sync plan`` and ``sync validate``.

Two errors stop a pull request before review, in a code-first tree only
(``gitops: true``; any other tree sees no change):

- ``OVERLAPS_OPEN_DRIFT``: a config the change touches is also held by an
  open Drift PR of the same project and sync directory. Merging both would
  write one config twice, so the Drift PR is merged or resolved first. Read
  with ``gh``; when ``gh`` or git is unavailable (or ``--offline``) the check is
  a ``skipped_checks`` note, never a silent pass. The pull request being
  checked is never compared with itself (``GITHUB_HEAD_REF`` in CI, else the
  checked-out branch).
- ``REMOTE_CHANGED_SINCE_BASE``: a touched config changed in Keboola since the
  tree's baseline (a concurrent UI edit), i.e. the diff calls it a
  ``conflict`` (or it was deleted in Keboola). A Drift PR brings that change.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.manifest import Manifest
from ._drift_github import GitHub
from ._drift_model import DriftScope
from ._drift_reconcile import repo_context

Runner = Callable[..., subprocess.CompletedProcess]

CHECK_DRIFT_OVERLAP = "drift_overlap"
CHECK_REMOTE_CHANGED = "remote_changed_since_base"
# Diff change types that mean "changed in Keboola" for a config the change touches.
_REMOTE_SIDE = ("conflict", "remote_deleted", "remote_modified")


@dataclass
class OverlapFindings:
    """``errors[]`` entries and ``skipped_checks[]`` notes of the overlap checks."""

    errors: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def config_key(change: dict[str, Any]) -> str:
    """``component_id/config_id`` of a diff change; a row counts on its config. '' for a new one."""
    component_id = str(change.get("component_id") or "")
    config_id = str(
        (change.get("parent_config_id") if change.get("is_row") else change.get("config_id")) or ""
    )
    return f"{component_id}/{config_id}" if component_id and config_id else ""


def remote_changed(
    diff_changes: list[dict[str, Any]], touched: dict[str, str]
) -> list[dict[str, Any]]:
    """A ``REMOTE_CHANGED_SINCE_BASE`` error per touched config Keboola changed since the baseline."""
    errors: dict[str, dict[str, Any]] = {}
    for change in diff_changes:
        key = config_key(change)
        if key not in touched or key in errors or change.get("change_type") not in _REMOTE_SIDE:
            continue
        component_id, _, config_id = key.partition("/")
        errors[key] = {
            "check": CHECK_REMOTE_CHANGED,
            "code": ErrorCode.REMOTE_CHANGED_SINCE_BASE.value,
            "component_id": component_id,
            "config_id": config_id,
            "path": touched[key],
            "message": (
                f"{key} changed in Keboola since this branch's baseline (an edit made outside "
                "git). Merge the Drift PR that brings it (or `kbagent sync pull` on the base "
                "branch), update this branch, then change it again."
            ),
        }
    return list(errors.values())


def drift_overlaps(
    project_root: Path,
    manifest: Manifest,
    touched: dict[str, str],
    runner: Runner = subprocess.run,
) -> OverlapFindings:
    """An ``OVERLAPS_OPEN_DRIFT`` error per touched config an open Drift PR holds."""
    found = OverlapFindings()
    if not touched:
        return found
    gh = GitHub(project_root, runner)
    base = manifest.git_branching.default_branch or "main"
    try:
        repo = repo_context(gh, project_root, base)
        prs = gh.open_drift_prs()
    except (ConfigError, KeboolaApiError) as exc:
        reason = getattr(exc, "message", None) or str(exc)
        found.skipped.append(
            {"check": CHECK_DRIFT_OVERLAP, "reason": f"open Drift PRs were not read: {reason}"}
        )
        return found
    scope = DriftScope(manifest.project.id, repo.directory)
    own = os.environ.get("GITHUB_HEAD_REF") or (
        gh.current_branch() if gh.ok(["git", "rev-parse", "HEAD"]) else ""
    )
    for pr in prs:
        if pr.block is None or pr.block.scope != scope or (own and pr.branch == own):
            continue
        for key in pr.block.configs:
            if key not in touched:
                continue
            component_id, _, config_id = key.partition("/")
            found.errors.append(
                {
                    "check": CHECK_DRIFT_OVERLAP,
                    "code": ErrorCode.OVERLAPS_OPEN_DRIFT.value,
                    "component_id": component_id,
                    "config_id": config_id,
                    "path": touched[key],
                    "drift_pr": pr.number,
                    "drift_pr_url": pr.url,
                    "message": (
                        f"{key} is also in open Drift PR #{pr.number} (a change made in "
                        "Keboola). Merge or resolve that Drift PR first, update this branch, "
                        "then change the config again."
                    ),
                }
            )
    return found


def offline_notes(reason: str) -> list[dict[str, str]]:
    """The two checks as ``skipped_checks`` notes (``--offline`` or no project)."""
    return [
        {"check": CHECK_DRIFT_OVERLAP, "reason": reason},
        {"check": CHECK_REMOTE_CHANGED, "reason": reason},
    ]
