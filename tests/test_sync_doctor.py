"""Tests for `kbagent sync doctor` (#1065, W18): the checks, their fixes, the CLI and --verify.

A real git repository (``pr_mode_repo``) with an ``origin`` on GitHub; every
``gh`` call goes through a fake runner that answers like the GitHub API (exit 1
with ``HTTP 404`` / ``HTTP 403`` on stderr for errors). ``git`` calls run for real.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import LEGACY_PR_MODE_MARKER_KEY, METADATA_NOT_FOUND
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.permissions import OPERATION_REGISTRY
from keboola_agent_cli.services.sync_ci_service import ci_init
from keboola_agent_cli.services.sync_doctor_service import (
    MARKER_KEY,
    SyncDoctorService,
    github_repo,
)
from keboola_agent_cli.sync.ci_templates import WORKFLOWS
from pr_mode_repo import PROJECT_ID, git, make_repo, register_project

runner = CliRunner()
REPO = "acme/kbc"
ORG_SECRETS = (
    f"api --paginate repos/{REPO}/actions/organization-secrets?per_page=100 --jq .secrets[].name"
)
ORG_VARIABLE = f'api --paginate repos/{REPO}/actions/organization-variables?per_page=100 --jq .variables[] | select(.name == "KBC_STORAGE_API_URL") | "=" + (.value // "")'
REVIEWERS = {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": "User"}]}]}


def _done(rc: int = 0, out: Any = "", err: str = "") -> subprocess.CompletedProcess:
    text = out if isinstance(out, str) else json.dumps(out)
    return subprocess.CompletedProcess([], rc, text, err)


def _not_found() -> subprocess.CompletedProcess:
    return _done(1, "", "gh: Not Found (HTTP 404)")


def _forbidden() -> subprocess.CompletedProcess:
    return _done(1, "", "gh: Resource not accessible by integration (HTTP 403)")


class FakeGh:
    """Answers ``gh`` calls from a table; ``git`` runs for real."""

    def __init__(self, **overrides: Any) -> None:
        self.answers: dict[str, subprocess.CompletedProcess] = {
            f"api repos/{REPO} --jq [ .default_branch ]": _done(0, ["main"]),
            f"api repos/{REPO} --jq .owner.type": _done(0, "Organization"),
            f"secret list -R {REPO} --json name": _done(0, [{"name": "KBC_TOKEN_READONLY"}]),
            f"secret list --env keboola-production -R {REPO} --json name": _done(
                0, [{"name": "KBC_TOKEN"}]
            ),
            ORG_SECRETS: _done(0, ""),
            ORG_VARIABLE: _done(0, ""),
            f"api repos/{REPO}/branches/main/protection/required_signatures": _not_found(),
            f"variable list -R {REPO} --json name,value": _done(
                0, [{"name": "KBC_STORAGE_API_URL", "value": "https://connection.keboola.com"}]
            ),
            f"api repos/{REPO}/environments/keboola-production": _done(0, REVIEWERS),
            f"api repos/{REPO}/actions/permissions/workflow": _done(
                0, {"can_approve_pull_request_reviews": True}
            ),
            f"api repos/{REPO}/branches/main/protection": _not_found(),
            f"api repos/{REPO}/rules/branches/main": _done(0, []),
        }
        self.answers.update({k.replace("__", " "): v for k, v in overrides.items()})
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] == "git":
            return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- kwargs carry check=False
        self.calls.append(args)
        key = " ".join(args[1:])
        if key not in self.answers:
            raise AssertionError(f"unexpected gh call: {key}")
        return self.answers[key]

    def set(self, key: str, value: subprocess.CompletedProcess) -> None:
        self.answers[key] = value


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = make_repo(tmp_path)
    git(repo, "remote", "set-url", "origin", f"git@github.com:{REPO}.git")
    return repo


@pytest.fixture
def store(tmp_path: Path) -> ConfigStore:
    return register_project(tmp_path / "cfg")


def _client(project_id: int = PROJECT_ID, marker: Any = METADATA_NOT_FOUND) -> MagicMock:
    client = MagicMock()
    client.verify_token.return_value = TokenVerifyResponse(
        token_id="1",
        token_description="t",
        project_id=project_id,
        project_name="P",
        owner_name="O",
    )
    # The marker as `sync init --pr-mode` writes it: one branch metadata entry.
    entries = (
        [] if marker is METADATA_NOT_FOUND else [{"id": "9", "key": MARKER_KEY, "value": marker}]
    )
    client.list_default_branch_metadata_once.return_value = entries
    return client


def _service(
    store: ConfigStore, gh: FakeGh, client: MagicMock | None = None, with_gh: bool = True
) -> SyncDoctorService:
    client = client or _client()
    return SyncDoctorService(
        store,
        client_factory=lambda url, token: client,
        runner=gh,
        gh_path=lambda name: "/usr/bin/gh" if with_gh else None,
    )


def _checks(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["check"]: c for c in report["checks"]}


def _workflows(repo: Path, version: str = "1.6.0", **kwargs: Any) -> None:
    ci_init(repo, kbagent_version=version, **kwargs)


def _marker(repo: str = f"github.com/{REPO}", directory: str = ".") -> str:
    """A marker value in the exact shape of services.pr_mode_marker (host/owner/repo)."""
    return json.dumps(
        {
            "repo": repo,
            "sync_dir": directory,
            "enabled_at": "2026-12-03T10:00:00Z",
            "enabled_by": "kbagent",
        },
        sort_keys=True,
    )


class TestHappyPath:
    def test_unprotected_repository_fails_required_checks(
        self, repo: Path, store: ConfigStore
    ) -> None:
        _workflows(repo)
        gh = FakeGh()
        report = _service(store, gh, _client(marker=_marker())).run(repo, alias="demo")
        checks = _checks(report)
        assert report["repository"] == REPO
        assert report["ok"] is False
        assert checks["required_checks"]["status"] == "fail"
        for name in (
            "pr_mode",
            "git_repository",
            "github",
            "secrets",
            "variable",
            "environment",
            "actions_pull_requests",
            "workflows",
            "project",
            "project_marker",
        ):
            assert checks[name]["status"] == "pass", (name, checks[name])
        # Recommended, not required: a warn, never a fail.
        assert checks["push_token"]["status"] == "warn"
        assert "KBAGENT_PUSH_TOKEN" in checks["push_token"]["fix"]
        assert checks["branch_protection"]["status"] == "warn"
        assert report["summary"]["failed"] == 1

    def test_secret_values_are_never_requested(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        _service(store, gh).run(repo, alias="demo")
        for call in gh.calls:
            if call[:2] == ["secret", "list"]:
                assert call[-2:] == ["--json", "name"]


class TestSecrets:
    def test_missing_secrets_fail_with_set_commands(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(0, []))
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "fail"
        assert f"gh secret set KBC_TOKEN_READONLY -R {REPO}" in checks["secrets"]["fix"]
        assert "gh secret set KBC_TOKEN -R" not in checks["secrets"]["fix"]

    def test_org_and_environment_secrets_count(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(0, []))
        gh.set(ORG_SECRETS, _done(0, "KBC_TOKEN_READONLY\nKBAGENT_PUSH_TOKEN\n"))
        gh.set(
            f"secret list --env keboola-production -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN"}]),
        )
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "pass"
        assert checks["push_token"]["status"] == "fail"

    def test_org_listing_is_paginated(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        _service(store, gh).run(repo)
        org = next(c for c in gh.calls if "organization-secrets" in " ".join(c))
        assert "--paginate" in org
        assert any("per_page=100" in part for part in org)

    def test_user_owned_repo_says_org_secrets_do_not_apply(
        self, repo: Path, store: ConfigStore
    ) -> None:
        """v5 E2E O6: GitHub answers 422 for a user repository; that is not "unreadable"."""
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .owner.type", _done(0, "User"))
        validation = _done(1, '{"message":"Validation Failed"}', "gh: Validation Failed (HTTP 422)")
        gh.set(ORG_SECRETS, validation)
        gh.set(ORG_VARIABLE, validation)
        checks = _checks(_service(store, gh).run(repo))
        message = checks["push_token"]["message"]
        assert checks["push_token"]["status"] == "warn"
        assert "Organization secrets do not apply: a user, not an organization, owns" in message
        assert "could not be read" not in message
        assert not any("organization-" in " ".join(call) for call in gh.calls)
        # The owner is read once for both organization listings.
        owner = [c for c in gh.calls if c[-1] == ".owner.type"]
        assert len(owner) == 1
        assert checks["variable"]["status"] == "pass"

    def test_a_failed_owner_read_keeps_the_organization_listing(
        self, repo: Path, store: ConfigStore
    ) -> None:
        """Review NB-4: user_owned() is False when the repo call fails (old path, safe)."""
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .owner.type", _done(1, "", "gh: Server Error (HTTP 502)"))
        gh.set(ORG_SECRETS, _forbidden())
        checks = _checks(_service(store, gh).run(repo))
        assert any("organization-secrets" in " ".join(call) for call in gh.calls)
        assert checks["push_token"]["status"] == "warn"
        assert "could not be read" in checks["push_token"]["message"]
        assert "do not apply" not in checks["push_token"]["message"]

    def test_preview_on_a_user_repo_is_known_not_unknown(
        self, repo: Path, store: ConfigStore
    ) -> None:
        """Review NB-4: no organization secrets exist, so preview-off is a plain pass."""
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .owner.type", _done(0, "User"))
        # What GitHub answers for a user repository; doctor must not even ask.
        gh.set(ORG_SECRETS, _done(1, "", "gh: Validation Failed (HTTP 422)"))
        check = _checks(_service(store, gh).run(repo))["preview"]
        assert check["status"] == "pass"
        assert "could not be read" not in check["message"]
        # A repository copy of the preview token still fails there.
        gh.set(
            f"secret list -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN"}, {"name": "KBC_TOKEN_READONLY"},
                      {"name": "KBC_TOKEN_PREVIEW"}]),
        )  # fmt: skip
        assert _checks(_service(store, gh).run(repo))["preview"]["status"] == "fail"

    def test_unreadable_org_secrets_name_the_reason_once(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(ORG_SECRETS, _done(1, '{"message":"x"}', "gh: Server Error (HTTP 500)"))
        message = _checks(_service(store, gh).run(repo))["push_token"]["message"]
        assert message.count("could not be read") == 1
        assert "(gh: Server Error (HTTP 500))" in message
        assert '{"message"' not in message

    def test_unreadable_org_secrets_are_unknown_not_missing(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(0, []))
        gh.set(ORG_SECRETS, _forbidden())
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "warn"
        assert "could not be read" in checks["secrets"]["message"]
        assert checks["push_token"]["status"] == "warn"
        # The deployment Environment is known. Only the drift token is unknown.
        gh2 = FakeGh()
        gh2.set(f"secret list -R {REPO} --json name", _done(0, []))
        gh2.set(ORG_SECRETS, _forbidden())
        gh2.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": "pull_request"}]))
        gh2.set(
            f"api repos/{REPO}/actions/permissions/workflow",
            _done(0, {"can_approve_pull_request_reviews": False}),
        )
        checks = _checks(_service(store, gh2).run(repo))
        assert checks["branch_protection"]["status"] == "fail"
        assert checks["actions_pull_requests"]["status"] == "warn"

    def test_environment_only_push_token_does_not_reach_drift(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(
            f"secret list --env keboola-production -R {REPO} --json name",
            _done(0, [{"name": "KBAGENT_PUSH_TOKEN"}]),
        )
        gh.set(
            f"api repos/{REPO}/actions/permissions/workflow",
            _done(0, {"can_approve_pull_request_reviews": False}),
        )
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": "pull_request"}]))
        checks = _checks(_service(store, gh).run(repo))
        assert checks["push_token"]["status"] == "pass"
        assert "only in the Environment" in checks["push_token"]["message"]
        # The drift job cannot use it ...
        assert checks["actions_pull_requests"]["status"] == "fail"
        # ... the apply job (in the Environment) can.
        assert checks["branch_protection"]["status"] == "pass"

    def test_readonly_secret_in_environment_only_is_not_enough(
        self, repo: Path, store: ConfigStore
    ) -> None:
        # The PR check job has no environment: its secret must be repo or org level.
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(0, [{"name": "KBC_TOKEN"}]))
        gh.set(
            f"secret list --env keboola-production -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN_READONLY"}]),
        )
        assert _checks(_service(store, gh).run(repo))["secrets"]["status"] == "fail"

    def test_unreadable_environment_secrets_are_unknown_not_missing(
        self, repo: Path, store: ConfigStore
    ) -> None:
        """Devin 4788001398: KBC_TOKEN only in an Environment gh cannot list (user repo)."""
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .owner.type", _done(0, "User"))
        gh.set(f"secret list -R {REPO} --json name", _done(0, [{"name": "KBC_TOKEN_READONLY"}]))
        gh.set(f"secret list --env keboola-production -R {REPO} --json name", _forbidden())
        checks = _checks(_service(store, gh).run(repo))
        secrets = checks["secrets"]
        assert secrets["status"] == "fail"
        assert "gh secret set KBC_TOKEN --env keboola-production" in secrets["fix"]
        assert "KBC_TOKEN" in secrets["message"] and "keboola-production" in secrets["message"]
        assert "admin access" in secrets["message"]
        # The apply side is unknown too, not "not set".
        push = checks["push_token"]
        assert push["status"] == "warn" and "Environment" in push["message"]
        assert "is not set" not in push["message"]

    def test_unreadable_environment_does_not_hide_a_missing_readonly_secret(
        self, repo: Path, store: ConfigStore
    ) -> None:
        # KBC_TOKEN_READONLY is read by the PR check (no Environment): still a failure.
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .owner.type", _done(0, "User"))
        gh.set(f"secret list -R {REPO} --json name", _done(0, [{"name": "KBC_TOKEN"}]))
        gh.set(f"secret list --env keboola-production -R {REPO} --json name", _forbidden())
        secrets = _checks(_service(store, gh).run(repo))["secrets"]
        assert secrets["status"] == "fail"
        assert "KBC_TOKEN_READONLY" in secrets["message"]

    def test_unreadable_secrets_warn_not_pass(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _forbidden())
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "warn"
        assert "admin" in checks["secrets"]["message"]
        assert checks["push_token"]["status"] == "warn"
        assert "Unknown" in checks["push_token"]["message"]

    def test_old_gh_is_named_not_admin(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(1, "", "unknown flag: --json"))
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "warn"
        assert "too old" in checks["secrets"]["message"]


class TestSettings:
    def test_variable_on_another_stack_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(
            f"variable list -R {REPO} --json name,value",
            _done(0, [{"name": "KBC_STORAGE_API_URL", "value": "https://connection.eu"}]),
        )
        check = _checks(_service(store, gh).run(repo))["variable"]
        assert check["status"] == "fail"
        assert "--body https://connection.keboola.com" in check["fix"]

    def test_org_variable_value_is_compared(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"variable list -R {REPO} --json name,value", _done(0, []))
        gh.set(ORG_VARIABLE, _done(0, "=https://connection.us-east4.gcp.keboola.com\n"))
        check = _checks(_service(store, gh).run(repo))["variable"]
        assert check["status"] == "fail"
        assert "organization" in check["message"]
        gh.set(ORG_VARIABLE, _done(0, "=https://connection.keboola.com\n"))
        assert _checks(_service(store, gh).run(repo))["variable"]["status"] == "pass"

    def test_org_variable_unreadable_value_warns(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"variable list -R {REPO} --json name,value", _done(0, []))
        gh.set(ORG_VARIABLE, _done(0, "=\n"))
        assert _checks(_service(store, gh).run(repo))["variable"]["status"] == "warn"
        gh.set(ORG_VARIABLE, _forbidden())
        assert _checks(_service(store, gh).run(repo))["variable"]["status"] == "warn"

    def test_environment_name_is_url_quoted(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/environments/prod%20gate", _done(0, REVIEWERS))
        gh.set(f"secret list --env prod gate -R {REPO} --json name", _done(0, []))
        report = _service(store, gh).run(repo, environment="prod gate")
        assert _checks(report)["environment"]["status"] == "pass"

    def test_missing_variable_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"variable list -R {REPO} --json name,value", _done(0, []))
        assert _checks(_service(store, gh).run(repo))["variable"]["status"] == "fail"

    def test_environment_missing_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/environments/keboola-production", _not_found())
        check = _checks(_service(store, gh).run(repo))["environment"]
        assert check["status"] == "fail"
        assert f"repos/{REPO}/environments/keboola-production" in check["fix"]

    def test_environment_without_reviewers_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(
            f"api repos/{REPO}/environments/keboola-production",
            _done(0, {"protection_rules": [{"type": "wait_timer", "wait_timer": 5}]}),
        )
        assert _checks(_service(store, gh).run(repo))["environment"]["status"] == "fail"

    def test_environment_option_and_workflow_environment(
        self, repo: Path, store: ConfigStore
    ) -> None:
        _workflows(repo, environment="prod-gate")
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/environments/prod-gate", _done(0, REVIEWERS))
        gh.set(f"secret list --env prod-gate -R {REPO} --json name", _done(0, []))
        report = _service(store, gh).run(repo)
        assert report["environment"] == "prod-gate"
        assert _checks(report)["environment"]["status"] == "pass"

    def test_actions_setting_off_fails_without_push_token(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(
            f"api repos/{REPO}/actions/permissions/workflow",
            _done(0, {"can_approve_pull_request_reviews": False}),
        )
        check = _checks(_service(store, gh).run(repo))["actions_pull_requests"]
        assert check["status"] == "fail"
        assert "can_approve_pull_request_reviews=true" in check["fix"]

    def test_actions_setting_off_passes_with_drift_token(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(
            f"secret list -R {REPO} --json name",
            _done(0, [{"name": n} for n in ("KBC_TOKEN_READONLY", "KBAGENT_DRIFT_TOKEN")]),
        )
        gh.set(
            f"api repos/{REPO}/actions/permissions/workflow",
            _done(0, {"can_approve_pull_request_reviews": False}),
        )
        assert _checks(_service(store, gh).run(repo))["actions_pull_requests"]["status"] == "pass"


class TestBranchProtection:
    def test_required_reviews_block_the_bot_push(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(
            f"api repos/{REPO}/branches/main/protection",
            _done(0, {"required_pull_request_reviews": {"required_approving_review_count": 1}}),
        )
        check = _checks(_service(store, gh).run(repo))["branch_protection"]
        assert check["status"] == "fail"
        assert "KBAGENT_PUSH_TOKEN" in check["fix"]

    def test_ruleset_pull_request_blocks_the_bot_push(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": "pull_request"}]))
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "fail"

    def test_protection_that_allows_pushes_passes(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(
            f"api repos/{REPO}/branches/main/protection",
            _done(0, {"allow_force_pushes": {"enabled": False}}),
        )
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": "non_fast_forward"}]))
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "pass"

    def test_unreadable_protection_warns(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/branches/main/protection", _forbidden())
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "warn"

    def test_rulesets_are_read_when_classic_is_forbidden(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/branches/main/protection", _forbidden())
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": "merge_queue"}]))
        check = _checks(_service(store, gh).run(repo))["branch_protection"]
        assert check["status"] == "fail"
        assert "bypass actor" in check["fix"]

    def test_failed_rules_call_is_unknown_not_unprotected(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(1, "", "HTTP 500"))
        check = _checks(_service(store, gh).run(repo))["branch_protection"]
        assert check["status"] == "warn"
        assert "not protected" not in check["message"]

    @pytest.mark.parametrize(
        "rule", ["required_deployments", "code_scanning", "workflows", "required_signatures"]
    )
    def test_more_push_blocking_rules(self, repo: Path, store: ConfigStore, rule: str) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/rules/branches/main", _done(0, [{"type": rule}]))
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "fail"

    def test_classic_required_signatures_endpoint(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/branches/main/protection", _done(0, {"enforce_admins": {}}))
        gh.set(
            f"api repos/{REPO}/branches/main/protection/required_signatures",
            _done(0, {"enabled": True}),
        )
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "fail"
        gh.set(f"api repos/{REPO}/branches/main/protection/required_signatures", _forbidden())
        assert _checks(_service(store, gh).run(repo))["branch_protection"]["status"] == "warn"


class TestWorkflows:
    def test_missing_files_fail_with_ci_init(self, repo: Path, store: ConfigStore) -> None:
        checks = _checks(_service(store, FakeGh()).run(repo))
        assert checks["workflows"]["status"] == "fail"
        assert checks["workflows"]["fix"].startswith("kbagent sync ci-init --directory")
        assert checks["kbagent_version"]["status"] == "skip"

    def test_hand_edited_workflow_warns(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo)
        path = repo / WORKFLOWS[0].path
        path.write_text(path.read_text() + "# edited\n")
        check = _checks(_service(store, FakeGh()).run(repo))["workflows"]
        assert check["status"] == "warn"
        assert WORKFLOWS[0].path in check["message"]
        assert "--kbagent-version 1.6.0 --force" in check["fix"]

    def test_crlf_checkout_and_no_plan_comment_still_match(
        self, repo: Path, store: ConfigStore
    ) -> None:
        _workflows(repo, plan_comment=False)
        path = repo / WORKFLOWS[0].path
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        assert _checks(_service(store, FakeGh()).run(repo))["workflows"]["status"] == "pass"

    def test_old_pinned_version_warns_while_unconfirmed(
        self, repo: Path, store: ConfigStore
    ) -> None:
        _workflows(repo)
        for template in WORKFLOWS:
            path = repo / template.path
            path.write_text(
                path.read_text().replace('KBAGENT_VERSION: "1.6.0"', 'KBAGENT_VERSION: "1.4.0"')
            )
        check = _checks(_service(store, FakeGh()).run(repo))["kbagent_version"]
        assert check["status"] == "warn"
        assert "1.6.0" in check["message"]

    def test_beta_pin_before_the_rename_is_never_suggested_again(
        self, repo: Path, store: ConfigStore
    ) -> None:
        """Review finding (#1093): a 1.5.0b2 workflow is repaired with the running version."""
        _workflows(repo)
        for template in WORKFLOWS:
            path = repo / template.path
            path.write_text(
                path.read_text()
                .replace('KBAGENT_VERSION: "1.6.0"', 'KBAGENT_VERSION: "1.5.0b2"')
                .replace("sync reconcile --pr ", "sync reconcile --from-pr ")
            )
        checks = _checks(_service(store, FakeGh()).run(repo))
        assert checks["workflows"]["status"] == "warn"
        assert "1.5.0b2" not in checks["workflows"]["fix"]
        assert checks["kbagent_version"]["status"] == "warn"
        assert "1.5.0b2" in checks["kbagent_version"]["message"]

    def test_pre_release_of_the_minimum_is_supported(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo, version="1.6.0rc1")
        check = _checks(_service(store, FakeGh()).run(repo))["kbagent_version"]
        assert "expected from" not in check["message"]

    def test_mixed_pins_name_the_unsupported_one(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo)
        path = repo / WORKFLOWS[1].path
        path.write_text(
            path.read_text().replace('KBAGENT_VERSION: "1.6.0"', 'KBAGENT_VERSION: "1.4.0"')
        )
        check = _checks(_service(store, FakeGh()).run(repo))["kbagent_version"]
        assert check["status"] == "warn"
        assert "1.4.0" in check["message"] and "expected from" in check["message"]

    def test_mixed_pins_warn(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo)
        path = repo / WORKFLOWS[1].path
        path.write_text(
            path.read_text().replace('KBAGENT_VERSION: "1.6.0"', 'KBAGENT_VERSION: "1.7.0"')
        )
        assert _checks(_service(store, FakeGh()).run(repo))["kbagent_version"]["status"] == "warn"


class TestProjectAndMarker:
    def test_token_of_another_project_fails(self, repo: Path, store: ConfigStore) -> None:
        checks = _checks(_service(store, FakeGh(), _client(project_id=999)).run(repo, alias="demo"))
        assert checks["project"]["status"] == "fail"
        assert checks["project_marker"]["status"] == "skip"

    def test_unverifiable_token_warns_and_skips_marker(
        self, repo: Path, store: ConfigStore
    ) -> None:
        client = _client()
        client.verify_token.side_effect = KeboolaApiError(
            message="Invalid token", error_code=ErrorCode.INVALID_TOKEN
        )
        checks = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))
        assert checks["project"]["status"] == "warn"
        assert checks["project_marker"]["status"] == "skip"
        client.list_default_branch_metadata_once.assert_not_called()

    def test_missing_marker_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client()
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "--adopt-existing --pr-mode" in check["fix"]
        client.list_default_branch_metadata_once.assert_called_once()

    def test_marker_of_another_repository_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker=_marker(repo="github.com/other/repo"))
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "other/repo" in check["message"]

    def test_malformed_marker_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker="not json")
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"

    def test_leftover_beta_marker_warns_with_the_fix(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker=_marker())
        client.list_default_branch_metadata_once.return_value = [
            *client.list_default_branch_metadata_once.return_value,
            {"id": "7", "key": LEGACY_PR_MODE_MARKER_KEY, "value": _marker()},
        ]
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert LEGACY_PR_MODE_MARKER_KEY in check["message"]
        assert "--adopt-existing --pr-mode" in check["fix"]

    def test_without_project_both_are_skipped(self, repo: Path, store: ConfigStore) -> None:
        checks = _checks(_service(store, FakeGh()).run(repo, alias=None))
        assert checks["project"]["status"] == "skip"
        assert checks["project_marker"]["status"] == "skip"


