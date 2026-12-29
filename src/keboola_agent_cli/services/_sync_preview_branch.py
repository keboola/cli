"""The dev branch half of ``sync preview`` (#1065 W24): whose branch it is, and is it busy.

kbagent deletes a dev branch only when it can prove it made it for this
preview: the branch is named ``kbagent-pr-<N>`` AND its description is
kbagent's stamp ``kbagent-preview {"repo": "<repo>", "pr": N}`` for the same
repository and pull request. A branch with that name and no (or another)
stamp is someone else's -- a person's, or another repository's preview of the
same PR number -- and is refused with ``PREVIEW_BRANCH_FOREIGN``, never deleted.

Before a preview branch is deleted, every active Queue job is read (the search
has no branch filter, so all pages of every active status) and matched on
``branchId``. A job still running there is ``PREVIEW_BRANCH_BUSY``: kbagent
never kills a job. An incomplete read counts as busy.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..constants import (
    PREVIEW_ACTIVE_JOB_STATUSES,
    PREVIEW_BRANCH_PREFIX,
    PREVIEW_BRANCH_STAMP,
    PREVIEW_JOB_MAX_PAGES,
    PREVIEW_JOB_PAGE_SIZE,
)
from ..errors import ErrorCode, KeboolaApiError
from ..sync import git_change

# A repository identity as kbagent writes it into the stamp: printable, no
# whitespace, bounded (it ends up in a Storage branch description).
_REPO_PATTERN = re.compile(r"[\x21-\x7e]{1,200}")
# owner/name out of a GitHub remote URL (https, ssh or scp-like).
_GITHUB_REMOTE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")
# user:password@ in a URL: never part of the identity.
_CREDENTIALS = re.compile(r"(?<=://)[^/@]*@")


def preview_branch_name(pr: int) -> str:
    """The dev branch of pull request *pr*."""
    return f"{PREVIEW_BRANCH_PREFIX}{pr}"


def stamp(repo: str, pr: int) -> str:
    """The description kbagent gives a preview branch it creates."""
    return f"{PREVIEW_BRANCH_STAMP} {json.dumps({'repo': repo, 'pr': pr}, sort_keys=True)}"


def is_stamped(branch: dict[str, Any], repo: str, pr: int) -> bool:
    """True when *branch* carries kbagent's stamp for exactly *repo* and *pr*."""
    description = branch.get("description")
    if not isinstance(description, str) or not description.startswith(PREVIEW_BRANCH_STAMP + " "):
        return False
    try:
        data = json.loads(description[len(PREVIEW_BRANCH_STAMP) + 1 :])
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("repo") == repo and data.get("pr") == pr


def repo_identity(repo: str | None, directory: Path) -> str:
    """The repository the preview belongs to: *repo*, else the ``origin`` remote of *directory*.

    A GitHub remote becomes ``owner/name`` (what CI passes as
    ``$GITHUB_REPOSITORY``); another remote is its URL without credentials.

    Raises:
        KeboolaApiError: INVALID_ARGUMENT when *repo* is malformed or there is
            neither *repo* nor a readable ``origin`` remote.
    """
    if repo is None:
        remote = git_change.run(directory, "remote", "get-url", "origin", check=False)
        url = remote.stdout.strip() if remote.returncode == 0 else ""
        match = _GITHUB_REMOTE.search(url)
        repo = f"{match.group(1)}/{match.group(2)}" if match else _CREDENTIALS.sub("", url)
        if not repo:
            raise KeboolaApiError(
                message=(
                    f"Cannot tell which repository the preview belongs to: {directory} has no "
                    "git 'origin' remote. Pass --repo OWNER/NAME."
                ),
                status_code=0,
                error_code=ErrorCode.INVALID_ARGUMENT,
            )
    if not _REPO_PATTERN.fullmatch(repo):
        raise KeboolaApiError(
            message="--repo must be 1-200 printable characters without spaces (OWNER/NAME).",
            status_code=0,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
    return repo


def owned_preview_branches(client: Any, repo: str, pr: int) -> list[dict[str, Any]]:
    """The non-default dev branches named ``kbagent-pr-<pr>``, all stamped for *repo* and *pr*.

    Raises:
        KeboolaApiError: ``PREVIEW_BRANCH_FOREIGN`` when one of them is not.
    """
    name = preview_branch_name(pr)
    named = [
        b
        for b in client.list_dev_branches()
        if isinstance(b, dict) and b.get("name") == name and not b.get("isDefault")
    ]
    foreign = [b for b in named if not is_stamped(b, repo, pr)]
    if foreign:
        branch_id = int(foreign[0]["id"])
        raise KeboolaApiError(
            message=(
                f"Dev branch {name} (ID {branch_id}) was not created by kbagent's preview of "
                f"{repo} pull request #{pr} (its description carries no matching "
                f"'{PREVIEW_BRANCH_STAMP}' stamp). kbagent never deletes or reuses it: "
                "rename or delete it yourself, or pass the right --repo."
            ),
            status_code=409,
            error_code=ErrorCode.PREVIEW_BRANCH_FOREIGN,
            retryable=False,
            details={"branch_id": branch_id},
        )
    return named


def refuse_busy(client: Any, branches: list[dict[str, Any]], alias: str) -> None:
    """Raise ``PREVIEW_BRANCH_BUSY`` when a job may still run in one of *branches*."""
    wanted = {str(b["id"]) for b in branches}
    if not wanted:
        return
    running, complete = _active_jobs_in(client, wanted)
    if not running and complete:
        return
    branch_ids = sorted(int(b) for b in wanted)
    if running:
        found = f"still has {len(running)} job(s) running: {', '.join(running)}"
    else:
        found = (
            f"may have jobs running: the project has more than "
            f"{PREVIEW_JOB_MAX_PAGES * PREVIEW_JOB_PAGE_SIZE} active jobs of one status, "
            "so kbagent could not check them all"
        )
    raise KeboolaApiError(
        message=(
            f"The preview branch ({', '.join(map(str, branch_ids))}) {found}. kbagent never "
            "kills jobs; wait for them to end (or stop them with kbagent job terminate "
            f"--project {alias} --job-id ID), then run the command again."
        ),
        status_code=409,
        error_code=ErrorCode.PREVIEW_BRANCH_BUSY,
        retryable=True,
        details={"branch_id": branch_ids[0], "job_ids": running},
    )


def _active_jobs_in(client: Any, branch_ids: set[str]) -> tuple[list[str], bool]:
    """IDs of the active jobs in *branch_ids*, and whether every page was read."""
    running: list[str] = []
    complete = True
    for status in PREVIEW_ACTIVE_JOB_STATUSES:
        for page in range(PREVIEW_JOB_MAX_PAGES):
            jobs = client.list_jobs(
                status=status, limit=PREVIEW_JOB_PAGE_SIZE, offset=page * PREVIEW_JOB_PAGE_SIZE
            )
            running += [str(j.get("id")) for j in jobs if str(j.get("branchId")) in branch_ids]
            if len(jobs) < PREVIEW_JOB_PAGE_SIZE:
                break
        else:
            complete = False
    return list(dict.fromkeys(running)), complete
