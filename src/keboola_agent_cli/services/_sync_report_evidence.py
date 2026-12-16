"""Join receipt entries to first-parent changes without rewriting historical receipts."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._change_actor import attribution
from ._sync_receipt_prs import pr_number
from ._sync_report_sources import Runner, _run


@dataclass(frozen=True)
class Revision:
    sha: str
    parents: list[str]
    pr: int | None
    title: str
    files: list[str]


def history(root: Path, runner: Runner) -> list[Revision]:
    """One bounded lookup across all receipts. Include workflow-only merges."""
    args = [
        "git",
        "log",
        "--first-parent",
        "--diff-merges=first-parent",
        "--relative",
        "--no-renames",
        "-z",
        "--name-only",
        "--format=%x00%H%x00%P%x00%s%x00%b",
        "--max-count=500",
    ]
    try:
        result = _run(runner, args, root)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode or not result.stdout.startswith("\0"):
        return []
    fields = result.stdout.split("\0")
    i = 0
    revisions = []
    while i < len(fields) - 1:
        if fields[i] or i + 4 >= len(fields):
            return []
        sha, parents, subject, body = fields[i + 1 : i + 5]
        i += 5
        paths = []
        while i < len(fields) and fields[i]:
            paths.append(fields[i] if paths else fields[i].removeprefix("\n"))
            i += 1
        title = body.partition("\n")[0] if subject.startswith("Merge pull request #") else subject
        revisions.append(Revision(sha, parents.split(), pr_number(subject), title, paths))
    return revisions


def _window(receipt: dict[str, Any], revisions: list[Revision]) -> list[Revision]:
    prs = receipt.get("included_prs")
    if not isinstance(prs, list) or not prs or not all(type(p) is int and p > 0 for p in prs):
        return []
    pending = set(prs)
    sha = receipt.get("source_sha")
    batch = []
    for rev in revisions:
        if rev.sha != sha:
            if batch:
                return []
            continue
        if not rev.parents or (rev.pr is not None and rev.pr not in pending):
            return []
        batch.append(rev)
        pending.discard(rev.pr)
        if not pending:
            return batch
        sha = rev.parents[0]
    return []


def changes(receipt: dict[str, Any], tree: str, revisions: list[Revision]) -> list[dict[str, Any]]:
    batch = _window(receipt, revisions)
    entries = receipt.get("configs")
    rows = []
    for config in entries if isinstance(entries, list) else []:
        if not isinstance(config, dict):
            continue
        path = config.get("path")
        valid = (
            isinstance(path, str)
            and not set(path.split("/")).intersection({"", ".", ".."})
            and not config.get("is_row")
        )
        prefix = f"{tree}/{path}/"
        hits = [rev for rev in batch if valid and any(f.startswith(prefix) for f in rev.files)]
        match = hits[0] if len(hits) == 1 and hits[0].pr is not None else None
        reason = "unique_path" if match else "ambiguous"
        if not valid:
            reason = "unsupported_path"
        elif not batch:
            reason = "incomplete_history"
        elif not hits:
            reason = "no_match"
        rows.append(
            {
                **{
                    k: config.get(k)
                    for k in (
                        "component_id",
                        "config_id",
                        "path",
                        "change_type",
                        "version_before",
                        "written_version",
                    )
                },
                "has_error": bool(config.get("error")),
                "match": reason,
                "candidate_prs": [rev.pr for rev in hits if rev.pr is not None],
                "pr": match.pr if match else None,
                "pr_sha": match.sha if match else None,
                "actor": attribution(match.title) if match else {"mode": "unknown"},
                "output_verification": "unverified",
            }
        )
    return rows