class TestEnvironmentDegrades:
    def test_no_gh_skips_github_checks(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        _workflows(repo)
        report = _service(store, gh, with_gh=False).run(repo)
        checks = _checks(report)
        assert report["summary"]["failed"] == 0
        assert report["ok"] is False  # GitHub was not checked
        assert "github" in report["skipped_checks"]
        assert checks["github"]["status"] == "skip"
        assert "secrets" not in checks
        assert gh.calls == []

    def test_gh_not_signed_in_skips(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq [ .default_branch ]", _done(1, "", "gh auth login"))
        checks = _checks(_service(store, gh).run(repo))
        assert checks["github"]["status"] == "skip"
        assert checks["github"]["fix"].startswith("gh auth login")

    def test_not_pr_mode_fails(self, tmp_path: Path, store: ConfigStore) -> None:
        repo = make_repo(tmp_path, pr_mode=False)
        check = _checks(_service(store, FakeGh(), with_gh=False).run(repo))["pr_mode"]
        assert check["status"] == "fail"
        assert "--pr-mode" in check["fix"]

    def test_non_github_origin_fails(self, tmp_path: Path, store: ConfigStore) -> None:
        repo = make_repo(tmp_path)  # origin is a local bare repository
        checks = _checks(_service(store, FakeGh()).run(repo))
        assert checks["git_repository"]["status"] == "fail"
        assert checks["github"]["status"] == "skip"

    def test_no_manifest_is_not_initialized(self, tmp_path: Path, store: ConfigStore) -> None:
        with pytest.raises(FileNotFoundError):
            _service(store, FakeGh()).run(tmp_path)

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("git@github.com:acme/kbc.git", "acme/kbc"),
            ("https://github.com/acme/kbc", "acme/kbc"),
            ("https://github.com/acme/kbc.git/", "acme/kbc"),
            ("https://gitlab.com/acme/kbc.git", None),
        ],
    )
    def test_github_repo(self, url: str, expected: str | None) -> None:
        assert github_repo(url) == expected


