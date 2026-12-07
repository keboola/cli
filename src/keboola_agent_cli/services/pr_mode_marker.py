"""The PR-mode project marker (#1065 W17, decision D5 = B).

``sync init --pr-mode`` writes a Storage branch metadata entry on the project's
default branch, key :data:`~..constants.PR_MODE_MARKER_KEY`, whose value is
JSON ``{"repo", "sync_dir", "enabled_at", "enabled_by"}``. Every kbagent write
path reads it -- CLI commands run OUTSIDE the project's PR-mode tree and
``kbagent serve`` routes -- so a colleague on another machine, or a server,
learns that the project is reviewed in git:

- a PR-mode command (``PR_MODE_OPERATIONS``) refuses with ``PR_MODE_PROJECT``
  (HTTP 409 over REST), unless the CLI gets ``--direct --reason``;
- any other write gets a ``NOT_GOVERNED`` warning (a ``Kbagent-Warnings``
  header over REST).

The marker is a guard rail, not security (D1): a token can still write
through the Storage API, an older kbagent ignores it, and anyone with a write
token can delete the entry.

The read is one GET with a short timeout and no retry, cached per process
(:data:`~..constants.PR_MODE_MARKER_CACHE_SECONDS`, which matters only for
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
from urllib.parse import urlsplit

from ..constants import (
    LEGACY_PR_MODE_MARKER_KEY,
    PR_MODE_MARKER_CACHE_SECONDS,
    PR_MODE_MARKER_FAILURE_CACHE_SECONDS,
    PR_MODE_MARKER_KEY,
)
from ..models import ProjectConfig

# A `--direct` write outside the tree of a marked project: no direct write log
# file exists there, so the warning says where the write will show up instead.
MARKER_UNKNOWN_CODE = "PR_MODE_MARKER_UNKNOWN"
# `sync init --pr-mode`: the marker could not be written (the tree is set up).
MARKER_NOT_WRITTEN_CODE = "PR_MODE_MARKER_NOT_WRITTEN"
# `sync init --pr-mode`: the project's marker named another repository or directory.
MARKER_REPLACED_CODE = "PR_MODE_MARKER_REPLACED"

# The marker value is untrusted input (any write token can set the key), so
# every field must match a strict shape before kbagent shows or compares it.
_HOST = r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+"
_SEGMENT = r"[A-Za-z0-9_.-]{1,100}"
# host/owner/repo (GitLab subgroups: up to five path segments).
REPO_PATTERN = re.compile(rf"^{_HOST}/{_SEGMENT}(?:/{_SEGMENT}){{1,4}}$")
_SYNC_DIR = re.compile(r"^(?:\.|[A-Za-z0-9_. -]{1,100}(?:/[A-Za-z0-9_. -]{1,100}){0,9})$")
_ENABLED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_ENABLED_BY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_VALUE_CHARS = 2000
_REMOTE_SCHEMES = frozenset({"http", "https", "ssh", "git", "git+ssh"})
# scp-like SSH remote: [user@]host:path (not a Windows drive: the host needs a dot).
_SCP_REMOTE = re.compile(
    r"^(?:[A-Za-z0-9_.-]+@)?(?P<host>[A-Za-z0-9.-]+\.[A-Za-z0-9.-]+):(?P<path>[^/\\].*)$"
)
# Who enabled it is not recorded (nothing personal in project metadata).
ENABLED_BY = "kbagent"


def normalize_repo(url: str) -> str:
    """``host/owner/repo`` of a git remote URL, or ``""`` when it is not one.

    HTTPS, ``ssh://`` and scp-like SSH (``git@host:owner/repo.git``) remotes of
    one repository give the same value: lower-case host, no user, password,
    port, query, fragment or ``.git``, lower case. A local path gives ``""``.
    """
    url = url.strip()
    if "://" in url:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            return ""
        if parts.scheme.lower() not in _REMOTE_SCHEMES:
            return ""
        path = parts.path
    else:
        match = _SCP_REMOTE.match(url)
        if match is None:
            return ""
        host, path = match.group("host").lower(), match.group("path")
    path = path.strip("/")
    path = path.removesuffix(".git")
    # Lower case throughout: GitHub and GitLab paths are case-insensitive.
    candidate = f"{host}/{path}".lower()
    return candidate if REPO_PATTERN.match(candidate) else ""


@dataclass(frozen=True)
class ProjectMarker:
    """The marker value: where the project's PR-mode tree lives."""

    repo: str
    sync_dir: str
    enabled_at: str = ""
    enabled_by: str = ""
    # False: the key is set but its value is not a valid marker (still a marker).
    valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "sync_dir": self.sync_dir,
            "enabled_at": self.enabled_at,
            "enabled_by": self.enabled_by,
            "valid": self.valid,
        }

    def to_json(self) -> str:
        data = {k: v for k, v in self.to_dict().items() if k != "valid"}
        return json.dumps(data, sort_keys=True, ensure_ascii=False)

    @classmethod
    def parse(cls, value: object) -> ProjectMarker:
        """The marker of a metadata value, validated strictly; an invalid one is still a marker.

        The value is untrusted (any write token can set the key). Its presence
        is the signal, so a value that is not exactly the expected shape --
        JSON object, only the four keys, each a string matching its pattern
        (``repo`` a normalized ``host/owner/repo`` or empty), at most
        2000 characters -- gives an INVALID marker: no field of it is kept, so
        none is ever shown or compared.
        """
        invalid = cls(repo="", sync_dir="", valid=False)
        if not isinstance(value, str) or len(value) > _MAX_VALUE_CHARS:
            return invalid
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            return invalid
        if not isinstance(data, dict) or not set(data) <= {
            "repo",
            "sync_dir",
            "enabled_at",
            "enabled_by",
        }:
            return invalid
        fields = {
            key: data.get(key, "") for key in ("repo", "sync_dir", "enabled_at", "enabled_by")
        }
        if not all(isinstance(v, str) for v in fields.values()):
            return invalid
        checks = (
            fields["repo"] == "" or REPO_PATTERN.match(fields["repo"]),
            _SYNC_DIR.match(fields["sync_dir"]) and ".." not in fields["sync_dir"].split("/"),
            fields["enabled_at"] == "" or _ENABLED_AT.match(fields["enabled_at"]),
            fields["enabled_by"] == "" or _ENABLED_BY.match(fields["enabled_by"]),
        )
        if not all(checks):
            return invalid
        return cls(**fields)

    def where(self) -> str:
        """``host/owner/repo`` (``sync_dir``), for messages: validated fields only."""
        if not self.valid:
            return "a marker whose value is not valid"
        repo = self.repo or "no git remote recorded"
        return f"{repo} ({self.sync_dir})" if self.sync_dir not in ("", ".") else repo


