"""The code-first project marker over ``kbagent serve`` (#1065 W17).

A REST route runs in no sync tree, so only the project marker (Storage
branch metadata ``KBC.kbagent.codeFirst``, see
:mod:`..services.code_first_marker`) tells the server that a project is
reviewed in git:

- a governed route (``config.update``, ``flow.schedule``, ...) of a marked
  project refuses a production write with ``CODE_FIRST_PROJECT`` (HTTP 409).
  The service decides that (``_config_sink.choose_sink``), where the target
  branch and ``dry_run`` are known. When the marker could not be read, this
  module adds a ``CODE_FIRST_MARKER_UNKNOWN`` header warning to that route:
  the write went through unchecked (fail open);
- every other write or destructive route of a marked project gets a
  ``NOT_GOVERNED`` entry in the ``Kbagent-Warnings`` header -- this module.

Which projects a route writes to: the ``{project}`` path parameter, the
``project`` query parameter (each one, when repeated), and the top-level ``project`` / ``target_project``
fields of a JSON body or a ``project`` form field (``POST
/storage/files/upload``, ``POST /components/.../actions/...``, ``POST
/configs/.../clone``). A route that names no project uses the active project
(``KBAGENT_PROJECT``, then ``kbagent project use``, then the only registered
project), as its service does. The body is read only when the route declares a
body (FastAPI has parsed it already, so it is not read twice).

A read route never reads the marker. The read is cached per process and
bounded (one attempt, a short timeout, one in flight per project), and a
failure never blocks or stalls a request.
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from ..commands._code_first import GOVERNED_OPERATIONS, is_exempt
from ..constants import ENV_KBAGENT_PROJECT
from ..permissions import OPERATION_REGISTRY
from ..services.base import make_client_factory, resolve_implicit_alias
from ..services.code_first_marker import MARKER_UNKNOWN_CODE, read_marker
from ..sync.code_first import NOT_GOVERNED_CODE
from .dependencies import ServiceRegistry, flat_params, get_registry
from .response_meta import add_warning
from .route_permissions import resolve_route_operation

_TRUE = frozenset({"true", "1", "yes", "on", "t", "y"})
_BODY_PROJECT_KEYS = ("project", "target_project")


async def _route_body(request: Request) -> dict[str, Any]:
    """The JSON body or form the route declares (FastAPI parsed it already), else ``{}``."""
    route = request.scope.get("route")
    dependant = getattr(route, "dependant", None)
    if dependant is None or not flat_params(dependant).body_params:
        return {}
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "json" in content_type:
            body: Any = await request.json()
        elif "form" in content_type:
            body = dict(await request.form())
        else:
            return {}
    except Exception:  # a malformed body is the route's to report
        return {}
    return body if isinstance(body, dict) else {}


def _body_projects(body: dict[str, Any]) -> list[str]:
    values = [body.get(k) for k in _BODY_PROJECT_KEYS]
    return [v for v in values if isinstance(v, str) and v]


def _is_dry_run(request: Request, body: dict[str, Any]) -> bool:
    """``dry_run`` true in the query string or the top-level body: a preview writes nothing."""
    if request.query_params.get("dry_run", "").strip().lower() in _TRUE:
        return True
    value = body.get("dry_run")
    return value is True or (isinstance(value, str) and value.strip().lower() in _TRUE)


def _route_projects(request: Request, registry: Any, body: dict[str, Any]) -> list[str]:
    found: list[str] = []
    path_project = (request.scope.get("path_params") or {}).get("project")
    if path_project:
        found.append(str(path_project))
    found += [value for value in request.query_params.getlist("project") if value]
    found += _body_projects(body)
    if not found:
        try:
            alias, _source = resolve_implicit_alias(
                registry.config_store.load(),
                os.environ.get(ENV_KBAGENT_PROJECT),
                env_fix="",
                on_env_error=lambda _message: None,
            )
        except Exception:  # no implicit project: the route reports it
            return []
        found.append(alias)
    return list(dict.fromkeys(found))


def _project_config(registry: Any, alias: str) -> Any:
    try:
        projects = registry.config_store.load().projects
    except Exception:  # the route reports a broken config itself
        return None
    if alias in projects:
        return projects[alias]
    # A project ID the path translation did not cover (a body field).
    matches = [p for p in projects.values() if str(p.project_id) == alias]
    return matches[0] if len(matches) == 1 else None


async def warn_code_first_project(
    request: Request, registry: ServiceRegistry = Depends(get_registry)
) -> None:
    """App-level dependency: the marker warnings of a write route (module docstring)."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if path is None:
        return
    operation = resolve_route_operation(request.method, path)
    if operation is None or OPERATION_REGISTRY.get(operation) not in ("write", "destructive"):
        return
    governed = operation in GOVERNED_OPERATIONS
    if not governed and is_exempt(operation):
        return
    if getattr(registry, "config_store", None) is None:
        return  # a test registry without a configuration
    body = await _route_body(request)
    if _is_dry_run(request, body):
        return
    for alias in _route_projects(request, registry, body):
        project = _project_config(registry, alias)
        if project is None:
            continue
        factory = make_client_factory(registry.config_store)
        lookup = await run_in_threadpool(read_marker, project, factory)
        if governed:
            if not lookup.known:
                add_warning(
                    f"{request.method} {path}: the code-first marker of project '{alias}' "
                    "could not be read, so this write was not checked against it.",
                    code=MARKER_UNKNOWN_CODE,
                    operation=operation,
                    project=alias,
                )
            continue  # a marked project is refused by the service (409)
        marker = lookup.marker
        if marker is None:
            continue
        add_warning(
            f"{request.method} {path} writes to Keboola directly: project '{alias}' is code "
            f"first ({marker.where()}), and this write is not reviewed in a pull request.",
            code=NOT_GOVERNED_CODE,
            operation=operation,
            project=alias,
            repo=marker.repo,
            sync_dir=marker.sync_dir,
        )
