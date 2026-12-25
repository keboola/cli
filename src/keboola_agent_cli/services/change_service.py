"""``kbagent change``: the lifecycle of one reviewed change in PR mode (#1065).

A change is a git branch of the repository that holds a PR-mode tree
(manifest ``prMode: true``):

- ``create`` creates and checks out a branch from the base branch
  (``gitBranching.defaultBranch``) named after the title, and records the
  title and the base commit in the branch's git config;
- the PR-mode write commands then write the tree's files
  (:mod:`._config_sink`);
- ``finish`` encrypts every plaintext ``#`` value in the changed
  ``_config.yml`` files, commits ONLY the sync tree, pushes and opens the pull
  request with ``gh``. Every step is idempotent: a re-run after a partial
  success reuses the commit, the pushed branch and an open pull request;
- ``delete`` discards the change and deletes its local branch.

Nothing here writes to Keboola: ``finish`` only calls the Encryption API, and
only when a changed file holds a plaintext secret.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME, KEBOOLA_DIR_NAME
from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync import git_change
from ..sync.config_format import dump_config_yaml
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.owners import OWNERS_FILENAME
from ..sync.pr_mode import (
    DEV_BRANCH_NOT_LINKED_CODE,
    DIRECT_WRITES_LOG,
    GH_PR_NOT_OPENED_CODE,
    OWNERSHIP_LINE,
    PrModeTree,
    find_pr_mode_tree,
    markdown_cell,
    tree_matches_project,
)
from . import _change_status as change_status
from . import _sync_credentials as credentials
from ._change_actor import attributed_title, credit, plain_title
from ._encryption import collect_secrets, encrypt_secrets_in_config, holds_no_plaintext
from ._gh_labels import CHANGE_LABEL, apply_labels, areas, label_update
from ._sync_owners import (
    generate_codeowners,
    local_tree_configs,
    ownership_pathspecs,
    ownership_warning,
)
from .base import BaseService

REMOTE = "origin"
# `change finish --return-to-base` could not check out the base branch.
RETURN_TO_BASE_FAILED_CODE = "RETURN_TO_BASE_FAILED"

_GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class ChangeContext:
    """Where a change lives: the PR-mode tree, its git repo and the sync dir inside it."""

    tree: PrModeTree
    repo: Path
    sync_rel: str  # the tree root relative to the repo, "" when they are the same
    base_branch: str

    @property
    def ownership_pathspecs(self) -> list[str]:
        """``OWNERS.yml`` and the CODEOWNERS file GitHub honours (``ownership_pathspecs``)."""
        return ownership_pathspecs(self.repo, self.sync_rel)

    @property
    def pathspecs(self) -> list[str]:
        """What a change holds: ``.keboola/`` (receipts included), the branch trees
        of the manifest and :attr:`ownership_pathspecs` (#1065 E2E D1:
        ``sync init --pr-mode`` creates ``OWNERS.yml``, and a change that could
        not carry it refused to start).

        Not the whole tree root: a repository whose root is the sync tree also
        holds a README, CI workflows and other files a change never commits.
        """
        prefix = f"{self.sync_rel}/" if self.sync_rel else ""
        trees = [KEBOOLA_DIR_NAME, *(b.path for b in self.tree.manifest.branches)]
        specs = {f"{prefix}{t.strip('/')}" for t in trees if t.strip("/")}
        specs.update(self.ownership_pathspecs)
        return sorted(specs)

    def ownership_files_changed(self, base_commit: str) -> list[str]:
        """The ownership files this change modifies against its base (committed or not)."""
        return git_change.changed_since(self.repo, base_commit, self.ownership_pathspecs)

    def live_pathspecs(self) -> list[str]:
        """The pathspecs git knows (on disk or tracked): ``git add`` refuses any other."""
        return [
            spec
            for spec in self.pathspecs
            if (self.repo / spec).exists() or git_change.output(self.repo, "ls-files", "--", spec)
        ]

    def holds(self, path: str) -> bool:
        return any(git_change.is_under(path, spec) for spec in self.pathspecs)


def _run_gh(repo: Path, *args: str) -> str:
    """Run ``gh`` in *repo* (a seam for tests); its stripped stdout."""
    return git_change.run(
        repo, *args, program="gh", timeout=git_change.NETWORK_TIMEOUT_SECONDS
    ).stdout.strip()


def _gh_available() -> bool:
    return shutil.which("gh") is not None


def compare_url(remote_url: str, base: str, branch: str) -> str | None:
    """The GitHub page that opens a pull request of *branch* into *base*, or ``None``."""
    match = _GITHUB_REMOTE.search(remote_url.strip())
    if match is None:
        return None
    return f"https://github.com/{match.group('repo')}/compare/{base}...{branch}?expand=1"


class ChangeService(BaseService):
    """Create, inspect, finish and delete a PR-mode change (local git only)."""

    # ---- create ----------------------------------------------------------

    def create(
        self,
        directory: Path,
        title: str,
        *,
        actor: str | None = None,
        with_dev_branch: bool = False,
        alias: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Create and check out the change branch (see the module docstring).

        ``dry_run`` runs every check and returns the branch it would create,
        and changes nothing.

        Raises:
            ConfigError: *directory* is not in a PR-mode tree.
            KeboolaApiError: ``CHANGE_REFUSED`` (detached HEAD, already inside
                a change, uncommitted files outside the sync tree, no base
                branch), ``INVALID_ARGUMENT`` (empty title) or
                ``GIT_COMMAND_FAILED``.
        """
        ctx = self._context(directory)
        title = title.strip()
        if not title or title == "-":  # spec I6 reserves '-' for stdin
            raise KeboolaApiError(
                message="The change needs a title: pass it as TITLE.",
                status_code=400,
                error_code=ErrorCode.INVALID_ARGUMENT,
            )
        title = attributed_title(title, actor)
        repo = ctx.repo
        if git_change.current_branch(repo) is None:
            raise git_change.refused(
                "HEAD is detached. Check out the base branch "
                f"'{ctx.base_branch}' first: 'git checkout {ctx.base_branch}'."
            )
        current = git_change.open_change(repo)
        if current is not None:
            raise git_change.refused(
                f"Already inside change '{current.title}' (branch {current.branch}). "
                "Finish it ('kbagent change finish') or delete it ('kbagent change delete').",
                branch=current.branch,
            )
        self._refuse_dirty_outside(ctx)
        base_ref = f"refs/heads/{ctx.base_branch}"
        if not git_change.ref_exists(repo, base_ref):
            raise git_change.refused(
                f"The base branch '{ctx.base_branch}' has no commit. Commit the sync tree "
                "on it first, or set gitBranching.defaultBranch in .keboola/manifest.json."
            )
        base_commit = git_change.output(repo, "rev-parse", base_ref)
        branch = git_change.free_branch_name(repo, title)
        # Uncommitted files of the sync tree come along into the change; they
        # are recorded so `change delete` never discards them.
        carried = [p for p in git_change.status_paths(repo) if ctx.holds(p)]
        if dry_run:
            return {
                "status": "dry_run",
                "title": title,
                "branch": branch,
                "base_branch": ctx.base_branch,
                "base_commit": base_commit,
                "directory": str(ctx.tree.root),
                "dev_branch": "would link" if with_dev_branch else None,
                "carried_files": carried,
                "warnings": [],
            }
        git_change.run(repo, "checkout", "-b", branch, ctx.base_branch)
        git_change.run(repo, "config", f"branch.{branch}.{git_change.CHANGE_TITLE_KEY}", title)
        git_change.run(repo, "config", f"branch.{branch}.{git_change.CHANGE_BASE_KEY}", base_commit)
        for path in carried:
            git_change.run(
                repo, "config", "--add", f"branch.{branch}.{git_change.CHANGE_CARRIED_KEY}", path
            )
        result: dict[str, Any] = {
            "status": "created",
            "title": title,
            "branch": branch,
            "base_branch": ctx.base_branch,
            "base_commit": base_commit,
            "directory": str(ctx.tree.root),
            "dev_branch": None,
            "carried_files": carried,
            "warnings": [],
        }
        if with_dev_branch:
            self._link_dev_branch(ctx, alias, result)
        return result

    def _link_dev_branch(self, ctx: ChangeContext, alias: str | None, result: dict) -> None:
        """Link a Keboola dev branch the way `sync branch-link` does; a failure is a warning.

        The git branch already exists, so a failed link must not hide it: the
        change stays started and the warning names the command that retries.
        """
        from .sync_service import SyncService

        try:
            resolved = self._alias_for(ctx.tree, alias)
            sync = SyncService(config_store=self._config_store, client_factory=self._client_factory)
            result["dev_branch"] = sync.branch_link(resolved, ctx.tree.root)
        except Exception as exc:  # any failure leaves a started change behind
            message = getattr(exc, "message", None) or str(exc)
            result["warnings"].append(
                {
                    "code": DEV_BRANCH_NOT_LINKED_CODE,
                    "message": f"The change is created, but no Keboola dev branch was linked: "
                    f"{message} Retry with 'kbagent sync branch-link'.",
                }
            )

    # ---- detail ----------------------------------------------------------

    def detail(self, directory: Path) -> dict[str, Any]:
        """The open change of the checked-out branch and what it changed under the sync tree."""
        ctx = self._context(directory)
        change = git_change.open_change(ctx.repo)
        result: dict[str, Any] = {
            "open": change is not None,
            "directory": str(ctx.tree.root),
            "branch": git_change.current_branch(ctx.repo),
            "base_branch": ctx.base_branch,
        }
        if change is None:
            result["next_step"] = 'Create a change: kbagent change create "<title>"'
            return result
        change = self._require_change(ctx)
        files = git_change.changed_since(ctx.repo, change.base_commit, ctx.pathspecs)
        result.update(
            title=change.title,
            base_commit=change.base_commit,
            files_changed=files,
            configs_changed=self._changed_configs(ctx, files),
            last_checks=change_status.last_checks(ctx.repo, change.branch),
        )
        if _gh_available():
            result.update(
                change_status.github_status(ctx, change, result["configs_changed"], _run_gh)
            )
        else:
            result.update(
                pull_request=None,
                overlapping_drift_prs=[],
                receipt=None,
                warnings=[
                    {
                        "code": change_status.GH_STATUS_CODE,
                        "message": "gh (GitHub CLI) is not installed: the pull request, its "
                        "checks and open Drift PRs were not read.",
                    }
                ],
            )
        pr = result.get("pull_request") or {}
        result["apply_record"] = None
        if pr.get("state") == "MERGED":
            self._apply_record(ctx, result)
        result["next_step"] = change_status.next_step(result)
        return result

    def _apply_record(self, ctx: ChangeContext, result: dict[str, Any]) -> None:
        """After the merge: the record Keboola keeps of the last apply (W14); a failure warns."""
        projects = self._config_store.load().projects
        matching = [p for p in projects.values() if tree_matches_project(ctx.tree, p)]
        if len(matching) != 1:
            return  # no (or no single) registered project of the tree: git receipt only
        try:
            result["apply_record"] = change_status.read_apply_record(
                matching[0], self._client_factory, ctx.tree.manifest.project.id, ctx.sync_rel
            )
        except KeboolaApiError as exc:
            result.setdefault("warnings", []).append(
                {
                    "code": change_status.APPLY_RECORD_UNAVAILABLE_CODE,
                    "message": f"The record of the last apply could not be read: {exc.message}",
                }
            )

    # ---- finish ----------------------------------------------------------

    def finish(
        self,
        directory: Path,
        *,
        draft: bool = False,
        summary: str | None = None,
        no_pr: bool = False,
        alias: str | None = None,
        dry_run: bool = False,
        checks: dict[str, Any] | None = None,
        plan_provider: Callable[[], str | None] | None = None,
        return_to_base: bool = False,
    ) -> dict[str, Any]:
        """Encrypt, commit the sync tree, push and open (or reuse) the pull request.

        ``dry_run`` returns the plan (files to commit, files whose secrets
        would be encrypted, what would be refused, the push and the pull
        request) and changes nothing.

        ``checks`` is the result of the local ``sync validate --changed`` (and
        ``sync plan``) the command ran first: it is recorded for ``change
        detail``, and an error in it refuses the finish (``CHANGE_REFUSED``).
        ``plan_provider`` builds the plan Markdown for the body of a NEW pull
        request; it is called after the encryption and the commit, so the
        tree it reads holds no plaintext secret.
        ``return_to_base`` checks out the base branch after a pull request
        was opened or found (or with ``no_pr``).
        """
        ctx = self._context(directory)
        repo = ctx.repo
        change = self._require_change(ctx)
        # Exclude only the published base already integrated into this branch.
        common = git_change.run(
            repo, "merge-base", "HEAD", f"refs/remotes/{REMOTE}/{ctx.base_branch}", check=False
        )
        if (
            common.returncode == 0
            and git_change.run(
                repo,
                "merge-base",
                "--is-ancestor",
                change.base_commit,
                common.stdout.strip(),
                check=False,
            ).returncode
            == 0
        ):
            change = replace(change, base_commit=common.stdout.strip())
        self._refuse_dirty_outside(ctx)
        failed = int(((checks or {}).get("validate") or {}).get("failed") or 0)
        if dry_run:
            plan = self._finish_plan(ctx, change, no_pr)
            plan["checks"] = checks
            if failed:
                plan["refusals"].append(_checks_refusal(failed, checks))
            return plan
        if checks is not None:
            change_status.record_checks(repo, change.branch, checks)
        if failed:
            raise git_change.refused(
                _checks_refusal(failed, checks),
                errors=((checks or {}).get("validate") or {}).get("errors", [])[:20],
                codes=((checks or {}).get("validate") or {}).get("codes", []),
            )
        if summary is not None:
            summary = summary.strip()
            if credentials._looks_sensitive(summary) or credentials._looks_sensitive(
                " ".join(summary.split())
            ):
                raise git_change.refused("Remove the credential from --summary before publishing.")
        if (
            not no_pr
            and _gh_available()
            and (not summary or summary == "-")
            and (summary is not None or not _open_pr(ctx.repo, change.branch))
        ):
            raise git_change.refused(
                'A new pull request needs --summary. Example: kbagent change finish --summary "Count paid order 6 so German sales include it."'
            )
        with sync_dir_lock(ctx.tree.root, outside=REFUSE):
            # Before the file list: a regenerated CODEOWNERS is committed with the change.
            codeowners = self._sync_codeowners(ctx, dry_run=False)
            files = git_change.changed_since(repo, change.base_commit, ctx.pathspecs)
            blocked = credentials.scan(ctx.tree.root, (repo / name for name in files))
            if blocked:
                raise git_change.refused(blocked[0]["message"], findings=blocked)
            encrypted = self._encrypt_changed(ctx, files, alias)
            if encrypted:
                # A fixture approval binds the final bytes. Never edit the policy
                # on the user's behalf or commit a now-invalid approval.
                blocked = credentials.scan(ctx.tree.root, (repo / name for name in encrypted))
                if blocked:
                    raise git_change.refused(
                        f"{blocked[0]['message']} Encryption changed the file before staging. "
                        "For a verified public fixture, review the encrypted file, update its "
                        f"SHA-256 in {credentials.ALLOW} and retry change finish. Nothing committed.",
                        findings=blocked,
                    )
            git_change.run(repo, "add", "-A", "--", *ctx.live_pathspecs())
            staged = git_change.run(repo, "diff", "--cached", "--quiet", check=False)
            committed = staged.returncode == 1
            if committed:
                git_change.run(repo, "commit", "-m", change.title)
        ahead = int(git_change.output(repo, "rev-list", "--count", f"{change.base_commit}..HEAD"))
        if ahead == 0:
            raise git_change.refused(
                f"Nothing to finish: no file under {ctx.tree.root} changed since change "
                f"'{change.title}' started."
            )
        head = git_change.output(repo, "rev-parse", "HEAD")
        self._refuse_plaintext_history(ctx, change, head)
        remote_url = git_change.run(repo, "remote", "get-url", REMOTE, check=False)
        if remote_url.returncode != 0:
            raise git_change.refused(
                f"The repository has no '{REMOTE}' remote to push to. Add one: "
                f"'git remote add {REMOTE} <url>'. The change is committed."
            )
        if git_change.output(repo, "rev-parse", change.branch) != head:
            raise git_change.refused("The branch changed during inspection. Retry change finish.")
        git_change.run(
            repo,
            "push",
            REMOTE,
            f"{head}:refs/heads/{change.branch}",
            timeout=git_change.NETWORK_TIMEOUT_SECONDS,
        )
        git_change.run(
            repo,
            "branch",
            "--set-upstream-to",
            f"{REMOTE}/{change.branch}",
            change.branch,
            check=False,
        )
        configs = self._changed_configs(ctx, files)
        if not no_pr:
            _classify_configs(repo, change.base_commit, files, configs)
        result: dict[str, Any] = {
            "status": "finished",
            "title": change.title,
            "branch": change.branch,
            "base_branch": ctx.base_branch,
            "committed": committed,
            "pushed": True,
            "files_changed": files,
            "configs_changed": configs,
            "secrets_encrypted_in": encrypted,
            "pull_request": None,
            "warnings": [],
            "codeowners": codeowners,
        }
        ownership = ctx.ownership_files_changed(change.base_commit)
        if ownership:
            result["warnings"].append(ownership_warning(ownership))
        result["checks"] = checks
        if not no_pr:
            result["pull_request"] = self._pull_request(
                ctx,
                change,
                configs,
                draft,
                remote_url.stdout.strip(),
                result["warnings"],
                summary,
                plan_provider,
            )
            if checks is not None and plan_provider is not None:
                change_status.record_checks(repo, change.branch, checks)  # with the plan
        submitted = no_pr or (result["pull_request"] or {}).get("status") in ("created", "exists")
        result["returned_to_base"] = False
        if return_to_base and submitted:
            self._return_to_base(ctx, result)
        elif return_to_base:
            result["warnings"].append(
                {
                    "code": RETURN_TO_BASE_FAILED_CODE,
                    "message": "Stayed on the change branch: no pull request was opened "
                    "(see the warning above), and --return-to-base returns only after one is "
                    f"opened or found. Open it, then 'git checkout {ctx.base_branch}'.",
                }
            )
        return result

    def check_can_finish(self, directory: Path) -> None:
        """Raise what ``finish`` would refuse first (no tree, no open change, dirty files).

        The command calls it before the local checks, so a refused finish does
        not run ``sync validate`` and ``sync plan`` first.
        """
        ctx = self._context(directory)
        self._require_change(ctx)
        self._refuse_dirty_outside(ctx)

    def _return_to_base(self, ctx: ChangeContext, result: dict[str, Any]) -> None:
        """Check out the base branch; a failure is a warning (the change is submitted)."""
        done = git_change.run(ctx.repo, "checkout", ctx.base_branch, check=False)
        if done.returncode == 0:
            result["returned_to_base"] = True
            return
        result["warnings"].append(
            {
                "code": RETURN_TO_BASE_FAILED_CODE,
                "message": f"The change is submitted, but 'git checkout {ctx.base_branch}' "
                f"failed: {(done.stderr or done.stdout).strip()[:300]}",
            }
        )

    def _pull_request(
        self,
        ctx: ChangeContext,
        change: git_change.OpenChange,
        configs: list[dict[str, Any]],
        draft: bool,
        remote_url: str,
        warnings: list[dict[str, str]],
        summary: str | None,
        plan_provider: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        """Reuse the open pull request of the branch, or create one; without ``gh`` a compare URL.

        The branch is already pushed, so a failing ``gh`` is a warning that
        names the compare URL, never an error: a re-run reuses everything.
        """
        url = compare_url(remote_url, ctx.base_branch, change.branch)
        where = f"Open it at {url}" if url else "Open it in your git host."
        if not _gh_available():
            warnings.append(
                {
                    "code": GH_PR_NOT_OPENED_CODE,
                    "message": "gh (GitHub CLI) is not installed, so no pull request was "
                    f"opened. {where}",
                }
            )
            return {"status": "not_created", "url": url, "number": None}
        try:
            pull_request = self._gh_pull_request(
                ctx, change, configs, draft, summary, plan_provider
            )
        except (KeboolaApiError, ValueError, KeyError, IndexError, TypeError) as exc:
            message = getattr(exc, "message", None) or str(exc)
            warnings.append(
                {
                    "code": GH_PR_NOT_OPENED_CODE,
                    "message": "The branch is pushed, but gh could not open the pull request "
                    f"({message}). {where}",
                }
            )
            return {"status": "not_created", "url": url, "number": None}
        pull_request["labels"] = self._label_pull_request(ctx, pull_request, configs, warnings)
        return pull_request

    def _label_pull_request(
        self,
        ctx: ChangeContext,
        pull_request: dict[str, Any],
        configs: list[dict[str, Any]],
        warnings: list[dict[str, str]],
    ) -> list[str]:
        """``kbagent-change`` and ``area:*`` (W21); a failure is a warning, the PR stays.

        The risk label comes from the plan: the check workflow sets it on the
        first push (``sync pr-labels``).
        """
        number = pull_request.get("number")
        if not number:
            return []
        prefix = f"{ctx.sync_rel}/" if ctx.sync_rel else ""
        # configs[].path is repo-relative: <sync dir>/<branch tree>/<type>/...
        tree_paths = [
            str(cfg["path"])[len(prefix) :].split("/", 1)[-1]
            for cfg in configs
            if str(cfg.get("path", "")).startswith(prefix)
        ]
        wanted = sorted({CHANGE_LABEL, *areas(tree_paths)})
        try:
            apply_labels(lambda args: _run_gh(ctx.repo, *args), number, label_update([], wanted))
        except KeboolaApiError as exc:
            warnings.append(
                {
                    "code": "GH_LABELS_NOT_SET",
                    "message": f"The pull request is open, but its labels were not set "
                    f"({exc.message}). The check workflow sets them on its next run.",
                }
            )
            return []
        return wanted

    def _gh_pull_request(
        self,
        ctx: ChangeContext,
        change: git_change.OpenChange,
        configs: list[dict[str, Any]],
        draft: bool,
        summary: str | None,
        plan_provider: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        existing = _open_pr(ctx.repo, change.branch)
        if existing:
            if summary:
                old = existing.get("body") or ""
                rest = (
                    old.partition(SUMMARY_START)[0] + old.partition(SUMMARY_END)[2]
                    if SUMMARY_START in old and SUMMARY_END in old
                    else "\n\n" + old
                )
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "body.md"
                    path.write_text(_summary_block(summary) + rest, encoding="utf-8")
                    _run_gh(
                        ctx.repo, "pr", "edit", str(existing["number"]), "--body-file", str(path)
                    )
            return {"status": "exists", "url": existing["url"], "number": existing["number"]}
        if not summary:
            raise ValueError("The PR closed during finish. Retry with --summary.")
        body = _pr_body(
            change.title,
            configs,
            plan_provider() if plan_provider else None,
            ctx.ownership_files_changed(change.base_commit),
            summary=summary,
        )
        # A file, not --body: no command-line length limit (Windows: 32767
        # characters, and quoting grows the text) and no quoting of the body.
        with tempfile.TemporaryDirectory(prefix="kbagent-pr-") as folder:
            body_file = Path(folder) / "body.md"
            body_file.write_text(body, encoding="utf-8")
            args = [
                "pr", "create", "--base", ctx.base_branch, "--head", change.branch,
                "--title", plain_title(change.title), "--body-file", str(body_file),
            ]  # fmt: skip
            if draft:
                args.append("--draft")
            lines = _run_gh(ctx.repo, *args).splitlines()
        url = lines[-1].strip() if lines else ""
        if not url.startswith("http"):
            raise ValueError(f"gh pr create printed no pull request URL: {url!r}")
        number = url.rstrip("/").rsplit("/", 1)[-1]
        return {
            "status": "created",
            "url": url,
            "number": int(number) if number.isdigit() else None,
        }

    def _finish_plan(
        self, ctx: ChangeContext, change: git_change.OpenChange, no_pr: bool
    ) -> dict[str, Any]:
        """What `change finish` would do, read-only (``--dry-run``)."""
        files = git_change.changed_since(ctx.repo, change.base_commit, ctx.pathspecs)
        codeowners = self._sync_codeowners(ctx, dry_run=True)
        regenerated = (
            [codeowners["codeowners_path"]]
            if codeowners and (codeowners["status"] == "would_change")
            else []
        )
        files = sorted({*files, *regenerated})
        warnings: list[dict[str, Any]] = []
        ownership = sorted({*ctx.ownership_files_changed(change.base_commit), *regenerated})
        if ownership:
            warnings.append(ownership_warning(ownership))
        to_encrypt: list[str] = []
        refusals = [
            item["message"]
            for item in credentials.scan(ctx.tree.root, (ctx.repo / name for name in files))
        ]
        for rel in files:
            path = ctx.repo / rel
            if path.name != CONFIG_FILENAME or not path.is_file():
                continue
            data = _load_yaml(path)
            nonstring = sorted(set(secret_paths(data)) - _string_secret_paths(data))
            if nonstring:
                refusals.append(f"{rel}: non-string values under '#' keys ({', '.join(nonstring)})")
            if _string_secret_paths(data) & set(secret_paths(data)):
                to_encrypt.append(rel)
        for finding in plaintext_secrets_in_history(ctx.repo, change.base_commit, ctx.pathspecs):
            refusals.append(
                f"commit {finding['commit']} {finding['file']} holds plaintext secrets "
                f"({', '.join(finding['keys'])})"
            )
        if no_pr:
            pull_request = "none (--no-pr)"
        elif _gh_available():
            pull_request = f"open with gh into {ctx.base_branch}, or reuse an open one"
        else:
            pull_request = "gh is not installed: compare URL only"
        return {
            "status": "dry_run",
            "title": change.title,
            "branch": change.branch,
            "base_branch": ctx.base_branch,
            "files_to_commit": files,
            "secrets_to_encrypt_in": to_encrypt,
            "refusals": refusals,
            "push": f"{REMOTE} {change.branch}",
            "pull_request": pull_request,
            "codeowners": codeowners,
            "warnings": warnings,
        }

    def _sync_codeowners(self, ctx: ChangeContext, *, dry_run: bool) -> dict[str, Any] | None:
        """Regenerate the CODEOWNERS block from ``OWNERS.yml`` (``generate-codeowners``).

        The check workflow fails a PR whose CODEOWNERS is out of date, and a
        new configuration a ``component`` rule matches changes the block
        (#1065 live retest N1). ``None`` without an ``OWNERS.yml``. A failure
        refuses the finish (``CHANGE_REFUSED``) before anything is committed.
        """
        if not (ctx.tree.root / OWNERS_FILENAME).is_file():
            return None
        from .sync_service import SyncService

        sync = SyncService(config_store=self._config_store, client_factory=self._client_factory)
        manifest = ctx.tree.manifest
        try:
            result = generate_codeowners(
                ctx.tree.root,
                manifest,
                local_tree_configs(sync, manifest, ctx.tree.root),
                dry_run=dry_run,
            )
        except KeboolaApiError as exc:
            raise git_change.refused(
                f"CODEOWNERS could not be regenerated from {OWNERS_FILENAME}: {exc.message} "
                "Fix it and run 'kbagent change finish' again (the pull request's "
                "CODEOWNERS check would fail otherwise). Nothing was committed.",
                cause_code=str(exc.error_code),
            ) from None
        return {
            "status": result["status"],
            "codeowners_path": result["codeowners_path"],
            "rules": result["rules"],
        }

    def _refuse_plaintext_history(
        self, ctx: ChangeContext, change: git_change.OpenChange, head: str
    ) -> None:
        """Refuse to push a change whose commits hold a plaintext ``#`` value.

        `finish` encrypts the working tree, but a commit made by hand during
        the change keeps the plaintext in history, and a push publishes it.
        Names the commit, file and key path, never the value.
        """
        findings = plaintext_secrets_in_history(
            ctx.repo, change.base_commit, ctx.pathspecs, head=head
        )
        if not findings:
            return
        shown = "; ".join(
            f"commit {f['commit']} {f['file']} ({', '.join(f['keys'])})" for f in findings[:5]
        )
        base = change.base_commit[:12]
        raise git_change.refused(
            f"Plaintext secrets are in the change's history: {shown}. Nothing was pushed. "
            f"Squash the change so they never reach the remote: 'git reset --soft {base}', "
            "then 'kbagent change finish' (it encrypts before it commits).",
            findings=findings,
        )

    def _encrypt_changed(
        self, ctx: ChangeContext, files: list[str], alias: str | None
    ) -> list[str]:
        """Encrypt the plaintext ``#`` values of the changed ``_config.yml`` files in place."""
        targets: list[tuple[Path, dict[str, Any], str]] = []
        for rel in files:
            path = ctx.repo / rel
            if path.name != CONFIG_FILENAME or not path.is_file():
                continue
            data = _load_yaml(path)
            nonstring = sorted(set(secret_paths(data)) - _string_secret_paths(data))
            if nonstring:
                raise git_change.refused(
                    f"{rel} has non-string values under '#' keys: {', '.join(nonstring)}. The "
                    "Encryption API takes strings only; quote each value in the YAML file.",
                    file=rel,
                    keys=nonstring,
                )
            found: dict[str, str] = {}
            collect_secrets(data, "", found)
            if found and isinstance(data, dict):
                targets.append((path, data, self._component_of(ctx, path, data)))
        if not targets:
            return []
        resolved = self._alias_for(ctx.tree, alias)
        project = self.resolve_projects([resolved])[resolved]
        with self._client_factory(project.stack_url, project.token) as client:
            for path, data, component_id in targets:
                encrypt_secrets_in_config(client, ctx.tree.manifest.project.id, component_id, data)
                path.write_text(dump_config_yaml(data), encoding="utf-8", newline="")
        return [path.relative_to(ctx.repo).as_posix() for path, _data, _c in targets]

    # ---- delete ----------------------------------------------------------

    def delete(self, directory: Path, *, dry_run: bool = False) -> dict[str, Any]:
        """Discard the change: back to the base branch, delete the change branch.

        Only the change's own work goes: its commits and the sync-tree files it
        changed. Refused when files outside the sync tree are uncommitted, or
        when a file that was already uncommitted at `change create` is still
        uncommitted (it is not the change's to discard). The direct write log
        is always kept as it is on disk.
        """
        ctx = self._context(directory)
        repo = ctx.repo
        change = self._require_change(ctx)
        self._refuse_dirty_outside(ctx)
        dirty = [p for p in git_change.status_paths(repo) if ctx.holds(p)]
        carried = set(
            git_change.branch_config_all(repo, change.branch, git_change.CHANGE_CARRIED_KEY)
        )
        kept = sorted(p for p in dirty if p in carried)
        if kept:
            raise git_change.refused(
                f"Uncommitted files that predate change '{change.title}': {', '.join(kept[:10])}. "
                "Commit or stash them first; 'change delete' discards only the change's own work.",
                paths=kept,
            )
        log = ctx.tree.root / KEBOOLA_DIR_NAME / DIRECT_WRITES_LOG
        log_rel = log.resolve().relative_to(repo).as_posix() if log.exists() else None
        result: dict[str, Any] = {
            "status": "dry_run" if dry_run else "deleted",
            "title": change.title,
            "branch": change.branch,
            "base_branch": ctx.base_branch,
            "commits_discarded": int(
                git_change.output(repo, "rev-list", "--count", f"{change.base_commit}..HEAD")
            ),
            "files_discarded": [p for p in dirty if p != log_rel],
            "remote_branch_kept": git_change.ref_exists(
                repo, f"refs/remotes/{REMOTE}/{change.branch}"
            ),
        }
        if dry_run:
            return result
        saved = log.read_bytes() if log.is_file() else None
        with sync_dir_lock(ctx.tree.root, outside=REFUSE):
            git_change.run(repo, "reset", "--hard", "--quiet")
            git_change.run(repo, "clean", "-fd", "--quiet", "--", *ctx.live_pathspecs())
            git_change.run(repo, "checkout", "--quiet", ctx.base_branch)
            if saved is not None:
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_bytes(saved)
            try:
                git_change.run(repo, "branch", "-D", change.branch)
            except KeboolaApiError as exc:
                exc.message += (
                    f" The change is abandoned and you are on {ctx.base_branch}; delete the "
                    f"leftover branch with 'git branch -D {change.branch}'."
                )
                raise
        return result

    # ---- helpers ---------------------------------------------------------

    def _context(self, directory: Path) -> ChangeContext:
        tree = find_pr_mode_tree(directory)
        if tree is None:
            raise ConfigError(
                f"{directory.resolve()} is not inside a PR-mode tree. Turn it on "
                "with 'kbagent sync init --pr-mode' (or 'sync init --adopt-existing --pr-mode')."
            )
        repo = git_change.toplevel(tree.root)
        try:
            rel = tree.root.resolve().relative_to(repo).as_posix()
        except ValueError:
            raise git_change.refused(
                f"The sync tree {tree.root} is not inside its git repository {repo}."
            ) from None
        base = tree.manifest.git_branching.default_branch or "main"
        if not git_change.valid_branch_name(repo, base):
            raise ConfigError(
                f"gitBranching.defaultBranch {base!r} in .keboola/manifest.json is not a "
                "valid git branch name."
            )
        return ChangeContext(
            tree=tree, repo=repo, sync_rel="" if rel == "." else rel, base_branch=base
        )

    def _require_change(self, ctx: ChangeContext) -> git_change.OpenChange:
        change = git_change.open_change(ctx.repo)
        if change is None:
            raise git_change.refused(
                "No change is open on the checked-out branch. Create one with "
                "'kbagent change create \"<title>\"'."
            )
        if not change.base_commit:  # the record lost its base: where it left the base branch
            base = git_change.output(ctx.repo, "merge-base", "HEAD", ctx.base_branch)
            change = git_change.OpenChange(
                title=change.title, branch=change.branch, base_commit=base
            )
        return change

    def _refuse_dirty_outside(self, ctx: ChangeContext) -> None:
        outside = [p for p in git_change.status_paths(ctx.repo) if not ctx.holds(p)]
        if outside:
            shown = ", ".join(outside[:10]) + (" ..." if len(outside) > 10 else "")
            raise git_change.refused(
                f"Uncommitted files outside the sync tree (.keboola/, the branch folders, OWNERS.yml and CODEOWNERS): {shown}. Commit or stash them "
                "first: a change holds only the sync tree.",
                paths=outside,
            )

    def _alias_for(self, tree: PrModeTree, alias: str | None) -> str:
        """*alias*, else the one registered project of the tree, else the T1 chain."""
        if alias:
            return alias
        projects = self._config_store.load().projects
        matching = [a for a, p in projects.items() if tree_matches_project(tree, p)]
        if len(matching) == 1:
            return matching[0]
        return self.resolve_pinned_alias()[0]

    def _component_of(self, ctx: ChangeContext, path: Path, data: dict[str, Any]) -> str:
        """The component of a config or row file: its own footer, else its parent config's."""
        own = (data.get("_keboola") or {}).get("component_id")
        if own:
            return str(own)
        for parent in path.parent.parents:
            if parent == ctx.tree.root or ctx.tree.root not in parent.parents:
                break
            candidate = parent / CONFIG_FILENAME
            if candidate.is_file():
                parent_data = _load_yaml(candidate)
                footer = (
                    parent_data.get("_keboola") if isinstance(parent_data, dict) else None
                ) or {}
                if footer.get("component_id"):
                    return str(footer["component_id"])
        raise KeboolaApiError(
            message=f"{path} names no component (_keboola.component_id); cannot encrypt it.",
            status_code=0,
            error_code=ErrorCode.SYNC_LOCAL_FILE_INVALID,
            details={"path": str(path)},
        )

    def _changed_configs(self, ctx: ChangeContext, files: list[str]) -> list[dict[str, Any]]:
        """The config directories (not rows) the changed files belong to."""
        seen: dict[str, dict[str, Any]] = {}
        for rel in files:
            for parent in (ctx.repo / rel).parents:
                if parent == ctx.repo or ctx.tree.root.resolve() not in (parent, *parent.parents):
                    break
                rel_parts = parent.relative_to(ctx.repo).parts
                if "rows" in rel_parts or not (parent / CONFIG_FILENAME).is_file():
                    continue
                key = parent.relative_to(ctx.repo).as_posix()
                if key not in seen:
                    try:
                        data = yaml.safe_load((parent / CONFIG_FILENAME).read_text("utf-8")) or {}
                    except (OSError, yaml.YAMLError):
                        data = {}
                    footer = data.get("_keboola") or {} if isinstance(data, dict) else {}
                    seen[key] = {
                        "path": key,
                        "name": data.get("name") if isinstance(data, dict) else None,
                        "component_id": footer.get("component_id"),
                        "config_id": footer.get("config_id") or None,
                    }
                break
        return list(seen.values())


def plaintext_secrets_in_history(
    repo: Path, base: str, pathspecs: list[str], *, head: str = "HEAD"
) -> list[dict[str, Any]]:
    """Each ``_config.yml`` a commit in ``base..HEAD`` wrote with plaintext ``#`` values.

    Returns ``{commit, file, keys}`` per file: key paths only, never values.
    A value of any type under a ``#`` key counts (see :func:`secret_paths`).
    """
    findings: list[dict[str, Any]] = []
    prefix = next((str(Path(p).parent) for p in pathspecs if Path(p).name == KEBOOLA_DIR_NAME), ".")
    for sha in git_change.output(repo, "rev-list", "--reverse", f"{base}..{head}").split():
        names = git_change.run(
            repo,
            "diff-tree",
            "-m",
            "--diff-filter=ACMRT",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            sha,
            "--",
            *pathspecs,
        ).stdout.split("\0")
        policy = git_change.run(
            repo, "show", f"{sha}:{(Path(prefix) / credentials.ALLOW).as_posix()}", check=False
        )
        allowed = (
            credentials.allowances(policy.stdout.encode()) if policy.returncode == 0 else set()
        )
        for name in dict.fromkeys(names):
            if not name or not credentials.tracked(Path(name)):
                continue
            blob = git_change.blob(repo, sha, name)
            file = Path(name).relative_to(prefix).as_posix()
            keys = credentials.paths_for(file, blob, allowed)
            if Path(name).name == CONFIG_FILENAME and not keys:
                try:
                    keys.extend(secret_paths(yaml.safe_load(blob)))
                except (yaml.YAMLError, RecursionError):
                    keys = ["(unreadable YAML)"]
            if keys:
                # diff-tree -m reports an inherited file relative to the other
                # parent too. Do not waive a different intermediate literal.
                if (
                    git_change.run(
                        repo, "diff", "--quiet", base, sha, "--", ":(literal)" + name, check=False
                    ).returncode
                    == 0
                ):
                    continue
                findings.append({"commit": sha[:12], "file": name, "keys": keys})
    return findings


def _load_yaml(path: Path) -> Any:
    """A ``_config.yml`` of the change; an unreadable one is ``SYNC_LOCAL_FILE_INVALID``."""
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise KeboolaApiError(
            message=f"Cannot read {path}: {type(exc).__name__}. Fix the file, then run 'kbagent change finish'.",
            status_code=0,
            error_code=ErrorCode.SYNC_LOCAL_FILE_INVALID,
            details={"path": str(path)},
        ) from exc


def _string_secret_paths(data: Any) -> set[str]:
    """The secret paths :func:`secret_paths` reports whose value is a plaintext string."""
    found: set[str] = set()

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{prefix}{key}"
                if isinstance(key, str) and key.startswith("#") and isinstance(value, str):
                    found.add(path)
                elif isinstance(value, dict | list):
                    walk(value, f"{path}.")
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, dict) and isinstance(item.get("value"), str):
                    name = item.get("name")
                    if isinstance(name, str) and name.startswith("#"):
                        found.add(f"{prefix}[{index}].{name}")
                        continue
                walk(item, f"{prefix}[{index}].")

    walk(data, "")
    return found


def secret_paths(data: Any, prefix: str = "") -> list[str]:
    """Key paths of every ``#`` key that holds a plaintext value, any type.

    A number, boolean or null under a ``#`` key is a secret too: the
    Encryption API takes strings only, so such a value would stay plaintext.
    """
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}{key}"
            encrypted = holds_no_plaintext(value)
            nested = isinstance(value, dict | list)
            if isinstance(key, str) and key.startswith("#") and not encrypted and not nested:
                found.append(path)
                continue
            if nested:
                found.extend(secret_paths(value, f"{path}."))
    elif isinstance(data, list):
        for index, item in enumerate(data):
            name = item.get("name") if isinstance(item, dict) else None
            value = item.get("value") if isinstance(item, dict) else None
            ciphertext = holds_no_plaintext(value)
            if isinstance(name, str) and name.startswith("#") and not ciphertext:
                found.append(f"{prefix}[{index}].{name}")
            else:
                found.extend(secret_paths(item, f"{prefix}[{index}]."))
    return sorted(found)


