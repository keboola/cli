"""The PR-mode team view behind ``kbagent serve --ui`` (#1065, owner decision D9).

A read-only "command center" for a Head of Data: who works on what in a
PR-mode tree and how it turned out. It adds no new data source; it
joins the ones PR mode already has:

- GitHub through ``gh`` (pull requests with authors, reviews, labels and
  checks; runs of the apply and drift workflows) -- :mod:`._team_view_github`;
- ``sync report`` (git history, Drift PR counts, direct write log, failed
  Keboola jobs joined to the PR that made the version they ran);
- ``sync doctor`` (control health: required reviewers, branch protection,
  tokens, workflows, marker);
- the apply receipts in ``.keboola/receipts`` and Keboola's record of the
  last apply (``KBC.kbagent.applyReceipt``);
- ``OWNERS.yml`` (teams and services).

The tree is the one ``kbagent serve`` runs in: its working directory, or a
directory one level below it, holding ``.keboola/manifest.json`` with
``prMode: true``. Nothing is written anywhere; GitHub and Keboola reads are
cached for :data:`~..constants.PR_MODE_TEAM_VIEW_CACHE_SECONDS`.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config_store import ConfigStore
from ..constants import KEBOOLA_DIR_NAME, PR_MODE_TEAM_VIEW_CACHE_SECONDS
from ..errors import ConfigError, KeboolaApiError
from ..sync import apply_receipt as receipts
from ..sync.coverage import COVERAGE_LINE
from ..sync.git_utils import get_git_root
from ..sync.manifest import LegacyPrModeManifestError, Manifest, load_manifest
from ..sync.owners import load_owners
from . import _team_view_github as github
from . import _team_view_model as model
from ._change_status import receipt_summary
from ._doctor_github import host
from ._sync_apply_record import read_record
from ._sync_owners import tree_configs
from ._sync_report_sources import Runner, _run, read_git_history
from ._team_view_report import render_report
from .base import BaseService, ClientFactory
from .sync_doctor_service import SyncDoctorService
from .sync_report_service import ReportOptions, SyncReportService

MANIFEST = Path(KEBOOLA_DIR_NAME) / "manifest.json"
# `sync report`'s threshold for a stale flow; the team view does not show it.
_STALE_DAYS = 90
_CRON = re.compile(r"cron:\s*['\"]?(\S+)\s+(\S+)")
_READ_ERRORS = (KeboolaApiError, ConfigError, OSError, ValueError)
# A tree below the serve directory with a 1.5.0 beta manifest (key `gitops`).
LEGACY_TREE_CODE = "LEGACY_PR_MODE_MANIFEST"


def _reason(exc: Exception) -> str:
    return getattr(exc, "message", None) or str(exc) or type(exc).__name__


def _is_pr_mode(root: Path, legacy: list[Path] | None = None) -> bool:
    """Whether *root* is a PR-mode tree; a 1.5.0 beta manifest goes to *legacy* instead."""
    try:
        return bool(load_manifest(root).pr_mode)
    except LegacyPrModeManifestError:
        if legacy is not None:
            legacy.append(root)
        return False
    except (OSError, ValueError):
        return False


def find_trees(start: Path, legacy: list[Path] | None = None) -> list[Path]:
    """PR-mode sync trees at ``start`` or one directory below it, sorted by path.

    A tree whose manifest still has the 1.5.0 beta key ``gitops`` is skipped
    like an unreadable one and appended to *legacy*, so the caller can name it.
    """
    candidates = [start]
    with contextlib.suppress(OSError):
        candidates += sorted(
            p for p in start.iterdir() if p.is_dir() and not p.name.startswith(".")
        )
    return [p for p in candidates if (p / MANIFEST).is_file() and _is_pr_mode(p, legacy)]


def _legacy_repair(roots: list[Path]) -> str:
    """The message that names beta trees and the command that turns PR mode on again."""
    dirs = ", ".join(str(r) for r in roots)
    return (
        f"Skipped {dirs}: the manifest has the 1.5.0 beta key 'gitops'. Run 'kbagent sync "
        "init --project ALIAS --directory DIR --adopt-existing --pr-mode' there to turn PR "
        "mode on again."
    )


@dataclass(frozen=True)
class _Tree:
    root: Path
    git_root: Path | None
    manifest: Manifest
    alias: str | None


class TeamViewService(BaseService):
    """Builds the team view. The runner, the clock and the start directory are injectable."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
        now: Callable[[], datetime] | None = None,
        start_dir: Callable[[], Path] = Path.cwd,
        report_service: Any = None,
        doctor_service: Any = None,
    ) -> None:
        super().__init__(config_store, client_factory)
        self._runner = runner
        self._now = now or (lambda: datetime.now(UTC))
        self._start_dir = start_dir
        self._report = report_service or SyncReportService(
            config_store, client_factory, runner=runner
        )
        self._doctor = doctor_service or SyncDoctorService(
            config_store, client_factory, runner=runner
        )
        self._cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    # ---- public --------------------------------------------------------------

    def overview(self, days: int, refresh: bool = False) -> dict[str, Any]:
        """The team view for the last ``days`` days (cached; ``refresh`` reads again)."""
        start = self._start_dir()
        legacy: list[Path] = []
        trees = find_trees(start, legacy)
        if not trees:
            reason = (
                f"No PR-mode tree (.keboola/manifest.json with prMode: true) "
                f"in {start} or a directory below it. Start 'kbagent serve' in the repository "
                "of the tree."
            )
            return {
                "available": False,
                "reason": f"{reason} {_legacy_repair(legacy)}" if legacy else reason,
                "directory": str(start),
            }
        key = (str(trees[0]), days)
        with self._lock:
            hit = self._cache.get(key)
            if hit and not refresh and time.monotonic() - hit[0] < PR_MODE_TEAM_VIEW_CACHE_SECONDS:
                return {**hit[1], "cached": True}
        data = self._build(trees, days)
        if legacy:
            data["warnings"] = [
                *data.get("warnings", []),
                {"code": LEGACY_TREE_CODE, "message": _legacy_repair(legacy)},
            ]
        with self._lock:
            self._cache[key] = (time.monotonic(), data)
        return {**data, "cached": False}

    def report(self, days: int, refresh: bool = False) -> dict[str, Any]:
        """The leadership report (Markdown) of the same data as :meth:`overview`."""
        data = self.overview(days, refresh)
        if not data.get("available"):
            return {**data, "markdown": None}
        return {
            "available": True,
            "as_of": data["as_of"],
            "cached": data["cached"],
            "window": data["window"],
            "repository": data.get("repository"),
            "markdown": render_report(data),
        }

    # ---- reads ---------------------------------------------------------------

    def _alias_for(self, manifest: Manifest, warnings: list[dict[str, str]]) -> str | None:
        """The registered project whose ID and stack are the manifest's."""
        # The config directly: resolve_projects() would record every project
        # as a target of the request (Kbagent-Targets).
        try:
            projects = self._config_store.load().projects
        except ConfigError as exc:
            warnings.append({"code": "PROJECT_UNREADABLE", "message": f"The project registry could "
                             f"not be read ({exc.message}): Keboola parts are unknown."})  # fmt: skip
            return None
        matches = sorted(
            alias
            for alias, project in projects.items()
            if project.project_id == manifest.project.id
            and host(project.stack_url) == host(f"https://{manifest.project.api_host}")
        )
        if not matches:
            warnings.append({"code": "NO_PROJECT", "message": f"No registered project is "
                             f"{manifest.project.id} on {manifest.project.api_host}: Keboola jobs, "
                             "the apply record and project checks are unknown."})  # fmt: skip
            return None
        if len(matches) > 1:
            warnings.append({"code": "SEVERAL_ALIASES", "message": f"Project {manifest.project.id} is "
                             f"registered as {', '.join(matches)}; using {matches[0]}."})  # fmt: skip
        return matches[0]

    def _build(self, trees: list[Path], days: int) -> dict[str, Any]:
        root = trees[0]
        warnings: list[dict[str, str]] = []
        if len(trees) > 1:
            others = ", ".join(str(t) for t in trees[1:])
            warnings.append(
                {"code": "SEVERAL_TREES", "message": f"Showing {root}; also found {others}."}
            )
        manifest = load_manifest(root)
        tree = _Tree(root, get_git_root(root), manifest, self._alias_for(manifest, warnings))
        now = self._now()
        inputs = model.TeamInputs(now=now, since=now - timedelta(days=days))
        repo_dir = tree.git_root or root
        with ThreadPoolExecutor(max_workers=6) as pool:
            prs = pool.submit(github.read_pull_requests, repo_dir, self._runner)
            apply_runs = pool.submit(
                github.read_runs, repo_dir, github.APPLY_WORKFLOW, self._runner
            )
            drift_runs = pool.submit(
                github.read_runs, repo_dir, github.DRIFT_WORKFLOW, self._runner
            )
            report = pool.submit(self._read_report, tree, days)
            doctor = pool.submit(self._read_doctor, tree)
            record = pool.submit(self._read_apply_record, tree)
            history = pool.submit(read_git_history, root, inputs.since, self._runner)
        pr_result = prs.result()
        inputs.prs, inputs.prs_reason = pr_result.items, pr_result.unavailable_reason
        inputs.prs = self._scope_to_tree(tree, inputs, warnings)
        if pr_result.limit_reached:
            warnings.append({"code": "GH_PR_LIMIT_REACHED", "message": f"Only the newest "
                             f"{github.PR_LIMIT} pull requests were read."})  # fmt: skip
        inputs.apply_runs, inputs.drift_runs = apply_runs.result(), drift_runs.result()
        inputs.report, inputs.report_reason = report.result()
        inputs.doctor, inputs.doctor_reason = doctor.result()
        inputs.apply_record, inputs.apply_record_reason = record.result()
        inputs.drift_hourly = _drift_hourly(tree.git_root)
        inputs.receipts = [(path.name, data) for path, data in receipts.list_receipts(root)]
        inputs.receipts += _record_receipt(inputs.apply_record, inputs.receipts)
        inputs.identities = _identities(history.result().merges, inputs.prs)
        self._read_owners(tree, inputs, warnings)
        project = self._project_info(tree, warnings)
        inputs.ui_base = project["ui_url"] if project else None
        warnings += self._staleness(tree, inputs)
        warnings += (inputs.report or {}).get("warnings") or []

        changes = model.build_changes(inputs)
        glass = model.direct_writes_entries(inputs, changes)
        repository = (inputs.doctor or {}).get("repository")
        return {
            "available": True,
            "as_of": now.isoformat(),
            "directory": str(root),
            "repository": repository,
            "repository_url": f"https://github.com/{repository}" if repository else None,
            "base_branch": manifest.git_branching.default_branch or "main",
            "project": project,
            "window": {"days": days, "from": inputs.since.isoformat(), "to": now.isoformat()},
            "coverage": COVERAGE_LINE,
            "sources": model.build_sources(inputs),
            "controls": model.build_controls(inputs),
            "attention": model.build_attention(inputs, changes, glass),
            "people": model.build_people(inputs, changes, glass),
            "changes": changes,
            "direct_writes": glass,
            "unowned_configs": model.unowned_configs(inputs),
            "warnings": warnings,
        }

    def _scope_to_tree(
        self, tree: _Tree, inputs: model.TeamInputs, warnings: list[dict[str, str]]
    ) -> list[dict[str, Any]]:
        """The PRs of this tree: kbagent PRs, and others whose changed files touch the tree.

        A tree at the repository root owns every PR. In a subdirectory a PR
        that changed only other paths (a website, another tree) is dropped; one
        whose files could not be read stays, marked ``scope: unknown``.
        """
        rel = _tree_rel(tree)
        if rel == ".":
            return inputs.prs
        others = [
            pr
            for pr in inputs.prs
            if pr.get("kind") == "other" and model.in_period(pr, inputs.since)
        ]
        repo_dir = tree.git_root or tree.root
        with ThreadPoolExecutor(max_workers=8) as pool:
            files = dict(
                zip(
                    [pr["number"] for pr in others],
                    pool.map(
                        lambda pr: github.read_pr_files(repo_dir, pr["number"], self._runner),
                        others,
                    ),
                    strict=True,
                )
            )
        kept, unknown = [], 0
        for pr in inputs.prs:
            if pr.get("number") not in files:
                kept.append(pr)
                continue
            changed = files[pr["number"]]
            if changed is None:
                unknown += 1
                kept.append({**pr, "scope": "unknown"})
            elif github.touches_tree(changed, rel):
                kept.append(pr)
        if unknown:
            warnings.append({"code": "PR_SCOPE_UNKNOWN", "message": f"The changed files of {unknown} "
                             f"pull request(s) could not be read; they are shown although they may not "
                             f"touch {rel}/."})  # fmt: skip
        return kept

    def _read_report(self, tree: _Tree, days: int) -> tuple[dict[str, Any] | None, str | None]:
        options = ReportOptions(
            project_root=tree.root, alias=tree.alias, days=days, stale_days=_STALE_DAYS
        )
        try:
            return self._report.build_report(options), None
        except (*_READ_ERRORS, FileNotFoundError) as exc:
            return None, f"sync report failed: {_reason(exc)}"

    def _read_doctor(self, tree: _Tree) -> tuple[dict[str, Any] | None, str | None]:
        try:
            return self._doctor.run(tree.root, alias=tree.alias), None
        except _READ_ERRORS as exc:
            return None, f"sync doctor failed: {_reason(exc)}"

    def _read_apply_record(self, tree: _Tree) -> tuple[dict[str, Any] | None, str | None]:
        if tree.alias is None:
            return None, "no Keboola project registered for this tree"
        try:
            project = self.resolve_projects([tree.alias])[tree.alias]
            client = self._client_factory(project.stack_url, project.token)
            try:
                raw = read_record(client, _tree_rel(tree), tree.manifest.project.id)
            finally:
                client.close()
        except _READ_ERRORS as exc:
            return None, f"not read: {_reason(exc)}"
        if not raw:
            return None, "Keboola keeps no apply record for this tree"
        # The summary `change detail` uses, plus the compact record's no-op flag.
        return {**receipt_summary(None, raw), "no_op": bool(raw.get("no_op"))}, None

    @staticmethod
    def _read_owners(tree: _Tree, inputs: model.TeamInputs, warnings: list[dict[str, str]]) -> None:
        try:
            inputs.owners = load_owners(tree.root)
        except KeboolaApiError as exc:
            inputs.owners_reason = f"OWNERS.yml is invalid: {exc.message}"
            warnings.append({"code": "OWNERS_FILE_INVALID", "message": exc.message})
        inputs.tree_configs = tree_configs(tree.manifest)

    def _project_info(self, tree: _Tree, warnings: list[dict[str, str]]) -> dict[str, Any] | None:
        if tree.alias is None:
            return None
        try:
            project = self.resolve_projects([tree.alias])[tree.alias]
        except ConfigError as exc:
            warnings.append({"code": "PROJECT_UNREADABLE", "message": f"Project '{tree.alias}' "
                             f"could not be read ({exc.message}): Keboola links are unknown."})  # fmt: skip
            return None
        base = project.stack_url.rstrip("/")
        return {
            "alias": tree.alias,
            "id": tree.manifest.project.id,
            "name": project.project_name,
            "stack_url": base,
            "ui_url": f"{base}/admin/projects/{tree.manifest.project.id}",
        }

    def _staleness(self, tree: _Tree, inputs: model.TeamInputs) -> list[dict[str, str]]:
        """Warn when the local checkout (receipts come from it) is behind what is known."""
        warnings: list[dict[str, str]] = []
        base = tree.manifest.git_branching.default_branch or "main"
        if tree.git_root is not None:
            try:
                result = _run(
                    self._runner,
                    ["git", "rev-list", "--count", f"HEAD..origin/{base}"],
                    tree.git_root,
                )
                behind = int(result.stdout.strip()) if result.returncode == 0 else 0
            except (OSError, ValueError, subprocess.TimeoutExpired):
                behind = 0
            if behind:
                warnings.append({"code": "CHECKOUT_BEHIND", "message": f"The local checkout is {behind} "
                                 f"commit(s) behind origin/{base} (as last fetched): newer apply receipts "
                                 "are missing here. Run 'git pull'."})  # fmt: skip
        record = inputs.apply_record or {}
        local = [r for r in inputs.receipts if r[1].get("source") != "keboola_record"]
        names = {name for name, _ in local}
        shas = {str(r.get("source_sha")) for _, r in local}
        # A no-op apply commits no receipt (the record says `no_op`); any other
        # finished apply does, so its absence here means a stale checkout.
        # The compact record carries no configurations: never count them.
        finished = record.get("status") in ("ok", "partial", "failed", "recovered")
        missing = record.get("receipt") not in names and str(record.get("source_sha")) not in shas
        if record.get("receipt") and finished and not record.get("no_op") and missing:
            warnings.append({"code": "RECEIPTS_BEHIND_KEBOOLA", "message": f"Keboola recorded the apply "
                             f"{record['receipt']} ({record.get('finished_at')}), which is not in the local "
                             "checkout: pull the repository."})  # fmt: skip
        return warnings


