"""The GitHub half of ``sync doctor`` (#1065, W18): secrets, variable, Environment, protection.

Everything goes through ``gh`` and reads NAMES only, never a secret value.
A call that cannot be answered (no admin access, an old ``gh``, an API error)
makes the answer *unknown*: the check is ``warn`` with what could not be read,
never ``fail`` on a guess. Only a definite answer is ``pass`` or ``fail``.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..sync.ci_templates import (
    ACTIONS_PR_SETTING,
    PUSH_TOKEN_SECRET,
    READONLY_TOKEN_SECRET,
    STACK_URL_VARIABLE,
    TOKEN_SECRET,
)
from ..sync.ci_templates_preview import (
    PREVIEW_ENVIRONMENT,
    PREVIEW_TOKEN_SECRET,
    PREVIEW_VARIABLE,
)
from ..sync.ci_token_rights import APPLY_TOKEN_RIGHTS, READONLY_TOKEN_RIGHTS
from ..sync.manifest import Manifest

GH_TIMEOUT_SECONDS = 30
PASS, WARN, FAIL, SKIP = "pass", "warn", "fail", "skip"
# The GitHub checks: when one of them is skipped the report is not complete.
GITHUB_CHECKS = (
    "secrets",
    "push_token",
    "variable",
    "environment",
    "actions_pull_requests",
    "branch_protection",
    "required_checks",
    "preview",
)

_HTTP_STATUS = re.compile(r"HTTP (\d{3})")
# Ruleset rule types that stop a plain `git push` of github-actions[bot].
PUSH_BLOCKING_RULES = frozenset(
    {
        "pull_request",
        "required_status_checks",
        "update",
        "required_signatures",
        "merge_queue",
        "required_deployments",
        "code_scanning",
        "workflows",
    }
)
_GITHUB_REMOTE = re.compile(r"github\.com[:/](?P<repo>[^/\s]+/[^/\s]+?)(?:\.git)?/?$")
# `gh` before `--json` on `secret list` / `variable list` (gh 2.x) says so.
_OLD_GH = ("unknown flag: --json", "unknown flag --json")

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
        """``checks``, ``summary``, ``skipped_checks`` and ``ok``.

        ``ok`` is true only when nothing failed AND the GitHub checks ran: a
        report that could not look at GitHub is not a clean bill of health.
        """
        data = asdict(self)
        counts = {s: sum(1 for c in self.checks if c.status == s) for s in (PASS, WARN, FAIL, SKIP)}
        data["summary"] = {
            "total": len(self.checks),
            "passed": counts[PASS],
            "warnings": counts[WARN],
            "failed": counts[FAIL],
            "skipped": counts[SKIP],
        }
        names = {c.check for c in self.checks}
        data["skipped_checks"] = [c.check for c in self.checks if c.status == SKIP]
        github_ran = any(name in names for name in GITHUB_CHECKS)
        data["ok"] = counts[FAIL] == 0 and github_ran
        return data


@dataclass
class GhReply:
    """A ``gh`` call: ``status`` ok / not_found / forbidden / error, the parsed output."""

    status: str
    data: Any = None
    message: str = ""


@dataclass(frozen=True)
class NameList:
    """Names from a listing; ``names`` is None when it could not be read (``why`` says why).

    ``note``: set when the listing does not apply at all (organization secrets
    of a repository a user owns); ``names`` is then empty.
    """

    names: frozenset[str] | None
    why: str = ""
    note: str = ""


@dataclass(frozen=True)
class PushToken:
    """Whether each workflow can use KBAGENT_PUSH_TOKEN (None = unknown).

    The apply workflows run in the GitHub Environment, so an Environment
    secret counts for them; the drift workflow has no Environment and sees
    repository and organization secrets only.
    """

    apply: bool | None
    drift: bool | None


def _text(data: Any) -> str:
    """``gh --jq`` output as text: one value per line, nothing for an empty output."""
    if data is None:
        return ""
    return data if isinstance(data, str) else json.dumps(data)


def github_repo(remote_url: str) -> str | None:
    """``owner/name`` of a GitHub remote URL (https or ssh), or None."""
    match = _GITHUB_REMOTE.search(remote_url.strip())
    return match.group("repo") if match else None


def host(url: str) -> str:
    """A stack URL or host without scheme and trailing slash, lower case."""
    return re.sub(r"^https?://", "", url.strip()).rstrip("/").lower()


_GH_REASON = re.compile(r"gh: [^\n{]*?\(HTTP \d{3}\)")


def gh_reason(reply: GhReply) -> str:
    """gh's own ``gh: ... (HTTP n)`` line of a failed call, never the response body."""
    match = _GH_REASON.search(reply.message)
    if match:
        return match.group(0)
    lines = reply.message.split("{", 1)[0].strip().splitlines()
    return (lines[0].strip()[:120] if lines else "") or reply.status


