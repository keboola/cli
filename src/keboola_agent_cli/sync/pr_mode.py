"""Finding a PR-mode tree (#1065).

A sync tree whose ``.keboola/manifest.json`` has ``prMode: true`` is
*PR mode*: kbagent's PR-mode write commands write its files, and the
change reaches Keboola only through a reviewed pull request and ``sync push``.
This module finds such a tree from a working directory and keeps its
direct write log; it never talks to the API.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..constants import KEBOOLA_DIR_NAME, MANIFEST_FILENAME
from ..models import ProjectConfig
from .manifest import LegacyPrModeManifestError, Manifest, load_manifest

DIRECT_WRITES_LOG = "direct-writes.log"
# The `warnings[]` code of a `--direct` write in a PR-mode tree.
DIRECT_WRITE_CODE = "DIRECT_WRITE"
# The `warnings[]` code of any other write command run inside a PR-mode tree.
NOT_VIA_PR_CODE = "NOT_VIA_PR"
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
class PrModeTree:
    """A sync tree with ``prMode: true``: its root and its manifest."""

    root: Path
    manifest: Manifest


def current_dir() -> Path | None:
    """The working directory, or ``None`` when it was deleted under the process."""
    try:
        return Path.cwd()
    except OSError:
        return None


# PR mode governs CLI invocations only (D1): `kbagent serve` routes
# always write to the API, whatever the server's working directory is. The
# CLI's command class sets this for the run of one command; serve never does.
_CLI_INVOCATION: ContextVar[bool] = ContextVar("kbagent_pr_mode_cli", default=False)
# The trees looked up during one CLI command, by start directory: the
# NOT_VIA_PR check and the sink share one manifest read per command.
_TREE_CACHE: ContextVar[dict[str, PrModeTree | None] | None] = ContextVar(
    "kbagent_pr_mode_trees", default=None
)


# The registered alias of the PR-mode tree's project, when the command runs
# inside such a tree: the default project of the command (#1065, W20).
_TREE_ALIAS: ContextVar[str | None] = ContextVar("kbagent_pr_mode_alias", default=None)


@contextlib.contextmanager
def cli_invocation() -> Iterator[None]:
    """Mark the code inside as one CLI command run, which PR mode governs."""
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
    """Make *alias* (the PR-mode tree's project) the default project of this CLI command."""
    if is_cli_invocation():
        _TREE_ALIAS.set(alias)


def tree_alias() -> str | None:
    """The default project the PR-mode tree gave this CLI command, or ``None``."""
    return _TREE_ALIAS.get() if is_cli_invocation() else None


def is_cli_invocation() -> bool:
    """True inside :func:`cli_invocation`; False for serve routes and direct service calls."""
    return _CLI_INVOCATION.get()


# A `kbagent serve` request (#1065 W17): no local tree governs it, but the
# project marker does -- a PR-mode route refuses a PR-mode project, any other
# write route gets a NOT_VIA_PR warning header. Set by the server's response
# middleware for each request; an SDK caller or a test calling a service has none.
_SERVE_REQUEST: ContextVar[bool] = ContextVar("kbagent_pr_mode_serve", default=False)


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


def find_pr_mode_tree(start: Path, *, legacy_ok: bool = False) -> PrModeTree | None:
    """The PR-mode tree at or above *start*, or ``None``.

    ``None`` also when the nearest manifest is not in PR mode or cannot be
    read: an unreadable manifest is reported by the sync commands, and a
    write command outside PR mode must behave exactly as before. A manifest
    with the 1.5.0 beta key ``gitops`` raises ``LegacyPrModeManifestError``,
    unless ``legacy_ok`` (``sync init``, the repair): then it is the beta's
    PR-mode tree, so its project is the command's default as usual.
    """
    root = find_sync_root(start)
    if root is None:
        return None
    try:
        manifest = load_manifest(root)
    except LegacyPrModeManifestError:
        if not legacy_ok:
            raise
        return PrModeTree(root=root, manifest=load_manifest(root, drop_legacy_pr_mode=True))
    except (OSError, ValueError):
        return None
    return PrModeTree(root=root, manifest=manifest) if manifest.pr_mode else None


def cached_pr_mode_tree(start: Path) -> PrModeTree | None:
    """:func:`find_pr_mode_tree`, looked up once per CLI command and start directory."""
    cache = _TREE_CACHE.get()
    if cache is None:
        return find_pr_mode_tree(start)
    key = str(start)
    if key not in cache:
        cache[key] = find_pr_mode_tree(start)
    return cache[key]


def is_change_branch(manifest: Manifest, root: Path, git_branch: str) -> bool:
    """True when *git_branch* is a ``kbagent change`` branch of a PR-mode tree.

    Such a branch without a dev-branch link targets production: the PR-mode
    commands write the production tree there, and ``sync`` reads it the same
    way. Any other unlinked branch stays an error for the sync commands.
    """
    if not manifest.pr_mode:
        return False
    from .git_change import CHANGE_TITLE_KEY, branch_config

    return branch_config(root, git_branch, CHANGE_TITLE_KEY) is not None


def _host(url: str) -> str:
    return url.replace("https://", "").replace("http://", "").rstrip("/").lower()


def tree_matches_project(tree: PrModeTree, project: ProjectConfig) -> bool | None:
    """Whether *project* is the tree's project; ``None`` when it cannot be told offline.

    A project registered without a stored ``project_id`` is matched by its
    stack only; the caller verifies its token when it needs certainty.
    """
    if _host(tree.manifest.project.api_host) != _host(project.stack_url):
        return False
    if project.project_id is None:
        return None
    return project.project_id == tree.manifest.project.id


def direct_writes_log(root: Path) -> Path:
    """The direct write log of the tree at *root*."""
    return root / KEBOOLA_DIR_NAME / DIRECT_WRITES_LOG


def append_direct_writes(root: Path, *, command: str, reason: str, user: str, outcome: str) -> Path:
    """Append one JSON Lines entry to the direct write log, after the write.

    Keys: ``time`` (ISO 8601 UTC), ``command``, ``reason``, ``user`` and
    ``outcome`` (``ok`` or the error code of the failed write). One object
    per line, so ``json.dumps`` escapes any newline in the reason.
    """
    path = direct_writes_log(root)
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


# Characters with a meaning in GitHub Markdown; escaped in text from the PR.
# Only what can start markup inside one table cell: emphasis, code, links and
# images (a `[`), strikethrough and the cell separator. Parentheses, `#`, `+`
# and `!` alone render as text there.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]~|])")


def markdown_cell(text: Any) -> str:
    """Text for one Markdown line or table cell, safe to post as a PR comment.

    Config names come from the pull request itself, so they are shown as
    text, never as markup: HTML is entity-escaped (no tag, and no hidden
    ``<!-- kbagent-sync-plan -->`` marker), every Markdown character is
    backslash-escaped (no link, image, emphasis or heading), a pipe or a line
    break cannot end a table cell, and ``@`` cannot mention a GitHub user or
    team (a zero-width space follows it).
    """
    text = str(text).replace("\r", " ").replace("\n", " ")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MARKDOWN_SPECIAL.sub(r"\\\1", text)
    return text.replace("@", "@\u200b")
