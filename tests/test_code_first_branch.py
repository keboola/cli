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
from typing import Any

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


# v5 E2E O4: `sync plan` / `sync validate` on a plain git branch of a code-first
# tree (a PR made without `kbagent change`, e.g. one adding OWNERS.yml) target
# production; pull and push keep refusing it, and so does a non-gitops tree.


def test_plain_branch_is_production_for_plan_and_validate(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "e2e-v5-owners")
    service = _service(tmp_path)
    manifest = load_manifest(repo)
    assert service._resolve_branch_id("demo", manifest, repo, unlinked_production=True) is None
    with pytest.raises(ConfigError, match="is not linked to a Keboola branch"):
        service._resolve_branch_id("demo", manifest, repo)


def test_plain_branch_without_gitops_stays_refused_for_plan(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, gitops=False)
    git(repo, "checkout", "-q", "-b", "feature")
    with pytest.raises(ConfigError, match="is not linked to a Keboola branch"):
        _service(tmp_path)._resolve_branch_id(
            "demo", load_manifest(repo), repo, unlinked_production=True
        )


def test_plain_branch_with_a_dev_link_keeps_its_link(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "linked")
    (repo / ".keboola" / "branch-mapping.json").write_text(
        json.dumps({"version": 1, "mappings": {"linked": {"id": 4242, "name": "Dev"}}}),
        encoding="utf-8",
    )
    resolved = _service(tmp_path)._resolve_branch_id(
        "demo", load_manifest(repo), repo, unlinked_production=True
    )
    assert resolved == 4242


def _plan_tree(tmp_path: Path, *, gitops: bool) -> Any:
    from keboola_agent_cli.sync.manifest import save_manifest

    from .test_sync_check import Tree

    tree = Tree(tmp_path)
    manifest = load_manifest(tree.root)
    manifest.gitops = gitops
    manifest.git_branching.enabled = True
    save_manifest(tree.root, manifest)
    git(tree.root, "init", "-q", "-b", "main")
    git(tree.root, "config", "user.email", "tester@example.com")
    git(tree.root, "config", "user.name", "Tester")
    git(tree.root, "add", "-A")
    git(tree.root, "commit", "-q", "-m", "pull")
    git(tree.root, "checkout", "-q", "-b", "e2e-v5-owners")
    return tree


def _checker(tree: Any) -> Any:
    from .test_sync_overlap import FakeGh

    checker = tree.checker()
    checker._runner = FakeGh()  # never the real gh
    return checker


def test_sync_plan_on_a_plain_branch_of_a_gitops_tree(tmp_path: Path) -> None:
    tree = _plan_tree(tmp_path, gitops=True)
    result = _checker(tree).plan("prod", tree.root)
    assert result["changes"] == []
    assert tree.client.list_components_with_configs.call_args.kwargs["branch_id"] is None
    # Review NB-3: the assumption is stated, not silent.
    warning = next(w for w in result["warnings"] if w["code"] == "UNLINKED_BRANCH_PRODUCTION")
    assert (
        "unlinked git branch 'e2e-v5-owners' in a code-first tree -> production"
        in (warning["message"])
    )


def test_sync_plan_on_the_base_branch_has_no_unlinked_warning(tmp_path: Path) -> None:
    tree = _plan_tree(tmp_path, gitops=True)
    git(tree.root, "checkout", "-q", "main")
    result = _checker(tree).plan("prod", tree.root)
    assert all(w.get("code") != "UNLINKED_BRANCH_PRODUCTION" for w in result["warnings"])


def test_sync_validate_on_a_plain_branch_of_a_gitops_tree(tmp_path: Path) -> None:
    tree = _plan_tree(tmp_path, gitops=True)
    # Without the fix this raises "not linked to a Keboola branch".
    result = _checker(tree).validate(tree.root, alias="prod")
    assert result["tree"]["chosen_by"] == (
        "project 'prod', unlinked git branch 'e2e-v5-owners' in a code-first tree -> production"
    )


def test_sync_plan_on_a_plain_branch_without_gitops_is_refused(tmp_path: Path) -> None:
    tree = _plan_tree(tmp_path, gitops=False)
    with pytest.raises(ConfigError, match="is not linked to a Keboola branch"):
        _checker(tree).plan("prod", tree.root)
