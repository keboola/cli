"""Configuration row writes of ``ConfigService`` (``config row-*``).

Split out of ``config_service.py``, which sits at its file-size ceiling.
``self`` is a ConfigService. In a code-first tree (#1065) the three writes
go through the sink (:mod:`._config_sink`) like ``config update``.
"""

from __future__ import annotations

import json
from typing import Any

from ..effective_branch import resolve_branch
from ..errors import ErrorCode, KeboolaApiError
from ..json_utils import compute_diff, deep_merge, set_nested_value
from ._config_set_guard import validate_set_paths
from ._config_sink import SinkChoice, choose_sink, close_sink
from ._encryption import find_plaintext_secret_keys


def _default_change_description(command: str, *, has_metadata: bool, has_content: bool) -> str:
    from .config_service import _default_change_description as default

    return default(command, has_metadata=has_metadata, has_content=has_content)


def create_config_row_method(
    self,
    alias: str,
    component_id: str,
    config_id: str,
    name: str,
    description: str = "",
    configuration: dict[str, Any] | None = None,
    is_disabled: bool = False,
    branch_id: int | None = None,
    allow_plaintext_fallback: bool = False,
    direct_reason: str | None = None,
) -> dict[str, Any]:
    """Create a new configuration row.

    In a code-first tree (#1065) the row is scaffolded in the local tree of
    the open change (:func:`._config_sink.choose_sink`); ``direct_reason``
    (``--direct``) writes to the API instead.

    Args:
        alias: Project alias.
        component_id: The component ID.
        config_id: The configuration ID the row belongs to.
        name: Row name (required by Storage API).
        description: Optional row description.
        configuration: Row-level configuration dict. Defaults to empty dict.
        is_disabled: Create the row in disabled state (excluded from job runs).
        branch_id: If set, create in a specific dev branch. Falls back to
            the project's active branch when None.
        allow_plaintext_fallback: If True, write ``#``-secrets as plaintext
            when the Encryption API fails instead of raising. DANGEROUS --
            see :meth:`_encrypt_secrets_before_write`.

    Returns:
        The created row dict from the API (includes the new 'id').

    Raises:
        ConfigError: If the alias is not found.
        KeboolaApiError: If the API call fails.
    """
    projects = self.resolve_projects([alias])
    project = projects[alias]
    effective_branch_id = resolve_branch(self._config_store, alias, branch_id)
    client = self._client_factory(project.stack_url, project.token)
    choice: SinkChoice | None = None
    try:
        choice = choose_sink(
            self, alias, client, effective_branch_id, command="config row-create",
            direct_reason=direct_reason,
        )  # fmt: skip
        row_config: dict[str, Any] | None = configuration if configuration is not None else {}
        # Encrypt #-prefixed secrets before they reach Storage (issue #378);
        # a code-first write keeps them plaintext until `change finish`.
        if choice.local is None:
            row_config = self._encrypt_secrets_before_write(
                client,
                project,
                component_id,
                row_config,
                allow_plaintext_fallback=allow_plaintext_fallback,
            )
        result = choice.sink.create_config_row(
            component_id=component_id,
            config_id=config_id,
            name=name,
            configuration=row_config if row_config is not None else {},
            description=description,
            is_disabled=is_disabled,
            branch_id=effective_branch_id,
        )
    finally:
        close_sink(choice)
        client.close()

    choice.annotate(result)
    result["project_alias"] = alias
    result["branch_id"] = effective_branch_id
    # Structurally surface any plaintext-fallback leak (empty when encrypted).
    result["plaintext_written"] = find_plaintext_secret_keys(row_config) if row_config else []
    return result


