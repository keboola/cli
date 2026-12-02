"""The per-config checks of ``sync validate`` (#1065).

Every check reuses what a write command runs, never a weaker copy:

- flow definitions: ``validate_conditional_flow`` (``flow validate``; the live
  keboola.flow schema when online) or ``check_flow_configuration`` (the
  semantic checks ``config update`` makes) offline;
- component schemas: :mod:`._component_schema` (``config new --push``);
- skipped SQL SELECTs: ``local_select_skips`` (``sync push``);
- plaintext secrets: ``collect_secrets`` (what push encrypts before a write).

Findings are dicts: ``check``, ``code``, ``component_id``, ``config_id``,
``path``, ``message`` and extra fields per check. They never carry a secret
value.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from croniter import croniter

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync.code_extraction import merge_code_files
from ..sync.config_format import local_config_to_api
from ._component_schema import STATUS_FAILED, SchemaLookup, validate_body_against_schema
from ._encryption import collect_secrets
from ._flow_config_check import FLOW_COMPONENT_ID, check_flow_configuration
from ._sync_models import SCHEDULER_COMPONENT_ID
from ._sync_tree import TreeConfig
from .flow_validation import validate_conditional_flow

CHECK_LOCAL_FILE = "local_file"
CHECK_SECRETS = "plaintext_secrets"
CHECK_FLOW = "flow_definition"
CHECK_SCHEMA = "component_schema"
CHECK_SCHEDULE = "schedule"
CHECK_SQL = "sql_select_skip"
# The checks that need the network, reported in ``skipped_checks`` when offline.
CHECK_FLOW_SCHEMA = "flow_schema"
CHECK_SCHEDULE_TARGET_REMOTE = "schedule_target_remote"
NETWORK_CHECKS = (CHECK_SCHEMA, CHECK_FLOW_SCHEMA, CHECK_SCHEDULE_TARGET_REMOTE)


@dataclass
class Findings:
    """The errors and warnings of one validation run."""

    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self, *, error: bool, config: TreeConfig, check: str, code: str, message: str, **extra: Any
    ) -> None:
        entry = {
            "check": check,
            "code": code,
            "component_id": config.component_id,
            "config_id": config.config_id,
            "path": config.path,
            "message": message,
            **extra,
        }
        (self.errors if error else self.warnings).append(entry)


@dataclass(frozen=True)
class ScheduleTarget:
    """A schedule's target that is not in the local tree, for the remote check."""

    schedule: TreeConfig
    component_id: str
    config_id: str


def config_body(config: TreeConfig, data: dict[str, Any]) -> dict[str, Any]:
    """The configuration body push would send for *data*: code files merged in."""
    merged = copy.deepcopy(data)
    merge_code_files(config.component_id, merged, config.config_dir)
    _name, _description, configuration = local_config_to_api(merged)
    return configuration


def plaintext_secret_keys(data: Any) -> list[str]:
    """The ``#`` keys of *data* whose value is not ``KBC::`` ciphertext.

    An empty value holds no secret and is not reported. Paths only, never values.
    """
    found: dict[str, str] = {}
    collect_secrets(data, "", found)
    # collect_secrets flattens nested keys as ``#parameters.#password`` (the
    # Encryption API form); the path a person reads is ``parameters.#password``.
    return sorted(
        key[1:] if "." in key or "[" in key else key
        for key, value in found.items()
        if isinstance(value, str) and value.strip()
    )


def check_secrets(
    findings: Findings, config: TreeConfig, data: dict[str, Any], *, file: str
) -> None:
    """``SYNC_PLAINTEXT_SECRET`` when a ``#`` key of one file holds a plaintext value."""
    keys = plaintext_secret_keys({k: v for k, v in data.items() if k != "_keboola"})
    if not keys:
        return
    findings.add(
        error=True,
        config=config,
        check=CHECK_SECRETS,
        code=ErrorCode.SYNC_PLAINTEXT_SECRET.value,
        message=(
            f"{file} holds plaintext secret(s) in {', '.join(keys)}. Encrypt them with "
            f"`kbagent encrypt values --component-id {config.component_id}` and commit only "
            f"the KBC:: values."
        ),
        file=file,
        secret_keys=keys,
    )


