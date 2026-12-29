"""``sync reconcile`` and ``sync drift-merge`` (#1065, PR mode, D2).

Reconcile writes the BASE BRANCH version of configs over production. The base
branch is read from a fresh ``origin/<base>`` in a temporary worktree, never
from whatever the user's working tree holds. A config is overwritten only at
a known production version: the one the Drift PR was built from
(``--pr``) or the one read now (``--config``), checked again on the
listing the push reads and sent as ``If-Match``.

drift-merge folds Drift PRs into the first one; every PR must be a branch of
this repository named ``kbagent-drift/...`` on the base branch, with a block of
this project and sync directory.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.apply_receipt import STATUS_STARTED
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.manifest import Manifest, load_manifest
from . import _sync_apply_record as record_ops
from ._drift_github import GitHub, redact
from ._drift_model import (
    DRIFT_COMMIT_PREFIX,
    DRIFT_LABEL,
    DRIFT_REJECT_LABEL,
    DriftBlock,
    DriftScope,
    merge_blocks,
    pr_refusal,
    pr_title,
    split_key,
    update_body,
)
from ._drift_publish import commit, drift_comparison, fetch_branch
from ._drift_tree import apply_configs, reconcile_tree, remote_versions
from ._sync_credentials import source_checkout
from ._sync_models import SCHEDULER_COMPONENT_ID
from ._sync_project_guard import load_project_manifest
from ._sync_schedules import ACTIVATION_CHANGE

if TYPE_CHECKING:
    from .sync_drift_service import SyncDriftService


logger = logging.getLogger(__name__)


@contextmanager
def scratch_dir(prefix: str) -> Iterator[Path]:
    """A temporary directory, removed afterwards."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def invalid(message: str) -> KeboolaApiError:
    """An INVALID_ARGUMENT error (exit 2)."""
    return KeboolaApiError(message=message, error_code=ErrorCode.INVALID_ARGUMENT)


@dataclass(frozen=True)
class RepoContext:
    """The git side of a sync directory: repository root, relative path, base branch."""

    gh: GitHub
    toplevel: Path
    relative: Path
    base: str

    @property
    def directory(self) -> str:
        """The sync directory as a block records it."""
        return self.relative.as_posix() or "."


def repo_context(gh: GitHub, project_root: Path, base: str) -> RepoContext:
    """Repository root and the sync directory's path in it (ConfigError outside a repository)."""
    try:
        toplevel = gh.toplevel()
    except KeboolaApiError as exc:
        raise ConfigError(f"{exc.message} This command reads the base branch from git.") from None
    relative = project_root.resolve().relative_to(toplevel.resolve())
    return RepoContext(gh, toplevel, relative, base)


@contextmanager
def base_checkout(repo: RepoContext, sha: str, scratch: Path) -> Iterator[Path]:
    """A temporary worktree of commit ``sha``; yields the sync directory inside it."""
    worktree = scratch / f"base-{sha[:12]}"
    repo.gh.run(["git", "worktree", "add", "--detach", str(worktree), sha])
    try:
        yield worktree / repo.relative
    finally:
        repo.gh.ok(["git", "worktree", "remove", "--force", str(worktree)])


@dataclass(frozen=True)
class BaseRef:
    """The base branch commit reconcile reads, and a warning when it was not fetched.

    Attributes:
        sha: The commit of ``origin/<base>``.
        warning: Empty when the fetch succeeded; else a ``BASE_NOT_FETCHED`` warning.
    """

    sha: str
    warning: dict[str, str] = field(default_factory=dict)


