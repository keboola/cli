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
from keboola_agent_cli.services import _scheduler_rules, _sync_validate
from keboola_agent_cli.services._component_schema import validate_body_against_schema
from keboola_agent_cli.services._sync_risk import RISK_DESTRUCTIVE, RISK_WRITE
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_check_service import SyncCheckService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import load_manifest, save_manifest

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


def _ai(
    schema: dict[str, Any] | None = None,
    error: Exception | None = None,
    row_schema: dict[str, Any] | None = None,
) -> MagicMock:
    ai = MagicMock()
    if error is not None:
        ai.get_component_detail.side_effect = error
    else:
        ai.get_component_detail.return_value = {
            "component_id": "x",
            "component_name": "x",
            "component_type": "extractor",
            "configuration_schema": schema or {},
            "configuration_row_schema": row_schema or {},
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

    @pytest.mark.parametrize(
        ("name", "known"),
        [
            ("Europe/Prague", True),
            ("europe/prague", True),  # PHP DateTimeZone ignores case
            ("US/Pacific", True),  # a backward link, missing without tzdata-legacy
            ("Asia/Calcutta", True),
            ("UTC", True),
            ("+01:00", True),
            ("Mars/Olympus", False),
        ],
    )
    def test_timezone_from_the_bundled_list(self, name: str, known: bool) -> None:
        """The bundled tzdata list decides, never the host tz database."""
        with patch("zoneinfo.ZoneInfo", side_effect=AssertionError("host tz database read")):
            assert _scheduler_rules.timezone_known(name) is known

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

    def test_schema_violation_is_a_warning_and_strict_makes_it_an_error(
        self, tmp_path: Path
    ) -> None:
        tree = Tree(tmp_path)
        schema = {"type": "object", "required": ["db", "port"]}

        lenient = tree.checker(_ai(schema)).validate(tree.root, alias="prod")
        strict = tree.checker(_ai(schema)).validate(tree.root, alias="prod", strict=True)

        def extractor(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [e for e in entries if e["component_id"] == EXTRACTOR]

        assert extractor(lenient["errors"]) == []
        assert _codes(extractor(lenient["warnings"])) == ["CONFIG_SCHEMA_INVALID"]
        assert _codes(extractor(strict["errors"])) == ["CONFIG_SCHEMA_INVALID"]
        assert (
            "parameters: 'port' is a required property" in extractor(strict["errors"])[0]["details"]
        )

    def test_empty_enum_is_skipped(self, tmp_path: Path) -> None:
        """A UI dropdown filled by a sync action (``enum: []``) says nothing about the value."""
        tree = Tree(tmp_path)
        schema = {"type": "object", "properties": {"db": {"type": "string", "enum": []}}}

        result = tree.checker(_ai(schema)).validate(tree.root, alias="prod", strict=True)

        assert [e for e in result["errors"] if e["component_id"] == EXTRACTOR] == []
        assert [w for w in result["warnings"] if w["component_id"] == EXTRACTOR] == []

    def test_component_without_a_published_schema_is_a_note_also_with_strict(
        self, tmp_path: Path
    ) -> None:
        tree = Tree(tmp_path)
        missing = KeboolaApiError(
            message="Component not found", status_code=404, error_code="NOT_FOUND"
        )

        result = tree.checker(_ai(error=missing)).validate(tree.root, alias="prod", strict=True)

        assert result["errors"] == []
        notes = {s.get("component_id") for s in result["skipped_checks"]}
        assert {EXTRACTOR, FLOW, SCHEDULER} <= notes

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
            "skipped_deletions": 0,
            "conflicts": 0,
            "remote_changes": 0,
            "changes_what_runs": 0,
            "errors": 0,
        },
    }
    row = next(line for line in plan_markdown(result).splitlines() if f"`{EXTRACTOR}/1`" in line)
    assert expected in row
    assert row.count(" | ") == 2


# ---------------------------------------------------------------------------
# Review round 1 (PR #1070): secrets in schema messages, Scheduler rules, rows,
# transitive impact, coverage notes, Markdown safety, read-only plan
# ---------------------------------------------------------------------------

SECRET_SCHEMA = {
    "type": "object",
    "properties": {
        "#password": {"type": "string", "minLength": 64},
        "#token": {"type": "string", "enum": ["only-this"]},
        "auth": {
            "oneOf": [
                {"type": "object", "required": ["kind"]},
                {"type": "string"},
            ]
        },
    },
}


def _leaky_extractor(data: dict[str, Any]) -> None:
    data["parameters"].update(
        {
            "#password": SECRET_VALUE,
            "#token": SECRET_VALUE + "-tok",
            "auth": {"#key": SECRET_VALUE + "-nested"},
        }
    )


