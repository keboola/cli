"""Conditional flow (keboola.flow) lifecycle service.

Provides CRUD for keboola.flow (Conditional Flow) configurations, plus
schedule bind/unbind via keboola.scheduler component configs.

keboola.orchestrator support was dropped in 0.57.0; this service targets the
single component keboola.flow. Legacy orchestrator configs are still counted
(not listed) so the CLI can warn users why a flow "disappeared".

Flows are semantic sugar over the Storage API config layer -- no separate
HTTP client is needed.  Schedules are stored as keboola.scheduler configs
whose ``target`` points at the flow, and are additionally registered with
the Scheduler Service (via ``SchedulerClient``) -- the Storage config alone
does not make the cron trigger fire.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources as importlib_resources
from typing import Any

from ..ai_client import AiServiceClient
from ..config_store import ConfigStore
from ..constants import DEFAULT_JOB_RUN_TIMEOUT
from ..effective_branch import resolve_branch
from ..errors import ErrorCode, KeboolaApiError
from ..models import ComponentDetail, ProjectConfig
from ..scheduler_client import SchedulerClient
from ._config_sink import SinkChoice, choose_sink, close_sink
from ._flow_data_app_tasks import normalize_flow_config
from .base import (
    BaseService,
    ClientFactory,
    make_session_aware_client_factory,
    project_error_entry,
)
from .flow_run_selection import (
    FlowRunError,
    FlowRunSelection,
    FlowWarning,
    check_selector_values,
    select_flow_tasks,
    selection_warnings,
    summarize_task_results,
    task_failure_warning,
)
from .flow_validation import find_unreachable_phases, validate_conditional_flow

logger = logging.getLogger(__name__)

FLOW_COMPONENT_ID = "keboola.flow"
LEGACY_FLOW_COMPONENT_ID = "keboola.orchestrator"
SCHEDULER_COMPONENT_ID = "keboola.scheduler"

# ---------------------------------------------------------------------------
# Bundled resources: flow examples + JSON Schemas (issue #397)
# ---------------------------------------------------------------------------

_FLOW_RESOURCES_PACKAGE = "keboola_agent_cli.resources.flow"

_FLOW_EXAMPLE_FILES: dict[str, str] = {
    FLOW_COMPONENT_ID: "conditional_flow_examples.jsonl",
    LEGACY_FLOW_COMPONENT_ID: "legacy_flow_examples.jsonl",
}

_BUNDLED_FLOW_SCHEMA_FILES: dict[str, str] = {
    FLOW_COMPONENT_ID: "conditional-flow-schema.json",
    LEGACY_FLOW_COMPONENT_ID: "flow-schema.json",
}


def _read_flow_resource(filename: str) -> str:
    """Read a bundled flow resource file (works from wheel, sdist, or checkout)."""
    return (
        importlib_resources.files(_FLOW_RESOURCES_PACKAGE)
        .joinpath(filename)
        .read_text(encoding="utf-8")
    )


def _known_flow_component_ids() -> str:
    """Human-readable list of component ids with bundled resources."""
    return ", ".join(sorted(_FLOW_EXAMPLE_FILES))


def get_flow_examples(component_id: str = FLOW_COMPONENT_ID) -> list[dict[str, Any]]:
    """Return the bundled example flow configurations for ``component_id``.

    Examples are vendored verbatim from keboola-mcp-server (JSONL, one flow
    configuration object per line). Supported ids: ``keboola.flow``
    (conditional) and ``keboola.orchestrator`` (legacy, informational only --
    kbagent cannot create or edit orchestrator flows since 0.57.0).

    Purely offline -- no project, token, or network access involved.

    :raises ValueError: if ``component_id`` has no bundled examples.
    """
    filename = _FLOW_EXAMPLE_FILES.get(component_id)
    if filename is None:
        raise ValueError(
            f"No bundled flow examples for component '{component_id}' "
            f"(expected one of: {_known_flow_component_ids()})"
        )
    examples: list[dict[str, Any]] = []
    for line in _read_flow_resource(filename).splitlines():
        stripped = line.strip()
        if stripped:
            examples.append(json.loads(stripped))
    return examples


def get_bundled_flow_schema(component_id: str = FLOW_COMPONENT_ID) -> dict[str, Any]:
    """Return the bundled JSON Schema for ``component_id`` flow configurations.

    ``keboola.flow`` -> snapshot of the live conditional-flow schema (the same
    document ``fetch_flow_schema`` retrieves from the stack; the bundled copy
    is the offline fallback). ``keboola.orchestrator`` -> the frozen legacy
    schema vendored from keboola-mcp-server.

    :raises ValueError: if ``component_id`` has no bundled schema.
    """
    filename = _BUNDLED_FLOW_SCHEMA_FILES.get(component_id)
    if filename is None:
        raise ValueError(
            f"No bundled flow schema for component '{component_id}' "
            f"(expected one of: {_known_flow_component_ids()})"
        )
    schema: dict[str, Any] = json.loads(_read_flow_resource(filename))
    return schema


AiClientFactory = Callable[[str, str], AiServiceClient]
SchedulerClientFactory = Callable[[str, str], SchedulerClient]


@dataclass(frozen=True)
class FlowSchemaFetch:
    """Outcome of fetching the live keboola.flow JSON Schema from the stack.

    ``schema`` holds the JSON Schema dict on success and is ``None`` when it
    could not be obtained; ``reason`` explains the failure (``None`` on
    success). A ``None`` schema must NOT block a write -- callers degrade to
    semantic-only validation and surface ``reason`` as a warning.

    ``error`` holds the API error when the request itself failed (network,
    auth, HTTP status). A caller that reports the failure as an error keeps
    its code, exit code and ``retryable`` instead of calling it NOT_FOUND.
    """

    schema: dict[str, Any] | None
    reason: str | None
    error: KeboolaApiError | None = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


@dataclass
class FlowRunOutcome:
    """The result of ``flow run``: the payload, its warnings, and the failed selected tasks.

    The CLI adds ``warnings`` to the envelope (or stderr), REST to the
    ``Kbagent-Warnings`` header. ``failed_task_ids`` non-empty means exit 1
    with the payload (D12); ``selected_count`` is the M of ``Failed: N of M``.
    """

    payload: dict[str, Any]
    warnings: list[FlowWarning]
    failed_task_ids: list[str]
    selected_count: int
    waited: bool


def _invalid_argument(message: str) -> KeboolaApiError:
    return KeboolaApiError(message=message, status_code=0, error_code=ErrorCode.INVALID_ARGUMENT)


def _check_run_options(variable_values_id: str | None, no_variables: bool, timeout: float) -> None:
    """The option checks of ``flow run`` that need no API call (D10, D11)."""
    if variable_values_id is not None and not variable_values_id.strip():
        raise _invalid_argument(
            "--variable-values-id cannot be empty or whitespace. Pass a row id, or omit "
            "the flag to auto-resolve the default row."
        )
    if variable_values_id is not None and no_variables:
        raise _invalid_argument(
            "--variable-values-id and --no-variables are mutually exclusive. Pass "
            "--variable-values-id to bind a specific values row, or --no-variables to skip "
            "resolution, but not both."
        )
    if not math.isfinite(timeout) or timeout <= 0:
        raise _invalid_argument(f"--timeout must be a finite number above 0, got {timeout}.")


def _parse_configuration(raw: Any) -> dict[str, Any]:
    """Return a parsed configuration dict regardless of whether raw is str or dict."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw or {}


