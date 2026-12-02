"""Git plumbing of ``kbagent change`` (code-first mode, #1065).

A *change* is a git branch started by ``kbagent change start``. Its title and
the commit it started from live in the branch's own git config
(``branch.<name>.kbagentChange`` / ``branch.<name>.kbagentChangeBase``), so a
branch deleted with ``git branch -D`` takes its change record with it and two
clones never share one. Every function here runs ``git`` as a list of
arguments (never a shell) in the directory it is given.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..errors import ErrorCode, KeboolaApiError

CHANGE_TITLE_KEY = "kbagentChange"
CHANGE_BASE_KEY = "kbagentChangeBase"
# A slug longer than this is cut: git refs have no hard limit, but GitHub
# shows a branch name in one line.
BRANCH_SLUG_MAX_LENGTH = 60
# `git push` and `gh` talk to the network; a stuck credential prompt must not
# hang an agent's shell forever.
NETWORK_TIMEOUT_SECONDS = 300
LOCAL_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class OpenChange:
    """The change the current git branch belongs to."""

    title: str
    branch: str
    base_commit: str


def _git_env() -> dict[str, str]:
    # Never prompt: an agent's shell has no one to answer a credential prompt.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def run(
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: int = LOCAL_TIMEOUT_SECONDS,
    program: str = "git",
) -> subprocess.CompletedProcess[str]:
    """Run ``program *args`` in *cwd*; a failure with *check* is ``GIT_COMMAND_FAILED``."""
    command = [program, *args]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=_git_env(),
        )
    except FileNotFoundError as exc:
        raise KeboolaApiError(
            message=f"'{program}' is not installed or not on PATH.",
            status_code=0,
            error_code=ErrorCode.GIT_COMMAND_FAILED,
            retryable=False,
            details={"command": " ".join(command)},
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise KeboolaApiError(
            message=f"'{' '.join(command)}' did not finish within {timeout} s.",
            status_code=0,
            error_code=ErrorCode.GIT_COMMAND_FAILED,
            retryable=True,
            details={"command": " ".join(command)},
        ) from exc
    if check and result.returncode != 0:
        stderr = (result.stderr or result.stdout).strip()
        raise KeboolaApiError(
            message=f"'{' '.join(command)}' failed: {stderr or f'exit {result.returncode}'}",
            status_code=0,
            error_code=ErrorCode.GIT_COMMAND_FAILED,
            retryable=False,
            details={"command": " ".join(command), "stderr": stderr},
        )
    return result


def output(cwd: Path, *args: str) -> str:
    """The stripped stdout of a ``git`` command that must succeed."""
    return run(cwd, *args).stdout.strip()


def toplevel(path: Path) -> Path:
    """The root of the git working tree that holds *path*."""
    result = run(path, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        raise refused(
            f"{path} is not inside a git repository. Run 'git init' there first "
            "(code-first mode keeps the sync tree in git)."
        )
    return Path(result.stdout.strip()).resolve()


def refused(message: str, **details: object) -> KeboolaApiError:
    """A ``CHANGE_REFUSED`` error: the git state does not allow the command."""
    return KeboolaApiError(
        message=message,
        status_code=0,
        error_code=ErrorCode.CHANGE_REFUSED,
        retryable=False,
        details=dict(details) or None,
    )


def current_branch(repo: Path) -> str | None:
    """The checked-out branch, or ``None`` on a detached HEAD."""
    result = run(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    name = result.stdout.strip()
    return name if result.returncode == 0 and name else None


def branch_config(repo: Path, branch: str, key: str) -> str | None:
    """``branch.<branch>.<key>`` from git config, or ``None`` when unset."""
    result = run(repo, "config", "--get", f"branch.{branch}.{key}", check=False)
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def open_change(repo: Path) -> OpenChange | None:
    """The change of the checked-out branch, or ``None`` (base branch, detached, plain branch)."""
    branch = current_branch(repo)
    if branch is None:
        return None
    title = branch_config(repo, branch, CHANGE_TITLE_KEY)
    if title is None:
        return None
    base = branch_config(repo, branch, CHANGE_BASE_KEY) or ""
    return OpenChange(title=title, branch=branch, base_commit=base)


def ref_exists(repo: Path, ref: str) -> bool:
    return run(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0


def slugify(title: str) -> str:
    """A branch name from *title*: lowercase ASCII words joined by ``-``."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:BRANCH_SLUG_MAX_LENGTH].strip("-")
    return slug or "change"


def free_branch_name(repo: Path, title: str) -> str:
    """``slugify(title)``, suffixed ``-2``, ``-3`` ... until no local or origin branch has it."""
    slug = slugify(title)
    candidate = slug
    suffix = 2
    while ref_exists(repo, f"refs/heads/{candidate}") or ref_exists(
        repo, f"refs/remotes/origin/{candidate}"
    ):
        candidate = f"{slug}-{suffix}"
        suffix += 1
    return candidate


def status_paths(repo: Path) -> list[str]:
    """Every path ``git status`` reports (modified, staged, untracked), relative to *repo*."""
    raw = run(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    paths: list[str] = []
    entries = raw.split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC":
            index += 1  # the rename's source path follows as its own entry
    return paths


def is_under(path: str, prefix: str) -> bool:
    """True when the repo-relative *path* is *prefix* or below it (``""`` = whole repo)."""
    if not prefix:
        return True
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def changed_since(repo: Path, base: str, pathspecs: list[str]) -> list[str]:
    """Paths under *pathspecs* that differ from *base*: committed, staged, unstaged or untracked."""
    specs = pathspecs or ["."]
    tracked = run(repo, "diff", "--name-only", "-z", base, "--", *specs).stdout.split("\0")
    untracked = run(
        repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *specs
    ).stdout.split("\0")
    return sorted({path for path in [*tracked, *untracked] if path})


def user_name(repo: Path) -> str:
    """The git identity for the break-glass log: ``name <email>``, either part may be missing."""
    name = run(repo, "config", "user.name", check=False).stdout.strip()
    email = run(repo, "config", "user.email", check=False).stdout.strip()
    if name and email:
        return f"{name} <{email}>"
    return name or email or "unknown"
