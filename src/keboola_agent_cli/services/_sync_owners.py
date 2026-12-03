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
from typing import Any

from ..errors import KeboolaApiError
from ..sync import git_change
from ..sync.branch_scope import branch_tree_path, entry_tree, promoted_from
from ..sync.manifest import Manifest
from ..sync.owners import (
    OWNERS_FILENAME,
    Owners,
    TreeConfigRef,
    find_codeowners,
    load_owners,
    merge_block,
    owners_error,
    render_block,
    write_example_owners,
    write_text_atomic,
)

NO_OWNERS_REASON = f"no {OWNERS_FILENAME} in the sync directory"


def _load(root: Path, warnings: list[dict[str, str]]) -> tuple[Owners | None, str]:
    """The owners file, or None with the reason; an invalid file becomes a warning."""
    try:
        owners = load_owners(root)
    except KeboolaApiError as exc:
        warnings.append({"code": "OWNERS_FILE_INVALID", "message": exc.message})
        return None, f"{OWNERS_FILENAME} is invalid"
    return owners, "" if owners else NO_OWNERS_REASON


def write_example_owners_file(root: Path) -> list[str]:
    """``[path]`` of the example ``OWNERS.yml`` written by ``sync init --gitops``; [] if kept."""
    written = write_example_owners(root)
    return [str(written)] if written else []


def tree_configs(manifest: Manifest) -> list[TreeConfigRef]:
    """The configurations of the production tree, with tree-relative directories."""
    tree = branch_tree_path(manifest, None)
    return [
        TreeConfigRef(cfg.component_id, cfg.path)
        for cfg in manifest.configurations
        if cfg.path and promoted_from(cfg) is None and entry_tree(manifest, cfg) == tree
    ]


def _owner_dict(owners: Owners, component_id: str, path: str) -> dict[str, Any] | None:
    owner = owners.owner_of(component_id, path)
    return owner.to_dict() if owner else None


def plan_ownership(
    root: Path,
    changes: list[dict[str, Any]],
    impact: dict[str, Any],
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    """``ownership`` of a plan; sets ``owner`` on every entry of ``changes`` (None = unowned)."""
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
            owners, str(change.get("component_id", "")), str(change.get("path", ""))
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


def generate_codeowners(root: Path, manifest: Manifest, *, dry_run: bool = False) -> dict[str, Any]:
    """Write (or preview) the kbagent block of the repository's CODEOWNERS file.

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
    block = render_block(owners, tree_configs(manifest), prefix, directory)
    target = find_codeowners(repo)
    if target.is_symlink():
        raise owners_error(target, "is a symbolic link; replace it with a regular file.")
    try:
        existing = target.read_bytes().decode("utf-8") if target.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        raise owners_error(target, f"cannot be read ({exc}).") from exc
    merged = merge_block(existing, block.lines, directory, target)
    changed = merged != existing
    if changed and not dry_run:
        write_text_atomic(target, merged)
    return {
        "status": ("would_change" if dry_run else "written") if changed else "unchanged",
        "dry_run": dry_run,
        "codeowners_path": target.relative_to(repo).as_posix(),
        "owners_file": f"{directory}/{OWNERS_FILENAME}" if directory != "." else OWNERS_FILENAME,
        "rules": len(owners.rules),
        "lines": [line for line in block.lines if not line.startswith("#")],
        "warnings": block.warnings,
    }
