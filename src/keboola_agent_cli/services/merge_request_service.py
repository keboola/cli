"""Merge-request service -- MR lifecycle, status derivation, error mapping (DMD-1899).

Business logic for the future ``kbagent merge-request`` command group, over the
Layer 3 namespace ``client.merge_requests`` (shipped in #556) and the config
diff/rebase endpoints in ``client/configs.py``. Scope is the **non-SOX** flow
(``branches-merge-requests``). Design record: the merge-request RFC set --
the L2 RFC and the wire-truth notes referenced throughout this module -- lives
on branch ``ms/merge-requests-rfcs`` (kept out of main deliberately) and in
DMD-1899.

The module-level functions below are the **status-derivation polyfill**: the
derived vocabulary (``derived_state`` / ``merge_blockers`` / ``allowed_actions``
/ ``viewer``) belongs on the backend so the UI, this CLI, and the MCP tools
consume one evaluation instead of re-deriving it three times (the way GitHub
serializes ``mergeable_state`` / ``reviewDecision`` / ``viewer*``). Connection
tracks that as DMD-1988; until it lands, every function here reads the future
serialized field FIRST and only falls back to the local decision table --
delete the fallbacks when DMD-1988 ships. The canonical decision tables live
in the L2 RFC and in DMD-1988; the local logic is a port of the UI list badge
(``kbc-ui .../merge-requests/components/MergeRequestRow.tsx`` + ``helpers.ts``).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..client import KeboolaClient
from ..constants import (
    BRANCHES_MERGE_REQUESTS_FEATURE,
    MERGE_REQUEST_EXTERNAL_ID_MAX_LENGTH,
    MERGE_REQUEST_REASON_MAX_LENGTH,
    PROTECTED_DEFAULT_BRANCH_FEATURE,
)
from ..effective_branch import record_branch
from ..errors import (
    ConfigError,
    ErrorCode,
    FeatureNotEnabledError,
    KeboolaApiError,
    request_outcome_unknown,
)
from ..http_base import _bound_error_params
from ..json_utils import DiffEntry, compute_diff_entries
from ..models import ProjectConfig
from ._merge_request_storage_changes import read_storage_changes, unavailable_after
from .base import BaseService, find_default_branch_id

logger = logging.getLogger(__name__)

# Raw lifecycle state -> derived_state, before the reviewer-based overrides.
# `published`/`canceled` get client-facing names matching the UI list badge
# ("Merged"/"Closed"); `in_merge` is named even though the UI badge omits it.
_DERIVED_STATE_BY_RAW: dict[str, str] = {
    "development": "in_development",
    "in_review": "in_review",
    "approved": "approved",
    "in_merge": "in_merge",
    "published": "merged",
    "canceled": "closed",
}
# The server `derivedState` values derive_state accepts.
_DERIVED_STATES: frozenset[str] = frozenset(_DERIVED_STATE_BY_RAW.values()) | {"rejected"}

# Mechanical action availability per raw state, verified against the Symfony
# workflow (MergeRequestLifecycleStateMachine + its guards):
# - `approve` exists ONLY in in_review (the transition's sole `from` place);
#   from `approved` the backend answers 422. Even in in_review it is further
#   gated by AddApprovalGuard (not the creator, not already approved,
#   required count not yet reached) -- which no state-only table can express.
#   With the non-SOX default of 0 required approvals, approve is 422 in every
#   state and in_review itself is unreachable (request-review jumps straight
#   to approved via skip_review).
# - `merge` appears for `development` because a non-SOX merge from there
#   succeeds when approvals suffice (the backend auto-applies skip_review).
# - `update` is blocked server-side only in the terminal states
#   (published/canceled) -- an in_merge MR is still updatable.
# - `resolve_conflicts` (diff+rebase) is allowed while the MR is open; the
#   in_merge branch lock is enforced on the SOX path only, but rebasing
#   mid-merge is pointless, so the table deliberately omits it there.
# Deliberately state-only: roles and features are the pre-flight's job
# client-side, and the backend can honor them once it serializes
# `allowedActions` (DMD-1988).
_ALLOWED_ACTIONS_BY_STATE: dict[str, tuple[str, ...]] = {
    "development": ("request_review", "merge", "update", "resolve_conflicts"),
    "in_review": ("approve", "request_changes", "update", "resolve_conflicts"),
    "approved": ("request_changes", "merge", "update", "resolve_conflicts"),
    "in_merge": ("update",),
    "published": (),
    "canceled": (),
}


# Everything `list_merge_requests`' --state filter accepts: the derived
# vocabulary plus the raw lifecycle states (the two overlap on purpose).
# Public: Layer 1 enumerates it in --state help text and pre-validates to
# exit 2 (house precedent: notification_service's KNOWN_EVENTS).
STATE_FILTER_VOCABULARY: frozenset[str] = (
    frozenset(_DERIVED_STATE_BY_RAW) | frozenset(_DERIVED_STATE_BY_RAW.values()) | {"rejected"}
)

# The resolve_conflict take modes. Public for the same reason.
TAKE_MODES: tuple[str, ...] = ("ours", "theirs", "delete")

# The content keys a diff side's envelope must carry for the side to be
# classifiable / composable (`description` is nullable and may be absent on a
# take side -- see resolve_conflict; it is not required here).
_REQUIRED_CONTENT_KEYS: tuple[str, ...] = ("name", "rows", "configuration", "isDisabled")


def _envelope_holes(side: dict[str, Any]) -> list[str]:
    """Required content keys a (non-null, non-deleted) side's envelope does not
    USABLY carry -- absent, or present but ``None``, or a blank ``name``.

    This is the SAME criterion ``resolve_conflict``'s replace guard applies to a
    caller-authored body (``key not in body or body[key] is None``, plus the
    non-empty ``name``). It must be: the candidate ``get_config_diff`` composes
    is what the guard later receives, so a key this function accepts and the
    guard refuses is a file kbagent writes and then blames the caller for
    (PR #736 review: an envelope with ``"name": null`` passed here and
    failed there). An empty envelope reports all four.
    """
    envelope = side.get("diff") or {}
    holes = [key for key in _REQUIRED_CONTENT_KEYS if envelope.get(key) is None]
    if "name" not in holes and not str(envelope.get("name") or "").strip():
        holes.insert(0, "name")
    return holes


# The auto-merge vocabulary (AutoMergeStrategy enum, wire-exact). Public and
# validated HERE so the CLI and the serve router cannot drift from each other:
# an arming value one surface recognises and the other does not is a safety
# divergence (--deny-destructive would stop escalating on one of them).
AUTO_MERGE_DISARMED = "none"
AUTO_MERGE_STRATEGIES: tuple[str, ...] = ("immediately", "scheduled", AUTO_MERGE_DISARMED)


def validate_auto_merge_flags(strategy: str | None, at: str | None) -> str | None:
    """Return the usage-error message for a bad strategy / strategy-at pairing, or
    None when the pair is acceptable. Pure: the caller decides how to fail
    (exit 2 on the CLI, 400 over REST)."""
    if strategy is not None and strategy not in AUTO_MERGE_STRATEGIES:
        return f"Unknown auto-merge strategy {strategy!r}: use {', '.join(AUTO_MERGE_STRATEGIES)}."
    if strategy == "scheduled" and not at:
        return "Auto-merge strategy 'scheduled' requires an auto-merge time (auto_merge_at)."
    if at is not None and strategy != "scheduled":
        return "An auto-merge time is only meaningful with the 'scheduled' strategy."
    return None


def _too_long(label: str, value: str | None, cap: int) -> None:
    """Refuse a field over its server-side cap with INVALID_ARGUMENT -- the code
    app.py maps to HTTP 400 and the CLI pre-checks to exit 2 (one constant, one
    rule, two surfaces mapping the result)."""
    if value is not None and len(value) > cap:
        raise KeboolaApiError(
            message=f"{label} is capped at {cap} characters (got {len(value)}).",
            status_code=400,
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
        )


def arms_auto_merge(strategy: str | None) -> bool:
    """True when the value ARMS auto-merge (anything but absent or the disarm)."""
    return strategy is not None and strategy != AUTO_MERGE_DISARMED


def _same_id(a: Any, b: Any) -> bool:
    """Compare two ids that may arrive as int or str (approverId is a string
    on the wire while creator.id and reviewer.id are numbers)."""
    return a is not None and b is not None and str(a) == str(b)


def _coerce_branch_id(value: Any) -> int | None:
    """A wire branch id as int, or None when absent or not numeric.

    The payload mixes int and str ids (the reason _same_id exists); a
    non-numeric value must degrade to "no usable branch id", never to an
    unhandled ValueError on the error path.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _creator_id(mr: dict[str, Any]) -> Any:
    return (mr.get("creator") or {}).get("id")


