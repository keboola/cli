"""``kbagent sync report``: who changes what, how often, and what breaks (#1065).

Answers a leadership question from two sources:

- the git history of a sync tree (activity per author and folder, Drift PRs,
  direct writes, flows nobody has touched), read locally by
  :mod:`._sync_report_sources`;
- Keboola (failed jobs joined to the configuration version that ran, flows
  without a schedule or trigger), read with the project token.

Commit counts are activity, never productivity: the report labels them so.
Without a project (none registered, or several and none active) the Keboola
sections are skipped with a warning and the git sections still run. A failed
Keboola read is reported in ``errors[]`` and the command exits 1 after the
whole report (INV-3), so a partial report is never mistaken for a clean one.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import yaml

from ..config_store import ConfigStore
from ..constants import MAX_JOB_LIMIT
from ..errors import ErrorCode, KeboolaApiError
from ..sync.apply_receipt import list_receipts
from ..sync.branch_scope import branch_tree_path, entry_tree, promoted_from
from ..sync.code_extraction import DESCRIPTION_FILENAME
from ..sync.coverage import COVERAGE_LINE
from ..sync.manifest import Manifest, ManifestNaming, load_manifest
from . import _sync_credentials as credentials
from . import _sync_report_evidence as evidence
from ._change_actor import apply_attribution
from ._sync_owners import report_ownership
from ._sync_project_guard import load_project_manifest
from ._sync_report_sources import (
    GH_PR_LIMIT,
    Commit,
    Runner,
    is_shallow,
    last_commit_dates,
    last_drift_success,
    parse_time,
    read_direct_writes,
    read_drift_prs,
    read_git_history,
)
from ._sync_stopped import stopped_prs
from ._sync_undecided import undecided
from .base import BaseService, ClientFactory
from .flow_service import _parse_configuration
from .job_service import JobService

FLOW_COMPONENT_ID = "keboola.flow"
SCHEDULER_COMPONENT_ID = "keboola.scheduler"
CONFIG_FILENAME = "_config.yml"
ROOT_FOLDER = "(root)"
# Version reads of one report run, across every configuration. A window with
# hundreds of failed jobs of different configurations must not turn one report
# into hundreds of API calls; past the budget a job gets a pr_reason instead.
VERSION_CALL_BUDGET = 50
# `PR #N <sha> by <login>: <title>`, or for an apply of several merged PRs (W14)
# `PRs #41, #42 <sha> by alice, bob: <title>; <title>`.
_PR_IN_DESCRIPTION = re.compile(
    r"\bPRs? #(?P<number>\d+)(?P<more>(?:,\s*#\d+)*)(?:\s+(?P<sha>[0-9a-f]{7,40}))?"
    r"(?:\s+by\s+(?P<login>[^\s:,]+(?:,\s*[^\s:,]+)*))?"
)


@dataclass(frozen=True)
class ReportOptions:
    """What ``sync report`` reads.

    Attributes:
        project_root: The sync directory (holds ``.keboola/manifest.json``).
        alias: Project for the Keboola sections; None skips them.
        days: Length of the window in days, ending now.
        stale_days: A flow without a commit for this many days counts as stale.
    """

    project_root: Path
    alias: str | None
    days: int
    stale_days: int


class SyncReportService(BaseService):
    """Builds the ``sync report`` data. Local programs and the clock are injectable for tests."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(config_store, client_factory)
        self._runner = runner
        self._now = now or (lambda: datetime.now(UTC))

    def build_report(self, options: ReportOptions) -> dict[str, Any]:
        """Build the report.

        Returns:
            The report dict, with ``warnings`` (``{code, message}``: a section
            that degraded) and ``errors`` (``{section, error_code, message}``:
            a Keboola read that failed).

        Raises:
            FileNotFoundError: ``project_root`` has no manifest.
            ConfigError: the tree belongs to another project than ``alias``.
        """
        root = options.project_root
        if options.alias:
            project = self.resolve_projects([options.alias])[options.alias]
            manifest = load_project_manifest(cast(Any, self), options.alias, project, root)
        else:
            manifest = load_manifest(root)
        now = self._now()
        since = now - timedelta(days=options.days)
        warnings: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []

        history = read_git_history(root, since, self._runner)
        if history.unavailable_reason:
            warnings.append(
                {
                    "code": "GIT_HISTORY_UNAVAILABLE",
                    "message": f"Git history not read ({history.unavailable_reason}); "
                    "the activity, drift and stale-flow sections are empty.",
                }
            )
        drift_prs = read_drift_prs(root, since, self._runner)
        if drift_prs.limit_reached:
            warnings.append(
                {
                    "code": "GH_PR_LIMIT_REACHED",
                    "message": f"gh pr list returned its limit of {GH_PR_LIMIT} Drift PRs; "
                    "older Drift PRs were not counted.",
                }
            )
        if drift_prs.unavailable_reason:
            warnings.append(
                {
                    "code": "GH_UNAVAILABLE",
                    "message": f"Drift PRs on GitHub not counted ({drift_prs.unavailable_reason}); "
                    "the drift section counts git commits only.",
                }
            )
        direct_writes = read_direct_writes(root, since)
        if direct_writes.unreadable_reason:
            warnings.append(
                {
                    "code": "DIRECT_WRITES_LOG_UNREADABLE",
                    "message": ".keboola/direct-writes.log could not be read "
                    f"({direct_writes.unreadable_reason}); direct writes are not reported.",
                }
            )
        if direct_writes.invalid_lines:
            warnings.append(
                {
                    "code": "DIRECT_WRITES_LOG_INVALID_LINES",
                    "message": f"{direct_writes.invalid_lines} line(s) of .keboola/direct-writes.log "
                    "are not a JSON object with a readable time; they were skipped.",
                }
            )

        report: dict[str, Any] = {
            "directory": str(root),
            "project_alias": options.alias,
            "project_id": manifest.project.id,
            # What PR mode covers (W19): auditable by convention, not enforced.
            "coverage": COVERAGE_LINE,
            "window": {
                "days": options.days,
                "from": since.isoformat(),
                "to": now.isoformat(),
            },
            "activity": _activity(manifest, history.commits, history.merges),
            "drift": _drift(history.commits, history.merges, drift_prs),
            "direct_writes": {
                "log_present": direct_writes.present,
                "count": len(direct_writes.entries),
                "entries": direct_writes.entries,
            },
        }
        try:
            checked = last_drift_success(root, self._runner)
        except (OSError, ValueError, subprocess.SubprocessError, OverflowError):
            checked = None
            freshness = "unknown"
        else:
            freshness = "never"
            if checked is not None:
                freshness = "stale" if now - checked > timedelta(hours=24) else "fresh"
        report["drift"]["last_success_at"] = checked.isoformat() if checked else None
        report["drift"]["freshness"] = freshness
        if freshness != "fresh":
            message = {
                "never": "No successful drift check found.",
                "unknown": "Last successful drift check unknown. Check gh and GitHub Actions access.",
                "stale": "Last successful drift check is more than 24 hours old.",
            }[freshness]
            warnings.append(
                {
                    "code": f"DRIFT_{freshness.upper()}",
                    "message": message + " Run kbagent-drift.yml manually for an immediate check.",
                }
            )
        report["activity"]["git_available"] = history.unavailable_reason is None

        def production_diff() -> dict[str, Any]:
            from .sync_service import SyncService

            assert options.alias
            return SyncService(self._config_store, self._client_factory).diff(
                options.alias, root, unlinked_production=True
            )

        report["undecided_drift"] = undecided(
            root, manifest, drift_prs.records, production_diff if options.alias else None, warnings
        )
        report["existing_plaintext_credentials"] = credentials.existing(root, manifest)
        report["stopped_before_production"] = stopped_prs(root, since, now, self._runner, warnings)
        report["apply_evidence"] = _apply_evidence(root, since, manifest, self._runner)
        flows = _production_flows(manifest, root)
        stale_flows = None
        if history.unavailable_reason is None:
            stale_flows = self._stale_flows(
                root, flows, now - timedelta(days=options.stale_days), warnings
            )
        report["unowned"] = {
            "stale_days": options.stale_days,
            "flows_checked": len(flows),
            "stale_flows_checked": stale_flows is not None,
            "stale_flows": stale_flows or [],
            "untriggered_flows": [],
            "triggers_checked": False,
            "cross_project_triggers_checked": False,
        }
        report["failures"] = {"checked": False, "jobs": [], "truncated": False}

        if options.alias:
            self._remote_sections(options.alias, since, flows, report, errors)
            if report["failures"].get("version_budget_reached"):
                warnings.append(
                    {
                        "code": "VERSION_READ_BUDGET_REACHED",
                        "message": f"Configuration versions were read {VERSION_CALL_BUDGET} "
                        "times, the limit of one report; the remaining failed jobs have no PR "
                        "(see pr_reason). Shorten --days.",
                    }
                )
        else:
            warnings.append(
                {
                    "code": "NO_PROJECT",
                    "message": "No project chosen (pass --project, or run 'kbagent project use'); "
                    "failed jobs and flows without a schedule or trigger were not checked.",
                }
            )
        # Per team / service, and flows no OWNERS.yml rule owns (W25).
        report["ownership"] = report_ownership(
            root, manifest, report, [flow.identity() for flow in flows], warnings
        )
        report["warnings"] = warnings
        report["errors"] = errors
        return report

    def _stale_flows(
        self,
        root: Path,
        flows: list[_TreeFlow],
        cutoff: datetime,
        warnings: list[dict[str, str]],
    ) -> list[dict[str, Any]] | None:
        """Flows with no commit since ``cutoff`` AND no description; None when unknown.

        Unknown (with a warning) when the history is cut by a shallow clone or
        git fails: a flow is never reported stale because history was missing.
        """
        if is_shallow(root, self._runner):
            warnings.append(
                {
                    "code": "GIT_SHALLOW_CLONE",
                    "message": "The git history is shallow (cut at a depth), so activity may be "
                    "incomplete and stale flows are not reported. Fetch the full history "
                    "(git fetch --unshallow; in GitHub Actions checkout with fetch-depth: 0).",
                }
            )
            return None
        candidates = [flow for flow in flows if not flow.has_description]
        last = last_commit_dates(root, [flow.path for flow in candidates], self._runner)
        if last.unavailable_reason:
            warnings.append(
                {
                    "code": "STALE_FLOWS_UNKNOWN",
                    "message": f"Last commit of each flow not read ({last.unavailable_reason}); "
                    "stale flows are not reported.",
                }
            )
            return None
        stale: list[dict[str, Any]] = []
        for flow in candidates:
            when = last.dates.get(flow.path)
            if when is None or when < cutoff:
                stale.append({**flow.identity(), "last_commit": when.isoformat() if when else None})
        return stale

    def _remote_sections(
        self,
        alias: str,
        since: datetime,
        flows: list[_TreeFlow],
        report: dict[str, Any],
        errors: list[dict[str, str]],
    ) -> None:
        """Fill ``failures`` and ``unowned.untriggered_flows`` from Keboola."""
        failures = self._failures(alias, since, errors, report["apply_evidence"])
        if failures is not None:
            report["failures"] = failures
        if not flows:
            report["unowned"]["triggers_checked"] = True
            return
        try:
            started = self._started_flow_ids(alias)
        except KeboolaApiError as exc:
            errors.append(_section_error("untriggered_flows", exc))
            return
        report["unowned"]["triggers_checked"] = True
        report["unowned"]["untriggered_flows"] = [
            flow.identity() for flow in flows if flow.config_id not in started
        ]

    def _failures(
        self,
        alias: str,
        since: datetime,
        errors: list[dict[str, str]],
        applies: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Jobs in error in the window, each joined to the PR that made the version that ran."""
        listing = JobService(self._config_store, self._client_factory).list_jobs(
            aliases=[alias],
            status="error",
            limit=MAX_JOB_LIMIT,
            # Newest-ENDED first: a job created before the window that failed
            # inside it is still in the first page.
            sort_by="endTime",
            sort_order="desc",
        )
        for err in listing.get("errors", []):
            errors.append(
                {
                    "section": "failures",
                    "error_code": str(err.get("error_code", ErrorCode.API_ERROR)),
                    "message": str(err.get("message", "")),
                }
            )
        if listing.get("errors"):
            return None
        raw_jobs = listing.get("jobs", [])
        in_window = [j for j in raw_jobs if (_job_time(j) or since) >= since]
        project = self.resolve_projects([alias])[alias]
        client = self._client_factory(project.stack_url, project.token)
        versions = _VersionLookup(client)
        try:
            jobs = [versions.join(job) for job in in_window]
            versions.check_writes(applies)
        finally:
            client.close()
        errors.extend(versions.errors)
        return {
            "checked": True,
            "jobs": jobs,
            "version_budget_reached": versions.budget_reached,
            # A full page whose oldest job is still in the window may hide more.
            "truncated": len(raw_jobs) >= MAX_JOB_LIMIT and len(in_window) == len(raw_jobs),
        }

    def _started_flow_ids(self, alias: str) -> set[str]:
        """IDs of flows a production cron schedule or table trigger starts (as ``flow triggers``)."""
        project = self.resolve_projects([alias])[alias]
        client = self._client_factory(project.stack_url, project.token)
        try:
            schedules = _not_found_is_empty(
                lambda: client.list_component_configs(SCHEDULER_COMPONENT_ID)
            )
            triggers = _not_found_is_empty(client.list_triggers)
        finally:
            client.close()
        started: set[str] = set()
        for sched in schedules:
            target = _parse_configuration(sched.get("configuration")).get("target") or {}
            if target.get("componentId") == FLOW_COMPONENT_ID:
                started.add(str(target.get("configurationId", "")))
        for trigger in triggers:
            # A table trigger of another component with the same config id (a
            # legacy `orchestration`, an extractor) does not start this flow.
            if isinstance(trigger, dict) and trigger.get("component") == FLOW_COMPONENT_ID:
                started.add(str(trigger.get("configurationId", "")))
        return started


@dataclass(frozen=True)
class _TreeFlow:
    config_id: str
    name: str
    path: str
    has_description: bool

    def identity(self) -> dict[str, Any]:
        return {"config_id": self.config_id, "name": self.name, "path": self.path}


def _production_flows(manifest: Manifest, root: Path) -> list[_TreeFlow]:
    """The keboola.flow configs of the production tree, with name and description from disk."""
    tree = branch_tree_path(manifest, None)
    flows: list[_TreeFlow] = []
    for cfg in manifest.configurations:
        if cfg.component_id != FLOW_COMPONENT_ID or promoted_from(cfg) is not None:
            continue
        if entry_tree(manifest, cfg) != tree:
            continue
        path = f"{tree}/{cfg.path}"
        flows.append(
            read_flow_files(root, _TreeFlow(cfg.id, cfg.path.rsplit("/", 1)[-1], path, False))
        )
    return flows


def _not_found_is_empty(call: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    try:
        return call()
    except KeboolaApiError as exc:
        if exc.error_code == ErrorCode.NOT_FOUND:
            return []
        raise


def _section_error(section: str, exc: KeboolaApiError) -> dict[str, str]:
    return {"section": section, "error_code": str(exc.error_code), "message": exc.message}


def _job_time(job: dict[str, Any]) -> datetime | None:
    """When the job failed: its end, else its start, else its creation."""
    for key in ("endTime", "startTime", "createdTime"):
        when = parse_time(job.get(key))
        if when is not None:
            return when
    return None


class _VersionLookup:
    """Joins jobs to the configuration version each one ran.

    One ``GET .../versions/{version}`` per configuration version, cached, at
    most ``VERSION_CALL_BUDGET`` per report. A failed read is an ``errors``
    entry, once per configuration, and no further version of that
    configuration is read; a 404 (the configuration or the version was
    deleted since) is a reason, not an error.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self._versions: dict[tuple[str, str, str, int], dict[str, Any] | str] = {}
        self._failed_configs: dict[tuple[str, str, str], str] = {}
        self.calls = 0
        self.budget_reached = False
        self.errors: list[dict[str, str]] = []

    def join(self, job: dict[str, Any]) -> dict[str, Any]:
        component = str(job.get("component") or "")
        config = str(job.get("config") or job.get("configId") or "")
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
        # The Queue API records the version a job ran in result.configVersion;
        # a top-level configVersion is read only as a fallback.
        raw_version = (result or {}).get("configVersion", job.get("configVersion"))
        branch = job.get("branchId")
        entry: dict[str, Any] = {
            "job_id": str(job.get("id", "")),
            "component_id": component,
            "config_id": config,
            "config_version": raw_version,
            "branch_id": branch,
            "created": job.get("createdTime"),
            "message": (result or {}).get("message"),
            "pr": None,
            "change_description": None,
            "version_author": None,
            "pr_reason": None,
        }
        if not component or not config:
            entry["pr_reason"] = "the job ran no stored configuration"
            return entry
        try:
            version = int(str(raw_version))
        except ValueError:
            entry["config_version"] = None
            entry["pr_reason"] = "the job records no configuration version"
            return entry
        found = self._find(component, config, branch, version)
        if isinstance(found, str):
            entry["pr_reason"] = found
            return entry
        description = str(found.get("changeDescription") or "")
        entry["change_description"] = description
        entry["actor"] = apply_attribution(description)
        creator = found.get("creatorToken") if isinstance(found.get("creatorToken"), dict) else {}
        entry["version_author"] = (creator or {}).get("description")
        match = _PR_IN_DESCRIPTION.search(description)
        if match:
            entry["pr"] = int(match.group("number"))
            more = [int(n) for n in re.findall(r"#(\d+)", match.group("more") or "")]
            if more:
                entry["prs"] = [entry["pr"], *more]
            entry["pr_commit"] = match.group("sha")
            entry["pr_author"] = match.group("login")
        else:
            entry["pr_reason"] = "the version's change description names no PR"
        return entry

    def check_writes(self, applies: list[dict[str, Any]]) -> None:
        """Cross-check recorded writes with Main using the same read budget as failed jobs."""
        for receipt in applies:
            for row in receipt["changes"]:
                number = row["written_version"]
                if (
                    row.get("history_reason")
                    or type(number) is not int
                    or number < 1
                    or row["has_error"]
                    or not row["component_id"]
                    or not row["config_id"]
                ):
                    continue
                actual = self._find(str(row["component_id"]), str(row["config_id"]), None, number)
                if isinstance(actual, str):
                    row["history_reason"] = actual
                    continue
                description = actual.get("changeDescription")
                if not description or not receipt["description"] or actual.get("version") is None:
                    continue
                same = (
                    str(actual["version"]) == str(number) and description == receipt["description"]
                )
                row["history_status"] = "matched" if same else "mismatch"

    def _find(self, component: str, config: str, branch: Any, version: int) -> dict[str, Any] | str:
        """The version dict, or a reason why there is none."""
        branch_id = int(branch) if isinstance(branch, int | str) and str(branch).isdigit() else None
        config_key = (component, config, str(branch_id or "default"))
        if config_key in self._failed_configs:
            return self._failed_configs[config_key]
        key = (*config_key, version)
        if key in self._versions:
            return self._versions[key]
        if self.calls >= VERSION_CALL_BUDGET:
            self.budget_reached = True
            return f"not looked up: the report read versions {VERSION_CALL_BUDGET} times already"
        self.calls += 1
        found = self._read(config_key, component, config, version, branch_id)
        self._versions[key] = found
        return found

    def _read(
        self,
        config_key: tuple[str, str, str],
        component: str,
        config: str,
        version: int,
        branch_id: int | None,
    ) -> dict[str, Any] | str:
        try:
            found = self._client.get_config_version(component, config, version, branch_id=branch_id)
        except KeboolaApiError as exc:
            if exc.error_code == ErrorCode.NOT_FOUND:
                return f"version {version} no longer exists (the configuration was deleted)"
            return self._fail(
                config_key, f"{exc.error_code}", f"versions of {component}/{config}: {exc.message}"
            )
        if not isinstance(found, dict):
            return self._fail(
                config_key,
                str(ErrorCode.API_ERROR),
                f"version {version} of {component}/{config}: the API did not answer an object",
            )
        return found

    def _fail(self, config_key: tuple[str, str, str], code: str, message: str) -> str:
        reason = f"configuration versions could not be read ({code})"
        self._failed_configs[config_key] = reason
        self.errors.append({"section": "failures", "error_code": code, "message": message})
        return reason


def _apply_evidence(
    root: Path, since: datetime, manifest: Manifest, runner: Runner
) -> list[dict[str, Any]]:
    """One row per apply. A batched receipt does not establish a single actor."""
    project_id = manifest.project.id
    rows = []
    # Newest receipts first. Earlier writes also lose their history on deletion.
    deleted: dict[tuple[str, str], str] = {}
    for path, receipt in reversed(list_receipts(root)):
        when = parse_time(receipt.get("finished_at") or receipt.get("started_at"))
        if when is None or when < since or str(receipt.get("project_id")) != str(project_id):
            continue
        actor = receipt.get("actor")
        changes = evidence.changes(receipt, str(branch_tree_path(manifest, None)), [])
        for change in changes:
            key = (str(change["component_id"]), str(change["config_id"]))
            if change.get("history_reason"):
                deleted[key] = change["history_reason"]
            elif key in deleted and not change["has_error"]:
                change["history_reason"] = deleted[key]
        rows.append(
            {
                "receipt": path.name,
                "changes": changes,
                "source_sha": receipt.get("source_sha"),
                "previous_source_sha": receipt.get("previous_source_sha"),
                "prs": receipt.get("included_prs"),
                "status": receipt.get("status"),
                "description": receipt.get("change_description"),
                "actor": actor
                if isinstance(actor, dict)
                else apply_attribution(receipt.get("change_description") or ""),
            }
        )
    evidence.confirm_later(root, str(branch_tree_path(manifest, None)), rows, runner)
    return rows


def _activity(manifest: Manifest, commits: list[Commit], merges: list[Commit]) -> dict[str, Any]:
    """Commits per author, per top-level folder and per configuration."""
    locate = _ConfigLocator(manifest)
    authors: Counter[tuple[str, str]] = Counter()
    folders: Counter[str] = Counter()
    configs: Counter[tuple[str, str, str]] = Counter()
    for commit in commits:
        authors[(commit.author, commit.email.lower())] += 1
        for folder in sorted({locate.folder(f) for f in commit.files}):
            folders[folder] += 1
        for cfg in {locate.config(f) for f in commit.files} - {None}:
            configs[cast(tuple[str, str, str], cfg)] += 1
    prs = _merged_prs(commits, merges)
    return {
        "note": "Activity, not productivity: commit counts measure change volume only.",
        "commits": len(commits),
        "merged_prs": prs,
        "authors": [
            {"author": name, "email": email, "commits": n}
            for (name, email), n in sorted(authors.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "folders": [
            {"folder": name, "commits": n}
            for name, n in sorted(folders.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "configs_touched": [
            {"component_id": comp, "config_id": cid, "path": path, "commits": n}
            for (comp, cid, path), n in sorted(configs.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
    }


def _merged_prs(commits: list[Commit], merges: list[Commit]) -> list[dict[str, Any]]:
    """PRs landed in the window: merge commits and squash commits that reference ``#N``."""
    seen: dict[int, dict[str, Any]] = {}
    for commit in [*merges, *commits]:
        number = commit.pr_number
        if number is None or number in seen:
            continue
        seen[number] = {
            "number": number,
            "subject": commit.subject,
            "sha": commit.sha,
            "author": commit.author,
            "date": commit.date,
            "drift": commit.is_drift,
        }
    epoch = datetime.min.replace(tzinfo=UTC)
    return sorted(seen.values(), key=lambda pr: parse_time(pr["date"]) or epoch, reverse=True)


def _drift(commits: list[Commit], merges: list[Commit], prs: Any) -> dict[str, Any]:
    """Drift commits and Drift PRs of the window, plus the GitHub label counts when known."""
    drift_prs = sorted(
        {c.pr_number for c in [*commits, *merges] if c.is_drift and c.pr_number is not None}
    )
    github: dict[str, Any] = {"checked": prs.checked}
    if prs.checked:
        github.update(
            open=prs.open,
            opened_in_window=prs.opened_in_window,
            merged_in_window=prs.merged_in_window,
            closed_unmerged_in_window=prs.closed_unmerged_in_window,
        )
    else:
        github["reason"] = prs.unavailable_reason
    return {
        "commits": sum(1 for c in commits if c.is_drift),
        "merged_prs": drift_prs,
        "github": github,
    }


class _ConfigLocator:
    """Maps a path in the sync directory to its folder and its configuration."""

    def __init__(self, manifest: Manifest) -> None:
        self._trees = sorted({b.path for b in manifest.branches if b.path}, key=len, reverse=True)
        prefixes: list[tuple[str, tuple[str, str, str]]] = []
        for cfg in manifest.configurations:
            if not cfg.path or promoted_from(cfg) is not None:
                continue
            path = f"{entry_tree(manifest, cfg)}/{cfg.path}"
            prefixes.append((path, (cfg.component_id, cfg.id, path)))
        self._prefixes = sorted(prefixes, key=lambda p: len(p[0]), reverse=True)
        # A config deleted since (or renamed) is not in the manifest any more,
        # but its old files still name it by the default layout
        # `{component_type}/{component_id}/{config_name}`: count those too.
        self._default_layout = manifest.naming.config == ManifestNaming().config

    def folder(self, path: str) -> str:
        """The top-level folder under the branch tree (component type), else of the path."""
        rest = path
        for tree in self._trees:
            if path.startswith(f"{tree}/"):
                rest = path[len(tree) + 1 :]
                break
        head, sep, _ = rest.partition("/")
        return head if sep else ROOT_FOLDER

    def config(self, path: str) -> tuple[str, str, str] | None:
        """``(component_id, config_id, path)`` of the config a file belongs to.

        A file of a config no longer in the manifest maps by the default
        layout, with an empty config id.
        """
        for prefix, identity in self._prefixes:
            if path == prefix or path.startswith(f"{prefix}/"):
                return identity
        if not self._default_layout:
            return None
        for tree in self._trees:
            if path.startswith(f"{tree}/"):
                parts = path[len(tree) + 1 :].split("/")
                if len(parts) >= 4:  # type / component / config / file
                    return (parts[1], "", f"{tree}/{'/'.join(parts[:3])}")
                return None
        return None


def read_flow_files(root: Path, flow: _TreeFlow) -> _TreeFlow:
    """``flow`` with the name and description read from its files under ``root``."""
    config_dir = root / flow.path
    name = flow.name
    has_description = False
    try:
        data = yaml.safe_load((config_dir / CONFIG_FILENAME).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        data = None
    if isinstance(data, dict):
        name = str(data.get("name") or name)
        has_description = bool(str(data.get("description") or "").strip())
    try:
        md = (config_dir / DESCRIPTION_FILENAME).read_text(encoding="utf-8")
    except OSError:
        md = ""
    return _TreeFlow(flow.config_id, name, flow.path, has_description or bool(md.strip()))
