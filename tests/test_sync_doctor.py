"""Tests for `kbagent sync doctor` (#1065, W18): the checks, their fixes, the CLI and --verify.

A real git repository (``code_first_repo``) with an ``origin`` on GitHub; every
``gh`` call goes through a fake runner that answers like the GitHub API (exit 1
with ``HTTP 404`` / ``HTTP 403`` on stderr for errors). ``git`` calls run for real.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from code_first_repo import PROJECT_ID, git, make_repo, register_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import METADATA_NOT_FOUND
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

runner = CliRunner()
REPO = "acme/kbc"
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
            f"api repos/{REPO} --jq .full_name": _done(0, REPO),
            f"secret list -R {REPO} --json name": _done(
                0, [{"name": "KBC_TOKEN"}, {"name": "KBC_TOKEN_READONLY"}]
            ),
            f"secret list --env keboola-production -R {REPO} --json name": _done(0, []),
            f"api repos/{REPO}/actions/organization-secrets": _done(0, {"secrets": []}),
            f"api repos/{REPO}/actions/organization-variables": _done(0, {"variables": []}),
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
    client.get_branch_metadata_value.return_value = marker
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


def _workflows(repo: Path, version: str = "1.5.0", **kwargs: Any) -> None:
    ci_init(repo, kbagent_version=version, **kwargs)


def _marker(repo: str = f"https://github.com/{REPO}", directory: str = ".") -> str:
    return json.dumps({"repo": repo, "sync_dir": directory, "enabled_by": "x"})


class TestHappyPath:
    def test_ready_repository_passes(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo)
        gh = FakeGh()
        report = _service(store, gh, _client(marker=_marker())).run(repo, alias="demo")
        checks = _checks(report)
        assert report["repository"] == REPO
        assert report["ok"] is True
        for name in (
            "code_first",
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
        assert report["summary"]["failed"] == 0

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
        assert f"gh secret set KBC_TOKEN -R {REPO}" in checks["secrets"]["fix"]

    def test_org_and_environment_secrets_count(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _done(0, []))
        gh.set(
            f"api repos/{REPO}/actions/organization-secrets",
            _done(0, {"secrets": [{"name": "KBC_TOKEN_READONLY"}]}),
        )
        gh.set(
            f"secret list --env keboola-production -R {REPO} --json name",
            _done(0, [{"name": "KBC_TOKEN"}, {"name": "KBAGENT_PUSH_TOKEN"}]),
        )
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "pass"
        assert checks["push_token"]["status"] == "pass"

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

    def test_unreadable_secrets_warn_not_pass(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"secret list -R {REPO} --json name", _forbidden())
        checks = _checks(_service(store, gh).run(repo))
        assert checks["secrets"]["status"] == "warn"
        assert "push_token" not in checks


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

    def test_actions_setting_off_passes_with_push_token(
        self, repo: Path, store: ConfigStore
    ) -> None:
        gh = FakeGh()
        gh.set(
            f"secret list -R {REPO} --json name",
            _done(
                0, [{"name": n} for n in ("KBC_TOKEN", "KBC_TOKEN_READONLY", "KBAGENT_PUSH_TOKEN")]
            ),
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
        assert "--kbagent-version 1.5.0 --force" in check["fix"]

    def test_crlf_checkout_and_no_plan_comment_still_match(
        self, repo: Path, store: ConfigStore
    ) -> None:
        _workflows(repo, plan_comment=False)
        path = repo / WORKFLOWS[0].path
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        assert _checks(_service(store, FakeGh()).run(repo))["workflows"]["status"] == "pass"

    def test_old_pinned_version_fails(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo, version="1.4.0")
        check = _checks(_service(store, FakeGh()).run(repo))["kbagent_version"]
        assert check["status"] == "fail"
        assert "1.5.0" in check["message"]

    def test_mixed_pins_warn(self, repo: Path, store: ConfigStore) -> None:
        _workflows(repo)
        path = repo / WORKFLOWS[1].path
        path.write_text(
            path.read_text().replace('KBAGENT_VERSION: "1.5.0"', 'KBAGENT_VERSION: "1.6.0"')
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
        client.get_branch_metadata_value.assert_not_called()

    def test_missing_marker_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client()
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "--adopt-existing --gitops" in check["fix"]
        client.get_branch_metadata_value.assert_called_once_with(MARKER_KEY)

    def test_marker_of_another_repository_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker=_marker(repo="https://github.com/other/repo"))
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"
        assert "other/repo" in check["message"]

    def test_malformed_marker_warns(self, repo: Path, store: ConfigStore) -> None:
        client = _client(marker="not json")
        check = _checks(_service(store, FakeGh(), client).run(repo, alias="demo"))["project_marker"]
        assert check["status"] == "warn"

    def test_without_project_both_are_skipped(self, repo: Path, store: ConfigStore) -> None:
        checks = _checks(_service(store, FakeGh()).run(repo, alias=None))
        assert checks["project"]["status"] == "skip"
        assert checks["project_marker"]["status"] == "skip"


class TestEnvironmentDegrades:
    def test_no_gh_skips_github_checks(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        checks = _checks(_service(store, gh, with_gh=False).run(repo))
        assert checks["github"]["status"] == "skip"
        assert "secrets" not in checks
        assert gh.calls == []

    def test_gh_not_signed_in_skips(self, repo: Path, store: ConfigStore) -> None:
        gh = FakeGh()
        gh.set(f"api repos/{REPO} --jq .full_name", _done(1, "", "gh auth login"))
        checks = _checks(_service(store, gh).run(repo))
        assert checks["github"]["status"] == "skip"
        assert checks["github"]["fix"].startswith("gh auth login")

    def test_not_code_first_fails(self, tmp_path: Path, store: ConfigStore) -> None:
        repo = make_repo(tmp_path, gitops=False)
        check = _checks(_service(store, FakeGh(), with_gh=False).run(repo))["code_first"]
        assert check["status"] == "fail"
        assert "--gitops" in check["fix"]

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

    def test_human_exit_0_lists_fixes(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _workflows(repo)
        monkeypatch.chdir(repo)
        with _cli_service(FakeGh()):
            result = runner.invoke(app, ["--config-dir", str(tmp_path / "none"), "sync", "doctor"])
        assert result.exit_code == 0, result.output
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
                    "--kbagent-version", "1.5.0",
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
                    "--kbagent-version", "1.5.0", "--verify",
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
                    "--kbagent-version", "1.5.0", "--verify", "--dry-run",
                ],
            )  # fmt: skip
        assert result.exit_code == 0, result.output
        assert "verify" not in json.loads(result.stdout)["data"]
        assert gh.calls == []

    def test_init_ci_needs_gitops(self, tmp_path: Path) -> None:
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
