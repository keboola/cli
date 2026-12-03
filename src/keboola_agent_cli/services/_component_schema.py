"""Component JSON-schema validation of a configuration body.

One implementation for every caller: ``config new --push`` (through
``ConfigService._validate_config_body``) and ``sync validate``, which checks a
whole synced tree and so fetches each component's schema once
(:func:`fetch_component_schema`) and validates many bodies against it
(:func:`validate_body_against_schema`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..constants import ROOT_LEVEL_CONFIG_COMPONENTS
from ..errors import ErrorCode, KeboolaApiError
from ..models import ComponentDetail, ProjectConfig

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


@dataclass(frozen=True)
class SchemaLookup:
    """The configuration schema of one component, or why there is none.

    Attributes:
        schema: The component's ``configurationSchema``; ``None`` when there is none.
        unavailable_reason: Non-empty when the lookup itself failed (the AI
            Service answered an error, or its answer could not be parsed), as
            opposed to a component that has no schema.
        row_schema: The component's ``configurationRowSchema``; ``None`` when
            it publishes none.
        published: False when the AI Service has no detail for the component
            at all (it answered 404): the component publishes no schema.
    """

    schema: dict[str, Any] | None
    unavailable_reason: str = ""
    row_schema: dict[str, Any] | None = None
    published: bool = True


@dataclass(frozen=True)
class SchemaCheck:
    """The outcome of validating one body.

    Attributes:
        status: ``ok``, ``failed`` or ``skipped`` (the schema itself is broken).
        errors: One message per violation, the path first (``parameters.db: ...``).
    """

    status: str
    errors: list[str] = field(default_factory=list)


# Keywords whose jsonschema message names only schema-side words (property
# names), never a value of the checked body: the message is kept as it is.
_NAME_ONLY_KEYWORDS = frozenset({"required", "dependencies", "dependentRequired"})
# Keywords whose constraint is a short schema value worth showing.
_SCALAR_KEYWORDS = frozenset(
    {
        "type",
        "enum",
        "const",
        "format",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minProperties",
        "maxProperties",
    }
)
_CONSTRAINT_MAX_CHARS = 120
REDACTED = "***"


def violation_text(err: Any) -> str:
    """One violation, from the schema side only (keyword and constraint).

    jsonschema's own message quotes the offending value -- a ``oneOf``
    failure the whole parent object -- so a plaintext ``#password`` that
    breaks its schema would be printed. The value is never used here.
    """
    keyword = str(err.validator)
    if keyword in _NAME_ONLY_KEYWORDS:
        return str(err.message)
    if keyword == "additionalProperties":
        return "has properties the schema does not allow (additionalProperties)"
    if keyword in _SCALAR_KEYWORDS:
        constraint = repr(err.validator_value)
        if len(constraint) > _CONSTRAINT_MAX_CHARS:
            constraint = constraint[: _CONSTRAINT_MAX_CHARS - 3] + "..."
        return f"does not satisfy {keyword}: {constraint}"
    return f"does not match the schema ({keyword})"


def _secret_values(obj: Any, found: set[str]) -> None:
    """Every non-empty string under a ``#`` key (or a ``#`` name/value pair)."""
    if isinstance(obj, dict):
        name, value = obj.get("name"), obj.get("value")
        if isinstance(name, str) and name.startswith("#") and isinstance(value, str):
            found.add(value)
        for key, value in obj.items():
            if isinstance(key, str) and key.startswith("#") and isinstance(value, str):
                found.add(value)
            else:
                _secret_values(value, found)
    elif isinstance(obj, list):
        for item in obj:
            _secret_values(item, found)


def redact_secrets(message: str, body: Any) -> str:
    """*message* with every ``#`` value of *body* replaced by ``***``."""
    found: set[str] = set()
    _secret_values(body, found)
    # Longest first, so a secret that contains another is replaced whole.
    for value in sorted((v for v in found if v.strip()), key=len, reverse=True):
        message = message.replace(value, REDACTED)
    return message


def without_empty_enums(schema: Any) -> Any:
    """A copy of *schema* with every ``enum: []`` removed, at any depth."""
    if isinstance(schema, dict):
        return {
            key: without_empty_enums(value)
            for key, value in schema.items()
            if not (key == "enum" and value == [])
        }
    if isinstance(schema, list):
        return [without_empty_enums(item) for item in schema]
    return schema


