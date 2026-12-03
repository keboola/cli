"""Apply receipts of a code-first sync tree (#1065, W14): the local files.

Every production ``sync push --change-description`` in a code-first tree (the
apply workflow's push) writes one receipt,
``.keboola/receipts/<UTC time>-<source sha>.json``. It records what the push
did: the source commit, the pull requests it includes, one item per config
and row it wrote (change type, resulting version, schedule outcome, error),
the configs and rows it created, and ``state_persisted`` -- whether the
commit-back carried this state into git. The apply workflow commits it back
with the rest of ``.keboola/`` and uploads it as an artifact.

This module reads and writes those files only; it never calls git or the API.
The record Keboola keeps of the last apply, and the recovery rules, live in
``services/_sync_apply_receipt.py``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..constants import KEBOOLA_DIR_NAME

RECEIPTS_DIR_NAME = "receipts"
RECEIPT_FORMAT_VERSION = 1

# Receipt statuses. ``started`` is written before the first API write and
# replaced when the push returns; a receipt that stays ``started`` belongs to a
# push that was killed (a cancelled run) or crashed.
STATUS_STARTED = "started"
STATUS_OK = "ok"
STATUS_PARTIAL = "partial"  # some configs failed, the rest were applied
STATUS_FAILED = "failed"  # the push raised before it finished
# Set by `sync recover` on the record Keboola keeps (never on a local file).
STATUS_RECOVERED = "recovered"

# `-<6 hex>` (since the #1081 review): two applies started in the same second
# at one commit never share a file. Names without it stay valid.
_NAME = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{7,40}(-[0-9a-f]{6})?\.json$")


def is_receipt_name(name: str) -> bool:
    """True for a bare receipt file name (``<YYYYmmddTHHMMSSZ>-<sha>.json``)."""
    return bool(_NAME.match(name))


def receipts_dir(project_root: Path) -> Path:
    """``<sync dir>/.keboola/receipts``."""
    return project_root / KEBOOLA_DIR_NAME / RECEIPTS_DIR_NAME


def utc_now() -> datetime:
    """Now, in UTC (one place, so tests can patch it)."""
    return datetime.now(UTC)


def receipt_name(started_at: datetime, source_sha: str) -> str:
    """``<YYYYmmddTHHMMSSZ>-<12-char sha>-<6 random hex>.json``; names sort in time order."""
    sha = (source_sha or "0000000").lower()[:12]
    stamp = started_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{sha}-{secrets.token_hex(3)}.json"


def write_receipt(project_root: Path, receipt: dict[str, Any], name: str | None = None) -> Path:
    """Write *receipt* as ``.keboola/receipts/<name>``, atomically (temp file + replace).

    *name* defaults to the receipt's own ``receipt`` field when kbagent made
    it; a caller that read a file passes the name it validated, never a value
    from the JSON. The name must be a bare receipt file name, and neither the
    directory nor the file may be a symbolic link.

    Raises:
        ValueError: a name that is not a receipt file name, or a symbolic link.
    """
    name = str(receipt["receipt"]) if name is None else name
    if not _NAME.match(name):
        raise ValueError(f"{name!r} is not a receipt file name")
    directory = receipts_dir(project_root)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError(f"{directory} is a symbolic link; receipts are not written through it")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; receipts are not written through it")
    text = json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".receipt-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def read_receipt(path: Path) -> dict[str, Any] | None:
    """The receipt in *path*; None when it is missing, unreadable or not an object."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def list_receipts(project_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Every readable receipt of the tree, oldest first (by file name)."""
    directory = receipts_dir(project_root)
    if not directory.is_dir() or directory.is_symlink():
        return []
    found = []
    for path in sorted(directory.iterdir()):
        if not _NAME.match(path.name) or not path.is_file() or path.is_symlink():
            continue
        data = read_receipt(path)
        if data is not None:
            found.append((path, data))
    return found


def last_successful(project_root: Path) -> dict[str, Any] | None:
    """The newest receipt with status ``ok``: where the next apply's PR range starts.

    A partial or failed apply is not a start: the changes it did not apply are
    applied by the next push, so its pull requests are named again.
    """
    for _path, data in reversed(list_receipts(project_root)):
        if data.get("status") == STATUS_OK and data.get("source_sha"):
            return data
    return None


def by_name(project_root: Path, name: str) -> tuple[Path, dict[str, Any]] | None:
    """The receipt file *name* (a bare receipt file name, never a path) and its content."""
    if not _NAME.match(name):
        return None
    path = receipts_dir(project_root) / name
    if path.is_symlink() or not path.is_file():
        return None
    data = read_receipt(path)
    return (path, data) if data is not None else None


def latest(project_root: Path) -> tuple[Path, dict[str, Any]] | None:
    """The newest receipt file and its content."""
    receipts = list_receipts(project_root)
    return receipts[-1] if receipts else None