class GitHubReader:
    """Read-only ``gh`` calls against one repository (``owner/name``)."""

    def __init__(self, repo: str, cwd: Path, runner: Runner) -> None:
        self.repo = repo
        self.cwd = cwd
        self._runner = runner
        self._user_owned: bool | None = None
        self._variables: GhReply | None = None

    def variables(self) -> GhReply:
        if self._variables is None:
            self._variables = self.call("variable", "list", "-R", self.repo, "--json", "name,value")
        return self._variables

    def user_owned(self) -> bool:
        """True when a user (not an organization) owns the repository; read once.

        GitHub answers the organization-secrets and -variables listings of
        such a repository with HTTP 422: they do not apply there.
        """
        if self._user_owned is None:
            reply = self.call("api", f"repos/{self.repo}", "--jq", ".owner.type")
            self._user_owned = reply.status == "ok" and _text(reply.data).strip() == "User"
        return self._user_owned

    def call(self, *args: str) -> GhReply:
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
            return GhReply("error", message=str(exc))
        if result.returncode != 0:
            stderr = (result.stderr or "") + (result.stdout or "")
            match = _HTTP_STATUS.search(stderr)
            code = match.group(1) if match else ""
            status = {"404": "not_found", "403": "forbidden"}.get(code, "error")
            return GhReply(status, message=stderr.strip()[:300])
        try:
            return GhReply("ok", json.loads(result.stdout or "null"))
        except ValueError:
            return GhReply("ok", result.stdout)

    def api(self, path: str) -> GhReply:
        return self.call("api", f"repos/{self.repo}/{path}")

    def names(self, *args: str) -> NameList:
        """``name`` of each item of a ``gh secret|variable list ... --json name`` listing."""
        reply = self.call(*args, "-R", self.repo, "--json", "name")
        if reply.status == "ok" and isinstance(reply.data, list):
            return NameList(
                frozenset(str(i.get("name")) for i in reply.data if isinstance(i, dict))
            )
        if any(marker in reply.message for marker in _OLD_GH):
            return NameList(None, "gh is too old for '--json' here; update gh (2.x or newer)")
        if reply.status == "forbidden":
            return NameList(None, "gh needs admin access to the repository to list them")
        return NameList(None, f"gh could not list them ({reply.message or reply.status})")

    def org_variable(self, name: str) -> GhReply:
        """The value of an organization variable shared with the repository.

        ``data`` is None when it is not shared, the value string otherwise;
        ``status`` is not ok when the listing could not be read. A repository
        a user owns has no organization variables (None).
        """
        if self.user_owned():
            return GhReply("ok", None)
        reply = self.call(
            "api", "--paginate", f"repos/{self.repo}/actions/organization-variables?per_page=100",
            "--jq", f'.variables[] | select(.name == "{name}") | "=" + (.value // "")',
        )  # fmt: skip
        if reply.status != "ok":
            return reply
        lines = [line for line in _text(reply.data).splitlines() if line.startswith("=")]
        return GhReply("ok", lines[0][1:] if lines else None)

    def org_names(self, kind: str) -> NameList:
        """Organization secrets / variables shared with the repository, every page."""
        if self.user_owned():
            return NameList(
                frozenset(),
                note=f"organization {kind} do not apply: a user, not an organization, "
                "owns the repository",
            )
        reply = self.call(
            "api", "--paginate", f"repos/{self.repo}/actions/organization-{kind}?per_page=100",
            "--jq", f".{kind}[].name",
        )  # fmt: skip
        if reply.status != "ok":
            return NameList(None, gh_reason(reply))
        text = _text(reply.data)
        return NameList(frozenset(line.strip() for line in text.splitlines() if line.strip()))


