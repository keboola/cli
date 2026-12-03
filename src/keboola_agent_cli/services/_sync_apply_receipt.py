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
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import APPLY_DESCRIPTION_MAX_CHARS
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync.branch_scope import is_production
from ..sync.manifest import Manifest, load_manifest
from . import _sync_apply_record as record_ops
from ._drift_github import GitHub
from ._sync_project_guard import load_project_manifest

if TYPE_CHECKING:
    from .sync_service import SyncService

logger = logging.getLogger(__name__)

RECOVER_COMMAND = record_ops.RECOVER_COMMAND
# Re-exported for callers of this module (the record lives in ._sync_apply_record).
RECORD_KEY = record_ops.RECORD_KEY
TreeIds = record_ops.TreeIds
RecoveryNeed = record_ops.RecoveryNeed
created_objects = record_ops.created_objects
compact_record = record_ops.compact_record
read_record = record_ops.read_record
write_record = record_ops.write_record
recovery_need = record_ops.recovery_need
recovery_error = record_ops.recovery_error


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
    # False for `sync reconcile`: it pushes a scratch copy of the base branch,
    # creates nothing and must run while an apply waits for recovery.
    guard: bool = True


CONFLICT_HINT = (
    "Changed in Keboola after review; a Drift PR will bring it. Merge or reject that "
    "Drift PR; the next apply then retries this change."
)


def push_with_receipt(
    service: SyncService, run: Callable[[], dict[str, Any]], request: ReceiptRequest
) -> dict[str, Any]:
    """Run *run* (the real push) behind the recovery guard, recording a receipt.

    Outside a code-first tree, for a dev-branch target, or with ``guard`` off,
    *run* runs as before.
    """
    root = request.project_root
    manifest = load_manifest(root)
    if not manifest.gitops or not request.guard:
        return run()
    branch_id = service._resolve_branch_id(
        request.alias, manifest, root, branch_override=request.branch_override
    )
    if not is_production(manifest, branch_id):
        return run()
    project = service.resolve_projects([request.alias])[request.alias]
    # A tree of another project is refused before any record is read or
    # written: it must never overwrite that project's record.
    manifest = load_project_manifest(service, request.alias, project, root)
    directory = record_ops.sync_directory(root)
    with service._client_factory(project.stack_url, project.token) as client:
        # Only this sync directory's record (NB-8): another directory of the
        # same project keeps its own.
        record = read_record(client, directory, manifest.project.id)
        need = recovery_need(record, manifest, branch_id)
        if need is not None and not need.by_name:
            # A created object that is gone from Keboola (deleted since, e.g.
            # by an accepted Drift PR) needs no recovery.
            need = record_ops.drop_absent(client, branch_id, need)
        if need is not None and record is not None:
            raise recovery_error(record, need)
        if request.change_description is None:
            result = run()
        else:
            result = _run_recorded(client, run, request, manifest, branch_id, directory)
    _annotate_conflicts(result)
    return result


