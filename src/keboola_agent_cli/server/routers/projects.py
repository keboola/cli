"""Project CRUD + status endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from ...services.base import resolve_fanout_aliases
from ..dependencies import ALL_PROJECTS_HELP, ServiceRegistry, get_registry, translate_project_refs
from ..response_meta import add_warning, warn_active_choice_shared

# `{alias}` / `?alias=` name an existing project here, so a project ID works
# too (CLI-22). The new alias of `POST /projects` is in the body, untouched.
router = APIRouter(
    prefix="/projects",
    tags=["projects"],
    dependencies=[Depends(translate_project_refs("alias"))],
)


class ProjectCreate(BaseModel):
    alias: str
    stack_url: str
    token: str


class ProjectEdit(BaseModel):
    stack_url: str | None = None
    token: str | None = None
    new_alias: str | None = None
    dry_run: bool = False


class ProjectDescription(BaseModel):
    description: str


class ProjectBulkDelete(BaseModel):
    aliases: list[str]
    dry_run: bool = False


@router.get("", summary="List registered projects")
def list_projects(registry: ServiceRegistry = Depends(get_registry)) -> dict[str, Any]:
    """All registered project aliases."""
    return {"projects": registry.project.list_projects()}


@router.post("", summary="Add a project")
def add_project(
    body: ProjectCreate, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Add a project. Verifies the storage token before persisting."""
    result = registry.project.add_project(body.alias, body.stack_url, body.token)
    for warning in result.get("warnings", []):
        add_warning(warning)
    return result


@router.post("/bulk-delete", summary="Remove multiple projects")
def bulk_delete_projects(
    body: ProjectBulkDelete, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Remove several projects at once, accumulating per-alias errors.

    Returns ``{removed, failed, dry_run}``; one bad alias does not block the
    rest. Mirrors `kbagent project remove` applied to a list. Declared before
    the ``/{alias}`` routes so the literal path is matched first.
    """
    return registry.project.bulk_remove_projects(aliases=body.aliases, dry_run=body.dry_run)


@router.delete("/{alias}", summary="Remove a project")
def remove_project(
    alias: str, dry_run: bool = False, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Remove a project by alias. Pass `dry_run=true` to preview. Mirrors `kbagent project remove`."""
    return registry.project.remove_project(alias, dry_run=dry_run)


@router.patch("/{alias}", summary="Edit a project")
def edit_project(
    alias: str, body: ProjectEdit, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    """Update stack URL, token, or alias of a project. Mirrors `kbagent project edit`."""
    result = registry.project.edit_project(
        alias=alias,
        stack_url=body.stack_url,
        token=body.token,
        new_alias=body.new_alias,
        dry_run=body.dry_run,
    )
    for warning in result.get("warnings", []):
        add_warning(warning)
    return result


@router.get("/status", summary="Check project connectivity")
def status(
    alias: str | None = None,
    all_projects: bool = Query(False, description=ALL_PROJECTS_HELP),
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Connectivity check. Mirrors `kbagent project status`.

    ``?alias=`` checks one project. Without it the active project is
    checked, and ``all_projects=true`` checks every registered project.
    """
    aliases = resolve_fanout_aliases(
        registry.config_store, [alias] if alias else None, all_projects
    )
    return {"status": registry.project.get_status(aliases=aliases)}


@router.get("/current", summary="Get the active project")
def current(registry: ServiceRegistry = Depends(get_registry)) -> dict[str, Any]:
    """The active project. Mirrors `kbagent project current`."""
    return registry.project.current_project()


@router.post(
    "/use/{alias}",
    summary="Switch the active project (shared with every CLI call and REST client)",
)
def use_project(alias: str, registry: ServiceRegistry = Depends(get_registry)) -> dict[str, Any]:
    """Set a project as the active project. Mirrors `kbagent project use`.

    The choice is saved in the configuration directory, so every CLI call and
    every REST client that uses the directory uses it too (spec V8). The
    response carries ``active_project_set`` and a ``Kbagent-Warnings`` entry
    ``ACTIVE_CHOICE_SHARED`` that names the directory.
    """
    result = registry.project.use_project(alias)
    warn_active_choice_shared(registry.config_store.config_dir, "active project")
    return result


@router.get("/{alias}/info", summary="Get project metadata")
def info(alias: str, registry: ServiceRegistry = Depends(get_registry)) -> dict[str, Any]:
    """Project metadata (stack, owner, tokens). Mirrors `kbagent project info`."""
    return registry.project.get_info(alias)


@router.get("/{alias}/description", summary="Get the project description")
def get_description(
    alias: str, registry: ServiceRegistry = Depends(get_registry)
) -> dict[str, Any]:
    return registry.branch.get_project_description(alias)


@router.put("/{alias}/description", summary="Set the project description")
def set_description(
    alias: str,
    body: ProjectDescription,
    registry: ServiceRegistry = Depends(get_registry),
) -> dict[str, Any]:
    return registry.branch.set_project_description(alias, body.description)