def _record_receipt(
    record: dict[str, Any] | None, local: list[tuple[str, dict[str, Any]]]
) -> list[tuple[str, dict[str, Any]]]:
    """Keboola's record of the last apply as a receipt, when the checkout has no such file.

    An apply that changed nothing commits no state (and no receipt), so the
    record is the only evidence that the merge was applied.
    """
    if not record or not record.get("receipt") or record["receipt"] in {n for n, _ in local}:
        return []
    keys = ("receipt", "source_sha", "included_prs", "status", "unknown_outcome", "state_persisted",
            "finished_at", "no_op")  # fmt: skip
    receipt = {k: record.get(k) for k in keys}
    receipt.update(configs=[], errors=[], source="keboola_record")
    return [(str(record["receipt"]), receipt)]


def _tree_rel(tree: _Tree) -> str:
    """The tree directory relative to the repository root (``.`` at the root)."""
    if tree.git_root is None:
        return "."
    try:
        return tree.root.resolve().relative_to(tree.git_root.resolve()).as_posix() or "."
    except ValueError:
        return "."


def _identities(merges: list[Any], prs: list[dict[str, Any]]) -> dict[str, str]:
    """Lower-case email -> login, from merge commits joined to who merged each PR on GitHub."""
    merged_by = {pr["number"]: pr["merged_by"] for pr in prs if pr.get("merged_by")}
    identities: dict[str, str] = {}
    for commit in merges:
        login = merged_by.get(commit.pr_number)
        if login and commit.email and not commit.email.endswith("noreply.github.com"):
            identities.setdefault(commit.email.lower(), login)
    return identities


def _drift_hourly(git_root: Path | None) -> bool:
    """True when ``kbagent-drift.yml`` is scheduled hourly (its cron's hour field is ``*``)."""
    if git_root is None:
        return True
    try:
        text = (git_root / ".github" / "workflows" / github.DRIFT_WORKFLOW).read_text(
            encoding="utf-8"
        )
    except OSError:
        return True
    match = _CRON.search(text)
    return match is None or match.group(2) == "*"