def _run_recorded(
    client: Any,
    run: Callable[[], dict[str, Any]],
    request: ReceiptRequest,
    before: Manifest,
    branch_id: int | None,
    directory: str,
) -> dict[str, Any]:
    root = request.project_root
    started = receipts.utc_now()
    sha = head_sha(root)
    receipt: dict[str, Any] = {
        "version": receipts.RECEIPT_FORMAT_VERSION,
        "receipt": receipts.receipt_name(started, sha),
        "project_id": before.project.id,
        "directory": directory,
        "source_sha": sha,
        "included_prs": sorted(set(request.included_prs)),
        "change_description": (request.change_description or "")[:APPLY_DESCRIPTION_MAX_CHARS],
        "started_at": started.isoformat(),
        "finished_at": None,
        "status": receipts.STATUS_STARTED,
        "state_persisted": False,
        "configs": [],
        "created": [],
        "errors": [],
    }
    try:
        receipts.write_receipt(root, receipt)
    except ValueError as exc:  # a symbolic link in .keboola/receipts: nothing pushed
        raise ConfigError(f"The apply receipt cannot be written: {exc}.") from None
    # Before the first config write: a run killed from here on leaves `started`.
    write_record(client, compact_record(receipt))
    # Versions before the writes: every version up to the one after them is the apply's (NB-7).
    before_versions = _versions(client, branch_id, receipt)
    try:
        result = run()
    except BaseException as exc:  # also KeyboardInterrupt: a cancelled CI run
        receipt["status"] = receipts.STATUS_FAILED
        receipt["errors"] = [_exception_item(exc)]
        # A push that raised part-way may have created something it never
        # recorded: recover by name, like a killed run (NB-1).
        receipt["unknown_outcome"] = (
            receipt["errors"][0]["error_code"] not in record_ops.NOTHING_WRITTEN_CODES
        )
        _close(client, receipt, root, before, branch_id)
        raise
    errors = list(result.get("errors") or [])
    # A local edit push held back (a conflict with Keboola, another branch's
    # tree) is not applied either: `partial`, so the next apply names the PR again.
    unapplied = errors or result.get("skipped_conflicts") or result.get("orphaned")
    receipt["status"] = receipts.STATUS_PARTIAL if unapplied else receipts.STATUS_OK
    if result.get("skipped_conflicts"):
        receipt["skipped_conflicts"] = result["skipped_conflicts"]
    receipt["errors"] = errors
    after_versions = _versions(client, branch_id, receipt)
    receipt["skipped_deletions"] = len(result.get("skipped_deletions") or [])
    path = _close(
        client, receipt, root, before, branch_id, result, (before_versions, after_versions)
    )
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
    result: dict[str, Any] | None = None,
    versions: tuple[dict[str, int], dict[str, int]] | None = None,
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
    if result is not None and versions is not None:
        receipt["configs"] = config_items(result, versions, receipt["created"])
        receipt["versions"] = written_versions(receipt["configs"], receipt["created"], versions)
        lost = unknown_creates(result, receipt["created"])
        if lost:
            receipt["unknown_creates"] = lost
            receipt["unknown_outcome"] = True
    path: Path | None = None
    try:
        path = receipts.write_receipt(root, receipt)
    except (OSError, ValueError) as exc:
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
        return {"error_code": ErrorCode.INTERRUPTED.value, "message": "The push was interrupted."}
    code = getattr(exc, "error_code", None)
    return {
        "error_code": str(getattr(code, "value", code) or type(exc).__name__),
        "message": str(getattr(exc, "message", "") or exc)[:500],
    }


def _versions(client: Any, branch_id: int | None, receipt: dict[str, Any]) -> dict[str, int]:
    """Current version of every config (one listing); empty, with a receipt warning, on failure."""
    try:
        listing = client.list_components_with_configs(branch_id=branch_id)
    except Exception as exc:  # best effort: a missing version only weakens drift's view
        message = getattr(exc, "message", None) or str(exc)
        receipt.setdefault("warnings", []).append(
            {"code": "VERSIONS_UNREADABLE", "message": f"Versions not recorded: {message}"}
        )
        return {}
    versions: dict[str, int] = {}
    for component in listing or []:
        for config in (component or {}).get("configurations") or []:
            version = config.get("version")
            if isinstance(version, int) and not isinstance(version, bool):
                versions[f"{component.get('id')}/{config.get('id')}"] = version
    return versions


