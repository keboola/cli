"""What ``change detail`` adds to the local view, and the record of ``change finish``'s checks (#1065, W20).

- ``last_checks``: the result of the local ``sync validate --changed`` / ``sync
  plan`` that ``change finish`` ran, kept in the branch's git config
  (``branch.<name>.kbagentChangeChecks``, one JSON line) with the commit it
  checked;
- ``pull_request``: the newest pull request of the branch, its state and the
  state of its checks (``gh``; optional);
- ``overlapping_drift_prs``: open Drift PRs that hold a configuration the
  change touches (merge those first);
- ``receipt``: after the merge, the apply receipt of the base branch that
  names the pull request (``.keboola/receipts/*.json``), when one exists;
- ``next_step``: one line that says what to do now.

Every GitHub read is optional: no ``gh``, no access or a failed call is a
``warnings[]`` entry, never an error.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path, PurePosixPath
from typing import Any

from ..constants import KEBOOLA_DIR_NAME
from ..errors import KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync import git_change
from ._drift_github import GitHub
from ._drift_model import config_key
from ._sync_apply_record import held_back, last_apply_warning

CHECKS_KEY = "kbagentChangeChecks"
# How many receipts `change detail` reads, newest first, to find the PR's one.
RECEIPT_SCAN_LIMIT = 20
# GitHub caps a PR body at 65536 characters. The body goes to `gh` as a file
# (--body-file), so no command-line limit applies; the plan gets this much and
# the whole body is cut at PR_BODY_LIMIT.
PR_BODY_PLAN_LIMIT = 40000
PR_BODY_LIMIT = 60000
_CUT_NOTE = "_The plan is cut here; run `kbagent sync plan` for all of it._"
GH_STATUS_CODE = "GH_STATUS_UNAVAILABLE"
_FAILED = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE"}
)
_PENDING = frozenset({"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"})


def record_checks(repo: Path, branch: str, checks: dict[str, Any]) -> None:
    """Keep *checks* (with the time and the HEAD it checked) in the branch's git config."""
    head = git_change.run(repo, "rev-parse", "HEAD", check=False).stdout.strip()
    entry = {"checked_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), "head": head}
    entry.update(checks)
    git_change.run(
        repo, "config", f"branch.{branch}.{CHECKS_KEY}", json.dumps(entry, separators=(",", ":"))
    )


def last_checks(repo: Path, branch: str) -> dict[str, Any] | None:
    """The checks ``change finish`` recorded on *branch*, or ``None``."""
    raw = git_change.branch_config(repo, branch, CHECKS_KEY)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def plan_for_body(plan_markdown: str | None) -> str:
    """The plan comment as a PR body section: no marker line, cut to fit a PR body."""
    if not plan_markdown:
        return ""
    lines = plan_markdown.splitlines()
    if lines and lines[0].startswith("<!--"):
        lines = lines[1:]
    text = "\n".join(lines).strip()
    return text if len(text) <= PR_BODY_PLAN_LIMIT else cut_markdown(text, PR_BODY_PLAN_LIMIT)


def cut_markdown(text: str, limit: int) -> str:
    """*text* cut to at most *limit* characters at a line boundary, never inside a table.

    A cut inside a table drops the whole table (its rows would render as
    text); an open code fence is closed. A note says the text was cut.
    """
    kept: list[str] = []
    size = 0
    for line in text.splitlines():
        if size + len(line) + 1 > limit - len(_CUT_NOTE) - 8:
            break
        kept.append(line)
        size += len(line) + 1
    if kept and kept[-1].lstrip().startswith("|"):
        while kept and kept[-1].lstrip().startswith("|"):
            kept.pop()
    if sum(1 for line in kept if line.lstrip().startswith("```")) % 2:
        kept.append("```")
    return "\n".join([*kept, "", _CUT_NOTE]).strip()


def checks_state(rollup: Any) -> str:
    """``passing`` / ``failing`` / ``pending`` / ``none`` from a ``statusCheckRollup``."""
    items = [i for i in rollup if isinstance(i, dict)] if isinstance(rollup, list) else []
    if not items:
        return "none"
    states = {
        str(i.get("conclusion") or i.get("state") or i.get("status") or "").upper() for i in items
    }
    if states & _FAILED:
        return "failing"
    unfinished = any(
        str(i.get("status") or "").upper() not in ("", "COMPLETED") for i in items
    ) or bool(states & _PENDING)
    return "pending" if unfinished else "passing"


def pull_request(repo: Path, branch: str, run_gh: Any) -> dict[str, Any] | None:
    """The newest pull request whose head is *branch* (any state), or ``None``."""
    out = run_gh(
        repo, "pr", "list", "--head", branch, "--state", "all", "--limit", "5",
        "--json", "number,url,state,isDraft,statusCheckRollup",
    )  # fmt: skip
    items = json.loads(out or "[]")
    if not isinstance(items, list) or not items:
        return None
    pr = max((i for i in items if isinstance(i, dict)), key=lambda i: i.get("number") or 0)
    rollup = pr.get("statusCheckRollup")
    return {
        "number": pr.get("number"),
        "url": pr.get("url"),
        "state": pr.get("state"),
        "draft": bool(pr.get("isDraft")),
        "checks": checks_state(rollup),
        "checks_count": len(rollup) if isinstance(rollup, list) else 0,
    }


def overlapping_drift_prs(repo: Path, configs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open Drift PRs that hold a configuration of *configs* (by component and config id)."""
    keys = {
        config_key(str(c["component_id"]), str(c["config_id"]))
        for c in configs
        if c.get("component_id") and c.get("config_id")
    }
    if not keys:
        return []
    found = []
    for pr in GitHub(repo).open_drift_prs():
        shared = sorted(keys & set(pr.block.configs if pr.block else []))
        if shared:
            found.append({"number": pr.number, "url": pr.url, "configs": shared})
    return found


def _included(receipt: dict[str, Any]) -> set[int]:
    """``included_prs`` of a receipt or record (a list of PR numbers, W14)."""
    numbers: set[int] = set()
    for value in receipt.get("included_prs") or []:
        if isinstance(value, int) and not isinstance(value, bool):
            numbers.add(value)
    return numbers


def find_receipt(repo: Path, sync_rel: str, base: str, number: int) -> dict[str, Any] | None:
    """The newest apply receipt on ``origin/<base>`` (no fetch) whose ``included_prs`` has *number*.

    Receipts are ``<sync dir>/.keboola/receipts/<UTC time>-<sha>.json``
    (:mod:`..sync.apply_receipt`); only names in that format are read.
    """
    folder = str(PurePosixPath(sync_rel or ".") / KEBOOLA_DIR_NAME / receipts.RECEIPTS_DIR_NAME)
    folder = folder.removeprefix("./")
    ref = f"origin/{base}"
    listed = git_change.run(repo, "ls-tree", "--name-only", f"{ref}:{folder}", check=False)
    if listed.returncode != 0:
        return None
    names = sorted(
        (n for n in listed.stdout.splitlines() if receipts.is_receipt_name(n)), reverse=True
    )
    for name in names[:RECEIPT_SCAN_LIMIT]:
        shown = git_change.run(repo, "show", f"{ref}:{folder}/{name}", check=False)
        try:
            receipt = json.loads(shown.stdout) if shown.returncode == 0 else None
        except ValueError:
            receipt = None
        if isinstance(receipt, dict) and number in _included(receipt):
            return receipt_summary(f"{folder}/{name}", receipt)
    return None


def receipt_summary(path: str | None, receipt: dict[str, Any]) -> dict[str, Any]:
    """The fields of a receipt (or the Keboola record of one) that say how the apply ended."""

    def count(key: str) -> int:
        value = receipt.get(key)
        return len(value) if isinstance(value, list) else 0

    return {
        "path": path,
        "receipt": receipt.get("receipt"),
        "source_sha": receipt.get("source_sha"),
        "included_prs": sorted(_included(receipt)),
        "status": receipt.get("status"),
        "unknown_outcome": bool(receipt.get("unknown_outcome")),
        "state_persisted": receipt.get("state_persisted"),
        "configs": count("configs"),
        "created": count("created"),
        "errors": count("errors"),
        "finished_at": receipt.get("finished_at"),
        # What the apply held back (None: unknown), so next_step can name it (b5 D3).
        "held": held_back(receipt),
    }


def apply_needs_recovery(summary: dict[str, Any] | None) -> bool:
    """True for an apply the next push refuses to follow (``APPLY_RECOVERY_REQUIRED``)."""
    if not summary:
        return False
    return summary.get("status") == receipts.STATUS_STARTED or bool(summary.get("unknown_outcome"))


def github_status(
    ctx: Any, change: Any, configs: list[dict[str, Any]], run_gh: Any
) -> dict[str, Any]:
    """The GitHub part of ``change detail``; failures become warnings."""
    status: dict[str, Any] = {
        "pull_request": None,
        "overlapping_drift_prs": [],
        "receipt": None,
        "warnings": [],
    }
    try:
        status["pull_request"] = pull_request(ctx.repo, change.branch, run_gh)
        status["overlapping_drift_prs"] = overlapping_drift_prs(ctx.repo, configs)
    except (KeboolaApiError, ValueError, TypeError) as exc:
        message = getattr(exc, "message", None) or str(exc)
        status["warnings"].append(
            {"code": GH_STATUS_CODE, "message": f"GitHub status not read: {message}"}
        )
    pr = status["pull_request"]
    if pr and pr.get("state") == "MERGED" and pr.get("number"):
        status["receipt"] = find_receipt(ctx.repo, ctx.sync_rel, ctx.base_branch, pr["number"])
    return status


def next_step(result: dict[str, Any]) -> str:
    """One line: what to do now with the change."""
    pr = result.get("pull_request")
    base = result.get("base_branch") or "main"
    if result.get("overlapping_drift_prs"):
        numbers = ", ".join(f"#{p['number']}" for p in result["overlapping_drift_prs"])
        return (
            f"Merge or resolve Drift PR {numbers} first: it holds a configuration of this change."
        )
    if pr is None:
        if not result.get("files_changed"):
            return "Change the configurations with the PR-mode commands (flow schedule, config update, ...)."
        return "Run 'kbagent change finish' to check, commit, push and open the pull request."
    state = pr.get("state")
    if state == "MERGED":
        receipt = result.get("receipt") or result.get("apply_record")
        if apply_needs_recovery(result.get("apply_record")) or apply_needs_recovery(receipt):
            return (
                "The last apply did not finish cleanly (status started or an unknown outcome): "
                "the next apply refuses (APPLY_RECOVERY_REQUIRED) until 'kbagent sync recover' "
                "runs. Tell the repository's maintainers."
            )
        if receipt and receipt.get("status") in (receipts.STATUS_PARTIAL, receipts.STATUS_FAILED):
            warning = last_apply_warning(str(receipt["status"]), receipt)
            return f"{warning.message} {warning.fix}" if warning.fix else warning.message
        if receipt and receipt.get("state_persisted") is False:
            return "The apply's state commit did not reach git: the next apply recovers it first."
        return f"Merged. Return to the base branch: git checkout {base} && git pull"
    if state == "CLOSED":
        return "The pull request was closed without a merge. Delete the change ('kbagent change delete') or reopen it."
    if pr.get("checks") == "failing":
        return (
            "The pull request checks fail: fix the files, then run 'kbagent change finish' again."
        )
    if pr.get("checks") == "pending":
        return "Wait for the pull request checks, then for a review."
    return "Wait for a review and the merge; the apply workflow then pushes to Keboola."


APPLY_RECORD_UNAVAILABLE_CODE = "APPLY_RECORD_UNAVAILABLE"


def read_apply_record(
    project: Any, client_factory: Any, project_id: int, directory: str
) -> dict[str, Any] | None:
    """The summary of the record Keboola keeps of the last apply of *directory* (W14), or None.

    Branch metadata ``KBC.kbagent.applyReceipt[.<hash>]`` on the default
    branch, for this sync directory and project only.

    Raises:
        KeboolaApiError: the metadata could not be read.
    """
    from ._sync_apply_record import read_record

    client = client_factory(project.stack_url, project.token)
    try:
        record = read_record(client, directory or ".", project_id)
    finally:
        client.close()
    return receipt_summary(None, record) if record else None
