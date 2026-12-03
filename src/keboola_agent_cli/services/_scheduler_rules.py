"""The rules the Scheduler service applies to a ``keboola.scheduler`` body.

Mirrors ``SchedulerConfigurationValidator`` of keboola/scheduler (the check
the service runs when a schedule is activated):

- ``target`` with non-empty ``componentId``, ``configurationId`` and ``mode``,
  optional ``tag`` and ``configurationRowIds``;
- ``schedule`` with a non-empty ``cronTab`` that ``dragonmantank/cron-expression``
  v3 parses (exactly five fields, or one of its ``@`` macros), a non-empty
  ``timezone`` that PHP ``DateTimeZone`` accepts, and ``state`` ``enabled`` /
  ``disabled`` (default ``enabled``);
- no other key at any of these levels (Symfony config rejects an
  unrecognized option).
"""

from __future__ import annotations

import functools
import re
from importlib import resources
from typing import Any

from croniter import croniter

# The macros dragonmantank/cron-expression v3 maps to five-field expressions.
CRON_MACROS = frozenset(
    {"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly"}
)
CRON_FIELDS = 5
# Characters the library accepts in a field (L, W, # and ? are its extensions).
_FIELD = re.compile(r"^[0-9A-Za-z*,/\-?#]+$")
# PHP DateTimeZone also takes a UTC offset ("+01:00", "-0530").
_OFFSET = re.compile(r"^[+-](?:[01]\d|2[0-3]):?[0-5]\d$")
_ROOT_KEYS = frozenset({"target", "schedule"})
_TARGET_KEYS = frozenset({"componentId", "configurationId", "mode", "tag", "configurationRowIds"})
_SCHEDULE_KEYS = frozenset({"cronTab", "timezone", "state"})
STATES = ("enabled", "disabled")


def cron_problem(cron: str) -> str:
    """Why the Scheduler would refuse *cron*; empty when it accepts it."""
    expression = cron.strip()
    if expression.lower() in CRON_MACROS:
        return ""
    fields = expression.split()
    if len(fields) != CRON_FIELDS:
        return (
            f"schedule.cronTab '{cron}' has {len(fields)} field(s); the Scheduler takes "
            f"exactly {CRON_FIELDS} (minute hour day month weekday) or one of "
            f"{', '.join(sorted(CRON_MACROS))}"
        )
    if not all(_FIELD.match(field) for field in fields):
        return f"schedule.cronTab '{cron}' contains characters a cron field cannot have"
    # croniter does not know the library's L / W / # / ? extensions; those
    # expressions are only checked for their shape above.
    if not any(mark in expression for mark in "LW#?") and not croniter.is_valid(expression):
        return f"schedule.cronTab '{cron}' is not a valid cron expression"
    return ""


@functools.cache
def _known_zones() -> frozenset[str]:
    """Every zone name of the bundled ``tzdata`` package, lowercased.

    The package (a runtime dependency) carries the full IANA list, the
    ``backward`` links (``US/Pacific``, ``Asia/Calcutta``) included, so the
    answer is the same on every host -- the host's own tz database (missing on
    Windows, without ``tzdata-legacy`` on Ubuntu 24.04) is never read.
    """
    text = resources.files("tzdata").joinpath("zones").read_text(encoding="utf-8")
    return frozenset(name.lower() for name in text.split())


def timezone_known(name: str) -> bool:
    """True for a timezone PHP ``DateTimeZone`` accepts: an IANA name (any case), UTC, an offset."""
    if name.upper() == "UTC" or _OFFSET.match(name):
        return True
    return name.strip().lower() in _known_zones()


def _unknown(block: dict[str, Any], allowed: frozenset[str], where: str) -> list[str]:
    extra = sorted(str(k) for k in block if k not in allowed)
    return [f"{where} has key(s) the Scheduler rejects: {', '.join(extra)}"] if extra else []


def _required(block: dict[str, Any], key: str, where: str) -> list[str]:
    value = block.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return [f"{where}.{key} is required"]
    return []


def schedule_problems(configuration: dict[str, Any]) -> list[str]:
    """Every rule of the Scheduler service that *configuration* breaks."""
    problems = _unknown(configuration, _ROOT_KEYS, "the configuration")
    target = configuration.get("target")
    if not isinstance(target, dict):
        problems.append("target is required")
    else:
        problems += _unknown(target, _TARGET_KEYS, "target")
        for key in ("componentId", "configurationId", "mode"):
            problems += _required(target, key, "target")
    schedule = configuration.get("schedule")
    if not isinstance(schedule, dict):
        return [*problems, "schedule is required"]
    problems += _unknown(schedule, _SCHEDULE_KEYS, "schedule")
    cron = schedule.get("cronTab")
    if not isinstance(cron, str) or not cron.strip():
        problems.append("schedule.cronTab is required")
    elif problem := cron_problem(cron):
        problems.append(problem)
    timezone = schedule.get("timezone")
    if not isinstance(timezone, str) or not timezone.strip():
        problems.append("schedule.timezone is required")
    elif not timezone_known(timezone):
        problems.append(f"schedule.timezone '{timezone}' is not a known timezone")
    state = schedule.get("state", "enabled")
    if state not in STATES:
        problems.append(f"schedule.state '{state}' must be one of: {', '.join(STATES)}")
    return problems
