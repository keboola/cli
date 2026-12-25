"""GitHub reads of the PR-mode team view (#1065, D9): pull requests and workflow runs.

Everything runs ``gh`` in the repository of the sync tree, through the same
runner, timeout and environment as ``sync report`` (:func:`._sync_report_sources._run`).
Each reader degrades instead of failing: no ``gh``, no access or a timeout
yields an empty answer plus a reason, which the team view shows as a source
whose state is *unknown* -- never as "nothing to report".

Only names and states are read; no secret, no file content.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._change_actor import attribution, receipt_title
from ._change_status import checks_state
from ._gh_labels import AREA_PREFIX, CHANGE_LABEL, RISK_PREFIX
from ._sync_report_sources import DRIFT_LABEL, Runner, _run, parse_time

# One page of `gh pr list`; a repository with more PRs than this gets a
# warning (`limit_reached`), never a silent cut.
PR_LIMIT = 200
RUN_LIMIT = 100
_PR_FIELDS = (
    "number,title,body,url,author,state,isDraft,labels,createdAt,mergedAt,closedAt,mergedBy,"
    "mergeCommit,reviewDecision,reviews,reviewRequests,statusCheckRollup,headRefName"
)
_RUN_FIELDS = "databaseId,workflowName,status,conclusion,createdAt,updatedAt,url,headSha,event"
# The kbagent workflows whose runs the team view reads (`sync ci-init` file names).
APPLY_WORKFLOW = "kbagent-apply.yml"
DRIFT_WORKFLOW = "kbagent-drift.yml"


@dataclass
class GhResult:
    """What one ``gh`` read returned, or why it returned nothing.

    Attributes:
        items: The parsed list (empty when unavailable).
        unavailable_reason: Set when ``gh`` gave no answer.
        limit_reached: True when the answer filled the page limit.
    """

    items: list[dict[str, Any]] = field(default_factory=list)
    unavailable_reason: str | None = None
    limit_reached: bool = False


def _gh_json(runner: Runner, args: list[str], cwd: Path, limit: int) -> GhResult:
    what = f"gh {args[0]} {args[1]}"
    try:
        result = _run(runner, ["gh", *args], cwd)
    except FileNotFoundError:
        return GhResult(unavailable_reason="gh is not installed")
    except subprocess.TimeoutExpired:
        return GhResult(unavailable_reason=f"{what} timed out")
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        return GhResult(unavailable_reason=lines[0] if lines else f"{what} failed")
    try:
        data = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return GhResult(unavailable_reason=f"{what} returned no JSON")
    if not isinstance(data, list):
        return GhResult(unavailable_reason=f"{what} returned no list")
    items = [item for item in data if isinstance(item, dict)]
    return GhResult(items=items, limit_reached=len(data) >= limit)


def read_pull_requests(repo_root: Path, runner: Runner = subprocess.run) -> GhResult:
    """The newest :data:`PR_LIMIT` pull requests of the repository, normalized."""
    args = ["pr", "list", "--state", "all", "--limit", str(PR_LIMIT), "--json", _PR_FIELDS]
    raw = _gh_json(runner, args, repo_root, PR_LIMIT)
    raw.items = [normalize_pr(pr) for pr in raw.items]
    return raw


def read_runs(repo_root: Path, workflow: str, runner: Runner = subprocess.run) -> GhResult:
    """The newest runs of one workflow file (``kbagent-apply.yml``, ...)."""
    args = ["run", "list", "--workflow", workflow, "--limit", str(RUN_LIMIT), "--json", _RUN_FIELDS]
    return _gh_json(runner, args, repo_root, RUN_LIMIT)


def login_of(user: Any) -> str | None:
    """A GitHub login without the ``app/`` prefix ``gh`` gives GitHub Apps."""
    if not isinstance(user, dict) or not user.get("login"):
        return None
    return str(user["login"]).removeprefix("app/")


def is_bot(user: Any) -> bool:
    """True for a GitHub App or a ``[bot]`` account."""
    if not isinstance(user, dict):
        return False
    login = str(user.get("login") or "")
    return bool(user.get("is_bot")) or login.startswith("app/") or login.endswith("[bot]")


def pr_kind(labels: list[str], head_ref: str) -> str:
    """``drift`` (a Drift PR), ``change`` (a kbagent change PR) or ``other``."""
    if DRIFT_LABEL in labels or head_ref.startswith("kbagent-drift/"):
        return "drift"
    if CHANGE_LABEL in labels:
        return "change"
    return "other"


def _reviews(pr: dict[str, Any]) -> list[dict[str, Any]]:
    reviews = []
    for review in pr.get("reviews") or []:
        if not isinstance(review, dict):
            continue
        reviewer = login_of(review.get("author"))
        if reviewer:
            reviews.append(
                {
                    "login": reviewer,
                    "state": review.get("state"),
                    "submitted_at": review.get("submittedAt"),
                }
            )
    return reviews


def normalize_pr(pr: dict[str, Any]) -> dict[str, Any]:
    """One ``gh pr list`` row as the team view uses it (logins, label groups, check state)."""
    labels = [str(lbl.get("name")) for lbl in pr.get("labels") or [] if isinstance(lbl, dict)]
    risks = [name.removeprefix(RISK_PREFIX) for name in labels if name.startswith(RISK_PREFIX)]
    requested = [
        login_of(r) or str(r.get("name") or r.get("slug") or "")
        for r in pr.get("reviewRequests") or []
        if isinstance(r, dict)
    ]
    author = pr.get("author") if isinstance(pr.get("author"), dict) else {}
    merge_commit = pr.get("mergeCommit") if isinstance(pr.get("mergeCommit"), dict) else {}
    head_ref = str(pr.get("headRefName") or "")
    return {
        "number": pr.get("number"),
        "title": str(pr.get("title") or ""),
        "actor": attribution(receipt_title(pr)),
        "url": pr.get("url"),
        "author": login_of(author),
        "author_name": (author or {}).get("name") or None,
        "author_bot": is_bot(author),
        "state": pr.get("state"),
        "draft": bool(pr.get("isDraft")),
        "kind": pr_kind(labels, head_ref),
        "labels": labels,
        # `risk:destructive` wins when both are set.
        "risk": "destructive" if "destructive" in risks else (risks[0] if risks else None),
        "areas": sorted(n.removeprefix(AREA_PREFIX) for n in labels if n.startswith(AREA_PREFIX)),
        "created_at": pr.get("createdAt"),
        "merged_at": pr.get("mergedAt"),
        "closed_at": pr.get("closedAt"),
        "merged_by": login_of(pr.get("mergedBy")),
        "merge_sha": (merge_commit or {}).get("oid"),
        "review_decision": pr.get("reviewDecision") or None,
        "reviews": _reviews(pr),
        "review_requests": [r for r in requested if r],
        "checks": checks_state(pr.get("statusCheckRollup")),
        "head_ref": head_ref,
    }


def last_run(result: GhResult) -> dict[str, Any] | None:
    """The newest run (by ``createdAt``) of a :func:`read_runs` answer, or None."""
    dated = [(parse_time(run.get("createdAt")), run) for run in result.items]
    known = [(when, run) for when, run in dated if when is not None]
    if not known:
        return None
    return max(known, key=lambda pair: pair[0])[1]


# Repository paths that manage the tree without being in it: a PR touching
# only these still belongs to the tree's team view.
TREE_MANAGEMENT_PATHS = (".github/workflows/kbagent-", ".github/CODEOWNERS", "CODEOWNERS")


def read_pr_files(
    repo_root: Path, number: int, runner: Runner = subprocess.run
) -> list[str] | None:
    """Every path a pull request changed (all pages), or None when ``gh`` gave no answer."""
    args = [
        "gh", "api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{number}/files",
        "--jq", ".[].filename",
    ]  # fmt: skip
    try:
        result = _run(runner, args, repo_root)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def touches_tree(files: list[str], tree_rel: str) -> bool:
    """True when a changed path is under the tree directory or is a tree-management path."""
    prefix = tree_rel.strip("/") + "/"
    return any(f.startswith(prefix) or f.startswith(TREE_MANAGEMENT_PATHS) for f in files)