def _cli_service(gh: FakeGh, client: MagicMock | None = None) -> Any:
    def build(config_store: Any) -> SyncDoctorService:
        return _service(config_store, gh, client)

    return patch("keboola_agent_cli.cli.SyncDoctorService", side_effect=build)


class TestCli:
    def test_permission_class_is_read(self) -> None:
        assert OPERATION_REGISTRY["sync.doctor"] == "read"

    def test_json_exit_1_on_a_failed_check(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(repo)
        with _cli_service(FakeGh()):
            result = runner.invoke(
                app, ["--config-dir", str(tmp_path / "none"), "--json", "sync", "doctor"]
            )
        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)["data"]
        assert data["ok"] is False
        assert _checks(data)["workflows"]["status"] == "fail"

    def test_human_unprotected_exit_1_lists_fixes(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _workflows(repo)
        monkeypatch.chdir(repo)
        with _cli_service(FakeGh()):
            result = runner.invoke(app, ["--config-dir", str(tmp_path / "none"), "sync", "doctor"])
        assert result.exit_code == 1, result.output
        assert "FAIL required_checks" in result.output
        assert "WARN push_token" in result.output
        assert "fix: gh secret set KBAGENT_PUSH_TOKEN" in result.output
        assert "auditable by convention" in result.output

    def test_ci_init_verify_runs_the_doctor(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(repo)
        with _cli_service(FakeGh()):
            result = runner.invoke(
                app,
                [
                    "--config-dir", str(tmp_path / "none"), "--json", "sync", "ci-init",
                    "--kbagent-version", "1.6.0",
                    "--verify",
                ],
            )  # fmt: skip
        data = json.loads(result.stdout)["data"]
        assert {f["status"] for f in data["files"]} == {"created"}
        assert _checks(data["verify"])["workflows"]["status"] == "pass"
        assert result.exit_code == (1 if data["verify"]["summary"]["failed"] else 0)

    def test_ci_init_verify_failure_exits_1(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(repo)
        gh = FakeGh()
        gh.set(f"api repos/{REPO}/environments/keboola-production", _not_found())
        with _cli_service(gh):
            result = runner.invoke(
                app,
                [
                    "--config-dir", str(tmp_path / "none"), "--json", "sync", "ci-init",
                    "--kbagent-version", "1.6.0", "--verify",
                ],
            )  # fmt: skip
        assert result.exit_code == 1, result.output
        assert (repo / WORKFLOWS[0].path).is_file()  # the files are written either way

    def test_ci_init_dry_run_does_not_verify(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(repo)
        gh = FakeGh()
        with _cli_service(gh):
            result = runner.invoke(
                app,
                [
                    "--config-dir", str(tmp_path / "none"), "--json", "sync", "ci-init",
                    "--kbagent-version", "1.6.0", "--verify", "--dry-run",
                ],
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert "verify" not in json.loads(result.stdout)["data"]
        assert gh.calls == []

    def test_init_ci_needs_pr_mode(self, tmp_path: Path) -> None:
        result = runner.invoke(
            app,
            [
                "--config-dir",
                str(tmp_path / "none"),
                "--json",
                "sync",
                "init",
                "--project",
                "demo",
                "--ci",
                "-d",
                str(tmp_path),
            ],
        )
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "USAGE_ERROR"
        assert not (tmp_path / ".keboola").exists()


class TestPermissionsBeforeWrites:
    def test_ci_init_verify_denied_writes_nothing(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import typer

        def deny(_ctx: Any, operation: str) -> None:
            if operation == "sync.doctor":
                raise typer.Exit(code=6)

        monkeypatch.chdir(repo)
        monkeypatch.setattr("keboola_agent_cli.commands._sync_ci_init.check_cli_operation", deny)
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "none"), "sync", "ci-init", "--kbagent-version",
             "1.6.0", "--verify"],
        )  # fmt: skip
        assert result.exit_code == 6
        assert not (repo / WORKFLOWS[0].path).exists()

    def test_init_ci_denied_step_writes_no_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import typer

        def deny(_ctx: Any, operation: str) -> None:
            if operation == "sync.ci-init":
                raise typer.Exit(code=6)

        target = tmp_path / "new"
        target.mkdir()
        monkeypatch.setattr("keboola_agent_cli.commands.sync.check_cli_operation", deny)
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "none"), "sync", "init", "--project", "demo",
             "--pr-mode", "--ci", "-d", str(target)],
        )  # fmt: skip
        assert result.exit_code == 6
        assert not (target / ".keboola").exists()

    def test_ci_init_ignores_the_tree_project_guard(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Only another project is registered: ci-init (no --verify) needs no project.
        from keboola_agent_cli.models import ProjectConfig

        config_dir = tmp_path / "other-cfg"
        ConfigStore(config_dir=config_dir).add_project(
            "staging",
            ProjectConfig(
                stack_url="https://connection.keboola.com", token="901-s-t", project_id=7
            ),
        )
        monkeypatch.chdir(repo)
        for extra in ([], ["--dry-run"], ["--dry-run", "--verify"]):
            result = runner.invoke(
                app,
                ["--config-dir", str(config_dir), "--json", "sync", "ci-init",
                 "--kbagent-version", "1.6.0", "--force", *extra],
            )  # fmt: skip
            assert result.exit_code == 0, result.output
            codes = {w.get("code") for w in json.loads(result.stdout).get("warnings") or []}
            assert "PROJECT_OUTSIDE_TREE" not in codes


class TestPreview:
    """The opt-in PR preview (#1065 W24): Environment-only token, required reviewers."""

    ON: ClassVar[list[dict[str, str]]] = [
        {"name": "KBC_STORAGE_API_URL", "value": "https://connection.keboola.com"},
        {"name": "KBAGENT_PREVIEW", "value": "1"},
    ]

    def _on(self, gh: FakeGh) -> None:
        gh.set(f"variable list -R {REPO} --json name,value", _done(0, self.ON))

    def test_off_passes(self, repo: Path, store: ConfigStore) -> None:
        check = _checks(_service(store, FakeGh()).run(repo))["preview"]
        assert check["status"] == "pass"
        assert "off" in check["message"]

    def test_repository_secret_fails_even_when_off(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(
            f"secret list -R {REPO} --json name",
            _done(
                0, [{"name": n} for n in ("KBC_TOKEN", "KBC_TOKEN_READONLY", "KBC_TOKEN_PREVIEW")]
            ),
        )
        check = _checks(_service(store, gh).run(repo))["preview"]
        assert check["status"] == "fail"
        assert "gh secret delete KBC_TOKEN_PREVIEW" in check["fix"]

    def test_on_and_ready_passes(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        self._on(gh)
        gh.set(f"api repos/{REPO}/environments/kbagent-preview", _done(0, REVIEWERS))
        gh.set(
            f"secret list --env kbagent-preview -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN_PREVIEW"}]),
        )
        assert _checks(_service(store, gh).run(repo))["preview"]["status"] == "pass"

    def test_on_without_reviewers_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        self._on(gh)
        gh.set(f"api repos/{REPO}/environments/kbagent-preview", _done(0, {"protection_rules": []}))
        gh.set(
            f"secret list --env kbagent-preview -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN_PREVIEW"}]),
        )
        check = _checks(_service(store, gh).run(repo))["preview"]
        assert check["status"] == "fail"
        assert "required reviewers" in check["message"]

    def test_on_without_environment_or_secret_fails(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        self._on(gh)
        gh.set(f"api repos/{REPO}/environments/kbagent-preview", _not_found())
        gh.set(f"secret list --env kbagent-preview -R {REPO} --json name", _done(0, []))
        assert _checks(_service(store, gh).run(repo))["preview"]["status"] == "fail"
        gh.set(f"api repos/{REPO}/environments/kbagent-preview", _done(0, REVIEWERS))
        check = _checks(_service(store, gh).run(repo))["preview"]
        assert check["status"] == "fail"
        assert "--env kbagent-preview" in check["fix"]


class TestMarkerShape:
    """The doctor reads the marker exactly as `sync init --pr-mode` (W17) writes it."""

    def test_passing_marker_names_who_and_when(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker=_marker())
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "pass"
        assert "github.com/acme/kbc" in check["message"]
        assert "kbagent" in check["message"] and "2026-12-03T10:00:00Z" in check["message"]

    def test_other_sync_dir_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker=_marker(directory="keboola/prod"))
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "keboola/prod" in check["message"]

    @pytest.mark.parametrize(
        "value",
        [
            json.dumps({"repo": "https://github.com/acme/kbc", "sync_dir": "."}),  # not normalized
            json.dumps({"repo": "github.com/acme/kbc", "sync_dir": ".", "extra": "x"}),
            json.dumps(["github.com/acme/kbc"]),
        ],
    )
    def test_invalid_marker_fields_are_never_shown(
        self, repo: Path, store: ConfigStore, value: str
    ) -> None:
        client = _client(marker=value)
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "not a valid marker" in check["message"]
        assert "acme/kbc" not in check["message"]

    def test_unreadable_marker_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client()
        client.list_default_branch_metadata_once.side_effect = KeboolaApiError(
            message="boom", error_code=ErrorCode.API_ERROR
        )
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "boom" in check["message"]


