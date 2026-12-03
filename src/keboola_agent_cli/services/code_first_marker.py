"""The code-first project marker (#1065 W17, decision D5 = B).

``sync init --gitops`` writes a Storage branch metadata entry on the project's
default branch, key :data:`~..constants.CODE_FIRST_MARKER_KEY`, whose value is
JSON ``{"repo", "sync_dir", "enabled_at", "enabled_by"}``. Every kbagent write
path reads it -- CLI commands run OUTSIDE the project's code-first tree and
``kbagent serve`` routes -- so a colleague on another machine, or a server,
learns that the project is reviewed in git:

- a governed command (``GOVERNED_OPERATIONS``) refuses with ``CODE_FIRST_PROJECT``
  (HTTP 409 over REST), unless the CLI gets ``--direct --reason``;
- any other write gets a ``NOT_GOVERNED`` warning (a ``Kbagent-Warnings``
  header over REST).

The marker is a guard rail, not security (D1): a token can still write
through the Storage API, an older kbagent ignores it, and anyone with a write
token can delete the entry.

The read is one GET with a short timeout and no retry, cached per process
(:data:`~..constants.CODE_FIRST_MARKER_CACHE_SECONDS`, which matters only for
``kbagent serve``). A failed read never blocks: the lookup says ``unknown`` and
the write goes on (fail open), because a guard rail that a Storage outage turns
into an outage of every write is worse than one that is briefly silent.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..constants import CODE_FIRST_MARKER_CACHE_SECONDS, CODE_FIRST_MARKER_KEY
from ..models import ProjectConfig

# A `--direct` write outside the tree of a marked project: no break-glass log
# file exists there, so the warning says where the write will show up instead.
MARKER_UNKNOWN_CODE = "CODE_FIRST_MARKER_UNKNOWN"
# `sync init --gitops`: the marker could not be written (the tree is set up).
MARKER_NOT_WRITTEN_CODE = "CODE_FIRST_MARKER_NOT_WRITTEN"
# `sync init --gitops`: the project's marker named another repository or directory.
MARKER_REPLACED_CODE = "CODE_FIRST_MARKER_REPLACED"

_URL_USERINFO = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@]*@")


@dataclass(frozen=True)
class ProjectMarker:
    """The marker value: where the project's code-first tree lives."""

    repo: str
    sync_dir: str
    enabled_at: str = ""
    enabled_by: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "repo": self.repo,
            "sync_dir": self.sync_dir,
            "enabled_at": self.enabled_at,
            "enabled_by": self.enabled_by,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)

    @classmethod
    def parse(cls, value: object) -> ProjectMarker:
        """The marker of a metadata value; an unreadable value is still a marker.

        Anyone may have set the key by hand. Its presence is the signal, so a
        value that is not the expected JSON gives a marker whose ``repo`` says so
        rather than no marker at all.
        """
        try:
            data = json.loads(value) if isinstance(value, str) else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            return cls(repo="(unreadable marker value)", sync_dir="")
        return cls(
            repo=str(data.get("repo") or ""),
            sync_dir=str(data.get("sync_dir") or ""),
            enabled_at=str(data.get("enabled_at") or ""),
            enabled_by=str(data.get("enabled_by") or ""),
        )

    def where(self) -> str:
        """``repo`` (``sync_dir``), for messages."""
        repo = self.repo or "(no git remote recorded)"
        return f"{repo} ({self.sync_dir})" if self.sync_dir not in ("", ".") else repo


@dataclass(frozen=True)
class MarkerLookup:
    """One marker read: the marker, none, or ``error`` when the read failed (unknown)."""

    marker: ProjectMarker | None
    error: str | None = None
    metadata_id: str | None = None

    @property
    def known(self) -> bool:
        return self.error is None


def lookup_marker(client: Any) -> MarkerLookup:
    """Read the marker with *client* (uncached). Never raises: a failure is ``error``."""
    try:
        entries = client.list_default_branch_metadata_once()
    except Exception as exc:
        return MarkerLookup(marker=None, error=str(getattr(exc, "message", exc)) or "read failed")
    if not isinstance(entries, list):
        return MarkerLookup(marker=None, error="the branch metadata listing is not a list")
    return find_marker(entries)


def find_marker(entries: list[Any]) -> MarkerLookup:
    """The marker entry of a branch metadata listing (an empty value is no marker)."""
    for entry in entries:
        if isinstance(entry, dict) and entry.get("key") == CODE_FIRST_MARKER_KEY:
            value = entry.get("value")
            if value in (None, ""):
                return MarkerLookup(marker=None)
            return MarkerLookup(marker=ProjectMarker.parse(value), metadata_id=str(entry.get("id")))
    return MarkerLookup(marker=None)


def _fetch(project: ProjectConfig, client_factory: Callable[[str, str], Any]) -> MarkerLookup:
    """One uncached read for *project*; the client is closed after it."""
    try:
        client = client_factory(project.stack_url, project.token)
    except Exception as exc:
        return MarkerLookup(marker=None, error=str(getattr(exc, "message", exc)))
    with client:
        return lookup_marker(client)


_CACHE: dict[tuple[str, str], tuple[float, MarkerLookup]] = {}
_CACHE_LOCK = threading.Lock()


def _cache_key(project: ProjectConfig) -> tuple[str, str]:
    stack = project.stack_url.rstrip("/").lower()
    if project.project_id is not None:
        return stack, f"id:{project.project_id}"
    # In memory only; never written anywhere.
    return stack, "token:" + hashlib.sha256(project.token.encode()).hexdigest()[:16]


