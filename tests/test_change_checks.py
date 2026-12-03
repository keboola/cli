"""`change finish` runs the checks first; `change detail` follows the PR (#1065, W20).

Real git repositories (``code_first_repo``); no project is registered, so
``sync validate --changed`` runs offline and no API is called. ``gh`` is
replaced by fakes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from code_first_repo import FLOW_DIR, git, make_repo, start_change
from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.services import _change_status as status_module
from keboola_agent_cli.services import change_service as change_module
from keboola_agent_cli.services._change_status import (
    CHECKS_KEY,
    PR_BODY_PLAN_LIMIT,
    checks_state,
    find_receipt,
    last_checks,
    next_step,
    plan_for_body,
)
from keboola_agent_cli.services._drift_model import DriftBlock, OpenDriftPr
from keboola_agent_cli.services.change_service import ChangeService

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = make_repo(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("KBAGENT_PROJECT", raising=False)
    monkeypatch.setattr(change_module, "_gh_available", lambda: False)
    start_change(repo)
    return repo


def _run(tmp_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config-dir", str(tmp_path / "cfg"), "--json", *args])


def _edit_flow(repo: Path, old: str, new: str) -> None:
    path = repo / FLOW_DIR / "_config.yml"
    path.write_text(path.read_text("utf-8").replace(old, new), encoding="utf-8")


def _break_flow(repo: Path) -> None:
    # A task in a phase the flow does not define: INVALID_FLOW_DEFINITION, offline.
    _edit_flow(repo, "    phase: p1\n", "    phase: p9\n")


class TestFinishChecks:
    def test_validate_error_refuses_before_commit(self, repo: Path, tmp_path: Path) -> None:
        base = git(repo, "rev-parse", "HEAD")
        _break_flow(repo)
        result = _run(tmp_path, "change", "finish", "--no-pr")
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "CHANGE_REFUSED"
        assert "--skip-checks" in error["message"]
        assert error["details"]["errors"], error
        assert git(repo, "rev-parse", "HEAD") == base  # nothing committed or pushed
        recorded = last_checks(repo, "my-change")
        assert recorded is not None
        assert recorded["validate"]["failed"] == 1

    def test_skip_checks_finishes_anyway(self, repo: Path, tmp_path: Path) -> None:
        base = git(repo, "rev-parse", "HEAD")
        _break_flow(repo)
        result = _run(tmp_path, "change", "finish", "--no-pr", "--skip-checks")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["checks"] is None
        assert git(repo, "rev-parse", "HEAD") != base

    def test_dry_run_reports_the_refusal_and_writes_nothing(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _break_flow(repo)
        result = _run(tmp_path, "change", "finish", "--dry-run")
        assert result.exit_code == 0, result.output
        plan = json.loads(result.stdout)["data"]
        assert any("sync validate --changed" in r for r in plan["refusals"])
        assert plan["checks"]["validate"]["failed"] == 1
        assert last_checks(repo, "my-change") is None  # a dry run records nothing

    def test_clean_change_records_checks_and_warns_without_plan(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _edit_flow(repo, "My flow", "Renamed")
        result = _run(tmp_path, "change", "finish", "--no-pr")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["checks"]["validate"]["failed"] == 0
        assert data["checks"]["validate"]["offline"] is True
        assert "PLAN_NOT_AVAILABLE" in {w["code"] for w in data["warnings"]}
        assert data["returned_to_base"] is False
        assert git(repo, "branch", "--show-current") == "my-change"
        recorded = last_checks(repo, "my-change")
        assert recorded is not None
        # The checks ran before the commit: they record the commit they checked from.
        assert recorded["head"] == git(repo, "rev-parse", "HEAD~1")
        assert recorded["validate"]["failed"] == 0

    def test_return_to_base(self, repo: Path, tmp_path: Path) -> None:
        _edit_flow(repo, "My flow", "Renamed")
        result = _run(tmp_path, "change", "finish", "--no-pr", "--return-to-base")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["returned_to_base"] is True
        assert git(repo, "branch", "--show-current") == "main"

    def test_return_to_base_waits_for_a_pull_request(self, repo: Path, tmp_path: Path) -> None:
        # gh is missing: the PR is not opened, so the author stays on the change.
        _edit_flow(repo, "My flow", "Renamed")
        result = _run(tmp_path, "change", "finish", "--return-to-base")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["pull_request"]["status"] == "not_created"
        assert data["returned_to_base"] is False
        assert git(repo, "branch", "--show-current") == "my-change"

    def test_no_open_change_refuses_before_any_check(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git(repo, "checkout", "-q", "main")
        called: list[str] = []
        monkeypatch.setattr(
            "keboola_agent_cli.commands.change.run_change_checks",
            lambda *a, **k: called.append("checks") or (None, None),
        )
        result = _run(tmp_path, "change", "finish", "--no-pr")
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"]["code"] == "CHANGE_REFUSED"
        assert called == []

    def test_checks_respect_the_permission_policy(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import typer

        seen: list[str] = []

        def deny(_ctx: Any, operation: str) -> None:
            seen.append(operation)
            if operation == "sync.validate":
                raise typer.Exit(code=6)

        monkeypatch.setattr("keboola_agent_cli.commands.change.check_cli_operation", deny)
        _edit_flow(repo, "My flow", "Renamed")
        assert _run(tmp_path, "change", "finish", "--no-pr").exit_code == 6
        assert seen == ["sync.validate"]


class TestPullRequestBody:
    def test_plan_goes_into_a_new_pull_request(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return "[]"
            return "https://github.com/acme/kbc/pull/7"

        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        _edit_flow(repo, "My flow", "Renamed")
        service = ChangeService(ConfigStore(config_dir=tmp_path / "cfg"))
        plan = "<!-- kbagent-sync-plan -->\n### kbagent sync plan\n\n**1 change(s) planned**\n"
        result = service.finish(
            repo, plan_markdown=plan, checks={"validate": {"failed": 0}}, return_to_base=True
        )
        assert result["pull_request"]["number"] == 7
        assert result["returned_to_base"] is True
        create = next(c for c in calls if c[:2] == ("pr", "create"))
        body = create[create.index("--body") + 1]
        assert "### kbagent sync plan" in body
        assert "<!-- kbagent-sync-plan -->" not in body  # CI finds its comment by the marker

    def test_long_plan_is_cut(self) -> None:
        text = plan_for_body("<!-- m -->\n" + ("| row |\n" * (PR_BODY_PLAN_LIMIT // 4)))
        assert len(text) < PR_BODY_PLAN_LIMIT + 200
        assert text.endswith("for all of it._")
        assert plan_for_body(None) == ""


class _FakeGitHub:
    def __init__(self, repo: Path) -> None:
        pass

    def open_drift_prs(self) -> list[OpenDriftPr]:
        block = DriftBlock(configs=["keboola.flow/555"], base_versions={"keboola.flow/555": 3})
        other = DriftBlock(configs=["keboola.ex-http/321"], base_versions={})
        return [
            OpenDriftPr(number=42, branch="kbagent-drift/x", url="u42", block=block),
            OpenDriftPr(number=43, branch="kbagent-drift/y", url="u43", block=other),
            OpenDriftPr(number=44, branch="kbagent-drift/z", url="u44", block=None),
        ]


class TestDetail:
    def test_without_gh_shows_local_state_and_a_warning(self, repo: Path, tmp_path: Path) -> None:
        _edit_flow(repo, "My flow", "Renamed")
        result = _run(tmp_path, "change", "detail")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["pull_request"] is None
        assert data["last_checks"] is None
        assert {w["code"] for w in data["warnings"]} == {"GH_STATUS_UNAVAILABLE"}
        assert "change finish" in data["next_step"]

    def test_pull_request_checks_and_overlapping_drift(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pr = [
            {
                "number": 7,
                "url": "https://github.com/acme/kbc/pull/7",
                "state": "OPEN",
                "isDraft": False,
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
            }
        ]
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", lambda _repo, *args: json.dumps(pr))
        monkeypatch.setattr(status_module, "GitHub", _FakeGitHub)
        _edit_flow(repo, "My flow", "Renamed")
        data = json.loads(_run(tmp_path, "change", "detail").stdout)["data"]
        assert data["pull_request"]["checks"] == "failing"
        assert data["overlapping_drift_prs"] == [
            {"number": 42, "url": "u42", "configs": ["keboola.flow/555"]}
        ]
        assert "#42" in data["next_step"]
        assert data["warnings"] == []

    def test_gh_failure_is_a_warning(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_repo: Path, *args: str) -> str:
            raise change_module.KeboolaApiError(
                message="gh exploded", error_code="GIT_COMMAND_FAILED"
            )

        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", broken)
        result = _run(tmp_path, "change", "detail")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert "gh exploded" in data["warnings"][0]["message"]

    def test_human_output_has_next_step(self, repo: Path, tmp_path: Path) -> None:
        result = runner.invoke(app, ["--config-dir", str(tmp_path / "cfg"), "change", "detail"])
        assert result.exit_code == 0, result.output
        assert "Next:" in result.output


class TestReceipt:
    def test_receipt_on_origin_base_names_the_pr(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        receipts = repo / ".keboola" / "receipts"
        receipts.mkdir()
        (receipts / "20261201T100000Z-aaa.json").write_text(
            json.dumps({"prs": [41], "state_persisted": True, "configs": [{}], "errors": []})
        )
        (receipts / "20261202T100000Z-bbb.json").write_text(
            json.dumps(
                {
                    "prs": [{"number": 42}],
                    "state_persisted": False,
                    "configs": [{}, {}],
                    "errors": [{"code": "X"}],
                    "source_commit": "bbb",
                }
            )
        )
        (receipts / "20261203T100000Z-ccc.json").write_text("not json")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "receipts")
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        found = find_receipt(repo, "", "main", 42)
        assert found == {
            "path": ".keboola/receipts/20261202T100000Z-bbb.json",
            "source_commit": "bbb",
            "status": None,
            "state_persisted": False,
            "configs": 2,
            "errors": 1,
        }
        older = find_receipt(repo, "", "main", 41)
        assert older is not None
        assert older["configs"] == 1
        assert find_receipt(repo, "", "main", 99) is None

    def test_no_receipts_folder(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        assert find_receipt(repo, "kbc", "main", 1) is None


class TestHelpers:
    @pytest.mark.parametrize(
        ("rollup", "state"),
        [
            (None, "none"),
            ([], "none"),
            ([{"status": "COMPLETED", "conclusion": "SUCCESS"}], "passing"),
            ([{"status": "IN_PROGRESS", "conclusion": ""}], "pending"),
            ([{"state": "PENDING"}], "pending"),
            ([{"state": "SUCCESS"}, {"state": "ERROR"}], "failing"),
            ([{"status": "COMPLETED", "conclusion": "SKIPPED"}], "passing"),
        ],
    )
    def test_checks_state(self, rollup: Any, state: str) -> None:
        assert checks_state(rollup) == state

    def test_next_step(self) -> None:
        base = {"base_branch": "main", "files_changed": ["x"], "overlapping_drift_prs": []}
        assert "change finish" in next_step({**base, "pull_request": None})
        merged = {**base, "pull_request": {"state": "MERGED"}, "receipt": None}
        assert "git checkout main" in next_step(merged)
        failed_apply = {**merged, "receipt": {"errors": 2}}
        assert "apply reported errors" in next_step(failed_apply)
        assert "closed" in next_step({**base, "pull_request": {"state": "CLOSED"}})
        pending = {**base, "pull_request": {"state": "OPEN", "checks": "pending"}}
        assert "Wait for the pull request checks" in next_step(pending)
        assert "governed" in next_step({**base, "files_changed": [], "pull_request": None})

    def test_record_and_read_checks(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        start_change(repo)
        status_module.record_checks(repo, "my-change", {"validate": {"failed": 0}})
        raw = git(repo, "config", "--get", f"branch.my-change.{CHECKS_KEY}")
        assert "\n" not in raw
        data = last_checks(repo, "my-change")
        assert data is not None
        assert data["validate"] == {"failed": 0}
        assert data["head"] == git(repo, "rev-parse", "HEAD")


class TestHiddenCiCommands:
    def test_ci_only_commands_are_hidden_but_run(self) -> None:
        listing = runner.invoke(app, ["sync", "--help"]).output
        assert " reconcile " not in listing
        assert " drift-merge " not in listing
        assert " doctor " in listing
        assert runner.invoke(app, ["sync", "reconcile", "--help"]).exit_code == 0
        assert runner.invoke(app, ["sync", "drift-merge", "--help"]).exit_code == 0

    def test_context_documents_them_under_ci(self) -> None:
        result = runner.invoke(app, ["context", "sync"])
        assert result.exit_code == 0
        assert "CI-only" in result.output
        assert "sync reconcile" in result.output
