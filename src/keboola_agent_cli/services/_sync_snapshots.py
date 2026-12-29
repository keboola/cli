"""Read-only snapshots on ``sync pull`` (manifest key ``syncSnapshots``, #1065).

Table triggers, notification subscriptions and Storage tokens are not
component configurations, so the sync tree never saw them: a trigger added in
the UI, a webhook recipient swapped, a token with ``canManageTokens`` minted --
none of it reached git. With ``"syncSnapshots": true`` in the manifest (set by
``sync init --with-snapshots``) every ``sync pull`` writes one JSON file per kind
under ``snapshots/`` at the tree root, next to the ``storage/`` export:

- ``snapshots/table-triggers.json`` -- production only: the Storage triggers route
  has no branch-scoped variant, so a pull of a dev branch writes the
  production triggers too, and the file says so.
- ``snapshots/notifications.json`` -- the project's notification subscriptions.
- ``snapshots/tokens.json`` -- the project's Storage tokens.

The files are a snapshot, not a desired state. ``sync push`` never reads
them; while the manifest sets ``syncSnapshots``, ``sync status`` and
``sync diff`` list them under ``not_governed`` with status
``read_only_snapshot``. Their value is the git diff between two pulls.

Each file must be byte-identical when nothing changed, or every pull is a
commit: items are reduced to an allowlist of fields, the volatile ones
(``lastRun``, ``lastUsed*``, ``isExpired``) are left out, lists are sorted and
the JSON is written with sorted keys and ``\\n`` line ends.

Secrets never reach a file. A token row keeps only allowlisted metadata, never
the ``token`` value a ``force-decrypted-token`` project embeds in the listing.
A webhook URL can carry a secret in its path or query, so a webhook recipient
is stored as scheme + host plus the first 12 hex digits of the SHA-256 of the
whole URL: a changed URL still shows in the diff, the URL itself never does.
Email addresses are kept.

A source that fails or would be incomplete -- an API error, a ``ConfigError``,
a transport error, a payload that is not a list, or a token that can list
only itself (no ``canManageTokens``: the API answers 200 with that one token,
not 403) -- leaves its file as it was and becomes a ``SNAPSHOT_SKIPPED``
warning naming the file and the reason; the rest of the pull continues.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from ..constants import SNAPSHOTS_DIR_NAME
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.manifest import Manifest
from ..sync.path_guard import ensure_path_within

if TYPE_CHECKING:
    from ..client import KeboolaClient

TRIGGERS_FILE = "table-triggers.json"
NOTIFICATIONS_FILE = "notifications.json"
TOKENS_FILE = "tokens.json"
STATE_FILES = (TRIGGERS_FILE, NOTIFICATIONS_FILE, TOKENS_FILE)

SNAPSHOT_SKIPPED = "SNAPSHOT_SKIPPED"
NOT_GOVERNED = "read_only_snapshot"
_FINGERPRINT_HEX = 12

_NOTE = (
    "Read-only snapshot written by `kbagent sync pull` (manifest syncSnapshots). "
    "Not governed by sync: `sync push` never applies it; change these objects "
    "with their own commands or in the Keboola UI."
)
_TRIGGERS_NOTE = (
    f"{_NOTE} Production only: the Storage triggers API has no branch-scoped "
    "variant, so a pull of a dev branch also writes the production triggers."
)

# Token fields kept in the snapshot. Everything else is left out: the secret
# ``token`` value, the volatile ``isExpired`` / ``lastUsed*`` and anything a
# later API version adds (an allowlist cannot leak a new secret field).
_TOKEN_FIELDS = (
    "id",
    "description",
    "created",
    "expires",
    "refreshed",
    "isMasterToken",
    "canManageBuckets",
    "canManageTokens",
    "canReadAllFileUploads",
    "bucketPermissions",
    "componentAccess",
)
_TRIGGER_FIELDS = ("id", "component", "configurationId", "coolDownPeriodMinutes", "runWithTokenId")


def _id_key(item: dict[str, Any]) -> tuple[int, int, str]:
    """Sort numeric ids numerically ("9" before "10"), other ids as text after them."""
    raw = str(item.get("id", ""))
    return (0, int(raw), "") if raw.isdigit() else (1, 0, raw)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _creator(item: dict[str, Any]) -> dict[str, Any] | None:
    creator = item.get("creatorToken")
    if not isinstance(creator, dict):
        return None
    return {"id": creator.get("id"), "description": creator.get("description")}


def shape_trigger(trigger: dict[str, Any]) -> dict[str, Any]:
    """One trigger, without ``lastRun`` (it changes on every fire)."""
    row = {key: trigger.get(key) for key in _TRIGGER_FIELDS}
    tables = _as_list(trigger.get("tables"))
    row["tables"] = sorted(
        str(t.get("tableId", "")) if isinstance(t, dict) else str(t) for t in tables
    )
    row["creatorToken"] = _creator(trigger)
    return row


def webhook_fingerprint(url: str) -> dict[str, Any]:
    """Scheme + host of *url* and a short SHA-256 of the whole URL, never the URL."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:  # a malformed port must not fail the pull
        port = None
    host = (parts.hostname or "") + (f":{port}" if port else "")
    return {
        "url_scheme": parts.scheme,
        "url_host": host,
        "url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest()[:_FINGERPRINT_HEX],
    }