class TestSchemaMessagesNeverQuoteValues:
    def test_validator_messages_name_constraints_only(self) -> None:
        body = {
            "parameters": {
                "#password": SECRET_VALUE,
                "#token": SECRET_VALUE + "-tok",
                "auth": {"#key": SECRET_VALUE + "-nested"},
            }
        }

        check = validate_body_against_schema(EXTRACTOR, SECRET_SCHEMA, body)

        assert check.status == "failed"
        text = " ".join(check.errors)
        assert "minLength" in text and "enum" in text and "oneOf" in text
        assert SECRET_VALUE not in text

    def test_required_message_is_unchanged(self) -> None:
        check = validate_body_against_schema(
            EXTRACTOR, {"type": "object", "required": ["table"]}, {"parameters": {}}
        )
        assert check.errors == ["parameters: 'table' is a required property"]

    def test_validate_never_prints_a_secret_that_breaks_its_schema(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", _leaky_extractor)

        human = tree.invoke(
            ["sync", "validate", "-d", str(tree.root), "--strict"], ai=_ai(SECRET_SCHEMA)
        )
        as_json = tree.invoke(
            ["--json", "sync", "validate", "-d", str(tree.root), "--strict"], ai=_ai(SECRET_SCHEMA)
        )

        assert human.exit_code == 1 and as_json.exit_code == 1
        payload = json.loads(as_json.stdout)
        assert "CONFIG_SCHEMA_INVALID" in _codes(payload["data"]["errors"])
        for output in (human.stdout, human.stderr, as_json.stdout, as_json.stderr):
            assert SECRET_VALUE not in output


class TestSchedulerRules:
    @pytest.mark.parametrize(
        ("cron", "ok"),
        [
            ("0 6 * * *", True),
            ("@daily", True),
            ("0 12 ? * MON", True),
            ("*/15 * * * *", True),
            ("0 0 6 * * *", False),  # six fields: the Scheduler library refuses them
            ("0 6 * *", False),
            ("@every_minute", False),
            ("61 * * * *", False),
        ],
    )
    def test_cron_like_the_scheduler(self, cron: str, ok: bool) -> None:
        assert (_scheduler_rules.cron_problem(cron) == "") is ok

    def test_missing_timezone_mode_and_unknown_keys(self) -> None:
        problems = _scheduler_rules.schedule_problems(
            {
                "schedule": {"cronTab": "0 6 * * *", "state": "paused", "extra": 1},
                "target": {"componentId": FLOW, "configurationId": "1"},
            }
        )
        text = " ".join(problems)
        assert "schedule.timezone is required" in text
        assert "target.mode is required" in text
        assert "schedule.state 'paused'" in text
        assert "extra" in text

    def test_a_pulled_schedule_passes(self) -> None:
        assert _scheduler_rules.schedule_problems(_schedule_body()) == []


class TestRowSchema:
    @staticmethod
    def _with_row() -> list[dict[str, Any]]:
        components = _components()
        components[0]["configurations"][0]["rows"] = [
            {
                "id": "row-1",
                "name": "Orders",
                "description": "",
                "configuration": {"parameters": {"table": "orders"}},
                "isDisabled": False,
            }
        ]
        return components

    def test_row_against_the_row_schema(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path, self._with_row())
        row_schema = {"type": "object", "required": ["table", "incremental"]}

        result = tree.checker(_ai({"type": "object"}, row_schema=row_schema)).validate(
            tree.root, alias="prod", strict=True
        )

        (error,) = [e for e in result["errors"] if e["check"] == "row_schema"]
        assert error["code"] == "CONFIG_SCHEMA_INVALID"
        assert "parameters: 'incremental' is a required property" in error["details"]

    def test_rows_without_a_row_schema_are_noted(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path, self._with_row())

        result = tree.checker(_ai({"type": "object"})).validate(tree.root, alias="prod")

        assert result["errors"] == []
        notes = [s for s in result["skipped_checks"] if s["check"] == "row_schema"]
        assert [n["component_id"] for n in notes] == [EXTRACTOR]


class TestCoverageAndPaths:
    def test_unknown_component_is_noted(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        loose = tree.root / "main" / "extractor" / "somewhere" / "loose"
        loose.mkdir(parents=True)
        (loose / CONFIG_FILENAME).write_text(
            yaml.safe_dump({"name": "Loose", "parameters": {}}), encoding="utf-8"
        )

        result = tree.checker().validate(tree.root, offline=True)

        notes = [s for s in result["skipped_checks"] if s.get("path", "").endswith("loose")]
        assert notes and "unknown" in notes[0]["reason"]

    def test_secret_paths_read_as_written(self) -> None:
        data = {
            "parameters": {"#a.b": "plain", "list": [{"name": "#x", "value": "plain"}]},
            "values": [{"name": "#y", "value": "KBC::ProjectSecure::z"}],
        }
        assert _sync_validate.plaintext_secret_keys(data) == [
            "parameters.#a.b",
            "parameters.list[0].#x",
        ]


class TestImpactAndMarkdown:
    def test_impact_is_transitive_over_flows_that_run_flows(self, tmp_path: Path) -> None:
        components = _components()
        parent = {
            "id": "flow-2",
            "name": "Parent",
            "description": "",
            "configuration": {
                "phases": [{"id": "p1", "name": "P", "next": []}],
                "tasks": [
                    {
                        "id": "t1",
                        "name": "Run Daily",
                        "phase": "p1",
                        "enabled": True,
                        "task": {"type": "job", "componentId": FLOW, "configId": "flow-1"},
                    }
                ],
            },
            "rows": [],
        }
        components[1]["configurations"].append(parent)
        components[2]["configurations"][0]["configuration"] = _schedule_body(target="flow-2")
        tree = Tree(tmp_path, components)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        impact = tree.checker().plan("prod", tree.root)["impact"]

        assert impact["scope"] == "local_tree"
        assert {f["config_id"] for f in impact["flows"]} == {"flow-1", "flow-2"}
        (schedule,) = impact["schedules"]
        assert schedule["target"] == f"{FLOW}/flow-2"

    def test_markdown_cannot_mention_or_hide(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "cfg-1",
            lambda d: d.update({"name": "@keboola/everyone <!-- kbagent-sync-plan -->"}),
        )

        result = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])

        body = result.stdout
        assert "@keboola" not in body
        assert body.count("<!--") == 1  # only the marker line

    def test_markdown_stdout_holds_only_the_document(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        result = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])

        assert result.exit_code == 0
        assert result.stdout.splitlines()[0] == PLAN_MARKER
        assert "Success:" not in result.stdout
        assert "Success:" in result.stderr

    def test_markdown_with_an_error_exits_1_and_keeps_stdout_clean(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("[broken", encoding="utf-8")

        result = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])

        assert result.exit_code == 1
        assert "#### Errors" in result.stdout
        assert "Failed:" not in result.stdout and "Failed:" in result.stderr

    def test_json_wins_over_markdown(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        result = tree.invoke(
            ["--json", "sync", "plan", "-d", str(tree.root), "--format", "markdown"]
        )

        assert json.loads(result.stdout)["status"] == "ok"


READ_METHODS = frozenset(
    {
        "__enter__",
        "__exit__",
        "list_components_with_configs",
        "list_dev_branches",
        "verify_token",
        "list_component_configs",
    }
)


def test_plan_makes_no_write_and_no_encrypt_call(tmp_path: Path) -> None:
    """A plan with a create, an update with a plaintext secret and a delete calls reads only.

    `sync push` encrypts every '#' value before its first write; plan must not,
    and must send no create / update / delete either.
    """
    tree = Tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"#api_key": SECRET_VALUE}))
    new_dir = tree.root / "main" / "extractor" / EXTRACTOR / "brand-new"
    new_dir.mkdir(parents=True)
    (new_dir / CONFIG_FILENAME).write_text(
        yaml.safe_dump(
            {
                "name": "New",
                "parameters": {"#pw": SECRET_VALUE},
                "_keboola": {"component_id": EXTRACTOR},
            }
        ),
        encoding="utf-8",
    )
    tree.config_file("sch-1").unlink()
    ai = _ai({"type": "object"})

    result = tree.checker(ai).plan("prod", tree.root)

    assert {c["action"] for c in result["changes"]} == {"create", "update"}
    assert result["skipped_deletions"]
    called = {name.split(".")[0] for name, _args, _kwargs in tree.client.mock_calls if name}
    assert called <= READ_METHODS, called - READ_METHODS
    tree.client.encrypt_values.assert_not_called()
    ai.assert_not_called()


# ---------------------------------------------------------------------------
# Review round 2 (Devin on PR #1070)
# ---------------------------------------------------------------------------


