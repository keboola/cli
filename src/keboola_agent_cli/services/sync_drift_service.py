"""``sync drift``, ``sync reconcile`` and ``sync drift-merge`` (#1065, PR mode, D2).

In PR mode a change made in Keboola outside git is *drift*. These
commands bring it back to git as reviewed Drift PRs, or undo it:

- ``drift`` compares production (the ``isDefault`` branch) with the base
  branch tree (``sync diff``), reads the version history of every drifted
  config (author, time, change description), groups the changes into
  cascades (:mod:`._drift_model`) and, with ``--open-pr``, writes each
  cascade's remote state into a branch ``kbagent-drift/<date>-<n>`` and opens
  or updates its PR (:mod:`._drift_publish`). It never writes Keboola and
  never modifies the checkout.
- ``reconcile`` writes the base branch version (fresh ``origin/<base>``) of
  some configs over production at a known version (:mod:`._drift_reconcile`).
- ``drift-merge`` folds several Drift PRs into the first one.

git and GitHub go through :class:`._drift_github.GitHub` (``git`` and ``gh``).
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config_store import ConfigStore
from ..constants import DRIFT_GH_PR_LIMIT, DRIFT_VERSION_PAGE_SIZE
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.manifest import Manifest, load_manifest
from . import _drift_reconcile as reconcile_ops
from ._drift_github import GitHub, Runner
from ._drift_model import (
    DEFAULT_GAP_MINUTES,
    Cascade,
    DriftChange,
    DriftScope,
    OpenDriftPr,
    group_cascades,
    parse_time,
    split_key,
)
from ._drift_publish import (
    PublishContext,
    PublishOutcome,
    fetch_branch,
    plan_publish,
    preview,
    publish,
)
from ._drift_reconcile import (
    GuardedClient,
    ReconcileOptions,
    ReconcilePlan,
    RepoContext,
    repo_context,
    scratch_dir,
)
from ._drift_scan import (
    DriftedConfig,
    deleted_version,
    drifted_configs,
    make_change,
    pick_versions,
)
from ._drift_tree import copy_tree, remote_versions
from ._sync_apply_record import applied_versions
from ._sync_unapplied import conflict_way_out
from .base import BaseService, ClientFactory

__all__ = ["DriftOptions", "GuardedClient", "ReconcileOptions", "ReconcilePlan", "SyncDriftService"]

SyncServiceFactory = Callable[[ClientFactory], Any]


@dataclass(frozen=True)
class DriftOptions:
    """What ``sync drift`` does.

    Attributes:
        project_root: The sync directory (a checkout of the base branch).
        alias: Project alias.
        gap_minutes: A change this many minutes or more after the previous
            one starts a new cascade.
        open_pr: Push branches and open or update Drift PRs.
        dry_run: With ``open_pr``: report what it would do, change nothing.
    """

    project_root: Path
    alias: str
    gap_minutes: int = DEFAULT_GAP_MINUTES
    open_pr: bool = False
    dry_run: bool = False


@dataclass
class GitContext:
    """The git side of one drift run: repository (None outside one) and usable open Drift PRs."""

    repo: RepoContext | None
    open_prs: list[OpenDriftPr] = field(default_factory=list)


@dataclass
class DriftReading:
    """The changes of one run, the current version of each drifted config, and history state.

    Attributes:
        changes: One per drift version.
        in_open_prs: PR number -> drifted configs it already holds at the current version.
        versions: Current production version per drifted config.
        history_ok: False when a version history could not be read.
        git_only: Configs whose newer versions all came from git (not drift).
    """

    changes: list[DriftChange] = field(default_factory=list)
    in_open_prs: dict[int, list[str]] = field(default_factory=dict)
    versions: dict[str, int | None] = field(default_factory=dict)
    history_ok: bool = True
    git_only: list[str] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(UTC)


def _conflict(key: str) -> dict[str, str]:
    """A config changed in Keboola and in the base branch tree, with its way out."""
    component_id, _, config_id = key.partition("/")
    return {
        "config": key,
        "code": "DRIFT_CONFLICT",
        "error_code": ErrorCode.SYNC_CONFLICT.value,
        "message": (
            f"{key} changed in Keboola AND differs in the base branch tree from what was last "
            "applied, so no Drift PR can carry it (it would overwrite git's version). "
            + conflict_way_out(component_id, config_id)
        ),
    }


def _warning(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


class SyncDriftService(BaseService):
    """Drift PRs: report, open, merge and reject them. git, ``gh`` and the clock are injectable."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
        sync_service_factory: SyncServiceFactory | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
        self._runner = runner
        self._sync_factory = sync_service_factory or self._default_sync_factory
        self._clock = clock

    def _default_sync_factory(self, client_factory: ClientFactory) -> Any:
        from .sync_service import SyncService

        return SyncService(self._config_store, client_factory=client_factory)

    # Shared with :mod:`._drift_reconcile`.

    @property
    def client_factory(self) -> ClientFactory:
        """The Keboola client factory."""
        return self._client_factory

    def sync_service(self, client_factory: ClientFactory | None = None) -> Any:
        """A sync service (``diff`` / ``pull`` / ``push``) on ``client_factory``."""
        return self._sync_factory(client_factory or self._client_factory)

    def github(self, root: Path) -> GitHub:
        """git and ``gh`` in the repository of ``root``."""
        return GitHub(root, self._runner)

    # ------------------------------------------------------------------
    # drift
    # ------------------------------------------------------------------

    def drift(self, options: DriftOptions) -> dict[str, Any]:
        """Find drift, group it into cascades and (``open_pr``) open or update Drift PRs."""
        root = options.project_root
        manifest = load_manifest(root)
        base = manifest.git_branching.default_branch or "main"
        warnings: list[dict[str, str]] = []
        git = self._git_context(root, base, options, warnings)
        scope = DriftScope(manifest.project.id, git.repo.directory if git.repo else ".")
        git.open_prs = self._usable_prs(git.open_prs, base, scope, warnings)
        project = self.resolve_projects([options.alias])[options.alias]
        client = self._client_factory(project.stack_url, project.token)
        outcome = PublishOutcome()
        with client, sync_dir_lock(root, outside=REFUSE):
            prod = self.production_branch_id(client, options.alias)
            sync = self.sync_service()
            found = drifted_configs(sync.diff(options.alias, root, branch_override=prod))
            conflicts = [_conflict(key) for key in found.conflicts]
            reading = self._read(client, found.drifted, git, root, manifest, prod)
            if not reading.history_ok:
                warnings.append(
                    _warning(
                        "DRIFT_HISTORY_UNAVAILABLE",
                        "Version history could not be read; all drift of this run goes into "
                        "one Drift PR.",
                    )
                )
            cascades = group_cascades(
                reading.changes,
                gap_minutes=options.gap_minutes,
                open_prs=git.open_prs,
                history_available=reading.history_ok,
            )
            if options.open_pr and git.repo is not None:
                outcome = self._publish(options, cascades, reading, git, scope, sync, prod)
        warnings += outcome.warnings
        return {
            "status": "dry_run" if options.dry_run else "checked",
            "project_alias": options.alias,
            "base_branch": base,
            "production_branch_id": prod,
            "gap_minutes": options.gap_minutes,
            "history_available": reading.history_ok,
            "cascades": [c.to_dict() for c in cascades],
            "prs": outcome.prs,
            "errors": outcome.errors,
            # Changed in Keboola AND in the base branch tree: no Drift PR can carry
            # it, so the run fails while it lasts (#1065 b5 D3).
            "conflicts": conflicts,
            "warnings": warnings,
            "summary": {
                "configs": len({c.key for c in reading.changes}),
                "changes": len(reading.changes),
                "cascades": len(cascades),
                "conflicts": len(found.conflicts),
                "git_originated": len(reading.git_only),
                "in_open_prs": {str(n): keys for n, keys in reading.in_open_prs.items()},
            },
        }

    def _git_context(
        self, root: Path, base: str, options: DriftOptions, warnings: list[dict[str, str]]
    ) -> GitContext:
        """Repository and open Drift PRs; strict with ``--open-pr``, lenient without."""
        gh = self.github(root)
        if options.open_pr:
            repo = repo_context(gh, root, base)
            current = gh.current_branch()
            if current != base:
                raise ConfigError(
                    f"`sync drift --open-pr` runs on a checkout of the base branch '{base}', "
                    f"not '{current or 'a detached HEAD'}'. Run `git checkout {base}` first."
                )
            if not gh.is_clean(root):
                raise ConfigError(
                    f"The sync directory {root} has uncommitted changes. Commit or discard "
                    "them first: Drift PRs are built from the committed base branch."
                )
            gh.check_gh()
            remote = gh.run(["git", "rev-parse", f"{fetch_branch(gh, base)}^{{commit}}"]).strip()
            if gh.run(["git", "rev-parse", "HEAD"]).strip() != remote:
                raise ConfigError(
                    f"The checkout differs from origin/{base}. Run `git pull` first: drift is "
                    f"measured against the tree that Drift PRs are built on."
                )
            return GitContext(repo, self._open_prs(gh, warnings))
        try:
            repo = repo_context(gh, root, base)
        except ConfigError:
            warnings.append(
                _warning(
                    "GIT_HISTORY_UNAVAILABLE",
                    f"{root} is not in a git repository; the change times are not compared "
                    "with git.",
                )
            )
            return GitContext(None)
        current = gh.current_branch() if gh.ok(["git", "rev-parse", "HEAD"]) else ""
        if current and current != base:
            warnings.append(
                _warning(
                    "NOT_ON_BASE_BRANCH",
                    f"Checked out '{current}', not the base branch '{base}': the drift is "
                    "measured against this branch's tree.",
                )
            )
        try:
            return GitContext(repo, self._open_prs(gh, warnings))
        except KeboolaApiError as exc:
            warnings.append(
                _warning(
                    "GH_UNAVAILABLE",
                    f"Open Drift PRs not read ({exc.message}); cascades do not join them.",
                )
            )
            return GitContext(repo)

    @staticmethod
    def _open_prs(gh: GitHub, warnings: list[dict[str, str]]) -> list[OpenDriftPr]:
        prs = gh.open_drift_prs()
        if len(prs) >= DRIFT_GH_PR_LIMIT:
            warnings.append(
                _warning(
                    "DRIFT_PR_LIMIT_REACHED",
                    f"{len(prs)} open Drift PRs were read, the most one listing returns; older "
                    "ones are not joined. Merge or close Drift PRs.",
                )
            )
        return prs

    @staticmethod
    def _usable_prs(
        prs: list[OpenDriftPr], base: str, scope: DriftScope, warnings: list[dict[str, str]]
    ) -> list[OpenDriftPr]:
        """Open Drift PRs kbagent may fetch and push: ours, well-formed, of this scope."""
        usable = []
        for pr in prs:
            reason = pr.refusal(base) or pr.block_error
            if not reason and pr.block is not None and pr.block.scope != scope:
                continue  # another project or sync directory of the same repository
            if reason:
                warnings.append(
                    _warning("DRIFT_PR_SKIPPED", f"Drift PR #{pr.number} is not used: {reason}.")
                )
                continue
            usable.append(pr)
        return usable

    def _read(
        self,
        client: Any,
        drifted: dict[str, DriftedConfig],
        git: GitContext,
        root: Path,
        manifest: Manifest,
        prod: int,
    ) -> DriftReading:
        """One change per drift version of each drifted config."""
        owner = {k: pr for pr in git.open_prs if pr.block for k in pr.block.configs}
        tree = root / branch_tree_path(manifest, None)
        gh = git.repo.gh if git.repo else None
        reading = DriftReading()
        applied = applied_versions(client, root)
        trash: dict[str, list[dict[str, Any]]] = {}
        for key, info in drifted.items():
            ref = split_key(key)
            block = owner[key].block if key in owner else None
            recorded = block.base_versions.get(key) if block else None
            if info.kind == "remote_deleted":
                reading.versions[key] = None
                if block is None or recorded is not None:
                    version = deleted_version(client, ref.component_id, ref.config_id, prod, trash)
                    reading.changes.append(make_change(key, info, version))
                else:
                    reading.in_open_prs.setdefault(owner[key].number, []).append(key)
                continue
            try:
                history = client.list_config_versions(
                    ref.component_id, ref.config_id, branch_id=prod, limit=DRIFT_VERSION_PAGE_SIZE
                )
            except KeboolaApiError:
                return self._fallback(client, drifted, owner, prod)
            history = (
                [v for v in history if isinstance(v, dict)] if isinstance(history, list) else []
            )
            entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
            path = info.path or (entry.path if entry else "")
            since = None
            if block is None and gh is not None and path:
                since = parse_time(gh.last_commit_time(tree / path))
            rejected = None
            if block is None and entry is not None:
                baseline = entry.metadata.get("observed_version")
                if type(baseline) is int:
                    recorded = baseline
                    rejected = set()
                    if info.version_only and git.repo is not None:
                        rejected = reconcile_ops.rejected_versions(
                            git.repo, manifest, key, history, baseline
                        )
            pick = pick_versions(history, recorded, since, applied, key, rejected)
            reading.versions[key] = pick.newest
            if pick.git_only:
                reading.git_only.append(key)
                continue
            if not pick.picked and block is not None:
                # The open Drift PR already holds this state.
                reading.in_open_prs.setdefault(owner[key].number, []).append(key)
                continue
            for version in pick.picked or history[:1] or [{}]:
                reading.changes.append(make_change(key, info, version))
        return reading

    @staticmethod
    def _fallback(
        client: Any, drifted: dict[str, DriftedConfig], owner: dict[str, OpenDriftPr], prod: int
    ) -> DriftReading:
        """No version history: every config is one change, versions from the listing."""
        listing = remote_versions(client.list_components_with_configs(branch_id=prod))
        reading = DriftReading(history_ok=False)
        for key, info in drifted.items():
            version = listing.get(key)
            reading.versions[key] = version
            block = owner[key].block if key in owner else None
            if block is not None and block.base_versions.get(key) == version:
                continue
            reading.changes.append(make_change(key, info, {"version": version}))
        return reading

    def _publish(
        self,
        options: DriftOptions,
        cascades: list[Cascade],
        reading: DriftReading,
        git: GitContext,
        scope: DriftScope,
        sync: Any,
        prod: int,
    ) -> PublishOutcome:
        """Write, commit, push and open or update one Drift PR per cascade."""
        repo = git.repo
        assert repo is not None
        today = self._clock().strftime("%Y-%m-%d")
        plans = plan_publish(repo.gh, cascades, git.open_prs, scope, today, repo.base)
        if not plans:
            return PublishOutcome()
        if options.dry_run:
            return PublishOutcome(prs=preview(plans, reading.versions, scope))
        with scratch_dir("kbagent-drift-pull-") as scratch:
            pulled = scratch / "tree"
            copy_tree(options.project_root, pulled)
            sync.pull(
                options.alias,
                pulled,
                theirs=True,
                no_jobs=True,
                no_storage=True,
                branch_override=prod,
            )
            ctx = PublishContext(
                repo.gh, repo.relative, repo.base, scope, reading.versions, scratch, pulled
            )
            return publish(ctx, plans)

    # ------------------------------------------------------------------
    # reconcile / drift-merge
    # ------------------------------------------------------------------

    def plan_reconcile(self, options: ReconcileOptions) -> ReconcilePlan:
        """Check every config against production and the PR before anything is written."""
        return reconcile_ops.plan_reconcile(self, options)

    def apply_reconcile(self, plan: ReconcilePlan) -> dict[str, Any]:
        """Push the base branch version of the plan's ready configs over production."""
        return reconcile_ops.apply_reconcile(self, plan)

    def drift_merge(self, root: Path, numbers: list[int], dry_run: bool = False) -> dict[str, Any]:
        """Fold Drift PRs ``numbers[1:]`` into ``numbers[0]`` and close them."""
        return reconcile_ops.drift_merge(self, root, numbers, dry_run)
