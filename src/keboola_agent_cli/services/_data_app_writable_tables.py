"""Writable Tables of a data app -- ``storage.output.tables`` with ``direct-grant``.

A data app's "Writable Tables" are entries of its ``keboola.data-apps``
Storage configuration at ``storage.output.tables``, each exactly::

    {"destination": "<table id>", "unload_strategy": "direct-grant"}

This is the shape the Keboola UI writes (it dedups by ``destination``). At
deploy time the platform grants the app's workspace direct write access to
those tables. It never creates a destination table: a missing table is
silently skipped, and a bad bucket (read-only, linked, external schema) or an
alias table fails the whole deploy. That is why ``add`` (and ``data-app create
--writable-table``) checks every table before writing, while ``remove`` only
checks the ID format: removing is the recovery path for a dropped table or a
bucket that went read-only or linked.

Writes are read-modify-write of the FULL configuration in one PUT. Storage
``merge`` is shallow and would clobber siblings; every key other than the
touched entries (``storage.input``, ``storage.output.default_bucket``, output
entries with another strategy and their order, ``runtime``, ``parameters``,
``authorization``) stays bit-identical. Storage stores ``configuration``
verbatim, so ``storage: []`` (an empty PHP array) is a real shape: a missing
or non-object ``storage`` / ``storage.output`` becomes ``{}`` on write, a
missing or non-list ``tables`` becomes ``[]``, and ``list`` reads all of them
without error.

``WritableTablesMixin`` is mixed into :class:`DataAppService`; it also owns
``_load_data_app_storage_config`` (moved here from the service), which the
secrets commands share.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..data_science_client import DataScienceClient
from ..errors import ErrorCode, KeboolaApiError
from ._data_app_bodies import DATA_APP_COMPONENT_ID, _redact_storage_config
from .base import BaseService

DIRECT_GRANT = "direct-grant"

# Per-table outcomes of add / remove.
STATUS_ADDED = "added"
STATUS_REMOVED = "removed"
STATUS_UNCHANGED = "unchanged"
STATUS_CONFLICT = "conflict"

# The default of `writable-tables-list --limit` (spec L5).
DEFAULT_LIST_LIMIT = 100

WORKSPACE_DISABLED_CODE = "WORKSPACE_NOT_ENABLED"
GOVERNED_APP_CODE = "GOVERNED_APP_REFUSES_WRITES"
ALREADY_MAPPED_CODE = "TABLE_ALREADY_MAPPED"


def _validation_error(message: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=message,
        status_code=0,
        error_code=ErrorCode.VALIDATION_ERROR,
        retryable=False,
    )


def check_table_id_format(table_id: str) -> None:
    """Refuse an ID that is not three non-empty dot-separated parts ``<stage>.<bucket>.<table>``."""
    parts = table_id.split(".") if isinstance(table_id, str) else []
    if len(parts) != 3 or not all(part.strip() == part and part for part in parts):
        raise _validation_error(
            f"Invalid table ID {table_id!r}: expected <stage>.<bucket>.<table>, "
            "for example in.c-app.results."
        )


def unique_table_ids(table_ids: list[str]) -> list[str]:
    """The IDs in first-seen order without repeats, each format-checked."""
    unique = list(dict.fromkeys(table_ids))
    if not unique:
        raise _validation_error("Give at least one table ID (--table).")
    for table_id in unique:
        check_table_id_format(table_id)
    return unique


def bucket_id_of(table_id: str) -> str:
    return table_id.rsplit(".", 1)[0]


def grantability_problem(bucket: dict[str, Any]) -> str | None:
    """Why the platform cannot grant write access to a table of this bucket; ``None`` if it can."""
    if bucket.get("sourceBucket"):
        return "linked bucket"
    if bucket.get("isReadOnly") or bucket.get("isReadonly"):
        return "read-only bucket"
    if bucket.get("hasExternalSchema"):
        return "external schema bucket"
    return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def output_tables(body: dict[str, Any]) -> list[Any]:
    """``storage.output.tables`` of a config body, whatever its shape (read only)."""
    tables = _as_dict(_as_dict(body.get("storage")).get("output")).get("tables")
    return tables if isinstance(tables, list) else []


def _is_direct_grant(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("unload_strategy") == DIRECT_GRANT
        and isinstance(entry.get("destination"), str)
    )


def writable_destinations(body: dict[str, Any]) -> list[str]:
    """Destinations of the ``direct-grant`` entries, in stored order, without repeats."""
    found = [entry["destination"] for entry in output_tables(body) if _is_direct_grant(entry)]
    return list(dict.fromkeys(found))


def other_output_tables(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Output entries with another strategy (output mapping, not writable tables)."""
    return [
        {"destination": entry.get("destination"), "unload_strategy": entry.get("unload_strategy")}
        for entry in output_tables(body)
        if isinstance(entry, dict) and not _is_direct_grant(entry)
    ]


