"""``kbagent change``: the lifecycle of one reviewed change in code-first mode (#1065).

A change is a git branch of the repository that holds a code-first sync tree
(manifest ``gitops: true``):

- ``start`` creates and checks out a branch from the base branch
  (``gitBranching.defaultBranch``) named after the title, and records the
  title and the base commit in the branch's git config;
- the governed write commands then write the tree's files
  (:mod:`._config_sink`);
- ``finish`` encrypts every plaintext ``#`` value in the changed
  ``_config.yml`` files, commits ONLY the sync tree, pushes and opens the pull
  request with ``gh``. Every step is idempotent: a re-run after a partial
  success reuses the commit, the pushed branch and an open pull request;
- ``abort`` discards the change and deletes its local branch.

Nothing here writes to Keboola: ``finish`` only calls the Encryption API, and
only when a changed file holds a plaintext secret.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME, KEBOOLA_DIR_NAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync import git_change
from ..sync.code_first import CodeFirstTree, find_code_first_tree, tree_matches_project
from ..sync.config_format import dump_config_yaml
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ._encryption import collect_secrets, encrypt_secrets_in_config
from .base import BaseService

# Wins over the TITLE argument of `change start` (and only there).
ENV_CHANGE_TITLE = "KBAGENT_CHANGE"
REMOTE = "origin"

_GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class ChangeContext:
    """Where a change lives: the code-first tree, its git repo and the sync dir inside it."""

    tree: CodeFirstTree
    repo: Path
    sync_rel: str  # the tree root relative to the repo, "" when they are the same
    base_branch: str

    @property
    def pathspecs(self) -> list[str]:
        """What a change holds: ``.keboola/`` and the branch trees of the manifest.

        Not the whole tree root: a repository whose root is the sync tree also
        holds a README, CI workflows and other files a change never commits.
        """
        prefix = f"{self.sync_rel}/" if self.sync_rel else ""
        trees = [KEBOOLA_DIR_NAME, *(b.path for b in self.tree.manifest.branches)]
        return sorted({f"{prefix}{t.strip('/')}" for t in trees if t.strip("/")})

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
    """Start, inspect, finish and abort a code-first change (local git only)."""

    # ---- start -----------------------------------------------------------

    def start(
        self,
        directory: Path,
        title: str,
        *,
        with_dev_branch: bool = False,
        alias: str | None = None,
    ) -> dict[str, Any]:
        """Create and check out the change branch (see the module docstring).

        Raises:
            ConfigError: *directory* is not in a code-first tree.
            KeboolaApiError: ``CHANGE_REFUSED`` (detached HEAD, already inside
                a change, uncommitted files outside the sync tree, no base
                branch), ``INVALID_ARGUMENT`` (empty title) or
                ``GIT_COMMAND_FAILED``.
        """
        ctx = self._context(directory)
        title = (os.environ.get(ENV_CHANGE_TITLE) or title or "").strip()
        if not title:
            raise KeboolaApiError(
                message="The change needs a title: pass TITLE or set KBAGENT_CHANGE.",
                status_code=400,
                error_code=ErrorCode.INVALID_ARGUMENT,
            )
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
                "Finish it ('kbagent change finish') or abort it ('kbagent change abort').",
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
        # Uncommitted files of the sync tree come along into the change.
        git_change.run(repo, "checkout", "-b", branch, ctx.base_branch)
        git_change.run(repo, "config", f"branch.{branch}.{git_change.CHANGE_TITLE_KEY}", title)
        git_change.run(repo, "config", f"branch.{branch}.{git_change.CHANGE_BASE_KEY}", base_commit)
        result: dict[str, Any] = {
            "status": "started",
            "title": title,
            "branch": branch,
            "base_branch": ctx.base_branch,
            "base_commit": base_commit,
            "directory": str(ctx.tree.root),
            "dev_branch": None,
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
                f"The change is started, but no Keboola dev branch was linked: {message} "
                "Retry with 'kbagent sync branch-link'."
            )

    # ---- status ----------------------------------------------------------

    def status(self, directory: Path) -> dict[str, Any]:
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
            return result
        change = self._require_change(ctx)
        files = git_change.changed_since(ctx.repo, change.base_commit, ctx.pathspecs)
        result.update(
            title=change.title,
            base_commit=change.base_commit,
            files_changed=files,
            configs_changed=self._changed_configs(ctx, files),
        )
        return result

    # ---- finish ----------------------------------------------------------

    def finish(
        self,
        directory: Path,
        *,
        draft: bool = False,
        no_pr: bool = False,
        alias: str | None = None,
    ) -> dict[str, Any]:
        """Encrypt, commit the sync tree, push and open (or reuse) the pull request."""
        ctx = self._context(directory)
        repo = ctx.repo
        change = self._require_change(ctx)
        self._refuse_dirty_outside(ctx)
        with sync_dir_lock(ctx.tree.root, outside=REFUSE):
            files = git_change.changed_since(repo, change.base_commit, ctx.pathspecs)
            encrypted = self._encrypt_changed(ctx, files, alias)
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
        remote_url = git_change.run(repo, "remote", "get-url", REMOTE, check=False)
        if remote_url.returncode != 0:
            raise git_change.refused(
                f"The repository has no '{REMOTE}' remote to push to. Add one: "
                f"'git remote add {REMOTE} <url>'. The change is committed."
            )
        git_change.run(
            repo, "push", "-u", REMOTE, change.branch, timeout=git_change.NETWORK_TIMEOUT_SECONDS
        )
        configs = self._changed_configs(ctx, files)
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
        }
        if not no_pr:
            result["pull_request"] = self._pull_request(
                ctx, change, configs, draft, remote_url.stdout.strip(), result["warnings"]
            )
        return result

    def _pull_request(
        self,
        ctx: ChangeContext,
        change: git_change.OpenChange,
        configs: list[dict[str, Any]],
        draft: bool,
        remote_url: str,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Reuse the open pull request of the branch, or create one; without ``gh`` a compare URL."""
        if not _gh_available():
            url = compare_url(remote_url, ctx.base_branch, change.branch)
            warnings.append(
                "gh (GitHub CLI) is not installed, so no pull request was opened. "
                + (f"Open it at {url}" if url else "Open it in your git host.")
            )
            return {"status": "not_created", "url": url, "number": None}
        listed = _run_gh(
            ctx.repo, "pr", "list", "--head", change.branch, "--state", "open",
            "--json", "number,url",
        )  # fmt: skip
        existing = json.loads(listed or "[]")
        if existing:
            return {"status": "exists", "url": existing[0]["url"], "number": existing[0]["number"]}
        args = [
            "pr", "create", "--base", ctx.base_branch, "--head", change.branch,
            "--title", change.title, "--body", _pr_body(change.title, configs),
        ]  # fmt: skip
        if draft:
            args.append("--draft")
        url = _run_gh(ctx.repo, *args).splitlines()[-1].strip()
        number = url.rstrip("/").rsplit("/", 1)[-1]
        return {
            "status": "created",
            "url": url,
            "number": int(number) if number.isdigit() else None,
        }

    def _encrypt_changed(
        self, ctx: ChangeContext, files: list[str], alias: str | None
    ) -> list[str]:
        """Encrypt the plaintext ``#`` values of the changed ``_config.yml`` files in place."""
        targets: list[tuple[Path, dict[str, Any], str]] = []
        for rel in files:
            path = ctx.repo / rel
            if path.name != CONFIG_FILENAME or not path.is_file():
                continue
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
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

    # ---- abort -----------------------------------------------------------

    def abort(self, directory: Path) -> dict[str, Any]:
        """Discard the change: back to the base branch, delete the change branch."""
        ctx = self._context(directory)
        repo = ctx.repo
        change = self._require_change(ctx)
        self._refuse_dirty_outside(ctx)
        with sync_dir_lock(ctx.tree.root, outside=REFUSE):
            git_change.run(repo, "reset", "--hard", "--quiet")
            git_change.run(repo, "clean", "-fd", "--quiet", "--", *ctx.live_pathspecs())
            git_change.run(repo, "checkout", "--quiet", ctx.base_branch)
            git_change.run(repo, "branch", "-D", change.branch)
        return {
            "status": "aborted",
            "title": change.title,
            "branch": change.branch,
            "base_branch": ctx.base_branch,
            "remote_branch_kept": git_change.ref_exists(
                repo, f"refs/remotes/{REMOTE}/{change.branch}"
            ),
        }

    # ---- helpers ---------------------------------------------------------

    def _context(self, directory: Path) -> ChangeContext:
        tree = find_code_first_tree(directory)
        if tree is None:
            from ..errors import ConfigError

            raise ConfigError(
                f"{directory.resolve()} is not inside a code-first sync tree. Turn it on "
                "with 'kbagent sync init --gitops' (or 'sync init --adopt-existing --gitops')."
            )
        repo = git_change.toplevel(tree.root)
        rel = tree.root.resolve().relative_to(repo).as_posix()
        return ChangeContext(
            tree=tree,
            repo=repo,
            sync_rel="" if rel == "." else rel,
            base_branch=tree.manifest.git_branching.default_branch or "main",
        )

    def _require_change(self, ctx: ChangeContext) -> git_change.OpenChange:
        change = git_change.open_change(ctx.repo)
        if change is None:
            raise git_change.refused(
                "No change is open on the checked-out branch. Start one with "
                "'kbagent change start \"<title>\"'."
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
                f"Uncommitted files outside the sync tree (.keboola/ and the branch folders): {shown}. Commit or stash them "
                "first: a change holds only the sync tree.",
                paths=outside,
            )

    def _alias_for(self, tree: CodeFirstTree, alias: str | None) -> str:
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
                footer = (yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}).get(
                    "_keboola"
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


def _pr_body(title: str, configs: list[dict[str, Any]]) -> str:
    lines = [f"Change: {title}", "", "Configurations changed:"]
    for cfg in configs:
        ident = f"{cfg.get('component_id') or '?'}/{cfg.get('config_id') or 'new'}"
        name = f" {cfg['name']}" if cfg.get("name") else ""
        lines.append(f"- `{ident}`{name} ({cfg['path']})")
    if not configs:
        lines.append("- (none: only other files of the sync tree)")
    lines += ["", "Applied to Keboola by `kbagent sync push` after the merge."]
    return "\n".join(lines)