class TestEveryWorkflow:
    @pytest.mark.parametrize("template", WORKFLOWS, ids=lambda t: t.filename)
    def test_each_workflow_ci_init_writes_is_checked(
        self, repo: Path, store: ConfigStore, template: Any
    ) -> None:
        _workflows(repo)
        (repo / template.path).unlink()
        check = _checks(_service(store, FakeGh()).run(repo))["workflows"]
        assert check["status"] == "fail"
        assert template.filename in check["message"]


class TestLastApply:
    """The record Keboola keeps of the last apply (W14, #1079)."""

    @staticmethod
    def _record(status: str, **extra: Any) -> list[dict[str, Any]]:
        value = {"directory": ".", "project_id": PROJECT_ID, "status": status, "created": []}
        value.update(extra)
        return [{"key": "KBC.kbagent.applyReceipt", "value": json.dumps(value)}]

    def _check(self, repo: Path, store: ConfigStore, entries: list[dict[str, Any]]) -> Any:
        client = _client()
        client.list_branch_metadata.return_value = entries
        return _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["last_apply"]

    def test_no_record_passes(self, repo: Path, store: ConfigStore) -> None:
        assert self._check(repo, store, [])["status"] == "pass"

    def test_started_apply_fails_with_the_recover_command(
        self, repo: Path, store: ConfigStore
    ) -> None:
        check = self._check(repo, store, self._record("started"))
        assert check["status"] == "fail"
        assert "APPLY_RECOVERY_REQUIRED" in check["message"]
        assert "kbagent sync recover --project demo" in check["fix"]

    def test_unknown_outcome_fails(self, repo: Path, store: ConfigStore) -> None:
        check = self._check(repo, store, self._record("failed", unknown_outcome=True))
        assert check["status"] == "fail"

    def test_created_config_the_tree_does_not_know_fails(
        self, repo: Path, store: ConfigStore
    ) -> None:
        entries = self._record(
            "ok", created=[{"component_id": "keboola.ex-http", "config_id": "999"}]
        )
        assert self._check(repo, store, entries)["status"] == "fail"

    def test_partial_warns_ok_passes(self, repo: Path, store: ConfigStore) -> None:
        assert self._check(repo, store, self._record("partial"))["status"] == "warn"
        assert self._check(repo, store, self._record("ok"))["status"] == "pass"

    def test_record_of_another_project_is_ignored(self, repo: Path, store: ConfigStore) -> None:
        entries = self._record("started", project_id=999)
        assert self._check(repo, store, entries)["status"] == "pass"


