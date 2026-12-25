"""``kbagent sync ci-init``: write the PR-mode GitHub Actions workflows (#1065).

Filesystem-local: reads the sync manifest, finds the git repository that holds
the sync directory, renders the workflows of :mod:`sync.ci_templates` and
writes them to ``<git root>/.github/workflows/``. No API call, no token.

Rules:

- The sync directory must have a manifest (else ``FileNotFoundError``, which
  the command reports as ``NOT_INITIALIZED``) and sit inside a git working
  tree (else ``ConfigError``).
- Every value that lands in the YAML or the shell scripts is checked against a
  strict pattern first; a bad option value is ``INVALID_ARGUMENT``, a bad
  manifest value ``ConfigError``.
- All or nothing: a file that exists with other content is refused
  (``ALREADY_EXISTS``, every such file in ``details.files``) unless ``force``;
  then nothing is written. A file with the same content is ``unchanged``, so
  a re-run with the same options succeeds and writes nothing.
- Each file is written to a temporary file and moved into place, with LF line
  endings on every OS. An existing file is compared with CRLF read as LF.
- The runner (``--runs-on``), the GitHub Environment (``--environment``) and the
  place of the plan (``--plan-comment``) are the ones the existing workflows use
  unless the option is given; when one cannot be told, the option is required.
- Workflows of another sync directory of the repository are never overwritten
  (``ALREADY_EXISTS`` naming that directory, also under ``force`` / ``dry_run``):
  that directory would silently lose its apply and drift runs.
- ``.github``, ``.github/workflows`` or a workflow file that is a symbolic
  link is refused (``ConfigError``), also under ``dry_run``.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version
from pydantic import ValidationError

from .. import __version__
from ..errors import ConfigError, ErrorCode, KeboolaApiError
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
    ACTIONS_PR_SETTING,
    DEFAULT_RUNNER,
    DELETIONS_WORKFLOW_NAME,
    DRIFT_TOKEN_SECRET,
    PUSH_TOKEN_SECRET,
    READONLY_TOKEN_SECRET,
    STACK_URL_VARIABLE,
    TOKEN_SECRET,
    WORKFLOWS,
    WORKFLOWS_DIR,
    CiTemplateParams,
    is_environment_name,
    is_runner_label,
)
from ..sync.ci_templates_digest import SLACK_SECRET
from ..sync.ci_templates_preview import (
    PREVIEW_ENVIRONMENT,
    PREVIEW_LABEL,
    PREVIEW_TOKEN_SECRET,
    PREVIEW_VARIABLE,
)
from ..sync.git_utils import get_git_root
from ..sync.manifest import load_manifest

DEFAULT_ENVIRONMENT = "keboola-production"

# A released kbagent version (PEP 440 final, pre-release or post-release).
# A local or dev build ("1.4.0.dev0+g1234") has no release asset to install.
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+((a|b|rc)\d+|\.post\d+)?$")
# The first kbagent that runs what the templates call after the PR-mode rename
# (#1065): `sync reconcile --pr`. 1.5.0b1 / 1.5.0b2 had the beta names, so a
# pin below this one writes workflows that fail in CI. The beta number is a
# guess until the release PR that ships PR mode confirms it.
PR_MODE_TEMPLATES_MIN_VERSION = "1.5.0b3"


def supports_pr_mode_templates(version: str) -> bool:
    """Whether kbagent *version* runs the workflows ``sync ci-init`` writes now."""
    try:
        return Version(version) >= Version(PR_MODE_TEMPLATES_MIN_VERSION)
    except InvalidVersion:
        return False


# A git branch name without characters that YAML or a shell would read.
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")
# The sync directory relative to the git root (as the cicd-migration generator).
_DIRECTORY_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._/-]*$")


@dataclass
class CiInitFile:
    """One workflow file and what ci-init did (or would do) with it.

    ``status``: ``created`` / ``overwritten`` / ``unchanged``; under
    ``dry_run`` ``would_create`` / ``would_overwrite`` / ``unchanged``, and
    ``conflict`` for a file that differs when ``force`` is not given (the real
    run refuses it).
    """

    workflow: str
    path: str
    status: str


@dataclass
class CiInitResult:
    """The result of ``sync ci-init``.

    ``*_source``: ``option`` (given), ``workflows`` (kept from the existing files)
    or ``default``.
    """

    git_root: str
    directory: str
    base_branch: str
    kbagent_version: str
    environment: str
    environment_source: str
    dry_run: bool
    plan_comment: bool
    plan_comment_source: str
    runs_on: list[str]
    runs_on_source: str
    files: list[CiInitFile] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    required_settings: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _invalid(message: str, option: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=message, error_code=ErrorCode.INVALID_ARGUMENT, details={"option": option}
    )


def _check_options(kbagent_version: str | None, environment: str | None) -> str:
    """Return the version to pin; raise INVALID_ARGUMENT for a bad option value."""
    version = kbagent_version or __version__
    if not _VERSION_RE.match(version):
        if kbagent_version is None:
            raise _invalid(
                f"The running kbagent version {version!r} is not a released version; "
                "pass --kbagent-version with the version the workflows should install.",
                "--kbagent-version",
            )
        raise _invalid(
            f"--kbagent-version {version!r} is not a kbagent release version "
            "(for example 1.5.0 or 1.5.0b3).",
            "--kbagent-version",
        )
    if kbagent_version is not None and not supports_pr_mode_templates(version):
        raise _invalid(
            f"--kbagent-version {version} is older than {PR_MODE_TEMPLATES_MIN_VERSION}, the "
            "first kbagent that runs the commands these workflows call (sync reconcile --pr). "
            f"Pin {PR_MODE_TEMPLATES_MIN_VERSION} or later, or leave the option out to pin "
            "the running version.",
            "--kbagent-version",
        )
    if environment is not None and not is_environment_name(environment):
        raise _invalid(
            f"--environment {environment!r} is not a valid GitHub Environment name "
            "(letters, digits, '.', '_' and '-').",
            "--environment",
        )
    return version


def check_runs_on(labels: Sequence[str]) -> tuple[str, ...]:
    """The ``--runs-on`` labels, each checked; raise INVALID_ARGUMENT for a bad one."""
    for label in labels:
        if not is_runner_label(label):
            raise _invalid(
                f"--runs-on {label!r} is not a runner label (letters, digits, '.', '_' and '-'; "
                "repeat --runs-on for several labels).",
                "--runs-on",
            )
    return tuple(dict.fromkeys(labels))


def _refuse_unknown(existing: ExistingSettings, given: dict[str, object]) -> None:
    """Refuse when an existing setting cannot be kept and its option is not given."""
    missing = {opt: why for opt, why in existing.problems.items() if given.get(opt) is None}
    if not missing:
        return
    shown = {PLAN_COMMENT: f"{PLAN_COMMENT} or --no-plan-comment"}
    raise KeboolaApiError(
        message="Cannot keep what the existing workflows use. "
        + " ".join(f"{why}: pass {shown.get(opt, opt)}." for opt, why in missing.items()),
        error_code=ErrorCode.INVALID_ARGUMENT,
        details={"options": list(missing)},
    )


def _choose[T](given: T | None, kept: T | None, default: T) -> tuple[T, str]:
    """The value of a setting and where it comes from (``CiInitResult.*_source``)."""
    if given is not None:
        return given, "option"
    if kept is not None:
        return kept, "workflows"
    return default, "default"


def _read_existing(git_root: Path) -> dict[str, str]:
    """The text of each workflow file that exists, by its path in the repository."""
    texts: dict[str, str] = {}
    for template in WORKFLOWS:
        target = git_root / template.path
        if not target.is_file():
            continue
        try:
            texts[template.path] = target.read_bytes().decode("utf-8-sig", errors="replace")
        except OSError as exc:
            raise ConfigError(f"Cannot read {target}: {exc}") from exc
    return texts


def _refuse_other_directory(existing: dict[str, str], git_root: Path, rel: str) -> None:
    """Refuse to take over the workflows of another sync directory of the repository."""
    owners = other_sync_directories(existing, git_root, rel)
    if not owners:
        return
    names = ", ".join(f"'{name}'" for name in owners)
    files = [path for paths in owners.values() for path in paths]
    raise KeboolaApiError(
        message=(
            f"The kbagent workflows of this repository belong to the sync directory {names}, "
            f"not to '{rel}'. A repository holds the workflows of one sync directory; "
            "overwriting them would stop applying and watching that project. Use a separate "
            f"repository for '{rel}', or delete those workflow files first if {names} must not "
            "use them any more."
        ),
        error_code=ErrorCode.ALREADY_EXISTS,
        details={"files": files, "directories": list(owners)},
    )


def _stack_url(api_host: str) -> str:
    """The manifest's ``apiHost`` as a URL (kbc writes a bare host)."""
    return api_host if "://" in api_host else f"https://{api_host}"


