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
from pathlib import Path
from typing import Any

from ..errors import ErrorCode, KeboolaApiError
from ..sync.code_extraction import merge_code_files
from ..sync.config_format import local_config_to_api, local_row_to_api
from ._component_schema import (
    STATUS_FAILED,
    STATUS_SKIPPED,
    SchemaLookup,
    validate_body_against_schema,
)
from ._encryption import holds_no_plaintext
from ._flow_config_check import FLOW_COMPONENT_ID, check_flow_configuration
from ._scheduler_rules import schedule_problems
from ._sync_models import SCHEDULER_COMPONENT_ID
from ._sync_tree import TreeConfig
from .flow_validation import validate_conditional_flow

CHECK_LOCAL_FILE = "local_file"
CHECK_SECRETS = "plaintext_secrets"
CHECK_FLOW = "flow_definition"
CHECK_SCHEMA = "component_schema"
CHECK_ROW_SCHEMA = "row_schema"
CHECK_SCHEDULE = "schedule"
CHECK_SQL = "sql_select_skip"
# The checks that need the network, reported in ``skipped_checks`` when offline.
CHECK_FLOW_SCHEMA = "flow_schema"
CHECK_SCHEDULE_TARGET_REMOTE = "schedule_target_remote"
# A new schedule for a flow the project already schedules (one listing).
CHECK_DUPLICATE_SCHEDULE = "duplicate_schedule"
NETWORK_CHECKS = (
    CHECK_SCHEMA,
    CHECK_ROW_SCHEMA,
    CHECK_FLOW_SCHEMA,
    CHECK_SCHEDULE_TARGET_REMOTE,
    CHECK_DUPLICATE_SCHEDULE,
)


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


def plaintext_secret_keys(data: Any, prefix: str = "") -> list[str]:
    """The paths of the ``#`` values of *data* that are plaintext secrets.

    The same values push encrypts (``collect_secrets``: a ``#`` key, or a
    ``{"name": "#x", "value": ...}`` list element), as the path a person
    reads (``parameters.#password``, ``values[0].#x``). An empty value holds
    no secret and is not reported. Paths only, never values.
    """
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if str(key).startswith("#") and isinstance(value, str):
                if value.strip() and not holds_no_plaintext(value):
                    found.append(path)
            else:
                found += plaintext_secret_keys(value, path)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            path = f"{prefix}[{index}]"
            name = item.get("name") if isinstance(item, dict) else None
            value = item.get("value") if isinstance(item, dict) else None
            if isinstance(name, str) and name.startswith("#") and isinstance(value, str):
                if value.strip() and not holds_no_plaintext(value):
                    found.append(f"{path}.{name}")
            else:
                found += plaintext_secret_keys(item, path)
    return sorted(found)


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
            f"the KBC:: values, or use a Vault variable: the whole value must be one "
            f'"{{{{ vault.KEY }}}}" reference, nothing else.'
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


def schema_unavailable(
    findings: Findings, config: TreeConfig, reason: str, *, strict: bool, check: str = CHECK_SCHEMA
) -> None:
    """``SCHEMA_UNAVAILABLE``: a warning, an error with ``--strict``."""
    findings.add(
        error=strict,
        config=config,
        check=check,
        code=ErrorCode.SCHEMA_UNAVAILABLE.value,
        message=(
            f"The {config.component_id} schema could not be used ({reason}); "
            "the body was not checked against it."
        ),
    )


def check_schema(
    findings: Findings,
    config: TreeConfig,
    configuration: dict[str, Any],
    lookup: SchemaLookup,
    *,
    strict: bool,
) -> None:
    """``CONFIG_SCHEMA_INVALID`` / ``SCHEMA_UNAVAILABLE`` for one config body.

    A component with no schema is not checked. A schema that could not be
    read, or that is itself broken (the validator answers ``skipped``), is
    ``SCHEMA_UNAVAILABLE``.
    """
    if lookup.schema is None:
        if lookup.unavailable_reason:
            schema_unavailable(findings, config, lookup.unavailable_reason, strict=strict)
        return
    check = validate_body_against_schema(
        config.component_id, lookup.schema, configuration, skip_empty_enum=True
    )
    if check.status == STATUS_SKIPPED:
        schema_unavailable(findings, config, "the schema itself is malformed", strict=strict)
    elif check.status == STATUS_FAILED:
        # A warning unless --strict: Storage does not enforce the schema, and
        # the platform runs many configs that do not match their UI schema.
        findings.add(
            error=strict,
            config=config,
            check=CHECK_SCHEMA,
            code=ErrorCode.CONFIG_SCHEMA_INVALID.value,
            message=(
                f"The configuration does not match the {config.component_id} schema: "
                + "; ".join(check.errors)
            ),
            details=check.errors,
        )


def extra_problem(data: dict[str, Any]) -> str:
    """Why the file cannot be turned into a body; empty when it can.

    ``_configuration_extra`` holds the keys push merges into the body, so it
    must be a mapping (an emptied ``_configuration_extra:`` is YAML null).
    """
    extra = data.get("_configuration_extra")
    if "_configuration_extra" in data and not isinstance(extra, dict):
        found = "empty" if extra is None else f"a {type(extra).__name__}"
        return f"_configuration_extra must be a mapping, found {found}"
    return ""


def invalid_file(findings: Findings, config: TreeConfig, file: str, problem: str) -> None:
    """``SYNC_LOCAL_FILE_INVALID`` for a parsed file whose content push cannot use."""
    findings.add(
        error=True,
        config=config,
        check=CHECK_LOCAL_FILE,
        code=ErrorCode.SYNC_LOCAL_FILE_INVALID.value,
        message=f"{file}: {problem}. Push cannot send this configuration until it is fixed.",
        file=file,
    )


def check_row_schema(
    findings: Findings,
    config: TreeConfig,
    row: dict[str, Any],
    row_schema: dict[str, Any],
    *,
    file: str,
    strict: bool = False,
) -> None:
    """``CONFIG_SCHEMA_INVALID`` for a row body the component's row schema rejects.

    The body is the one push sends for a row (``local_row_to_api``).
    """
    _name, _description, body = local_row_to_api(row, config.component_id)
    check = validate_body_against_schema(
        config.component_id, row_schema, body, skip_empty_enum=True
    )
    if check.status == STATUS_SKIPPED:
        schema_unavailable(
            findings,
            config,
            "the row schema itself is malformed",
            strict=strict,
            check=CHECK_ROW_SCHEMA,
        )
    elif check.status == STATUS_FAILED:
        findings.add(
            error=strict,
            config=config,
            check=CHECK_ROW_SCHEMA,
            code=ErrorCode.CONFIG_SCHEMA_INVALID.value,
            message=(
                f"{file} does not match the {config.component_id} row schema: "
                + "; ".join(check.errors)
            ),
            file=file,
            details=check.errors,
        )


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
    problems = schedule_problems(configuration)
    target = configuration.get("target")
    target = target if isinstance(target, dict) else {}
    component_id = str(target.get("componentId") or "")
    config_id = str(target.get("configurationId") or "")
    pending: ScheduleTarget | None = None
    # A missing id is already one of schedule_problems.
    if not component_id or not config_id:
        pending = None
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


def row_file_label(branch_path: str, config: TreeConfig, row_file: Path) -> str:
    """The project-relative path of a row ``_config.yml`` (for messages)."""
    rel = row_file.relative_to(config.config_dir).as_posix()
    return f"{branch_path}/{config.path}/{rel}"
