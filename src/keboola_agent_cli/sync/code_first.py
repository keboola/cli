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


# Code-first mode governs CLI invocations only (D1): `kbagent serve` routes
# always write to the API, whatever the server's working directory is. The
# CLI's command class sets this for the run of one command; serve never does.
_CLI_INVOCATION: ContextVar[bool] = ContextVar("kbagent_code_first_cli", default=False)


@contextlib.contextmanager
def cli_invocation() -> Iterator[None]:
    """Mark the code inside as one CLI command run, which code-first mode governs."""
    token = _CLI_INVOCATION.set(True)
    try:
        yield
    finally:
        _CLI_INVOCATION.reset(token)


def is_cli_invocation() -> bool:
    """True inside :func:`cli_invocation`; False for serve routes and direct service calls."""
    return _CLI_INVOCATION.get()


@dataclass(frozen=True)
class CodeFirstTree:
    """A sync tree with ``gitops: true``: its root and its manifest."""

    root: Path
    manifest: Manifest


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


def append_break_glass(root: Path, *, command: str, reason: str, user: str) -> Path:
    """Append one ``time<TAB>command<TAB>reason<TAB>user`` line to the break-glass log."""
    path = root / KEBOOLA_DIR_NAME / BREAK_GLASS_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    # One line per write: tabs and newlines in the reason would break it.
    fields = [stamp, command, " ".join(reason.split()), " ".join(user.split())]
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write("\t".join(fields) + "\n")
    return path
