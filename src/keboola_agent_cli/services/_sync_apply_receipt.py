"""Apply receipts and the recovery guard of a code-first ``sync push`` (#1065, W14).

The apply workflow pushes the base branch to production, then commits back
what the push rewrote (new IDs, ciphertext, manifest). When that commit-back
does not reach git -- branch protection, a conflicting commit, a cancelled
run -- the IDs of the configs the push created are lost, and the next apply
would create them a second time. Two records prevent that:

- the **receipt** file in the tree (:mod:`..sync.apply_receipt`), committed
  back with the state and uploaded as an artifact, and
- the **record** Keboola keeps of the last apply: branch metadata
  ``KBC.kbagent.applyReceipt`` on the default branch. It survives a lost
  commit-back, which is the whole point: the next run reads it.

Before its first write, every production push in a code-first tree (not a
``--dry-run``) reads the record. When the last apply did not finish (status
``started``: killed or crashed) or created configs or rows the tree does not
track (by id, or by a ``pending_creates`` record that ``sync recover`` wrote),
the push refuses with ``APPLY_RECOVERY_REQUIRED`` and names ``sync recover``.
It never creates anything twice.

A push with ``--change-description`` (the apply workflows) also writes a new
receipt and a new record: ``started`` before the first write, the outcome
after it (also when the push raises or is interrupted).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync.branch_scope import is_production, same_branch
from ..sync.manifest import Manifest, load_manifest
from ._drift_github import GitHub
from ._sync_models import PENDING_CREATES_KEY
from ._sync_push_create import pending_config_creates

if TYPE_CHECKING:
    from .sync_service import SyncService

logger = logging.getLogger(__name__)

# Branch metadata key on the default branch that holds the last apply's record.
RECORD_KEY = "KBC.kbagent.applyReceipt"
# A record listing more created objects than this is cut and marked
# ``truncated``; `sync recover` then matches by name, like a killed run.
MAX_RECORD_ITEMS = 200
RECOVER_COMMAND = "kbagent sync recover --project ALIAS --directory DIR"
_MAX_DESCRIPTION = 1000


# --------------------------------------------------------------------------- #
# What the tree tracks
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
    """The configs and rows *after* tracks (or has pending) that *before* did not."""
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
                items.append({**item, "pending": True})
    holder = pending_config_creates(after, branch_id) or {}
    for key, config_id in (holder.get(PENDING_CREATES_KEY) or {}).items():
        component_id, _, path = str(key).partition("/")
        if (component_id, str(config_id)) not in known.configs:
            items.append(
                {
                    "component_id": component_id,
                    "config_id": str(config_id),
                    "path": path,
                    "pending": True,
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
# The record Keboola keeps
# --------------------------------------------------------------------------- #


def read_record(client: Any) -> dict[str, Any] | None:
    """The last apply's record from the default branch metadata; None when there is none.

    A value that is not a JSON object is treated as no record (nothing to
    recover from it) and logged.
    """
    for entry in client.list_branch_metadata(branch_id="default"):
        if isinstance(entry, dict) and entry.get("key") == RECORD_KEY:
            try:
                value = json.loads(str(entry.get("value") or ""))
            except ValueError:
                logger.warning("The %s metadata is not JSON; ignored.", RECORD_KEY)
                return None
            return value if isinstance(value, dict) else None
    return None


def write_record(client: Any, record: dict[str, Any]) -> None:
    """Replace the record (one metadata POST; the key is overwritten)."""
    value = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    client.set_branch_metadata([(RECORD_KEY, value)], branch_id="default")


def compact_record(receipt: dict[str, Any]) -> dict[str, Any]:
    """What Keboola keeps of a receipt: enough to name it and to recover its creates."""
    created = list(receipt.get("created") or [])
    record = {
        key: receipt.get(key)
        for key in (
            "receipt",
            "project_id",
            "source_sha",
            "included_prs",
            "change_description",
            "status",
            "started_at",
            "finished_at",
        )
    }
    record["created"] = created[:MAX_RECORD_ITEMS]
    if len(created) > MAX_RECORD_ITEMS:
        record["truncated"] = True
    return record


@dataclass
class RecoveryNeed:
    """Why the last apply still needs ``sync recover`` (none: the tree is safe to push)."""

    reason: str
    missing: list[dict[str, Any]] = field(default_factory=list)


def recovery_need(
    record: dict[str, Any] | None, manifest: Manifest, branch_id: int | None
) -> RecoveryNeed | None:
    """The recovery the record asks for before the next push, or None.

    - ``started``: the apply was killed or crashed before it recorded what it
      created, so nobody knows; ``sync recover`` matches by name.
    - ``truncated``: too many creates to list; recovered the same way.
    - otherwise: every config and row it created must be known to the tree by
      id (the commit-back reached git, or ``sync recover`` was merged).
    """
    if not record:
        return None
    status = record.get("status")
    if status == receipts.STATUS_STARTED:
        return RecoveryNeed(
            "the apply did not finish (the run was cancelled or crashed), so what it "
            "created is not known"
        )
    if record.get("truncated"):
        return RecoveryNeed("the apply created more objects than its record lists")
    tree = TreeIds.of(manifest, branch_id)
    missing = [item for item in record.get("created") or [] if not tree.holds(item)]
    if missing:
        return RecoveryNeed(
            f"the apply created {len(missing)} object(s) this tree does not track: its state "
            "did not reach git (the commit-back failed or was cancelled)",
            missing,
        )
    return None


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
            "missing": need.missing,
            "recovery_command": RECOVER_COMMAND,
        },
    )


def _label(item: dict[str, Any]) -> str:
    base = f"{item.get('component_id')}/{item.get('config_id')}"
    return f"{base} row {item['row_id']}" if item.get("row_id") else base


# --------------------------------------------------------------------------- #
# The push
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ReceiptRequest:
    """What the caller asked of one push (CLI options)."""

    alias: str
    project_root: Path
    branch_override: int | None
    change_description: str | None
    included_prs: Sequence[int] = ()


CONFLICT_HINT = (
    "Changed in Keboola after review; a Drift PR will bring it. Merge or reject that "
    "Drift PR; the next apply then retries this change."
)


def push_with_receipt(
    service: SyncService, run: Callable[[], dict[str, Any]], request: ReceiptRequest
) -> dict[str, Any]:
    """Run *run* (the real push) behind the recovery guard, recording a receipt.

    Outside a code-first tree, or for a dev-branch target, *run* runs as before.
    """
    root = request.project_root
    manifest = load_manifest(root)
    if not manifest.gitops:
        return run()
    branch_id = service._resolve_branch_id(
        request.alias, manifest, root, branch_override=request.branch_override
    )
    if not is_production(manifest, branch_id):
        return run()
    project = service.resolve_projects([request.alias])[request.alias]
    with service._client_factory(project.stack_url, project.token) as client:
        record = read_record(client)
        need = recovery_need(record, manifest, branch_id)
        if need is not None and record is not None:
            raise recovery_error(record, need)
        if request.change_description is None:
            result = run()
        else:
            result = _run_recorded(client, run, request, manifest, branch_id)
    _annotate_conflicts(result)
    return result


def _run_recorded(
    client: Any,
    run: Callable[[], dict[str, Any]],
    request: ReceiptRequest,
    before: Manifest,
    branch_id: int | None,
) -> dict[str, Any]:
    root = request.project_root
    started = receipts.utc_now()
    sha = head_sha(root)
    receipt: dict[str, Any] = {
        "version": receipts.RECEIPT_FORMAT_VERSION,
        "receipt": receipts.receipt_name(started, sha),
        "project_id": before.project.id,
        "source_sha": sha,
        "included_prs": sorted(set(request.included_prs)),
        "change_description": request.change_description,
        "started_at": started.isoformat(),
        "finished_at": None,
        "status": receipts.STATUS_STARTED,
        "state_persisted": False,
        "configs": [],
        "created": [],
        "errors": [],
    }
    receipts.write_receipt(root, receipt)
    # Before the first config write: a run killed from here on leaves `started`.
    write_record(client, compact_record(receipt))
    try:
        result = run()
    except BaseException as exc:  # also KeyboardInterrupt: a cancelled CI run
        receipt["status"] = receipts.STATUS_FAILED
        receipt["errors"] = [_exception_item(exc)]
        _close(client, receipt, root, before, branch_id)
        raise
    errors = list(result.get("errors") or [])
    receipt["status"] = receipts.STATUS_PARTIAL if errors else receipts.STATUS_OK
    receipt["errors"] = errors
    receipt["configs"] = config_items(result, _versions(client, branch_id, receipt))
    receipt["skipped_deletions"] = len(result.get("skipped_deletions") or [])
    path = _close(client, receipt, root, before, branch_id)
    result["receipt"] = {
        "path": str(path.relative_to(root).as_posix()) if path else None,
        "status": receipt["status"],
        "source_sha": sha,
        "included_prs": receipt["included_prs"],
        "created": len(receipt["created"]),
    }
    return result


def _close(
    client: Any,
    receipt: dict[str, Any],
    root: Path,
    before: Manifest,
    branch_id: int | None,
) -> Path | None:
    """Record the outcome in the file and in Keboola; a failure here never hides the push's."""
    receipt["finished_at"] = receipts.utc_now().isoformat()
    try:
        after = load_manifest(root)
    except Exception:  # an unreadable manifest: the record keeps `started` semantics
        logger.warning("The manifest could not be read after the push; creates not listed.")
        receipt["status"] = receipts.STATUS_STARTED
        after = None
    if after is not None:
        receipt["created"] = created_objects(before, after, branch_id)
    path: Path | None = None
    try:
        path = receipts.write_receipt(root, receipt)
    except OSError as exc:
        logger.warning("The apply receipt could not be written: %s", exc)
    try:
        write_record(client, compact_record(receipt))
    except Exception as exc:
        # The record still says `started`: the next push asks for recovery,
        # which is the safe side.
        logger.warning("The apply record could not be updated in Keboola: %s", exc)
    return path


