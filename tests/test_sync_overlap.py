"""Overlap blocking of a code-first change (#1065, W15): plan/validate and Drift PR approvals.

``sync plan`` and ``sync validate`` fail when a config the change touches is
in an open Drift PR (``OVERLAPS_OPEN_DRIFT``) or changed in Keboola since the
tree's baseline (``REMOTE_CHANGED_SINCE_BASE``); a tree without ``gitops``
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

from keboola_agent_cli.services import _sync_overlap as overlap
from keboola_agent_cli.services._drift_github import GitHub
from keboola_agent_cli.services._drift_model import DriftBlock, DriftScope
from keboola_agent_cli.services._drift_publish import PublishContext, PublishOutcome
from keboola_agent_cli.services._drift_publish import _dismiss_approvals as dismiss
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

from .test_sync_check import EXTRACTOR, Tree

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
KEY = f"{EXTRACTOR}/cfg-1"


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


def _code_first(tree: Tree) -> int:
    """gitops: true, and the tree is a git repository on main."""
    manifest = load_manifest(tree.root)
    manifest.gitops = True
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
        monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)
        tree = Tree(tmp_path)
        project_id = _code_first(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY]), _drift_pr(8, 999, [KEY])])

        result = _checker(tree, gh).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "OVERLAPS_OPEN_DRIFT"
        assert error["drift_pr"] == 7  # PR 8 belongs to another project
        assert "Drift PR #7" in error["message"]
        assert result["skipped_checks"] == []

    def test_the_pull_request_itself_is_not_an_overlap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = Tree(tmp_path)
        project_id = _code_first(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        monkeypatch.setenv("GITHUB_HEAD_REF", "kbagent-drift/2026-12-03-7")
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY])])

        assert _checker(tree, gh).plan("prod", tree.root)["errors"] == []

    def test_concurrent_ui_edit_fails_with_remote_changed(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _code_first(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "remote"

        result = _checker(tree, FakeGh()).plan("prod", tree.root)

        (error,) = result["errors"]
        assert error["code"] == "REMOTE_CHANGED_SINCE_BASE"
        assert error["config_id"] == "cfg-1"
        assert "Drift PR" in error["message"]

    def test_tree_without_gitops_is_unchanged(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "remote"
        gh = FakeGh()

        result = _checker(tree, gh).plan("prod", tree.root)

        assert result["errors"] == [] and result["skipped_checks"] == []
        assert gh.calls == []

    def test_gh_unavailable_is_a_skipped_check(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _code_first(tree)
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
        monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)
        tree = Tree(tmp_path)
        project_id = _code_first(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh(prs=[_drift_pr(7, project_id, [KEY])])

        result = _checker(tree, gh).validate(tree.root, alias="prod", changed_only=True)

        assert [e["code"] for e in result["errors"]] == ["OVERLAPS_OPEN_DRIFT"]
        assert result["summary"]["failed"] == 1

    def test_offline_notes_both_checks(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _code_first(tree)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        gh = FakeGh()

        result = _checker(tree, gh).validate(
            tree.root, alias="prod", changed_only=True, offline=True
        )

        checks = {s["check"] for s in result["skipped_checks"]}
        assert {overlap.CHECK_DRIFT_OVERLAP, overlap.CHECK_REMOTE_CHANGED} <= checks
        assert gh.calls == []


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
        errors = overlap.remote_changed(changes, touched)
        assert [(e["config_id"], e["path"]) for e in errors] == [("1", "a"), ("2", "b")]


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
