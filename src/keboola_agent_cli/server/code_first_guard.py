"""The code-first project marker over ``kbagent serve`` (#1065 W17).

A REST route runs in no sync tree, so only the project marker (Storage
branch metadata ``KBC.kbagent.codeFirst``, see
:mod:`..services.code_first_marker`) tells the server that a project is
reviewed in git:

- a governed route (``config.update``, ``flow.schedule``, ...) of a marked
  project refuses a production write with ``CODE_FIRST_PROJECT`` (HTTP 409).
  The service decides that (``_config_sink.choose_sink``), where the target
  branch and ``dry_run`` are known;
- every other write or destructive route of a marked project gets a
  ``NOT_GOVERNED`` entry in the ``Kbagent-Warnings`` header -- this module.

A read route never reads the marker. The read is cached per process and
bounded (one attempt, a short timeout), and a failure adds nothing: the
guard never blocks or stalls a request.
"""

from __future__ import annotations

from fastapi import Depends, Request

from ..commands._code_first import is_exempt
from ..permissions import OPERATION_REGISTRY
from ..services.base import make_client_factory
from ..services.code_first_marker import read_marker
from ..sync.code_first import NOT_GOVERNED_CODE
from .dependencies import ServiceRegistry, get_registry
from .response_meta import add_warning
from .route_permissions import resolve_route_operation

_TRUE = frozenset({"true", "1", "yes", "on", "t", "y"})


def _project(request: Request) -> str | None:
    project = (request.scope.get("path_params") or {}).get("project")
    if project:
        return str(project)
    values = request.query_params.getlist("project")
    return values[0] if len(values) == 1 else None


def warn_code_first_project(
    request: Request, registry: ServiceRegistry = Depends(get_registry)
) -> None:
    """App-level dependency: ``NOT_GOVERNED`` for a write route of a code-first project."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if path is None:
        return
    operation = resolve_route_operation(request.method, path)
    if operation is None or is_exempt(operation):
        return  # a governed route is decided by its service (409)
    if OPERATION_REGISTRY.get(operation) not in ("write", "destructive"):
        return
    if request.query_params.get("dry_run", "").strip().lower() in _TRUE:
        return
    alias = _project(request)
    if alias is None:
        return
    try:
        project = registry.config_store.load().projects.get(alias)
    except Exception:
        return
    if project is None:
        return
    marker = read_marker(project, make_client_factory(registry.config_store)).marker
    if marker is None:
        return
    add_warning(
        f"{request.method} {path} writes to Keboola directly: project '{alias}' is code "
        f"first ({marker.where()}), and this write is not reviewed in a pull request.",
        code=NOT_GOVERNED_CODE,
        operation=operation,
        repo=marker.repo,
        sync_dir=marker.sync_dir,
    )
