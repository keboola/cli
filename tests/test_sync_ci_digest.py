"""The weekly digest workflow and the PR label step of ``sync ci-init`` (#1065, W21).

Parsed as YAML and checked by structure (trigger, permissions, concurrency,
steps and their env), like ``test_sync_ci_init.py``.
"""

from __future__ import annotations

import re
from typing import Any

import yaml

from keboola_agent_cli.sync.ci_templates import WORKFLOWS, CiTemplateParams

PARAMS = CiTemplateParams(
    directory="keboola/prod",
    base_branch="develop",
    kbagent_version="1.4.0",
    environment="keboola-production",
    project_id="4321",
)
_SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"


def _render(name: str) -> dict[str, Any]:
    template = next(t for t in WORKFLOWS if t.name == name)
    return yaml.safe_load(template.render(PARAMS))


def _steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _step(workflow: dict[str, Any], name: str) -> dict[str, Any]:
    return next(s for s in _steps(workflow) if s.get("name") == name)


class TestDigestWorkflow:
    def test_registered_with_the_other_workflows(self) -> None:
        template = next(t for t in WORKFLOWS if t.name == "digest")
        assert template.path == ".github/workflows/kbagent-digest.yml"

    def test_weekly_monday_six_utc_and_by_hand(self) -> None:
        wf = _render("digest")
        assert wf["on"]["schedule"] == [{"cron": "0 6 * * 1"}]
        assert "workflow_dispatch" in wf["on"]

    def test_least_privilege_and_one_run_per_project(self) -> None:
        wf = _render("digest")
        assert wf["permissions"] == {
            "contents": "read",
            "actions": "read",
            "issues": "write",
            "pull-requests": "read",
            # gh pr list --json statusCheckRollup reads both kinds of check.
            "checks": "read",
            "statuses": "read",
        }
        # Two digest runs at once would both create the issue: one at a time.
        assert wf["concurrency"] == {
            "group": "kbagent-digest-4321",
            "cancel-in-progress": False,
        }

    def test_full_history_checkout_of_the_base_branch(self) -> None:
        checkout = _steps(_render("digest"))[0]
        assert checkout["uses"] == "actions/checkout@v5"
        assert checkout["with"] == {"ref": "develop", "fetch-depth": 0}

    def test_report_with_the_read_only_token_and_exit_status_kept(self) -> None:
        wf = _render("digest")
        report = _step(wf, "Build the report")
        assert report["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_READONLY }}"
        assert report["env"]["GH_TOKEN"] == "${{ github.token }}"
        run = report["run"]
        assert "kbagent --json sync report --days 7 --format markdown --project __env__" in run
        # A partial report (exit 1) is still published, then fails the job.
        assert "set +e" in run and 'echo "status=$status"' in run
        fail = _step(wf, "Fail on a partial report")
        assert fail["if"] == "${{ steps.report.outputs.status != '0' }}"
        assert "exit 1" in fail["run"]
        names = [s.get("name") for s in _steps(wf)]
        assert names.index("Publish the digest issue") < names.index("Fail on a partial report")

    def test_publish_uses_only_github_token(self) -> None:
        publish = _step(_render("digest"), "Publish the digest issue")
        assert publish["env"] == {"GH_TOKEN": "${{ github.token }}"}
        assert "sync digest-publish --file" in publish["run"]

    def test_slack_is_optional_and_never_fails_the_job(self) -> None:
        slack = _step(_render("digest"), "Post to Slack")
        assert slack["env"] == {"SLACK_WEBHOOK_URL": "${{ secrets.SLACK_WEBHOOK_URL }}"}
        run = slack["run"]
        assert 'if [ -z "$SLACK_WEBHOOK_URL" ]' in run
        assert "::warning::" in run
        # The webhook URL is never put into a step condition or echoed.
        assert "secrets." not in run
        assert 'echo "$SLACK_WEBHOOK_URL"' not in run

    def test_no_write_token_anywhere(self) -> None:
        secrets = set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(_render("digest"))))
        assert secrets == {"KBC_TOKEN_READONLY", "SLACK_WEBHOOK_URL"}

    def test_only_the_rendered_digest_is_kept_and_only_in_a_private_repo(self) -> None:
        wf = _render("digest")
        keep = _step(wf, "Keep the digest")
        assert keep["uses"] == "actions/upload-artifact@v4"
        assert keep["with"]["name"] == "kbagent-digest"
        # Never the raw report JSON (job messages, version descriptions).
        assert keep["with"]["path"] == "${{ runner.temp }}/digest.md"
        assert "report.json" not in yaml.safe_dump(keep)
        private = "steps.vis.outputs.private == 'true'"
        assert private in keep["if"]
        assert private in _step(wf, "Write the digest to the job summary")["if"]
        assert "GITHUB_STEP_SUMMARY" not in _step(wf, "Build the report")["run"]
        vis = _step(wf, "Repository visibility")
        assert "gh repo view --json visibility" in vis["run"]
        names = [s.get("name") for s in _steps(wf)]
        assert names.index("Repository visibility") < names.index("Keep the digest")

    def test_publish_never_allows_a_public_repo(self) -> None:
        run = _step(_render("digest"), "Publish the digest issue")["run"]
        assert "--allow-public" not in run
        assert '--file "$RUNNER_TEMP/report.json"' in run


class TestCheckLabelStep:
    def test_label_step_reads_the_plan_file_and_never_fails_the_check(self) -> None:
        wf = _render("check")
        step = _step(wf, "Label the pull request")
        assert step in wf["jobs"]["publish"]["steps"]
        assert step["continue-on-error"] is True
        args = step["run"].split()
        assert args[:3] == ["kbagent", "sync", "pr-labels"]
        assert args[args.index("--file") + 1] == '"$RUNNER_TEMP/plan.json"'
        # No second plan and no Keboola token in the job that can write.
        assert "--project" not in args
        assert step["env"] == {
            "GH_TOKEN": "${{ github.token }}",
            "PR_NUMBER": "${{ github.event.pull_request.number }}",
        }
        assert "KBC_TOKEN" not in yaml.safe_dump(wf["jobs"]["publish"])

    def test_publish_job_gets_the_plan_from_the_check_job(self) -> None:
        wf = _render("check")
        keep = _step(wf, "Keep the plan for the publish job")
        assert keep in wf["jobs"]["check"]["steps"]
        assert keep["with"]["name"] == "kbagent-plan-data"
        get = _step(wf, "Get the plan")
        assert get["uses"] == "actions/download-artifact@v4"
        assert get["with"]["name"] == "kbagent-plan-data"
        names = [s.get("name") for s in wf["jobs"]["publish"]["steps"]]
        assert names.index("Get the plan") < names.index("Label the pull request")


class TestOwnersCheckStep:
    def test_runs_only_with_an_owners_file_in_the_read_only_job(self) -> None:
        wf = _render("check")
        step = _step(wf, "Check CODEOWNERS")
        assert step in wf["jobs"]["check"]["steps"]
        # Read-only: W15 only adds pull-requests: read (the open Drift PRs).
        assert wf["jobs"]["check"]["permissions"] == {"contents": "read", "pull-requests": "read"}
        # It fails the check (no continue-on-error), but only when OWNERS.yml exists.
        assert "continue-on-error" not in step
        assert 'if [ -f "$SYNC_DIR/OWNERS.yml" ]' in step["run"]
        assert "sync owners generate-codeowners --check" in step["run"]
        assert "env" not in step  # no token needed
