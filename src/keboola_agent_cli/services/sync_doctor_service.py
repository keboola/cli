"""``kbagent sync doctor``: is this repository ready for code-first mode? (#1065, W18).

Read-only. Checks, each PASS / WARN / FAIL / SKIP with the exact command
that fixes it:

- the manifest is code-first (``gitops: true``) and the tree is in a git
  repository whose ``origin`` is on GitHub;
- through ``gh`` (names only, never a value): the secrets ``KBC_TOKEN`` and
  ``KBC_TOKEN_READONLY`` (repository, organization or, for ``KBC_TOKEN``, the
  Environment), the recommended ``KBAGENT_PUSH_TOKEN``, the variable
  ``KBC_STORAGE_API_URL`` (and that it names the manifest's stack), the
  Environment with required reviewers, the setting "Allow GitHub Actions to
  create and approve pull requests" (or the push token), branch protection of
  the base branch and whether ``github-actions[bot]`` can push the state commit;
- the workflow files: present, and equal to what ``sync ci-init`` writes for
  the version they pin; that version supports code-first mode;
- with a registered project: the token's project is the manifest's project,
  and the project marker (branch metadata ``KBC.kbagent.codeFirst`` on the
  default branch) names this repository and sync directory. A missing marker
  is a warning: the marker is optional (guard rail, not security).

A check that cannot be run (no ``gh``, no access, no project) is SKIP or WARN,
never a crash. Nothing is written, in GitHub or in Keboola.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version
from pydantic import ValidationError

from .. import __version__
from ..constants import METADATA_NOT_FOUND
from ..errors import ConfigError, KeboolaApiError
from ..sync.ci_templates import (
    ACTIONS_PR_SETTING,
    APPLY_FILENAME,
    PUSH_TOKEN_SECRET,
    READONLY_TOKEN_SECRET,
    STACK_URL_VARIABLE,
    TOKEN_SECRET,
    WORKFLOWS,
    WORKFLOWS_DIR,
    CiTemplateParams,
)
from ..sync.git_utils import get_git_root
from ..sync.manifest import Manifest, load_manifest
from .base import BaseService, ClientFactory
from .sync_ci_service import DEFAULT_ENVIRONMENT, _lf, _relative_directory

# The first kbagent release with the code-first commands the workflows run
# (sync validate / plan / drift / reconcile, push --activate-schedules). The
# release PR that ships code-first mode confirms this number.
CODE_FIRST_MIN_VERSION = "1.5.0"
# The branch metadata key of the project marker (#1065, D5).
MARKER_KEY = "KBC.kbagent.codeFirst"

GH_TIMEOUT_SECONDS = 30
PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"

_GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$")
_HTTP_STATUS = re.compile(r"HTTP (\d{3})")
_PINNED_VERSION = re.compile(r'KBAGENT_VERSION: "([^"]+)"')
_ENVIRONMENT = re.compile(r"^\s*environment: '([^']+)'", re.MULTILINE)
# Branch rules that stop a plain `git push` of github-actions[bot] (classic
# protection maps to the same ideas).
_PUSH_BLOCKING_RULES = frozenset(
    {"pull_request", "required_status_checks", "update", "required_signatures"}
)

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class DoctorCheck:
    """One check: ``status`` pass / warn / fail / skip, ``fix`` the command that fixes it."""

    check: str
    status: str
    message: str
    fix: str | None = None


@dataclass
class DoctorReport:
    """The result of ``sync doctor``."""

    directory: str
    repository: str | None
    base_branch: str
    environment: str
    checks: list[DoctorCheck] = field(default_factory=list)

    def add(self, check: str, status: str, message: str, fix: str | None = None) -> None:
        self.checks.append(DoctorCheck(check, status, message, fix))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        counts = {s: sum(1 for c in self.checks if c.status == s) for s in (PASS, WARN, FAIL, SKIP)}
        data["summary"] = {
            "total": len(self.checks),
            "passed": counts[PASS],
            "warnings": counts[WARN],
            "failed": counts[FAIL],
            "skipped": counts[SKIP],
        }
        data["ok"] = counts[FAIL] == 0
        return data


@dataclass
class _GhReply:
    """A ``gh`` call: ``status`` ok / not_found / forbidden / error, the parsed JSON."""

    status: str
    data: Any = None
    message: str = ""


class _GitHub:
    """Read-only ``gh`` calls against one repository (``owner/name``)."""

    def __init__(self, repo: str, cwd: Path, runner: Runner) -> None:
        self.repo = repo
        self.cwd = cwd
        self._runner = runner

    def call(self, *args: str) -> _GhReply:
        try:
            result = self._runner(
                ["gh", *args],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=GH_TIMEOUT_SECONDS,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return _GhReply("error", message=str(exc))
        if result.returncode != 0:
            stderr = (result.stderr or "") + (result.stdout or "")
            match = _HTTP_STATUS.search(stderr)
            code = match.group(1) if match else ""
            status = {"404": "not_found", "403": "forbidden"}.get(code, "error")
            return _GhReply(status, message=stderr.strip()[:300])
        try:
            return _GhReply("ok", json.loads(result.stdout or "null"))
        except ValueError:
            return _GhReply("ok", result.stdout)

    def api(self, path: str) -> _GhReply:
        return self.call("api", f"repos/{self.repo}/{path}")

    def names(self, *args: str) -> set[str] | None:
        """``name`` of each item of a ``gh ... --json name`` listing; None when unreadable."""
        reply = self.call(*args, "-R", self.repo, "--json", "name")
        if reply.status != "ok" or not isinstance(reply.data, list):
            return None
        return {str(item.get("name")) for item in reply.data if isinstance(item, dict)}

    def org_names(self, kind: str) -> set[str]:
        """Organization secrets / variables shared with the repository (empty when unreadable)."""
        reply = self.api(f"actions/organization-{kind}")
        items = reply.data.get(kind, []) if isinstance(reply.data, dict) else []
        return {str(i.get("name")) for i in items if isinstance(i, dict)}


def github_repo(remote_url: str) -> str | None:
    """``owner/name`` of a GitHub remote URL (https or ssh), or None."""
    match = _GITHUB_REMOTE.search(remote_url.strip())
    return match.group("repo") if match else None


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", url.strip()).rstrip("/").lower()


def _version(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


class SyncDoctorService(BaseService):
    """Checks a code-first repository; reads git, ``gh`` and (with a project) Keboola."""

    def __init__(
        self,
        config_store: Any,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
        gh_path: Callable[[str], str | None] = shutil.which,
    ) -> None:
        super().__init__(config_store, client_factory)
        self._runner = runner
        self._which = gh_path

    def run(
        self, directory: Path, *, alias: str | None = None, environment: str | None = None
    ) -> dict[str, Any]:
        """Run every check for the sync tree at *directory*.

        Raises:
            FileNotFoundError: No ``.keboola/manifest.json`` (``NOT_INITIALIZED``).
            ConfigError: The manifest cannot be read.
        """
        root = directory.resolve()
        try:
            manifest = load_manifest(root)
        except (ValueError, ValidationError) as exc:
            raise ConfigError(f"Cannot read .keboola/manifest.json in {root}: {exc}") from exc
        base = manifest.git_branching.default_branch or "main"
        git_root = get_git_root(root)
        workflows = _read_workflows(git_root)
        env = environment or _environment_of(workflows) or DEFAULT_ENVIRONMENT
        repo = self._repo(git_root)
        report = DoctorReport(str(root), repo, base, env)

        self._check_manifest(report, manifest, root)
        rel = self._check_git(report, git_root, root, repo)
        gh = self._check_gh(report, repo, git_root)
        push_token = False
        if gh is not None:
            push_token = self._check_secrets(report, gh, env)
            self._check_variable(report, gh, manifest)
            self._check_environment(report, gh, env)
            self._check_actions_pr(report, gh, push_token)
            self._check_protection(report, gh, base, push_token)
        self._check_workflows(report, git_root, workflows, manifest, rel, base, env)
        self._check_project(report, manifest, alias, repo, rel, root)
        return report.to_dict()

    # ---- git / gh -----------------------------------------------------------

    def _repo(self, git_root: Path | None) -> str | None:
        if git_root is None:
            return None
        try:
            result = self._runner(
                ["git", "remote", "get-url", "origin"],
                cwd=git_root,
                capture_output=True,
                text=True,
                check=False,
                timeout=GH_TIMEOUT_SECONDS,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None
        return github_repo(result.stdout) if result.returncode == 0 else None

    @staticmethod
    def _check_manifest(report: DoctorReport, manifest: Manifest, root: Path) -> None:
        if manifest.gitops:
            report.add("code_first", PASS, "The manifest has gitops: true (code-first mode).")
            return
        report.add(
            "code_first",
            FAIL,
            "The manifest does not have gitops: true, so writes go straight to Keboola.",
            f"kbagent sync init --directory {root} --adopt-existing --gitops",
        )

    @staticmethod
    def _check_git(
        report: DoctorReport, git_root: Path | None, root: Path, repo: str | None
    ) -> str | None:
        if git_root is None:
            report.add(
                "git_repository",
                FAIL,
                f"{root} is not inside a git repository.",
                f"git init {root} (or clone the repository), then push it to GitHub",
            )
            return None
        try:
            rel = _relative_directory(root, git_root)
        except ConfigError as exc:
            report.add("git_repository", FAIL, exc.message)
            return None
        if repo is None:
            report.add(
                "git_repository",
                FAIL,
                "The 'origin' remote is missing or not a GitHub repository; the workflows "
                "and pull requests need GitHub.",
                "git remote add origin https://github.com/OWNER/REPO.git",
            )
            return rel
        report.add("git_repository", PASS, f"Sync directory '{rel}' in GitHub repository {repo}.")
        return rel

    def _check_gh(
        self, report: DoctorReport, repo: str | None, git_root: Path | None
    ) -> _GitHub | None:
        if repo is None or git_root is None:
            report.add("github", SKIP, "No GitHub repository: the GitHub checks were not run.")
            return None
        if self._which("gh") is None:
            report.add(
                "github",
                SKIP,
                "gh (GitHub CLI) is not installed: secrets, variable, environment and branch "
                "protection were not checked.",
                "Install gh (https://cli.github.com), then: gh auth login",
            )
            return None
        gh = _GitHub(repo, git_root, self._runner)
        reply = gh.call("api", f"repos/{repo}", "--jq", ".full_name")
        if reply.status != "ok":
            report.add(
                "github",
                SKIP,
                f"gh cannot read {repo} ({reply.message or reply.status}): the GitHub checks "
                "were not run.",
                "gh auth login (or set GH_TOKEN)",
            )
            return None
        report.add("github", PASS, f"gh can read {repo}.")
        return gh

    # ---- GitHub settings ----------------------------------------------------

    def _check_secrets(self, report: DoctorReport, gh: _GitHub, env: str) -> bool:
        """Secrets by name only; True when KBAGENT_PUSH_TOKEN is set."""
        repo_secrets = gh.names("secret", "list")
        if repo_secrets is None:
            report.add(
                "secrets",
                WARN,
                "Cannot list the repository secrets (gh needs admin access to the repository).",
                f"gh secret list -R {gh.repo}  (as a repository admin)",
            )
            return False
        org = gh.org_names("secrets")
        env_secrets = gh.names("secret", "list", "--env", env) or set()
        available = repo_secrets | org
        missing = []
        if READONLY_TOKEN_SECRET not in available:
            missing.append(READONLY_TOKEN_SECRET)
        # The apply jobs run in the Environment, so its secret counts for KBC_TOKEN.
        if TOKEN_SECRET not in available | env_secrets:
            missing.append(TOKEN_SECRET)
        if missing:
            report.add(
                "secrets",
                FAIL,
                f"Missing secret(s): {', '.join(missing)}.",
                "; ".join(f"gh secret set {name} -R {gh.repo}" for name in missing),
            )
        else:
            report.add(
                "secrets", PASS, f"Secrets {TOKEN_SECRET} and {READONLY_TOKEN_SECRET} are set."
            )
        push_token = PUSH_TOKEN_SECRET in available | env_secrets
        if push_token:
            report.add("push_token", PASS, f"{PUSH_TOKEN_SECRET} is set (recommended).")
        else:
            report.add(
                "push_token",
                WARN,
                f"{PUSH_TOKEN_SECRET} is not set. Recommended: a GitHub App token or a "
                "fine-grained token that may push to the base branch and open pull requests; "
                "with it the state commit passes branch protection and Drift PRs get their "
                "checks without a manual approval.",
                f"gh secret set {PUSH_TOKEN_SECRET} -R {gh.repo}",
            )
        return push_token

    @staticmethod
    def _check_variable(report: DoctorReport, gh: _GitHub, manifest: Manifest) -> None:
        expected = manifest.project.api_host
        url = expected if "://" in expected else f"https://{expected}"
        reply = gh.call("variable", "list", "-R", gh.repo, "--json", "name,value")
        values = {}
        if reply.status == "ok" and isinstance(reply.data, list):
            values = {i.get("name"): i.get("value") for i in reply.data if isinstance(i, dict)}
        org = gh.org_names("variables")
        fix = f"gh variable set {STACK_URL_VARIABLE} -R {gh.repo} --body {url}"
        if reply.status != "ok":
            report.add(
                "variable", WARN, f"Cannot list the repository variables ({reply.status}).", fix
            )
        elif STACK_URL_VARIABLE in values:
            if _host(str(values[STACK_URL_VARIABLE])) != _host(expected):
                report.add(
                    "variable",
                    FAIL,
                    f"{STACK_URL_VARIABLE} is {values[STACK_URL_VARIABLE]}, but the manifest's "
                    f"stack is {url}.",
                    fix,
                )
            else:
                report.add("variable", PASS, f"{STACK_URL_VARIABLE} is {url}.")
        elif STACK_URL_VARIABLE in org:
            report.add("variable", PASS, f"{STACK_URL_VARIABLE} comes from the organization.")
        else:
            report.add("variable", FAIL, f"Missing variable {STACK_URL_VARIABLE}.", fix)

    @staticmethod
    def _check_environment(report: DoctorReport, gh: _GitHub, env: str) -> None:
        reply = gh.api(f"environments/{env}")
        create = (
            f"gh api -X PUT repos/{gh.repo}/environments/{env}, then add required reviewers in "
            f"Settings > Environments > {env}"
        )
        if reply.status == "not_found":
            report.add(
                "environment", FAIL, f"The GitHub Environment '{env}' does not exist.", create
            )
            return
        if reply.status != "ok" or not isinstance(reply.data, dict):
            report.add(
                "environment", WARN, f"Cannot read the Environment '{env}' ({reply.status})."
            )
            return
        rules = reply.data.get("protection_rules") or []
        reviewers = [
            r for r in rules if isinstance(r, dict) and r.get("type") == "required_reviewers"
        ]
        if reviewers and any(r.get("reviewers") for r in reviewers):
            report.add("environment", PASS, f"Environment '{env}' has required reviewers.")
            return
        report.add(
            "environment",
            FAIL,
            f"Environment '{env}' has no required reviewers: every apply would reach "
            "production without an approval.",
            f"Add required reviewers in Settings > Environments > {env}",
        )

    @staticmethod
    def _check_actions_pr(report: DoctorReport, gh: _GitHub, push_token: bool) -> None:
        reply = gh.api("actions/permissions/workflow")
        fix = (
            f"gh api -X PUT repos/{gh.repo}/actions/permissions/workflow "
            "-F can_approve_pull_request_reviews=true  (or set the secret "
            f"{PUSH_TOKEN_SECRET})"
        )
        allowed = isinstance(reply.data, dict) and reply.data.get(
            "can_approve_pull_request_reviews"
        )
        if allowed:
            report.add("actions_pull_requests", PASS, f"'{ACTIONS_PR_SETTING}' is on.")
        elif push_token:
            report.add(
                "actions_pull_requests",
                PASS,
                f"{PUSH_TOKEN_SECRET} is set, so the drift run opens its PRs with it.",
            )
        elif reply.status != "ok":
            report.add(
                "actions_pull_requests",
                WARN,
                f"Cannot read '{ACTIONS_PR_SETTING}' ({reply.status}).",
                fix,
            )
        else:
            report.add(
                "actions_pull_requests",
                FAIL,
                f"'{ACTIONS_PR_SETTING}' is off and {PUSH_TOKEN_SECRET} is not set: GitHub "
                "refuses the Drift PRs.",
                fix,
            )

    @staticmethod
    def _check_protection(report: DoctorReport, gh: _GitHub, base: str, push_token: bool) -> None:
        protection = gh.api(f"branches/{base}/protection")
        rules = gh.api(f"rules/branches/{base}")
        rule_types = {
            str(r.get("type"))
            for r in (rules.data if isinstance(rules.data, list) else [])
            if isinstance(r, dict)
        }
        if protection.status == "forbidden":
            report.add(
                "branch_protection",
                WARN,
                f"Cannot read the protection of '{base}' (needs admin access).",
            )
            return
        classic = protection.status == "ok" and isinstance(protection.data, dict)
        if not classic and not rule_types:
            report.add(
                "branch_protection",
                WARN,
                f"'{base}' is not protected: anyone with write access can push to it without "
                "a reviewed pull request.",
                f"Settings > Branches (or Rules): require a pull request before merging into "
                f"'{base}'",
            )
            return
        data = protection.data if classic else {}
        blocking = bool(
            (classic and (data.get("required_pull_request_reviews") or data.get("restrictions")))
            or (classic and data.get("required_status_checks"))
            or rule_types & _PUSH_BLOCKING_RULES
        )
        if not blocking:
            report.add(
                "branch_protection",
                PASS,
                f"'{base}' is protected and github-actions[bot] can push the state commit.",
            )
        elif push_token:
            report.add(
                "branch_protection",
                PASS,
                f"'{base}' is protected; the apply jobs push with {PUSH_TOKEN_SECRET} (make sure "
                "its identity may bypass the rules).",
            )
        else:
            report.add(
                "branch_protection",
                FAIL,
                f"'{base}' requires pull requests or checks, so github-actions[bot] cannot push "
                "the state commit after an apply (the next apply would create the new configs "
                "again).",
                f"gh secret set {PUSH_TOKEN_SECRET} -R {gh.repo}  (a GitHub App or fine-grained "
                "token allowed to bypass the rule)",
            )

    # ---- Keboola -------------------------------------------------------------

    def _check_project(
        self,
        report: DoctorReport,
        manifest: Manifest,
        alias: str | None,
        repo: str | None,
        rel: str | None,
        root: Path,
    ) -> None:
        """The token's project against the manifest, then the project marker."""
        project = self._config_store.get_project(alias) if alias else None
        if project is None:
            report.add(
                "project",
                SKIP,
                f"No registered project for manifest project {manifest.project.id}: the "
                "token and the project marker were not checked.",
                f"kbagent project add --alias ALIAS --url https://{_host(manifest.project.api_host)} "
                "--token-stdin",
            )
            report.add("project_marker", SKIP, "No project: the marker was not read.")
            return
        client = self._client_factory(project.stack_url, project.token)
        try:
            if self._check_token_project(report, client, manifest, alias or "", project.stack_url):
                self._check_marker(report, client, repo, rel, root, alias or "")
            else:
                report.add(
                    "project_marker", SKIP, "The project was not verified: the marker was not read."
                )
        finally:
            client.close()

    @staticmethod
    def _check_token_project(
        report: DoctorReport, client: Any, manifest: Manifest, alias: str, stack_url: str
    ) -> bool:
        """True when the token's project is the manifest's project."""
        if _host(stack_url) != _host(manifest.project.api_host):
            report.add(
                "project",
                FAIL,
                f"Project '{alias}' is on {_host(stack_url)}, the manifest on "
                f"{_host(manifest.project.api_host)}.",
                "Run the command with the --project of the manifest's project",
            )
            return False
        try:
            token = client.verify_token()
        except KeboolaApiError as exc:
            report.add(
                "project", WARN, f"Cannot verify the token of '{alias}': {exc.message}",
                f"kbagent project status --project {alias}",
            )  # fmt: skip
            return False
        if token.project_id != manifest.project.id:
            report.add(
                "project",
                FAIL,
                f"The token of '{alias}' belongs to project {token.project_id}, the manifest to "
                f"project {manifest.project.id}.",
                "Register the manifest's project and pass its --project",
            )
            return False
        report.add(
            "project", PASS, f"Project '{alias}' is the manifest's project {manifest.project.id}."
        )
        return True

    @staticmethod
    def _check_marker(
        report: DoctorReport, client: Any, repo: str | None, rel: str | None, root: Path, alias: str
    ) -> None:
        fix = f"kbagent sync init --project {alias} --directory {root} --adopt-existing --gitops"
        try:
            raw = client.get_branch_metadata_value(MARKER_KEY)
        except KeboolaApiError as exc:
            report.add("project_marker", WARN, f"Cannot read the project marker: {exc.message}")
            return
        if raw is METADATA_NOT_FOUND or not raw:
            report.add(
                "project_marker",
                WARN,
                f"The project has no code-first marker ({MARKER_KEY}): kbagent writes from "
                "outside this tree (and kbagent serve) are not refused or flagged.",
                fix,
            )
            return
        try:
            marker = json.loads(str(raw))
        except ValueError:
            marker = None
        if not isinstance(marker, dict):
            report.add("project_marker", WARN, f"{MARKER_KEY} is not a JSON object.", fix)
            return
        marked_repo = next(
            (str(marker[k]) for k in ("repo", "repo_url", "repository") if marker.get(k)), ""
        )
        marked_dir = next((str(marker[k]) for k in ("sync_dir", "directory") if marker.get(k)), "")
        problems = []
        if repo and marked_repo and (github_repo(marked_repo) or marked_repo) != repo:
            problems.append(f"names repository {marked_repo}, not {repo}")
        if rel and marked_dir and marked_dir.strip("/") != rel.strip("/"):
            problems.append(f"names sync directory '{marked_dir}', not '{rel}'")
        if problems:
            report.add("project_marker", WARN, f"The marker {'; '.join(problems)}.", fix)
        else:
            report.add(
                "project_marker",
                PASS,
                f"The project is marked code-first ({marked_repo or 'repository not named'}).",
            )

    # ---- workflows ----------------------------------------------------------

    @staticmethod
    def _check_workflows(
        report: DoctorReport,
        git_root: Path | None,
        workflows: dict[str, str | None],
        manifest: Manifest,
        rel: str | None,
        base: str,
        env: str,
    ) -> None:
        if git_root is None or rel is None:
            report.add("workflows", SKIP, "No git repository: the workflows were not checked.")
            report.add("kbagent_version", SKIP, "No workflows to read the version from.")
            return
        directory = report.directory
        missing = [t.filename for t in WORKFLOWS if workflows.get(t.name) is None]
        pinned = sorted({v for t in workflows.values() if t for v in _PINNED_VERSION.findall(t)})
        version = pinned[0] if len(pinned) == 1 else __version__
        stale = []
        for template in WORKFLOWS:
            text = workflows.get(template.name)
            if text is None:
                continue
            rendered = {
                template.render(
                    CiTemplateParams(
                        directory=rel,
                        base_branch=base,
                        kbagent_version=version,
                        environment=env,
                        project_id=str(manifest.project.id),
                        plan_comment=comment,
                    )
                )
                for comment in (True, False)
            }
            if _lf(text.encode("utf-8")).decode("utf-8") not in rendered:
                stale.append(template.path)
        pin = f" --kbagent-version {version}" if pinned else ""
        if missing:
            report.add(
                "workflows",
                FAIL,
                f"Missing workflow file(s): {', '.join(f'{WORKFLOWS_DIR}/{m}' for m in missing)}.",
                f"kbagent sync ci-init --directory {directory}{pin}",
            )
        elif stale:
            report.add(
                "workflows",
                WARN,
                f"{', '.join(stale)} differ from what 'sync ci-init' writes for kbagent {version} "
                "(edited by hand, or written by another kbagent version).",
                f"kbagent sync ci-init --directory {directory}{pin} --force  (review the diff "
                "before committing)",
            )
        else:
            report.add("workflows", PASS, f"All {len(WORKFLOWS)} workflows match 'sync ci-init'.")
        _check_pinned(report, pinned, directory)


