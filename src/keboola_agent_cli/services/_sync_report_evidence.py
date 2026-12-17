"""Join receipt entries to first-parent changes without rewriting historical receipts."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..sync.apply_receipt import is_receipt_name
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


def _blob(root: Path, runner: Runner, sha: str, path: str) -> str:
    result = _run(runner, ["git", "show", f"{sha}:./{path}"], root)
    if result.returncode:
        raise ValueError("Missing state file")
    return result.stdout


def _state_paths(root: Path, runner: Runner, rev: Revision) -> set[str]:
    """Ignore only ID insertions explained by the commit's own persisted receipt.

    A state-looking subject is just a hint. Other paths (including SQL) and
    any change in the YAML values stay visible as direct edits.
    """
    hint = re.fullmatch(
        r"kbagent: record sync push state for ([0-9a-f]{7,40}) \[skip ci\]", rev.title
    )
    if not hint or len(rev.parents) != 1:
        return set()
    proven = set()
    try:
        for path in rev.files:
            name = path.removeprefix(".keboola/receipts/")
            if name == path or not is_receipt_name(name):
                continue
            receipt = json.loads(_blob(root, runner, rev.sha, path))
            if (
                receipt.get("state_persisted") is not True
                or receipt.get("receipt") != name
                or not str(receipt.get("source_sha")).startswith(hint[1])
            ):
                continue
            for created in receipt.get("created", []):
                filename = f"{created['path']}/_config.yml"
                candidate = next((f for f in rev.files if f.partition("/")[2] == filename), None)
                if not candidate or created.get("outcome") == "unknown":
                    continue
                old = yaml.safe_load(_blob(root, runner, rev.parents[0], candidate))
                new = yaml.safe_load(_blob(root, runner, rev.sha, candidate))
                meta = new["_keboola"]
                field = "row_id" if created.get("row_id") else "config_id"
                if (
                    not created.get(field)
                    or meta.get("component_id") != created.get("component_id")
                    or meta.pop(field, None) != created[field]
                ):
                    continue
                # JSON distinguishes true, 1 and 1.0, unlike Python dict equality.
                if json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True):
                    proven.add(candidate)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ):
        return set()
    return proven


def history(root: Path, runner: Runner, stop: str | None = None) -> list[Revision]:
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
        if sha == stop:
            break
        i += 5
        paths = []
        while i < len(fields) and fields[i]:
            paths.append(fields[i] if paths else fields[i].removeprefix("\n"))
            i += 1
        title = body.partition("\n")[0] if subject.startswith("Merge pull request #") else subject
        revision = Revision(sha, parents.split(), pr_number(subject), title, paths)
        if revision.pr is None and (ignored := _state_paths(root, runner, revision)):
            paths[:] = [p for p in paths if p not in ignored]
        revisions.append(revision)
    return revisions


def _window(receipt: dict[str, Any], revisions: list[Revision]) -> list[Revision]:
    prs = receipt.get("included_prs")
    if not isinstance(prs, list) or not all(type(p) is int and p > 0 for p in prs):
        return []
    stop = receipt.get("previous_source_sha")
    if not stop:
        return []
    pending = set(prs)
    sha = receipt.get("source_sha")
    batch = []
    for rev in revisions:
        if rev.sha != sha:
            if batch:
                return []
            continue
        if not rev.parents:
            return []
        batch.append(rev)
        pending.discard(rev.pr)
        sha = rev.parents[0]
        if sha == stop:
            return [] if pending else batch
    return []


def _confirm(root: Path, runner: Runner, number: int, sha: str) -> dict[str, str] | None:
    try:
        result = _run(
            runner, ["gh", "pr", "view", str(number), "--json", "mergeCommit,title,mergedAt"], root
        )
        data = json.loads(result.stdout)
        if result.returncode == 0 and data.get("mergedAt") and data["mergeCommit"]["oid"] == sha:
            return attribution(data["title"])
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
        pass
    return None


def record_origins(
    root: Path, receipt: dict[str, Any], tree: str, runner: Runner = subprocess.run
) -> None:
    """Persist only GitHub-confirmed origins. A PR-shaped subject is just a hint."""
    candidates = changes(receipt, tree, history(root, runner, receipt.get("previous_source_sha")))
    cache: dict[int, dict[str, str] | None] = {}
    for item, row in zip(receipt["configs"], candidates, strict=True):
        number = row["pr"]
        if number and number not in cache:
            cache[number] = _confirm(root, runner, number, row["pr_sha"])
        actor = cache.get(number)
        item["origin"] = {
            k: row[k] for k in ("match", "candidate_prs", "direct_commits", "pr", "pr_sha")
        }
        if actor is None and number:
            item["origin"].update(match="unconfirmed", pr=None, pr_sha=None)
        item["origin"]["actor"] = actor or {"mode": "unknown"}


def _verification(config: dict[str, Any]) -> dict[str, Any]:
    check = config.get("verification")
    if (
        isinstance(check, dict)
        and check.get("status") in ("passed", "failed")
        and str(check.get("job_id")).isdecimal()
        and check.get("branch_id")
        and str(check.get("job_version")) == str(config.get("written_version"))
        and check.get("checked_at")
        and type(config.get("written_version")) is int
        and check.get("config_version") == config["written_version"]
        and not config.get("error")
    ):
        return check
    return {**(check if isinstance(check, dict) else {}), "status": "unverified"}


def changes(receipt: dict[str, Any], tree: str, revisions: list[Revision]) -> list[dict[str, Any]]:
    batch = _window(receipt, revisions)
    entries = receipt.get("configs")
    rows = []
    for config in entries if isinstance(entries, list) else []:
        if not isinstance(config, dict):
            continue
        verification = _verification(config)
        path = config.get("path")
        valid = (
            isinstance(path, str)
            and not set(path.split("/")).intersection({"", ".", ".."})
            and (not config.get("is_row") or "/rows/" in path)
        )
        prefix = f"{tree}/{path}/"
        hits = [rev for rev in batch if valid and any(f.startswith(prefix) for f in rev.files)]
        match = (
            hits[0] if len(hits) == 1 and hits[0].pr in receipt.get("included_prs", []) else None
        )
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
                "history_status": "unverified",
                "match": reason,
                "candidate_prs": [rev.pr for rev in hits if rev.pr is not None],
                "pr": match.pr if match else None,
                "pr_sha": match.sha if match else None,
                "actor": {"mode": "unknown"},
                "direct_commits": [rev.sha for rev in hits if rev.pr is None],
                "output_verification": verification["status"],
                "verification": verification,
            }
        )
        origin = config.get("origin")
        if isinstance(origin, dict) and isinstance(origin.get("actor"), dict):
            for key in ("match", "pr", "pr_sha", "candidate_prs", "actor", "direct_commits"):
                if key in origin:
                    rows[-1][key] = origin[key]
    return rows
