"""``kbagent sync report``: who changes what, how often, and what breaks (#1065).

Answers a leadership question from two sources:

- the git history of a sync tree (activity per author and folder, Drift PRs,
  break-glass writes, flows nobody has touched), read locally by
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
from ..sync.branch_scope import branch_tree_path, entry_tree, promoted_from
from ..sync.code_extraction import DESCRIPTION_FILENAME
from ..sync.manifest import Manifest, load_manifest
from ._sync_project_guard import load_project_manifest
from ._sync_report_sources import (
    Commit,
    Runner,
    last_commit_date,
    parse_time,
    read_break_glass,
    read_drift_prs,
    read_git_history,
)
from .base import BaseService, ClientFactory
from .flow_service import _parse_configuration
from .job_service import JobService

FLOW_COMPONENT_ID = "keboola.flow"
SCHEDULER_COMPONENT_ID = "keboola.scheduler"
CONFIG_FILENAME = "_config.yml"
ROOT_FOLDER = "(root)"
# Versions are listed newest first, 100 per page; a failed job almost always
# ran a recent version, so a few pages are enough and bound the calls.
VERSION_PAGE_SIZE = 100
VERSION_MAX_PAGES = 5
_PR_IN_DESCRIPTION = re.compile(
    r"\bPR #(?P<number>\d+)(?:\s+(?P<sha>[0-9a-f]{7,40}))?(?:\s+by\s+(?P<login>[^\s:]+))?"
)


@dataclass(frozen=True)
class ReportOptions:
    """What ``sync report`` reads.

    Attributes:
        project_root: The sync directory (holds ``.keboola/manifest.json``).
        alias: Project for the Keboola sections; None skips them.
        since_days: Length of the window in days, ending now.
        stale_days: A flow without a commit for this many days counts as stale.
    """

    project_root: Path
    alias: str | None
    since_days: int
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
        since = now - timedelta(days=options.since_days)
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
        if drift_prs.unavailable_reason:
            warnings.append(
                {
                    "code": "GH_UNAVAILABLE",
                    "message": f"Drift PRs on GitHub not counted ({drift_prs.unavailable_reason}); "
                    "the drift section counts git commits only.",
                }
            )
        break_glass = read_break_glass(root, since)
        if break_glass.invalid_lines:
            warnings.append(
                {
                    "code": "BREAK_GLASS_LOG_INVALID_LINES",
                    "message": f"{break_glass.invalid_lines} line(s) of .keboola/break-glass.log "
                    "are not a JSON object with a readable time; they were skipped.",
                }
            )

        report: dict[str, Any] = {
            "directory": str(root),
            "project_alias": options.alias,
            "project_id": manifest.project.id,
            "window": {
                "since_days": options.since_days,
                "from": since.isoformat(),
                "to": now.isoformat(),
            },
            "activity": _activity(manifest, history.commits, history.merges),
            "drift": _drift(history.commits, history.merges, drift_prs),
            "break_glass": {
                "log_present": break_glass.present,
                "count": len(break_glass.entries),
                "entries": break_glass.entries,
            },
        }
        report["activity"]["git_available"] = history.unavailable_reason is None

        flows = _production_flows(manifest, root)
        stale_flows = (
            []
            if history.unavailable_reason
            else self._stale_flows(root, flows, now - timedelta(days=options.stale_days))
        )
        report["unowned"] = {
            "stale_days": options.stale_days,
            "flows_checked": len(flows),
            "stale_flows_checked": history.unavailable_reason is None,
            "stale_flows": stale_flows,
            "untriggered_flows": [],
            "triggers_checked": False,
            "cross_project_triggers_checked": False,
        }
        report["failures"] = {"checked": False, "jobs": [], "truncated": False}

        if options.alias:
            self._remote_sections(options.alias, since, flows, report, errors)
        else:
            warnings.append(
                {
                    "code": "NO_PROJECT",
                    "message": "No project chosen (pass --project, or run 'kbagent project use'); "
                    "failed jobs and flows without a schedule or trigger were not checked.",
                }
            )
        report["warnings"] = warnings
        report["errors"] = errors
        return report

    def _stale_flows(
        self, root: Path, flows: list[_TreeFlow], cutoff: datetime
    ) -> list[dict[str, Any]]:
        """Flows with no commit since ``cutoff`` AND no description."""
        stale: list[dict[str, Any]] = []
        for flow in flows:
            if flow.has_description:
                continue
            last = last_commit_date(root, flow.path, self._runner)
            if last is None or last < cutoff:
                stale.append(
                    {
                        **flow.identity(),
                        "last_commit": last.isoformat() if last else None,
                    }
                )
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
        failures = self._failures(alias, since, errors)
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
        self, alias: str, since: datetime, errors: list[dict[str, str]]
    ) -> dict[str, Any] | None:
        """Jobs in error in the window, each joined to the PR that made the version that ran."""
        listing = JobService(self._config_store, self._client_factory).list_jobs(
            aliases=[alias],
            status="error",
            limit=MAX_JOB_LIMIT,
            sort_by="createdTime",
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
        finally:
            client.close()
        return {
            "checked": True,
            "jobs": jobs,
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
            if isinstance(trigger, dict):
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
    return parse_time(job.get("createdTime")) or parse_time(job.get("startTime"))


class _VersionLookup:
    """Reads configuration versions once per configuration and joins jobs to them."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._cache: dict[tuple[str, str, str], list[dict[str, Any]] | str] = {}

    def join(self, job: dict[str, Any]) -> dict[str, Any]:
        component = str(job.get("component") or "")
        config = str(job.get("config") or job.get("configId") or "")
        raw_version = job.get("configVersion")
        branch = job.get("branchId")
        result = job.get("result") if isinstance(job.get("result"), dict) else {}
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
            entry["pr_reason"] = "the job records no configuration version"
            return entry
        found = self._find(component, config, branch, version)
        if isinstance(found, str):
            entry["pr_reason"] = found
            return entry
        description = str(found.get("changeDescription") or "")
        entry["change_description"] = description
        creator = found.get("creatorToken") if isinstance(found.get("creatorToken"), dict) else {}
        entry["version_author"] = (creator or {}).get("description")
        match = _PR_IN_DESCRIPTION.search(description)
        if match:
            entry["pr"] = int(match.group("number"))
            entry["pr_commit"] = match.group("sha")
            entry["pr_author"] = match.group("login")
        else:
            entry["pr_reason"] = (
                "the version's change description names no PR (changed outside git)"
            )
        return entry

    def _find(self, component: str, config: str, branch: Any, version: int) -> dict[str, Any] | str:
        """The version dict, or a reason why it could not be read."""
        branch_id = int(branch) if isinstance(branch, int | str) and str(branch).isdigit() else None
        key = (component, config, str(branch_id or "default"))
        cached = self._cache.get(key)
        if cached is None:
            cached = self._list(component, config, branch_id)
            self._cache[key] = cached
        if isinstance(cached, str):
            return cached
        for item in cached:
            if str(item.get("version")) == str(version):
                return item
        if len(cached) >= VERSION_PAGE_SIZE * VERSION_MAX_PAGES:
            return f"version {version} is older than the {len(cached)} newest versions read"
        return f"version {version} is not in the configuration's version list"

    def _list(
        self, component: str, config: str, branch_id: int | None
    ) -> list[dict[str, Any]] | str:
        versions: list[dict[str, Any]] = []
        try:
            for page in range(VERSION_MAX_PAGES):
                batch = self._client.list_config_versions(
                    component,
                    config,
                    branch_id=branch_id,
                    limit=VERSION_PAGE_SIZE,
                    offset=page * VERSION_PAGE_SIZE,
                )
                versions.extend(batch)
                if len(batch) < VERSION_PAGE_SIZE:
                    break
        except KeboolaApiError as exc:
            return f"configuration versions could not be read ({exc.error_code}: {exc.message})"
        return versions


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
        for prefix, identity in self._prefixes:
            if path == prefix or path.startswith(f"{prefix}/"):
                return identity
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
