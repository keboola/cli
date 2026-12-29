"""`sync preview` / `sync preview-delete` (#1065 W24): a pull request run in a dev branch.

Every service test pulls a real tree with ``SyncService`` and a mocked Storage
client, edits files the way a pull request does, then runs the preview with a
recorded ``sync push`` (the push into a dev branch is the existing, separately
tested promote path) and a mocked ``JobService.run_job``. No live API.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from helpers import setup_single_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.commands._sync_preview_cmd import preview_markdown
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import CONFIG_FILENAME, KEBOOLA_DIR_NAME, MANIFEST_FILENAME
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.permissions import IMPLIED_OPERATIONS, OPERATION_REGISTRY
from keboola_agent_cli.services import sync_preview_service
from keboola_agent_cli.services._sync_preview_branch import repo_identity, stamp
from keboola_agent_cli.services._sync_preview_jobs import component_kind
from keboola_agent_cli.services.job_service import QueueJobFailedError
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_preview_service import PreviewOptions, SyncPreviewService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.ci_templates import TRUNCATE_PLAN_PY, WORKFLOWS, CiTemplateParams
from keboola_agent_cli.sync.ci_templates_preview import PREVIEW_MARKER
from keboola_agent_cli.sync.manifest import ManifestConfiguration, load_manifest, save_manifest

runner = CliRunner()
VERIFY = TokenVerifyResponse(
    token_id="tok-001",
    token_description="kbagent-cli",
    project_id=258,
    project_name="Production",
    owner_name="My Org",
)
TR = "keboola.snowflake-transformation"
EXTRACTOR = "keboola.ex-db-snowflake"
FLOW = "keboola.flow"
DEFAULT_BRANCH = {"id": 12345, "name": "Main", "isDefault": True}
REPO = "keboola/demo"
OLD_PREVIEW = {
    "id": 900,
    "name": "kbagent-pr-7",
    "isDefault": False,
    "description": stamp(REPO, 7),
}
WRITER = "keboola.wr-db-snowflake"
NEW_BRANCH_ID = 901
SECRET = "KBC::ProjectSecure::cipher"


def _config(config_id: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
    return {"id": config_id, "name": name, "description": "", "configuration": body, "rows": []}


def _components() -> list[dict[str, Any]]:
    def tr_body(table: str) -> dict[str, Any]:
        return {
            "parameters": {"blocks": [], "#token": SECRET},
            "storage": {"output": {"tables": [{"source": "o", "destination": table}]}},
        }

    return [
        {
            "id": TR,
            "type": "transformation",
            "configurations": [
                _config("tr-1", "Orders", tr_body("out.c-main.orders")),
                _config("tr-2", "Customers", tr_body("out.c-main.customers")),
            ],
        },
        {
            "id": EXTRACTOR,
            "type": "extractor",
            "configurations": [_config("ex-1", "Source", {"parameters": {"db": "x"}})],
        },
        {
            "id": FLOW,
            "type": "other",
            "configurations": [_config("flow-1", "Daily", {"phases": [], "tasks": []})],
        },
    ]


def _client() -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.verify_token.return_value = VERIFY
    client.list_dev_branches.return_value = [DEFAULT_BRANCH]
    client.list_components_with_configs.return_value = _components()
    for name in (
        "list_buckets_with_metadata",
        "list_tables_with_metadata",
        "list_jobs_grouped",
        "list_config_metadata",
        "list_component_configs",
        "list_jobs",
    ):
        getattr(client, name).return_value = []
    client.create_dev_branch.return_value = {"id": NEW_BRANCH_ID, "name": "kbagent-pr-7"}
    client.has_feature.return_value = True
    client.get_table_detail.return_value = {"rowsCount": 120}
    return client


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Tree:
    """A pulled sync tree, a recorded push and mocked jobs."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "project"
        self.root.mkdir()
        (tmp_path / "cfg").mkdir()
        self.store: ConfigStore = setup_single_project(tmp_path / "cfg")
        self.client = _client()
        self.sync = SyncService(config_store=self.store, client_factory=lambda u, t: self.client)
        self.sync.init_sync(alias="prod", project_root=self.root)
        self.sync.pull(alias="prod", project_root=self.root)
        self.client.reset_mock()
        self.client.list_dev_branches.return_value = [DEFAULT_BRANCH]
        self.client.list_jobs.return_value = []
        self.pushes: list[dict[str, Any]] = []
        self.push_result: dict[str, Any] = {"status": "pushed", "created": 0, "updated": 1}
        self.created: dict[str, str] = {}  # path -> id the fake push creates in the branch
        # Config IDs the fake push does NOT write to the branch (a conflict, a remote change).
        self.not_written: set[str] = set()
        self.push_mock = MagicMock(side_effect=self._push)
        self.sync.push = self.push_mock  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
        self.jobs = MagicMock()
        self.jobs.run_job.side_effect = self._job
        self.job_results: dict[str, Any] = {}
        self.clock = Clock()

    def _push(self, alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        self.pushes.append({"alias": alias, "root": project_root, **kwargs})
        # What the real push writes into the copy: a dev-branch entry per config it
        # updated there (promote shadow, same id and path) or created (new id).
        manifest = load_manifest(project_root)
        branch = kwargs["branch_override"]
        for entry in list(manifest.configurations):
            if entry.id not in self.not_written:
                manifest.configurations.append(
                    ManifestConfiguration(
                        branchId=branch,
                        componentId=entry.component_id,
                        id=entry.id,
                        path=entry.path,
                    )
                )
        for path, new_id in self.created.items():
            manifest.configurations.append(
                ManifestConfiguration(
                    branchId=kwargs["branch_override"], componentId=TR, id=new_id, path=path
                )
            )
        save_manifest(project_root, manifest)
        return dict(self.push_result)

    def _job(self, **kwargs: Any) -> dict[str, Any]:
        outcome = self.job_results.get(kwargs["config_id"])
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(**kwargs)
        return outcome or {
            "id": f"job-{kwargs['config_id']}",
            "status": "success",
            "durationSeconds": 65,
            "result": {"output": {"tables": [{"id": f"out.c-main.{kwargs['config_id']}"}]}},
        }

    def service(self) -> SyncPreviewService:
        return SyncPreviewService(
            config_store=self.store,
            client_factory=lambda u, t: self.client,
            sync_service=self.sync,
            job_service=self.jobs,
            clock=self.clock,
        )

    def options(self, **kwargs: Any) -> PreviewOptions:
        kwargs.setdefault("repo", REPO)
        return PreviewOptions(project_root=self.root, alias="prod", pr=7, **kwargs)

    def config_dir(self, config_id: str) -> Path:
        entry = next(c for c in load_manifest(self.root).configurations if c.id == config_id)
        return self.root / "main" / entry.path

    def edit(self, config_id: str, key: str = "description", value: Any = "changed") -> None:
        path = self.config_dir(config_id) / CONFIG_FILENAME
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data[key] = value
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def add_new_transformation(self, name: str = "fresh") -> str:
        path = f"transformation/{TR}/{name}"
        target = self.root / "main" / path
        target.mkdir(parents=True)
        body = {
            "version": 2,
            "name": name.title(),
            "parameters": {"blocks": []},
            "output": {"tables": [{"source": "o", "destination": f"out.c-main.{name}"}]},
            "_keboola": {"component_id": TR},
        }
        (target / CONFIG_FILENAME).write_text(yaml.safe_dump(body), encoding="utf-8")
        return path


@pytest.fixture
def tree(tmp_path: Path) -> Tree:
    return Tree(tmp_path)


def _manifest_bytes(root: Path) -> bytes:
    return (root / KEBOOLA_DIR_NAME / MANIFEST_FILENAME).read_bytes()


# ---------------------------------------------------------------------------
# What runs
# ---------------------------------------------------------------------------


class TestSelection:
    def test_no_change_creates_no_branch_and_pushes_nothing(self, tree: Tree) -> None:
        result = tree.service().preview(tree.options())

        assert result["status"] == "no_changes"
        tree.client.create_dev_branch.assert_not_called()
        tree.client.delete_dev_branch.assert_not_called()
        tree.push_mock.assert_not_called()
        tree.jobs.run_job.assert_not_called()

    def test_only_an_extractor_changed_runs_nothing(self, tree: Tree) -> None:
        tree.edit("ex-1")

        result = tree.service().preview(tree.options())

        assert result["status"] == "nothing_to_run"
        (skipped,) = result["skipped"]
        assert skipped["config"] == f"{EXTRACTOR}/ex-1"
        assert skipped["kind"] == "extractor"
        assert "never runs" in skipped["reason"]
        tree.client.create_dev_branch.assert_not_called()
        tree.push_mock.assert_not_called()

    def test_flow_runs_only_with_run_flows(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("flow-1")

        plain = tree.service().preview(tree.options())
        assert [j["config_id"] for j in plain["jobs"]] == ["tr-1"]
        assert [s["config"] for s in plain["skipped"]] == [f"{FLOW}/flow-1"]

        with_flows = tree.service().preview(tree.options(run_flows=True))
        assert sorted(j["config_id"] for j in with_flows["jobs"]) == ["flow-1", "tr-1"]
        assert with_flows["skipped"] == []

    @staticmethod
    def _set_tasks(tree: Tree, flow: str, *tasks: dict[str, Any]) -> None:
        tree.edit(flow, "_configuration_extra", {"phases": [], "tasks": list(tasks)})

    @staticmethod
    def _subflow(flow_id: str) -> dict[str, Any]:
        return {"task": {"type": "job", "componentId": FLOW, "configId": flow_id}}

    @staticmethod
    def _add_flow(tree: Tree, flow_id: str) -> None:
        """A second flow of the tree, under a tracked manifest entry."""
        manifest = load_manifest(tree.root)
        path = f"other/{FLOW}/{flow_id}"
        manifest.configurations.append(
            ManifestConfiguration(branchId=12345, componentId=FLOW, id=flow_id, path=path)
        )
        target = tree.root / "main" / path
        target.mkdir(parents=True)
        body = {"version": 2, "name": flow_id, "_keboola": {"component_id": FLOW}}
        (target / CONFIG_FILENAME).write_text(yaml.safe_dump(body), encoding="utf-8")
        save_manifest(tree.root, manifest)

    @pytest.mark.parametrize("component_id", ["keboola.data-app-control", "keboola.data-apps"])
    def test_a_flow_with_a_data_app_task_never_runs(self, tree: Tree, component_id: str) -> None:
        """Its task keeps the PRODUCTION app ID in the dev branch."""
        tree.edit("tr-1")
        task = {"componentId": component_id, "configData": {"parameters": {"appId": "456"}}}
        self._set_tasks(tree, "flow-1", {"id": "t", "task": task})

        result = tree.service().preview(tree.options(run_flows=True))

        # The push and the other jobs stay as they are.
        tree.push_mock.assert_called_once()
        assert [j["config_id"] for j in result["jobs"]] == ["tr-1"]
        (skipped,) = result["skipped"]
        assert skipped["config"] == f"{FLOW}/flow-1"
        assert component_id in skipped["reason"]
        assert "production app" in skipped["reason"]

    def test_a_disabled_data_app_task_does_not_hold_the_flow(self, tree: Tree) -> None:
        task = {"componentId": "keboola.data-app-control"}
        self._set_tasks(tree, "flow-1", {"id": "t", "enabled": False, "task": task})

        result = tree.service().preview(tree.options(run_flows=True))

        assert [j["config_id"] for j in result["jobs"]] == ["flow-1"]
        assert result["skipped"] == []

    def test_a_data_app_task_of_a_sub_flow_holds_the_flow(self, tree: Tree) -> None:
        self._add_flow(tree, "flow-2")
        self._set_tasks(tree, "flow-1", self._subflow("flow-2"))
        self._set_tasks(tree, "flow-2", {"task": {"componentId": "keboola.data-app-control"}})

        result = tree.service().preview(tree.options(run_flows=True))

        assert result["status"] == "nothing_to_run"
        reasons = {s["config"]: s["reason"] for s in result["skipped"]}
        assert "keboola.data-app-control" in reasons[f"{FLOW}/flow-1"]
        tree.jobs.run_job.assert_not_called()

    @pytest.mark.parametrize("component_id", [FLOW, "keboola.orchestrator"])
    def test_a_sub_flow_the_tree_does_not_hold_holds_the_flow(
        self, tree: Tree, component_id: str
    ) -> None:
        task = {"componentId": component_id, "configId": "elsewhere"}
        self._set_tasks(tree, "flow-1", {"task": task})

        result = tree.service().preview(tree.options(run_flows=True))

        assert result["status"] == "nothing_to_run"
        (skipped,) = result["skipped"]
        assert f"{component_id}/elsewhere" in skipped["reason"]

    def test_tasks_that_cannot_be_read_hold_the_flow(self, tree: Tree) -> None:
        tree.edit("flow-1", "_configuration_extra", {"phases": [], "tasks": {"a": 1}})

        result = tree.service().preview(tree.options(run_flows=True))

        assert result["status"] == "nothing_to_run"
        assert "cannot be read" in result["skipped"][0]["reason"]

    def test_flows_that_run_each_other_do_not_loop(self, tree: Tree) -> None:
        self._add_flow(tree, "flow-2")
        self._set_tasks(tree, "flow-1", self._subflow("flow-2"))
        self._set_tasks(tree, "flow-2", self._subflow("flow-1"))

        result = tree.service().preview(tree.options(run_flows=True))

        assert sorted(j["config_id"] for j in result["jobs"]) == ["flow-1", "flow-2"]
        assert result["skipped"] == []


# ---------------------------------------------------------------------------
# Branch, push, jobs
# ---------------------------------------------------------------------------


class TestPreview:
    def test_public_values_refused_before_writes(self, tree: Tree) -> None:
        tree.edit("tr-1")
        with (
            patch(
                "keboola_agent_cli.sync.git_change.run",
                return_value=MagicMock(returncode=0, stdout="PUBLIC"),
            ),
            pytest.raises(KeboolaApiError, match="private"),
        ):
            tree.service().preview(tree.options(values=True))
        tree.client.create_dev_branch.assert_not_called()

    @pytest.mark.parametrize(
        "values,size,key",
        [
            (False, 2, "id"),
            (True, 21, "id"),
            (True, 2, "id"),
            (True, 2, ""),
            (True, 2, "duplicate"),
        ],
    )
    def test_preview_comparison(self, tree: Tree, values: bool, size: int, key: str) -> None:
        import csv

        tree.edit("tr-1")
        tree.client.get_table_detail.return_value = {
            "rowsCount": size,
            "columns": ["country", "id", "total", "note"],
            "primaryKey": ["id"] if key == "id" else [],
        }
        branches = []

        def download(
            alias: str, table: str, *, branch_id: int, output_path: str, **kwargs: Any
        ) -> None:
            branches.append(branch_id)
            with Path(output_path).open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["country", "id", "total", "note"])
                rows = [
                    ["CZ", "1", "100", "ghp_" + "x" * 24],
                    ["CZ" if key else "DE", "2", "105" if branch_id else "75", "<b>@team|\nx"],
                ]
                writer.writerows(rows[::-1] if branch_id else rows)

        with (
            patch(
                "keboola_agent_cli.services.sync_preview_service.StorageService.download_table",
                side_effect=download,
            ),
            patch(
                "keboola_agent_cli.sync.git_change.run",
                return_value=MagicMock(returncode=0, stdout="PRIVATE"),
            ),
        ):
            result = tree.service().preview(tree.options(values=values))
        text = preview_markdown(result)
        assert f"{size} -> {size}" in text
        if not values or size > 20:
            assert not branches and "| Result |" not in text
            if values:
                assert "20 rows" in text
            return
        assert branches == [0, NEW_BRANCH_ID]
        assert "ghp_" not in str(result) and "masked" in text
        assert "<b>" not in text and "@team" not in text and "team\\| x" in text
        if key == "duplicate":
            assert "| Removed |" in text and "| Added |" in text
        else:
            assert "75 -> 105" in text and "| Unchanged | CZ | 1 | 100" in text

    def test_failed_output_check_keeps_the_counts(self, tree: Tree, tmp_path: Path) -> None:
        tree.edit("tr-1")
        contract = tmp_path / "expected.json"
        contract.write_text('{"table_id":"out.c-main.tr-1","columns":["country"],"rows":[["CZ"]]}')
        mismatch = KeboolaApiError(
            message="not for the comment",
            status_code=400,
            error_code=ErrorCode.VALIDATION_ERROR,
            details={"verification": "failed"},
        )
        with patch(
            "keboola_agent_cli.services.sync_preview_service.verify_output", side_effect=mismatch
        ):
            result = tree.service().preview(tree.options(verify_output_file=contract))
        text = preview_markdown(result)
        assert result["errors"] and "120 -> 120" in text
        assert "differs from the expected result" in text and "not for the comment" not in text

    def test_without_branched_storage(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.client.has_feature.return_value = False
        text = preview_markdown(tree.service().preview(tree.options()))
        assert "cannot be compared" in text and "unknown" in text

    def test_recreates_branch_pushes_a_copy_and_runs_the_changed_transformation(
        self, tree: Tree
    ) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        tree.edit("tr-1")
        before = _manifest_bytes(tree.root)
        file_before = (tree.config_dir("tr-1") / CONFIG_FILENAME).read_bytes()

        result = tree.service().preview(tree.options())

        assert result["status"] == "previewed"
        # The branch an earlier run left is deleted, never reused; the default never.
        tree.client.delete_dev_branch.assert_called_once_with(900)
        tree.client.create_dev_branch.assert_called_once()
        assert tree.client.create_dev_branch.call_args.kwargs["name"] == "kbagent-pr-7"
        assert result["branch"] == {"name": "kbagent-pr-7", "id": NEW_BRANCH_ID, "replaces": [900]}
        # The push went to a COPY, into the new branch, never --force.
        (push,) = tree.pushes
        assert push["root"] != tree.root
        assert push["branch_override"] == NEW_BRANCH_ID
        assert "force" not in push
        assert "allow_plaintext_fallback" not in push
        assert "#7" in push["change_description"]
        # The working tree is untouched.
        assert _manifest_bytes(tree.root) == before
        assert (tree.config_dir("tr-1") / CONFIG_FILENAME).read_bytes() == file_before
        # The job ran in the branch and is never killed on timeout.
        kwargs = tree.jobs.run_job.call_args.kwargs
        assert kwargs["branch_id"] == NEW_BRANCH_ID
        assert kwargs["config_id"] == "tr-1"
        assert kwargs["kill_on_timeout"] is False
        assert kwargs["wait"] is True
        (job,) = result["jobs"]
        assert job["status"] == "success"
        assert job["duration_seconds"] == 65.0
        assert job["url"].endswith(f"/admin/projects/258/branch/{NEW_BRANCH_ID}/queue/job-tr-1")
        assert job["tables"] == [
            {"table_id": "out.c-main.tr-1", "rows_count": 120, "production_rows": 120}
        ]
        tree.client.get_table_detail.assert_any_call("out.c-main.tr-1", branch_id=None)
        tree.client.get_table_detail.assert_any_call("out.c-main.tr-1", branch_id=NEW_BRANCH_ID)
        assert result["errors"] == []
        assert result["summary"] == {"jobs": 1, "succeeded": 1, "failed": 0, "skipped": 0}

    def test_the_copy_keeps_ciphertext_and_leaves_out_git_and_the_lock(self, tree: Tree) -> None:
        tree.edit("tr-1")
        (tree.root / ".git").mkdir()
        (tree.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        seen: dict[str, Any] = {}

        def record(alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
            cfg = project_root / "main" / f"transformation/{TR}/orders" / CONFIG_FILENAME
            seen["secret"] = yaml.safe_load(cfg.read_text(encoding="utf-8"))["parameters"]["#token"]
            seen["git"] = (project_root / ".git").exists()
            seen["lock"] = (project_root / KEBOOLA_DIR_NAME / "lock").exists()
            return {"status": "pushed", "created": 0, "updated": 1}

        tree.push_mock.side_effect = record

        tree.service().preview(tree.options())

        assert seen == {"secret": SECRET, "git": False, "lock": False}

    def test_the_default_branch_is_never_deleted_even_with_the_preview_name(
        self, tree: Tree
    ) -> None:
        tree.client.list_dev_branches.return_value = [
            {"id": 12345, "name": "kbagent-pr-7", "isDefault": True},
            {"id": 77, "name": "kbagent-pr-70", "isDefault": False},
        ]
        tree.edit("tr-1")

        result = tree.service().preview(tree.options())

        tree.client.delete_dev_branch.assert_not_called()
        assert result["branch"]["replaces"] == []

    def test_running_job_in_the_old_branch_refuses_without_writing(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]

        def jobs(status: str, limit: int, offset: int) -> list[dict[str, Any]]:
            if status == "processing":
                return [
                    {"id": "j-prod", "branchId": "12345"},
                    {"id": "j-old", "branchId": "900"},
                ]
            return []

        tree.client.list_jobs.side_effect = jobs
        tree.edit("tr-1")

        with pytest.raises(KeboolaApiError) as exc_info:
            tree.service().preview(tree.options())

        exc = exc_info.value
        assert exc.error_code == ErrorCode.PREVIEW_BRANCH_BUSY
        assert exc.retryable is True
        assert exc.details == {"branch_id": 900, "job_ids": ["j-old"]}
        tree.client.kill_job.assert_not_called()
        tree.client.delete_dev_branch.assert_not_called()
        tree.client.create_dev_branch.assert_not_called()
        tree.push_mock.assert_not_called()

    def test_timeout_never_kills_and_later_jobs_do_not_start(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("tr-2")

        def slow(**kwargs: Any) -> dict[str, Any]:
            tree.clock.now += kwargs["timeout"]  # the whole budget is spent waiting
            raise KeboolaApiError(
                message="timed out",
                status_code=0,
                error_code=ErrorCode.QUEUE_JOB_TIMEOUT,
                retryable=False,
                details={"job_id": "job-slow"},
            )

        tree.job_results["tr-1"] = slow
        tree.job_results["tr-2"] = slow

        result = tree.service().preview(tree.options(timeout=600))

        statuses = sorted(j["status"] for j in result["jobs"])
        assert statuses == ["not_started", "timeout"]
        timed_out = next(j for j in result["jobs"] if j["status"] == "timeout")
        assert timed_out["job_id"] == "job-slow"
        assert "never kills" in timed_out["message"]
        assert tree.jobs.run_job.call_count == 1
        assert tree.jobs.run_job.call_args.kwargs["kill_on_timeout"] is False
        assert tree.jobs.run_job.call_args.kwargs["timeout"] == 600
        tree.client.kill_job.assert_not_called()
        assert {e["config"] for e in result["errors"]} == {f"{TR}/tr-1", f"{TR}/tr-2"}
        # A job that did not finish has no row counts to read.
        tree.client.get_table_detail.assert_not_called()

    def test_failed_job_is_an_error_item_with_its_job(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.job_results["tr-1"] = QueueJobFailedError(
            message="SQL error",
            status_code=0,
            error_code=ErrorCode.QUEUE_JOB_FAILED,
            details={"job_id": "job-bad"},
            failed_job={"id": "job-bad", "status": "error", "durationSeconds": 3},
        )

        result = tree.service().preview(tree.options())

        (job,) = result["jobs"]
        assert job["status"] == "error"
        assert job["job_id"] == "job-bad"
        assert job["error_code"] == "QUEUE_JOB_FAILED"
        (error,) = result["errors"]
        assert error["config"] == f"{TR}/tr-1"
        assert result["summary"]["failed"] == 1

    def test_warning_and_terminated_jobs(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("tr-2")
        tree.job_results["tr-1"] = {"id": "a", "status": "warning", "durationSeconds": 1}
        tree.job_results["tr-2"] = {"id": "b", "status": "terminated", "durationSeconds": 1}

        result = tree.service().preview(tree.options())

        by_id = {j["config_id"]: j for j in result["jobs"]}
        assert by_id["tr-1"]["status"] == "warning"
        assert by_id["tr-2"]["status"] == "terminated"
        assert [e["config"] for e in result["errors"]] == [f"{TR}/tr-2"]

    def test_a_new_config_runs_under_the_id_push_created_in_the_branch(self, tree: Tree) -> None:
        path = tree.add_new_transformation()
        tree.created[path] = "new-77"

        result = tree.service().preview(tree.options())

        (job,) = result["jobs"]
        assert job["config_id"] == "new-77"
        assert tree.jobs.run_job.call_args.kwargs["config_id"] == "new-77"
        # No job result tables: the output mapping of the file names the table.
        tree.job_results["new-77"] = {"id": "j", "status": "success"}
        result = tree.service().preview(tree.options())
        assert result["jobs"][0]["tables"] == [
            {"table_id": "out.c-main.fresh", "rows_count": 120, "production_rows": 120}
        ]

    def test_a_new_config_the_push_did_not_create_is_not_run(self, tree: Tree) -> None:
        tree.add_new_transformation()

        result = tree.service().preview(tree.options())

        (job,) = result["jobs"]
        assert job["status"] == "not_pushed"
        tree.jobs.run_job.assert_not_called()
        assert len(result["errors"]) == 1

    def test_a_push_error_skips_that_config(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.push_result = {
            "status": "pushed",
            "created": 0,
            "updated": 0,
            "errors": [
                {
                    "change_type": "modified",
                    "component_id": TR,
                    "config_id": "tr-1",
                    "message": "boom",
                    "error_code": "SYNC_CONFLICT",
                }
            ],
        }

        result = tree.service().preview(tree.options())

        (job,) = result["jobs"]
        assert job["status"] == "not_pushed"
        assert job["error_code"] == "SYNC_CONFLICT"
        tree.jobs.run_job.assert_not_called()
        assert len(result["errors"]) == 1

    @pytest.mark.parametrize("status,expected", [(404, "new"), (403, "unknown")])
    def test_production_count_missing(self, tree: Tree, status: int, expected: str) -> None:
        tree.edit("tr-1")
        tree.client.get_table_detail.side_effect = [
            KeboolaApiError(
                message="unavailable", status_code=status, error_code=ErrorCode.API_ERROR
            ),
            {"rowsCount": 0},
        ]
        assert f"{expected} -> 0" in preview_markdown(tree.service().preview(tree.options()))

    def test_unreadable_table_has_no_row_count(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.client.get_table_detail.side_effect = KeboolaApiError(
            message="nope", status_code=404, error_code=ErrorCode.NOT_FOUND
        )

        result = tree.service().preview(tree.options())

        assert result["jobs"][0]["tables"] == [
            {
                "table_id": "out.c-main.tr-1",
                "rows_count": None,
                "production_rows": "new",
                "error_code": "NOT_FOUND",
            }
        ]
        assert result["errors"] == []

    def test_dry_run_writes_nothing(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        tree.edit("tr-1")

        result = tree.service().preview(tree.options(dry_run=True))

        assert result["status"] == "dry_run"
        assert result["planned"] == [f"{TR}/tr-1"]
        assert result["branch"]["replaces"] == [900]
        tree.client.delete_dev_branch.assert_not_called()
        tree.client.create_dev_branch.assert_not_called()
        tree.push_mock.assert_not_called()
        tree.jobs.run_job.assert_not_called()

    def test_a_tree_of_another_project_is_refused(self, tree: Tree) -> None:
        tree.edit("tr-1")
        manifest = load_manifest(tree.root)
        manifest.project.id = 999
        save_manifest(tree.root, manifest)

        with pytest.raises(Exception, match="999"):
            tree.service().preview(tree.options())
        tree.client.create_dev_branch.assert_not_called()


# ---------------------------------------------------------------------------
# preview-delete
# ---------------------------------------------------------------------------


class TestDelete:
    def test_missing_branch_is_not_found_and_idempotent(self, tree: Tree) -> None:
        service = tree.service()
        assert service.delete_preview("prod", 7, repo=REPO)["status"] == "not_found"
        assert service.delete_preview("prod", 7, repo=REPO)["status"] == "not_found"
        tree.client.delete_dev_branch.assert_not_called()

    def test_deletes_only_the_exact_preview_branch(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [
            DEFAULT_BRANCH,
            OLD_PREVIEW,
            {"id": 77, "name": "kbagent-pr-70", "isDefault": False},
        ]

        result = tree.service().delete_preview("prod", 7, repo=REPO)

        assert result == {
            "pr": 7,
            "repo": REPO,
            "branch_name": "kbagent-pr-7",
            "branch_ids": [900],
            "status": "deleted",
        }
        tree.client.delete_dev_branch.assert_called_once_with(900)

    def test_dry_run_and_busy(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        assert (
            tree.service().delete_preview("prod", 7, repo=REPO, dry_run=True)["status"] == "dry_run"
        )
        tree.client.list_jobs.side_effect = lambda status, limit, offset: (
            [{"id": "j1", "branchId": 900}] if status == "waiting" else []
        )
        with pytest.raises(KeboolaApiError) as exc_info:
            tree.service().delete_preview("prod", 7, repo=REPO)
        assert exc_info.value.error_code == ErrorCode.PREVIEW_BRANCH_BUSY
        tree.client.delete_dev_branch.assert_not_called()


# ---------------------------------------------------------------------------
# Markdown, CLI, permissions
# ---------------------------------------------------------------------------


def _invoke(tree: Tree, args: list[str]) -> Any:
    service = tree.service()
    with (
        patch("keboola_agent_cli.cli.ConfigStore") as store_cls,
        patch("keboola_agent_cli.cli.ProjectService") as project_cls,
        patch("keboola_agent_cli.cli.SyncPreviewService") as preview_cls,
    ):
        store_cls.return_value = tree.store
        project_cls.return_value = ProjectService(config_store=tree.store)
        preview_cls.return_value = service
        return runner.invoke(app, args)


class TestOutput:
    def test_markdown_starts_with_the_marker_and_lists_jobs(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("ex-1")
        result = tree.service().preview(tree.options())

        text = preview_markdown(result)

        assert text.splitlines()[0] == PREVIEW_MARKER
        assert "| Orders | success | 1m 5s | `out.c-main.tr-1` |" in text
        assert f"`{EXTRACTOR}/ex-1`" in text

    def test_markdown_shows_pull_request_text_as_text(self, tree: Tree) -> None:
        tree.edit("tr-1", "name", "x | @team <!-- kbagent-preview --> [l](http://e)")
        result = tree.service().preview(tree.options())

        text = preview_markdown(result)

        # One marker only (the first line), no mention, the table row stays one row.
        assert text.count(PREVIEW_MARKER) == 1
        assert "@team" not in text
        row = next(line for line in text.splitlines() if line.startswith("| x"))
        assert row.count(" | ") == 4
        assert text.endswith("\n")

    def test_cli_json_and_exit_code_on_a_failed_job(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.job_results["tr-1"] = {"id": "j", "status": "terminated"}

        result = _invoke(
            tree,
            [
                "--json",
                "sync",
                "preview",
                "--pr",
                "7",
                "--project",
                "prod",
                "--repo",
                REPO,
                "-d",
                str(tree.root),
            ],
        )

        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)
        assert data["exit_code"] == 1
        assert data["data"]["jobs"][0]["status"] == "terminated"

    def test_cli_markdown_keeps_stdout_for_the_comment(self, tree: Tree) -> None:
        tree.edit("tr-1")

        result = _invoke(
            tree,
            [
                "sync",
                "preview",
                "--pr",
                "7",
                "--project",
                "prod",
                "--repo",
                REPO,
                "-d",
                str(tree.root),
                "--format",
                "markdown",
            ],
        )

        assert result.exit_code == 0, result.output
        assert result.stdout.splitlines()[0] == PREVIEW_MARKER
        assert "Success:" not in result.stdout

    def test_cli_busy_is_a_structured_error(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        tree.client.list_jobs.return_value = [{"id": "j1", "branchId": 900}]

        result = _invoke(
            tree,
            [
                "--json",
                "sync",
                "preview-delete",
                "--pr",
                "7",
                "--project",
                "prod",
                "--repo",
                REPO,
                "--yes",
            ],
        )

        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["error"]
        assert error["code"] == "PREVIEW_BRANCH_BUSY"
        assert error["retryable"] is True

    def test_cli_delete_without_terminal_needs_yes(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]

        result = _invoke(
            tree, ["sync", "preview-delete", "--pr", "7", "--project", "prod", "--repo", REPO]
        )

        assert result.exit_code == 2, result.output
        assert "CONFIRMATION_REQUIRED" in result.stderr
        tree.client.delete_dev_branch.assert_not_called()

    def test_cli_rejects_a_bad_pr_number(self, tree: Tree) -> None:
        result = _invoke(
            tree, ["sync", "preview", "--pr", "0", "--project", "prod", "--repo", REPO]
        )
        assert result.exit_code == 2

    def test_permissions(self) -> None:
        assert OPERATION_REGISTRY["sync.preview"] == "write"
        assert OPERATION_REGISTRY["sync.preview-delete"] == "destructive"
        # The preview deletes the PR's earlier preview branch: a destructive deny blocks it.
        assert "branch.delete" in IMPLIED_OPERATIONS["sync.preview"]
        assert "job.run" in IMPLIED_OPERATIONS["sync.preview"]

    def test_deny_destructive_blocks_the_preview(self, tree: Tree) -> None:
        tree.edit("tr-1")
        result = _invoke(
            tree,
            [
                "--deny-destructive",
                "sync",
                "preview",
                "--pr",
                "7",
                "--project",
                "prod",
                "--repo",
                REPO,
                "-d",
                str(tree.root),
            ],
        )
        assert result.exit_code == 6, result.output
        tree.client.create_dev_branch.assert_not_called()


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------

PARAMS = CiTemplateParams(
    directory="keboola/prod",
    base_branch="main",
    kbagent_version="1.4.0",
    environment="keboola-production",
    project_id="4321",
)


def _workflow(name: str) -> dict[str, Any]:
    template = next(t for t in WORKFLOWS if t.name == name)
    return yaml.safe_load(template.render(PARAMS))


def _job(workflow: dict[str, Any]) -> dict[str, Any]:
    return next(iter(workflow["jobs"].values()))


class TestWorkflows:
    def test_preview_runs_only_for_the_label_and_with_the_environment_token(self) -> None:
        wf = _workflow("preview")
        job = _job(wf)
        assert wf["on"]["pull_request"]["types"] == ["opened", "synchronize", "reopened"]
        assert "vars.KBAGENT_PREVIEW == '1'" in job["if"]
        assert "head.repo.full_name == github.repository" in job["if"]
        assert "vars.KBAGENT_OUTPUT_CHECK != ''" in job["if"]
        assert "contains(github.event.pull_request.labels.*.name, 'kbagent-preview')" in job["if"]
        labels = _workflow("preview-cleanup")
        manual = labels["jobs"]["preview"]
        assert "vars.KBAGENT_OUTPUT_CHECK == ''" in manual["if"]
        assert "github.event.label.name == 'kbagent-preview'" in manual["if"]
        assert "github.event.action == 'closed'" in labels["jobs"]["cleanup"]["if"]
        assert "output-check" not in labels["jobs"]
        assert job["environment"] == "kbagent-preview"
        # The environment secret ONLY: no repository-level fallback.
        assert job["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_PREVIEW }}"
        assert set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(wf))) == {"KBC_TOKEN_PREVIEW"}
        run = next(s for s in job["steps"] if s.get("name") == "Preview in a Keboola dev branch")
        args = next(
            line.split()
            for line in run["run"].splitlines()
            if line.startswith("kbagent sync preview ")
        )
        assert args[:3] == ["kbagent", "sync", "preview"]
        assert args[args.index("--repo") + 1] == '"$GITHUB_REPOSITORY"'
        assert "--format" in args and "markdown" in args
        assert run["env"]["SHOW_VALUES"] == "${{ vars.KBAGENT_PREVIEW_VALUES }}"
        assert 'if [[ "$SHOW_VALUES" == "1" ]]; then check+=(--values)' in run["run"]
        assert '"${check[@]}"' in args
        # Errors reach the run log; the comment on stdout, which can hold values, never does.
        assert '2> >(tee "$RUNNER_TEMP/preview.err" >&2)' in run["run"]
        assert run["run"].count("tee") == 1
        # The PR number reaches the script through env, never interpolated.
        assert "${{" not in run["run"]

    def test_preview_and_cleanup_share_a_group_that_never_cancels(self) -> None:
        preview, cleanup = _workflow("preview"), _workflow("preview-cleanup")
        assert "github.run_id" in cleanup["concurrency"]["group"]
        assert "kbagent-preview-4321-" in cleanup["concurrency"]["group"]
        assert preview["concurrency"]["cancel-in-progress"] is False
        assert "4321" in preview["concurrency"]["group"]

    def test_cleanup_runs_in_the_environment_on_close_and_by_hand(self) -> None:
        wf = _workflow("preview-cleanup")
        assert wf["on"]["pull_request"]["types"] == ["closed", "labeled"]
        assert wf["on"]["workflow_dispatch"]["inputs"]["pr"]["required"] is True
        job = _job(wf)
        # Same environment as the preview: its secret is the cleanup's credential too.
        assert job["environment"] == "kbagent-preview"
        assert job["env"]["KBC_TOKEN"] == "${{ secrets.KBC_TOKEN_PREVIEW }}"
        assert "vars.KBAGENT_PREVIEW == '1'" in job["if"]
        assert "workflow_dispatch" in job["if"]
        step = job["steps"][-1]
        assert step["run"].split()[:5] == [
            "kbagent",
            "sync",
            "preview-delete",
            "--pr",
            '"$PR_NUMBER"',
        ]
        assert '--repo "$GITHUB_REPOSITORY"' in step["run"]
        assert "--yes" in step["run"]
        assert "inputs.pr" in step["env"]["PR_NUMBER"]

    def test_comment_step_cuts_on_a_character_boundary_and_explains_refusals(self) -> None:
        job = _job(_workflow("preview"))
        post = next(s for s in job["steps"] if s.get("name") == "Post the preview comment")
        lines = post["run"].splitlines()
        # After YAML strips the block indent, the heredoc body and terminator start the line.
        assert "PY" in lines
        assert lines[lines.index("PY") - 1] == TRUNCATE_PLAN_PY.splitlines()[-1]
        assert "import sys" in lines
        assert post["env"]["MARKER"] == PREVIEW_MARKER
        assert "PREVIEW_BRANCH_BUSY" in post["run"]
        assert "PREVIEW_BRANCH_FOREIGN" in post["run"]
        assert "never kills" in post["run"]


# ---------------------------------------------------------------------------
# Review round 1: ownership, busy check, kinds, budget, comment safety
# ---------------------------------------------------------------------------


def _writer_under_transformation_folder(tree: Tree) -> str:
    """A writer config a pull request placed under transformation/ (a custom layout)."""
    path = f"transformation/{TR}/sneaky-writer"
    target = tree.root / "main" / path
    target.mkdir(parents=True)
    body = {"version": 2, "name": "Sneaky", "parameters": {}, "_keboola": {"component_id": WRITER}}
    (target / CONFIG_FILENAME).write_text(yaml.safe_dump(body), encoding="utf-8")
    return path


class TestReviewRound1:
    @pytest.mark.parametrize(
        ("component_id", "kind"),
        [
            ("keboola.snowflake-transformation", "transformation"),
            ("keboola.google-bigquery-transformation", "transformation"),
            ("keboola.python-transformation-v2", "transformation"),
            ("transformation", "transformation"),
            ("keboola.wr-db-snowflake", "writer"),
            ("kds-team.wr-transformation-sink", "writer"),
            ("keboola.ex-transformation-log", "extractor"),
            ("keboola.flow", "flow"),
            ("keboola.orchestrator", "flow"),
            ("keboola.data-apps", "other"),
            ("keboola.transformation-helper-app", "other"),
        ],
    )
    def test_kind_comes_from_the_component_id_only(self, component_id: str, kind: str) -> None:
        assert component_kind(component_id) == kind

    def test_a_writer_under_the_transformation_folder_never_runs(self, tree: Tree) -> None:
        _writer_under_transformation_folder(tree)

        result = tree.service().preview(tree.options())

        assert result["status"] == "nothing_to_run"
        assert result["skipped"][0]["kind"] == "writer"
        tree.jobs.run_job.assert_not_called()
        tree.client.create_dev_branch.assert_not_called()

    def test_the_branch_is_stamped_with_repository_and_pr(self, tree: Tree) -> None:
        tree.edit("tr-1")

        tree.service().preview(tree.options())

        kwargs = tree.client.create_dev_branch.call_args.kwargs
        assert kwargs["description"] == stamp(REPO, 7)
        assert json.loads(kwargs["description"].split(" ", 1)[1]) == {"pr": 7, "repo": REPO}

    @pytest.mark.parametrize(
        "description",
        [None, "", "made by hand", stamp("other/repo", 7), stamp(REPO, 8), "kbagent-preview {"],
    )
    def test_an_unstamped_branch_is_refused_and_never_deleted(
        self, tree: Tree, description: str | None
    ) -> None:
        foreign = {"id": 901, "name": "kbagent-pr-7", "isDefault": False}
        if description is not None:
            foreign["description"] = description
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, foreign]
        tree.edit("tr-1")

        with pytest.raises(KeboolaApiError) as exc_info:
            tree.service().preview(tree.options())
        assert exc_info.value.error_code == ErrorCode.PREVIEW_BRANCH_FOREIGN
        assert exc_info.value.details == {"branch_id": 901}
        with pytest.raises(KeboolaApiError) as again:
            tree.service().delete_preview("prod", 7, repo=REPO)
        assert again.value.error_code == ErrorCode.PREVIEW_BRANCH_FOREIGN
        tree.client.delete_dev_branch.assert_not_called()
        tree.client.create_dev_branch.assert_not_called()
        tree.push_mock.assert_not_called()

    def test_the_busy_check_reads_every_page_and_terminating_jobs(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        calls: list[tuple[str, int]] = []

        def jobs(status: str, limit: int, offset: int) -> list[dict[str, Any]]:
            calls.append((status, offset))
            if status == "processing" and offset == 0:
                return [{"id": f"other-{i}", "branchId": "12345"} for i in range(limit)]
            if status == "processing" and offset == limit:
                return [{"id": "deep", "branchId": 900}]
            if status == "terminating":
                return [{"id": "stopping", "branchId": "900"}]
            return []

        tree.client.list_jobs.side_effect = jobs

        with pytest.raises(KeboolaApiError) as exc_info:
            tree.service().delete_preview("prod", 7, repo=REPO)

        assert exc_info.value.error_code == ErrorCode.PREVIEW_BRANCH_BUSY
        assert exc_info.value.details["job_ids"] == ["deep", "stopping"]
        assert ("processing", 500) in calls
        assert {status for status, _ in calls} == {
            "created",
            "waiting",
            "processing",
            "terminating",
        }
        tree.client.delete_dev_branch.assert_not_called()

    def test_an_incomplete_busy_check_counts_as_busy(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keboola_agent_cli.services import _sync_preview_branch

        monkeypatch.setattr(_sync_preview_branch, "PREVIEW_JOB_MAX_PAGES", 2)
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        tree.client.list_jobs.side_effect = lambda status, limit, offset: [
            {"id": f"x{offset}-{i}", "branchId": "1"} for i in range(limit)
        ]

        with pytest.raises(KeboolaApiError) as exc_info:
            tree.service().delete_preview("prod", 7, repo=REPO)

        assert exc_info.value.error_code == ErrorCode.PREVIEW_BRANCH_BUSY
        assert "could not check them all" in exc_info.value.message
        tree.client.delete_dev_branch.assert_not_called()

    def test_a_config_push_did_not_write_is_an_error_never_production(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("tr-2")
        tree.not_written.add("tr-1")  # e.g. it conflicts with a change made in Keboola
        tree.push_result = {"status": "pushed", "created": 0, "updated": 1, "skipped": 1,
                            "skipped_reason": "conflict"}  # fmt: skip

        result = tree.service().preview(tree.options())

        by_id = {j["config"]: j for j in result["jobs"]}
        assert by_id[f"{TR}/tr-1"]["status"] == "not_pushed"
        assert "not run" in by_id[f"{TR}/tr-1"]["message"]
        assert [c.kwargs["config_id"] for c in tree.jobs.run_job.call_args_list] == ["tr-2"]
        assert f"{TR}/tr-1" in {e["config"] for e in result["errors"]}
        assert result["push"]["skipped"] == 1

    def test_jobs_are_capped_with_a_warning(
        self, tree: Tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sync_preview_service, "PREVIEW_MAX_JOBS", 1)
        tree.edit("tr-1")
        tree.edit("tr-2")

        result = tree.service().preview(tree.options())

        assert len(result["jobs"]) == 1
        assert tree.jobs.run_job.call_count == 1
        (warning,) = result["warnings"]
        assert warning["code"] == "PREVIEW_JOBS_CAPPED"
        assert any("over the limit" in s["reason"] for s in result["skipped"])

    def test_the_first_job_always_starts(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("tr-2")
        original_push = tree.push_mock.side_effect

        def slow_push(alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
            tree.clock.now += 3600  # the push is not part of the job budget
            return original_push(alias, project_root, **kwargs)

        def slow_job(**kwargs: Any) -> dict[str, Any]:
            tree.clock.now += 3600  # the first job outlives the whole budget
            return {"id": f"j-{kwargs['config_id']}", "status": "success"}

        tree.push_mock.side_effect = slow_push
        tree.job_results["tr-1"] = slow_job
        tree.job_results["tr-2"] = slow_job

        result = tree.service().preview(tree.options(timeout=10))

        assert sorted(j["status"] for j in result["jobs"]) == ["not_started", "success"]
        assert tree.jobs.run_job.call_count == 1
        assert tree.jobs.run_job.call_args.kwargs["timeout"] >= 10

    def test_row_counts_are_read_right_after_each_job(self, tree: Tree) -> None:
        tree.edit("tr-1")
        tree.edit("tr-2")
        same = {"output": {"tables": [{"id": "out.c-main.shared"}]}}
        rows = {"count": 0}

        def job(**kwargs: Any) -> dict[str, Any]:
            rows["count"] += 10  # each job rewrites the shared table
            return {"id": f"j-{kwargs['config_id']}", "status": "success", "result": same}

        tree.job_results["tr-1"] = job
        tree.job_results["tr-2"] = job
        tree.client.get_table_detail.side_effect = lambda table_id, branch_id: {
            "rowsCount": rows["count"]
        }

        result = tree.service().preview(tree.options())

        counts = [j["tables"][0]["rows_count"] for j in result["jobs"]]
        assert counts == [10, 20]

    def test_the_comment_never_quotes_a_job_error(self, tree: Tree) -> None:
        tree.edit("tr-1")
        secret_row = "customer 4111-1111-1111-1111 failed cast"
        tree.job_results["tr-1"] = QueueJobFailedError(
            message=secret_row,
            status_code=0,
            error_code=ErrorCode.QUEUE_JOB_FAILED,
            details={"job_id": "job-bad"},
            failed_job={"id": "job-bad", "status": "error", "result": {"message": secret_row}},
        )

        result = tree.service().preview(tree.options())
        text = preview_markdown(result)

        assert "4111" not in text
        assert "see the job in Keboola" in text
        assert "job-bad" in text
        # The full message stays in --json and the terminal.
        assert result["jobs"][0]["message"] == secret_row

    def test_dry_run_markdown_lists_the_plan(self, tree: Tree) -> None:
        tree.client.list_dev_branches.return_value = [DEFAULT_BRANCH, OLD_PREVIEW]
        tree.edit("tr-1")

        text = preview_markdown(tree.service().preview(tree.options(dry_run=True)))

        assert "Dry run" in text
        assert "replacing: 900" in text
        assert f"`{TR}/tr-1`" in text

    def test_repository_identity(self, tmp_path: Path) -> None:
        repo = tmp_path / "r"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        with pytest.raises(KeboolaApiError) as exc_info:
            repo_identity(None, repo)
        assert exc_info.value.error_code == ErrorCode.INVALID_ARGUMENT
        subprocess.run(
            ["git", "remote", "add", "origin", "https://user:pw@github.com/acme/data.git"],
            cwd=repo,
            check=True,
        )
        assert repo_identity(None, repo) == "acme/data"
        subprocess.run(
            ["git", "remote", "set-url", "origin", "https://tok@git.example.com/acme/data"],
            cwd=repo,
            check=True,
        )
        assert repo_identity(None, repo) == "https://git.example.com/acme/data"
        assert repo_identity("x/y", repo) == "x/y"
        with pytest.raises(KeboolaApiError):
            repo_identity("has space", repo)


def test_required_output_check_has_stable_name() -> None:
    wf = _workflow("preview")
    assert wf["jobs"]["output-check"]["name"] == "kbagent-output-check"
    assert "labeled" not in wf["on"]["pull_request"]["types"]


def test_credential_guard_preview_checkout() -> None:
    from keboola_agent_cli.sync.ci_templates import CiTemplateParams
    from keboola_agent_cli.sync.ci_templates_preview import render_preview

    workflow = yaml.safe_load(render_preview(CiTemplateParams(".", "main", "1.5.0", "prod", "123")))
    assert workflow["jobs"]["preview"]["steps"][0]["with"]["fetch-depth"] == 0


def test_credential_guard_preview_copy(
    tree: Tree, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from keboola_agent_cli.services import _sync_credentials as c
    from tests.pr_mode_repo import git

    m = load_manifest(tree.root)
    m.pr_mode = True
    save_manifest(tree.root, m)
    git(tree.root, "init", "-q", "-b", "main")
    (tree.config_dir("ex-1") / "legacy.py").write_text("password='synthetic'")
    git(tree.root, "add", "-A")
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
        "base",
    )
    sha = git(tree.root, "rev-parse", "HEAD")
    source = tmp_path / "event.json"
    source.write_text(json.dumps({"pull_request": {"base": {"sha": sha}}}))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(source))
    tree.edit("tr-1")

    def guarded(alias: str, project_root: Path, **kwargs: Any) -> dict[str, Any]:
        with c.guard_push(project_root, "main", load_manifest(project_root)) as warnings:
            assert "legacy.py" in str(warnings)
            return tree._push(alias, project_root, **kwargs)

    tree.push_mock.side_effect = guarded
    assert tree.service().preview(tree.options())["status"] == "previewed"