def _exception_item(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, KeyboardInterrupt):
        return {"error_code": "INTERRUPTED", "message": "The push was interrupted."}
    code = getattr(exc, "error_code", None)
    return {
        "error_code": str(getattr(code, "value", code) or type(exc).__name__),
        "message": str(getattr(exc, "message", "") or exc)[:500],
    }


def _versions(client: Any, branch_id: int | None, receipt: dict[str, Any]) -> dict[str, int]:
    """Current version of every config (one listing); empty, with a receipt warning, on failure."""
    try:
        listing = client.list_components_with_configs(branch_id=branch_id)
    except KeboolaApiError as exc:
        receipt.setdefault("warnings", []).append(
            {"code": "VERSIONS_UNREADABLE", "message": f"Versions not recorded: {exc.message}"}
        )
        return {}
    versions: dict[str, int] = {}
    for component in listing or []:
        for config in (component or {}).get("configurations") or []:
            version = config.get("version")
            if isinstance(version, int) and not isinstance(version, bool):
                versions[f"{component.get('id')}/{config.get('id')}"] = version
    return versions


def config_items(result: dict[str, Any], versions: dict[str, int]) -> list[dict[str, Any]]:
    """One receipt item per config or row the push wrote or failed to write."""
    schedules = {
        str(s.get("config_id")): str(s.get("registration") or "")
        for s in result.get("schedules_activated") or []
        if isinstance(s, dict)
    }
    items: list[dict[str, Any]] = []
    for change in result.get("pushed_details") or []:
        items.append(_item(change, versions, schedules, error=""))
    for error in result.get("errors") or []:
        items.append(_item(error, versions, schedules, error=str(error.get("message") or "")))
    return items