# What to do about the W15 overlap findings, named in the refusal.
_OVERLAP_HINTS = {
    "OVERLAPS_OPEN_DRIFT": "a changed config is also in an open Drift PR "
    "(OVERLAPS_OPEN_DRIFT): merge or resolve that Drift PR first, then pull it into the change",
    "REMOTE_CHANGED_SINCE_BASE": "a changed config was changed in Keboola after this change "
    "started (REMOTE_CHANGED_SINCE_BASE): merge its Drift PR, or 'sync pull' on the base "
    "branch, then redo the edit",
}


def _checks_refusal(failed: int, checks: dict[str, Any] | None = None) -> str:
    validate = (checks or {}).get("validate") or {}
    codes = validate.get("codes") or []
    # Each overlap finding names its config and its way out (b5 D2); the generic
    # hint only for a code whose findings were cut from the record.
    named = [
        f"{str(e['message']).rstrip('.')} ({e['code']})"
        for e in validate.get("errors") or []
        if e.get("code") in _OVERLAP_HINTS and e.get("message")
    ]
    shown = {e.get("code") for e in validate.get("errors") or [] if e.get("message")}
    hints = named + [
        hint for code, hint in _OVERLAP_HINTS.items() if code in codes and code not in shown
    ]
    return (
        f"sync validate --changed found errors in {failed} config(s); "
        + ("; ".join(hints) + ". Also f" if hints else "f")
        + "ix the files (run 'kbagent sync validate --changed' to see them), or pass "
        "--skip-checks."
    )