def _relative_directory(root: Path, git_root: Path) -> str:
    try:
        rel = root.relative_to(git_root).as_posix()
    except ValueError as exc:
        raise ConfigError(
            f"The sync directory {root} is not inside the git repository {git_root}."
        ) from exc
    rel = "." if rel in ("", ".") else rel
    if rel != "." and (".." in rel.split("/") or not _DIRECTORY_RE.match(rel)):
        raise ConfigError(
            f"The sync directory {rel!r} has characters the workflows cannot quote; "
            "use letters, digits, '.', '_', '-' and '/'."
        )
    return rel


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _lf(data: bytes) -> bytes:
    """Line endings normalised to LF: a checkout with autocrlf is not a change."""
    return data.replace(b"\r\n", b"\n")


def _refuse_symlinks(git_root: Path) -> None:
    """Refuse when ``.github``, ``.github/workflows`` or a target is a symbolic link.

    A link could point the write outside the repository, or at a file the
    repository does not own; ``os.replace`` would also replace the link itself.
    """
    paths = [git_root / ".github", git_root / WORKFLOWS_DIR]
    paths += [git_root / t.path for t in WORKFLOWS]
    links = [p for p in paths if p.is_symlink()]
    if links:
        names = ", ".join(p.relative_to(git_root).as_posix() for p in links)
        raise ConfigError(
            f"{names} is a symbolic link; sync ci-init writes only real files and folders. "
            "Replace the link with a folder or file, then run it again."
        )


