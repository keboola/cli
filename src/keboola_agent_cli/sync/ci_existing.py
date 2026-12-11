"""What the kbagent workflows already in a repository say (#1065).

``sync ci-init`` and ``sync doctor`` read two things from the files at the
paths of :data:`.ci_templates.WORKFLOWS`: the runner the jobs use (a re-run
keeps it) and the sync directory they work on (the file names are fixed, so a
repository holds the workflows of one sync directory only).

Hand-edited files, other line endings and files of an older kbagent are normal
here: nothing is compared with the rendered text.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .ci_templates import is_runner_label

# Read as text, not as YAML, so a file GitHub cannot parse still has an owner. The
# key may be quoted and stand in a flow mapping (`env: {SYNC_DIR: kbc}`).
_SYNC_DIR = re.compile(
    r"""(?:^|[{,])\s*['"]?SYNC_DIR['"]?\s*:\s*['"]?([^'"#\s,}]+)""", re.MULTILINE
)


class UnknownRunnerError(ValueError):
    """The runner of the existing workflows cannot be kept; the message says why."""


def existing_runner(texts: Mapping[str, str]) -> tuple[str, ...] | None:
    """The runner labels every job in *texts* (path -> file text) uses; None without jobs.

    Raises:
        UnknownRunnerError: The files use several runners, or one that ``ci-init``
            cannot write (an expression, a runner group), or are not valid YAML.
    """
    found: dict[frozenset[str], tuple[tuple[str, ...], str]] = {}
    for path, text in texts.items():
        try:
            workflow = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise UnknownRunnerError(f"{path} is not valid YAML") from exc
        jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
        for job in jobs.values() if isinstance(jobs, dict) else ():
            if isinstance(job, dict) and "runs-on" in job:
                labels = _labels(job["runs-on"], path)
                found.setdefault(frozenset(labels), (labels, path))
    if len(found) > 1:
        uses = "; ".join(f"{path}: {', '.join(labels)}" for labels, path in found.values())
        raise UnknownRunnerError(f"the workflows use different runners ({uses})")
    return next((labels for labels, _ in found.values()), None)


def _labels(value: Any, path: str) -> tuple[str, ...]:
    """A ``runs-on:`` value as labels."""
    items = value if isinstance(value, list) else [value]
    labels = [item for item in items if isinstance(item, str) and is_runner_label(item)]
    if not labels or len(labels) < len(items):
        raise UnknownRunnerError(f"{path} has a runs-on that is not a list of plain labels")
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