class TestDevinFindings:
    def test_offline_keeps_the_resolved_project(self, tmp_path: Path) -> None:
        """--offline still resolves the project (local), so its branch picks the tree."""
        tree = Tree(tmp_path)

        result = tree.invoke(["--json", "sync", "validate", "-d", str(tree.root), "--offline"])

        payload = json.loads(result.stdout)
        assert [t["project_alias"] for t in payload["targets"]] == ["prod"]
        assert {s["reason"] for s in payload["data"]["skipped_checks"]} == {"--offline"}
        assert tree.client.method_calls == []

    def test_no_project_follows_the_git_branch_mapping(self, tmp_path: Path) -> None:
        from keboola_agent_cli.services import sync_check_service as module

        tree = Tree(tmp_path)
        manifest = load_manifest(tree.root)
        manifest.git_branching.enabled = True
        mapping = MagicMock()
        mapping.get.return_value = MagicMock(keboola_id=777)
        with (
            patch.object(module, "get_current_branch", return_value="feature-x"),
            patch.object(module, "load_branch_mapping", return_value=mapping),
        ):
            choice = tree.checker()._branch_id(None, manifest, tree.root, None)

        assert choice.branch_id == 777
        assert choice.chosen_by == "git branch 'feature-x' mapping"
        mapping.get.assert_called_once_with("feature-x")

    def test_blank_configuration_extra_is_one_invalid_item(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("flow-1", lambda d: d.update({"_configuration_extra": None}))
        tree.edit("cfg-1", lambda d: d["parameters"].update({"#api_key": SECRET_VALUE}))

        result = tree.checker().validate(tree.root, offline=True)

        by_code = {e["code"]: e for e in result["errors"]}
        assert by_code["SYNC_LOCAL_FILE_INVALID"]["config_id"] == "flow-1"
        assert "_configuration_extra" in by_code["SYNC_LOCAL_FILE_INVALID"]["message"]
        assert "SYNC_PLAINTEXT_SECRET" in by_code  # the other configs were still checked

    def test_invalid_file_in_a_rows_named_config_dir_fails_the_run(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        rows_dir = tree.root / "main" / "extractor" / EXTRACTOR / "rows"
        rows_dir.mkdir(parents=True)
        (rows_dir / CONFIG_FILENAME).write_text("[broken", encoding="utf-8")

        result = tree.invoke(["--json", "sync", "validate", "-d", str(tree.root), "--offline"])

        assert result.exit_code == 1
        summary = json.loads(result.stdout)["data"]["summary"]
        assert summary["failed"] == 1

    def test_moved_flow_keeps_its_schedule_valid(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        flow_dir = tree.config_file("flow-1").parent
        flow_dir.rename(flow_dir.parent / "daily-moved")

        result = tree.checker().validate(tree.root, offline=True)

        assert "INVALID_SCHEDULE" not in _codes(result["errors"])

    def test_refused_create_is_not_planned(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        app_dir = tree.root / "main" / "other" / "keboola.data-apps" / "new-app"
        app_dir.mkdir(parents=True)
        (app_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump(
                {
                    "name": "New app",
                    "parameters": {},
                    "_keboola": {"component_id": "keboola.data-apps", "data_app_type": "bogus"},
                }
            ),
            encoding="utf-8",
        )

        row_dir = app_dir / "rows" / "r1"
        row_dir.mkdir(parents=True)
        (row_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump({"name": "Row", "parameters": {}}), encoding="utf-8"
        )

        result = tree.checker().plan("prod", tree.root)

        assert result["changes"] == []
        refused = {(c["path"], bool(c.get("is_row"))) for c in result["refused_creates"]}
        assert refused == {("other/keboola.data-apps/new-app", False), ("rows/r1", True)}
        assert {e["error_code"] for e in result["errors"]} == {"VALIDATION_ERROR"}
        assert result["summary"]["refused_creates"] == 2

    def test_impact_sees_a_new_config_by_its_placeholder(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        new_dir = tree.root / "main" / "extractor" / EXTRACTOR / "fresh"
        new_dir.mkdir(parents=True)
        (new_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump(
                {
                    "name": "Fresh",
                    "parameters": {"db": "y"},
                    "_keboola": {"component_id": EXTRACTOR, "config_id": "ph-1"},
                }
            ),
            encoding="utf-8",
        )

        def point_task(d: dict[str, Any]) -> None:
            d["_configuration_extra"]["tasks"][0]["task"]["configId"] = "ph-1"

        tree.edit("flow-1", point_task)

        result = tree.checker().plan("prod", tree.root)

        create = next(c for c in result["changes"] if c["action"] == "create")
        assert create["placeholder_id"] == "ph-1"
        (flow,) = result["impact"]["flows"]
        assert f"{EXTRACTOR}/ph-1" in flow["runs_changed"]

    def test_malformed_schema_is_unavailable_and_strict_fails(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        broken = {"type": "no-such-type"}

        lenient = tree.checker(_ai(broken)).validate(tree.root, alias="prod")
        strict = tree.checker(_ai(broken)).validate(tree.root, alias="prod", strict=True)

        assert "SCHEMA_UNAVAILABLE" in _codes(lenient["warnings"])
        assert "SCHEMA_UNAVAILABLE" in _codes(strict["errors"])

    def test_empty_flow_schema_is_unavailable_under_strict(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)

        result = tree.checker(_ai({})).validate(tree.root, alias="prod", strict=True)

        flow_errors = [e for e in result["errors"] if e["component_id"] == FLOW]
        assert _codes(flow_errors) == ["SCHEMA_UNAVAILABLE"]

    def test_markdown_names_cannot_add_links_or_images(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "cfg-1",
            lambda d: d.update({"name": "[click](https://evil.example) ![x](https://img) **b**"}),
        )

        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        assert "[click](" not in body and "![x](" not in body and "**b**" not in body


# ---------------------------------------------------------------------------
# Live-test review (soustruh) on PR #1070
# ---------------------------------------------------------------------------


class TestLiveReview:
    def test_no_project_says_what_did_not_run(self, tmp_path: Path) -> None:
        """No project: the missing target is a note, the result warns, the headline says so."""
        tree = Tree(tmp_path)
        tree.edit(
            "sch-1",
            lambda d: d["_configuration_extra"]["target"].update({"configurationId": "gone"}),
        )
        tree.store.remove_project("prod")

        human = tree.invoke(["sync", "validate", "-d", str(tree.root)])
        as_json = tree.invoke(["--json", "sync", "validate", "-d", str(tree.root)])

        data = json.loads(as_json.stdout)["data"]
        notes = [s for s in data["skipped_checks"] if s.get("target") == f"{FLOW}/gone"]
        assert notes and notes[0]["path"].endswith("nightly")
        assert "CHECKS_SKIPPED" in _codes(data["warnings"])
        assert data["tree"]["chosen_by"] == "the default tree, no project"
        assert "check(s) not run" in human.stdout
        assert "Checked tree: main/" in human.stderr

    def test_offline_notes_the_unchecked_target_without_the_no_project_warning(
        self, tmp_path: Path
    ) -> None:
        tree = Tree(tmp_path)
        tree.edit(
            "sch-1",
            lambda d: d["_configuration_extra"]["target"].update({"configurationId": "gone"}),
        )

        result = tree.checker().validate(tree.root, alias="prod", offline=True)

        assert any(s.get("target") == f"{FLOW}/gone" for s in result["skipped_checks"])
        assert "CHECKS_SKIPPED" not in _codes(result["warnings"])

    def test_untyped_flow_task_counts_in_the_impact(self, tmp_path: Path) -> None:
        components = _components()
        task = components[1]["configurations"][0]["configuration"]["tasks"][0]["task"]
        del task["type"]  # the UI saves job tasks without a type
        tree = Tree(tmp_path, components)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        impact = tree.checker().plan("prod", tree.root)["impact"]

        assert [f["config_id"] for f in impact["flows"]] == ["flow-1"]
        assert [s["config_id"] for s in impact["schedules"]] == ["sch-1"]

    def test_non_job_flow_task_runs_nothing(self) -> None:
        from keboola_agent_cli.services._sync_risk import flow_task_target

        notify = {"task": {"type": "notification", "componentId": EXTRACTOR, "configId": "1"}}
        assert flow_task_target(notify) is None
        assert flow_task_target({"task": {"componentId": EXTRACTOR, "configId": 7}}) == (
            EXTRACTOR,
            "7",
        )

    def test_new_schedule_is_named_by_its_path(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        new_dir = tree.root / "main" / "other" / SCHEDULER / "new-schedule"
        new_dir.mkdir(parents=True)
        (new_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump(
                {
                    "name": "New schedule",
                    "_configuration_extra": _schedule_body(),
                    "_keboola": {"component_id": SCHEDULER},
                }
            ),
            encoding="utf-8",
        )
        tree.edit("flow-1", lambda d: d["_configuration_extra"]["tasks"][0].update({"name": "X"}))

        result = tree.invoke(["sync", "plan", "-d", str(tree.root)])

        assert f"({SCHEDULER}/other/{SCHEDULER}/new-schedule)" in result.stdout
        assert f"({SCHEDULER}/)" not in result.stdout

    def test_remote_only_configs_are_listed(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.components[0]["configurations"].append(
            {
                "id": "cfg-remote",
                "name": "Made in the UI",
                "description": "",
                "configuration": {"parameters": {"db": "z"}},
                "rows": [],
            }
        )

        result = tree.checker().plan("prod", tree.root)
        markdown = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])

        assert [c["config_id"] for c in result["remote_only"]] == ["cfg-remote"]
        assert result["summary"]["remote_only"] == 1
        assert "New in Keboola, not in the tree" in markdown.stdout

    def test_markdown_code_spans_are_not_escaped_twice(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update({"db": "changed"}))

        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        row = next(line for line in body.splitlines() if line.startswith(f"| `{EXTRACTOR}"))
        assert "\\`" not in row

    def test_headline_counts_items_not_changes(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text("[broken", encoding="utf-8")

        result = tree.invoke(["sync", "plan", "-d", str(tree.root)])

        assert "Failed: 1 of 1 items." in result.stdout

    def test_a_broken_schema_logs_no_warning_traceback(self) -> None:
        from keboola_agent_cli.services import _component_schema

        with patch.object(_component_schema.logger, "warning") as warning:
            check = validate_body_against_schema(
                EXTRACTOR, {"type": "no-such-type"}, {"parameters": {}}
            )

        assert check.status == "skipped"
        warning.assert_not_called()


# ---------------------------------------------------------------------------
# Live GitHub E2E (padak/kbagent-code-first-e2e PR #2): the plan comment
# ---------------------------------------------------------------------------


class TestPlanCommentReadsWell:
    def test_config_column_is_component_and_id_plus_name(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d.update({"name": "Orders (Daily)"}))

        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        assert f"| `{EXTRACTOR}/cfg-1` Orders (Daily) | update |" in body

    def test_new_config_is_named_by_its_path(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        new_dir = tree.root / "main" / "extractor" / EXTRACTOR / "fresh"
        new_dir.mkdir(parents=True)
        (new_dir / CONFIG_FILENAME).write_text(
            yaml.safe_dump(
                {
                    "name": "Fresh",
                    "parameters": {"db": "y"},
                    "_keboola": {"component_id": EXTRACTOR},
                }
            ),
            encoding="utf-8",
        )

        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        assert f"| `{EXTRACTOR}/extractor/{EXTRACTOR}/fresh` Fresh | create |" in body

    def test_summary_says_how_many_change_what_runs(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("flow-1", lambda d: d["_configuration_extra"]["tasks"][0].update({"name": "X"}))

        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        assert "1 change(s) planned: 0 create, 1 update (1 of them changes what runs)." in body


# ---------------------------------------------------------------------------
# Real-user finding (padak/kbagent-code-first-e2e PR #12): a second schedule
# ---------------------------------------------------------------------------

EXISTING_SCHEDULE = {
    "id": "sch-prod",
    "name": "Nightly in production",
    "configuration": _schedule_body(target="flow-1"),
}


def _new_schedule_dir(tree: Tree, config_id: str = "") -> None:
    new_dir = tree.root / "main" / "other" / SCHEDULER / "second"
    new_dir.mkdir(parents=True)
    keboola = {"component_id": SCHEDULER, **({"config_id": config_id} if config_id else {})}
    (new_dir / CONFIG_FILENAME).write_text(
        yaml.safe_dump(
            {
                "name": "Second",
                "_configuration_extra": _schedule_body(target="flow-1"),
                "_keboola": keboola,
            }
        ),
        encoding="utf-8",
    )


class TestSecondSchedule:
    def test_plan_warns_about_a_second_schedule(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _new_schedule_dir(tree)
        tree.client.list_component_configs.return_value = [EXISTING_SCHEDULE]

        result = tree.checker().plan("prod", tree.root)
        body = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"]).stdout

        (warning,) = [w for w in result["warnings"] if w["code"] == "DUPLICATE_SCHEDULE"]
        assert warning["existing_schedule_ids"] == ["sch-prod"]
        assert warning["target"] == f"{FLOW}/flow-1"
        assert "creates a second schedule for keboola.flow/flow-1" in body
        tree.client.list_component_configs.assert_any_call(SCHEDULER, branch_id=12345)

    def test_validate_warns_and_strict_fails(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _new_schedule_dir(tree)
        tree.client.list_component_configs.return_value = [EXISTING_SCHEDULE]

        lenient = tree.checker().validate(tree.root, alias="prod")
        strict = tree.checker().validate(tree.root, alias="prod", strict=True)

        assert "DUPLICATE_SCHEDULE" in _codes(lenient["warnings"])
        assert "DUPLICATE_SCHEDULE" not in _codes(lenient["errors"])
        assert "DUPLICATE_SCHEDULE" in _codes(strict["errors"])

    def test_the_schedule_itself_is_not_a_second_one(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _new_schedule_dir(tree, config_id="sch-prod")  # an adopted file of the same schedule
        tree.client.list_component_configs.return_value = [EXISTING_SCHEDULE]

        result = tree.checker().validate(tree.root, alias="prod")

        assert "DUPLICATE_SCHEDULE" not in _codes(result["warnings"])

    def test_a_failed_listing_is_reported_not_silent(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _new_schedule_dir(tree)
        tree.client.list_component_configs.side_effect = KeboolaApiError(
            message="boom", status_code=500, error_code="API_ERROR"
        )

        result = tree.checker().plan("prod", tree.root)

        assert any("not checked" in w["message"] for w in result["warnings"])

    def test_offline_lists_the_check_as_not_run(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        _new_schedule_dir(tree)

        result = tree.checker().validate(tree.root, offline=True)

        assert "duplicate_schedule" in {s["check"] for s in result["skipped_checks"]}
        assert tree.client.method_calls == []


class TestPlanNeverCarriesASecretValue:
    """No path of `sync plan` output that reaches a PR comment or body carries a `#` value.

    The renderers print config labels, names, key paths and messages that never
    quote a value; the Markdown is also masked against the tree's plaintext
    values. Each case checks the RAW renderer (the proof) and the CLI output.
    """

    def test_plaintext_secret_in_a_changed_config(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", _leaky_extractor)
        result = tree.checker().plan("prod", tree.root)
        assert SECRET_VALUE not in plan_markdown(result)
        cli = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])
        assert SECRET_VALUE not in cli.stdout + cli.stderr

    @pytest.mark.parametrize(
        "broken",
        [
            f"parameters:\n  '#password': {SECRET_VALUE}\n  bad: [\n",
            f"parameters:\n  '#password': '{SECRET_VALUE}\n",
            f"parameters:\n\t'#password': {SECRET_VALUE}\n",
            f"parameters: {{'#password': {SECRET_VALUE}\n",
        ],
    )
    def test_invalid_yaml_holding_a_secret(self, tmp_path: Path, broken: str) -> None:
        tree = Tree(tmp_path)
        tree.config_file("cfg-1").write_text(broken, encoding="utf-8")
        result = tree.checker().plan("prod", tree.root)
        assert result["errors"]  # the file is reported ...
        assert SECRET_VALUE not in plan_markdown(result)  # ... without its content
        cli = tree.invoke(["sync", "plan", "-d", str(tree.root), "--format", "markdown"])
        assert SECRET_VALUE not in cli.stdout + cli.stderr
        validate = tree.invoke(["sync", "validate", "-d", str(tree.root)])
        assert SECRET_VALUE not in validate.stdout + validate.stderr

    def test_markdown_is_masked_even_if_a_message_carried_one(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        tree.edit("cfg-1", _leaky_extractor)
        checker = tree.checker()
        real_plan = checker.plan

        def leaky_plan(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = real_plan(*args, **kwargs)
            result["warnings"].append({"message": f"echo {SECRET_VALUE}"})
            return result

        checker.plan = leaky_plan  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
        with (
            patch("keboola_agent_cli.cli.ConfigStore") as store_cls,
            patch("keboola_agent_cli.cli.ProjectService") as project_cls,
            patch("keboola_agent_cli.cli.SyncCheckService") as check_cls,
        ):
            store_cls.return_value = tree.store
            project_cls.return_value = ProjectService(config_store=tree.store)
            check_cls.return_value = checker
            cli = runner.invoke(app, ["sync", "plan", "-d", str(tree.root), "--format", "markdown"])
        assert "echo ***" in cli.stdout
        assert SECRET_VALUE not in cli.stdout


_OWNERS_YML = (
    "version: 1\n"
    "rules:\n"
    "  - path: extractor\n"
    "    team: ingest\n"
    "  - component: keboola.flow\n"
    "    team: platform\n"
)


class TestPlanOwnership:
    """W25 review (#1077): rows are owned like their configuration; held-back deletes count."""

    def test_held_back_delete_reports_cross_team_impact(self, tmp_path: Path) -> None:
        tree = Tree(tmp_path)
        (tree.root / "OWNERS.yml").write_text(_OWNERS_YML, encoding="utf-8")
        cfg_dir = tree.config_file("cfg-1").parent
        for path in sorted(cfg_dir.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        cfg_dir.rmdir()

        result = tree.checker().plan("prod", tree.root)

        (held,) = result["skipped_deletions"]
        assert held["owner"]["team"] == "ingest"
        assert [(c["flow_team"], c["config_team"]) for c in result["ownership"]["cross_team"]] == [
            ("platform", "ingest")
        ]

    def test_row_change_is_owned_by_its_configuration(self, tmp_path: Path) -> None:
        components = _components()
        components[0]["configurations"][0]["rows"] = [
            {
                "id": "row-1",
                "name": "Users",
                "description": "",
                "configuration": {"parameters": {"table": "users"}},
            }
        ]
        tree = Tree(tmp_path, components)
        (tree.root / "OWNERS.yml").write_text(_OWNERS_YML, encoding="utf-8")
        row_file = next(tree.config_file("cfg-1").parent.glob("rows/*/_config.yml"))
        data = yaml.safe_load(row_file.read_text(encoding="utf-8"))
        data["parameters"]["table"] = "customers"
        row_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

        result = tree.checker().plan("prod", tree.root)

        (change,) = result["changes"]
        assert change.get("is_row") is True
        assert change["owner"]["team"] == "ingest"
        assert [c["config_team"] for c in result["ownership"]["cross_team"]] == ["ingest"]


def test_parsed_configs_have_no_stale_reads_or_shared_mutations(tmp_path: Path) -> None:
    from keboola_agent_cli.services._sync_local_files import load_config_yaml, reuse_parsed_configs

    config = tmp_path / "_config.yml"
    config.write_text("params: [a]")
    with patch("yaml.safe_load", wraps=yaml.safe_load) as parse:
        with reuse_parsed_configs():
            original = load_config_yaml(config).data
            assert original is not None
            original["params"].append("local")
            assert load_config_yaml(config).data == {"params": ["a"]}
            assert parse.call_count == 1
            config.write_text("params: [b]")
            assert load_config_yaml(config).data == {"params": ["b"]}
        assert load_config_yaml(config).data == {"params": ["b"]}
        assert parse.call_count == 3


@pytest.mark.parametrize(
    "key,value",
    [
        ("password", "synthetic-example"),
        ("text", "901-55555-" + "SyntheticTestOnly" * 2),
        ("note", "-----BEGIN RSA PRIVATE KEY-----"),
        ("url", "postgresql://dev:synthetic@db/data"),
        ("env", [{"name": "CLIENT_SECRET", "value": "synthetic"}]),
        ("python", "password = 'synthetic-example'"),
    ],
)
def test_credential_guard_validate(tmp_path: Path, key: str, value: Any) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({key: value}))
    result = tree.checker().validate(tree.root, offline=True)
    assert result["errors"] and result["errors"][0]["code"] == "SYNC_PLAINTEXT_SECRET"
    assert key in str(result["errors"][0]["secret_keys"])
    assert str(value) not in json.dumps(result)


def test_credential_guard_push(tmp_path: Path) -> None:
    from keboola_agent_cli.errors import ErrorCode, KeboolaApiError

    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"apiToken": "synthetic-example"}))
    with pytest.raises(KeboolaApiError) as err:
        tree.sync.push("prod", tree.root, force=True, allow_plaintext_fallback=True)
    assert err.value.error_code == ErrorCode.SYNC_PLAINTEXT_SECRET
    assert "synthetic-example" not in str(err.value.details) + err.value.message
    tree.client.update_config.assert_not_called()


def test_credential_guard_allow(tmp_path: Path) -> None:
    import hashlib

    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"password": "synthetic-example"}))
    path = tree.config_file("cfg-1")
    allow = tree.root / ".keboola" / "credential-allow.json"
    allow.write_text(
        json.dumps(
            [
                {
                    "file": path.relative_to(tree.root).as_posix(),
                    "key": "/parameters/password",
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "reason": "public demo fixture",
                }
            ]
        )
    )
    assert not tree.checker().validate(tree.root, offline=True)["errors"]
    tree.edit("cfg-1", lambda d: d["parameters"].update({"password": "new synthetic"}))
    assert tree.checker().validate(tree.root, offline=True)["errors"]


def test_credential_guard_duplicate_yaml_keys(tmp_path: Path) -> None:
    tree = _pr_tree(tmp_path)
    path = tree.config_file("cfg-1")
    path.write_text(path.read_text() + "\nparameters:\n  password: synthetic\n  password: ''\n")
    result = tree.checker().validate(tree.root, offline=True)
    assert result["errors"] and "synthetic" not in str(result)


def test_credential_guard_uri_and_inline_key(tmp_path: Path) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit(
        "cfg-1", lambda d: d["parameters"].update({"key": "KBC::fake\n-----BEGIN PRIVATE KEY-----"})
    )
    assert tree.checker().validate(tree.root, offline=True)["errors"]


@pytest.mark.parametrize(
    "snippet", ["SELECT * FROM a JOIN b ON a.token = b.token;", "token = os.getenv('API_TOKEN');"]
)
def test_credential_guard_nonliteral(tmp_path: Path, snippet: str) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"sql": snippet}))
    assert not tree.checker().validate(tree.root, offline=True)["errors"]


def test_credential_guard_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _pr_tree(tmp_path)
    target = tree.config_file("cfg-1")
    original = Path.read_bytes

    def unavailable(path: Path) -> bytes:
        if path == target:
            raise OSError("private-error-detail")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", unavailable)
    result = tree.checker().validate(tree.root, offline=True)
    assert result["errors"] and "private-error-detail" not in str(result)


def test_credential_guard_snapshot_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"other": "changed"}))
    original = tree.sync.diff

    def after_scan(*args: Any, **kwargs: Any) -> Any:
        tree.edit("cfg-1", lambda d: d["parameters"].update({"password": "synthetic"}))
        return original(*args, **kwargs)

    monkeypatch.setattr(tree.sync, "diff", after_scan)
    from keboola_agent_cli.errors import ErrorCode, KeboolaApiError

    try:
        result = tree.sync.push("prod", tree.root, force=True)
        assert any(e.get("code") == "SYNC_PLAINTEXT_SECRET" for e in result["errors"])
    except KeboolaApiError as err:
        assert err.error_code == ErrorCode.SYNC_PLAINTEXT_SECRET
    tree.client.update_config.assert_not_called()


@pytest.mark.parametrize(
    "snippet",
    ["password = os.getenv('PASSWORD')", "pwd = settings.password", "password = vault.fetch('db')"],
)
def test_credential_guard_password_runtime_lookup(tmp_path: Path, snippet: str) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"script": snippet}))
    assert not tree.checker().validate(tree.root, offline=True)["errors"]