def fetch_component_schema(
    ai_client_factory: Callable[[str, str], Any], project: ProjectConfig, component_id: str
) -> SchemaLookup:
    """Fetch the configuration schema of *component_id* from the AI Service."""
    ai_client = ai_client_factory(project.stack_url, project.token)
    try:
        try:
            raw = ai_client.get_component_detail(component_id)
        except KeboolaApiError as exc:
            if exc.status_code == 404 or exc.error_code == ErrorCode.NOT_FOUND:
                # The AI Service has no detail for it: no published schema
                # (keboola.scheduler, keboola.variables, ...), not a failure.
                return SchemaLookup(None, published=False)
            return SchemaLookup(None, unavailable_reason=exc.message or str(exc))
    finally:
        ai_client.close()
    try:
        detail = ComponentDetail(**raw)
    except (TypeError, ValueError) as exc:
        return SchemaLookup(
            None, unavailable_reason=f"component detail could not be parsed ({exc})"
        )
    return SchemaLookup(
        detail.configuration_schema or None,
        row_schema=detail.configuration_row_schema or None,
    )


def validate_body_against_schema(
    component_id: str,
    schema: dict[str, Any],
    body: dict[str, Any],
    *,
    skip_hint: str = "",
    skip_empty_enum: bool = False,
) -> SchemaCheck:
    """Validate a configuration body against the component's JSON schema.

    The schema describes the contents of the body's ``parameters`` key, so
    that section is what gets validated; sibling keys (``storage``,
    ``runtime``, ``authorization``) are not covered by it and are left
    alone. A body with no ``parameters`` key is validated as an EMPTY
    parameters section, which is what makes a forgotten wrapper fail loudly
    instead of creating a broken configuration. Components whose schema
    describes the configuration root (``ROOT_LEVEL_CONFIG_COMPONENTS``,
    i.e. flows) are validated whole instead. Reported error paths are
    prefixed with ``parameters.`` so they point at the section the caller
    must fix. Unwrapping affects validation only -- the body is never altered.
    *skip_hint* says how the caller skips the check (``pass --no-validate ...``).
    *skip_empty_enum* drops every ``enum: []``: a UI schema fills such a
    dropdown from a sync action, so the empty list says nothing about the value.
    """
    # Local import keeps ``jsonschema`` out of the cold-start path.
    import jsonschema

    # A component's ``configurationSchema`` describes the CONTENTS of the
    # ``parameters`` key -- NOT the whole configuration object (issue #587).
    # Two shapes are validated WHOLE instead, decided on the COMPONENT and the
    # SCHEMA, never on the body under test (issue #605): a component whose
    # configuration root is what the schema describes (keboola.flow), and a
    # schema that itself declares a top-level ``parameters`` property.
    schema_is_whole_body = component_id in ROOT_LEVEL_CONFIG_COMPONENTS or "parameters" in (
        schema.get("properties") or {}
    )
    unwrapped = not schema_is_whole_body
    # A body with no ``parameters`` key has an EMPTY parameters section -- not
    # a licence to validate the body whole (issue #605).
    target = body.get("parameters", {}) if unwrapped else body
    if skip_empty_enum:
        schema = without_empty_enums(schema)

    try:
        validator = jsonschema.Draft7Validator(schema)
        errors: list[str] = []
        for err in validator.iter_errors(target):
            segments = ["parameters"] if unwrapped else []
            segments.extend(str(p) for p in err.absolute_path)
            path = ".".join(segments) or "<root>"
            errors.append(f"{path}: {violation_text(err)}")
    except jsonschema.SchemaError:
        # Component schema itself is malformed -- don't block the caller.
        return SchemaCheck(STATUS_SKIPPED)
    except Exception:
        # iter_errors() can also raise late (e.g. ``UnknownType`` for an
        # unknown ``type`` keyword) when the schema is invalid in a way the
        # constructor accepted. A broken component schema must not block.
        # Debug, not warning: a large tree would print a traceback per config.
        logger.debug(
            "Schema validation for component %s raised during iter_errors; treating as skipped",
            component_id,
            exc_info=True,
        )
        return SchemaCheck(STATUS_SKIPPED)

    if errors:
        # Belt and braces: no '#' value may survive in a message, whatever
        # a validator or a future keyword quotes.
        errors = [redact_secrets(message, body) for message in errors]
        if unwrapped and "parameters" not in body:
            # Otherwise the report reads "'db' is a required property" to a
            # caller who DID supply ``db`` -- one level too high.
            errors.append(
                "hint: the body has no 'parameters' key -- this component's schema "
                "describes the CONTENTS of configuration.parameters, so wrap it as "
                '{"parameters": {...}}' + (f" (or {skip_hint})" if skip_hint else "")
            )
        return SchemaCheck(STATUS_FAILED, errors)
    return SchemaCheck(STATUS_OK)
