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

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..data_science_client import DataScienceClient
from ..errors import ErrorCode, KeboolaApiError
from ._conditional_update import SentUpdate, put_if_unchanged
from ._data_app_bodies import DATA_APP_COMPONENT_ID, _redact_storage_config
from ._data_app_branch import record_app_branch, refuse_other_branch
from ._data_app_git_change import deploy_command
from ._data_app_password import app_branch_id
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

OWN_BRANCH_RULE = "Writable tables are read and changed in the app's own branch: omit --branch."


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


# Bucket ID -> its detail, or None when the bucket does not exist.
BucketCache = dict[str, dict[str, Any] | None]


@dataclass(frozen=True)
class TableProbe:
    """What Storage says about one writable table.

    ``problem`` is the short list-row text; ``reason`` is the sentence an add
    refusal uses. Both are ``None`` when the platform can grant write access.
    """

    exists: bool
    grantable: bool
    problem: str | None = None
    reason: str | None = None

    def list_row(self, table_id: str) -> dict[str, Any]:
        return {
            "destination": table_id,
            "exists": self.exists,
            "grantable": self.grantable,
            "problem": self.problem,
        }


def _detail_or_none(
    read: Callable[..., Any], resource_id: str, branch_id: int | None
) -> dict[str, Any] | None:
    """The detail ``read`` returns, or ``None`` on NOT_FOUND; any other error is raised."""
    try:
        return _as_dict(read(resource_id, branch_id=branch_id))
    except KeboolaApiError as exc:
        if exc.error_code != ErrorCode.NOT_FOUND:
            raise
        return None


def probe_writable_table(
    storage_client: Any, table_id: str, branch_id: int | None, buckets: BucketCache
) -> TableProbe:
    """Read the bucket (cached in ``buckets``) and the table of a writable table."""
    bucket_id = bucket_id_of(table_id)
    if bucket_id not in buckets:
        buckets[bucket_id] = _detail_or_none(storage_client.get_bucket_detail, bucket_id, branch_id)
    bucket = buckets[bucket_id]
    if bucket is None:
        return TableProbe(
            exists=False,
            grantable=False,
            problem="bucket does not exist",
            reason=f"bucket {bucket_id} does not exist.",
        )
    table = _detail_or_none(storage_client.get_table_detail, table_id, branch_id)
    bucket_problem = grantability_problem(bucket)
    if bucket_problem:
        return TableProbe(
            exists=table is not None,
            grantable=False,
            problem=bucket_problem,
            reason=(
                f"{bucket_id} is a {bucket_problem}, and the platform cannot grant write "
                "access to it (the whole deploy would fail)."
            ),
        )
    if table is None:
        return TableProbe(
            exists=False,
            grantable=True,
            problem="table does not exist",
            reason=(
                "the table does not exist, and the platform never creates it. "
                "Create it first (kbagent storage create-table)."
            ),
        )
    table_problem = alias_problem(table)
    if table_problem:
        return TableProbe(
            exists=True,
            grantable=False,
            problem=table_problem,
            reason=(
                f"the {table_problem}, and an alias is read-only, so the platform cannot grant "
                "write access to it (the whole deploy would fail). Use a real table instead."
            ),
        )
    return TableProbe(exists=True, grantable=True)


def is_governed(body: dict[str, Any]) -> bool:
    workspace = _as_dict(_as_dict(body.get("runtime")).get("workspace"))
    return any(
        isinstance(workspace.get(key), list) and workspace.get(key)
        for key in ("rlsPolicies", "clsPolicies")
    )


def hint_branch(branch_id: int | None) -> int:
    """The ``--branch`` of a follow-up command: 0 names production.

    ``config update`` applies the active branch when ``--branch`` is left out, so
    production is always named explicitly.
    """
    return 0 if branch_id is None else branch_id


