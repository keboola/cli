"""PR-mode team view (#1065, owner decision D9): read-only routes for the web UI.

Who works on what in the PR-mode tree ``kbagent serve`` runs in, and
how it turned out: pull requests, apply receipts, configuration versions,
failed jobs (a possible link, never blame), drift, direct writes and
control health. Every route is read-class (``sync.report``); nothing here
writes, merges, applies or rejects -- the UI links to GitHub and Keboola.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..dependencies import ServiceRegistry, get_registry

router = APIRouter(prefix="/pr-mode", tags=["pr-mode"])

_DAYS = Query(28, ge=1, le=365, description="Length of the period in days, ending now.")
_REFRESH = Query(
    False, description="Read GitHub, git and Keboola again instead of the cached read."
)


@router.get("/overview", summary="Team view of the PR-mode tree")
def overview(
    days: int = _DAYS,
    refresh: bool = _REFRESH,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Needs attention, people, changes and control health for the period.

    ``available: false`` (with ``reason``) when the server's directory holds
    no PR-mode tree. ``as_of`` is when the data was read; reads are
    cached for a few minutes (``cached``).
    """
    return registry.team_view.overview(days, refresh)


@router.get("/report", summary="Leadership report of the PR-mode tree (Markdown)")
def report(
    days: int = _DAYS,
    refresh: bool = _REFRESH,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """The same data as ``/pr-mode/overview`` rendered as one Markdown report."""
    return registry.team_view.report(days, refresh)
