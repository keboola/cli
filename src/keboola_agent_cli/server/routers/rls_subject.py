"""The REST mirror of ``kbagent rls subject``.

Included in the app BEFORE the ``rls`` router: ``GET /rls/{project}/{policy_id}`` would otherwise
capture ``GET /rls/{project}/subject`` (Starlette matches routes in registration order).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ..dependencies import ServiceRegistry, get_registry, require_permission

router = APIRouter(prefix="/rls", tags=["rls"])


@router.get(
    "/{project}/subject",
    summary="Show the caller's own RLS subject",
    dependencies=[Depends(require_permission("rls.subject"))],
)
def get_subject(project: str, registry: ServiceRegistry = Depends(get_registry)) -> dict[str, Any]:
    """'keboola|<user id>' of the project token; ``subject`` is null for a token without a user."""
    return registry.rls_subject.get_subject(project)
