"""The way out of a conflict (#1065, beta 5, slice D).

D1: local content equal to Keboola's is in sync, whatever a stale manifest
baseline says -- pull stamps it instead of skipping it, ``sync reconcile``
stamps the configs it wrote, and reconcile writes a difference in an encrypted
value only (the diff hashes every ciphertext alike).
D2: only configs the checked-out branch changed count as touched by the
change; the findings name the config and the way out.
D3: a drift conflict is reported as one, and doctor never promises a retry
for a held-back change.
D4: the conflict hint prints the real ids.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest

from keboola_agent_cli.constants import CONFIG_FILENAME
from keboola_agent_cli.services import _sync_apply_record as record_ops
from keboola_agent_cli.services import _sync_overlap as overlap
from keboola_agent_cli.services._change_status import receipt_summary
from keboola_agent_cli.services._drift_tree import reconcile_tree
from keboola_agent_cli.services._sync_unapplied import (
    _conflict_message,
    conflict_hint,
    secret_edit_errors,
)
from keboola_agent_cli.services.change_service import _checks_refusal
from keboola_agent_cli.services.sync_drift_service import _conflict
from keboola_agent_cli.sync.config_format import api_config_to_local
from keboola_agent_cli.sync.diff_engine import config_hash
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest
from test_sync_reconcile import (
    REMOTE_V1,
    REMOTE_V1_WITH_ROW,
    _config_yml,
    _edit_param,
    _http_extractor,
    _init_and_pull,
    _row,
    _svc,
)

KEY = "keboola.ex-http/cfg-001"


def _remote(base_url: str, secret: str | None = None, rows: list | None = None) -> list:
    remote = _http_extractor(base_url, rows=rows)
    if secret is not None:
        remote[0]["configurations"][0]["configuration"]["parameters"]["#token"] = secret
    return remote


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


def _entry(root: Path) -> Any:
    return load_manifest(root).configurations[0]


def _remote_hash(remote: list) -> str:
    cfg = remote[0]["configurations"][0]
    return config_hash(api_config_to_local("keboola.ex-http", cfg, "cfg-001"))


# ---------------------------------------------------------------------------
# D1: pull
# ---------------------------------------------------------------------------


class TestPullInSync:
    def test_locally_modified_config_equal_to_the_remote_gets_a_fresh_baseline(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """After `sync reconcile` git == Keboola; pull used to skip it as locally modified."""
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        _edit_param(_config_yml(root, under_rows=False), "baseUrl", "https://api-v2.example.com")
        remote_v2 = _remote("https://api-v2.example.com")

        result = _svc(store, remote_v2).pull("prod", root)

        assert not [d for d in result["details"] if d["action"] == "skipped"]
        assert _entry(root).metadata["pull_config_hash"] == _remote_hash(remote_v2)
        assert _svc(store).status(root)["modified"] == []
        # The next edit in Keboola is a remote change (a Drift PR), not a conflict.
        remote_v3 = _remote("https://api-v3.example.com")
        changes = _svc(store, remote_v3).diff("prod", root)["changes"]
        assert [c["change_type"] for c in changes] == ["remote_modified"]

    def test_a_real_local_edit_is_still_skipped(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        _edit_param(_config_yml(root, under_rows=False), "baseUrl", "https://mine.example.com")
        before = _entry(root).metadata["pull_config_hash"]

        result = _svc(store, _remote("https://api-v2.example.com")).pull("prod", root)

        assert [d["reason"] for d in result["details"] if d["action"] == "skipped"] == [
            "locally modified"
        ]
        assert _entry(root).metadata["pull_config_hash"] == before

    def test_an_edit_of_only_an_encrypted_value_is_never_stamped_away(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The hash reads every ciphertext alike: equal hash is not equal content."""
        root = _root(tmp_path)
        remote = _remote("https://api.example.com", "KBC::ProjectSecure::old")
        store = _init_and_pull(tmp_config_dir, root, remote)
        _edit_param(_config_yml(root, under_rows=False), "#token", "KBC::ProjectSecure::new")
        before = dict(_entry(root).metadata)

        result = _svc(store, remote).pull("prod", root)

        assert [d["action"] for d in result["details"]] == ["skipped"]
        assert _entry(root).metadata["pull_hash"] == before["pull_hash"]

    def test_row_equal_to_the_remote_gets_a_fresh_baseline(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1_WITH_ROW)
        _edit_param(_config_yml(root, under_rows=True), "path", "/people")
        remote = _http_extractor("https://api.example.com", rows=[_row("/people")])

        result = _svc(store, remote).pull("prod", root)

        assert not [d for d in result["details"] if d["action"] == "skipped"]
        assert _svc(store, remote).diff("prod", root)["changes"] == []
        moved = _http_extractor("https://api.example.com", rows=[_row("/moved")])
        changes = _svc(store, moved).diff("prod", root)["changes"]
        assert [c["change_type"] for c in changes] == ["remote_modified"]

    def test_force_pull_does_not_abort_on_a_config_equal_to_the_remote(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        _edit_param(_config_yml(root, under_rows=False), "baseUrl", "https://api-v2.example.com")

        result = _svc(store, _remote("https://api-v2.example.com")).pull("prod", root, force=True)

        assert not [d for d in result["details"] if d["action"] == "skipped"]
        assert _svc(store).status(root)["modified"] == []


# ---------------------------------------------------------------------------
# D1: reconcile
# ---------------------------------------------------------------------------


class TestRefreshBaselines:
    def test_stamps_a_config_whose_files_equal_keboola(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1_WITH_ROW)
        _edit_param(_config_yml(root, under_rows=False), "baseUrl", "https://api-v2.example.com")
        written = _http_extractor("https://api-v2.example.com", rows=[_row("/users")])

        stamped = _svc(store).refresh_baselines(root, [KEY], written)

        assert stamped.refreshed == [KEY] and stamped.not_refreshed == []
        assert _entry(root).metadata["pull_config_hash"] == _remote_hash(written)
        assert _svc(store).status(root)["modified"] == []

    def test_leaves_a_config_whose_files_differ(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        before = dict(_entry(root).metadata)

        stamped = _svc(store).refresh_baselines(root, [KEY], _remote("https://api-v2.example.com"))

        assert stamped.refreshed == [] and stamped.not_refreshed == [KEY]
        assert _entry(root).metadata == before

    def test_leaves_a_config_whose_rows_differ(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1_WITH_ROW)

        stamped = _svc(store).refresh_baselines(
            root, [KEY], _http_extractor("https://api.example.com", rows=[_row("/other")])
        )

        assert stamped.not_refreshed == [KEY]


class TestReconcileWritesAnEncryptedValue:
    """A secret-only conflict has a way out: reconcile writes git's ciphertext."""

    def test_reconcile_copy_diffs_a_secret_only_difference_as_modified(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        keboola = _remote("https://api.example.com", "KBC::ProjectSecure::rotated-in-ui")
        store = _init_and_pull(tmp_config_dir, root, keboola)
        _edit_param(_config_yml(root, under_rows=False), "#token", "KBC::ProjectSecure::git")
        copy_root = tmp_path / "copy"
        reconcile_tree(root, copy_root, [KEY], keboola)

        changes = _svc(store, keboola).diff("prod", copy_root)["changes"]

        assert [(c["change_type"], c["config_id"]) for c in changes] == [("modified", "cfg-001")]

    def test_an_equal_config_is_not_written_again(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        keboola = _remote("https://api.example.com", "KBC::ProjectSecure::same")
        store = _init_and_pull(tmp_config_dir, root, keboola)
        copy_root = tmp_path / "copy"
        reconcile_tree(root, copy_root, [KEY], keboola)

        assert _svc(store, keboola).diff("prod", copy_root)["changes"] == []

    def test_outside_reconcile_a_secret_only_difference_stays_out_of_the_diff(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        keboola = _remote("https://api.example.com", "KBC::ProjectSecure::a")
        store = _init_and_pull(tmp_config_dir, root, keboola)
        _edit_param(_config_yml(root, under_rows=False), "#token", "KBC::ProjectSecure::b")

        assert _svc(store, keboola).diff("prod", root)["changes"] == []


# ---------------------------------------------------------------------------
# D2: touched = changed by this branch
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return out.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for name in ("a", "b"):
        path = repo / "kbc" / "main" / "flows" / name / CONFIG_FILENAME
        path.parent.mkdir(parents=True)
        path.write_text("name: x\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pull")
    return repo


TOUCHED = {"keboola.flow/a": "flows/a", "keboola.flow/b": "flows/b"}


class TestBranchTouched:
    def test_a_change_held_back_on_the_base_branch_is_not_this_branchs(self, repo: Path) -> None:
        # a: merged into main, never applied (differs from the baseline everywhere).
        (repo / "kbc/main/flows/a" / CONFIG_FILENAME).write_text("name: a2\n", encoding="utf-8")
        _git(repo, "commit", "-qam", "merged, held back")
        _git(repo, "checkout", "-q", "-b", "change")
        (repo / "kbc/main/flows/b" / CONFIG_FILENAME).write_text("name: b2\n", encoding="utf-8")

        touched = overlap.branch_touched(repo / "kbc", "main", "main", TOUCHED)

        assert touched == {"keboola.flow/b": "flows/b"}

    def test_committed_and_deleted_files_count(self, repo: Path) -> None:
        _git(repo, "checkout", "-q", "-b", "change")
        _git(repo, "rm", "-q", "-r", "kbc/main/flows/a")
        _git(repo, "commit", "-qm", "delete a")

        assert overlap.branch_touched(repo / "kbc", "main", "main", TOUCHED) == {
            "keboola.flow/a": "flows/a"
        }

    def test_git_cannot_tell_keeps_every_config(self, tmp_path: Path) -> None:
        assert overlap.branch_touched(tmp_path, "main", "main", TOUCHED) == TOUCHED

    def test_no_base_ref_keeps_every_config(self, repo: Path) -> None:
        assert overlap.branch_touched(repo / "kbc", "release", "main", TOUCHED) == TOUCHED

    def test_a_config_without_a_directory_is_kept(self, repo: Path) -> None:
        assert overlap.branch_touched(repo / "kbc", "main", "main", {"x/1": ""}) == {"x/1": ""}


class TestFindingsNameTheWayOut:
    def test_remote_changed_names_the_config_and_reconcile_with_real_ids(self) -> None:
        diff = {
            "changes": [
                {"change_type": "conflict", "component_id": "keboola.flow", "config_id": "9"}
            ]
        }
        (error,) = overlap.remote_changed(diff, {"keboola.flow/9": "flows/x"})
        assert "keboola.flow/9" in error["message"]
        assert "sync reconcile --component-id keboola.flow --config-id 9" in error["message"]
        assert "sync pull` on the base" not in error["message"]

    def test_change_finish_refusal_carries_each_finding(self) -> None:
        checks = {
            "validate": {
                "codes": ["REMOTE_CHANGED_SINCE_BASE"],
                "errors": [{"code": "REMOTE_CHANGED_SINCE_BASE", "message": "keboola.flow/9 x."}],
            }
        }
        text = _checks_refusal(1, checks)
        assert "keboola.flow/9 x (REMOTE_CHANGED_SINCE_BASE)" in text
        assert "merge its Drift PR" not in text

    def test_change_finish_refusal_falls_back_to_the_hint(self) -> None:
        checks = {"validate": {"codes": ["REMOTE_CHANGED_SINCE_BASE"], "errors": []}}
        assert "REMOTE_CHANGED_SINCE_BASE" in _checks_refusal(1, checks)


# ---------------------------------------------------------------------------
# D3 / D4
# ---------------------------------------------------------------------------


class TestConflictMessages:
    def test_apply_hint_prints_the_real_ids(self) -> None:
        change = {"change_type": "conflict", "component_id": "keboola.flow", "config_id": "01m"}
        message = _conflict_message(change)
        assert "--component-id keboola.flow --config-id 01m" in message
        assert "--component-id C --config-id ID" not in message

    def test_a_row_names_its_configuration(self) -> None:
        hint = conflict_hint("keboola.ex-http", "cfg-1")
        assert "--config-id cfg-1" in hint

    def test_drift_conflict_names_the_way_out(self) -> None:
        item = _conflict("keboola.flow/01m")
        assert item["error_code"] == "SYNC_CONFLICT"
        assert "sync reconcile --component-id keboola.flow --config-id 01m" in item["message"]
        assert "sync push" not in item["message"]


class TestLastApply:
    RECEIPT: ClassVar[dict[str, Any]] = {
        "status": "partial",
        "configs": [
            {
                "component_id": "keboola.flow",
                "config_id": "01m",
                "change_type": "conflict",
                "error": "held",
                "error_code": "SYNC_CONFLICT",
            },
            {
                "component_id": "keboola.flow",
                "config_id": "02n",
                "change_type": "modified",
                "error": "boom",
                "error_code": "API_ERROR",
            },
        ],
    }

    def test_the_record_keeps_what_was_held_back(self) -> None:
        assert record_ops.compact_record(self.RECEIPT)["held"] == ["keboola.flow/01m"]

    def test_a_held_back_conflict_is_never_called_retried(self) -> None:
        warning = record_ops.last_apply_warning("partial", {"held": ["keboola.flow/01m"]})
        assert "retries" not in warning.message and "keboola.flow/01m" in warning.message
        assert warning.fix and "--component-id keboola.flow --config-id 01m" in warning.fix

    def test_without_a_conflict_the_next_apply_retries(self) -> None:
        warning = record_ops.last_apply_warning("partial", {"held": []})
        assert "retries" in warning.message and warning.fix is None

    def test_an_old_record_promises_nothing(self) -> None:
        warning = record_ops.last_apply_warning("partial", {"status": "partial"})
        assert "retries" not in warning.message

    @pytest.mark.parametrize("data", [None, "x", {"configs": "x"}])
    def test_held_back_is_unknown_for_odd_input(self, data: Any) -> None:
        assert record_ops.held_back(data) is None


def test_reconcile_scratch_entries_are_marked(tmp_config_dir: Path, tmp_path: Path) -> None:
    root = _root(tmp_path)
    _init_and_pull(tmp_config_dir, root, REMOTE_V1_WITH_ROW)
    copy_root = tmp_path / "copy"
    reconcile_tree(root, copy_root, [KEY], REMOTE_V1_WITH_ROW)
    entry = _entry(copy_root)
    assert entry.metadata["reconcile_write"] is True
    assert all(row.metadata["reconcile_write"] is True for row in entry.rows)


# ---------------------------------------------------------------------------
# Review findings (Devin, PR #1121)
# ---------------------------------------------------------------------------


class TestReviewFindings:
    def test_an_unquoted_yaml_date_keeps_the_skip_path(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A value the hash cannot serialize is "not equal", never an aborted pull."""
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        config_file = _config_yml(root, under_rows=False)
        text = config_file.read_text(encoding="utf-8")
        config_file.write_text(
            text.replace("parameters:\n", "parameters:\n  startDate: 2026-12-12\n", 1),
            encoding="utf-8",
        )

        result = _svc(store, REMOTE_V1).pull("prod", root)
        forced = _svc(store, REMOTE_V1).pull("prod", root, force=True)

        for run in (result, forced):
            assert [d["reason"] for d in run["details"] if d["action"] == "skipped"] == [
                "locally modified"
            ]

    def test_stamping_never_rewrites_the_users_layout(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """An inline description equal to Keboola's: stamped, the companion is not recreated."""
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        config_file = _config_yml(root, under_rows=False)
        companion = config_file.parent / "_description.md"
        assert companion.is_file()
        companion.unlink()
        _edit_param(config_file, "baseUrl", "https://api-v2.example.com")
        text = config_file.read_text(encoding="utf-8")
        edited = f"# kept comment\n{text}description: Fetches data\n"
        config_file.write_text(edited, encoding="utf-8")
        remote_v2 = _remote("https://api-v2.example.com")

        result = _svc(store, remote_v2).pull("prod", root)

        assert not [d for d in result["details"] if d["action"] == "skipped"]
        assert config_file.read_text(encoding="utf-8") == edited
        assert not companion.exists()
        assert _svc(store).status(root)["modified"] == []

    def test_reconcile_refresh_stamps_the_users_layout_too(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = _root(tmp_path)
        store = _init_and_pull(tmp_config_dir, root, REMOTE_V1)
        config_file = _config_yml(root, under_rows=False)
        (config_file.parent / "_description.md").unlink()
        text = config_file.read_text(encoding="utf-8")
        config_file.write_text(f"{text}description: Fetches data\n", encoding="utf-8")

        stamped = _svc(store).refresh_baselines(root, [KEY], REMOTE_V1)

        assert stamped.refreshed == [KEY]
        assert not (config_file.parent / "_description.md").exists()
        assert _svc(store).status(root)["modified"] == []

    def test_a_nested_config_is_not_its_parent(self, repo: Path) -> None:
        nested = repo / "kbc/main/flows/a/variables/v1" / CONFIG_FILENAME
        nested.parent.mkdir(parents=True)
        nested.write_text("name: v\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "variables")
        _git(repo, "checkout", "-q", "-b", "change")
        nested.write_text("name: v2\n", encoding="utf-8")
        touched = {**TOUCHED, "keboola.variables/v1": "flows/a/variables/v1"}

        result = overlap.branch_touched(
            repo / "kbc", "main", "main", touched, ["flows/a", "flows/b", "flows/a/variables/v1"]
        )

        assert result == {"keboola.variables/v1": "flows/a/variables/v1"}

    def test_a_row_file_belongs_to_its_config(self, repo: Path) -> None:
        row = repo / "kbc/main/flows/b/rows/r1" / CONFIG_FILENAME
        row.parent.mkdir(parents=True)
        _git(repo, "checkout", "-q", "-b", "change")
        row.write_text("name: r\n", encoding="utf-8")

        result = overlap.branch_touched(repo / "kbc", "main", "main", TOUCHED, ["flows/a"])

        assert result == {"keboola.flow/b": "flows/b"}

    def test_a_dev_branch_finding_never_advises_reconcile(self) -> None:
        diff = {
            "changes": [
                {"change_type": "conflict", "component_id": "keboola.flow", "config_id": "9"}
            ]
        }
        (error,) = overlap.remote_changed(diff, {"keboola.flow/9": "x"}, production=False)
        assert "keboola.flow/9" in error["message"]
        assert "reconcile" not in error["message"]

    def test_change_detail_names_the_held_back_config(self) -> None:
        summary = receipt_summary("r.json", TestLastApply.RECEIPT)
        assert summary["held"] == ["keboola.flow/01m"]
        warning = record_ops.last_apply_warning("partial", summary)
        assert "keboola.flow/01m" in warning.message
        assert warning.fix and "--config-id 01m" in warning.fix
        old = receipt_summary(None, {"status": "partial"})
        assert old["held"] is None
        assert record_ops.held_back(old) is None


# ---------------------------------------------------------------------------
# Reviewer follow-ups (kbagent-pr-reviewer on #1120 / #1121)
# ---------------------------------------------------------------------------


def test_a_pull_stamped_baseline_proves_a_later_git_secret_edit(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """#1120 NB-3: the stamp of an equal file is the baseline the secret-only proof needs."""
    root = _root(tmp_path)
    keboola = _remote("https://api.example.com", "KBC::ProjectSecure::one")
    store = _init_and_pull(tmp_config_dir, root, keboola)
    manifest = load_manifest(root)
    manifest.pr_mode = True
    save_manifest(root, manifest)
    config_file = _config_yml(root, under_rows=False)
    _edit_param(config_file, "baseUrl", "https://api-v2.example.com")
    keboola_v2 = _remote("https://api-v2.example.com", "KBC::ProjectSecure::one")
    _svc(store, keboola_v2).pull("prod", root)  # equal: stamped, not skipped

    _edit_param(config_file, "#token", "KBC::ProjectSecure::git")
    changes = _svc(store, keboola_v2).diff("prod", root)["changes"]

    assert [(c["change_type"], c.get("secret_only")) for c in changes] == [("modified", True)]


def test_the_secret_edit_message_names_reconcile_with_real_ids() -> None:
    """#1120 NB-2: the git-wins way out of a rotated value."""
    edit = {"component_id": "keboola.ex-http", "config_id": "cfg-1", "keys": ["#token"]}
    (item,) = secret_edit_errors({"secret_edits": [edit]})
    assert "sync reconcile --component-id keboola.ex-http --config-id cfg-1" in item["message"]
    row = {**edit, "config_id": "r1", "is_row": True, "parent_config_id": "cfg-1"}
    (row_item,) = secret_edit_errors({"secret_edits": [row]})
    assert "--config-id cfg-1" in row_item["message"]