@dataclass(frozen=True)
class MarkerLookup:
    """One marker read: the marker, none, or ``error`` when the read failed (unknown)."""

    marker: ProjectMarker | None
    error: str | None = None
    metadata_id: str | None = None
    # The listing also holds the 1.5.0 beta key ``KBC.kbagent.codeFirst``
    # (``sync doctor`` warns; nothing else reads it).
    legacy_present: bool = False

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
    legacy = any(
        isinstance(entry, dict) and entry.get("key") == LEGACY_PR_MODE_MARKER_KEY
        for entry in entries
    )
    for entry in entries:
        if isinstance(entry, dict) and entry.get("key") == PR_MODE_MARKER_KEY:
            value = entry.get("value")
            if value in (None, ""):
                return MarkerLookup(marker=None, legacy_present=legacy)
            return MarkerLookup(
                marker=ProjectMarker.parse(value),
                metadata_id=str(entry.get("id")),
                legacy_present=legacy,
            )
    return MarkerLookup(marker=None, legacy_present=legacy)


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
# One in-flight read per project: concurrent `kbagent serve` requests that miss
# the cache wait for the first read instead of sending their own.
_FLIGHT_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _cache_key(project: ProjectConfig) -> tuple[str, str]:
    stack = project.stack_url.rstrip("/").lower()
    if project.project_id is not None:
        return stack, f"id:{project.project_id}"
    # In memory only; never written anywhere.
    return stack, "token:" + hashlib.sha256(project.token.encode()).hexdigest()[:16]


def _cached(key: tuple[str, str]) -> MarkerLookup | None:
    hit = _CACHE.get(key)
    if hit is None:
        return None
    ttl = PR_MODE_MARKER_CACHE_SECONDS if hit[1].known else PR_MODE_MARKER_FAILURE_CACHE_SECONDS
    return hit[1] if time.monotonic() - hit[0] < ttl else None


def read_marker(project: ProjectConfig, client_factory: Callable[[str, str], Any]) -> MarkerLookup:
    """The marker of *project*, read at most once per cache period in this process.

    A read is kept :data:`PR_MODE_MARKER_CACHE_SECONDS`; a failed read only
    :data:`PR_MODE_MARKER_FAILURE_CACHE_SECONDS`, so a Storage blip costs one
    bounded attempt per short period and a marker is not ignored for long. One
    read per project is in flight at a time (single flight).
    """
    key = _cache_key(project)
    with _CACHE_LOCK:
        hit = _cached(key)
        if hit is not None:
            return hit
        flight = _FLIGHT_LOCKS.setdefault(key, threading.Lock())
    with flight:
        with _CACHE_LOCK:
            hit = _cached(key)  # another thread read it while this one waited
        if hit is not None:
            return hit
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
# Writing and removing it (`sync init --pr-mode` / `--no-pr-mode`)
# ---------------------------------------------------------------------------


