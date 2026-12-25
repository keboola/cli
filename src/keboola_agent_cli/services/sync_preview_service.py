"""``sync preview`` and ``sync preview-delete``: a pull request run in a dev branch (#1065 W24).

``preview`` puts a pull request's tree into a Keboola dev branch named
``kbagent-pr-<N>`` and runs the changed transformations there, so a reviewer
sees job status, duration and output row counts before the merge:

1. Read the tree (no network): the configs whose files differ from the
   manifest baseline -- the same notion as ``sync validate --changed``. What
   runs is decided from the component ID only (:mod:`._sync_preview_jobs`),
   at most :data:`PREVIEW_MAX_JOBS` of them.
2. Delete the ``kbagent-pr-<N>`` branch an earlier preview of the same
   repository and PR made, then create it again, stamped with the repository
   and PR (:mod:`._sync_preview_branch`). A branch is never reused: configs an
   earlier preview created there have IDs only that run knew, so pushing into
   it again would create them twice. A branch with that name but without the
   stamp is refused (``PREVIEW_BRANCH_FOREIGN``); one with running jobs too
   (``PREVIEW_BRANCH_BUSY``): kbagent never kills a job.
3. ``sync push --branch`` of a COPY of the tree into the new branch (the
   existing promote path; never ``--force``, so it deletes nothing). The copy
   keeps the working tree and its manifest untouched: push writes the dev
   branch IDs and baselines into the copy, which is then thrown away. ``#``
   values are encrypted before the first write, as in every push.
4. Run each changed config under the ID the push recorded for the DEV BRANCH
   (never a production ID: a config without a dev-branch entry is an error
   item), one after the other with :meth:`JobService.run_job` and
   ``kill_on_timeout`` off: a job still running at the deadline keeps running
   and the rest do not start.
5. Read the row count of each table a job wrote, in the dev branch.

``preview-delete`` deletes the stamped branch (the PR was closed). Both are
filesystem-local CLI commands like ``sync push``: no ``kbagent serve`` route.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config_store import ConfigStore
from ..constants import KEBOOLA_DIR_NAME, PREVIEW_DEFAULT_TIMEOUT_SECONDS, PREVIEW_MAX_JOBS
from ..errors import ErrorCode, KeboolaApiError
from ..models import ProjectConfig
from ..sync import git_change
from ..sync.branch_scope import branch_tree_path, same_branch
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.manifest import Manifest, load_manifest
from ._sync_credentials import source_checkout
from ._sync_preview_branch import (
    owned_preview_branches,
    preview_branch_name,
    refuse_busy,
    repo_identity,
    stamp,
)
from ._sync_preview_flows import flow_hold_reason
from ._sync_preview_jobs import (
    KIND_FLOW,
    JobContext,
    JobRun,
    PreviewTarget,
    read_target,
    run_preview_job,
    table_row_counts,
)
from ._sync_project_guard import load_project_manifest
from ._sync_tree import is_changed, read_local_tree
from ._verify_output import failure, preview_contracts, verify_output
from .base import BaseService, ClientFactory
from .job_service import JobService
from .storage_service import StorageService
from .sync_service import SyncService

# Left out of the tree copy: git history and the held directory lock.
_COPY_IGNORED = frozenset({".git"})
_LOCK_DIR = "lock"
# `warnings[]` code: more changed configs than a preview runs.
JOBS_CAPPED_CODE = "PREVIEW_JOBS_CAPPED"
# Shown in every result: what a preview does not show.
PREVIEW_NOTES = (
    "A preview runs the pull request's code with a write token.",
    (
        "By default only changed transformations run. With --run-flows, eligible flows can also start extractors and writers."
    ),
)


@dataclass(frozen=True)
class PreviewOptions:
    """One ``sync preview`` run.

    Attributes:
        project_root: The sync tree (a checkout of the pull request).
        alias: The project.
        pr: The pull request number (names the dev branch).
        repo: The repository (``OWNER/NAME``) stamped on the branch; ``None``
            reads the ``origin`` remote of *project_root*.
        run_flows: Also run changed flows.
        timeout: Seconds all jobs together may take.
        dry_run: Read only: name the branch and the configs that would run.
    """

    project_root: Path
    alias: str
    pr: int
    repo: str | None = None
    run_flows: bool = False
    timeout: float = PREVIEW_DEFAULT_TIMEOUT_SECONDS
    dry_run: bool = False
    verify_output_file: Path | None = None
    values: bool = False


@dataclass
class _Selection:
    """The changed configs of the tree: those that run, those that do not, and warnings."""

    run: list[PreviewTarget]
    skipped: list[dict[str, str]]
    warnings: list[dict[str, str]] = field(default_factory=list)


class SyncPreviewService(BaseService):
    """Run a pull request's changed configs in a throwaway Keboola dev branch."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        sync_service: SyncService | None = None,
        job_service: JobService | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
        self._sync = sync_service or SyncService(
            config_store=config_store, client_factory=client_factory
        )
        self._jobs = job_service or JobService(
            config_store=config_store, client_factory=client_factory
        )
        self._clock = clock

    # ------------------------------------------------------------------
    # preview
    # ------------------------------------------------------------------

    def preview(self, options: PreviewOptions) -> dict[str, Any]:
        """Push the tree into ``kbagent-pr-<N>`` and run its changed configs there.

        Returns:
            ``status`` (``previewed``; ``no_changes`` or ``nothing_to_run``
            without a branch or a push; ``dry_run``), ``repo``, ``branch``,
            ``push``, ``jobs``, ``skipped``, ``warnings``, ``errors`` (per
            failed item), ``notes`` and ``summary``.

        Raises:
            KeboolaApiError: ``PREVIEW_BRANCH_FOREIGN`` / ``PREVIEW_BRANCH_BUSY``
                (nothing written); INVALID_ARGUMENT without a repository
                identity; an API error of the branch create or the push.
            ConfigError: the tree belongs to another project.
        """
        path = options.verify_output_file
        policy = preview_contracts(path) if path else None
        checks = policy.contracts if policy else []
        targeted = policy.targeted if policy else False
        contract = checks[0] if checks and not targeted else None
        project = self.resolve_projects([options.alias])[options.alias]
        repo = repo_identity(options.repo, options.project_root)
        if options.values:
            visibility = git_change.run(
                options.project_root,
                "repo",
                "view",
                "--json",
                "visibility",
                "--jq",
                ".visibility",
                "--",
                repo,
                program="gh",
                check=False,
            )
            if visibility.returncode or visibility.stdout.strip() != "PRIVATE":
                raise KeboolaApiError(
                    message="--values requires a confirmed private GitHub repository. Public repositories cannot show table data.",
                    error_code=ErrorCode.INVALID_ARGUMENT,
                    status_code=400,
                )
        with tempfile.TemporaryDirectory(prefix="kbagent-preview-") as scratch:
            copy_root = Path(scratch) / "tree"
            with sync_dir_lock(options.project_root, outside=REFUSE):
                manifest = load_project_manifest(
                    self._sync, options.alias, project, options.project_root
                )
                selection = self._select(manifest, options)
                if targeted:
                    configured = {f"{c.component_id}/{c.config_id}": c for c in checks}
                    if any(s["config"] in configured for s in selection.skipped):
                        raise failure("A configured target was skipped in preview.")
                    selection.run[:] = [t for t in selection.run if t.label in configured]
                    checks = [configured[t.label] for t in selection.run]
                if contract and contract.config_id:
                    expected = f"{contract.component_id}/{contract.config_id}"
                    if [t.label for t in selection.run] != [expected] or selection.skipped:
                        raise failure(
                            "This preview requires exactly the transformation named by the output contract."
                        )
                if selection.run and not options.dry_run:
                    _copy_tree(options.project_root, copy_root)
            base = _base_result(options, repo, selection)
            if contract and not selection.run:
                raise failure("No preview job to verify.")
            if not selection.run:
                # Nothing to run: no branch, no push, no cost.
                return {**base, "status": "nothing_to_run" if selection.skipped else "no_changes"}
            client = self._client_factory(project.stack_url, project.token)
            try:
                stale = owned_preview_branches(client, repo, options.pr)
                base["branch"]["replaces"] = [int(b["id"]) for b in stale]
                if options.dry_run:
                    return {**base, "status": "dry_run"}
                refuse_busy(client, stale, options.alias)
                for branch in stale:
                    client.delete_dev_branch(int(branch["id"]))
                created = client.create_dev_branch(
                    name=preview_branch_name(options.pr), description=stamp(repo, options.pr)
                )
            finally:
                client.close()
            branch_id = int(created["id"])
            base["branch"]["id"] = branch_id
            with source_checkout(options.project_root):
                push = self._sync.push(
                    options.alias,
                    copy_root,
                    branch_override=branch_id,
                    change_description=f"kbagent preview of pull request #{options.pr}",
                )
            ids = _dev_branch_ids(load_manifest(copy_root), selection.run, branch_id)
        runs = self._run_jobs(options, project, manifest, branch_id, selection.run, ids, push)
        result = _finish(base, push, runs)
        verified = []
        for contract in checks:
            try:
                matches = [r for r in runs if contract.table_id in r.reported_tables]
                if len(matches) != 1 or (
                    targeted
                    and matches[0].config != f"{contract.component_id}/{contract.config_id}"
                ):
                    raise failure(
                        f"Preview branch {branch_id} needs exactly one job producing the requested table."
                    )
                run = matches[0]
                result["verification"] = verify_output(
                    StorageService(self._config_store, self._client_factory),
                    contract,
                    alias=options.alias,
                    branch_id=branch_id,
                    job_id=str(run.job_id or ""),
                    status=run.status,
                    tables=run.reported_tables,
                )
                verified.append(result["verification"])
            except KeboolaApiError as exc:
                # A failed check still has a preview. Keep its counts and fail the run.
                result["errors"].append(
                    {
                        "config": contract.table_id,
                        "error_code": str(exc.error_code),
                        "message": exc.message,
                        "verification": (exc.details or {}).get("verification", "unverified"),
                    }
                )
        if targeted:
            result["verifications"] = verified
            if len(verified) > 1:
                result.pop("verification", None)
        return result

    def _select(self, manifest: Manifest, options: PreviewOptions) -> _Selection:
        """The changed configs of the production tree (offline, as ``validate --changed``)."""
        branch_path = branch_tree_path(manifest, None)
        tree = read_local_tree(self._sync, manifest, options.project_root, branch_path)
        runnable: list[PreviewTarget] = []
        skipped: list[dict[str, str]] = []
        for config in tree.configs:
            if not is_changed(self._sync, config):
                continue
            target = read_target(
                config.component_id, config.config_id, config.path, config.config_dir
            )
            reason = None if target.runs(options.run_flows) else target.skip_reason()
            if reason is None and target.kind == KIND_FLOW:
                reason = flow_hold_reason(config.config_dir, tree.configs)
            if reason is None:
                runnable.append(target)
            else:
                skipped.append(_skipped(target, reason))
        selection = _Selection(run=runnable[:PREVIEW_MAX_JOBS], skipped=skipped)
        over = runnable[PREVIEW_MAX_JOBS:]
        if over:
            reason = f"over the limit of {PREVIEW_MAX_JOBS} jobs per preview"
            selection.skipped += [_skipped(t, reason) for t in over]
            selection.warnings.append(
                {
                    "code": JOBS_CAPPED_CODE,
                    "message": (
                        f"{len(runnable)} changed configs could run; the preview runs the first "
                        f"{PREVIEW_MAX_JOBS}. Split the pull request to preview the rest."
                    ),
                }
            )
        return selection

    def _run_jobs(
        self,
        options: PreviewOptions,
        project: ProjectConfig,
        manifest: Manifest,
        branch_id: int,
        targets: list[PreviewTarget],
        ids: dict[str, str],
        push: dict[str, Any],
    ) -> list[JobRun]:
        """Run each target that reached the branch, then read its tables' row counts."""
        project_id = project.project_id or manifest.project.id
        stack = project.stack_url.rstrip("/")

        def job_url(job_id: str) -> str:
            return f"{stack}/admin/projects/{project_id}/branch/{branch_id}/queue/{job_id}"

        ctx = JobContext(
            alias=options.alias,
            branch_id=branch_id,
            run_job=self._jobs.run_job,
            job_url=job_url,
            deadline=self._clock() + options.timeout,
            clock=self._clock,
        )
        failed_push = _failed_push_keys(push)
        runs: list[JobRun] = []
        client = self._client_factory(project.stack_url, project.token)
        try:
            for target in targets:
                config_id = ids.get(target.label, "")
                if not config_id or target.label in failed_push:
                    runs.append(_not_pushed(target, config_id, failed_push.get(target.label), push))
                    continue
                started = any(r.job_id for r in runs)
                run = run_preview_job(ctx, target, config_id, first=not started)
                if not run.failed or run.reported_tables:
                    # Right after the job, before the next one: two jobs that
                    # write one table must each show their own count.
                    tables = run.reported_tables or list(target.output_tables)
                    run.tables = table_row_counts(
                        client,
                        tables,
                        branch_id,
                        alias=options.alias,
                        storage=StorageService(self._config_store, self._client_factory)
                        if options.values
                        else None,
                    )
                runs.append(run)
        finally:
            client.close()
        return runs

    # ------------------------------------------------------------------
    # preview-delete
    # ------------------------------------------------------------------

    def delete_preview(
        self,
        alias: str,
        pr: int,
        *,
        repo: str | None = None,
        directory: Path = Path("."),
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete the stamped ``kbagent-pr-<N>`` branch; none is ``not_found`` (exit 0).

        Idempotent: a second run, or a run for a PR that never had a preview,
        finds nothing and changes nothing.

        Raises:
            KeboolaApiError: ``PREVIEW_BRANCH_FOREIGN`` (a branch of that name
                kbagent did not stamp), ``PREVIEW_BRANCH_BUSY`` (jobs running),
                INVALID_ARGUMENT (no repository identity), or the delete's error.
        """
        project = self.resolve_projects([alias])[alias]
        repo = repo_identity(repo, directory)
        name = preview_branch_name(pr)
        client = self._client_factory(project.stack_url, project.token)
        try:
            branches = owned_preview_branches(client, repo, pr)
            ids = [int(b["id"]) for b in branches]
            result: dict[str, Any] = {
                "pr": pr,
                "repo": repo,
                "branch_name": name,
                "branch_ids": ids,
            }
            if not branches:
                return {**result, "status": "not_found"}
            if dry_run:
                return {**result, "status": "dry_run"}
            refuse_busy(client, branches, alias)
            for branch_id in ids:
                client.delete_dev_branch(branch_id)
        finally:
            client.close()
        return {**result, "status": "deleted"}


def _copy_tree(source: Path, target: Path) -> None:
    """Copy the sync tree without ``.git`` and the held lock directory."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = {n for n in names if n in _COPY_IGNORED}
        if Path(directory).name == KEBOOLA_DIR_NAME and _LOCK_DIR in names:
            skipped.add(_LOCK_DIR)
        return skipped

    shutil.copytree(source, target, ignore=ignore, symlinks=True)


def _dev_branch_ids(
    manifest: Manifest, targets: list[PreviewTarget], branch_id: int
) -> dict[str, str]:
    """The ID of each target in the dev branch, from the copy's manifest after the push.

    Push records a dev-branch entry at the same path for every config it
    created or updated there (a promote create or a promote shadow). A target
    without one gets no ID -- never its production ID: the push did not write
    it, so running it would run production's version and report it green.
    """
    ids: dict[str, str] = {}
    for target in targets:
        entry = next(
            (
                c
                for c in manifest.configurations
                if c.component_id == target.component_id
                and c.path == target.path
                and c.branch_id
                and same_branch(manifest, c.branch_id, branch_id)
            ),
            None,
        )
        ids[target.label] = entry.id if entry is not None else ""
    return ids


def _failed_push_keys(push: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Push ``errors[]`` by ``component/config`` (the configs push did not write)."""
    failed: dict[str, dict[str, Any]] = {}
    for error in push.get("errors") or []:
        if error.get("component_id") and error.get("config_id"):
            failed[f"{error['component_id']}/{error['config_id']}"] = error
    return failed


def _not_pushed(
    target: PreviewTarget, config_id: str, error: dict[str, Any] | None, push: dict[str, Any]
) -> JobRun:
    """A changed config the push did not write to the preview branch: an error item, never run.

    Running it would run the version the branch inherited from production
    and report the pull request's change as green.
    """
    if error:
        message = str(error.get("message") or "")
    else:
        held = push.get("skipped") or 0
        message = (
            "The push did not write this configuration to the preview branch (a conflict "
            "with a change made in Keboola, or a remote change), so the pull request's "
            "version was not run."
        )
        if held:
            message += f" Push held back {held} change(s): {push.get('skipped_reason', '')}"
    return JobRun(
        config=target.label,
        name=target.name,
        component_id=target.component_id,
        config_id=config_id,
        status="not_pushed",
        error_code=str((error or {}).get("error_code") or ErrorCode.API_ERROR),
        message=message,
    )


def _skipped(target: PreviewTarget, reason: str) -> dict[str, str]:
    return {"config": target.label, "kind": target.kind, "reason": reason}


def _base_result(options: PreviewOptions, repo: str, selection: _Selection) -> dict[str, Any]:
    return {
        "pr": options.pr,
        "repo": repo,
        "branch": {"name": preview_branch_name(options.pr), "id": None, "replaces": []},
        "run_flows": options.run_flows,
        "timeout_seconds": options.timeout,
        "planned": [t.label for t in selection.run],
        "skipped": selection.skipped,
        "warnings": selection.warnings,
        "jobs": [],
        "errors": [],
        "notes": list(PREVIEW_NOTES),
        "summary": {"jobs": 0, "succeeded": 0, "failed": 0, "skipped": len(selection.skipped)},
    }


def _finish(base: dict[str, Any], push: dict[str, Any], runs: list[JobRun]) -> dict[str, Any]:
    """The ``previewed`` result: push summary, jobs and one error per failed item."""
    push_errors = list(push.get("errors") or [])
    job_errors = [
        {"config": r.config, "error_code": r.error_code, "message": r.message, "job_id": r.job_id}
        for r in runs
        if r.failed
    ]
    run_keys = {r.config for r in runs}
    # A push error of a config that is not run (or not changed) is its own item.
    other_push_errors = [
        {
            "config": f"{e.get('component_id')}/{e.get('config_id')}",
            "error_code": str(e.get("error_code") or ErrorCode.API_ERROR),
            "message": str(e.get("message") or ""),
        }
        for e in push_errors
        if f"{e.get('component_id')}/{e.get('config_id')}" not in run_keys
    ]
    succeeded = sum(1 for r in runs if not r.failed)
    return {
        **base,
        "status": "previewed",
        "push": {
            "status": push.get("status"),
            "created": push.get("created", 0),
            "updated": push.get("updated", 0),
            "errors": push_errors,
            "warnings": push.get("warnings") or [],
            # Changes push held back (conflicts, remote changes): never run.
            "skipped": push.get("skipped", 0),
            "skipped_reason": push.get("skipped_reason", ""),
        },
        "jobs": [r.to_dict() for r in runs],
        "errors": job_errors + other_push_errors,
        "summary": {
            "jobs": len(runs),
            "succeeded": succeeded,
            "failed": len(runs) - succeeded,
            "skipped": len(base["skipped"]),
        },
    }
