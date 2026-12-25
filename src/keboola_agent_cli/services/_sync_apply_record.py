"""The record Keboola keeps of the last apply, and the recovery rules (#1065, W14).

The record is branch metadata on the default branch, one key per sync
directory (:func:`record_key`): ``KBC.kbagent.applyReceipt`` for a sync
directory at the repository root, ``KBC.kbagent.applyReceipt.<hash>`` for
any other. It survives a commit-back that never reached git, which is why the
next push reads it. Storage refuses a metadata value over 65535 characters,
so the record is serialized ASCII-only and cut to
:data:`~..constants.APPLY_RECORD_MAX_CHARS` (:func:`encode_record`).

A push needs recovery when the last apply of the same directory:

- did not finish (``started``: killed or crashed), or
- has an unknown outcome (a push that raised, or a create whose answer was
  lost and for which no id was recorded beforehand), or
- listed more creates than fit (``truncated``), or
- created configs or rows this tree does not know by id.

The first three are recovered by name (``sync recover``), the last by id.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..constants import APPLY_RECORD_KEY, APPLY_RECORD_MAX_CHARS, APPLY_RECORD_MAX_ITEMS
from ..errors import ErrorCode, KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync.branch_scope import same_branch
from ..sync.ci_token_rights import RECORD_RIGHTS
from ..sync.manifest import Manifest
from ._drift_github import GitHub
from ._sync_models import PENDING_CREATES_KEY
from ._sync_push_create import pending_config_creates

logger = logging.getLogger(__name__)

RECORD_KEY = APPLY_RECORD_KEY
RECOVER_COMMAND = "kbagent sync recover --project ALIAS --directory DIR"

# Push error codes after which a create's result is unknown: the POST may have
# landed (a read timeout, a 5xx, retries used up, an unexpected failure).
UNKNOWN_OUTCOME_CODES = frozenset(
    {
        ErrorCode.TIMEOUT.value,
        ErrorCode.CONNECTION_ERROR.value,
        ErrorCode.RETRY_EXHAUSTED.value,
        ErrorCode.API_ERROR.value,
        ErrorCode.UNKNOWN_ERROR.value,
        ErrorCode.UNEXPECTED_ERROR.value,
        ErrorCode.INTERNAL_ERROR.value,
        ErrorCode.INTERRUPTED.value,
        "",
    }
)
# Exceptions a push raises before its first write: nothing can have been created.
NOTHING_WRITTEN_CODES = frozenset(
    {
        ErrorCode.ENCRYPTION_FAILED.value,
        ErrorCode.SYNC_DIRECTORY_BUSY.value,
    }
)


# --------------------------------------------------------------------------- #
# What the tree knows by id
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TreeIds:
    """The configs and rows one branch of the manifest knows by id (tracked or pending)."""

    configs: frozenset[tuple[str, str]] = frozenset()
    rows: frozenset[tuple[str, str, str]] = frozenset()

    @classmethod
    def of(cls, manifest: Manifest, branch_id: int | None) -> TreeIds:
        configs: set[tuple[str, str]] = set()
        rows: set[tuple[str, str, str]] = set()
        for entry in manifest.configurations:
            if not same_branch(manifest, entry.branch_id, branch_id):
                continue
            configs.add((entry.component_id, entry.id))
            rows.update((entry.component_id, entry.id, row.id) for row in entry.rows)
            for row_id in (entry.metadata.get(PENDING_CREATES_KEY) or {}).values():
                rows.add((entry.component_id, entry.id, str(row_id)))
        holder = pending_config_creates(manifest, branch_id) or {}
        for key, config_id in (holder.get(PENDING_CREATES_KEY) or {}).items():
            configs.add((str(key).split("/", 1)[0], str(config_id)))
        return cls(frozenset(configs), frozenset(rows))

    def holds(self, item: dict[str, Any]) -> bool:
        """True when the tree knows the created config or row of a record item."""
        component_id = str(item.get("component_id") or "")
        config_id = str(item.get("config_id") or "")
        row_id = str(item.get("row_id") or "")
        if row_id:
            return (component_id, config_id, row_id) in self.rows
        return (component_id, config_id) in self.configs


def created_objects(
    before: Manifest, after: Manifest, branch_id: int | None
) -> list[dict[str, Any]]:
    """The configs and rows *after* tracks (or has pending) that *before* did not.

    A ``pending_creates`` record is a create whose answer never came back (#926):
    its id was chosen and saved before the POST. Such an item has
    ``outcome: "unknown"``; the next push reads that id and adopts the object
    if the POST landed.
    """
    known = TreeIds.of(before, branch_id)
    items: list[dict[str, Any]] = []
    for entry in after.configurations:
        if not same_branch(after, entry.branch_id, branch_id):
            continue
        if (entry.component_id, entry.id) not in known.configs:
            items.append(
                {"component_id": entry.component_id, "config_id": entry.id, "path": entry.path}
            )
        for row in entry.rows:
            if (entry.component_id, entry.id, row.id) not in known.rows:
                items.append(_row_item(entry.component_id, entry.id, entry.path, row.id, row.path))
        for row_path, row_id in (entry.metadata.get(PENDING_CREATES_KEY) or {}).items():
            if (entry.component_id, entry.id, str(row_id)) not in known.rows:
                item = _row_item(entry.component_id, entry.id, entry.path, str(row_id), row_path)
                items.append({**item, "outcome": "unknown"})
    holder = pending_config_creates(after, branch_id) or {}
    for key, config_id in (holder.get(PENDING_CREATES_KEY) or {}).items():
        component_id, _, path = str(key).partition("/")
        if (component_id, str(config_id)) not in known.configs:
            items.append(
                {
                    "component_id": component_id,
                    "config_id": str(config_id),
                    "path": path,
                    "outcome": "unknown",
                }
            )
    return items


def _row_item(
    component_id: str, config_id: str, config_path: str, row_id: str, row_path: str
) -> dict[str, Any]:
    return {
        "component_id": component_id,
        "config_id": config_id,
        "path": config_path,
        "row_id": row_id,
        "row_path": row_path,
    }


# --------------------------------------------------------------------------- #
# Reading and writing the record
# --------------------------------------------------------------------------- #


def sync_directory(root: Path) -> str:
    """The sync directory relative to its git repository (``.`` at the root or outside git)."""
    try:
        top = GitHub(root).toplevel()
        return root.resolve().relative_to(top.resolve()).as_posix() or "."
    except (KeboolaApiError, ValueError, NotADirectoryError):
        return "."


def record_key(directory: str) -> str:
    """The metadata key of one sync directory's record."""
    if directory in ("", "."):
        return RECORD_KEY
    return f"{RECORD_KEY}.{hashlib.sha256(directory.encode('utf-8')).hexdigest()[:12]}"


def read_record(
    client: Any, directory: str = ".", project_id: int | None = None
) -> dict[str, Any] | None:
    """The last apply's record of *directory*; None when there is none (or it is another's).

    A record written for another sync directory or another project ID is not
    this tree's. A value that is not a JSON object is no record (logged).
    """
    record = _read_raw(client, directory)
    if record is None:
        return None
    if project_id is not None and record.get("project_id") not in (None, project_id):
        return None
    return record


def _read_raw(client: Any, directory: str) -> dict[str, Any] | None:
    key = record_key(directory)
    for entry in client.list_branch_metadata(branch_id="default"):
        if isinstance(entry, dict) and entry.get("key") == key:
            try:
                value = json.loads(str(entry.get("value") or ""))
            except ValueError:
                logger.warning("The %s metadata is not JSON; ignored.", key)
                return None
            if not isinstance(value, dict):
                return None
            # The key is a hash: compare the directory it was written for.
            return value if (value.get("directory") or ".") == directory else None
    return None


def encode_record(record: dict[str, Any]) -> str:
    """The metadata value: ASCII-only JSON, so its length in characters is its length in bytes."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def write_record(client: Any, record: dict[str, Any]) -> None:
    """Replace the record of its directory (one metadata POST; the key is overwritten).

    Raises:
        KeboolaApiError: ``ACCESS_DENIED`` naming the permission the token lacks.
    """
    key = record_key(str(record.get("directory") or "."))
    try:
        client.set_branch_metadata([(key, encode_record(record))], branch_id="default")
    except KeboolaApiError as exc:
        if exc.error_code != ErrorCode.ACCESS_DENIED:
            raise
        raise KeboolaApiError(
            message=(
                "The token may not write the apply record (Storage branch metadata "
                f"{key} on the default branch), and kbagent never applies without it: "
                f"it keeps a cancelled apply from creating things twice. {RECORD_RIGHTS}"
            ),
            status_code=exc.status_code,
            error_code=exc.error_code,
            retryable=False,
        ) from exc


def held_back(receipt: dict[str, Any] | None) -> list[str] | None:
    """``component/config`` of each merged change an apply held back, or ``None`` when unknown.

    Held back = a ``SYNC_CONFLICT`` item that is no refused create: changed in
    Keboola after review (a conflict, deleted in Keboola, an encrypted value).
    The next apply holds it back again, so it is never "retried". A receipt
    has ``configs``; a record has ``held`` (records written before it have
    neither: unknown).
    """
    if not isinstance(receipt, dict):
        return None
    if isinstance(receipt.get("held"), list):
        return [str(key) for key in receipt["held"]]
    if receipt.get("held", False) is None:  # a summary that already said "unknown"
        return None
    configs = receipt.get("configs")
    if not isinstance(configs, list):
        return None
    keys = [
        f"{item.get('component_id')}/{item.get('config_id')}"
        for item in configs
        if isinstance(item, dict)
        and item.get("error")
        and item.get("error_code") == ErrorCode.SYNC_CONFLICT.value
        and item.get("change_type") != "added"
    ]
    return sorted(set(keys))


@dataclass(frozen=True)
class ApplyWarning:
    """What ``sync doctor`` / ``change detail`` say about a partial or failed apply."""

    message: str
    fix: str | None = None


def last_apply_warning(status: str, record: dict[str, Any]) -> ApplyWarning:
    """Message and fix of a partial or failed apply.

    A change held back as a conflict is never retried by the next apply (it
    holds it back again): it is named with its way out (#1065 b5 D3).
    """
    from ._sync_unapplied import conflict_way_out  # it imports this module's importers

    held = held_back(record)
    if held:
        component_id, _, config_id = held[0].partition("/")
        message = (
            f"The last apply ended '{status}': it held back {', '.join(held)} (changed in "
            "Keboola after review). The next apply does not apply them by itself."
        )
        more = " Then do the same for the others." if len(held) > 1 else ""
        return ApplyWarning(message, conflict_way_out(component_id, config_id) + more)
    if held is None:
        message = (
            f"The last apply ended '{status}': read its receipt. A change held back as a "
            "conflict is not applied by the next apply."
        )
        return ApplyWarning(message)
    return ApplyWarning(
        f"The last apply ended '{status}': the next apply retries what was not applied."
    )


def compact_record(receipt: dict[str, Any]) -> dict[str, Any]:
    """What Keboola keeps of a receipt, cut to fit one metadata value.

    Versions go first (the receipt file in git still has them); then the
    created list is halved until it fits, and ``truncated`` makes the next
    push ask for a recovery by name.
    """
    record: dict[str, Any] = {
        key: receipt.get(key)
        for key in (
            "receipt",
            "project_id",
            "directory",
            "source_sha",
            "included_prs",
            "change_description",
            "status",
            "started_at",
            "finished_at",
        )
    }
    if receipt.get("unknown_outcome"):
        record["unknown_outcome"] = True
    waiting = receipt.get("schedules_pending")
    if isinstance(waiting, list) and waiting:  # the next push activates them (#1065)
        record["schedules_pending"] = [str(i) for i in waiting[:APPLY_RECORD_MAX_ITEMS]]
    if receipt.get("no_op"):  # no receipt file: `sync receipt prs` starts from here
        record["no_op"] = True
    held = held_back(receipt)
    if held:  # the next apply does not apply them by itself (#1065 b5 D3)
        record["held"] = held[:APPLY_RECORD_MAX_ITEMS]
    created = list(receipt.get("created") or [])
    record["created"] = created[:APPLY_RECORD_MAX_ITEMS]
    if len(created) > APPLY_RECORD_MAX_ITEMS:
        record["truncated"] = True
    record["versions"] = dict(receipt.get("versions") or {})
    if len(encode_record(record)) > APPLY_RECORD_MAX_CHARS:
        record["versions"] = {}
        record["versions_truncated"] = True
    while len(encode_record(record)) > APPLY_RECORD_MAX_CHARS and record["created"]:
        record["created"] = record["created"][: len(record["created"]) // 2]
        record["truncated"] = True
    if len(encode_record(record)) > APPLY_RECORD_MAX_CHARS:
        record["change_description"] = str(record.get("change_description") or "")[:200]
        record["included_prs"] = list(record.get("included_prs") or [])[:50]
    return record


# --------------------------------------------------------------------------- #
# The recovery rules
# --------------------------------------------------------------------------- #


@dataclass
class RecoveryNeed:
    """Why the last apply still needs ``sync recover``.

    Attributes:
        reason: The text of the error.
        missing: Listed creates the tree does not know.
        by_name: The creates are not (all) listed: recover matches by name.
    """

    reason: str
    missing: list[dict[str, Any]] = field(default_factory=list)
    by_name: bool = False


def recovery_need(
    record: dict[str, Any] | None, manifest: Manifest, branch_id: int | None
) -> RecoveryNeed | None:
    """The recovery the record asks for before the next push, or None."""
    if not record:
        return None
    tree = TreeIds.of(manifest, branch_id)
    missing = [item for item in record.get("created") or [] if not tree.holds(item)]
    status = record.get("status")
    if status == receipts.STATUS_RECOVERED:
        if missing:
            return RecoveryNeed(
                f"`sync recover` recorded {len(missing)} object(s) that this tree does not "
                "know yet: merge the change that recover made",
                missing,
            )
        return None
    if status == receipts.STATUS_STARTED:
        return RecoveryNeed(
            "the apply did not finish (the run was cancelled or crashed), so what it "
            "created is not known",
            missing,
            by_name=True,
        )
    if record.get("unknown_outcome"):
        return RecoveryNeed(
            "the apply ended with an unknown outcome (a create whose answer was lost, or the "
            "push failed part-way), so a config may exist that it did not record",
            missing,
            by_name=True,
        )
    if record.get("truncated"):
        return RecoveryNeed(
            "the apply created more objects than its record lists", missing, by_name=True
        )
    if missing:
        return RecoveryNeed(
            f"the apply created {len(missing)} object(s) this tree does not track: its state "
            "did not reach git (the commit-back failed or was cancelled)",
            missing,
        )
    return None


def drop_absent(client: Any, branch_id: int | None, need: RecoveryNeed) -> RecoveryNeed | None:
    """*need* without the listed creates Keboola no longer has (one listing).

    A config or row the apply created and that was deleted since (an accepted
    Drift PR, a UI delete) cannot be created twice by adopting nothing: it
    needs no recovery. A failed listing keeps *need* whole (the safe side).
    """
    try:
        listing = client.list_components_with_configs(branch_id=branch_id)
    except Exception:  # unknown: keep the guard armed
        return need
    configs: set[tuple[str, str]] = set()
    rows: set[tuple[str, str, str]] = set()
    for component in listing or []:
        if not isinstance(component, dict):
            continue
        component_id = str(component.get("id"))
        for config in component.get("configurations") or []:
            if not isinstance(config, dict):
                continue
            configs.add((component_id, str(config.get("id"))))
            for row in config.get("rows") or []:
                if isinstance(row, dict):
                    rows.add((component_id, str(config.get("id")), str(row.get("id"))))
    remote = TreeIds(frozenset(configs), frozenset(rows))
    need.missing = [item for item in need.missing if remote.holds(item)]
    return need if need.missing else None


def recovery_error(record: dict[str, Any], need: RecoveryNeed) -> KeboolaApiError:
    """``APPLY_RECOVERY_REQUIRED``: nothing was written."""
    shown = ", ".join(_label(item) for item in need.missing[:10])
    more = f" (+{len(need.missing) - 10} more)" if len(need.missing) > 10 else ""
    listed = f" Not tracked: {shown}{more}." if shown else ""
    return KeboolaApiError(
        message=(
            f"The last apply (receipt {record.get('receipt') or '?'}, commit "
            f"{str(record.get('source_sha') or '?')[:12]}) needs recovery: {need.reason}.{listed} "
            "Nothing was pushed, so nothing is created twice. On a checkout of the base branch run "
            f"`{RECOVER_COMMAND}` in a change (`kbagent change create`), then finish and merge "
            "it; the next apply adopts those objects instead of creating them again."
        ),
        status_code=0,
        error_code=ErrorCode.APPLY_RECOVERY_REQUIRED,
        retryable=False,
        details={
            "receipt": record.get("receipt"),
            "source_sha": record.get("source_sha"),
            "status": record.get("status"),
            "directory": record.get("directory") or ".",
            "missing": need.missing,
            "by_name": need.by_name,
            "recovery_command": RECOVER_COMMAND,
        },
    )


def _label(item: dict[str, Any]) -> str:
    base = f"{item.get('component_id')}/{item.get('config_id')}"
    return f"{base} row {item['row_id']}" if item.get("row_id") else base


# --------------------------------------------------------------------------- #
# What drift treats as git's (NB-7)
# --------------------------------------------------------------------------- #


@dataclass
class AppliedVersions:
    """Config versions the applies with a receipt wrote: ``component/config`` -> ranges.

    A range ``(low, high)`` covers versions ``low < v <= high``. ``active`` is
    True when any receipt or record exists: then a change description alone
    never makes a version git's (anyone can type ``PR #1 ...`` in the UI).
    """

    ranges: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    active: bool = False

    def add(self, versions: dict[str, Any]) -> None:
        for key, pair in (versions or {}).items():
            if (
                isinstance(pair, list | tuple)
                and len(pair) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in pair)
            ):
                self.ranges.setdefault(str(key), []).append((pair[0], pair[1]))

    def holds(self, key: str, version: Any) -> bool:
        if not isinstance(version, int) or isinstance(version, bool):
            return False
        return any(low < version <= high for low, high in self.ranges.get(key, []))


def applied_versions(client: Any, root: Path) -> AppliedVersions:
    """The versions every local receipt and the directory's record wrote.

    The record covers an apply whose commit-back never reached git. Reading it
    is best effort: a failure leaves only the local receipts.
    """
    applied = AppliedVersions()
    for _path, data in receipts.list_receipts(root):
        applied.active = True
        applied.add(data.get("versions") or {})
    try:
        record = read_record(client, sync_directory(root))
    except KeboolaApiError:
        record = None
    if record:
        applied.active = True
        applied.add(record.get("versions") or {})
    return applied
