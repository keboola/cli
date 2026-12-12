"""Overlap blocking of a PR-mode change (#1065, W15): plan/validate and Drift PR approvals.

``sync plan`` and ``sync validate`` fail when a config the change touches is
in an open Drift PR (``OVERLAPS_OPEN_DRIFT``) or changed in Keboola since the
tree's baseline (``REMOTE_CHANGED_SINCE_BASE``); a tree without ``pr_mode``
sees no change. A Drift PR whose content a drift run changed loses its
approvals. git is real; ``gh`` and Keboola are fakes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services import _sync_overlap as overlap
from keboola_agent_cli.services._drift_github import GitHub
from keboola_agent_cli.services._drift_model import DriftBlock, DriftScope
from keboola_agent_cli.services._drift_publish import PublishContext, PublishOutcome
from keboola_agent_cli.services._drift_publish import _dismiss_approvals as dismiss
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

from .test_sync_check import EXTRACTOR, Tree

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
KEY = f"{EXTRACTOR}/cfg-1"


@pytest.fixture(autouse=True)
def _not_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    """Locally by default: these tests set the GitHub Actions variables themselves."""
    for name in ("GITHUB_ACTIONS", "GITHUB_REF", "GITHUB_EVENT_PATH", "GITHUB_HEAD_REF"):
        monkeypatch.delenv(name, raising=False)


class FakeGh:
    """Real git, fake ``gh``: open Drift PRs, review listing, dismissals."""

    def __init__(
        self,
        prs: list[dict[str, Any]] | None = None,
        approvals: str = "",
        fail: tuple[str, ...] = (),
    ) -> None:
        self.prs = prs or []
        self.approvals = approvals
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] != "gh":
            return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check=False is in kwargs
        self.calls.append(list(args))
        if any(word in args for word in self.fail) or "all" in self.fail:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 403: Resource not accessible")
        if args[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(self.prs), "")
        if args[1] == "api" and any("pulls?state=open" in a for a in args):
            # `gh api --paginate --jq ... @json`: one PR per line, every page.
            lines = "".join(json.dumps(pr) + "\n" for pr in self.prs)
            return subprocess.CompletedProcess(args, 0, lines, "")
        if args[1] == "api" and args[-1].endswith(".id"):
            return subprocess.CompletedProcess(args, 0, self.approvals, "")
        return subprocess.CompletedProcess(args, 0, "", "")


def _drift_pr(number: int, project_id: int, configs: list[str], branch: str = "") -> dict:
    block = DriftBlock(
        configs=configs,
        base_versions=dict.fromkeys(configs, 3),
        project_id=project_id,
        directory=".",
    )
    return {
        "number": number,
        "headRefName": branch or f"kbagent-drift/2026-12-03-{number}",
        "baseRefName": "main",
        "isCrossRepository": False,
        "body": f"table\n\n{block.render()}",
        "url": f"https://github.com/acme/kbc/pull/{number}",
        "reviews": [],
    }


def _pr_mode(tree: Tree) -> int:
    """prMode: true, and the tree is a git repository on main."""
    manifest = load_manifest(tree.root)
    manifest.pr_mode = True
    save_manifest(tree.root, manifest)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "dev@example.com"],
        ["config", "user.name", "Dev"],
        ["add", "-A"],
        ["commit", "-q", "-m", "pull"],
    ):
        subprocess.run(["git", *args], cwd=tree.root, check=True, capture_output=True)
    return manifest.project.id


def _checker(tree: Tree, gh: FakeGh) -> Any:
    checker = tree.checker()
    checker._runner = gh
    return checker


class TestPlan:
    def test_touched_config_in_an_open_drift_pr_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY]), _drift_pr(8, 999, [KEY])])

        result = _checker(tree, gh).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "OVERLAPS_OPEN_DRIFT"
        assert error["drift_pr"] == 7  # PR 8 belongs to another project
        assert "Drift PR #7" in error["message"]
        assert result["skipped_checks"] == []

    def test_the_pull_request_itself_is_skipped_by_number(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        monkeypatch.setenv("GITHUB_REF", "refs/pull/7/merge")
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY])])

        assert _checker(tree, gh).plan("prod", tree.root)["errors"] == []

    def test_a_branch_named_like_a_drift_branch_is_not_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NB-5: the PR under check is #9; its head branch name says nothing.
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        monkeypatch.setenv("GITHUB_REF", "refs/pull/9/merge")
        monkeypatch.setenv("GITHUB_HEAD_REF", "kbagent-drift/2026-12-03-7")
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY])])

        (error,) = _checker(tree, gh).plan("prod", tree.root)["errors"]
        assert error["drift_pr"] == 7

    def test_own_number_from_the_event_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"pull_request": {"number": 12}}), encoding="utf-8")
        monkeypatch.setenv("GITHUB_REF", "refs/heads/feature")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        assert overlap.own_pr_number() == 12

    def test_a_cross_repository_pr_is_never_a_drift_pr(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        fork = {**_drift_pr(7, project_id, [KEY]), "isCrossRepository": True}

        assert _checker(tree, FakeGh(prs=[fork])).plan("prod", tree.root)["errors"] == []

    def test_every_page_of_open_prs_is_read(self, tmp_path: Path) -> None:
        # NB-3: 250 open Drift PRs (three REST pages); the overlap is in the last one.
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        prs = [_drift_pr(n, project_id, [f"other/{n}"]) for n in range(1, 250)]
        prs.append(_drift_pr(250, project_id, [KEY]))
        gh = FakeGh(prs=prs)

        (error,) = _checker(tree, gh).plan("prod", tree.root)["errors"]
        assert error["drift_pr"] == 250
        (call,) = [c for c in gh.calls if c[1] == "api"]
        assert "--paginate" in call and "--limit" not in call

    def test_a_listing_that_cannot_be_read_whole_is_not_a_pass(self, tmp_path: Path) -> None:
        def broken(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if args[0] != "gh":
                return subprocess.run(args, **kwargs)  # noqa: PLW1510
            return subprocess.CompletedProcess(args, 0, '{"number": 1}\nnot json\n', "")

        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        checker = tree.checker()
        checker._runner = broken

        result = checker.plan("prod", tree.root)

        assert [s["check"] for s in result["skipped_checks"]] == [overlap.CHECK_DRIFT_OVERLAP]

    def test_in_ci_an_unreadable_listing_fails_the_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NB-4: a required check must not pass because its token cannot read PRs.
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = _checker(tree, FakeGh(fail=("all",))).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "GH_UNAVAILABLE"
        assert "pull-requests: read" in error["message"]
        assert result["skipped_checks"] == []

    def test_an_edit_of_a_config_deleted_in_keboola_fails(self, tmp_path: Path) -> None:
        # Devin 4786819068: plan used to report no blocking error for it.
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        del tree.components[0]["configurations"][0]

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "REMOTE_CHANGED_SINCE_BASE" and error["config_id"] == "cfg-1"
        assert "deleted in Keboola" in error["message"]

    def test_concurrent_ui_edit_fails_with_remote_changed(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "remote"

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "REMOTE_CHANGED_SINCE_BASE"
        assert error["config_id"] == "cfg-1"
        assert "Drift PR" in error["message"]

    def test_tree_without_pr_mode_is_unchanged(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "remote"
        gh = FakeGh()

        result = _checker(tree, gh).plan("prod", tree.root)

        assert result["errors"] == [] and result["skipped_checks"] == []
        assert gh.calls == []

    def test_gh_unavailable_is_a_skipped_check(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = _checker(tree, FakeGh(fail=("all",))).plan("prod", tree.root)

        assert result["errors"] == []
        (note,) = result["skipped_checks"]
        assert note["check"] == overlap.CHECK_DRIFT_OVERLAP
        assert "not read" in note["reason"]


class TestValidate:
    def test_changed_config_in_an_open_drift_pr_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = Tree(tmp_path)
        project_id = _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY])])

        result = _checker(tree, gh).validate(tree.root, alias="prod", changed_only=True)

        assert [e["code"] for e in result["errors"]] == ["OVERLAPS_OPEN_DRIFT"]
        assert result["summary"]["failed"] == 1

    def test_offline_notes_both_checks(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh()

        result = _checker(tree, gh).validate(
            tree.root, alias="prod", changed_only=True, offline=True
        )

        checks = {s["check"] for s in result["skipped_checks"]}
        assert {overlap.CHECK_DRIFT_OVERLAP, overlap.CHECK_REMOTE_CHANGED} <= checks
        assert gh.calls == []


class TestValidateDegrades:
    def test_a_failed_remote_read_is_a_note_not_a_crash(self, tmp_path: Path) -> None:
        # NB-6: validate used to raise on a transient API error of the diff.
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        checker = _checker(tree, FakeGh())

        def failing_diff(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise KeboolaApiError("Service Unavailable", 503, ErrorCode.API_ERROR)

        checker._sync.diff = failing_diff  # type: ignore[method-assign]
        result = checker.validate(tree.root, alias="prod", changed_only=True)

        assert overlap.CHECK_REMOTE_CHANGED in {s["check"] for s in result["skipped_checks"]}
        assert result["errors"] == []

    def test_in_ci_a_failed_remote_read_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        tree = Tree(tmp_path)
        _pr_mode(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        checker = _checker(tree, FakeGh())

        def failing_diff(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise KeboolaApiError("Service Unavailable", 503, ErrorCode.API_ERROR)

        checker._sync.diff = failing_diff  # type: ignore[method-assign]
        result = checker.validate(tree.root, alias="prod", changed_only=True)

        assert [e["check"] for e in result["errors"]] == [overlap.CHECK_REMOTE_CHANGED]


class TestRemoteChanged:
    def test_only_touched_configs_count_and_rows_count_on_their_config(self) -> None:
        changes = [
            {"change_type": "conflict", "component_id": "c", "config_id": "1"},
            {"change_type": "remote_modified", "component_id": "c", "config_id": "r",
             "is_row": True, "parent_config_id": "2"},
            {"change_type": "remote_modified", "component_id": "c", "config_id": "3"},
            {"change_type": "modified", "component_id": "c", "config_id": "4"},
        ]  # fmt: skip
        touched = {"c/1": "a", "c/2": "b", "c/4": "d"}
        errors = overlap.remote_changed({"changes": changes}, touched)
        assert [(e["config_id"], e["path"]) for e in errors] == [("1", "a"), ("2", "b")]

    def test_a_row_added_in_keboola_counts_on_its_config(self) -> None:
        diff = {
            "changes": [],
            "remote_only_rows": [{"component_id": "c", "parent_config_id": "1", "config_id": "r9"}],
        }
        (error,) = overlap.remote_changed(diff, {"c/1": "a"})
        assert error["code"] == "REMOTE_CHANGED_SINCE_BASE" and error["config_id"] == "1"
        assert overlap.remote_changed(diff, {"c/2": "b"}) == []

    def test_an_edit_of_a_config_deleted_in_keboola_is_an_error(self) -> None:
        diff = {
            "changes": [{"change_type": "remote_deleted", "component_id": "c", "config_id": "1"}]
        }
        (error,) = overlap.remote_changed(diff, {"c/1": "a"})
        assert "deleted in Keboola" in error["message"]


def _ctx(tmp_path: Path, gh: FakeGh) -> PublishContext:
    return PublishContext(
        GitHub(tmp_path, gh), Path("."), "main", DriftScope(1, "."), {}, tmp_path, tmp_path
    )


class TestDismissApprovals:
    def test_approvals_are_dismissed_and_the_pr_is_told(self, tmp_path: Path) -> None:
        gh = FakeGh(approvals="11\n12\n")
        outcome = PublishOutcome()
        assert dismiss(_ctx(tmp_path, gh), 5, outcome) == 2
        puts = [c for c in gh.calls if "PUT" in c]
        assert [c[4].rsplit("/", 2)[-2] for c in puts] == ["11", "12"]
        assert all("event=DISMISS" in c for c in puts)
        (comment,) = [c for c in gh.calls if c[1:3] == ["pr", "comment"]]
        assert comment[3] == "5"
        assert "2 approval(s) dismissed" in Path(comment[-1]).read_text("utf-8")
        assert outcome.warnings == []

    def test_no_approval_means_no_comment(self, tmp_path: Path) -> None:
        gh = FakeGh()
        assert dismiss(_ctx(tmp_path, gh), 5, PublishOutcome()) == 0
        assert [c for c in gh.calls if c[1:3] == ["pr", "comment"]] == []

    def test_a_refused_dismissal_is_a_warning_and_still_a_comment(self, tmp_path: Path) -> None:
        gh = FakeGh(approvals="11\n", fail=("PUT",))
        outcome = PublishOutcome()
        assert dismiss(_ctx(tmp_path, gh), 5, outcome) == 0
        assert [w["code"] for w in outcome.warnings] == ["DRIFT_APPROVAL_NOT_DISMISSED"]
        (comment,) = [c for c in gh.calls if c[1:3] == ["pr", "comment"]]
        assert "could not be dismissed" in Path(comment[-1]).read_text("utf-8")


class TestHeldBackConflictOnTheBase:
    """#1065 b5 D2: a change the apply held back on main blocks only a change that touches it."""

    def _held_back(self, tmp_path: Path) -> Tree:
        tree = Tree(tmp_path)
        _pr_mode(tree)
        # Merged into main, never applied; Keboola changed too: a conflict on main.
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "git"}))
        subprocess.run(["git", "commit", "-qam", "held"], cwd=tree.root, check=True)
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "ui"
        subprocess.run(["git", "checkout", "-q", "-b", "change"], cwd=tree.root, check=True)
        return tree

    def test_an_unrelated_change_is_not_blocked(self, tmp_path: Path) -> None:
        tree = self._held_back(tmp_path)
        tree.edit("flow-1", lambda d: d.update({"description": "unrelated"}))

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        assert [e["code"] for e in result["errors"]] == []
        (conflict,) = result["conflicts"]
        assert f"--component-id {EXTRACTOR} --config-id cfg-1" in conflict["hint"]
        validated = _checker(tree, FakeGh()).validate(tree.root, alias="prod", changed_only=True)
        assert "REMOTE_CHANGED_SINCE_BASE" not in {e["code"] for e in validated["errors"]}

    def test_a_change_that_touches_it_names_it_and_the_way_out(self, tmp_path: Path) -> None:
        tree = self._held_back(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "git-again"}))

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "REMOTE_CHANGED_SINCE_BASE" and error["config_id"] == "cfg-1"
        assert f"sync reconcile --component-id {EXTRACTOR} --config-id cfg-1" in error["message"]