# ---- checks ------------------------------------------------------------------


def check_secrets(report: DoctorReport, gh: GitHubReader, env: str) -> PushToken:
    """Secrets by name only; returns where KBAGENT_PUSH_TOKEN can be used."""
    repo = gh.names("secret", "list")
    if repo.names is None:
        report.add(
            "secrets",
            WARN,
            f"Cannot list the repository secrets: {repo.why}.",
            f"gh secret list -R {gh.repo}  (as a repository admin, with a current gh)",
        )
        report.add("push_token", WARN, f"Unknown whether {PUSH_TOKEN_SECRET} is set ({repo.why}).")
        return PushToken(None, None)
    org = gh.org_names("secrets")
    # Kept as a NameList: an Environment listing gh cannot read is "unknown",
    # never "empty" (a token without Environment read access is common).
    env_list = gh.names("secret", "list", "--env", env)
    env_secrets = env_list.names or frozenset()
    known = repo.names | (org.names or frozenset())
    missing = [s for s in (READONLY_TOKEN_SECRET,) if s not in known]
    # The apply jobs run in the Environment, so its secret counts for KBC_TOKEN.
    missing += [s for s in (TOKEN_SECRET,) if s not in known | env_secrets]
    fix = "; ".join(f"gh secret set {name} -R {gh.repo}" for name in missing)
    # Where a missing secret may still be, because that place could not be read.
    unread = [f"organization secrets ({org.why})"] if missing and org.names is None else []
    if TOKEN_SECRET in missing and env_list.names is None:
        unread.append(f"secrets of the Environment '{env}' ({env_list.why})")
    if unread:
        report.add(
            "secrets",
            WARN,
            f"Not repository secrets: {', '.join(missing)}; unknown whether they are set, "
            f"because these could not be read: {'; '.join(unread)}.",
            fix,
        )
    elif missing:
        rights = {TOKEN_SECRET: APPLY_TOKEN_RIGHTS, READONLY_TOKEN_SECRET: READONLY_TOKEN_RIGHTS}
        needs = " ".join(f"{name} needs: {rights[name]}." for name in missing)
        report.add("secrets", FAIL, f"Missing secret(s): {', '.join(missing)}. {needs}", fix)
    else:
        report.add(
            "secrets",
            PASS,
            f"Secrets {TOKEN_SECRET} and {READONLY_TOKEN_SECRET} are set. Not checked: what their "
            f"tokens may do. {TOKEN_SECRET} needs {APPLY_TOKEN_RIGHTS}.",
        )
    return _push_token(report, gh, known, env_list, org)