def test_required_checks_plan_refusal(repo: Path, store: ConfigStore) -> None:
    gh = FakeGh()
    for path in ["branches/main/protection", "rules/branches/main"]:
        gh.set(
            f"api repos/{REPO}/{path}",
            _done(1, "", "gh: Upgrade to GitHub Pro or make this repository public (HTTP 403)"),
        )
    result = _checks(_service(store, gh).run(repo))["required_checks"]
    assert result["status"] == "fail"
    assert "Upgrade to GitHub Pro" in result["message"]


def test_required_checks_combine_protections(repo: Path, store: ConfigStore) -> None:
    gh = FakeGh()
    gh.set(
        f"variable list -R {REPO} --json name,value",
        _done(0, [{"name": "KBAGENT_OUTPUT_CHECK", "value": "[]"}]),
    )
    gh.set(
        f"api repos/{REPO}/branches/main/protection",
        _done(
            0,
            {
                "required_status_checks": {"checks": [{"context": "kbagent-check"}]},
                "enforce_admins": {"enabled": True},
            },
        ),
    )
    missing = _checks(_service(store, gh).run(repo))["required_checks"]
    assert missing["status"] == "fail" and "kbagent-output-check" in missing["fix"]
    gh.set(
        f"api repos/{REPO}/rules/branches/main",
        _done(
            0,
            [
                {
                    "type": "required_status_checks",
                    "parameters": {"required_status_checks": [{"context": "kbagent-output-check"}]},
                }
            ],
        ),
    )
    result = _checks(_service(store, gh).run(repo))["required_checks"]
    assert result["status"] == "warn" and "admin" in result["message"]


