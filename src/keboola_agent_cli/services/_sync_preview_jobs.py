"""The job half of ``sync preview`` (#1065 W24): what runs, how long, what it wrote.

:mod:`.sync_preview_service` pushes a pull request's tree into a Keboola dev
branch; this module decides which changed configurations a preview runs, runs
them one after another through :meth:`JobService.run_job` (never killing a job
on timeout), and reads the row counts of the tables each job wrote.

Only transformations run by default. Extractors and writers read or write
systems outside Keboola, so a preview never starts them; flows run only with
``--run-flows`` (a flow can start extractors and writers itself).
"""

from __future__ import annotations

import csv
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..constants import CONFIG_FILENAME, PREVIEW_MIN_JOB_SECONDS, STORAGE_BRANCHES_FEATURE
from ..errors import ErrorCode, KeboolaApiError
from ._sync_credentials import display_value
from ._sync_local_files import load_config_yaml
from ._sync_models import FLOW_COMPONENT_ID, ORCHESTRATOR_COMPONENT_ID

KIND_TRANSFORMATION = "transformation"
KIND_FLOW = "flow"
# The part of a component ID after the vendor that names a transformation:
# `snowflake-transformation`, `python-transformation-v2`, the legacy `transformation`.
_TRANSFORMATION_NAME = re.compile(r"(?:[a-z0-9-]+-)?transformation(?:-v\d+)?")
_SKIP_REASONS = {
    "extractor": "extractors read systems outside Keboola: a preview never runs them",
    "writer": "writers write to systems outside Keboola: a preview never runs them",
    KIND_FLOW: "flows run only with --run-flows",
    "other": "only transformations (and flows with --run-flows) run in a preview",
}
# Statuses of a job that ended well enough to read the tables it wrote.
_FINISHED_OK = frozenset({"success", "warning"})


@dataclass(frozen=True)
class PreviewTarget:
    """One changed configuration of the pull request.

    Attributes:
        component_id: The component.
        source_id: The config ID in the tree; empty for a new config.
        path: The config dir, relative to the branch dir.
        name: The config name from its ``_config.yml``.
        kind: ``transformation``, ``flow``, ``extractor``, ...
        output_tables: The destinations of its output mapping (from the file).
    """

    component_id: str
    source_id: str
    path: str
    name: str
    kind: str
    output_tables: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.component_id}/{self.source_id or self.path}"

    def runs(self, run_flows: bool) -> bool:
        return self.kind == KIND_TRANSFORMATION or (run_flows and self.kind == KIND_FLOW)

    def skip_reason(self) -> str:
        return _SKIP_REASONS.get(self.kind, _SKIP_REASONS["other"])


def component_kind(component_id: str) -> str:
    """What a config is, from its component ID ONLY.

    Never from the path in the tree: the folder is the pull request's to
    choose, so a writer placed under ``transformation/`` must not run. An
    ``ex-`` / ``wr-`` component is an extractor / writer whatever else its
    name says; a transformation is a component whose name (after the vendor)
    ends in ``transformation`` or ``transformation-vN``.
    """
    if component_id in (FLOW_COMPONENT_ID, ORCHESTRATOR_COMPONENT_ID):
        return KIND_FLOW
    name = component_id.split(".", 1)[-1]
    if name.startswith("ex-"):
        return "extractor"
    if name.startswith("wr-"):
        return "writer"
    if _TRANSFORMATION_NAME.fullmatch(name):
        return KIND_TRANSFORMATION
    return "other"


def read_target(component_id: str, source_id: str, path: str, config_dir: Path) -> PreviewTarget:
    """A :class:`PreviewTarget` for one config dir; an unreadable file gives no name or tables."""
    data = load_config_yaml(config_dir / CONFIG_FILENAME).data or {}
    output = data.get("output")
    tables = output.get("tables") if isinstance(output, dict) else None
    destinations = tuple(
        str(t["destination"])
        for t in (tables if isinstance(tables, list) else [])
        if isinstance(t, dict) and t.get("destination")
    )
    return PreviewTarget(
        component_id=component_id,
        source_id=source_id,
        path=path,
        name=str(data.get("name") or ""),
        kind=component_kind(component_id),
        output_tables=destinations,
    )


