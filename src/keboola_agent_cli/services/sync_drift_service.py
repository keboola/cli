"""``sync drift``, ``sync reconcile`` and ``sync drift-merge`` (#1065, code-first mode, D2).

In code-first mode a change made in Keboola outside git is *drift*. These
commands bring it back to git as reviewed Drift PRs, or undo it:

- ``drift`` compares production with the base branch tree (``sync diff``),
  reads the version history of every drifted config (author, time, change
  description), groups the changes into cascades (:mod:`._drift_model`) and,
  with ``--open-pr``, writes each cascade's remote state into a branch
  ``kbagent-drift/<date>-<n>`` and opens or updates its PR. It never writes
  Keboola. The base checkout is never modified: each branch is built in a
  temporary ``git worktree``.
- ``reconcile`` writes the base branch version of some configs over
  production, but only where production still holds the version the Drift
  PR was built from. It runs ``sync push --force`` on a scratch copy that
  holds only those configs (:func:`._drift_tree.reconcile_tree`).
- ``drift-merge`` folds several Drift PRs into the first one.

git and GitHub go through :class:`._drift_github.GitHub` (``git`` and ``gh``).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from ..config_store import ConfigStore
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.manifest import Manifest, load_manifest
from ._drift_github import GitHub, Runner
from ._drift_model import (
    DEFAULT_GAP_MINUTES,
    DRIFT_BRANCH_PREFIX,
    DRIFT_COMMIT_PREFIX,
    DRIFT_LABEL,
    Cascade,
    DriftBlock,
    DriftChange,
    OpenDriftPr,
    block_for,
    commit_message,
    group_cascades,
    merge_blocks,
    parse_time,
    pr_title,
    render_body,
    split_key,
)
from ._drift_tree import AppliedConfigs, apply_configs, copy_tree, reconcile_tree, remote_versions
from ._sync_project_guard import load_project_manifest
from .base import BaseService, ClientFactory

# Change descriptions of the versions the code-first workflows write (`sync ci-init`
# templates, sync/ci_templates.py, #1067): the apply workflow sends
# `PR #N <sha> by <login>: <title>` (`sync push --change-description`, #1069) and the
# manual deletions workflow `deletions approved by <actor> in run <url>`. Such a
# version came from git, so it is not drift. Both workflows commit back, so the
# last-commit cutoff is the primary rule; the prefixes catch what it misses.
APPLY_DESCRIPTION = re.compile(r"^PR #\d+\b")
DELETIONS_DESCRIPTION_PREFIX = "deletions approved by "
# Drift branches whose PR was never opened that one run looks at (each costs a
# fetch and a `gh pr list`).
MAX_ORPHAN_BRANCHES = 50
VERSION_PAGE_SIZE = 100
BOT_NAME = "kbagent"
BOT_EMAIL = "kbagent@users.noreply.github.com"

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


@dataclass(frozen=True)
class ReconcileOptions:
    """What ``sync reconcile`` writes back.

    Attributes:
        project_root: The sync directory (a checkout of the base branch).
        alias: Project alias.
        configs: ``component_id/config_id`` keys (``--config``).
        from_pr: Drift PR whose block names the configs and base versions.
    """

    project_root: Path
    alias: str
    configs: tuple[str, ...] = ()
    from_pr: int | None = None


@dataclass
class ReconcilePlan:
    """The checked plan of ``sync reconcile`` (read before the prompt).

    Attributes:
        options: The request.
        branch_id: Production branch ID used for the reads and the push.
        items: Per config: ``config``, ``remote_version``, ``expected_version``, ``action``.
        errors: Configs refused (``SYNC_CONFLICT``, ``NOT_FOUND``).
        ready: Keys that pass the version precondition.
        expected: Version each ready key must still have when push reads it.
        components: The production listing the plan was checked against.
    """

    options: ReconcileOptions
    branch_id: int | None
    items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    expected: dict[str, int | None] = field(default_factory=dict)
    components: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """The plan as the ``--json`` payload of a dry run."""
        return {
            "status": "dry_run",
            "from_pr": self.options.from_pr,
            "configs": self.items,
            "errors": self.errors,
            "summary": {"ready": len(self.ready), "refused": len(self.errors)},
        }


class _GuardedClient:
    """A client whose production listing must still hold the expected versions.

    ``sync push`` reads the listing it diffs and sends each version as
    ``If-Match``. Checking the precondition on THAT listing closes the window
    between the plan and the push: a config changed in between stops the push
    before anything is written.
    """

    def __init__(self, client: Any, expected: dict[str, int | None]) -> None:
        self._client = client
        self._expected = expected
        self._checked = False

    def __enter__(self) -> Self:
        self._client.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        # Never swallows the exception: a moved version must stop the push.
        self._client.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def list_components_with_configs(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        components = self._client.list_components_with_configs(*args, **kwargs)
        if self._checked:
            return components  # only the diff's read is the precondition
        self._checked = True
        current = remote_versions(components)
        moved = [k for k, v in self._expected.items() if current.get(k) != v]
        if moved:
            raise KeboolaApiError(
                message="Changed in Keboola while reconcile ran: "
                + ", ".join(moved)
                + ". Nothing was written. Run `kbagent sync drift` and decide again.",
                error_code=ErrorCode.SYNC_CONFLICT,
                details={"configs": moved},
            )
        return components


def _now() -> datetime:
    return datetime.now(UTC)


def production_branch(manifest: Manifest) -> int | None:
    """The production branch ID of a tree (``manifest.branches[0]``), None when unknown."""
    return manifest.branches[0].id if manifest.branches else None


def base_branch(manifest: Manifest) -> str:
    """The git base branch (``gitBranching.defaultBranch``, default ``main``)."""
    return manifest.git_branching.default_branch or "main"


def _invalid(message: str) -> KeboolaApiError:
    return KeboolaApiError(message=message, error_code=ErrorCode.INVALID_ARGUMENT)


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

    def _github(self, root: Path) -> GitHub:
        return GitHub(root, self._runner)

    # ------------------------------------------------------------------
    # drift
    # ------------------------------------------------------------------

    def drift(self, options: DriftOptions) -> dict[str, Any]:
        """Find drift, group it into cascades and (``open_pr``) open or update Drift PRs."""
        root = options.project_root
        manifest = load_manifest(root)
        base = base_branch(manifest)
        gh = self._github(root)
        warnings: list[dict[str, str]] = []
        open_prs, toplevel = self._git_context(gh, root, base, options, warnings)
        prod = production_branch(manifest)
        sync = self._sync_factory(self._client_factory)
        with sync_dir_lock(root, outside=REFUSE):
            diff = sync.diff(options.alias, root, branch_override=prod)
            drifted, conflicts = _drifted_configs(diff)
            warnings += [
                {
                    "code": "DRIFT_CONFLICT",
                    "message": f"{key}: changed in Keboola AND in the base branch tree; not put "
                    "in a Drift PR. Apply the base branch (`sync push`) or resolve it by hand.",
                }
                for key in conflicts
            ]
            changes, versions, history_ok = self._changes(
                options.alias, drifted, open_prs, gh if toplevel else None, root, manifest
            )
            if not history_ok:
                warnings.append(
                    {
                        "code": "DRIFT_HISTORY_UNAVAILABLE",
                        "message": "Version history could not be read; all drift of this run "
                        "goes into one Drift PR.",
                    }
                )
            cascades = group_cascades(
                changes,
                gap_minutes=options.gap_minutes,
                open_prs=open_prs,
                history_available=history_ok,
            )
            prs: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            if options.open_pr and cascades and toplevel is not None:
                prs, errors = self._publish(
                    options, cascades, versions, gh, toplevel, base, sync, prod, open_prs
                )
        result: dict[str, Any] = {
            "status": "dry_run" if options.dry_run and options.open_pr else "checked",
            "project_alias": options.alias,
            "base_branch": base,
            "gap_minutes": options.gap_minutes,
            "history_available": history_ok,
            "cascades": [c.to_dict() for c in cascades],
            "prs": prs,
            "errors": errors,
            "warnings": warnings,
            "summary": {
                "configs": len({c.key for c in changes}),
                "changes": len(changes),
                "cascades": len(cascades),
                "conflicts": len(conflicts),
            },
        }
        return result

    def _git_context(
        self,
        gh: GitHub,
        root: Path,
        base: str,
        options: DriftOptions,
        warnings: list[dict[str, str]],
    ) -> tuple[list[OpenDriftPr], Path | None]:
        """Open Drift PRs and the repository root; strict with ``--open-pr``, lenient without."""
        if options.open_pr:
            toplevel = gh.toplevel()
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
            return gh.open_drift_prs(), toplevel
        try:
            toplevel = gh.toplevel()
        except KeboolaApiError:
            warnings.append(
                {
                    "code": "GIT_HISTORY_UNAVAILABLE",
                    "message": f"{root} is not in a git repository; the change times are "
                    "not compared with git.",
                }
            )
            return [], None
        current = gh.current_branch() if gh.ok(["git", "rev-parse", "HEAD"]) else ""
        if current and current != base:
            warnings.append(
                {
                    "code": "NOT_ON_BASE_BRANCH",
                    "message": f"Checked out '{current}', not the base branch '{base}': the "
                    "drift is measured against this branch's tree.",
                }
            )
        try:
            return gh.open_drift_prs(), toplevel
        except KeboolaApiError as exc:
            warnings.append(
                {
                    "code": "GH_UNAVAILABLE",
                    "message": f"Open Drift PRs not read ({exc.message}); cascades do not "
                    "join them.",
                }
            )
            return [], toplevel

    def _changes(
        self,
        alias: str,
        drifted: dict[str, dict[str, str]],
        open_prs: list[OpenDriftPr],
        gh: GitHub | None,
        root: Path,
        manifest: Manifest,
    ) -> tuple[list[DriftChange], dict[str, int | None], bool]:
        """One change per new version of each drifted config; versions; history read OK."""
        owner = {k: pr for pr in open_prs if pr.block for k in pr.block.configs}
        prod = production_branch(manifest)
        tree = root / branch_tree_path(manifest, None)
        project = self.resolve_projects([alias])[alias]
        changes: list[DriftChange] = []
        versions: dict[str, int | None] = {}
        history_ok = True
        client = self._client_factory(project.stack_url, project.token)
        with client:
            for key, info in drifted.items():
                component_id, config_id = split_key(key)
                block = owner[key].block if key in owner else None
                recorded = block.base_versions.get(key) if block else None
                if info["kind"] == "remote_deleted":
                    versions[key] = None
                    if block is None or recorded is not None:
                        changes.append(_change(info, key, {}))
                    continue
                try:
                    history = client.list_config_versions(
                        component_id, config_id, branch_id=prod, limit=VERSION_PAGE_SIZE
                    )
                except KeboolaApiError:
                    history_ok = False
                    break
                history = (
                    [v for v in history if isinstance(v, dict)] if isinstance(history, list) else []
                )
                versions[key] = _int(history[0].get("version")) if history else None
                entry = find_branch_entry(manifest, component_id, config_id, None)
                path = info.get("path") or (entry.path if entry else "")
                since = _git_time(gh, tree, path) if block is None else None
                picked = _new_versions(history, recorded, since)
                if not picked and block is not None:
                    continue  # the open Drift PR already holds this state
                for version in picked or history[:1] or [{}]:
                    changes.append(_change(info, key, version))
            if not history_ok:
                listing = client.list_components_with_configs(branch_id=prod)
                versions = {k: remote_versions(listing).get(k) for k in drifted}
                changes = [
                    _change(info, key, {"version": versions.get(key)})
                    for key, info in drifted.items()
                    if not (key in owner and _same_recorded(owner[key], key, versions.get(key)))
                ]
        return changes, versions, history_ok

    def _publish(
        self,
        options: DriftOptions,
        cascades: list[Cascade],
        versions: dict[str, int | None],
        gh: GitHub,
        toplevel: Path,
        base: str,
        sync: Any,
        prod: int | None,
        open_prs: list[OpenDriftPr],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Write, commit, push and open or update one Drift PR per cascade.

        A new cascade whose configs a drift branch with no PR holds (an earlier
        run pushed it, then failed to open the PR) reuses that branch.
        """
        relative = options.project_root.resolve().relative_to(toplevel.resolve())
        today = self._clock().strftime("%Y-%m-%d")
        taken = set(gh.local_branches(f"{DRIFT_BRANCH_PREFIX}{today}-*"))
        taken |= set(gh.remote_branches(f"{DRIFT_BRANCH_PREFIX}{today}-*"))
        prs: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        orphans = _orphan_branches(
            gh, open_prs, {k for c in cascades if not c.pr for k in c.configs}
        )
        plans: list[tuple[Cascade, str, DriftBlock, bool]] = []
        for cascade in cascades:
            reused = None
            if cascade.pr is None:
                reused = next((orphans.pop(k) for k in cascade.configs if k in orphans), None)
            if reused is not None:
                branch, previous = reused
                orphans = {k: v for k, v in orphans.items() if v[0] != branch}
                block = block_for(cascade, versions, previous)
            elif cascade.pr is not None:
                branch, block = cascade.pr.branch, block_for(cascade, versions)
            else:
                branch, block = _next_branch(today, taken), block_for(cascade, versions)
                taken.add(branch)
            plans.append((cascade, branch, block, reused is not None))
        if options.dry_run:
            for cascade, branch, block, _ in plans:
                prs.append(
                    _pr_item(
                        cascade, branch, block, "would_update" if cascade.pr else "would_create"
                    )
                )
            return prs, errors
        label_ready = False
        with _scratch("kbagent-drift-pull-") as scratch:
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
            for cascade, branch, block, reuse in plans:
                try:
                    if cascade.pr is None and not label_ready:
                        gh.ensure_label()
                        label_ready = True
                    prs.append(
                        self._publish_one(
                            gh, cascade, branch, block, pulled, relative, base, scratch, reuse
                        )
                    )
                except KeboolaApiError as exc:
                    errors.append(
                        {
                            "branch": branch,
                            "pr": cascade.pr.number if cascade.pr else None,
                            "configs": cascade.configs,
                            "error_code": str(getattr(exc.error_code, "value", exc.error_code)),
                            "message": exc.message,
                        }
                    )
        return prs, errors

    def _publish_one(
        self,
        gh: GitHub,
        cascade: Cascade,
        branch: str,
        block: DriftBlock,
        pulled: Path,
        relative: Path,
        base: str,
        scratch: Path,
        reuse: bool = False,
    ) -> dict[str, Any]:
        worktree = scratch / f"wt-{branch.replace('/', '-')}"
        if cascade.pr is not None or reuse:
            gh.run(["git", "fetch", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"])
            gh.run(["git", "worktree", "add", "--detach", str(worktree), f"origin/{branch}"])
        else:
            gh.run(["git", "worktree", "add", "--detach", str(worktree), "HEAD"])
        try:
            applied = apply_configs(pulled, worktree / relative, cascade.configs)
            # The block rides in the commit message too: a branch whose PR could not be
            # opened is found again by it on the next run.
            message = f"{commit_message(cascade.changes)}\n\n{block.render()}"
            committed = self._commit(gh, worktree, relative, message)
            if committed:
                gh.run(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], cwd=worktree)
        finally:
            gh.ok(["git", "worktree", "remove", "--force", str(worktree)])
        body_file = scratch / f"body-{branch.replace('/', '-')}.md"
        body_file.write_text(render_body(block), encoding="utf-8")
        title = pr_title(block.changes)
        if cascade.pr is not None:
            gh.edit_pr(cascade.pr.number, title=title, body_file=body_file)
            item = _pr_item(cascade, branch, block, "updated")
            item.update(pr=cascade.pr.number, url=cascade.pr.url)
        elif not committed and not reuse:
            item = _pr_item(cascade, branch, block, "unchanged")
        else:
            url = gh.create_pr(base=base, branch=branch, title=title, body_file=body_file)
            item = _pr_item(cascade, branch, block, "created")
            item["url"] = url
        item["committed"] = committed
        item.update(_applied(applied))
        return item

    @staticmethod
    def _commit(gh: GitHub, worktree: Path, relative: Path, message: str) -> bool:
        """Stage the sync directory and commit; False when nothing changed."""
        gh.run(["git", "add", "-A", "--", str(relative)], cwd=worktree)
        if gh.ok(["git", "diff", "--cached", "--quiet"], cwd=worktree):
            return False
        identity: list[str] = []
        if not gh.ok(["git", "config", "user.email"], cwd=worktree):
            identity = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
        gh.run(["git", *identity, "commit", "-q", "-m", message], cwd=worktree)
        return True

    # ------------------------------------------------------------------
    # reconcile
    # ------------------------------------------------------------------

    def plan_reconcile(self, options: ReconcileOptions) -> ReconcilePlan:
        """Check every config against production before anything is written."""
        keys = list(dict.fromkeys(options.configs))
        for key in keys:
            try:
                split_key(key)
            except ValueError as exc:
                raise _invalid(f"--config {exc}") from None
        expected: dict[str, int | None] = {}
        if options.from_pr is not None:
            block = self._drift_pr_block(options.project_root, options.from_pr)
            outside = [k for k in keys if k not in block.configs]
            if outside:
                raise _invalid(
                    f"Not in Drift PR #{options.from_pr}: {', '.join(outside)}. "
                    "Leave out --config to reconcile every config of the PR."
                )
            keys = keys or list(block.configs)
            expected = {k: block.base_versions.get(k) for k in keys}
        if not keys:
            raise _invalid("Name the configs with --config COMPONENT_ID/CONFIG_ID or --from-pr N.")
        project = self.resolve_projects([options.alias])[options.alias]
        manifest = load_project_manifest(
            self._sync_factory(self._client_factory), options.alias, project, options.project_root
        )
        prod = production_branch(manifest)
        client = self._client_factory(project.stack_url, project.token)
        with client:
            components = client.list_components_with_configs(branch_id=prod)
        current = remote_versions(components)
        plan = ReconcilePlan(options=options, branch_id=prod, components=components)
        for key in keys:
            component_id, config_id = split_key(key)
            tracked = find_branch_entry(manifest, component_id, config_id, None) is not None
            remote = current.get(key) if key in current else None
            want = expected.get(key, remote) if options.from_pr is not None else remote
            item = {"config": key, "remote_version": remote, "expected_version": want}
            error = _reconcile_refusal(key, tracked, key in current, remote, want, options.from_pr)
            if error:
                plan.errors.append(error)
                item["action"] = "refused"
            else:
                plan.ready.append(key)
                plan.expected[key] = want
                item["action"] = "overwrite"
            plan.items.append(item)
        return plan

    def apply_reconcile(self, plan: ReconcilePlan) -> dict[str, Any]:
        """Push the base branch version of the plan's ready configs over production."""
        options = plan.options
        pushed: dict[str, Any] = {}
        errors = list(plan.errors)
        if plan.ready:

            def guarded(stack_url: str, token: str) -> Any:
                return _GuardedClient(self._client_factory(stack_url, token), plan.expected)

            with (
                sync_dir_lock(options.project_root, outside=REFUSE),
                _scratch("kbagent-reconcile-") as scratch,
            ):
                tree = scratch / "tree"
                reconcile_tree(options.project_root, tree, plan.ready, plan.components)
                sync = self._sync_factory(guarded)
                pushed = sync.push(options.alias, tree, force=True, branch_override=plan.branch_id)
            errors += [_push_error(e) for e in pushed.get("errors") or []]
        failed = {e.get("config") for e in errors}
        return {
            "status": "reconciled",
            "from_pr": options.from_pr,
            "configs": [
                {**item, "action": "refused" if item["config"] in failed else item["action"]}
                for item in plan.items
            ],
            "errors": errors,
            "push": {
                k: pushed.get(k)
                for k in ("status", "created", "updated", "deleted", "summary")
                if k in pushed
            },
            "summary": {
                "reconciled": len(plan.ready) - len(failed & set(plan.ready)),
                "refused": len(errors),
            },
        }

    def _drift_pr_block(self, root: Path, number: int) -> DriftBlock:
        gh = self._github(root)
        data = gh.pr(number)
        labels = {str(lbl.get("name")) for lbl in data.get("labels") or [] if isinstance(lbl, dict)}
        if DRIFT_LABEL not in labels:
            raise _invalid(f"PR #{number} is not a Drift PR (no label {DRIFT_LABEL}).")
        try:
            block = DriftBlock.parse(data.get("body"))
        except ValueError as exc:
            raise _invalid(f"PR #{number}: {exc}") from None
        if block is None:
            raise _invalid(f"PR #{number} has no kbagent-drift block in its description.")
        return block

    # ------------------------------------------------------------------
    # drift-merge
    # ------------------------------------------------------------------

    def drift_merge(self, root: Path, numbers: list[int], dry_run: bool = False) -> dict[str, Any]:
        """Fold Drift PRs ``numbers[1:]`` into ``numbers[0]`` and close them."""
        numbers = list(dict.fromkeys(numbers))
        if len(numbers) < 2:
            raise _invalid("Name at least two different Drift PRs: --pr N --pr M.")
        gh = self._github(root)
        toplevel = gh.toplevel()
        gh.check_gh()
        infos = [gh.pr(n) for n in numbers]
        blocks: list[DriftBlock] = []
        for number, info in zip(numbers, infos, strict=True):
            if str(info.get("state") or "").upper() != "OPEN":
                raise _invalid(f"PR #{number} is not open.")
            blocks.append(self._drift_pr_block(root, number))
        try:
            merged = merge_blocks(blocks)
        except ValueError as exc:
            raise KeboolaApiError(
                message=f"Refused: {exc}. Reconcile or close one of the PRs instead.",
                error_code=ErrorCode.SYNC_CONFLICT,
            ) from None
        target, others = numbers[0], numbers[1:]
        branches = {n: str(i.get("headRefName") or "") for n, i in zip(numbers, infos, strict=True)}
        result: dict[str, Any] = {
            "status": "dry_run" if dry_run else "merged",
            "target": target,
            "closed": others,
            "configs": merged.configs,
            "title": pr_title(merged.changes),
            "url": str(infos[0].get("url") or ""),
        }
        if dry_run:
            return result
        relative = root.resolve().relative_to(toplevel.resolve())
        with _scratch("kbagent-drift-merge-") as scratch:
            for number in numbers:
                ref = branches[number]
                gh.run(["git", "fetch", "origin", f"refs/heads/{ref}:refs/remotes/origin/{ref}"])
            target_wt = scratch / "target"
            gh.run(
                ["git", "worktree", "add", "--detach", str(target_wt), f"origin/{branches[target]}"]
            )
            try:
                for number, block in zip(others, blocks[1:], strict=True):
                    other_wt = scratch / f"pr-{number}"
                    gh.run(
                        [
                            "git",
                            "worktree",
                            "add",
                            "--detach",
                            str(other_wt),
                            f"origin/{branches[number]}",
                        ]
                    )
                    try:
                        apply_configs(other_wt / relative, target_wt / relative, block.configs)
                    finally:
                        gh.ok(["git", "worktree", "remove", "--force", str(other_wt)])
                listed = ", ".join(f"#{n}" for n in others)
                message = (
                    f"{DRIFT_COMMIT_PREFIX} merge Drift PR(s) {listed} into #{target}\n\n"
                    f"{merged.render()}"
                )
                if self._commit(gh, target_wt, relative, message):
                    gh.run(
                        ["git", "push", "origin", f"HEAD:refs/heads/{branches[target]}"],
                        cwd=target_wt,
                    )
            finally:
                gh.ok(["git", "worktree", "remove", "--force", str(target_wt)])
            body_file = scratch / "body.md"
            body_file.write_text(render_body(merged), encoding="utf-8")
            gh.edit_pr(target, title=result["title"], body_file=body_file)
        for number in others:
            gh.close_pr(number, f"Merged into #{target} by `kbagent sync drift-merge`.")
        return result


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------


@contextmanager
def _scratch(prefix: str) -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def git_originated(description: Any) -> bool:
    """True for a change description a code-first workflow writes (not drift)."""
    text = str(description or "").lstrip()
    return bool(APPLY_DESCRIPTION.match(text)) or text.startswith(DELETIONS_DESCRIPTION_PREFIX)


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _drifted_configs(diff: dict[str, Any]) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Drifted configs of a diff (``key -> kind, name, path``) and the conflicting keys."""
    drifted: dict[str, dict[str, str]] = {}
    conflicts: list[str] = []
    for change in diff.get("changes") or []:
        component_id = str(change.get("component_id") or "")
        if change.get("is_row"):
            config_id = str(change.get("parent_config_id") or "")
            kind = "remote_modified"
        else:
            config_id = str(change.get("config_id") or "")
            kind = str(change.get("change_type") or "")
        if not component_id or not config_id:
            continue
        key = f"{component_id}/{config_id}"
        change_type = change.get("change_type")
        if change_type == "conflict":
            if key not in conflicts:
                conflicts.append(key)
            continue
        if change_type not in ("remote_modified", "remote_deleted"):
            continue
        info = drifted.setdefault(
            key, {"kind": kind, "name": "", "path": str(change.get("parent_path") or "")}
        )
        if not change.get("is_row"):
            info.update(
                kind=kind,
                name=str(change.get("config_name") or ""),
                path=str(change.get("path") or ""),
            )
    for item in diff.get("remote_only") or []:
        key = f"{item.get('component_id')}/{item.get('config_id')}"
        drifted.setdefault(
            key,
            {
                "kind": "remote_added",
                "name": str(item.get("config_name") or item.get("name") or ""),
                "path": "",
            },
        )
    for item in diff.get("remote_only_rows") or []:
        parent = item.get("parent_config_id") or item.get("config_id")
        key = f"{item.get('component_id')}/{parent}"
        drifted.setdefault(key, {"kind": "remote_modified", "name": "", "path": ""})
    return {k: v for k, v in drifted.items() if k not in conflicts}, conflicts


def _git_time(gh: GitHub | None, tree: Path, path: str) -> datetime | None:
    if gh is None or not path:
        return None
    return parse_time(gh.last_commit_time(tree / path))


def _new_versions(
    history: list[dict[str, Any]], recorded: int | None, since: datetime | None
) -> list[dict[str, Any]]:
    """Versions that are drift: newer than the open PR's version, else than git's last commit."""
    picked = []
    for version in history:
        number = _int(version.get("version"))
        if recorded is not None:
            if number is None or number <= recorded:
                continue
        elif since is not None:
            created = parse_time(version.get("created"))
            if created is None or created <= since:
                continue
        elif picked:
            break  # no cutoff: only the newest version
        if git_originated(version.get("changeDescription")):
            continue
        picked.append(version)
    return picked


def _change(info: dict[str, str], key: str, version: dict[str, Any]) -> DriftChange:
    component_id, config_id = split_key(key)
    token = version.get("creatorToken") if isinstance(version.get("creatorToken"), dict) else {}
    return DriftChange(
        component_id=component_id,
        config_id=config_id,
        kind=info["kind"],
        config_name=str(version.get("name") or info.get("name") or ""),
        version=_int(version.get("version")),
        author=str((token or {}).get("description") or ""),
        time=parse_time(version.get("created")),
        change_description=str(version.get("changeDescription") or ""),
    )


def _same_recorded(pr: OpenDriftPr, key: str, version: int | None) -> bool:
    return bool(
        pr.block and key in pr.block.base_versions and pr.block.base_versions[key] == version
    )


def _orphan_branches(
    gh: GitHub, open_prs: list[OpenDriftPr], wanted: set[str]
) -> dict[str, tuple[str, DriftBlock]]:
    """Drift branches with no PR at all whose last commit's block names a ``wanted`` config.

    ``config key -> (branch, block)``. A branch of a merged or closed PR is not
    reused (``gh pr list --head --state all``).
    """
    if not wanted:
        return {}
    owned = {pr.branch for pr in open_prs}
    found: dict[str, tuple[str, DriftBlock]] = {}
    candidates = [b for b in gh.remote_branches(f"{DRIFT_BRANCH_PREFIX}*") if b not in owned]
    for branch in sorted(candidates)[:MAX_ORPHAN_BRANCHES]:
        gh.run(["git", "fetch", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"])
        try:
            block = DriftBlock.parse(gh.last_message(f"refs/remotes/origin/{branch}"))
        except ValueError:
            continue
        if block is None or not wanted & set(block.configs) or gh.has_pr(branch):
            continue
        for key in block.configs:
            found.setdefault(key, (branch, block))
    return found


def _next_branch(today: str, taken: set[str]) -> str:
    numbers = [
        int(name.rsplit("-", 1)[-1])
        for name in taken
        if name.startswith(f"{DRIFT_BRANCH_PREFIX}{today}-") and name.rsplit("-", 1)[-1].isdigit()
    ]
    return f"{DRIFT_BRANCH_PREFIX}{today}-{max(numbers, default=0) + 1}"


def _pr_item(cascade: Cascade, branch: str, block: DriftBlock, action: str) -> dict[str, Any]:
    return {
        "action": action,
        "branch": branch,
        "pr": cascade.pr.number if cascade.pr else None,
        "url": cascade.pr.url if cascade.pr else "",
        "title": pr_title(block.changes),
        "configs": block.configs,
        "base_versions": block.base_versions,
    }


def _applied(applied: AppliedConfigs) -> dict[str, Any]:
    return {"written": applied.written, "removed": applied.removed, "skipped": applied.skipped}


def _reconcile_refusal(
    key: str,
    tracked: bool,
    exists: bool,
    remote: int | None,
    want: int | None,
    from_pr: int | None,
) -> dict[str, Any] | None:
    """Why a config is not reconciled, or None when it may be overwritten."""
    if not tracked:
        return {
            "config": key,
            "error_code": ErrorCode.NOT_FOUND.value,
            "message": f"{key} is not in the base branch tree (added in Keboola). Reconcile "
            "does not delete it; use `kbagent config delete` if it is unwanted.",
        }
    if not exists:
        return {
            "config": key,
            "error_code": ErrorCode.NOT_FOUND.value,
            "message": f"{key} was deleted in Keboola. Restore it with `kbagent config restore`, "
            "then reconcile again.",
        }
    if from_pr is not None and remote != want:
        return {
            "config": key,
            "error_code": ErrorCode.SYNC_CONFLICT.value,
            "message": f"{key} changed in Keboola after Drift PR #{from_pr} was built (version "
            f"{remote}, the PR holds {want}); not overwritten. Run `kbagent sync drift` again.",
            "remote_version": remote,
            "expected_version": want,
        }
    return None


def _push_error(error: dict[str, Any]) -> dict[str, Any]:
    component_id = error.get("component_id") or ""
    config_id = error.get("parent_config_id") or error.get("config_id") or ""
    return {
        "config": f"{component_id}/{config_id}" if component_id else "",
        "error_code": str(
            error.get("error_code") or error.get("code") or ErrorCode.API_ERROR.value
        ),
        "message": str(error.get("message") or error),
    }