@pytest.mark.parametrize("enforced,expected", [(True, "pass"), (False, "warn")])
def test_admin_enforcement_is_separate_from_state_push(
    repo: Path, store: ConfigStore, enforced: bool, expected: str
) -> None:
    gh = FakeGh()
    gh.set(
        f"api repos/{REPO}/branches/main/protection",
        _done(
            0,
            {
                "required_status_checks": {"contexts": ["kbagent-check"]},
                "enforce_admins": {"enabled": enforced},
            },
        ),
    )
    results = _checks(_service(store, gh).run(repo))
    assert results["branch_protection"]["status"] == "fail"
    assert results["required_checks"]["status"] == expected
    if not enforced:
        assert "admin merge is not blocked" in results["required_checks"]["message"]


def test_ruleset_without_classic(repo: Path, store: ConfigStore) -> None:
    gh = FakeGh()
    gh.set(
        f"api repos/{REPO}/rules/branches/main",
        _done(
            0,
            [
                {
                    "type": "required_status_checks",
                    "parameters": {"required_status_checks": [{"context": "kbagent-check"}]},
                }
            ],
        ),
    )
    check = _checks(_service(store, gh).run(repo))["required_checks"]
    assert check["status"] == "warn" and "bypass actors" in check["message"]


def test_foreign_check_context_does_not_protect_kbagent(repo: Path, store: ConfigStore) -> None:
    gh = FakeGh()
    gh.set(
        f"api repos/{REPO}/branches/main/protection",
        _done(
            0,
            {
                "required_status_checks": {"contexts": ["check"]},
                "enforce_admins": {"enabled": True},
            },
        ),
    )
    result = _checks(_service(store, gh).run(repo))["required_checks"]
    assert result["status"] == "fail" and "kbagent-check" in result["fix"]


