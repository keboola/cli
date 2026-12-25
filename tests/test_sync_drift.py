"""Tests for ``sync drift`` / ``sync reconcile`` / ``sync drift-merge`` (#1065, PR-mode D2).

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
from keboola_agent_cli.services._drift_github import GitHub, redact
from keboola_agent_cli.services._drift_model import (
    Cascade,
    DriftBlock,
    DriftChange,
    DriftScope,
    OpenDriftPr,
    block_for,
    clean_text,
    commit_message,
    group_cascades,
    merge_blocks,
    parse_time,
    pr_title,
    render_body,
    update_body,
)
from keboola_agent_cli.services._drift_scan import drifted_configs, git_originated, pick_versions
from keboola_agent_cli.services._drift_tree import (
    MASK_PLACEHOLDER,
    apply_configs,
    mask_plaintext_secrets,
    reconcile_tree,
)
from keboola_agent_cli.services._sync_in_sync import RefreshedBaselines
from keboola_agent_cli.services._sync_local_files import check_local_files
from keboola_agent_cli.services.sync_drift_service import (
    DriftOptions,
    GuardedClient,
    ReconcileOptions,
    SyncDriftService,
)
from keboola_agent_cli.sync.config_format import api_config_to_local, api_row_to_local
from keboola_agent_cli.sync.diff_engine import config_hash
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
TOKEN = "901-drift-fakeTestToken"
PROJECT_ID = 258
SCOPE = DriftScope(PROJECT_ID, "kbc")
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


def _block(versions: dict[str, int | None], last: str | None = None, **kw: Any) -> DriftBlock:
    kw.setdefault("project_id", PROJECT_ID)
    kw.setdefault("directory", "kbc")
    return DriftBlock(configs=list(versions), base_versions=versions, last_change=last, **kw)


def _pr(
    number: int, configs: list[str], last: datetime | None, reviewed: bool = False
) -> OpenDriftPr:
    block = _block({k: 5 for k in configs}, last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else None)
    return OpenDriftPr(
        number=number,
        branch=f"kbagent-drift/x-{number}",
        reviewed=reviewed,
        block=block,
        base="main",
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

    def test_changes_of_one_config_stay_in_one_cascade(self) -> None:
        changes = [_change(EX, _t(9)), _change(TR, _t(12)), _change(EX, _t(14), version=3)]
        cascades = self._group(changes)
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

    def test_after_a_review_new_changes_go_to_a_new_pr(self) -> None:
        pr = _pr(7, [EX], last=_t(10), reviewed=True)
        cascades = self._group([_change(TR, _t(10, 30))], open_prs=[pr])
        assert cascades[0].pr is None

    def test_newest_pr_decides_even_when_an_older_one_is_unreviewed(self) -> None:
        older = _pr(6, [VA], last=_t(9, 50))
        newest = _pr(7, [EX], last=_t(10), reviewed=True)
        cascades = self._group([_change(TR, _t(10, 30))], open_prs=[older, newest])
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
        assert [c.configs for c in self._group(changes)] == [[EX], [TR, VA]]

    def test_titles(self) -> None:
        changes = [_change(EX, _t(10, 5), "Alice"), _change(TR, _t(10, 40), "Bob")]
        assert pr_title(changes) == "Drift: 2 changes by Alice, Bob (10:05-10:40 UTC)"
        assert commit_message(changes) == "drift: 2 change(s) by Alice, Bob (10:05-10:40 UTC)"
        assert pr_title(changes[:1]) == "Drift: 1 change by Alice (10:05-10:05 UTC)"

    def test_parse_time_accepts_storage_offsets(self) -> None:
        assert parse_time("2026-12-03T11:00:00+0100") == _t(10)
        assert parse_time("2026-12-03T10:00:00Z") == _t(10)
        assert parse_time("garbage") is None


class TestSanitising:
    def test_clean_text_neutralises_mentions_issue_links_and_newlines(self) -> None:
        text = clean_text("fix @bob\nCo-authored-by: x #12\x1b[31m")
        assert "\n" not in text and "\x1b" not in text
        assert "@\u200bbob" in text and "#\u200b12" in text
        assert clean_text(text) == text

    def test_titles_commit_messages_and_bodies_are_sanitised(self) -> None:
        change = DriftChange(
            "keboola.ex-db",
            "201",
            "remote_modified",
            version=3,
            author="@eve\nx",
            time=_t(10),
            change_description="see #4 @team",
        )
        assert "@\u200beve x" in pr_title([change])
        assert "\n" not in commit_message([change])
        body = render_body(block_for(Cascade(changes=[change]), {EX: 3}, SCOPE))
        assert "@team" not in body and "#4 " not in body


# ---------------------------------------------------------------------------
# PR block
# ---------------------------------------------------------------------------


class TestBlock:
    def test_owner_comparison(self, repo: Path) -> None:
        from keboola_agent_cli.services._drift_publish import drift_comparison

        path = repo / "kbc" / "main" / ORDERS / "_config.yml"
        data = _read(path)
        secret = "ghp_" + "x" * 24
        data.update(name="New <orders> @team", description=secret, is_disabled=True)
        path.write_text(yaml.safe_dump(data))
        _git(repo, "commit", "-qam", "Changed orders")
        comparison = drift_comparison(GitHub(repo), repo, "main")
        row = {
            "config": EX,
            "config_name": "Orders",
            "author": "Alice",
            "time": "2026-12-03T11:10:00+01:00",
            "change_description": secret,
        }
        block = _block({EX: 4}, changes=[row])
        body = render_body(block, comparison)
        visible = body.split("<details>")[0]
        assert "Alice changed Orders in Keboola on 2026-12-03 at 10:10:00 UTC." in visible
        assert "| Status | enabled | disabled |" in visible and "Files changed" in visible
        assert secret not in body and "masked" in visible and "@team" not in visible
        assert "&lt;orders&gt;" in visible and "kbagent-reject" in visible
        assert DriftBlock.parse(body) is not None

    def test_owner_comparison_reads_the_description_file_and_follows_a_rename(
        self, repo: Path
    ) -> None:
        from keboola_agent_cli.services._drift_publish import drift_comparison

        folder = repo / "kbc" / "main" / ORDERS
        data = _read(folder / "_config.yml")
        data.pop("description", None)
        component_id, config_id = EX.split("/")
        data["_keboola"] = {"component_id": component_id, "config_id": config_id}
        (folder / "_config.yml").write_text(yaml.safe_dump(data))
        (folder / "_description.md").write_text("Net sales")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Description in its own file")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

        (folder / "_description.md").write_text("Gross sales")
        manifest = repo / "kbc" / ".keboola" / "manifest.json"
        manifest.write_text(manifest.read_text() + "\n")
        _git(repo, "commit", "-qam", "Edited in Keboola")
        text = "\n".join(drift_comparison(GitHub(repo), repo, "main"))
        assert "| Description | Net sales | Gross sales |" in text
        assert "manifest.json" not in text

        (folder / "_config.yml").write_text(yaml.safe_dump({**data, "name": "Renamed"}))
        folder.rename(folder.with_name("renamed"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Renamed in Keboola")
        rows = [
            line
            for line in drift_comparison(GitHub(repo), repo, "main")
            if line.startswith("| Renamed")
        ]
        assert rows == [
            f"| Renamed | Name | {data['name']} | Renamed |",
            "| Renamed | Description | Net sales | Gross sales |",
        ]

    def test_round_trip(self) -> None:
        block = _block(
            {EX: 4, TR: None},
            "2026-12-03T10:00:00Z",
            changes=[{"config": EX, "version": 4, "change_description": "a --> b > c"}],
        )
        body = render_body(block)
        assert "-->" not in block.render()[len("<!-- kbagent-drift") : -len(" -->")]
        assert DriftBlock.parse(body) == block

    def test_absent_block(self) -> None:
        assert DriftBlock.parse("just a PR") is None
        assert DriftBlock.parse(None) is None

    @pytest.mark.parametrize(
        "payload",
        [
            "{not json}",
            '{"configs": "x"}',
            '{"configs": ["no-slash"], "base_versions": {"no-slash": 1}, "project_id": 1, "directory": "."}',
            '{"configs": ["a/1"], "base_versions": {"a/1": "7"}, "project_id": 1, "directory": "."}',
            '{"configs": ["a/1"], "base_versions": {}, "project_id": 1, "directory": "."}',
            '{"configs": ["a/1"], "base_versions": {"a/1": 1}, "directory": "."}',
            '{"configs": ["a/1"], "base_versions": {"a/1": 1}, "project_id": 1, "directory": "../x"}',
            '{"configs": ["a/1"], "base_versions": {"a/1": 1}, "project_id": 1, "directory": ".", "x": 1}',
            '{"configs": ["a/1"], "base_versions": {"a/1": 1}, "project_id": 1, "directory": ".", "changes": [{"author": 5}]}',
        ],
    )
    def test_malformed_block_raises(self, payload: str) -> None:
        with pytest.raises(ValueError):
            DriftBlock.parse(f"<!-- kbagent-drift {payload} -->")

    def test_block_for_adds_only_the_written_configs(self) -> None:
        pr = _pr(7, [EX], last=_t(9))
        assert pr.block is not None
        pr.block.changes.append(
            {"config": EX, "version": 5, "kind": "remote_modified", "time": "2026-12-03T09:00:00Z"}
        )
        changes = [_change(TR, _t(9, 30), version=8), _change(VA, _t(9, 40), version=2)]
        block = block_for(Cascade(changes=changes, pr=pr), {TR: 8, VA: 2}, SCOPE, written=[TR])
        assert block.configs == [EX, TR]
        assert block.base_versions == {EX: 5, TR: 8}
        assert [r["config"] for r in block.changes] == [EX, TR]
        assert block.scope == SCOPE

    def test_update_body_keeps_text_outside_the_section(self) -> None:
        old = "Notes by the reviewer.\n\n" + render_body(_block({EX: 4}))
        new = update_body(old, _block({EX: 4, TR: 8}))
        assert new.startswith("Notes by the reviewer.")
        parsed = DriftBlock.parse(new)
        assert parsed is not None and parsed.configs == [EX, TR]

    def test_merge_blocks_unites(self) -> None:
        merged = merge_blocks(
            [
                _block({EX: 3}, "2026-12-03T09:00:00Z"),
                _block({TR: 9, EX: 3}, "2026-12-03T11:00:00Z"),
            ]
        )
        assert merged.configs == [EX, TR]
        assert merged.base_versions == {EX: 3, TR: 9}
        assert merged.last_change == "2026-12-03T11:00:00Z"

    def test_merge_blocks_refuses_two_base_versions(self) -> None:
        with pytest.raises(ValueError, match=r"keboola\.ex-db/201"):
            merge_blocks([_block({EX: 3}), _block({EX: 4})])

    def test_merge_blocks_refuses_two_scopes(self) -> None:
        with pytest.raises(ValueError, match="different projects"):
            merge_blocks([_block({EX: 3}), _block({TR: 4}, directory="other")])


# ---------------------------------------------------------------------------
# drift scan
# ---------------------------------------------------------------------------


def _version(number: int, when: str, author: str, description: str = "") -> dict[str, Any]:
    return {
        "version": number,
        "created": when,
        "creatorToken": {"id": 1, "description": author},
        "changeDescription": description,
    }


class TestScan:
    def test_row_drift_under_a_locally_modified_config_is_a_conflict(self) -> None:
        diff = {
            "changes": [
                {
                    "change_type": "remote_modified",
                    "component_id": "keboola.snowflake-transformation",
                    "is_row": True,
                    "parent_config_id": "301",
                    "config_id": "r1",
                },
                {
                    "change_type": "modified",
                    "component_id": "keboola.snowflake-transformation",
                    "config_id": "301",
                },
                {
                    "change_type": "remote_modified",
                    "component_id": "keboola.ex-db",
                    "config_id": "201",
                    "path": ORDERS,
                },
            ]
        }
        found = drifted_configs(diff)
        assert found.conflicts == [TR]
        assert list(found.drifted) == [EX]

    @pytest.mark.parametrize(
        "description",
        [
            "PR #12 abc1234 by dev: add orders extractor",
            "deletions started by octocat in run https://github.com/acme/kbc/actions/runs/1",
            "deletions approved by octocat in run https://github.com/acme/kbc/actions/runs/1",
        ],
    )
    def test_workflow_versions_are_not_drift(self, description: str) -> None:
        assert git_originated(description)
        history = [
            _version(5, "2026-12-03T10:00:00+0000", "CI", description),
            _version(4, "2026-12-03T09:00:00+0000", "Alice", "edited in UI"),
        ]
        assert [v["version"] for v in pick_versions(history, 3, None).picked] == [4]

    @pytest.mark.parametrize("description", ["", "edited in UI", "see PR #12", "deletions"])
    def test_other_descriptions_are_drift(self, description: str) -> None:
        assert not git_originated(description)

    def test_only_git_versions_is_not_drift_and_not_a_fallback(self) -> None:
        history = [_version(5, "2026-12-03T10:00:00+0000", "CI", "PR #3 abc by x: y")]
        pick = pick_versions(history, None, _t(9))
        assert pick.picked == [] and pick.git_only is True and pick.newest == 5
        # Nothing newer than the cutoff at all: not "git only".
        assert pick_versions(history, None, _t(11)).git_only is False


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
        fail_close: bool = False,
        head_prs: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.prs = prs or []
        self.views = views or {}
        self.auth_ok = auth_ok
        self.fail_create = fail_create
        self.fail_close = fail_close
        self.head_prs = head_prs or []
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
            data = self.head_prs if "--head" in args else self.prs
            return _completed(args, out=json.dumps(data))
        if args[1:3] == ["pr", "view"]:
            return _completed(args, out=json.dumps(self.views[int(args[3])]))
        if args[1:3] == ["pr", "create"]:
            if self.fail_create:
                return _completed(args, 1, err="GraphQL: was submitted too quickly")
            return _completed(args, out="https://github.com/acme/kbc/pull/77\n")
        if args[1:3] == ["pr", "close"] and self.fail_close:
            return _completed(args, 1, err="HTTP 502")
        return _completed(args)

    def made(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[1 : 1 + len(prefix)] == list(prefix)]


def _open_pr_item(
    number: int,
    block: DriftBlock,
    *,
    body: str | None = None,
    reviews: list[dict[str, Any]] | None = None,
    **kw: Any,
) -> dict[str, Any]:
    item = {
        "number": number,
        "headRefName": f"kbagent-drift/2026-12-02-{number}",
        "baseRefName": "main",
        "isCrossRepository": False,
        "body": render_body(block) if body is None else body,
        "url": f"https://github.com/acme/kbc/pull/{number}",
        "reviews": reviews or [],
    }
    item.update(kw)
    return item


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

    def test_failed_command_redacts_url_credentials(self, tmp_path: Path) -> None:
        err = "fatal: unable to access 'https://x-access-token:ghs_secret@github.com/acme/kbc.git/'"
        gh = GitHub(tmp_path, lambda args, **_: _completed(args, 1, err=err))
        with pytest.raises(KeboolaApiError) as exc:
            gh.run(["git", "push", "origin", "x"])
        assert exc.value.error_code == ErrorCode.GIT_COMMAND_FAILED
        assert "ghs_secret" not in exc.value.details["stderr"]
        assert "ghs_secret" not in exc.value.message
        assert redact("ssh://u:p@host/x") == "ssh://***@host/x"

    def test_commands_never_prompt(self, tmp_path: Path) -> None:
        seen: dict[str, str] = {}

        def run(args: list[str], **kwargs: Any) -> Any:
            seen.update(kwargs["env"])
            return _completed(args)

        GitHub(tmp_path, run).run(["git", "fetch"])
        assert seen["GIT_TERMINAL_PROMPT"] == "0"
        assert "BatchMode=yes" in seen["GIT_SSH_COMMAND"]

    def test_timeout_is_git_command_failed(self, tmp_path: Path) -> None:
        def run(args: list[str], **_: Any) -> Any:
            raise subprocess.TimeoutExpired(args, 1)

        with pytest.raises(KeboolaApiError) as exc:
            GitHub(tmp_path, run).run(["git", "fetch"])
        assert exc.value.error_code == ErrorCode.GIT_COMMAND_FAILED

    def test_open_prs_read_reviews_blocks_and_origin(self, tmp_path: Path) -> None:
        prs = [
            _open_pr_item(1, _block({EX: 3})),
            _open_pr_item(
                2,
                _block({EX: 3}),
                body="<!-- kbagent-drift {broken} -->",
                reviews=[{"state": "COMMENTED"}],
                isCrossRepository=True,
            ),
            _open_pr_item(3, _block({EX: 3}), body="", reviews=[{"state": "PENDING"}]),
        ]
        found = GitHub(tmp_path, FakeGh(prs=prs)).open_drift_prs()
        assert [(p.number, p.reviewed, p.block is not None, p.cross_repository) for p in found] == [
            (1, False, True, False),
            (2, True, False, True),
            (3, False, False, False),
        ]
        assert found[1].block_error and found[2].block_error

    @pytest.mark.parametrize(
        ("head", "base", "cross", "reason"),
        [
            ("feature/x", "main", False, "does not start"),
            ("kbagent-drift/a", "main", True, "fork"),
            ("kbagent-drift/a", "release", False, "base branch"),
        ],
    )
    def test_pr_refusal(self, head: str, base: str, cross: bool, reason: str) -> None:
        pr = OpenDriftPr(1, head, base=base, cross_repository=cross)
        assert reason in pr.refusal("main")
        assert OpenDriftPr(1, "kbagent-drift/a", base="main").refusal("main") == ""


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

    def test_never_overwrites_another_production_config(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        manifest = _manifest()
        manifest["configurations"][0]["path"] = ORDERS + "-renamed"
        manifest["configurations"].append(
            {"branchId": 1, "componentId": "keboola.ex-db", "id": "202", "path": ORDERS}
        )
        _write(source / ".keboola" / "manifest.json", manifest)
        target = _tree(tmp_path / "pr")
        applied = apply_configs(source, target, ["keboola.ex-db/202"])
        assert applied.skipped and applied.skipped[0]["config"] == "keboola.ex-db/202"
        assert _read(target / "main" / ORDERS / "_config.yml")["parameters"]["v"] == "base"

    def test_a_dev_branch_record_at_the_same_path_is_no_collision(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        target = _tree(tmp_path / "pr")
        manifest = _manifest()
        manifest["branches"].append({"id": 77, "path": "dev"})
        manifest["configurations"].append(
            {"branchId": 77, "componentId": "keboola.ex-db", "id": "999", "path": ORDERS}
        )
        _write(target / ".keboola" / "manifest.json", manifest)
        applied = apply_configs(source, target, [EX])
        assert applied.written == [EX] and applied.skipped == []

    def test_refuses_a_config_directory_with_a_symlink(self, tmp_path: Path) -> None:
        source = _tree(tmp_path / "remote", "remote")
        (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
        (source / "main" / ORDERS / "link").symlink_to(tmp_path / "secret.txt")
        target = _tree(tmp_path / "pr")
        applied = apply_configs(source, target, [EX])
        assert applied.written == []
        assert "symlink" in applied.skipped[0]["reason"]
        assert not (target / "main" / ORDERS / "link").exists()


class TestMasking:
    def test_plaintext_hash_values_are_masked_ciphertext_kept(self, tmp_path: Path) -> None:
        config = tmp_path / "cfg" / "_config.yml"
        _write(
            config,
            {
                "parameters": {
                    "#password": "hunter2",
                    "#token": "KBC::ProjectSecure::abc",
                    "db": {"#key": "plain"},
                }
            },
        )
        found = mask_plaintext_secrets(tmp_path / "cfg", tmp_path)
        assert sorted(f.key for f in found) == ["parameters.#password", "parameters.db.#key"]
        data = _read(config)
        assert data["parameters"]["#password"] == MASK_PLACEHOLDER
        assert data["parameters"]["#token"] == "KBC::ProjectSecure::abc"
        assert "hunter2" not in config.read_text(encoding="utf-8")


def _listing(
    version: int | None = 5, disabled: bool = False, rows: tuple[str, ...] = ("r1", "r2", "r3")
) -> list[dict[str, Any]]:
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
                        {"id": r, "name": r, "configuration": {"parameters": {"v": "remote"}}}
                        for r in rows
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
        copy = reconcile_tree(base, copy_root, [TR], listing)
        assert copy.held == [TR] and copy.refused == {}
        (entry,) = load_manifest(copy_root).configurations
        remote = listing[0]["configurations"][0]
        expected = config_hash(
            api_config_to_local("keboola.snowflake-transformation", remote, "301")
        )
        assert entry.metadata["pull_config_hash"] == expected
        assert "pull_hash" not in entry.metadata
        rows = {r.id: r for r in entry.rows}
        # r3 was added in Keboola: tracked with no directory, so push --force deletes it.
        assert set(rows) == {"r1", "r2", "r3"}
        assert rows["r1"].metadata["pull_config_hash"] == config_hash(
            api_row_to_local(remote["rows"][0], "keboola.snowflake-transformation")
        )
        assert not (copy_root / "main" / TRANSFORM / rows["r3"].path).exists()
        assert not (copy_root / "main" / VARIABLES).exists()
        assert not (copy_root / "main" / ORDERS).exists()
        assert _read(copy_root / "main" / TRANSFORM / "_config.yml")["is_disabled"] is False
        assert "is_disabled" not in _read(base / "main" / TRANSFORM / "_config.yml")

    def test_a_row_deleted_in_keboola_refuses_the_config(self, tmp_path: Path) -> None:
        base = _tree(tmp_path / "base")
        copy = reconcile_tree(base, tmp_path / "copy", [TR], _listing(rows=("r1",)))
        assert copy.held == []
        assert "r2" in copy.refused[TR] and "new ids" in copy.refused[TR]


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
    client.list_dev_branches.return_value = [{"id": 1, "name": "Main", "isDefault": True}]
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
    def __init__(self, diff: dict[str, Any] | None = None, secret: bool = False) -> None:
        self.diff_result = DIFF if diff is None else diff
        self.secret = secret
        self.pulls: list[tuple[Path, dict[str, Any]]] = []
        self.pushes: list[tuple[Path, dict[str, Any]]] = []
        self.pushed_files: dict[str, Any] = {}
        self.client_factory: Any = None
        self.diff_overrides: list[Any] = []
        self.push_result: dict[str, Any] = {"status": "pushed", "errors": []}
        self.refreshes: list[tuple[Path, list[str]]] = []
        self.refresh_error: Exception | None = None
        self.not_in_sync: set[str] = set()

    def diff(self, alias: str, project_root: Path, branch_override: Any = None) -> dict[str, Any]:
        self.diff_overrides.append(branch_override)
        return self.diff_result

    def pull(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        # The remote state: every config file says "remote".
        for path in project_root.rglob("_config.yml"):
            data = _read(path)
            data["parameters"] = {"v": "remote"}
            if self.secret and ORDERS in path.as_posix():
                data["parameters"]["#password"] = "hunter2"
            path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        self.pulls.append((project_root, kwargs))
        return {"status": "pulled"}

    def refresh_baselines(
        self,
        project_root: Path,
        keys: list[str],
        components: list[dict[str, Any]],
        known: dict[str, set[int]] | None = None,
    ) -> RefreshedBaselines:
        self.refreshes.append((project_root, list(keys)))
        if self.refresh_error is not None:
            raise self.refresh_error
        stale = [k for k in keys if k in self.not_in_sync]
        return RefreshedBaselines([k for k in keys if k not in stale], stale)

    def push(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        self.pushes.append((project_root, kwargs))
        if self.client_factory is not None:
            with self.client_factory("https://connection.keboola.com", TOKEN) as client:
                client.list_components_with_configs(branch_id=1)
        self.push_result["held"] = [
            f"{c.component_id}/{c.id}" for c in load_manifest(project_root).configurations
        ]
        for path in project_root.rglob("_config.yml"):
            self.pushed_files[path.relative_to(project_root).as_posix()] = _read(path)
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


def _drift(
    repo: Path,
    tmp_path: Path,
    gh: FakeGh,
    sync: FakeSync | None = None,
    client: MagicMock | None = None,
    **kw: Any,
) -> dict[str, Any]:
    service = _service(tmp_path, client or _client(), sync or FakeSync(), gh)
    return service.drift(DriftOptions(project_root=repo / "kbc", alias="prod", **kw))


class TestDrift:
    def test_reports_cascades_without_open_pr(self, repo: Path, tmp_path: Path) -> None:
        sync = FakeSync()
        result = _drift(repo, tmp_path, FakeGh(), sync)
        assert result["status"] == "checked"
        assert result["production_branch_id"] == 1 and sync.diff_overrides == [1]
        cascades = result["cascades"]
        assert [c["configs"] for c in cascades] == [[EX], [TR]]
        orders = cascades[0]["changes"]
        # The apply-workflow version (PR #12) and the one before the last commit are not drift.
        assert [c["version"] for c in orders] == [4]
        assert orders[0]["author"] == "Alice"
        assert cascades[1]["changes"][0]["change_description"] == "tuned SQL"
        # A conflict is reported as one, with its way out (#1065 b5 D3).
        (conflict,) = result["conflicts"]
        assert conflict["config"] == "keboola.variables/401"
        assert "--component-id keboola.variables --config-id 401" in conflict["message"]
        assert "DRIFT_CONFLICT" not in {w["code"] for w in result["warnings"]}
        assert result["prs"] == []

    def test_production_is_the_is_default_branch(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_dev_branches.return_value = [
            {"id": 1, "isDefault": False},
            {"id": 42, "isDefault": True},
        ]
        sync = FakeSync()
        _drift(repo, tmp_path, FakeGh(), sync, client)
        assert sync.diff_overrides == [42]
        assert client.list_config_versions.call_args.kwargs["branch_id"] == 42

    def test_history_failure_falls_back_to_one_cascade(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_config_versions.side_effect = KeboolaApiError("boom", 500, ErrorCode.API_ERROR)
        result = _drift(repo, tmp_path, FakeGh(), client=client)
        assert result["history_available"] is False
        assert [c["configs"] for c in result["cascades"]] == [[EX, TR]]
        assert "DRIFT_HISTORY_UNAVAILABLE" in {w["code"] for w in result["warnings"]}

    def test_git_only_versions_are_skipped_without_fallback(
        self, repo: Path, tmp_path: Path
    ) -> None:
        history = dict(HISTORY)
        history["301"] = [
            _version(8, "2026-12-03T12:30:00+0000", "CI", "deletions approved by x in run y")
        ]
        result = _drift(repo, tmp_path, FakeGh(), client=_client(history))
        assert result["history_available"] is True
        assert [c["configs"] for c in result["cascades"]] == [[EX]]
        assert result["summary"]["git_originated"] == 1

    def test_config_already_in_pr_at_this_version_is_not_new(
        self, repo: Path, tmp_path: Path
    ) -> None:
        prs = [_open_pr_item(5, _block({TR: 8}, "2026-12-03T12:30:00Z"))]
        result = _drift(repo, tmp_path, FakeGh(prs=prs))
        assert all(TR not in c["configs"] for c in result["cascades"])

    def test_unsafe_or_malformed_prs_are_skipped_with_a_warning(
        self, repo: Path, tmp_path: Path
    ) -> None:
        prs = [
            _open_pr_item(5, _block({TR: 7}), isCrossRepository=True),
            _open_pr_item(6, _block({TR: 7}), baseRefName="release"),
            _open_pr_item(7, _block({TR: 7}), body="<!-- kbagent-drift {broken} -->"),
            _open_pr_item(8, _block({TR: 7}, directory="other")),  # another sync dir: ignored
        ]
        result = _drift(repo, tmp_path, FakeGh(prs=prs))
        skipped = [w["message"] for w in result["warnings"] if w["code"] == "DRIFT_PR_SKIPPED"]
        assert len(skipped) == 3
        assert all(c["pr"] is None for c in result["cascades"])

    def test_open_pr_refuses_off_the_base_branch(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "checkout", "-q", "-b", "feature")
        with pytest.raises(ConfigError, match="base branch 'main'"):
            _drift(repo, tmp_path, FakeGh(), open_pr=True)

    def test_open_pr_refuses_uncommitted_changes(self, repo: Path, tmp_path: Path) -> None:
        (repo / "kbc" / "main" / ORDERS / "_config.yml").write_text(
            "edited: true\n", encoding="utf-8"
        )
        with pytest.raises(ConfigError, match="uncommitted"):
            _drift(repo, tmp_path, FakeGh(), open_pr=True)

    def test_open_pr_refuses_a_checkout_behind_origin(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "commit", "-q", "--allow-empty", "-m", "local only")
        with pytest.raises(ConfigError, match="origin/main"):
            _drift(repo, tmp_path, FakeGh(), open_pr=True)

    def test_open_pr_needs_gh(self, repo: Path, tmp_path: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            _drift(repo, tmp_path, FakeGh(auth_ok=False), open_pr=True)
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE

    def test_dry_run_plans_branches_and_changes_nothing(self, repo: Path, tmp_path: Path) -> None:
        _git(repo, "branch", "kbagent-drift/2026-12-03-1")
        gh = FakeGh()
        sync = FakeSync()
        result = _drift(repo, tmp_path, gh, sync, open_pr=True, dry_run=True)
        assert result["status"] == "dry_run"
        assert [(p["action"], p["branch"]) for p in result["prs"]] == [
            ("would_create", "kbagent-drift/2026-12-03-2"),
            ("would_create", "kbagent-drift/2026-12-03-3"),
        ]
        assert sync.pulls == []
        assert gh.made("pr", "create") == []

    def test_open_pr_pushes_one_branch_per_cascade_from_origin(
        self, repo: Path, tmp_path: Path
    ) -> None:
        gh = FakeGh()
        sync = FakeSync()
        head = _git(repo, "rev-parse", "HEAD")
        result = _drift(repo, tmp_path, gh, sync, open_pr=True)
        assert result["errors"] == []
        assert [(p["action"], p["branch"]) for p in result["prs"]] == [
            ("created", "kbagent-drift/2026-12-03-1"),
            ("created", "kbagent-drift/2026-12-03-2"),
        ]
        assert sync.pulls[0][1]["theirs"] is True and sync.pulls[0][1]["branch_override"] == 1
        _git(repo, "fetch", "-q", "origin")
        log = _git(repo, "log", "-1", "--format=%s", "origin/kbagent-drift/2026-12-03-1")
        assert log.strip() == "drift: 1 change(s) by Alice (10:10-10:10 UTC)"
        message = _git(repo, "log", "-1", "--format=%B", "origin/kbagent-drift/2026-12-03-1")
        assert DriftBlock.parse(message) is not None
        assert (
            _git(repo, "rev-parse", "origin/kbagent-drift/2026-12-03-1~1").strip() == head.strip()
        )
        changed = _git(repo, "diff", "--name-only", "main", "origin/kbagent-drift/2026-12-03-1")
        assert changed.split() == [f"kbc/main/{ORDERS}/_config.yml"]
        changed = _git(repo, "diff", "--name-only", "main", "origin/kbagent-drift/2026-12-03-2")
        assert f"kbc/main/{TRANSFORM}/_config.yml" in changed.split()
        assert f"kbc/main/{VARIABLES}/_config.yml" not in changed.split()
        creates = gh.made("pr", "create")
        assert len(creates) == 2 and all("kbagent-drift" in c for c in creates)
        assert (
            creates[0][creates[0].index("--title") + 1]
            == "Drift: 1 change by Alice (10:10-10:10 UTC)"
        )
        block = DriftBlock.parse(gh.bodies[0])
        assert block is not None and block.configs == [EX] and block.base_versions == {EX: 4}
        assert block.scope == SCOPE
        assert gh.made("label", "create")
        assert _git(repo, "rev-parse", "HEAD") == head
        assert _git(repo, "status", "--porcelain") == ""
        assert len(_git(repo, "worktree", "list").splitlines()) == 1

    @pytest.mark.parametrize(
        "key", ["#password", "password", "#pin", "variables", "headers", "endpoint"]
    )
    @pytest.mark.parametrize("mixed", [False, True])
    def test_credential_drift_excluded(
        self, repo: Path, tmp_path: Path, key: str, mixed: bool
    ) -> None:
        class Unsafe(FakeSync):
            def pull(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
                result = super().pull(alias, project_root, **kwargs)
                path = project_root / "main" / ORDERS / "_config.yml"
                data = _read(path)
                data["parameters"][key] = {
                    "headers": {"Authorization": "Basic " + "YWJjOjEyMw=="},
                    "endpoint": "https://hooks.slack.com/services/"
                    + "TESTA/TESTB/public-test-marker",
                    "#pin": 123456789,
                    "variables": [{"name": "#pin", "value": 123456789}],
                }.get(key, "public-test-marker")
                path.write_text(yaml.safe_dump(data), encoding="utf-8")
                return result

        diff = dict(DIFF)
        if not mixed:
            diff["changes"] = DIFF["changes"][:1]
        result = _drift(repo, tmp_path, FakeGh(), Unsafe(diff), open_pr=True, gap_minutes=1440)
        assert "123456789" not in str(result)
        assert "public-test-marker" not in str(result)
        warnings = str(result["warnings"])
        assert "DRIFT_PLAINTEXT_SECRET" in warnings and key in warnings and "Keboola" in warnings
        _git(repo, "fetch", "-q", "origin")
        if not mixed:
            assert not result["prs"]
            assert not _git(repo, "branch", "-r", "--list", "origin/kbagent-drift/*").strip()
            return
        assert result["prs"]
        assert len(result["cascades"]) == 1
        diff_text = _git(repo, "diff", "main", "origin/" + result["prs"][0]["branch"])
        assert "remote" in diff_text
        assert f"/{ORDERS}/_config.yml" not in diff_text
        assert "123456789" not in diff_text
        assert "public-test-marker" not in diff_text

    def test_open_pr_updates_an_unreviewed_pr_keeping_its_notes(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _git(repo, "push", "-q", "origin", "main:refs/heads/kbagent-drift/2026-12-02-5")
        body = "Team notes.\n\n" + render_body(_block({TR: 7}, "2026-12-03T12:00:00Z"))
        gh = FakeGh(prs=[_open_pr_item(5, _block({TR: 7}), body=body)])
        result = _drift(repo, tmp_path, gh, open_pr=True)
        assert [p["action"] for p in result["prs"]] == ["updated"]
        assert gh.made("pr", "edit")[0][3] == "5"
        assert gh.made("pr", "comment") == []
        new_body = gh.bodies[-1]
        assert new_body.startswith("Team notes.")
        joined = DriftBlock.parse(new_body)
        # TR is in the PR; EX starts before the PR's last change, so it joins too.
        assert joined is not None and set(joined.configs) == {TR, EX}
        assert joined.base_versions[TR] == 8

    def test_reviewed_pr_gets_a_comment_and_keeps_its_body(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _git(repo, "push", "-q", "origin", "main:refs/heads/kbagent-drift/2026-12-02-5")
        body = "Reviewed text.\n\n" + render_body(_block({TR: 7}, "2026-12-03T12:00:00Z"))
        prs = [_open_pr_item(5, _block({TR: 7}), body=body, reviews=[{"state": "APPROVED"}])]
        gh = FakeGh(prs=prs)
        result = _drift(repo, tmp_path, gh, open_pr=True)
        actions = {p["branch"]: p["action"] for p in result["prs"]}
        # TR joins its PR; EX does not join a reviewed PR and opens its own.
        assert actions == {
            "kbagent-drift/2026-12-02-5": "updated",
            "kbagent-drift/2026-12-03-1": "created",
        }
        assert len(gh.made("pr", "comment")) == 1
        edited = next(b for b in gh.bodies if b.startswith("Reviewed text."))
        block = DriftBlock.parse(edited)
        assert block is not None and block.base_versions == {TR: 8}
        assert edited.count("| Config |") == 1  # the table itself was not rewritten

    def test_branch_whose_pr_was_not_opened_is_reused(self, repo: Path, tmp_path: Path) -> None:
        first = _drift(repo, tmp_path / "run1", FakeGh(fail_create=True), open_pr=True)
        assert [e["error_code"] for e in first["errors"]] == ["GIT_COMMAND_FAILED"] * 2
        gh = FakeGh()
        second = _drift(repo, tmp_path / "run2", gh, open_pr=True)
        assert second["errors"] == []
        assert [(p["action"], p["branch"]) for p in second["prs"]] == [
            ("created", "kbagent-drift/2026-12-03-1"),
            ("created", "kbagent-drift/2026-12-03-2"),
        ]
        assert "kbagent-drift/2026-12-03-3" not in _git(repo, "ls-remote", "--heads", "origin")

    def test_branch_of_a_closed_pr_is_not_reused(self, repo: Path, tmp_path: Path) -> None:
        _drift(repo, tmp_path / "run1", FakeGh(fail_create=True), open_pr=True)
        closed = FakeGh(head_prs=[{"number": 9}])
        result = _drift(repo, tmp_path / "run2", closed, open_pr=True, dry_run=True)
        assert [p["branch"] for p in result["prs"]] == [
            "kbagent-drift/2026-12-03-3",
            "kbagent-drift/2026-12-03-4",
        ]


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


def _pr_view(number: int, block: DriftBlock, state: str = "CLOSED", **kw: Any) -> dict[str, Any]:
    view = {
        "number": number,
        "state": state,
        "mergedAt": None,
        "headRefName": f"kbagent-drift/2026-12-03-{number}",
        "baseRefName": "main",
        "isCrossRepository": False,
        "body": render_body(block),
        "url": f"https://github.com/acme/kbc/pull/{number}",
        # Closed WITH the reject label: an explicit rejection (#1065 W16).
        "labels": [{"name": "kbagent-drift"}, {"name": "kbagent-reject"}],
        "files": [
            {"path": f"kbc/main/{TRANSFORM}/_config.yml"},
            {"path": f"kbc/main/{ORDERS}/_config.yml"},
        ],
    }
    view.update(kw)
    return view


class TestReconcile:
    def _service(
        self,
        tmp_path: Path,
        view: dict[str, Any] | None = None,
        client: MagicMock | None = None,
        sync: FakeSync | None = None,
    ) -> SyncDriftService:
        gh = FakeGh(views={42: view or _pr_view(42, _block({TR: 8}))})
        return _service(tmp_path, client or _client(), sync or FakeSync(), gh)

    def _plan(self, repo: Path, service: SyncDriftService, **kw: Any) -> Any:
        kw.setdefault("pr", 42)
        return service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", **kw)
        )

    def test_same_version_is_ready(self, repo: Path, tmp_path: Path) -> None:
        plan = self._plan(repo, self._service(tmp_path))
        assert plan.ready == [TR] and plan.errors == []
        assert plan.items[0]["action"] == "overwrite"
        assert plan.removed_rows == {TR: ["r3"]}

    def test_newer_version_is_a_sync_conflict(self, repo: Path, tmp_path: Path) -> None:
        plan = self._plan(repo, self._service(tmp_path, _pr_view(42, _block({TR: 7}))))
        assert plan.ready == []
        assert plan.errors[0]["error_code"] == "SYNC_CONFLICT"
        assert plan.errors[0]["remote_version"] == 8

    def test_unknown_version_is_refused(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_components_with_configs.return_value = _listing(version=None)
        plan = self._plan(repo, self._service(tmp_path, client=client), pr=None, configs=(TR,))
        assert plan.ready == [] and plan.errors[0]["error_code"] == "SYNC_CONFLICT"

    def test_deleted_row_is_refused(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        client.list_components_with_configs.return_value = _listing(version=8, rows=("r1",))
        plan = self._plan(repo, self._service(tmp_path, client=client))
        assert plan.ready == []
        assert "new ids" in plan.errors[0]["message"]

    def test_added_and_deleted_configs_are_refused(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        listing = _listing(version=8)
        listing[1]["configurations"] = []
        listing.append({"id": "keboola.new", "configurations": [{"id": "1", "version": 1}]})
        client.list_components_with_configs.return_value = listing
        view = _pr_view(42, _block({EX: 9, "keboola.new/1": 1}))
        plan = self._plan(repo, self._service(tmp_path, view, client))
        assert plan.ready == []
        assert {e["error_code"] for e in plan.errors} == {"NOT_FOUND"}

    def test_config_not_changed_by_the_pr_is_refused(self, repo: Path, tmp_path: Path) -> None:
        view = _pr_view(42, _block({TR: 8}), files=[{"path": f"kbc/main/{ORDERS}/_config.yml"}])
        plan = self._plan(repo, self._service(tmp_path, view))
        assert plan.ready == [] and plan.errors[0]["error_code"] == "INVALID_ARGUMENT"

    @pytest.mark.parametrize(
        "change",
        [
            {"state": "OPEN"},
            {"state": "MERGED", "mergedAt": "2026-12-03T10:00:00Z"},
            {"labels": []},
            {"isCrossRepository": True},
            {"baseRefName": "release"},
            {"headRefName": "feature/x"},
        ],
    )
    def test_only_a_closed_unmerged_drift_pr_of_this_repo(
        self, repo: Path, tmp_path: Path, change: dict[str, Any]
    ) -> None:
        view = _pr_view(42, _block({TR: 8}), **change)
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(repo, self._service(tmp_path, view))
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_plain_close_without_the_reject_label_changes_nothing(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """D6 = B: a Drift PR closed as a duplicate or superseded is never reconciled."""
        view = _pr_view(42, _block({TR: 8}), labels=[{"name": "kbagent-drift"}])
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(repo, self._service(tmp_path, view))
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert "kbagent-reject" in exc.value.message

    def test_pr_of_another_sync_directory_is_refused(self, repo: Path, tmp_path: Path) -> None:
        view = _pr_view(42, _block({TR: 8}, directory="other"))
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(repo, self._service(tmp_path, view))
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_config_outside_the_pr_is_invalid(self, repo: Path, tmp_path: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(repo, self._service(tmp_path), configs=(EX,))
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_nothing_named_is_invalid(self, repo: Path, tmp_path: Path) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            self._plan(repo, self._service(tmp_path), pr=None)
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_outside_a_git_repository_is_refused(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path / "loose")
        service = self._service(tmp_path)
        with pytest.raises(ConfigError):
            service.plan_reconcile(ReconcileOptions(project_root=tree, alias="prod", configs=(TR,)))

    def test_fetch_impossible_uses_the_present_origin_ref(self, repo: Path, tmp_path: Path) -> None:
        """v5 E2E D3: the CI preview cannot fetch; a dry run reads its origin/main."""
        expected = _git(repo, "rev-parse", "refs/remotes/origin/main").strip()
        _git(repo, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
        plan = self._plan(repo, self._service(tmp_path), dry_run=True)
        assert plan.source_sha == expected
        assert plan.ready == [TR]
        assert [w["code"] for w in plan.warnings] == ["BASE_NOT_FETCHED"]
        assert expected[:12] in plan.warnings[0]["message"]

    def test_fetch_impossible_is_a_config_error_for_a_real_reconcile(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Review NB-1: a write never reads a possibly stale local origin/main."""
        _git(repo, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
        with pytest.raises(ConfigError, match="Cannot read origin/main"):
            self._plan(repo, self._service(tmp_path))

    def test_a_dry_run_plan_never_drives_a_write(self, repo: Path, tmp_path: Path) -> None:
        sync = FakeSync()
        service = self._service(tmp_path, sync=sync)
        _git(repo, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
        plan = self._plan(repo, service, dry_run=True)
        with pytest.raises(ConfigError, match="dry run"):
            service.apply_reconcile(plan)
        assert sync.pushes == []

    def test_fetch_impossible_without_the_ref_is_a_config_error(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _git(repo, "remote", "set-url", "origin", str(tmp_path / "unreachable.git"))
        _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        with pytest.raises(ConfigError, match="Cannot read origin/main"):
            self._plan(repo, self._service(tmp_path), dry_run=True)

    def test_base_not_fetched_masks_url_credentials(self, repo: Path, tmp_path: Path) -> None:
        """Review NIT-2: git's stderr goes into a CI log, credentials masked, one line."""
        _git(repo, "remote", "set-url", "origin", "https://user:s3cr3t@127.0.0.1:1/x.git")
        plan = self._plan(repo, self._service(tmp_path), dry_run=True)
        message = plan.warnings[0]["message"]
        assert "s3cr3t" not in message and "\n" not in message

    def test_a_fetch_that_works_has_no_warning(self, repo: Path, tmp_path: Path) -> None:
        assert self._plan(repo, self._service(tmp_path)).warnings == []

    def test_apply_pushes_origin_base_not_the_working_tree(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # An uncommitted local edit must never reach production.
        local = repo / "kbc" / "main" / TRANSFORM / "_config.yml"
        local.write_text(
            yaml.safe_dump({"version": 2, "name": "t1", "parameters": {"v": "local-edit"}}),
            encoding="utf-8",
        )
        sync = FakeSync()
        service = self._service(tmp_path, sync=sync)
        result = service.apply_reconcile(self._plan(repo, service))
        assert result["errors"] == [] and result["summary"]["reconciled"] == 1
        _root, kwargs = sync.pushes[0]
        assert kwargs["force"] is True and kwargs["branch_override"] == 1
        assert kwargs["activate_schedules"] is False  # no schedule among the configs
        assert sync.push_result["held"] == [TR]
        assert sync.pushed_files[f"main/{TRANSFORM}/_config.yml"]["parameters"]["v"] == "base"
        assert len(_git(repo, "worktree", "list").splitlines()) == 1
        # The working tree's baseline of what was written is refreshed (#1065 b5 D1).
        assert sync.refreshes == [(repo / "kbc", [TR])]
        assert result["baseline"] == {"refreshed": [TR], "not_refreshed": []}
        assert result["warnings"] == []

    def test_apply_names_a_baseline_it_could_not_refresh(self, repo: Path, tmp_path: Path) -> None:
        sync = FakeSync()
        sync.not_in_sync = {TR}
        service = self._service(tmp_path, sync=sync)
        result = service.apply_reconcile(self._plan(repo, service))
        assert result["summary"]["reconciled"] == 1
        assert result["baseline"]["not_refreshed"] == [TR]
        (warning,) = result["warnings"]
        assert warning["code"] == "BASELINE_NOT_REFRESHED" and TR in warning["message"]

    def test_a_failed_refresh_never_fails_the_written_reconcile(
        self, repo: Path, tmp_path: Path
    ) -> None:
        sync = FakeSync()
        sync.refresh_error = KeboolaApiError("busy", 409, ErrorCode.SYNC_DIRECTORY_BUSY)
        service = self._service(tmp_path, sync=sync)
        result = service.apply_reconcile(self._plan(repo, service))
        assert result["status"] == "reconciled" and result["errors"] == []
        assert result["warnings"][0]["code"] == "BASELINE_NOT_REFRESHED"

    def test_an_os_error_after_the_write_is_a_warning(self, repo: Path, tmp_path: Path) -> None:
        """#1121 NB-3: production was already written; never a crash without a result."""
        sync = FakeSync()
        sync.refresh_error = OSError("read-only file system")
        service = self._service(tmp_path, sync=sync)
        result = service.apply_reconcile(self._plan(repo, service))
        assert result["status"] == "reconciled"
        assert result["baseline"] == {"refreshed": [], "not_refreshed": [TR]}
        assert "read-only file system" in result["warnings"][0]["message"]

    def test_nothing_written_refreshes_nothing(self, repo: Path, tmp_path: Path) -> None:
        sync = FakeSync()
        sync.push_result = {"status": "no_changes", "errors": []}
        service = self._service(tmp_path, sync=sync)
        result = service.apply_reconcile(self._plan(repo, service))
        assert sync.refreshes == [] and result["baseline"]["refreshed"] == []

    def test_version_moved_before_the_push_stops_it(self, repo: Path, tmp_path: Path) -> None:
        client = _client()
        service = self._service(tmp_path, client=client)
        plan = self._plan(repo, service)
        client.list_components_with_configs.return_value = _listing(version=9)
        with pytest.raises(KeboolaApiError) as exc:
            service.apply_reconcile(plan)
        assert exc.value.error_code == ErrorCode.SYNC_CONFLICT

    def test_guarded_client_passes_an_unchanged_listing(self) -> None:
        inner = MagicMock()
        inner.list_components_with_configs.return_value = _listing(version=8)
        with GuardedClient(inner, {TR: 8}) as client:
            assert client.list_components_with_configs(branch_id=1)
            client.update_config("x")
        inner.update_config.assert_called_once_with("x")


# ---------------------------------------------------------------------------
# drift-merge
# ---------------------------------------------------------------------------


def _merge_views(
    state4: str = "OPEN", versions4: dict[str, int | None] | None = None
) -> dict[int, dict[str, Any]]:
    return {
        3: _pr_view(3, _block({EX: 4}), state="OPEN"),
        4: _pr_view(4, _block(versions4 or {TR: 8}), state=state4),
    }


def _drift_branches(repo: Path) -> None:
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
            3: _pr_view(3, _block({TR: 7}), state="OPEN"),
            4: _pr_view(4, _block({TR: 8}), state="OPEN"),
        }
        gh = FakeGh(views=views)
        with pytest.raises(KeboolaApiError) as exc:
            _service(tmp_path, _client(), FakeSync(), gh).drift_merge(repo / "kbc", [3, 4])
        assert exc.value.error_code == ErrorCode.SYNC_CONFLICT
        assert gh.made("pr", "close") == []

    def test_refuses_a_fork_pr(self, repo: Path, tmp_path: Path) -> None:
        views = _merge_views()
        views[4]["isCrossRepository"] = True
        with pytest.raises(KeboolaApiError) as exc:
            _service(tmp_path, _client(), FakeSync(), FakeGh(views=views)).drift_merge(
                repo / "kbc", [3, 4]
            )
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT

    def test_merges_configs_into_the_first_and_closes_the_rest(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _drift_branches(repo)
        gh = FakeGh(views=_merge_views())
        result = _service(tmp_path, _client(), FakeSync(), gh).drift_merge(repo / "kbc", [3, 4])
        assert result["status"] == "merged" and result["configs"] == [EX, TR]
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

    def test_failed_close_is_a_warning_and_a_rerun_completes(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _drift_branches(repo)
        result = _service(
            tmp_path / "a", _client(), FakeSync(), FakeGh(views=_merge_views(), fail_close=True)
        ).drift_merge(repo / "kbc", [3, 4])
        assert [w["code"] for w in result["warnings"]] == ["DRIFT_PR_NOT_CLOSED"]
        # The re-run: #4 is now closed and #3 already holds its config.
        views = _merge_views(state4="CLOSED")
        views[3] = _pr_view(3, _block({EX: 4, TR: 8}), state="OPEN")
        gh = FakeGh(views=views)
        again = _service(tmp_path / "b", _client(), FakeSync(), gh).drift_merge(
            repo / "kbc", [3, 4]
        )
        assert again["already_merged"] == [4] and again["closed"] == []
        assert gh.made("pr", "close") == []

    def test_dry_run_changes_nothing(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh(views=_merge_views())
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

    def _reconcile_service(
        self, tmp_path: Path, block: DriftBlock, sync: FakeSync | None = None
    ) -> SyncDriftService:
        gh = FakeGh(views={42: _pr_view(42, block)})
        return _service(tmp_path, _client(), sync or FakeSync(), gh)

    def test_drift_json(self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store, "--json", "sync", "drift", "-p", "prod", "-d", str(repo / "kbc")
        )
        # The conflict fails the run while it lasts (#1065 b5 D3).
        assert result.exit_code == 1, result.output
        envelope = json.loads(result.stdout)
        assert envelope["data"]["summary"]["cascades"] == 2
        assert envelope["data"]["conflicts"][0]["code"] == "DRIFT_CONFLICT"

    def test_drift_human(self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store, "sync", "drift", "-p", "prod", "-d", str(repo / "kbc")
        )
        assert result.exit_code == 1, result.output
        assert "Drift: 1 change by Alice" in result.stdout
        assert "keboola.variables/401" in result.stdout and "No drift" not in result.stdout

    def test_drift_conflict_alone_is_no_no_drift(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        only = {"changes": [DIFF["changes"][2]], "remote_only": [], "remote_only_rows": []}
        service = _service(tmp_path, _client(), FakeSync(only), FakeGh())
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store, "sync", "drift", "-p", "prod", "-d", str(repo / "kbc")
        )
        assert result.exit_code == 1, result.output
        assert "No drift" not in result.stdout
        assert "sync reconcile --component-id keboola.variables --config-id 401" in result.stdout

    def test_gap_minutes_must_be_positive(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "sync", "drift", "-d", str(repo / "kbc"), "--gap-minutes", "0"
        )
        assert result.exit_code == 2

    def test_dry_run_needs_open_pr(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "--json", "sync", "drift", "-d", str(repo / "kbc"), "--dry-run"
        )
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "USAGE_ERROR"

    def test_reconcile_asks_and_refuses_without_a_terminal(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = FakeSync()
        service = self._reconcile_service(tmp_path, _block({TR: 8}), sync)
        self._patch(monkeypatch, service)
        result = self._invoke(
            service._config_store,
            "sync",
            "reconcile",
            "-p",
            "prod",
            "-d",
            str(repo / "kbc"),
            "--pr",
            "42",
        )
        assert result.exit_code == 2
        assert sync.pushes == []

    def test_reconcile_dry_run_and_yes(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = FakeSync()
        service = self._reconcile_service(tmp_path, _block({TR: 8}), sync)
        self._patch(monkeypatch, service)
        base = ["sync", "reconcile", "-p", "prod", "-d", str(repo / "kbc"), "--pr", "42"]
        dry = self._invoke(service._config_store, "--json", *base, "--dry-run")
        assert dry.exit_code == 0, dry.output
        data = json.loads(dry.stdout)["data"]
        assert data["status"] == "dry_run" and data["configs"][0]["rows_deleted"] == ["r3"]
        assert sync.pushes == []
        done = self._invoke(service._config_store, *base, "--yes")
        assert done.exit_code == 0, done.output
        assert len(sync.pushes) == 1

    def test_reconcile_of_a_schedule_needs_the_flow_schedule_permission(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import typer

        from keboola_agent_cli.commands import _sync_drift as commands
        from keboola_agent_cli.services._drift_reconcile import ReconcilePlan

        asked: list[str] = []

        def deny(_ctx: Any, operation: str) -> None:
            asked.append(operation)
            raise typer.Exit(code=6)

        monkeypatch.setattr(commands, "check_cli_operation", deny)
        sync = FakeSync()
        service = self._reconcile_service(tmp_path, _block({TR: 8}), sync)
        self._patch(monkeypatch, service)
        base = ["sync", "reconcile", "-p", "prod", "-d", str(repo / "kbc"), "--pr", "42", "--yes"]
        monkeypatch.setattr(ReconcilePlan, "writes_schedules", property(lambda self: True))
        result = self._invoke(service._config_store, *base)
        assert result.exit_code == 6
        assert asked == ["flow.schedule"] and sync.pushes == []

    def test_reconcile_reports_a_base_not_fetched_warning(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = FakeSync()
        service = self._reconcile_service(tmp_path, _block({TR: 8}), sync)
        self._patch(monkeypatch, service)
        # A "[" in git's message: the --json warning must not carry Rich's escape (NIT-1).
        _git(repo, "remote", "set-url", "origin", str(tmp_path / "unreachable[1].git"))
        base = ["sync", "reconcile", "-p", "prod", "-d", str(repo / "kbc"), "--pr", "42"]
        result = self._invoke(service._config_store, "--json", *base, "--dry-run")
        assert result.exit_code == 0, result.output
        envelope = json.loads(result.stdout)
        warning = next(w for w in envelope["warnings"] if w["code"] == "BASE_NOT_FETCHED")
        assert "unreachable[1].git" in warning["message"]
        assert envelope["data"]["status"] == "dry_run"
        # The real reconcile refuses instead (review NB-1): exit 5, nothing pushed.
        done = self._invoke(service._config_store, "--json", *base, "--yes")
        assert done.exit_code == 5, done.output
        assert json.loads(done.stdout)["error"]["code"] == "CONFIG_ERROR"
        assert sync.pushes == []

    def test_reconcile_conflict_exits_1(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = self._reconcile_service(tmp_path, _block({TR: 7}))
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
            "--pr",
            "42",
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)["data"]
        assert data["errors"][0]["error_code"] == "SYNC_CONFLICT"
        # A real run that wrote nothing is `unchanged`, never `dry_run`.
        assert data["status"] == "unchanged"

    def test_reconcile_needs_both_component_and_config_id(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "sync", "reconcile", "-d", str(repo / "kbc"), "--component-id", "x"
        )
        assert result.exit_code == 2

    def test_drift_merge_needs_two_prs(self, repo: Path, tmp_path: Path) -> None:
        result = self._invoke(
            _store(tmp_path), "--json", "sync", "drift-merge", "-d", str(repo / "kbc"), "--pr", "3"
        )
        assert result.exit_code == 2
        assert json.loads(result.stdout)["error"]["code"] == "INVALID_ARGUMENT"


class TestMaskedSecretIsAnInvalidFile:
    """`sync diff` and `sync push` refuse a config still holding the Drift PR mask (#1065)."""

    def test_config_with_the_mask_is_held(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "tree")
        _write(
            root / "main" / ORDERS / "_config.yml",
            {"version": 2, "name": "orders", "parameters": {"db": {"#password": MASK_PLACEHOLDER}}},
        )
        check = check_local_files(root, "main", load_manifest(root).configurations)
        assert check.held_keys == {EX}
        (error,) = check.errors
        assert error["error_code"] == "SYNC_LOCAL_FILE_INVALID"
        assert error["config_id"] == "201"
        assert "parameters.db.#password" in error["message"]
        assert "encrypted value" in error["message"]

    def test_mask_in_a_nested_config_holds_only_that_config(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "tree")
        _write(
            root / "main" / VARIABLES / "_config.yml",
            {"version": 2, "name": "vars", "parameters": {"#token": MASK_PLACEHOLDER}},
        )
        check = check_local_files(root, "main", load_manifest(root).configurations)
        assert check.held_keys == {VA}

    def test_clean_tree_has_no_errors(self, tmp_path: Path) -> None:
        root = _tree(tmp_path / "tree")
        assert check_local_files(root, "main", load_manifest(root).configurations).errors == []


class TestReviewFixes:
    def test_json_values_stay_raw_and_the_block_hides_mentions(self) -> None:
        change = DriftChange(
            "keboola.ex-db", "201", "remote_modified", version=3,
            author="ana@example.com", time=_t(10), change_description="fixes #4 @team",
        )  # fmt: skip
        row = change.to_dict()
        assert row["author"] == "ana@example.com"
        assert row["change_description"] == "fixes #4 @team"
        block = block_for(Cascade(changes=[change]), {EX: 3}, SCOPE)
        rendered = block.render()
        assert "@" not in rendered and "#4" not in rendered
        parsed = DriftBlock.parse(rendered)
        assert parsed is not None and parsed.changes[0]["author"] == "ana@example.com"

    def test_origin_that_is_not_github_is_named(self, tmp_path: Path) -> None:
        err = (
            "none of the git remotes configured for this repository point to a known GitHub "
            "host. To tell gh about a new GitHub host, please use `gh auth login`"
        )
        gh = GitHub(tmp_path, lambda args, **_: _completed(args, 1, err=err))
        with pytest.raises(KeboolaApiError) as exc:
            gh.open_drift_prs()
        assert exc.value.error_code == ErrorCode.GH_UNAVAILABLE
        assert "not a GitHub repository" in exc.value.message
        assert "not signed in" not in exc.value.message

    def test_a_config_that_exists_nowhere(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        plan = service.plan_reconcile(
            ReconcileOptions(
                project_root=repo / "kbc", alias="prod", configs=("keboola.ex-db/404",)
            )
        )
        assert plan.errors[0]["error_code"] == "NOT_FOUND"
        assert "neither in origin/main nor in Keboola" in plan.errors[0]["message"]
        assert plan.errors[0]["retryable"] is False

    def test_all_refused_real_run_is_unchanged(self, repo: Path, tmp_path: Path) -> None:
        service = _service(tmp_path, _client(), FakeSync(), FakeGh())
        plan = service.plan_reconcile(
            ReconcileOptions(
                project_root=repo / "kbc", alias="prod", configs=("keboola.ex-db/404",)
            )
        )
        assert plan.to_dict(dry_run=False)["status"] == "unchanged"
        assert plan.to_dict()["status"] == "dry_run"

    def test_repeat_that_pushes_nothing_is_unchanged(self, repo: Path, tmp_path: Path) -> None:
        sync = FakeSync()
        sync.push_result = {"status": "no_changes", "errors": []}
        gh = FakeGh(views={42: _pr_view(42, _block({TR: 8}))})
        service = _service(tmp_path, _client(), sync, gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", pr=42)
        )
        result = service.apply_reconcile(plan)
        assert result["status"] == "unchanged"
        assert result["summary"]["reconciled"] == 0
        assert [c["action"] for c in result["configs"]] == ["unchanged"]

    def test_a_write_is_reconciled_and_overwritten(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh(views={42: _pr_view(42, _block({TR: 8}))})
        service = _service(tmp_path, _client(), FakeSync(), gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", pr=42)
        )
        result = service.apply_reconcile(plan)
        assert result["status"] == "reconciled"
        assert [c["action"] for c in result["configs"]] == ["overwritten"]

    def test_a_rejected_schedule_is_activated_again(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The Scheduler service runs what the rejected edit set, and an apply no
        # longer re-applies a schedule it did not write.
        from keboola_agent_cli.services import _drift_reconcile as ops
        from keboola_agent_cli.services._drift_tree import ReconcileCopy

        def scratch_tree(root: Path, target: Path, *_args: Any) -> Any:
            shutil.copytree(root / ".keboola", target / ".keboola")
            return ReconcileCopy()

        monkeypatch.setattr(ops, "reconcile_tree", scratch_tree)
        sync = FakeSync()
        gh = FakeGh(views={42: _pr_view(42, _block({TR: 8}))})
        service = _service(tmp_path, _client(), sync, gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", pr=42)
        )
        plan.ready = [TR, "keboola.scheduler/9"]
        service.apply_reconcile(plan)
        assert sync.pushes[0][1]["activate_schedules"] is True

    @pytest.mark.parametrize(
        ("record", "kept"),
        [
            ({"status": "ok", "directory": "kbc", "schedules_pending": ["7"]}, True),
            ({"status": "started", "directory": "kbc"}, False),  # an apply is running
            (None, False),
        ],
    )
    def test_a_failed_activation_is_left_to_the_next_apply(
        self, repo: Path, tmp_path: Path, record: dict[str, Any] | None, kept: bool
    ) -> None:
        from keboola_agent_cli.services._drift_reconcile import keep_activations
        from keboola_agent_cli.services._sync_apply_record import record_key

        client = _client()
        key = record_key("kbc")
        client.list_branch_metadata.return_value = (
            [{"key": key, "value": json.dumps(record)}] if record else []
        )
        service = _service(tmp_path, client, FakeSync(), FakeGh())
        errors = [
            {"change_type": "schedule_activation", "config_id": "9", "message": "Denied."},
            {"change_type": "modified", "config_id": "1", "message": "other"},
        ]
        options = ReconcileOptions(project_root=repo / "kbc", alias="prod")
        keep_activations(service, options, errors)
        assert errors[1]["message"] == "other"
        if kept:
            (entry,) = client.set_branch_metadata.call_args.args[0]
            assert entry[0] == key
            assert json.loads(entry[1])["schedules_pending"] == ["7", "9"]
            assert "The next apply activates it" in errors[0]["message"]
        else:
            client.set_branch_metadata.assert_not_called()
            assert "description in a pull request" in errors[0]["message"]

    def test_drift_commands_are_read_class(self) -> None:
        from keboola_agent_cli.permissions import FLAG_ESCALATIONS, OPERATION_REGISTRY

        assert OPERATION_REGISTRY["sync.drift"] == "read"
        assert OPERATION_REGISTRY["sync.drift-merge"] == "read"
        assert OPERATION_REGISTRY["sync.reconcile"] == "destructive"
        assert not any(k.startswith("sync.drift ") for k in FLAG_ESCALATIONS)


DELETED_DIFF = {
    "changes": [
        {
            "change_type": "remote_deleted",
            "component_id": "keboola.ex-db",
            "config_id": "201",
            "config_name": "orders",
            "path": ORDERS,
        }
    ],
    "remote_only": [],
    "remote_only_rows": [],
}


class TestLiveE2EFixes:
    def test_deleted_config_takes_author_and_time_from_the_trash(
        self, repo: Path, tmp_path: Path
    ) -> None:
        client = _client()

        def versions(component_id: str, config_id: str, **_: Any) -> list[dict[str, Any]]:
            raise KeboolaApiError("Configuration not found", 404, ErrorCode.NOT_FOUND)

        client.list_config_versions.side_effect = versions
        client.list_deleted_configs.return_value = [
            {
                "id": "201",
                "version": 6,
                "created": "2025-01-01T00:00:00+0000",
                "currentVersion": {
                    "created": "2026-12-03T11:00:00+0000",
                    "creatorToken": {"id": 7, "description": "Carol"},
                    "changeDescription": "Configuration deleted",
                },
            }
        ]
        result = _drift(repo, tmp_path, FakeGh(), FakeSync(DELETED_DIFF), client)
        (cascade,) = result["cascades"]
        change = cascade["changes"][0]
        assert change["kind"] == "remote_deleted"
        assert change["author"] == "Carol"
        assert change["time"] == "2026-12-03T11:00:00Z"
        assert cascade["title"] == "Drift: 1 change by Carol (11:00-11:00 UTC)"
        client.list_deleted_configs.assert_called_once_with("keboola.ex-db", branch_id=1)

    def test_deleted_config_history_is_used_when_readable(self, repo: Path, tmp_path: Path) -> None:
        history = {"201": [_version(7, "2026-12-03T12:00:00+0000", "Dave", "deleted")]}
        result = _drift(repo, tmp_path, FakeGh(), FakeSync(DELETED_DIFF), _client(history))
        assert result["cascades"][0]["changes"][0]["author"] == "Dave"

    def test_deleted_config_unreadable_everywhere_is_unknown(
        self, repo: Path, tmp_path: Path
    ) -> None:
        client = _client({})
        client.list_deleted_configs.side_effect = KeboolaApiError("boom", 500, ErrorCode.API_ERROR)
        result = _drift(repo, tmp_path, FakeGh(), FakeSync(DELETED_DIFF), client)
        assert result["cascades"][0]["title"] == "Drift: 1 change by unknown (time unknown)"

    @pytest.mark.parametrize(
        "description",
        ["Drift rejected: PR #42 (kbagent sync reconcile)", "kbagent sync reconcile"],
    )
    def test_reconcile_writes_are_not_drift(self, description: str) -> None:
        assert git_originated(description)

    def test_reconcile_names_its_source_in_the_change_description(self) -> None:
        inner = MagicMock()
        guarded = GuardedClient(inner, {}, "Drift rejected: PR #42 (kbagent sync reconcile)")
        guarded.update_config("c", "1", change_description="Updated via kbagent sync push")
        guarded.update_config_row("c", "1", "r", change_description="Updated via kbagent sync push")
        assert inner.update_config.call_args.kwargs["change_description"] == (
            "Drift rejected: PR #42 (kbagent sync reconcile)"
        )
        assert inner.update_config_row.call_args.kwargs["change_description"].startswith(
            "Drift rejected: PR #42"
        )

    def test_apply_reports_the_change_description(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh(views={42: _pr_view(42, _block({TR: 8}))})
        service = _service(tmp_path, _client(), FakeSync(), gh)
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", pr=42)
        )
        result = service.apply_reconcile(plan)
        assert result["change_description"] == "Drift rejected: PR #42 (kbagent sync reconcile)"
        plan = service.plan_reconcile(
            ReconcileOptions(project_root=repo / "kbc", alias="prod", configs=(TR,))
        )
        assert service.apply_reconcile(plan)["change_description"] == "kbagent sync reconcile"


STALE_BRANCH = "kbagent-drift/2026-12-02-5"


def _stale_pr(repo: Path, human: bool = False) -> list[dict[str, Any]]:
    """An open Drift PR whose branch main has moved past (another PR merged since)."""
    _git(repo, "checkout", "-q", "-b", STALE_BRANCH, "main")
    target = repo / "kbc" / "main" / TRANSFORM / "_config.yml"
    data = _read(target)
    data["parameters"] = {"v": "old-drift"}
    target.write_text(yaml.safe_dump(data), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "drift: 1 change(s) by Bob (12:00-12:00 UTC)")
    if human:
        (repo / "kbc" / "HUMAN.md").write_text("note\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "fix by hand")
    _git(repo, "push", "-q", "origin", STALE_BRANCH)
    _git(repo, "checkout", "-q", "main")
    (repo / "kbc" / "NOTES.md").write_text("merged elsewhere\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "another PR")
    _git(repo, "push", "-q", "origin", "main")
    block = _block({TR: 7}, "2026-12-03T12:00:00Z")
    return [_open_pr_item(5, block, headRefName=STALE_BRANCH)]


class TestStaleDriftPrs:
    def test_bot_only_branch_is_rebuilt_on_fresh_origin(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh(prs=_stale_pr(repo))
        result = _drift(repo, tmp_path, gh, open_pr=True)
        assert result["errors"] == []
        (item,) = result["prs"]
        assert item["action"] == "rebuilt" and item["pr"] == 5
        _git(repo, "fetch", "-q", "origin")
        _git(repo, "merge-base", "--is-ancestor", "origin/main", f"origin/{STALE_BRANCH}")
        assert (
            _git(repo, "rev-list", "--count", f"origin/main..origin/{STALE_BRANCH}").strip() == "1"
        )
        tr = _git(repo, "show", f"origin/{STALE_BRANCH}:kbc/main/{TRANSFORM}/_config.yml")
        assert yaml.safe_load(tr)["parameters"]["v"] == "remote"
        assert gh.made("pr", "edit") and gh.made("pr", "close") == []
        block = DriftBlock.parse(gh.bodies[-1])
        assert block is not None and block.base_versions[TR] == 8

    def test_branch_with_a_human_commit_gets_a_replacement_pr(
        self, repo: Path, tmp_path: Path
    ) -> None:
        gh = FakeGh(prs=_stale_pr(repo, human=True))
        result = _drift(repo, tmp_path, gh, open_pr=True)
        assert result["errors"] == []
        (item,) = result["prs"]
        assert item["action"] == "created" and item["replaces"] == 5
        assert item["branch"] == "kbagent-drift/2026-12-03-1"
        # The human branch is untouched; the old PR loses its label before it is closed.
        _git(repo, "fetch", "-q", "origin")
        assert "fix by hand" in _git(repo, "log", "-1", "--format=%s", f"origin/{STALE_BRANCH}")
        unlabel = next(i for i, c in enumerate(gh.calls) if "--remove-label" in c)
        close = next(i for i, c in enumerate(gh.calls) if c[1:3] == ["pr", "close"])
        assert gh.calls[unlabel][3] == "5" and unlabel < close
        block = DriftBlock.parse(gh.bodies[-1])
        assert block is not None and TR in block.configs

    def test_dry_run_names_the_rebuild(self, repo: Path, tmp_path: Path) -> None:
        gh = FakeGh(prs=_stale_pr(repo))
        result = _drift(repo, tmp_path, gh, open_pr=True, dry_run=True)
        assert [p["action"] for p in result["prs"]] == ["would_rebuild"]
        assert gh.made("pr", "edit") == []

    def test_report_names_configs_already_in_an_open_pr(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        diff = {
            "changes": [
                {
                    "change_type": "remote_modified",
                    "component_id": "keboola.snowflake-transformation",
                    "config_id": "r1",
                    "is_row": True,
                    "parent_config_id": "301",
                }
            ]
        }
        prs = [_open_pr_item(5, _block({TR: 8}, "2026-12-03T12:30:00Z"))]
        service = _service(tmp_path, _client(), FakeSync(diff), FakeGh(prs=prs))
        result = service.drift(DriftOptions(project_root=repo / "kbc", alias="prod"))
        assert result["cascades"] == []
        assert result["summary"]["in_open_prs"] == {"5": [TR]}
        monkeypatch.setattr(
            "keboola_agent_cli.cli.SyncDriftService", lambda **_: service, raising=False
        )
        out = runner.invoke(
            app,
            [
                "--config-dir",
                str(service._config_store.config_dir),
                "sync",
                "drift",
                "-p",
                "prod",
                "-d",
                str(repo / "kbc"),
            ],
        )
        assert out.exit_code == 0, out.output
        assert "1 config(s) already in open Drift PR #5." in out.stdout
        assert "No drift" not in out.stdout


TR_ROW_DIFF = {
    "changes": [
        {
            "change_type": "remote_modified",
            "component_id": "keboola.snowflake-transformation",
            "config_id": "r1",
            "is_row": True,
            "parent_config_id": "301",
        }
    ]
}


def _main_matches_production(repo: Path) -> None:
    """Another PR brought TR's production state to main (as FakeSync.pull writes it)."""
    for path in (repo / "kbc" / "main" / TRANSFORM).rglob("_config.yml"):
        if VARIABLES in path.as_posix():
            continue
        data = _read(path)
        data["parameters"] = {"v": "remote"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "TR merged elsewhere")
    _git(repo, "push", "-q", "origin", "main")


class TestEmptyStaleDriftPr:
    def test_stale_pr_with_nothing_left_is_closed(self, repo: Path, tmp_path: Path) -> None:
        prs = _stale_pr(repo)
        _main_matches_production(repo)
        gh = FakeGh(prs=prs)
        result = _drift(repo, tmp_path, gh, FakeSync(TR_ROW_DIFF), open_pr=True)
        assert result["errors"] == []
        (item,) = result["prs"]
        assert item["action"] == "closed_empty" and item["pr"] == 5
        unlabel = next(i for i, c in enumerate(gh.calls) if "--remove-label" in c)
        close = next(i for i, c in enumerate(gh.calls) if c[1:3] == ["pr", "close"])
        assert unlabel < close
        comment = gh.calls[close][gh.calls[close].index("--comment") + 1]
        assert comment.startswith("Nothing left to apply: main already matches production")
        assert gh.made("pr", "create") == []
        # The PR branch is not force-pushed: it still holds its old commit.
        _git(repo, "fetch", "-q", "origin")
        assert _git(repo, "log", "-1", "--format=%s", f"origin/{STALE_BRANCH}").startswith(
            "drift: 1 change(s) by Bob"
        )

    def test_failed_close_is_a_warning(self, repo: Path, tmp_path: Path) -> None:
        prs = _stale_pr(repo)
        _main_matches_production(repo)
        gh = FakeGh(prs=prs, fail_close=True)
        result = _drift(repo, tmp_path, gh, FakeSync(TR_ROW_DIFF), open_pr=True)
        assert result["prs"][0]["action"] == "closed_empty"
        assert "DRIFT_PR_NOT_CLOSED" in {w["code"] for w in result["warnings"]}


def test_cascade_dicts_are_json_ready() -> None:
    cascade = Cascade(changes=[_change(EX, _t(10)), _change(TR, _t(10) + timedelta(minutes=5))])
    data = json.loads(json.dumps(cascade.to_dict()))
    assert data["start"] == "2026-12-03T10:00:00Z"
    assert data["time_range"] == "10:00-10:05 UTC"


def test_credential_guard_reconcile(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from keboola_agent_cli.services import _sync_credentials as c

    root = repo / "kbc"
    manifest = load_manifest(root)
    manifest.pr_mode = True
    save_manifest(root, manifest)
    path = root / "main" / TRANSFORM / "_config.yml"
    path.write_text(path.read_text() + "\npassword: synthetic\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "legacy")
    _git(repo, "push", "-q", "origin", "main")
    source = tmp_path / "event.json"
    source.write_text(
        json.dumps({"pull_request": {"base": {"sha": _git(repo, "rev-parse", "HEAD").strip()}}})
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))

    class GuardedSync(FakeSync):
        def push(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
            with c.guard_push(project_root, "main", load_manifest(project_root)) as warnings:
                assert "/password" in str(warnings)
                return super().push(alias, project_root, **kwargs)

    service = _service(
        tmp_path, _client(), GuardedSync(), FakeGh(views={42: _pr_view(42, _block({TR: 8}))})
    )
    plan = service.plan_reconcile(ReconcileOptions(project_root=root, alias="prod", pr=42))
    assert service.apply_reconcile(plan)["status"] == "reconciled"


@pytest.mark.parametrize("exact", [True, False])
def test_reviewed_input_drift(repo: Path, tmp_path: Path, exact: bool) -> None:
    import hashlib
    import json

    from keboola_agent_cli.services import _sync_credentials as c

    file = f"main/{ORDERS}/_config.yml"
    path = repo / "kbc" / file
    data = _read(path)
    data["parameters"] = {"v": "remote", "password": "public-example"}
    raw = yaml.safe_dump(data, sort_keys=False).encode()
    digest = hashlib.sha256(raw if exact else raw + b" ").hexdigest()
    (repo / "kbc" / c.ALLOW).write_text(
        json.dumps(
            [
                {
                    "key": "/parameters/password",
                    "file": file,
                    "sha256": digest,
                    "reason": "public example",
                }
            ]
        )
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "approve example")
    _git(repo, "push", "-q", "origin", "main")

    class Fixture(FakeSync):
        def pull(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
            result = super().pull(alias, project_root, **kwargs)
            (project_root / file).write_bytes(raw)
            return result

    result = _drift(
        repo, tmp_path, FakeGh(), Fixture(dict(DIFF, changes=DIFF["changes"][:1])), open_pr=True
    )
    assert bool(result["prs"]) == exact
    assert not result["errors"]
