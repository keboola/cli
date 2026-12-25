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
from ._change_actor import attribution, receipt_title
from ._sync_bindings import (
    _RUN_TARGET_LINK_TYPES,
    _SCRIPT_FILENAMES,
    _repoint_shared_code,
    remap_run_targets_in_place,
    rewrite_shared_code_placeholders,
)
from ._sync_link_pending import LinkMaps
from ._sync_link_recovery import resolve_links
from ._sync_models import VARIABLES_COMPONENT_ID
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
    """Ignore only changes reproducible from the parent and persisted create IDs."""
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
            proven.update(_writeback_paths(root, runner, rev, receipt))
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


def _writeback_paths(
    root: Path, runner: Runner, rev: Revision, receipt: dict[str, Any]
) -> set[str]:
    """Collect all placeholders before resolving links, independent of receipt order."""
    files = {f.partition("/")[2]: f for f in rev.files}
    maps = LinkMaps()
    expected = {}
    for item in receipt.get("created", []):
        if item.get("outcome") == "unknown":
            continue
        row = "row_id" in item
        field = "row_id" if row else "config_id"
        folder = item["path"]
        if row:
            folder += "/" + item["row_path"]
        path = files.get(f"{folder}/_config.yml")
        if not path or not item.get(field):
            continue
        old = yaml.safe_load(_blob(root, runner, rev.parents[0], path))
        meta = old["_keboola"]
        component = item["component_id"]
        if meta.get("component_id") != component:
            continue
        if row:
            maps.target_rows.setdefault((component, item["config_id"]), set()).add(item[field])
        if meta.get(field):
            mapping = maps.rows if row else maps.configs
            key = (item["config_id"] if row else component, str(meta[field]))
            if mapping.setdefault(key, item[field]) != item[field]:
                return set()  # Ambiguous placeholder.
        meta[field] = item[field]
        expected[path] = old

    # Existing consumers keep their own IDs. Only the created objects above
    # supply mappings, never a hash or a replacement ID from the update.
    updates = set()
    for item in receipt.get("configs", []):
        if item.get("change_type") != "modified" or item.get("is_row") or item.get("error"):
            continue
        path = files.get(f"{item['path']}/_config.yml")
        if not path or path in expected or not item.get("config_id"):
            continue
        old = yaml.safe_load(_blob(root, runner, rev.parents[0], path))
        meta = old["_keboola"]
        if (
            meta.get("component_id") == item["component_id"]
            and meta.get("config_id") == item["config_id"]
        ):
            expected[path] = old
            updates.add(path)

    proven = set()
    for path, old in expected.items():
        original = json.dumps(old, sort_keys=True) if path in updates else None
        scripts = _rewrite_links(old, maps) if "config_id" in old["_keboola"] else {}
        rewritten = json.dumps(old, sort_keys=True)
        if rewritten == original:
            continue  # No link substitution explains this update.
        new = yaml.safe_load(_blob(root, runner, rev.sha, path))
        # JSON distinguishes true, 1 and 1.0, unlike Python dict equality.
        if rewritten != json.dumps(new, sort_keys=True):
            continue
        proven.add(path)
        if scripts:
            for name in _SCRIPT_FILENAMES:
                script = path.removesuffix("_config.yml") + name
                if script in rev.files:
                    before = _blob(root, runner, rev.parents[0], script)
                    after = _blob(root, runner, rev.sha, script)
                    if rewrite_shared_code_placeholders(before, scripts) == after:
                        proven.add(script)
    return proven


def _rewrite_links(old: dict[str, Any], maps: LinkMaps) -> dict[str, str]:
    """Replay push's field-specific rewrites and return the shared script row map."""
    component = old["_keboola"]["component_id"]
    extra = old.get("_configuration_extra") or {}
    if component in _RUN_TARGET_LINK_TYPES:
        remap_run_targets_in_place(
            component, extra, maps.configs, maps.rows, target_rows=maps.target_rows
        )
        return {}
    links = resolve_links(extra, maps)
    if links.variables_id:
        extra["variables_id"] = links.variables_id
        rows = maps.target_rows.get((VARIABLES_COMPONENT_ID, links.variables_id), set())
        # Push selects the only newly created values row for an unspecified link.
        if not extra.get("variables_values_id") and len(rows) == 1:
            extra["variables_values_id"] = next(iter(rows))
    if links.variables_values_id:
        extra["variables_values_id"] = links.variables_values_id
    if links.shared_code:
        _repoint_shared_code(old, links.shared_code)
        return links.shared_code.row_id_map
    return {}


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


