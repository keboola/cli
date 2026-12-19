"""``kbagent sync doctor``: is this repository ready for PR mode? (#1065, W18).

Read-only. Checks, each PASS / WARN / FAIL / SKIP with the exact command
that fixes it:

- the manifest is in PR mode (``prMode: true``) and the tree is in a git
  repository whose ``origin`` is on GitHub;
- through ``gh`` (names only, never a value): the secrets ``KBC_TOKEN`` and
  ``KBC_TOKEN_READONLY`` (repository, organization or, for ``KBC_TOKEN``, the
  Environment), the recommended ``KBAGENT_PUSH_TOKEN``, the variable
  ``KBC_STORAGE_API_URL`` (and that it names the manifest's stack), the
  Environment with required reviewers, the setting "Allow GitHub Actions to
  create and approve pull requests" (or the push token), branch protection of
  the base branch and whether ``github-actions[bot]`` can push the state commit;
- the workflow files: present, and equal to what ``sync ci-init`` writes for
  the version they pin; that version supports PR mode;
- with a registered project: the token's project is the manifest's project,
  and the project marker (branch metadata ``KBC.kbagent.prMode`` on the
  default branch) names this repository and sync directory. A missing marker
  is a warning: the marker is optional (guard rail, not security).

A check that cannot be run (no ``gh``, no access, no project) is SKIP or WARN,
never a crash. Nothing is written, in GitHub or in Keboola.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version
from pydantic import ValidationError

from .. import __version__
from ..constants import LEGACY_PR_MODE_MARKER_KEY, PR_MODE_MARKER_KEY
from ..errors import ConfigError, KeboolaApiError
from ..sync.ci_existing import (
    ENVIRONMENT,
    PLAN_COMMENT,
    RUNS_ON,
    ExistingSettings,
    existing_settings,
    other_sync_directories,
    same_workflow,
)
from ..sync.ci_templates import (
    APPLY_FILENAME,
    DEFAULT_RUNNER,
    WORKFLOWS,
    WORKFLOWS_DIR,
    CiTemplateParams,
)
from ..sync.git_utils import get_git_root
from ..sync.manifest import Manifest, load_manifest
from . import _sync_credentials as credentials
from ._doctor_github import (
    FAIL,
    GH_TIMEOUT_SECONDS,
    PASS,
    SKIP,
    WARN,
    DoctorReport,
    GitHubReader,
    Runner,
    check_actions_pr,
    check_environment,
    check_preview,
    check_protection,
    check_secrets,
    check_variable,
    github_repo,
    host,
)
from .base import BaseService, ClientFactory
from .pr_mode_marker import lookup_marker, marker_for_tree
from .sync_ci_service import (
    DEFAULT_ENVIRONMENT,
    _lf,
    _relative_directory,
    supports_pr_mode_templates,
)

# The first kbagent release with the PR-mode commands the workflows run
# (sync validate / plan / drift / reconcile, push --activate-schedules).
# vNEXT: UNCONFIRMED until the release PR that ships PR mode sets it to
# the real version (CONTRIBUTING.md "Releasing a new version"). While it is a
# guess, a pin below it is only a warning, never a failure.
PR_MODE_MIN_VERSION = "1.5.0"
# The branch metadata key of the project marker (#1065, D5).
MARKER_KEY = PR_MODE_MARKER_KEY

_PINNED_VERSION = re.compile(r'KBAGENT_VERSION: "([^"]+)"')
_ENVIRONMENT = re.compile(r"^\s*environment: '([^']+)'", re.MULTILINE)


def _version(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


class SyncDoctorService(BaseService):
    """Checks a PR-mode repository; reads git, ``gh`` and (with a project) Keboola."""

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
        self,
        directory: Path,
        *,
        alias: str | None = None,
        environment: str | None = None,
        workflow: str | None = None,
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
        if workflow is not None:
            return self._workflow(root, manifest, alias, workflow)
        git_root = get_git_root(root)
        workflows = _read_workflows(git_root)
        texts = {t.path: text for t in WORKFLOWS if (text := workflows.get(t.name)) is not None}
        settings = existing_settings(texts)
        if environment:
            settings.problems.pop(ENVIRONMENT, None)
        env = (
            environment or settings.environment or _environment_of(workflows) or DEFAULT_ENVIRONMENT
        )
        repo = self._repo(git_root)
        report = DoctorReport(str(root), repo, base, env)

        self._check_manifest(report, manifest, root)
        if paths := credentials.existing(root, manifest):
            report.add(
                "existing_plaintext_credentials",
                WARN,
                "Existing plaintext credentials: " + ", ".join(paths),
            )
        rel = self._check_git(report, git_root, root, repo)
        gh = self._check_gh(report, repo, git_root)
        if gh is not None:
            push_token = check_secrets(report, gh, env)
            check_variable(report, gh, manifest)
            check_environment(report, gh, env)
            check_actions_pr(report, gh, push_token.drift)
            check_protection(report, gh, base, push_token.apply)
            check_preview(report, gh)
        self._check_workflows(
            report, git_root, workflows, texts, settings, manifest, rel, base, env
        )
        self._check_project(report, manifest, alias, repo, rel, root)
        return report.to_dict()

    # ---- git / gh -----------------------------------------------------------

    def _workflow(
        self, root: Path, manifest: Manifest, alias: str | None, workflow: str
    ) -> dict[str, Any]:
        from ._workflow_rights import READ, WRITE, check_rights

        if workflow not in READ | WRITE:
            raise ConfigError("Choose --workflow from " + ", ".join(sorted(READ | WRITE)))
        report = DoctorReport(str(root), None, manifest.git_branching.default_branch or "main", "")
        project = self._config_store.get_project(alias) if alias else None
        if project is None or host(project.stack_url) != host(manifest.project.api_host):
            report.add("workflow_rights", FAIL, "Supply --project for the manifest stack.")
        else:
            client = self._client_factory(project.stack_url, project.token)
            try:
                info = client.get_project_info()
                check_rights(report, workflow, info, manifest.project.id)
            except (KeboolaApiError, OSError, ValueError):
                report.add(
                    "workflow_rights",
                    FAIL,
                    "Storage verification failed. Check credential validity and connectivity.",
                )
            finally:
                client.close()
        result = report.to_dict()
        result["ok"] = result["summary"]["failed"] == 0
        result["environment"] = None
        result["workflow"] = workflow
        return result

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
        if manifest.pr_mode:
            report.add("pr_mode", PASS, "The manifest has prMode: true (PR mode).")
            return
        report.add(
            "pr_mode",
            FAIL,
            "The manifest does not have prMode: true, so writes go straight to Keboola.",
            f"kbagent sync init --directory {root} --adopt-existing --pr-mode",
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
    ) -> GitHubReader | None:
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
        gh = GitHubReader(repo, git_root, self._runner)
        reply = gh.call("api", f"repos/{repo}", "--jq", "[ .default_branch ]")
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
        # pull_request_target runs the trusted workflow from the default
        # branch. A base-only deployment policy must admit that same ref.
        if reply.data != [report.base_branch]:
            report.add(
                "drift_reject_branch",
                FAIL,
                "Cannot verify the sync base as the GitHub default branch for drift rejection.",
                f"Align the sync base ({report.base_branch}) with the repository default branch, "
                "regenerate workflows on that branch and keep production restricted to it.",
            )
        return gh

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
                f"kbagent project add --alias ALIAS --url https://{host(manifest.project.api_host)} "
                "--token-stdin",
            )
            report.add("project_marker", SKIP, "No project: the marker was not read.")
            return
        client = self._client_factory(project.stack_url, project.token)
        try:
            if self._check_token_project(report, client, manifest, alias or "", project.stack_url):
                self._check_marker(report, client, root, alias or "")
                _check_last_apply(report, client, manifest, root, alias or "")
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
        if host(stack_url) != host(manifest.project.api_host):
            report.add(
                "project",
                FAIL,
                f"Project '{alias}' is on {host(stack_url)}, the manifest on "
                f"{host(manifest.project.api_host)}.",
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
    def _check_marker(report: DoctorReport, client: Any, root: Path, alias: str) -> None:
        """The project marker as ``sync init --pr-mode`` writes it (``services.pr_mode_marker``).

        A marker whose value is not exactly the expected shape is invalid: none of
        its fields is shown or compared. The expected place is the normalized
        ``host/owner/repo`` of ``origin`` and the sync directory of this tree.
        """
        fix = f"kbagent sync init --project {alias} --directory {root} --adopt-existing --pr-mode"
        lookup = lookup_marker(client)
        if not lookup.known:
            report.add("project_marker", WARN, f"Cannot read the project marker: {lookup.error}")
            return
        if lookup.legacy_present:
            report.add(
                "project_marker",
                WARN,
                f"The project still has the 1.5.0 beta marker {LEGACY_PR_MODE_MARKER_KEY}, which "
                f"kbagent no longer reads (the marker is {MARKER_KEY} now). Run sync init again: "
                "it writes the new marker and deletes the old one.",
                fix,
            )
            return
        marker = lookup.marker
        if marker is None:
            report.add(
                "project_marker",
                WARN,
                f"The project has no PR-mode marker ({MARKER_KEY}): kbagent writes from "
                "outside this tree (and kbagent serve) are not refused or flagged.",
                fix,
            )
            return
        if not marker.valid:
            report.add(
                "project_marker",
                WARN,
                f"The project's {MARKER_KEY} value is not a valid marker; kbagent still treats "
                "the project as PR mode. Write it again.",
                fix,
            )
            return
        try:
            expected = marker_for_tree(root)
        except KeboolaApiError as exc:
            report.add(
                "project_marker",
                WARN,
                f"The project is marked PR mode ({marker.where()}), but this tree's git "
                f"place could not be read ({exc.message}).",
            )
            return
        if (marker.repo.lower(), marker.sync_dir) != (expected.repo.lower(), expected.sync_dir):
            report.add(
                "project_marker",
                WARN,
                f"The marker names {marker.where()}, this tree is {expected.where()}: the "
                "project's PR-mode tree is elsewhere, or the marker is stale.",
                fix,
            )
            return
        by = f" by {marker.enabled_by}" if marker.enabled_by else ""
        at = f" at {marker.enabled_at}" if marker.enabled_at else ""
        report.add(
            "project_marker", PASS, f"The project is marked PR mode ({marker.where()}){by}{at}."
        )

    # ---- workflows ----------------------------------------------------------

    @staticmethod
    def _check_workflows(
        report: DoctorReport,
        git_root: Path | None,
        workflows: dict[str, str | None],
        texts: dict[str, str],
        settings: ExistingSettings,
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
        others = other_sync_directories(texts, git_root, rel)
        if others:
            names = ", ".join(f"'{name}'" for name in others)
            report.add(
                "workflows",
                FAIL,
                f"The workflows of this repository belong to the sync directory {names}; nothing "
                f"checks or applies '{rel}'. A repository holds the workflows of one sync "
                "directory: use a separate repository for this one.",
            )
            report.add("kbagent_version", SKIP, "The workflows belong to another sync directory.")
            return
        runner = settings.runs_on or (DEFAULT_RUNNER,)
        kept = _kept_options(settings, env)
        missing = [t.filename for t in WORKFLOWS if workflows.get(t.name) is None]
        pinned = sorted({v for t in workflows.values() if t for v in _PINNED_VERSION.findall(t)})
        version = pinned[0] if len(pinned) == 1 else __version__
        stale = []
        for template in WORKFLOWS:
            text = workflows.get(template.name)
            if text is None:
                continue
            rendered = [
                template.render(
                    CiTemplateParams(
                        directory=rel,
                        base_branch=base,
                        kbagent_version=version,
                        environment=env,
                        project_id=str(manifest.project.id),
                        plan_comment=comment,
                        runs_on=runner,
                    )
                )
                for comment in (True, False)
            ]
            found = _lf(text.encode("utf-8")).decode("utf-8")
            if not any(
                same_workflow(found, wanted, same_runner=settings.runs_on is not None)
                for wanted in rendered
            ):
                stale.append(template.path)
        # A pin older than the renamed commands (a 1.5.0 beta) is never repeated:
        # the repair pins the running version instead (#1065).
        pin = (
            f" --kbagent-version {version}"
            if pinned and supports_pr_mode_templates(version)
            else ""
        )
        if missing:
            report.add(
                "workflows",
                FAIL,
                f"Missing workflow file(s): {', '.join(f'{WORKFLOWS_DIR}/{m}' for m in missing)}.",
                f"kbagent sync ci-init --directory {directory}{pin}{kept}",
            )
        elif settings.problems:
            report.add(
                "workflows",
                WARN,
                f"'sync ci-init' cannot tell what to keep: {'; '.join(settings.problems.values())}.",
                f"kbagent sync ci-init --directory {directory}{pin}{kept} --force  (put your "
                "values for LABEL and NAME, and --plan-comment if plans may be public to every "
                "reader; review the diff before committing)",
            )
        elif stale:
            report.add(
                "workflows",
                WARN,
                f"{', '.join(stale)} differ from what 'sync ci-init' writes for kbagent {version} "
                "(edited by hand, or written by another kbagent version).",
                f"kbagent sync ci-init --directory {directory}{pin}{kept} --force  (review the diff "
                "before committing)",
            )
        else:
            report.add(
                "workflows",
                PASS,
                f"All {len(WORKFLOWS)} workflows match 'sync ci-init' (runner: "
                f"{', '.join(runner)}).",
            )
        _check_pinned(report, pinned, directory, kept)


def _kept_options(settings: ExistingSettings, environment: str) -> str:
    """What a repair command must repeat: the runner, the Environment, the place of the plan.

    A placeholder (or, for the plan, the choice that publishes nothing) where the
    existing workflows do not say; nothing for a default.
    """
    options = ""
    if RUNS_ON in settings.problems:
        options += f" {RUNS_ON} LABEL"
    elif settings.runs_on not in (None, (DEFAULT_RUNNER,)):
        options += "".join(f" {RUNS_ON} {label}" for label in settings.runs_on or ())
    if ENVIRONMENT in settings.problems:
        options += f" {ENVIRONMENT} NAME"
    elif environment != DEFAULT_ENVIRONMENT:
        options += f" {ENVIRONMENT} {environment}"
    if PLAN_COMMENT in settings.problems or settings.plan_comment is False:
        options += " --no-plan-comment"
    return options


def _check_last_apply(
    report: DoctorReport, client: Any, manifest: Manifest, root: Path, alias: str
) -> None:
    """The record Keboola keeps of this tree's last apply (W14): will the next apply run?"""
    from . import _sync_apply_record as record_ops

    try:
        record = record_ops.read_record(
            client, record_ops.sync_directory(root), manifest.project.id
        )
    except KeboolaApiError as exc:
        report.add("last_apply", WARN, f"Cannot read the record of the last apply: {exc.message}")
        return
    if record is None:
        report.add("last_apply", PASS, "No apply of this tree is recorded yet.")
        return
    need = record_ops.recovery_need(record, manifest, None)
    status = record.get("status")
    if need is not None:
        fix = record_ops.RECOVER_COMMAND.replace("ALIAS", alias or "ALIAS").replace(
            "DIR", str(root)
        )
        report.add(
            "last_apply",
            FAIL,
            f"The next apply will refuse (APPLY_RECOVERY_REQUIRED): {need.reason}.",
            f"{fix}  (on the base branch, up to date; then merge what it writes)",
        )
    elif status in ("partial", "failed"):
        warning = record_ops.last_apply_warning(status, record)
        report.add("last_apply", WARN, warning.message, warning.fix)
    else:
        report.add("last_apply", PASS, f"The last apply ended '{status}'.")


