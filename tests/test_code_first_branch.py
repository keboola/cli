"""Sync branch resolution in a code-first tree (#1065).

A `kbagent change` branch without a dev-branch link works on production (the
governed writes do), so `sync` commands resolve it to production instead of
refusing it as an unlinked git branch. Production branch id ``0``, which a
git-branching pull writes, is no unknown branch and logs no warning.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from code_first_repo import git, make_repo, register_project, start_change
from keboola_agent_cli.errors import ConfigError
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.branch_scope import branch_tree_path
from keboola_agent_cli.sync.manifest import load_manifest


def _service(tmp_path: Path) -> SyncService:
    return SyncService(config_store=register_project(tmp_path / "cfg"))


def test_change_branch_resolves_to_production(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    start_change(repo, branch="e2e-move-schedule")
    service = _service(tmp_path)
    assert service._resolve_branch_id("demo", load_manifest(repo), repo) is None


def test_change_branch_with_mapping_file_but_no_entry_is_production(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".keboola" / "branch-mapping.json").write_text(
        json.dumps({"version": 1, "mappings": {"main": {"id": None, "name": "Main"}}}),
        encoding="utf-8",
    )
    start_change(repo)
    assert _service(tmp_path)._resolve_branch_id("demo", load_manifest(repo), repo) is None


def test_plain_unlinked_branch_still_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    with pytest.raises(ConfigError, match="is not linked to a Keboola branch"):
        _service(tmp_path)._resolve_branch_id("demo", load_manifest(repo), repo)


def test_change_record_without_gitops_still_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, gitops=False)
    start_change(repo)
    with pytest.raises(ConfigError, match="is not linked to a Keboola branch"):
        _service(tmp_path)._resolve_branch_id("demo", load_manifest(repo), repo)


def test_production_branch_id_zero_logs_no_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    manifest = load_manifest(make_repo(tmp_path))
    with caplog.at_level(logging.WARNING):
        assert branch_tree_path(manifest, 0) == "main"
        assert branch_tree_path(manifest, None) == "main"
    assert "not found in manifest" not in caplog.text


def test_unknown_dev_branch_id_still_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    manifest = load_manifest(make_repo(tmp_path))
    with caplog.at_level(logging.WARNING):
        assert branch_tree_path(manifest, 4242) == "main"
    assert "Branch ID 4242 not found in manifest" in caplog.text
