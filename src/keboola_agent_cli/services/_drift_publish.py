"""Turning cascades into Drift PR branches and PRs (``sync drift --open-pr``, #1065).

Every branch is built in a temporary ``git worktree`` started from a fresh
``origin/<base>`` (a new PR), the PR's own head (a joined PR) or a drift
branch whose PR was never opened (reused); the user's checkout is never
touched. Only the configs :func:`._drift_tree.apply_configs` actually wrote go
into the commit and the block. Configurations with plaintext findings stay out of Git.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME, DRIFT_MAX_ORPHAN_BRANCHES, MANIFEST_FILENAME
from ..errors import KeboolaApiError
from ..sync.branch_scope import branch_tree_path, find_branch_entry
from ..sync.code_extraction import DESCRIPTION_FILENAME
from ..sync.manifest import load_manifest
from ._drift_github import GitHub
from ._drift_model import (
    DRIFT_BRANCH_PREFIX,
    DRIFT_COMMIT_PREFIX,
    DRIFT_LABEL,
    Cascade,
    DriftBlock,
    DriftScope,
    OpenDriftPr,
    _cell,
    block_for,
    changes_comment,
    commit_message,
    pr_title,
    render_body,
    replace_block,
    split_key,
    update_body,
)
from ._drift_tree import AppliedConfigs, apply_configs
from ._sync_credentials import ALLOW, allowances, paths_for, tracked

BOT_NAME = "kbagent"
BOT_EMAIL = "kbagent@users.noreply.github.com"


@dataclass(frozen=True)
class OrphanBranch:
    """A drift branch with no PR (its PR could not be opened) and the block of its last commit."""

    branch: str
    block: DriftBlock


# How a stale Drift PR (its branch is behind origin/<base>, e.g. a manifest
# conflict after another PR merged) is brought up to date.
REBUILD_FORCE = "rebuild"  # bot-only branch: rebuilt from origin/<base>, force-pushed
REBUILD_REPLACE = "replace"  # a human commit is on it: a replacement PR, the old one closed


@dataclass
class PublishPlan:
    """Where one cascade goes.

    Attributes:
        cascade: The changes (none for a pure rebuild of a stale PR).
        branch: The branch written.
        reuse: An orphan branch (pushed earlier, PR never opened) it reuses.
        rebuild: ``REBUILD_FORCE`` / ``REBUILD_REPLACE`` for a stale open PR, else ''.
        replaces: The stale PR a replacement PR supersedes.
    """

    cascade: Cascade
    branch: str
    reuse: OrphanBranch | None = None
    rebuild: str = ""
    replaces: OpenDriftPr | None = None

    @property
    def previous(self) -> DriftBlock | None:
        """The block the branch already holds (or the replaced PR's)."""
        if self.reuse is not None:
            return self.reuse.block
        if self.replaces is not None:
            return self.replaces.block
        return self.cascade.pr.block if self.cascade.pr else None

    @property
    def keys(self) -> list[str]:
        """Configs written: the new changes, plus every config of a PR being rebuilt."""
        old = self.previous.configs if self.rebuild and self.previous else []
        return list(dict.fromkeys([*old, *self.cascade.configs]))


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


def stale_mode(gh: GitHub, pr: OpenDriftPr, base: str) -> str:
    """'' when the PR's branch contains origin/<base>, else how to rebuild it.

    A branch whose commits since the base all start with ``drift:`` is owned by
    kbagent and is rebuilt in place; any other commit is a human's, so a
    replacement PR is opened instead of rewriting it.
    """
    base_ref = f"refs/remotes/origin/{base}"
    head_ref = fetch_branch(gh, pr.branch)
    if gh.ok(["git", "merge-base", "--is-ancestor", base_ref, head_ref]):
        return ""
    subjects = gh.run(["git", "log", "--format=%s", f"{base_ref}..{head_ref}"]).splitlines()
    human = [s for s in subjects if s.strip() and not s.startswith(DRIFT_COMMIT_PREFIX)]
    return REBUILD_REPLACE if human else REBUILD_FORCE


def plan_publish(
    gh: GitHub,
    cascades: list[Cascade],
    open_prs: list[OpenDriftPr],
    scope: DriftScope,
    today: str,
    base: str = "main",
) -> list[PublishPlan]:
    """Pick each cascade's branch: the joined PR's, a reusable orphan, or the next new one.

    Every usable open Drift PR whose branch is behind origin/<base> is rebuilt
    too, with or without new changes (a stale PR conflicts on the manifest).
    """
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
    by_pr = {p.cascade.pr.number: p for p in plans if p.cascade.pr is not None}
    for pr in open_prs:
        mode = stale_mode(gh, pr, base)
        if not mode:
            continue
        plan = by_pr.get(pr.number)
        if plan is None:
            plan = PublishPlan(Cascade(pr=pr), pr.branch)
            plans.append(plan)
        plan.rebuild = mode
        if mode == REBUILD_REPLACE:
            plan.cascade = Cascade(changes=plan.cascade.changes)
            plan.replaces = pr
            plan.branch = next_branch(today, taken)
            taken.add(plan.branch)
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
        if plan.rebuild == REBUILD_FORCE:
            action = "would_rebuild"
        elif plan.rebuild == REBUILD_REPLACE:
            action = "would_replace"
        else:
            action = "would_update" if plan.cascade.pr else "would_create"
        item = pr_item(plan, block, action)
        if plan.replaces is not None:
            item["replaces"] = plan.replaces.number
        items.append(item)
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


def _safe_keys(ctx: PublishContext, keys: list[str], outcome: PublishOutcome) -> list[str]:
    """Filter the private pull before copying files or manifest entries."""
    manifest = load_manifest(ctx.pulled)
    tree = ctx.pulled / branch_tree_path(manifest, None)
    policy = f"refs/remotes/origin/{ctx.base}:{(ctx.relative / ALLOW).as_posix()}"
    allowed = (
        allowances(ctx.gh.run(["git", "show", policy]).encode())
        if ctx.gh.ok(["git", "cat-file", "-e", policy])
        else set()
    )
    safe = []
    for key in keys:
        ref = split_key(key)
        entry = find_branch_entry(manifest, ref.component_id, ref.config_id, None)
        if entry is None:
            safe.append(key)
            continue
        folder = tree / entry.path
        if not folder.resolve().is_relative_to(tree.resolve()):
            continue
        blocked = False
        for path in folder.rglob("*"):
            if not tracked(path) or not path.is_file() or path.is_symlink():
                continue
            file = path.relative_to(ctx.pulled).as_posix()
            raw = path.read_bytes()
            # Drift has no EOL fallback. Only approved unmarked findings qualify.
            findings = paths_for(file, raw, set(), drift=True)
            if findings and allowed:
                digest = hashlib.sha256(raw).hexdigest()
                unmarked = paths_for(file, raw, set())
                findings = [
                    key
                    for key in findings
                    if key not in unmarked
                    or key == "(unreadable)"
                    or "/<</" in key
                    or (file, key, digest) not in allowed
                ]
            for pointer in findings:
                blocked = True
                outcome.warnings.append(
                    {
                        "code": "DRIFT_PLAINTEXT_SECRET",
                        "message": f"{file}: {pointer}. Configuration excluded. In Keboola, remove the plaintext value or use an encrypted field or Vault reference, then rerun sync drift.",
                    }
                )
        if not blocked:
            safe.append(key)
    return safe


def _skipped(applied: AppliedConfigs) -> list[dict[str, str]]:
    return [
        {
            "code": "DRIFT_CONFIG_SKIPPED",
            "message": f"{item['config']} was not written into the Drift PR: {item['reason']}.",
        }
        for item in applied.skipped
    ]


def _shown(gh: GitHub, worktree: Path, ref: str) -> str | None:
    """A file at a git revision, or None when it does not exist there."""
    if not gh.ok(["git", "cat-file", "-e", ref], cwd=worktree):
        return None
    return gh.run(["git", "show", ref], cwd=worktree)


def _small_fields(
    gh: GitHub, worktree: Path, revision: str, folder: str
) -> tuple[tuple[str, ...], dict[str, Any]] | None:
    """The identity and the small fields of the config (or row) in *folder*, else None.

    The description comes from ``_description.md`` when the tree keeps it there.
    The identity pairs a config with itself when a new name moved its folder.
    """
    text = _shown(gh, worktree, f"{revision}:{folder}/{CONFIG_FILENAME}")
    try:
        data = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError:
        data = None
    if not isinstance(data, dict):
        return None
    description = _shown(gh, worktree, f"{revision}:{folder}/{DESCRIPTION_FILENAME}")
    ids = data.get("_keboola")
    ids = ids if isinstance(ids, dict) else {}
    # A row's own file can leave out its parent, which the folder then supplies.
    identity = tuple(str(ids.get(k) or "") for k in ("component_id", "config_id", "row_id"))
    if not identity[1]:
        identity = (folder.split("/rows/")[0], *identity)
    if not any(identity[1:]):
        identity = (folder,)
    fields = {
        "Name": data.get("name"),
        "Description": (description or "").strip() or data.get("description"),
        "Status": "disabled" if data.get("is_disabled") else "enabled",
    }
    return identity, fields


def drift_comparison(gh: GitHub, worktree: Path, base: str) -> list[str]:
    """Use the same merge base as GitHub's Files changed tab, including previous updates."""
    files = []
    folders: dict[str, None] = {}
    start = gh.run(
        ["git", "merge-base", f"refs/remotes/origin/{base}", "HEAD"], cwd=worktree
    ).strip()
    stats = gh.run(["git", "diff", "--no-renames", "--numstat", "-z", start, "HEAD"], cwd=worktree)
    for entry in stats.rstrip("\0").split("\0") if stats else []:
        added, removed, path = entry.split("\t", 2)
        if Path(path).name == MANIFEST_FILENAME:
            continue  # kbagent's own bookkeeping says nothing to the owner
        files.append(f"- {_cell(path)} — +{added} / -{removed} lines")
        if Path(path).name in (CONFIG_FILENAME, DESCRIPTION_FILENAME):
            folders[path.rpartition("/")[0]] = None
    old, new = (
        dict(
            found
            for folder in folders
            if (found := _small_fields(gh, worktree, revision, folder)) is not None
        )
        for revision in (start, "HEAD")
    )
    fields = []
    for identity in {**old, **new}:
        before, after = old.get(identity, {}), new.get(identity, {})
        name = _cell(after.get("Name") or before.get("Name") or identity[-1])
        for key in ("Name", "Description", "Status"):
            if before.get(key) != after.get(key):
                shown = [_cell(side.get(key)) or "—" for side in (before, after)]
                fields.append(f"| {name} | {key} | {shown[0]} | {shown[1]} |")
    lines = (
        ["| Configuration | Field | Before | After |", "|---|---|---|---|", *fields, ""]
        if fields
        else []
    )
    return [*lines, "See **Files changed** for the full differences.", "", *files, ""]


def publish_one(ctx: PublishContext, plan: PublishPlan, outcome: PublishOutcome) -> None:
    """Write, commit and push one cascade, then open or update its PR."""
    gh, cascade = ctx.gh, plan.cascade
    keys = _safe_keys(ctx, plan.keys, outcome)
    if not keys or (plan.rebuild and len(keys) != len(plan.keys)):
        return
    worktree = ctx.scratch / f"wt-{plan.branch.replace('/', '-')}"
    lease = ""
    if plan.rebuild == REBUILD_FORCE:
        head = fetch_branch(gh, plan.branch)
        lease = gh.run(["git", "rev-parse", head]).strip()
        start = f"refs/remotes/origin/{ctx.base}"
    elif (cascade.pr is not None or plan.reuse is not None) and not plan.rebuild:
        start = fetch_branch(gh, plan.branch)
    else:
        start = f"refs/remotes/origin/{ctx.base}"
    gh.run(["git", "worktree", "add", "--detach", str(worktree), start])
    try:
        tree_root = worktree / ctx.relative
        applied = apply_configs(ctx.pulled, tree_root, keys)
        written = [*applied.written, *applied.removed]
        outcome.warnings += _skipped(applied)
        block = block_for(cascade, ctx.versions, ctx.scope, plan.previous, written)
        if plan.rebuild:
            # Re-applied from production: the versions the branch now holds.
            for key in written:
                if key in ctx.versions:
                    block.base_versions[key] = ctx.versions[key]
        new_changes = [c for c in cascade.changes if c.key in written]
        message = f"{commit_message(new_changes)}\n\n{block.render()}" if new_changes else ""
        if plan.rebuild:
            subject = f"{DRIFT_COMMIT_PREFIX} rebuild on {ctx.base}"
            message = message or f"{subject}\n\n{block.render()}"
        committed = bool(message) and commit(gh, worktree, ctx.relative, message)
        comparison = drift_comparison(gh, worktree, ctx.base)
        if committed and lease:
            # Only a branch holding nothing but kbagent's drift commits is rewritten.
            gh.run(
                [
                    "git",
                    "push",
                    f"--force-with-lease=refs/heads/{plan.branch}:{lease}",
                    "origin",
                    f"HEAD:refs/heads/{plan.branch}",
                ],
                cwd=worktree,
            )
        elif committed:
            gh.run(["git", "push", "origin", f"HEAD:refs/heads/{plan.branch}"], cwd=worktree)
    finally:
        gh.ok(["git", "worktree", "remove", "--force", str(worktree)])
    stale = plan.replaces or (cascade.pr if plan.rebuild else None)
    if stale is not None and not committed:
        # Rebuilt on origin/<base>, the PR holds nothing: main already matches production.
        _retire(ctx, stale, EMPTY_COMMENT, outcome)
        item = pr_item(plan, block, "closed_empty")
        item.update(pr=stale.number, url=stale.url, committed=False)
        item.update(written=applied.written, removed=applied.removed, skipped=applied.skipped)
        outcome.prs.append(item)
        return
    item = _open_or_update(
        ctx, plan, block, [c.to_dict() for c in new_changes], committed, comparison
    )
    if plan.replaces is not None and item.get("url"):
        comment = f"Replaced by {item['url']}: rebuilt on {ctx.base} by `kbagent sync drift`."
        _retire(ctx, plan.replaces, comment, outcome)
        item["replaces"] = plan.replaces.number
    if plan.rebuild == REBUILD_FORCE:
        item["action"] = "rebuilt"
    if cascade.pr is not None and plan.replaces is None and committed:
        changed = bool(new_changes) or (
            plan.previous is None or plan.previous.base_versions != block.base_versions
        )
        if changed:
            item["approvals_dismissed"] = _dismiss_approvals(ctx, cascade.pr.number, outcome)
    item["committed"] = committed
    item.update(written=applied.written, removed=applied.removed, skipped=applied.skipped)
    outcome.prs.append(item)


EMPTY_COMMENT = "Nothing left to apply: main already matches production for these configs."
DISMISS_MESSAGE = (
    "kbagent sync drift changed what this Drift PR holds (new production versions); "
    "the approval does not cover them. Review it again."
)


def _dismiss_approvals(ctx: PublishContext, number: int, outcome: PublishOutcome) -> int:
    """Dismiss the approvals of a Drift PR whose content changed, and say so in a comment (W15).

    An approval was given for the versions the PR held then; merging after a
    rebuild would accept versions nobody reviewed. A failure is the warning
    ``DRIFT_APPROVAL_NOT_DISMISSED``: the comment still tells the reviewers.
    """
    try:
        ids = ctx.gh.approvals(number)
    except KeboolaApiError as exc:
        outcome.warnings.append(_not_dismissed(number, exc))
        return 0
    if not ids:
        return 0
    dismissed = 0
    for review_id in ids:
        try:
            ctx.gh.dismiss_review(number, review_id, DISMISS_MESSAGE)
            dismissed += 1
        except KeboolaApiError as exc:
            outcome.warnings.append(_not_dismissed(number, exc))
            break
    done = (
        f"{dismissed} approval(s) dismissed"
        if dismissed
        else "the approvals could not be dismissed"
    )
    comment = ctx.scratch / f"dismissed-{number}.md"
    comment.write_text(
        f"**kbagent sync drift updated this Drift PR**: its configs now hold newer "
        f"production versions. {done}; review the changes again before merging.\n",
        encoding="utf-8",
    )
    try:
        ctx.gh.comment_pr(number, comment)
    except KeboolaApiError as exc:
        outcome.warnings.append(_not_dismissed(number, exc))
    return dismissed


def _not_dismissed(number: int, exc: KeboolaApiError) -> dict[str, str]:
    return {
        "code": "DRIFT_APPROVAL_NOT_DISMISSED",
        "message": f"Drift PR #{number} changed, but its approvals were not dismissed "
        f"({exc.message}). Dismiss them by hand, or allow the token to dismiss reviews.",
    }


def _retire(ctx: PublishContext, old: OpenDriftPr, comment: str, outcome: PublishOutcome) -> bool:
    """Close a Drift PR; the label goes first, so the reject workflow does not fire."""
    try:
        ctx.gh.run(["gh", "pr", "edit", str(old.number), "--remove-label", DRIFT_LABEL])
        ctx.gh.close_pr(old.number, comment)
    except KeboolaApiError as exc:
        outcome.warnings.append(
            {
                "code": "DRIFT_PR_NOT_CLOSED",
                "message": f"PR #{old.number} could not be closed: {exc.message} Remove its "
                f"{DRIFT_LABEL} label, then close it by hand.",
            }
        )
        return False
    return True


def _open_or_update(
    ctx: PublishContext,
    plan: PublishPlan,
    block: DriftBlock,
    new_rows: list[dict[str, Any]],
    committed: bool,
    comparison: list[str],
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
            body_file.write_text(update_body(pr.body, block, comparison), encoding="utf-8")
            gh.edit_pr(pr.number, title=title, body_file=body_file)
        item = pr_item(plan, block, "updated")
        return item
    if not block.configs or (not committed and plan.reuse is None):
        return pr_item(plan, block, "unchanged")
    body_file.write_text(render_body(block, comparison), encoding="utf-8")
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