def writable_table_entry(table_id: str) -> dict[str, str]:
    return {"destination": table_id, "unload_strategy": DIRECT_GRANT}


def _normalised_tables(body: dict[str, Any]) -> list[Any]:
    """Make ``storage.output.tables`` a list in ``body`` (D2) and return it."""
    storage = body.get("storage")
    if not isinstance(storage, dict):
        storage = body["storage"] = {}
    output = storage.get("output")
    if not isinstance(output, dict):
        output = storage["output"] = {}
    tables = output.get("tables")
    if not isinstance(tables, list):
        tables = output["tables"] = []
    return tables


@dataclass
class TablesPlan:
    """The body after an add or remove, with one status per requested table."""

    body: dict[str, Any]
    tables: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return any(t["status"] in (STATUS_ADDED, STATUS_REMOVED) for t in self.tables)


def plan_add(body: dict[str, Any], table_ids: list[str]) -> TablesPlan:
    """Append a ``direct-grant`` entry per new table; keep every other entry and its order."""
    plan = TablesPlan(body=json.loads(json.dumps(body)))
    tables = _normalised_tables(plan.body)
    for table_id in table_ids:
        same = [e for e in tables if isinstance(e, dict) and e.get("destination") == table_id]
        if any(_is_direct_grant(e) for e in same):
            plan.tables.append({"destination": table_id, "status": STATUS_UNCHANGED})
        elif same:
            plan.tables.append({"destination": table_id, "status": STATUS_CONFLICT})
            plan.warnings.append(
                {
                    "code": ALREADY_MAPPED_CODE,
                    "message": (
                        f"{table_id} is already an output table with another strategy "
                        f"({same[0].get('unload_strategy')!r}); it was not added as a "
                        "writable table. Change it in the Keboola UI if it should be one."
                    ),
                }
            )
        else:
            tables.append(writable_table_entry(table_id))
            plan.tables.append({"destination": table_id, "status": STATUS_ADDED})
    return plan


def plan_remove(body: dict[str, Any], table_ids: list[str]) -> TablesPlan:
    """Drop the ``direct-grant`` entries of these tables; other entries stay in order."""
    plan = TablesPlan(body=json.loads(json.dumps(body)))
    tables = _normalised_tables(plan.body)
    wanted = set(table_ids)
    present = {e["destination"] for e in tables if _is_direct_grant(e)}
    tables[:] = [e for e in tables if not (_is_direct_grant(e) and e["destination"] in wanted)]
    for table_id in table_ids:
        status = STATUS_REMOVED if table_id in present else STATUS_UNCHANGED
        plan.tables.append({"destination": table_id, "status": status})
    return plan


def storage_access_enabled(body: dict[str, Any]) -> bool:
    return _as_dict(_as_dict(body.get("runtime")).get("workspace")).get("enabled") is True


def alias_problem(table: dict[str, Any]) -> str | None:
    """Why the platform cannot grant write access to this alias table; ``None`` for a real table."""
    if not table.get("isAlias"):
        return None
    source_id = _as_dict(table.get("sourceTable")).get("id")
    return f"table is an alias of {source_id}" if source_id else "table is an alias"


def is_governed(body: dict[str, Any]) -> bool:
    workspace = _as_dict(_as_dict(body.get("runtime")).get("workspace"))
    return any(
        isinstance(workspace.get(key), list) and workspace.get(key)
        for key in ("rlsPolicies", "clsPolicies")
    )


def _branch_option(branch_id: int | None) -> str:
    return "" if branch_id is None else f" --branch {branch_id}"


