"""Local sources of ``kbagent sync report``: git history, GitHub Drift PRs, direct write log.

Everything here reads the working tree or runs a local program (``git``,
``gh``); nothing calls Keboola. Each reader degrades instead of failing: a
tree that is not a git repository, a missing ``gh`` binary or a missing log
file yields an empty answer plus a reason the caller turns into a warning.

Conventions read here (built by other PR-mode slices, #1065):

- A Drift PR branch is named ``kbagent-drift/...`` and its commits start with
  ``drift:``; on GitHub the PR carries the label ``kbagent-drift``.
- ``.keboola/direct-writes.log`` is JSON Lines (owner decision, shared with the
  writer in #1071): one object per line with ``time`` (ISO 8601 UTC),
  ``command``, ``reason``, ``user`` and ``outcome`` (``ok`` or the error code),
  appended after the API call.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..constants import KEBOOLA_DIR_NAME

DIRECT_WRITES_LOG = "direct-writes.log"
DRIFT_LABEL = "kbagent-drift"
DRIFT_BRANCH_PREFIX = "kbagent-drift/"
DRIFT_COMMIT_PREFIX = "drift:"
# A local program that hangs (a credential prompt, a slow remote) must not
# hang the report: every call gets this budget in seconds.
LOCAL_COMMAND_TIMEOUT = 60
GH_PR_LIMIT = 500

_RECORD = "\x1e"
_FIELD = "\x1f"
_FORMAT = f"--format={_RECORD}%H{_FIELD}%an{_FIELD}%ae{_FIELD}%cI{_FIELD}%s"
_MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")
_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class Commit:
    """One commit of the report window.

    Attributes:
        sha: Full commit hash.
        author: Author name.
        email: Author email.
        date: Committer date (ISO 8601, as git prints it).
        subject: First line of the message.
        files: Paths the commit changed, relative to the sync directory.
        merge: True for a merge commit (files are its first-parent diff).
    """

    sha: str
    author: str
    email: str
    date: str
    subject: str
    files: tuple[str, ...] = ()
    merge: bool = False

    @property
    def pr_number(self) -> int | None:
        """The PR a merge commit (``Merge pull request #N``) or squash commit (``... (#N)``) lands."""
        match = (_MERGE_PR if self.merge else _SQUASH_PR).search(self.subject)
        return int(match.group(1)) if match else None

    @property
    def is_drift(self) -> bool:
        """True for a drift commit (``drift:``) or the merge of a ``kbagent-drift/`` branch."""
        if self.subject.strip().lower().startswith(DRIFT_COMMIT_PREFIX):
            return True
        return self.merge and f"/{DRIFT_BRANCH_PREFIX}" in self.subject


@dataclass
class GitHistory:
    """Commits of the window, or why there are none.

    Attributes:
        commits: Non-merge commits that touched the sync directory.
        merges: First-parent merge commits whose diff touched the sync directory.
        unavailable_reason: Set when git could not be read (no git, not a repository).
    """

    commits: list[Commit] = field(default_factory=list)
    merges: list[Commit] = field(default_factory=list)
    unavailable_reason: str | None = None


# Variables that point git at another repository than the one ``cwd`` is in. An
# inherited one (a git hook, a CI wrapper) would make the report read the wrong
# history, so every call runs without them.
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


def _run(runner: Runner, args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _REPOSITORY_ENV}
    env.update(GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    return runner(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=LOCAL_COMMAND_TIMEOUT,
        env=env,
    )


def _parse_log(stdout: str, *, merge: bool) -> list[Commit]:
    """Parse ``git log`` output written with :data:`_FORMAT` and ``--name-only``."""
    commits: list[Commit] = []
    for record in stdout.split(_RECORD):
        if not record.strip():
            continue
        header, _, body = record.partition("\n")
        parts = header.split(_FIELD)
        if len(parts) != 5:
            continue
        sha, author, email, date, subject = parts
        files = tuple(dict.fromkeys(line.strip() for line in body.splitlines() if line.strip()))
        commits.append(Commit(sha, author, email, date, subject, files, merge))
    return commits


def read_git_history(root: Path, since: datetime, runner: Runner = subprocess.run) -> GitHistory:
    """Read the commits since ``since`` that changed something under ``root``.

    Two ``git log`` calls, because a pathspec makes git drop merge commits
    that are identical to one parent (history simplification): the first
    lists the non-merge commits under ``root`` on every path into ``HEAD``,
    the second the first-parent merges with their diff against the first
    parent, limited to ``root`` by ``--relative`` (a merge that changed
    nothing here has no files and is dropped). Paths are relative to ``root``.
    """
    since_arg = f"--since={since.isoformat()}"
    base = ["git", "-c", "core.quotepath=off", "log", since_arg, _FORMAT, "--name-only"]
    try:
        plain = _run(
            runner, [*base, "--no-merges", "--full-history", "--relative", "--", "."], root
        )
        if plain.returncode != 0:
            reason = (plain.stderr or "").strip().splitlines()
            return GitHistory(unavailable_reason=reason[0] if reason else "git log failed")
        merges = _run(runner, [*base, "--merges", "--first-parent", "-m", "--relative"], root)
    except FileNotFoundError:
        return GitHistory(unavailable_reason="git is not installed")
    except subprocess.TimeoutExpired:
        return GitHistory(unavailable_reason="git log timed out")
    merge_commits = _parse_log(merges.stdout, merge=True) if merges.returncode == 0 else []
    return GitHistory(
        commits=_parse_log(plain.stdout, merge=False),
        merges=[c for c in merge_commits if c.files],
    )


def is_shallow(root: Path, runner: Runner = subprocess.run) -> bool:
    """True when ``root`` is in a shallow clone (history is cut, e.g. ``actions/checkout``)."""
    try:
        result = _run(runner, ["git", "rev-parse", "--is-shallow-repository"], root)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


@dataclass
class LastCommits:
    """Newest commit date per path, from one ``git log`` pass.

    Attributes:
        dates: Path prefix -> newest committer date of a commit under it; a
            prefix with no commit is absent.
        unavailable_reason: Set when git could not be read; then ``dates`` is
            empty and must not be read as "never committed".
    """

    dates: dict[str, datetime] = field(default_factory=dict)
    unavailable_reason: str | None = None


def last_commit_dates(
    root: Path, prefixes: list[str], runner: Runner = subprocess.run
) -> LastCommits:
    """Newest commit date under each of ``prefixes`` (paths relative to ``root``).

    One ``git log --name-only`` over the whole history of ``root`` mapped to
    the prefixes in Python: one call however many flows there are, and no
    pathspec per flow (a long command line fails on Windows).
    """
    if not prefixes:
        return LastCommits()
    args = ["git", "-c", "core.quotepath=off", "log", f"--format={_RECORD}%cI", "--name-only"]
    try:
        result = _run(runner, [*args, "--relative", "--", "."], root)
    except FileNotFoundError:
        return LastCommits(unavailable_reason="git is not installed")
    except subprocess.TimeoutExpired:
        return LastCommits(unavailable_reason="git log timed out")
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        return LastCommits(unavailable_reason=lines[0] if lines else "git log failed")
    wanted = set(prefixes)
    dates: dict[str, datetime] = {}
    for record in result.stdout.split(_RECORD):
        header, _, body = record.partition("\n")
        when = parse_time(header)
        if when is None:
            continue
        for line in body.splitlines():
            # Walk the path's own parents instead of every prefix: cost per
            # line is its depth, not the number of flows.
            parts = line.strip().split("/")
            for depth in range(len(parts), 0, -1):
                prefix = "/".join(parts[:depth])
                if prefix in wanted and (prefix not in dates or when > dates[prefix]):
                    dates[prefix] = when
    return LastCommits(dates=dates)


def parse_time(value: Any) -> datetime | None:
    """An ISO 8601 time as an aware UTC datetime; a time without an offset is taken as UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass
class DriftPrCounts:
    """Drift PRs on GitHub (label ``kbagent-drift``), or why they were not counted.

    Attributes:
        checked: True when ``gh`` answered.
        open: PRs open now.
        opened_in_window: PRs created in the window.
        merged_in_window: PRs merged in the window.
        closed_unmerged_in_window: PRs closed without a merge in the window.
        unavailable_reason: Why ``gh`` gave no answer.
    """

    checked: bool = False
    open: int = 0
    opened_in_window: int = 0
    merged_in_window: int = 0
    closed_unmerged_in_window: int = 0
    unavailable_reason: str | None = None
    limit_reached: bool = False
    records: list[dict[str, Any]] = field(default_factory=list, repr=False)


def last_drift_success(root: Path, runner: Runner) -> datetime | None:
    """Return None for an empty successful-run list. An unreadable list is unknown."""
    result = _run(
        runner,
        [
            "gh",
            "run",
            "list",
            "--workflow",
            "kbagent-drift.yml",
            "--status",
            "success",
            "--limit",
            "1",
            "--json",
            "updatedAt,conclusion",
        ],
        root,
    )
    result.check_returncode()
    runs = json.loads(result.stdout)
    if runs == []:
        return None
    if (
        isinstance(runs, list)
        and isinstance(runs[0], dict)
        and runs[0].get("conclusion") == "success"
        and (checked := parse_time(runs[0].get("updatedAt")))
    ):
        return checked
    raise ValueError("Invalid drift run")


def read_drift_prs(root: Path, since: datetime, runner: Runner = subprocess.run) -> DriftPrCounts:
    """Count the ``kbagent-drift`` PRs of the repository ``root`` is in, through ``gh``."""
    args = [
        "gh", "pr", "list", "--label", DRIFT_LABEL, "--state", "all",
        "--limit", str(GH_PR_LIMIT), "--json", "number,state,createdAt,closedAt,mergedAt,url,labels,headRefName,baseRefName,isCrossRepository,body",
    ]  # fmt: skip
    try:
        result = _run(runner, args, root)
    except FileNotFoundError:
        return DriftPrCounts(unavailable_reason="gh is not installed")
    except subprocess.TimeoutExpired:
        return DriftPrCounts(unavailable_reason="gh pr list timed out")
    if result.returncode != 0:
        lines = (result.stderr or "").strip().splitlines()
        return DriftPrCounts(unavailable_reason=lines[0] if lines else "gh pr list failed")
    try:
        prs = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return DriftPrCounts(unavailable_reason="gh pr list returned no JSON")
    if not isinstance(prs, list):
        return DriftPrCounts(unavailable_reason="gh pr list returned no list")
    counts = DriftPrCounts(checked=True, limit_reached=len(prs) >= GH_PR_LIMIT)
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        created, merged, closed = (
            parse_time(pr.get(k)) for k in ("createdAt", "mergedAt", "closedAt")
        )
        counts.records.append(pr)
        counts.open += pr.get("state") == "OPEN"
        counts.opened_in_window += bool(created and created >= since)
        counts.merged_in_window += bool(merged and merged >= since)
        counts.closed_unmerged_in_window += bool(not merged and closed and closed >= since)
    return counts


@dataclass
class DirectWritesLog:
    """Direct writes of the window.

    Attributes:
        present: True when ``.keboola/direct-writes.log`` exists.
        entries: Entries whose ``time`` is in the window, oldest first.
        invalid_lines: Lines that are not a JSON object with a readable ``time``.
    """

    present: bool = False
    entries: list[dict[str, Any]] = field(default_factory=list)
    invalid_lines: int = 0
    unreadable_reason: str | None = None


def read_direct_writes(root: Path, since: datetime) -> DirectWritesLog:
    """Read the direct write entries in the window; a missing file is an empty log.

    Streamed line by line (the log only grows). A file that cannot be read
    (permissions, a directory in its place) is ``unreadable_reason``, never a crash.
    """
    path = root / KEBOOLA_DIR_NAME / DIRECT_WRITES_LOG
    if not path.exists():
        return DirectWritesLog()
    log = DirectWritesLog(present=True)
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                _add_direct_writes_line(log, line, since)
    except OSError as exc:
        return DirectWritesLog(present=True, unreadable_reason=exc.strerror or str(exc))
    log.entries.sort(key=lambda e: e["time"])
    return log


def _add_direct_writes_line(log: DirectWritesLog, line: str, since: datetime) -> None:
    if not line.strip():
        return
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        entry = None
    when = parse_time(entry.get("time")) if isinstance(entry, dict) else None
    if when is None or not isinstance(entry, dict):
        log.invalid_lines += 1
        return
    if when >= since:
        log.entries.append(
            {
                "time": when.isoformat(),
                "command": entry.get("command"),
                "reason": entry.get("reason"),
                "user": entry.get("user"),
                "outcome": entry.get("outcome"),
            }
        )