def _shape_recipient(recipient: Any) -> dict[str, Any]:
    if not isinstance(recipient, dict):
        return {}
    row: dict[str, Any] = {"channel": recipient.get("channel")}
    if isinstance(recipient.get("url"), str):
        row.update(webhook_fingerprint(recipient["url"]))
    if "address" in recipient:
        row["address"] = recipient.get("address")
    return row


def shape_subscription(sub: dict[str, Any]) -> dict[str, Any]:
    """One notification subscription with its webhook URL replaced by a fingerprint."""
    filters = _as_list(sub.get("filters"))
    return {
        "id": sub.get("id"),
        "event": sub.get("event"),
        "filters": sorted(filters, key=_canonical),
        "recipient": _shape_recipient(sub.get("recipient")),
        "expiresAt": sub.get("expiresAt"),
    }


def shape_token(token: dict[str, Any]) -> dict[str, Any]:
    """One token reduced to the allowlisted metadata; never its secret value."""
    row = {key: token.get(key) for key in _TOKEN_FIELDS}
    access = row.get("componentAccess")
    if isinstance(access, list):
        row["componentAccess"] = sorted(str(c) for c in access)
    row["creatorToken"] = _creator(token)
    return row


def render_snapshot(kind: str, items: list[Any], shape: Callable[[dict], dict]) -> bytes:
    """The file content: sorted, pretty, sorted keys, ``\\n`` line ends."""
    rows = sorted((shape(item) for item in items if isinstance(item, dict)), key=_id_key)
    document: dict[str, Any] = {
        "kind": kind,
        "governed": False,
        "note": _TRIGGERS_NOTE if kind == "table-triggers" else _NOTE,
        "items": rows,
    }
    if kind == "table-triggers":
        document["production_only"] = True
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


@dataclass(frozen=True)
class _Source:
    filename: str
    kind: str
    fetch: Callable[[KeboolaClient], list[Any]]
    shape: Callable[[dict], dict]


def _fetch_triggers(client: KeboolaClient) -> Any:
    return client.list_triggers()


def _fetch_subscriptions(client: KeboolaClient) -> Any:
    return client.list_project_subscriptions()


class _SourceSkipped(Exception):
    """A source that must not be written, with the reason and error code to report."""

    def __init__(self, reason: str, error_code: ErrorCode) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error_code = error_code


_PARTIAL_TOKENS = (
    "the token is neither a master token nor has canManageTokens, so the Storage API "
    "lists only the calling token; a snapshot would show every other token as deleted. "
    "Pull with a token that can manage tokens"
)