def derive_state(mr: dict[str, Any]) -> str:
    """Derive the client-facing lifecycle state of a merge request.

    Server-first: prefers a serialized ``derivedState`` when Connection ships
    it (DMD-1988); the local fallback is the UI list badge's decision table,
    evaluated in order:

    - ``rejected``: ``development`` + a non-creator reviewer with
      ``status=rejected``.
    - ``closed``: ``canceled``, or ``development`` + the creator's
      self-rejection -- the UI "cancel" action reuses request-changes under
      the hood, so a self-closed MR keeps ``state=development``.
    - otherwise the raw state mapped through ``_DERIVED_STATE_BY_RAW``
      (an unknown or missing raw state is ``unknown``; ``state`` keeps the
      raw value). A server ``derivedState`` outside the known vocabulary is
      ignored the same way the MCP server ignores it.

    Reliability caveat (verified against Connection): ``reviewers[].status`` is
    populated only within a review
    round anchored by an actual ``request_review`` event, and a non-reviewer's
    decision (the creator's included -- the creator can never BE a reviewer)
    is dropped whenever explicit reviewers exist. ``skip_review`` writes no
    activity event, so in a project with the non-SOX default of 0 required
    approvals every status is ``null`` and the ``rejected`` / self-``closed``
    overrides never fire -- the same blind spot the UI badge has, since this
    table is its port. The truth lives in the MR's activity log
    (``changes_requested`` events, un-shadowed and un-anchored); serializing a
    reliable ``derivedState`` from it is exactly what DMD-1988 asks Connection
    to do. The fallback here stays best-effort by design.
    """
    server = mr.get("derivedState")
    if isinstance(server, str) and server in _DERIVED_STATES:
        return server

    state = mr.get("state") or ""
    creator_id = _creator_id(mr)
    non_creator_rejected = False
    creator_self_rejected = False
    for reviewer in mr.get("reviewers") or []:
        if reviewer.get("status") != "rejected":
            continue
        if _same_id(reviewer.get("id"), creator_id):
            creator_self_rejected = True
        else:
            non_creator_rejected = True

    if state == "development" and non_creator_rejected:
        return "rejected"
    if state == "canceled" or (state == "development" and creator_self_rejected):
        return "closed"
    return _DERIVED_STATE_BY_RAW.get(state, "unknown")


def derive_merge_blockers(mr: dict[str, Any], conflicts: list[dict[str, Any]] | None) -> list[str]:
    """Derive what currently blocks ``merge`` -- a list, so concurrent
    blockers don't mask each other (unlike GitHub's single-valued
    ``mergeable_state``).

    Server-first (``mergeBlockers``, DMD-1988): the server's list, unknown
    kinds included, plus ``conflicts`` when the live list is non-empty.
    Local fallback, in deterministic order:

    - ``conflicts``: the live conflicts list is non-empty. Pass ``None`` when
      conflicts were not fetched (list rows) -- absence of data is not
      absence of conflicts, so ``None`` simply skips the check.
    - ``approvals``: ``state == in_review`` -- the state machine collapses
      the requirement (insufficient approvals is the only way to sit there).
      No count is reported until Connection serializes it (DMD-1969).
    - ``state``: ``in_merge`` / ``published`` / ``canceled`` -- merge is not
      applicable. An unknown (or missing) raw state blocks too: when unsure
      the answer is "not mergeable", never ``mergeable: true`` (the MCP
      server's ``derive_merge_blockers`` behaves the same).

    Purely informational, NOT a guard: the backend stays the authority via
    the merge 409 (conflicts are validated live on every attempt). Note a
    ``rejected`` MR has no blocker -- it sits in ``development`` and a
    non-SOX merge from there succeeds (auto skip_review); the story is told
    by ``derived_state``.
    """
    server = mr.get("mergeBlockers")
    if isinstance(server, list):
        # Kept verbatim, unknown kinds included (review_not_requested,
        # merge_in_progress, ... arrive later): a blocker kbagent does not know
        # still blocks, so `mergeable` stays false. The live conflicts list this
        # call just fetched is unioned in -- the server's list is serialized
        # with the MR and must not hide a conflict that exists now (DMD-3050,
        # same rule as the MCP server's derive_merge_blockers).
        blockers = [blocker for blocker in server if isinstance(blocker, str) and blocker]
        if conflicts and "conflicts" not in blockers:
            blockers.append("conflicts")
        return blockers

    state = mr.get("state") or ""
    blockers: list[str] = []
    if conflicts:
        blockers.append("conflicts")
    if state == "in_review":
        blockers.append("approvals")
    if state in ("in_merge", "published", "canceled") or state not in _DERIVED_STATE_BY_RAW:
        blockers.append("state")
    return blockers


def derive_allowed_actions(mr: dict[str, Any]) -> list[str]:
    """Derive which MR actions the current state mechanically allows.

    Server-first (``allowedActions``, DMD-1988). The local fallback is
    state-only (see ``_ALLOWED_ACTIONS_BY_STATE``); an unknown state yields
    an empty list rather than guessing.
    """
    server = mr.get("allowedActions")
    if isinstance(server, list):
        return [str(action) for action in server]
    return list(_ALLOWED_ACTIONS_BY_STATE.get(mr.get("state") or "", ()))


def _server_viewer(mr: dict[str, Any]) -> dict[str, Any] | None:
    """The server-serialized ``viewer`` block, or None when absent/unusable.

    THE single predicate for "did DMD-1988 land": both ``derive_viewer`` and
    ``get_merge_request``'s verify_token skip use it, so they can never
    disagree on what counts as a usable server field (a bare ``viewer: {}``
    or one with foreign keys must fall back to the local derivation, not
    silently yield None flags).
    """
    server = mr.get("viewer")
    if isinstance(server, dict) and ("isCreator" in server or "hasApproved" in server):
        return server
    return None


def derive_viewer(mr: dict[str, Any], admin_id: int | None) -> dict[str, bool | None]:
    """Derive the caller-relative flags: am I the creator, did I approve.

    ``admin_id`` is the caller's user id from ``verify_token`` (the response's
    ``admin`` block); when it is ``None`` both flags are ``None`` -- honest
    "unknown", not ``False``. In practice that branch is defense in depth
    rather than a reachable path: a scoped token (no admin identity) is
    denied by ``MergeRequestVoter`` on the detail/conflicts endpoints before
    this function ever runs. Server-first (``viewer`` with
    ``isCreator``/``hasApproved``, DMD-1988). These flags are what turns a
    blocker into a next step: ``approvals`` + ``has_approved=True`` means
    "wait for the other reviewers", not "approve it".
    """
    server = _server_viewer(mr)
    if server is not None:
        return {
            "is_creator": server.get("isCreator"),
            "has_approved": server.get("hasApproved"),
        }

    if admin_id is None:
        return {"is_creator": None, "has_approved": None}
    is_creator = _same_id(_creator_id(mr), admin_id)
    has_approved = any(
        _same_id(approval.get("approverId"), admin_id) for approval in mr.get("approvals") or []
    )
    return {"is_creator": is_creator, "has_approved": has_approved}


def _enrich_row(mr: dict[str, Any]) -> dict[str, Any]:
    """Row-level enrichment applied to every MR the service returns: raw MR +
    derived_state + allowed_actions (both are free -- state-only). Conflicts
    are not fetched here, so no blockers -- detail-level enrichment does that.
    A --json consumer of create/update/transitions can answer "what can I do
    next" without a second call.

    State-only also means FEATURE-BLIND: on a project that once had merge
    requests and lost the feature, rows still advertise write actions the
    pre-flight will refuse. Deliberate -- closing it would cost a
    verify_token GET on every non-empty list for a rare configuration, and
    the pre-flight answers any attempted write with the precise error; the
    real fix is the server serializing ``allowedActions`` (DMD-1988), which
    can honor features."""
    return {
        **mr,
        "derived_state": derive_state(mr),
        "allowed_actions": derive_allowed_actions(mr),
    }


