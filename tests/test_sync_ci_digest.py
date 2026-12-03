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
    return next(iter(workflow["jobs"].values()))["steps"]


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
            "issues": "write",
            "pull-requests": "read",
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
        assert "sync digest-publish --report" in publish["run"]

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

    def test_digest_is_kept_as_an_artifact(self) -> None:
        keep = _step(_render("digest"), "Keep the digest")
        assert keep["uses"] == "actions/upload-artifact@v4"
        assert keep["with"]["name"] == "kbagent-digest"


class TestCheckLabelStep:
    def test_label_step_runs_pr_labels_and_never_fails_the_check(self) -> None:
        wf = _render("check")
        step = _step(wf, "Label the pull request")
        assert step["continue-on-error"] is True
        assert _SAME_REPO in step["if"] and "!cancelled()" in step["if"]
        args = step["run"].split()
        assert args[:3] == ["kbagent", "sync", "pr-labels"]
        assert args[args.index("--project") + 1] == "__env__"
        assert step["env"]["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert step["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_READONLY }}"

    def test_label_step_comes_after_the_plan(self) -> None:
        names = [s.get("name") for s in _steps(_render("check"))]
        assert names.index("Plan") < names.index("Label the pull request")