def _deploy_hint(alias: str, app_id: str, branch_id: int | None) -> str:
    """``data-app deploy`` of the latest config version in the app's branch."""
    return deploy_command(alias, app_id, None, hint_branch(branch_id))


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
            f"--config-id {config_id} --branch {hint_branch(branch_id)} --merge "
            "--set 'runtime.workspace.enabled=true'"
        )
        warnings.append(
            {
                "code": WORKSPACE_DISABLED_CODE,
                "message": (
                    "Storage access is off (runtime.workspace.enabled is not true), so the app "
                    "gets no workspace and its writable tables are never written."
                ),
                "hint": f"{enable} then {_deploy_hint(alias, app_id, branch_id)}",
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


def _configuration_dict(raw: Any, app_id: str, config_id: str) -> dict[str, Any]:
    """The Storage ``configuration`` as a dict; raises when it cannot be read (never ``{}``)."""
    if raw is None or raw == []:
        return {}
    if isinstance(raw, str):
        with contextlib.suppress(ValueError):
            raw = json.loads(raw)
    if isinstance(raw, dict):
        return raw
    raise KeboolaApiError(
        message=(
            f"Could not read the configuration of data app {app_id} "
            f"(config {config_id}): it is not a JSON object. Nothing was written."
        ),
        status_code=500,
        error_code=ErrorCode.API_ERROR,
        retryable=False,
    )


@dataclass(frozen=True)
class AppConfig:
    """The Storage config of a data app: its id, its version, a mutable body copy and its branch.

    ``branch_id`` is the app's own branch, ``None`` for production.
    """

    config_id: str
    version: str
    body: dict[str, Any]
    branch_id: int | None = None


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
        app: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Resolve ``configId`` from the Data Science app and load the Storage config.

        Returns ``(config_id, storage_envelope, body)`` where ``body`` is a
        deep-copy of ``storage_envelope.configuration`` so callers can
        mutate it freely. Mirrors the pattern of ``deploy_data_app``.
        ``app``: the app record when the caller has read it already.

        ``configuration`` may come back as a JSON string; it is decoded. A
        missing / null / ``[]`` (PHP empty object) configuration is ``{}``.
        Anything else raises ``API_ERROR``: callers PUT ``body`` back whole,
        so treating an unreadable configuration as ``{}`` would wipe it.
        """
        if app is None:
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
        configuration = _configuration_dict(envelope.get("configuration"), app_id, config_id)
        # Deep-copy so caller mutations don't reach the cached upstream.
        body = json.loads(json.dumps(configuration))
        return config_id, envelope, body

    def _load_app_config(
        self,
        alias: str,
        ds_client: DataScienceClient,
        storage_client: Any,
        app_id: str,
        requested_branch: int | None,
    ) -> AppConfig:
        """The config in the app's own branch; a ``requested_branch`` that is another is refused."""
        app = ds_client.get_app(app_id)
        app_branch = app_branch_id(app)
        refuse_other_branch(storage_client, app_id, app_branch, requested_branch, OWN_BRANCH_RULE)
        branch_id = record_app_branch(
            self._config_store, alias, storage_client, app_branch, requested_branch
        )
        config_id, envelope, body = self._load_data_app_storage_config(
            ds_client=ds_client,
            storage_client=storage_client,
            app_id=app_id,
            branch_id=branch_id,
            app=app,
        )
        return AppConfig(config_id, str(envelope.get("version", "") or ""), body, branch_id)

    @staticmethod
    def _check_writable_tables(
        storage_client: Any, table_ids: list[str], branch_id: int | None
    ) -> None:
        """D1: refuse a missing or not grantable bucket, and a missing or alias table."""
        buckets: BucketCache = {}
        for table_id in table_ids:
            probe = probe_writable_table(storage_client, table_id, branch_id, buckets)
            if probe.problem:
                raise _validation_error(f"Cannot add writable table {table_id}: {probe.reason}")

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
            config = self._load_app_config(alias, ds_client, storage_client, str(app_id), branch_id)
            destinations = writable_destinations(config.body)
            buckets: BucketCache = {}
            entries = [
                probe_writable_table(storage_client, dest, config.branch_id, buckets).list_row(dest)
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
            "warnings": app_warnings(
                config.body, alias, str(app_id), config.config_id, config.branch_id
            ),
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
            config = self._load_app_config(alias, ds_client, storage_client, app_id, branch_id)
            if action == "add":
                plan = plan_add(config.body, table_ids)
                new_ids = [t["destination"] for t in plan.tables if t["status"] == STATUS_ADDED]
                self._check_writable_tables(storage_client, new_ids, config.branch_id)
            else:
                plan = plan_remove(config.body, table_ids)
            warnings = plan.warnings + (
                app_warnings(config.body, alias, app_id, config.config_id, config.branch_id)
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
                changed = [
                    t["destination"]
                    for t in plan.tables
                    if t["status"] in (STATUS_ADDED, STATUS_REMOVED)
                ]
                version_after = _update_if_unchanged(
                    storage_client,
                    config,
                    plan.body,
                    f"{verb} writable table(s) via kbagent data-app "
                    f"writable-tables-{action}: {', '.join(changed)}",
                )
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
            result["next_step"] = _deploy_hint(alias, app_id, config.branch_id)
        return result


def _update_if_unchanged(
    storage_client: Any, config: AppConfig, body: dict[str, Any], change_description: str
) -> str:
    """PUT the full body only while the config is at the version read; return the new version.

    Without the precondition an edit made after the read (the UI, ``secrets-set``,
    a parallel add) would be silently reverted. A 412 can also answer a transport
    retry of a PUT that landed, so the config is read back: when it holds exactly
    ``body``, the write is done.
    """

    def conflict(exc: KeboolaApiError) -> KeboolaApiError:
        return KeboolaApiError(
            message=(
                f"Configuration {config.config_id} of the data app changed in Keboola after "
                f"this command read it at version {config.version}, so nothing was written. "
                "Run the command again: it reads the configuration again."
            ),
            status_code=exc.status_code,
            error_code=ErrorCode.CONFIG_CHANGED,
            retryable=True,
        )

    answer = put_if_unchanged(
        storage_client,
        component_id=DATA_APP_COMPONENT_ID,
        config_id=config.config_id,
        branch_id=config.branch_id,
        expected_version=int(config.version) if config.version.isdigit() else None,
        sent=SentUpdate(configuration=body),
        change_description=change_description,
        conflict_error=conflict,
    )
    return str(answer.response.get("version", "") or "")


def _summary(action: str, plan: TablesPlan) -> str:
    done = STATUS_ADDED if action == "add" else STATUS_REMOVED
    count = sum(1 for t in plan.tables if t["status"] == done)
    conflicts = [t["destination"] for t in plan.tables if t["status"] == STATUS_CONFLICT]
    if not count and conflicts:
        return (
            "No change: not added because already mapped in storage.output.tables with "
            f"another unload strategy: {', '.join(conflicts)} (see the {ALREADY_MAPPED_CODE} "
            "warning)."
        )
    if not count:
        return "No change: the writable tables already match."
    return f"{count} writable table(s) {done}. The running app keeps the old grants until you redeploy."