@pytest.mark.parametrize(
    "value",
    [
        "Server=db;User Id=dev;Password=synthetic",
        "host=db user=dev password=synthetic",
        "jdbc:mysql://db/data?user=name&password=synthetic",
    ],
)
def test_credential_guard_connection_properties(tmp_path: Path, value: str) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update({"dsn": value}))
    result = tree.checker().validate(tree.root, offline=True)
    assert result["errors"] and "synthetic" not in str(result)


def _pr_tree(tmp_path: Path, components: list[dict[str, Any]] | None = None) -> Tree:
    tree = Tree(tmp_path, components)
    manifest = load_manifest(tree.root)
    manifest.pr_mode = True
    save_manifest(tree.root, manifest)
    tree.client.list_default_branch_metadata_once.return_value = []
    return tree


@pytest.mark.parametrize("operation", ["validate", "push"])
@pytest.mark.parametrize("mode", ["ordinary", "unrelated", "edited"])
def test_credential_guard_scope(
    tmp_path: Path, operation: str, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from keboola_agent_cli.errors import KeboolaApiError

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    components = _components()
    field = {"apiToken": "synthetic-example"}
    if mode == "ordinary":
        tree = Tree(tmp_path)
        tree.edit("cfg-1", lambda d: d["parameters"].update(field))
    else:
        components[0]["configurations"][0]["configuration"]["parameters"].update(field)
        tree = _pr_tree(tmp_path, components)
        tree.edit(
            "flow-1" if mode == "unrelated" else "cfg-1", lambda d: d.update({"name": "Other"})
        )
    tree.client.update_config.return_value = {
        "id": "flow-1" if mode == "unrelated" else "cfg-1",
        "version": 2,
    }
    if operation == "push":
        if mode == "edited":
            with pytest.raises(KeboolaApiError) as exc:
                tree.sync.push("prod", tree.root, force=True)
            assert exc.value.error_code == "SYNC_PLAINTEXT_SECRET"
            tree.client.update_config.assert_not_called()
            return
        result = tree.sync.push("prod", tree.root, force=True, guard_apply=False)
        tree.client.update_config.assert_called_once()
    else:
        result = tree.checker().validate(tree.root, offline=True, changed_only=True)
        if mode == "edited":
            assert result["errors"][0]["code"] == "SYNC_PLAINTEXT_SECRET"
            return
    assert not result.get("errors")
    assert "/parameters/apiToken" in str(result["warnings"])
    assert "synthetic-example" not in str(result["warnings"])


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_credential_guard_actions_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    from tests.pr_mode_repo import git

    tree = _pr_tree(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    old = tree.config_file("cfg-1").parent / "legacy.py"
    old.write_text("password='synthetic-hidden'")
    git(tmp_path, "add", "-A")
    git(
        tmp_path,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "base",
    )
    sha = git(tmp_path, "rev-parse", "HEAD")
    source = tmp_path / "event.json"
    source.write_text(
        json.dumps(
            {"pull_request": {"base": {"sha": sha}}} if event == "pull_request" else {"before": sha}
        )
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    result = tree.checker().validate(tree.root, offline=True)
    assert not result["errors"]
    assert "legacy.py" in str(result["warnings"])
    old.write_text(old.read_text() + "\npass")
    assert (
        tree.checker().validate(tree.root, offline=True)["errors"][0]["code"]
        == "SYNC_PLAINTEXT_SECRET"
    )


def test_credential_guard_production_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.pr_mode_repo import git

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    components = _components()
    components[0]["configurations"][0]["configuration"]["parameters"]["password"] = "synthetic"
    tree = Tree(tmp_path, components)
    root = tmp_path / "git"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "init.defaultBranch", "main")
    tree.root = root
    tree.sync.init_sync(alias="prod", project_root=root, git_branching=True, pr_mode=True)
    tree.sync.pull(alias="prod", project_root=root)
    m = load_manifest(root)
    assert m.branches[0].id == 12345 and m.configurations[0].branch_id == 0
    tree.edit("flow-1", lambda d: d.update({"name": "Unrelated"}))
    result = tree.checker().validate(root, offline=True)
    assert not result["errors"]
    assert "/parameters/password" in str(result["warnings"])


def test_credential_guard_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import PureWindowsPath

    from keboola_agent_cli.services import _sync_credentials as c

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    tree = _pr_tree(tmp_path)
    m = load_manifest(tree.root)
    target = tree.config_file("cfg-1")
    monkeypatch.setattr(c, "Path", PureWindowsPath)
    assert c.baseline_for(tree.root, m).matches(
        target.relative_to(tree.root).as_posix(), target.read_bytes()
    )


@pytest.mark.parametrize("prefix", ["kbc_at_", "kbc_rt_"])
def test_credential_guard_session(tmp_path: Path, prefix: str) -> None:
    tree = _pr_tree(tmp_path)
    (tree.config_file("cfg-1").parent / "script.py").write_text(
        "data='" + prefix + "synthetic" * 4 + "'"
    )
    errors = tree.checker().validate(tree.root, offline=True)["errors"]
    assert errors and errors[0]["secret_keys"] == ["/code"]
    assert "synthetic" not in str(errors)


def test_credential_guard_named_object(tmp_path: Path) -> None:
    tree = _pr_tree(tmp_path)
    tree.edit(
        "cfg-1", lambda d: d.update({"parameters": {"name": "#password", "value": "synthetic"}})
    )
    errors = tree.checker().validate(tree.root, offline=True)["errors"]
    assert errors and errors[0]["secret_keys"] == ["/parameters/value"]


@pytest.mark.parametrize(
    "event", [None, {}, {"pull_request": {"base": {"sha": "bad"}}}, {"before": "bad"}]
)
def test_credential_guard_actions_missing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any] | None
) -> None:
    components = _components()
    components[0]["configurations"][0]["configuration"]["parameters"]["password"] = "synthetic"
    tree = _pr_tree(tmp_path, components)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    if event is not None:
        source = tmp_path / "event.json"
        source.write_text(json.dumps(event))
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    errors = tree.checker().validate(tree.root, offline=True)["errors"]
    assert errors and errors[0]["code"] == "SYNC_PLAINTEXT_SECRET"