def _item(
    change: dict[str, Any], versions: dict[str, int], schedules: dict[str, str], error: str
) -> dict[str, Any]:
    component_id = str(change.get("component_id") or "")
    is_row = bool(change.get("is_row"))
    config_id = str((change.get("parent_config_id") if is_row else change.get("config_id")) or "")
    item: dict[str, Any] = {
        "component_id": component_id,
        "config_id": config_id,
        "path": change.get("path") or "",
        "change_type": change.get("change_type") or "",
        "is_row": is_row,
        "version": versions.get(f"{component_id}/{config_id}"),
        "error": error,
    }
    if config_id in schedules and component_id == "keboola.scheduler":
        item["schedule"] = schedules[config_id]
    if error and change.get("error_code"):
        item["error_code"] = str(change["error_code"])
    return item


def _annotate_conflicts(result: dict[str, Any]) -> None:
    """In code-first mode a 412 means: changed in Keboola after review (W15)."""
    for error in result.get("errors") or []:
        if str(error.get("error_code") or "") == ErrorCode.SYNC_CONFLICT.value:
            message = str(error.get("message") or "")
            if CONFLICT_HINT not in message:
                error["message"] = f"{CONFLICT_HINT} {message}".strip()


def head_sha(root: Path) -> str:
    """The full sha of HEAD of the repository holding *root*; '' outside git."""
    try:
        return GitHub(root).run(["git", "rev-parse", "HEAD"]).strip()
    except KeboolaApiError:
        return ""


# --------------------------------------------------------------------------- #
# `sync receipt finalize`
# --------------------------------------------------------------------------- #


def finalize(project_root: Path, persisted: bool, name: str | None = None) -> dict[str, Any]:
    """Set ``state_persisted`` on receipt *name* (default: the newest; local file only).

    The apply workflow runs it right before the commit-back commit (the file
    reaches git only with the state, so ``true`` there is accurate) and again
    with ``persisted=False`` when that commit could not be pushed, before the
    receipt is uploaded as an artifact.
    """
    if name is not None:
        found = receipts.by_name(project_root, name)
        if found is None:
            raise ConfigError(f"No receipt {name!r} in {receipts.receipts_dir(project_root)}.")
    else:
        found = receipts.latest(project_root)
    if found is None:
        return {"status": "no_receipt", "receipt": None, "state_persisted": None}
    path, data = found
    changed = data.get("state_persisted") is not persisted
    if changed:
        data["state_persisted"] = persisted
        receipts.write_receipt(project_root, data)
    return {
        "status": "updated" if changed else "unchanged",
        "receipt": path.name,
        "state_persisted": persisted,
    }


