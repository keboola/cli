"""Failed checks on unmerged PR heads, independent of apply receipts."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from ._sync_report_sources import GH_PR_LIMIT, Runner, _run

_WORKFLOWS = {
    "check": {"kbagent check"},
    "preview": {"kbagent preview", "kbagent preview cleanup"},
    "output-check": {"kbagent preview"},
}
_RUN = re.compile(r"(https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+)(?:/job/\d+)?/?")
_FIELDS = "number,title,author,state,mergedAt,headRefOid,files,changedFiles,statusCheckRollup"


def _failures(
    checks: list[dict[str, Any]], since: datetime, until: datetime
) -> list[dict[str, str]]:
    failed = []
    for check in checks:
        # Keep the report vocabulary stable across workflow upgrades.
        name = str(check.get("name")).removeprefix("kbagent-")
        if check.get("workflowName") not in _WORKFLOWS.get(name, set()):
            continue
        if check.get("conclusion") not in {
            "FAILURE",
            "TIMED_OUT",
            "STARTUP_FAILURE",
            "ACTION_REQUIRED",
        }:
            continue
        when = datetime.fromisoformat(check["completedAt"])
        if not since <= when <= until:
            continue
        match = _RUN.fullmatch(check["detailsUrl"])
        if not match:
            raise ValueError("Invalid run link")
        item = {"name": name, "run_url": match[1]}
        if item not in failed:
            failed.append(item)
    return failed


def stopped_prs(
    root: Path, since: datetime, until: datetime, runner: Runner, warnings: list[dict[str, str]]
) -> list[dict[str, Any]]:
    rows = []
    try:
        prefix = _run(runner, ["git", "rev-parse", "--show-prefix"], root)
        if prefix.returncode:
            raise ValueError("No git tree")
        directory = prefix.stdout.rstrip("\n")
    except (OSError, subprocess.SubprocessError, ValueError):
        warnings.append(
            {
                "code": "GIT_PREFIX_UNAVAILABLE",
                "message": "Cannot locate the sync directory for stopped PRs.",
            }
        )
        return []
    try:
        args = [
            "gh",
            "pr",
            "list",
            "--state",
            "all",
            "--search",
            f"updated:>={since.date()} -is:merged",
            "--limit",
            str(GH_PR_LIMIT),
            "--json",
            _FIELDS,
        ]
        result = _run(runner, args, root)
        if result.returncode:
            raise ValueError("gh pr list failed")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        warnings.append(
            {
                "code": "GH_UNAVAILABLE",
                "message": "Stopped PR coverage incomplete. Check gh installation, repository and access to pull requests and checks.",
            }
        )
        return []
    try:
        prs = json.loads(result.stdout)
        if not isinstance(prs, list):
            raise ValueError("No PR list")
    except ValueError:
        warnings.append(
            {"code": "GH_PR_LIST_INVALID", "message": "Cannot parse the stopped PR list."}
        )
        return []
    if len(prs) >= GH_PR_LIMIT:
        warnings.append(
            {
                "code": "GH_PR_LIMIT_REACHED",
                "message": "Stopped PR search reached its limit. Older failures may be missing.",
            }
        )
    for index, raw in enumerate(prs, 1):
        pr = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        number = pr.get("number")
        try:
            if type(number) is not int or not isinstance(pr["title"], str):
                raise ValueError("Invalid PR identity")
            if pr["state"] not in {"OPEN", "CLOSED"} or pr.get("mergedAt"):
                continue
            failed = _failures(pr["statusCheckRollup"], since, until)
            if not failed:
                continue
            files = pr["files"]
            if not any(f["path"].startswith(directory) for f in files):
                if len(files) < pr.get("changedFiles", len(files)):
                    warnings.append(
                        {
                            "code": "GH_PR_FILES_INCOMPLETE",
                            "message": f"Cannot check every file of PR #{pr['number']} for stopped changes.",
                        }
                    )
                continue
            author = (pr["author"] or {}).get("login") or "unknown"
            if not isinstance(author, str) or not isinstance(pr["headRefOid"], str):
                raise ValueError("Invalid PR metadata")
            rows.append(
                {
                    "number": pr["number"],
                    "title": pr["title"],
                    "author": author,
                    "state": pr["state"],
                    "head_sha": pr["headRefOid"],
                    "failed_checks": failed,
                }
            )
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            label = f"PR #{number}" if type(number) is int else f"PR at position {index}"
            warnings.append(
                {
                    "code": "GH_PR_INVALID",
                    "message": f"Skipped malformed {label} while checking stopped changes.",
                }
            )
    return rows
