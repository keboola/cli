"""Tests for `kbagent sync ci-init` (#1065): templates, service and CLI.

The workflows are checked by parsing the rendered YAML and asserting on its
structure (triggers, permissions, concurrency, env, steps), not by matching
the text.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.permissions import OPERATION_REGISTRY
from keboola_agent_cli.services import sync_ci_service
from keboola_agent_cli.services.sync_ci_service import ci_init
from keboola_agent_cli.sync.ci_templates import (
    ALLOW_DELETE_LABEL,
    PLAN_MARKER,
    WORKFLOWS,
    CiTemplateParams,
)

runner = CliRunner()

PARAMS = CiTemplateParams(
    directory="keboola/prod",
    base_branch="develop",
    kbagent_version="1.4.0",
    environment="keboola-production",
    project_id="4321",
)


def _render(name: str, params: CiTemplateParams = PARAMS) -> dict[str, Any]:
    template = next(t for t in WORKFLOWS if t.name == name)
    return yaml.safe_load(template.render(params))


def _steps(workflow: dict[str, Any], job: str) -> list[dict[str, Any]]:
    return workflow["jobs"][job]["steps"]


def _step(workflow: dict[str, Any], job: str, name: str) -> dict[str, Any]:
    return next(s for s in _steps(workflow, job) if s.get("name") == name)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _sync_tree(path: Path, *, default_branch: str | None = None, project_id: int = 77) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "version": 2,
        "project": {"id": project_id, "apiHost": "connection.keboola.com"},
        "naming": {},
    }
    if default_branch is not None:
        manifest["gitBranching"] = {"enabled": True, "defaultBranch": default_branch}
    (path / ".keboola").mkdir(exist_ok=True)
    (path / ".keboola" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


class TestWorkflowRegistry:
    def test_file_names_are_unique_and_under_workflows(self) -> None:
        paths = [t.path for t in WORKFLOWS]
        assert len(set(paths)) == len(paths)
        assert all(p.startswith(".github/workflows/kbagent-") for p in paths)
        assert {t.filename for t in WORKFLOWS} == {"kbagent-check.yml", "kbagent-apply.yml"}

    @pytest.mark.parametrize("template", WORKFLOWS, ids=lambda t: t.name)
    def test_headless_auth_and_pinned_install(self, template: Any) -> None:
        wf = yaml.safe_load(template.render(PARAMS))
        job = next(iter(wf["jobs"].values()))
        env = job["env"]
        assert env["KBAGENT_PROJECT_FROM_ENV"] == "1"
        assert env["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN }}"
        assert env["KBC_STORAGE_API_URL"] == "${{ vars.KBC_STORAGE_API_URL }}"
        # A pinned version must not self-update on the runner.
        assert env["KBAGENT_AUTO_UPDATE"] == "false"
        assert env["SYNC_DIR"] == "keboola/prod"
        install = next(s for s in job["steps"] if s.get("name") == "Install kbagent")
        assert install["env"]["KBAGENT_VERSION"] == "1.4.0"
        uses = [s["uses"] for s in job["steps"] if "uses" in s]
        assert "actions/checkout@v5" in uses
        assert "astral-sh/setup-uv@v7" in uses
        # Every action is pinned to a major version.
        assert all("@v" in u for u in uses)
        # The token never appears in a script.
        for step in job["steps"]:
            assert "secrets." not in step.get("run", "")


class TestCheckWorkflow:
    def test_triggers_on_pull_requests_touching_the_sync_directory(self) -> None:
        wf = _render("check")
        assert set(wf["on"]) == {"pull_request"}
        paths = wf["on"]["pull_request"]["paths"]
        assert "keboola/prod/**" in paths
        assert ".github/workflows/kbagent-check.yml" in paths

    def test_permissions_and_concurrency(self) -> None:
        wf = _render("check")
        assert wf["permissions"]["contents"] == "read"
        assert wf["permissions"]["pull-requests"] == "write"
        assert wf["concurrency"]["cancel-in-progress"] is True
        assert "pull_request.number" in wf["concurrency"]["group"]

    def test_validate_fails_the_job_and_plan_and_comment_always_run(self) -> None:
        wf = _render("check")
        names = [s.get("name") for s in _steps(wf, "check")]
        assert names.index("Validate") < names.index("Plan") < names.index("Post the plan comment")
        validate = _step(wf, "check", "Validate")
        # No `if:` and no continue-on-error: a failed validation fails the job.
        assert "if" not in validate
        assert "continue-on-error" not in validate
        assert validate["run"].split()[:4] == ["kbagent", "sync", "validate", "--strict"]
        plan = _step(wf, "check", "Plan")
        assert plan["if"] == "${{ always() }}"
        args = plan["run"].split()
        assert args[:3] == ["kbagent", "sync", "plan"]
        assert args[args.index("--format") + 1] == "markdown"
        assert args[args.index("--project") + 1] == "__env__"
        comment = _step(wf, "check", "Post the plan comment")
        assert comment["if"] == "${{ always() }}"

    def test_comment_is_found_by_marker_through_gh_api(self) -> None:
        comment = _step(_render("check"), "check", "Post the plan comment")
        assert comment["env"]["MARKER"] == PLAN_MARKER
        assert comment["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert "uses" not in comment  # gh api, no third-party action
        run = comment["run"]
        assert "gh api" in run
        assert "-X PATCH" in run and "-X POST" in run

    def test_repository_root_has_no_paths_filter(self) -> None:
        params = CiTemplateParams(".", "main", "1.4.0", "keboola-production", "1")
        assert _render("check", params)["on"]["pull_request"] in (None, {})
        assert _render("apply", params)["on"]["push"] == {"branches": ["main"]}


class TestApplyWorkflow:
    def test_triggers_on_push_to_the_base_branch(self) -> None:
        wf = _render("apply")
        push = wf["on"]["push"]
        assert set(wf["on"]) == {"push"}
        assert push["branches"] == ["develop"]
        assert push["paths"] == ["keboola/prod/**"]

    def test_one_concurrency_group_per_project_never_cancelled(self) -> None:
        wf = _render("apply")
        assert wf["concurrency"] == {"group": "kbagent-apply-4321", "cancel-in-progress": False}

    def test_runs_in_the_environment_and_checks_out_the_branch_tip(self) -> None:
        wf = _render("apply")
        job = wf["jobs"]["apply"]
        assert job["environment"] == "keboola-production"
        assert wf["permissions"]["contents"] == "write"
        checkout = job["steps"][0]
        assert checkout["uses"] == "actions/checkout@v5"
        assert checkout["with"]["ref"] == "develop"

    def test_push_uses_change_description_and_force_only_with_label(self) -> None:
        wf = _render("apply")
        pr = _step(wf, "apply", "Find the merged pull request")
        assert "commits/${GITHUB_SHA}/pulls" in pr["run"]
        assert f'"{ALLOW_DELETE_LABEL}"' in pr["run"]
        push = _step(wf, "apply", "Push to Keboola")
        # Untrusted PR data reaches the script through env, not `${{ }}` in run.
        assert push["env"]["CHANGE_DESCRIPTION"] == "${{ steps.pr.outputs.description }}"
        assert push["env"]["ALLOW_DELETE"] == "${{ steps.pr.outputs.allow_delete }}"
        assert "${{" not in push["run"]
        assert "--activate-schedules" in push["run"]
        assert "--change-description" in push["run"]
        force_lines = [ln for ln in push["run"].splitlines() if "--force" in ln]
        assert force_lines and all('"$ALLOW_DELETE" = "true"' in ln for ln in force_lines)

    def test_commit_back_always_runs_after_the_push(self) -> None:
        wf = _render("apply")
        names = [s.get("name") for s in _steps(wf, "apply")]
        assert names.index("Push to Keboola") < names.index("Commit back the pushed state")
        commit = _step(wf, "apply", "Commit back the pushed state")
        assert commit["if"] == "${{ always() }}"
        assert "[skip ci]" in commit["run"]
        assert 'git push origin "HEAD:${BASE_BRANCH}"' in commit["run"]
        assert wf["jobs"]["apply"]["env"]["BASE_BRANCH"] == "develop"
        keep = _step(wf, "apply", "Keep the state that could not be pushed")
        assert keep["if"] == "${{ failure() }}"
        assert keep["uses"] == "actions/upload-artifact@v4"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TestCiInitService:
    def test_writes_both_workflows_into_the_git_root(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj", default_branch="develop", project_id=9)
        result = ci_init(tree, kbagent_version="1.4.0")
        assert result.directory == "proj"
        assert result.base_branch == "develop"
        assert Path(result.git_root) == repo.resolve()
        assert [f.status for f in result.files] == ["created", "created"]
        apply = yaml.safe_load((repo / ".github/workflows/kbagent-apply.yml").read_text())
        assert apply["on"]["push"]["branches"] == ["develop"]
        assert apply["concurrency"]["group"] == "kbagent-apply-9"
        assert result.required_settings["variable_value"] == "https://connection.keboola.com"

    def test_base_branch_defaults_to_main(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo / "proj"), kbagent_version="1.4.0")
        assert result.base_branch == "main"

    def test_sync_directory_at_the_repository_root(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo), kbagent_version="1.4.0")
        assert result.directory == "."
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        assert check["jobs"]["check"]["env"]["SYNC_DIR"] == "."

    def test_files_use_lf_line_endings(self, repo: Path) -> None:
        ci_init(_sync_tree(repo / "proj"), kbagent_version="1.4.0")
        data = (repo / ".github/workflows/kbagent-check.yml").read_bytes()
        assert b"\r\n" not in data

    def test_rerun_with_same_options_is_unchanged(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.4.0")
        again = ci_init(tree, kbagent_version="1.4.0")
        assert [f.status for f in again.files] == ["unchanged", "unchanged"]

    def test_differing_files_are_refused_and_nothing_is_written(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        workflows = repo / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "kbagent-apply.yml").write_text("# mine\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc_info:
            ci_init(tree, kbagent_version="1.4.0")
        assert exc_info.value.error_code == ErrorCode.ALREADY_EXISTS
        assert exc_info.value.details == {"files": [".github/workflows/kbagent-apply.yml"]}
        # All or nothing: the missing file was not created either.
        assert not (workflows / "kbagent-check.yml").exists()
        assert (workflows / "kbagent-apply.yml").read_text() == "# mine\n"

    def test_force_overwrites(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.4.0")
        result = ci_init(tree, kbagent_version="1.4.1", force=True)
        assert [f.status for f in result.files] == ["overwritten", "overwritten"]
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        install = next(
            s for s in check["jobs"]["check"]["steps"] if s.get("name") == "Install kbagent"
        )
        assert install["env"]["KBAGENT_VERSION"] == "1.4.1"

    def test_unwritable_target_is_a_config_error(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        # A directory where the workflow file should be: --force cannot replace it.
        (repo / ".github/workflows/kbagent-check.yml").mkdir(parents=True)
        with pytest.raises(ConfigError, match="Cannot write"):
            ci_init(tree, kbagent_version="1.4.0", force=True)

    def test_dry_run_writes_nothing_and_reports_conflicts(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.4.0")
        before = (repo / ".github/workflows/kbagent-check.yml").read_bytes()
        result = ci_init(tree, kbagent_version="1.5.0", dry_run=True)
        assert [f.status for f in result.files] == ["conflict", "conflict"]
        assert len(result.conflicts) == 2
        assert (repo / ".github/workflows/kbagent-check.yml").read_bytes() == before
        forced = ci_init(tree, kbagent_version="1.5.0", dry_run=True, force=True)
        assert [f.status for f in forced.files] == ["would_overwrite", "would_overwrite"]
        assert forced.conflicts == []

    def test_dry_run_on_a_fresh_repository(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo / "proj"), kbagent_version="1.4.0", dry_run=True)
        assert [f.status for f in result.files] == ["would_create", "would_create"]
        assert not (repo / ".github").exists()

    def test_no_git_repository_is_refused(self, tmp_path: Path) -> None:
        tree = _sync_tree(tmp_path / "plain")
        with pytest.raises(ConfigError, match="git init"):
            ci_init(tree, kbagent_version="1.4.0")

    def test_no_manifest_is_not_initialized(self, repo: Path) -> None:
        with pytest.raises(FileNotFoundError):
            ci_init(repo, kbagent_version="1.4.0")

    def test_unusable_base_branch_in_manifest(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj", default_branch="main; rm -rf /")
        with pytest.raises(ConfigError, match="defaultBranch"):
            ci_init(tree, kbagent_version="1.4.0")

    def test_unquotable_sync_directory(self, repo: Path) -> None:
        tree = _sync_tree(repo / "my proj")
        with pytest.raises(ConfigError, match="cannot quote"):
            ci_init(tree, kbagent_version="1.4.0")

    @pytest.mark.parametrize("version", ["1.4", "latest", "1.4.0; echo", "1.4.0.dev0+g1"])
    def test_bad_version_is_invalid_argument(self, repo: Path, version: str) -> None:
        with pytest.raises(KeboolaApiError) as exc_info:
            ci_init(_sync_tree(repo / "proj"), kbagent_version=version)
        assert exc_info.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert exc_info.value.details == {"option": "--kbagent-version"}

    def test_prerelease_and_post_versions_are_accepted(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        assert ci_init(tree, kbagent_version="1.5.0b1", dry_run=True).kbagent_version == "1.5.0b1"
        assert ci_init(tree, kbagent_version="1.4.0.post1", dry_run=True).files

    def test_default_version_is_the_running_one(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync_ci_service, "__version__", "2.0.1")
        result = ci_init(_sync_tree(repo / "proj"), dry_run=True)
        assert result.kbagent_version == "2.0.1"

    def test_running_dev_build_needs_an_explicit_version(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync_ci_service, "__version__", "0.0.0-dev")
        with pytest.raises(KeboolaApiError, match="--kbagent-version"):
            ci_init(_sync_tree(repo / "proj"), dry_run=True)

    @pytest.mark.parametrize("environment", ["", "prod env", "prod'x", "a" * 256])
    def test_bad_environment_is_invalid_argument(self, repo: Path, environment: str) -> None:
        with pytest.raises(KeboolaApiError) as exc_info:
            ci_init(_sync_tree(repo / "proj"), kbagent_version="1.4.0", environment=environment)
        assert exc_info.value.details == {"option": "--environment"}

    def test_custom_environment_lands_in_apply(self, repo: Path) -> None:
        ci_init(_sync_tree(repo / "proj"), kbagent_version="1.4.0", environment="prod-gate")
        apply = yaml.safe_load((repo / ".github/workflows/kbagent-apply.yml").read_text())
        assert apply["jobs"]["apply"]["environment"] == "prod-gate"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _invoke(tmp_path: Path, *args: str) -> Any:
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    return runner.invoke(app, ["--config-dir", str(config_dir), *args])


class TestCiInitCli:
    def test_permission_is_registered_like_sync_init(self) -> None:
        assert OPERATION_REGISTRY["sync.ci-init"] == OPERATION_REGISTRY["sync.init"]

    def test_json_success(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.4.0"
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert [f["status"] for f in data["files"]] == ["created", "created"]
        assert data["required_settings"]["secret"] == "KBC_TOKEN"

    def test_human_dry_run(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        result = _invoke(
            tmp_path, "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.4.0", "--dry-run"
        )
        assert result.exit_code == 0, result.output
        assert not (repo / ".github").exists()
        assert ".github/workflows/kbagent-check.yml" in result.output

    def test_existing_files_exit_1(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        _invoke(tmp_path, "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.4.0")
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.4.1"
        )
        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "ALREADY_EXISTS"
        assert len(error["details"]["files"]) == 2

    def test_bad_version_exit_2(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "x"
        )
        assert result.exit_code == 2
        assert json.loads(result.output)["error"]["code"] == "INVALID_ARGUMENT"

    def test_no_git_exit_5(self, tmp_path: Path) -> None:
        tree = _sync_tree(tmp_path / "plain")
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.4.0"
        )
        assert result.exit_code == 5
        assert json.loads(result.output)["error"]["code"] == "CONFIG_ERROR"

    def test_no_manifest_exit_1(self, tmp_path: Path, repo: Path) -> None:
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(repo), "--kbagent-version", "1.4.0"
        )
        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "NOT_INITIALIZED"