def _check_pinned(report: DoctorReport, pinned: list[str], directory: str) -> None:
    if not pinned:
        report.add("kbagent_version", SKIP, "No workflow pins a kbagent version.")
        return
    fix = f"kbagent sync ci-init --directory {directory} --kbagent-version {__version__} --force"
    if len(pinned) > 1:
        report.add(
            "kbagent_version",
            WARN,
            f"The workflows pin different versions: {', '.join(pinned)}.",
            fix,
        )
        return
    pin, minimum = _version(pinned[0]), Version(CODE_FIRST_MIN_VERSION)
    if pin is None or pin < minimum:
        report.add(
            "kbagent_version",
            FAIL,
            f"The workflows pin kbagent {pinned[0]}; code-first mode needs "
            f"{CODE_FIRST_MIN_VERSION} or newer.",
            fix,
        )
    elif (running := _version(__version__)) is not None and pin < running:
        report.add(
            "kbagent_version",
            WARN,
            f"The workflows pin kbagent {pinned[0]}; you run {__version__}.",
            fix,
        )
    else:
        report.add("kbagent_version", PASS, f"The workflows pin kbagent {pinned[0]}.")


def _read_workflows(git_root: Path | None) -> dict[str, str | None]:
    """The text of each workflow file by template name (None = missing or unreadable)."""
    texts: dict[str, str | None] = {}
    for template in WORKFLOWS:
        path = git_root / template.path if git_root is not None else None
        try:
            texts[template.name] = (
                path.read_text(encoding="utf-8") if path is not None and path.is_file() else None
            )
        except (OSError, UnicodeDecodeError):
            texts[template.name] = None
    return texts


def _environment_of(workflows: dict[str, str | None]) -> str | None:
    """The Environment the apply workflow runs in, as written by ``sync ci-init``."""
    for template in WORKFLOWS:
        if template.filename == APPLY_FILENAME and workflows.get(template.name):
            match = _ENVIRONMENT.search(workflows[template.name] or "")
            return match.group(1) if match else None
    return None