def _push_token(
    report: DoctorReport,
    gh: GitHubReader,
    known: frozenset[str],
    env_list: NameList,
    org: NameList,
) -> PushToken:
    env_secrets = env_list.names or frozenset()
    fix = f"gh secret set {PUSH_TOKEN_SECRET} -R {gh.repo}"
    if PUSH_TOKEN_SECRET in known:
        report.add(
            "push_token", PASS, f"{PUSH_TOKEN_SECRET} is set for every workflow (recommended)."
        )
        return PushToken(True, True)
    unknown_org = org.names is None
    if PUSH_TOKEN_SECRET in env_secrets:
        report.add(
            "push_token",
            WARN,
            f"{PUSH_TOKEN_SECRET} is set only in the Environment: the apply workflows use it, "
            "the drift workflow (no Environment) cannot, so it opens Drift PRs with the "
            "workflow token. Set it as a repository secret too.",
            fix,
        )
        return PushToken(True, None if unknown_org else False)
    if unknown_org:
        report.add(
            "push_token",
            WARN,
            f"{PUSH_TOKEN_SECRET} is not a repository secret; organization secrets could not "
            f"be read ({org.why}).",
            fix,
        )
        return PushToken(None, None)
    if env_list.names is None:
        # The drift job (no Environment) has no copy; the apply jobs may have one.
        report.add(
            "push_token",
            WARN,
            f"{PUSH_TOKEN_SECRET} is not a repository secret; whether the apply workflows get "
            f"it from their Environment is unknown, its secrets could not be read "
            f"({env_list.why}).",
            fix,
        )
        return PushToken(None, False)
    note = f" ({org.note[0].upper()}{org.note[1:]}.)" if org.note else ""
    report.add(
        "push_token",
        WARN,
        f"{PUSH_TOKEN_SECRET} is not set.{note} Recommended: a GitHub App token or a "
        "fine-grained token that may push to the base branch and open pull requests; with it "
        "the state commit passes branch protection and Drift PRs get their checks without a "
        "manual approval.",
        fix,
    )
    return PushToken(False, False)


def check_variable(report: DoctorReport, gh: GitHubReader, manifest: Manifest) -> None:
    expected = manifest.project.api_host
    url = expected if "://" in expected else f"https://{expected}"
    fix = f"gh variable set {STACK_URL_VARIABLE} -R {gh.repo} --body {url}"
    reply = gh.variables()
    if reply.status != "ok" or not isinstance(reply.data, list):
        old = any(marker in reply.message for marker in _OLD_GH)
        why = "update gh (2.x or newer)" if old else reply.status
        report.add("variable", WARN, f"Cannot list the repository variables ({why}).", fix)
        return
    values = {i.get("name"): i.get("value") for i in reply.data if isinstance(i, dict)}
    if STACK_URL_VARIABLE in values:
        if host(str(values[STACK_URL_VARIABLE])) != host(expected):
            report.add(
                "variable",
                FAIL,
                f"{STACK_URL_VARIABLE} is {values[STACK_URL_VARIABLE]}, but the manifest's "
                f"stack is {url}.",
                fix,
            )
        else:
            report.add("variable", PASS, f"{STACK_URL_VARIABLE} is {url}.")
        return
    org = gh.org_variable(STACK_URL_VARIABLE)
    if org.status != "ok":
        report.add(
            "variable",
            WARN,
            f"{STACK_URL_VARIABLE} is not a repository variable; organization variables "
            f"could not be read ({org.status}), so the value CI uses is not verified.",
            fix,
        )
    elif org.data is None:
        report.add("variable", FAIL, f"Missing variable {STACK_URL_VARIABLE}.", fix)
    elif not org.data:
        report.add(
            "variable",
            WARN,
            f"{STACK_URL_VARIABLE} comes from the organization, but its value could not be "
            "read, so it is not verified against the manifest.",
        )
    elif host(str(org.data)) != host(expected):
        report.add(
            "variable",
            FAIL,
            f"{STACK_URL_VARIABLE} comes from the organization and is {org.data}, but the "
            f"manifest's stack is {url}. Set a repository variable to override it.",
            fix,
        )
    else:
        report.add(
            "variable", PASS, f"{STACK_URL_VARIABLE} comes from the organization and is {url}."
        )


