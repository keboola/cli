"""``sync validate`` and ``sync plan``: the read-only PR checks of a synced tree (#1065).

``validate`` checks the local files with the checks the write commands run
(see :mod:`._sync_validate`); ``plan`` computes what ``sync push`` would do
from the same diff and push planning (``SyncService.diff`` + ``plan_push``)
and adds a risk class and the run impact (:mod:`._sync_risk`).

Neither writes: no manifest save, no API write. Both hold the directory lock
like ``sync diff``, so a concurrent push cannot change the tree under them.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from ..ai_client import AiServiceClient
from ..config_store import ConfigStore
from ..constants import CONFIG_FILENAME
from ..errors import KeboolaApiError
from ..models import ProjectConfig
from ..sync.branch_mapping import load_branch_mapping
from ..sync.branch_scope import entry_tree, is_production, pending_removal_paths
from ..sync.dir_lock import REFUSE, locks_tree
from ..sync.git_utils import get_current_branch
from ..sync.manifest import Manifest, load_manifest
from . import _sync_credentials as credentials
from . import _sync_overlap as overlap_ops
from . import _sync_push_ops as push_ops
from . import _sync_unapplied as unapplied_ops
from . import _sync_validate as checks
from . import _sync_workspace as sql_workspaces
from ._component_schema import SchemaLookup, fetch_component_schema
from ._sync_branch_resolve import UNLINKED_PRODUCTION_CODE, unlinked_production_note
from ._sync_local_files import (
    LocalFileCheck,
    check_local_files,
    load_config_yaml,
    reuse_parsed_configs,
)
from ._sync_owners import ownership_files_changed, ownership_warning, plan_ownership
from ._sync_project_guard import load_project_manifest
from ._sync_risk import RunConfig, classify, run_impact, run_targets
from ._sync_schedules import (
    DUPLICATE_SCHEDULE_CODE,
    NewSchedule,
    schedules_by_target,
    second_schedules,
)
from ._sync_tree import (
    UNKNOWN_COMPONENT,
    LocalTree,
    TreeConfig,
    is_changed,
    read_local_tree,
    row_files,
)
from .base import BaseService, ClientFactory, make_session_aware_client_factory
from .sync_service import SyncService

AiClientFactory = Callable[[str, str], AiServiceClient]
NO_PROJECT_REASON = "no project is registered or chosen (pass --project ALIAS)"
OFFLINE_REASON = "--offline"
# A warnings[] code: checks did not run because no project is known.
CHECKS_SKIPPED_CODE = "CHECKS_SKIPPED"
REMOTE_CHANGE_TYPES = ("remote_modified", "remote_deleted")


@dataclass(frozen=True)
class TreeChoice:
    """The branch whose tree validate reads, and what chose it (for the result)."""

    branch_id: int | None
    chosen_by: str


class SyncCheckService(BaseService):
    """Read-only checks of a sync working tree: validate and plan."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        ai_client_factory: AiClientFactory | None = None,
        sync_service: SyncService | None = None,
        runner: overlap_ops.Runner = subprocess.run,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
        self._runner = runner
        self._sync = sync_service or SyncService(
            config_store=config_store, client_factory=client_factory
        )
        self._ai_client_factory = ai_client_factory or make_session_aware_client_factory(
            config_store, AiServiceClient
        )

    # ------------------------------------------------------------------
    # validate
    # ------------------------------------------------------------------

    @locks_tree(outside=REFUSE)
    @reuse_parsed_configs()
    def validate(
        self,
        project_root: Path,
        *,
        alias: str | None = None,
        branch_override: int | None = None,
        changed_only: bool = False,
        strict: bool = False,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Validate the local files of one branch tree.

        Args:
            project_root: The sync working tree.
            alias: The project; ``None`` runs offline (no project to ask).
            branch_override: ``--branch``: the tree of this branch.
            changed_only: Only configs that differ from the manifest baseline.
            strict: A schema that cannot be read is an error, not a warning.
            offline: Skip every check that needs the network.

        Returns:
            ``items`` (one per config), ``errors``, ``warnings``,
            ``skipped_checks`` and ``summary``.
        """
        project: ProjectConfig | None = None
        skip_reason = ""
        if offline or alias is None:
            skip_reason = OFFLINE_REASON if offline else NO_PROJECT_REASON
            manifest = load_manifest(project_root)
        else:
            project = self.resolve_projects([alias])[alias]
            manifest = load_project_manifest(self._sync, alias, project, project_root)
        choice = self._branch_id(alias, manifest, project_root, branch_override)
        branch_path = self._sync._resolve_source_branch_path(
            manifest, project_root, choice.branch_id
        )
        base = credentials.baseline_for(project_root, manifest) if manifest.pr_mode else None
        checked = credentials.assess(project_root, branch_path, base)
        findings = checks.Findings(errors=checked.errors, warnings=checked.warnings)
        if checked.errors:
            return _validate_result([], findings, [], branch_path, changed_only, strict)
        tree = read_local_tree(self._sync, manifest, project_root, branch_path)
        local = check_local_files(
            project_root,
            branch_path,
            tree.entries,
            sql_workspaces.effective_ignored_components(manifest),
            pending_removal_paths(manifest, branch_path),
        )
        owners = {c.path for c in tree.configs}
        for warning in checked.warnings:
            if warning.get("check") == "plaintext_secrets":
                relative = Path(warning["file"]).relative_to(branch_path)
                for parent in relative.parents:
                    if parent.as_posix() in owners:
                        warning["path"] = parent.as_posix()
                        break
        targets = [c for c in tree.configs if not changed_only or is_changed(self._sync, c)]
        _local_file_findings(findings, tree, targets, local, changed_only=changed_only)
        run = _Run(self, project, tree, strict, findings)
        pending: list[checks.ScheduleTarget] = []
        for config in targets:
            if config.path not in local.held_paths:
                target = run.check_config(config)
                if target is not None:
                    pending.append(target)
        if pending and project is not None:
            run.check_remote_targets(pending, choice.branch_id)
        if project is not None and any(
            c.entry is None and c.component_id == checks.SCHEDULER_COMPONENT_ID for c in targets
        ):
            new = _new_schedules(
                _run_configs(self._sync, tree), {c.path for c in targets if c.entry is None}
            )
            for finding in self.duplicate_schedules(project, choice.branch_id, new):
                is_duplicate = finding["code"] == DUPLICATE_SCHEDULE_CODE
                bucket = findings.errors if strict and is_duplicate else findings.warnings
                bucket.append({"check": checks.CHECK_DUPLICATE_SCHEDULE, **finding})
        skipped = _skipped_checks(
            run, targets, local, skip_reason, pending if project is None else []
        )
        if manifest.pr_mode:
            touched = {
                f"{c.component_id}/{c.config_id}": c.path
                for c in targets
                if c.config_id
                and c.path not in local.held_paths
                and (changed_only or is_changed(self._sync, c))
            }
            # Only what this branch changed (b5 D2): a change held back on the base
            # branch differs from the baseline here too, but is not this change's.
            touched = overlap_ops.branch_touched(
                project_root,
                manifest.git_branching.default_branch or "main",
                branch_path,
                touched,
                [c.path for c in tree.configs],
            )
            if project is None or alias is None:
                skipped += overlap_ops.offline_notes(skip_reason)
            else:
                found = overlap_ops.drift_overlaps(project_root, manifest, touched, self._runner)
                try:
                    diff = self._sync.diff(
                        alias, project_root, branch_override, unlinked_production=True
                    )
                except KeboolaApiError as exc:  # never a crash of the PR check (NB-6)
                    overlap_ops.not_checked(
                        overlap_ops.CHECK_REMOTE_CHANGED,
                        f"the remote configurations could not be read: {exc.message}",
                        found,
                    )
                else:
                    production = is_production(manifest, choice.branch_id)
                    found.errors += overlap_ops.remote_changed(diff, touched, production)
                findings.errors += found.errors
                skipped += found.skipped
        if alias is None and not offline:
            # No project is not "all checked": a CI job whose secret or alias is
            # missing must not read as a clean pass.
            findings.warnings.append(
                {
                    "check": "project",
                    "code": CHECKS_SKIPPED_CODE,
                    "message": (
                        f"No project is registered or chosen, so {len(skipped)} check(s) did "
                        f"not run (see skipped_checks); the tree {branch_path}/ was read "
                        f"({choice.chosen_by}). Pass --project ALIAS, or --offline to skip "
                        "the network checks on purpose."
                    ),
                }
            )
        result = _validate_result(targets, findings, skipped, branch_path, changed_only, strict)
        result["tree"] = {
            "branch_path": branch_path,
            "branch_id": choice.branch_id,
            "chosen_by": choice.chosen_by,
        }
        return result

    def _branch_id(
        self,
        alias: str | None,
        manifest: Manifest,
        project_root: Path,
        branch_override: int | None,
    ) -> TreeChoice:
        """The branch whose tree is read, chosen as ``sync diff`` / ``push`` choose it.

        With a project: ``--branch``, the git-branch mapping, the active branch,
        the manifest. Without one (no project registered): ``--branch``, then
        the git-branch mapping of the current git branch, then the default tree.
        All of it is local; nothing here calls the API.
        """
        if alias is not None:
            branch_id = self._sync._resolve_branch_id(
                alias, manifest, project_root, branch_override, unlinked_production=True
            )
            note = unlinked_production_note(manifest, project_root, branch_override)
            return TreeChoice(branch_id, f"project '{alias}'" + (f", {note}" if note else ""))
        if branch_override is not None:
            return TreeChoice(branch_override, "--branch")
        if manifest.git_branching.enabled:
            git_branch = get_current_branch(project_root)
            try:
                entry = load_branch_mapping(project_root).get(git_branch) if git_branch else None
            except FileNotFoundError:
                entry = None
            if entry is not None:
                return TreeChoice(entry.keboola_id, f"git branch '{git_branch}' mapping")
        default = manifest.branches[0].id if manifest.branches else None
        return TreeChoice(default, "the default tree, no project")

    def duplicate_schedules(
        self, project: ProjectConfig, branch_id: int | None, new: list[NewSchedule]
    ) -> list[dict[str, Any]]:
        """``DUPLICATE_SCHEDULE`` findings for *new*, from one listing of the project's schedules.

        A listing that fails is one entry with its own code: the check did not
        run, which must not read as "no second schedule".
        """
        if not new:
            return []
        client = self._client_factory(project.stack_url, project.token)
        try:
            with client:
                existing = schedules_by_target(client, branch_id)
        except KeboolaApiError as exc:
            return [
                {
                    "code": str(exc.error_code),
                    "component_id": checks.SCHEDULER_COMPONENT_ID,
                    "message": (
                        "The project's schedules could not be listed "
                        f"({exc.message}); a second schedule for a flow was not checked."
                    ),
                }
            ]
        return second_schedules(new, existing)

    def overlaps(
        self,
        project_root: Path,
        manifest: Manifest,
        touched: dict[str, str],
        diff: dict[str, Any],
        production: bool = True,
    ) -> overlap_ops.OverlapFindings:
        """W15 (PR mode only): touched configs in an open Drift PR, or changed in Keboola."""
        found = overlap_ops.drift_overlaps(project_root, manifest, touched, self._runner)
        found.errors += overlap_ops.remote_changed(diff, touched, production)
        return found

    def schema_lookup(self, project: ProjectConfig, component_id: str) -> SchemaLookup:
        """The component's schema; any failure is "unavailable", never a crash."""
        try:
            return fetch_component_schema(self._ai_client_factory, project, component_id)
        except Exception as exc:  # a transport error must not stop the whole run
            return SchemaLookup(None, unavailable_reason=str(exc) or type(exc).__name__)

    # ------------------------------------------------------------------
    # plan
    # ------------------------------------------------------------------

    @locks_tree(outside=REFUSE)
    @reuse_parsed_configs()
    def plan(
        self, alias: str, project_root: Path, branch_override: int | None = None
    ) -> dict[str, Any]:
        """What a plain ``sync push`` would do, with risk and run impact.

        The changes come from ``SyncService.diff`` split by ``plan_push`` --
        the two steps ``sync push --dry-run`` takes -- so plan never disagrees
        with push. Nothing is written.
        """
        diff = self._sync.diff(alias, project_root, branch_override, unlinked_production=True)
        planned = push_ops.plan_push(diff["changes"], force=False)
        manifest = load_manifest(project_root)
        branch_id = self._sync._resolve_branch_id(
            alias, manifest, project_root, branch_override, unlinked_production=True
        )
        shown = push_ops.add_select_skips(
            self._sync, manifest, project_root, branch_id, planned.changes, {}
        )
        refusals = push_ops.create_refusals(
            self._sync, planned.changes, manifest, project_root, branch_id
        )
        # An edit of only an encrypted value push would hold back fails the check too
        # (push holds it back on production only: the same gate).
        held_secrets = (
            unapplied_ops.secret_edit_errors(diff) if is_production(manifest, branch_id) else []
        )
        errors = list(diff.get("errors") or []) + refusals + held_secrets
        # A create push refuses (and the rows under it) is not something push
        # applies: listed apart, its reason is in errors[].
        refused_keys = {_change_key(r) for r in refusals}
        applied = [c for c in planned.changes if _change_key(c) not in refused_keys]
        refused = [classify(c) for c in planned.changes if _change_key(c) in refused_keys]
        branch_path = self._sync._resolve_source_branch_path(manifest, project_root, branch_id)
        tree = read_local_tree(self._sync, manifest, project_root, branch_path)
        changes = [classify(c) for c in applied]
        _add_placeholder_ids(changes, tree)
        skipped_deletions = [classify(c) for c in planned.skipped_deletions]
        conflicts = [c for c in planned.skipped if c["change_type"] == "conflict"]
        production = is_production(manifest, branch_id)
        # PR mode: `sync pull` does not resolve it (b5 D2); reconcile writes production only.
        if manifest.pr_mode and production:
            conflicts = [
                {**c, "hint": unapplied_ops.conflict_way_out(*unapplied_ops.owner_ids(c))}
                for c in conflicts
            ]
        remote = [c for c in planned.skipped if c["change_type"] in REMOTE_CHANGE_TYPES]
        run_configs = _run_configs(self._sync, tree)
        impact = run_impact(changes + skipped_deletions, run_configs)
        warnings = (diff.get("companion_warnings") or []) + (shown.get("companion_warnings") or [])
        if note := unlinked_production_note(manifest, project_root, branch_override):
            warnings.append(
                {"check": "branch", "code": UNLINKED_PRODUCTION_CODE, "message": f"Planned "
                 f"against production: {note}. Link a dev branch with `sync branch-link` "
                 "to plan against it instead."}
            )  # fmt: skip
        # A planned create of a schedule whose flow is already scheduled.
        created = {
            c.get("path", "")
            for c in changes
            if c["action"] == "create"
            and not c.get("is_row")
            and c.get("component_id") == checks.SCHEDULER_COMPONENT_ID
        }
        new = _new_schedules(run_configs, created)
        if new:
            project = self.resolve_projects([alias])[alias]
            warnings += self.duplicate_schedules(project, branch_id, new)
        # Owners per change and cross-team impact from OWNERS.yml (W25).
        # Held-back deletions too: removing a config another team's flow runs is impact.
        ownership = plan_ownership(
            project_root,
            changes + skipped_deletions,
            impact.to_dict(),
            warnings,
            {
                # The manifest knows deleted configs (no folder); the tree, new ones.
                **{
                    (c.component_id, c.id): c.path
                    for c in manifest.configurations
                    if c.path and entry_tree(manifest, c) == branch_path
                },
                **{(c.component_id, c.config_id): c.path for c in tree.configs if c.config_id},
            },
        )
        report = planned.report()
        actions = [c["action"] for c in changes]
        # The branch edits who must review (#1081 review NB-2): said in the plan.
        owner_files = (
            ownership_files_changed(project_root, manifest.git_branching.default_branch or "main")
            if manifest.pr_mode
            else None
        ) or []
        if owner_files:
            warnings.append(ownership_warning(owner_files))
        skipped_checks: list[dict[str, str]] = []
        if manifest.pr_mode:
            checked = credentials.assess(
                project_root, branch_path, credentials.baseline_for(project_root, manifest)
            )
            errors += checked.errors
            warnings += checked.warnings
            touched = _touched(planned.changes + planned.skipped_deletions + conflicts)
            # A local edit of a config the diff calls remote_deleted is no
            # planned change: take every changed config of the tree too.
            for config in tree.configs:
                if config.config_id and is_changed(self._sync, config):
                    touched.setdefault(f"{config.component_id}/{config.config_id}", config.path)
            # A row change or a local delete names no directory: the manifest's.
            dirs = {
                f"{c.component_id}/{c.id}": c.path
                for c in manifest.configurations
                if c.path and entry_tree(manifest, c) == branch_path
            }
            for held in held_secrets:
                touched.setdefault(overlap_ops.config_key(held), "")
            touched = {key: path or dirs.get(key, "") for key, path in touched.items()}
            touched = overlap_ops.branch_touched(
                project_root,
                manifest.git_branching.default_branch or "main",
                branch_path,
                touched,
                [*dirs.values(), *(c.path for c in tree.configs)],
            )
            found = self.overlaps(project_root, manifest, touched, diff, production)
            errors += found.errors
            skipped_checks = found.skipped
            # A held secret edit of a config this branch did not change (held back on
            # the base branch) is a warning here, not this PR's error (#1120 review NB-1).
            other = [e for e in held_secrets if overlap_ops.config_key(e) not in touched]
            errors = [e for e in errors if not any(e is o for o in other)]
            warnings += [{"code": e["error_code"], "message": e["message"]} for e in other]
        return {
            "branch_path": branch_path,
            "changes": changes,
            "skipped_deletions": skipped_deletions,
            "skipped_deletions_reason": report.get("skipped_deletions_reason", ""),
            "refused_deletions": report.get("refused_deletions", []),
            "refused_creates": refused,
            "conflicts": conflicts,
            "remote_changes": remote,
            # New in Keboola, not in the tree: what `sync diff` lists as remote only.
            "remote_only": diff.get("remote_only") or [],
            "remote_only_rows": diff.get("remote_only_rows") or [],
            "impact": impact.to_dict(),
            "ownership": ownership,
            "ownership_files_changed": owner_files,
            "errors": errors,
            "warnings": warnings,
            "skipped_checks": skipped_checks,
            "summary": {
                "create": actions.count("create"),
                "adopt": actions.count("adopt"),
                "update": actions.count("update"),
                "skipped_deletions": len(skipped_deletions),
                "refused_creates": len(refused),
                "conflicts": len(conflicts),
                "remote_changes": len(remote),
                "remote_only": len(diff.get("remote_only") or [])
                + len(diff.get("remote_only_rows") or []),
                "changes_what_runs": sum(1 for c in changes if c["changes_what_runs"]),
                "errors": len(errors),
            },
        }


def _skipped_checks(
    run: _Run,
    targets: list[TreeConfig],
    local: LocalFileCheck,
    skip_reason: str,
    unchecked_targets: list[checks.ScheduleTarget],
) -> list[dict[str, str]]:
    """Every check that did not run, and why: ``skipped_checks`` of the result."""
    skipped = [{"check": name, "reason": skip_reason} for name in checks.NETWORK_CHECKS]
    skipped = skipped if skip_reason else []
    skipped += [
        {
            "check": checks.CHECK_SCHEDULE_TARGET_REMOTE,
            "path": target.schedule.path,
            "target": f"{target.component_id}/{target.config_id}",
            "reason": f"the target is not in the tree and {skip_reason}",
        }
        for target in unchecked_targets
    ]
    skipped += [
        {
            "check": checks.CHECK_SCHEMA,
            "component_id": component_id,
            "reason": f"{component_id} publishes no configuration schema",
        }
        for component_id in sorted(run.unpublished)
    ]
    skipped += [
        {
            "check": checks.CHECK_ROW_SCHEMA,
            "component_id": component_id,
            "reason": f"{component_id} publishes no row schema; its rows were not checked",
        }
        for component_id in sorted(run.rows_without_schema - run.unpublished)
    ]
    # A directory no manifest entry or _keboola footer names: only the
    # component-free checks ran (file, secrets), so say so.
    skipped += [
        {
            "check": checks.CHECK_SCHEMA,
            "path": config.path,
            "reason": (
                "the component is unknown (no manifest entry and no "
                "_keboola.component_id); only the file and secret checks ran"
            ),
        }
        for config in targets
        if config.component_id == UNKNOWN_COMPONENT and config.path not in local.held_paths
    ]
    return skipped


def _touched(changes: list[dict[str, Any]]) -> dict[str, str]:
    """``component/config`` -> config path of every config a planned change touches."""
    touched: dict[str, str] = {}
    for change in changes:
        key = overlap_ops.config_key(change)
        if key:
            path = change.get("parent_path") if change.get("is_row") else change.get("path")
            touched.setdefault(key, str(path or ""))
    return touched


def _change_key(entry: dict[str, Any]) -> tuple[str, ...]:
    """One identity for a planned change and the refusal ``create_refusals`` made of it."""
    # A row refusal names its parent in ``parent_ref`` (its records hold strings only).
    if entry.get("is_row") or "parent_ref" in entry:
        parent = (
            entry.get("parent_ref") or entry.get("parent_path") or entry.get("parent_config_id")
        )
        return (entry.get("component_id", ""), "row", str(parent or ""), entry.get("path", ""))
    return (entry.get("component_id", ""), "config", "", entry.get("path", ""))


def _add_placeholder_ids(changes: list[dict[str, Any]], tree: LocalTree) -> None:
    """Give a new config the placeholder id its file records (``_keboola.config_id``).

    Diff clears the id of a config push creates, but other new configs (a flow
    task, a schedule target) name it by that placeholder, and push rebinds
    them to the created id. The impact needs the placeholder to see them.
    """
    placeholders = {c.path: c.config_id for c in tree.configs if c.entry is None and c.config_id}
    for change in changes:
        if change.get("is_row") or change.get("config_id"):
            continue
        placeholder = placeholders.get(change.get("path", ""))
        if placeholder:
            change["placeholder_id"] = placeholder


class _Run:
    """The state of one validate run: the schema cache and the findings."""

    def __init__(
        self,
        service: SyncCheckService,
        project: ProjectConfig | None,
        tree: LocalTree,
        strict: bool,
        findings: checks.Findings,
    ) -> None:
        self.service = service
        self.project = project
        self.tree = tree
        self.strict = strict
        self.findings = findings
        self.schemas: dict[str, SchemaLookup] = {}
        self.rows_without_schema: set[str] = set()
        # Components the AI Service has no detail for: a note, never an error.
        self.unpublished: set[str] = set()
        self.tree_ids = tree.ids()
        # A tracked config moved by hand keeps its id at its new path: the old
        # entry is not a delete when the same id is in the tree.
        self.deleted_ids = {(e.component_id, e.id) for e in tree.deleted} - self.tree_ids

    def schema(self, component_id: str) -> SchemaLookup | None:
        """The cached schema lookup; ``None`` offline."""
        if self.project is None:
            return None
        if component_id not in self.schemas:
            lookup = self.service.schema_lookup(self.project, component_id)
            if not lookup.published:
                self.unpublished.add(component_id)
            self.schemas[component_id] = lookup
        return self.schemas[component_id]

    def check_config(self, config: TreeConfig) -> checks.ScheduleTarget | None:
        """Run every local check on one config; return its schedule target to look up.

        A file whose content push cannot use is one ``SYNC_LOCAL_FILE_INVALID``
        item; it never stops the run (the other configs are still checked).
        """
        file = f"{self.tree.branch_path}/{config.path}/{CONFIG_FILENAME}"
        data = load_config_yaml(config.config_dir / CONFIG_FILENAME).data
        if data is None:
            return None  # changed while read; check_local_files saw a valid file
        if problem := checks.extra_problem(data):
            checks.invalid_file(self.findings, config, file, problem)
            return None
        try:
            return self._check_parsed(config, data, file)
        except (TypeError, AttributeError, ValueError) as exc:
            # The type only: the text of such an error can quote a value.
            checks.invalid_file(
                self.findings,
                config,
                file,
                f"its content cannot be read as a configuration ({type(exc).__name__})",
            )
            return None

    def _check_parsed(
        self, config: TreeConfig, data: dict[str, Any], file: str
    ) -> checks.ScheduleTarget | None:
        checks.check_secrets(self.findings, config, data, file=file)
        for row_file in row_files(config):
            row = load_config_yaml(row_file).data
            if row is None:
                continue
            label = checks.row_file_label(self.tree.branch_path, config, row_file)
            checks.check_secrets(self.findings, config, row, file=label)
            if problem := checks.extra_problem(row):
                checks.invalid_file(self.findings, config, label, problem)
            else:
                self.check_row_schema(config, row, label)
        configuration = checks.config_body(config, data)
        if config.component_id == checks.FLOW_COMPONENT_ID:
            self._check_flow(config, configuration)
        elif config.component_id != UNKNOWN_COMPONENT:
            lookup = self.schema(config.component_id)
            if lookup is not None:
                checks.check_schema(
                    self.findings, config, configuration, lookup, strict=self.strict
                )
        for warning in push_ops.local_select_skips(
            self.service._sync,
            config.component_id,
            config.config_dir,
            config_id=config.config_id,
            path=config.path,
        ):
            self.findings.warnings.append({"check": checks.CHECK_SQL, **warning})
        return checks.check_schedule(
            self.findings,
            config,
            configuration,
            tree_ids=self.tree_ids,
            deleted_ids=self.deleted_ids,
        )

    def _check_flow(self, config: TreeConfig, configuration: dict[str, Any]) -> None:
        """The flow checks; online, with the live keboola.flow schema.

        Online, a schema that cannot be read -- or an AI Service answer with
        no schema for keboola.flow, which always has one -- is
        ``SCHEMA_UNAVAILABLE`` and the semantic checks still run.
        """
        lookup = self.schema(config.component_id)
        schema = lookup.schema if lookup is not None else None
        if lookup is not None and schema is None and lookup.published:
            reason = lookup.unavailable_reason or "the AI Service returned no schema for it"
            checks.schema_unavailable(self.findings, config, reason, strict=self.strict)
        try:
            checks.check_flow(self.findings, config, configuration, schema)
        except (jsonschema.SchemaError, jsonschema.exceptions.UnknownType):
            # A broken live schema: say so, and still run the semantic checks.
            reason = "the schema itself is malformed"
            checks.schema_unavailable(self.findings, config, reason, strict=self.strict)
            checks.check_flow(self.findings, config, configuration, None)

    def check_row_schema(self, config: TreeConfig, row: dict[str, Any], label: str) -> None:
        """Validate one row against the component's row schema, when it publishes one.

        A component without a row schema is noted once in ``skipped_checks``;
        an unreadable schema was already reported for the config itself.
        """
        if config.component_id == UNKNOWN_COMPONENT:
            return
        lookup = self.schema(config.component_id)
        if lookup is None or lookup.unavailable_reason or not lookup.published:
            return
        if lookup.row_schema is None:
            self.rows_without_schema.add(config.component_id)
            return
        checks.check_row_schema(
            self.findings, config, row, lookup.row_schema, file=label, strict=self.strict
        )

    def check_remote_targets(
        self, pending: list[checks.ScheduleTarget], branch_id: int | None
    ) -> None:
        """Look the schedule targets the tree lacks up in the project, one listing per component."""
        if self.project is None:
            return
        client = self.service._client_factory(self.project.stack_url, self.project.token)
        known: dict[str, set[str] | None] = {}
        with client:
            for component_id in sorted({t.component_id for t in pending}):
                try:
                    listed = client.list_component_configs(component_id, branch_id=branch_id)
                    known[component_id] = {str(c.get("id", "")) for c in listed}
                except KeboolaApiError as exc:
                    # An unknown component lists nothing; anything else is "not checked".
                    known[component_id] = set() if exc.status_code == 404 else None
                    if known[component_id] is None:
                        self.findings.warnings.append(_unchecked_target(component_id, exc))
        for target in pending:
            ids = known.get(target.component_id)
            if ids is not None and target.config_id not in ids:
                checks.missing_target(self.findings, target)


def _unchecked_target(component_id: str, exc: KeboolaApiError) -> dict[str, Any]:
    return {
        "check": checks.CHECK_SCHEDULE_TARGET_REMOTE,
        "code": str(exc.error_code),
        "component_id": component_id,
        "message": (
            f"Schedule targets of {component_id} could not be looked up in the project "
            f"({exc.message}); they were not checked."
        ),
    }


def _local_file_findings(
    findings: checks.Findings,
    tree: LocalTree,
    targets: list[TreeConfig],
    local: LocalFileCheck,
    *,
    changed_only: bool,
) -> None:
    """Turn ``check_local_files`` errors into findings.

    Each is attributed to the config dir that holds the file. With
    ``--changed`` only the checked configs keep theirs; without it every
    invalid file is reported, also one no config dir claims.
    """
    paths = {c.path for c in targets}
    for error in local.errors:
        rel = error["path"].removeprefix(f"{tree.branch_path}/")
        owner = max(
            (c.path for c in tree.configs if rel.startswith(f"{c.path}/")),
            key=len,
            default=rel.rsplit("/", 1)[0],
        )
        if changed_only and owner not in paths:
            continue
        findings.errors.append(
            {
                "check": checks.CHECK_LOCAL_FILE,
                "code": error["error_code"],
                "component_id": error["component_id"],
                "config_id": error["config_id"],
                "path": owner,
                "file": error["path"],
                "message": error["message"],
            }
        )


def _new_schedules(run_configs: list[RunConfig], paths: set[str]) -> list[NewSchedule]:
    """The schedules at *paths* (new configs) with the config each one starts."""
    return [
        NewSchedule(rc.config_id, rc.path, rc.name, rc.runs[0])
        for rc in run_configs
        if rc.component_id == checks.SCHEDULER_COMPONENT_ID and rc.runs and rc.path in paths
    ]


def _run_configs(service: SyncService, tree: LocalTree) -> list[RunConfig]:
    """The flows and schedules of the tree, with what each starts."""
    found: list[RunConfig] = []
    for config in tree.configs:
        if config.component_id not in (checks.FLOW_COMPONENT_ID, checks.SCHEDULER_COMPONENT_ID):
            continue
        data = service._read_config_file(config.config_dir)
        if data is None:
            continue
        configuration = checks.config_body(config, data)
        found.append(
            RunConfig(
                config.component_id,
                config.config_id,
                str(data.get("name", "")),
                config.path,
                run_targets(config.component_id, configuration),
            )
        )
    return found


def _validate_result(
    targets: list[TreeConfig],
    findings: checks.Findings,
    skipped: list[dict[str, str]],
    branch_path: str,
    changed_only: bool,
    strict: bool,
) -> dict[str, Any]:
    """The ``sync validate`` result: one item per checked config, then the findings."""
    items: list[dict[str, Any]] = []
    for config in targets:
        errors = sum(1 for e in findings.errors if e["path"] == config.path)
        warnings = sum(1 for w in findings.warnings if w.get("path") == config.path)
        items.append(
            {
                "component_id": config.component_id,
                "config_id": config.config_id,
                "path": config.path,
                "status": "error" if errors else ("warning" if warnings else "ok"),
                "errors": errors,
                "warnings": warnings,
            }
        )
    # An error no checked config dir owns (an invalid file in a directory the
    # tree scan does not list, e.g. a new config named "Rows") is its own
    # failed item, so the run still exits 1.
    known = {i["path"] for i in items}
    for path in dict.fromkeys(e["path"] for e in findings.errors if e["path"] not in known):
        first = next(e for e in findings.errors if e["path"] == path)
        items.append(
            {
                "component_id": first.get("component_id", ""),
                "config_id": first.get("config_id", ""),
                "path": path,
                "status": "error",
                "errors": sum(1 for e in findings.errors if e["path"] == path),
                "warnings": 0,
            }
        )
    failed = sum(1 for i in items if i["status"] == "error")
    return {
        "status": "failed" if findings.errors else "ok",
        "branch_path": branch_path,
        "changed_only": changed_only,
        "strict": strict,
        "skipped_checks": skipped,
        "items": items,
        "errors": findings.errors,
        "warnings": findings.warnings,
        "summary": {
            "configs": len(items),
            "failed": failed,
            "errors": len(findings.errors),
            "warnings": len(findings.warnings),
        },
    }