def update_config_row_method(
    self,
    alias: str,
    component_id: str,
    config_id: str,
    row_id: str,
    name: str | None = None,
    description: str | None = None,
    configuration: dict[str, Any] | None = None,
    set_paths: list[tuple[str, Any]] | None = None,
    merge: bool = False,
    dry_run: bool = False,
    change_description: str | None = None,
    is_disabled: bool | None = None,
    branch_id: int | None = None,
    allow_plaintext_fallback: bool = False,
    direct_reason: str | None = None,
) -> dict[str, Any]:
    """Update an existing configuration row.

    In a code-first tree (#1065) the row is read from and written to the
    local tree of the open change; ``direct_reason`` writes to the API.

    Args:
        alias: Project alias.
        component_id: The component ID.
        config_id: The configuration ID.
        row_id: The row ID to update.
        name: New row name (if None, not changed).
        description: New description (if None, not changed).
        configuration: Full configuration dict to set/merge.
        set_paths: List of (path, value) tuples for targeted updates.
        merge: If True, deep-merge *configuration* into the existing row
               config instead of replacing.
        change_description: Text stored as the new row version's
               ``changeDescription``. When ``None`` a default is generated
               from what changed.
        dry_run: If True, compute and return the diff without applying.
        is_disabled: When True, disable the row; when False, enable it;
               when None, leave the current state unchanged.
        branch_id: If set, update in a specific dev branch. Falls back to
            the project's active branch when None.
        allow_plaintext_fallback: If True, write ``#``-secrets as plaintext
            when the Encryption API fails instead of raising. DANGEROUS --
            see :meth:`_encrypt_secrets_before_write`.

    Returns:
        Dict with the updated row from the API.
        When *dry_run* is True the dict contains ``"dry_run": True``
        and a ``"changes"`` list instead of the API response.

    Raises:
        ConfigError: If the alias is not found.
        KeboolaApiError: If the API call fails or no changes are requested.
    """
    has_content = configuration is not None or bool(set_paths)
    has_metadata = name is not None or description is not None or is_disabled is not None

    if not has_content and not has_metadata:
        raise KeboolaApiError(
            status_code=400,
            error_code=ErrorCode.VALIDATION_ERROR,
            message=(
                "At least one of --name, --description, --configuration, --set, "
                "--is-disabled, or --is-enabled must be provided."
            ),
        )

    projects = self.resolve_projects([alias])
    project = projects[alias]
    effective_branch_id = resolve_branch(self._config_store, alias, branch_id)
    client = self._client_factory(project.stack_url, project.token)
    choice: SinkChoice | None = None
    try:
        choice = choose_sink(
            self, alias, client, effective_branch_id, command="config row-update",
            direct_reason=direct_reason, dry_run=dry_run,
        )  # fmt: skip
        sink = choice.sink
        final_config: dict[str, Any] | None = None

        if has_content:
            final_config = self._resolve_row_configuration(
                client=sink,
                component_id=component_id,
                config_id=config_id,
                row_id=row_id,
                configuration=configuration,
                set_paths=set_paths,
                merge=merge,
                branch_id=effective_branch_id,
            )

        change_desc = change_description or _default_change_description(
            "config row-update", has_metadata=has_metadata, has_content=has_content
        )

        if dry_run:
            current_row = sink.get_config_row(
                component_id, config_id, row_id, branch_id=effective_branch_id
            )
            old_cfg = current_row.get("configuration", {})
            if isinstance(old_cfg, str):
                old_cfg = json.loads(old_cfg) if old_cfg else {}
            new_cfg = final_config if final_config is not None else old_cfg
            changes = compute_diff(old_cfg, new_cfg)
            if is_disabled is not None:
                old_state = bool(current_row.get("isDisabled", False))
                if old_state != is_disabled:
                    changes.append(f"isDisabled: {old_state} -> {is_disabled}")
            return choice.annotate({
                "dry_run": True,
                "project_alias": alias,
                "component_id": component_id,
                "config_id": config_id,
                "row_id": row_id,
                "branch_id": effective_branch_id,
                "changes": changes,
                "change_description": change_desc,
                "old_configuration": old_cfg,
                "new_configuration": new_cfg,
            })  # fmt: skip

        # Encrypt #-prefixed secrets before they reach Storage (issue #378).
        # Real write only -- dry-run returned above with plaintext diff; a
        # code-first write keeps them plaintext until `change finish`.
        if final_config is not None and choice.local is None:
            final_config = self._encrypt_secrets_before_write(
                client,
                project,
                component_id,
                final_config,
                allow_plaintext_fallback=allow_plaintext_fallback,
            )

        result = sink.update_config_row(
            component_id=component_id,
            config_id=config_id,
            row_id=row_id,
            name=name,
            description=description,
            configuration=final_config,
            is_disabled=is_disabled,
            change_description=change_desc,
            branch_id=effective_branch_id,
        )
    finally:
        close_sink(choice)
        client.close()

    choice.annotate(result)
    result["project_alias"] = alias
    result["branch_id"] = effective_branch_id
    # Structurally surface any plaintext-fallback leak (empty when encrypted).
    result["plaintext_written"] = find_plaintext_secret_keys(final_config) if final_config else []
    return result