def check_flow(
    findings: Findings, config: TreeConfig, configuration: dict[str, Any], schema: Any
) -> None:
    """``INVALID_FLOW_DEFINITION`` for a keboola.flow body the job queue would not run."""
    if config.component_id != FLOW_COMPONENT_ID:
        return
    if schema:
        errors = validate_conditional_flow(
            configuration.get("phases", []), configuration.get("tasks", []), schema
        )
        message = "Flow definition is invalid: " + "; ".join(errors) if errors else ""
    else:
        try:
            check_flow_configuration(config.component_id, configuration)
            message = ""
        except KeboolaApiError as exc:
            message = exc.message
    if message:
        findings.add(
            error=True,
            config=config,
            check=CHECK_FLOW,
            code=ErrorCode.INVALID_FLOW_DEFINITION.value,
            message=message,
        )


def check_schema(
    findings: Findings,
    config: TreeConfig,
    configuration: dict[str, Any],
    lookup: SchemaLookup,
    *,
    strict: bool,
) -> None:
    """``CONFIG_SCHEMA_INVALID`` / ``SCHEMA_UNAVAILABLE`` for one config body."""
    if lookup.schema is None:
        if lookup.unavailable_reason:
            findings.add(
                error=strict,
                config=config,
                check=CHECK_SCHEMA,
                code=ErrorCode.SCHEMA_UNAVAILABLE.value,
                message=(
                    f"The configuration schema of {config.component_id} could not be read "
                    f"({lookup.unavailable_reason}); the body was not checked against it."
                ),
            )
        return
    check = validate_body_against_schema(config.component_id, lookup.schema, configuration)
    if check.status == STATUS_FAILED:
        findings.add(
            error=True,
            config=config,
            check=CHECK_SCHEMA,
            code=ErrorCode.CONFIG_SCHEMA_INVALID.value,
            message=(
                f"The configuration does not match the {config.component_id} schema: "
                + "; ".join(check.errors)
            ),
            details=check.errors,
        )


def timezone_known(name: str) -> bool | None:
    """True / False for an IANA timezone; None when this system has no tz database."""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # Windows without the tzdata package knows no zone at all: no verdict.
        return False if available_timezones() else None
    return True


def check_schedule(
    findings: Findings,
    config: TreeConfig,
    configuration: dict[str, Any],
    *,
    tree_ids: set[tuple[str, str]],
    deleted_ids: set[tuple[str, str]],
) -> ScheduleTarget | None:
    """``INVALID_SCHEDULE`` for a keboola.scheduler body; return a target to look up remotely.

    The target is resolved in the local tree first; a target the tree deletes
    is an error; one the tree does not have is returned for the remote check.
    """
    if config.component_id != SCHEDULER_COMPONENT_ID:
        return None
    problems: list[str] = []
    schedule = configuration.get("schedule")
    schedule = schedule if isinstance(schedule, dict) else {}
    cron = schedule.get("cronTab")
    if not isinstance(cron, str) or not cron.strip():
        problems.append("schedule.cronTab is missing")
    elif not croniter.is_valid(cron):
        problems.append(f"schedule.cronTab '{cron}' is not a valid cron expression")
    timezone = schedule.get("timezone", "UTC")
    if not isinstance(timezone, str) or timezone_known(timezone) is False:
        problems.append(f"schedule.timezone '{timezone}' is not a known IANA timezone")
    target = configuration.get("target")
    target = target if isinstance(target, dict) else {}
    component_id = str(target.get("componentId") or "")
    config_id = str(target.get("configurationId") or "")
    pending: ScheduleTarget | None = None
    if not component_id or not config_id:
        problems.append("target.componentId and target.configurationId are required")
    elif (component_id, config_id) in deleted_ids:
        problems.append(
            f"target {component_id}/{config_id} is deleted in the local tree, "
            "so the schedule would start nothing"
        )
    elif (component_id, config_id) not in tree_ids:
        pending = ScheduleTarget(config, component_id, config_id)
    for problem in problems:
        findings.add(
            error=True,
            config=config,
            check=CHECK_SCHEDULE,
            code=ErrorCode.INVALID_SCHEDULE.value,
            message=f"Schedule {problem}.",
        )
    return pending


def missing_target(findings: Findings, target: ScheduleTarget) -> None:
    """``INVALID_SCHEDULE``: the target is in neither the tree nor the project."""
    findings.add(
        error=True,
        config=target.schedule,
        check=CHECK_SCHEDULE,
        code=ErrorCode.INVALID_SCHEDULE.value,
        message=(
            f"Schedule target {target.component_id}/{target.config_id} is in neither the "
            "local tree nor the project, so the schedule would start nothing."
        ),
    )


def row_file_label(branch_path: str, config: TreeConfig, row_dir_name: str) -> str:
    """The project-relative path of a row ``_config.yml`` (for messages)."""
    return f"{branch_path}/{config.path}/rows/{row_dir_name}/{CONFIG_FILENAME}"