@dataclass
class JobRun:
    """The outcome of one preview job, as the result and the PR comment show it."""

    config: str
    name: str
    component_id: str
    config_id: str
    status: str
    job_id: str = ""
    duration_seconds: float | None = None
    url: str = ""
    tables: list[dict[str, Any]] = field(default_factory=list)
    error_code: str = ""
    message: str = ""
    # Table IDs the job reported in result.output.tables (not in the result).
    reported_tables: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.status not in _FINISHED_OK

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "config": self.config,
            "name": self.name,
            "component_id": self.component_id,
            "config_id": self.config_id,
            "status": self.status,
            "job_id": self.job_id,
            "duration_seconds": self.duration_seconds,
            "url": self.url,
            "tables": self.tables,
        }
        if self.error_code:
            data["error_code"] = self.error_code
            data["message"] = self.message
        return data


@dataclass(frozen=True)
class JobContext:
    """What every preview job of one run shares.

    Attributes:
        alias: The project.
        branch_id: The preview dev branch.
        run_job: :meth:`JobService.run_job` (injected for tests).
        job_url: Builds the Keboola UI link of a job ID.
        deadline: ``time.monotonic()`` value after which no job starts.
        clock: ``time.monotonic`` (injected for tests).
    """

    alias: str
    branch_id: int
    run_job: Callable[..., dict[str, Any]]
    job_url: Callable[[str], str]
    deadline: float
    clock: Callable[[], float] = time.monotonic


def run_preview_job(
    ctx: JobContext, target: PreviewTarget, config_id: str, *, first: bool = False
) -> JobRun:
    """Run one config in the preview branch and wait for it, within the time left.

    A job that does not finish in time keeps running (``kill_on_timeout`` is
    off): the result names it with status ``timeout``. A config whose time ran
    out before it started is ``not_started``. The *first* job always starts and
    gets at least :data:`PREVIEW_MIN_JOB_SECONDS`: the branch and the push
    already happened, so a preview never ends without running anything.
    Never raises for a job error.
    """
    run = JobRun(
        config=target.label,
        name=target.name,
        component_id=target.component_id,
        config_id=config_id,
        status="not_started",
    )
    remaining = ctx.deadline - ctx.clock()
    if first:
        remaining = max(remaining, PREVIEW_MIN_JOB_SECONDS)
    elif remaining < PREVIEW_MIN_JOB_SECONDS:
        run.error_code = str(ErrorCode.QUEUE_JOB_TIMEOUT)
        run.message = "Not started: the --timeout of the preview ran out."
        return run
    try:
        job = ctx.run_job(
            alias=ctx.alias,
            component_id=target.component_id,
            config_id=config_id,
            wait=True,
            timeout=remaining,
            branch_id=ctx.branch_id,
            log_tail_lines=0,
            kill_on_timeout=False,
        )
    except KeboolaApiError as exc:
        return _failed_run(ctx, run, exc)
    _fill_from_job(ctx, run, job)
    return run


def _failed_run(ctx: JobContext, run: JobRun, exc: KeboolaApiError) -> JobRun:
    """The run of a job that failed, timed out or could not start."""
    run.status = "error"
    failed_job = getattr(exc, "failed_job", None)
    if isinstance(failed_job, dict):
        _fill_from_job(ctx, run, failed_job)
    job_id = run.job_id or str((exc.details or {}).get("job_id") or "")
    if job_id and not run.job_id:
        run.job_id = job_id
        run.url = ctx.job_url(job_id)
    run.error_code = str(exc.error_code or ErrorCode.API_ERROR)
    if exc.error_code == ErrorCode.QUEUE_JOB_TIMEOUT:
        run.status = "timeout"
        run.message = (
            "Still running when the preview's time ran out. It keeps running in the "
            f"preview branch (kbagent never kills it): kbagent job detail --project {ctx.alias} --job-id {job_id}"
        )
    else:
        run.message = exc.message
    return run


def _fill_from_job(ctx: JobContext, run: JobRun, job: dict[str, Any]) -> None:
    run.job_id = str(job.get("id") or "")
    run.status = str(job.get("status") or "unknown")
    duration = job.get("durationSeconds")
    run.duration_seconds = float(duration) if isinstance(duration, int | float) else None
    run.url = ctx.job_url(run.job_id) if run.job_id else ""
    run.reported_tables = job_output_tables(job)
    if run.status not in _FINISHED_OK:
        run.error_code = run.error_code or str(ErrorCode.QUEUE_JOB_FAILED)
        result = job.get("result")
        message = result.get("message") if isinstance(result, dict) else None
        run.message = run.message or str(message or f"The job ended with status {run.status}.")