@pytest.mark.parametrize("value", [None, "0"])
def test_output_contract_without_preview_warns(
    repo: Path, store: ConfigStore, value: str | None
) -> None:
    gh = FakeGh()
    variables = [{"name": "KBAGENT_OUTPUT_CHECK", "value": "[]"}]
    if value is not None:
        variables.append({"name": "KBAGENT_PREVIEW", "value": value})
    gh.set(f"variable list -R {REPO} --json name,value", _done(0, variables))
    preview = _checks(_service(store, gh).run(repo))["preview"]
    assert preview["status"] == "warn"
    assert "kbagent-output-check" in preview["message"] and "every PR" in preview["message"]
    assert "KBAGENT_PREVIEW" in preview["fix"]


@pytest.mark.parametrize(
    "workflow,missing",
    [
        ("check", "canCreateJobs"),
        ("drift", "canCreateJobs"),
        ("digest", "canCreateJobs"),
        ("apply", "canManageDevBranches"),
        ("apply-deletions", "canManageDevBranches"),
        ("drift-reject", "canManageBuckets"),
        ("preview", "canManageDevBranches"),
    ],
)
def test_workflow_rights(repo: Path, store: ConfigStore, workflow: str, missing: str) -> None:
    client = _client()
    rights: dict[str, Any] = {
        "owner": {"id": str(PROJECT_ID)},
        "canManageBuckets": True,
        "canManageDevBranches": True,
        "canCreateJobs": True,
        "description": "DO-NOT-PRINT",
    }
    client.get_project_info.return_value = rights
    service = _service(store, FakeGh(), client, with_gh=False)

    def run() -> dict[str, Any]:
        return service.run(repo, alias="demo", workflow=workflow)

    if workflow in {"check", "drift", "digest"}:
        rights["canManageBuckets"] = False
        rights["canManageDevBranches"] = False
    assert run()["ok"]
    rights[missing] = False
    failed = run()
    assert not failed["ok"] and missing in str(failed)
    assert "DO-NOT-PRINT" not in str(failed)
    rights[missing] = True
    rights["componentAccess"] = ["hidden"]
    assert not run()["ok"]
    rights.pop("componentAccess")
    rights["owner"] = {"id": "999999999"}
    assert not run()["ok"]


