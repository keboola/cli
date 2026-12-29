"""ChangeService: the PR-mode change lifecycle in a real temporary git repo (#1065)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
import yaml

from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.services import change_service as change_module
from keboola_agent_cli.services.change_service import ChangeService, compare_url
from keboola_agent_cli.sync import git_change
from pr_mode_repo import FLOW_DIR, PROJECT_ID, git, make_repo, register_project


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


@pytest.fixture
def client() -> MagicMock:
    mock = MagicMock()
    mock.__enter__.return_value = mock
    return mock


@pytest.fixture
def service(tmp_path: Path, client: MagicMock) -> ChangeService:
    store = register_project(tmp_path / "cfg")
    return ChangeService(config_store=store, client_factory=lambda url, token: client)


@pytest.fixture(autouse=True)
def _no_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches the real gh; tests that need it patch the seam."""
    monkeypatch.setattr(change_module, "_gh_available", lambda: False)


def _edit_flow(repo: Path, name: str = "Renamed") -> None:
    path = repo / FLOW_DIR / "_config.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["name"] = name
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


class TestStart:
    def test_creates_branch_from_base_and_records_the_change(
        self, service: ChangeService, repo: Path
    ) -> None:
        base = git(repo, "rev-parse", "main")
        result = service.create(repo, "Run the orders flow hourly")

        assert result["branch"] == "run-the-orders-flow-hourly"
        assert git_change.current_branch(repo) == "run-the-orders-flow-hourly"
        change = git_change.open_change(repo)
        assert change is not None
        assert change.title == "Run the orders flow hourly"
        assert change.base_commit == base

    def test_dash_title_is_invalid_and_no_env_var_is_read(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # KBAGENT_CHANGE was removed (owner decision 6): set, it must have no effect.
        monkeypatch.setenv("KBAGENT_CHANGE", "From the environment")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "-")
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert service.create(repo, "From the argument")["title"] == "From the argument"

    def test_dry_run_creates_nothing(self, service: ChangeService, repo: Path) -> None:
        plan = service.create(repo, "Planned change", dry_run=True)
        assert plan["status"] == "dry_run"
        assert plan["branch"] == "planned-change"
        assert git_change.current_branch(repo) == "main"
        assert git(repo, "branch", "--list", "planned-change") == ""

    def test_invalid_base_branch_name_is_config_error(
        self, service: ChangeService, repo: Path
    ) -> None:
        path = repo / ".keboola" / "manifest.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["gitBranching"]["defaultBranch"] = "--upload-pack=x"
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ConfigError, match="not a valid git branch name"):
            service.create(repo, "X")

    def test_rename_from_outside_the_tree_is_dirty_outside(
        self, service: ChangeService, repo: Path
    ) -> None:
        git(repo, "mv", "README.md", "main/README.md")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "X")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "README.md" in exc.value.details["paths"]

    def test_branch_name_collision_gets_suffix(self, service: ChangeService, repo: Path) -> None:
        git(repo, "branch", "fix-it")
        assert service.create(repo, "Fix it!")["branch"] == "fix-it-2"

    def test_refuses_inside_a_change(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "First")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "Second")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "First" in exc.value.message

    def test_refuses_detached_head(self, service: ChangeService, repo: Path) -> None:
        git(repo, "checkout", "-q", "--detach")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "X")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_refuses_dirty_files_outside_the_sync_tree(
        self, service: ChangeService, repo: Path
    ) -> None:
        (repo / "README.md").write_text("edited\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "X")
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "README.md" in exc.value.details["paths"]
        assert git_change.current_branch(repo) == "main"

    def test_dirty_sync_files_come_along(self, service: ChangeService, repo: Path) -> None:
        _edit_flow(repo)
        service.create(repo, "Carry")
        assert "Renamed" in (repo / FLOW_DIR / "_config.yml").read_text(encoding="utf-8")

    def test_empty_title_is_invalid(self, service: ChangeService, repo: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "   ")
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_not_a_pr_mode_tree(self, tmp_path: Path, service: ChangeService) -> None:
        plain = make_repo(tmp_path / "plain", pr_mode=False)
        with pytest.raises(ConfigError, match="sync init --pr-mode"):
            service.create(plain, "X")

    def test_dev_branch_failure_is_a_warning_not_a_lost_change(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keboola_agent_cli.services.sync_service import SyncService

        def _fail(*_args: Any, **_kwargs: Any) -> None:
            raise ConfigError("stack unreachable")

        monkeypatch.setattr(SyncService, "branch_link", _fail)
        result = service.create(repo, "With branch", with_dev_branch=True)
        assert git_change.open_change(repo) is not None
        assert "sync branch-link" in result["warnings"][0]["message"]
        assert result["warnings"][0]["code"] == "DEV_BRANCH_NOT_LINKED"


class TestStatus:
    def test_no_change_open(self, service: ChangeService, repo: Path) -> None:
        result = service.detail(repo)
        assert result["open"] is False
        assert result["branch"] == "main"

    def test_lists_changed_files_and_configs(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Edit")
        _edit_flow(repo)
        (repo / "README.md").write_text("not part of the change\n", encoding="utf-8")
        result = service.detail(repo)
        assert result["files_changed"] == [f"{FLOW_DIR}/_config.yml"]
        assert result["configs_changed"][0]["config_id"] == "555"


class TestFinish:
    @pytest.mark.parametrize("summary", [None, " ", "ghp_" + "x" * 24])
    def test_summary_checked_before_commit(
        self,
        service: ChangeService,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        summary: str | None,
    ) -> None:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", MagicMock(return_value="[]"))
        service.create(repo, "Orders")
        _edit_flow(repo)
        with pytest.raises(KeboolaApiError, match="--summary"):
            service.finish(repo, summary=summary)
        assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")
        assert not git(repo, "ls-remote", "origin", "orders")

    def test_deletion_and_summary_update(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bodies: list[str] = []

        def github(_repo: Path, *args: str) -> str:
            if args[:2] == ("pr", "list"):
                return json.dumps(
                    [
                        {
                            "body": bodies[-1] + "\nReviewer note",
                            "number": 7,
                            "url": "https://github.com/o/r/pull/7",
                        }
                    ]
                    if bodies
                    else []
                )
            if "--body-file" in args:
                bodies.append(Path(args[args.index("--body-file") + 1]).read_text())
                if args[1] == "create":
                    assert args[args.index("--title") + 1] == "Orders"
                return "https://github.com/o/r/pull/7"
            return ""

        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        monkeypatch.setattr(change_module, "_run_gh", github)
        service.create(repo, "Orders", actor="assisted:claude:padak")
        (repo / FLOW_DIR / "_config.yml").unlink()
        service.finish(repo, summary="Retire <b>old</b> @team")
        visible = bodies[0].split("<details>")[0]
        assert "My flow — deleted" in visible and "claude (assisted)" in visible
        assert "<b>" not in visible and "@team" not in visible
        service.finish(repo, summary="Stop duplicate orders.")
        assert "Retire" not in bodies[1] and "Stop duplicate orders." in bodies[1]
        assert bodies[1].endswith("Reviewer note") and "My flow — deleted" in bodies[1]

    def test_commits_only_the_sync_tree_and_pushes(
        self, service: ChangeService, repo: Path
    ) -> None:
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, no_pr=True)

        assert result["committed"] is True
        assert git(repo, "log", "-1", "--format=%s") == "Rename flow"
        assert git(repo, "ls-remote", "origin", "rename-flow")
        assert git(repo, "status", "--porcelain") == ""

    def test_owners_and_codeowners_are_part_of_the_change(
        self, service: ChangeService, repo: Path
    ) -> None:
        """#1065 E2E D1: `sync init --pr-mode` writes OWNERS.yml; a change carries and commits it."""
        from keboola_agent_cli.sync.owners import EXAMPLE_OWNERS

        (repo / "OWNERS.yml").write_text(EXAMPLE_OWNERS, encoding="utf-8")
        (repo / ".github").mkdir()
        (repo / ".github" / "CODEOWNERS").write_text("/OWNERS.yml @team\n", encoding="utf-8")
        receipts = repo / ".keboola" / "receipts"
        receipts.mkdir()
        (receipts / "r.json").write_text("{}\n", encoding="utf-8")

        service.create(repo, "Owners")  # used to refuse: "Uncommitted files outside ..."
        assert "OWNERS.yml" in service.detail(repo)["files_changed"]
        result = service.finish(repo, no_pr=True)

        assert result["committed"] is True
        committed = git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
        assert {"OWNERS.yml", ".github/CODEOWNERS", ".keboola/receipts/r.json"} <= set(committed)
        assert git(repo, "status", "--porcelain") == ""
        # #1081 review NB-2: the result says the change edits who must review.
        (warning,) = [w for w in result["warnings"] if w["code"] == "OWNERSHIP_FILES_CHANGED"]
        assert warning["files"] == [".github/CODEOWNERS", "OWNERS.yml"]

    def test_pr_body_names_ownership_files(self) -> None:
        body = change_module._pr_body("T", [], None, [".github/CODEOWNERS"])
        assert "**Changes who must review: OWNERS.yml / CODEOWNERS" in body.split("<details>")[0]
        assert "Changes who must review" not in change_module._pr_body("T", [], None, [])

    def test_only_the_honoured_codeowners_is_part_of_a_change(
        self, service: ChangeService, repo: Path
    ) -> None:
        (repo / ".github").mkdir()
        (repo / ".github" / "CODEOWNERS").write_text("* @team\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "codeowners")
        (repo / "docs").mkdir()
        (repo / "docs" / "CODEOWNERS").write_text("* @other\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.create(repo, "Stray")  # GitHub ignores docs/ here: not a change's file
        assert exc.value.details["paths"] == ["docs/CODEOWNERS"]

    def test_finish_without_ownership_edits_has_no_warning(
        self, service: ChangeService, repo: Path
    ) -> None:
        service.create(repo, "Rename")
        _edit_flow(repo)
        result = service.finish(repo, no_pr=True)
        assert not [w for w in result["warnings"] if w["code"] == "OWNERSHIP_FILES_CHANGED"]

    def test_owners_edit_alone_is_committed(self, service: ChangeService, repo: Path) -> None:
        (repo / "OWNERS.yml").write_text("version: 1\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "owners")
        service.create(repo, "Owners edit")
        (repo / "OWNERS.yml").write_text("version: 1\nteams: {}\n", encoding="utf-8")
        result = service.finish(repo, no_pr=True)
        assert result["committed"] is True
        # The regenerated CODEOWNERS block rides along (live retest N1).
        assert git(repo, "show", "--name-only", "--format=", "HEAD").splitlines() == [
            ".github/CODEOWNERS",
            "OWNERS.yml",
        ]

    def test_refuses_dirty_files_outside(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        (repo / "notes.txt").write_text("x", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"

    def test_refinish_reuses_commit_and_pull_request(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        calls: list[tuple[str, ...]] = []
        prs: list[dict[str, Any]] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            calls.append(args)
            if args[:2] == ("pr", "list"):
                return json.dumps(prs)
            if args[:2] == ("pr", "create"):
                prs.append({"number": 7, "url": "https://github.com/o/r/pull/7"})
                return "https://github.com/o/r/pull/7"
            return ""

        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        first = service.finish(repo, draft=True, summary="Use the new name to avoid confusion.")
        second = service.finish(repo)

        assert first["pull_request"] == {
            "status": "created",
            "url": "https://github.com/o/r/pull/7",
            "number": 7,
            "labels": ["area:other", "kbagent-change"],
        }
        assert second["committed"] is False
        assert second["pull_request"]["status"] == "exists"
        creates = [c for c in calls if c[:2] == ("pr", "create")]
        assert len(creates) == 1
        assert "--draft" in creates[0]
        assert git(repo, "rev-list", "--count", "main..HEAD") == "1"

    def test_without_gh_prints_compare_url(self, service: ChangeService, repo: Path) -> None:
        git(repo, "remote", "set-url", "origin", "git@github.com:acme/data.git")
        git(repo, "remote", "set-url", "--push", "origin", str(repo.parent / "origin.git"))
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo)
        assert result["pull_request"]["status"] == "not_created"
        assert result["pull_request"]["url"] == (
            "https://github.com/acme/data/compare/main...rename-flow?expand=1"
        )
        assert "gh" in result["warnings"][0]["message"]
        assert result["warnings"][0]["code"] == "GH_PR_NOT_OPENED"

    def test_dry_run_prints_the_plan_and_changes_nothing(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        service.create(repo, "Plan")
        path = repo / FLOW_DIR / "_config.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["parameters"] = {"#token": "plain-value"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        plan = service.finish(repo, dry_run=True)
        assert plan["status"] == "dry_run"
        assert plan["files_to_commit"] == [f"{FLOW_DIR}/_config.yml"]
        assert plan["secrets_to_encrypt_in"] == [f"{FLOW_DIR}/_config.yml"]
        assert plan["refusals"] == []
        assert plan["push"] == "origin plan"
        client.encrypt_values.assert_not_called()
        assert "plain-value" in path.read_text(encoding="utf-8")
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"

    def test_nothing_to_finish(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Empty")
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_refuses_without_an_open_change(self, service: ChangeService, repo: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED

    def test_encrypts_plaintext_secrets_before_commit(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        client.encrypt_values.return_value = {"#parameters.#token": "KBC::ProjectSecure::abc"}
        service.create(repo, "Add secret")
        path = repo / FLOW_DIR / "_config.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["parameters"] = {"#token": "plain-value"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

        result = service.finish(repo, no_pr=True)

        assert result["secrets_encrypted_in"] == [f"{FLOW_DIR}/_config.yml"]
        client.encrypt_values.assert_called_once()
        assert client.encrypt_values.call_args.kwargs["project_id"] == PROJECT_ID
        assert client.encrypt_values.call_args.kwargs["component_id"] == "keboola.flow"
        committed = git(repo, "show", f"HEAD:{FLOW_DIR}/_config.yml")
        assert "plain-value" not in committed
        assert "KBC::ProjectSecure::abc" in committed

    def test_manual_commit_with_plaintext_is_refused_before_push(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        client.encrypt_values.return_value = {"#parameters.#token": "KBC::ProjectSecure::abc"}
        service.create(repo, "Secret")
        path = repo / FLOW_DIR / "_config.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["parameters"] = {"#token": "plain-value"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "by hand")

        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)

        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "plain-value" not in exc.value.message
        assert "git reset --soft" in exc.value.message
        finding = exc.value.details["findings"][0]
        assert finding["file"] == f"{FLOW_DIR}/_config.yml"
        assert finding["keys"] == ["parameters.#token"]
        assert git(repo, "ls-remote", "origin") == ""

        # The documented way out: squash, then finish again.
        change = git_change.open_change(repo)
        assert change is not None
        git(repo, "reset", "--soft", change.base_commit)
        assert service.finish(repo, no_pr=True)["pushed"] is True

    def test_non_string_secret_is_refused(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Port")
        path = repo / FLOW_DIR / "_config.yml"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "parameters: {}", "parameters:\n  '#port': 5432"
            ),
            encoding="utf-8",
        )
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert exc.value.details["keys"] == ["parameters.#port"]
        assert "5432" not in exc.value.message

    def test_unparseable_config_is_a_structured_error(
        self, service: ChangeService, repo: Path
    ) -> None:
        service.create(repo, "Broken")
        (repo / FLOW_DIR / "_config.yml").write_text("a: [unclosed\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.SYNC_LOCAL_FILE_INVALID

    def test_gh_failure_after_push_is_a_warning(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)

        def failing_gh(_repo: Path, *args: str) -> str:
            if args[:2] == ("pr", "list"):
                return "[]"
            return ""  # gh printed nothing

        monkeypatch.setattr(change_module, "_run_gh", failing_gh)
        git(repo, "remote", "set-url", "origin", "https://github.com/acme/data.git")
        git(repo, "remote", "set-url", "--push", "origin", str(repo.parent / "origin.git"))
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, summary="Use the new name to avoid confusion.")
        assert result["pushed"] is True
        assert result["pull_request"]["status"] == "not_created"
        assert "compare/main...rename-flow" in result["warnings"][0]["message"]
        assert result["warnings"][0]["code"] == "GH_PR_NOT_OPENED"

    def test_encryption_failure_commits_nothing(
        self, service: ChangeService, repo: Path, client: MagicMock
    ) -> None:
        client.encrypt_values.side_effect = RuntimeError("down")
        service.create(repo, "Add secret")
        path = repo / FLOW_DIR / "_config.yml"
        path.write_text(
            path.read_text(encoding="utf-8").replace("parameters: {}", "parameters:\n  '#pw': x"),
            encoding="utf-8",
        )
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.ENCRYPTION_FAILED
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"


class TestAbort:
    def test_returns_to_base_and_deletes_branch(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Throw away")
        _edit_flow(repo)
        (repo / FLOW_DIR / "new.txt").write_text("x", encoding="utf-8")
        result = service.delete(repo)

        assert result["status"] == "deleted"
        assert git_change.current_branch(repo) == "main"
        assert git(repo, "branch", "--list", "throw-away") == ""
        assert git(repo, "status", "--porcelain") == ""
        assert result["remote_branch_kept"] is False

    def test_keeps_work_that_predates_the_change(self, service: ChangeService, repo: Path) -> None:
        _edit_flow(repo, "Edited before the change")
        service.create(repo, "Throw away")
        with pytest.raises(KeboolaApiError) as exc:
            service.delete(repo)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert exc.value.details["paths"] == [f"{FLOW_DIR}/_config.yml"]
        assert "Edited before" in (repo / FLOW_DIR / "_config.yml").read_text("utf-8")

    def test_keeps_direct_writes_log(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Throw away")
        log = repo / ".keboola" / "direct-writes.log"
        log.write_text("2026-12-03T00:00:00Z\tconfig update\tincident\tTester\n", "utf-8")
        _edit_flow(repo)
        result = service.delete(repo)
        assert log.read_text("utf-8").startswith("2026-12-03")
        assert ".keboola/direct-writes.log" not in result["files_discarded"]

    def test_dry_run_changes_nothing(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Throw away")
        _edit_flow(repo)
        plan = service.delete(repo, dry_run=True)
        assert plan["status"] == "dry_run"
        assert plan["files_discarded"] == [f"{FLOW_DIR}/_config.yml"]
        assert git_change.current_branch(repo) == "throw-away"
        assert "Renamed" in (repo / FLOW_DIR / "_config.yml").read_text("utf-8")

    def test_branch_delete_failure_names_the_leftover_branch(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service.create(repo, "Throw away")
        real_run = git_change.run

        def run(cwd: Path, *args: str, **kwargs: Any) -> Any:
            if args[:2] == ("branch", "-D"):
                raise KeboolaApiError("boom", error_code=ErrorCode.GIT_COMMAND_FAILED)
            return real_run(cwd, *args, **kwargs)

        monkeypatch.setattr(git_change, "run", run)
        with pytest.raises(KeboolaApiError) as exc:
            service.delete(repo)
        assert "git branch -D throw-away" in exc.value.message
        assert git_change.current_branch(repo) == "main"

    def test_keeps_unrelated_work(self, service: ChangeService, repo: Path) -> None:
        service.create(repo, "Throw away")
        (repo / "README.md").write_text("mine\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            service.delete(repo)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert (repo / "README.md").read_text(encoding="utf-8") == "mine\n"


class TestGitHelpers:
    @pytest.mark.parametrize(
        ("title", "slug"),
        [
            ("Run orders hourly!", "run-orders-hourly"),
            ("   ", "change"),
            ("Ünïcode ok", "n-code-ok"),
        ],
    )
    def test_slugify(self, title: str, slug: str) -> None:
        assert git_change.slugify(title) == slug

    @pytest.mark.parametrize(
        "remote",
        [
            "git@github.com:acme/data.git",
            "https://github.com/acme/data",
            "https://github.com/acme/data.git",
        ],
    )
    def test_compare_url(self, remote: str) -> None:
        assert compare_url(remote, "main", "x") == (
            "https://github.com/acme/data/compare/main...x?expand=1"
        )

    def test_git_env_never_prompts_and_ignores_repo_overrides(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
        monkeypatch.setenv("GIT_WORK_TREE", "/elsewhere")
        monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
        env = git_change.git_env()
        assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GH_PROMPT_DISABLED"] == "1"
        assert env["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes"

    @pytest.mark.parametrize(
        ("data", "keys"),
        [
            ({"#a": "x", "b": {"#c": 1, "#d": "KBC::ProjectSecure::y"}}, ["#a", "b.#c"]),
            ({"values": [{"name": "#v", "value": True}]}, ["values.[0].#v"]),
            ({"#e": None}, ["#e"]),
        ],
    )
    def test_secret_paths_cover_every_type(self, data: Any, keys: list[str]) -> None:
        from keboola_agent_cli.services.change_service import secret_paths

        assert secret_paths(data) == keys

    def test_compare_url_unknown_host(self) -> None:
        assert compare_url("https://gitlab.com/acme/data.git", "main", "x") is None


class TestFinishLabels:
    """W21: every PR `change finish` opens is labelled kbagent-change + area:*."""

    def _gh(
        self, monkeypatch: pytest.MonkeyPatch, fail_on: tuple[str, ...] | None = None
    ) -> list[tuple[str, ...]]:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        calls: list[tuple[str, ...]] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            calls.append(args)
            if fail_on and args[: len(fail_on)] == fail_on:
                raise KeboolaApiError(
                    message="gh: HTTP 403", status_code=0, error_code=ErrorCode.GIT_COMMAND_FAILED
                )
            if args[:2] == ("pr", "list"):
                return "[]"
            if args[:2] == ("pr", "create"):
                return "https://github.com/o/r/pull/9"
            return ""

        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        return calls

    def test_labels_are_created_then_added(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._gh(monkeypatch)
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, summary="Use the new name to avoid confusion.")

        assert result["pull_request"]["labels"] == ["area:other", "kbagent-change"]
        created = [c[2] for c in calls if c[:2] == ("label", "create")]
        assert created == ["area:other", "kbagent-change"]
        edit = next(c for c in calls if c[:2] == ("pr", "edit"))
        assert edit == ("pr", "edit", "9", "--add-label", "area:other,kbagent-change")
        # The edit comes after the PR exists.
        assert calls.index(edit) > calls.index(next(c for c in calls if c[:2] == ("pr", "create")))

    def test_label_created_by_a_concurrent_run_is_fine(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(change_module, "_gh_available", lambda: True)
        edits: list[tuple[str, ...]] = []

        def fake_gh(_repo: Path, *args: str) -> str:
            if args[:2] == ("label", "create"):
                raise KeboolaApiError(
                    message="'gh label create' failed",
                    status_code=0,
                    error_code=ErrorCode.GIT_COMMAND_FAILED,
                    details={"stderr": 'label with name "kbagent-change" already exists'},
                )
            if args[:2] == ("pr", "list"):
                return "[]"
            if args[:2] == ("pr", "edit"):
                edits.append(args)
            return "https://github.com/o/r/pull/9"

        monkeypatch.setattr(change_module, "_run_gh", fake_gh)
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, summary="Use the new name to avoid confusion.")
        assert result["warnings"] == []
        assert len(edits) == 1

    def test_failed_labelling_is_a_warning_and_the_pr_stays(
        self, service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._gh(monkeypatch, fail_on=("pr", "edit"))
        service.create(repo, "Rename flow")
        _edit_flow(repo)
        result = service.finish(repo, summary="Use the new name to avoid confusion.")
        assert result["pull_request"]["status"] == "created"
        assert result["pull_request"]["labels"] == []
        assert [w["code"] for w in result["warnings"]] == ["GH_LABELS_NOT_SET"]


class TestFinishCodeowners:
    """#1065 live retest N1: `change finish` keeps CODEOWNERS in step with OWNERS.yml."""

    OWNERS: ClassVar[dict[str, Any]] = {
        "version": 1,
        "teams": {"platform": {"github": ["@acme/platform"]}},
        "rules": [{"component": "keboola.flow", "team": "platform"}],
    }

    def _owned_repo(self, service: ChangeService, repo: Path) -> None:
        from keboola_agent_cli.services._sync_owners import generate_codeowners, local_tree_configs
        from keboola_agent_cli.services.sync_service import SyncService
        from keboola_agent_cli.sync.manifest import load_manifest

        (repo / "OWNERS.yml").write_text(yaml.safe_dump(self.OWNERS), encoding="utf-8")
        manifest = load_manifest(repo)
        sync = SyncService(config_store=service._config_store)
        generate_codeowners(repo, manifest, local_tree_configs(sync, manifest, repo))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "owners")

    def _new_flow(self, repo: Path) -> None:
        source = (repo / FLOW_DIR / "_config.yml").read_text(encoding="utf-8")
        new = repo / "main" / "other" / "keboola.flow" / "second"
        new.mkdir(parents=True)
        body = source.replace("name: My flow", "name: Second").replace("  config_id: '555'\n", "")
        (new / "_config.yml").write_text(body, encoding="utf-8")

    def test_a_new_config_a_component_rule_matches_updates_codeowners(
        self, service: ChangeService, repo: Path
    ) -> None:
        self._owned_repo(service, repo)
        service.create(repo, "Second flow")
        self._new_flow(repo)
        result = service.finish(repo, no_pr=True)

        assert result["codeowners"]["status"] == "written"
        committed = git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
        assert ".github/CODEOWNERS" in committed
        text = (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        assert "/main/other/keboola.flow/second/" in text
        codes = [w["code"] for w in result["warnings"]]
        assert "OWNERSHIP_FILES_CHANGED" in codes
        assert git(repo, "status", "--porcelain") == ""

    def test_unchanged_codeowners_is_not_reported(self, service: ChangeService, repo: Path) -> None:
        self._owned_repo(service, repo)
        service.create(repo, "Rename")
        _edit_flow(repo)
        result = service.finish(repo, no_pr=True)
        assert result["codeowners"]["status"] == "unchanged"
        assert not [w for w in result["warnings"] if w["code"] == "OWNERSHIP_FILES_CHANGED"]

    def test_dry_run_reports_the_regeneration_and_writes_nothing(
        self, service: ChangeService, repo: Path
    ) -> None:
        self._owned_repo(service, repo)
        before = (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        service.create(repo, "Second flow")
        self._new_flow(repo)
        plan = service.finish(repo, no_pr=True, dry_run=True)
        assert plan["codeowners"]["status"] == "would_change"
        assert ".github/CODEOWNERS" in plan["files_to_commit"]
        assert [w["code"] for w in plan["warnings"]] == ["OWNERSHIP_FILES_CHANGED"]
        assert (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8") == before

    def test_an_owners_file_that_cannot_be_rendered_refuses(
        self, service: ChangeService, repo: Path
    ) -> None:
        (repo / "OWNERS.yml").write_text("version: 9\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "broken owners")
        service.create(repo, "Rename")
        _edit_flow(repo)
        with pytest.raises(KeboolaApiError) as exc:
            service.finish(repo, no_pr=True)
        assert exc.value.error_code == ErrorCode.CHANGE_REFUSED
        assert "CODEOWNERS could not be regenerated" in exc.value.message
        assert git(repo, "rev-list", "--count", "main..HEAD") == "0"


@pytest.mark.parametrize("history", [False, True])
def test_credential_guard_finish(service: ChangeService, repo: Path, history: bool) -> None:
    service.create(repo, "Unmarked value")
    path = repo / FLOW_DIR / "script.py"
    value = "901-55555-" + "SyntheticTestOnly" * 2
    path.write_text(f"data = '{value}'")
    if history:
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "intermediate")
        path.write_text("data = None")
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(KeboolaApiError) as err:
        service.finish(repo, no_pr=True)
    assert err.value.error_code == ErrorCode.CHANGE_REFUSED
    assert "script.py" in str(err.value.message)
    assert value not in str(err.value.details) + err.value.message
    if not history:
        assert git(repo, "rev-parse", "HEAD") == before


def test_credential_guard_malformed_yaml_redacted(repo: Path, service: ChangeService) -> None:
    service.create(repo, "Broken")
    path = repo / FLOW_DIR / "_config.yml"
    path.write_text("parameters: [password: synthetic-secret\n")
    with pytest.raises(KeboolaApiError) as err:
        service.finish(repo, no_pr=True)
    assert err.value.error_code == ErrorCode.SYNC_LOCAL_FILE_INVALID
    assert "synthetic-secret" not in str(err.value)


@pytest.mark.parametrize("filename", ["_config.yml", "pyproject.toml", "_description.md"])
@pytest.mark.parametrize("history", [False, True])
def test_credential_guard_companions(
    service: ChangeService, repo: Path, history: bool, filename: str
) -> None:
    service.create(repo, "Companion")
    path = repo / FLOW_DIR / filename
    raw = 'dependencies = ["demo @ https://user:synthetic@vendor.test/p"]'
    if filename == "_config.yml":
        data = yaml.safe_load(path.read_text())
        data["parameters"] = {"#container": {"password": "synthetic"}}
        raw = yaml.safe_dump(data)
    path.write_text(raw)
    if history:
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "intermediate")
        path.unlink()
    with pytest.raises(KeboolaApiError) as err:
        service.finish(repo, no_pr=True)
    assert filename in err.value.message and "synthetic" not in err.value.message


@pytest.mark.parametrize("normalize", ["true", "false"])
def test_credential_guard_crlf(service: ChangeService, repo: Path, normalize: str) -> None:
    import hashlib

    git(repo, "config", "core.autocrlf", normalize)
    service.create(repo, "CRLF")
    path = repo / FLOW_DIR / "script.py"
    path.write_bytes(b"password = 'synthetic'\r\n")
    policy = {
        "file": path.relative_to(repo).as_posix(),
        "key": "/code",
        "sha256": hashlib.sha256(
            path.read_bytes().replace(b"\r\n", b"\n") if normalize == "true" else path.read_bytes()
        ).hexdigest(),
        "reason": "public example",
    }
    (repo / ".keboola" / "credential-allow.json").write_text(json.dumps([policy]))
    assert service.finish(repo, no_pr=True)["pushed"]
    assert service.finish(repo, no_pr=True)["pushed"]


def test_credential_guard_head_race(
    service: ChangeService, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.create(repo, "Race")
    _edit_flow(repo)
    original = git_change.run

    def race(cwd: Path, *args: str, **kwargs: Any) -> Any:
        if args[:2] == ("remote", "get-url"):
            (repo / FLOW_DIR / "script.py").write_text("password='synthetic'")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "concurrent")
        return original(cwd, *args, **kwargs)

    monkeypatch.setattr(git_change, "run", race)
    with pytest.raises(KeboolaApiError):
        service.finish(repo, no_pr=True)
    assert not git(repo, "ls-remote", "origin", "race")


def test_credential_guard_finish_unrelated(service: ChangeService, repo: Path) -> None:
    path = repo / FLOW_DIR / "script.py"
    path.write_text("password='synthetic-hidden'")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "legacy")
    service.create(repo, "Unrelated")
    (path.parent / "other.py").write_text("print(1)")
    service.finish(repo, no_pr=True)


def test_credential_guard_encrypted_fixture(
    service: ChangeService, repo: Path, client: MagicMock
) -> None:
    import hashlib

    client.encrypt_values.return_value = {"#parameters.#token": "KBC::ProjectSecure::abc"}
    service.create(repo, "Fixture with encrypted field")
    path = repo / FLOW_DIR / "_config.yml"
    data = yaml.safe_load(path.read_text())
    data["parameters"] = {"#token": "synthetic-private", "password": "synthetic-public"}
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    policy = repo / ".keboola" / "credential-allow.json"

    def approve() -> None:
        policy.write_text(
            json.dumps(
                [
                    {
                        "file": path.relative_to(repo).as_posix(),
                        "key": "/parameters/password",
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        "reason": "public demo",
                    }
                ]
            )
        )

    approve()
    head = git(repo, "rev-parse", "HEAD")
    approval = policy.read_bytes()
    with pytest.raises(KeboolaApiError) as err:
        service.finish(repo, no_pr=True)
    assert git(repo, "rev-parse", "HEAD") == head
    assert policy.read_bytes() == approval and "synthetic-private" not in path.read_text()
    assert "SHA-256" in err.value.message and "/parameters/password" in err.value.message
    assert "synthetic-" not in err.value.message + str(err.value.details)
    approve()
    assert service.finish(repo, no_pr=True)["pushed"]
    client.encrypt_values.assert_called_once()


def test_guard_round6_merge_main(service: ChangeService, repo: Path) -> None:
    service.create(repo, "Unrelated")
    _edit_flow(repo)
    git(repo, "commit", "-qam", "ours")
    branch = git(repo, "branch", "--show-current").strip()
    git(repo, "checkout", "-q", "main")
    (repo / FLOW_DIR / "other.py").write_text("password='public-example'")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "legacy drift")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", branch)
    git(repo, "merge", "--no-edit", "origin/main")
    assert service.finish(repo, no_pr=True)["pushed"]
