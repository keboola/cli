"""Overlap checks of a PR-mode change (#1065, W15): ``sync plan`` and ``sync validate``.

Two errors stop a pull request before review, in a PR-mode tree only
(``prMode: true``; any other tree sees no change):

- ``OVERLAPS_OPEN_DRIFT``: a config the change touches is also held by an
  open Drift PR of the same project and sync directory. Merging both would
  write one config twice, so the Drift PR is merged or resolved first. Read
  with ``gh`` (every page, NB-3). When ``gh`` or git is unavailable the check
  FAILS in GitHub Actions (``GITHUB_ACTIONS=true``: a required check must not
  pass because its token is misconfigured, NB-4) and is a ``skipped_checks``
  note locally and with ``--offline``. The pull request being checked is
  skipped by its number (``GITHUB_REF`` ``refs/pull/<N>/...``, else the event
  file), locally by the checked-out branch; a cross-repository PR is never a
  Drift PR (NB-5).
- ``REMOTE_CHANGED_SINCE_BASE``: a touched config changed in Keboola since the
  tree's baseline (a concurrent UI edit), i.e. the diff calls it a
  ``conflict`` (or it was deleted in Keboola). The message names the config
  and the ways out: a Drift PR, or for a merged change the apply held back,
  ``sync reconcile`` (git wins) or a revert (Keboola wins).

Touched means: changed by the checked-out branch, i.e. files that differ from
the merge base of HEAD and ``origin/<base>`` (else ``<base>``), committed or not
(:func:`branch_touched`, #1065 b5 D2). A merged change the apply held back on
the base branch differs from the baseline on every branch made from it, and
used to block every other change. When git cannot tell (no repository, no base
ref in a shallow checkout) every config that differs from the baseline counts,
as before: a check must not pass because it could not look.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync import git_change
from ..sync.manifest import Manifest
from ._drift_github import GitHub
from ._drift_model import DriftScope
from ._drift_reconcile import repo_context
from ._sync_unapplied import conflict_way_out

Runner = Callable[..., subprocess.CompletedProcess]

CHECK_DRIFT_OVERLAP = "drift_overlap"
CHECK_REMOTE_CHANGED = "remote_changed_since_base"
# Diff change types that mean "changed in Keboola" for a config the change touches.
_REMOTE_SIDE = ("conflict", "remote_deleted", "remote_modified")
_PULL_REF = re.compile(r"^refs/pull/(\d+)/")


def in_ci() -> bool:
    """True inside GitHub Actions: a check that cannot run fails there instead of passing."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def own_pr_number() -> int | None:
    """The number of the pull request a GitHub Actions run checks, or None."""
    match = _PULL_REF.match(os.environ.get("GITHUB_REF") or "")
    if match:
        return int(match.group(1))
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        return None
    try:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    number = (event.get("pull_request") or {}).get("number") if isinstance(event, dict) else None
    return number if isinstance(number, int) and not isinstance(number, bool) else None


def not_checked(check: str, reason: str, found: OverlapFindings) -> None:
    """A check that could not run: an error in CI, a ``skipped_checks`` note elsewhere."""
    if in_ci():
        found.errors.append(
            {
                "check": check,
                "code": ErrorCode.GH_UNAVAILABLE.value
                if check == CHECK_DRIFT_OVERLAP
                else ErrorCode.API_ERROR.value,
                "component_id": "",
                "config_id": "",
                "path": "",
                "message": f"The {check} check could not run in CI ({reason}); the pull request "
                "is not checked, so the check fails. Fix the token or the permission named "
                "above (the check workflow needs `pull-requests: read` and GH_TOKEN) and re-run.",
            }
        )
    else:
        found.skipped.append({"check": check, "reason": reason})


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
    diff: dict[str, Any], touched: dict[str, str], production: bool = True
) -> list[dict[str, Any]]:
    """A ``REMOTE_CHANGED_SINCE_BASE`` error per touched config Keboola changed since the baseline.

    Changed means: a conflict, a remote change, deleted in Keboola, or a row
    added in Keboola (``remote_only_rows``, which counts on its config).
    """
    remote_rows = [
        {**row, "is_row": True, "change_type": "remote_modified"}
        for row in diff.get("remote_only_rows") or []
        if isinstance(row, dict)
    ]
    errors: dict[str, dict[str, Any]] = {}
    for change in [*(diff.get("changes") or []), *remote_rows]:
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
                f"{key} was deleted in Keboola after this branch's baseline: the edit cannot be "
                "applied. Merge the Drift PR that brings the deletion (or restore the config "
                "with `kbagent config restore`), update this branch, then change it again."
                if change.get("change_type") == "remote_deleted" and not change.get("is_row")
                else f"{key} changed in Keboola since this branch's baseline (an edit made "
                "outside git). If an open Drift PR holds it, merge that PR, update this branch, "
                "then change the config again."
                + (
                    " If the base branch holds a merged change the apply held back "
                    f"(`kbagent sync plan` on it lists {key} under conflicts), resolve that "
                    "first. " + conflict_way_out(component_id, config_id)
                    if production  # reconcile writes production only (b5 review)
                    else ""
                )
            ),
        }
    return list(errors.values())


def branch_touched(
    project_root: Path,
    base_branch: str,
    tree: str,
    touched: dict[str, str],
    owners: Iterable[str] = (),
) -> dict[str, str]:
    """The configs of *touched* whose files the checked-out branch changed (b5 D2).

    *touched* maps ``component/config`` to its directory under the branch tree
    *tree*. A changed file belongs to the most specific config directory that
    holds it, among *owners* (every config directory of the tree) and the
    touched ones: a nested variables config is not its transformation. Unchanged
    when git cannot tell what the branch changed; a config without a directory
    is kept (nothing to compare).
    """
    try:
        repo = git_change.toplevel(project_root)
        rel = project_root.resolve().relative_to(repo).as_posix()
        ref = next(
            (r for r in (f"origin/{base_branch}", base_branch) if git_change.ref_exists(repo, r)),
            None,
        )
        if ref is None:
            return touched
        base = git_change.output(repo, "merge-base", "HEAD", ref)
        spec = tree if rel == "." else f"{rel}/{tree}"
        changed = git_change.changed_since(repo, base, [spec])
    except (KeboolaApiError, ValueError, OSError):
        return touched
    dirs = {path for path in [*owners, *touched.values()] if path}
    owned = {_owner(f.removeprefix(f"{spec}/"), dirs) for f in changed}
    return {key: path for key, path in touched.items() if not path or path in owned}


def _owner(path: str, dirs: set[str]) -> str:
    """The deepest of *dirs* that is *path* or holds it ('' for none)."""
    held = [d for d in dirs if path == d or path.startswith(f"{d}/")]
    return max(held, key=len, default="")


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
        prs = gh.all_open_drift_prs()
    except (ConfigError, KeboolaApiError) as exc:
        reason = getattr(exc, "message", None) or str(exc)
        not_checked(CHECK_DRIFT_OVERLAP, f"open Drift PRs were not read: {reason}", found)
        return found
    scope = DriftScope(manifest.project.id, repo.directory)
    own_number = own_pr_number()
    own_branch = ""
    if own_number is None and gh.ok(["git", "rev-parse", "HEAD"]):
        own_branch = gh.current_branch()
    for pr in prs:
        if pr.cross_repository or pr.block is None or pr.block.scope != scope:
            continue  # a fork's PR is never a Drift PR; another project or directory
        if pr.number == own_number or (own_branch and pr.branch == own_branch):
            continue  # the pull request being checked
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
