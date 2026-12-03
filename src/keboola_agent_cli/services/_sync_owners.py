"""Ownership in ``sync plan``, ``sync report`` and ``sync owners generate-codeowners`` (#1065, W25).

The owners file and its matching live in :mod:`..sync.owners`; this module
applies it to what the commands already computed:

- :func:`plan_ownership` adds ``owner`` to each planned change and lists the
  cross-team impact: a flow of team A whose task runs a changed config of
  team B (the plan already knows which flows run a changed config).
- :func:`report_ownership` groups the report's commits and failed jobs per
  team and service and lists the production flows no rule owns.
- :func:`generate_codeowners` writes the kbagent block of the repository's
  CODEOWNERS file, keeping every hand-written line.

A missing ``OWNERS.yml`` is never an error here: the sections say
``checked: false``. An invalid one is a warning in plan and report (a review
comment must not die on it) and an error in ``generate-codeowners``.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import KeboolaApiError
from ..sync import git_change
from ..sync.branch_scope import branch_tree_path, entry_tree, promoted_from
from ..sync.code_first import OWNERSHIP_FILES_CHANGED_CODE, OWNERSHIP_LINE
from ..sync.manifest import Manifest
from ..sync.owners import (
    OWNERS_FILENAME,
    Owners,
    TreeConfigRef,
    check_inside_repo,
    find_codeowners,
    load_owners,
    manual_overrides,
    merge_block,
    owners_error,
    render_block,
    write_example_owners,
    write_text_safely,
)

if TYPE_CHECKING:
    from .sync_service import SyncService

# The kbagent workflows ci-init writes, owned by `meta_owners` like OWNERS.yml.
META_WORKFLOWS = ".github/workflows/kbagent-*.yml"
NO_OWNERS_REASON = f"no {OWNERS_FILENAME} in the sync directory"


def _load(root: Path, warnings: list[dict[str, str]]) -> tuple[Owners | None, str]:
    """The owners file, or None with the reason; an invalid file becomes a warning."""
    try:
        owners = load_owners(root)
    except KeboolaApiError as exc:
        warnings.append({"code": "OWNERS_FILE_INVALID", "message": exc.message})
        return None, f"{OWNERS_FILENAME} is invalid"
    return owners, "" if owners else NO_OWNERS_REASON


OWNERS_COMMIT_STEP = (
    "Commit OWNERS.yml (and the manifest) to the base branch, or let the first "
    "'kbagent change create' carry it into that change: it is part of the sync tree."
)


def write_example_owners_file(root: Path) -> list[str]:
    """``[path]`` of the example ``OWNERS.yml`` written by ``sync init --gitops``; [] if kept."""
    written = write_example_owners(root)
    return [str(written)] if written else []


def owners_next_step(result: dict[str, Any], files_created: list[str]) -> dict[str, Any]:
    """Add ``next_step`` to a ``sync init`` result that wrote the example ``OWNERS.yml``.

    The file is new and uncommitted; the E2E run (#1065 D1) showed that nobody
    is told it has to reach git.
    """
    if any(Path(f).name == OWNERS_FILENAME for f in files_created):
        result["next_step"] = OWNERS_COMMIT_STEP
    return result


def tree_configs(manifest: Manifest) -> list[TreeConfigRef]:
    """The configurations of the production tree, with tree-relative directories."""
    tree = branch_tree_path(manifest, None)
    return [
        TreeConfigRef(cfg.component_id, cfg.path)
        for cfg in manifest.configurations
        if cfg.path and promoted_from(cfg) is None and entry_tree(manifest, cfg) == tree
    ]


def local_tree_configs(service: SyncService, manifest: Manifest, root: Path) -> list[TreeConfigRef]:
    """The production tree's configurations as found ON DISK (the plan's tree reader).

    Also a new configuration folder with no ID yet, or one moved since the
    last pull: its reviewers must be in CODEOWNERS before its PR merges.
    """
    from ._sync_tree import read_local_tree

    tree = read_local_tree(service, manifest, root, branch_tree_path(manifest, None))
    return [TreeConfigRef(c.component_id, c.path) for c in tree.configs if c.path]


def _change_path(change: dict[str, Any], config_paths: dict[tuple[str, str], str]) -> str:
    """The configuration directory a change belongs to (a row: its parent's, tree-relative).

    A deleted configuration has no path in the diff (its folder is gone): the
    manifest's path, from ``config_paths``, is used.
    """
    if not change.get("is_row"):
        if change.get("path"):
            return str(change["path"])
        key = (str(change.get("component_id", "")), str(change.get("config_id", "")))
        return config_paths.get(key, "")
    if change.get("parent_path"):
        return str(change["parent_path"])
    key = (str(change.get("component_id", "")), str(change.get("parent_config_id", "")))
    return config_paths.get(key, "")


def _owner_dict(owners: Owners, component_id: str, path: str) -> dict[str, Any] | None:
    owner = owners.owner_of(component_id, path)
    return owner.to_dict() if owner else None


def plan_ownership(
    root: Path,
    changes: list[dict[str, Any]],
    impact: dict[str, Any],
    warnings: list[dict[str, str]],
    config_paths: dict[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    """``ownership`` of a plan; sets ``owner`` on every entry of ``changes`` (None = unowned).

    ``changes`` includes the deletions a plain push holds back: removing a
    config another team's flow runs is cross-team impact too.
    ``config_paths`` maps ``(component_id, config_id)`` to the config dir in
    the plan's tree, so a row change is owned like its configuration.
    """
    config_paths = config_paths or {}
    owners, reason = _load(root, warnings)
    if owners is None:
        for change in changes:
            change["owner"] = None
        return {"checked": False, "reason": reason, "teams": [], "cross_team": [], "unowned": 0}
    by_id: dict[str, dict[str, Any] | None] = {}
    teams: Counter[str] = Counter()
    unowned = 0
    for change in changes:
        owner = _owner_dict(
            owners, str(change.get("component_id", "")), _change_path(change, config_paths)
        )
        change["owner"] = owner
        if owner:
            teams[owner["team"]] += 1
        else:
            unowned += 1
        ident = change.get("parent_config_id") if change.get("is_row") else None
        ident = ident or change.get("config_id") or change.get("placeholder_id")
        if ident:
            by_id[f"{change.get('component_id', '')}/{ident}"] = owner
    cross: list[dict[str, Any]] = []
    for flow in impact.get("flows", []):
        flow_owner = _owner_dict(owners, flow.get("component_id", ""), flow.get("path", ""))
        flow_team = flow_owner["team"] if flow_owner else None
        for label in flow.get("runs_changed", []):
            config_owner = by_id.get(label)
            config_team = config_owner["team"] if config_owner else None
            if config_team and config_team != flow_team:
                cross.append(
                    {
                        "flow": flow.get("label", ""),
                        "flow_name": flow.get("name", ""),
                        "flow_team": flow_team,
                        "config": label,
                        "config_team": config_team,
                    }
                )
    return {
        "checked": True,
        "file": OWNERS_FILENAME,
        "teams": [{"team": t, "changes": n} for t, n in sorted(teams.items())],
        "cross_team": cross,
        "unowned": unowned,
    }


def _strip_tree(path: str, tree: str) -> str:
    return path[len(tree) + 1 :] if path.startswith(f"{tree}/") else path


def report_ownership(
    root: Path,
    manifest: Manifest,
    report: dict[str, Any],
    flows: list[dict[str, Any]],
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    """Per-team and per-service activity and failures; flows no rule owns.

    ``flows`` are the production flows (``{config_id, name, path}``, path with
    the tree). Also sets ``report["unowned"]["ownerless_flows"]`` and
    ``owners_checked``.
    """
    owners, reason = _load(root, warnings)
    unowned = report["unowned"]
    unowned["owners_checked"] = owners is not None
    unowned["ownerless_flows"] = []
    if owners is None:
        return {"checked": False, "reason": reason, "teams": [], "services": []}
    tree = branch_tree_path(manifest, None)
    paths = {
        (cfg.component_id, cfg.id): cfg.path
        for cfg in manifest.configurations
        if promoted_from(cfg) is None and entry_tree(manifest, cfg) == tree
    }
    team_rows: dict[str, dict[str, Any]] = {}
    service_rows: dict[tuple[str, str], dict[str, Any]] = {}

    def bump(owner: dict[str, Any] | None, key: str, amount: int) -> None:
        team = owner["team"] if owner else ""
        service = owner["service"] if owner else ""
        row = team_rows.setdefault(team, {"team": team, "config_commits": 0, "failures": 0})
        row[key] += amount
        srow = service_rows.setdefault(
            (team, service), {"team": team, "service": service, "config_commits": 0, "failures": 0}
        )
        srow[key] += amount

    for cfg in report["activity"].get("configs_touched", []):
        rel = _strip_tree(str(cfg.get("path", "")), tree)
        bump(
            _owner_dict(owners, str(cfg.get("component_id", "")), rel),
            "config_commits",
            cfg["commits"],
        )
    for job in report["failures"].get("jobs", []):
        comp, cid = str(job.get("component_id", "")), str(job.get("config_id", ""))
        path = paths.get((comp, cid), "")
        bump(_owner_dict(owners, comp, path), "failures", 1)
    unowned["ownerless_flows"] = [
        flow
        for flow in flows
        if owners.owner_of("keboola.flow", _strip_tree(str(flow.get("path", "")), tree)) is None
    ]

    def ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Unowned ("" team) last; otherwise by team name.
        return sorted(rows, key=lambda r: (r["team"] == "", r["team"], r.get("service", "")))

    return {
        "checked": True,
        "file": OWNERS_FILENAME,
        "note": "Activity, not productivity. config_commits counts each commit once per "
        "configuration it touched. An empty team means no rule of "
        f"{OWNERS_FILENAME} owns the configuration.",
        "teams": ordered(list(team_rows.values())),
        "services": ordered(list(service_rows.values())),
    }


def generate_codeowners(
    root: Path,
    manifest: Manifest,
    configs: list[TreeConfigRef] | None = None,
    *,
    dry_run: bool = False,
    check: bool = False,
) -> dict[str, Any]:
    """Write (or preview, or check) the kbagent block of the repository's CODEOWNERS file.

    ``check`` writes nothing and reports ``up_to_date`` (the CI check fails
    on false). ``meta_owners`` own ``OWNERS.yml``, the CODEOWNERS file and
    the ``kbagent-*.yml`` workflows.

    Raises:
        KeboolaApiError: ``SYNC_LOCAL_FILE_INVALID`` (owners file missing or
            invalid, CODEOWNERS unreadable or with unbalanced markers),
            ``CHANGE_REFUSED`` (not in a git repository).
    """
    owners = load_owners(root)
    if owners is None:
        raise owners_error(
            root / OWNERS_FILENAME,
            "not found. Write it first (`kbagent sync init --gitops` writes a commented example).",
        )
    repo = git_change.toplevel(root)
    directory = root.resolve().relative_to(repo).as_posix() if root.resolve() != repo else "."
    tree = branch_tree_path(manifest, None)
    prefix = tree if directory == "." else f"{directory}/{tree}"
    target = find_codeowners(repo)
    owners_file = f"{directory}/{OWNERS_FILENAME}" if directory != "." else OWNERS_FILENAME
    codeowners_path = target.relative_to(repo).as_posix()
    meta_paths = (owners_file, codeowners_path, META_WORKFLOWS)
    configs = tree_configs(manifest) if configs is None else configs
    block = render_block(owners, configs, prefix, directory, meta_paths)
    check_inside_repo(repo, target)
    try:
        existing = target.read_bytes().decode("utf-8") if target.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise owners_error(target, f"cannot be read ({exc}).") from exc
    merged = merge_block(existing, block.lines, directory, target)
    changed = merged != existing
    if changed and not (dry_run or check):
        write_text_safely(repo, target, merged)
    if not changed:
        status = "unchanged"
    elif check:
        status = "out_of_date"
    else:
        status = "would_change" if dry_run else "written"
    return {
        "status": status,
        "dry_run": dry_run,
        "check": check,
        "up_to_date": not changed,
        "codeowners_path": codeowners_path,
        "owners_file": owners_file,
        "rules": len(owners.rules),
        "lines": [line for line in block.lines if not line.startswith("#")],
        "warnings": block.warnings + manual_overrides(existing, block.lines),
    }


def ownership_pathspecs(repo: Path, sync_rel: str) -> list[str]:
    """``OWNERS.yml`` of the sync dir and the ONE CODEOWNERS file GitHub honours (repo-relative).

    GitHub reads the first of ``.github/CODEOWNERS``, ``CODEOWNERS`` and
    ``docs/CODEOWNERS``; with none, ``.github/CODEOWNERS`` (where
    ``sync owners generate-codeowners`` writes it). A stray copy elsewhere is
    not an ownership file (#1081 review NB-2).
    """
    prefix = f"{sync_rel}/" if sync_rel else ""
    codeowners = find_codeowners(repo).relative_to(repo).as_posix()
    return [f"{prefix}{OWNERS_FILENAME}", codeowners]


def ownership_files_changed(project_root: Path, base_branch: str) -> list[str] | None:
    """The ownership files the checked-out branch changes against *base_branch*.

    For ``sync plan`` (CI checks out the pull request): compared with the
    merge base of HEAD and ``origin/<base>`` (else the local ``<base>``).
    ``None`` when git cannot tell (no repository, no base ref in a shallow
    checkout): the plan then says nothing rather than guess.
    """
    try:
        repo = git_change.toplevel(project_root)
        rel = project_root.resolve().relative_to(repo).as_posix()
        ref = next(
            (r for r in (f"origin/{base_branch}", base_branch) if git_change.ref_exists(repo, r)),
            None,
        )
        if ref is None:
            return None
        base = git_change.output(repo, "merge-base", "HEAD", ref)
        specs = ownership_pathspecs(repo, "" if rel == "." else rel)
        return git_change.changed_since(repo, base, specs)
    except (KeboolaApiError, ValueError, OSError):
        return None


def ownership_warning(files: list[str]) -> dict[str, Any]:
    """``OWNERSHIP_FILES_CHANGED``: a change edits who must review (#1081 review NB-2)."""
    return {
        "code": OWNERSHIP_FILES_CHANGED_CODE,
        "message": f"{OWNERSHIP_LINE}: {', '.join(files)}. Review that edit with the owners "
        "of those files (meta_owners), not only with the owners of the changed configs.",
        "files": files,
    }