def ci_init(
    directory: Path,
    *,
    kbagent_version: str | None = None,
    environment: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    plan_comment: bool | None = None,
    runs_on: Sequence[str] | None = None,
) -> CiInitResult:
    """Write (or with ``dry_run`` only plan) the PR-mode workflows.

    Raises:
        FileNotFoundError: The directory has no ``.keboola/manifest.json``.
        ConfigError: No git repository, a manifest value the workflows
            cannot carry, or a workflow file that cannot be read or written.
        KeboolaApiError: ``INVALID_ARGUMENT`` for a bad option value,
            ``ALREADY_EXISTS`` for files that differ and no ``force``, or files
            of another sync directory.
    """
    version = _check_options(kbagent_version, environment)
    labels = check_runs_on(runs_on) if runs_on else None
    root = directory.resolve()
    try:
        manifest = load_manifest(root)
    except (ValueError, ValidationError) as exc:
        raise ConfigError(f"Cannot read .keboola/manifest.json in {root}: {exc}") from exc

    git_root = get_git_root(root)
    if git_root is None:
        raise ConfigError(
            f"{root} is not inside a git repository. The workflows go into the "
            "repository's .github/workflows/; run `git init` (or clone the repository) first."
        )
    rel = _relative_directory(root, git_root)

    base_branch = manifest.git_branching.default_branch or "main"
    if not _BRANCH_RE.match(base_branch):
        raise ConfigError(
            f"gitBranching.defaultBranch {base_branch!r} in the manifest is not a branch "
            "name the workflows can use."
        )

    _refuse_symlinks(git_root)
    existing = _read_existing(git_root)
    _refuse_other_directory(existing, git_root, rel)
    settings = existing_settings(existing)
    _refuse_unknown(
        settings, {RUNS_ON: labels, ENVIRONMENT: environment, PLAN_COMMENT: plan_comment}
    )
    runner, runner_source = _choose(labels, settings.runs_on, (DEFAULT_RUNNER,))
    env, env_source = _choose(environment, settings.environment, DEFAULT_ENVIRONMENT)
    comment, comment_source = _choose(plan_comment, settings.plan_comment, True)
    same_runner = set(settings.runs_on or ()) == set(runner)

    params = CiTemplateParams(
        directory=rel,
        base_branch=base_branch,
        kbagent_version=version,
        environment=env,
        project_id=str(manifest.project.id),
        plan_comment=comment,
        runs_on=runner,
    )

    planned: list[tuple[CiInitFile, Path, str]] = []
    conflicts: list[str] = []
    for template in WORKFLOWS:
        target = git_root / template.path
        text = template.render(params)
        if target.exists():
            try:
                same = target.is_file() and same_workflow(
                    _lf(target.read_bytes()).decode("utf-8", errors="replace"),
                    text,
                    same_runner=same_runner,
                )
            except OSError as exc:
                raise ConfigError(f"Cannot read {target}: {exc}") from exc
            if same:
                status = "unchanged"
            else:
                conflicts.append(template.path)
                if not force:
                    status = "conflict"
                else:
                    status = "would_overwrite" if dry_run else "overwritten"
        else:
            status = "would_create" if dry_run else "created"
        planned.append((CiInitFile(template.name, template.path, status), target, text))

    if conflicts and not force and not dry_run:
        raise KeboolaApiError(
            message=(
                f"{', '.join(conflicts)} already exist with other content. "
                "Pass --force to overwrite them, or --dry-run to see what would be written."
            ),
            error_code=ErrorCode.ALREADY_EXISTS,
            details={"files": conflicts},
        )

    if not dry_run:
        for entry, target, text in planned:
            if entry.status == "unchanged":
                continue
            try:
                _write_atomic(target, text)
            except OSError as exc:
                raise ConfigError(f"Cannot write {target}: {exc}") from exc

    return CiInitResult(
        git_root=str(git_root),
        directory=rel,
        base_branch=base_branch,
        kbagent_version=version,
        environment=env,
        environment_source=env_source,
        dry_run=dry_run,
        plan_comment=comment,
        plan_comment_source=comment_source,
        runs_on=list(runner),
        runs_on_source=runner_source,
        files=[entry for entry, _, _ in planned],
        conflicts=conflicts if not force else [],
        required_settings={
            "secret": TOKEN_SECRET,
            "readonly_secret": READONLY_TOKEN_SECRET,
            "optional_push_secret": PUSH_TOKEN_SECRET,
            "optional_drift_secret": DRIFT_TOKEN_SECRET,
            "readonly_exposure": "Every repository writer can access KBC_TOKEN_READONLY and read production data.",
            "variable": STACK_URL_VARIABLE,
            "variable_value": _stack_url(manifest.project.api_host),
            "environment": env,
            "deletions_workflow": DELETIONS_WORKFLOW_NAME,
            "actions_pr_setting": ACTIONS_PR_SETTING,
            "optional_slack_secret": SLACK_SECRET,
            # Opt-in PR preview (#1065 W24): off until the variable is "1"; REQUIRED then:
            # the environment with required reviewers and the token as its secret only.
            "preview_variable": PREVIEW_VARIABLE,
            "preview_secret": PREVIEW_TOKEN_SECRET,
            "preview_environment": PREVIEW_ENVIRONMENT,
            "preview_label": PREVIEW_LABEL,
        },
    )