def _can_list_tokens(token: dict[str, Any]) -> bool:
    return bool(token.get("isMasterToken") or token.get("canManageTokens"))


def _fetch_tokens(client: KeboolaClient) -> Any:
    """The token listing, refused when it can only be partial.

    The Storage API does not answer 403 to a token without
    ``canManageTokens``: it answers 200 with a list that holds only the
    calling token. Writing that would read as "every other token deleted",
    so the acting token is checked first (``tokens/verify``), and a listing
    of exactly the calling token without the grant is refused as well.
    """
    me = client.get_project_info()
    if not _can_list_tokens(me):
        raise _SourceSkipped(_PARTIAL_TOKENS, ErrorCode.ACCESS_DENIED)
    payload = client.list_tokens_payload()
    if (
        isinstance(payload, list)
        and len(payload) == 1
        and isinstance(payload[0], dict)
        and str(payload[0].get("id")) == str(me.get("id"))
        and not _can_list_tokens(payload[0])
    ):
        raise _SourceSkipped(_PARTIAL_TOKENS, ErrorCode.ACCESS_DENIED)
    return payload


_SOURCES = (
    _Source(TRIGGERS_FILE, "table-triggers", _fetch_triggers, shape_trigger),
    _Source(NOTIFICATIONS_FILE, "notifications", _fetch_subscriptions, shape_subscription),
    _Source(TOKENS_FILE, "tokens", _fetch_tokens, shape_token),
)


def _rel(filename: str) -> str:
    return f"{SNAPSHOTS_DIR_NAME}/{filename}"


@dataclass
class Snapshots:
    """What one pull fetched for ``snapshots/``, written after the configs.

    ``enabled`` is False when the manifest has no ``syncSnapshots``, under
    ``--no-snapshots`` and on a dry run: then :meth:`write` writes nothing and adds
    no key to the pull result, so a tree without the key sees no change.
    """

    enabled: bool = False
    contents: dict[str, bytes] = field(default_factory=dict)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def write(self, project_root: Path) -> dict[str, Any]:
        """Write the changed files; return the keys to add to the pull result.

        Never follows a link: a ``snapshots`` directory or a snapshot file that is
        a symlink (a checkout can carry one) is refused with a
        ``SNAPSHOT_SKIPPED`` warning and nothing is written through it.
        A file is written to a temp file in the real ``snapshots/`` directory and
        moved over the old one with ``os.replace``, so a crash never leaves a
        half-written snapshot.
        """
        if not self.enabled:
            return {}
        written: list[str] = []
        unchanged: list[str] = []
        for filename, data in sorted(self.contents.items()):
            try:
                if _write_snapshot(project_root, filename, data):
                    written.append(_rel(filename))
                else:
                    unchanged.append(_rel(filename))
            except (OSError, ConfigError) as exc:
                self.warnings.append(_skipped(filename, *_failure(exc)))
        result: dict[str, Any] = {
            "snapshots": {
                "written": written,
                "unchanged": unchanged,
                "skipped": [w["file"] for w in self.warnings],
            }
        }
        if self.warnings:
            result["snapshot_warnings"] = self.warnings
        return result


def _write_snapshot(project_root: Path, filename: str, data: bytes) -> bool:
    """Write one snapshot unless it is unchanged; ``False`` when nothing was written."""
    state_dir = project_root / SNAPSHOTS_DIR_NAME
    target = state_dir / filename
    for path in (state_dir, target):
        if path.is_symlink():
            raise ConfigError(
                f"{path.relative_to(project_root).as_posix()} is a symbolic link; "
                "kbagent never writes through a link. Replace it with a real "
                "directory or file."
            )
    ensure_path_within(project_root, target, _rel(filename))
    # Only a changed file is rewritten, so an unchanged pull leaves mtimes and
    # the git index alone.
    if target.is_file() and target.read_bytes() == data:
        return False
    state_dir.mkdir(exist_ok=True)
    tmp = state_dir / f".{filename}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return True