SUMMARY_START = "<!-- kbagent-summary:start -->"
SUMMARY_END = "<!-- kbagent-summary:end -->"


def _open_pr(repo: Path, branch: str) -> dict[str, Any] | None:
    raw = _run_gh(
        repo, "pr", "list", "--head", branch, "--state", "open", "--json", "number,url,body"
    )
    try:
        return next(iter(json.loads(raw or "[]")), None)
    except ValueError as exc:
        raise git_change.refused("Could not check the open PR. Retry with --summary.") from exc


def _classify_configs(
    repo: Path, base: str, files: list[str], configs: list[dict[str, Any]]
) -> None:
    """A removed directory is only readable in the base revision."""
    current = {c["path"]: c for c in configs}
    for cfg in configs:
        cfg["kind"] = "updated"
    for file in files:
        path = Path(file)
        if path.name != CONFIG_FILENAME or "rows" in path.parts:
            continue
        key = path.parent.as_posix()
        old = git_change.run(repo, "show", f"{base}:{file}", check=False)
        if key in current:
            if old.returncode:
                current[key]["kind"] = "created"
        elif not old.returncode:
            try:
                data = yaml.safe_load(old.stdout)
            except yaml.YAMLError:
                data = {}
            data = data if isinstance(data, dict) else {}
            footer = data.get("_keboola") or {}
            if not isinstance(footer, dict):
                footer = {}
            configs.append(
                {
                    "kind": "deleted",
                    "path": key,
                    "name": data.get("name") or path.parent.name,
                    "component_id": footer.get("component_id"),
                    "config_id": footer.get("config_id"),
                }
            )