def _schedules_targeting_flow(
    all_sched: list[dict[str, Any]], config_id: str
) -> list[dict[str, Any]]:
    """Filter keboola.scheduler configs whose target is this keboola.flow config."""
    matching: list[dict[str, Any]] = []
    for sched in all_sched:
        body = _parse_configuration(sched.get("configuration"))
        target = body.get("target") or {}
        if target.get("componentId") == FLOW_COMPONENT_ID and str(
            target.get("configurationId", "")
        ) == str(config_id):
            matching.append(sched)
    return matching


def _refuse_untracked_production_schedules(client: Any, config_id: str) -> None:
    """Refuse a new local schedule when production already schedules the flow (#1065).

    The tree does not track that schedule (its Drift PR is open, or the tree
    was not pulled since), so a new local one would become a second schedule
    after the merge. Reads production once.
    """
    try:
        remote = client.list_component_configs(SCHEDULER_COMPONENT_ID, branch_id=None)
    except KeboolaApiError as exc:
        if exc.error_code == ErrorCode.NOT_FOUND:
            return
        raise
    ids = [str(s.get("id", "")) for s in _schedules_targeting_flow(remote, config_id)]
    if ids:
        raise KeboolaApiError(
            message=(
                f"Production already has schedule(s) {', '.join(ids)} for flow {config_id}, "
                "and the PR-mode tree does not track them, so a new one would be a second "
                "schedule after the merge. Merge the open Drift PR that brings them, or run "
                "'kbagent sync pull' on the base branch, then run this command again."
            ),
            status_code=409,
            error_code=ErrorCode.CHANGE_REFUSED,
            details={"flow_id": config_id, "schedule_ids": ids},
        )


def _triggers_targeting_config(
    raw_triggers: list[dict[str, Any]], config_id: str
) -> list[dict[str, Any]]:
    """Keep only the triggers that really target ``config_id``.

    The Storage API is *sent* ``?configurationId=`` and does apply it
    (``TriggerRepository::findAllByFilter``, exact match) -- but this codebase
    has been burned by an accepted-then-ignored query filter before (the
    Notification Service and ``?event=``, issue #600), so the result is
    narrowed again here as defense in depth. It costs one pass over a list
    that is single-digit long in practice.

    Compared as strings: trigger ids are strings in the response but flow ids
    are numeric on some stacks.
    """
    return [
        trigger
        for trigger in raw_triggers
        if isinstance(trigger, dict) and str(trigger.get("configurationId", "")) == str(config_id)
    ]