def _skipped(filename: str, reason: str, error_code: str) -> dict[str, Any]:
    return {
        "code": SNAPSHOT_SKIPPED,
        "message": f"{_rel(filename)} not refreshed: {reason}",
        "file": _rel(filename),
        "reason": reason,
        "error_code": error_code,
    }


def _failure(exc: Exception) -> tuple[str, str]:
    """``(reason, error_code)`` for a source that failed, whatever raised.

    A Storage or Notification API error keeps its own code. A ``ConfigError``
    (e.g. no notification service on the stack) is ``CONFIG_ERROR``, a raw
    transport error that escaped the client ``CONNECTION_ERROR``, and anything
    else (a payload of an unexpected shape) ``UNKNOWN_ERROR``.
    """
    if isinstance(exc, _SourceSkipped):
        return exc.reason, str(exc.error_code)
    if isinstance(exc, KeboolaApiError):
        return exc.message, str(exc.error_code)
    if isinstance(exc, ConfigError):
        return exc.message, str(ErrorCode.CONFIG_ERROR)
    if isinstance(exc, httpx.HTTPError):
        return f"{type(exc).__name__}: {exc}", str(ErrorCode.CONNECTION_ERROR)
    return f"{type(exc).__name__}: {exc}", str(ErrorCode.UNKNOWN_ERROR)


def fetch_snapshots(client: KeboolaClient, manifest: Manifest, *, skip: bool) -> Snapshots:
    """Fetch and render every snapshot source; a failing source is a warning, not an error.

    Any exception from one source -- the request or the shaping of its
    payload -- skips that file only: the pull and the other sources go on.
    Nothing is fetched unless the manifest sets ``syncSnapshots`` and *skip*
    (``--no-snapshots`` or a dry run) is false.
    """
    enabled = manifest.sync_snapshots and not skip
    snapshots = Snapshots(enabled=enabled)
    if not enabled:
        return snapshots
    for source in _SOURCES:
        try:
            items = source.fetch(client)
            if not isinstance(items, list):
                # A wrapped or empty payload must not empty the snapshot.
                raise _SourceSkipped(
                    f"unexpected payload: expected a list, got {type(items).__name__}",
                    ErrorCode.INVALID_FORMAT,
                )
            content = render_snapshot(source.kind, items, source.shape)
        except Exception as exc:  # one source never fails the pull (#1065)
            snapshots.warnings.append(_skipped(source.filename, *_failure(exc)))
            continue
        snapshots.contents[source.filename] = content
    return snapshots


def not_governed(project_root: Path, manifest: Manifest) -> list[dict[str, str]]:
    """The snapshot files of a ``syncSnapshots`` tree (``sync status`` / ``sync diff``).

    Empty while the manifest does not set ``syncSnapshots``: files left from an
    earlier opt-in are then just files in the tree, not reported.
    """
    if not manifest.sync_snapshots:
        return []
    return [
        {"path": _rel(name), "status": NOT_GOVERNED}
        for name in STATE_FILES
        if (project_root / SNAPSHOTS_DIR_NAME / name).is_file()
    ]


def not_governed_keys(project_root: Path, manifest: Manifest) -> dict[str, Any]:
    """``{"not_governed": [...]}`` when there are files to list, else ``{}``."""
    files = not_governed(project_root, manifest)
    return {"not_governed": files} if files else {}


def with_not_governed(
    result: dict[str, Any], project_root: Path, manifest: Manifest
) -> dict[str, Any]:
    """Add ``not_governed`` and ``summary.not_governed`` to a ``sync diff`` result."""
    keys = not_governed_keys(project_root, manifest)
    if keys:
        result.update(keys)
        if isinstance(result.get("summary"), dict):
            result["summary"]["not_governed"] = len(keys["not_governed"])
    return result
