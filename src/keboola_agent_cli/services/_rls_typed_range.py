"""Typed range conditions of ``rls-policy`` schema 1.3.0: validation and preview.

From schema 1.3.0 a range condition (``gt`` / ``gte`` / ``lt`` / ``lte``) declares how the column is
compared: ``type`` (``number`` | ``date`` | ``text``) and, for ``date`` only, ``format``. The enforcement
(the Query Service policy engine) casts the cell to that type; a cell that cannot be cast is NULL, so the
comparison is not true and the row is hidden (fail-closed). Before 1.3.0 both keys are refused anywhere
and a range compares the column natively.

The value rules here mirror the engine's: kbagent must accept what the engine accepts, never more
and never less. One exception: a number given as a string follows the 1.3.0 schema's string pattern,
which is stricter than the engine (leading integer zeros and trailing fraction zeros count toward
the 29 / 9 digit limits), because the metastore refuses any other string at write time. The SQL from
:func:`typed_range_preview` follows the engine's compiled shapes, but it is a preview for
``--dry-run``, not the enforcement.

Pure functions: no HTTP, no ``ConfigStore``.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

# `{"$identity": "email"}`: the reader's email, resolved per reader by the engine.
IDENTITY_EMAIL = {"$identity": "email"}

RANGE_OPS = frozenset({"gt", "gte", "lt", "lte"})
TYPED_RANGE_KEYS = ("type", "format")
RANGE_TYPES: tuple[str, ...] = ("number", "date", "text")
ISO8601 = "ISO8601"
DEFAULT_DATE_FORMAT = "YYYY-MM-DD"
# Each strict date format: the shape a value must have, and how it parses.
_DATE_FORMATS: dict[str, tuple[re.Pattern[str], str]] = {
    "YYYY-MM-DD": (re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"), "%Y-%m-%d"),
    "MM/DD/YYYY": (re.compile(r"^[0-9]{2}/[0-9]{2}/[0-9]{4}$"), "%m/%d/%Y"),
    "DD.MM.YYYY": (re.compile(r"^[0-9]{2}\.[0-9]{2}\.[0-9]{4}$"), "%d.%m.%Y"),
}
DATE_FORMATS: tuple[str, ...] = (*_DATE_FORMATS, ISO8601)
# The schema version that defines `type` / `format`. A later version keeps them (versions are cumulative).
TYPED_RANGES_MIN_SCHEMA_VERSION = (1, 3, 0)

# The rls-policy 1.3.0 schema's pattern for a number `value` given as a string (used with fullmatch,
# so a trailing newline is refused). Leading integer zeros and trailing fraction zeros count.
_NUMBER_STRING_RE = re.compile(r"-?[0-9]{1,29}(\.[0-9]{1,9})?")
# DECIMAL(38, 9) / NUMERIC: 29 integer digits and 9 fraction digits (JSON numbers, by exact value).
_MAX_INTEGER_DIGITS = 29
_MAX_FRACTION_DIGITS = 9
_TYPED_EXAMPLE = '{"column": "amount", "op": "gte", "type": "number", "value": 10}'


def parse_version(version: Any) -> tuple[int, ...] | None:
    """``"1.3.0"`` -> ``(1, 3, 0)``; ``None`` for an absent or unreadable version."""
    if version is None:
        return None
    try:
        return tuple(int(part) for part in str(version).split(".")[:3])
    except ValueError:
        return None


def typed_ranges_for_version(version: Any) -> bool | None:
    """Whether a policy of schema ``version`` must type its ranges; ``None`` when the version is unknown."""
    parsed = parse_version(version)
    return None if parsed is None else parsed >= TYPED_RANGES_MIN_SCHEMA_VERSION


def condition_uses_typed_keys(condition: Any) -> bool:
    """Whether ``type`` or ``format`` appears on any primitive of a condition tree."""
    if not isinstance(condition, dict):
        return False
    for key in ("and", "or"):
        if isinstance(condition.get(key), list):
            return any(condition_uses_typed_keys(clause) for clause in condition[key])
    return any(key in condition for key in TYPED_RANGE_KEYS)


def policy_uses_typed_keys(rules: Any, default: Any = None) -> bool:
    """Whether any rule condition, or the RLS ``default``, uses ``type`` / ``format``."""
    rule_conditions = (
        [rule.get("condition") for rule in rules if isinstance(rule, dict)]
        if isinstance(rules, list)
        else []
    )
    return any(condition_uses_typed_keys(c) for c in [*rule_conditions, default])


def misplaced_typed_keys_error(op: str, condition: dict[Any, Any]) -> str | None:
    """The error for ``type`` / ``format`` on an op that is not a range, else ``None``."""
    present = [key for key in TYPED_RANGE_KEYS if key in condition]
    if not present or op in RANGE_OPS:
        return None
    return (
        f"condition with op {op!r} cannot have {'/'.join(repr(k) for k in present)}: "
        f"only {'/'.join(sorted(RANGE_OPS))} take a type"
    )


def missing_type_error(op: str) -> str:
    """The error for an untyped range on a schema that requires ``type``."""
    return (
        f"condition with op {op!r} needs a 'type' on rls-policy schema 1.3.0 or later: add "
        f'"type": "number" | "date" | "text", e.g. {_TYPED_EXAMPLE}'
    )


def typed_range_errors(op: str, condition: dict[Any, Any]) -> list[str]:
    """Check ``type`` / ``format`` of a range condition and, when they are valid, its ``value``.

    The caller has checked that ``value`` is present and not null.
    """
    kind = condition.get("type")
    if "type" not in condition:
        return [
            f"condition with op {op!r} has 'format' without 'type': 'format' needs \"type\": \"date\""
        ]
    if kind not in RANGE_TYPES:
        return [
            f"condition with op {op!r} has unknown type {kind!r} (expected one of {list(RANGE_TYPES)})"
        ]
    if "format" in condition and kind != "date":
        return [
            f"condition with op {op!r} and type {kind!r} cannot have 'format' (only type 'date' takes one)"
        ]
    date_format = condition.get("format", DEFAULT_DATE_FORMAT)
    if kind == "date" and date_format not in DATE_FORMATS:
        return [
            (
                f"condition with op {op!r} has unknown date format {date_format!r} "
                f"(expected one of {list(DATE_FORMATS)})"
            )
        ]
    value = condition["value"]
    if value == IDENTITY_EMAIL and kind != "text":
        return [
            f"condition with op {op!r} can compare to {IDENTITY_EMAIL} only with type 'text', not {kind!r}"
        ]
    error = _value_error(kind, date_format, value)
    return [f"condition with op {op!r} and {error}"] if error else []


def _value_error(kind: str, date_format: str, value: Any) -> str | None:
    """Why ``value`` is not a valid ``kind`` value (the text after "condition with op X and"), or ``None``."""
    if kind == "number":
        if _number_text(value) is None:
            return (
                f"type 'number' needs a JSON number (at most {_MAX_INTEGER_DIGITS} integer and "
                f"{_MAX_FRACTION_DIGITS} fraction digits) or a decimal string like '-12.5' that matches "
                f"the schema pattern (at most {_MAX_INTEGER_DIGITS} integer and {_MAX_FRACTION_DIGITS} "
                "fraction digits counting leading and trailing zeros, no exponent, no sign other than a "
                f"leading '-'), got {value!r}"
            )
        return None
    if kind == "text":
        if isinstance(value, str) or value == IDENTITY_EMAIL:
            return None
        return f"type 'text' needs a string or {IDENTITY_EMAIL}, got {value!r}"
    if _date_value(date_format, value) is None:
        written = "an ISO 8601 date or timestamp" if date_format == ISO8601 else date_format
        return (
            f"type 'date' (format {date_format!r}) needs a value written as {written} "
            f"(the format of the cells), got {value!r}"
        )
    return None


def _number_text(value: Any) -> str | None:
    """The value as a plain decimal string within the schema's limits, else ``None``.

    A string must match the schema's string pattern as written (leading and trailing zeros count);
    a JSON number is checked by its exact decimal value (the schema's range and ``multipleOf``).
    """
    if isinstance(value, str):
        return value if _NUMBER_STRING_RE.fullmatch(value) else None
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        text = str(value)
    elif isinstance(value, int):
        text = str(value)
    else:
        return None
    plain = format(Decimal(text).copy_abs(), "f")
    integer, _, fraction = plain.partition(".")
    if len(integer.lstrip("0")) > _MAX_INTEGER_DIGITS:
        return None
    if len(fraction.rstrip("0")) > _MAX_FRACTION_DIGITS:
        return None
    return text


def _date_value(date_format: str, value: Any) -> datetime | None:
    """The value parsed per ``date_format`` (an ISO value without an offset is UTC), else ``None``."""
    if not isinstance(value, str):
        return None
    try:
        if date_format == ISO8601:
            parsed = datetime.fromisoformat(value)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        pattern, strptime_format = _DATE_FORMATS[date_format]
        if not pattern.fullmatch(value):
            return None
        return datetime.strptime(value, strptime_format).replace(tzinfo=UTC)
    except (ValueError, OverflowError):  # OverflowError: UTC of a value at the end of the range
        return None


# Per dialect: how the cell is cast for each type. `{c}` is the quoted column, `{f}` the date format.
_CAST_SQL = {
    "snowflake": {
        "number": "TRY_CAST(CAST({c} AS VARCHAR) AS DECIMAL(38, 9))",
        "date": "TRY_TO_DATE(CAST({c} AS VARCHAR), '{f}')",
        ISO8601: "TRY_TO_TIMESTAMP_TZ(CAST({c} AS VARCHAR))",
        "text": "CAST({c} AS VARCHAR)",
    },
    "bigquery": {
        "number": "SAFE_CAST({c} AS NUMERIC)",
        "date": "SAFE.PARSE_DATE('{f}', CAST({c} AS STRING))",
        ISO8601: "SAFE_CAST(CAST({c} AS STRING) AS TIMESTAMP)",
        "text": "CAST({c} AS STRING)",
    },
}
_TIMESTAMP_TYPE = {"snowflake": "TIMESTAMPTZ", "bigquery": "TIMESTAMP"}


def typed_range_preview(
    quoted_column: str, sql_op: str, condition: dict[str, Any], dialect: str
) -> str:
    """Render a typed range like the engine compiles it (preview only; the condition is already valid)."""
    dialect = dialect if dialect in _CAST_SQL else "snowflake"
    kind = condition["type"]
    value = condition["value"]
    date_format = condition.get("format", DEFAULT_DATE_FORMAT)
    cast_key = ISO8601 if kind == "date" and date_format == ISO8601 else kind
    sql_format = (
        _DATE_FORMATS[date_format][1]
        if dialect == "bigquery" and kind == "date" and date_format != ISO8601
        else date_format
    )
    left = _CAST_SQL[dialect][cast_key].format(c=quoted_column, f=sql_format)
    return f"{left} {sql_op} {_typed_literal(cast_key, date_format, value, dialect)}"


def _typed_literal(cast_key: str, date_format: str, value: Any, dialect: str) -> str:
    if cast_key == "number":
        text = _number_text(value)
        if text is None:
            raise ValueError(f"not a valid number value: {value!r}")
        return _plain_decimal(Decimal(text))
    if cast_key == "text":
        if value == IDENTITY_EMAIL:
            return "<identity.email>"
        return "'" + str(value).replace("'", "''") + "'"
    parsed = _date_value(date_format, value)
    if parsed is None:
        raise ValueError(f"not a valid {date_format} value: {value!r}")
    if cast_key == ISO8601:
        return f"CAST('{parsed.isoformat()}' AS {_TIMESTAMP_TYPE[dialect]})"
    return f"CAST('{parsed.date().isoformat()}' AS DATE)"


def _plain_decimal(number: Decimal) -> str:
    """A decimal without an exponent and trailing fraction zeros; ``-0`` is ``0``."""
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text
