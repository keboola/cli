"""OWNERS.yml: parsing, matching, CODEOWNERS and the plan / report sections (#1065, W25)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.commands._sync_check_render import change_label, plan_markdown
from keboola_agent_cli.commands._sync_owners_render import ownership_lines, ownership_markdown
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.services._sync_owners import (
    generate_codeowners,
    plan_ownership,
    report_ownership,
    tree_configs,
)
from keboola_agent_cli.sync.manifest import load_manifest
from keboola_agent_cli.sync.owners import (
    EXAMPLE_OWNERS,
    OWNERS_FILENAME,
    glob_regex,
    load_owners,
    merge_block,
    parse_owners,
    write_example_owners,
)

runner = CliRunner()
FILE = Path("OWNERS.yml")

EXTRACTOR = "extractor/keboola.ex-db/orders"
TRANSFORM = "transformation/keboola.snowflake-transformation/daily"
FLOW = "other/keboola.flow/nightly"
WRITER = "writer/keboola.wr-db/out"

OWNERS = {
    "version": 1,
    "teams": {
        "ingest": {"github": ["@acme/ingest"]},
        "analytics": {"github": ["@acme/analytics"]},
        "platform": {"github": ["@acme/platform"]},
    },
    "rules": [
        {"path": "extractor", "team": "ingest", "service": "CRM sync"},
        {"component": "keboola.snowflake-*", "team": "analytics", "service": "Reporting"},
        {"component": "keboola.flow", "team": "platform", "service": "Orchestration"},
    ],
}


def _manifest() -> dict[str, Any]:
    configs = [
        {"branchId": 1, "componentId": "keboola.ex-db", "id": "1", "path": EXTRACTOR},
        {
            "branchId": 1,
            "componentId": "keboola.snowflake-transformation",
            "id": "2",
            "path": TRANSFORM,
        },
        {"branchId": 1, "componentId": "keboola.flow", "id": "3", "path": FLOW},
        {"branchId": 1, "componentId": "keboola.wr-db", "id": "4", "path": WRITER},
    ]
    return {
        "version": 2,
        "project": {"id": 7, "apiHost": "connection.keboola.com"},
        "naming": {},
        "branches": [{"id": 1, "path": "main"}],
        "configurations": configs,
    }


def _tree(root: Path, owners: Any = OWNERS) -> Path:
    (root / ".keboola").mkdir(parents=True, exist_ok=True)
    (root / ".keboola" / "manifest.json").write_text(json.dumps(_manifest()), encoding="utf-8")
    if owners is not None:
        (root / OWNERS_FILENAME).write_text(yaml.safe_dump(owners), encoding="utf-8")
    return root


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


class TestParse:
    def test_valid_file(self) -> None:
        owners = parse_owners(OWNERS, FILE)
        assert [r.team for r in owners.rules] == ["ingest", "analytics", "platform"]
        assert owners.teams["ingest"] == ("@acme/ingest",)
        assert owners.rules[0].path == "extractor"

    def test_example_is_valid_yaml_and_all_comments(self, tmp_path: Path) -> None:
        assert yaml.safe_load(EXAMPLE_OWNERS) is None
        assert write_example_owners(tmp_path) == tmp_path / OWNERS_FILENAME
        assert load_owners(tmp_path) is not None  # an empty file is a valid empty owners file

    def test_example_never_overwrites(self, tmp_path: Path) -> None:
        (tmp_path / OWNERS_FILENAME).write_text("version: 1\n", encoding="utf-8")
        assert write_example_owners(tmp_path) is None
        assert (tmp_path / OWNERS_FILENAME).read_text(encoding="utf-8") == "version: 1\n"

    @pytest.mark.parametrize(
        ("data", "fragment"),
        [
            ([1, 2], "must be a mapping"),
            ({"version": 2}, "`version` must be the integer 1"),
            ({"version": True}, "`version` must be the integer 1"),
            # Never read a wrong type as "no rules": that would drop every reviewer.
            ({"rules": {}}, "`rules` must be a list"),
            ({"rules": "x"}, "`rules` must be a list"),
            ({"teams": []}, "`teams` must be a mapping"),
            ({"version": "1"}, "`version` must be the integer 1"),
            ({"meta_owners": "ghosts"}, "not a team listed"),
            ({"teams": {"a": None}, "meta_owners": "a"}, "has no `github` handles"),
            ({"extra": 1}, "unknown top-level"),
            ({"rules": [{"team": "x"}]}, "exactly one of `path` or `component`"),
            ({"rules": [{"path": "a", "component": "b", "team": "x"}]}, "exactly one"),
            ({"rules": [{"path": "a"}]}, "needs a `team`"),
            ({"rules": [{"path": "../x", "team": "t"}]}, "without '.' or '..'"),
            ({"rules": [{"path": "/abs", "team": "t"}]}, "must be relative"),
            ({"rules": [{"path": "!neg", "team": "t"}]}, "CODEOWNERS cannot express"),
            ({"rules": [{"path": "a b", "team": "t"}]}, "CODEOWNERS cannot express"),
            ({"rules": [{"path": "a", "team": "t", "github": ["not a handle"]}]}, "not a GitHub"),
            ({"rules": [{"path": "a", "team": "t", "who": 1}]}, "unknown key"),
            (
                {"teams": {"a": {"github": ["@a"]}}, "rules": [{"path": "x", "team": "b"}]},
                "not listed under `teams`",
            ),
        ],
    )
    def test_invalid_is_sync_local_file_invalid(self, data: Any, fragment: str) -> None:
        with pytest.raises(KeboolaApiError) as exc:
            parse_owners(data, FILE)
        assert exc.value.error_code == ErrorCode.SYNC_LOCAL_FILE_INVALID
        assert fragment in exc.value.message
        assert exc.value.details == {"path": "OWNERS.yml"}

    def test_broken_yaml(self, tmp_path: Path) -> None:
        (tmp_path / OWNERS_FILENAME).write_text("rules: [unclosed\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            load_owners(tmp_path)
        assert "not valid YAML" in exc.value.message


class TestMatching:
    @pytest.mark.parametrize(
        ("pattern", "path", "expected"),
        [
            ("extractor", "extractor/keboola.ex-db/orders", True),
            ("extractor/*", "extractor/keboola.ex-db/orders", True),  # a parent matches
            ("extractor/*/orders", "extractor/keboola.ex-db/orders", True),
            ("extractor/*/orders", "extractor/a/b/orders", False),
            ("extractor/**/orders", "extractor/a/b/orders", True),
            ("**/orders", "extractor/x/orders", True),
            ("extract", "extractor/x/orders", False),
            ("ord?rs", "ordxrs", True),
        ],
    )
    def test_glob(self, pattern: str, path: str, expected: bool) -> None:
        owners = parse_owners({"rules": [{"path": pattern, "team": "t"}]}, FILE)
        assert (owners.owner_of("c", path) is not None) is expected
        assert glob_regex("a/*").fullmatch("a/b/c") is None

    def test_last_matching_rule_wins(self) -> None:
        owners = parse_owners(
            {
                "rules": [
                    {"path": "**", "team": "everyone", "github": ["@acme/all"]},
                    {"component": "keboola.flow", "team": "platform", "github": ["@p"]},
                ]
            },
            FILE,
        )
        flow, extractor = (
            owners.owner_of("keboola.flow", FLOW),
            owners.owner_of("keboola.ex-db", EXTRACTOR),
        )
        assert flow is not None and flow.team == "platform"
        assert extractor is not None and extractor.team == "everyone"

    def test_rule_handles_fall_back_to_the_team(self) -> None:
        owners = parse_owners(OWNERS, FILE)
        owner = owners.owner_of("keboola.ex-db", EXTRACTOR)
        assert owner is not None
        assert owner.github == ("@acme/ingest",)
        assert owner.to_dict() == {
            "team": "ingest",
            "service": "CRM sync",
            "github": ["@acme/ingest"],
            "rule": 1,
        }


class TestCodeowners:
    def test_writes_a_new_github_codeowners(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        result = generate_codeowners(tree, load_manifest(tree))
        assert result["status"] == "written"
        assert result["codeowners_path"] == ".github/CODEOWNERS"
        text = (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
        assert "/kbc/main/extractor @acme/ingest" in text
        # A component rule becomes the directories of that component.
        assert f"/kbc/main/{TRANSFORM}/ @acme/analytics" in text
        assert f"/kbc/main/{FLOW}/ @acme/platform" in text
        assert text.splitlines()[0] == "# BEGIN kbagent owners: kbc"
        assert text.splitlines()[-1] == "# END kbagent owners: kbc"
        again = generate_codeowners(tree, load_manifest(tree))
        assert again["status"] == "unchanged"

    def test_hand_edited_file_is_kept_and_crlf_preserved(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        hand = "# team rules\r\n*.py @acme/python\r\n/docs/ @acme/docs\r\n"
        (repo / ".github").mkdir()
        (repo / ".github" / "CODEOWNERS").write_bytes(hand.encode())
        generate_codeowners(tree, load_manifest(tree))
        data = (repo / ".github" / "CODEOWNERS").read_bytes().decode()
        assert data.startswith(hand)
        assert "\n" not in data.replace("\r\n", "")
        # Edit by hand outside the block, change OWNERS.yml, run again.
        data = data.replace("/docs/ @acme/docs", "/docs/ @acme/writers")
        (repo / ".github" / "CODEOWNERS").write_bytes(data.encode())
        owners = {**OWNERS, "rules": [{"path": "writer", "team": "platform"}]}
        (tree / OWNERS_FILENAME).write_text(yaml.safe_dump(owners), encoding="utf-8")
        generate_codeowners(tree, load_manifest(tree))
        final = (repo / ".github" / "CODEOWNERS").read_bytes().decode()
        assert "/docs/ @acme/writers" in final
        assert "/kbc/main/writer @acme/platform" in final
        assert "/kbc/main/extractor" not in final
        assert final.count("# BEGIN kbagent owners: kbc") == 1

    def test_existing_root_codeowners_is_the_one_written(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo)  # sync dir = repository root
        (repo / "CODEOWNERS").write_text("* @acme/all\n", encoding="utf-8")
        result = generate_codeowners(tree, load_manifest(tree))
        # A new .github/CODEOWNERS would silently replace the root one on GitHub.
        assert result["codeowners_path"] == "CODEOWNERS"
        assert not (repo / ".github").exists()
        text = (repo / "CODEOWNERS").read_text(encoding="utf-8")
        assert text.startswith("* @acme/all\n\n# BEGIN kbagent owners: .")
        assert "/main/extractor @acme/ingest" in text

    def test_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        result = generate_codeowners(tree, load_manifest(tree), dry_run=True)
        assert result["status"] == "would_change"
        assert "/kbc/main/extractor @acme/ingest" in result["lines"]
        assert not (repo / ".github").exists()

    def test_glob_matching_nothing_warns_and_is_still_written(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        owners = {"rules": [{"path": "application/**", "team": "apps", "github": ["@acme/apps"]}]}
        tree = _tree(repo / "kbc", owners)
        result = generate_codeowners(tree, load_manifest(tree))
        assert [w["code"] for w in result["warnings"]] == ["OWNERS_RULE_UNMATCHED"]
        assert "/kbc/main/application/** @acme/apps" in result["lines"]

    def test_component_matching_nothing_writes_no_line(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        owners = {"rules": [{"component": "keboola.nothing", "team": "t", "github": ["@t"]}]}
        tree = _tree(repo / "kbc", owners)
        result = generate_codeowners(tree, load_manifest(tree))
        assert result["lines"] == []
        assert result["warnings"][0]["code"] == "OWNERS_RULE_UNMATCHED"

    def test_team_without_handles_writes_a_bare_line(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        owners = {
            "rules": [
                {"path": "**", "team": "all", "github": ["@acme/all"]},
                {"path": "extractor", "team": "nobody"},
            ]
        }
        tree = _tree(repo / "kbc", owners)
        result = generate_codeowners(tree, load_manifest(tree))
        # A bare pattern clears the earlier owner: "last rule wins" holds in CODEOWNERS too.
        assert result["lines"] == ["/kbc/main/** @acme/all", "/kbc/main/extractor"]
        assert [w["code"] for w in result["warnings"]] == ["OWNERS_NO_GITHUB"]

    def test_unbalanced_markers_are_refused(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        (repo / ".github").mkdir()
        target = repo / ".github" / "CODEOWNERS"
        target.write_text("# BEGIN kbagent owners: kbc\n/x @a\n", encoding="utf-8")
        with pytest.raises(KeboolaApiError) as exc:
            generate_codeowners(tree, load_manifest(tree))
        assert exc.value.error_code == ErrorCode.SYNC_LOCAL_FILE_INVALID
        assert target.read_text(encoding="utf-8") == "# BEGIN kbagent owners: kbc\n/x @a\n"

    def test_block_of_another_sync_dir_is_left_alone(self) -> None:
        existing = "# BEGIN kbagent owners: other\n/other @o\n# END kbagent owners: other\n"
        merged = merge_block(
            existing,
            ["# BEGIN kbagent owners: kbc", "/a @b", "# END kbagent owners: kbc"],
            "kbc",
            FILE,
        )
        assert merged.startswith(existing)
        assert merged.endswith("# END kbagent owners: kbc\n")

    def test_symlinked_codeowners_is_refused(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        (repo / ".github").mkdir()
        (tmp_path / "elsewhere").write_text("", encoding="utf-8")
        (repo / ".github" / "CODEOWNERS").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(KeboolaApiError) as exc:
            generate_codeowners(tree, load_manifest(tree))
        assert "symbolic link" in exc.value.message
        assert (tmp_path / "elsewhere").read_text(encoding="utf-8") == ""

    def test_missing_owners_file(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc", owners=None)
        with pytest.raises(KeboolaApiError) as exc:
            generate_codeowners(tree, load_manifest(tree))
        assert "sync init --pr-mode" in exc.value.message

    def test_tree_configs_are_tree_relative(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        paths = {c.path for c in tree_configs(load_manifest(tree))}
        assert paths == {EXTRACTOR, TRANSFORM, FLOW, WRITER}


class TestPlanOwnership:
    def _changes(self) -> list[dict[str, Any]]:
        return [
            {"component_id": "keboola.ex-db", "config_id": "1", "path": EXTRACTOR},
            {
                "component_id": "keboola.ex-db",
                "config_id": "r9",
                "path": "rows/r9",
                "is_row": True,
                "parent_config_id": "1",
            },
            {"component_id": "keboola.wr-db", "config_id": "4", "path": WRITER},
        ]

    def test_owner_per_change_and_cross_team_impact(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        changes = self._changes()
        impact = {
            "flows": [
                {
                    "label": "keboola.flow/3",
                    "component_id": "keboola.flow",
                    "config_id": "3",
                    "name": "Nightly",
                    "path": FLOW,
                    "runs_changed": ["keboola.ex-db/1", "keboola.wr-db/4"],
                }
            ]
        }
        warnings: list[dict[str, str]] = []
        ownership = plan_ownership(
            tree, changes, impact, warnings, {("keboola.ex-db", "1"): EXTRACTOR}
        )
        assert [c["owner"]["team"] if c["owner"] else None for c in changes] == [
            "ingest",
            "ingest",
            None,
        ]
        # The platform flow runs an ingest config: cross-team. The writer has no owner.
        assert ownership["cross_team"] == [
            {
                "flow": "keboola.flow/3",
                "flow_name": "Nightly",
                "flow_team": "platform",
                "config": "keboola.ex-db/1",
                "config_team": "ingest",
            }
        ]
        assert ownership["teams"] == [{"team": "ingest", "changes": 2}]
        assert ownership["unowned"] == 1
        assert warnings == []

    def test_same_team_is_not_cross_team(self, tmp_path: Path) -> None:
        owners = {"rules": [{"path": "**", "team": "all", "github": ["@a"]}]}
        tree = _tree(tmp_path, owners)
        impact = {
            "flows": [
                {
                    "label": "f",
                    "component_id": "keboola.flow",
                    "path": FLOW,
                    "runs_changed": ["keboola.ex-db/1"],
                }
            ]
        }
        assert plan_ownership(tree, self._changes(), impact, [])["cross_team"] == []

    def test_no_owners_file(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, owners=None)
        changes = self._changes()
        ownership = plan_ownership(tree, changes, {"flows": []}, [])
        assert ownership["checked"] is False
        assert "no OWNERS.yml" in ownership["reason"]
        assert all(c["owner"] is None for c in changes)

    def test_invalid_owners_file_is_a_warning(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, owners={"version": 9})
        warnings: list[dict[str, str]] = []
        ownership = plan_ownership(tree, self._changes(), {"flows": []}, warnings)
        assert ownership["checked"] is False
        assert [w["code"] for w in warnings] == ["OWNERS_FILE_INVALID"]

    def test_markdown_shows_handles_without_mentioning(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        changes = [
            {**c, "action": "update", "risk": "write", "changes_what_runs": False}
            for c in self._changes()
        ]
        ownership = plan_ownership(tree, changes, {"flows": []}, [])
        result = {
            "branch_path": "main",
            "changes": changes,
            "skipped_deletions": [],
            "conflicts": [],
            "remote_changes": [],
            "impact": {"flows": [], "schedules": []},
            "ownership": ownership,
            "errors": [],
            "warnings": [],
            "summary": {"create": 0, "update": 3, "skipped_deletions": 0, "conflicts": 0,
                        "remote_changes": 0, "remote_only": 0, "changes_what_runs": 0,
                        "errors": 0, "refused_creates": 0},
        }  # fmt: skip
        text = plan_markdown(result)
        assert "#### Owners" in text
        assert "@\u200bacme/ingest" in text
        assert "@acme/ingest" not in text
        assert "no owner" in text
        assert ownership_lines(result, change_label)[0].endswith("ingest / CRM sync")


class TestOwnersHeading:
    """#1065 b5 E3: no ``#### Owners`` heading over an empty section."""

    def test_no_heading_without_changes_or_cross_team_impact(self) -> None:
        result = {"changes": [], "ownership": {"checked": True, "cross_team": []}}
        assert ownership_markdown(result, change_label, str, str) == []

    def test_heading_with_a_change(self) -> None:
        change = {"component_id": "c", "config_id": "1", "owner": None}
        result = {"changes": [change], "ownership": {"checked": True, "cross_team": []}}
        assert ownership_markdown(result, change_label, str, str)[0] == "#### Owners"


