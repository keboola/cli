"""`sync validate` and `sync plan` (#1065): the read-only PR checks of a synced tree.

Every test pulls a real tree with ``SyncService`` and a mocked Storage client,
edits local files the way a person does, then runs the check through
``SyncCheckService`` or the CLI.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from helpers import setup_single_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.commands._sync_check_render import PLAN_MARKER, plan_markdown
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import CONFIG_FILENAME
from keboola_agent_cli.errors import KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.permissions import OPERATION_REGISTRY
from keboola_agent_cli.services import _sync_validate
from keboola_agent_cli.services._sync_risk import RISK_DESTRUCTIVE, RISK_WRITE
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_check_service import SyncCheckService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import load_manifest

runner = CliRunner()
VERIFY = TokenVerifyResponse(
    token_id="tok-001",
    token_description="kbagent-cli",
    project_id=258,
    project_name="Production",
    owner_name="My Org",
)
EXTRACTOR = "keboola.ex-db-snowflake"
FLOW = "keboola.flow"
SCHEDULER = "keboola.scheduler"
SNOWFLAKE_TR = "keboola.snowflake-transformation"
SECRET_VALUE = "hunter2-plaintext"


def _flow_body(goto: str | None = None) -> dict[str, Any]:
    phase: dict[str, Any] = {"id": "p1", "name": "Extract", "next": []}
    if goto:
        phase["next"] = [{"id": "t", "goto": goto}]
    return {
        "phases": [phase],
        "tasks": [
            {
                "id": "t1",
                "name": "Run extractor",
                "phase": "p1",
                "enabled": True,
                "task": {"type": "job", "componentId": EXTRACTOR, "configId": "cfg-1"},
            }
        ],
    }


def _schedule_body(cron: str = "0 6 * * *", target: str = "flow-1") -> dict[str, Any]:
    return {
        "schedule": {"cronTab": cron, "timezone": "Europe/Prague", "state": "enabled"},
        "target": {"componentId": FLOW, "configurationId": target, "mode": "run"},
    }


def _components() -> list[dict[str, Any]]:
    def one(component: str, ctype: str, config_id: str, name: str, body: dict[str, Any]) -> dict:
        return {
            "id": component,
            "type": ctype,
            "configurations": [
                {
                    "id": config_id,
                    "name": name,
                    "description": "",
                    "configuration": body,
                    "rows": [],
                }
            ],
        }

    return [
        one(
            EXTRACTOR,
            "extractor",
            "cfg-1",
            "Orders",
            {"parameters": {"db": "x", "#password": "KBC::ProjectSecure::abc"}},
        ),
        one(FLOW, "other", "flow-1", "Daily", _flow_body()),
        one(SCHEDULER, "other", "sch-1", "Nightly", _schedule_body()),
    ]


def _client(components: list[dict[str, Any]]) -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.verify_token.return_value = VERIFY
    client.list_dev_branches.return_value = [{"id": 12345, "name": "Main", "isDefault": True}]
    client.list_components_with_configs.return_value = components
    client.list_buckets_with_metadata.return_value = []
    client.list_tables_with_metadata.return_value = []
    client.list_jobs_grouped.return_value = []
    client.list_config_metadata.return_value = []
    client.list_component_configs.return_value = []
    return client


def _ai(schema: dict[str, Any] | None = None, error: Exception | None = None) -> MagicMock:
    ai = MagicMock()
    if error is not None:
        ai.get_component_detail.side_effect = error
    else:
        ai.get_component_detail.return_value = {
            "component_id": "x",
            "component_name": "x",
            "component_type": "extractor",
            "configuration_schema": schema or {},
        }
    return ai


class Tree:
    """A pulled sync tree plus the services that check it."""

    def __init__(self, tmp_path: Path, components: list[dict[str, Any]] | None = None) -> None:
        self.root = tmp_path / "project"
        self.root.mkdir()
        (tmp_path / "cfg").mkdir()
        self.store: ConfigStore = setup_single_project(tmp_path / "cfg")
        self.components = components or _components()
        self.client = _client(self.components)
        self.sync = SyncService(config_store=self.store, client_factory=self._factory)
        self.sync.init_sync(alias="prod", project_root=self.root)
        self.sync.pull(alias="prod", project_root=self.root)
        self.client.reset_mock()
        self.ai = _ai({"type": "object"})
        self.client_calls = 0

    def _factory(self, url: str, token: str) -> MagicMock:
        return self.client

    def checker(self, ai: MagicMock | None = None) -> SyncCheckService:
        if ai is not None:
            self.ai = ai
        return SyncCheckService(
            config_store=self.store,
            client_factory=self._factory,
            ai_client_factory=lambda url, token: self.ai,
            sync_service=self.sync,
        )

    def config_file(self, config_id: str) -> Path:
        entry = next(c for c in load_manifest(self.root).configurations if c.id == config_id)
        return self.root / "main" / entry.path / CONFIG_FILENAME

    def edit(self, config_id: str, edit: Any) -> None:
        path = self.config_file(config_id)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        edit(data)
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def invoke(self, args: list[str], ai: MagicMock | None = None) -> Any:
        checker = self.checker(ai)
        with (
            patch("keboola_agent_cli.cli.ConfigStore") as store_cls,
            patch("keboola_agent_cli.cli.ProjectService") as project_cls,
            patch("keboola_agent_cli.cli.SyncCheckService") as check_cls,
        ):
            store_cls.return_value = self.store
            project_cls.return_value = ProjectService(config_store=self.store)
            check_cls.return_value = checker
            return runner.invoke(app, args)


def _codes(entries: list[dict[str, Any]]) -> list[str]:
    return [e["code"] for e in entries]


# ---------------------------------------------------------------------------
# sync validate
# ---------------------------------------------------------------------------


class TestValidate:
    def test_clean_tree_offline_passes_and_lists_skipped_checks(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        result = tree.checker().validate(tree.root, offline=True)

        assert result["errors"] == []
        assert result["summary"]["configs"] == 3
        assert {s["check"] for s in result["skipped_checks"]} == set(_sync_validate.NETWORK_CHECKS)
        # Offline means offline: no Storage and no AI Service call at all.
        assert tree.client.method_calls == []
        tree.ai.get_component_detail.assert_not_called()

    def test_plaintext_secret_is_an_error_and_never_echoed(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"#api_key": SECRET_VALUE}))

        result = tree.checker().validate(tree.root, offline=True)

        (error,) = result["errors"]
        assert error["code"] == "SYNC_PLAINTEXT_SECRET"
        assert error["secret_keys"] == ["parameters.#api_key"]
        assert SECRET_VALUE not in json.dumps(result)

    def test_encrypted_and_empty_secret_values_pass(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"#empty": "", "#blank": "  "}))

        assert tree.checker().validate(tree.root, offline=True)["errors"] == []

    def test_plaintext_secret_in_a_row_file(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        row_dir = tree.config_file("cfg-1").parent / "rows" / "new-row"
        row_dir.mkdir(parents=True)
        (row_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump({"name": "New", "parameters": {"#token": SECRET_VALUE}}),
            encoding="utf-8",
        )

        result = tree.checker().validate(tree.root, offline=True)

        (error,) = result["errors"]
        assert error["code"] == "SYNC_PLAINTEXT_SECRET"
        assert error["file"].endswith("rows/new-row/_config.yml")

    def test_invalid_yaml_is_the_strict_reader_error(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("parameters: [unclosed", encoding="utf-8")

        result = tree.checker().validate(tree.root, offline=True)

        assert _codes(result["errors"]) == ["SYNC_LOCAL_FILE_INVALID"]
        assert result["errors"][0]["check"] == "local_file"

    def test_unknown_top_level_key_is_the_strict_reader_error(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d.update({"runtime": {"parallelism": 2}}))

        result = tree.checker().validate(tree.root, offline=True)

        assert _codes(result["errors"]) == ["SYNC_LOCAL_FILE_INVALID"]

    def test_broken_flow_fails_offline_with_the_flow_checks(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "flow-1",
            lambda d: d["_configuration_extra"]["phases"][0].update(
                {"next": [{"id": "t", "goto": "nowhere"}]}
            ),
        )

        result = tree.checker().validate(tree.root, offline=True)

        (error,) = result["errors"]
        assert error["code"] == "INVALID_FLOW_DEFINITION"
        assert "nowhere" in error["message"]

    def test_bad_cron_and_timezone(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        def edit(d: dict[str, Any]) -> None:
            d["_configuration_extra"]["schedule"].update(
                {"cronTab": "61 * * * *", "timezone": "Mars/Olympus"}
            )

        tree.edit("sch-1", edit)

        result = tree.checker().validate(tree.root, offline=True)

        messages = " ".join(e["message"] for e in result["errors"])
        assert _codes(result["errors"]) == ["INVALID_SCHEDULE", "INVALID_SCHEDULE"]
        assert "cronTab" in messages and "Mars/Olympus" in messages

    def test_timezone_is_not_judged_without_a_tz_database(self) -> None:
        with patch.object(_sync_validate, "available_timezones", return_value=set()):
            assert _sync_validate.timezone_known("Mars/Olympus") is None
        assert _sync_validate.timezone_known("UTC") is True

    def test_schedule_target_deleted_locally(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        flow_file = tree.config_file("flow-1")
        flow_file.unlink()

        result = tree.checker().validate(tree.root, offline=True)

        (error,) = result["errors"]
        assert error["code"] == "INVALID_SCHEDULE"
        assert "deleted in the local tree" in error["message"]

    def test_schedule_target_missing_remotely(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "sch-1",
            lambda d: d["_configuration_extra"]["target"].update({"configurationId": "flow-gone"}),
        )
        tree.client.list_component_configs.return_value = [{"id": "flow-1"}]

        result = tree.checker().validate(tree.root, alias="prod")

        assert _codes(result["errors"]) == ["INVALID_SCHEDULE"]
        assert "flow-gone" in result["errors"][0]["message"]
        tree.client.list_component_configs.assert_called_once()

    def test_schedule_target_found_remotely_passes(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "sch-1",
            lambda d: d["_configuration_extra"]["target"].update(
                {"configurationId": "flow-remote"}
            ),
        )
        tree.client.list_component_configs.return_value = [{"id": "flow-remote"}]

        assert tree.checker().validate(tree.root, alias="prod")["errors"] == []

    def test_remote_target_lookup_failure_is_a_warning(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "sch-1",
            lambda d: d["_configuration_extra"]["target"].update(
                {"configurationId": "flow-remote"}
            ),
        )
        tree.client.list_component_configs.side_effect = KeboolaApiError(
            message="boom", status_code=500, error_code="API_ERROR"
        )

        result = tree.checker().validate(tree.root, alias="prod")

        assert result["errors"] == []
        assert any(w["check"] == "schedule_target_remote" for w in result["warnings"])

    def test_schema_violation_is_an_error(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        schema = {"type": "object", "required": ["db", "port"]}

        result = tree.checker(_ai(schema)).validate(tree.root, alias="prod")

        extractor_errors = [e for e in result["errors"] if e["component_id"] == EXTRACTOR]
        assert _codes(extractor_errors) == ["CONFIG_SCHEMA_INVALID"]
        assert "parameters: 'port' is a required property" in extractor_errors[0]["details"]

    def test_schema_fetched_once_per_component(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.checker(_ai({"type": "object"})).validate(tree.root, alias="prod")

        fetched = [c.args[0] for c in tree.ai.get_component_detail.call_args_list]
        assert sorted(fetched) == sorted(set(fetched))

    def test_unavailable_schema_is_a_warning_and_strict_makes_it_an_error(
        self, tmp_path: Path
    ) -> None:
        tree = Tree(tmp_path)
        down = KeboolaApiError(message="AI down", status_code=503, error_code="API_ERROR")

        lenient = tree.checker(_ai(error=down)).validate(tree.root, alias="prod")
        strict = tree.checker(_ai(error=down)).validate(tree.root, alias="prod", strict=True)

        assert lenient["errors"] == []
        assert "SCHEMA_UNAVAILABLE" in _codes(lenient["warnings"])
        assert "SCHEMA_UNAVAILABLE" in _codes(strict["errors"])

    def test_transport_error_on_schema_fetch_does_not_crash(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        result = tree.checker(_ai(error=OSError("reset"))).validate(tree.root, alias="prod")

        assert "SCHEMA_UNAVAILABLE" in _codes(result["warnings"])

    def test_changed_limits_to_edited_and_new_configs(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d.update({"description": "edited"}))
        new_dir = tree.root / "main" / "extractor" / EXTRACTOR / "brand-new"
        new_dir.mkdir(parents=True)
        (new_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump({"name": "New", "parameters": {"db": "y"}}), encoding="utf-8"
        )

        result = tree.checker().validate(tree.root, offline=True, changed_only=True)

        paths = {i["path"] for i in result["items"]}
        assert len(paths) == 2
        assert any(p.endswith("brand-new") for p in paths)
        assert not any("flow" in p or "scheduler" in p for p in paths)

    def test_changed_counts_an_invalid_file_as_changed(self, tmp_path: Path) -> None:
        """A file broken after the pull differs from its pull hash: --changed still checks it."""
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("not: [valid", encoding="utf-8")

        changed = tree.checker().validate(tree.root, offline=True, changed_only=True)

        # The broken file differs from its pull hash, so it IS a changed config.
        assert _codes(changed["errors"]) == ["SYNC_LOCAL_FILE_INVALID"]

    def test_sql_select_is_a_warning(self, tmp_path: Path) -> None:
        components = [
            *_components(),
            {
                "id": SNOWFLAKE_TR,
                "type": "transformation",
                "configurations": [
                    {
                        "id": "tr-1",
                        "name": "Check",
                        "description": "",
                        "configuration": {
                            "parameters": {
                                "blocks": [
                                    {
                                        "name": "B",
                                        "codes": [{"name": "C", "script": ["SELECT 1 / 0;"]}],
                                    }
                                ]
                            }
                        },
                        "rows": [],
                    }
                ],
            },
        ]
        tree = Tree(tmp_path, components)

        result = tree.checker().validate(tree.root, offline=True)

        assert result["errors"] == []
        assert "SQL_SELECT_SKIPPED_BY_RUNTIME" in _codes(result["warnings"])

    def test_validate_writes_nothing(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        before = (tree.root / ".keboola" / "manifest.json").read_bytes()
        tree.checker().validate(tree.root, alias="prod")

        assert (tree.root / ".keboola" / "manifest.json").read_bytes() == before
        for write in ("create_config", "update_config", "delete_config"):
            getattr(tree.client, write).assert_not_called()


class TestValidateCli:
    def test_errors_exit_1_with_error_lines(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"#api_key": SECRET_VALUE}))

        result = tree.invoke(["sync", "validate", "-d", str(tree.root), "--offline"])

        assert result.exit_code == 1
        assert "Error:" in result.stdout and "SYNC_PLAINTEXT_SECRET" in result.stdout
        assert "Failed: 1 of 3 configs." in result.stdout
        assert SECRET_VALUE not in result.output

    def test_json_clean_tree(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        result = tree.invoke(["--json", "sync", "validate", "-d", str(tree.root), "--offline"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["data"]["status"] == "ok"
        assert payload["exit_code"] == 0

    def test_runs_without_any_registered_project(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.store.remove_project("prod")

        result = tree.invoke(["--json", "sync", "validate", "-d", str(tree.root)])

        assert result.exit_code == 0, result.output
        skipped = json.loads(result.stdout)["data"]["skipped_checks"]
        assert skipped and "no project" in skipped[0]["reason"]

    def test_is_allowed_under_deny_writes(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        result = tree.invoke(
            ["--json", "--deny-writes", "sync", "validate", "-d", str(tree.root), "--offline"]
        )

        assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# sync plan
# ---------------------------------------------------------------------------


class TestPlan:
    def test_update_carries_risk_and_run_impact(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = tree.checker().plan("prod", tree.root)

        (change,) = result["changes"]
        assert change["action"] == "update"
        assert change["risk"] == RISK_WRITE == OPERATION_REGISTRY["sync.push"]
        assert change["changes_what_runs"] is False
        (flow,) = result["impact"]["flows"]
        assert flow["config_id"] == "flow-1"
        assert flow["runs_changed"] == [f"{EXTRACTOR}/cfg-1"]
        (schedule,) = result["impact"]["schedules"]
        assert schedule["config_id"] == "sch-1"
        assert schedule["target_is"] == "runs a changed config"

    def test_flow_change_changes_what_runs(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("flow-1", lambda d: d["_configuration_extra"]["tasks"][0].update({"name": "X"}))

        result = tree.checker().plan("prod", tree.root)

        (change,) = result["changes"]
        assert change["changes_what_runs"] is True
        assert result["summary"]["changes_what_runs"] == 1
        assert result["impact"]["schedules"][0]["target_is"] == "changed"

    def test_local_delete_is_held_back_as_destructive(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        cfg_dir = tree.config_file("cfg-1").parent
        for path in sorted(cfg_dir.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        cfg_dir.rmdir()

        result = tree.checker().plan("prod", tree.root)

        assert result["changes"] == []
        (held,) = result["skipped_deletions"]
        assert held["risk"] == RISK_DESTRUCTIVE == "destructive"
        assert result["summary"]["skipped_deletions"] == 1
        # The flow that runs the deleted config is impacted.
        assert result["impact"]["flows"][0]["runs_changed"] == [f"{EXTRACTOR}/cfg-1"]

    def test_conflict_is_listed_not_planned(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "local"}))
        tree.components[0]["configurations"][0]["configuration"]["parameters"]["db"] = "remote"

        result = tree.checker().plan("prod", tree.root)

        assert result["changes"] == []
        assert [c["config_id"] for c in result["conflicts"]] == ["cfg-1"]

    def test_invalid_local_file_is_an_error(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("[broken", encoding="utf-8")

        result = tree.checker().plan("prod", tree.root)

        assert [e["error_code"] for e in result["errors"]] == ["SYNC_LOCAL_FILE_INVALID"]

    def test_plan_writes_nothing(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))
        before = (tree.root / ".keboola" / "manifest.json").read_bytes()

        tree.checker().plan("prod", tree.root)

        assert (tree.root / ".keboola" / "manifest.json").read_bytes() == before
        for write in ("create_config", "update_config", "delete_config", "encrypt_values"):
            getattr(tree.client, write).assert_not_called()


class TestPlanCli:
    def test_markdown_starts_with_marker(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])

        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert lines[0] == PLAN_MARKER
        assert "| Config | Change | Risk |" in lines
        assert "#### Impact" in lines

    def test_json_is_structured(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = tree.invoke(["--json", "sync", "plan", "-d", str(tree.root)])

        data = json.loads(result.stdout)["data"]
        assert data["summary"]["update"] == 1
        assert data["changes"][0]["risk"] == "write"

    def test_is_read_class_unlike_push_dry_run(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        plan = tree.invoke(["--json", "--deny-writes", "sync", "plan", "-d", str(tree.root)])
        push = tree.invoke(
            ["--json", "--deny-writes", "sync", "push", "-d", str(tree.root), "--dry-run"]
        )

        assert plan.exit_code == 0, plan.output
        assert push.exit_code == 6

    def test_invalid_file_exits_1(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("[broken", encoding="utf-8")

        result = tree.invoke(["sync", "plan", "-d", str(tree.root)])

        assert result.exit_code == 1
        assert "Failed:" in result.stdout


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a|b", "a\\|b"), ("line\nbreak", "line break")],
)
def test_markdown_table_cells_cannot_break_the_table(name: str, expected: str) -> None:
    result = {
        "branch_path": "main",
        "changes": [
            {
                "action": "update",
                "change_type": "modified",
                "component_id": EXTRACTOR,
                "config_id": "1",
                "config_name": name,
                "path": "extractor/x",
                "risk": "write",
                "changes_what_runs": False,
            }
        ],
        "skipped_deletions": [],
        "conflicts": [],
        "remote_changes": [],
        "impact": {"flows": [], "schedules": []},
        "errors": [],
        "warnings": [],
        "summary": {
            "create": 0,
            "update": 1,
            "delete": 0,
            "skipped_deletions": 0,
            "conflicts": 0,
            "remote_changes": 0,
            "changes_what_runs": 0,
            "errors": 0,
        },
    }
    row = next(line for line in plan_markdown(result).splitlines() if "extractor/x" in line)
    assert expected in row
    assert row.count(" | ") == 2
