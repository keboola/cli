"""Storage changes of a merge request's source branch (DMD-3542).

``merge-request detail`` reads ``GET /v2/storage/branch/{id}/changes/tables``
and reports how the branch's tables differ from production, with warnings
for tables the merge cannot bring along. Informational only: ``mergeable``,
the blockers and the merge command never look at it.

The shape and the warning sentences are a common contract with the Keboola
MCP server (DMD-3541); change them there too, never here alone.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..errors import KeboolaApiError

# Ids listed per change type; the counts stay complete.
STORAGE_CHANGES_CAP = 20

CHANGE_NEW = "new"
CHANGE_MODIFIED = "modified"
CHANGE_DELETED = "deleted"
CHANGE_REMOVED_IN_PRODUCTION = "removedInProduction"

# Always present in ``counts`` / ``tables``, in this order; an unknown
# change type follows under its own name.
KNOWN_CHANGE_TYPES = (CHANGE_NEW, CHANGE_MODIFIED, CHANGE_DELETED, CHANGE_REMOVED_IN_PRODUCTION)

# Connection's answer (HTTP 400) for a dev branch of a project without branched
# storage (TableChangesRequireBranchedStorageException): the comparison does not
# apply there, nothing is broken. Shown as its own reason, never as a failure.
NOT_APPLICABLE_API_CODE = "storage.tables.changesRequireBranchedStorage"
NOT_APPLICABLE_REASON = "Storage Changes apply only to projects with branched storage."

CODE_REMOVED_IN_PRODUCTION = "TABLE_REMOVED_IN_PRODUCTION"
CODE_DELETED_IN_BRANCH = "TABLE_DELETED_IN_BRANCH"
CODE_NOT_TRACKED = "BRANCH_NOT_TRACKED"

# Wording approved by Jiri Semmler; verbatim in both tools.
REMOVED_IN_PRODUCTION_SENTENCE = (
    "Table {id} was pulled from production and later deleted there. "
    "The merged configurations will not find it in production."
)
DELETED_IN_BRANCH_SENTENCE = (
    "Table {id} was deleted in the branch. Merging does not delete it in production."
)
NOT_TRACKED_SENTENCE = (
    "This branch was created before removed tables were tracked, so tables removed "
    "in the branch or in production are not reported."
)

_WARNED: dict[str, tuple[str, str]] = {
    CHANGE_REMOVED_IN_PRODUCTION: (CODE_REMOVED_IN_PRODUCTION, REMOVED_IN_PRODUCTION_SENTENCE),
    CHANGE_DELETED: (CODE_DELETED_IN_BRANCH, DELETED_IN_BRANCH_SENTENCE),
}


class _Unavailable(Exception):
    """The section cannot be filled; ``reason`` is the string both tools show."""

    def __init__(self, reason: str, error: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error = error


def unavailable(reason: str, error: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "available": False,
        "unavailable_reason": reason,
        "unavailable_error": error,
        "tracked": None,
        "tables_tracked_since": None,
        "counts": {},
        "tables": {},
        "truncated": False,
        "cap": STORAGE_CHANGES_CAP,
        "warnings": [],
    }


def _reason_for_api_error(exc: KeboolaApiError) -> _Unavailable:
    api_code = (exc.details or {}).get("api_error_code")
    error = {
        "error_code": str(exc.error_code),
        "status_code": exc.status_code or None,
        "api_error_code": api_code,
        "message": exc.message,
    }
    if exc.status_code == 400 and api_code == NOT_APPLICABLE_API_CODE:
        return _Unavailable(NOT_APPLICABLE_REASON, error)
    if exc.status_code:
        return _Unavailable(f"HTTP {exc.status_code}: {exc.message}", error)
    return _Unavailable(f"network error: {exc.message}", error)


def _parse(payload: Any) -> tuple[Any, list[dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise _Unavailable(f"unexpected response: a {type(payload).__name__}, not an object")
    tables = payload.get("tables")
    if not isinstance(tables, list):
        raise _Unavailable("unexpected response: no list of tables")
    since = payload.get("tablesTrackedSince")
    if since is not None and not isinstance(since, str):
        raise _Unavailable("unexpected response: tablesTrackedSince is not a string")
    return since, [t for t in tables if isinstance(t, dict)]


def summarize(payload: Any) -> dict[str, Any]:
    """The ``storage_changes`` section from the endpoint's payload."""
    try:
        since, entries = _parse(payload)
    except _Unavailable as exc:
        return unavailable(exc.reason, exc.error)

    counts: dict[str, int] = dict.fromkeys(KNOWN_CHANGE_TYPES, 0)
    tables: dict[str, list[str]] = {t: [] for t in KNOWN_CHANGE_TYPES}
    warnings: list[dict[str, Any]] = []
    truncated = False
    for entry in entries:
        change_type = str(entry.get("changeType") or "")
        if not change_type:
            continue
        counts[change_type] = counts.get(change_type, 0) + 1
        listed = tables.setdefault(change_type, [])
        if len(listed) >= STORAGE_CHANGES_CAP:
            truncated = True
            continue
        table_id = str(entry.get("id") or "")
        listed.append(table_id)
        if change_type in _WARNED:
            code, sentence = _WARNED[change_type]
            warnings.append(
                {"code": code, "table_id": table_id, "message": sentence.format(id=table_id)}
            )
    # removedInProduction first, then deleted, each in the endpoint's order.
    order = {CODE_REMOVED_IN_PRODUCTION: 0, CODE_DELETED_IN_BRANCH: 1}
    warnings.sort(key=lambda w: order[w["code"]])
    # Key present and null = an untracked branch. Key missing = the backend
    # predates the field: tracking is unknown and nothing is claimed.
    known = "tablesTrackedSince" in payload
    if known and since is None:
        warnings.append(
            {"code": CODE_NOT_TRACKED, "table_id": None, "message": NOT_TRACKED_SENTENCE}
        )
    return {
        "available": True,
        "unavailable_reason": None,
        "unavailable_error": None,
        "tracked": (since is not None) if known else None,
        "tables_tracked_since": since,
        "counts": counts,
        "tables": tables,
        "truncated": truncated,
        "cap": STORAGE_CHANGES_CAP,
        "warnings": warnings,
    }


def unavailable_after(exc: KeboolaApiError | httpx.HTTPError | ValueError) -> dict[str, Any]:
    """The section for a read that raised."""
    if isinstance(exc, KeboolaApiError):
        reason = _reason_for_api_error(exc)
        return unavailable(reason.reason, reason.error)
    # A transport error the HTTP layer did not wrap, or a body that is not JSON.
    return unavailable(f"network error: {type(exc).__name__}: {exc}")


def read_storage_changes(client: Any, mr: dict[str, Any]) -> dict[str, Any]:
    """Read and summarize the source branch's storage changes; never raises."""
    branch_id = (mr.get("branches") or {}).get("branchFromId")
    if isinstance(branch_id, bool) or not isinstance(branch_id, int):
        return unavailable("the merge request names no source branch")
    try:
        payload = client.list_branch_table_changes(branch_id)
    except (KeboolaApiError, httpx.HTTPError, ValueError) as exc:
        return unavailable_after(exc)
    return summarize(payload)