class TestOwnershipFilesChanged:
    """#1081 review NB-2: a change of OWNERS.yml / CODEOWNERS changes who must review."""

    def test_plan_markdown_says_so_at_the_top(self) -> None:
        result = {
            "branch_path": "main",
            "changes": [],
            "skipped_deletions": [],
            "conflicts": [],
            "remote_changes": [],
            "impact": {"flows": [], "schedules": []},
            "ownership": {"checked": False},
            "ownership_files_changed": ["kbc/OWNERS.yml", ".github/CODEOWNERS"],
            "errors": [],
            "warnings": [],
            "summary": {"create": 0, "update": 0, "skipped_deletions": 0, "conflicts": 0,
                        "remote_changes": 0, "remote_only": 0, "changes_what_runs": 0,
                        "errors": 0, "refused_creates": 0},
        }  # fmt: skip
        lines = plan_markdown(result).splitlines()
        line = next(x for x in lines if "Changes who must review" in x)
        assert lines.index(line) < 8  # next to the summary, not buried below
        assert "`kbc/OWNERS.yml`" in line and "`.github/CODEOWNERS`" in line

    def test_branch_against_base(self, tmp_path: Path) -> None:
        from keboola_agent_cli.services._sync_owners import ownership_files_changed

        repo = tmp_path / "repo"
        (repo / "kbc").mkdir(parents=True)
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.email", "t@e.x"],
            ["config", "user.name", "T"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *args], cwd=repo, check=True)  # fmt: skip
        (repo / "kbc" / "OWNERS.yml").write_text("version: 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "checkout", "-q", "-b", "pr"], cwd=repo, check=True)
        assert ownership_files_changed(repo / "kbc", "main") == []
        (repo / "kbc" / "OWNERS.yml").write_text("version: 1\nteams: {}\n", encoding="utf-8")
        (repo / ".github").mkdir()
        (repo / ".github" / "CODEOWNERS").write_text("* @t\n", encoding="utf-8")
        assert ownership_files_changed(repo / "kbc", "main") == [
            ".github/CODEOWNERS",
            "kbc/OWNERS.yml",
        ]
        # No base ref: unknown, not "nothing changed".
        assert ownership_files_changed(repo / "kbc", "release") is None


class TestReportOwnership:
    def test_per_team_and_service_and_ownerless_flows(self, tmp_path: Path) -> None:
        tree = _tree(
            tmp_path, {"rules": [{"path": "extractor", "team": "ingest", "service": "CRM"}]}
        )
        report: dict[str, Any] = {
            "activity": {
                "configs_touched": [
                    {"component_id": "keboola.ex-db", "config_id": "1", "path": f"main/{EXTRACTOR}", "commits": 3},
                    {"component_id": "keboola.wr-db", "config_id": "4", "path": f"main/{WRITER}", "commits": 1},
                ]
            },
            "failures": {"jobs": [{"component_id": "keboola.ex-db", "config_id": "1"}]},
            "unowned": {"stale_flows": []},
        }  # fmt: skip
        flows = [{"config_id": "3", "name": "Nightly", "path": f"main/{FLOW}"}]
        ownership = report_ownership(tree, load_manifest(tree), report, flows, [])
        assert ownership["teams"] == [
            {"team": "ingest", "config_commits": 3, "failures": 1},
            {"team": "", "config_commits": 1, "failures": 0},
        ]
        assert ownership["services"][0]["service"] == "CRM"
        assert report["unowned"]["owners_checked"] is True
        assert report["unowned"]["ownerless_flows"] == flows

    def test_without_owners_nothing_is_called_ownerless(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path, owners=None)
        report: dict[str, Any] = {
            "activity": {"configs_touched": []},
            "failures": {"jobs": []},
            "unowned": {},
        }
        ownership = report_ownership(tree, load_manifest(tree), report, [{"path": "main/x"}], [])
        assert ownership["checked"] is False
        assert report["unowned"] == {"owners_checked": False, "ownerless_flows": []}


class TestGenerateCodeownersCli:
    def test_cli_writes_and_reports(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "owners",
             "generate-codeowners", "--directory", str(tree)],
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["status"] == "written"
        assert (repo / ".github" / "CODEOWNERS").is_file()

    def test_cli_invalid_owners_exits_1(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc", owners={"rules": "nope"})
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "owners",
             "generate-codeowners", "--directory", str(tree)],
        )  # fmt: skip
        assert result.exit_code == 1, result.output
        assert json.loads(result.output)["error"]["code"] == "SYNC_LOCAL_FILE_INVALID"