def read_marker(project: ProjectConfig, client_factory: Callable[[str, str], Any]) -> MarkerLookup:
    """The marker of *project*, read at most once per cache period in this process.

    A failed read is cached too, so a Storage outage costs one bounded attempt
    per period, not one per request.
    """
    key = _cache_key(project)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < CODE_FIRST_MARKER_CACHE_SECONDS:
            return hit[1]
    lookup = _fetch(project, client_factory)
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), lookup)
    return lookup


def forget_marker(project: ProjectConfig) -> None:
    """Drop the cached read of *project* (after this process wrote or removed it)."""
    with _CACHE_LOCK:
        _CACHE.pop(_cache_key(project), None)


def clear_marker_cache() -> None:
    """Drop every cached read (tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# Writing and removing it (`sync init --gitops` / `--no-gitops`)
# ---------------------------------------------------------------------------


def safe_remote_url(url: str) -> str:
    """*url* without the user and password an https remote may carry."""
    return _URL_USERINFO.sub(r"\g<scheme>", url.strip())


def marker_for_tree(project_root: Path) -> ProjectMarker:
    """The marker that describes the code-first tree at *project_root* (from git)."""
    from ..sync import git_change

    repo = git_change.toplevel(project_root)
    remote = git_change.run(repo, "remote", "get-url", "origin", check=False)
    try:
        sync_dir = project_root.resolve().relative_to(repo).as_posix() or "."
    except ValueError:
        sync_dir = project_root.as_posix()
    return ProjectMarker(
        repo=safe_remote_url(remote.stdout) if remote.returncode == 0 else "",
        sync_dir=sync_dir,
        enabled_at=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        enabled_by=git_change.user_name(repo),
    )


def _same_place(a: ProjectMarker, b: ProjectMarker) -> bool:
    return (a.repo, a.sync_dir) == (b.repo, b.sync_dir)


def set_marker(client: Any, wanted: ProjectMarker) -> dict[str, Any]:
    """Write *wanted* unless the project already names the same tree.

    Returns the ``marker`` key of the ``sync init`` result: ``status``
    ``written`` / ``unchanged`` / ``replaced`` (``previous`` = the old value) /
    ``failed`` (``error``), and ``value``. Never raises: the tree is already set
    up, so a failed write is a warning for the caller to show.
    """
    current = lookup_marker(client)
    if current.marker is not None and _same_place(current.marker, wanted):
        return {"status": "unchanged", "value": current.marker.to_dict()}
    try:
        client.set_branch_metadata([(CODE_FIRST_MARKER_KEY, wanted.to_json())], "default")
    except Exception as exc:
        return {"status": "failed", "value": None, "error": str(getattr(exc, "message", exc))}
    result: dict[str, Any] = {"status": "written", "value": wanted.to_dict()}
    if current.marker is not None:
        result["status"] = "replaced"
        result["previous"] = current.marker.to_dict()
    return result


def remove_marker(client: Any) -> dict[str, Any]:
    """Delete the marker. ``status`` ``removed`` / ``absent`` / ``failed`` (``error``)."""
    current = lookup_marker(client)
    if not current.known:
        return {"status": "failed", "value": None, "error": current.error}
    if current.marker is None or not current.metadata_id:
        return {"status": "absent", "value": None}
    try:
        client.delete_branch_metadata(current.metadata_id, "default")
    except Exception as exc:
        return {"status": "failed", "value": None, "error": str(getattr(exc, "message", exc))}
    return {"status": "removed", "value": None, "previous": current.marker.to_dict()}


def apply_marker(
    client_factory: Callable[[str, str], Any],
    project: ProjectConfig,
    project_root: Path,
    gitops: bool,
) -> dict[str, Any]:
    """``sync init --gitops`` writes the marker, ``--no-gitops`` removes it.

    Runs after the manifest is saved; never raises (``status: failed`` with
    ``error`` instead), so the local setup is reported even when the project
    write fails.
    """
    try:
        wanted = marker_for_tree(project_root) if gitops else None
        with client_factory(project.stack_url, project.token) as client:
            result = set_marker(client, wanted) if wanted is not None else remove_marker(client)
    except Exception as exc:
        result = {"status": "failed", "value": None, "error": str(getattr(exc, "message", exc))}
    forget_marker(project)
    return result


def gitops_status(
    project: ProjectConfig,
    alias: str,
    client_factory: Callable[[str, str], Any],
    directory: Path | None,
) -> dict[str, Any]:
    """``sync gitops-status``: the project marker, fresh, and the local tree at *directory*.

    Raises:
        KeboolaApiError: the metadata read failed (unlike a write's guard, a
            status read reports the failure).
    """
    from ..sync.code_first import find_sync_root
    from ..sync.manifest import load_manifest

    with client_factory(project.stack_url, project.token) as client:
        lookup = find_marker(client.list_branch_metadata("default"))
    forget_marker(project)
    marker = lookup.marker
    tree: dict[str, Any] | None = None
    root = find_sync_root(directory) if directory is not None else None
    if root is not None:
        try:
            manifest = load_manifest(root)
            gitops = bool(manifest.gitops)
            same_project = manifest.project.id == project.project_id
        except (OSError, ValueError):
            gitops, same_project = False, False
        tree = {"directory": str(root), "gitops": gitops, "same_project": same_project}
        if marker is not None:
            try:
                here = marker_for_tree(root)
                tree["matches_marker"] = _same_place(here, marker)
            except Exception:  # not a git repository: cannot match
                tree["matches_marker"] = False
    return {
        "project_alias": alias,
        "project_id": project.project_id,
        "marker_key": CODE_FIRST_MARKER_KEY,
        "code_first": marker is not None,
        "marker": marker.to_dict() if marker is not None else None,
        "tree": tree,
    }
