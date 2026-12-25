"""``sync push --change-description`` (#1065, W04) and the new push options on the CLI."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from helpers import setup_single_project
from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import CONFIG_FILENAME, CONFIG_YML_VERSION
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.permissions import PermissionPolicy
from keboola_agent_cli.services._sync_bindings import put_configuration_only
from keboola_agent_cli.services._sync_change_note import (
    CHANGE_DESCRIPTION_MAX_BYTES,
    change_note,
    clamp_change_description,
    create_note_kwargs,
    push_change_note,
)
from keboola_agent_cli.services.project_service import ProjectService
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import ManifestConfiguration, load_manifest, save_manifest

NOTE = "PR #42 abc1234 by jane: Move revenue to 06:00"
DEFAULT_UPDATE = "Updated via kbagent sync push"

# ---------------------------------------------------------------------------
# The scope and the length limit
# ---------------------------------------------------------------------------


class TestClamp:
    def test_short_text_is_kept(self) -> None:
        assert clamp_change_description(NOTE) == NOTE

    def test_long_ascii_keeps_the_start(self) -> None:
        text = "a" * (CHANGE_DESCRIPTION_MAX_BYTES + 10)
        clamped = clamp_change_description(text)
        assert clamped == "a" * CHANGE_DESCRIPTION_MAX_BYTES

    def test_never_splits_a_multibyte_character(self) -> None:
        # 3-byte characters: the limit falls inside one of them.
        text = "€" * (CHANGE_DESCRIPTION_MAX_BYTES // 3 + 5)
        clamped = clamp_change_description(text)
        encoded = clamped.encode("utf-8")
        assert len(encoded) <= CHANGE_DESCRIPTION_MAX_BYTES
        assert clamped == "€" * (CHANGE_DESCRIPTION_MAX_BYTES // 3)
        assert text.startswith(clamped)

    def test_whitespace_left_by_the_cut_is_removed(self) -> None:
        text = "a" * (CHANGE_DESCRIPTION_MAX_BYTES - 3) + "   tail that is cut off"
        assert clamp_change_description(text) == "a" * (CHANGE_DESCRIPTION_MAX_BYTES - 3)


def test_push_change_description_is_keyword_only() -> None:
    """The decorator reads it from kwargs, so a positional value must be impossible."""
    import inspect

    params = inspect.signature(SyncService.push).parameters
    assert params["change_description"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["activate_schedules"].kind is inspect.Parameter.KEYWORD_ONLY


class TestScope:
    def test_defaults_outside_a_push(self) -> None:
        assert change_note(DEFAULT_UPDATE) == DEFAULT_UPDATE
        assert create_note_kwargs() == {}

    def test_text_inside_the_scope_and_reset_after(self) -> None:
        with push_change_note(NOTE):
            assert change_note(DEFAULT_UPDATE) == NOTE
            assert create_note_kwargs() == {"change_description": NOTE}
        assert change_note(DEFAULT_UPDATE) == DEFAULT_UPDATE

    def test_reset_after_an_exception(self) -> None:
        with pytest.raises(RuntimeError), push_change_note(NOTE):
            raise RuntimeError("boom")
        assert create_note_kwargs() == {}

    def test_none_keeps_the_fixed_texts(self) -> None:
        with push_change_note(None):
            assert change_note(DEFAULT_UPDATE) == DEFAULT_UPDATE
            assert create_note_kwargs() == {}

    def test_link_recovery_put_carries_the_text(self) -> None:
        client = MagicMock()
        with push_change_note(NOTE):
            put_configuration_only(client, "keboola.flow", "f1", {"phases": []}, None)
        assert client.update_config.call_args.kwargs["change_description"] == NOTE
        put_configuration_only(client, "keboola.flow", "f1", {"phases": []}, None)
        assert client.update_config.call_args.kwargs["change_description"] == (
            "Remap linked config IDs via kbagent sync push"
        )


# ---------------------------------------------------------------------------
# push: updates and creates carry the text
# ---------------------------------------------------------------------------

VERIFY = TokenVerifyResponse(
    token_id="tok-001",
    token_description="kbagent-cli",
    project_id=258,
    project_name="Production",
    owner_name="My Org",
)
COMPONENTS = [
    {
        "id": "keboola.ex-http",
        "type": "extractor",
        "configurations": [
            {
                "id": "cfg-001",
                "name": "My HTTP Extractor",
                "description": "Fetches data",
                "configuration": {"parameters": {"baseUrl": "https://api.example.com"}},
                "rows": [],
            }
        ],
    }
]


def _ctx_mock() -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    return client


def _init(tmp_config_dir: Path, root: Path, components: list[dict[str, Any]]) -> ConfigStore:
    store = setup_single_project(tmp_config_dir)
    init_client = _ctx_mock()
    init_client.verify_token.return_value = VERIFY
    init_client.list_dev_branches.return_value = [{"id": 12345, "name": "Main", "isDefault": True}]
    SyncService(config_store=store, client_factory=lambda u, t: init_client).init_sync(
        alias="prod", project_root=root
    )
    pull_client = _ctx_mock()
    pull_client.list_components_with_configs.return_value = copy.deepcopy(components)
    SyncService(config_store=store, client_factory=lambda u, t: pull_client).pull(
        alias="prod", project_root=root
    )
    return store


def _edit_local(root: Path) -> None:
    config_file = next(root.rglob(CONFIG_FILENAME))
    data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    data["parameters"]["baseUrl"] = "https://changed.example.com"
    config_file.write_text(yaml.dump(data, default_flow_style=False), encoding="utf-8")


@pytest.mark.parametrize(("note", "expected"), [(NOTE, NOTE), (None, DEFAULT_UPDATE)])
def test_update_carries_the_text(
    tmp_config_dir: Path, tmp_path: Path, note: str | None, expected: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    store = _init(tmp_config_dir, root, COMPONENTS)
    _edit_local(root)
    client = _ctx_mock()
    client.list_components_with_configs.return_value = copy.deepcopy(COMPONENTS)
    client.update_config.return_value = {"id": "cfg-001"}

    svc = SyncService(config_store=store, client_factory=lambda u, t: client)
    result = svc.push(alias="prod", project_root=root, change_description=note)

    assert result["status"] == "pushed"
    assert client.update_config.call_args.kwargs["change_description"] == expected
    # The scope ends with the push.
    assert change_note(DEFAULT_UPDATE) == DEFAULT_UPDATE


@pytest.mark.parametrize("note", [NOTE, None])
def test_create_carries_the_text_only_when_given(
    tmp_config_dir: Path, tmp_path: Path, note: str | None
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    store = _init(tmp_config_dir, root, [])
    manifest = load_manifest(root)
    rel = "transformation/keboola.snowflake-transformation/01_stage"
    manifest.configurations.append(
        ManifestConfiguration(
            branchId=12345,
            componentId="keboola.snowflake-transformation",
            id="PLACEHOLDER-TX1",
            path=rel,
        )
    )
    save_manifest(root, manifest)
    config_dir = root / manifest.branches[0].path / rel
    config_dir.mkdir(parents=True)
    (config_dir / CONFIG_FILENAME).write_text(
        yaml.dump(
            {
                "version": CONFIG_YML_VERSION,
                "name": "01 Stage",
                "description": "",
                "parameters": {},
                "_keboola": {"component_id": "keboola.snowflake-transformation", "config_id": ""},
            }
        ),
        encoding="utf-8",
    )
    client = _ctx_mock()
    client.list_components_with_configs.return_value = []
    client.create_config.return_value = {"id": "999000111"}

    svc = SyncService(config_store=store, client_factory=lambda u, t: client)
    result = svc.push(alias="prod", project_root=root, change_description=note)

    assert result["created"] == 1
    kwargs = client.create_config.call_args.kwargs
    if note is None:
        assert "change_description" not in kwargs
    else:
        assert kwargs["change_description"] == note


def test_create_config_client_sends_the_field() -> None:
    from keboola_agent_cli.client import KeboolaClient

    client = KeboolaClient("https://connection.keboola.com", "901-xxx")
    with patch.object(client, "_request") as request:
        request.return_value.json.return_value = {"id": "1"}
        client.create_config("c", "n", {}, change_description=NOTE)
        assert request.call_args.kwargs["data"]["changeDescription"] == NOTE
        client.create_config("c", "n", {})
        assert "changeDescription" not in request.call_args.kwargs["data"]
        client.create_config_row("c", "1", "r", {}, change_description=NOTE)
        assert request.call_args.kwargs["data"]["changeDescription"] == NOTE
    client.close()


# ---------------------------------------------------------------------------
# CLI: the options reach the service; bad values exit 2
# ---------------------------------------------------------------------------

runner = CliRunner()


class Invoked(NamedTuple):
    exit_code: int
    output: str
    sync: MagicMock


def _invoke(
    tmp_path: Path,
    *args: str,
    push_error: Exception | None = None,
    deny: list[str] | None = None,
) -> Invoked:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    store = ConfigStore(config_dir=config_dir)
    store.add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token="901-55555-fakeTestTokenDoNotUseXXXXXXXX",
            project_name="prod",
            project_id=1234,
        ),
    )
    if deny:
        config = store.load()
        config.permissions = PermissionPolicy(mode="allow", deny=deny)
        store.save(config)
    sync = MagicMock()
    if push_error is not None:
        sync.push.side_effect = push_error
    sync.push.return_value = {
        "status": "no_changes",
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "errors": [],
    }
    with (
        patch("keboola_agent_cli.cli.ConfigStore") as MockStore,
        patch("keboola_agent_cli.cli.ProjectService") as MockProj,
        patch("keboola_agent_cli.cli.SyncService") as MockSync,
    ):
        MockStore.return_value = store
        MockProj.return_value = ProjectService(config_store=store)
        MockSync.return_value = sync
        result = runner.invoke(
            app,
            [
                "--json",
                "--config-dir",
                str(config_dir),
                "sync",
                "push",
                "--project",
                "prod",
                "--directory",
                str(tmp_path),
                *args,
            ],
        )
    return Invoked(result.exit_code, result.output, sync)


class TestCli:
    def test_defaults_reach_the_service_unchanged(self, tmp_path: Path) -> None:
        run = _invoke(tmp_path)
        assert run.exit_code == 0, run.output
        kwargs = run.sync.push.call_args.kwargs
        assert kwargs["change_description"] is None
        assert kwargs["activate_schedules"] is False

    def test_activate_schedules_flag(self, tmp_path: Path) -> None:
        run = _invoke(tmp_path, "--activate-schedules")
        assert run.exit_code == 0, run.output
        assert run.sync.push.call_args.kwargs["activate_schedules"] is True

    def test_no_activate_schedules_does_not_exist(self, tmp_path: Path) -> None:
        """The option is always explicit: there is no default to turn off."""
        run = _invoke(tmp_path, "--no-activate-schedules")
        assert run.exit_code == 2
        run.sync.push.assert_not_called()

    def test_dev_branch_refusal_exits_2(self, tmp_path: Path) -> None:
        refusal = KeboolaApiError(
            "--activate-schedules works only for a push to the production branch",
            status_code=400,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        run = _invoke(tmp_path, "--activate-schedules", "--branch", "999", push_error=refusal)
        assert run.exit_code == 2, run.output
        assert "INVALID_ARGUMENT" in run.output

    @pytest.mark.parametrize("denied", ["flow.schedule", "flow.*"])
    def test_policy_denying_flow_schedule_blocks_activation(
        self, tmp_path: Path, denied: str
    ) -> None:
        run = _invoke(tmp_path, "--activate-schedules", "--dry-run", deny=[denied])
        assert run.exit_code == 6, run.output
        run.sync.push.assert_not_called()

    def test_policy_denying_flow_schedule_leaves_a_plain_push(self, tmp_path: Path) -> None:
        run = _invoke(tmp_path, deny=["flow.schedule"])
        assert run.exit_code == 0, run.output
        run.sync.push.assert_called_once()

    def test_inline_text(self, tmp_path: Path) -> None:
        run = _invoke(tmp_path, "--change-description", NOTE)
        assert run.exit_code == 0, run.output
        assert run.sync.push.call_args.kwargs["change_description"] == NOTE

    def test_text_from_a_file_is_stripped(self, tmp_path: Path) -> None:
        note_file = tmp_path / "note.txt"
        note_file.write_text(f"{NOTE}\n", encoding="utf-8")
        run = _invoke(tmp_path, "--change-description-file", str(note_file))
        assert run.exit_code == 0, run.output
        assert run.sync.push.call_args.kwargs["change_description"] == NOTE

    @pytest.mark.parametrize("value", ["", "   "])
    def test_blank_text_is_refused(self, tmp_path: Path, value: str) -> None:
        run = _invoke(tmp_path, "--change-description", value)
        assert run.exit_code == 2
        run.sync.push.assert_not_called()

    def test_empty_file_is_refused(self, tmp_path: Path) -> None:
        note_file = tmp_path / "note.txt"
        note_file.write_text("\n", encoding="utf-8")
        run = _invoke(tmp_path, "--change-description-file", str(note_file))
        assert run.exit_code == 2
        run.sync.push.assert_not_called()

    def test_both_forms_are_refused(self, tmp_path: Path) -> None:
        note_file = tmp_path / "note.txt"
        note_file.write_text(NOTE, encoding="utf-8")
        run = _invoke(
            tmp_path, "--change-description", NOTE, "--change-description-file", str(note_file)
        )
        assert run.exit_code == 2
        run.sync.push.assert_not_called()

    def test_at_file_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "note.txt").write_text(NOTE, encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        run = _invoke(tmp_path, "--change-description", "@note.txt")
        assert run.exit_code == 2
        run.sync.push.assert_not_called()

    def test_all_projects_passes_both_options(self, tmp_path: Path) -> None:
        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        store = ConfigStore(config_dir=config_dir)
        store.add_project(
            "prod",
            ProjectConfig(
                stack_url="https://connection.keboola.com",
                token="901-55555-fakeTestTokenDoNotUseXXXXXXXX",
                project_name="prod",
                project_id=1234,
            ),
        )
        sync = MagicMock()
        sync.push_all.return_value = {"results": {}, "summary": {}, "skipped": []}
        with (
            patch("keboola_agent_cli.cli.ConfigStore") as MockStore,
            patch("keboola_agent_cli.cli.ProjectService") as MockProj,
            patch("keboola_agent_cli.cli.SyncService") as MockSync,
        ):
            MockStore.return_value = store
            MockProj.return_value = ProjectService(config_store=store)
            MockSync.return_value = sync
            runner.invoke(
                app,
                [
                    "--json",
                    "--config-dir",
                    str(config_dir),
                    "sync",
                    "push",
                    "--all-projects",
                    "--directory",
                    str(tmp_path),
                    "--change-description",
                    NOTE,
                    "--activate-schedules",
                ],
            )
        kwargs = sync.push_all.call_args.kwargs
        assert kwargs["change_description"] == NOTE
        assert kwargs["activate_schedules"] is True


def test_data_app_first_version_cannot_carry_the_text() -> None:
    """POST /v2/apps takes no changeDescription: the push says so in warnings[]."""
    from keboola_agent_cli.services._sync_data_app import first_version_note_warning

    assert first_version_note_warning("app/keboola.data-apps/x") is None
    with push_change_note(NOTE):
        warning = first_version_note_warning("app/keboola.data-apps/x")
    assert warning is not None
    assert warning["change_type"] == "change_description_first_version"
    assert warning["config_path"] == "app/keboola.data-apps/x"