def marker_for_tree(project_root: Path) -> ProjectMarker:
    """The marker that describes the PR-mode tree at *project_root* (from git)."""
    from ..sync import git_change

    repo = git_change.toplevel(project_root)
    remote = git_change.run(repo, "remote", "get-url", "origin", check=False)
    try:
        sync_dir = project_root.resolve().relative_to(repo).as_posix() or "."
    except ValueError:
        sync_dir = project_root.as_posix()
    return ProjectMarker(
        repo=normalize_repo(remote.stdout) if remote.returncode == 0 else "",
        sync_dir=sync_dir,
        enabled_at=dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        enabled_by=ENABLED_BY,
    )


def _same_place(a: ProjectMarker, b: ProjectMarker) -> bool:
    """Both valid and naming the same normalized repository and sync directory."""
    return a.valid and b.valid and (a.repo.lower(), a.sync_dir) == (b.repo.lower(), b.sync_dir)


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
        client.set_branch_metadata([(PR_MODE_MARKER_KEY, wanted.to_json())], "default")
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


def remove_legacy_marker(client: Any) -> dict[str, Any]:
    """Delete a leftover beta marker (``KBC.kbagent.codeFirst``) of the project.

    Returns ``{"key", "status"}`` with ``status`` ``removed`` / ``absent`` /
    ``failed`` (``error``). Never raises.
    """
    result: dict[str, Any] = {"key": LEGACY_PR_MODE_MARKER_KEY}
    try:
        entries = client.list_default_branch_metadata_once()
        ids = [
            str(entry.get("id"))
            for entry in (entries if isinstance(entries, list) else [])
            if isinstance(entry, dict) and entry.get("key") == LEGACY_PR_MODE_MARKER_KEY
        ]
        for metadata_id in ids:
            client.delete_branch_metadata(metadata_id, "default")
    except Exception as exc:
        return {**result, "status": "failed", "error": str(getattr(exc, "message", exc))}
    return {**result, "status": "removed" if ids else "absent"}


def apply_marker(
    client_factory: Callable[[str, str], Any],
    project: ProjectConfig,
    project_root: Path,
    pr_mode: bool,
) -> dict[str, Any]:
    """``sync init --pr-mode`` writes the marker, ``--no-pr-mode`` removes it.

    Both also delete a leftover beta marker ``KBC.kbagent.codeFirst``; the
    result's ``legacy_marker`` says what happened to it. Runs after the
    manifest is saved; never raises (``status: failed`` with ``error``
    instead), so the local setup is reported even when the project write fails.
    """
    legacy: dict[str, Any] | None = None
    try:
        wanted = marker_for_tree(project_root) if pr_mode else None
        with client_factory(project.stack_url, project.token) as client:
            result = set_marker(client, wanted) if wanted is not None else remove_marker(client)
            legacy = remove_legacy_marker(client)
    except Exception as exc:
        result = {"status": "failed", "value": None, "error": str(getattr(exc, "message", exc))}
    result["legacy_marker"] = legacy or {
        "key": LEGACY_PR_MODE_MARKER_KEY,
        "status": "failed",
        "error": result.get("error"),
    }
    forget_marker(project)
    return result


def pr_mode_status(
    project: ProjectConfig,
    alias: str,
    client_factory: Callable[[str, str], Any],
    directory: Path | None,
) -> dict[str, Any]:
    """``sync pr-mode-status``: the project marker, fresh, and the local tree at *directory*.

    Raises:
        KeboolaApiError: the metadata read failed (unlike a write's guard, a
            status read reports the failure).
    """
    from ..sync.manifest import load_manifest
    from ..sync.pr_mode import find_sync_root

    with client_factory(project.stack_url, project.token) as client:
        lookup = find_marker(client.list_branch_metadata("default"))
    forget_marker(project)
    marker = lookup.marker
    tree: dict[str, Any] | None = None
    root = find_sync_root(directory) if directory is not None else None
    if root is not None:
        try:
            manifest = load_manifest(root)
            pr_mode = bool(manifest.pr_mode)
            same_project = manifest.project.id == project.project_id
        except (OSError, ValueError):
            pr_mode, same_project = False, False
        tree = {"directory": str(root), "pr_mode": pr_mode, "same_project": same_project}
        if marker is not None:
            try:
                here = marker_for_tree(root)
                tree["matches_marker"] = _same_place(here, marker)
            except Exception:  # not a git repository: cannot match
                tree["matches_marker"] = False
    return {
        "project_alias": alias,
        "project_id": project.project_id,
        "marker_key": PR_MODE_MARKER_KEY,
        "pr_mode": marker is not None,
        "marker": marker.to_dict() if marker is not None else None,
        "tree": tree,
    }