def _supported(pin: str) -> bool:
    """A pin at or above PR_MODE_MIN_VERSION; a pre-release of it counts, but not a
    beta before the PR-mode rename (1.5.0b1 / 1.5.0b2, #1065)."""
    version = _version(pin)
    return (
        version is not None
        and Version(version.base_version) >= Version(PR_MODE_MIN_VERSION)
        and supports_pr_mode_templates(pin)
    )


def _check_pinned(report: DoctorReport, pinned: list[str], directory: str, kept: str = "") -> None:
    """Every pin against the minimum first; mixed pins only when all are supported."""
    if not pinned:
        report.add("kbagent_version", SKIP, "No workflow pins a kbagent version.")
        return
    fix = (
        f"kbagent sync ci-init --directory {directory} --kbagent-version {__version__}{kept} "
        "--force"
    )
    old = [pin for pin in pinned if not _supported(pin)]
    if old:
        report.add(
            "kbagent_version",
            WARN,
            f"The workflows pin kbagent {', '.join(old)}; PR mode is expected from "
            f"{PR_MODE_MIN_VERSION} (the first release with it; unconfirmed until it ships)"
            + (
                f". They also pin {', '.join(p for p in pinned if p not in old)}."
                if len(old) < len(pinned)
                else "."
            ),
            fix,
        )
    elif len(pinned) > 1:
        report.add(
            "kbagent_version",
            WARN,
            f"The workflows pin different versions: {', '.join(pinned)}.",
            fix,
        )
    elif (running := _version(__version__)) is not None and (
        (pin := _version(pinned[0])) is not None and pin < running
    ):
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