def resolve_row_configuration_method(
    self,
    client: Any,
    component_id: str,
    config_id: str,
    row_id: str,
    configuration: dict[str, Any] | None,
    set_paths: list[tuple[str, Any]] | None,
    merge: bool,
    branch_id: int | None,
) -> dict[str, Any]:
    """Build the final row configuration dict by merging/setting paths.

    Mirrors ``_resolve_configuration`` but operates on a row's config.

    Raises:
        KeboolaApiError: If *set_paths* targets a top-level API sibling
            of ``configuration`` (see :func:`validate_set_paths`).
            Raised before ``client.get_config_row`` so the rejection
            also covers ``--dry-run`` -- no network call happens first.
    """
    validate_set_paths(set_paths)
    needs_current = merge or bool(set_paths)

    if needs_current:
        current_row = client.get_config_row(component_id, config_id, row_id, branch_id=branch_id)
        current_cfg: dict[str, Any] = current_row.get("configuration", {})
        if isinstance(current_cfg, str):
            current_cfg = json.loads(current_cfg) if current_cfg else {}
    else:
        current_cfg = {}

    if set_paths:
        result = current_cfg
        for path, value in set_paths:
            result = set_nested_value(result, path, value)
        if configuration:
            result = deep_merge(result, configuration)
        return result

    # `--merge '{}'` merges nothing; it must not fall through to the full
    # replace below, which would write an empty body.
    if merge and configuration is not None:
        return deep_merge(current_cfg, configuration)

    return configuration if configuration is not None else current_cfg


# ── config row-delete ──────────────────────────────────────────────────────


def delete_config_row_method(
    self,
    alias: str,
    component_id: str,
    config_id: str,
    row_id: str,
    branch_id: int | None = None,
    direct_reason: str | None = None,
) -> dict[str, Any]:
    """Delete a configuration row.

    In a code-first tree (#1065) the row's local directory is removed in the
    open change (``sync push --force`` then deletes the row in Keboola);
    ``direct_reason`` deletes it in the API instead.

    Args:
        alias: Project alias.
        component_id: The component ID.
        config_id: The configuration ID the row belongs to.
        row_id: The row ID to delete.
        branch_id: If set, delete from a specific dev branch. Falls back
            to the project's active branch when None.

    Returns:
        Dict with ``deleted: True`` plus identifiers (``project_alias``,
        ``component_id``, ``config_id``, ``row_id``, ``branch_id``).

    Raises:
        ConfigError: If the alias is not found.
        KeboolaApiError: If the API call fails (e.g. row not found = 404).
    """
    projects = self.resolve_projects([alias])
    project = projects[alias]
    effective_branch_id = resolve_branch(self._config_store, alias, branch_id)
    client = self._client_factory(project.stack_url, project.token)
    choice: SinkChoice | None = None
    try:
        choice = choose_sink(
            self, alias, client, effective_branch_id, command="config row-delete",
            direct_reason=direct_reason,
        )  # fmt: skip
        choice.sink.delete_config_row(
            component_id=component_id,
            config_id=config_id,
            row_id=row_id,
            branch_id=effective_branch_id,
        )
    finally:
        close_sink(choice)
        client.close()

    return choice.annotate({
        "deleted": True,
        "project_alias": alias,
        "component_id": component_id,
        "config_id": config_id,
        "row_id": row_id,
        "branch_id": effective_branch_id,
    })  # fmt: skip
