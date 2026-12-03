"""Turning cascades into Drift PR branches and PRs (``sync drift --open-pr``, #1065).

Every branch is built in a temporary ``git worktree`` started from a fresh
``origin/<base>`` (a new PR), the PR's own head (a joined PR) or a drift
branch whose PR was never opened (reused); the user's checkout is never
touched. Only the configs :func:`._drift_tree.apply_configs` actually wrote go
into the commit and the block. Plaintext ``#`` values pulled from production
are masked before the commit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..constants import DRIFT_MAX_ORPHAN_BRANCHES
from ..errors import KeboolaApiError
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.manifest import load_manifest
from ._drift_github import GitHub
from ._drift_model import (
    DRIFT_BRANCH_PREFIX,
    Cascade,
    DriftBlock,
    DriftScope,
    OpenDriftPr,
    block_for,
    changes_comment,
    commit_message,
    pr_title,
    render_body,
    replace_block,
    split_key,
    update_body,
)
from ._drift_tree import AppliedConfigs, apply_configs, mask_plaintext_secrets

BOT_NAME = "kbagent"
BOT_EMAIL = "kbagent@users.noreply.github.com"


@dataclass(frozen=True)
class OrphanBranch:
    """A drift branch with no PR (its PR could not be opened) and the block of its last commit."""

    branch: str
    block: DriftBlock


@dataclass
class PublishPlan:
    """Where one cascade goes: its branch, and the orphan branch it reuses (if any)."""

    cascade: Cascade
    branch: str
    reuse: OrphanBranch | None = None

    @property
    def previous(self) -> DriftBlock | None:
        """The block the branch already holds."""
        if self.reuse is not None:
            return self.reuse.block
        return self.cascade.pr.block if self.cascade.pr else None


@dataclass
class PublishContext:
    """What every cascade of one ``sync drift --open-pr`` run shares."""

    gh: GitHub
    relative: Path
    base: str
    scope: DriftScope
    versions: dict[str, int | None]
    scratch: Path
    pulled: Path


@dataclass
class PublishOutcome:
    """PR items, per-cascade errors and warnings of one run."""

    prs: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)


def fetch_branch(gh: GitHub, branch: str) -> str:
    """Fetch ``origin/<branch>`` fresh; the remote-tracking ref name."""
    gh.run(["git", "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"])
    return f"refs/remotes/origin/{branch}"


def next_branch(today: str, taken: set[str]) -> str:
    """``kbagent-drift/<today>-<n>`` with the next free ``n``."""
    numbers = [
        int(name.rsplit("-", 1)[-1])
        for name in taken
        if name.startswith(f"{DRIFT_BRANCH_PREFIX}{today}-") and name.rsplit("-", 1)[-1].isdigit()
    ]
    return f"{DRIFT_BRANCH_PREFIX}{today}-{max(numbers, default=0) + 1}"


def orphan_branches(
    gh: GitHub, open_prs: list[OpenDriftPr], wanted: set[str], scope: DriftScope
) -> dict[str, OrphanBranch]:
    """Drift branches with no PR at all whose last commit's block names a ``wanted`` config.

    Only blocks of this project and sync directory count. A branch of a merged
    or closed PR is never reused (``gh pr list --head --state all``).
    """
    if not wanted:
        return {}
    owned = {pr.branch for pr in open_prs}
    found: dict[str, OrphanBranch] = {}
    candidates = [b for b in gh.remote_branches(f"{DRIFT_BRANCH_PREFIX}*") if b not in owned]
    for branch in sorted(candidates)[:DRIFT_MAX_ORPHAN_BRANCHES]:
        ref = fetch_branch(gh, branch)
        try:
            block = DriftBlock.parse(gh.last_message(ref))
        except ValueError:
            continue
        if block is None or block.scope != scope or not wanted & set(block.configs):
            continue
        if gh.has_pr(branch):
            continue
        for key in block.configs:
            found.setdefault(key, OrphanBranch(branch, block))
    return found


def plan_publish(
    gh: GitHub,
    cascades: list[Cascade],
    open_prs: list[OpenDriftPr],
    scope: DriftScope,
    today: str,
) -> list[PublishPlan]:
    """Pick each cascade's branch: the joined PR's, a reusable orphan, or the next new one."""
    taken = set(gh.local_branches(f"{DRIFT_BRANCH_PREFIX}{today}-*"))
    taken |= set(gh.remote_branches(f"{DRIFT_BRANCH_PREFIX}{today}-*"))
    orphans = orphan_branches(
        gh, open_prs, {k for c in cascades if not c.pr for k in c.configs}, scope
    )
    plans: list[PublishPlan] = []
    for cascade in cascades:
        if cascade.pr is not None:
            plans.append(PublishPlan(cascade, cascade.pr.branch))
            continue
        reuse = next((orphans[k] for k in cascade.configs if k in orphans), None)
        if reuse is not None:
            orphans = {k: v for k, v in orphans.items() if v.branch != reuse.branch}
            plans.append(PublishPlan(cascade, reuse.branch, reuse))
            continue
        branch = next_branch(today, taken)
        taken.add(branch)
        plans.append(PublishPlan(cascade, branch))
    return plans


def pr_item(plan: PublishPlan, block: DriftBlock, action: str) -> dict[str, Any]:
    """One ``prs[]`` item of the result."""
    pr = plan.cascade.pr
    return {
        "action": action,
        "branch": plan.branch,
        "pr": pr.number if pr else None,
        "url": pr.url if pr else "",
        "title": pr_title(block.changes),
        "configs": block.configs,
        "base_versions": block.base_versions,
    }


def preview(
    plans: list[PublishPlan], ctx_versions: dict[str, int | None], scope: DriftScope
) -> list[dict[str, Any]]:
    """The ``prs[]`` of a dry run."""
    items = []
    for plan in plans:
        block = block_for(plan.cascade, ctx_versions, scope, plan.previous)
        action = "would_update" if plan.cascade.pr else "would_create"
        items.append(pr_item(plan, block, action))
    return items


def commit(gh: GitHub, worktree: Path, relative: Path, message: str) -> bool:
    """Stage the sync directory and commit; False when nothing changed."""
    gh.run(["git", "add", "-A", "--", str(relative)], cwd=worktree)
    if gh.ok(["git", "diff", "--cached", "--quiet"], cwd=worktree):
        return False
    identity: list[str] = []
    if not gh.ok(["git", "config", "user.email"], cwd=worktree):
        identity = ["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}"]
    gh.run(["git", *identity, "commit", "-q", "-m", message], cwd=worktree)
    return True


def _mask(ctx: PublishContext, tree_root: Path, keys: list[str]) -> list[dict[str, str]]:
    manifest = load_manifest(tree_root)
    tree = tree_root / branch_tree_path(manifest, None)
    warnings = []
    for key in keys:
        ref = split_key(key)
        entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
        if entry is None:
            continue
        for found in mask_plaintext_secrets(tree / entry.path, tree_root):
            warnings.append(
                {
                    "code": "DRIFT_PLAINTEXT_SECRET",
                    "message": f"{key}: {found.file} held a plaintext value under {found.key}; "
                    "it is masked in the Drift PR. Set it again as an encrypted value in "
                    "Keboola before merging the PR, or the masked text is applied.",
                }
            )
    return warnings


def _skipped(applied: AppliedConfigs) -> list[dict[str, str]]:
    return [
        {
            "code": "DRIFT_CONFIG_SKIPPED",
            "message": f"{item['config']} was not written into the Drift PR: {item['reason']}.",
        }
        for item in applied.skipped
    ]


def publish_one(ctx: PublishContext, plan: PublishPlan, outcome: PublishOutcome) -> None:
    """Write, commit and push one cascade, then open or update its PR."""
    gh, cascade = ctx.gh, plan.cascade
    worktree = ctx.scratch / f"wt-{plan.branch.replace('/', '-')}"
    if cascade.pr is not None or plan.reuse is not None:
        start = fetch_branch(gh, plan.branch)
    else:
        start = f"refs/remotes/origin/{ctx.base}"
    gh.run(["git", "worktree", "add", "--detach", str(worktree), start])
    try:
        tree_root = worktree / ctx.relative
        applied = apply_configs(ctx.pulled, tree_root, cascade.configs)
        written = [*applied.written, *applied.removed]
        outcome.warnings += _skipped(applied) + _mask(ctx, tree_root, applied.written)
        block = block_for(cascade, ctx.versions, ctx.scope, plan.previous, written)
        new_changes = [c for c in cascade.changes if c.key in written]
        committed = False
        if new_changes:
            message = f"{commit_message(new_changes)}\n\n{block.render()}"
            committed = commit(gh, worktree, ctx.relative, message)
        if committed:
            gh.run(["git", "push", "origin", f"HEAD:refs/heads/{plan.branch}"], cwd=worktree)
    finally:
        gh.ok(["git", "worktree", "remove", "--force", str(worktree)])
    item = _open_or_update(ctx, plan, block, [c.to_dict() for c in new_changes], committed)
    item["committed"] = committed
    item.update(written=applied.written, removed=applied.removed, skipped=applied.skipped)
    outcome.prs.append(item)


def _open_or_update(
    ctx: PublishContext,
    plan: PublishPlan,
    block: DriftBlock,
    new_rows: list[dict[str, Any]],
    committed: bool,
) -> dict[str, Any]:
    gh, pr = ctx.gh, plan.cascade.pr
    stem = plan.branch.replace("/", "-")
    body_file = ctx.scratch / f"body-{stem}.md"
    title = pr_title(block.changes)
    if pr is not None:
        if pr.reviewed:
            # A reviewed PR keeps its description: only the block moves, and the
            # new changes are a comment the reviewer sees.
            body_file.write_text(replace_block(pr.body, block), encoding="utf-8")
            gh.edit_pr(pr.number, title=title, body_file=body_file)
            if new_rows:
                comment_file = ctx.scratch / f"comment-{stem}.md"
                comment_file.write_text(changes_comment(new_rows), encoding="utf-8")
                gh.comment_pr(pr.number, comment_file)
        else:
            body_file.write_text(update_body(pr.body, block), encoding="utf-8")
            gh.edit_pr(pr.number, title=title, body_file=body_file)
        item = pr_item(plan, block, "updated")
        return item
    if not block.configs or (not committed and plan.reuse is None):
        return pr_item(plan, block, "unchanged")
    body_file.write_text(render_body(block), encoding="utf-8")
    item = pr_item(plan, block, "created")
    item["url"] = gh.create_pr(base=ctx.base, branch=plan.branch, title=title, body_file=body_file)
    return item


def publish(ctx: PublishContext, plans: list[PublishPlan]) -> PublishOutcome:
    """Publish every plan; a failed git or gh step is one ``errors[]`` item, the rest go on."""
    outcome = PublishOutcome()
    label_ready = False
    for plan in plans:
        try:
            if plan.cascade.pr is None and not label_ready:
                ctx.gh.ensure_label()
                label_ready = True
            publish_one(ctx, plan, outcome)
        except KeboolaApiError as exc:
            outcome.errors.append(
                {
                    "branch": plan.branch,
                    "pr": plan.cascade.pr.number if plan.cascade.pr else None,
                    "configs": plan.cascade.configs,
                    "error_code": str(getattr(exc.error_code, "value", exc.error_code)),
                    "message": exc.message,
                    "retryable": exc.retryable,
                }
            )
    return outcome