def test_credential_guard_item_warnings(tmp_path: Path) -> None:
    tree = Tree(tmp_path, TestRowSchema._with_row())
    cfg = next(c for c in load_manifest(tree.root).configurations if c.id == "cfg-1")
    folder = tree.config_file("cfg-1").parent
    tree.edit("cfg-1", lambda d: d["parameters"].update(password="synthetic"))
    (folder / "_description.md").write_text("password='synthetic'")
    row = folder / cfg.rows[0].path / CONFIG_FILENAME
    data = yaml.safe_load(row.read_text())
    data["parameters"]["password"] = "synthetic"
    row.write_text(yaml.safe_dump(data))
    result = tree.checker().validate(tree.root, offline=True)
    item = next(i for i in result["items"] if i["config_id"] == "cfg-1")
    assert item["status"] == "warning" and item["warnings"] >= 3
    assert (
        len(
            {
                w["file"]
                for w in result["warnings"]
                if w.get("check") == "plaintext_secrets" and w["path"] == cfg.path
            }
        )
        == 3
    )


@pytest.mark.parametrize("operation", ["validate", "push"])
@pytest.mark.parametrize("as_json", [False, True])
def test_credential_guard_cli(tmp_path: Path, operation: str, as_json: bool) -> None:
    tree = Tree(tmp_path)
    tree.edit("cfg-1", lambda d: d["parameters"].update(apiToken="synthetic-hidden"))
    tree.client.update_config.return_value = {"id": "cfg-1", "version": 2}
    args = ["sync", operation, "-d", str(tree.root), "-p", "prod"]
    if as_json:
        args.insert(0, "--json")
    with patch("keboola_agent_cli.cli.SyncService", return_value=tree.sync):
        cli = tree.invoke(args)
    assert cli.exit_code == 0, cli.output
    output = str(json.loads(cli.stdout)) if as_json else "".join(cli.output.split())
    assert "/parameters/apiToken" in output and "synthetic-hidden" not in output