def check_environment(report: DoctorReport, gh: GitHubReader, env: str) -> None:
    reply = gh.api(f"environments/{quote(env, safe='')}")
    create = (
        f"gh api -X PUT repos/{gh.repo}/environments/{quote(env, safe='')}, then add required "
        f"reviewers in Settings > Environments > {env}"
    )
    if reply.status == "not_found":
        report.add("environment", FAIL, f"The GitHub Environment '{env}' does not exist.", create)
        return
    if reply.status != "ok" or not isinstance(reply.data, dict):
        report.add("environment", WARN, f"Cannot read the Environment '{env}' ({reply.status}).")
        return
    rules = reply.data.get("protection_rules") or []
    reviewers = [r for r in rules if isinstance(r, dict) and r.get("type") == "required_reviewers"]
    if any(r.get("reviewers") for r in reviewers):
        report.add("environment", PASS, f"Environment '{env}' has required reviewers.")
        return
    report.add(
        "environment",
        FAIL,
        f"Environment '{env}' has no required reviewers: every apply would reach production "
        "without an approval.",
        f"Add required reviewers in Settings > Environments > {env}",
    )


def check_actions_pr(report: DoctorReport, gh: GitHubReader, push_token: bool | None) -> None:
    """*push_token*: whether the DRIFT workflow (no Environment) can use the push token."""
    reply = gh.api("actions/permissions/workflow")
    fix = (
        f"gh api -X PUT repos/{gh.repo}/actions/permissions/workflow "
        f"-F can_approve_pull_request_reviews=true  (or set the secret {PUSH_TOKEN_SECRET})"
    )
    allowed = isinstance(reply.data, dict) and reply.data.get("can_approve_pull_request_reviews")
    if allowed:
        report.add("actions_pull_requests", PASS, f"'{ACTIONS_PR_SETTING}' is on.")
    elif push_token:
        report.add(
            "actions_pull_requests",
            PASS,
            f"{PUSH_TOKEN_SECRET} is set, so the drift run opens its PRs with it.",
        )
    elif reply.status != "ok" or push_token is None:
        what = f"read '{ACTIONS_PR_SETTING}'" if reply.status != "ok" else "tell"
        report.add(
            "actions_pull_requests",
            WARN,
            f"Cannot {what} whether the drift run may open pull requests "
            f"({reply.status if reply.status != 'ok' else 'push token unknown'}).",
            fix,
        )
    else:
        report.add(
            "actions_pull_requests",
            FAIL,
            f"'{ACTIONS_PR_SETTING}' is off and {PUSH_TOKEN_SECRET} is not set: GitHub refuses "
            "the Drift PRs.",
            fix,
        )


def _classic_blocks(data: dict[str, Any]) -> bool:
    signatures = data.get("required_signatures")
    return bool(
        data.get("required_pull_request_reviews")
        or data.get("restrictions")
        or data.get("required_status_checks")
        or (isinstance(signatures, dict) and signatures.get("enabled"))
    )


def _classic_signatures(gh: GitHubReader, branch: str, data: dict[str, Any]) -> GhReply:
    """``required_signatures`` of classic protection: in the payload, else its own endpoint.

    ``data`` is True / False, or the reply is not ok when it could not be read.
    """
    if isinstance(data.get("required_signatures"), dict):
        return GhReply("ok", bool(data["required_signatures"].get("enabled")))
    reply = gh.api(f"branches/{branch}/protection/required_signatures")
    if reply.status == "not_found":
        return GhReply("ok", False)
    if reply.status == "ok" and isinstance(reply.data, dict):
        return GhReply("ok", bool(reply.data.get("enabled")))
    return reply