def job_output_tables(job: dict[str, Any]) -> list[str]:
    """Table IDs a finished job reports in ``result.output.tables``."""
    result = job.get("result")
    output = result.get("output") if isinstance(result, dict) else None
    tables = output.get("tables") if isinstance(output, dict) else None
    if not isinstance(tables, list):
        return []
    return [str(t["id"]) for t in tables if isinstance(t, dict) and t.get("id")]


MAX_ROWS = 20
MAX_COLUMNS = 8


def table_row_counts(
    client: Any, table_ids: list[str], branch_id: int, *, alias: str, storage: Any = None
) -> list[dict[str, Any]]:
    """Read both counts immediately after each job. Only a production 404 means new."""
    counts: list[dict[str, Any]] = []
    if not table_ids:
        return counts
    try:
        branched = client.has_feature(STORAGE_BRANCHES_FEATURE)
    except KeboolaApiError:
        branched = None
    for table_id in dict.fromkeys(table_ids):
        item: dict[str, Any] = {"table_id": table_id, "rows_count": None, "production_rows": None}
        counts.append(item)
        details = []
        for branch, key in ((None, "production_rows"), (branch_id, "rows_count")):
            try:
                detail = client.get_table_detail(table_id, branch_id=branch)
            except KeboolaApiError as exc:
                if branch is None and exc.status_code == 404:
                    item["production_rows"] = "new"
                if branch is not None:
                    item["error_code"] = str(exc.error_code)
                continue
            rows = detail.get("rowsCount") if isinstance(detail, dict) else None
            if type(rows) is int and rows >= 0:
                item[key] = rows
                details.append(detail)
        if not branched:
            item["rows_count"] = None
            item["reason"] = (
                "This project lacks branched storage. The outputs cannot be compared."
                if branched is False
                else "Could not verify branched storage. The outputs cannot be compared."
            )
        elif storage is not None:
            if len(details) != 2:
                item["reason"] = "Two readable tables are required."
            elif any(
                d["rowsCount"] > MAX_ROWS or len(d.get("columns") or []) > MAX_COLUMNS
                for d in details
            ):
                item["reason"] = "Values require at most 20 rows and 8 columns in each table."
            elif not all(d.get("columns") for d in details):
                item["reason"] = "Column names are unavailable."
            else:
                try:
                    item["values"] = _compare(storage, alias, table_id, branch_id, details)
                except (KeboolaApiError, OSError, ValueError, csv.Error):
                    item["reason"] = "Could not read both tables completely."
    return counts


def _compare(
    storage: Any, alias: str, table_id: str, branch_id: int, details: list[dict[str, Any]]
) -> dict[str, Any]:
    columns = list(dict.fromkeys([*details[0]["columns"], *details[1]["columns"]]))
    tables = []
    with tempfile.TemporaryDirectory(prefix="kbagent-values-") as directory:
        for branch, detail in zip((0, branch_id), details, strict=True):
            path = Path(directory) / f"{branch}.csv"
            storage.download_table(
                alias,
                table_id,
                output_path=str(path),
                branch_id=branch,
                columns=detail["columns"],
                limit=MAX_ROWS + 1,
            )
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.reader(stream, strict=True)
                if next(reader, None) != detail["columns"]:
                    raise ValueError
                rows = []
                for row in reader:
                    values = dict(zip(detail["columns"], row, strict=True))
                    rows.append([values.get(col) for col in columns])
            if len(rows) != detail["rowsCount"]:
                raise ValueError
            tables.append(rows)
    primary = details[0].get("primaryKey") or details[1].get("primaryKey") or columns[:1]
    indices = [columns.index(col) for col in primary]

    def key(row: list[str | None]) -> tuple[str | None, ...]:
        return tuple(row[i] for i in indices)

    unique = all(all(col in d["columns"] for col in primary) for d in details) and all(
        len(set(map(key, table))) == len(table) for table in tables
    )
    if (
        not any(d.get("primaryKey") for d in details)
        and details[0]["columns"][0] != details[1]["columns"][0]
    ):
        unique = False
    before, after = tables
    remaining = {key(row): row for row in after} if unique else {}
    output = []
    for row in before:
        other = remaining.pop(key(row), None)
        cells = []
        for i, col in enumerate(columns):
            old = display_value(row[i], col)
            if other is not None and row[i] != other[i]:
                old += " -> " + display_value(other[i], col)
            cells.append(old)
        output.append(
            ["Removed" if other is None else "Unchanged" if row == other else "Changed", *cells]
        )
    for row in remaining.values() if unique else after:
        output.append(["Added", *(display_value(row[i], col) for i, col in enumerate(columns))])
    return {"columns": [display_value(col) for col in columns], "rows": output}
