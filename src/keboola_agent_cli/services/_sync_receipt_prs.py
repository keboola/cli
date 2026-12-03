"""``sync receipt prs``: the pull requests an apply includes and its change description.

The apply workflow writes the change description of every config it pushes
from this (``PR #N <sha> by <login>: <title>``). The author and title of each
PR come from, in order:

1. ``gh pr view N`` -- tried a few times: right after a merge, and with a
   workflow token, it can fail or answer without an author (#1065 E2E D2,
   where an apply wrote ``PR #18 6886439 by unknown:``);
2. ``gh api repos/{owner}/{repo}/commits/<sha>/pulls`` -- the PRs GitHub
   associates with the merge commit;
3. the merge commit itself: ``Merge pull request #N from <login>/<branch>``
   with the PR title as its body, or a squash commit ``<title> (#N)`` whose
   author is the PR author (a ``<id>+<login>@users.noreply.github.com``
   address names the login, else the git author name is used).

Each fallback adds a ``PR_INFO_FALLBACK`` warning, so the apply log says where
the author came from. ``unknown`` is written only when no source has one.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..constants import (
    APPLY_DESCRIPTION_MAX_CHARS,
    RECEIPT_PR_VIEW_ATTEMPTS,
    RECEIPT_PR_VIEW_BACKOFF_SECONDS,
)
from ..errors import ErrorCode, KeboolaApiError
from ..sync import apply_receipt as receipts
from ._drift_github import GitHub

_MERGE_PR = re.compile(r"^Merge pull request #(\d+) from ([A-Za-z0-9-]+)/")
_MERGE_PR_NUMBER = re.compile(r"^Merge pull request #(\d+)\b")
_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
_NOREPLY = re.compile(r"^(?:\d+\+)?([A-Za-z0-9-]+)@users\.noreply\.github\.com$", re.IGNORECASE)
_FIELD = "\x1f"
_RECORD = "\x1e"
_LOG_FORMAT = "--format=%H%x1f%an%x1f%ae%x1f%s%x1f%b%x1e"

_SOURCE_NAMES = {"github_api": "the GitHub API", "commit": "the merge commit"}

# Seam for tests: the pause between `gh pr view` attempts.
sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class MergeCommit:
    """One first-parent commit of the base branch."""

    sha: str
    author: str
    email: str
    subject: str
    body: str


def pr_number(subject: str) -> int | None:
    """The PR number of a merge (``Merge pull request #N``) or squash (``... (#N)``) subject."""
    match = _MERGE_PR_NUMBER.search(subject) or _SQUASH_PR.search(subject)
    return int(match.group(1)) if match else None


def pr_numbers(subjects: Sequence[str]) -> list[int]:
    """PR numbers of merge and squash subjects, in order, each once."""
    found: list[int] = []
    for subject in subjects:
        number = pr_number(subject)
        if number is not None and number not in found:
            found.append(number)
    return found


def describe(short_sha: str, prs: list[dict[str, Any]], head_author: str, head_subject: str) -> str:
    """The change description an apply writes; names every included PR.

    One PR keeps the established form ``PR #N <sha> by <login>: <title>``;
    several become ``PRs #41, #42 <sha> by alice, bob: <title>; <title>``.
    Without a PR: ``Commit <sha> by <author>: <subject>``.
    """
    if not prs:
        text = f"Commit {short_sha} by {head_author or 'unknown'}: {head_subject}"
    elif len(prs) == 1:
        pr = prs[0]
        text = f"PR #{pr['number']} {short_sha} by {pr['login'] or 'unknown'}: {pr['title'][:200]}"
    else:
        numbers = ", ".join(f"#{pr['number']}" for pr in prs)
        logins = ", ".join(dict.fromkeys(pr["login"] or "unknown" for pr in prs))
        titles = "; ".join(pr["title"][:100] for pr in prs)
        text = f"PRs {numbers} {short_sha} by {logins}: {titles}"
    return text[:APPLY_DESCRIPTION_MAX_CHARS]


def _commits(gh: GitHub, revision_range: str) -> list[MergeCommit]:
    """The first-parent commits of *revision_range*, oldest first."""
    out = gh.run(["git", "log", "--first-parent", "--reverse", _LOG_FORMAT, revision_range])
    commits = []
    for record in out.split(_RECORD):
        fields = record.strip("\n").split(_FIELD)
        if len(fields) == 5 and fields[0]:
            commits.append(MergeCommit(*(f.strip() for f in fields)))
    return commits


def included_pull_requests(project_root: Path, gh: GitHub) -> dict[str, Any]:
    """The pull requests merged since the last ``ok`` receipt, and the change description.

    The range is ``<last ok receipt's source_sha>..HEAD`` on the first-parent
    line (the merge and squash commits of the base branch). Without such a
    receipt only HEAD is read. When that commit is not in this checkout (a
    shallow clone) only HEAD is read too, with a ``RECEIPT_RANGE_UNKNOWN``
    warning. Authors and titles: see the module docstring; the description
    names every PR number in any case.
    """
    warnings: list[dict[str, str]] = []
    head = gh.run(["git", "rev-parse", "HEAD"]).strip()
    last = receipts.last_successful(project_root)
    since = str(last["source_sha"]) if last else ""
    commits: list[MergeCommit] = []
    if since and since != head:
        if gh.ok(["git", "cat-file", "-e", f"{since}^{{commit}}"]):
            commits = _commits(gh, f"{since}..HEAD")
        else:
            warnings.append(
                {
                    "code": "RECEIPT_RANGE_UNKNOWN",
                    "message": f"The last applied commit {since[:12]} is not in this checkout "
                    "(a shallow clone?); only the newest commit was read. Check out with "
                    "fetch-depth: 0.",
                }
            )
    head_commit = _commits_head(gh)
    if not commits and since != head:
        commits = head_commit
    by_number: dict[int, MergeCommit] = {}
    for commit in commits:
        number = pr_number(commit.subject)
        if number is not None and number not in by_number:
            by_number[number] = commit
    prs = [_pr_info(gh, number, commit, warnings) for number, commit in by_number.items()]
    top = head_commit[0] if head_commit else MergeCommit(head, "", "", "", "")
    return {
        "since_sha": since or None,
        "head_sha": head,
        "prs": prs,
        "change_description": describe(head[:7], prs, top.author, top.subject),
        "warnings": warnings,
    }


def _commits_head(gh: GitHub) -> list[MergeCommit]:
    out = gh.run(["git", "log", "-1", _LOG_FORMAT, "HEAD"])
    fields = out.split(_RECORD)[0].strip("\n").split(_FIELD)
    return [MergeCommit(*(f.strip() for f in fields))] if len(fields) == 5 else []


def _pr_info(
    gh: GitHub, number: int, commit: MergeCommit, warnings: list[dict[str, str]]
) -> dict[str, Any]:
    """Author login and title of one PR, from the first source that has them."""
    info: dict[str, Any] = {"number": number, "login": "", "title": "", "source": "none"}
    error = ""
    # Once gh failed for one PR, the others get one try: a coalesced apply of
    # many PRs must not wait out the back-off for each of them.
    attempts = (
        1 if any(w["code"] == "GH_UNAVAILABLE" for w in warnings) else RECEIPT_PR_VIEW_ATTEMPTS
    )
    for attempt in range(attempts):
        if attempt:
            sleep(RECEIPT_PR_VIEW_BACKOFF_SECONDS * attempt)
        try:
            out = gh.run(["gh", "pr", "view", str(number), "--json", "number,title,author"])
            data = json.loads(out or "{}")
        except (KeboolaApiError, ValueError) as exc:
            error = getattr(exc, "message", None) or str(exc)
            if getattr(exc, "error_code", None) == ErrorCode.GH_UNAVAILABLE:
                break  # not installed or not signed in: a retry cannot help
            continue
        _fill(info, _login_of(data.get("author")) if isinstance(data, dict) else "", data)
        if info["login"] and info["title"]:
            info["source"] = "gh_pr_view"
            return info
        error = "gh pr view answered without an author or title"
    if error and not any(w["code"] == "GH_UNAVAILABLE" for w in warnings):
        warnings.append(
            {"code": "GH_UNAVAILABLE", "message": f"PR authors and titles not read: {error}"}
        )
    used: list[str] = []
    for source, reader in (("github_api", _from_api), ("commit", _from_commit)):
        if info["login"] and info["title"]:
            break
        login, title = reader(gh, number, commit)
        if (login and not info["login"]) or (title and not info["title"]):
            used.append(source)
        _fill(info, login, {"title": title})
    if used:
        info["source"] = "+".join(used)
        warnings.append(
            {
                "code": "PR_INFO_FALLBACK",
                "message": f"PR #{number}: author and title read from "
                f"{' and '.join(_SOURCE_NAMES[u] for u in used)} (gh pr view did not answer): "
                f"{info['login'] or 'unknown'}.",
            }
        )
    return info


def _fill(info: dict[str, Any], login: str, data: Any) -> None:
    """Set the login and title of *info* that are still empty."""
    if not info["login"] and login:
        info["login"] = login
    title = " ".join(str((data or {}).get("title") or "").split()) if isinstance(data, dict) else ""
    if not info["title"] and title:
        info["title"] = title


def _login_of(author: Any) -> str:
    return str(author.get("login") or "") if isinstance(author, dict) else ""


def _from_api(gh: GitHub, number: int, commit: MergeCommit) -> tuple[str, str]:
    """``gh api .../commits/<sha>/pulls``: the PR GitHub associates with the merge commit."""
    if not commit.sha:
        return "", ""
    try:
        out = gh.run(["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{commit.sha}/pulls"])
        pulls = json.loads(out or "[]")
    except (KeboolaApiError, ValueError):
        return "", ""
    for pull in pulls if isinstance(pulls, list) else []:
        if isinstance(pull, dict) and pull.get("number") == number:
            return _login_of(pull.get("user")), str(pull.get("title") or "")
    return "", ""


def _from_commit(_gh: GitHub, number: int, commit: MergeCommit) -> tuple[str, str]:
    """The merge commit: a merge names the head owner, a squash is authored by the PR author."""
    merge = _MERGE_PR.search(commit.subject)
    if merge and int(merge.group(1)) == number:
        title = next((line.strip() for line in commit.body.splitlines() if line.strip()), "")
        return merge.group(2), title
    if _SQUASH_PR.search(commit.subject):
        title = _SQUASH_PR.sub("", commit.subject).strip()
        noreply = _NOREPLY.match(commit.email)
        return (noreply.group(1) if noreply else commit.author), title
    return "", ""
