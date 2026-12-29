"""git and GitHub CLI calls of ``sync drift`` / ``reconcile`` / ``drift-merge`` (#1065).

Every call goes through one injectable runner (``subprocess.run`` in
production, a fake in tests), runs with a timeout, never prompts
(``GH_PROMPT_DISABLED``, ``GIT_TERMINAL_PROMPT=0``) and drops inherited
``GIT_DIR``-style variables so it acts on the repository of ``cwd``.

Failures are structured: a missing or signed-out ``gh`` is
``GH_UNAVAILABLE`` (exit 5), any other failed command ``GIT_COMMAND_FAILED``
(exit 1) with the command and its stderr in ``details``. Tokens are never
passed on a command line; ``gh`` reads its own credentials (``GH_TOKEN`` in CI).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..constants import DRIFT_COMMAND_TIMEOUT, DRIFT_GH_PR_LIMIT
from ..errors import ErrorCode, KeboolaApiError
from ._drift_model import DRIFT_LABEL, DRIFT_REJECT_LABEL, DriftBlock, OpenDriftPr

Runner = Callable[..., subprocess.CompletedProcess]

COMMAND_TIMEOUT = DRIFT_COMMAND_TIMEOUT
GH_PR_LIMIT = DRIFT_GH_PR_LIMIT
# `https://user:token@host/...` in a remote URL that git echoes in an error.
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")
LABEL_COLOR = "d4c5f9"
LABEL_DESCRIPTION = "Configuration changed in Keboola outside git (kbagent sync drift)"
REJECT_LABEL_COLOR = "b60205"
REJECT_LABEL_DESCRIPTION = (
    "Reject this Drift PR: close it with this label to write git's version back to Keboola"
)
_STDERR_CHARS = 2000
_REPOSITORY_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)


# Open PRs with the drift label, one `gh pr list --json` shaped object per line.
_OPEN_DRIFT_PRS_JQ = (
    f'.[] | select(any(.labels[]?; .name == "{DRIFT_LABEL}")) | '
    "{number, headRefName: .head.ref, baseRefName: .base.ref, "
    'isCrossRepository: ((.head.repo.full_name // "") != .base.repo.full_name), '
    'body: (.body // ""), url: .html_url, reviews: []} | @json'
)


def redact(text: str) -> str:
    """``text`` with the credentials of any URL in it replaced by ``***``."""
    return _URL_CREDENTIALS.sub(r"\1***@", text)


def _failed(args: list[str], stderr: str, *, code: ErrorCode, message: str) -> KeboolaApiError:
    stderr = redact(stderr)
    return KeboolaApiError(
        message=redact(message),
        status_code=0,
        error_code=code,
        retryable=False,
        details={"command": " ".join(args[:4]), "stderr": stderr[-_STDERR_CHARS:]},
    )


class GitHub:
    """git and ``gh`` in one repository (the one that holds the sync directory)."""

    def __init__(self, cwd: Path, runner: Runner = subprocess.run) -> None:
        self.cwd = cwd
        self._runner = runner

    def _run(self, args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k not in _REPOSITORY_ENV}
        env.update(GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
        # An ssh remote must fail, never ask for a passphrase or a host key.
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
        try:
            return self._runner(
                args,
                cwd=cwd or self.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=COMMAND_TIMEOUT,
                env=env,
            )
        except FileNotFoundError:
            tool = args[0]
            raise _failed(
                args,
                "",
                code=ErrorCode.GH_UNAVAILABLE,
                message=f"`{tool}` is not installed or not on PATH; sync drift needs git and the "
                "GitHub CLI (https://cli.github.com).",
            ) from None
        except subprocess.TimeoutExpired:
            raise _failed(
                args,
                "",
                code=ErrorCode.GIT_COMMAND_FAILED,
                message=f"`{' '.join(args[:3])}` did not finish in {COMMAND_TIMEOUT} s.",
            ) from None

    def run(self, args: list[str], cwd: Path | None = None) -> str:
        """Run a command; its stdout, or GIT_COMMAND_FAILED (GH_UNAVAILABLE for gh auth)."""
        result = self._run(args, cwd)
        if result.returncode != 0:
            stderr = (result.stderr or "") + (result.stdout or "")
            # gh names `gh auth login` in this message too: check it first.
            if args[0] == "gh" and "known GitHub host" in stderr:
                raise _failed(
                    args,
                    stderr,
                    code=ErrorCode.GH_UNAVAILABLE,
                    message="The `origin` remote of this repository is not a GitHub repository, "
                    "so there are no Drift PRs. Push the repository to GitHub first.",
                )
            if args[0] == "gh" and ("gh auth login" in stderr or "GH_TOKEN" in stderr):
                raise _failed(
                    args,
                    stderr,
                    code=ErrorCode.GH_UNAVAILABLE,
                    message="The GitHub CLI is not signed in: run `gh auth login`, or set GH_TOKEN "
                    "in CI.",
                )
            raise _failed(
                args,
                stderr,
                code=ErrorCode.GIT_COMMAND_FAILED,
                message=f"`{' '.join(args[:3])}` failed: {redact(stderr).strip()[:300]}",
            )
        return result.stdout or ""

    def ok(self, args: list[str], cwd: Path | None = None) -> bool:
        """True when the command exits 0 (a probe; never raises for a non-zero exit)."""
        return self._run(args, cwd).returncode == 0

    # -- git ---------------------------------------------------------------

    def toplevel(self) -> Path:
        """The repository root; GH_UNAVAILABLE when ``cwd`` is not in a git repository."""
        result = self._run(["git", "rev-parse", "--show-toplevel"])
        if result.returncode != 0:
            raise _failed(
                ["git", "rev-parse"],
                result.stderr or "",
                code=ErrorCode.GH_UNAVAILABLE,
                message=f"{self.cwd} is not in a git repository; Drift PRs need one with a "
                "GitHub remote.",
            )
        return Path(result.stdout.strip())

    def current_branch(self) -> str:
        """The checked-out branch name (empty on a detached HEAD)."""
        return self.run(["git", "branch", "--show-current"]).strip()

    def is_clean(self, path: Path) -> bool:
        """True when nothing under ``path`` is modified or untracked."""
        return not self.run(["git", "status", "--porcelain", "--", str(path)]).strip()

    def last_commit_time(self, path: Path) -> str:
        """Committer date (ISO) of the newest commit that touched ``path``; '' when none."""
        result = self._run(["git", "log", "-1", "--format=%cI", "--", str(path)])
        return result.stdout.strip() if result.returncode == 0 else ""

    def remote_branch_exists(self, branch: str) -> bool:
        """True when ``origin`` has ``branch``."""
        out = self.run(["git", "ls-remote", "--heads", "origin", branch])
        return bool(out.strip())

    def local_branches(self, pattern: str) -> list[str]:
        """Local branch names matching a ``git for-each-ref`` pattern."""
        out = self.run(
            ["git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/{pattern}"]
        )
        return [line.strip() for line in out.splitlines() if line.strip()]

    def remote_branches(self, pattern: str) -> list[str]:
        """Branch names on ``origin`` matching a glob."""
        out = self.run(["git", "ls-remote", "--heads", "origin", pattern])
        names = []
        for line in out.splitlines():
            ref = line.split("\t")[-1].strip()
            if ref.startswith("refs/heads/"):
                names.append(ref[len("refs/heads/") :])
        return names

    # -- gh ----------------------------------------------------------------

    def check_gh(self) -> None:
        """GH_UNAVAILABLE unless ``gh`` is installed and signed in."""
        result = self._run(["gh", "auth", "status"])
        if result.returncode != 0:
            raise _failed(
                ["gh", "auth", "status"],
                (result.stderr or "") + (result.stdout or ""),
                code=ErrorCode.GH_UNAVAILABLE,
                message="The GitHub CLI is not signed in: run `gh auth login`, or set GH_TOKEN "
                "in CI.",
            )

    def open_drift_prs(self) -> list[OpenDriftPr]:
        """Open PRs labelled ``kbagent-drift``; a PR with a malformed block has none."""
        out = self.run(
            [
                "gh",
                "pr",
                "list",
                "--label",
                DRIFT_LABEL,
                "--state",
                "open",
                "--limit",
                str(GH_PR_LIMIT),
                "--json",
                "number,headRefName,baseRefName,isCrossRepository,body,url,reviews",
            ]
        )
        return [_open_pr(item) for item in _json_list(out)]

    def all_open_drift_prs(self) -> list[OpenDriftPr]:
        """Every open PR labelled ``kbagent-drift``, all pages (no ``--limit`` cut).

        The REST listing paginated by ``gh api --paginate``; jq keeps the
        labelled PRs and emits one JSON object per line in the shape of
        ``gh pr list --json`` (a deleted fork's head repo reads as cross-repository).
        """
        out = self.run(
            [
                "gh",
                "api",
                "--paginate",
                "repos/{owner}/{repo}/pulls?state=open&per_page=100",
                "--jq",
                _OPEN_DRIFT_PRS_JQ,
            ]
        )
        items = []
        for line in out.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                item = None
            if not isinstance(item, dict):
                # A listing that cannot be read whole is not a listing: fail, never skip.
                raise _failed(
                    ["gh", "api", "pulls"],
                    line[:200],
                    code=ErrorCode.GIT_COMMAND_FAILED,
                    message="The open pull requests could not be read: `gh api` returned a "
                    "line that is not a pull request.",
                )
            items.append(_open_pr(item))
        return items

    def pr(self, number: int) -> dict[str, Any]:
        """One PR (any state) with its labels, fork flag, merge time and changed files."""
        out = self.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--json",
                (
                    "number,state,mergedAt,headRefName,baseRefName,isCrossRepository,body,"
                    "url,labels,reviews,files"
                ),
            ]
        )
        try:
            data = json.loads(out or "{}")
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        return data

    def has_pr(self, branch: str) -> bool:
        """True when any PR (open, merged or closed) has ``branch`` as its head."""
        out = self.run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number"])
        return bool(_json_list(out))

    def last_message(self, ref: str) -> str:
        """Full message of the newest commit of ``ref``."""
        return self.run(["git", "log", "-1", "--format=%B", ref])

    def ensure_label(self) -> None:
        """Create the ``kbagent-drift`` and ``kbagent-reject`` labels.

        ``--force`` resets the color and description of an existing one. The
        reject label is what a reviewer adds to reject a Drift PR (#1065 W16).
        """
        for name, color, description in (
            (DRIFT_LABEL, LABEL_COLOR, LABEL_DESCRIPTION),
            (DRIFT_REJECT_LABEL, REJECT_LABEL_COLOR, REJECT_LABEL_DESCRIPTION),
        ):
            self.run(
                [
                    "gh",
                    "label",
                    "create",
                    name,
                    "--force",
                    "--color",
                    color,
                    "--description",
                    description,
                ]
            )

    def create_pr(self, *, base: str, branch: str, title: str, body_file: Path) -> str:
        """Open a PR with the drift label; its URL."""
        return self.run(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base,
                "--head",
                branch,
                "--title",
                title,
                "--body-file",
                str(body_file),
                "--label",
                DRIFT_LABEL,
            ]
        ).strip()

    def edit_pr(self, number: int, *, title: str, body_file: Path) -> None:
        """Replace a PR's title and body."""
        self.run(["gh", "pr", "edit", str(number), "--title", title, "--body-file", str(body_file)])

    def comment_pr(self, number: int, body_file: Path) -> None:
        """Add a comment to a PR."""
        self.run(["gh", "pr", "comment", str(number), "--body-file", str(body_file)])

    def approvals(self, number: int) -> list[int]:
        """REST ids of the PR's reviews in state APPROVED (the ones a dismissal removes)."""
        out = self.run(
            [
                "gh",
                "api",
                "--paginate",
                f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews",
                "--jq",
                '.[] | select(.state == "APPROVED") | .id',
            ]
        )
        return [int(line) for line in out.split() if line.strip().isdigit()]

    def dismiss_review(self, number: int, review_id: int, message: str) -> None:
        """Dismiss one review of a PR (``PUT .../reviews/{id}/dismissals``)."""
        self.run(
            [
                "gh",
                "api",
                "-X",
                "PUT",
                f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews/{review_id}/dismissals",
                "-f",
                f"message={message}",
                "-f",
                "event=DISMISS",
            ]
        )

    def close_pr(self, number: int, comment: str) -> None:
        """Close a PR with a comment."""
        self.run(["gh", "pr", "close", str(number), "--comment", comment])


def _json_list(out: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(out or "[]")
    except json.JSONDecodeError:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def reviewed(item: dict[str, Any]) -> bool:
    """True when the PR has a submitted review (any state but PENDING)."""
    reviews = item.get("reviews") or []
    return any(
        isinstance(r, dict) and str(r.get("state") or "").upper() not in ("", "PENDING")
        for r in reviews
    )


def _open_pr(item: dict[str, Any]) -> OpenDriftPr:
    error = ""
    try:
        block = DriftBlock.parse(item.get("body"))
    except ValueError as exc:
        block, error = None, str(exc)
    if block is None and not error:
        error = "its description has no kbagent-drift block"
    return OpenDriftPr(
        number=int(item.get("number") or 0),
        branch=str(item.get("headRefName") or ""),
        url=str(item.get("url") or ""),
        reviewed=reviewed(item),
        block=block,
        base=str(item.get("baseRefName") or ""),
        cross_repository=bool(item.get("isCrossRepository")),
        body=str(item.get("body") or ""),
        block_error=error,
    )