class TestCodeownersReview:
    """Review follow-ups: overrides, block position, --check, meta owners, bytes kept."""

    def test_hand_written_line_overridden_by_the_block_warns(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        (repo / ".github").mkdir()
        (repo / ".github" / "CODEOWNERS").write_text(
            "/kbc/main/extractor/keboola.ex-db/ @old/owner\n/README.md @docs\n",
            encoding="utf-8",
        )
        result = generate_codeowners(tree, load_manifest(tree))
        overrides = [w for w in result["warnings"] if w["code"] == "CODEOWNERS_OVERRIDES_MANUAL"]
        assert len(overrides) == 1
        assert (
            "Line 1" in overrides[0]["message"] and "/kbc/main/extractor" in overrides[0]["message"]
        )

    def test_block_followed_by_hand_lines_moves_to_the_end(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        generate_codeowners(tree, load_manifest(tree))
        target = repo / ".github" / "CODEOWNERS"
        target.write_text(target.read_text(encoding="utf-8") + "/kbc/main/extractor/ @late\n")
        generate_codeowners(tree, load_manifest(tree))
        lines = target.read_text(encoding="utf-8").splitlines()
        assert lines[-1] == "# END kbagent owners: kbc"
        assert lines.index("/kbc/main/extractor/ @late") < lines.index(
            "# BEGIN kbagent owners: kbc"
        )
        # Stable: the next run changes nothing.
        assert generate_codeowners(tree, load_manifest(tree))["status"] == "unchanged"

    def test_two_sync_dirs_do_not_flip_flop(self) -> None:
        a = ["# BEGIN kbagent owners: a", "/a @x", "# END kbagent owners: a"]
        b = ["# BEGIN kbagent owners: b", "/b @y", "# END kbagent owners: b"]
        text = merge_block("* @all\n", a, "a", FILE)
        text = merge_block(text, b, "b", FILE)
        assert merge_block(text, a, "a", FILE) == text
        assert merge_block(text, b, "b", FILE) == text

    def test_mixed_line_endings_are_kept(self) -> None:
        existing = "a @x\r\nb @y\nc @z\r\n"
        block = ["# BEGIN kbagent owners: kbc", "/k @k", "# END kbagent owners: kbc"]
        merged = merge_block(existing, block, "kbc", FILE)
        assert merged.startswith(existing)
        # Not a pure-CRLF file: the block gets LF, the hand lines keep theirs.
        assert merged.endswith("/k @k\n# END kbagent owners: kbc\n")
        assert "\r\n/k" not in merged

    def test_file_mode_is_kept(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        (repo / ".github").mkdir()
        target = repo / ".github" / "CODEOWNERS"
        target.write_text("* @all\n", encoding="utf-8")
        target.chmod(0o640)
        # Windows exposes only the read-only bit via chmod.
        original_mode = target.stat().st_mode & 0o777
        generate_codeowners(tree, load_manifest(tree))
        assert target.stat().st_mode & 0o777 == original_mode

    def test_check_reports_out_of_date_and_writes_nothing(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        result = generate_codeowners(tree, load_manifest(tree), check=True)
        assert result["status"] == "out_of_date" and result["up_to_date"] is False
        assert not (repo / ".github").exists()
        generate_codeowners(tree, load_manifest(tree))
        assert generate_codeowners(tree, load_manifest(tree), check=True)["up_to_date"] is True

    def test_meta_owners_own_the_ownership_files_and_workflows(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc", {**OWNERS, "meta_owners": "platform"})
        result = generate_codeowners(tree, load_manifest(tree))
        assert result["lines"][-3:] == [
            "/kbc/OWNERS.yml @acme/platform",
            "/.github/CODEOWNERS @acme/platform",
            "/.github/workflows/kbagent-*.yml @acme/platform",
        ]


class TestCheckCli:
    def _run(self, tmp_path: Path, tree: Path) -> Any:
        return runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "--json", "sync", "owners",
             "generate-codeowners", "--check", "--directory", str(tree)],
        )  # fmt: skip

    def test_check_exits_1_then_0(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        result = self._run(tmp_path, tree)
        assert result.exit_code == 1, result.output
        envelope = json.loads(result.output)
        assert envelope["data"]["status"] == "out_of_date"
        assert envelope["exit_code"] == 1
        # The command writes from the configs on disk, the same source --check uses.
        written = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "sync", "owners", "generate-codeowners",
             "--directory", str(tree)],
        )  # fmt: skip
        assert written.exit_code == 0, written.output
        assert self._run(tmp_path, tree).exit_code == 0


class TestDevinReview:
    """Devin review of #1077: disk configs, rows, symlinks."""

    def test_component_rule_covers_a_new_config_on_disk(self, tmp_path: Path) -> None:
        from keboola_agent_cli.config_store import ConfigStore
        from keboola_agent_cli.services.sync_github_service import SyncGithubService

        repo = _git_repo(tmp_path / "repo")
        owners = {
            "rules": [{"component": "keboola.ex-new", "team": "new", "github": ["@acme/new"]}]
        }
        tree = _tree(repo / "kbc", owners)
        fresh = tree / "main" / "extractor" / "keboola.ex-new" / "fresh"
        fresh.mkdir(parents=True)
        (fresh / "_config.yml").write_text(
            "name: Fresh\n_keboola:\n  component_id: keboola.ex-new\n", encoding="utf-8"
        )
        service = SyncGithubService(ConfigStore(config_dir=tmp_path / "cfg"))
        result = service.generate_codeowners(tree)
        # Not in the manifest yet, but its PR needs the owning team as reviewer.
        assert "/kbc/main/extractor/keboola.ex-new/fresh/ @acme/new" in result["lines"]
        assert not [w for w in result["warnings"] if w["code"] == "OWNERS_RULE_UNMATCHED"]

    def test_row_change_uses_its_parent_directory(self, tmp_path: Path) -> None:
        tree = _tree(tmp_path)
        changes: list[dict[str, Any]] = [
            {"component_id": "keboola.wr-db", "config_id": "r1", "path": "rows/r1",
             "is_row": True, "parent_config_id": "4"},
            {"component_id": "keboola.ex-db", "config_id": "", "path": "rows/new",
             "is_row": True, "parent_config_id": "", "parent_path": EXTRACTOR},
        ]  # fmt: skip
        rules: list[Any] = [*cast(list, OWNERS["rules"]), {"path": "writer", "team": "platform"}]
        owners = {**OWNERS, "rules": rules}
        (tree / OWNERS_FILENAME).write_text(yaml.safe_dump(owners), encoding="utf-8")
        plan_ownership(tree, changes, {"flows": []}, [], {("keboola.wr-db", "4"): WRITER})
        assert [(c["owner"] or {}).get("team") for c in changes] == ["platform", "ingest"]

    def test_symlinked_parent_directory_is_refused(self, tmp_path: Path) -> None:
        repo = _git_repo(tmp_path / "repo")
        tree = _tree(repo / "kbc")
        outside = tmp_path / "outside"
        outside.mkdir()
        (repo / ".github").symlink_to(outside, target_is_directory=True)
        with pytest.raises(KeboolaApiError) as exc:
            generate_codeowners(tree, load_manifest(tree))
        assert "symbolic link" in exc.value.message
        assert list(outside.iterdir()) == []

    def test_planted_temp_link_is_not_followed(self, tmp_path: Path) -> None:
        from keboola_agent_cli.sync.owners import write_text_safely

        repo = _git_repo(tmp_path / "repo")
        (repo / ".github").mkdir()
        victim = tmp_path / "victim"
        victim.write_text("keep\n", encoding="utf-8")
        # The old fixed temp name: a link there must not redirect the write.
        (repo / ".github" / ".CODEOWNERS.kbagent-tmp").symlink_to(victim)
        write_text_safely(repo, repo / ".github" / "CODEOWNERS", "* @a\n")
        assert victim.read_text(encoding="utf-8") == "keep\n"
        assert (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8") == "* @a\n"

    def test_path_outside_the_repo_is_refused(self, tmp_path: Path) -> None:
        from keboola_agent_cli.sync.owners import write_text_safely

        repo = _git_repo(tmp_path / "repo")
        with pytest.raises(KeboolaApiError):
            write_text_safely(repo, tmp_path / "elsewhere" / "CODEOWNERS", "x\n")


class TestDeterministicBlock:
    """#1083 Devin: the block must not depend on the order the tree is listed in."""

    def test_two_listing_orders_render_the_same_text(self) -> None:
        from keboola_agent_cli.sync.owners import TreeConfigRef, render_block

        owners = parse_owners(OWNERS, FILE)
        configs = [
            TreeConfigRef("keboola.flow", "other/keboola.flow/zeta"),
            TreeConfigRef("keboola.flow", "other/keboola.flow/alpha"),
            TreeConfigRef("keboola.snowflake-transformation", TRANSFORM),
            TreeConfigRef("keboola.flow", "other/keboola.flow/mid"),
            TreeConfigRef("keboola.ex-db", EXTRACTOR),
        ]
        first = render_block(owners, configs, "kbc/main", "kbc").lines
        second = render_block(owners, list(reversed(configs)), "kbc/main", "kbc").lines
        assert first == second
        flows = [line for line in first if "keboola.flow/" in line]
        assert flows == sorted(flows)
        # Rule order (last match wins) is kept: the flow rule's lines come last.
        rules = [line for line in first if line.startswith("/kbc/main/")]
        assert rules[0].startswith("/kbc/main/extractor")
        assert rules[-1].startswith("/kbc/main/other/keboola.flow/zeta/")
