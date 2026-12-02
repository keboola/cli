"""Tests for ``sync drift`` / ``sync reconcile`` / ``sync drift-merge`` (#1065, code-first D2).

git is real (a temporary repository with a bare ``origin``); ``gh`` and the
Keboola client are fakes; ``sync diff`` / ``pull`` / ``push`` are replaced by a
fake sync service so each test states the drift it starts from.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services._drift_github import GitHub
from keboola_agent_cli.services._drift_model import (
    Cascade,
    DriftBlock,
    DriftChange,
    OpenDriftPr,
    block_for,
    commit_message,
    group_cascades,
    merge_blocks,
    parse_time,
    pr_title,
    render_body,
)
from keboola_agent_cli.services._drift_tree import apply_configs, reconcile_tree
from keboola_agent_cli.services.sync_drift_service import (
    DriftOptions,
    ReconcileOptions,
    SyncDriftService,
    _GuardedClient,
    _new_versions,
    git_originated,
)
from keboola_agent_cli.sync.config_format import api_config_to_local, api_row_to_local
from keboola_agent_cli.sync.diff_engine import config_hash
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
TOKEN = "901-drift-fakeTestToken"
PROJECT_ID = 258
ORDERS = "extractor/keboola.ex-db/orders"
TRANSFORM = "transformation/keboola.snowflake-transformation/t1"
VARIABLES = f"{TRANSFORM}/variables"
EX = "keboola.ex-db/201"
TR = "keboola.snowflake-transformation/301"
VA = "keboola.variables/401"

runner = CliRunner()


def _t(hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, 3, hh, mm, tzinfo=UTC)


def _change(
    key: str, when: datetime | None, author: str = "Alice", version: int = 2
) -> DriftChange:
    component_id, config_id = key.split("/")
    return DriftChange(
        component_id=component_id,
        config_id=config_id,
        kind="remote_modified",
        version=version,
        author=author,
        time=when,
    )


def _pr(
    number: int, configs: list[str], last: datetime | None, reviewed: bool = False
) -> OpenDriftPr:
    block = DriftBlock(
        configs=configs,
        base_versions={k: 5 for k in configs},
        last_change=last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else None,
    )
    return OpenDriftPr(
        number=number, branch=f"kbagent-drift/x-{number}", reviewed=reviewed, block=block
    )


# ---------------------------------------------------------------------------
# cascades
# ---------------------------------------------------------------------------


class TestCascades:
    def _group(self, changes: list[DriftChange], **kw: Any) -> list[Cascade]:
        kw.setdefault("open_prs", [])
        kw.setdefault("history_available", True)
        return group_cascades(changes, gap_minutes=60, **kw)

    def test_gap_below_threshold_is_one_cascade(self) -> None:
        cascades = self._group([_change(EX, _t(10)), _change(TR, _t(10, 59))])
        assert [c.configs for c in cascades] == [[EX, TR]]

    def test_gap_at_threshold_starts_a_new_cascade(self) -> None:
        cascades = self._group([_change(EX, _t(10)), _change(TR, _t(11))])
        assert [c.configs for c in cascades] == [[EX], [TR]]

    def test_gap_above_threshold_starts_a_new_cascade(self) -> None:
        cascades = self._group([_change(TR, _t(11, 1)), _change(EX, _t(10))])
        assert [c.configs for c in cascades] == [[EX], [TR]]

    def test_gap_is_measured_from_the_previous_change(self) -> None:
        changes = [_change(EX, _t(10)), _change(TR, _t(10, 50)), _change(VA, _t(11, 40))]
        assert [c.configs for c in self._group(changes)] == [[EX, TR, VA]]

    def test_cascades_writing_one_config_are_merged(self) -> None:
        changes = [_change(EX, _t(9)), _change(TR, _t(12)), _change(EX, _t(14), version=3)]
        cascades = self._group(changes)
        # EX's two changes are one PR (one config's state fits one PR); TR stays apart.
        assert [c.configs for c in cascades] == [[EX], [TR]]
        assert [c.version for c in cascades[0].changes] == [2, 3]

    def test_config_in_open_pr_joins_it_whatever_the_gap(self) -> None:
        pr = _pr(7, [EX], last=_t(1), reviewed=True)
        cascades = self._group([_change(EX, _t(14)), _change(TR, _t(14))], open_prs=[pr])
        assert cascades[0].pr is pr
        assert cascades[0].configs == [EX]
        assert cascades[1].pr is None
        assert cascades[1].configs == [TR]

    def test_new_cascade_joins_unreviewed_pr_within_the_gap(self) -> None:
        pr = _pr(7, [EX], last=_t(10))
        cascades = self._group([_change(TR, _t(10, 30))], open_prs=[pr])
        assert len(cascades) == 1
        assert cascades[0].pr is pr
        assert cascades[0].configs == [TR]

    def test_after_a_review_new_changes_go_to_a_new_pr(self) -> None:
        pr = _pr(7, [EX], last=_t(10), reviewed=True)
        cascades = self._group([_change(TR, _t(10, 30))], open_prs=[pr])
        assert len(cascades) == 1
        assert cascades[0].pr is None

    def test_cascade_after_the_gap_does_not_join(self) -> None:
        pr = _pr(7, [EX], last=_t(10))
        cascades = self._group([_change(TR, _t(11))], open_prs=[pr])
        assert cascades[0].pr is None

    def test_without_history_the_run_is_one_cascade(self) -> None:
        changes = [_change(EX, None), _change(TR, None), _change(VA, None)]
        cascades = self._group(changes, history_available=False)
        assert [c.configs for c in cascades] == [[EX, TR, VA]]

    def test_change_without_time_joins_the_newest_cascade(self) -> None:
        changes = [_change(EX, _t(8)), _change(TR, _t(12)), _change(VA, None)]
        cascades = self._group(changes)
        assert [c.configs for c in cascades] == [[EX], [TR, VA]]

    def test_titles(self) -> None:
        changes = [_change(EX, _t(10, 5), "Alice"), _change(TR, _t(10, 40), "Bob")]
        assert pr_title(changes) == "Drift: 2 changes by Alice, Bob (10:05-10:40 UTC)"
        assert commit_message(changes) == "drift: 2 change(s) by Alice, Bob (10:05-10:40 UTC)"
        assert pr_title(changes[:1]) == "Drift: 1 change by Alice (10:05-10:05 UTC)"

    def test_parse_time_accepts_storage_offsets(self) -> None:
        assert parse_time("2026-12-03T11:00:00+0100") == _t(10)
        assert parse_time("2026-12-03T10:00:00Z") == _t(10)
        assert parse_time("garbage") is None


# ---------------------------------------------------------------------------
# PR block
# ---------------------------------------------------------------------------


class TestBlock:
    def test_round_trip(self) -> None:
        block = DriftBlock(
            configs=[EX, TR],
            base_versions={EX: 4, TR: None},
            last_change="2026-12-03T10:00:00Z",
            changes=[{"config": EX, "version": 4, "change_description": "a --> b > c"}],
        )
        body = render_body(block)
        assert "-->" not in block.render()[len("<!-- kbagent-drift") : -len(" -->")]
        parsed = DriftBlock.parse(body)
        assert parsed == block

    def test_absent_block(self) -> None:
        assert DriftBlock.parse("just a PR") is None
        assert DriftBlock.parse(None) is None

    @pytest.mark.parametrize(
        "payload",
        [
            "{not json}",
            '{"configs": "x"}',
            '{"configs": ["no-slash"]}',
            '{"configs": ["a/1"], "base_versions": {"a/1": "7"}}',
        ],
    )
    def test_malformed_block_raises(self, payload: str) -> None:
        with pytest.raises(ValueError):
            DriftBlock.parse(f"<!-- kbagent-drift {payload} -->")

    def test_block_for_adds_new_changes_to_the_old_block(self) -> None:
        pr = _pr(7, [EX], last=_t(9))
        assert pr.block is not None
        pr.block.changes.append(
            {"config": EX, "version": 5, "kind": "remote_modified", "time": "2026-12-03T09:00:00Z"}
        )
        cascade = Cascade(changes=[_change(TR, _t(9, 30), version=8)], pr=pr)
        block = block_for(cascade, {TR: 8})
        assert block.configs == [EX, TR]
        assert block.base_versions == {EX: 5, TR: 8}
        assert [r["config"] for r in block.changes] == [EX, TR]
        assert block.last_change == "2026-12-03T09:30:00Z"

    def test_merge_blocks_unites(self) -> None:
        a = DriftBlock(configs=[EX], base_versions={EX: 3}, last_change="2026-12-03T09:00:00Z")
        b = DriftBlock(
            configs=[TR, EX], base_versions={TR: 9, EX: 3}, last_change="2026-12-03T11:00:00Z"
        )
        merged = merge_blocks([a, b])
        assert merged.configs == [EX, TR]
        assert merged.base_versions == {EX: 3, TR: 9}
        assert merged.last_change == "2026-12-03T11:00:00Z"

    def test_merge_blocks_refuses_two_base_versions(self) -> None:
        a = DriftBlock(configs=[EX], base_versions={EX: 3})
        b = DriftBlock(configs=[EX], base_versions={EX: 4})
        with pytest.raises(ValueError, match=r"keboola\.ex-db/201"):
            merge_blocks([a, b])


# ---------------------------------------------------------------------------
# git / gh
# ---------------------------------------------------------------------------


def _completed(
    args: list[str], rc: int = 0, out: str = "", err: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args, rc, out, err)


class FakeGh:
    """Real git, fake ``gh``: records calls and answers from canned data."""

    def __init__(
        self,
        prs: list[dict[str, Any]] | None = None,
        views: dict[int, dict[str, Any]] | None = None,
        auth_ok: bool = True,
        fail_create: bool = False,
    ) -> None:
        self.fail_create = fail_create
        self.calls: list[list[str]] = []
        self.prs = prs or []
        self.views = views or {}
        self.auth_ok = auth_ok
        self.bodies: list[str] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if args[0] != "gh":
            return subprocess.run(args, **kwargs)  # noqa: PLW1510 -- check=False is in kwargs
        self.calls.append(list(args))
        if "--body-file" in args:
            self.bodies.append(
                Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            )
        if args[1] == "auth":
            return _completed(args, 0 if self.auth_ok else 1, err="run gh auth login")
        if args[1:3] == ["pr", "list"]:
            return _completed(args, out=json.dumps(self.prs))
        if args[1:3] == ["pr", "view"]:
            return _completed(args, out=json.dumps(self.views[int(args[3])]))
        if args[1:3] == ["pr", "create"]:
            if self.fail_create:
                return _completed(args, 1, err="GraphQL: was submitted too quickly")
            return _completed(args, out="https://github.com/acme/kbc/pull/77\n")
        return _completed(args)

    def made(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[1 : 1 + len(prefix)] == list(prefix)]


class TestGitHub:
    def test_missing_gh_is_gh_unavailable(self, tmp_path: Path) -> None:
        def run(args: list[str], **_: Any) -> Any:
            raise FileNotFoundError(args[0])

        with pytest.raises(KeboolaApiError) as exc:
            GitHub(tmp_path, run).check_gh()
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE

    def test_signed_out_gh_is_gh_unavailable(self, tmp_path: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            GitHub(tmp_path, FakeGh(auth_ok=False)).check_gh()
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE

    def test_failed_command_carries_details(self, tmp_path: Path) -> None:
        gh = GitHub(tmp_path, lambda args, **_: _completed(args, 1, err="boom"))
        with pytest.raises(KeboolaApiError) as exc:
            gh.run(["git", "push", "origin", "x"])
        assert exc.value.error_code == ErrorCode.GIT_COMMAND_FAILED
        assert exc.value.details["stderr"] == "boom"

    def test_timeout_is_git_command_failed(self, tmp_path: Path) -> None:
        def run(args: list[str], **_: Any) -> Any:
            raise subprocess.TimeoutExpired(args, 1)

        with pytest.raises(KeboolaApiError) as exc:
            GitHub(tmp_path, run).run(["git", "fetch"])
        assert exc.value.error_code == ErrorCode.GIT_COMMAND_FAILED

    def test_open_prs_read_reviews_and_blocks(self, tmp_path: Path) -> None:
        good = DriftBlock(configs=[EX], base_versions={EX: 3}).render()
        prs = [
            {"number": 1, "headRefName": "kbagent-drift/a", "body": good, "reviews": []},
            {
                "number": 2,
                "headRefName": "kbagent-drift/b",
                "body": "<!-- kbagent-drift {broken} -->",
                "reviews": [{"state": "COMMENTED"}],
            },
            {
                "number": 3,
                "headRefName": "kbagent-drift/c",
                "body": "",
                "reviews": [{"state": "PENDING"}],
            },
        ]
        found = GitHub(tmp_path, FakeGh(prs=prs)).open_drift_prs()
        assert [(p.number, p.reviewed, p.block is not None) for p in found] == [
            (1, False, True),
            (2, True, False),
            (3, False, False),
        ]


# ---------------------------------------------------------------------------
# trees
# ---------------------------------------------------------------------------


def _manifest(configs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "version": 2,
        "project": {"id": PROJECT_ID, "apiHost": "connection.keboola.com"},
        "naming": {},
        "branches": [{"id": 1, "path": "main"}],
        "configurations": configs
        if configs is not None
        else [
            {"branchId": 1, "componentId": "keboola.ex-db", "id": "201", "path": ORDERS},
            {
                "branchId": 1,
                "componentId": "keboola.snowflake-transformation",
                "id": "301",
                "path": TRANSFORM,
                "rows": [{"id": "r1", "path": "rows/r1"}, {"id": "r2", "path": "rows/r2"}],
            },
            {"branchId": 1, "componentId": "keboola.variables", "id": "401", "path": VARIABLES},
        ],
    }


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".json":
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _tree(root: Path, label: str = "base") -> Path:
    _write(root / ".keboola" / "manifest.json", _manifest())
    main = root / "main"
    _write(
        main / ORDERS / "_config.yml", {"version": 2, "name": "orders", "parameters": {"v": label}}
    )
    _write(
        main / TRANSFORM / "_config.yml", {"version": 2, "name": "t1", "parameters": {"v": label}}
    )
    _write(
        main / TRANSFORM / "rows/r1/_config.yml",
        {"version": 2, "name": "r1", "parameters": {"v": label}},
    )
    _write(
        main / TRANSFORM / "rows/r2/_config.yml",
        {"version": 2, "name": "r2", "parameters": {"v": label}},
    )
    _write(
        main / VARIABLES / "_config.yml", {"version": 2, "name": "vars", "parameters": {"v": label}}
    )
    return root


def _read(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class TestApplyConfigs:
    def test_replaces_only_the_named_config_and_keeps_nested_ones(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        target = _tree(tmp_path / "pr", "base")
        applied = apply_configs(source, target, [TR])
        assert applied.written == [TR]
        assert _read(target / "main" / TRANSFORM / "_config.yml")["parameters"]["v"] == "remote"
        assert (
            _read(target / "main" / TRANSFORM / "rows/r1/_config.yml")["parameters"]["v"]
            == "remote"
        )
        # The nested variables config and the other config are not part of the cascade.
        assert _read(target / "main" / VARIABLES / "_config.yml")["parameters"]["v"] == "base"
        assert _read(target / "main" / ORDERS / "_config.yml")["parameters"]["v"] == "base"

    def test_removes_a_config_deleted_in_keboola(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        manifest = _manifest()
        manifest["configurations"] = manifest["configurations"][1:]
        _write(source / ".keboola" / "manifest.json", manifest)
        shutil.rmtree(source / "main" / ORDERS)
        target = _tree(tmp_path / "pr")
        applied = apply_configs(source, target, [EX])
        assert applied.removed == [EX]
        assert not (target / "main" / ORDERS).exists()
        assert {c.id for c in load_manifest(target).configurations} == {"301", "401"}

    def test_never_overwrites_another_configs_directory(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        manifest = _manifest()
        manifest["configurations"].append(
            {"branchId": 1, "componentId": "keboola.ex-db", "id": "202", "path": ORDERS + "-x"}
        )
        manifest["configurations"][-1]["path"] = ORDERS  # remote puts 202 where 201 lives
        manifest["configurations"][0]["path"] = ORDERS + "-renamed"
        _write(source / ".keboola" / "manifest.json", manifest)
        target = _tree(tmp_path / "pr")
        applied = apply_configs(source, target, ["keboola.ex-db/202"])
        assert applied.skipped and applied.skipped[0]["config"] == "keboola.ex-db/202"
        assert _read(target / "main" / ORDERS / "_config.yml")["parameters"]["v"] == "base"


def _listing(version: int = 5, disabled: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "id": "keboola.snowflake-transformation",
            "configurations": [
                {
                    "id": "301",
                    "name": "t1",
                    "version": version,
                    "isDisabled": disabled,
                    "configuration": {"parameters": {"v": "remote"}},
                    "rows": [
                        {
                            "id": "r1",
                            "name": "r1",
                            "configuration": {"parameters": {"v": "remote"}},
                        },
                        {"id": "r3", "name": "r3", "configuration": {"parameters": {"v": "ui"}}},
                    ],
                }
            ],
        },
        {
            "id": "keboola.ex-db",
            "configurations": [
                {"id": "201", "name": "orders", "version": 9, "configuration": {}, "rows": []}
            ],
        },
    ]


class TestReconcileTree:
    def test_copy_holds_only_the_config_baselined_to_the_remote(self, tmp_path: Path) -> None:
        base = _tree(tmp_path / "base")
        copy_root = tmp_path / "copy"
        listing = _listing(disabled=True)
        held = reconcile_tree(base, copy_root, [TR], listing)
        assert held == [TR]
        manifest = load_manifest(copy_root)
        (entry,) = manifest.configurations
        remote = listing[0]["configurations"][0]
        expected = config_hash(
            api_config_to_local("keboola.snowflake-transformation", remote, "301")
        )
        assert entry.metadata["pull_config_hash"] == expected
        assert "pull_hash" not in entry.metadata
        rows = {r.id: r for r in entry.rows}
        # r1 on both sides: baseline = remote row. r2 deleted in Keboola: untracked (push re-creates).
        # r3 added in Keboola: tracked with no directory (push --force deletes it).
        assert set(rows) == {"r1", "r3"}
        assert rows["r1"].metadata["pull_config_hash"] == config_hash(
            api_row_to_local(remote["rows"][0], "keboola.snowflake-transformation")
        )
        assert not (copy_root / "main" / TRANSFORM / rows["r3"].path).exists()
        assert (copy_root / "main" / TRANSFORM / "rows/r2/_config.yml").exists()
        # The nested variables config and the other config are not copied.
        assert not (copy_root / "main" / VARIABLES).exists()
        assert not (copy_root / "main" / ORDERS).exists()
        # Disabled in Keboola, enabled in git: the copy says so explicitly.
        assert _read(copy_root / "main" / TRANSFORM / "_config.yml")["is_disabled"] is False
        # The base checkout is untouched.
        assert "is_disabled" not in _read(base / "main" / TRANSFORM / "_config.yml")


# ---------------------------------------------------------------------------
# service
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env: dict[str, str] = dict(os.environ)
    env.update(GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.com")
    env.update(GIT_COMMITTER_NAME="Dev", GIT_COMMITTER_EMAIL="dev@example.com")
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    out = subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return out.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo on ``main`` whose sync tree is ``kbc/``, with a bare ``origin``."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "remote", "add", "origin", str(origin))
    _tree(repo / "kbc")
    # The manifest as kbagent writes it, so a rewrite of the same data is no diff.
    save_manifest(repo / "kbc", load_manifest(repo / "kbc"))
    (repo / "kbc" / ".keboola" / ".gitignore").write_text("lock/\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pull", when=datetime(2026, 1, 1, tzinfo=UTC))
    _git(repo, "push", "-q", "origin", "main")
    return repo


def _store(tmp_path: Path) -> ConfigStore:
    store = ConfigStore(config_dir=tmp_path / "config")
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TOKEN,
            project_name="Prod",
            project_id=PROJECT_ID,
        ),
    )
    return store


def _version(number: int, when: str, author: str, description: str = "") -> dict[str, Any]:
    return {
        "version": number,
        "created": when,
        "creatorToken": {"id": 1, "description": author},
        "changeDescription": description,
    }


HISTORY = {
    "201": [
        _version(4, "2026-12-03T10:10:00+0000", "Alice", "edited in UI"),
        _version(3, "2026-12-03T10:00:00+0000", "PR bot", "PR #12 abc1234 by dev: apply"),
        _version(2, "2025-06-01T10:00:00+0000", "Old", "before the last commit"),
    ],
    "301": [_version(8, "2026-12-03T12:30:00+0000", "Bob", "tuned SQL")],
}


def _client(history: dict[str, list[dict[str, Any]]] | None = None) -> MagicMock:
    client = MagicMock()
    data = HISTORY if history is None else history

    def versions(component_id: str, config_id: str, **_: Any) -> list[dict[str, Any]]:
        return data.get(config_id, [])

    client.list_config_versions.side_effect = versions
    client.list_components_with_configs.return_value = _listing(version=8)
    return client


DIFF = {
    "changes": [
        {
            "change_type": "remote_modified",
            "component_id": "keboola.ex-db",
            "config_id": "201",
            "config_name": "orders",
            "path": ORDERS,
        },
        {
            "change_type": "remote_modified",
            "component_id": "keboola.snowflake-transformation",
            "config_id": "r1",
            "is_row": True,
            "parent_config_id": "301",
        },
        {
            "change_type": "conflict",
            "component_id": "keboola.variables",
            "config_id": "401",
            "path": VARIABLES,
        },
        {
            "change_type": "modified",
            "component_id": "keboola.ex-db",
            "config_id": "999",
            "path": "x",
        },
    ],
    "remote_only": [],
    "remote_only_rows": [],
}


class FakeSync:
    def __init__(self, diff: dict[str, Any] | None = None) -> None:
        self.diff_result = DIFF if diff is None else diff
        self.pulls: list[tuple[Path, dict[str, Any]]] = []
        self.pushes: list[tuple[Path, dict[str, Any]]] = []
        self.client_factory: Any = None
        self.push_result: dict[str, Any] = {"status": "pushed", "errors": []}

    def diff(self, alias: str, project_root: Path, branch_override: Any = None) -> dict[str, Any]:
        return self.diff_result

    def pull(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        # The remote state: every config file says "remote".
        for path in project_root.rglob("_config.yml"):
            data = _read(path)
            data["parameters"] = {"v": "remote"}
            path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        self.pulls.append((project_root, kwargs))
        return {"status": "pulled"}

    def push(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        self.pushes.append((project_root, kwargs))
        if self.client_factory is not None:
            with self.client_factory("https://connection.keboola.com", TOKEN) as client:
                client.list_components_with_configs(branch_id=1)
        held = [f"{c.component_id}/{c.id}" for c in load_manifest(project_root).configurations]
        self.push_result["held"] = held
        return self.push_result


def _service(tmp_path: Path, client: MagicMock, sync: FakeSync, run: Any) -> SyncDriftService:
    def factory(client_factory: Any) -> FakeSync:
        sync.client_factory = client_factory
        return sync

    return SyncDriftService(
        config_store=_store(tmp_path),
        client_factory=lambda url, token: client,
        runner=run,
        sync_service_factory=factory,
        clock=lambda: NOW,
    )


class TestDrift:
    def test_reports_cascades_without_open_pr(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod"))
        assert result["status"] == "checked"
        cascades = result["cascades"]
        # 10:10 (orders) and 12:30 (t1 row) are more than 60 min apart.
        assert [c["configs"] for c in cascades] == [[EX], [TR]]
        orders = cascades[0]["changes"]
        # The apply-workflow version (PR #12) and the one before the last commit are not drift.
        assert [c["version"] for c in orders] == [4]
        assert orders[0]["author"] == "Alice"
        assert cascades[1]["changes"][0]["change_description"] == "tuned SQL"
        assert "DRIFT_CONFLICT" in {w["code"] for w in result["warnings"]}
        assert result["prs"] == []

    def test_history_failure_falls_back_to_one_cascade(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_config_versions.side_effect = KeboolaApiError("boom", 500, ErrorCode.API_ERROR)
        service = _service(tmp_path, client, FakeSync(), FakeGh())
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod"))
        assert result["history_available"] is False
        assert [c["configs"] for c in result["cascades"]] == [[EX, TR]]
        assert "DRIFT_HISTORY_UNAVAILABLE" in {w["code"] for w in result["warnings"]}
        versions = {c["config"]: c["version"] for c in result["cascades"][0]["changes"]}
        assert versions == {EX: 9, TR: 8}

    def test_config_already_in_pr_at_this_version_is_not_new(
        self, repo: Path, tmp_path: Path
    ) -> None:
        body = DriftBlock(configs=[TR], base_versions={TR: 8}, last_change="2026-12-03T12:30:00Z")
        prs = [
            {"number": 5, "headRefName": "kbagent-drift/a", "body": body.render(), "reviews": []}
        ]
        service = _service(tmp_path, _client(), FakeSync(), FakeGh(prs=prs))
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod"))
        assert [c["configs"] for c in result["cascades"]] == [[EX]]

    def test_open_pr_refuses_off_the_base_branch(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "checkout", "-q", "-b", "feature")
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        with pytest.raises(ConfigError, match="base branch 'main'"):
            service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True))

    def test_open_pr_refuses_uncommitted_changes(self, repo: Path, tmp_path: Path) -> None:
        (repo / "kbc" / "main" / ORDERS / "_config.yml").write_text(
            "edited: true\n", encoding="utf-8"
        )
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        with pytest.raises(ConfigError, match="uncommitted"):
            service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True))

    def test_open_pr_needs_gh(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh(auth_ok=False))
        with pytest.raises(KeboolaApiError) as exc:
            service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True))
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE

    def test_dry_run_plans_branches_and_changes_nothing(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "branch", "kbagent-drift/2026-12-03-1")
        gh = FakeGh()
        sync = FakeSync()
        service = _service(tmp_path, _client(), sync, gh)
        result = service.drift(
            DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True, dry_run=True)
        )
        assert result["status"] == "dry_run"
        assert [(p["action"], p["branch"]) for p in result["prs"]] == [
            ("would_create", "kbagent-drift/2026-12-03-2"),
            ("would_create", "kbagent-drift/2026-12-03-3"),
        ]
        assert sync.pulls == []
        assert gh.made("pr", "create") == []

    def test_open_pr_pushes_one_branch_per_cascade(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh()
        sync = FakeSync()
        service = _service(tmp_path, _client(), sync, gh)
        head = _git(repo, "rev-parse", "HEAD")
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True))
        assert result["errors"] == []
        assert [(p["action"], p["branch"]) for p in result["prs"]] == [
            ("created", "kbagent-drift/2026-12-03-1"),
            ("created", "kbagent-drift/2026-12-03-2"),
        ]
        assert sync.pulls[0][1]["theirs"] is True
        # Branch 1 holds only the orders change, with a drift: commit message.
        _git(repo, "fetch", "-q", "origin")
        log = _git(repo, "log", "-1", "--format=%s", "origin/kbagent-drift/2026-12-03-1")
        assert log.strip() == "drift: 1 change(s) by Alice (10:10-10:10 UTC)"
        changed = _git(repo, "diff", "--name-only", "main", "origin/kbagent-drift/2026-12-03-1")
        assert changed.split() == [f"kbc/main/{ORDERS}/_config.yml"]
        changed = _git(repo, "diff", "--name-only", "main", "origin/kbagent-drift/2026-12-03-2")
        assert f"kbc/main/{TRANSFORM}/_config.yml" in changed.split()
        assert f"kbc/main/{VARIABLES}/_config.yml" not in changed.split()
        # PRs: label, title, machine-readable block.
        creates = gh.made("pr", "create")
        assert len(creates) == 2
        assert all("kbagent-drift" in c for c in creates)
        assert (
            creates[0][creates[0].index("--title") + 1]
            == "Drift: 1 change by Alice (10:10-10:10 UTC)"
        )
        block = DriftBlock.parse(gh.bodies[0])
        assert block is not None and block.configs == [EX] and block.base_versions == {EX: 4}
        assert gh.made("label", "create")
        # The base checkout did not move and no worktree is left behind.
        assert _git(repo, "rev-parse", "HEAD") == head
        assert _git(repo, "status", "--porcelain") == ""
        assert len(_git(repo, "worktree", "list").splitlines()) == 1

    def test_open_pr_updates_a_joined_pr(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "push", "-q", "origin", "main:refs/heads/kbagent-drift/2026-12-02-1")
        body = DriftBlock(configs=[TR], base_versions={TR: 7}, last_change="2026-12-03T12:00:00Z")
        prs = [
            {
                "number": 5,
                "headRefName": "kbagent-drift/2026-12-02-1",
                "body": render_body(body),
                "url": "https://github.com/acme/kbc/pull/5",
                "reviews": [],
            }
        ]
        gh = FakeGh(prs=prs)
        service = _service(tmp_path, _client(), FakeSync(), gh)
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True))
        updated = [p for p in result["prs"] if p["pr"] == 5]
        assert updated and updated[0]["action"] == "updated"
        edits = gh.made("pr", "edit")
        assert edits and edits[0][3] == "5"
        joined = DriftBlock.parse(gh.bodies[-1])
        # TR is in the PR already; EX starts before the PR's last change, so it joins too.
        assert joined is not None and set(joined.configs) == {TR, EX}
        assert joined.base_versions[TR] == 8
        _git(repo, "fetch", "-q", "origin")
        subject = _git(repo, "log", "-1", "--format=%s", "origin/kbagent-drift/2026-12-02-1")
        assert subject.startswith("drift: 2 change(s)")

    def test_branch_whose_pr_was_not_opened_is_reused(self, repo: Path, tmp_path: Path) -> None:
        # Run 1: both branches are pushed, opening the PRs fails.
        failing = FakeGh(fail_create=True)
        first = _service(tmp_path / "run1", _client(), FakeSync(), failing).drift(
            DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True)
        )
        assert [e["error_code"] for e in first["errors"]] == ["GIT_COMMAND_FAILED"] * 2
        # Run 2: the same drift finds those branches by the block in their last commit.
        gh = FakeGh()
        second = _service(tmp_path / "run2", _client(), FakeSync(), gh).drift(
            DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True)
        )
        assert second["errors"] == []
        assert [(p["action"], p["branch"]) for p in second["prs"]] == [
            ("created", "kbagent-drift/2026-12-03-1"),
            ("created", "kbagent-drift/2026-12-03-2"),
        ]
        assert [p["committed"] for p in second["prs"]] == [False, False]
        heads = _git(repo, "ls-remote", "--heads", "origin")
        assert "kbagent-drift/2026-12-03-3" not in heads
        assert len(gh.made("pr", "list", "--head")) == 2

    def test_branch_of_a_closed_pr_is_not_reused(self, repo: Path, tmp_path: Path) -> None:
        _service(tmp_path / "run1", _client(), FakeSync(), FakeGh(fail_create=True)).drift(
            DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True)
        )
        # Every `gh pr list` (open drift PRs and --head lookups) answers with a closed PR.
        closed = FakeGh(prs=[{"number": 9, "headRefName": "x", "body": "", "reviews": []}])
        result = _service(tmp_path / "run2", _client(), FakeSync(), closed).drift(
            DriftOptions(project_root=repo / "kbc", alias="prod", open_pr=True, dry_run=True)
        )
        assert [p["branch"] for p in result["prs"]] == [
            "kbagent-drift/2026-12-03-3",
            "kbagent-drift/2026-12-03-4",
        ]


class TestGitOriginatedVersions:
    @pytest.mark.parametrize(
        "description",
        [
            "PR #12 abc1234 by dev: add orders extractor",
            "deletions approved by octocat in run https://github.com/acme/kbc/actions/runs/1",
        ],
    )
    def test_workflow_versions_are_not_drift(self, description: str) -> None:
        assert git_originated(description)
        history = [
            _version(5, "2026-12-03T10:00:00+0000", "CI", description),
            _version(4, "2026-12-03T09:00:00+0000", "Alice", "edited in UI"),
        ]
        assert [v["version"] for v in _new_versions(history, 3, None)] == [4]

    @pytest.mark.parametrize("description", ["", "edited in UI", "see PR #12", "deletions"])
    def test_other_descriptions_are_drift(self, description: str) -> None:
        assert not git_originated(description)


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


def _pr_view(
    number: int, block: DriftBlock, state: str = "OPEN", branch: str = ""
) -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "headRefName": branch or f"kbagent-drift/2026-12-03-{number}",
        "body": render_body(block),
        "url": f"https://github.com/acme/kbc/pull/{number}",
        "labels": [{"name": "kbagent-drift"}],
    }


class TestReconcile:
    def _plan(
        self, repo: Path, tmp_path: Path, block: DriftBlock, client: MagicMock, **kw: Any
    ) -> Any:
        gh = FakeGh(views={42: _pr_view(42, block)})
        service = _service(tmp_path, client, FakeSync(), gh)
        options = ReconcileOptions(project_root=repo / "kbc", alias="prod", from_pr=42, **kw)
        return service, service.plan_reconcile(options)

    def test_same_version_is_ready(self, repo: Path, tmp_path: Path) -> None:
        _, plan = self._plan(
            repo, tmp_path, DriftBlock(configs=[TR], base_versions={TR: 8}), _client()
        )
        assert plan.ready == [TR]
        assert plan.errors == []
        assert plan.items[0]["action"] == "overwrite"

    def test_newer_version_is_a_sync_conflict(self, repo: Path, tmp_path: Path) -> None:
        _, plan = self._plan(
            repo, tmp_path, DriftBlock(configs=[TR], base_versions={TR: 7}), _client()
        )
        assert plan.ready == []
        assert plan.errors[0]["error_code"] == "SYNC_CONFLICT"
        assert plan.errors[0]["remote_version"] == 8

    def test_added_and_deleted_configs_are_refused(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        listing = _listing(version=8)
        listing[1]["configurations"] = []  # 201 deleted in Keboola
        listing.append({"id": "keboola.new", "configurations": [{"id": "1", "version": 1}]})
        client.list_components_with_configs.return_value = listing
        block = DriftBlock(
            configs=[EX, "keboola.new/1"], base_versions={EX: None, "keboola.new/1": 1}
        )
        _, plan = self._plan(repo, tmp_path, block, client)
        assert plan.ready == []
        assert {e["error_code"] for e in plan.errors} == {"NOT_FOUND"}

    def test_config_outside_the_pr_is_invalid(self, repo: Path, tmp_path: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(
                repo,
                tmp_path,
                DriftBlock(configs=[TR], base_versions={TR: 8}),
                _client(),
                configs=(EX,),
            )
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_not_a_drift_pr(self, repo: Path, tmp_path: Path) -> None:
        view = _pr_view(42, DriftBlock(configs=[TR]))
        view["labels"] = []
        service = _service(tmp_path, _client(), FakeSync(), FakeGh(views={42: view}))
        with pytest.raises(KeboolaApiError) as exc:
            service.plan_reconcile(
                ReconcileOptions(project_root=repo / "kbc", alias="prod", from_pr=42)
            )
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_nothing_named_is_invalid(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        with pytest.raises(KeboolaApiError) as exc:
            service.plan_reconcile(ReconcileOptions(project_root=repo / "kbc", alias="prod"))
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_apply_pushes_a_copy_with_only_the_ready_configs(
        self, repo: Path, tmp_path: Path
    ) -> None:
        sync = FakeSync()
        gh = FakeGh(views={42: _pr_view(42, DriftBlock(configs=[TR], base_versions={TR: 8}))})
        service = _service(tmp_path, _client(), sync, gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", from_pr=42)
        )
        result = service.apply_reconcile(plan)
        assert result["errors"] == []
        assert result["summary"]["reconciled"] == 1
        root, kwargs = sync.pushes[0]
        assert kwargs["force"] is True
        assert sync.push_result["held"] == [TR]
        assert root != repo / "kbc"
        # The base checkout is not written.
        assert _git(repo, "status", "--porcelain") == ""

    def test_version_moved_before_the_push_stops_it(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        sync = FakeSync()
        gh = FakeGh(views={42: _pr_view(42, DriftBlock(configs=[TR], base_versions={TR: 8}))})
        service = _service(tmp_path, client, sync, gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", from_pr=42)
        )
        client.list_components_with_configs.return_value = _listing(version=9)
        with pytest.raises(KeboolaApiError) as exc:
            service.apply_reconcile(plan)
        assert exc.value.error_code == ErrorCode.SYNC_CONFLICT

    def test_guarded_client_passes_an_unchanged_listing(self) -> None:
        inner = MagicMock()
        inner.list_components_with_configs.return_value = _listing(version=8)
        guarded = _GuardedClient(inner, {TR: 8})
        with guarded as client:
            assert client.list_components_with_configs(branch_id=1)[0]["id"].startswith("keboola")
            client.update_config("x")
        inner.update_config.assert_called_once_with("x")


# ---------------------------------------------------------------------------
# drift-merge
# ---------------------------------------------------------------------------


class TestDriftMerge:
    def test_needs_two_prs(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        with pytest.raises(KeboolaApiError) as exc:
            service.drift_merge(repo / "kbc", [3, 3])
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_gh_missing(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh(auth_ok=False))
        with pytest.raises(KeboolaApiError) as exc:
            service.drift_merge(repo / "kbc", [3, 4])
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE

    def test_refuses_two_base_versions(self, repo: Path, tmp_path: Path) -> None:
        views = {
            3: _pr_view(3, DriftBlock(configs=[TR], base_versions={TR: 7})),
            4: _pr_view(4, DriftBlock(configs=[TR], base_versions={TR: 8})),
        }
        gh = FakeGh(views=views)
        service = _service(tmp_path, _client(), FakeSync(), gh)
        with pytest.raises(KeboolaApiError) as exc:
            service.drift_merge(repo / "kbc", [3, 4])
        assert exc.value.error_code == ErrorCode.SYNC_CONFLICT
        assert gh.made("pr", "close") == []

    def test_merges_configs_into_the_first_and_closes_the_rest(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # Two drift branches, each with one config's remote state.
        for number, path in ((3, ORDERS), (4, TRANSFORM)):
            branch = f"kbagent-drift/2026-12-03-{number}"
            _git(repo, "checkout", "-q", "-b", branch, "main")
            target = repo / "kbc" / "main" / path / "_config.yml"
            data = _read(target)
            data["parameters"] = {"v": f"pr{number}"}
            target.write_text(yaml.safe_dump(data), encoding="utf-8")
            _git(repo, "commit", "-q", "-am", f"drift: {number}")
            _git(repo, "push", "-q", "origin", branch)
        _git(repo, "checkout", "-q", "main")
        views = {
            3: _pr_view(3, DriftBlock(configs=[EX], base_versions={EX: 4})),
            4: _pr_view(4, DriftBlock(configs=[TR], base_versions={TR: 8})),
        }
        gh = FakeGh(views=views)
        service = _service(tmp_path, _client(), FakeSync(), gh)
        result = service.drift_merge(repo / "kbc", [3, 4])
        assert result["status"] == "merged"
        assert result["configs"] == [EX, TR]
        _git(repo, "fetch", "-q", "origin")
        merged = _git(
            repo, "show", f"origin/kbagent-drift/2026-12-03-3:kbc/main/{TRANSFORM}/_config.yml"
        )
        assert yaml.safe_load(merged)["parameters"]["v"] == "pr4"
        subject = _git(repo, "log", "-1", "--format=%s", "origin/kbagent-drift/2026-12-03-3")
        assert subject.startswith("drift: merge Drift PR(s) #4 into #3")
        closes = gh.made("pr", "close")
        assert closes and closes[0][3] == "4"
        block = DriftBlock.parse(gh.bodies[-1])
        assert block is not None and block.base_versions == {EX: 4, TR: 8}

    def test_dry_run_changes_nothing(self, repo: Path, tmp_path: Path) -> None:
        views = {
            3: _pr_view(3, DriftBlock(configs=[EX], base_versions={EX: 4})),
            4: _pr_view(4, DriftBlock(configs=[TR], base_versions={TR: 8})),
        }
        gh = FakeGh(views=views)
        result = _service(tmp_path, _client(), FakeSync(), gh).drift_merge(
            repo / "kbc", [3, 4], dry_run=True
        )
        assert result["status"] == "dry_run"
        assert gh.made("pr", "edit") == [] and gh.made("pr", "close") == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def _invoke(self, store: ConfigStore, *args: str) -> Any:
        return runner.invoke(app, ["--config-dir", str(store.config_dir), *args])

    def _patch(self, monkeypatch: pytest.MonkeyPatch, service: SyncDriftService) -> None:
        monkeypatch.setattr(
            "keboola_agent_cli.cli.SyncDriftService", lambda **_: service, raising=False
        )

    def test_drift_json(self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store, "--json", "sync", "drift", "-p", "prod", "-d", str(repo / "kbc")
        )
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.stdout)
        assert envelope["data"]["summary"]["cascades"] == 2
        assert "DRIFT_CONFLICT" in {w["code"] for w in envelope["warnings"]}

    def test_drift_human(self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store, "sync", "drift", "-p", "prod", "-d", str(repo / "kbc")
        )
        assert result.exit_code == 0, result.output
        assert "Drift: 1 change by Alice" in result.stdout

    def test_gap_minutes_must_be_positive(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "sync", "drift", "-d", str(repo / "kbc"), "--gap-minutes", "0"
        )
        assert result.exit_code == 2

    def test_reconcile_asks_and_refuses_without_a_terminal(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = FakeSync()
        gh = FakeGh(views={42: _pr_view(42, DriftBlock(configs=[TR], base_versions={TR: 8}))})
        service = _service(tmp_path, _client(), sync, gh)
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store,
            "sync",
            "reconcile",
            "-p",
            "prod",
            "-d",
            str(repo / "kbc"),
            "--from-pr",
            "42",
        )
        assert result.exit_code == 2
        assert sync.pushes == []

    def test_reconcile_dry_run_and_yes(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = FakeSync()
        gh = FakeGh(views={42: _pr_view(42, DriftBlock(configs=[TR], base_versions={TR: 8}))})
        service = _service(tmp_path, _client(), sync, gh)
        self._patch(monkeypatch, service)
        base = ["sync", "reconcile", "-p", "prod", "-d", str(repo / "kbc"), "--from-pr", "42"]
        dry = self._invoke(service._config_store, "--json", *base, "--dry-run")
        assert dry.exit_code == 0, dry.output
        assert json.loads(dry.stdout)["data"]["status"] == "dry_run"
        assert sync.pushes == []
        done = self._invoke(service._config_store, *base, "--yes")
        assert done.exit_code == 0, done.output
        assert len(sync.pushes) == 1

    def test_reconcile_conflict_exits_1(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gh = FakeGh(views={42: _pr_view(42, DriftBlock(configs=[TR], base_versions={TR: 7}))})
        service = _service(tmp_path, _client(), FakeSync(), gh)
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store,
            "--json",
            "sync",
            "reconcile",
            "-p",
            "prod",
            "-d",
            str(repo / "kbc"),
            "--from-pr",
            "42",
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout)["data"]["errors"][0]["error_code"] == "SYNC_CONFLICT"

    def test_drift_merge_needs_two_prs(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "--json", "sync", "drift-merge", "-d", str(repo / "kbc"), "--pr", "3"
        )
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "INVALID_ARGUMENT"


def test_cascade_dicts_are_json_ready() -> None:
    cascade = Cascade(changes=[_change(EX, _t(10)), _change(TR, _t(10) + timedelta(minutes=5))])
    data = json.loads(json.dumps(cascade.to_dict()))
    assert data["start"] == "2026-12-03T10:00:00Z"
    assert data["time_range"] == "10:00-10:05 UTC"