def _summary_block(summary: str) -> str:
    text = markdown_cell(" ".join(summary.split()))
    return f"{SUMMARY_START}\n{text}\n{SUMMARY_END}"


def _pr_body(
    title: str,
    configs: list[dict[str, Any]],
    plan_markdown: str | None = None,
    ownership_files: list[str] | None = None,
    *,
    summary: str = "",
) -> str:
    lines = [_summary_block(summary), "", credit(title), ""]
    if ownership_files:
        shown = ", ".join(markdown_cell(f) for f in ownership_files)
        lines += [f"**{OWNERSHIP_LINE}:** {shown}", ""]
    details = ["<details><summary>Technical details</summary>", ""]
    for cfg in sorted(configs, key=lambda c: c.get("kind") != "deleted"):
        name = cfg.get("name") or Path(cfg["path"]).name
        kind = cfg.get("kind", "updated")
        note = " (held back until separately approved)" if kind == "deleted" else ""
        lines.append(f"- {markdown_cell(credentials.display_value(name))} — {kind}{note}")
        ident = f"{cfg.get('component_id') or '?'}/{cfg.get('config_id') or 'new'}"
        details.append(f"- {markdown_cell(ident)} — {markdown_cell(cfg['path'])}")
    if not configs:
        lines.append("No configuration files changed.")
    details += ["", "After merge, `kbagent sync push` applies the approved changes to Keboola."]
    plan = change_status.plan_for_body(plan_markdown)
    if plan:
        visible, tag, folded = plan.partition("<details>")
        if tag:
            lines += ["", visible.strip()]
            plan = folded.partition("</summary>")[2].removesuffix("</details>").strip()
        details += ["", plan]
    body = "\n".join([*lines, "", *details, "", "</details>"])
    if len(body) > change_status.PR_BODY_LIMIT:
        body = change_status.cut_markdown(body, change_status.PR_BODY_LIMIT)
    return body