def deploy_command(alias: str, app_id: str, branch_id: int | None = None) -> str:
    return (
        f"kbagent data-app deploy --project {alias} --app-id {app_id}"
        f"{_branch_option(branch_id)} --wait"
    )


def app_warnings(
    body: dict[str, Any],
    alias: str,
    app_id: str,
    config_id: str,
    branch_id: int | None = None,
) -> list[dict]:
    """D6: the app setups in which writable tables are never written."""
    warnings: list[dict[str, str]] = []
    if not storage_access_enabled(body):
        enable = (
            f"kbagent config update --project {alias} --component-id {DATA_APP_COMPONENT_ID} "
            f"--config-id {config_id}{_branch_option(branch_id)} --merge "
            "--set 'runtime.workspace.enabled=true'"
        )
        warnings.append(
            {
                "code": WORKSPACE_DISABLED_CODE,
                "message": (
                    "Storage access is off (runtime.workspace.enabled is not true), so the app "
                    "gets no workspace and its writable tables are never written."
                ),
                "hint": f"{enable} then {deploy_command(alias, app_id, branch_id)}",
            }
        )
    if is_governed(body):
        warnings.append(
            {
                "code": GOVERNED_APP_CODE,
                "message": (
                    "The app is governed (runtime.workspace.rlsPolicies / clsPolicies set): "
                    "a governed workspace refuses writes, so its writable tables are not written."
                ),
            }
        )
    return warnings


def apply_create_writable_tables(body: dict[str, Any], table_ids: list[str]) -> None:
    """Put the entries of ``data-app create --writable-table`` into the initial config body."""
    if table_ids:
        body["storage"] = {"output": {"tables": [writable_table_entry(t) for t in table_ids]}}


def apply_create_preview(payload: dict[str, Any], table_ids: list[str]) -> dict[str, Any]:
    """The create dry-run payload with the writable tables in the proposed Storage PUT body."""
    payload["writable_tables"] = list(table_ids)
    if table_ids:
        apply_create_writable_tables(payload["requests"]["put_storage_config"], table_ids)
        payload["message"] = (
            "Dry run -- nothing was written; only the writable tables were read to check them. "
            "Inspect the three request bodies above before re-running without --dry-run."
        )
    return payload


@dataclass(frozen=True)
class AppConfig:
    """The Storage config of a data app: its id, its version and a mutable body copy."""

    config_id: str
    version: str
    body: dict[str, Any]


