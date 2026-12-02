"""Read-only state snapshots on ``sync pull`` (manifest key ``syncState``, #1065).

Table triggers, notification subscriptions and Storage tokens are not
component configurations, so the sync tree never saw them: a trigger added in
the UI, a webhook recipient swapped, a token with ``canManageTokens`` minted --
none of it reached git. With ``"syncState": true`` in the manifest (set by
``sync init --with-state``) every ``sync pull`` writes one JSON file per kind
under ``state/`` at the tree root, next to the ``storage/`` export:

- ``state/table-triggers.json`` -- production only: the Storage triggers route
  has no branch-scoped variant, so a pull of a dev branch writes the
  production triggers too, and the file says so.
- ``state/notifications.json`` -- the project's notification subscriptions.
- ``state/tokens.json`` -- the project's Storage tokens.

The files are a snapshot, not a desired state. ``sync push`` never reads them
and ``sync status`` / ``sync diff`` list them as "not governed: read-only
snapshot". Their value is the git diff between two pulls.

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

A source that fails (a token without ``canManageTokens`` gets 403 on the token
listing) leaves its file as it was and becomes a ``STATE_SNAPSHOT_SKIPPED``
warning naming the file and the reason; the rest of the pull continues.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..constants import STATE_DIR_NAME
from ..errors import KeboolaApiError
from ._sync_storage import _ensure_path_within

if TYPE_CHECKING:
    from ..client import KeboolaClient

TRIGGERS_FILE = "table-triggers.json"
NOTIFICATIONS_FILE = "notifications.json"
TOKENS_FILE = "tokens.json"
STATE_FILES = (TRIGGERS_FILE, NOTIFICATIONS_FILE, TOKENS_FILE)

STATE_SNAPSHOT_SKIPPED = "STATE_SNAPSHOT_SKIPPED"
NOT_GOVERNED = "not governed: read-only snapshot"
_FINGERPRINT_HEX = 12

_NOTE = (
    "Read-only snapshot written by `kbagent sync pull` (manifest syncState). "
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


def _fetch_triggers(client: KeboolaClient) -> list[Any]:
    return client.list_triggers()


def _fetch_subscriptions(client: KeboolaClient) -> list[Any]:
    return client.list_project_subscriptions()


def _fetch_tokens(client: KeboolaClient) -> list[Any]:
    return client.list_tokens()


_SOURCES = (
    _Source(TRIGGERS_FILE, "table-triggers", _fetch_triggers, shape_trigger),
    _Source(NOTIFICATIONS_FILE, "notifications", _fetch_subscriptions, shape_subscription),
    _Source(TOKENS_FILE, "tokens", _fetch_tokens, shape_token),
)


def _rel(filename: str) -> str:
    return f"{STATE_DIR_NAME}/{filename}"


@dataclass
class StateSnapshots:
    """What one pull fetched for ``state/``, written after the configs.

    ``enabled`` is False when the manifest has no ``syncState``, under
    ``--no-state`` and on a dry run: then :meth:`write` writes nothing and adds
    no key to the pull result, so a tree without the key sees no change.
    """

    enabled: bool = False
    contents: dict[str, bytes] = field(default_factory=dict)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def write(self, project_root: Path) -> dict[str, Any]:
        """Write the changed files; return the keys to add to the pull result."""
        if not self.enabled:
            return {}
        state_dir = project_root / STATE_DIR_NAME
        written: list[str] = []
        unchanged: list[str] = []
        for filename, data in sorted(self.contents.items()):
            target = state_dir / filename
            _ensure_path_within(project_root, target, _rel(filename))
            # Only a changed file is rewritten, so an unchanged pull leaves
            # mtimes and the git index alone.
            if target.is_file() and target.read_bytes() == data:
                unchanged.append(_rel(filename))
                continue
            state_dir.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(_rel(filename))
        result: dict[str, Any] = {
            "state": {
                "written": written,
                "unchanged": unchanged,
                "skipped": [w["file"] for w in self.warnings],
            }
        }
        if self.warnings:
            result["state_warnings"] = self.warnings
        return result


def fetch_state_snapshots(client: KeboolaClient, enabled: bool) -> StateSnapshots:
    """Fetch and render every state source; a failing source is a warning, not an error."""
    snapshots = StateSnapshots(enabled=enabled)
    if not enabled:
        return snapshots
    for source in _SOURCES:
        try:
            items = source.fetch(client)
        except KeboolaApiError as exc:
            snapshots.warnings.append(
                {
                    "code": STATE_SNAPSHOT_SKIPPED,
                    "message": f"{_rel(source.filename)} not refreshed: {exc.message}",
                    "file": _rel(source.filename),
                    "reason": exc.message,
                    "error_code": str(exc.error_code),
                }
            )
            continue
        listed = items if isinstance(items, list) else []
        snapshots.contents[source.filename] = render_snapshot(source.kind, listed, source.shape)
    return snapshots


def not_governed(project_root: Path) -> list[dict[str, str]]:
    """The state snapshot files present in the tree, for ``sync status`` / ``sync diff``.

    Listed whether or not the manifest still sets ``syncState``: a file that
    exists is never applied by push either way.
    """
    return [
        {"path": _rel(name), "status": NOT_GOVERNED}
        for name in STATE_FILES
        if (project_root / STATE_DIR_NAME / name).is_file()
    ]


def not_governed_keys(project_root: Path) -> dict[str, Any]:
    """``{"not_governed": [...]}`` when snapshot files exist, else ``{}`` (``sync status``)."""
    files = not_governed(project_root)
    return {"not_governed": files} if files else {}


def with_not_governed(result: dict[str, Any], project_root: Path) -> dict[str, Any]:
    """Add ``not_governed`` and ``summary.not_governed`` when snapshot files exist (``sync diff``)."""
    keys = not_governed_keys(project_root)
    if keys:
        result.update(keys)
        if isinstance(result.get("summary"), dict):
            result["summary"]["not_governed"] = len(keys["not_governed"])
    return result
