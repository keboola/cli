"""``sync validate`` and ``sync plan``: the read-only PR checks of a synced tree (#1065).

``validate`` checks the local files with the checks the write commands run
(see :mod:`._sync_validate`); ``plan`` computes what ``sync push`` would do
from the same diff and push planning (``SyncService.diff`` + ``plan_push``)
and adds a risk class and the run impact (:mod:`._sync_risk`).

Neither writes: no manifest save, no API write. Both hold the directory lock
like ``sync diff``, so a concurrent push cannot change the tree under them.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..ai_client import AiServiceClient
from ..config_store import ConfigStore
from ..constants import CONFIG_FILENAME
from ..errors import KeboolaApiError
from ..models import ProjectConfig
from ..sync.branch_scope import pending_removal_paths
from ..sync.dir_lock import REFUSE, locks_tree
from ..sync.manifest import Manifest, load_manifest
from . import _sync_push_ops as push_ops
from . import _sync_validate as checks
from . import _sync_workspace as sql_workspaces
from ._component_schema import SchemaLookup, fetch_component_schema
from ._sync_local_files import LocalFileCheck, check_local_files, load_config_yaml
from ._sync_project_guard import load_project_manifest
from ._sync_risk import RunConfig, classify, run_impact, run_targets
from ._sync_tree import LocalTree, TreeConfig, is_changed, read_local_tree, row_files
from .base import BaseService, ClientFactory, make_session_aware_client_factory
from .sync_service import SyncService

AiClientFactory = Callable[[str, str], AiServiceClient]
NO_PROJECT_REASON = "no project is registered or chosen (pass --project ALIAS)"
OFFLINE_REASON = "--offline"
REMOTE_CHANGE_TYPES = ("remote_modified", "remote_deleted")


class SyncCheckService(BaseService):
    """Read-only checks of a sync working tree: validate and plan."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        ai_client_factory: AiClientFactory | None = None,
        sync_service: SyncService | None = None,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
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
        branch_id = self._branch_id(alias, manifest, project_root, branch_override)
        branch_path = self._sync._resolve_source_branch_path(manifest, project_root, branch_id)
        tree = read_local_tree(self._sync, manifest, project_root, branch_path)
        local = check_local_files(
            project_root,
            branch_path,
            tree.entries,
            sql_workspaces.effective_ignored_components(manifest),
            pending_removal_paths(manifest, branch_path),
        )
        targets = [c for c in tree.configs if not changed_only or is_changed(self._sync, c)]
        findings = checks.Findings()
        _local_file_findings(findings, tree, targets, local, changed_only=changed_only)
        run = _Run(self, project, tree, strict, findings)
        pending: list[checks.ScheduleTarget] = []
        for config in targets:
            if config.path not in local.held_paths:
                target = run.check_config(config)
                if target is not None:
                    pending.append(target)
        if pending and project is not None:
            run.check_remote_targets(pending, branch_id)
        skipped = (
            [{"check": name, "reason": skip_reason} for name in checks.NETWORK_CHECKS]
            if skip_reason
            else []
        )
        return _validate_result(targets, findings, skipped, branch_path, changed_only, strict)

    def _branch_id(
        self,
        alias: str | None,
        manifest: Manifest,
        project_root: Path,
        branch_override: int | None,
    ) -> int | None:
        """The branch whose tree is read; without a project, --branch or the default tree."""
        if alias is not None:
            return self._sync._resolve_branch_id(alias, manifest, project_root, branch_override)
        if branch_override is not None:
            return branch_override
        return manifest.branches[0].id if manifest.branches else None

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
    def plan(
        self, alias: str, project_root: Path, branch_override: int | None = None
    ) -> dict[str, Any]:
        """What a plain ``sync push`` would do, with risk and run impact.

        The changes come from ``SyncService.diff`` split by ``plan_push`` --
        the two steps ``sync push --dry-run`` takes -- so plan never disagrees
        with push. Nothing is written.
        """
        diff = self._sync.diff(alias, project_root, branch_override=branch_override)
        planned = push_ops.plan_push(diff["changes"], force=False)
        manifest = load_manifest(project_root)
        branch_id = self._sync._resolve_branch_id(alias, manifest, project_root, branch_override)
        shown = push_ops.add_select_skips(
            self._sync, manifest, project_root, branch_id, planned.changes, {}
        )
        errors = list(diff.get("errors") or []) + push_ops.create_refusals(
            self._sync, planned.changes, manifest, project_root, branch_id
        )
        branch_path = self._sync._resolve_source_branch_path(manifest, project_root, branch_id)
        tree = read_local_tree(self._sync, manifest, project_root, branch_path)
        changes = [classify(c) for c in planned.changes]
        skipped_deletions = [classify(c) for c in planned.skipped_deletions]
        conflicts = [c for c in planned.skipped if c["change_type"] == "conflict"]
        remote = [c for c in planned.skipped if c["change_type"] in REMOTE_CHANGE_TYPES]
        impact = run_impact(changes + skipped_deletions, _run_configs(self._sync, tree))
        warnings = (diff.get("companion_warnings") or []) + (shown.get("companion_warnings") or [])
        report = planned.report()
        actions = [c["action"] for c in changes]
        return {
            "branch_path": branch_path,
            "changes": changes,
            "skipped_deletions": skipped_deletions,
            "skipped_deletions_reason": report.get("skipped_deletions_reason", ""),
            "refused_deletions": report.get("refused_deletions", []),
            "conflicts": conflicts,
            "remote_changes": remote,
            "impact": impact.to_dict(),
            "errors": errors,
            "warnings": warnings,
            "summary": {
                "create": actions.count("create"),
                "update": actions.count("update"),
                "delete": actions.count("delete"),
                "skipped_deletions": len(skipped_deletions),
                "conflicts": len(conflicts),
                "remote_changes": len(remote),
                "changes_what_runs": sum(1 for c in changes if c["changes_what_runs"]),
                "errors": len(errors),
            },
        }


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
        self.tree_ids = tree.ids()
        self.deleted_ids = {(e.component_id, e.id) for e in tree.deleted}

    def schema(self, component_id: str) -> SchemaLookup | None:
        """The cached schema lookup; ``None`` offline."""
        if self.project is None:
            return None
        if component_id not in self.schemas:
            self.schemas[component_id] = self.service.schema_lookup(self.project, component_id)
        return self.schemas[component_id]

    def check_config(self, config: TreeConfig) -> checks.ScheduleTarget | None:
        """Run every local check on one config; return its schedule target to look up."""
        data = load_config_yaml(config.config_dir / CONFIG_FILENAME).data
        if data is None:
            return None  # changed while read; check_local_files saw a valid file
        branch = self.tree.branch_path
        checks.check_secrets(
            self.findings, config, data, file=f"{branch}/{config.path}/{CONFIG_FILENAME}"
        )
        for row_file in row_files(config.config_dir):
            row = load_config_yaml(row_file).data
            if row is not None:
                label = checks.row_file_label(branch, config, row_file.parent.name)
                checks.check_secrets(self.findings, config, row, file=label)
        configuration = checks.config_body(config, data)
        if config.component_id == checks.FLOW_COMPONENT_ID:
            lookup = self.schema(config.component_id)
            schema = lookup.schema if lookup is not None else None
            if lookup is not None and schema is None and lookup.unavailable_reason:
                checks.check_schema(
                    self.findings, config, configuration, lookup, strict=self.strict
                )
            checks.check_flow(self.findings, config, configuration, schema)
        elif config.component_id != "unknown":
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
