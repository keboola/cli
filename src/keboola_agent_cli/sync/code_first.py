"""Finding a code-first sync tree (#1065).

A sync tree whose ``.keboola/manifest.json`` has ``gitops: true`` is
*code-first*: kbagent's governed write commands write its files, and the
change reaches Keboola only through a reviewed pull request and ``sync push``.
This module finds such a tree from a working directory and keeps its
break-glass log; it never talks to the API.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ..constants import KEBOOLA_DIR_NAME, MANIFEST_FILENAME
from ..models import ProjectConfig
from .manifest import Manifest, load_manifest

BREAK_GLASS_LOG = "break-glass.log"
# The `warnings[]` code of a `--direct` write in a code-first tree.
BREAK_GLASS_CODE = "BREAK_GLASS_WRITE"
# The `warnings[]` code of any other write command run inside a code-first tree.
NOT_GOVERNED_CODE = "NOT_GOVERNED"
# A local write got --change-description, which the local files cannot keep.
CHANGE_DESCRIPTION_IGNORED_CODE = "CHANGE_DESCRIPTION_IGNORED"
# `change finish` pushed the branch, but no pull request was opened (no gh, or gh failed).
GH_PR_NOT_OPENED_CODE = "GH_PR_NOT_OPENED"
# `change create --with-dev-branch` created the change but linked no Keboola dev branch.
DEV_BRANCH_NOT_LINKED_CODE = "DEV_BRANCH_NOT_LINKED"
# A change edits OWNERS.yml or the CODEOWNERS file: it changes who must review
# (`change finish` warning, a line in the PR body and in `sync plan` markdown).
OWNERSHIP_FILES_CHANGED_CODE = "OWNERSHIP_FILES_CHANGED"
OWNERSHIP_LINE = "Changes who must review: OWNERS.yml / CODEOWNERS"


@dataclass(frozen=True)
class CodeFirstTree:
    """A sync tree with ``gitops: true``: its root and its manifest."""

    root: Path
    manifest: Manifest


def current_dir() -> Path | None:
    """The working directory, or ``None`` when it was deleted under the process."""
    try:
        return Path.cwd()
    except OSError:
        return None


# Code-first mode governs CLI invocations only (D1): `kbagent serve` routes
# always write to the API, whatever the server's working directory is. The
# CLI's command class sets this for the run of one command; serve never does.
_CLI_INVOCATION: ContextVar[bool] = ContextVar("kbagent_code_first_cli", default=False)
# The trees looked up during one CLI command, by start directory: the
# NOT_GOVERNED check and the sink share one manifest read per command.
_TREE_CACHE: ContextVar[dict[str, CodeFirstTree | None] | None] = ContextVar(
    "kbagent_code_first_trees", default=None
)


# The registered alias of the code-first tree's project, when the command runs
# inside such a tree: the default project of the command (#1065, W20).
_TREE_ALIAS: ContextVar[str | None] = ContextVar("kbagent_code_first_alias", default=None)


@contextlib.contextmanager
def cli_invocation() -> Iterator[None]:
    """Mark the code inside as one CLI command run, which code-first mode governs."""
    token = _CLI_INVOCATION.set(True)
    cache_token = _TREE_CACHE.set({})
    alias_token = _TREE_ALIAS.set(None)
    try:
        yield
    finally:
        _TREE_ALIAS.reset(alias_token)
        _TREE_CACHE.reset(cache_token)
        _CLI_INVOCATION.reset(token)


def set_tree_alias(alias: str | None) -> None:
    """Make *alias* (the code-first tree's project) the default project of this CLI command."""
    if is_cli_invocation():
        _TREE_ALIAS.set(alias)


def tree_alias() -> str | None:
    """The default project the code-first tree gave this CLI command, or ``None``."""
    return _TREE_ALIAS.get() if is_cli_invocation() else None


def is_cli_invocation() -> bool:
    """True inside :func:`cli_invocation`; False for serve routes and direct service calls."""
    return _CLI_INVOCATION.get()


# A `kbagent serve` request (#1065 W17): no local tree governs it, but the
# project marker does -- a governed route refuses a code-first project, any other
# write route gets a NOT_GOVERNED warning header. Set by the server's response
# middleware for each request; an SDK caller or a test calling a service has none.
_SERVE_REQUEST: ContextVar[bool] = ContextVar("kbagent_code_first_serve", default=False)


def mark_serve_request() -> None:
    """Mark the running ``kbagent serve`` request (its task; the route inherits it)."""
    _SERVE_REQUEST.set(True)


def is_serve_request() -> bool:
    """True while a ``kbagent serve`` request runs (see :func:`mark_serve_request`)."""
    return _SERVE_REQUEST.get()


def find_sync_root(start: Path) -> Path | None:
    """The nearest directory at or above *start* that holds ``.keboola/manifest.json``."""
    try:
        current = start.resolve()
    except (OSError, RuntimeError):
        return None
    for candidate in (current, *current.parents):
        if (candidate / KEBOOLA_DIR_NAME / MANIFEST_FILENAME).is_file():
            return candidate
    return None


def find_code_first_tree(start: Path) -> CodeFirstTree | None:
    """The code-first tree at or above *start*, or ``None``.

    ``None`` also when the nearest manifest is not code-first or cannot be
    read: an unreadable manifest is reported by the sync commands, and a
    write command outside code-first mode must behave exactly as before.
    """
    root = find_sync_root(start)
    if root is None:
        return None
    try:
        manifest = load_manifest(root)
    except (OSError, ValueError):
        return None
    return CodeFirstTree(root=root, manifest=manifest) if manifest.gitops else None


def cached_code_first_tree(start: Path) -> CodeFirstTree | None:
    """:func:`find_code_first_tree`, looked up once per CLI command and start directory."""
    cache = _TREE_CACHE.get()
    if cache is None:
        return find_code_first_tree(start)
    key = str(start)
    if key not in cache:
        cache[key] = find_code_first_tree(start)
    return cache[key]


def is_change_branch(manifest: Manifest, root: Path, git_branch: str) -> bool:
    """True when *git_branch* is a ``kbagent change`` branch of a code-first tree.

    Such a branch without a dev-branch link targets production: the governed
    commands write the production tree there, and ``sync`` reads it the same
    way. Any other unlinked branch stays an error for the sync commands.
    """
    if not manifest.gitops:
        return False
    from .git_change import CHANGE_TITLE_KEY, branch_config

    return branch_config(root, git_branch, CHANGE_TITLE_KEY) is not None


def _host(url: str) -> str:
    return url.replace("https://", "").replace("http://", "").rstrip("/").lower()


def tree_matches_project(tree: CodeFirstTree, project: ProjectConfig) -> bool | None:
    """Whether *project* is the tree's project; ``None`` when it cannot be told offline.

    A project registered without a stored ``project_id`` is matched by its
    stack only; the caller verifies its token when it needs certainty.
    """
    if _host(tree.manifest.project.api_host) != _host(project.stack_url):
        return False
    if project.project_id is None:
        return None
    return project.project_id == tree.manifest.project.id


def break_glass_log(root: Path) -> Path:
    """The break-glass log of the tree at *root*."""
    return root / KEBOOLA_DIR_NAME / BREAK_GLASS_LOG


def append_break_glass(root: Path, *, command: str, reason: str, user: str, outcome: str) -> Path:
    """Append one JSON Lines entry to the break-glass log, after the write.

    Keys: ``time`` (ISO 8601 UTC), ``command``, ``reason``, ``user`` and
    ``outcome`` (``ok`` or the error code of the failed write). One object
    per line, so ``json.dumps`` escapes any newline in the reason.
    """
    path = break_glass_log(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "time": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "command": command,
        "reason": reason.strip(),
        "user": user,
        "outcome": outcome,
    }
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path