def config_items(
    result: dict[str, Any],
    versions: tuple[dict[str, int], dict[str, int]],
    created: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One receipt item per config or row the push wrote or failed to write.

    A config created by this push has no id in its change (only a folder): the
    id comes from the created list, by component and path.
    """
    schedules = {
        str(s.get("config_id")): str(s.get("registration") or "")
        for s in result.get("schedules_activated") or []
        if isinstance(s, dict)
    }
    new_ids = {
        (str(c["component_id"]), str(c.get("path") or "")): str(c["config_id"])
        for c in created or []
        if not c.get("row_id")
    }
    items: list[dict[str, Any]] = []
    for change in result.get("pushed_details") or []:
        items.append(_item(change, versions, schedules, "", new_ids))
    for error in result.get("errors") or []:
        message = str(error.get("message") or "")
        items.append(_item(error, versions, schedules, message, new_ids))
    return items


def _item(
    change: dict[str, Any],
    versions: tuple[dict[str, int], dict[str, int]],
    schedules: dict[str, str],
    error: str,
    new_ids: dict[tuple[str, str], str],
) -> dict[str, Any]:
    component_id = str(change.get("component_id") or "")
    is_row = bool(change.get("is_row"))
    config_id = str((change.get("parent_config_id") if is_row else change.get("config_id")) or "")
    path = str(change.get("path") or "")
    if not is_row and change.get("change_type") == "added" and not error:
        config_id = new_ids.get((component_id, path), config_id)
    key = f"{component_id}/{config_id}"
    item: dict[str, Any] = {
        "component_id": component_id,
        "config_id": config_id,
        "path": path,
        "change_type": change.get("change_type") or "",
        "is_row": is_row,
        "version_before": versions[0].get(key),
        "version": versions[1].get(key),
        "error": error,
    }
    if config_id in schedules and component_id == "keboola.scheduler":
        item["schedule"] = schedules[config_id]
    if error and change.get("error_code"):
        item["error_code"] = str(change["error_code"])
    return item


def written_versions(
    items: list[dict[str, Any]],
    created: list[dict[str, Any]],
    versions: tuple[dict[str, int], dict[str, int]],
) -> dict[str, list[int]]:
    """``component/config`` -> ``[low, high]``: the versions this apply wrote (low exclusive).

    ``sync drift`` treats exactly these versions as git's (NB-7). A config
    created here owns every version up to ``high``.
    """
    before, after = versions
    created_keys = {f"{c['component_id']}/{c['config_id']}" for c in created}
    out: dict[str, list[int]] = {}
    for item in items:
        if item.get("error") or not item["config_id"]:
            continue
        key = f"{item['component_id']}/{item['config_id']}"
        high = after.get(key)
        if high is None:
            continue
        low = 0 if key in created_keys else before.get(key, high - 1)
        if low < high:
            out[key] = [low, high]
    return out


def unknown_creates(result: dict[str, Any], created: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Creates whose answer was lost and whose id this push did not record beforehand (NB-1).

    A config or row create records its id in ``pending_creates`` before the
    POST (#926): it is listed in *created* with ``outcome: "unknown"``, and the
    next push reads that id and adopts the object if the POST landed. A create
    without such a record (a data app, whose id the Data Science API chooses)
    may exist under an id nobody knows: it makes the outcome unknown.
    """
    pending: dict[str, int] = {}
    for item in created:
        if item.get("outcome") == "unknown":
            component_id = str(item["component_id"])
            pending[component_id] = pending.get(component_id, 0) + 1
    lost: list[dict[str, Any]] = []
    for error in result.get("errors") or []:
        if error.get("change_type") != "added":
            continue
        code = str(error.get("error_code") or "")
        if code not in record_ops.UNKNOWN_OUTCOME_CODES:
            continue
        component_id = str(error.get("component_id") or "")
        if pending.get(component_id, 0) > 0:
            pending[component_id] -= 1
            continue
        lost.append(
            {
                "component_id": component_id,
                "config_id": str(error.get("config_id") or ""),
                "error_code": code,
            }
        )
    return lost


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


def finalize(
    project_root: Path, persisted: bool, name: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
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
    if dry_run:
        return {
            "status": "dry_run",
            "would_change": changed,
            "receipt": path.name,
            "state_persisted": persisted,
        }
    if changed:
        data["state_persisted"] = persisted
        # Written back to the file that was validated and read, never to a
        # destination named inside its JSON.
        try:
            receipts.write_receipt(project_root, data, name=path.name)
        except ValueError as exc:
            raise ConfigError(f"The receipt {path.name} was not updated: {exc}.") from None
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
    return text[:APPLY_DESCRIPTION_MAX_CHARS]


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