class TestHeldSecretEditOnTheBase:
    """#1120 review NB-1: a held secret edit blocks only a change that touches its config."""

    def _held(self, tmp_path: Path) -> Tree:
        tree = Tree(tmp_path)
        _pr_mode(tree)
        # Merged into main; Keboola rotated the value too: unproven, held back.
        tree.edit(
            "cfg-1", lambda d: d["parameters"].update({"#password": "KBC::ProjectSecure::git"})
        )
        subprocess.run(["git", "commit", "-qam", "held"], cwd=tree.root, check=True)
        params = tree.components[0]["configurations"][0]["configuration"]["parameters"]
        params["#password"] = "KBC::ProjectSecure::ui"
        subprocess.run(["git", "checkout", "-q", "-b", "change"], cwd=tree.root, check=True)
        return tree

    def test_an_unrelated_change_gets_a_warning_not_an_error(self, tmp_path: Path) -> None:
        tree = self._held(tmp_path)
        tree.edit("flow-1", lambda d: d.update({"description": "unrelated"}))

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        assert result["errors"] == []
        assert any("cfg-1" in w["message"] for w in result["warnings"])

    def test_a_change_that_touches_it_fails(self, tmp_path: Path) -> None:
        tree = self._held(tmp_path)
        tree.edit(
            "cfg-1", lambda d: d["parameters"].update({"#password": "KBC::ProjectSecure::git2"})
        )

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        assert [e["change_type"] for e in result["errors"]] == ["secret_edit"]
        assert "sync reconcile" in result["errors"][0]["message"]