@pytest.mark.parametrize("receipt", [True, False])
def test_credential_guard_second_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: bool
) -> None:
    from keboola_agent_cli.errors import KeboolaApiError
    from keboola_agent_cli.sync import apply_receipt
    from tests.pr_mode_repo import git

    tree = _pr_tree(tmp_path)
    git(tree.root, "init", "-q", "-b", "main")

    def commit() -> str:
        git(tree.root, "add", "-f", ".")
        git(
            tree.root,
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "snapshot",
        )
        return git(tree.root, "rev-parse", "HEAD")

    initial = commit()
    if receipt:
        apply_receipt.write_receipt(
            tree.root,
            {
                "status": "ok",
                "source_sha": initial,
                "project_id": load_manifest(tree.root).project.id,
            },
            apply_receipt.receipt_name(apply_receipt.utc_now(), initial),
        )
        initial = commit()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    event = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    for edit in ["cfg-1", "flow-1"]:
        event.write_text(json.dumps({"before": initial}))
        if edit == "cfg-1":
            tree.edit(edit, lambda d: d["parameters"].update(password="synthetic-hidden"))
        else:
            tree.edit(edit, lambda d: d.update(name="Unrelated"))
        initial = commit()
        with pytest.raises(KeboolaApiError) as err:
            tree.sync.push("prod", tree.root, force=True, guard_apply=False)
        assert err.value.error_code == "SYNC_PLAINTEXT_SECRET"
        tree.client.update_config.assert_not_called()