def fresh_base_sha(repo: RepoContext, allow_local: bool = False) -> BaseRef:
    """Fetch ``origin/<base>`` and return its commit (ConfigError when it cannot be resolved).

    ``allow_local`` (a ``--dry-run``, the CI reject preview only): when the
    fetch fails (a checkout with ``persist-credentials: false`` has no git
    credentials for a private repository), the remote-tracking ref already
    present -- the job's checkout of the base branch has just written it -- is
    read instead, with a ``BASE_NOT_FETCHED`` warning naming the commit. A real
    reconcile never does that: it writes production, and a stale local ref
    would put older content back, so a failed fetch stays a ConfigError there.
    The local working tree is never read either way.
    """
    ref = f"refs/remotes/origin/{repo.base}"
    try:
        ref = fetch_branch(repo.gh, repo.base)
        return BaseRef(repo.gh.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"]).strip())
    except KeboolaApiError as exc:
        fetch_error = exc.message
    cannot = ConfigError(
        f"Cannot read origin/{repo.base}: {fetch_error} Reconcile writes the base branch "
        "as it is on the remote, never the local working tree."
    )
    if not allow_local:
        raise cannot from None
    try:
        sha = repo.gh.run(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"]).strip()
    except KeboolaApiError:
        raise cannot from None
    # git's stderr: URL credentials masked, one line, capped (it goes into a CI log).
    reason = " ".join(redact(fetch_error).split())[:300]
    return BaseRef(
        sha,
        {
            "code": "BASE_NOT_FETCHED",
            "message": f"Could not fetch origin/{repo.base}, so this dry run reads the local "
            f"copy of it ({sha[:12]}): {reason} In CI the checkout of the base branch wrote "
            "that copy at the start of the job. The real reconcile fetches again and stops "
            "when it cannot.",
        },
    )


@dataclass(frozen=True)
class ReconcileOptions:
    """What ``sync reconcile`` writes back.

    Attributes:
        project_root: The sync directory (its repository and base branch).
        alias: Project alias.
        configs: ``component_id/config_id`` keys (``--config``).
        pr: Closed Drift PR whose block names the configs and base versions.
        dry_run: A preview: only then may a failed fetch fall back to the local
            ``origin/<base>`` (see :func:`fresh_base_sha`).
    """

    project_root: Path
    alias: str
    configs: tuple[str, ...] = ()
    pr: int | None = None
    dry_run: bool = False


@dataclass
class ReconcilePlan:
    """The checked plan of ``sync reconcile`` (read before the prompt).

    Attributes:
        options: The request.
        branch_id: Production branch ID (the ``isDefault`` branch).
        source_sha: The ``origin/<base>`` commit the configs are read from.
        repo: Repository context.
        items: Per config: ``config``, ``remote_version``, ``expected_version``, ``action``.
        errors: Configs refused.
        ready: Keys that pass every check.
        expected: Version each ready key must still have when push reads it.
        reviewed: Versions explicitly covered by the decision, per configuration.
        components: The production listing the plan was checked against.
        removed_rows: Ready key -> rows added in Keboola that the push deletes.
        warnings: ``{code, message}`` the command reports (``BASE_NOT_FETCHED``).
    """

    options: ReconcileOptions
    branch_id: int
    source_sha: str
    repo: RepoContext
    items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    expected: dict[str, int] = field(default_factory=dict)
    reviewed: dict[str, set[int]] = field(default_factory=dict)
    components: list[dict[str, Any]] = field(default_factory=list)
    removed_rows: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[dict[str, str]] = field(default_factory=list)

    def refuse(self, key: str, code: ErrorCode, message: str, **extra: Any) -> None:
        """Record a refused config."""
        self.errors.append(
            {
                "config": key,
                "error_code": code.value,
                "message": message,
                "retryable": False,
                **extra,
            }
        )

    @property
    def writes_schedules(self) -> bool:
        """True when a config to write back is a schedule, which is then activated too."""
        return any(split_key(key).component_id == SCHEDULER_COMPONENT_ID for key in self.ready)

    def to_dict(self, dry_run: bool = True) -> dict[str, Any]:
        """The plan as the ``--json`` payload: a dry run, or a real run that wrote nothing."""
        return {
            "status": "dry_run" if dry_run else "unchanged",
            "pr": self.options.pr,
            "source": f"origin/{self.repo.base}@{self.source_sha[:12]}",
            "configs": self.items,
            "errors": self.errors,
            "summary": {"ready": len(self.ready), "refused": len(self.errors)},
        }


class GuardedClient:
    """A client whose production listing must still hold the expected versions.

    ``sync push`` reads the listing it diffs and sends each version as
    ``If-Match``. Checking the precondition on THAT listing closes the window
    between the plan and the push: a config changed in between stops the push
    before anything is written.
    """

    def __init__(self, client: Any, expected: dict[str, int], note: str = "") -> None:
        self._client = client
        self._expected = expected
        self._note = note
        self._checked = False

    def __enter__(self) -> Self:
        self._client.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        # Never swallows the exception: a moved version must stop the push.
        self._client.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    # The reconcile writes say where they came from (not "Updated via kbagent sync
    # push"), and `sync drift` reads that text as git-originated.

    def update_config(self, *args: Any, **kwargs: Any) -> Any:
        if self._note:
            kwargs["change_description"] = self._note
        return self._client.update_config(*args, **kwargs)

    def update_config_row(self, *args: Any, **kwargs: Any) -> Any:
        if self._note:
            kwargs["change_description"] = self._note
        return self._client.update_config_row(*args, **kwargs)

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


def _labels(data: dict[str, Any]) -> set[str]:
    return {str(lbl.get("name")) for lbl in data.get("labels") or [] if isinstance(lbl, dict)}


def drift_pr_block(
    repo: RepoContext, scope: DriftScope, number: int, data: dict[str, Any]
) -> DriftBlock:
    """The block of Drift PR ``number`` after the checks every command shares (else INVALID_ARGUMENT)."""
    if DRIFT_LABEL not in _labels(data):
        raise invalid(f"PR #{number} is not a Drift PR (no label {DRIFT_LABEL}).")
    refusal = pr_refusal(
        str(data.get("headRefName") or ""),
        str(data.get("baseRefName") or ""),
        bool(data.get("isCrossRepository")),
        repo.base,
    )
    if refusal:
        raise invalid(f"PR #{number} is not used: {refusal}.")
    try:
        block = DriftBlock.parse(data.get("body"))
    except ValueError as exc:
        raise invalid(f"PR #{number}: {exc}") from None
    if block is None:
        raise invalid(f"PR #{number} has no kbagent-drift block in its description.")
    if block.scope != scope:
        raise invalid(
            f"PR #{number} belongs to project {block.project_id}, directory "
            f"'{block.directory}', not to this one ({scope.project_id}, '{scope.directory}')."
        )
    return block


def _closed_unmerged(number: int, data: dict[str, Any]) -> None:
    state = str(data.get("state") or "").upper()
    if state != "CLOSED" or data.get("mergedAt"):
        raise invalid(
            f"PR #{number} is {state.lower() or 'in an unknown state'}: reconcile --pr only "
            "rejects a Drift PR that was closed without a merge."
        )


def _pr_files(data: dict[str, Any]) -> list[str]:
    return [str(f.get("path") or "") for f in data.get("files") or [] if isinstance(f, dict)]


@dataclass
class _Request:
    """The configs to reconcile and what the Drift PR says about them."""

    keys: list[str]
    expected: dict[str, int | None] = field(default_factory=dict)
    pr_files: list[str] | None = None
    reviewed: dict[str, set[int]] = field(default_factory=dict)


def _request(
    gh: GitHub, options: ReconcileOptions, repo: RepoContext, scope: DriftScope
) -> _Request:
    keys = list(dict.fromkeys(options.configs))
    for key in keys:
        try:
            split_key(key)
        except ValueError as exc:
            raise invalid(f"--config {exc}") from None
    if options.pr is None:
        if not keys:
            raise invalid("Name the configs with --config COMPONENT_ID/CONFIG_ID or --pr N.")
        return _Request(keys)
    gh.check_gh()
    return _rejected_pr(repo, scope, options.pr, keys)


def _rejected_pr(repo: RepoContext, scope: DriftScope, number: int, keys: list[str]) -> _Request:
    data = repo.gh.pr(number)
    _closed_unmerged(number, data)
    block = drift_pr_block(repo, scope, number, data)
    if DRIFT_REJECT_LABEL not in _labels(data):
        # D6 = B (#1065 W16): a plain close (duplicate, superseded, abandoned)
        # changes nothing in production; only an explicit rejection does.
        raise invalid(
            f"PR #{number} was closed without the label {DRIFT_REJECT_LABEL}: a plain "
            "close changes nothing in Keboola. Add the label to reject it (the reject "
            "workflow then reconciles after the environment approval)."
        )
    outside = [k for k in keys if k not in block.configs]
    if outside:
        raise invalid(
            f"Not in Drift PR #{number}: {', '.join(outside)}. "
            "Leave out --config to reconcile every config of the PR."
        )
    keys = keys or list(block.configs)
    reviewed: dict[str, set[int]] = {}
    for row in block.changes:
        version = row.get("version")
        key = row.get("config")
        if type(version) is int and key in block.base_versions:
            reviewed.setdefault(key, set()).add(version)
    return _Request(keys, {k: block.base_versions.get(k) for k in keys}, _pr_files(data), reviewed)


def _in_pr_diff(files: list[str], repo: RepoContext, manifest: Manifest, key: str) -> bool:
    ref = split_key(key)
    entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
    if entry is None:
        return False
    prefix = (repo.relative / branch_tree_path(manifest, None) / entry.path).as_posix()
    return any(f == prefix or f.startswith(f"{prefix}/") for f in files)


def plan_reconcile(service: SyncDriftService, options: ReconcileOptions) -> ReconcilePlan:
    """Check every config against production and the PR before anything is written."""
    local = load_manifest(options.project_root)
    repo = repo_context(
        service.github(options.project_root),
        options.project_root,
        local.git_branching.default_branch or "main",
    )
    scope = DriftScope(local.project.id, repo.directory)
    request = _request(repo.gh, options, repo, scope)
    base = fresh_base_sha(repo, allow_local=options.dry_run)
    sha = base.sha
    project = service.resolve_projects([options.alias])[options.alias]
    client = service.client_factory(project.stack_url, project.token)
    with client:
        prod = service.production_branch_id(client, options.alias)
        components = client.list_components_with_configs(branch_id=prod)
    current = remote_versions(components)
    with (
        scratch_dir("kbagent-reconcile-plan-") as scratch,
        base_checkout(repo, sha, scratch) as root,
    ):
        manifest = load_project_manifest(service.sync_service(), options.alias, project, root)
        plan = ReconcilePlan(options, prod, sha, repo, components=components)
        if base.warning:
            plan.warnings.append(base.warning)
        copy = reconcile_tree(root, scratch / "probe", request.keys, components)
        for key in request.keys:
            _check(plan, manifest, request, current, key, copy.refused.get(key, ""))
        _removed_rows(plan, manifest, components)
    return plan


def _check(
    plan: ReconcilePlan,
    manifest: Manifest,
    request: _Request,
    current: dict[str, int | None],
    key: str,
    refused: str,
) -> None:
    ref = split_key(key)
    tracked = find_branch_entry(manifest, ref.component_id, ref.config_id, None) is not None
    remote = current.get(key)
    want = request.expected.get(key) if plan.options.pr is not None else remote
    item: dict[str, Any] = {
        "config": key,
        "remote_version": remote,
        "expected_version": want,
        "action": "refused",
    }
    plan.items.append(item)
    pr = plan.options.pr
    if not tracked:
        plan.refuse(
            key,
            ErrorCode.NOT_FOUND,
            (
                f"{key} is not in origin/{plan.repo.base} (added in Keboola). Reconcile does "
                "not delete it; use `kbagent config delete` if it is unwanted."
            )
            if key in current
            else f"{key} exists neither in origin/{plan.repo.base} nor in Keboola.",
        )
    elif key not in current:
        plan.refuse(
            key,
            ErrorCode.NOT_FOUND,
            f"{key} was deleted in Keboola. Restore it with `kbagent config restore`, then reconcile again.",
        )
    elif remote is None or want is None:
        plan.refuse(
            key,
            ErrorCode.SYNC_CONFLICT,
            f"{key}: no known production version to check before writing; nothing is written without one.",
        )
    elif pr is not None and remote != want:
        plan.refuse(
            key,
            ErrorCode.SYNC_CONFLICT,
            f"{key} changed in Keboola after Drift PR #{pr} was built (version {remote}, the PR holds {want}); not overwritten. Run `kbagent sync drift` again.",
            remote_version=remote,
            expected_version=want,
        )
    elif request.pr_files is not None and not _in_pr_diff(
        request.pr_files, plan.repo, manifest, key
    ):
        plan.refuse(
            key,
            ErrorCode.INVALID_ARGUMENT,
            f"{key} is in the block of Drift PR #{pr} but the PR does not change its files; not overwritten.",
        )
    elif refused:
        plan.refuse(key, ErrorCode.VALIDATION_ERROR, f"{key}: {refused}")
    else:
        plan.ready.append(key)
        plan.expected[key] = want
        # Manual reconcile decides only the version shown in the plan.
        plan.reviewed[key] = {want} | {v for v in request.reviewed.get(key, set()) if v < want}
        item["action"] = "overwrite"


def _removed_rows(
    plan: ReconcilePlan, manifest: Manifest, components: list[dict[str, Any]]
) -> None:
    for component in components:
        for cfg in component.get("configurations", []) or []:
            key = f"{component.get('id')}/{cfg.get('id')}"
            if key not in plan.ready:
                continue
            ref = split_key(key)
            entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
            tracked = {r.id for r in entry.rows} if entry else set()
            extra = [
                str(r.get("id"))
                for r in cfg.get("rows", []) or []
                if str(r.get("id")) not in tracked
            ]
            if extra:
                plan.removed_rows[key] = extra
    for item in plan.items:
        if item["config"] in plan.removed_rows:
            item["rows_deleted"] = plan.removed_rows[item["config"]]


def reconcile_note(pr: int | None) -> str:
    """The changeDescription of a reconcile write (``_drift_scan.git_originated`` knows it)."""
    if pr is not None:
        return f"Drift rejected: PR #{pr} (kbagent sync reconcile)"
    return "kbagent sync reconcile"


def rejected_versions(
    repo: RepoContext, manifest: Manifest, key: str, history: list[dict[str, Any]], baseline: int
) -> set[int]:
    """Verify legacy rejection pairs against the same PR checks as reconcile.

    Called only for a version advance with no content difference. A note is
    just a lookup hint: the scoped, explicitly rejected PR must have changed
    this config at the immediately preceding version.
    """
    scope = DriftScope(manifest.project.id, repo.directory)
    decided: set[int] = set()
    for write, edit in pairwise(history):
        version = write.get("version")
        if (
            type(version) is not int
            or version <= baseline + 1
            or edit.get("version") != version - 1
        ):
            continue
        match = re.fullmatch(
            r"Drift rejected: PR #([1-9][0-9]{0,9}) \(kbagent sync reconcile\)",
            str(write.get("changeDescription")),
        )
        if not match:
            continue
        try:
            request = _rejected_pr(repo, scope, int(match[1]), [key])
        except KeboolaApiError:
            continue
        if request.expected[key] == version - 1 and _in_pr_diff(
            request.pr_files or [], repo, manifest, key
        ):
            decided.update((version, version - 1))
            decided.update(v for v in request.reviewed.get(key, set()) if v < version)
    return decided


def apply_reconcile(service: SyncDriftService, plan: ReconcilePlan) -> dict[str, Any]:
    """Push the base branch version of the plan's ready configs over production."""
    if plan.options.dry_run or any(w["code"] == "BASE_NOT_FETCHED" for w in plan.warnings):
        # A preview plan may read a local origin/<base>; it never drives a write.
        raise ConfigError(
            f"This plan was made for a dry run from a local copy of origin/{plan.repo.base}; "
            "reconcile again without --dry-run (it fetches origin first)."
        )
    pushed: dict[str, Any] = {}
    errors = list(plan.errors)
    note = reconcile_note(plan.options.pr)
    if plan.ready:

        def guarded(stack_url: str, token: str) -> Any:
            return GuardedClient(service.client_factory(stack_url, token), plan.expected, note)

        with (
            scratch_dir("kbagent-reconcile-") as scratch,
            base_checkout(plan.repo, plan.source_sha, scratch) as root,
            source_checkout(root),
        ):
            tree = scratch / "tree"
            copy = reconcile_tree(root, tree, plan.ready, plan.components)
            for key, reason in copy.refused.items():
                errors.append(
                    {
                        "config": key,
                        "error_code": ErrorCode.VALIDATION_ERROR.value,
                        "message": f"{key}: {reason}",
                        "retryable": False,
                    }
                )
            # A scratch copy of origin/<base> that creates nothing: no apply
            # recovery guard (it would read the scratch manifest, #1065 W14).
            pushed = service.sync_service(guarded).push(
                plan.options.alias,
                tree,
                force=True,
                branch_override=plan.branch_id,
                guard_apply=False,
                # The Scheduler service still runs what the rejected edit set:
                # activate the schedules written back (#1065, A2).
                activate_schedules=plan.writes_schedules,
            )
        keep_activations(service, plan.options, pushed.get("errors") or [])
        errors += [_push_error(e) for e in pushed.get("errors") or []]
    failed = {e.get("config") for e in errors}
    # R6: a run whose push changed nothing (a repeat) is `unchanged`, never `reconciled`.
    written = pushed.get("status") not in (None, "no_changes")
    done = [k for k in plan.ready if k not in failed] if written else []
    # Only confirmed writes, never the head of a later listing. Row mutations
    # carry the confirmed parent version in pushed_details too.
    known: dict[str, set[int]] = {}
    for change in pushed.get("pushed_details") or []:
        parent = change.get("parent_config_id") or change.get("config_id")
        key = f"{change.get('component_id')}/{parent}"
        version = change.get("written_version")
        if key in done and type(version) is int and version > plan.expected[key]:
            known.setdefault(key, plan.reviewed[key].copy()).add(version)
    refresh = refresh_after_reconcile(service, plan, done, known)

    def action(item: dict[str, Any]) -> str:
        if item["config"] in failed:
            return "refused"
        if item["config"] in plan.ready:
            return "overwritten" if written else "unchanged"
        return str(item["action"])

    return {
        "status": "reconciled" if done else "unchanged",
        "pr": plan.options.pr,
        "source": f"origin/{plan.repo.base}@{plan.source_sha[:12]}",
        "change_description": note,
        "configs": [{**item, "action": action(item)} for item in plan.items],
        "errors": errors,
        "push": {
            k: pushed.get(k)
            for k in ("status", "created", "updated", "deleted", "summary")
            if k in pushed
        },
        "summary": {
            "reconciled": len(done),
            "refused": len(errors),
        },
        "baseline": refresh.baseline,
        "warnings": refresh.warnings,
    }


BASELINE_NOT_REFRESHED = "BASELINE_NOT_REFRESHED"


@dataclass(frozen=True)
class BaselineRefresh:
    """What :func:`refresh_after_reconcile` did: the ``baseline`` result key and its warnings."""

    baseline: dict[str, list[str]]
    warnings: list[dict[str, str]]


def refresh_after_reconcile(
    service: SyncDriftService, plan: ReconcilePlan, done: list[str], known: dict[str, set[int]]
) -> BaselineRefresh:
    """Stamp the baseline of the configs reconcile wrote, in the directory it ran in (#1065 b5 D1).

    The push ran on a scratch copy, so the working tree's manifest still holds
    the old baseline: the files equal Keboola now, but the next edit in Keboola
    would read as a conflict. A config whose files here equal what Keboola holds
    now gets a fresh baseline (:mod:`._sync_in_sync`); in CI the drift-reject
    workflow commits it back. Never fails the reconcile: the write is done, so
    any failure here (API, lock, a file or manifest that cannot be read or
    written) is a ``BASELINE_NOT_REFRESHED`` warning.
    """
    if not done:
        return BaselineRefresh({"refreshed": [], "not_refreshed": []}, [])
    root = plan.options.project_root
    try:
        project = service.resolve_projects([plan.options.alias])[plan.options.alias]
        client = service.client_factory(project.stack_url, project.token)
        with client:
            listing = client.list_components_with_configs(branch_id=plan.branch_id)
        stamped = service.sync_service().refresh_baselines(root, done, listing, known)
    except Exception as exc:  # after the production write nothing may crash
        reason = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        why = f"it could not be refreshed: {reason}"
        return BaselineRefresh(
            {"refreshed": [], "not_refreshed": list(done)},
            [_not_refreshed(done, plan.repo.base, why)],
        )
    baseline = {"refreshed": stamped.refreshed, "not_refreshed": stamped.not_refreshed}
    if not stamped.not_refreshed:
        return BaselineRefresh(baseline, [])
    why = "the files in this directory differ from what Keboola holds now"
    return BaselineRefresh(baseline, [_not_refreshed(stamped.not_refreshed, plan.repo.base, why)])


def _not_refreshed(keys: list[str], base: str, why: str) -> dict[str, str]:
    return {
        "code": BASELINE_NOT_REFRESHED,
        "message": (
            f"The baseline of {', '.join(keys)} was not refreshed ({why}). Update this "
            f"checkout of {base} and run `kbagent sync pull` in it: a config whose files equal "
            "Keboola gets a fresh baseline. Until then a new edit in Keboola reads as a conflict."
        ),
    }


def keep_activations(
    service: SyncDriftService, options: ReconcileOptions, errors: list[dict[str, Any]]
) -> None:
    """Leave the schedules reconcile could not activate to the next apply; the error says so.

    Their configurations are written back, so another reconcile or apply finds
    nothing to push for them. Their ids join ``schedules_pending`` of the
    apply record in Keboola. Without a finished record to add them to (no apply
    yet, one running, a token that may not write it) the error names the manual fix.
    """
    failed = [e for e in errors if e.get("change_type") == ACTIVATION_CHANGE]
    ids = [str(e.get("config_id") or "") for e in failed if e.get("config_id") != "*"]
    if not ids:
        return
    next_step = (
        "The configuration is written back, but the Scheduler service still runs the rejected "
        "one, and running reconcile again finds nothing to write. Change the schedule's "
        "description in a pull request: the apply after the merge activates it."
    )
    try:
        project = service.resolve_projects([options.alias])[options.alias]
        directory = record_ops.sync_directory(options.project_root)
        client = service.client_factory(project.stack_url, project.token)
        with client:
            project_id = load_manifest(options.project_root).project.id
            record = record_ops.read_record(client, directory, project_id)
            if record is not None and record.get("status") != STATUS_STARTED:
                waiting = record.get("schedules_pending")
                known = [str(i) for i in waiting] if isinstance(waiting, list) else []
                record["schedules_pending"] = sorted({*known, *ids})
                record_ops.write_record(client, record)
                next_step = (
                    "The configuration is written back, but the Scheduler service still runs the "
                    "rejected one. The next apply activates it (recorded in Keboola); running "
                    "reconcile again finds nothing to write."
                )
    except KeboolaApiError as exc:
        logger.warning("The unactivated schedules could not be recorded: %s", exc.message)
    for error in failed:
        error["message"] = f"{error.get('message', '')} {next_step}".strip()


def _push_error(error: dict[str, Any]) -> dict[str, Any]:
    component_id = error.get("component_id") or ""
    config_id = error.get("parent_config_id") or error.get("config_id") or ""
    return {
        "config": f"{component_id}/{config_id}" if component_id else "",
        "error_code": str(
            error.get("error_code") or error.get("code") or ErrorCode.API_ERROR.value
        ),
        "message": str(error.get("message") or error),
        "retryable": bool(error.get("retryable", False)),
    }


# ----------------------------------------------------------------------
# drift-merge
# ----------------------------------------------------------------------


@dataclass
class _MergeSource:
    """One Drift PR of a drift-merge."""

    number: int
    branch: str
    block: DriftBlock
    open: bool


def drift_merge(
    service: SyncDriftService, root: Path, numbers: list[int], dry_run: bool = False
) -> dict[str, Any]:
    """Fold Drift PRs ``numbers[1:]`` into ``numbers[0]`` and close them.

    A source PR already closed whose configs the target already holds was
    merged by an earlier run (whose close or edit may have failed): it is
    skipped, so a re-run completes the job.
    """
    numbers = list(dict.fromkeys(numbers))
    if len(numbers) < 2:
        raise invalid("Name at least two different Drift PRs: --pr N --pr M.")
    local = load_manifest(root)
    repo = repo_context(service.github(root), root, local.git_branching.default_branch or "main")
    scope = DriftScope(local.project.id, repo.directory)
    gh = repo.gh
    gh.check_gh()
    infos = {n: gh.pr(n) for n in numbers}
    sources: list[_MergeSource] = []
    for number in numbers:
        data = infos[number]
        block = drift_pr_block(repo, scope, number, data)
        is_open = str(data.get("state") or "").upper() == "OPEN"
        sources.append(_MergeSource(number, str(data.get("headRefName")), block, is_open))
    target, others = sources[0], sources[1:]
    if not target.open:
        raise invalid(f"PR #{target.number} (the target) is not open.")
    done = [s for s in others if not s.open and set(s.block.configs) <= set(target.block.configs)]
    stale = [s for s in others if not s.open and s not in done]
    if stale:
        raise invalid(
            f"PR #{stale[0].number} is not open and its configs are not in #{target.number}."
        )
    todo = [s for s in others if s.open]
    try:
        merged = merge_blocks([target.block, *(s.block for s in todo)])
    except ValueError as exc:
        raise KeboolaApiError(
            message=f"Refused: {exc}. Reconcile or close one of the PRs instead.",
            error_code=ErrorCode.SYNC_CONFLICT,
        ) from None
    result: dict[str, Any] = {
        "status": "dry_run" if dry_run else "merged",
        "target": target.number,
        "closed": [s.number for s in todo],
        "already_merged": [s.number for s in done],
        "configs": merged.configs,
        "title": pr_title(merged.changes),
        "url": str(infos[target.number].get("url") or ""),
        "warnings": [],
    }
    if dry_run or not todo:
        return result
    with scratch_dir("kbagent-drift-merge-") as scratch:
        comparison = _fold(repo, target, todo, merged, scratch)
        body_file = scratch / "body.md"
        body_file.write_text(
            update_body(str(infos[target.number].get("body") or ""), merged, comparison),
            encoding="utf-8",
        )
        gh.edit_pr(target.number, title=result["title"], body_file=body_file)
    for source in todo:
        try:
            gh.close_pr(
                source.number, f"Merged into #{target.number} by `kbagent sync drift-merge`."
            )
        except KeboolaApiError as exc:
            result["warnings"].append(
                {
                    "code": "DRIFT_PR_NOT_CLOSED",
                    "message": f"PR #{source.number} was merged into #{target.number} but could not be closed: {exc.message} Close it by hand, or run drift-merge again.",
                }
            )
    return result


def _fold(
    repo: RepoContext,
    target: _MergeSource,
    todo: list[_MergeSource],
    merged: DriftBlock,
    scratch: Path,
) -> list[str]:
    gh = repo.gh
    target_wt = scratch / "target"
    gh.run(["git", "worktree", "add", "--detach", str(target_wt), fetch_branch(gh, target.branch)])
    try:
        for source in todo:
            other_wt = scratch / f"pr-{source.number}"
            gh.run(
                [
                    "git",
                    "worktree",
                    "add",
                    "--detach",
                    str(other_wt),
                    fetch_branch(gh, source.branch),
                ]
            )
            try:
                apply_configs(
                    other_wt / repo.relative, target_wt / repo.relative, source.block.configs
                )
            finally:
                gh.ok(["git", "worktree", "remove", "--force", str(other_wt)])
        listed = ", ".join(f"#{s.number}" for s in todo)
        message = f"{DRIFT_COMMIT_PREFIX} merge Drift PR(s) {listed} into #{target.number}\n\n{merged.render()}"
        if commit(gh, target_wt, repo.relative, message):
            gh.run(["git", "push", "origin", f"HEAD:refs/heads/{target.branch}"], cwd=target_wt)
        return drift_comparison(gh, target_wt, repo.base)
    finally:
        gh.ok(["git", "worktree", "remove", "--force", str(target_wt)])
