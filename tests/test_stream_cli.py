"""CLI tests for the `kbagent stream` command group."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services.stream_service import StreamService

STACK_URL = "https://connection.keboola.com"
TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
ALIAS = "padak"

runner = CliRunner()


def _seed(config_dir: Path) -> None:
    store = ConfigStore(config_dir=config_dir)
    store.add_project(
        ALIAS,
        ProjectConfig(stack_url=STACK_URL, token=TOKEN, project_name="Padak 2.0", project_id=10539),
    )


def _invoke(
    config_dir: Path, svc: MagicMock | StreamService, args: list[str], input_text: str | None = None
):
    with patch("keboola_agent_cli.cli.StreamService", return_value=svc):
        return runner.invoke(app, ["--config-dir", str(config_dir), *args], input=input_text)


class TestList:
    def test_json(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.list_sources.return_value = {
            "alias": ALIAS,
            "branch_id": "default",
            "sources": [
                {"source_id": "s1", "name": "s1", "type": "otlp", "base_endpoint": "https://x"}
            ],
        }
        result = _invoke(config_dir, svc, ["--json", "stream", "list", "--project", ALIAS])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["sources"][0]["source_id"] == "s1"
        svc.list_sources.assert_called_once_with(alias=ALIAS, branch_id=None)

    def test_human_empty(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.list_sources.return_value = {"alias": ALIAS, "branch_id": "default", "sources": []}
        result = _invoke(config_dir, svc, ["stream", "list", "--project", ALIAS])
        assert result.exit_code == 0
        assert "No Data Streams sources" in result.output


class TestCreate:
    @pytest.mark.parametrize("reveal", [False, True])
    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize("command", ["detail", "create-source"])
    def test_real_http_shape_secret_output(self, tmp_path, reveal, json_mode, command) -> None:
        _seed(tmp_path)
        secret = "http-secret-test-value"
        client = MagicMock()
        client.get_source.return_value = {
            "sourceId": "http",
            "name": "http",
            "type": "http",
            "http": {"url": f"https://stream-in.test/http/{secret}"},
        }
        client.list_sources.return_value = {"sources": [client.get_source.return_value]}
        client.list_sinks.return_value = {"sinks": []}
        client.wait_for_task.return_value = {"outputs": {"sourceId": "http"}}
        service = StreamService(ConfigStore(config_dir=tmp_path), MagicMock(return_value=client))
        args = ["stream", command, "--project", ALIAS, "--name", "http"]
        if command == "create-source":
            args += ["--type", "http"]
        if reveal:
            args += ["--reveal"]
        if json_mode:
            args.insert(0, "--json")
        result = _invoke(tmp_path, service, args)
        assert result.exit_code == 0, result.output
        assert (secret in result.output) is reveal
        if json_mode:
            data = json.loads(result.output)["data"]
            assert (secret in data["endpoint"]) is reveal
            assert (secret in data["source"]["http"]["url"]) is reveal

    @pytest.mark.parametrize("has_sink", [False, True])
    def test_http_if_not_exists_without_table_id(self, tmp_path, has_sink) -> None:
        _seed(tmp_path)
        client = MagicMock()
        client.list_sources.return_value = {"sources": [{"sourceId": "http", "type": "http"}]}
        client.list_sinks.return_value = {
            "sinks": [{"table": {"tableId": "in.c-custom.events"}}] if has_sink else []
        }
        service = StreamService(ConfigStore(config_dir=tmp_path), MagicMock(return_value=client))
        result = _invoke(
            tmp_path,
            service,
            [
                "--json",
                "stream",
                "create-source",
                "--project",
                ALIAS,
                "--name",
                "http",
                "--type",
                "http",
                "--if-not-exists",
            ],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["status"] == "skipped"
        client.create_source.assert_not_called()
        if has_sink:
            client.create_sink.assert_not_called()
        else:
            client.create_sink.assert_called_once()
            assert client.create_sink.call_args.kwargs["table_id"] == "in.c-data-stream-http.events"

    def test_http_existing_sink_destination_conflict(self, tmp_path) -> None:
        _seed(tmp_path)
        client = MagicMock()
        client.list_sources.return_value = {"sources": [{"sourceId": "http", "type": "http"}]}
        client.list_sinks.return_value = {
            "sinks": [
                {"table": {"tableId": "in.c-existing.events"}},
                {"table": {"tableId": "in.c-other.events"}},
            ]
        }
        service = StreamService(ConfigStore(config_dir=tmp_path), MagicMock(return_value=client))
        result = _invoke(
            tmp_path,
            service,
            [
                "--json",
                "stream",
                "create-source",
                "--project",
                ALIAS,
                "--name",
                "http",
                "--type",
                "http",
                "--if-not-exists",
                "--table-id",
                "in.c-new.events",
            ],
        )
        assert result.exit_code == 2, result.output
        error = json.loads(result.output)["error"]
        assert error["code"] == "INVALID_ARGUMENT"
        assert "in.c-existing.events" in error["message"]
        assert "in.c-other.events" in error["message"]
        client.create_sink.assert_not_called()
        client.create_source.assert_not_called()

    def test_create_json(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.create_source.return_value = {
            "status": "created",
            "source_id": "s1",
            "name": "s1",
            "type": "otlp",
            "endpoint": "https://stream-in/.../***",
            "secret_revealed": False,
        }
        result = _invoke(
            config_dir,
            svc,
            ["--json", "stream", "create-source", "--project", ALIAS, "--name", "s1"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["status"] == "created"
        svc.create_source.assert_called_once_with(
            alias=ALIAS,
            name="s1",
            source_type="otlp",
            branch_id=None,
            if_not_exists=False,
            reveal=False,
            provision_sinks=True,
            table_id=None,
            columns=None,
        )

    def test_no_sinks_flag(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.create_source.return_value = {"status": "created", "source_id": "s1"}
        result = _invoke(
            config_dir,
            svc,
            ["--json", "stream", "create-source", "--project", ALIAS, "--name", "s1", "--no-sinks"],
        )
        assert result.exit_code == 0, result.output
        assert svc.create_source.call_args.kwargs["provision_sinks"] is False

    def test_invalid_type_rejected(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        result = _invoke(
            config_dir,
            svc,
            ["stream", "create-source", "--project", ALIAS, "--name", "s1", "--type", "bogus"],
        )
        assert result.exit_code == 2

    def test_http_columns_file(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        columns = [{"name": "user_id", "type": "path", "path": "user.id"}]
        path = tmp_path / "columns.json"
        path.write_text(json.dumps(columns))
        svc = MagicMock()
        svc.create_source.return_value = {"status": "created", "source_id": "s1"}
        result = _invoke(
            config_dir,
            svc,
            [
                "--json",
                "stream",
                "create-source",
                "--project",
                ALIAS,
                "--name",
                "s1",
                "--type",
                "http",
                "--table-id",
                "in.c-test.events",
                "--columns-file",
                str(path),
            ],
        )
        assert result.exit_code == 0, result.output
        assert svc.create_source.call_args.kwargs["columns"] == columns
        assert svc.create_source.call_args.kwargs["table_id"] == "in.c-test.events"

    @pytest.mark.parametrize(
        "args",
        [
            ["--columns", "not-json"],
            ["--columns", "[]", "--columns-file", "unused.json"],
            ["--type", "otlp", "--table-id", "in.c-test.events"],
            ["--type", "otlp", "--columns", "[]"],
            ["--no-sinks", "--table-id", "in.c-test.events"],
            ["--no-sinks", "--columns", "[]"],
            ["--table-id", ""],
            ["--table-id", " "],
            ["--columns", "{}"],
            ["--columns", "[1]"],
            ["--columns", '[{"name":"x","type":"bad"}]'],
            ["--columns", '[{"type":"body"}]'],
            ["--columns", '[{"name":" ","type":"body"}]'],
        ],
    )
    def test_invalid_columns_input(self, tmp_path: Path, args) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        result = _invoke(
            config_dir,
            svc,
            [
                "--json",
                "stream",
                "create-source",
                "--project",
                ALIAS,
                "--name",
                "s1",
                *([] if "--type" in args else ["--type", "http"]),
                *args,
            ],
        )
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["error"]["code"] == "INVALID_ARGUMENT"
        svc.create_source.assert_not_called()

    def test_service_value_error_is_not_an_option_error(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.create_source.side_effect = ValueError("service failure")
        result = _invoke(
            config_dir,
            svc,
            ["--json", "stream", "create-source", "--project", ALIAS, "--name", "s1"],
        )
        assert result.exit_code != 2
        svc.create_source.assert_called_once()


class TestDetail:
    def test_detail_masked_json(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.get_source_detail.return_value = {
            "source_id": "s1",
            "endpoint": "https://x/***",
            "secret_revealed": False,
            "signal_endpoints": {},
            "destination": {},
        }
        result = _invoke(
            config_dir, svc, ["--json", "stream", "detail", "--source-id", "s1", "--project", ALIAS]
        )
        assert result.exit_code == 0, result.output
        svc.get_source_detail.assert_called_once_with(
            alias=ALIAS, source_id="s1", name=None, branch_id=None, reveal=False
        )

    def test_detail_reveal_flag(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.get_source_detail.return_value = {"source_id": "s1", "secret_revealed": True}
        _invoke(
            config_dir,
            svc,
            ["--json", "stream", "detail", "--project", ALIAS, "--name", "s1", "--reveal"],
        )
        svc.get_source_detail.assert_called_once_with(
            alias=ALIAS, source_id=None, name="s1", branch_id=None, reveal=True
        )


class TestDelete:
    def test_dry_run(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.delete_source.return_value = {
            "status": "dry_run",
            "source_id": "s1",
            "branch_id": "default",
        }
        result = _invoke(
            config_dir,
            svc,
            ["--json", "stream", "delete", "--source-id", "s1", "--project", ALIAS, "--dry-run"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["status"] == "dry_run"

    @pytest.mark.usefixtures("interactive_terminal")
    def test_confirm_abort(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        result = _invoke(
            config_dir,
            svc,
            ["stream", "delete", "--source-id", "s1", "--project", ALIAS],
            input_text="n\n",
        )
        assert result.exit_code == 0
        assert "Aborted" in result.output
        svc.delete_source.assert_not_called()

    def test_yes_skips_confirm(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.delete_source.return_value = {
            "status": "deleted",
            "source_id": "s1",
            "branch_id": "default",
        }
        result = _invoke(
            config_dir, svc, ["stream", "delete", "--source-id", "s1", "--project", ALIAS, "--yes"]
        )
        assert result.exit_code == 0
        svc.delete_source.assert_called_once_with(
            alias=ALIAS, source_id="s1", branch_id=None, dry_run=False
        )

    def test_api_error_exit_code(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "c"
        config_dir.mkdir()
        _seed(config_dir)
        svc = MagicMock()
        svc.list_sources.side_effect = KeboolaApiError(
            message="boom", status_code=500, error_code="API_ERROR"
        )
        result = _invoke(config_dir, svc, ["--json", "stream", "list", "--project", ALIAS])
        assert result.exit_code == 1
        assert json.loads(result.output)["status"] == "error"
