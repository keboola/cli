"""Data-app runtime type for the sync engine (CLI-8).

A ``keboola.data-apps`` config has a second half, the Data Science ``/apps``
deployment record, and the runtime type (``python-js`` / ``streamlit`` / ...)
lives ONLY on that record, never in the Storage config body. This module owns
the type on both sides of sync: ``load_data_app_types`` / ``resolve_pull_type``
read it on pull, and ``create_synced_data_app`` sends it on push. Kept out of
``sync_service`` and ``data_app_service`` so neither grows past its file-size
budget.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..client import KeboolaClient
from ..data_science_client import DataScienceClient
from ..errors import ErrorCode, KeboolaApiError
from ._sync_change_note import change_note, create_note_kwargs
from .base import find_default_branch_id
from .data_app_service import DATA_APP_COMPONENT_ID, VALID_TYPES

logger = logging.getLogger(__name__)


def load_data_app_types(
    ds_client_factory: Callable[[str, str], DataScienceClient],
    project: Any,
    components: list[dict[str, Any]],
) -> dict[str, str]:
    """Return ``{config_id: runtime type}`` from the DS ``/apps`` list.

    Data-app records only -- the list also carries sandbox/workspace records
    whose id can collide with an unrelated config. Empty when the tree has no
    data apps, or when the lookup fails (logged, not raised): the caller then
    keeps whatever type is already on disk.
    """
    if not any(comp.get("id") == DATA_APP_COMPONENT_ID for comp in components):
        return {}
    try:
        ds_client = ds_client_factory(project.stack_url, project.token)
        with ds_client:
            return {
                str(app.get("configId")): str(app.get("type"))
                for app in ds_client.list_apps()
                if app.get("componentId") == DATA_APP_COMPONENT_ID
                and app.get("configId")
                and app.get("type")
            }
    except Exception:
        logger.warning("Failed to fetch data-app types from Data Science API", exc_info=True)
        return {}


def resolve_pull_type(
    read_config_file: Callable[[Path], dict[str, Any] | None],
    config_dir: Path,
    component_id: str,
    data_app_types: dict[str, str],
    config_id: str,
) -> tuple[str | None, str | None]:
    """Return ``(da_type, on_disk_da_type)`` for a config on pull.

    Both are ``None`` for a non-data-app. For a data app, the DS list is the
    source of truth ONLY for the configs it names: a config the list omits (the
    call failed, the response left it out, or the DS record is gone while the
    Storage config remains) keeps its on-disk type. The type therefore changes
    only when the list reports a different one; an absence never strips it.
    ``config_hash`` ignores ``_keboola``, so the caller compares the two values
    to decide whether to rewrite an otherwise-unchanged config.
    """
    if component_id != DATA_APP_COMPONENT_ID:
        return None, None
    existing = read_config_file(config_dir)
    on_disk = (existing.get("_keboola") or {}).get("data_app_type") if existing else None
    return data_app_types.get(config_id, on_disk), on_disk


def type_needs_rewrite(component_id: str, da_type: str | None, on_disk_da_type: str | None) -> bool:
    """True when a data app's resolved type differs from the on-disk one.

    The type lives in ``_keboola``, which ``config_hash`` ignores, so a config
    with an otherwise-unchanged body must still be rewritten to record it.
    """
    return component_id == DATA_APP_COMPONENT_ID and da_type != on_disk_da_type


def require_creatable_data_app_type(
    component_id: str, local_data: dict[str, Any], config_path: str
) -> None:
    """Refuse a data-app create whose recorded runtime type ``POST /v2/apps`` rejects.

    - a config with no recorded type passes: push creates it as ``python-js``

    Raises:
        KeboolaApiError: ``VALIDATION_ERROR``, collected as a per-change error.
    """
    if component_id != DATA_APP_COMPONENT_ID:
        return
    type_ = (local_data.get("_keboola") or {}).get("data_app_type")
    if not type_ or type_ in VALID_TYPES:
        return
    raise KeboolaApiError(
        message=(
            f"Refusing to create {component_id} {config_path}: _keboola.data_app_type "
            f"'{type_}' cannot be created, Data Science creates only "
            f"{', '.join(VALID_TYPES)}. Set _keboola.data_app_type to the one the app's "
            "code runs on and push again."
        ),
        status_code=0,
        error_code=ErrorCode.VALIDATION_ERROR,
        retryable=False,
    )


def push_ds_client(
    ds_client_factory: Callable[[str, str], DataScienceClient],
    project: Any,
    changes: list[dict[str, Any]],
) -> DataScienceClient | None:
    """A Data Science client for push, or ``None`` when no data app is created.

    Only a data-app CREATE needs one (to carry the runtime type), so an
    ordinary push builds no DS client and pays no default-branch lookup.
    """
    if any(
        c.get("change_type") == "added" and c.get("component_id") == DATA_APP_COMPONENT_ID
        for c in changes
        if not bool(c.get("is_row"))
    ):
        return ds_client_factory(project.stack_url, project.token)
    return None


def resolve_ds_branch_id(
    storage_client: KeboolaClient,
    ds_client: DataScienceClient | None,
    branch_id: int | None,
    warnings: list[dict[str, Any]],
) -> int | None:
    """Map the push branch onto the ``branchId`` Data Science ``POST /apps`` wants.

    DS wants ``null`` for the project's default (production) branch and the
    dev branch id for a dev branch (``create_app`` sends it as a JSON string;
    a number is HTTP 422). The production check compares against the
    default branch reported by the API, never ``manifest.branches[0]``: after
    ``sync clone --branch <dev>`` that first manifest entry IS the dev branch,
    so equating the two created every data app in production while the rest
    of the push landed in the dev branch (#808).

    Fails safe when the lookup fails or reports no default branch: the numeric
    id is sent and a warning recorded. A wrong guess then surfaces as a DS
    error on the create, never as an app silently created in production.
    Returns ``None`` without any call when no DS client was built.
    """
    if ds_client is None or branch_id is None:
        return None
    try:
        default_branch_id = find_default_branch_id(storage_client.list_dev_branches())
    except KeboolaApiError as exc:
        logger.warning("Default-branch lookup for data-app create failed: %s", exc.message)
        default_branch_id = None
    if default_branch_id is None:
        warnings.append(
            {
                "change_type": "data_app_branch_lookup_failed",
                "branch_id": str(branch_id),
                "message": (
                    "Could not determine the project's default branch; data apps are "
                    f"created with branchId={branch_id} instead of assuming production."
                ),
            }
        )
        return branch_id
    return None if branch_id == default_branch_id else branch_id


def create_synced_data_app(
    storage_client: KeboolaClient,
    ds_client: DataScienceClient,
    *,
    name: str,
    description: str,
    type_: str,
    configuration: dict[str, Any],
    branch_id: int | None,
    is_disabled: bool = False,
    folder: str | None = None,
) -> dict[str, Any]:
    """Create a ``keboola.data-apps`` config together with its Data Science
    deployment record, carrying the runtime ``type_`` (CLI-8).

    ``sync push`` / ``sync clone`` create configs through the Storage API only
    (``create_config``). A ``keboola.data-apps`` config has a second half, the
    Data Science ``/apps`` deployment record, and the runtime type
    (``python-js`` / ``streamlit`` / ...) lives ONLY on that record, never in
    the Storage config body. A plain ``create_config`` therefore leaves the
    platform to create the DS record under its default type, so a cloned
    ``python-js`` app deploys as ``streamlit``.

    This routes creation through ``create_app`` (which creates BOTH the DS
    record with ``type_`` and its Storage config), then fills the full body
    via ``update_config``. ``POST /apps`` validates its ``config``: it wants
    the create-shell shape (``parameters.size`` / ``autoSuspendAfterSeconds``
    / ``dataApp.slug`` + ``authorization``), not the full Storage body, which
    carries ``runtime.backend.size`` instead of ``parameters.size``. So the
    create call sends the minimal shell (the same shape as
    ``DataAppService.create``) and the update call sends the full body with the
    new app's ``parameters.id``. This mutates the passed ``configuration``:
    ``parameters.id`` is set to the new app id, so the caller can persist it to
    the local file (else the next push reverts the back-pointer).

    If ``update_config`` fails after ``create_app`` already created the record,
    the record is deleted, so a failed sync create leaves no orphan app in the
    target (the same guard as ``DataAppService.create``).

    Returns the ``update_config`` response (the Storage config, whose ``id`` is
    the new config ULID) so the caller's manifest writeback is identical to the
    ``create_config`` path.
    """
    # Build the minimal shell POST /apps accepts (see docstring). The full
    # Storage body -- runtime.backend.size, the git block, the source app id --
    # goes on the update_config call below, not here.
    params = configuration.get("parameters") or {}
    data_app = params.get("dataApp") or {}
    backend = (configuration.get("runtime") or {}).get("backend") or {}
    initial_parameters: dict[str, Any] = {"dataApp": {"slug": data_app.get("slug", "")}}
    if "size" in backend:
        initial_parameters["size"] = backend["size"]
    if "autoSuspendAfterSeconds" in params:
        initial_parameters["autoSuspendAfterSeconds"] = params["autoSuspendAfterSeconds"]
    initial_config: dict[str, Any] = {"parameters": initial_parameters}
    if "authorization" in configuration:
        initial_config["authorization"] = configuration["authorization"]

    shell = ds_client.create_app(
        type_=type_,
        name=name,
        description="",  # full description goes onto the Storage config below
        config=initial_config,
        branch_id=branch_id,
    )
    app_id = str(shell.get("id", ""))
    config_id = str(shell.get("configId", ""))
    if not app_id or not config_id:
        # An id without a configId still leaves a shell behind. Delete it so a
        # failed create leaves no orphan app, as the docstring promises.
        if app_id:
            try:
                ds_client.delete_app(app_id)
            except Exception:
                logger.warning(
                    "Failed to delete orphan data app %s after an incomplete create response",
                    app_id,
                )
        raise KeboolaApiError(
            message="POST /apps response missing id or configId",
            status_code=500,
            error_code=ErrorCode.API_ERROR,
            retryable=False,
        )

    target_params = configuration.setdefault("parameters", {})
    if isinstance(target_params, dict):
        target_params["id"] = app_id

    try:
        return storage_client.update_config(
            component_id=DATA_APP_COMPONENT_ID,
            config_id=config_id,
            name=name,
            description=description,
            configuration=configuration,
            change_description=change_note("Created via kbagent sync"),
            branch_id=branch_id,
            is_disabled=is_disabled,
            folder=folder,
        )
    except Exception:
        # The DS record and its bare Storage config exist, but the full body
        # did not land. Delete the record so the target keeps no orphan app.
        try:
            ds_client.delete_app(app_id)
        except Exception:
            logger.warning("Failed to delete orphan data app %s after a failed sync create", app_id)
        raise


def first_version_note_warning(config_path: str) -> dict[str, Any] | None:
    """Warning that a data app's FIRST Storage version carries no change description.

    ``POST /v2/apps`` (Data Science) creates the Storage config itself and its
    payload has no ``changeDescription`` (keboola/sandboxes-service
    ``CreateAppPayload``: branchId, name, type, description, config,
    useManagedGitRepo), so only the second version -- the full body push
    writes right after -- carries ``--change-description``. ``None`` when no
    text was given.
    """
    if not create_note_kwargs():
        return None
    return {
        "change_type": "change_description_first_version",
        "component_id": DATA_APP_COMPONENT_ID,
        "config_id": "",
        "config_path": config_path,
        "message": (
            f"Data app {config_path or '(new config)'}: its first configuration version, "
            "made by the Data Science API, has no change description (the API takes none); "
            "the next version, with the full configuration, carries it."
        ),
    }
