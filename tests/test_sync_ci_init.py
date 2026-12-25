"""Tests for `kbagent sync ci-init` (#1065): templates, service and CLI.

The workflows are checked by parsing the rendered YAML and asserting on its
structure (triggers, permissions, concurrency, env, steps), not by matching
the whole text.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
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
    PLAN_MARKER,
    RECEIPT_SUMMARY_JQ,
    TRUNCATE_PLAN_PY,
    UNREGISTERED_SUMMARY_JQ,
    WORKFLOWS,
    CiTemplateParams,
)

runner = CliRunner()

PARAMS = CiTemplateParams(
    directory="keboola/prod",
    base_branch="develop",
    kbagent_version="1.5.0",
    environment="keboola-production",
    project_id="4321",
)
N = len(WORKFLOWS)

_SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"
_SHA_PIN = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _render(name: str, params: CiTemplateParams = PARAMS) -> dict[str, Any]:
    template = next(t for t in WORKFLOWS if t.name == name)
    return yaml.safe_load(template.render(params))


def _job(workflow: dict[str, Any]) -> dict[str, Any]:
    return next(iter(workflow["jobs"].values()))


def _steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """Every step of the workflow, job after job (the check has a check and a publish job)."""
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _step(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in _steps(workflow) if s.get("name") == name)


def _names(workflow: dict[str, Any]) -> list[str]:
    return [s.get("name", "") for s in _steps(workflow)]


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
        assert {t.filename for t in WORKFLOWS} == {
            "kbagent-check.yml",
            "kbagent-apply.yml",
            "kbagent-apply-deletions.yml",
            "kbagent-drift.yml",
            "kbagent-drift-reject.yml",
            "kbagent-digest.yml",
            "kbagent-preview.yml",
            "kbagent-preview-cleanup.yml",
        }

    @pytest.mark.parametrize("plan_comment", [True, False])
    @pytest.mark.parametrize("template", WORKFLOWS, ids=lambda t: t.name)
    def test_pinned_install_and_actions(self, template: Any, plan_comment: bool) -> None:
        params = dataclasses.replace(PARAMS, plan_comment=plan_comment)
        job = _job(yaml.safe_load(template.render(params)))
        # A pinned version must not self-update on the runner.
        assert job["env"]["KBAGENT_AUTO_UPDATE"] == "false"
        assert job["env"]["SYNC_DIR"] == "keboola/prod"
        install = next(s for s in job["steps"] if s.get("name") == "Install kbagent")
        assert install["env"]["KBAGENT_VERSION"] == "1.5.0"
        uses = [s["uses"] for s in job["steps"] if "uses" in s]
        # The cleanup of a closed PR needs no tree (its merge ref may be gone).
        if template.name != "preview-cleanup":
            assert "actions/checkout@v5" in uses
        assert any(u.startswith("astral-sh/setup-uv@") for u in uses)
        # No lock file to key a cache on: a cache would only warn on every run.
        setup_uv = next(s for s in job["steps"] if s.get("name") == "Install uv")
        assert setup_uv["with"]["enable-cache"] is False
        for action in uses:
            if action.startswith("actions/"):
                assert re.search(r"@v\d+$", action), action
            else:
                # Third-party actions run next to the token: full commit SHA only.
                assert _SHA_PIN.match(action), action
        # No secret is ever referenced from a script.
        for step in job["steps"]:
            assert "secrets." not in step.get("run", "")


class TestCheckWorkflow:
    def test_triggers_on_pull_requests_touching_the_sync_directory(self) -> None:
        wf = _render("check")
        assert set(wf["on"]) == {"pull_request"}
        assert wf["on"]["pull_request"] in (None, {})
        assert "check" in wf["jobs"]

    def test_the_check_reads_the_base_branch(self) -> None:
        # The plan's "Changes who must review" needs origin/<base>; a shallow
        # checkout has none, so the line never reached the PR (#1065 b5 E2).
        checkout = _render("check")["jobs"]["check"]["steps"][0]
        assert checkout["with"]["fetch-depth"] == 0

    def test_permissions_and_concurrency(self) -> None:
        wf = _render("check")
        # Read-only by default; only the publish job (comment, labels) may write.
        assert wf["permissions"] == {"contents": "read"}
        # Read-only: W15 only adds pull-requests: read (the open Drift PRs).
        assert wf["jobs"]["check"]["permissions"] == {"contents": "read", "pull-requests": "read"}
        assert wf["jobs"]["publish"]["permissions"] == {
            "contents": "read",
            "issues": "write",
            "pull-requests": "write",
        }
        assert wf["jobs"]["publish"]["needs"] == "check"
        assert wf["concurrency"]["cancel-in-progress"] is True
        assert "pull_request.number" in wf["concurrency"]["group"]

    def test_no_token_at_job_level(self) -> None:
        env = _job(_render("check"))["env"]
        assert "KBC_TOKEN" not in env
        # Without KBC_TOKEN this flag would break every kbagent call of the job.
        assert "KBAGENT_PROJECT_FROM_ENV" not in env

    @pytest.mark.parametrize("plan_comment", [True, False])
    def test_only_validate_plan_and_labels_get_the_read_only_token(
        self, plan_comment: bool
    ) -> None:
        wf = _render("check", dataclasses.replace(PARAMS, plan_comment=plan_comment))
        with_token = [s["name"] for s in _steps(wf) if "KBC_TOKEN" in s.get("env", {})]
        # The label step reads the plan file: the job that writes has no Keboola token.
        assert with_token == ["Validate", "Plan"]
        for name in with_token:
            step = _step(wf, name)
            assert step["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_READONLY }}"
            assert step["env"]["KBAGENT_PROJECT_FROM_ENV"] == "1"
            assert step["env"]["KBC_STORAGE_API_URL"] == "${{ vars.KBC_STORAGE_API_URL }}"
            assert _SAME_REPO in step["if"]
        # No write token anywhere in the check workflow.
        secrets = set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(wf)))
        assert secrets == {"KBC_TOKEN_READONLY"}

    def test_validate_checks_changed_configs(self) -> None:
        validate = _step(_render("check"), "Validate")
        args = validate["run"].splitlines()[-1].split()
        assert args[:3] == ["kbagent", "sync", "validate"]
        assert "--changed" in args
        # A schema violation is a warning without --strict; the PR check must not
        # fail on schemas (owner decision 3). Secrets, flows, schedules still fail it.
        assert "--strict" not in args
        assert args[args.index("--project") + 1] == "__env__"
        # No `if: !cancelled()` and no continue-on-error: a failure fails the job.
        assert "!cancelled()" not in validate["if"]
        assert "continue-on-error" not in validate

    def test_fork_runs_offline_validation_only(self) -> None:
        wf = _render("check")
        fork = _step(wf, "Validate offline (fork)")
        assert (
            fork["if"]
            == "${{ github.event.pull_request.head.repo.full_name != github.repository }}"
        )
        assert "env" not in fork
        args = fork["run"].split()
        assert args[:3] == ["kbagent", "sync", "validate"]
        assert {"--changed", "--offline"} <= set(args)
        assert "--project" not in args
        # Everything after validation is same-repository only: the rest of the
        # check job by step, the whole publish job by its job condition.
        check_names = [s.get("name", "") for s in wf["jobs"]["check"]["steps"]]
        for name in check_names[check_names.index("Plan") :]:
            assert _SAME_REPO in _step(wf, name)["if"], name
        assert _SAME_REPO in wf["jobs"]["publish"]["if"]

    def test_plan_and_publish_run_unless_cancelled(self) -> None:
        wf = _render("check")
        names = _names(wf)
        assert (
            names.index("Validate")
            < names.index("Plan")
            < names.index("Prepare the plan")
            < names.index("Keep the full plan")
            < names.index("Post the plan comment")
        )
        plan = _step(wf, "Plan")
        command = next(line for line in plan["run"].splitlines() if "sync plan" in line)
        args = command.split()
        # One plan run: JSON for the labels, its `markdown` for the comment.
        assert args[:4] == ["kbagent", "--json", "sync", "plan"]
        assert args[args.index("--format") + 1] == "markdown"
        assert args[args.index("--project") + 1] == "__env__"
        assert ".data.markdown" in plan["run"] and 'exit "$status"' in plan["run"]
        for name in ("Plan", "Prepare the plan", "Keep the full plan"):
            assert _step(wf, name)["if"].startswith("${{ !cancelled() && "), name
        assert wf["jobs"]["publish"]["if"].startswith("${{ !cancelled() && ")
        assert all("always()" not in s.get("if", "") for s in _steps(wf))

    def test_full_plan_artifact_only_when_truncated_and_linked(self) -> None:
        wf = _render("check")
        keep = _step(wf, "Keep the full plan")
        assert keep["uses"] == "actions/upload-artifact@v4"
        assert "steps.body.outputs.truncated == 'true'" in keep["if"]
        assert keep["with"]["path"] == "${{ runner.temp }}/plan.md"
        comment = _step(wf, "Post the plan comment")
        # The comment is posted by the publish job: values come as job outputs.
        assert comment["env"]["ARTIFACT_URL"] == "${{ needs.check.outputs.artifact_url }}"
        assert comment["env"]["TRUNCATED"] == "${{ needs.check.outputs.truncated }}"
        outputs = wf["jobs"]["check"]["outputs"]
        assert outputs["artifact_url"] == "${{ steps.full_plan.outputs.artifact-url }}"
        assert outputs["truncated"] == "${{ steps.body.outputs.truncated }}"

    def test_prepare_step_embeds_the_tested_truncation_script(self) -> None:
        run = _step(_render("check"), "Prepare the plan")["run"]
        assert TRUNCATE_PLAN_PY in run
        assert "iconv" not in run

    def test_comment_is_matched_by_the_first_line_through_gh_api(self) -> None:
        comment = _step(_render("check"), "Post the plan comment")
        assert comment["env"]["MARKER"] == PLAN_MARKER
        assert comment["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert "uses" not in comment  # gh api, no third-party action
        run = comment["run"]
        assert 'split("\\n")[0]' in run
        assert "-X PATCH" in run and "-X POST" in run

    def test_no_plan_comment_writes_the_job_summary(self) -> None:
        wf = _render("check", dataclasses.replace(PARAMS, plan_comment=False))
        assert wf["permissions"] == {"contents": "read"}
        # The publish job keeps its write permissions for the PR labels (W21).
        assert wf["jobs"]["publish"]["permissions"]["pull-requests"] == "write"
        # W15: the read-only check job lists the open Drift PRs.
        assert wf["jobs"]["check"]["permissions"] == {"contents": "read", "pull-requests": "read"}
        assert "Post the plan comment" not in _names(wf)
        summary = _step(wf, "Write the plan to the job summary")
        assert "GITHUB_STEP_SUMMARY" in summary["run"]
        assert "gh api" not in summary["run"]
        assert "GH_TOKEN" not in summary["env"]

    def test_repository_root_has_no_paths_filter(self) -> None:
        params = CiTemplateParams(".", "main", "1.5.0", "keboola-production", "1")
        assert _render("check", params)["on"]["pull_request"] in (None, {})
        assert _render("apply", params)["on"]["push"] == {"branches": ["main"]}


def _truncate(tmp_path: Path, data: bytes, limit: int) -> tuple[bytes, str]:
    src, dst = tmp_path / "plan.md", tmp_path / "body.md"
    src.write_bytes(data)
    out = subprocess.run(
        [sys.executable, "-c", TRUNCATE_PLAN_PY, str(src), str(dst), str(limit)],
        check=True,
        capture_output=True,
        text=True,
    )
    return dst.read_bytes(), out.stdout.strip()


class TestPlanTruncation:
    """The script the check workflow runs, executed as it is."""

    def test_short_plan_is_kept_whole(self, tmp_path: Path) -> None:
        body, truncated = _truncate(tmp_path, "ab č".encode(), 100)
        assert (body, truncated) == ("ab č".encode(), "false")

    @pytest.mark.parametrize("offset", [1, 2, 3])
    def test_multibyte_character_across_the_cut_is_left_out_whole(
        self, tmp_path: Path, offset: int
    ) -> None:
        # "€" is 3 bytes; put the limit 1, 2 or 3 bytes into it.
        data = b"x" * 10 + "€".encode() + b"tail"
        limit = 10 + offset
        body, truncated = _truncate(tmp_path, data, limit)
        assert truncated == "true"
        expected = data[: limit if offset == 3 else 10]
        assert body == expected
        body.decode("utf-8")  # valid UTF-8, never a broken character
        assert len(body) <= limit


class TestApplyWorkflow:
    def test_triggers_on_push_to_the_base_branch(self) -> None:
        wf = _render("apply")
        push = wf["on"]["push"]
        assert set(wf["on"]) == {"push"}
        assert push["branches"] == ["develop"]
        assert push["paths"] == ["keboola/prod/**"]

    @pytest.mark.parametrize("name", ["apply", "apply-deletions"])
    def test_shared_concurrency_environment_and_token(self, name: str) -> None:
        wf = _render(name)
        assert wf["concurrency"] == {"group": "kbagent-apply-4321", "cancel-in-progress": False}
        job = _job(wf)
        assert job["environment"] == "keboola-production"
        assert job["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN }}"
        assert job["env"]["KBAGENT_PROJECT_FROM_ENV"] == "1"
        assert wf["permissions"]["contents"] == "write"
        checkout = job["steps"][0]
        assert checkout["uses"] == "actions/checkout@v5"
        assert checkout["with"]["ref"] == "develop"
        assert checkout["with"]["token"] == "${{ secrets.KBAGENT_PUSH_TOKEN || github.token }}"

    def test_apply_never_deletes(self) -> None:
        wf = _render("apply")
        push = _step(wf, "Push to Keboola")
        assert "--force" not in push["run"]
        assert "--activate-schedules" in push["run"]
        assert "--change-description" in push["run"]
        # Untrusted PR data reaches the script through env, not `${{ }}` in run.
        assert push["env"]["CHANGE_DESCRIPTION"] == "${{ steps.pr.outputs.description }}"
        assert "${{" not in push["run"]
        assert "allow-delete" not in yaml.safe_dump(wf)
        pr = _step(wf, "Find the merged pull requests")
        assert "kbagent --json sync receipt prs" in pr["run"]
        assert "${{" not in pr["run"]
        # Step environments do not carry over from receipt discovery (#93/#94).
        assert push["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert wf["permissions"]["pull-requests"] == "read"
        assert push["env"]["INCLUDED_PRS"] == "${{ steps.pr.outputs.included }}"
        assert "$INCLUDED_PRS" in push["run"]

    def test_skipped_deletions_go_to_the_job_summary(self) -> None:
        wf = _render("apply")
        names = _names(wf)
        assert names.index("Push to Keboola") < names.index("List the deletions not applied")
        listing = _step(wf, "List the deletions not applied")
        assert listing["if"] == "${{ !cancelled() }}"
        assert ".data.skipped_deletions" in listing["run"]
        assert "GITHUB_STEP_SUMMARY" in listing["run"]
        assert "kbagent-apply-deletions.yml" in listing["run"]

    def test_deletions_workflow_is_manual_and_forces(self) -> None:
        wf = _render("apply-deletions")
        assert set(wf["on"]) == {"workflow_dispatch"}
        push = _step(wf, "Push to Keboola")
        args = push["run"].split()
        assert "--force" in args
        assert "--activate-schedules" in args
        approval = _step(wf, "Describe the deletion run")
        assert "deletions started by ${GITHUB_ACTOR} in run ${RUN_URL}" in approval["run"]

    @pytest.mark.parametrize("name", ["apply", "apply-deletions"])
    def test_commit_back_stages_only_what_the_push_rewrote(self, name: str) -> None:
        wf = _render(name)
        names = _names(wf)
        assert (
            names.index("Record the tree before the push")
            < names.index("Push to Keboola")
            < names.index("Commit back the pushed state")
        )
        assert "kbagent-dirty-before" in _step(wf, "Record the tree before the push")["run"]
        commit = _step(wf, "Commit back the pushed state")
        assert commit["if"] == "${{ always() }}"
        staged = [ln.strip() for ln in commit["run"].splitlines() if "git add" in ln]
        assert staged == [
            'xargs -0 git add -A -- < "$rewritten"',
            'git add -A -- "$SYNC_DIR/.keboola"',
        ]
        assert 'comm -z -13 "$before" "$after"' in commit["run"]
        assert "[skip ci]" in commit["run"]
        assert 'git push origin "HEAD:${BASE_BRANCH}"' in commit["run"]
        assert "KBAGENT_PUSH_TOKEN" in commit["run"]  # named in the failure message
        assert _job(wf)["env"]["BASE_BRANCH"] == "develop"
        keep = _step(wf, "Keep the state that could not be pushed")
        assert keep["if"] == "${{ failure() }}"
        assert keep["uses"] == "actions/upload-artifact@v4"


def _job_names(workflow: dict[str, Any], name: str) -> list[str]:
    """Step names of the job that has step *name* (drift-reject has two jobs)."""
    for job in workflow["jobs"].values():
        names = [str(step.get("name") or "") for step in job["steps"]]
        if name in names:
            return names
    raise AssertionError(f"no job has step {name!r}")


def _job_step(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if step.get("name") == name:
                return step
    raise AssertionError(f"no step {name!r}")


class TestApplyReceiptSteps:
    """W14: every apply names its PRs, records state_persisted and keeps its receipt."""

    def test_apply_reads_the_full_history(self) -> None:
        checkout = _job(_render("apply"))["steps"][0]
        assert checkout["with"]["fetch-depth"] == 0

    @pytest.mark.parametrize("name", ["apply", "apply-deletions", "drift-reject"])
    def test_commit_back_sets_state_persisted_around_the_push(self, name: str) -> None:
        run = _job_step(_render(name), "Commit back the pushed state")["run"]
        lines = [ln.strip() for ln in run.splitlines()]
        persisted = lines.index("finalize --persisted")
        assert persisted < lines.index('xargs -0 git add -A -- < "$rewritten"')
        patch_line = next(i for i, ln in enumerate(lines) if "format-patch" in ln)
        assert patch_line < lines.index("finalize --not-persisted")
        # Only this run's receipt (changed after the marker file), never an older one.
        assert '-newer "$before"' in run

    @pytest.mark.parametrize("name", ["apply", "apply-deletions", "drift-reject"])
    def test_receipt_goes_to_the_summary_and_an_artifact(self, name: str) -> None:
        wf = _render(name)
        names = _job_names(wf, "Show the apply receipt")
        assert names.index("Commit back the pushed state") < names.index("Show the apply receipt")
        show = _job_step(wf, "Show the apply receipt")
        assert show["if"] == "${{ always() }}"
        assert "GITHUB_STEP_SUMMARY" in show["run"] and "GITHUB_OUTPUT" in show["run"]
        keep = _job_step(wf, "Keep the apply receipt")
        assert keep["uses"] == "actions/upload-artifact@v4"
        assert keep["with"]["name"] == "kbagent-receipt"

    @pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
    def test_schedules_that_do_not_run_go_to_the_job_summary(self, tmp_path: Path) -> None:
        step = _step(_render("apply"), "List the schedules that do not run")
        assert step["if"] == "${{ !cancelled() }}" and "GITHUB_STEP_SUMMARY" in step["run"]
        schedules = [{"config_id": "9", "name": "Night`ly\n# x", "problem": "not registered"}]
        envelope = {
            "status": "ok",
            "warnings": [
                {"code": "OTHER", "message": "x"},
                {"code": "SCHEDULE_NOT_REGISTERED", "message": "m", "schedules": schedules},
            ],
        }
        path = tmp_path / "push.json"
        for payload, expected in ((envelope, "- `9` Night ly # x: not registered"), ({}, "")):
            path.write_text(json.dumps(payload), encoding="utf-8")
            out = subprocess.run(
                ["jq", "-r", UNREGISTERED_SUMMARY_JQ, str(path)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            assert expected in out and ("1 schedule(s)" in out) is bool(expected)

    @pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")
    def test_receipt_summary_jq_renders(self, tmp_path: Path) -> None:
        receipt = {
            "receipt": "20261203T100000Z-abcdef123456.json",
            "status": "partial",
            "source_sha": "abcdef1234567890",
            "included_prs": [41, 42],
            "state_persisted": True,
            "configs": [
                {"component_id": "c", "config_id": "1", "change_type": "modified",
                 "version": 4, "error": ""},
                {"component_id": "c", "config_id": "2", "change_type": "modified",
                 "version": None, "error": "boom", "error_code": "SYNC_CONFLICT"},
            ],
        }  # fmt: skip
        path = tmp_path / "r.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        out = subprocess.run(
            ["jq", "-r", RECEIPT_SUMMARY_JQ, str(path)], check=True, capture_output=True, text=True
        ).stdout
        assert "Status: **partial**, commit abcdef123456, PRs: #41, #42" in out
        assert "- `c/1` modified version 4" in out
        assert "- `c/2` modified version ? -- NOT APPLIED (SYNC_CONFLICT)" in out

    def test_check_steps_can_read_open_drift_prs(self) -> None:
        wf = _render("check")
        for name in ("Validate", "Plan"):
            assert _step(wf, name)["env"]["GH_TOKEN"] == "${{ github.token }}"


class TestDriftWorkflows:
    def test_drift_runs_hourly_and_by_hand_without_overlap(self) -> None:
        wf = _render("drift")
        assert set(wf["on"]) == {"schedule", "workflow_dispatch"}
        cron = wf["on"]["schedule"][0]["cron"].split()
        assert len(cron) == 5 and cron[1:] == ["*", "*", "*", "*"]
        assert wf["concurrency"] == {"group": "kbagent-drift-4321", "cancel-in-progress": False}
        assert wf["permissions"] == {"contents": "write", "pull-requests": "write"}

    def test_drift_opens_prs_with_the_read_only_token_from_the_base_branch(self) -> None:
        wf = _render("drift")
        job = _job(wf)
        assert "KBC_TOKEN" not in job["env"]
        assert "environment" not in job
        assert job["steps"][0]["with"]["ref"] == "develop"
        step = _step(wf, "Open or update Drift PRs")
        assert step["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_READONLY }}"
        assert step["env"]["KBAGENT_PROJECT_FROM_ENV"] == "1"
        assert "github.token" in step["env"]["GH_TOKEN"]
        command = next(
            ln for ln in step["run"].splitlines() if ln.startswith("kbagent sync drift ")
        )
        args = command.split()
        assert args[:3] == ["kbagent", "sync", "drift"]
        assert "--open-pr" in args
        assert args[args.index("--project") + 1] == "__env__"
        secrets = set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(wf)))
        assert secrets == {"KBC_TOKEN_READONLY", "KBAGENT_DRIFT_TOKEN"}
        assert "KBAGENT_PUSH_TOKEN" not in yaml.safe_dump(wf)
        assert "KBAGENT_DRIFT_TOKEN" not in str(job["steps"][0])

    def test_refused_drift_pr_names_the_setting_and_the_secret(self) -> None:
        wf = _render("drift")
        names = _names(wf)
        assert names.index("Open or update Drift PRs") < names.index("Explain a refused Drift PR")
        explain = _step(wf, "Explain a refused Drift PR")
        assert explain["if"] == "${{ failure() }}"
        assert "::error::" in explain["run"]
        assert "Allow GitHub Actions to create and approve pull requests" in explain["run"]
        assert "KBAGENT_DRIFT_TOKEN" in explain["run"]
        assert "secrets." not in explain["run"]

    def test_reject_runs_only_for_an_explicit_rejection(self) -> None:
        """D6 = B (#1065 W16): closed unmerged AND labelled kbagent-reject; a plain close does nothing."""
        wf = _render("drift-reject")
        # Only `closed` (v5 E2E N2): with `labeled` too, "add the label, then close"
        # started two reject runs and the second failed with SYNC_CONFLICT.
        assert wf["on"] == {"pull_request_target": {"types": ["closed"], "branches": ["develop"]}}
        for job in wf["jobs"].values():
            checkout = next(
                step
                for step in job["steps"]
                if step.get("uses", "").startswith("actions/checkout@")
            )
            assert checkout["with"]["ref"] == "develop"
        condition = wf["jobs"]["preview"]["if"]
        assert "github.event.pull_request.state == 'closed'" in condition
        assert "github.event.pull_request.merged == false" in condition
        assert "contains(github.event.pull_request.labels.*.name, 'kbagent-drift')" in condition
        assert "contains(github.event.pull_request.labels.*.name, 'kbagent-reject')" in condition
        assert "startsWith(github.event.pull_request.head.ref, 'kbagent-drift/')" in condition
        assert _SAME_REPO in condition
        assert condition.rstrip().endswith("&& github.event.action == 'closed' }}")
        assert "github.event.label.name" not in condition

    @pytest.mark.parametrize(
        ("event", "expected"),
        [
            # A plain close: duplicate, superseded, abandoned.
            ({"action": "closed", "labels": ["kbagent-drift"]}, False),
            # kbagent's own closes remove the drift label first.
            ({"action": "closed", "labels": ["kbagent-reject"]}, False),
            ({"action": "closed", "labels": ["kbagent-drift", "kbagent-reject"]}, True),
            # Labelled after the close: nothing (reopen and close again to reject).
            (
                {
                    "action": "labeled",
                    "label": "kbagent-reject",
                    "labels": ["kbagent-drift", "kbagent-reject"],
                },
                False,
            ),
            # Labelled while still open: the close runs it later.
            (
                {
                    "action": "labeled",
                    "label": "kbagent-reject",
                    "state": "open",
                    "labels": ["kbagent-drift", "kbagent-reject"],
                },
                False,
            ),
            # Another label on an already rejected PR.
            (
                {
                    "action": "labeled",
                    "label": "priority",
                    "labels": ["kbagent-drift", "kbagent-reject", "priority"],
                },
                False,
            ),
            # Merged: accepted, never reconciled.
            (
                {
                    "action": "closed",
                    "merged": True,
                    "labels": ["kbagent-drift", "kbagent-reject"],
                },
                False,
            ),
            # From a fork.
            (
                {
                    "action": "closed",
                    "fork": True,
                    "labels": ["kbagent-drift", "kbagent-reject"],
                },
                False,
            ),
        ],
    )
    def test_reject_condition_on_events(self, event: dict[str, Any], expected: bool) -> None:
        condition = _render("drift-reject")["jobs"]["preview"]["if"]
        assert _evaluate(condition, event) is expected

    def test_reject_previews_before_the_approved_reconcile(self) -> None:
        wf = _render("drift-reject")
        assert list(wf["jobs"]) == ["preview", "apply"]
        preview = wf["jobs"]["preview"]
        apply = wf["jobs"]["apply"]
        # The preview has no environment and only the read-only token ...
        assert "environment" not in preview
        step = next(s for s in preview["steps"] if s.get("name") == "Preview the rejection")
        assert step["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_READONLY }}"
        assert "KBC_TOKEN" not in preview["env"]
        assert "${{" not in step["run"]
        command = next(
            ln for ln in step["run"].splitlines() if ln.startswith("kbagent --json sync reconcile ")
        )
        args = command.split()
        assert args[:4] == ["kbagent", "--json", "sync", "reconcile"]
        assert "--dry-run" in args and "--yes" not in args
        assert 'gh pr comment "$PR_NUMBER" --body-file' in step["run"]
        assert "<!-- kbagent-reject-preview -->" in step["run"]
        # Least privilege: the preview reads the repo and comments, no persisted token.
        assert preview["permissions"] == {"contents": "read", "pull-requests": "write"}
        checkout = preview["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["persist-credentials"] is False
        # The full plan never goes to the log, only to the comment.
        assert 'cat "$RUNNER_TEMP/preview.json"' not in step["run"]
        # ... the reconcile waits for the preview AND the environment approval.
        assert apply["needs"] == "preview"
        assert apply["environment"] == "keboola-production"
        assert wf["permissions"] == {"contents": "write", "pull-requests": "write"}

    def test_reject_never_enters_the_apply_concurrency_group(self) -> None:
        """GitHub admits a run into a workflow-level group before job if: filters.

        A group shared with the apply would let any PR closed event
        replace a waiting apply run (one pending run per group) and drop a merge.
        """
        wf = _render("drift-reject")
        apply = _render("apply")
        assert "concurrency" not in wf
        assert "concurrency" not in wf["jobs"]["preview"]
        group = wf["jobs"]["apply"]["concurrency"]
        assert group == {
            "group": "kbagent-reject-4321-${{ github.event.pull_request.number }}",
            "cancel-in-progress": False,
        }
        assert group["group"] != apply["concurrency"]["group"]
        # Nor the preview workflows' group (#1065 W24).
        preview_group = _render("preview")["concurrency"]["group"]
        assert not preview_group.startswith("kbagent-reject-")
        assert not group["group"].startswith("kbagent-preview-")
        # Job-level least privilege on both reject jobs.
        assert wf["jobs"]["apply"]["permissions"] == {"contents": "write", "pull-requests": "read"}
        # The apply workflows keep their shared workflow-level group.
        assert apply["concurrency"] == _render("apply-deletions")["concurrency"]

    def test_reject_reconciles_like_an_apply(self) -> None:
        wf = _render("drift-reject")
        apply = _render("apply")
        job = wf["jobs"]["apply"]
        # Same environment as the apply (its own job-level concurrency group).
        assert job["environment"] == "keboola-production"
        assert job["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN }}"
        assert job["steps"][0]["with"]["ref"] == "develop"
        step = next(s for s in job["steps"] if s.get("name") == "Reconcile Keboola with git")
        # The PR number travels through env, never as an inline expression.
        assert step["env"]["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
        assert "${{" not in step["run"]
        args = step["run"].split()
        assert args[:3] == ["kbagent", "sync", "reconcile"]
        assert args[args.index("--pr") + 1] == '"$PR_NUMBER"'
        assert "--yes" in args
        assert args[args.index("--project") + 1] == "__env__"
        names = [s.get("name", "") for s in job["steps"]]
        assert (
            names.index("Record the tree before the push")
            < names.index("Reconcile Keboola with git")
            < names.index("Commit back the pushed state")
        )
        commit = next(s for s in job["steps"] if s.get("name") == "Commit back the pushed state")
        assert commit == _step(apply, "Commit back the pushed state")


def _evaluate(condition: str, event: dict[str, Any]) -> bool:
    """Evaluate the reject ``if:`` for one ``pull_request`` event (the subset it uses)."""
    expr = condition.strip()
    assert expr.startswith("${{") and expr.endswith("}}")
    expr = expr[3:-2].strip()
    labels = event.get("labels", [])
    values = {
        "github.event.pull_request.state": event.get("state", "closed"),
        "github.event.pull_request.merged": event.get("merged", False),
        "github.event.pull_request.head.ref": "kbagent-drift/2026-12-01-1",
        "github.event.pull_request.head.repo.full_name": "acme/fork"
        if event.get("fork")
        else "acme/kbc",
        "github.repository": "acme/kbc",
        "github.event.action": event["action"],
        "github.event.label.name": event.get("label", ""),
    }
    expr = re.sub(
        r"contains\(github\.event\.pull_request\.labels\.\*\.name, '([^']+)'\)",
        lambda m: repr(m.group(1) in labels),
        expr,
    )
    expr = re.sub(
        r"startsWith\(([\w.]+), '([^']+)'\)",
        lambda m: repr(str(values[m.group(1)]).startswith(m.group(2))),
        expr,
    )
    for name in sorted(values, key=len, reverse=True):
        expr = expr.replace(name, repr(values[name]))
    expr = expr.replace("&&", " and ").replace("||", " or ").replace("false", "False")
    return bool(eval(expr, {"__builtins__": {}}))


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TestCiInitService:
    def test_writes_every_workflow_into_the_git_root(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj", default_branch="develop", project_id=9)
        result = ci_init(tree, kbagent_version="1.5.0")
        assert result.directory == "proj"
        assert result.base_branch == "develop"
        assert Path(result.git_root) == repo.resolve()
        assert [f.status for f in result.files] == ["created"] * N
        apply = yaml.safe_load((repo / ".github/workflows/kbagent-apply.yml").read_text())
        assert apply["on"]["push"]["branches"] == ["develop"]
        assert apply["concurrency"]["group"] == "kbagent-apply-9"
        assert (repo / ".github/workflows/kbagent-apply-deletions.yml").is_file()
        assert result.required_settings["variable_value"] == "https://connection.keboola.com"
        assert result.required_settings["readonly_secret"] == "KBC_TOKEN_READONLY"
        # Off by default on GitHub: without it github.token cannot open Drift PRs.
        assert (
            "Allow GitHub Actions to create and approve pull requests"
            in (result.required_settings["actions_pr_setting"])
        )

    def test_base_branch_defaults_to_main(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0")
        assert result.base_branch == "main"

    def test_sync_directory_at_the_repository_root(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo), kbagent_version="1.5.0")
        assert result.directory == "."
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        assert check["jobs"]["check"]["env"]["SYNC_DIR"] == "."

    def test_files_use_lf_line_endings(self, repo: Path) -> None:
        ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0")
        data = (repo / ".github/workflows/kbagent-check.yml").read_bytes()
        assert b"\r\n" not in data

    def test_rerun_with_same_options_is_unchanged(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.5.0")
        again = ci_init(tree, kbagent_version="1.5.0")
        assert [f.status for f in again.files] == ["unchanged"] * N

    def test_crlf_checkout_of_the_same_content_is_unchanged(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.5.0")
        target = repo / ".github/workflows/kbagent-check.yml"
        target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))
        again = ci_init(tree, kbagent_version="1.5.0")
        assert [f.status for f in again.files] == ["unchanged"] * N

    def test_plan_comment_option_lands_in_the_check(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0", plan_comment=False)
        assert result.plan_comment is False
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        assert "Post the plan comment" not in [s.get("name") for s in _steps(check)]

    def test_differing_files_are_refused_and_nothing_is_written(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        workflows = repo / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "kbagent-apply.yml").write_text("# mine\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc_info:
            ci_init(tree, kbagent_version="1.5.0")
        assert exc_info.value.error_code == ErrorCode.ALREADY_EXISTS
        assert exc_info.value.details == {"files": [".github/workflows/kbagent-apply.yml"]}
        # All or nothing: the missing files were not created either.
        assert not (workflows / "kbagent-check.yml").exists()
        assert (workflows / "kbagent-apply.yml").read_text() == "# mine\n"

    def test_force_overwrites(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.5.0")
        result = ci_init(tree, kbagent_version="1.5.1", force=True)
        assert [f.status for f in result.files] == ["overwritten"] * N
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        install = next(
            s for s in check["jobs"]["check"]["steps"] if s.get("name") == "Install kbagent"
        )
        assert install["env"]["KBAGENT_VERSION"] == "1.5.1"

    def test_unwritable_target_is_a_config_error(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        # A directory where the workflow file should be: --force cannot replace it.
        (repo / ".github/workflows/kbagent-check.yml").mkdir(parents=True)
        with pytest.raises(ConfigError, match="Cannot write"):
            ci_init(tree, kbagent_version="1.5.0", force=True)

    @pytest.mark.parametrize("link", [".github", ".github/workflows", "target"])
    def test_symbolic_links_are_refused(self, repo: Path, tmp_path: Path, link: str) -> None:
        tree = _sync_tree(repo / "proj")
        outside = tmp_path / "outside"
        outside.mkdir()
        try:
            if link == ".github":
                (repo / ".github").symlink_to(outside, target_is_directory=True)
            elif link == ".github/workflows":
                (repo / ".github").mkdir()
                (repo / ".github/workflows").symlink_to(outside, target_is_directory=True)
            else:
                (repo / ".github/workflows").mkdir(parents=True)
                (outside / "x.yml").write_text("x", encoding="utf-8")
                (repo / ".github/workflows/kbagent-apply.yml").symlink_to(outside / "x.yml")
        except OSError:
            pytest.skip("symbolic links are not available")
        for dry_run in (True, False):
            with pytest.raises(ConfigError, match="symbolic link"):
                ci_init(tree, kbagent_version="1.5.0", force=True, dry_run=dry_run)
        # Nothing was written through the link.
        assert sorted(os.listdir(outside)) == ([] if link != "target" else ["x.yml"])
        if link == "target":
            assert (outside / "x.yml").read_text() == "x"

    def test_dry_run_writes_nothing_and_reports_conflicts(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        ci_init(tree, kbagent_version="1.5.1")
        before = (repo / ".github/workflows/kbagent-check.yml").read_bytes()
        result = ci_init(tree, kbagent_version="1.5.0", dry_run=True)
        assert [f.status for f in result.files] == ["conflict"] * N
        assert len(result.conflicts) == N
        assert (repo / ".github/workflows/kbagent-check.yml").read_bytes() == before
        forced = ci_init(tree, kbagent_version="1.5.0", dry_run=True, force=True)
        assert [f.status for f in forced.files] == ["would_overwrite"] * N
        assert forced.conflicts == []

    def test_dry_run_on_a_fresh_repository(self, repo: Path) -> None:
        result = ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0", dry_run=True)
        assert [f.status for f in result.files] == ["would_create"] * N
        assert not (repo / ".github").exists()

    def test_no_git_repository_is_refused(self, tmp_path: Path) -> None:
        tree = _sync_tree(tmp_path / "plain")
        with pytest.raises(ConfigError, match="git init"):
            ci_init(tree, kbagent_version="1.5.0")

    def test_no_manifest_is_not_initialized(self, repo: Path) -> None:
        with pytest.raises(FileNotFoundError):
            ci_init(repo, kbagent_version="1.5.0")

    def test_unusable_base_branch_in_manifest(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj", default_branch="main; rm -rf /")
        with pytest.raises(ConfigError, match="defaultBranch"):
            ci_init(tree, kbagent_version="1.5.0")

    def test_unquotable_sync_directory(self, repo: Path) -> None:
        tree = _sync_tree(repo / "my proj")
        with pytest.raises(ConfigError, match="cannot quote"):
            ci_init(tree, kbagent_version="1.5.0")

    @pytest.mark.parametrize("version", ["1.4", "latest", "1.4.0; echo", "1.4.0.dev0+g1"])
    def test_bad_version_is_invalid_argument(self, repo: Path, version: str) -> None:
        with pytest.raises(KeboolaApiError) as exc_info:
            ci_init(_sync_tree(repo / "proj"), kbagent_version=version)
        assert exc_info.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert exc_info.value.details == {"option": "--kbagent-version"}

    def test_prerelease_and_post_versions_are_accepted(self, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        assert ci_init(tree, kbagent_version="1.5.0b3", dry_run=True).kbagent_version == "1.5.0b3"
        assert ci_init(tree, kbagent_version="1.5.0.post1", dry_run=True).files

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
            ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0", environment=environment)
        assert exc_info.value.details == {"option": "--environment"}

    def test_custom_environment_lands_in_both_apply_workflows(self, repo: Path) -> None:
        ci_init(_sync_tree(repo / "proj"), kbagent_version="1.5.0", environment="prod-gate")
        for name in ("kbagent-apply.yml", "kbagent-apply-deletions.yml"):
            wf = yaml.safe_load((repo / ".github/workflows" / name).read_text())
            assert wf["jobs"]["apply"]["environment"] == "prod-gate"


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
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.0"
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert [f["status"] for f in data["files"]] == ["created"] * N
        assert data["required_settings"]["secret"] == "KBC_TOKEN"
        assert data["plan_comment"] is True

    def test_no_plan_comment_option(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        result = _invoke(
            tmp_path,
            "--json",
            "sync",
            "ci-init",
            "-d",
            str(tree),
            "--kbagent-version",
            "1.5.0",
            "--no-plan-comment",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["plan_comment"] is False
        check = yaml.safe_load((repo / ".github/workflows/kbagent-check.yml").read_text())
        names = [s.get("name") for s in check["jobs"]["check"]["steps"]]
        assert "Write the plan to the job summary" in names

    def test_human_dry_run(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        result = _invoke(
            tmp_path, "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.0", "--dry-run"
        )
        assert result.exit_code == 0, result.output
        assert not (repo / ".github").exists()
        assert ".github/workflows/kbagent-check.yml" in result.output
        # The setup list names the setting Drift PRs need (whitespace from wrapping).
        flat = " ".join(result.output.split())
        assert "Allow GitHub Actions to create and approve pull requests" in flat
        # A check on a github.token Drift PR is held for approval, not skipped.
        assert "action_required" in flat
        assert "dedicated bot" in flat and "synchronize" in flat
        assert "Every repository writer" in flat and "production data" in flat
        # Rich must not eat "[bot]" as a style tag.
        assert "github-actions[bot]" in flat

    def test_existing_files_exit_1(self, tmp_path: Path, repo: Path) -> None:
        tree = _sync_tree(repo / "proj")
        _invoke(tmp_path, "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.0")
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.1"
        )
        assert result.exit_code == 1
        error = json.loads(result.output)["error"]
        assert error["code"] == "ALREADY_EXISTS"
        assert len(error["details"]["files"]) == N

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
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.0"
        )
        assert result.exit_code == 5
        assert json.loads(result.output)["error"]["code"] == "CONFIG_ERROR"

    def test_no_manifest_exit_1(self, tmp_path: Path, repo: Path) -> None:
        result = _invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(repo), "--kbagent-version", "1.5.0"
        )
        assert result.exit_code == 1
        assert json.loads(result.output)["error"]["code"] == "NOT_INITIALIZED"


def test_namespaced_job_contexts() -> None:
    for template in WORKFLOWS:
        for job in _render(template.name)["jobs"].values():
            assert job["name"].startswith("kbagent-")
    assert _render("check")["jobs"]["check"]["name"] == "kbagent-check"
    assert _render("preview")["jobs"]["output-check"]["name"] == "kbagent-output-check"
    assert _render("preview")["jobs"]["preview"]["name"] == "kbagent-preview"


@pytest.mark.parametrize("template", WORKFLOWS, ids=lambda t: t.name)
def test_workflow_rights_guard(template: Any) -> None:
    wf = _render(template.name)
    for job_id, job in wf["jobs"].items():
        if job_id in {"publish", "output-check", "cleanup"}:
            continue
        role = (
            "preview"
            if template.name == "preview-cleanup"
            else "check"
            if template.name == "drift-reject" and job_id == "preview"
            else template.name
        )
        assert any(
            "sync doctor --workflow " + role + " " in step.get("run", "") for step in job["steps"]
        )