def _collect_schedules_by_parent(
    client: Any, branch_id: int | None
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Fetch every keboola.scheduler config for a project and group by target.

    Returns a dict keyed by ``(parent_component_id, parent_config_id)`` so
    ``list_flows`` can look up schedules per flow with a single in-memory
    lookup. Used by the ``--with-schedules`` enrichment path.

    A missing scheduler component (404 NOT_FOUND) yields an empty map.
    """
    try:
        all_sched = client.list_component_configs(SCHEDULER_COMPONENT_ID, branch_id=branch_id)
    except KeboolaApiError as exc:
        if exc.error_code == ErrorCode.NOT_FOUND:
            return {}
        raise

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for sched in all_sched:
        body = _parse_configuration(sched.get("configuration"))
        target = body.get("target") or {}
        sched_info = body.get("schedule") or {}

        parent_key = (
            str(target.get("componentId", "")),
            str(target.get("configurationId", "")),
        )
        if not parent_key[0] or not parent_key[1]:
            continue

        state_raw = sched_info.get("state")
        if isinstance(state_raw, dict):
            enabled = bool(state_raw.get("enabled", False))
        else:
            enabled = str(state_raw).lower() == "enabled"

        grouped.setdefault(parent_key, []).append(
            {
                "schedule_id": str(sched.get("id", "")),
                "cron": str(sched_info.get("cronTab", "")),
                "timezone": str(sched_info.get("timezone", "UTC")),
                "enabled": enabled,
            }
        )
    return grouped


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class FlowService(BaseService):
    """Business logic for conditional flow (keboola.flow) CRUD.

    Schedules are stored as keboola.scheduler component configs AND
    registered with the Scheduler Service via ``scheduler_client_factory``
    -- writing the Storage config alone leaves the cron trigger dormant.

    The structural conditional-flow JSON Schema is fetched at runtime from the
    stack's component registry (AI Service ``configurationSchema`` for
    ``keboola.flow``) via ``ai_client_factory`` -- it is never bundled.
    """

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        ai_client_factory: AiClientFactory | None = None,
        scheduler_client_factory: SchedulerClientFactory | None = None,
    ) -> None:
        super().__init__(config_store, client_factory)
        self._ai_client_factory = ai_client_factory or make_session_aware_client_factory(
            config_store, AiServiceClient
        )
        self._scheduler_client_factory = (
            scheduler_client_factory
            or make_session_aware_client_factory(config_store, SchedulerClient)
        )

    # ── schema fetch ─────────────────────────────────────────────────

    def _fetch_flow_schema(self, project: ProjectConfig) -> FlowSchemaFetch:
        """Fetch the live keboola.flow JSON Schema from the AI Service.

        Returns a ``FlowSchemaFetch`` with ``schema`` set on success, or
        ``schema=None`` + a ``reason`` when the schema cannot be obtained
        (network error, KeboolaApiError, malformed or empty schema). A ``None``
        schema must NOT block a write -- the caller degrades to semantic-only
        validation and surfaces ``reason`` as a warning.
        """
        ai_client = self._ai_client_factory(project.stack_url, project.token)
        try:
            raw = ai_client.get_component_detail(FLOW_COMPONENT_ID)
        except KeboolaApiError as exc:
            return FlowSchemaFetch(schema=None, reason=exc.message, error=exc)
        except Exception as exc:
            # Intentionally broad: ANY schema-fetch failure must degrade to
            # semantic-only validation, never block the write. Narrowing to
            # OSError-style transport errors would miss httpx exceptions
            # (httpx.HTTPError does not subclass OSError) and re-raise them.
            return FlowSchemaFetch(schema=None, reason=str(exc))
        finally:
            ai_client.close()

        try:
            detail = ComponentDetail(**raw)
        except (TypeError, ValueError) as exc:
            return FlowSchemaFetch(
                schema=None, reason=f"component detail could not be parsed ({exc})"
            )

        schema = detail.configuration_schema
        if not schema:
            return FlowSchemaFetch(
                schema=None, reason="AI Service returned no configurationSchema for keboola.flow"
            )
        return FlowSchemaFetch(schema=schema, reason=None)

    def fetch_flow_schema(self, alias: str) -> FlowSchemaFetch:
        """Public schema fetch for a project alias (used by ``flow validate
        --project`` and ``flow schema --full --project``).

        Returns a ``FlowSchemaFetch`` (``schema`` set on success, or
        ``schema=None`` + ``reason`` on any failure) -- the caller decides how
        to surface the reason.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        return self._fetch_flow_schema(project)

    # ── list ────────────────────────────────────────────────────────

    def list_flows(
        self,
        aliases: list[str] | None = None,
        branch_id: int | None = None,
        with_schedules: bool = False,
    ) -> dict[str, Any]:
        """List conditional flows (keboola.flow) across projects.

        Only ``keboola.flow`` configs are returned. Legacy
        ``keboola.orchestrator`` configs are counted (not listed) and surfaced
        as ``legacy_orchestrator_count`` so the CLI can warn users why a flow
        "disappeared" (orchestrator support was dropped in 0.57.0).

        When ``with_schedules`` is True, each flow row is enriched with a
        ``schedules`` list pulled from the same project's
        ``keboola.scheduler`` configs. The enrichment costs **one** extra
        ``list_component_configs`` call per project (NOT per flow) -- the
        join happens in memory by (component_id, config_id) key.

        Args:
            aliases: Project aliases to query; None means every project.
            branch_id: Dev-branch override for single-project fan-out.
            with_schedules: When True, populate ``schedules`` on each row.

        Returns:
            Dict with keys:
                - "flows": list of keboola.flow dicts (project_alias,
                  component_id, config_id, name, description, is_disabled, and
                  ``schedules`` when ``with_schedules`` is True)
                - "errors": list of error dicts
                - "legacy_orchestrator_count": total legacy orchestrator
                  configs found across the queried projects (not listed)
        """
        projects = self.resolve_projects(aliases)

        def worker(alias: str, project: ProjectConfig) -> tuple[Any, ...]:
            effective_branch = resolve_branch(self._config_store, alias, branch_id)
            client = self._client_factory(project.stack_url, project.token)
            try:
                flows: list[dict[str, Any]] = []
                try:
                    configs = client.list_component_configs(
                        FLOW_COMPONENT_ID, branch_id=effective_branch
                    )
                except KeboolaApiError as exc:
                    if exc.error_code == ErrorCode.NOT_FOUND:
                        configs = []
                    else:
                        raise
                for cfg in configs:
                    flow_row: dict[str, Any] = {
                        "project_alias": alias,
                        "component_id": FLOW_COMPONENT_ID,
                        "config_id": str(cfg.get("id", "")),
                        "name": cfg.get("name", ""),
                        "description": cfg.get("description", ""),
                        "is_disabled": cfg.get("isDisabled", False),
                    }
                    if with_schedules:
                        flow_row["schedules"] = []
                    flows.append(flow_row)

                # Count (do not list) legacy orchestrator configs so the CLI can warn.
                try:
                    legacy = client.list_component_configs(
                        LEGACY_FLOW_COMPONENT_ID, branch_id=effective_branch
                    )
                    legacy_count = len(legacy)
                except KeboolaApiError as exc:
                    if exc.error_code == ErrorCode.NOT_FOUND:
                        legacy_count = 0
                    else:
                        raise

                # One extra list call per project, then a map-join in memory.
                if with_schedules and flows:
                    schedules_by_parent = _collect_schedules_by_parent(client, effective_branch)
                    for flow_row in flows:
                        key = (flow_row["component_id"], flow_row["config_id"])
                        flow_row["schedules"] = schedules_by_parent.get(key, [])

                return (alias, flows, legacy_count)
            except Exception as exc:
                return (alias, project_error_entry(alias, exc))
            finally:
                client.close()

        successes, errors = self._run_parallel(projects, worker)

        all_flows: list[dict[str, Any]] = []
        legacy_total = 0
        for _, flows, legacy_count in successes:
            all_flows.extend(flows)
            legacy_total += legacy_count
        all_flows.sort(key=lambda f: (f["project_alias"], f["name"].lower()))
        errors.sort(key=lambda e: e.get("project_alias", ""))

        return {
            "flows": all_flows,
            "errors": errors,
            "legacy_orchestrator_count": legacy_total,
        }

    # ── detail ──────────────────────────────────────────────────────

    def get_flow_detail(
        self,
        alias: str,
        config_id: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Return flow configuration detail including parsed phases and tasks.

        The result is the raw config detail enriched with ``phases``, ``tasks``,
        ``phase_count``, ``task_count``, ``component_id``, ``branch_id`` and
        ``project_alias``. Schedule info is NOT included -- schedules live in a
        separate scheduler config (see ``list_flows(with_schedules=True)``).

        Raises:
            ConfigError: If alias is not found.
            KeboolaApiError: On API failure.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        client = self._client_factory(project.stack_url, project.token)
        try:
            detail = client.get_config_detail(
                FLOW_COMPONENT_ID, config_id, branch_id=effective_branch
            )
        finally:
            client.close()

        body = _parse_configuration(detail.get("configuration"))
        phases = body.get("phases", [])
        tasks = body.get("tasks", [])

        detail["project_alias"] = alias
        detail["component_id"] = FLOW_COMPONENT_ID
        detail["branch_id"] = effective_branch
        detail["phases"] = phases
        detail["tasks"] = tasks
        detail["phase_count"] = len(phases)
        detail["task_count"] = len(tasks)
        return detail

    # ── create ──────────────────────────────────────────────────────

    def create_flow(
        self,
        alias: str,
        name: str,
        description: str = "",
        phases: list[dict[str, Any]] | None = None,
        tasks: list[dict[str, Any]] | None = None,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Create a new conditional-flow (keboola.flow) configuration.

        Args:
            alias: Project alias.
            name: Flow name.
            description: Optional description.
            phases: Phase definitions (validated against the CF schema).
            tasks: Task definitions (validated against the CF schema).
            branch_id: Dev branch override.

        Raises:
            KeboolaApiError: On API failure or definition validation error
                (error_code='INVALID_FLOW_DEFINITION').
        """
        # Neither given = an empty flow to fill later (the UI's "Create flow"
        # makes one too). Anything given is validated, so an empty list is
        # refused: "Flow definition has no phases".
        scaffold = phases is None and tasks is None
        phases = [] if phases is None else phases
        tasks = [] if tasks is None else tasks

        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        warnings: list[str] = []

        configuration: dict[str, Any] = {"phases": phases, "tasks": tasks}

        client = self._client_factory(project.stack_url, project.token)
        try:
            if not scaffold:
                configuration = normalize_flow_config(
                    FLOW_COMPONENT_ID, client, effective_branch, configuration, warnings
                )
                fetch = self._fetch_flow_schema(project)
                if fetch.schema is None:
                    warnings.append(f"structural schema validation skipped: {fetch.reason}")

                definition_errors = validate_conditional_flow(
                    phases, configuration["tasks"], fetch.schema
                )
                if definition_errors:
                    raise KeboolaApiError(
                        message="Flow definition is invalid: " + "; ".join(definition_errors),
                        status_code=400,
                        error_code=ErrorCode.INVALID_FLOW_DEFINITION,
                        retryable=False,
                    )
                warnings.extend(
                    f"Phase '{pid}' is unreachable from the entry phase"
                    for pid in find_unreachable_phases(phases)
                )

            result = client.create_config(
                component_id=FLOW_COMPONENT_ID,
                name=name,
                configuration=configuration,
                description=description,
                branch_id=effective_branch,
            )
        finally:
            client.close()

        result["project_alias"] = alias
        result["branch_id"] = effective_branch
        result["phase_count"] = len(phases)
        result["task_count"] = len(tasks)
        result["warnings"] = warnings
        return result

    # ── update ──────────────────────────────────────────────────────

    def update_flow(
        self,
        alias: str,
        config_id: str,
        name: str | None = None,
        description: str | None = None,
        phases: list[dict[str, Any]] | None = None,
        tasks: list[dict[str, Any]] | None = None,
        branch_id: int | None = None,
        direct_reason: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing conditional-flow (keboola.flow) configuration.

        When phases and/or tasks are provided, validation runs on the merged
        body (the unspecified side is fetched from the current config) so a
        half-config is never validated.

        In a PR-mode tree (#1065) the current config is read from, and the
        result written to, the local ``_config.yml`` of the open change;
        ``direct_reason`` (``--direct --reason``) writes to the API instead
        (:func:`._config_sink.choose_sink`).

        Raises:
            KeboolaApiError: On API failure or definition validation error
                (error_code='INVALID_FLOW_DEFINITION').
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        warnings: list[str] = []
        client = self._client_factory(project.stack_url, project.token)
        choice: SinkChoice | None = None
        try:
            choice = choose_sink(
                self, alias, client, effective_branch, command="flow update",
                direct_reason=direct_reason,
            )  # fmt: skip
            configuration: dict[str, Any] | None = None
            if phases is not None or tasks is not None:
                current = choice.sink.get_config_detail(
                    FLOW_COMPONENT_ID, config_id, branch_id=effective_branch
                )
                current_body = _parse_configuration(current.get("configuration"))
                merged_phases = phases if phases is not None else current_body.get("phases", [])
                if tasks is None:
                    merged_tasks = current_body.get("tasks", [])
                else:
                    normalized = normalize_flow_config(
                        FLOW_COMPONENT_ID, client, effective_branch, {"tasks": tasks}, warnings
                    )
                    merged_tasks = normalized["tasks"]

                fetch = self._fetch_flow_schema(project)
                if fetch.schema is None:
                    warnings.append(f"structural schema validation skipped: {fetch.reason}")

                definition_errors = validate_conditional_flow(
                    merged_phases, merged_tasks, fetch.schema
                )
                if definition_errors:
                    raise KeboolaApiError(
                        message="Flow definition is invalid: " + "; ".join(definition_errors),
                        status_code=400,
                        error_code=ErrorCode.INVALID_FLOW_DEFINITION,
                        retryable=False,
                    )

                warnings.extend(
                    f"Phase '{pid}' is unreachable from the entry phase"
                    for pid in find_unreachable_phases(merged_phases)
                )

                configuration = dict(current_body)
                configuration["phases"] = merged_phases
                configuration["tasks"] = merged_tasks

            result = choice.sink.update_config(
                component_id=FLOW_COMPONENT_ID,
                config_id=config_id,
                name=name,
                description=description,
                configuration=configuration,
                change_description="Updated via kbagent flow update",
                branch_id=effective_branch,
            )
        finally:
            close_sink(choice)
            client.close()

        choice.annotate(result)
        result["project_alias"] = alias
        result["branch_id"] = effective_branch
        result["warnings"] = warnings
        return result

    # ── delete ──────────────────────────────────────────────────────

    def delete_flow(
        self,
        alias: str,
        config_id: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Soft-delete a conditional-flow (keboola.flow) configuration into the trash.

        Uses the same locate-first delete as ``config delete``: a flow already
        in the trash is NOT deleted again (a second DELETE would purge it
        permanently) and the result has status ``already_in_trash``.

        Does NOT automatically remove associated keboola.scheduler configs.
        Use remove_flow_schedule() first if needed.
        """
        from . import _config_trash as trash

        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        client = self._client_factory(project.stack_url, project.token)
        try:
            return trash.execute_delete(
                client, alias, FLOW_COMPONENT_ID, config_id, effective_branch, dry_run=False
            )
        finally:
            client.close()

    # ── run ─────────────────────────────────────────────────────────

    def run_flow(
        self,
        alias: str,
        flow_id: str,
        task_ids: list[str] | None = None,
        from_phase_id: str | None = None,
        branch_id: int | None = None,
        variable_values_id: str | None = None,
        no_variables: bool = False,
        wait: bool = False,
        timeout: float = DEFAULT_JOB_RUN_TIMEOUT,
        dry_run: bool = False,
    ) -> FlowRunOutcome:
        """Run a whole flow or a selection of its tasks (``kbagent flow run``, #725).

        The branch is resolved once and that exact value goes to the flow read,
        the variable rows read and the Queue POST (0 stays production). The
        flow configuration is read ONCE: the task selection and the variable
        binding both come from that read (a concurrent edit before the Queue
        executes the job is still possible). A selection is sent as
        ``onlyFlowTaskIds``; no selector runs the whole flow with the same body
        as ``job run``. ``--dry-run`` reads the flow and creates nothing. A
        local wait timeout never kills the job (spec LR2).

        Raises:
            KeboolaApiError: ``INVALID_ARGUMENT`` for a bad selector or option
                (before any POST); API errors of the read, the POST and the wait.
            ConfigError: Unknown project alias.
        """
        from .job_service import JobService

        check_selector_values(task_ids, from_phase_id)
        _check_run_options(variable_values_id, no_variables, timeout)
        effective_branch = resolve_branch(self._config_store, alias, branch_id)
        project = self.resolve_projects([alias])[alias]

        client = self._client_factory(project.stack_url, project.token)
        try:
            detail = client.get_config_detail(
                FLOW_COMPONENT_ID, flow_id, branch_id=effective_branch
            )
            configuration = _parse_configuration(detail.get("configuration"))
            selection = select_flow_tasks(configuration, task_ids, from_phase_id)
            warnings = selection_warnings(selection)
            if dry_run:
                payload = {
                    "dry_run": True,
                    "project_alias": alias,
                    "flow_id": flow_id,
                    "branch_id": effective_branch,
                    "partial": selection.partial,
                    "selection": selection.to_dict(),
                    "tasks": selection.tasks,
                }
                return FlowRunOutcome(payload, warnings, [], len(selection.task_ids), False)
            values_id = variable_values_id.strip() if variable_values_id else None
            if values_id is None and not no_variables:
                try:
                    values_id = JobService.resolve_variable_values_from_configuration(
                        client, configuration, branch_id=effective_branch
                    )
                except KeboolaApiError as exc:
                    raise FlowRunError(exc, warnings) from exc
        finally:
            client.close()

        # The variables are resolved above from the same read: `no_variables`
        # tells run_job not to read the configuration again (R3).
        try:
            job = JobService(self._config_store, self._client_factory).run_job(
                alias=alias,
                component_id=FLOW_COMPONENT_ID,
                config_id=flow_id,
                wait=wait,
                timeout=timeout,
                # Production goes as an explicit 0: run_job resolves a None again,
                # and a `branch use` in another terminal since our read would then
                # send the job to a branch the selection was not read from.
                branch_id=0 if effective_branch is None else effective_branch,
                variable_values_id=values_id,
                no_variables=values_id is None,
                only_flow_task_ids=selection.task_ids if selection.partial else None,
                kill_on_timeout=False,
                check_flow=False,
            )
        except KeboolaApiError as exc:
            # F1: the selection warnings stay on the error envelope / REST body.
            raise self._flow_run_error(exc, warnings, selection, project) from exc
        job["flow_id"] = flow_id
        job["partial"] = selection.partial
        job["selection"] = selection.to_dict()
        failed: list[str] = []
        if wait and selection.partial:
            results = summarize_task_results(job, selection)
            job["task_results"] = results.task_results
            job["failed_task_ids"] = results.failed_task_ids
            failed = results.failed_task_ids
            if failed:
                warnings.append(task_failure_warning(results))
        return FlowRunOutcome(job, warnings, failed, len(selection.task_ids), wait)

    def _flow_run_error(
        self,
        exc: KeboolaApiError,
        warnings: list[FlowWarning],
        selection: FlowRunSelection,
        project: ProjectConfig,
    ) -> FlowRunError:
        """Wrap a run error with its warnings; a failed partial job also gets its task results.

        A partial run whose flow job ended in ``error`` (``QUEUE_JOB_FAILED``,
        typically its last phase failed) carries ``task_results`` and
        ``failed_task_ids`` in ``details``, plus a ``SELECTED_TASK_FAILED``
        warning (F2). They come from the job ``run_job`` already read
        (:class:`QueueJobFailedError`); only when that read failed is the job
        read once more. Best effort: any read, decoding or shape problem
        leaves the original error, its details and the warnings unchanged.
        """
        from .job_service import QueueJobFailedError

        job_id = exc.details.get("job_id") if isinstance(exc.details, dict) else None
        if not selection.partial or exc.error_code != ErrorCode.QUEUE_JOB_FAILED or not job_id:
            return FlowRunError(exc, warnings)
        try:
            job = exc.failed_job if isinstance(exc, QueueJobFailedError) else None
            if job is None:
                client = self._client_factory(project.stack_url, project.token)
                try:
                    job = client.get_job_detail(str(job_id))
                finally:
                    client.close()
            if not isinstance(job, dict):
                raise TypeError(f"job detail is {type(job).__name__}, not an object")
            results = summarize_task_results(job, selection)
        except (KeboolaApiError, OSError, ValueError, TypeError, AttributeError, KeyError) as err:
            logger.debug("flow run: no task results for failed job %s: %s", job_id, err)
            return FlowRunError(exc, warnings)
        details = {
            **exc.details,
            "task_results": results.task_results,
            "failed_task_ids": results.failed_task_ids,
        }
        found = list(warnings)
        if results.failed_task_ids:
            found.append(task_failure_warning(results))
        return FlowRunError(exc, found, details=details)

    # ── schedule ────────────────────────────────────────────────────

    def list_flow_schedules(
        self,
        alias: str,
        config_id: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """List keboola.scheduler configs that target this flow.

        Fetches all keboola.scheduler configs and filters by
        target.componentId == keboola.flow + target.configurationId.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        client = self._client_factory(project.stack_url, project.token)
        try:
            try:
                all_sched = client.list_component_configs(
                    SCHEDULER_COMPONENT_ID, branch_id=effective_branch
                )
            except KeboolaApiError as exc:
                if exc.error_code == ErrorCode.NOT_FOUND:
                    all_sched = []
                else:
                    raise
        finally:
            client.close()

        schedules: list[dict[str, Any]] = []
        for sched in _schedules_targeting_flow(all_sched, config_id):
            sched_info = _parse_configuration(sched.get("configuration")).get("schedule") or {}
            schedules.append(
                {
                    "schedule_id": str(sched.get("id", "")),
                    "name": sched.get("name", ""),
                    "cron_tab": sched_info.get("cronTab", ""),
                    "timezone": sched_info.get("timezone", "UTC"),
                    "state": sched_info.get("state", "disabled"),
                }
            )

        return {
            "project_alias": alias,
            "component_id": FLOW_COMPONENT_ID,
            "config_id": config_id,
            "schedules": schedules,
        }

    def get_flow_triggers(
        self,
        alias: str,
        config_id: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Report every trigger kbagent can see for one flow -- and say what it cannot.

        A flow is started automatically by at least three mechanisms, and
        ``schedule list`` only ever saw one of them (issue #714):

        * **cron schedules** -- ``keboola.scheduler`` configs; covered here.
        * **table triggers** -- a separate Storage API resource, not a
          component config at all; covered here, and previously invisible to
          every kbagent command.
        * **cross-project triggers** -- a trigger-queue app config living in a
          DIFFERENT project; **not** covered. Detecting them means scanning
          every connected project and resolving each candidate's parameters
          back to this project + flow, which is not implemented.

        That third bullet is why the result carries
        ``cross_project_triggers_checked: False`` rather than an empty list. A
        flow with no cron schedule and no table trigger is "no trigger *that
        kbagent checked*", never "no trigger" -- reporting the latter is the
        exact false negative this method exists to prevent.

        Table triggers are **production-only**: the Storage route has no
        branch-scoped variant, so ``branch_id`` narrows the cron-schedule half
        only and ``table_triggers_branch_scoped`` is always ``False``.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        schedules = self.list_flow_schedules(alias, config_id, branch_id=branch_id)["schedules"]

        client = self._client_factory(project.stack_url, project.token)
        try:
            raw_triggers = client.list_triggers(configuration_id=str(config_id))
        except KeboolaApiError as exc:
            if exc.error_code == ErrorCode.NOT_FOUND:
                raw_triggers = []
            else:
                raise
        finally:
            client.close()

        table_triggers = [
            {
                "trigger_id": str(trigger.get("id", "")),
                "component_id": trigger.get("component", ""),
                "tables": [
                    t.get("tableId", "")
                    for t in (trigger.get("tables") or [])
                    if isinstance(t, dict)
                ],
                "cool_down_period_minutes": trigger.get("coolDownPeriodMinutes"),
                "last_run": trigger.get("lastRun"),
                "run_with_token_id": trigger.get("runWithTokenId"),
            }
            for trigger in _triggers_targeting_config(raw_triggers, config_id)
        ]

        return {
            "project_alias": alias,
            "component_id": FLOW_COMPONENT_ID,
            "config_id": config_id,
            "branch_id": effective_branch,
            "cron_schedules": schedules,
            "table_triggers": table_triggers,
            # Deliberately not an empty list: an empty list reads as "checked,
            # found none", which is the false negative #714 is about.
            "cross_project_triggers_checked": False,
            "table_triggers_branch_scoped": False,
        }

    def set_flow_schedule(
        self,
        alias: str,
        config_id: str,
        cron_tab: str,
        timezone: str = "UTC",
        enabled: bool = True,
        schedule_name: str | None = None,
        branch_id: int | None = None,
        direct_reason: str | None = None,
    ) -> dict[str, Any]:
        """Upsert a keboola.scheduler config that targets this flow.

        If a schedule already exists for this flow it is updated in-place
        (idempotent). If none exists a new one is created. This prevents
        duplicate schedules when called repeatedly.

        The schedule is stored as a keboola.scheduler configuration whose
        ``target`` points at the keboola.flow component + config, then
        registered with the Scheduler Service so the cron trigger actually
        fires. An activation failure (e.g. token without the activation
        privilege) is non-fatal: the config stays written and the failure is
        reported via ``warnings`` + ``activated: False`` in the result.

        Args:
            alias: Project alias.
            config_id: Flow configuration ID.
            cron_tab: Cron expression (e.g. '0 6 * * *').
            timezone: IANA timezone (default 'UTC').
            enabled: Whether the schedule is active.
            schedule_name: Optional scheduler config name.
            branch_id: Dev branch override.
            direct_reason: ``--direct --reason`` in a PR-mode tree (#1065).

        In a PR-mode tree the schedule is written to the local tree of the
        open change (a new one as a folder without an id, which ``sync push``
        creates) and nothing is activated: ``sync push`` does that.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        client = self._client_factory(project.stack_url, project.token)
        choice: SinkChoice | None = None
        try:
            choice = choose_sink(
                self, alias, client, effective_branch, command="flow schedule",
                direct_reason=direct_reason,
            )  # fmt: skip
            sink = choice.sink
            if choice.local is not None:
                # PR mode: the flow must be in the tree (NOT_FOUND names
                # the open Drift PR / `sync pull`); never scaffold from a
                # remote-only flow.
                detail = sink.get_config_detail(FLOW_COMPONENT_ID, config_id)
                schedule_name = schedule_name or f"{detail.get('name', config_id)} (Schedule)"
            elif not schedule_name:
                try:
                    detail = sink.get_config_detail(
                        FLOW_COMPONENT_ID, config_id, branch_id=effective_branch
                    )
                    schedule_name = f"{detail.get('name', config_id)} (Schedule)"
                except KeboolaApiError:
                    schedule_name = f"{config_id} (Schedule)"

            configuration = {
                "schedule": {
                    "cronTab": cron_tab,
                    "timezone": timezone,
                    "state": "enabled" if enabled else "disabled",
                },
                "target": {
                    "mode": "run",
                    "componentId": FLOW_COMPONENT_ID,
                    "configurationId": config_id,
                },
            }

            # Upsert: update existing schedule if one exists
            try:
                existing = sink.list_component_configs(
                    SCHEDULER_COMPONENT_ID, branch_id=effective_branch
                )
            except KeboolaApiError as exc:
                if exc.error_code == ErrorCode.NOT_FOUND:
                    existing = []
                else:
                    raise

            matching = _schedules_targeting_flow(existing, config_id)
            existing_id = str(matching[0].get("id", "")) if matching else None
            if choice.local is not None and not matching:
                _refuse_untracked_production_schedules(client, config_id)

            if existing_id:
                result = sink.update_config(
                    component_id=SCHEDULER_COMPONENT_ID,
                    config_id=existing_id,
                    name=schedule_name,
                    configuration=configuration,
                    branch_id=effective_branch,
                )
                status = "updated"
            else:
                result = sink.create_config(
                    component_id=SCHEDULER_COMPONENT_ID,
                    name=schedule_name,
                    configuration=configuration,
                    branch_id=effective_branch,
                )
                status = "created"
        finally:
            close_sink(choice)
            client.close()

        schedule_id = str(result.get("id", existing_id or ""))
        summary = {
            "status": status,
            "project_alias": alias,
            "schedule_id": schedule_id,
            "schedule_name": schedule_name,
            "component_id": FLOW_COMPONENT_ID,
            "config_id": config_id,
            "cron_tab": cron_tab,
            "timezone": timezone,
            "state": "enabled" if enabled else "disabled",
            "branch_id": effective_branch,
        }
        if choice.local is not None:
            # Not in Keboola yet: `sync push` creates and activates it.
            return choice.annotate({**summary, "activated": False, "warnings": []})

        # The service re-reads the config on activation and applies its state:
        # a disabled schedule stays registered but paused (nextRunAt null).
        warnings: list[str] = []
        activated = False
        with self._scheduler_client_factory(project.stack_url, project.token) as scheduler:
            try:
                scheduler.activate_schedule(schedule_id)
                activated = True
            except KeboolaApiError as exc:
                logger.warning("Scheduler Service activation failed: %s", exc.message)
                warnings.append(
                    f"Schedule config {schedule_id} was {status} but could not be "
                    f"activated on the Scheduler Service: {exc.message}. The service "
                    "may not reflect the updated configuration until activation "
                    "succeeds -- re-run this command with a token that can manage "
                    "schedules."
                )
            except Exception as exc:
                # Intentionally broad, mirroring _fetch_flow_schema: activation is
                # documented as non-fatal, so ANY failure here (e.g. a malformed
                # 2xx response raising json.JSONDecodeError in activate_schedule)
                # must degrade to a warning, never crash a command that already
                # wrote the Storage config successfully.
                logger.warning("Scheduler Service activation failed unexpectedly: %s", exc)
                warnings.append(
                    f"Schedule config {schedule_id} was {status} but could not be "
                    f"activated on the Scheduler Service: {exc}. The service "
                    "may not reflect the updated configuration until activation "
                    "succeeds -- re-run this command with a token that can manage "
                    "schedules."
                )

        return choice.annotate({**summary, "activated": activated, "warnings": warnings})

    def remove_flow_schedule(
        self,
        alias: str,
        config_id: str,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Delete all keboola.scheduler configs that target this flow.

        Each schedule is first deregistered from the Scheduler Service (so
        the cron trigger stops firing), then its Storage config is deleted.
        A missing service-side registration is ignored; other deregistration
        failures are reported via ``warnings`` and do not block the Storage
        config deletion. A schedule whose config could not be deleted is
        listed in ``errors`` (``{schedule_id, error}``); when no schedule
        could be deleted, the call raises ``SCHEDULE_DELETE_FAILED`` instead.

        Idempotent: if no schedules exist, returns deleted_count=0.
        """
        projects = self.resolve_projects([alias])
        project = projects[alias]
        effective_branch = resolve_branch(self._config_store, alias, branch_id)

        client = self._client_factory(project.stack_url, project.token)
        try:
            try:
                all_sched = client.list_component_configs(
                    SCHEDULER_COMPONENT_ID, branch_id=effective_branch
                )
            except KeboolaApiError as exc:
                if exc.error_code == ErrorCode.NOT_FOUND:
                    all_sched = []
                else:
                    raise

            deleted: list[str] = []
            errors: list[dict[str, str]] = []
            warnings: list[str] = []
            matching = _schedules_targeting_flow(all_sched, config_id)
            if matching:
                with self._scheduler_client_factory(project.stack_url, project.token) as scheduler:
                    for sched in matching:
                        sched_id = str(sched.get("id", ""))
                        try:
                            scheduler.remove_schedule(sched_id)
                        except KeboolaApiError as exc:
                            if exc.error_code != ErrorCode.NOT_FOUND:
                                logger.warning(
                                    "Scheduler Service deregistration failed: %s", exc.message
                                )
                                warnings.append(
                                    f"Schedule {sched_id} could not be deregistered from "
                                    f"the Scheduler Service: {exc.message}"
                                )
                        try:
                            client.delete_config(
                                SCHEDULER_COMPONENT_ID, sched_id, branch_id=effective_branch
                            )
                            deleted.append(sched_id)
                        except KeboolaApiError as exc:
                            errors.append({"schedule_id": sched_id, "error": exc.message})
        finally:
            client.close()

        if errors and not deleted:
            failures = "; ".join(f"{e['schedule_id']}: {e['error']}" for e in errors)
            raise KeboolaApiError(
                message=f"Failed to delete schedules: {failures}",
                status_code=0,
                error_code=ErrorCode.SCHEDULE_DELETE_FAILED,
                retryable=False,
            )

        return {
            "status": "removed",
            "project_alias": alias,
            "component_id": FLOW_COMPONENT_ID,
            "config_id": config_id,
            "deleted_schedule_ids": deleted,
            "deleted_count": len(deleted),
            # Schedules whose config delete failed while others were deleted (#745).
            "errors": errors,
            "branch_id": effective_branch,
            "warnings": warnings,
        }
