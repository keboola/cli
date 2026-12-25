"""A PR-mode apply is never green when a merged change did not reach Keboola (#1065).

Every reason ``sync push`` has to leave a local change out, and whether the
apply goes red for it. The tree is a real one whose baselines are written the
way a pull writes them; Keboola is a mock.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from keboola_agent_cli.commands._sync_check_render import plan_markdown, plan_summary
from keboola_agent_cli.constants import CONFIG_HASH_VERSION
from keboola_agent_cli.services._sync_secret_edits import made_in_git
from keboola_agent_cli.services.sync_check_service import SyncCheckService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.config_format import api_config_to_local, api_row_to_local
from keboola_agent_cli.sync.diff_engine import config_hash
from pr_mode_repo import (
    EXTRACTOR_DIR,
    FLOW_DIR,
    TRANSFORMATION_DIR,
    make_repo,
    register_project,
)

COMPONENT = "keboola.ex-http"
OLD, NEW = "KBC::ProjectSecure::old", "KBC::ProjectSecure::new"


class Tree:
    """A pulled production tree (one config 321 with one row r1) and what Keboola holds."""

    def __init__(self, tmp_path: Path, *, pr_mode: bool = True) -> None:
        self.root = make_repo(tmp_path, pr_mode=pr_mode)
        for other in (FLOW_DIR, TRANSFORMATION_DIR):
            shutil.rmtree(self.root / other)
        self.client = MagicMock()
        self.client.__enter__ = MagicMock(return_value=self.client)
        self.client.__exit__ = MagicMock(return_value=False)
        self.client.list_branch_metadata.return_value = []
        self.store = register_project(tmp_path / "cfg")
        self.service = SyncService(
            config_store=self.store, client_factory=lambda url, token: self.client
        )
        row = {"id": "r1", "name": "Users", "description": "", "isDisabled": False}
        row["configuration"] = {"parameters": {"#key": OLD, "endpoint": "users"}}
        self.config: dict[str, Any] = {"id": "321", "name": "API", "description": ""}
        self.config |= {"version": 5, "isDisabled": False, "rows": [row]}
        self.config["configuration"] = {"parameters": {"#password": OLD, "url": "https://x"}}
        self.config_dir = self.root / EXTRACTOR_DIR
        self.row_dir = self.config_dir / "rows" / "users"
        local = api_config_to_local(COMPONENT, self.config, "321")
        local_row = api_row_to_local(row, COMPONENT)
        self._manifest = self.root / ".keboola" / "manifest.json"
        data = json.loads(self._manifest.read_text("utf-8"))
        entry = next(c for c in data["configurations"] if c["id"] == "321")
        entry["metadata"] = self._baseline(self.config_dir, local)
        entry["rows"][0]["metadata"] = self._baseline(self.row_dir, local_row)
        data["configurations"] = [entry]
        self._manifest.write_text(json.dumps(data), encoding="utf-8")
        self.keboola(self.config)

    def _baseline(self, folder: Path, local: dict[str, Any]) -> dict[str, Any]:
        return {
            "pull_hash": self.service._write_config_file(folder, local),
            "pull_config_hash": config_hash(local),
            "config_hash_version": CONFIG_HASH_VERSION,
        }

    def manifest(self, change: Any) -> None:
        data = json.loads(self._manifest.read_text("utf-8"))
        change(data)
        self._manifest.write_text(json.dumps(data), encoding="utf-8")

    def keboola(self, *configs: dict[str, Any]) -> None:
        self.client.list_components_with_configs.return_value = [
            {"id": COMPONENT, "type": "extractor", "configurations": list(configs)}
        ]

    def edit(self, folder: Path, key: str, value: str) -> None:
        path = folder / "_config.yml"
        data = yaml.safe_load(path.read_text("utf-8"))
        data["parameters"][key] = value
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8", newline="")

    def push(self) -> dict[str, Any]:
        return self.service.push("demo", self.root)

    def plan(self, branch: int | None = None) -> dict[str, Any]:
        def no_gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
            if args[0] == "gh":  # the Drift PR overlap check: not part of these tests
                return subprocess.CompletedProcess(args, 1, "", "gh: not signed in")
            return subprocess.run(args, **kwargs)  # noqa: PLW1510

        checker = SyncCheckService(
            config_store=self.store,
            client_factory=lambda url, token: self.client,
            ai_client_factory=lambda url, token: MagicMock(),
            sync_service=self.service,
            runner=no_gh,
        )
        return checker.plan("demo", self.root, branch_override=branch)

    def errors(self) -> list[tuple[str, str, str]]:
        return [(e["change_type"], e["config_id"], e["error_code"]) for e in self.push()["errors"]]


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


def test_an_unchanged_tree_is_green(tree: Tree) -> None:
    assert tree.errors() == []


class TestDeletedInKeboola:
    def test_of_something_the_tree_did_not_change_is_drift(self, tree: Tree) -> None:
        tree.keboola()
        result = tree.push()
        assert result["errors"] == [] and result["skipped"] == 2

    def test_of_an_edited_config_is_an_error(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "url", "https://merged")
        tree.keboola()
        (error,) = tree.push()["errors"]
        assert (error["change_type"], error["config_id"]) == ("remote_deleted", "321")
        assert error["error_code"] == "SYNC_CONFLICT"
        assert "kbagent config restore" in error["message"]
        assert "merge the Drift PR" in error["message"]

    def test_of_an_edited_secret_is_an_error(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        tree.keboola()
        assert tree.errors() == [("remote_deleted", "321", "SYNC_CONFLICT")]

    def test_of_an_edited_row_is_an_error(self, tree: Tree) -> None:
        tree.edit(tree.row_dir, "endpoint", "merged")
        tree.keboola({**tree.config, "rows": []})
        (error,) = tree.push()["errors"]
        assert (error["change_type"], error["config_id"]) == ("remote_deleted", "r1")
        assert "new row" in error["message"]

    def test_of_the_configuration_of_a_new_row_is_an_error(self, tree: Tree) -> None:
        new = tree.config_dir / "rows" / "fresh"
        new.mkdir()
        (new / "_config.yml").write_text("version: 2\nname: Fresh\nparameters: {}\n", "utf-8")
        tree.keboola()
        (error,) = tree.push()["errors"]
        assert error["change_type"] == "remote_deleted" and error["is_row"] is True
        assert "its configuration was deleted" in error["message"]

    def test_without_pr_mode_nothing_changes(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path, pr_mode=False)
        tree.edit(tree.config_dir, "url", "https://merged")
        tree.keboola()
        assert tree.push()["errors"] == []


class TestOnlyAnEncryptedValue:
    """Diff compares encrypted values as one placeholder; the baseline tells who changed one.

    ``pull_hash`` is the hash of the file pull wrote with Keboola's ciphertext:
    the local file with Keboola's current ciphertext put back hashes to it
    only when git made the edit and Keboola did not (#1065 b5 E1).
    """

    def _accept_updates(self, tree: Tree) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []

        def update(**kwargs: Any) -> dict[str, Any]:
            sent.append(kwargs["configuration"])
            return {**tree.config, "configuration": kwargs["configuration"], "version": 6}

        tree.client.update_config.side_effect = update
        tree.client.update_config_row.side_effect = update
        return sent

    def test_in_a_config_git_s_edit_is_pushed(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        sent = self._accept_updates(tree)
        result = tree.push()
        assert result["errors"] == []
        assert sent[0]["parameters"]["#password"] == NEW

    def test_in_a_row_git_s_edit_is_pushed(self, tree: Tree) -> None:
        tree.edit(tree.row_dir, "#key", NEW)
        sent = self._accept_updates(tree)
        tree.client.get_config_detail.return_value = tree.config  # the row precheck reads it
        assert tree.push()["errors"] == []
        assert sent[0]["parameters"]["#key"] == NEW

    def test_diff_lists_it_as_an_update_of_an_encrypted_value(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        result = tree.service.diff("demo", tree.root)
        (change,) = result["changes"]
        assert (change["change_type"], change["config_id"]) == ("modified", "321")
        assert change["secret_only"] is True
        assert change["details"] == ["parameters.#password: encrypted value changed"]
        assert "KBC::" not in json.dumps(result)
        assert "secret_edits" not in result

    def test_changed_in_keboola_too_is_a_conflict(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        rotated = {"parameters": {"#password": "KBC::ProjectSecure::rotated", "url": "https://x"}}
        tree.keboola({**tree.config, "configuration": rotated})
        (error,) = tree.push()["errors"]
        assert (error["change_type"], error["config_id"]) == ("secret_edit", "321")
        assert error["error_code"] == "SYNC_CONFLICT"
        assert "parameters.#password" in error["message"] and "KBC::" not in error["message"]
        assert "changed in Keboola too" in error["message"]
        tree.client.update_config.assert_not_called()

    def test_with_another_change_the_diff_cannot_see_it_is_a_conflict(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        path = tree.config_dir / "_config.yml"
        path.write_text("# a comment\n" + path.read_text("utf-8"), "utf-8", newline="")
        assert tree.errors() == [("secret_edit", "321", "SYNC_CONFLICT")]

    def test_an_invalid_configuration_file_holds_its_row_s_secret_edit(self, tree: Tree) -> None:
        tree.edit(tree.row_dir, "#key", NEW)
        (tree.config_dir / "_config.yml").write_text("parameters: [\n", "utf-8")
        self._accept_updates(tree)
        tree.client.get_config_detail.return_value = tree.config
        errors = tree.errors()
        assert ("invalid_local_file", "321", "SYNC_LOCAL_FILE_INVALID") in errors
        tree.client.update_config_row.assert_not_called()

    def test_on_a_dev_branch_plan_and_push_agree(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The tree's branch 1 is a dev branch here: production is branch 7.
        tree.manifest(lambda data: data["branches"].insert(0, {"id": 7, "path": "prod"}))
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        tree.edit(tree.config_dir, "#password", NEW)
        rotated = {"parameters": {"#password": "KBC::ProjectSecure::rotated", "url": "https://x"}}
        tree.keboola({**tree.config, "configuration": rotated})
        # Precondition: diff sees the held-back edit, so only the gate keeps it out of plan.
        assert "secret_edits" in tree.service.diff("demo", tree.root, branch_override=1)
        pushed = tree.service.push("demo", tree.root, dry_run=True, branch_override=1)
        assert pushed.get("errors") in (None, [])
        planned = tree.plan(branch=1)
        assert [e for e in planned["errors"] if e.get("change_type") == "secret_edit"] == []

    def test_a_ciphertext_used_twice_proves_nothing(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        tree.edit(tree.config_dir, "note", NEW)  # the same text elsewhere in the file
        tree.config["configuration"]["parameters"]["note"] = NEW
        tree.keboola(tree.config)
        assert ("secret_edit", "321", "SYNC_CONFLICT") in tree.errors()

    def test_plan_shows_git_s_edit_as_an_update_of_an_encrypted_value(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        tree.edit(tree.config_dir, "#password", NEW)
        result = tree.plan()
        (change,) = result["changes"]
        assert (change["action"], change["secret_only"]) == ("update", True)
        markdown = plan_markdown(result)
        assert "| update, encrypted value |" in markdown
        assert "1 change(s) planned: 0 create, 1 update" in markdown
        assert "KBC::" not in markdown

    def test_plan_fails_on_a_conflict_of_an_encrypted_value(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        tree.edit(tree.config_dir, "#password", NEW)
        rotated = {"parameters": {"#password": "KBC::ProjectSecure::rotated", "url": "https://x"}}
        tree.keboola({**tree.config, "configuration": rotated})
        result = tree.plan()
        assert result["changes"] == []
        (error,) = result["errors"]
        assert (error["change_type"], error["config_id"]) == ("secret_edit", "321")
        assert plan_summary(result).endswith(", 1 error(s).")
        assert "KBC::" not in plan_markdown(result)

    def test_changed_in_keboola_only_is_no_error(self, tree: Tree) -> None:
        tree.config["configuration"] = {"parameters": {"#password": NEW, "url": "https://x"}}
        tree.keboola(tree.config)
        assert tree.errors() == []

    def test_with_another_edit_it_is_pushed(self, tree: Tree) -> None:
        tree.edit(tree.config_dir, "#password", NEW)
        tree.edit(tree.config_dir, "url", "https://merged")
        sent = self._accept_updates(tree)
        assert tree.push()["errors"] == []
        assert sent[0]["parameters"]["#password"] == NEW

    def test_without_pr_mode_diff_says_nothing(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path, pr_mode=False)
        tree.edit(tree.config_dir, "#password", NEW)
        diff = tree.service.diff("demo", tree.root)
        assert "secret_edits" not in diff and diff["changes"] == []
        assert tree.push()["errors"] == []


class TestFilesPushDoesNotRead:
    def test_a_row_folder_without_a_configuration(self, tree: Tree) -> None:
        stray = tree.root / "main/extractor/keboola.ex-http/nowhere/rows/lost"
        stray.mkdir(parents=True)
        (stray / "_config.yml").write_text("version: 2\nname: Lost\n", "utf-8")
        (error,) = tree.push()["errors"]
        assert error["error_code"] == "SYNC_LOCAL_FILE_INVALID"
        assert "nowhere/rows/lost" in error["path"]

    def test_a_checkout_below_a_folder_named_rows_still_finds_new_configs(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "rows").mkdir()
        tree = Tree(tmp_path / "rows")
        new = tree.root / "main/extractor/keboola.ex-http/fresh"
        new.mkdir()
        (new / "_config.yml").write_text(
            "version: 2\nname: Fresh\n_keboola:\n  component_id: keboola.ex-http\n", "utf-8"
        )
        changes = tree.service.diff("demo", tree.root)["changes"]
        assert [(c["change_type"], c["path"]) for c in changes] == [
            ("added", "extractor/keboola.ex-http/fresh")
        ]

    def test_a_file_whose_id_belongs_to_another_branch(self, tree: Tree) -> None:
        def track_on_dev(data: dict[str, Any]) -> None:
            data["branches"].append({"id": 4242, "path": "dev"})
            data["configurations"].append(
                {"branchId": 4242, "componentId": COMPONENT, "id": "999", "path": "x/y"}
                | {"metadata": {"pull_hash": "h"}, "rows": []}
            )

        tree.manifest(track_on_dev)
        left = tree.root / "main/extractor/keboola.ex-http/left"
        left.mkdir()
        (left / "_config.yml").write_text(
            "version: 2\nname: L\n_keboola:\n  component_id: keboola.ex-http\n  config_id: '999'\n",
            "utf-8",
        )
        assert tree.errors() == [("invalid_local_file", "999", "SYNC_LOCAL_FILE_INVALID")]

    def test_a_description_stated_twice(self, tree: Tree) -> None:
        path = tree.config_dir / "_config.yml"
        path.write_text(path.read_text("utf-8").replace("description: ''", "description: One"))
        (tree.config_dir / "_description.md").write_text("Two\n", "utf-8")
        tree.config["description"] = "Two"
        tree.keboola(tree.config)
        assert ("invalid_local_file", "", "SYNC_LOCAL_FILE_INVALID") in tree.errors()

    def test_an_ignored_component_stays_green(self, tree: Tree) -> None:
        tree.manifest(lambda data: data.update(ignoredComponents=[COMPONENT]))
        tree.edit(tree.config_dir, "url", "https://merged")
        assert tree.errors() == []


class TestHeldBackInTheTree:
    def test_a_deletion_waits_for_force_and_stays_green(self, tree: Tree) -> None:
        shutil.rmtree(tree.row_dir)
        result = tree.push()
        assert result["errors"] == [] and len(result["skipped_deletions"]) == 1

    def test_a_deletion_of_something_edited_in_keboola(self, tree: Tree) -> None:
        shutil.rmtree(tree.row_dir)
        tree.config["rows"][0]["configuration"] = {"parameters": {"endpoint": "ui"}}
        (error,) = tree.push()["errors"]
        assert error["error_code"] == "SYNC_CONFLICT"
        assert "sync reconcile" not in error["message"]  # it never deletes

    def test_a_row_whose_configuration_is_held_by_an_invalid_file(self, tree: Tree) -> None:
        tree.edit(tree.row_dir, "endpoint", "merged")
        (tree.config_dir / "_config.yml").write_text("- not a mapping\n", "utf-8")
        assert tree.errors() == [("invalid_local_file", "321", "SYNC_LOCAL_FILE_INVALID")]

    def test_two_folders_with_one_row_id(self, tree: Tree) -> None:
        shutil.copytree(tree.row_dir, tree.config_dir / "rows" / "copy")
        for folder in (tree.row_dir, tree.config_dir / "rows" / "copy"):
            path = folder / "_config.yml"
            data = yaml.safe_load(path.read_text("utf-8"))
            data.setdefault("_keboola", {})["row_id"] = "r1"
            path.write_text(yaml.safe_dump(data), "utf-8")
        errors = tree.push()["errors"]
        assert {e["error_code"] for e in errors} == {"SYNC_CONFLICT"}
        assert all("sync reconcile" not in e["message"] for e in errors)


def test_ciphertexts_are_swapped_at_once(tmp_path: Path) -> None:
    """Key 1's new value is key 2's old one: one swap after another would chain into a proof.

    Baseline: both keys X. Keboola rotated key 1 to Y. Git set key 1 to Z and key 2 to Y.
    Key 1 changed on both sides, so nothing may be proven.
    """
    x, y, z = (f"KBC::ProjectSecure::{v}" for v in ("x", "y", "z"))
    baseline = f"parameters:\n  '#a': {x}\n  '#b': {x}\n".encode()
    config_file = tmp_path / "_config.yml"
    config_file.write_text(f"parameters:\n  '#a': {z}\n  '#b': {y}\n", "utf-8", newline="")
    pairs: list[tuple[str, str, str]] = [("parameters.#a", z, y), ("parameters.#b", y, x)]
    assert not made_in_git(config_file, hashlib.sha256(baseline).hexdigest(), pairs)
    sequential = config_file.read_bytes().replace(z.encode(), y.encode())
    assert sequential.replace(y.encode(), x.encode()) == baseline  # the false proof it prevents