@pytest.mark.parametrize("actions", [True, False])
def test_credential_guard_checkout_crlf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: bool
) -> None:
    from tests.pr_mode_repo import git

    components = _components()
    components[0]["configurations"][0]["configuration"]["parameters"]["password"] = "synthetic"
    tree = _pr_tree(tmp_path, components)
    root = tree.root
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "core.autocrlf", "true")
    path = tree.config_file("cfg-1")
    git(root, "add", "-f", ".")
    git(
        root,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "legacy",
    )
    path.unlink()
    git(root, "checkout", "--", path.relative_to(root).as_posix())
    assert b"\r\n" in path.read_bytes()
    source = tmp_path / "event.json"
    source.write_text(
        json.dumps({"pull_request": {"base": {"sha": git(root, "rev-parse", "HEAD")}}})
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true" if actions else "false")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    result = tree.checker().validate(root, offline=True)
    assert not result["errors"] and "/parameters/password" in str(result["warnings"])
    path.write_bytes(path.read_bytes() + b"# edited\r\n")
    assert tree.checker().validate(root, offline=True)["errors"]


@pytest.mark.parametrize("state", ["ok", "failed", "edited"])
def test_credential_guard_deletion_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from keboola_agent_cli.errors import KeboolaApiError
    from keboola_agent_cli.services._sync_apply_record import record_key
    from tests.pr_mode_repo import git

    tree = _pr_tree(tmp_path)
    root = tree.root
    tree.edit("cfg-1", lambda d: d["parameters"].update(password="synthetic-hidden"))
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-f", ".")
    git(
        root,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "legacy",
    )
    record = {
        "source_sha": git(root, "rev-parse", "HEAD"),
        "project_id": load_manifest(root).project.id,
        "directory": ".",
        "status": "failed" if state == "failed" else "ok",
    }
    tree.client.list_branch_metadata.return_value = [
        {"key": record_key("."), "value": json.dumps(record)}
    ]
    if state == "edited":
        tree.edit("cfg-1", lambda d: d.update(name="Changed"))
    source = tmp_path / "event.json"
    source.write_text(json.dumps({"inputs": {}, "ref": "refs/heads/main"}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    with patch.object(
        tree.sync, "_push", return_value={"status": "no_changes", "errors": []}
    ) as push:

        def run() -> dict[str, Any]:
            return tree.sync.push(
                "prod", root, force=True, change_description="deletions approved by tester"
            )

        if state == "ok":
            assert "/parameters/password" in str(run()["warnings"])
            push.assert_called_once()
        else:
            with pytest.raises(KeboolaApiError):
                run()
            push.assert_not_called()


def test_credential_guard_spacing() -> None:
    from time import process_time

    from keboola_agent_cli.services import _sync_credentials as c

    # Long whitespace after an ordinary connection property must not backtrack.
    data = b"user=example" + b" " * 32000
    started = process_time()
    assert not c.paths_for("example.py", data + b"x", set())
    assert process_time() - started < 0.5
    assert c.paths_for("example.py", data + b"password=synthetic", set()) == ["/code"]
    assert c.paths_for("example.py", b"db;   pwd=synthetic", set()) == ["/code"]


def test_credential_guard_windows_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from keboola_agent_cli.services import _sync_credentials as c
    from tests.pr_mode_repo import git

    tree = _pr_tree(tmp_path)
    root = tree.root
    m = load_manifest(root)
    cfg = next(x for x in m.configurations if x.id == "cfg-1")
    raw = b"password='synthetic'\n"
    cfg.metadata["pull_extra_hashes"] = {
        "transform.py": hashlib.sha256(raw.replace(b"\n", b"\r\n")).hexdigest()
    }
    save_manifest(root, m)
    script = tree.config_file("cfg-1").parent / "transform.py"
    script.write_bytes(raw)
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-f", ".")
    git(
        root,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "pull",
    )
    source = tmp_path / "event.json"
    source.write_text(json.dumps({"before": git(root, "rev-parse", "HEAD")}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    with c.guard_push(root, "main", m) as warnings:
        assert "transform.py" in str(warnings)


@pytest.mark.parametrize(
    "literal",
    [
        "exports/2024-12-01-customer_orders.csv",
        "in.c-2024-01-sales_data_export.orders",
        "reports/2025-01-monthlycustomerorders.csv",
    ],
)
def test_credential_guard_dated(literal: str) -> None:
    from keboola_agent_cli.services import _sync_credentials as c

    assert not c.paths_for("example.py", literal.encode(), set())
    assert c.paths_for("example.py", b"901-55555-" + b"example0" * 5, set()) == ["/code"]


@pytest.mark.parametrize(
    "text",
    [
        "a: &x {k: 1}\nb: *x",
        "a: &x {k: 1}\nb: {<<: *x, k: 2}",
        "description: The API uses Bearer authentication.",
    ],
)
def test_guard_round6_yaml(text: str) -> None:
    from keboola_agent_cli.services import _sync_credentials as c

    assert not c.paths_for("_config.yml", text.encode(), set(), drift=True)
    assert c.paths_for("_config.yml", b"defaults: &x {v: public}\npassword: public\nb: *x", set())


@pytest.mark.parametrize("drift", [False, True])
def test_credential_guard_hidden_merge(tmp_path: Path, drift: bool) -> None:
    from keboola_agent_cli.services import _sync_credentials as c

    raw = b'parameters: {<<: {password: public-fixture}, password: "{{ vault.SECRET }}"}'
    paths = c.paths_for("_config.yml", raw, set(), drift=drift)
    assert any("password" in path for path in paths)
    assert "public-fixture" not in str(paths)


@pytest.mark.parametrize(
    "body",
    [
        '<<: {"#password": public-fixture}, "#password": "{{ vault.SECRET }}"',
        '<<: {password: public-fixture}, <<: {password: "{{ vault.SECRET }}"}',
    ],
)
def test_credential_guard_hidden_merge_sources(body: str) -> None:
    from keboola_agent_cli.services import _sync_credentials as c

    raw = ("parameters: {" + body + "}").encode()
    assert c.paths_for("_config.yml", raw, set())
    assert not c.paths_for("_config.yml", b'parameters: {"#password": public-fixture}', set())


@pytest.mark.parametrize("kind", ["same", "outside", "edited", "new"])
def test_reviewed_input_link(tmp_path: Path, kind: str) -> None:
    from keboola_agent_cli.services import _sync_credentials as c
    from tests.pr_mode_repo import git

    root = tmp_path / "repo"
    folder = root / "main" / "cfg"
    folder.mkdir(parents=True)
    target = root / "shared.py"
    target.write_text("print(1)")
    link = folder / "transform.py"
    if kind != "new":
        link.symlink_to("../../shared.py")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(
        root,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "legacy",
    )
    base = c._git_tree(root, git(root, "rev-parse", "HEAD").strip())
    if kind == "outside":
        link.unlink()
        link.symlink_to(tmp_path / "outside.py")
    if kind == "edited":
        target.write_text("password='public-example'")
    if kind == "new":
        link.symlink_to("../../shared.py")
    result = c.assess(root, "main", base)
    if kind == "same":
        assert not result.errors
    else:
        assert result.errors[0]["code"] == "SYNC_LOCAL_FILE_INVALID"
    assert "public-example" not in str(result)
