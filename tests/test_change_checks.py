"""`change finish` runs the checks first; `change detail` follows the PR (#1065, W20).

Real git repositories (``pr_mode_repo``); no project is registered, so
``sync validate --changed`` runs offline and no API is called. ``gh`` is
replaced by fakes.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.commands._change_checks import ChangeChecks
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.services import _change_status as status_module
from keboola_agent_cli.services import change_service as change_module
from keboola_agent_cli.services._change_status import (
    CHECKS_KEY,
    PR_BODY_PLAN_LIMIT,
    checks_state,
    cut_markdown,
    find_receipt,
    last_checks,
    next_step,
    plan_for_body,
)
from keboola_agent_cli.services._drift_model import DriftBlock, OpenDriftPr
from keboola_agent_cli.services.change_service import ChangeService
from pr_mode_repo import FLOW_DIR, git, make_repo, start_change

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
    def test_summary_file_and_inline_are_exclusive(self, repo: Path, tmp_path: Path) -> None:
        result = _run(
            tmp_path, "change", "finish", "--summary", "Count orders", "--summary-file", "-"
        )
        assert result.exit_code == 2
        message = json.loads(result.stdout)["error"]["message"]
        assert "--summary" in message and "--summary-file" in message

    def test_summary_file_reaches_the_pr(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _edit_flow(repo, "My flow", "Renamed")
        path = tmp_path / "summary.txt"
        path.write_text("Započítat zaplacenou objednávku.", encoding="utf-8")
        bodies = []

        def github(_repo: Path, *args: str) -> str:
            if args[:2] == ("pr", "create"):
                bodies.append(Path(args[args.index("--body-file") + 1]).read_text())
                return "https://github.com/o/r/pull/7"
            return "[]"

        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", github)
        result = _run(tmp_path, "change", "finish", "--summary-file", str(path))
        assert result.exit_code == 0, result.output
        assert path.read_text() in bodies[0].split("<details>")[0]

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

    def test_clean_change_records_checks_without_a_plan(self, repo: Path, tmp_path: Path) -> None:
        _edit_flow(repo, "My flow", "Renamed")
        result = _run(tmp_path, "change", "finish", "--no-pr")
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)["data"]
        assert data["checks"]["validate"]["failed"] == 0
        assert data["checks"]["validate"]["offline"] is True
        # --no-pr: no pull request body, so no plan is built (it is built after the commit).
        assert data["checks"]["plan"] is None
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
        # It says why it did nothing.
        assert any("Stayed on the change branch" in w["message"] for w in data["warnings"])

    def test_no_open_change_refuses_before_any_check(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git(repo, "checkout", "-q", "main")
        called: list[str] = []
        monkeypatch.setattr(
            "keboola_agent_cli.commands.change.run_change_checks",
            lambda *a, **k: called.append("checks") or ChangeChecks(),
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
        bodies: list[str] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return "[]"
            if args[:2] != ("pr", "create"):
                return ""  # labels (W21) and other calls
            # The body travels as a file (no command-line limit); read it while it exists.
            bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return "https://github.com/acme/kbc/pull/7"

        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        _edit_flow(repo, "My flow", "Renamed")
        service = ChangeService(ConfigStore(config_dir=tmp_path / "cfg"))
        plan = "<!-- kbagent-sync-plan -->\n### kbagent sync plan\n\n**1 change(s) planned**\n"
        seen_tree: list[str] = []

        def provider() -> str:
            # Called after the commit: the change is already committed.
            seen_tree.append(git(repo, "status", "--porcelain"))
            return plan

        result = service.finish(
            repo,
            summary="Run orders hourly for timely reporting.",
            plan_provider=provider,
            checks={"validate": {"failed": 0}},
            return_to_base=True,
        )
        assert result["pull_request"]["number"] == 7
        assert result["returned_to_base"] is True
        create = next(c for c in calls if c[:2] == ("pr", "create"))
        assert "--body" not in create
        assert seen_tree == [""]
        body = bodies[0]
        assert "### kbagent sync plan" in body
        assert "<!-- kbagent-sync-plan -->" not in body  # CI finds its comment by the marker

    def test_long_plan_is_cut_outside_a_table(self) -> None:
        plan = "<!-- m -->\n### plan\n\n" + ("| row |\n" * (PR_BODY_PLAN_LIMIT // 4))
        text = plan_for_body(plan)
        assert len(text) <= PR_BODY_PLAN_LIMIT
        assert text.endswith("for all of it._")
        assert "| row |" not in text  # a cut table is dropped, never left half
        assert plan_for_body(None) == ""

    def test_cut_closes_a_code_fence(self) -> None:
        text = cut_markdown("intro\n```\n" + ("x\n" * 500), 400)
        assert text.count("```") % 2 == 0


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


def _receipt(included: list[int], status: str = "ok", **extra: object) -> str:
    """A receipt in the shape `sync push --change-description` writes (W14)."""
    data = {
        "version": 1,
        "receipt": "x",
        "project_id": 123,
        "directory": ".",
        "source_sha": "abcdef0",
        "included_prs": included,
        "status": status,
        "state_persisted": True,
        "configs": [{}],
        "created": [],
        "errors": [],
    }
    data.update(extra)
    return json.dumps(data)


class TestReceipt:
    def test_receipt_on_origin_base_names_the_pr(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        receipts = repo / ".keboola" / "receipts"
        receipts.mkdir()
        (receipts / "20261201T100000Z-aaaaaaa.json").write_text(_receipt([41]))
        (receipts / "20261202T100000Z-bbbbbbb.json").write_text(
            _receipt(
                [40, 42],
                "partial",
                state_persisted=False,
                configs=[{}, {}],
                errors=[{"error_code": "X"}],
                unknown_outcome=True,
            )
        )
        (receipts / "20261203T100000Z-ccccccc.json").write_text("not json")
        # A name outside the receipt format is never read.
        (receipts / "evil.json").write_text(_receipt([42], "ok"))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "receipts")
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        found = find_receipt(repo, "", "main", 42)
        assert found is not None
        assert found["path"] == ".keboola/receipts/20261202T100000Z-bbbbbbb.json"
        assert found["status"] == "partial"
        assert found["included_prs"] == [40, 42]
        assert found["unknown_outcome"] is True
        assert found["state_persisted"] is False
        assert (found["configs"], found["errors"]) == (2, 1)
        older = find_receipt(repo, "", "main", 41)
        assert older is not None and older["status"] == "ok"
        assert find_receipt(repo, "", "main", 99) is None

    def test_no_receipts_folder(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        assert find_receipt(repo, "kbc", "main", 1) is None

    def test_merged_change_reads_the_keboola_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from pr_mode_repo import register_project

        repo = make_repo(tmp_path)
        start_change(repo)
        store = register_project(tmp_path / "cfg")
        client = MagicMock()
        client.list_branch_metadata.return_value = [
            {"key": "KBC.kbagent.applyReceipt", "value": _receipt([7], "started")}
        ]
        merged = [{"number": 7, "url": "u", "state": "MERGED", "statusCheckRollup": []}]
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", lambda _repo, *a: json.dumps(merged))
        monkeypatch.setattr(status_module, "GitHub", _FakeGitHub)
        service = ChangeService(store, client_factory=lambda url, token: client)
        result = service.detail(repo)
        assert result["apply_record"]["status"] == "started"
        assert result["apply_record"]["included_prs"] == [7]
        assert "APPLY_RECOVERY_REQUIRED" in result["next_step"]

    def test_record_of_another_directory_is_not_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from pr_mode_repo import register_project

        repo = make_repo(tmp_path)
        start_change(repo)
        client = MagicMock()
        other = json.loads(_receipt([7], "started"))
        other["directory"] = "elsewhere"
        client.list_branch_metadata.return_value = [
            {"key": "KBC.kbagent.applyReceipt", "value": json.dumps(other)}
        ]
        merged = [{"number": 7, "url": "u", "state": "MERGED", "statusCheckRollup": []}]
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", lambda _repo, *a: json.dumps(merged))
        monkeypatch.setattr(status_module, "GitHub", _FakeGitHub)
        service = ChangeService(
            register_project(tmp_path / "cfg"), client_factory=lambda url, token: client
        )
        assert service.detail(repo)["apply_record"] is None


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
        partial = {**merged, "receipt": {"status": "partial", "errors": 2}}
        assert "ended 'partial'" in next_step(partial)
        unknown = {**merged, "apply_record": {"status": "ok", "unknown_outcome": True}}
        assert "APPLY_RECOVERY_REQUIRED" in next_step(unknown)
        lost = {**merged, "receipt": {"status": "ok", "state_persisted": False}}
        assert "did not reach git" in next_step(lost)
        assert "closed" in next_step({**base, "pull_request": {"state": "CLOSED"}})
        pending = {**base, "pull_request": {"state": "OPEN", "checks": "pending"}}
        assert "Wait for the pull request checks" in next_step(pending)
        assert "PR-mode commands" in next_step({**base, "files_changed": [], "pull_request": None})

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
        # GitHub Actions forces colour, so Rich wraps every name in ANSI codes;
        # strip them and match whole command names instead of " name ".
        listing = re.sub(r"\x1b\[[0-9;]*m", "", runner.invoke(app, ["sync", "--help"]).output)
        names = set(re.findall(r"[a-z][a-z-]*", listing))
        assert "reconcile" not in names
        assert "drift-merge" not in names
        assert "doctor" in names
        assert runner.invoke(app, ["sync", "reconcile", "--help"]).exit_code == 0
        assert runner.invoke(app, ["sync", "drift-merge", "--help"]).exit_code == 0

    def test_context_documents_them_under_ci(self) -> None:
        result = runner.invoke(app, ["context", "sync"])
        assert result.exit_code == 0
        assert "CI-only" in result.output
        assert "sync reconcile" in result.output


class TestChecksContract:
    """The Devin review fixes: production target, encryption first, one plan switch, masking."""

    def test_plaintext_secret_is_encrypted_not_refused(self, repo: Path, tmp_path: Path) -> None:
        _edit_flow(repo, "parameters: {}", "parameters:\n  '#password': plain-value-123")
        result = _run(tmp_path, "change", "finish", "--dry-run")
        assert result.exit_code == 0, result.output
        plan = json.loads(result.stdout)["data"]
        assert not any("sync validate --changed" in r for r in plan["refusals"])
        validate = plan["checks"]["validate"]
        assert validate["failed"] == 0
        assert validate["will_encrypt"]
        assert "plain-value-123" not in result.stdout

    def test_checks_target_production(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock, patch

        checker = MagicMock()
        checker.validate.return_value = {
            "errors": [],
            "warnings": [],
            "skipped_checks": [],
            "summary": {"configs": 1, "failed": 0, "warnings": 0, "errors": 0},
        }
        _edit_flow(repo, "My flow", "Renamed")
        with patch("keboola_agent_cli.cli.SyncCheckService", return_value=checker):
            _run(tmp_path, "change", "finish", "--dry-run")
        assert checker.validate.call_args.kwargs["branch_override"] == 0

    def test_plan_reads_production_and_is_masked(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        service = MagicMock()
        service.plan.return_value = {
            "changes": [],
            "impact": {"flows": [], "schedules": []},
            "skipped_deletions": [],
            "conflicts": [],
            "remote_changes": [],
            "errors": [{"component_id": "c", "path": "p", "message": "boom s3cr3t-value boom"}],
            "warnings": [],
            "summary": {
                "create": 0, "update": 0, "skipped_deletions": 0, "refused_creates": 0,
                "conflicts": 0, "remote_changes": 0, "remote_only": 0,
                "changes_what_runs": 0, "errors": 1,
            },
        }  # fmt: skip
        checks = ChangeChecks(
            record={"warnings": []},
            service=service,
            alias="demo",
            root=tmp_path,
            secrets=frozenset({"s3cr3t-value"}),
            in_body=True,
        )
        text = checks.plan()
        assert text is not None
        assert "s3cr3t-value" not in text and "***" in text
        assert service.plan.call_args.kwargs["branch_override"] == 0

    def test_ci_plan_comment_keeps_the_plan_out_of_the_body(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        service = MagicMock()
        record: dict[str, Any] = {"warnings": []}
        checks = ChangeChecks(record=record, service=service, alias="demo", root=tmp_path)
        assert checks.plan() is None
        assert record["plan_in_body"] is False
        service.plan.assert_not_called()

    def test_plan_comment_switch_is_read_from_the_check_workflow(self, tmp_path: Path) -> None:
        from keboola_agent_cli.services.sync_ci_service import ci_init
        from keboola_agent_cli.sync.ci_templates import plan_comments_enabled

        repo = make_repo(tmp_path)
        assert plan_comments_enabled(repo) is False  # no workflow: no plan anywhere
        ci_init(repo, kbagent_version="1.5.0")
        assert plan_comments_enabled(repo) is True
        ci_init(repo, kbagent_version="1.5.0", plan_comment=False, force=True)
        assert plan_comments_enabled(repo) is False


class TestSecretMasking:
    def test_values_under_secret_keys_are_collected(self, tmp_path: Path) -> None:
        from keboola_agent_cli.sync.secrets import mask_secret_values, plaintext_secret_values

        cfg = tmp_path / "main" / "x" / "_config.yml"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(
            "parameters:\n  '#password': hunter2-long\n  nested:\n    '#k': [abcd-1]\n"
            "  '#done': KBC::ProjectSecure::xyz\n  '#s': ab\n  user: visible-name\n"
        )
        broken = tmp_path / "main" / "y" / "_config.yml"
        broken.parent.mkdir(parents=True)
        broken.write_text("parameters:\n  '#token': raw-token-9\n  bad: [\n")
        values = plaintext_secret_values(tmp_path)
        assert values == {"hunter2-long", "abcd-1", "raw-token-9"}
        text = "x hunter2-long y raw-token-9 visible-name"
        assert mask_secret_values(text, values) == "x *** y *** visible-name"


class TestOverlapFindingsAreNamed:
    # The finding's own message names the config and its way out (#1065 b5 D2).
    @pytest.mark.parametrize(
        ("code", "hint"),
        [
            ("OVERLAPS_OPEN_DRIFT", "m (OVERLAPS_OPEN_DRIFT)"),
            ("REMOTE_CHANGED_SINCE_BASE", "m (REMOTE_CHANGED_SINCE_BASE)"),
        ],
    )
    def test_finish_names_the_overlap(
        self, repo: Path, tmp_path: Path, code: str, hint: str
    ) -> None:
        from unittest.mock import MagicMock, patch

        checker = MagicMock()
        checker.validate.return_value = {
            "errors": [{"code": code, "path": "other/keboola.flow/my-flow", "message": "m"}],
            "warnings": [],
            "skipped_checks": [],
            "summary": {"configs": 1, "failed": 1, "warnings": 0, "errors": 1},
        }
        _edit_flow(repo, "My flow", "Renamed")
        base = git(repo, "rev-parse", "HEAD")
        with patch("keboola_agent_cli.cli.SyncCheckService", return_value=checker):
            result = _run(tmp_path, "change", "finish", "--no-pr")
        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "CHANGE_REFUSED"
        assert code in error["message"] and hint in error["message"]
        assert error["details"]["codes"] == [code]
        assert git(repo, "rev-parse", "HEAD") == base