def _deletion_origin(
    root: Path,
    runner: Runner,
    tree: str,
    source: str,
    item: dict[str, Any],
    cache: dict[tuple[int, str], dict[str, Any] | None],
) -> dict[str, Any]:
    """The manual push can follow a no-op apply that already advanced the checkpoint."""
    origin = {
        "match": "unconfirmed",
        "reason": "missing_path",
        "pr": None,
        "actor": {"mode": "unknown"},
    }
    path = item["path"]
    if not path or set(path.split("/")).intersection({"", ".", ".."}):
        return origin
    file = f"{tree}/{path}/_config.yml"
    origin["reason"] = "removal_not_found"
    if not re.fullmatch("[0-9a-f]{40}", source):
        return origin
    try:
        # Inspect the latest change, not an older deletion before a path was reused.
        result = _run(
            runner,
            [
                "git",
                "log",
                "-1",
                "--first-parent",
                "--diff-merges=first-parent",
                "--no-renames",
                "--relative",
                "--format=%H%x00%s",
                "--name-status",
                "-z",
                source,
                "--",
                f":(literal){file}",
            ],
            root,
        )
        if result.returncode:
            return origin
        sha, subject, status, changed, _ = result.stdout.split("\0")
        if status.strip() != "D" or changed != file:
            return origin
        origin["reason"] = "identity_unverified"
        metadata = yaml.safe_load(_blob(root, runner, sha + "^1", file))["_keboola"]
        field = "row_id" if item["is_row"] else "config_id"
        if str(metadata[field]) != item[field] or metadata["component_id"] != item["component_id"]:
            return origin
        if item["is_row"]:
            parent = file.rpartition("/rows/")[0] + "/_config.yml"
            config = yaml.safe_load(_blob(root, runner, sha + "^1", parent))["_keboola"]
            if (
                str(config["config_id"]) != item["config_id"]
                or config["component_id"] != item["component_id"]
            ):
                return origin
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError, subprocess.SubprocessError):
        return origin
    number = pr_number(subject)
    if not number:
        return {**origin, "reason": "no_pr_number", "direct_commits": [sha]}
    if (number, sha) not in cache:
        cache[number, sha] = _confirm(root, runner, number, sha)
    confirmed = cache[number, sha]
    if not confirmed:
        return {**origin, "reason": "merge_unverified", "candidate_prs": [number]}
    return {
        "match": "confirmed_deletion",
        "pr": number,
        "pr_sha": sha,
        "candidate_prs": [number],
        **confirmed,
    }


def _confirm(root: Path, runner: Runner, number: int, sha: str) -> dict[str, Any] | None:
    try:
        result = _run(
            runner,
            ["gh", "pr", "view", str(number), "--json", "mergeCommit,title,mergedAt,author,body"],
            root,
        )
        data = json.loads(result.stdout)
        if result.returncode == 0 and data.get("mergedAt") and data["mergeCommit"]["oid"] == sha:
            return {
                "actor": attribution(receipt_title(data)),
                "pr_author": (data.get("author") or {}).get("login"),
            }
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
        pass
    return None


def record_origins(
    root: Path, receipt: dict[str, Any], tree: str, runner: Runner = subprocess.run
) -> None:
    """Persist only GitHub-confirmed origins. A PR-shaped subject is just a hint."""
    cache: dict[tuple[int, str], dict[str, Any] | None] = {}
    for item in receipt["configs"]:
        if item.get("change_type") == "deleted":
            item["origin"] = _deletion_origin(
                root, runner, tree, receipt["source_sha"], item, cache
            )
    if not receipt.get("previous_source_sha") or all(
        c.get("change_type") == "deleted" for c in receipt["configs"]
    ):
        return
    candidates = changes(receipt, tree, history(root, runner, receipt.get("previous_source_sha")))
    for item, row in zip(receipt["configs"], candidates, strict=True):
        if item.get("change_type") == "deleted":
            continue
        number, sha = row["pr"], row["pr_sha"]
        if number and (number, sha) not in cache:
            cache[number, sha] = _confirm(root, runner, number, sha)
        confirmed = cache.get((number, sha))
        item["origin"] = {
            k: row[k] for k in ("match", "candidate_prs", "direct_commits", "pr", "pr_sha")
        }
        if confirmed is None and number:
            item["origin"].update(match="unconfirmed", pr=None, pr_sha=None)
        item["origin"]["actor"] = confirmed["actor"] if confirmed else {"mode": "unknown"}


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
        if config.get("change_type") == "deleted":
            rows[-1].update(
                is_row=bool(config.get("is_row")),
                row_id=config.get("row_id"),
                workflow_actor=receipt.get("workflow_actor"),
                pr_author=None,
            )
            if not config.get("is_row") and not config.get("error"):
                rows[-1]["history_reason"] = (
                    "Configuration deleted. Its Keboola version history cannot be read."
                )
        origin = config.get("origin")
        if isinstance(origin, dict) and isinstance(origin.get("actor"), dict):
            for key in (
                "match",
                "pr",
                "pr_sha",
                "candidate_prs",
                "actor",
                "direct_commits",
                "reason",
                "pr_author",
            ):
                if key in origin:
                    rows[-1][key] = origin[key]
    return rows


def confirm_later(root: Path, tree: str, applies: list[dict[str, Any]], runner: Runner) -> None:
    """Recheck only unresolved paths. Preserve the apply verdict and never infer a past actor."""
    revisions: list[Revision] | None = None
    checked: dict[tuple[int, str], bool] = {}
    for entry in applies:
        pending = [
            row
            for row in entry["changes"]
            if row["match"] == "unconfirmed"
            and row.get("change_type") != "deleted"
            and not row["direct_commits"]
        ]
        if not pending:
            continue
        if revisions is None:
            revisions = history(root, runner)
        batch = {
            "configs": pending,
            "included_prs": entry["prs"],
            "source_sha": entry["source_sha"],
            "previous_source_sha": entry["previous_source_sha"],
        }
        for row, fresh in zip(pending, changes(batch, tree, revisions), strict=True):
            number, sha = fresh["pr"], fresh["pr_sha"]
            if not number or row["candidate_prs"] != [number]:
                continue
            key = (number, sha)
            if key not in checked:
                if len(checked) >= 20:
                    continue
                checked[key] = _confirm(root, runner, number, sha) is not None
            if checked[key]:
                row["confirmed_later"] = {"pr": number, "pr_sha": sha}