def check_protection(
    report: DoctorReport, gh: GitHubReader, base: str, push_token: bool | None
) -> None:
    """Classic protection AND rulesets (the rules call needs no admin access).

    *push_token*: whether the APPLY workflows (in the Environment) can use it.
    """
    branch = quote(base, safe="")
    classic = gh.api(f"branches/{branch}/protection")
    rules = gh.api(f"rules/branches/{branch}")
    from ._doctor_required import check_required, plan_refusal

    check_required(report, base, classic, rules, gh.variables())
    rule_types = (
        {str(r.get("type")) for r in rules.data if isinstance(r, dict)}
        if rules.status == "ok" and isinstance(rules.data, list)
        else set()
    )
    classic_ok = classic.status == "ok" and isinstance(classic.data, dict)
    signatures = _classic_signatures(gh, branch, classic.data) if classic_ok else GhReply("ok")
    blocking = (
        (classic_ok and _classic_blocks(classic.data))
        or signatures.data is True
        or bool(rule_types & PUSH_BLOCKING_RULES)
    )
    unread = [
        what
        for what, reply in (
            ("classic protection", classic),
            ("rulesets", rules),
            ("required signatures", signatures),
        )
        if reply.status not in ("ok", "not_found")
    ]
    bypass = (
        f"gh secret set {PUSH_TOKEN_SECRET} -R {gh.repo}  (a GitHub App or fine-grained token "
        "allowed to bypass the rules), or add github-actions as a bypass actor of the ruleset"
    )
    if blocking:
        if push_token:
            report.add(
                "branch_protection",
                PASS,
                f"'{base}' is protected; the apply jobs push with {PUSH_TOKEN_SECRET} (its "
                "identity must be allowed to bypass the rules).",
            )
        elif push_token is None:
            report.add(
                "branch_protection",
                WARN,
                f"'{base}' has rules that stop github-actions[bot] pushing the state commit, "
                f"and it is unknown whether {PUSH_TOKEN_SECRET} is set (or a bypass actor "
                "allows the push; the API does not show bypass actors).",
                bypass,
            )
        else:
            report.add(
                "branch_protection",
                FAIL,
                f"'{base}' requires pull requests, checks or signatures, so github-actions[bot] "
                "cannot push the state commit after an apply (the next apply would create the "
                "new configs again) -- unless a ruleset lists it as a bypass actor, which the "
                "API does not show.",
                bypass,
            )
        return
    if unread and plan_refusal(classic, rules):
        report.add(
            "branch_protection",
            WARN,
            "GitHub refuses branch protection on this plan (Upgrade to GitHub Pro). No state-commit bypass can be verified.",
        )
        return
    if unread:
        report.add(
            "branch_protection",
            WARN,
            f"Cannot read the {' and '.join(unread)} of '{base}' (needs admin access, or the "
            "call failed): whether github-actions[bot] can push is unknown.",
        )
        return
    if not classic_ok and not rule_types:
        report.add(
            "branch_protection",
            WARN,
            f"'{base}' is not protected: anyone with write access can push to it without a "
            "reviewed pull request.",
            f"Settings > Branches (or Rules): require a pull request before merging into '{base}'",
        )
        return
    report.add(
        "branch_protection",
        PASS,
        f"'{base}' is protected and github-actions[bot] can push the state commit.",
    )


def _environment_reviewers(gh: GitHubReader, env: str) -> GhReply:
    """``data`` True when *env* has required reviewers, False when not; not ok = unknown/absent."""
    reply = gh.api(f"environments/{quote(env, safe='')}")
    if reply.status != "ok" or not isinstance(reply.data, dict):
        return reply
    rules = reply.data.get("protection_rules") or []
    return GhReply(
        "ok",
        any(
            isinstance(r, dict) and r.get("type") == "required_reviewers" and r.get("reviewers")
            for r in rules
        ),
    )