def test_workflow_rights_roles_and_denied_verification(repo: Path, store: ConfigStore) -> None:
    client = _client()
    service = _service(store, FakeGh(), client)

    def run(role: str) -> dict[str, Any]:
        return service.run(repo, alias="demo", workflow=role)

    info: dict[str, Any] = {"owner": {"id": PROJECT_ID}, "admin": {"role": "readOnly"}}
    client.get_project_info.return_value = info
    assert run("check")["ok"]
    assert not run("apply")["ok"]
    client.get_project_info.side_effect = KeboolaApiError(
        message="DO-NOT-PRINT", status_code=403, error_code=ErrorCode.ACCESS_DENIED
    )
    result = run("apply")
    assert not result["ok"] and "DO-NOT-PRINT" not in str(result)


def test_workflow_rights_protected_branch(repo: Path, store: ConfigStore) -> None:
    client = _client()
    service = _service(store, FakeGh(), client)

    def run(job: str) -> bool:
        return service.run(repo, alias="demo", workflow=job)["ok"]

    info: dict[str, Any] = {
        "owner": {"id": PROJECT_ID},
        "canManageBuckets": True,
        "canManageDevBranches": True,
    }
    client.get_project_info.return_value = info
    assert run("preview")
    info["owner"] = {"id": PROJECT_ID, "features": ["protected-default-branch"]}
    assert not run("preview")
    assert not run("apply")
    info["canManageProtectedDefaultBranch"] = True
    info["canCreateJobs"] = True
    assert run("preview")
    assert run("apply")
    info["admin"] = {"role": "developer"}
    assert run("preview")
    assert not run("apply")
    info["admin"] = {"role": "productionManager"}
    assert not run("preview")
    info["admin"] = {"role": "readOnly"}
    assert not run("apply")


@pytest.mark.parametrize("admin", [{}, {"role": "unrecognized"}, {"role": "developer"}])
def test_workflow_rights_unverifiable_member(
    repo: Path, store: ConfigStore, admin: dict[str, str]
) -> None:
    client = _client()
    client.get_project_info.return_value = {
        "admin": admin,
        "owner": {"id": PROJECT_ID},
        "canManageBuckets": True,
    }
    result = _service(store, FakeGh(), client).run(repo, alias="demo", workflow="check")
    assert not result["ok"]


def test_workflow_rights_cli(repo: Path, store: ConfigStore, tmp_path: Path) -> None:
    client = _client()
    client.get_project_info.return_value = {
        "owner": {"id": PROJECT_ID},
        "description": "DO-NOT-PRINT",
    }
    args = [
        "--config-dir",
        str(tmp_path / "cfg"),
        "--json",
        "sync",
        "doctor",
        "-p",
        "demo",
        "-d",
        str(repo),
        "--workflow",
    ]
    with _cli_service(FakeGh(), client):
        result = runner.invoke(app, [*args, "apply"])
        assert result.exit_code == 1
        assert "DO-NOT-PRINT" not in result.output
        data = json.loads(result.stdout)["data"]
        assert data["workflow"] == "apply" and not data["environment"]
        assert "canManageBuckets" in result.output
        assert runner.invoke(app, [*args, "typo"]).exit_code == 2
        assert runner.invoke(app, [*args, "apply", "--environment", "prod"]).exit_code == 2


@pytest.mark.parametrize(
    "event", [None, {"schedule": "0 6 * * 1"}, {"inputs": {}, "ref": "refs/heads/main"}]
)
def test_credential_guard_doctor(
    repo: Path, store: ConfigStore, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any] | None
) -> None:
    import hashlib

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    if event:
        source = repo.parent / "event.json"
        source.write_text(json.dumps(event))
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))

    from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

    m = load_manifest(repo)
    cfg = m.configurations[0]
    path = repo / m.branches[0].path / cfg.path / "_config.yml"
    path.write_text("parameters: {password: synthetic-hidden}")
    cfg.metadata["pull_hash"] = hashlib.sha256(path.read_bytes()).hexdigest()
    save_manifest(repo, m)
    report = _service(store, FakeGh(), _client(marker=_marker())).run(repo, alias="demo")
    item = _checks(report)["existing_plaintext_credentials"]
    assert item["status"] == "warn"
    assert "/parameters/password" in str(item)
    assert "synthetic-hidden" not in str(report)


def test_rejection_trusted_default(repo: Path, store: ConfigStore) -> None:
    gh = FakeGh()
    gh.set(f"api repos/{REPO} --jq [ .default_branch ]", _done(0, ["other"]))
    check = _checks(_service(store, gh).run(repo))["drift_reject_branch"]
    assert check["status"] == "fail"
    assert "default branch" in check["fix"] and "main" in check["fix"]


@pytest.mark.parametrize("scope", ["repo", "org", "both", "missing", "env"])
def test_deployment_secrets(repo: Path, store: ConfigStore, scope: str) -> None:
    gh = FakeGh()
    restricted = ["KBC_TOKEN", "KBAGENT_PUSH_TOKEN"]
    public = ["KBC_TOKEN_READONLY", "KBAGENT_DRIFT_TOKEN"]
    if scope in ("repo", "both"):
        public.extend(restricted)
    if scope == "org":
        gh.set(ORG_SECRETS, _done(0, "\n".join(restricted)))
    gh.set(f"secret list -R {REPO} --json name", _done(0, [{"name": n} for n in public]))
    gh.set(
        f"secret list --env keboola-production -R {REPO} --json name",
        _done(0, [{"name": n} for n in restricted] if scope in ("env", "both") else []),
    )
    gh.set(
        f"api repos/{REPO}/actions/permissions/workflow",
        _done(0, {"can_approve_pull_request_reviews": False}),
    )
    checks = _checks(_service(store, gh).run(repo))
    assert checks["secrets"]["status"] == ("pass" if scope == "env" else "fail")
    assert checks["push_token"]["status"] == {"env": "pass", "missing": "warn"}.get(scope, "fail")
    assert checks["actions_pull_requests"]["status"] == "pass"
    assert "dedicated bot" in checks["actions_pull_requests"]["message"]
    if scope != "env":
        for name, check in zip(restricted, ["secrets", "push_token"], strict=True):
            assert f"gh secret set {name} --env keboola-production" in checks[check]["fix"]
    assert "every repository writer" in checks["secrets"]["message"]
    assert "production data" in checks["secrets"]["message"]