class MergeRequestService(BaseService):
    """Business logic for the non-SOX merge-request lifecycle.

    Single-project operations over ``client.merge_requests`` (Layer 3, #556).
    Reads pass through with derived-status enrichment; writes run the
    ``branches-merge-requests`` pre-flight first, because a missing feature
    surfaces as a 403 byte-for-byte identical to a role denial and only a
    client-side check can word the real error.

    Uses dependency injection for config_store and client_factory.
    """

    # States whose source branch still exists and whose conflicts endpoint is
    # meaningful; for published/canceled MRs the branch is deleted and
    # branchFromId is null.
    _OPEN_STATES = ("development", "in_review", "approved")

    def _project(self, alias: str) -> ProjectConfig:
        return self.resolve_projects([alias])[alias]

    def _require_merge_requests_feature(self, client: KeboolaClient) -> None:
        """Refuse a write early when the project lacks the non-SOX MR feature.

        Server-side, the six MR writes accept `protected-default-branch` OR
        `branches-merge-requests` (only /rebase requires the latter), so this
        pre-flight fences off SOX projects ONLY as long as a SOX project
        never also carries `branches-merge-requests` -- and it is deliberately
        stricter than the server for a project with only
        `protected-default-branch` (SOX approvals semantics are out of
        kbagent's scope). See the L2 RFC (module docstring says where).
        """
        if client.has_feature(BRANCHES_MERGE_REQUESTS_FEATURE):
            return
        # The features cache is already loaded by the has_feature call above,
        # so telling a SOX project apart from a plain "not enabled" is free --
        # and the two need different advice: a SOX refusal is deliberate CLI
        # policy, a missing feature is something to enable.
        if client.has_feature(PROTECTED_DEFAULT_BRANCH_FEATURE):
            raise FeatureNotEnabledError(
                "This is a SOX project ('protected-default-branch'): kbagent "
                "deliberately does not support its merge-request approvals flow, "
                "although the server would accept some writes. Use the Keboola UI "
                "for SOX merge requests."
            )
        raise FeatureNotEnabledError(
            "Merge requests are not enabled on this project: the "
            f"'{BRANCHES_MERGE_REQUESTS_FEATURE}' feature is missing. Without this "
            "pre-flight the API would answer an unexplained 403 (identical to a "
            "role denial). Ask Keboola support to enable the feature."
        )

    # -- Reads ----------------------------------------------------------------

    def list_merge_requests(self, alias: str, state: str | None = None) -> dict[str, Any]:
        """List the project's merge requests, each with ``derived_state``.

        ``state`` filters client-side (the endpoint declares no query
        parameters): a value matching either the derived vocabulary
        (``rejected``, ``merged``, ``closed``, ...) or a raw lifecycle state
        (``published``, ...) keeps the row; matching is case-insensitive. An
        unknown value is refused with the accepted list -- the vocabulary is
        closed and known here, and a typo returning a silent ``count: 0``
        would read as "no MRs".
        """
        if state is not None and state.lower() not in STATE_FILTER_VOCABULARY:
            raise ConfigError(
                f"Unknown --state value {state!r}. Accepted values: "
                f"{', '.join(sorted(STATE_FILTER_VOCABULARY))}."
            )
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            rows = [_enrich_row(mr) for mr in client.merge_requests.list()]
            # The list endpoint is ungated, so a project without the feature
            # answers 200 + [] -- indistinguishable from a genuinely empty
            # project, while every subsequent write would fail. Disambiguate
            # only for the empty result (the has_feature call costs one
            # verify_token GET, so it is not spent on non-empty lists).
            feature_enabled = (
                client.has_feature(BRANCHES_MERGE_REQUESTS_FEATURE) if not rows else None
            )
        finally:
            client.close()

        if state is not None:
            wanted = state.lower()
            rows = [
                mr
                for mr in rows
                if wanted in ((mr.get("state") or "").lower(), mr["derived_state"].lower())
            ]

        result: dict[str, Any] = {
            "alias": alias,
            "count": len(rows),
            "merge_requests": rows,
        }
        if feature_enabled is not None:
            result["feature_enabled"] = feature_enabled
        if state is not None:
            result["state_filter"] = state
        return result

    def find_merge_request_for_branch(self, alias: str, branch_id: int) -> dict[str, Any]:
        """Resolve a dev branch to its merge request (a branch has at most
        one MR, ever -- the backend's existence check has no state filter).

        The list endpoint cannot filter server-side, so this lists and
        matches ``branches.branchFromId`` client-side. Raises ``NOT_FOUND``
        when the branch has no MR, with the create command as the next step
        -- but first checks the feature on the no-match path: the list
        endpoint is ungated, so a project without ``branches-merge-requests``
        also answers ``200 + []``, and a NOT_FOUND prescribing ``create``
        would send the user into a guaranteed FEATURE_NOT_ENABLED loop.
        The feature check costs one verify_token GET
        and is spent only when nothing matched.
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            for mr in client.merge_requests.list():
                if _same_id((mr.get("branches") or {}).get("branchFromId"), branch_id):
                    return {"alias": alias, **_enrich_row(mr)}
            # No match: tell "feature off" apart from "branch has no MR"
            # before prescribing a next step that could not succeed.
            self._require_merge_requests_feature(client)
        finally:
            client.close()
        raise KeboolaApiError(
            message=(
                f"Branch {branch_id} has no merge request in project '{alias}'. "
                "Create one with `kbagent merge-request create`."
            ),
            status_code=404,
            error_code=ErrorCode.NOT_FOUND,
            retryable=False,
        )

    def get_merge_request_row(self, alias: str, merge_request_id: int) -> dict[str, Any]:
        """The MR's enriched row by id -- one GET, nothing else.

        The row tier ``list_merge_requests`` / ``find_merge_request_for_branch``
        already return (raw MR + ``derived_state`` + ``allowed_actions``), addressed
        by id instead of by branch. ``get_merge_request`` is the DETAIL tier and
        pays for it -- a conflicts GET and a ``verify_token`` GET on top of the
        record -- so a caller that needs one field before a write (Layer 1's
        auto-merge escalation check, the merge confirmation prompt, the
        ``branch_from_id`` every ``--json`` result carries) would otherwise
        spend three round trips for it AND inherit a dependency on the
        conflicts endpoint that has nothing to do with the write. Layer 3's
        ``merge_requests.get()`` was always this single GET; Layer 2 only ever
        exposed it as the first step of the detail (L1 RFC, DMD-1900).
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            try:
                mr = client.merge_requests.get(merge_request_id)
            except KeboolaApiError as exc:
                # A 403 here is byte-identical for "role denied" and "feature
                # missing"; only the pre-flight can word the latter. Run it
                # LAZILY -- only on the 403 -- so the happy path stays one GET
                # (the same treatment find_merge_request_for_branch gives its
                # no-match path). If the feature IS there, the 403 was real.
                if exc.status_code == 403:
                    self._require_merge_requests_feature(client)
                raise
        finally:
            client.close()
        return {"alias": alias, **_enrich_row(mr)}

    def get_merge_request(
        self,
        alias: str,
        merge_request_id: int,
        include_activity_log: bool = False,
    ) -> dict[str, Any]:
        """Get an MR's detail with the full derived status.

        On top of the raw payload: ``derived_state``, ``merge_blockers`` +
        ``mergeable``, ``allowed_actions``, ``viewer`` and -- for open MRs --
        the live ``conflicts`` list (skipped for published/canceled/in_merge,
        where the source branch is gone or locked and the readiness question
        is moot). The derivations are informational; the merge 409 stays the
        authority. ``storage_changes`` (DMD-3542) is read in the same open
        states and is ``None`` in the others; a failed read is a section with
        ``available: false``, never an error of the detail.
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            mr = client.merge_requests.get(
                merge_request_id, include_activity_log=include_activity_log
            )
            conflicts: list[dict[str, Any]] | None = None
            storage_changes: dict[str, Any] | None = None
            if (mr.get("state") or "") in self._OPEN_STATES:
                conflicts = client.merge_requests.conflicts(merge_request_id)
                # Informational, never fails the detail (DMD-3542).
                storage_changes = read_storage_changes(client, mr)
            # The verify_token call exists only to anchor the viewer
            # polyfill (its admin block is the caller's identity). Note the
            # detail and conflicts endpoints themselves require an admin
            # token (MergeRequestVoter denies a token with no admin) -- a
            # scoped token fails above before viewer is ever derived; the
            # None-flags path stays as defense in depth. Once the
            # server serializes `viewer` (DMD-1988), derive_viewer never
            # reads admin_id -- so skip the call and its cost with it. A
            # scoped token has no admin identity -> flags are None, not
            # False.
            admin_id: int | None = None
            if _server_viewer(mr) is None:
                admin_id = client.verify_token().admin_id
            # The detail tier already pays verify_token (above) in the common
            # case, so the features cache is warm and this is free -- which is
            # what the list tier could not afford (followups F5). A project that
            # lost the feature keeps its MRs; the state-derived actions would
            # advertise writes the pre-flight refuses.
            feature_enabled = client.has_feature(BRANCHES_MERGE_REQUESTS_FEATURE)
        finally:
            client.close()

        blockers = derive_merge_blockers(mr, conflicts)
        detail: dict[str, Any] = {
            "alias": alias,
            **mr,
            "derived_state": derive_state(mr),
            "merge_blockers": blockers,
            "mergeable": not blockers and conflicts is not None,
            "allowed_actions": derive_allowed_actions(mr),
            "viewer": derive_viewer(mr, admin_id),
            "feature_enabled": feature_enabled,
            # null = not read: the MR is not open, its source branch is gone or locked.
            "storage_changes": storage_changes,
        }
        if conflicts is not None:
            detail["conflicts"] = conflicts
            detail["conflicts_count"] = len(conflicts)
        return detail

    def storage_changes_for_merge_hint(
        self, alias: str, merge_request_id: int, row: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """The ``storage_changes`` section for a hint that recommends the merge.

        Same conditions as the detail (DMD-3594): read in the open states only,
        ``None`` otherwise. ``row`` is the merge request as the command last saw
        it; without one, or when it names no source branch, it is read here. A
        failed read is an unavailable section, never an error: the hint comes
        after the command's own work, often a write that already succeeded.
        """
        project = self._project(alias)
        try:
            client = self._client_factory(project.stack_url, project.token)
            try:
                mr = row or {}
                if not (mr.get("branches") or {}).get("branchFromId"):
                    mr = client.merge_requests.get(merge_request_id)
                if (mr.get("state") or "") not in self._OPEN_STATES:
                    return None
                return read_storage_changes(client, mr)
            finally:
                client.close()
        except (KeboolaApiError, httpx.HTTPError, ValueError) as exc:
            return unavailable_after(exc)

    # -- Writes: create / update / review transitions --------------------------

    def create_merge_request(
        self,
        alias: str,
        branch_from_id: int,
        title: str,
        description: str | None = None,
        reviewer_ids: list[int] | None = None,
        auto_merge_strategy: str | None = None,
        auto_merge_at: str | None = None,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a merge request from ``branch_from_id`` into the default branch.

        The target is always the default branch (the backend rejects any
        other), so the service resolves its id itself. The source branch is
        an explicit parameter -- Layer 1 resolves it via the house
        ``resolve_branch()`` idiom (``--branch`` -> ``active_branch_id`` ->
        readable error) and the output must state which branch the MR was
        created from. A source branch can have at most one MR, ever; a
        second create answers 404 server-side.

        ``auto_merge_strategy="immediately"`` is NOT metadata: a background
        backend tick merges any *approved* MR carrying it (same
        MergeProcessor as the merge endpoint, under a system token) -- and on
        non-SOX defaults ``request_review`` lands straight in approved, so
        create+submit alone can end in a production merge and the source
        branch's deletion. See the notes doc, *Auto-merge*.
        """
        _too_long("external_id", external_id, MERGE_REQUEST_EXTERNAL_ID_MAX_LENGTH)
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            default_branch_id = self._default_branch_id(client, alias)
            if branch_from_id == default_branch_id:
                raise ConfigError(
                    f"Branch {branch_from_id} is the default (production) branch of "
                    f"project '{alias}'. A merge request merges a development branch "
                    "into it -- create one with `kbagent branch create`, or pass "
                    "--branch with a dev branch id."
                )
            mr = client.merge_requests.create(
                branch_from_id=branch_from_id,
                branch_into_id=default_branch_id,
                title=title,
                description=description,
                reviewer_ids=reviewer_ids,
                auto_merge_strategy=auto_merge_strategy,
                auto_merge_at=auto_merge_at,
                external_id=external_id,
            )
        finally:
            client.close()
        return {
            "alias": alias,
            "branch_from_id": branch_from_id,
            "branch_into_id": default_branch_id,
            **_enrich_row(mr),
        }

    def update_merge_request(
        self,
        alias: str,
        merge_request_id: int,
        title: str | None = None,
        description: str | None = None,
        reviewer_ids: list[int] | None = None,
        auto_merge_strategy: str | None = None,
        auto_merge_at: str | None = None,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Update an MR's metadata. ``None`` = leave unchanged (the API cannot
        clear a field to null; an empty string clears description/externalId
        server-side).

        ``auto_merge_strategy="immediately"`` on an already-approved MR is
        enough for the backend's auto-merge tick to merge it -- no ``merge()``
        call involved (see the notes doc, *Auto-merge*). Not just metadata.
        """
        _too_long("external_id", external_id, MERGE_REQUEST_EXTERNAL_ID_MAX_LENGTH)
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            mr = client.merge_requests.update(
                merge_request_id,
                title=title,
                description=description,
                reviewer_ids=reviewer_ids,
                auto_merge_strategy=auto_merge_strategy,
                auto_merge_at=auto_merge_at,
                external_id=external_id,
            )
        finally:
            client.close()
        return {"alias": alias, **_enrich_row(mr)}

    def request_review(self, alias: str, merge_request_id: int) -> dict[str, Any]:
        """Move the MR from ``development`` to review.

        With the non-SOX default of 0 required approvals the MR lands
        straight in ``approved`` (the backend auto-applies finish_review) --
        and a merge from ``development`` skips this step entirely, so the
        happy path never needs it.
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            mr = client.merge_requests.request_review(merge_request_id)
        finally:
            client.close()
        return {"alias": alias, **_enrich_row(mr)}

    def approve(self, alias: str, merge_request_id: int) -> dict[str, Any]:
        """Add the caller's approval."""
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            mr = client.merge_requests.approve(merge_request_id)
        finally:
            client.close()
        return {"alias": alias, **_enrich_row(mr)}

    def request_changes(
        self, alias: str, merge_request_id: int, reason: str | None = None
    ) -> dict[str, Any]:
        """Send the MR back to ``development`` (approvals are deleted).

        Also the closest thing to closing an MR: the backend has no cancel
        endpoint, and the UI's "cancel" is exactly this call made by the
        creator on their own MR (rendered as Closed; derived_state mirrors
        that). ``reason`` is capped at 1000 characters server-side.
        """
        _too_long("reason", reason, MERGE_REQUEST_REASON_MAX_LENGTH)
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            mr = client.merge_requests.request_changes(merge_request_id, reason=reason)
        finally:
            client.close()
        return {"alias": alias, **_enrich_row(mr)}

    def _default_branch_id(self, client: KeboolaClient, alias: str) -> int:
        """Resolve the project's default branch id (the only legal MR target)."""
        branch_id = find_default_branch_id(client.list_dev_branches())
        if branch_id is not None:
            return branch_id
        raise KeboolaApiError(
            message=f"Project '{alias}' reports no default branch -- cannot target a merge request.",
            status_code=0,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

    # -- Merge ------------------------------------------------------------------

    _NOT_READY_CODE = "storage.mergeRequests.notReadyToMerge"
    # MergeValidationException's string code (ExceptionConverter serializes
    # it top-level as `code`, with the conflicting configs in `params.errors`).
    _CONFLICT_CODE = "storage.mergeRequests.validation"

    def merge(self, alias: str, merge_request_id: int) -> dict[str, Any]:
        """Merge the MR into the default branch and clean local references.

        Waits for the merge Storage job (Layer 3 awaits with
        MERGE_JOB_MAX_WAIT; a failed merge raises STORAGE_JOB_FAILED and the
        MR rolls back to ``approved``). Works straight from ``development``
        when approvals are satisfied -- the backend auto-applies skip_review.

        The merge 409 is remapped onto its two wire shapes (the RFC's
        decision; docs/error-codes.md). Both carry a machine string code
        (ExceptionConverter serializes it top-level as ``code``):

        - ``storage.mergeRequests.notReadyToMerge`` (project merge lock /
          wrong state / another MR processing) -> ``MR_NOT_READY_TO_MERGE``,
          retryable, except an MR that still needs approvals
          (``_awaiting_approvals``): no retry clears that.
        - ``storage.mergeRequests.validation`` is the conflict validation ->
          ``MR_MERGE_CONFLICT``, not retryable; the conflicting
          configurations arrive in the 409's own ``params.errors`` and are
          passed through in details. A code-less 409 (older stacks, a proxy)
          is a conflict when it lists conflicts or the live list has some,
          else not-ready; a 409 with any OTHER code passes through unmapped.

        A call whose outcome is unclear (5xx, read/write timeout, connection
        lost after sending) may have started the merge. The PUT is never
        repeated; the MR is read once (``_settle_unclear_merge``).

        A successful merge always also deletes the source branch -- as a
        second async job with no handle, so the result says the branch "is
        being deleted", never that it is gone. Local cleanup mirrors
        ``BranchService.delete_branch``: reset ``active_branch_id`` only if
        it pointed at the merged branch, and unlink any sync
        ``branch-mapping.json`` entry. Cleanup is best-effort -- the merge
        already happened, so a cleanup failure degrades to a warning in the
        result instead of failing the command.
        """
        from ..sync.branch_mapping import cleanup_branch_id_from_mapping

        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            # branchFromId is nullable once the MR is published -- capture it
            # from the pre-merge payload, not the post-merge one. Coerced to
            # int so the was_active comparison and the mapping cleanup below
            # cannot be defeated by a string-serialized wire id (the payload
            # mixes int and str ids -- the reason _same_id exists).
            raw_branch_from = (
                client.merge_requests.get(merge_request_id).get("branches") or {}
            ).get("branchFromId")
            branch_from_id = _coerce_branch_id(raw_branch_from)
            record_branch(self._config_store, alias, branch_from_id, "merge_request", role="source")
            was_active = branch_from_id is not None and project.active_branch_id == branch_from_id
            merged_earlier: dict[str, Any] | None = None
            unclear: KeboolaApiError | None = None
            try:
                job = client.merge_requests.merge(merge_request_id)
            except (
                KeboolaApiError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.WriteError,
            ) as raw:
                exc = raw if isinstance(raw, KeboolaApiError) else self._lost_connection(raw)
                if self._merge_outcome_unclear(exc):
                    unclear = exc
                    merged_earlier = self._settle_unclear_merge(client, merge_request_id, exc)
                else:
                    merged_earlier = self._settle_refused_merge(client, merge_request_id, exc)
                job = None
        finally:
            client.close()

        mapping_cleanup: dict[str, Any] | None = None
        warnings: list[str] = []
        cleanup_skipped = raw_branch_from is not None and branch_from_id is None
        if cleanup_skipped:
            # "Absent" and "present but not numeric" must not collapse
            # silently: with no usable id the local cleanup below is skipped,
            # leaving active_branch_id and the sync mapping pointing at the
            # branch the merge just doomed -- and the caller must hear that.
            # Recorded STRUCTURALLY too (`cleanup_skipped`, `branch_from_id_raw`,
            # followups F3): the prose alone left this result byte-identical
            # to the legitimate published-MR null for a --json consumer.
            logger.warning("branchFromId %r is not a numeric branch id", raw_branch_from)
            warnings.append(
                f"branchFromId {raw_branch_from!r} is not a numeric branch id -- local "
                "cleanup (active-branch reset, sync-mapping unlink) was skipped. If this "
                "project's active branch pointed at the merged branch, run "
                "`kbagent branch reset` and `kbagent sync branch-unlink` yourself."
            )
        if merged_earlier is not None and branch_from_id is None:
            # A replay after a lost response reads the MR when it is already
            # published, so branchFromId is null and the cleanup has no branch.
            cleanup_skipped = True
            warnings.append(
                "An earlier call merged this merge request and its source branch id is no "
                "longer available, so the local cleanup (active-branch reset, sync-mapping "
                "unlink) was skipped. If the active branch pointed at the merged branch, run "
                f"`kbagent branch reset --project {alias}` and `kbagent sync branch-unlink` "
                "yourself."
            )
        # The merge already happened: a failed local cleanup must not turn it
        # into a failed command -- and the two cleanups are independent, so a
        # failed config write must not skip the mapping unlink (or vice versa).
        branch_reset_done = False
        try:
            if was_active:
                self._config_store.set_project_branch(alias, None)
                branch_reset_done = True
        except Exception as exc:
            logger.warning("Post-merge active-branch reset failed: %s", exc)
            warnings.append(
                f"Post-merge active-branch reset failed: {exc}. The active branch "
                "still points at the deleted branch -- run `kbagent branch reset "
                f"--project {alias}`."
            )
        try:
            if branch_from_id is not None:
                mapping_cleanup = cleanup_branch_id_from_mapping(branch_from_id)
        except Exception as exc:
            logger.warning("Post-merge sync-mapping cleanup failed: %s", exc)
            warnings.append(f"Post-merge sync-mapping cleanup failed: {exc}")

        if merged_earlier is not None:
            mr_after: dict[str, Any] = merged_earlier
            message_parts = [
                f"Merge request {merge_request_id} is merged into production."
                if unclear is not None
                else (
                    f"Merge request {merge_request_id} was already merged into production "
                    "(by an earlier call); nothing was merged again."
                )
            ]
        else:
            results = (job or {}).get("results")
            mr_after = results if isinstance(results, dict) else {}
            message_parts = [f"Merge request {merge_request_id} merged into production."]
        if branch_from_id is not None:
            message_parts.append(
                f"Source branch {branch_from_id} is being deleted (a separate async "
                "job -- it may still briefly exist)."
            )
        elif cleanup_skipped:
            message_parts.append("Source branch id could not be read; see warnings.")
        if branch_reset_done:
            message_parts.append("Active branch reset to main.")
        if mapping_cleanup:
            unlinked = ", ".join(mapping_cleanup["git_branches_unlinked"])
            message_parts.append(f"Unlinked git branch(es): {unlinked}.")

        result: dict[str, Any] = {
            "alias": alias,
            "merge_request_id": merge_request_id,
            "branch_from_id": branch_from_id,
            "was_active": was_active,
            "job": job,
            "message": " ".join(message_parts),
        }
        if merged_earlier is not None:
            result["status"] = "already_merged"
        if unclear is not None:
            warnings.append(
                f"The merge call failed ({unclear.message}), but the merge request is "
                "already merged."
            )
        if mr_after.get("state"):
            result["state"] = mr_after["state"]
            result["derived_state"] = derive_state(mr_after)
            result["allowed_actions"] = derive_allowed_actions(mr_after)
        if mapping_cleanup:
            result["mapping_cleanup"] = mapping_cleanup
        if cleanup_skipped:
            result["cleanup_skipped"] = True
            result["branch_from_id_raw"] = raw_branch_from
        if warnings:
            # `warnings` is the group's one soft-failure key (resolve_conflict
            # uses the same name): "the operation landed, something secondary
            # did not, exit stays 0". A renderer reading `warnings` must not
            # silently drop the post-merge ones -- they are the ones a user
            # must act on (an active branch now pointing at a branch being
            # deleted). The text carries the specificity the key does not.
            result["warnings"] = warnings
        return result

    _JOB_OUTCOME_CODES = (ErrorCode.STORAGE_JOB_FAILED, ErrorCode.STORAGE_JOB_TIMEOUT)

    @staticmethod
    def _lost_connection(exc: httpx.TransportError) -> KeboolaApiError:
        """A transport failure after sending, which the HTTP layer does not wrap."""
        return KeboolaApiError(
            message=f"The connection failed during the merge call ({type(exc).__name__}).",
            error_code=ErrorCode.CONNECTION_ERROR,
            retryable=False,
        )

    def _merge_outcome_unclear(self, exc: KeboolaApiError) -> bool:
        """May the merge have started although the call failed?

        The merge job's own failure and wait timeout carry a 5xx status too,
        but their outcome is known, so they are reported as they are.
        ``_lost_connection`` is the one non-retryable CONNECTION_ERROR; a
        connection that was never made is raised retryable.
        """
        if exc.error_code in self._JOB_OUTCOME_CODES:
            return False
        if exc.details.get("merge_started"):
            return True
        if exc.error_code == ErrorCode.CONNECTION_ERROR:
            return not exc.retryable
        return request_outcome_unknown(exc)

    def _settle_unclear_merge(
        self, client: Any, merge_request_id: int, exc: KeboolaApiError
    ) -> dict[str, Any]:
        """Read the MR after an unclear merge call: return it when it is merged.

        ``in_merge`` raises ``MR_MERGE_RUNNING``. Any other state, or a failed
        read, keeps the original error, not retryable: whether the merge
        started could not be confirmed.
        """
        current = self._read_after_merge_call(client, merge_request_id)
        state = (current or {}).get("state")
        if current is not None and state == "published":
            return current
        if current is not None and state == "in_merge":
            raise self._merge_running_error(
                merge_request_id,
                current,
                exc,
                cause=f"The merge call failed ({exc.message}), but merge request "
                f"{merge_request_id} is being merged (state in_merge).",
            ) from exc
        seen = f"its state is {state!r}" if current is not None else "it could not be read back"
        started = "was started" if exc.details.get("merge_started") else "may have started"
        raise KeboolaApiError(
            message=(
                f"{exc.message} The merge {started}: {seen}, so its outcome could not be "
                f"confirmed. Check `kbagent merge-request detail --merge-request-id "
                f"{merge_request_id}` before merging again."
            ),
            status_code=exc.status_code,
            error_code=exc.error_code,
            retryable=False,
            details={**exc.details, "outcome_unknown": True, "state": state},
        ) from exc

    def _settle_refused_merge(
        self, client: Any, merge_request_id: int, exc: KeboolaApiError
    ) -> dict[str, Any]:
        """Return the MR when a refusal hides a finished merge; raise otherwise."""
        conflicts = self._conflicts_behind_codeless_409(client, merge_request_id, exc)
        if conflicts:
            exc = self._with_conflicts(exc, conflicts)
        not_ready = conflicts == [] or exc.details.get("api_error_code") == self._NOT_READY_CODE
        current = self._read_after_merge_call(client, merge_request_id) if not_ready else None
        state = (current or {}).get("state")
        if current is not None and state == "in_merge":
            raise self._merge_running_error(merge_request_id, current, exc) from exc
        if current is not None and state == "published":
            return current
        self._remap_merge_conflict(
            exc,
            not_ready=not_ready,
            awaiting_approvals=not_ready and self._awaiting_approvals(exc, current),
        )
        raise exc

    @staticmethod
    def _awaiting_approvals(exc: KeboolaApiError, mr: dict[str, Any] | None) -> bool:
        """Is this not-ready 409 the missing approvals, which no retry clears?

        The re-read MR decides first: ``in_review`` is the state of an MR
        without enough approvals (also right after the project raised the
        required count, which Connection answers with "branch is in
        \"in_review\" state"), and a server ``mergeBlockers`` with
        ``approvals`` says it outright. Connection's own message covers an
        ``approved`` MR whose count changed without a recompute ("the merge
        request has X of Y required approvals"). A merge lock or another
        merge in progress is none of these and stays retryable.
        """
        if mr is not None:
            blockers = mr.get("mergeBlockers")
            if mr.get("state") == "in_review" or (
                isinstance(blockers, list) and "approvals" in blockers
            ):
                return True
        return "required approvals" in exc.message

    def _conflicts_behind_codeless_409(
        self, client: Any, merge_request_id: int, exc: KeboolaApiError
    ) -> list[dict[str, Any]] | None:
        """The live conflicts when a 409 has no code and lists none itself.

        An empty list means the 409 was not a conflict. ``None``: another error,
        or the list could not be read, so the 409 stays as it is.
        """
        if exc.status_code != 409 or exc.details.get("api_error_code") is not None:
            return None
        params = exc.details.get("api_error_params") or {}
        if params.get("errors") or exc.details.get("api_error_params_truncated"):
            return None
        try:
            return client.merge_requests.conflicts(merge_request_id)
        except (KeboolaApiError, httpx.TransportError) as read_exc:
            logger.warning("Conflicts read after a code-less merge 409 failed: %s", read_exc)
            return None

    @staticmethod
    def _with_conflicts(exc: KeboolaApiError, conflicts: list[dict[str, Any]]) -> KeboolaApiError:
        """The 409 with the live conflicts, bounded like the server's own list."""
        bounded, truncated = _bound_error_params({"errors": conflicts})
        details = dict(exc.details)
        if bounded is not None:
            details["api_error_params"] = {**details.get("api_error_params", {}), **bounded}
        if truncated:
            details["api_error_params_truncated"] = True
        return KeboolaApiError(
            message=exc.message,
            status_code=exc.status_code,
            error_code=exc.error_code,
            retryable=exc.retryable,
            details=details,
        )

    def _read_after_merge_call(self, client: Any, merge_request_id: int) -> dict[str, Any] | None:
        """The MR read once after a failed merge call; ``None`` when it cannot be read."""
        try:
            current = client.merge_requests.get(merge_request_id)
        except (KeboolaApiError, httpx.TransportError) as read_exc:
            logger.warning("Merge request read after a failed merge call failed: %s", read_exc)
            return None
        return current if isinstance(current, dict) else None

    @staticmethod
    def _merge_running_error(
        merge_request_id: int,
        mr: dict[str, Any],
        exc: KeboolaApiError,
        *,
        cause: str | None = None,
    ) -> KeboolaApiError:
        """The not-ready 409 (or, with ``cause``, the unclear call) of a merge that is already running: ``MR_MERGE_RUNNING``.

        Not a refusal (DMD-2246: a started merge is never reported as refused)
        and not a success: exit 0 from ``merge`` keeps meaning "merged", while a
        running merge can still fail and roll the MR back to ``approved``. Exit 4
        and ``retryable: false``, like ``STORAGE_JOB_TIMEOUT`` -- something keeps
        running server-side and repeating the call is not the way to wait for
        it (after a failed merge a repeat would start a new one). No local
        cleanup runs: the source branch survives a failed merge.
        """
        return KeboolaApiError(
            message=(
                (
                    cause
                    or f"Merge request {merge_request_id} is already being merged (state "
                    "in_merge); no second merge was started."
                )
                + " Do not merge again: check "
                "`kbagent merge-request detail` until it is merged (or back to approved if "
                "the merge failed)."
            ),
            status_code=409,
            error_code=ErrorCode.MR_MERGE_RUNNING,
            retryable=False,
            details={
                **exc.details,
                "state": "in_merge",
                "derived_state": derive_state(mr),
            },
        )

    def _remap_merge_conflict(
        self, exc: KeboolaApiError, *, not_ready: bool, awaiting_approvals: bool = False
    ) -> None:
        """Raise the RFC's dedicated error for a known merge 409; return for others.

        Only this call site knows the 409 came from the merge endpoint --
        which is why the mapping cannot live in http_base (see the L2
        RFC). Both shapes match on the top-level
        ``code`` of the error body (surfaced as ``details.api_error_code``);
        a code-less 409 falls back to the conflict interpretation for older
        stacks, but a 409 carrying any *other* code passes through unmapped
        rather than being confidently mislabeled a conflict.
        """
        if exc.status_code != 409:
            return
        code = exc.details.get("api_error_code")
        if awaiting_approvals:
            raise KeboolaApiError(
                message=(
                    f"{exc.message} The merge request is not approved yet: get the "
                    "required approvals, then merge again (`kbagent merge-request "
                    "detail` shows its approvals)."
                ),
                status_code=409,
                error_code=ErrorCode.MR_NOT_READY_TO_MERGE,
                retryable=False,
                details=exc.details,
            ) from exc
        if not_ready:
            raise KeboolaApiError(
                message=(
                    f"{exc.message} The merge lock, MR state or a concurrently "
                    "processing merge request blocks the merge -- these are "
                    "transient; retry once it clears."
                ),
                status_code=409,
                error_code=ErrorCode.MR_NOT_READY_TO_MERGE,
                retryable=True,
                details=exc.details,
            ) from exc
        if code == self._CONFLICT_CODE or code is None:
            # The 409 already carries the conflicting configurations in
            # params.errors (surfaced as details.api_error_params) -- keep
            # them so the caller does not need a second round trip; the
            # conflicts command remains the way to re-inspect later.
            raise KeboolaApiError(
                message=(
                    f"{exc.message} Configurations changed on both branches. Inspect "
                    "them with `kbagent merge-request conflicts`, resolve each one, "
                    "then merge again (conflicts are re-validated live on every "
                    "attempt)."
                ),
                status_code=409,
                error_code=ErrorCode.MR_MERGE_CONFLICT,
                retryable=False,
                details=exc.details,
            ) from exc

    # -- Conflicts / diff / resolution --------------------------------------------

    # Content-bearing keys of a diff side's ``diff`` envelope -- what a
    # three-way comparison is about. Wire truth (ConfigurationDiffData,
    # verified against connection): each side serializes as
    # ``{version, isDeleted, diff: {name, description, changeDescription,
    # isDisabled, configuration, rows}}`` -- content nested under ``diff``,
    # version/deletion as side metadata. ``changeDescription`` is excluded:
    # it is a per-version commit message, not content to resolve (the rebase
    # takes its own ``change_description``).
    _DIFF_CONTENT_KEYS = ("name", "description", "configuration", "isDisabled", "rows")

    def list_conflicts(self, alias: str, merge_request_id: int) -> dict[str, Any]:
        """List the configurations conflicting between the MR's branches.

        Conflicts are computed live by the backend on every call (and on
        every merge attempt), so rebasing each listed config is sufficient --
        there is no MR-level re-validate step.
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            conflicts = client.merge_requests.conflicts(merge_request_id)
        finally:
            client.close()
        return {
            "alias": alias,
            "merge_request_id": merge_request_id,
            "count": len(conflicts),
            "conflicts": conflicts,
        }

    def get_config_diff(
        self, alias: str, merge_request_id: int, component_id: str, config_id: str
    ) -> dict[str, Any]:
        """Three-way diff of one config, flattened to a per-path classification.

        The branch is derived from the merge request (``branches.branchFromId``)
        for the same reason ``resolve_conflict`` derives it: a caller-supplied
        branch id has no relation to the MR, so the diff could silently show an
        unrelated branch (findings doc, DMD-1899/DMD-1900). One GET buys the
        symmetry; the resolved ``branch_id`` is echoed in the result so Layer 1
        never re-derives the branch->MR relation itself.

        No three panes: each touched path is tagged ``changed_by`` --
        ``ours`` (only the dev branch changed it), ``theirs`` (only
        production), or ``both``. A ``both`` row where the two sides agree on
        the identical value additionally carries ``agreed: true`` -- both
        sides moved, but there is nothing to decide; the actual conflict
        hotspots are the ``both`` rows without it. ``rows`` compares
        wholesale (row-level three-way diffing is not attempted).

        Deletions do not show up as paths: a soft-deleted side is flagged by
        the top-level ``ours_deleted`` / ``theirs_deleted`` booleans instead
        (``None`` = the side does not exist at all). ``onto_version`` is the
        default-branch version a rebase re-anchors onto -- the
        ``theirs.version`` trap spelled out once, here.
        """
        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            branch_id = self._branch_from_id_of(client, merge_request_id)
            record_branch(self._config_store, alias, branch_id, "merge_request", role="source")
            diff = client.get_config_diff(component_id, config_id, branch_id)
        finally:
            client.close()
        theirs = diff.get("theirs") or {}
        ours = diff.get("ours")
        result: dict[str, Any] = {
            "alias": alias,
            "merge_request_id": merge_request_id,
            "component_id": component_id,
            "config_id": config_id,
            "branch_id": branch_id,
            "onto_version": theirs.get("version"),
            "ours_deleted": bool(ours.get("isDeleted")) if ours is not None else None,
            "theirs_deleted": (
                bool(theirs.get("isDeleted")) if diff.get("theirs") is not None else None
            ),
            "changes": self._classify_three_way(diff),
            "resolution_candidate": self._resolution_candidate(ours),
            "diff": diff,
        }
        diff_warnings = self._diff_warnings(diff)
        if diff_warnings:
            result["warnings"] = diff_warnings
        return result

    def _resolution_candidate(self, ours: dict[str, Any] | None) -> dict[str, Any] | None:
        """The ours-prefilled body a caller edits and hands back to ``resolve_conflict``.

        Composed HERE, not in Layer 1, so that the prefill and the five-key
        replace guard in ``resolve_conflict`` are fed by the same constant
        (``_DIFF_CONTENT_KEYS``) and cannot drift: rebase REPLACES, the guard
        refuses a body missing any of ``name``/``rows``/``configuration``/
        ``isDisabled`` (absent or null) or lacking ``description`` -- and a
        prefill built anywhere else that dropped ``description`` when null, or
        wrote only the "interesting" keys, would produce a file kbagent itself
        then refuses. Every key is emitted, ``description`` as an explicit
        ``null`` when null (an explicit null is a decision the guard accepts;
        an omission is not). ``changeDescription`` is excluded: it is the
        version's commit message, not content -- the rebase takes its own.
        ``None`` when there is nothing to prefill: the ours side is absent or
        ``isDeleted`` (the resolution there is ``take="delete"``, not a body).
        """
        if ours is None or ours.get("isDeleted"):
            return None
        # A hole in the server-produced envelope is a backend contract
        # violation (the schema marks every content key required). Writing it
        # as an explicit null would make `resolve --resolved-file FILE` blame the
        # CALLER for a file kbagent wrote -- so there is no candidate, and the
        # caller learns why from `warnings` (the same message the --take path
        # raises as VALIDATION_ERROR).
        if _envelope_holes(ours):
            return None
        envelope = ours.get("diff") or {}
        return {key: envelope.get(key) for key in self._DIFF_CONTENT_KEYS}

    def _diff_warnings(self, diff: dict[str, Any]) -> list[str]:
        """Say why a side yielded no classification / no candidate.

        Both shapes are backend contract violations (the OA schema marks every
        content key required): an EMPTY envelope, or a HOLED one missing a
        required key, on EITHER side. The classifier emits no rows for such a
        side -- fabricating them would report the hole as a real removal --
        and a renderer must not read "no rows" as "the conflict cleared". On
        the ours side the same hole also means no resolution candidate.
        """
        warnings: list[str] = []
        for label in ("ours", "theirs"):
            side = diff.get(label)
            if side is None or side.get("isDeleted"):
                continue
            holes = _envelope_holes(side)
            if not holes:
                continue
            if holes == list(_REQUIRED_CONTENT_KEYS):
                what = "has an empty content envelope"
            else:
                what = f"carries no {', '.join(holes)}"
            tail = (
                " -- no per-path classification is possible, and no resolution candidate "
                "could be prefilled; author the resolution manually"
                if label == "ours"
                else " -- no per-path classification is possible"
            )
            warnings.append(f"The diff's {label} side {what}{tail} (backend envelope hole).")
        return warnings

    def _classify_three_way(self, diff: dict[str, Any]) -> list[dict[str, Any]]:
        """Intersect the two pairwise diffs (base->ours, base->theirs) per path.

        Only meaningful when BOTH sides carry comparable content. A null
        side (the config never existed there), a tombstoned one
        (``isDeleted``) and an empty envelope (``diff: {}``) all yield no
        ``changes`` at all: fabricating per-path rows against an empty
        stand-in would emit contradictions -- every base key rendered as
        "that side removed it" next to a flag saying the side does not exist.

        The classifier is deliberately STRICTER than ``resolve_conflict``:
        the resolver shares the ``isDeleted`` criterion but treats an empty
        envelope on a take side as a VALIDATION_ERROR (missing content keys),
        never as "nothing to take" -- collapsing it to the delete resolution
        would destroy a configuration, so refusing is the safe direction
        there, while here silence is (followups F2). The side-level facts a
        renderer needs live on ``ours_deleted`` / ``theirs_deleted`` and, for
        the empty-envelope case, in ``warnings``.
        """

        def classifiable(side: dict[str, Any] | None) -> bool:
            # A side with a HOLED envelope (a required content key absent) is as
            # unclassifiable as an empty one: `content()` would omit the key and
            # the intersection would then report it as a real removal by that
            # side. Same criterion `_diff_warnings` reports on.
            return side is not None and not side.get("isDeleted") and not _envelope_holes(side)

        if not classifiable(diff.get("ours")) or not classifiable(diff.get("theirs")):
            return []

        def content(side: dict[str, Any] | None) -> dict[str, Any]:
            # The side's content lives in its nested ``diff`` envelope (wire
            # truth above); a null base (config created on both sides)
            # contributes nothing.
            envelope = (side or {}).get("diff") or {}
            return {key: envelope[key] for key in self._DIFF_CONTENT_KEYS if key in envelope}

        base = content(diff.get("base"))
        ours_entries = {e.path: e for e in compute_diff_entries(base, content(diff.get("ours")))}
        theirs_entries = {
            e.path: e for e in compute_diff_entries(base, content(diff.get("theirs")))
        }

        def side_value(entry: DiffEntry | None, base_val: Any) -> Any:
            # A side that changed the path shows its own value (None when
            # it REMOVED the key -- never the base value); a side with no
            # entry did not touch the path and still holds the base.
            if entry is not None:
                return entry.new if entry.new_present else None
            return base_val

        changes: list[dict[str, Any]] = []
        for path in sorted(set(ours_entries) | set(theirs_entries)):
            ours_entry = ours_entries.get(path)
            theirs_entry = theirs_entries.get(path)
            reference = ours_entry or theirs_entry
            assert reference is not None  # path came from one of the two maps
            changed_by = (
                "both" if ours_entry and theirs_entry else ("ours" if ours_entry else "theirs")
            )
            base_value = reference.old if reference.old_present else None
            change: dict[str, Any] = {
                "path": path,
                "changed_by": changed_by,
                "base": base_value,
                "ours": side_value(ours_entry, base_value),
                "theirs": side_value(theirs_entry, base_value),
            }
            if changed_by == "both":
                # Identical independent changes are agreement, not a
                # conflict hotspot -- flag them so renderers can demote them.
                assert ours_entry is not None and theirs_entry is not None
                change["agreed"] = (
                    ours_entry.new_present == theirs_entry.new_present
                    and side_value(ours_entry, base_value) == side_value(theirs_entry, base_value)
                )
            changes.append(change)
        return changes

    def resolve_conflict(
        self,
        alias: str,
        merge_request_id: int,
        component_id: str,
        config_id: str,
        take: str | None = None,
        resolved: dict[str, Any] | None = None,
        change_description: str | None = None,
    ) -> dict[str, Any]:
        """Resolve one conflicting config by rebasing it (uniformly -- every
        mode goes through the rebase endpoint, per the RFC decision; the UI's
        reset-to-default alternative for take=theirs is DMD-1987).

        The branch is NOT a parameter: it is derived from the merge request
        itself (``branches.branchFromId``), so the conflict-set guard and the
        branch being written to can never disagree -- a caller-supplied
        branch id could point the rebase at an unrelated dev branch that the
        guard never checked (rebase REPLACES; that would be silent data
        loss).

        Modes (exactly one of ``take`` / ``resolved``):

        - ``take="ours"``: keep the dev-branch content, re-anchored onto the
          production version.
        - ``take="theirs"``: adopt the production content (the config stays
          in the MR's changeset; the merge then writes a content-no-op).
        - ``take="delete"``: the ``{"version": N, "diff": {}}`` tombstone.
          A take of a side whose ``isDeleted`` is true collapses to this
          resolution too -- "production deleted it, dev changed it" and its
          mirror are live conflict shapes.
        - ``resolved={...}``: a caller-authored three-way merge -- a FLAT
          body that must carry ALL FIVE replaced fields explicitly:
          ``name``, ``rows``, ``configuration``, ``isDisabled`` and
          ``description`` (nullable, but must be present). Rebase REPLACES;
          a missing key would silently wipe data -- re-enable a disabled
          config, drop a description -- so it is refused instead of
          defaulted.

        The config must be in the MR's live conflict set; ``version`` is
        taken from the diff's ``theirs.version`` (the default-branch version
        being re-anchored onto). Rebasing every conflicting config makes the
        MR mergeable -- no re-validate step exists or is needed.
        """
        if (take is None) == (resolved is None):
            raise ConfigError("Pass exactly one of take=ours|theirs|delete or a resolved body.")
        if take is not None and take not in TAKE_MODES:
            raise ConfigError(f"Unknown take mode {take!r}: use {', '.join(TAKE_MODES)}.")

        project = self._project(alias)
        client = self._client_factory(project.stack_url, project.token)
        try:
            self._require_merge_requests_feature(client)
            branch_id = self._branch_from_id_of(client, merge_request_id)
            record_branch(self._config_store, alias, branch_id, "merge_request", role="source")
            self._require_in_conflict_set(client, merge_request_id, component_id, config_id)
            diff = client.get_config_diff(component_id, config_id, branch_id)
            theirs = diff.get("theirs") or {}
            onto_version = theirs.get("version")
            if onto_version is None:
                raise KeboolaApiError(
                    message=(
                        f"The diff of {component_id}/{config_id} has no theirs side -- "
                        "cannot determine the default-branch version to rebase onto."
                    ),
                    status_code=0,
                    error_code=ErrorCode.VALIDATION_ERROR,
                    retryable=False,
                )

            # Normalize the three sources of a replace body onto one flat
            # shape: a take side contributes its nested ``diff`` envelope, a
            # caller-authored body is already flat.
            body: dict[str, Any] | None = resolved
            resolution = "custom"
            if take == "delete":
                body, resolution = None, "delete"
            elif take is not None:
                side = diff.get("ours") if take == "ours" else diff.get("theirs")
                if side is None or side.get("isDeleted"):
                    # Taking a deleted (or never-existing) side IS the delete
                    # resolution -- symmetric for ours and theirs.
                    body, resolution = None, "delete"
                else:
                    body, resolution = side.get("diff") or {}, take

            warnings: list[str] = []
            if body is None:
                configuration = client.rebase_config_delete(
                    component_id, config_id, branch_id, version=onto_version
                )
                if change_description is not None:
                    # The delete envelope is exactly {"version": N, "diff": {}}
                    # -- changeDescription lives INSIDE the diff envelope, so
                    # the wire cannot carry one and the server writes its
                    # default message. Say so instead of silently ignoring it.
                    warnings.append(
                        "change_description ignored: the delete resolution's wire "
                        "envelope cannot carry one; the server records its default "
                        "message."
                    )
            else:
                # Present-but-null defeats a bare presence check for every
                # key, not just `name`: the backend's
                # `?? new stdClass()` fires on null as well as on absence, so
                # a `configuration: null` would REPLACE the config body with
                # {} and return 200 -- silent data loss, the exact thing this
                # guard exists to refuse. A null `rows` is equally ambiguous
                # (`[]` means delete-all-rows and must stay expressible, null
                # means nothing). The same replace semantics cover the other
                # two fields: a defaulted `isDisabled` would silently
                # re-enable a disabled config, a defaulted `description`
                # would wipe one -- so ALL FIVE replaced-body keys are
                # required. And `name` must additionally be non-empty: the
                # diff envelope declares it nullable, but the rebase
                # validator requires a non-empty trimmed string.
                missing = [
                    key
                    for key in ("name", "rows", "configuration", "isDisabled")
                    if key not in body or body[key] is None
                ]
                # description is the one genuinely nullable replaced field,
                # and the two paths differ: a CALLER-authored body must spell
                # it out (an explicit null is a decision, an omission is not),
                # but a take side is the server's own envelope with no intent
                # to elicit -- and rebase_config omits the key for None
                # anyway, so absent and null are wire-identical there.
                # Refusing the take side would prescribe hand-authoring the
                # very body this code just declined to compose.
                if take is None and "description" not in body:
                    missing.append("description")
                if "name" not in missing and not str(body.get("name") or "").strip():
                    missing.insert(0, "name")
                if "isDisabled" not in missing and not isinstance(body["isDisabled"], bool):
                    # bool("false") is True: a string boolean from a hand-edited
                    # or tool-generated file would DISABLE the config on a
                    # replace and return 200. Refuse, per the guard's
                    # refuse-don't-default policy -- blaming the right party:
                    # on a take side the envelope is server-produced.
                    detail = (
                        "isDisabled must be a JSON boolean (true/false), got "
                        f"{type(body['isDisabled']).__name__} {body['isDisabled']!r}."
                    )
                    if take is not None:
                        raise KeboolaApiError(
                            message=(
                                f"The diff's {take} side carries a non-boolean "
                                f"isDisabled -- {detail} Author the resolution "
                                "manually and pass it as a resolved body instead."
                            ),
                            status_code=0,
                            error_code=ErrorCode.VALIDATION_ERROR,
                            retryable=False,
                        )
                    raise ConfigError(detail)
                if missing:
                    if take is not None:
                        # The envelope is server-produced with these keys
                        # required by its schema -- a hole is a backend
                        # contract violation, not caller error. Point at the
                        # manual path as the workaround.
                        raise KeboolaApiError(
                            message=(
                                f"The diff's {take} side carries no "
                                f"{', '.join(missing)} -- cannot compose a replace "
                                "body from it. Author the resolution manually and "
                                "pass it as a resolved body instead."
                            ),
                            status_code=0,
                            error_code=ErrorCode.VALIDATION_ERROR,
                            retryable=False,
                        )
                    raise ConfigError(
                        "A resolved body must spell out the full replaced content "
                        f"(rebase REPLACES): missing {', '.join(missing)}."
                    )
                configuration = client.rebase_config(
                    component_id,
                    config_id,
                    branch_id,
                    version=onto_version,
                    name=body["name"],
                    rows=body["rows"],
                    configuration=body["configuration"],
                    is_disabled=body["isDisabled"],
                    description=body.get("description"),
                    change_description=change_description,
                )
        finally:
            client.close()

        result: dict[str, Any] = {
            "alias": alias,
            "merge_request_id": merge_request_id,
            "component_id": component_id,
            "config_id": config_id,
            "branch_id": branch_id,
            "resolution": resolution,
            "onto_version": onto_version,
            "configuration": configuration,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    def _branch_from_id_of(self, client: KeboolaClient, merge_request_id: int) -> int:
        """The MR's source branch id -- the only branch a resolution may write to.

        The null check is best-effort, not airtight: `branchFromId` is nulled
        by the FK's ON DELETE SET NULL when the source branch row is deleted,
        and that deletion is a separate async job -- a freshly published MR
        can still carry the id for a while. Harmless: the rebase then fails
        server-side (the MR is no longer open), it just fails later.
        """
        mr = client.merge_requests.get(merge_request_id)
        raw = (mr.get("branches") or {}).get("branchFromId")
        branch_from_id = _coerce_branch_id(raw)
        if branch_from_id is None:
            # "Absent" and "present but not numeric" are different faults --
            # one points at the MR lifecycle, the other at the payload.
            message = (
                f"Merge request {merge_request_id} has no source branch (state: "
                f"{mr.get('state', 'unknown')}) -- a published or canceled MR "
                "cannot be resolved."
                if raw is None
                else (
                    f"Merge request {merge_request_id}'s branchFromId is {raw!r} -- "
                    "not a numeric branch id; cannot resolve against it."
                )
            )
            raise KeboolaApiError(
                message=message,
                status_code=0,
                # The two faults blame different parties, and the code carries
                # that over `serve`: an absent id means the caller is resolving
                # a finished MR -> INVALID_ARGUMENT (HTTP 400); a present but
                # non-numeric id is the server's payload -> VALIDATION_ERROR
                # (a gateway-side fault, not something to fix in the request).
                error_code=(
                    ErrorCode.INVALID_ARGUMENT if raw is None else ErrorCode.VALIDATION_ERROR
                ),
                retryable=False,
            )
        return branch_from_id

    def _require_in_conflict_set(
        self, client: KeboolaClient, merge_request_id: int, component_id: str, config_id: str
    ) -> None:
        """Refuse to rebase a config the MR does not list as conflicting."""
        for conflict in client.merge_requests.conflicts(merge_request_id):
            if conflict.get("componentId") == component_id and str(
                conflict.get("configurationId")
            ) == str(config_id):
                return
        raise KeboolaApiError(
            message=(
                f"{component_id}/{config_id} is not in merge request "
                f"{merge_request_id}'s conflict set -- nothing to resolve. "
                "See `kbagent merge-request conflicts` for the current set."
            ),
            status_code=0,
            # Caller mistake -> INVALID_ARGUMENT (HTTP 400 over `serve`, see above).
            error_code=ErrorCode.INVALID_ARGUMENT,
            retryable=False,
        )