class WritableTablesMixin(BaseService):
    """Writable-tables operations of :class:`DataAppService` (see the module docstring)."""

    _ds_client_factory: Callable[[str, str], DataScienceClient]

    def _load_data_app_storage_config(
        self,
        *,
        ds_client: DataScienceClient,
        storage_client: Any,
        app_id: str,
        branch_id: int | None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Resolve ``configId`` from the Data Science app and load the Storage config.

        Returns ``(config_id, storage_envelope, body)`` where ``body`` is a
        deep-copy of ``storage_envelope.configuration`` so callers can
        mutate it freely. Mirrors the pattern of ``deploy_data_app``.
        """
        app = ds_client.get_app(app_id)
        config_id = str(app.get("configId") or "")
        if not config_id:
            raise KeboolaApiError(
                message=f"Data app {app_id} has no associated configId",
                status_code=500,
                error_code=ErrorCode.API_ERROR,
                retryable=False,
            )
        envelope = storage_client.get_config_detail(
            DATA_APP_COMPONENT_ID, config_id, branch_id=branch_id
        )
        if not isinstance(envelope, dict):
            envelope = {}
        configuration = envelope.get("configuration")
        if not isinstance(configuration, dict):
            configuration = {}
        # Deep-copy so caller mutations don't reach the cached upstream.
        body = json.loads(json.dumps(configuration))
        return config_id, envelope, body

    def _load_app_config(
        self, ds_client: DataScienceClient, storage_client: Any, app_id: str, branch_id: int | None
    ) -> AppConfig:
        config_id, envelope, body = self._load_data_app_storage_config(
            ds_client=ds_client, storage_client=storage_client, app_id=app_id, branch_id=branch_id
        )
        return AppConfig(config_id, str(envelope.get("version", "") or ""), body)

    @staticmethod
    def _check_writable_table(
        storage_client: Any,
        table_id: str,
        branch_id: int | None,
        buckets: dict[str, dict[str, Any]],
    ) -> None:
        """D1: refuse a missing or not grantable bucket, and a missing or alias table."""
        bucket_id = bucket_id_of(table_id)
        if bucket_id not in buckets:
            try:
                buckets[bucket_id] = storage_client.get_bucket_detail(
                    bucket_id, branch_id=branch_id
                )
            except KeboolaApiError as exc:
                if exc.error_code != ErrorCode.NOT_FOUND:
                    raise
                raise _validation_error(
                    f"Cannot add writable table {table_id}: bucket {bucket_id} does not exist."
                ) from exc
        problem = grantability_problem(buckets[bucket_id])
        if problem:
            raise _validation_error(
                f"Cannot add writable table {table_id}: {bucket_id} is a {problem}, and the "
                "platform cannot grant write access to it (the whole deploy would fail)."
            )
        try:
            table = storage_client.get_table_detail(table_id, branch_id=branch_id)
        except KeboolaApiError as exc:
            if exc.error_code != ErrorCode.NOT_FOUND:
                raise
            raise _validation_error(
                f"Cannot add writable table {table_id}: the table does not exist, and the "
                "platform never creates it. Create it first (kbagent storage create-table)."
            ) from exc
        problem = alias_problem(_as_dict(table))
        if problem:
            raise _validation_error(
                f"Cannot add writable table {table_id}: the {problem}, and an alias is "
                "read-only, so the platform cannot grant write access to it (the whole deploy "
                "would fail). Use a real table instead."
            )

    def _check_writable_tables(
        self, storage_client: Any, table_ids: list[str], branch_id: int | None
    ) -> None:
        buckets: dict[str, dict[str, Any]] = {}
        for table_id in table_ids:
            self._check_writable_table(storage_client, table_id, branch_id, buckets)

    def check_create_writable_tables(
        self, alias: str, table_ids: list[str] | None, workspace: bool, branch_id: int | None
    ) -> list[str]:
        """The ``data-app create --writable-table`` checks, run before ``POST /apps``."""
        if not table_ids:
            return []
        unique = unique_table_ids(table_ids)
        if not workspace:
            raise _validation_error(
                "--writable-table needs Storage access: writable tables are written through "
                "the app's workspace. Drop --no-workspace."
            )
        project = self.resolve_projects([alias])[alias]
        storage_client = self._client_factory(project.stack_url, project.token)
        try:
            self._check_writable_tables(storage_client, unique, branch_id)
        finally:
            storage_client.close()
        return unique

    def list_writable_tables(
        self,
        *,
        alias: str,
        app_id: str,
        branch_id: int | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> dict[str, Any]:
        """The ``direct-grant`` entries, each with ``exists`` and ``grantable``."""
        project = self.resolve_projects([alias])[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        storage_client = self._client_factory(project.stack_url, project.token)
        try:
            config = self._load_app_config(ds_client, storage_client, str(app_id), branch_id)
            destinations = writable_destinations(config.body)
            buckets: dict[str, str | None] = {}
            entries = [
                self._describe_writable_table(storage_client, dest, branch_id, buckets)
                for dest in destinations[:limit]
            ]
        finally:
            ds_client.close()
            storage_client.close()
        return {
            "project_alias": alias,
            "app_id": str(app_id),
            "config_id": config.config_id,
            "storage_access_enabled": storage_access_enabled(config.body),
            "governed": is_governed(config.body),
            "writable_tables": entries,
            "count": len(destinations),
            "limit": limit,
            "has_more": len(destinations) > limit,
            "other_output_tables": other_output_tables(config.body),
            "warnings": app_warnings(config.body, alias, str(app_id), config.config_id, branch_id),
        }

    @staticmethod
    def _describe_writable_table(
        storage_client: Any,
        table_id: str,
        branch_id: int | None,
        buckets: dict[str, str | None],
    ) -> dict[str, Any]:
        """One list row; a missing bucket or table is reported, never raised."""
        bucket_id = bucket_id_of(table_id)
        if bucket_id not in buckets:
            try:
                bucket = storage_client.get_bucket_detail(bucket_id, branch_id=branch_id)
                buckets[bucket_id] = grantability_problem(bucket)
            except KeboolaApiError as exc:
                if exc.error_code != ErrorCode.NOT_FOUND:
                    raise
                buckets[bucket_id] = "bucket does not exist"
        problem = buckets[bucket_id]
        exists = problem != "bucket does not exist"
        if exists:
            try:
                table = storage_client.get_table_detail(table_id, branch_id=branch_id)
            except KeboolaApiError as exc:
                if exc.error_code != ErrorCode.NOT_FOUND:
                    raise
                exists = False
            else:
                problem = problem or alias_problem(_as_dict(table))
        return {
            "destination": table_id,
            "exists": exists,
            "grantable": problem is None,
            "problem": problem or (None if exists else "table does not exist"),
        }

    def add_writable_tables(
        self,
        *,
        alias: str,
        app_id: str,
        table_ids: list[str],
        branch_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Append ``direct-grant`` entries after the D1 checks; one PUT, none when nothing changed."""
        unique = unique_table_ids(table_ids)
        return self._change_writable_tables("add", alias, str(app_id), unique, branch_id, dry_run)

    def remove_writable_tables(
        self,
        *,
        alias: str,
        app_id: str,
        table_ids: list[str],
        branch_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Drop ``direct-grant`` entries. Only the ID format is checked (the recovery path)."""
        unique = unique_table_ids(table_ids)
        return self._change_writable_tables(
            "remove", alias, str(app_id), unique, branch_id, dry_run
        )

    def _change_writable_tables(
        self,
        action: str,
        alias: str,
        app_id: str,
        table_ids: list[str],
        branch_id: int | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        project = self.resolve_projects([alias])[alias]
        ds_client = self._ds_client_factory(project.stack_url, project.token)
        storage_client = self._client_factory(project.stack_url, project.token)
        try:
            config = self._load_app_config(ds_client, storage_client, app_id, branch_id)
            if action == "add":
                plan = plan_add(config.body, table_ids)
                new_ids = [t["destination"] for t in plan.tables if t["status"] == STATUS_ADDED]
                self._check_writable_tables(storage_client, new_ids, branch_id)
            else:
                plan = plan_remove(config.body, table_ids)
            warnings = plan.warnings + (
                app_warnings(config.body, alias, app_id, config.config_id, branch_id)
                if action == "add"
                else []
            )
            result: dict[str, Any] = {
                "project_alias": alias,
                "app_id": app_id,
                "config_id": config.config_id,
                "tables": plan.tables,
                "warnings": warnings,
            }
            if dry_run:
                return result | {
                    "dry_run": True,
                    "put_storage_config_preview": _redact_storage_config(
                        {"configuration": plan.body}
                    ),
                    "message": f"Dry run -- nothing was written. {_summary(action, plan)}",
                }
            version_after = config.version
            if plan.changed:
                verb = "Add" if action == "add" else "Remove"
                changed = [t["destination"] for t in plan.tables if t["status"] != STATUS_UNCHANGED]
                response = storage_client.update_config(
                    component_id=DATA_APP_COMPONENT_ID,
                    config_id=config.config_id,
                    configuration=plan.body,
                    change_description=(
                        f"{verb} writable table(s) via kbagent data-app "
                        f"writable-tables-{action}: {', '.join(changed)}"
                    ),
                    branch_id=branch_id,
                )
                version_after = str(response.get("version", "") or "")
        finally:
            ds_client.close()
            storage_client.close()
        result |= {
            "status": "updated" if plan.changed else STATUS_UNCHANGED,
            "config_version_before": config.version,
            "config_version_after": version_after,
            "deploy_required": plan.changed,
            "message": _summary(action, plan),
        }
        if plan.changed:
            result["next_step"] = deploy_command(alias, app_id, branch_id)
        return result


def _summary(action: str, plan: TablesPlan) -> str:
    done = STATUS_ADDED if action == "add" else STATUS_REMOVED
    count = sum(1 for t in plan.tables if t["status"] == done)
    if not count:
        return "No change: the writable tables already match."
    return f"{count} writable table(s) {done}. The running app keeps the old grants until you redeploy."
