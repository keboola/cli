"""Code-first team view (#1065, owner decision D9): read-only routes for the web UI.

Who works on what in the code-first sync tree ``kbagent serve`` runs in, and
how it turned out: pull requests, apply receipts, configuration versions,
failed jobs (a possible link, never blame), drift, break-glass writes and
control health. Every route is read-class (``sync.report``); nothing here
writes, merges, applies or rejects -- the UI links to GitHub and Keboola.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..dependencies import ServiceRegistry, get_registry

router = APIRouter(prefix="/code-first", tags=["code-first"])

_DAYS = Query(28, ge=1, le=365, description="Length of the period in days, ending now.")
_REFRESH = Query(
    False, description="Read GitHub, git and Keboola again instead of the cached read."
)


@router.get("/overview", summary="Team view of the code-first tree")
def overview(
    days: int = _DAYS,
    refresh: bool = _REFRESH,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Needs attention, people, changes and control health for the period.

    ``available: false`` (with ``reason``) when the server's directory holds
    no code-first sync tree. ``as_of`` is when the data was read; reads are
    cached for a few minutes (``cached``).
    """
    return registry.team_view.overview(days, refresh)


@router.get("/report", summary="Leadership report of the code-first tree (Markdown)")
def report(
    days: int = _DAYS,
    refresh: bool = _REFRESH,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """The same data as ``/code-first/overview`` rendered as one Markdown report."""
    return registry.team_view.report(days, refresh)