def check_preview(report: DoctorReport, gh: GitHubReader) -> None:
    """The opt-in PR preview (#1065 W24) runs a PR's code with a WRITE token.

    Its token ``KBC_TOKEN_PREVIEW`` must be a secret of the ``kbagent-preview``
    Environment only (never a repository or organization secret, which every
    workflow could read), and that Environment must have required reviewers.
    """
    repo = gh.names("secret", "list")
    org = gh.org_names("secrets")
    shared = (repo.names or frozenset()) | (org.names or frozenset())
    env_fix = (
        f"gh api -X PUT repos/{gh.repo}/environments/{PREVIEW_ENVIRONMENT}, add required "
        f"reviewers, then: gh secret set {PREVIEW_TOKEN_SECRET} --env {PREVIEW_ENVIRONMENT} "
        f"-R {gh.repo}"
    )
    if PREVIEW_TOKEN_SECRET in shared:
        report.add(
            "preview",
            FAIL,
            f"{PREVIEW_TOKEN_SECRET} is a repository or organization secret: every workflow "
            f"can read this write token. Keep it only in the '{PREVIEW_ENVIRONMENT}' Environment.",
            f"gh secret delete {PREVIEW_TOKEN_SECRET} -R {gh.repo}; {env_fix}",
        )
        return
    variables = gh.variables()
    values = (
        {i.get("name"): i.get("value") for i in variables.data if isinstance(i, dict)}
        if variables.status == "ok" and isinstance(variables.data, list)
        else {}
    )
    if str(values.get(PREVIEW_VARIABLE) or "") != "1":
        if values.get("KBAGENT_OUTPUT_CHECK"):
            report.add(
                "preview",
                WARN,
                f"KBAGENT_OUTPUT_CHECK is set but {PREVIEW_VARIABLE} is not 1. "
                "kbagent-output-check fails on every PR because preview is skipped.",
                f"Secure the {PREVIEW_ENVIRONMENT} Environment, then run "
                f"gh variable set {PREVIEW_VARIABLE} -R {gh.repo} --body 1. "
                "Fork PRs still cannot run preview.",
            )
            return
        unknown = repo.names is None or org.names is None
        report.add(
            "preview",
            WARN if unknown else PASS,
            f"PR preview is off ({PREVIEW_VARIABLE} is not 1)"
            + (
                f"; whether {PREVIEW_TOKEN_SECRET} is a shared secret could not be read."
                if unknown
                else "."
            ),
        )
        return
    reviewers = _environment_reviewers(gh, PREVIEW_ENVIRONMENT)
    env_secrets = gh.names("secret", "list", "--env", PREVIEW_ENVIRONMENT)
    if reviewers.status == "not_found":
        report.add(
            "preview",
            FAIL,
            f"PR preview is on, but the Environment '{PREVIEW_ENVIRONMENT}' does not exist.",
            env_fix,
        )
    elif reviewers.status != "ok":
        report.add(
            "preview",
            WARN,
            f"PR preview is on; the Environment '{PREVIEW_ENVIRONMENT}' could not be read "
            f"({reviewers.status}).",
        )
    elif not reviewers.data:
        report.add(
            "preview",
            FAIL,
            f"PR preview is on, but '{PREVIEW_ENVIRONMENT}' has no required reviewers: a PR's "
            "code would run with the write token without an approval.",
            f"Add required reviewers in Settings > Environments > {PREVIEW_ENVIRONMENT}",
        )
    elif env_secrets.names is None:
        report.add(
            "preview",
            WARN,
            f"PR preview is on; the secrets of '{PREVIEW_ENVIRONMENT}' could not be listed "
            f"({env_secrets.why}).",
        )
    elif PREVIEW_TOKEN_SECRET not in env_secrets.names:
        report.add(
            "preview",
            FAIL,
            f"PR preview is on, but {PREVIEW_TOKEN_SECRET} is not a secret of "
            f"'{PREVIEW_ENVIRONMENT}'.",
            f"gh secret set {PREVIEW_TOKEN_SECRET} --env {PREVIEW_ENVIRONMENT} -R {gh.repo}",
        )
    else:
        report.add(
            "preview",
            PASS,
            f"PR preview is on; {PREVIEW_TOKEN_SECRET} is only in '{PREVIEW_ENVIRONMENT}', "
            "which has required reviewers.",
        )
