"""Join plain Drift PR closures to current, scoped production differences."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.manifest import Manifest
from ._drift_model import (
    DRIFT_REJECT_LABEL,
    DriftBlock,
    DriftScope,
    parse_time,
    pr_refusal,
    split_key,
)
from ._drift_scan import drifted_configs
from ._sync_apply_record import sync_directory


def undecided(
    root: Path,
    manifest: Manifest,
    prs: list[dict[str, Any]],
    read_diff: Callable[[], dict[str, Any]] | None,
    warnings: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Use only the latest closed decision per config, independent of --days."""
    if not any(p.get("state") == "CLOSED" for p in prs):
        return []
    scope = DriftScope(manifest.project.id, sync_directory(root))
    base = manifest.git_branching.default_branch or "main"
    closed: dict[str, dict[str, Any]] = {}
    opened: dict[str, str] = {}
    for pr in prs:
        if pr.get("isCrossRepository") is not False or pr_refusal(
            str(pr.get("headRefName")), str(pr.get("baseRefName")), False, base
        ):
            continue
        try:
            block = DriftBlock.parse(pr.get("body"))
        except (ValueError, TypeError, RecursionError):
            continue
        if not block or block.scope != scope:
            continue
        number = pr.get("number")
        url = str(pr.get("url"))
        if not isinstance(number, int) or not re.fullmatch(
            r"https://[\w.:-]+/[\w.-]+/[\w.-]+/pull/" + str(number), url
        ):
            continue
        for key in block.configs:
            if pr.get("state") == "OPEN":
                opened[key] = url
            elif (when := parse_time(pr.get("closedAt"))) and (
                key not in closed or when > closed[key]["time"]
            ):
                closed[key] = {"time": when, "pr": pr}
    pending = {
        k: v["pr"]
        for k, v in closed.items()
        if v["pr"].get("state") == "CLOSED"
        and not v["pr"].get("mergedAt")
        and not any(
            isinstance(label, dict) and label.get("name") == DRIFT_REJECT_LABEL
            for label in v["pr"].get("labels") or []
        )
    }
    if not pending:
        return []
    try:
        diff = read_diff() if read_diff else None
    except Exception:  # Advisory report section. Never include remote error text.
        diff = None
    if diff is None or diff.get("errors"):
        warnings.append(
            {
                "code": "UNDECIDED_DRIFT_UNKNOWN",
                "message": "Cannot verify undecided drift. Run sync report with --project on the current base branch and check sync diff.",
            }
        )
        if diff is None:
            return []
    current = drifted_configs(diff)
    result = []
    for key in sorted(set(pending) & (current.drifted.keys() | set(current.conflicts))):
        pr = pending[key]
        ref = split_key(key)
        entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
        path = f"{branch_tree_path(manifest, None)}/{entry.path}" if entry else key
        prefix = "" if key in opened else "Run sync drift --open-pr first. "
        result.append(
            {
                "path": path,
                "since": pr["closedAt"],
                "closed_pr_url": pr["url"],
                "open_pr_url": opened.get(key),
                "next_step": prefix
                + "Merge the current Drift PR to keep Keboola's version, or add kbagent-reject and close it to restore Git.",
            }
        )
    return result
