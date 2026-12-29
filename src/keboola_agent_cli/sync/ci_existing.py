"""What the kbagent workflows already in a repository say (#1065).

``sync ci-init`` and ``sync doctor`` read two things from the files at the
paths of :data:`.ci_templates.WORKFLOWS`: the choices a re-run keeps (the
runner, the GitHub Environment that gates production, where the plan goes) and
the sync directory they work on (the file names are fixed, so a repository
holds the workflows of one sync directory only).

Hand-edited files, other line endings and files of an older kbagent are normal
here: nothing is compared with the rendered text.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .ci_templates import (
    APPLY_FILENAME,
    CHECK_FILENAME,
    DELETIONS_FILENAME,
    DRIFT_REJECT_FILENAME,
    PLAN_COMMENT_STEP,
    PLAN_SUMMARY_STEP,
    WORKFLOWS_DIR,
    is_environment_name,
    is_runner_label,
)

# Read as text, not as YAML, so a file GitHub cannot parse still has an owner. The
# key may be quoted and stand in a flow mapping (`env: {SYNC_DIR: kbc}`).
_SYNC_DIR = re.compile(
    r"""(?:^|[{,])\s*['"]?SYNC_DIR['"]?\s*:\s*['"]?([^'"#\s,}]+)""", re.MULTILINE
)


# A `runs-on:` value on one line; only how it is written may differ (see same_workflow).
_RUNS_ON_LINE = re.compile(r"^(\s+runs-on:).*$", re.MULTILINE)
# The workflows whose `apply` job writes production behind the Environment.
_GATED = tuple(
    f"{WORKFLOWS_DIR}/{name}"
    for name in (APPLY_FILENAME, DELETIONS_FILENAME, DRIFT_REJECT_FILENAME)
)
_CHECK = f"{WORKFLOWS_DIR}/{CHECK_FILENAME}"

# The options of `sync ci-init` whose value a re-run keeps.
RUNS_ON = "--runs-on"
ENVIRONMENT = "--environment"
PLAN_COMMENT = "--plan-comment"

# Workflow path -> job name -> job; None for a file that is not valid YAML.
_Jobs = dict[str, dict[str, dict[str, Any]] | None]


class _UnknownError(ValueError):
    """A setting of the existing workflows cannot be kept; the message says why."""


@dataclass
class ExistingSettings:
    """What the existing workflows use; None where no workflow says it.

    ``problems``: option -> why its value cannot be kept (the files disagree,
    it is missing, or ``ci-init`` cannot write it). Such a value is None, and
    the option must be given: replacing it silently could drop the approval
    gate of production or publish plans as pull request comments.
    """

    runs_on: tuple[str, ...] | None = None
    environment: str | None = None
    plan_comment: bool | None = None
    problems: dict[str, str] = field(default_factory=dict)


def existing_settings(texts: Mapping[str, str]) -> ExistingSettings:
    """The settings of the workflows in *texts* (path in the repository -> file text)."""
    jobs = {path: _read_jobs(text) for path, text in texts.items()}
    found = ExistingSettings()
    try:
        found.runs_on = _runner(jobs)
    except _UnknownError as exc:
        found.problems[RUNS_ON] = str(exc)
    try:
        found.environment = _environment(jobs)
    except _UnknownError as exc:
        found.problems[ENVIRONMENT] = str(exc)
    try:
        found.plan_comment = _plan_comment(jobs)
    except _UnknownError as exc:
        found.problems[PLAN_COMMENT] = str(exc)
    return found


def same_workflow(text: str, rendered: str, *, same_runner: bool) -> bool:
    """Whether a workflow file is what ``ci-init`` writes.

    With *same_runner* (the labels are equal) another notation of ``runs-on`` is
    no difference: ``[self-hosted]``, ``"self-hosted"``.
    """
    if same_runner:
        text, rendered = (_RUNS_ON_LINE.sub(r"\1", t) for t in (text, rendered))
    return text == rendered


def _read_jobs(text: str) -> dict[str, dict[str, Any]] | None:
    try:
        workflow = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict):
        return {}
    return {str(name): job for name, job in jobs.items() if isinstance(job, dict)}


def _jobs_of(jobs: _Jobs, path: str) -> dict[str, dict[str, Any]]:
    """The jobs of one file; empty when the file does not exist."""
    found = jobs.get(path, {})
    if found is None:
        raise _UnknownError(f"{path} is not valid YAML")
    return found


def _one(found: Mapping[str, list[str]], what: str) -> None:
    """Raise when the files use several values (value -> the files that use it)."""
    if len(found) > 1:
        uses = "; ".join(f"{paths[0]}: {value}" for value, paths in found.items())
        raise _UnknownError(f"the workflows use different {what} ({uses})")


def _runner(jobs: _Jobs) -> tuple[str, ...] | None:
    """The runner labels every job uses."""
    found: dict[frozenset[str], tuple[str, ...]] = {}
    uses: dict[str, list[str]] = {}
    for path in jobs:
        for job in _jobs_of(jobs, path).values():
            if "runs-on" in job:
                labels = found.setdefault(frozenset(read := _labels(job["runs-on"], path)), read)
                uses.setdefault(", ".join(labels), []).append(path)
    _one(uses, "runners")
    return next(iter(found.values()), None)


def _environment(jobs: _Jobs) -> str | None:
    """The GitHub Environment of the jobs that write production."""
    uses: dict[str, list[str]] = {}
    for path in _GATED:
        for name, job in _jobs_of(jobs, path).items():
            if name != "apply" and "environment" not in job:
                continue
            value = job.get("environment")
            value = value.get("name") if isinstance(value, dict) else value
            if not isinstance(value, str) or not is_environment_name(value):
                raise _UnknownError(f"the job '{name}' of {path} has no plain environment name")
            uses.setdefault(value, []).append(path)
    _one(uses, "environments")
    if not uses and any(jobs.values()):
        raise _UnknownError("no workflow has the job that applies to production")
    return next(iter(uses), None)


def _plan_comment(jobs: _Jobs) -> bool | None:
    """Whether the check posts the plan as a pull request comment (else the job summary)."""
    steps = {
        step.get("name")
        for job in _jobs_of(jobs, _CHECK).values()
        for step in job.get("steps") or []
        if isinstance(step, dict)
    }
    comment, summary = PLAN_COMMENT_STEP in steps, PLAN_SUMMARY_STEP in steps
    if comment != summary:
        return comment
    if any(jobs.values()):
        raise _UnknownError(
            f"{_CHECK} does not say whether the plan goes into a pull request comment or the "
            "job summary"
        )
    return None


def _labels(value: Any, path: str) -> tuple[str, ...]:
    """A ``runs-on:`` value as labels."""
    items = value if isinstance(value, list) else [value]
    labels = [item for item in items if isinstance(item, str) and is_runner_label(item)]
    if not labels or len(labels) < len(items):
        raise _UnknownError(f"{path} has a runs-on that is not a list of plain labels")
    return tuple(dict.fromkeys(labels))


def other_sync_directories(
    texts: Mapping[str, str], git_root: Path, directory: str
) -> dict[str, list[str]]:
    """Workflow files (*texts*, path -> text) that belong to another sync directory.

    Returns ``{directory: [paths]}``, both relative to *git_root*. A directory
    that holds no sync manifest any more (renamed or removed) owns nothing.
    """
    owners: dict[str, list[str]] = {}
    for path, text in texts.items():
        match = _SYNC_DIR.search(text)
        if match is None:
            continue
        owner = posixpath.normpath(match.group(1))
        other = git_root / owner
        if owner == directory or not (other / ".keboola" / "manifest.json").is_file():
            continue
        if not os.path.samefile(other, git_root / directory):
            owners.setdefault(owner, []).append(path)
    return owners