# --------------------------------------------------------------------------- #
# `sync receipt prs`: the pull requests an apply includes
# --------------------------------------------------------------------------- #

_MERGE_PR = re.compile(r"^Merge pull request #(\d+)\b")
_SQUASH_PR = re.compile(r"\(#(\d+)\)\s*$")
_FIELD = "\x1f"


def pr_numbers(subjects: Sequence[str]) -> list[int]:
    """PR numbers of merge (``Merge pull request #N``) and squash (``... (#N)``) subjects, in order."""
    found: list[int] = []
    for subject in subjects:
        match = _MERGE_PR.search(subject) or _SQUASH_PR.search(subject)
        if match and int(match.group(1)) not in found:
            found.append(int(match.group(1)))
    return found


def describe(short_sha: str, prs: list[dict[str, Any]], head_author: str, head_subject: str) -> str:
    """The change description an apply writes; names every included PR.

    One PR keeps the established form ``PR #N <sha> by <login>: <title>``;
    several become ``PRs #41, #42 <sha> by alice, bob: <title>; <title>``.
    Without a PR: ``Commit <sha> by <author>: <subject>``.
    """
    if not prs:
        text = f"Commit {short_sha} by {head_author or 'unknown'}: {head_subject}"
    elif len(prs) == 1:
        pr = prs[0]
        text = f"PR #{pr['number']} {short_sha} by {pr['login'] or 'unknown'}: {pr['title'][:200]}"
    else:
        numbers = ", ".join(f"#{pr['number']}" for pr in prs)
        logins = ", ".join(dict.fromkeys(pr["login"] or "unknown" for pr in prs))
        titles = "; ".join(pr["title"][:100] for pr in prs)
        text = f"PRs {numbers} {short_sha} by {logins}: {titles}"
    return text[:_MAX_DESCRIPTION]


def included_pull_requests(project_root: Path, gh: GitHub) -> dict[str, Any]:
    """The pull requests merged since the last ``ok`` receipt, and the change description.

    The range is ``<last ok receipt's source_sha>..HEAD`` on the first-parent
    line (the merge and squash commits of the base branch). Without such a
    receipt only HEAD is read. When that commit is not in this checkout (a
    shallow clone) only HEAD is read too, with a ``RECEIPT_RANGE_UNKNOWN``
    warning. Each PR's author and title come from ``gh``; when ``gh`` fails
    they stay empty (one ``GH_UNAVAILABLE`` warning) and the description still
    names every PR number.
    """
    warnings: list[dict[str, str]] = []
    head = gh.run(["git", "rev-parse", "HEAD"]).strip()
    last = receipts.last_successful(project_root)
    since = str(last["source_sha"]) if last else ""
    subjects: list[str] = []
    if since and since != head:
        if gh.ok(["git", "cat-file", "-e", f"{since}^{{commit}}"]):
            out = gh.run(
                ["git", "log", "--first-parent", "--reverse", "--format=%s", f"{since}..HEAD"]
            )
            subjects = out.splitlines()
        else:
            warnings.append(
                {
                    "code": "RECEIPT_RANGE_UNKNOWN",
                    "message": f"The last applied commit {since[:12]} is not in this checkout "
                    "(a shallow clone?); only the newest commit was read. Check out with "
                    "fetch-depth: 0.",
                }
            )
    head_line = gh.run(["git", "log", "-1", f"--format=%an{_FIELD}%s", "HEAD"]).strip()
    author, _, subject = head_line.partition(_FIELD)
    if not subjects and since != head:
        subjects = [subject]
    prs = [_pr_info(gh, number, warnings) for number in pr_numbers(subjects)]
    return {
        "since_sha": since or None,
        "head_sha": head,
        "prs": prs,
        "change_description": describe(head[:7], prs, author, subject),
        "warnings": warnings,
    }


def _pr_info(gh: GitHub, number: int, warnings: list[dict[str, str]]) -> dict[str, Any]:
    """Author login and title of one PR; empty when ``gh`` cannot read it."""
    info: dict[str, Any] = {"number": number, "login": "", "title": ""}
    try:
        out = gh.run(["gh", "pr", "view", str(number), "--json", "number,title,author"])
        data = json.loads(out or "{}")
    except (KeboolaApiError, ValueError) as exc:
        if not any(w["code"] == "GH_UNAVAILABLE" for w in warnings):
            message = getattr(exc, "message", None) or str(exc)
            warnings.append(
                {"code": "GH_UNAVAILABLE", "message": f"PR authors and titles not read: {message}"}
            )
        return info
    if isinstance(data, dict):
        author = data.get("author")
        info["login"] = str(author.get("login") or "") if isinstance(author, dict) else ""
        info["title"] = " ".join(str(data.get("title") or "").split())
    return info
