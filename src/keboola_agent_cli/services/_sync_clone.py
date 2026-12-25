"""The ``sync clone`` composite orchestration (#426).

Extracted from ``sync_service.py``. ``SyncService.clone_project`` is a thin
delegator to :func:`clone_project` here; the pure, client-free override helpers
live in ``..sync.clone``. This function only orchestrates: validate the
reference, copy + re-point + parameterize the tree, run the fresh-target guard,
and push (so push Phase C/D remaps the links between the configs), then list
what the target still needs in ``warnings``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from ..effective_branch import record_branch
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.clone import (
    apply_bucket_map,
    apply_instance_rename,
    apply_variable_values,
    copy_reference_tree,
    drop_source_pull_marks,
    is_fresh_target,
    repoint_default_branch_configs,
    repoint_manifest_project,
)
from ..sync.dir_lock import sync_dir_lock
from ..sync.manifest import load_manifest, save_manifest
from . import _sync_credentials as credentials
from ._sync_clone_warnings import collect_clone_warnings, read_encrypted_values
from ._sync_project_guard import verified_project_id
from ._sync_push_ops import create_refusals
from ._sync_storage import create_buckets_from_export
from .base import find_default_branch_id

if TYPE_CHECKING:
    from .sync_service import SyncService


def _target_default_branch_id(service: SyncService, target_project: Any) -> int | None:
    """Return the target project's default branch id from the API.

    Mirrors ``sync init`` so a fresh clone re-points the manifest onto the
    target's own production branch instead of reusing the source's (CLI-5).
    """
    client = service._client_factory(target_project.stack_url, target_project.token)
    with client:
        branches = client.list_dev_branches()
    return find_default_branch_id(branches)


def _target_project_id(
    service: SyncService, target_alias: str, target_project: Any, target_path: Path
) -> int:
    """Return the stored target project ID, else the one token verification reports."""
    if target_project.project_id is not None:
        return target_project.project_id
    return verified_project_id(service, target_alias, target_project, target_path)


def clone_project(
    service: SyncService,
    source: str | Path,
    target_alias: str,
    target_dir: str | Path,
    *,
    overrides: dict[str, Any] | None = None,
    dry_run: bool = False,
    branch_override: int | None = None,
) -> dict[str, Any]:
    """Clone a reference synced project into a fresh target project (#426).

    Copies the reference tree at ``source`` into ``target_dir``, applies the
    declarative ``overrides`` (``bucket_map``, ``variable_values``,
    ``instance_rename``), re-points the manifest at ``target_alias``'s project,
    and pushes -- so every config is CREATEd fresh and its links (flow and
    orchestrator tasks, schedule targets, variables, shared code) are remapped
    reference->ULID by push Phase C/D.

    Cloning into a fresh target needs no id surgery: the reference's config ids
    do not exist in the target remote, so the diff classifies every config as
    ``added`` and ``created_id_map`` (keyed by the reference id) drives the link
    remaps.

    Idempotent: re-running with an existing ``target_dir`` skips the copy +
    overrides and just pushes, so a clean clone then reports ``no_changes`` /
    ``created: 0``.

    Args:
        service: The owning :class:`SyncService` (for ``resolve_projects`` /
            ``diff`` / ``push``).
        source: A reference synced project dir (must contain
            ``.keboola/manifest.json``).
        target_alias: The project alias to clone INTO (must be a fresh project on
            the first clone).
        target_dir: Where to materialise the clone.
        overrides: Optional dict with ``bucket_map`` (old->new bucket id),
            ``variable_values`` (var name->value), ``instance_rename`` (old
            path prefix->new path prefix), and ``create_buckets`` (bool,
            default True: also create the reference tree's storage buckets in
            the target from ``storage/buckets.json`` -- tables and their data
            are not copied) keys.
        dry_run: Apply overrides + report the diff without pushing.
        branch_override: Optional target branch id.

    Returns:
        A dict matching ``CloneResult``: ``status``
        (``cloned`` | ``no_changes`` | ``dry_run``), ``target_alias``,
        ``target_dir``, ``created``, ``bucket_rewrites``, ``variable_overrides``,
        ``renamed_instances``, ``flow_task_remaps`` (flow tasks only),
        ``link_remaps`` (per kind), ``push`` (the underlying push result),
        ``errors``, ``warnings`` (the push warnings plus the follow-ups the
        target needs, see ``_sync_clone_warnings``; also on ``dry_run``; only
        the run that creates the configs reports them).

    Raises:
        ConfigError: ``source`` is not a synced project, ``target_alias`` is
            unknown, or (first clone) the target project already contains the
            reference's configs (not a fresh target).
    """
    overrides = overrides or {}
    bucket_map = overrides.get("bucket_map") or {}
    variable_values = overrides.get("variable_values") or {}
    instance_rename = overrides.get("instance_rename") or {}
    create_buckets = bool(overrides.get("create_buckets", True))
    source_dir = Path(source)
    target_path = Path(target_dir)
    _reject_overlap(source_dir, target_path)

    # Validate the reference is a synced project.
    try:
        load_manifest(source_dir)
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Source {source_dir} is not a synced project (no "
            ".keboola/manifest.json). Run `kbagent sync pull` there first."
        ) from exc

    target_project = service.resolve_projects([target_alias])[target_alias]

    # The source is read as one snapshot and the target is written by this
    # clone alone: source lock while the tree is prepared, target lock for
    # the whole clone (L5). Taken in that order; a failure releases both.
    # A source this user cannot write (a read-only shared copy) is read
    # without its lock: no run of this user can write it either.
    # An existing directory that is neither fresh nor a clone is refused
    # before its lock folder is created there (item 6); _prepare_target checks
    # again under the lock.
    if not is_fresh_target(target_path):
        load_manifest(target_path)
    target_hold = contextlib.ExitStack()
    with sync_dir_lock(source_dir, read_only_ok=True):
        target_hold.enter_context(sync_dir_lock(target_path))
        try:
            prepared = _prepare_target(
                service,
                source_dir,
                target_path,
                target_alias,
                target_project,
                branch_override=branch_override,
                overrides=(bucket_map, variable_values, instance_rename),
            )
        except BaseException:
            target_hold.close()
            raise
    with target_hold:
        return _clone_prepared(
            service,
            target_alias,
            target_path,
            target_project,
            prepared,
            bucket_map=bucket_map,
            create_buckets=create_buckets,
            dry_run=dry_run,
            branch_override=branch_override,
        )


@dataclass(frozen=True)
class _Prepared:
    """The target tree after the copy step: whether it existed, and the override counts."""

    already_cloned: bool
    bucket_rewrites: int = 0
    variable_overrides: int = 0
    renamed_instances: int = 0


def _reject_overlap(source_dir: Path, target_path: Path) -> None:
    """Refuse a target that is the source, or inside it, or holds it (L5, risk 3)."""
    source_root, target_root = source_dir.resolve(), target_path.resolve()
    if (
        source_root == target_root
        or source_root in target_root.parents
        or target_root in source_root.parents
    ):
        raise ConfigError(
            f"The clone target {target_path} must not be the source {source_dir} or inside "
            "it, and the source must not be inside the target. Use a separate directory."
        )


def _prepare_target(
    service: SyncService,
    source_dir: Path,
    target_path: Path,
    target_alias: str,
    target_project: Any,
    *,
    branch_override: int | None,
    overrides: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
) -> _Prepared:
    """Copy and parameterize a fresh target, or repair an existing clone's manifest."""
    bucket_map, variable_values, instance_rename = overrides
    bucket_rewrites = 0
    variable_overrides = 0
    renamed_instances = 0
    already_cloned = not is_fresh_target(target_path)
    # The manifest must name the real target project, or the diff and push
    # below refuse the tree (CLI-31). A clone made before that wrote id 0
    # when the alias had no stored project_id; such a manifest is repaired.
    if already_cloned and (manifest := load_manifest(target_path)).project.id == 0:
        manifest.project.id = _target_project_id(service, target_alias, target_project, target_path)
        save_manifest(target_path, manifest)

    if not already_cloned:
        # Resolved before the first write: a failed token verification must
        # leave no target directory, or the retry would take the
        # already-cloned path with the source manifest still in place.
        target_project_id = _target_project_id(service, target_alias, target_project, target_path)
        copy_reference_tree(source_dir, target_path)
        manifest = load_manifest(target_path)
        # Capture the source's own default branch id BEFORE the re-point moves
        # it, so only the configs that lived on it get re-pointed (dev-branch
        # entries keep their branch id and their own tree).
        source_default_branch_id = manifest.branches[0].id if manifest.branches else None
        # Resolve the target's default branch from the API only when no
        # explicit --branch is given (#744 -- --branch skips the extra call).
        target_default_branch_id = (
            _target_default_branch_id(service, target_project) if branch_override is None else None
        )
        # The branch that becomes the manifest's default tree in the target:
        # the resolved target default, or the explicit --branch. Setting it as
        # branches[0].id makes every stamped config resolve to the default tree
        # (where the copied files live), not a synthetic 'branch-<id>' dir that
        # would orphan it from diff/push (CLI-9). --branch still wins in
        # _resolve_branch_id, so this only aligns the tree, never the API target.
        repoint_manifest_project(
            manifest,
            project_id=target_project_id,
            api_host=urlparse(target_project.stack_url).netloc,
            default_branch_id=(
                branch_override if branch_override is not None else target_default_branch_id
            ),
        )
        # Move the source-default-branch configs onto the branch push will
        # actually resolve for the target, so the create-path writeback matches
        # its placeholder and forwards KBC.* metadata (the config folder).
        # Deriving it from _resolve_branch_id covers a git-branching production
        # clone (resolves to None -> 0), a plain clone (the numeric default),
        # and --branch (the override) -- keeping gotchas.md's promise (CLI-9).
        push_branch_id = service._resolve_branch_id(
            target_alias, manifest, target_path, branch_override=branch_override
        )
        repoint_default_branch_configs(
            manifest,
            source_default_branch_id=source_default_branch_id,
            new_branch_id=push_branch_id or 0,
        )
        drop_source_pull_marks(manifest)
        bucket_rewrites = apply_bucket_map(target_path, manifest, bucket_map)
        variable_overrides = apply_variable_values(target_path, manifest, variable_values)
        renamed_instances = apply_instance_rename(target_path, manifest, instance_rename)
        save_manifest(target_path, manifest)

    return _Prepared(already_cloned, bucket_rewrites, variable_overrides, renamed_instances)


def _clone_prepared(
    service: SyncService,
    target_alias: str,
    target_path: Path,
    target_project: Any,
    prepared: _Prepared,
    *,
    bucket_map: dict[str, Any],
    create_buckets: bool,
    dry_run: bool,
    branch_override: int | None,
) -> dict[str, Any]:
    """Diff, guard and push a prepared target (under its directory lock)."""
    already_cloned = prepared.already_cloned
    override_counts = {
        "bucket_rewrites": prepared.bucket_rewrites,
        "variable_overrides": prepared.variable_overrides,
        "renamed_instances": prepared.renamed_instances,
    }

    # Overrides have already been applied under the target lock. The source
    # project's pull hashes cannot exempt a transfer to a different project.
    manifest = load_manifest(target_path)
    if manifest.pr_mode:
        # A refused clone or dry run leaves a prepared directory but has
        # never established ownership of any target configuration. Source
        # pull marks were stripped, so only a real target write can stamp one.
        already_cloned = already_cloned and any(
            cfg.metadata.get("pull_hash") for cfg in manifest.configurations
        )
        target = service._resolve_branch_id(target_alias, manifest, target_path, branch_override)
        branch = service._resolve_source_branch_path(manifest, target_path, target)
        blocked = credentials.scan(target_path, (target_path / branch).rglob("*"))
        if blocked:
            for finding in blocked:
                if finding.get("secret_keys"):
                    finding["message"] = (
                        f"{finding['file']}: {', '.join(finding['secret_keys'])}. Encrypt the value or add a reviewed allowlist entry in {credentials.ALLOW}."
                    )
            if not dry_run:
                raise KeboolaApiError(
                    message=blocked[0]["message"],
                    status_code=0,
                    error_code=ErrorCode(blocked[0]["code"]),
                    details={"errors": blocked},
                )
            return {
                "status": "dry_run",
                "target_alias": target_alias,
                "target_dir": str(target_path),
                "summary": {"added": 0},
                "warnings": [],
                "errors": blocked,
                "credential_preflight_failed": True,
                **override_counts,
            }

    # Every run reads the diff before it pushes: the dry run reports it, the
    # fresh-target guard checks it, and the encrypted values are read from the
    # same changes. They are read before the push, because push encrypts a
    # plaintext `#` value for the target and writes the ciphertext back.
    diff_result = service.diff(target_alias, target_path, branch_override=branch_override)
    changes = diff_result.get("changes", [])
    tree_args: dict[str, Any] = {
        "target_alias": target_alias,
        "target_path": target_path,
        "branch_override": branch_override,
    }
    encrypted = read_encrypted_values(service, changes=changes, **tree_args)

    if dry_run:
        return {
            "status": "dry_run",
            "target_alias": target_alias,
            "target_dir": str(target_path),
            "summary": diff_result["summary"],
            "warnings": collect_clone_warnings(
                service, changes=changes, encrypted=encrypted, dry_run=True, **tree_args
            ),
            # The files the real clone's push holds back (SYNC_LOCAL_FILE_INVALID)
            # and the creates it refuses (T1, round 5).
            "errors": list(diff_result.get("errors") or [])
            + _dry_run_refusals(service, changes, tree_args),
            **override_counts,
        }

    # Fresh-target guard: on a first clone every one of OUR configs must be a
    # CREATE. A non-'added' change means a reference id already exists in the
    # target -> not a fresh target; refuse rather than UPDATE a stranger's config.
    if not already_cloned:
        collisions = [
            f"{c.get('component_id')}/{c.get('config_id')}"
            for c in changes
            if c["change_type"] != "added"
        ]
        if collisions:
            raise ConfigError(
                "Clone requires a fresh target project, but these configs already "
                f"exist there: {', '.join(collisions[:10])}. Use a new/empty target "
                "project, or remove the existing configs first."
            )

    bucket_result = None
    if create_buckets:
        bucket_client = service._client_factory(target_project.stack_url, target_project.token)
        # The buckets are created without a branch: in production.
        record_branch(service._config_store, target_alias, None, "production", fixed=True)
        with bucket_client:
            bucket_result = create_buckets_from_export(bucket_client, target_path, bucket_map)

    # A clone never activates schedules, also from a reference tree with prMode: true (#1065).
    push_result = service.push(
        target_alias, target_path, branch_override=branch_override, activate_schedules=False
    )
    status = "no_changes" if push_result.get("status") == "no_changes" else "cloned"
    clone_warnings = collect_clone_warnings(
        service,
        changes=push_result.get("pushed_details", []),
        encrypted=encrypted,
        dry_run=False,
        **tree_args,
    )
    return {
        "status": status,
        "target_alias": target_alias,
        "target_dir": str(target_path),
        "created": push_result.get("created", 0),
        "flow_task_remaps": push_result.get("flow_task_remaps", 0),
        "link_remaps": push_result.get("link_remaps", {}),
        "buckets_created": len(bucket_result.created) if bucket_result else 0,
        "buckets_skipped": len(bucket_result.skipped) if bucket_result else 0,
        "bucket_errors": bucket_result.errors if bucket_result else [],
        "linked_buckets": bucket_result.linked if bucket_result else [],
        "push": push_result,
        "errors": push_result.get("errors", []),
        "warnings": [*push_result.get("warnings", []), *clone_warnings],
        **override_counts,
    }


def _dry_run_refusals(
    service: SyncService, changes: list[dict[str, Any]], tree_args: dict[str, Any]
) -> list[dict[str, str]]:
    """The creates the clone's push would refuse, read from the tree it pushes."""
    if not any(c.get("change_type") == "added" and not c.get("is_row") for c in changes):
        return []
    root = tree_args["target_path"]
    manifest = load_manifest(root)
    branch_id = service._resolve_branch_id(
        tree_args["target_alias"], manifest, root, branch_override=tree_args["branch_override"]
    )
    return create_refusals(service, changes, manifest, root, branch_id)
