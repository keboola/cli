"""``sync push --activate-schedules`` (#1065, W03).

Unit tests drive :class:`ScheduleSync` with mocked Storage and Scheduler
clients; the push tests run a real init + pull + push against mocks.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from helpers import setup_single_project
from keboola_agent_cli.constants import CONFIG_FILENAME
from keboola_agent_cli.errors import ErrorCode, KeboolaApiError
from keboola_agent_cli.models import TokenVerifyResponse
from keboola_agent_cli.services._sync_schedules import (
    ActivationLog,
    ScheduleSync,
    prepare_schedule_sync,
    schedule_state,
)
from keboola_agent_cli.services.sync_service import SyncService
from keboola_agent_cli.sync.manifest import Manifest, load_manifest, save_manifest

SCHED = "keboola.scheduler"
PROD_ID = 12345
DEV_ID = 99999


def _ctx_mock() -> MagicMock:
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    return client


def _sched_cfg(config_id: str, name: str, state: str | None) -> dict[str, Any]:
    schedule: dict[str, Any] = {"cronTab": "0 6 * * *", "timezone": "UTC"}
    if state is not None:
        schedule["state"] = state
    return {
        "id": config_id,
        "name": name,
        "description": "",
        "configuration": {
            "schedule": schedule,
            "target": {"componentId": "keboola.flow", "configurationId": "f1", "mode": "run"},
        },
        "rows": [],
    }


def _manifest(
    entries: list[tuple[str, str, str, int]],
    *,
    pr_mode: bool = False,
    ignored: list[str] | None = None,
    branches: list[dict[str, Any]] | None = None,
) -> Manifest:
    """A manifest with production (12345, ``main``) and one dev branch."""
    return Manifest.model_validate(
        {
            "project": {"id": 258, "apiHost": "connection.keboola.com"},
            "naming": {},
            "prMode": pr_mode,
            "ignoredComponents": ignored or [],
            "branches": branches
            or [{"id": PROD_ID, "path": "main"}, {"id": DEV_ID, "path": "feature"}],
            "configurations": [
                {"branchId": branch, "componentId": comp, "id": cid, "path": path}
                for comp, cid, path, branch in entries
            ],
        }
    )


MARK = "schedule_activation_pending"


def _mark(manifest: Manifest, *ids: str) -> Manifest:
    """Mark the scheduler configs *ids* (all when none given) as waiting for activation."""
    for entry in manifest.configurations:
        if entry.component_id == SCHED and (not ids or entry.id in ids):
            entry.metadata[MARK] = True
    return manifest


def _marked(manifest: Manifest) -> set[str]:
    return {e.id for e in manifest.configurations if e.metadata.get(MARK)}


class _Env:
    """A SyncService with mocked Storage + Scheduler clients and call counters."""

    def __init__(self, tmp_config_dir: Path) -> None:
        self.storage = _ctx_mock()
        # Storage names the default branch (the production check reads it).
        self.storage.list_dev_branches.return_value = [
            {"id": PROD_ID, "isDefault": True},
            {"id": DEV_ID, "isDefault": False},
        ]
        self.scheduler = _ctx_mock()
        # GET /schedules: only sch-1 is registered before the push.
        self.scheduler.list_schedules.return_value = [{"id": "s1", "configurationId": "sch-1"}]
        self.storage_built = 0
        self.scheduler_built = 0

        def storage_factory(url: str, token: str) -> MagicMock:
            self.storage_built += 1
            return self.storage

        def scheduler_factory(url: str, token: str) -> MagicMock:
            self.scheduler_built += 1
            return self.scheduler

        self.service = SyncService(
            config_store=setup_single_project(tmp_config_dir),
            client_factory=storage_factory,
            scheduler_client_factory=scheduler_factory,
        )

    def sync(self, branch_id: int | None = PROD_ID) -> ScheduleSync:
        return ScheduleSync(service=self.service, alias="prod", branch_id=branch_id)


# ---------------------------------------------------------------------------
# prepare_schedule_sync: who turns it on, and the production-only rule
# ---------------------------------------------------------------------------


class TestPrepare:
    def test_off_without_the_flag(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        assert prepare_schedule_sync(env.service, "prod", _manifest([]), PROD_ID, False) is None

    def test_pr_mode_does_not_turn_it_on(self, tmp_config_dir: Path) -> None:
        """Spec S8: a wider effect is explicit; ``prMode: true`` changes no push default."""
        env = _Env(tmp_config_dir)
        manifest = _manifest([], pr_mode=True)
        assert prepare_schedule_sync(env.service, "prod", manifest, None, False) is None
        assert env.storage_built == 0

    @pytest.mark.parametrize("branch_id", [None, 0, PROD_ID])
    def test_explicit_flag_on_production(self, tmp_config_dir: Path, branch_id: int | None) -> None:
        env = _Env(tmp_config_dir)
        sync = prepare_schedule_sync(env.service, "prod", _manifest([]), branch_id, True)
        assert isinstance(sync, ScheduleSync)

    def test_explicit_flag_on_dev_branch_is_refused(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        with pytest.raises(KeboolaApiError) as excinfo:
            prepare_schedule_sync(env.service, "prod", _manifest([]), DEV_ID, True)
        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert str(DEV_ID) in excinfo.value.message

    def test_dev_branch_first_in_the_manifest_is_still_refused(self, tmp_config_dir: Path) -> None:
        """A ``sync clone --branch`` tree lists the dev branch first; the API decides."""
        env = _Env(tmp_config_dir)
        manifest = _manifest([], branches=[{"id": DEV_ID, "path": "main"}])
        with pytest.raises(KeboolaApiError) as excinfo:
            prepare_schedule_sync(env.service, "prod", manifest, DEV_ID, True)
        assert excinfo.value.error_code == ErrorCode.INVALID_ARGUMENT
        env.storage.list_dev_branches.assert_called_once()

    def test_production_needs_no_branch_listing(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        assert prepare_schedule_sync(env.service, "prod", _manifest([]), None, True) is not None
        assert env.storage_built == 0


def test_the_apply_record_gets_the_ids_before_the_update(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    env = _Env(tmp_config_dir)
    manifest = _manifest([(SCHED, "sch-1", "s/a", PROD_ID), (SCHED, "sch-2", "s/b", PROD_ID)])
    recorded: list[list[str]] = []
    changes = [{"change_type": "modified", "component_id": SCHED, "config_id": "sch-2"}]
    env.sync().begin(manifest, changes, tmp_path, ActivationLog(recorded.append))
    assert recorded == [["sch-2"]]
    assert _marked(load_manifest(tmp_path)) == {"sch-2"}


def test_an_adopted_schedule_is_marked(tmp_config_dir: Path) -> None:
    """`sync recover`: the next push adopts the created schedule, and activates it."""
    env = _Env(tmp_config_dir)
    manifest = _manifest([(SCHED, "sch-9", "s/new", PROD_ID)])
    adopted: dict[str, Any] = {"change_type": "added", "component_id": SCHED, "config_id": "sch-9"}
    adopted |= {"path": "s/new", "adopted_pending": True}
    assert env.sync().mark_written(manifest, [adopted], []) is True
    assert _marked(manifest) == {"sch-9"}


def test_schedule_state_reads_the_body_defensively() -> None:
    assert schedule_state({"schedule": {"state": "enabled"}}) == "enabled"
    assert schedule_state({"schedule": {}}) == ""
    assert schedule_state({"schedule": "x"}) == ""
    assert schedule_state(None) == ""


# ---------------------------------------------------------------------------
# reconcile: the real run, by Storage state
# ---------------------------------------------------------------------------


class TestReconcile:
    def _tracked(self) -> Manifest:
        return _mark(
            _manifest(
                [
                    (SCHED, "sch-1", "other/keboola.scheduler/a", PROD_ID),
                    (SCHED, "sch-2", "other/keboola.scheduler/b", PROD_ID),
                    (SCHED, "sch-gone", "other/keboola.scheduler/c", PROD_ID),
                    (SCHED, "sch-dev", "other/keboola.scheduler/d", DEV_ID),
                    ("keboola.flow", "f1", "flow/keboola.flow/f", PROD_ID),
                ]
            )
        )

    def test_an_unmarked_schedule_is_left_alone(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Untouched", "enabled"),
        ]
        manifest = self._tracked()
        for entry in manifest.configurations:
            entry.metadata.pop(MARK, None)
        _mark(manifest, "sch-1")
        result: dict[str, Any] = {"errors": []}
        assert env.sync().reconcile(result, manifest) is True
        env.scheduler.activate_schedule.assert_called_once_with("sch-1")
        assert _marked(manifest) == set()

    def test_every_marked_schedule_is_activated_whatever_its_state(
        self, tmp_config_dir: Path
    ) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Paused", "disabled"),
            _sched_cfg("sch-untracked", "UI only", "enabled"),
            _sched_cfg("sch-dev", "Dev", "enabled"),
        ]
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())

        env.storage.list_component_configs.assert_called_once_with(SCHED, branch_id=PROD_ID)
        # A disabled config is activated too: the service applies its state (a pause).
        assert [c.args[0] for c in env.scheduler.activate_schedule.call_args_list] == [
            "sch-1",
            "sch-2",
        ]
        env.scheduler.remove_schedule.assert_not_called()
        assert result["schedules_activated"] == [
            {
                "config_id": "sch-1",
                "name": "Nightly",
                "state": "enabled",
                "registration": "existing",
            },
            {"config_id": "sch-2", "name": "Paused", "state": "disabled", "registration": "new"},
        ]
        assert result["schedules_deregistered"] == []
        assert result["schedules_summary"] == {
            "new": 1,
            "already_registered": 1,
            "unknown": 0,
            "deregistered": 0,
        }
        assert result["errors"] == []
        assert "warnings" not in result

    @pytest.mark.parametrize(
        "listing",
        [
            KeboolaApiError("boom", status_code=500, error_code=ErrorCode.API_ERROR),
            {"not": "a list"},
            [{"configurationId": f"c{i}"} for i in range(1000)],
        ],
        ids=["read-failed", "not-a-list", "full-page"],
    )
    def test_unknown_registrations_warn_but_still_activate(
        self, tmp_config_dir: Path, listing: Any
    ) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [_sched_cfg("sch-1", "N", "enabled")]
        if isinstance(listing, Exception):
            env.scheduler.list_schedules.side_effect = listing
        else:
            env.scheduler.list_schedules.return_value = listing
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())

        env.scheduler.activate_schedule.assert_called_once_with("sch-1")
        assert result["schedules_activated"][0]["registration"] == "unknown"
        assert result["schedules_summary"]["unknown"] == 1
        assert [w["code"] for w in result["warnings"]] == ["SCHEDULE_LIST_UNAVAILABLE"]
        assert result["errors"] == []

    def test_activation_failure_is_an_error_and_the_rest_continue(
        self, tmp_config_dir: Path
    ) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Paused", "disabled"),
        ]
        env.scheduler.activate_schedule.side_effect = [
            KeboolaApiError("no privilege", status_code=403, error_code=ErrorCode.ACCESS_DENIED),
            {"id": "s2"},
        ]
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())

        assert [e["config_id"] for e in result["schedules_activated"]] == ["sch-2"]
        assert len(result["errors"]) == 1
        error = result["errors"][0]
        assert error["change_type"] == "schedule_activation"
        assert error["component_id"] == SCHED
        assert error["config_id"] == "sch-1"
        assert error["error_code"] == str(ErrorCode.ACCESS_DENIED)

    def test_a_failed_activation_stays_marked_and_only_it_is_retried(
        self, tmp_config_dir: Path
    ) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Paused", "disabled"),
        ]
        env.scheduler.activate_schedule.side_effect = [
            KeboolaApiError("boom", status_code=500, error_code=ErrorCode.API_ERROR),
            {"id": "s2"},
        ]
        manifest = self._tracked()
        first: dict[str, Any] = {"errors": []}
        env.sync().reconcile(first, manifest)
        assert [e["config_id"] for e in first["errors"]] == ["sch-1"]
        assert "sch-1" in _marked(manifest) and "sch-2" not in _marked(manifest)

        env.scheduler.activate_schedule.side_effect = None
        second: dict[str, Any] = {"errors": []}
        env.sync().reconcile(second, manifest)
        assert second["errors"] == []
        assert [e["config_id"] for e in second["schedules_activated"]] == ["sch-1"]

    def test_a_refused_token_is_told_which_role_it_needs(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [_sched_cfg("sch-1", "N", "enabled")]
        env.scheduler.activate_schedule.side_effect = KeboolaApiError(
            'Role "none" is insufficient for this operation.',
            status_code=403,
            error_code=ErrorCode.ACCESS_DENIED,
        )
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())
        assert "project role is admin or share" in result["errors"][0]["message"]

    def test_malformed_answer_is_an_error_not_a_crash(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [_sched_cfg("sch-1", "N", "enabled")]
        env.scheduler.activate_schedule.side_effect = ValueError("Expecting value")
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())
        assert [e["config_id"] for e in result["errors"]] == ["sch-1"]

    def test_failed_target_backfill_holds_the_schedule(self, tmp_config_dir: Path) -> None:
        """A schedule whose new target id could not be linked this push is not activated."""
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Paused", "disabled"),
        ]
        link_error = {
            "change_type": "schedule_target_link",
            "error_code": "API_ERROR",
            "component_id": SCHED,
            "config_id": "sch-1",
            "message": "PUT failed",
        }
        result: dict[str, Any] = {"errors": [link_error]}
        env.sync().reconcile(result, self._tracked())

        env.scheduler.activate_schedule.assert_called_once_with("sch-2")
        held = [e for e in result["errors"] if e["change_type"] == "schedule_activation"]
        assert [e["config_id"] for e in held] == ["sch-1"]
        assert held[0]["error_code"] == str(ErrorCode.LINK_UNRESOLVED)
        assert [e["config_id"] for e in result["schedules_activated"]] == ["sch-2"]

    def test_pending_target_link_holds_the_schedule(self, tmp_config_dir: Path) -> None:
        """``link_pending`` left by an earlier push: still not activated."""
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.return_value = [_sched_cfg("sch-1", "N", "enabled")]
        manifest = self._tracked()
        entry = next(c for c in manifest.configurations if c.id == "sch-1")
        entry.metadata["link_pending"] = True
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, manifest)

        env.scheduler.activate_schedule.assert_not_called()
        assert [e["config_id"] for e in result["errors"]] == ["sch-1"]

    def test_listing_failure_is_one_error_and_nothing_is_activated(
        self, tmp_config_dir: Path
    ) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.side_effect = KeboolaApiError(
            "boom", status_code=500, error_code=ErrorCode.API_ERROR
        )
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())
        assert env.scheduler_built == 0
        assert [e["config_id"] for e in result["errors"]] == ["*"]
        assert result["schedules_activated"] == []

    def test_no_scheduler_component_means_nothing_to_do(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.storage.list_component_configs.side_effect = KeboolaApiError(
            "no component", status_code=404, error_code=ErrorCode.NOT_FOUND
        )
        result: dict[str, Any] = {"errors": []}
        env.sync().reconcile(result, self._tracked())
        assert result["errors"] == []
        assert env.scheduler_built == 0

    def test_ignored_scheduler_component_is_left_alone(self, tmp_config_dir: Path) -> None:
        """Same scope as diff: an ignored keboola.scheduler is neither activated nor listed."""
        env = _Env(tmp_config_dir)
        manifest = _mark(
            _manifest([(SCHED, "sch-1", "other/keboola.scheduler/a", PROD_ID)], ignored=[SCHED])
        )
        result: dict[str, Any] = {"errors": []}
        sync = prepare_schedule_sync(env.service, "prod", manifest, None, True)
        assert sync is not None
        sync.reconcile(result, manifest)
        sync.deregister_before_delete(
            {"change_type": "deleted", "component_id": SCHED, "config_id": "sch-1"}
        )
        assert env.storage_built == 0
        assert env.scheduler_built == 0
        assert result["schedules_activated"] == []
        assert result["schedules_deregistered"] == []

    def test_tree_without_schedules_makes_no_call(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        result: dict[str, Any] = {}
        env.sync().reconcile(result, _manifest([("keboola.flow", "f1", "f", PROD_ID)]))
        assert env.storage_built == 0
        assert env.scheduler_built == 0
        assert result["errors"] == []
        assert result["schedules_activated"] == []
        assert result["schedules_summary"] == {
            "new": 0,
            "already_registered": 0,
            "unknown": 0,
            "deregistered": 0,
        }


# ---------------------------------------------------------------------------
# deregister_before_delete: the --force delete of a scheduler config
# ---------------------------------------------------------------------------


class TestDeregisterBeforeDelete:
    def _change(self, component_id: str = SCHED, **extra: Any) -> dict[str, Any]:
        return {
            "change_type": "deleted",
            "component_id": component_id,
            "config_id": "sch-9",
            "config_name": "Nightly",
            **extra,
        }

    def test_other_components_are_left_alone(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        sync = env.sync()
        sync.deregister_before_delete(self._change("keboola.flow"))
        sync.deregister_before_delete(self._change(is_row=True))
        assert env.scheduler_built == 0

    def test_scheduler_config_is_deregistered(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        sync = env.sync()
        sync.deregister_before_delete(self._change())
        env.scheduler.remove_schedule.assert_called_once_with("sch-9")
        assert sync.deregistered == [{"config_id": "sch-9", "name": "Nightly", "reason": "deleted"}]

    def test_not_registered_is_fine(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.scheduler.remove_schedule.side_effect = KeboolaApiError(
            "nf", status_code=404, error_code=ErrorCode.NOT_FOUND
        )
        env.sync().deregister_before_delete(self._change())

    def test_refusal_stops_the_delete(self, tmp_config_dir: Path) -> None:
        env = _Env(tmp_config_dir)
        env.scheduler.remove_schedule.side_effect = KeboolaApiError(
            "denied", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )
        sync = env.sync()
        with pytest.raises(KeboolaApiError) as excinfo:
            sync.deregister_before_delete(self._change())
        assert excinfo.value.error_code == ErrorCode.ACCESS_DENIED
        assert "not deleted" in excinfo.value.message
        assert sync.deregistered == []


# ---------------------------------------------------------------------------
# preview: the dry run reads the local files
# ---------------------------------------------------------------------------


def _write_local(tree: Path, rel: str, name: str, state: str) -> None:
    config_dir = tree / rel
    config_dir.mkdir(parents=True)
    body = {
        "version": 2,
        "name": name,
        "_configuration_extra": {"schedule": {"cronTab": "0 6 * * *", "state": state}},
    }
    (config_dir / CONFIG_FILENAME).write_text(yaml.safe_dump(body), encoding="utf-8")


def test_preview_lists_what_the_real_run_would_do(tmp_config_dir: Path, tmp_path: Path) -> None:
    env = _Env(tmp_config_dir)
    tree = tmp_path / "main"
    _write_local(tree, "s/a", "Nightly", "enabled")
    _write_local(tree, "s/b", "Paused", "disabled")
    _write_local(tree, "s/new", "Fresh", "enabled")
    _write_local(tree, "s/c", "Untouched", "enabled")
    manifest = _mark(
        _manifest(
            [
                (SCHED, "sch-1", "s/a", PROD_ID),
                (SCHED, "sch-2", "s/b", PROD_ID),
                (SCHED, "sch-3", "s/c", PROD_ID),
                (SCHED, "sch-del", "s/del", PROD_ID),
                (SCHED, "sch-nofile", "s/missing", PROD_ID),
            ]
        ),
        "sch-1",  # its activation failed in an earlier push
        "sch-nofile",
    )
    changes = [
        {
            "change_type": "deleted",
            "component_id": SCHED,
            "config_id": "sch-del",
            "config_name": "Old",
        },
        {"change_type": "added", "component_id": SCHED, "config_id": "new", "path": "s/new"},
        {"change_type": "modified", "component_id": SCHED, "config_id": "sch-2", "path": "s/b"},
    ]
    result: dict[str, Any] = {"status": "dry_run"}
    env.sync().preview(result, changes, manifest, tree)

    # The dry run writes nothing: only GET /schedules is read.
    assert env.storage_built == 0
    env.scheduler.list_schedules.assert_called_once()
    env.scheduler.activate_schedule.assert_not_called()
    env.scheduler.remove_schedule.assert_not_called()
    assert result["schedules_activated"] == [
        {"config_id": "new", "name": "Fresh", "state": "enabled", "registration": "new"},
        {"config_id": "sch-1", "name": "Nightly", "state": "enabled", "registration": "existing"},
        {"config_id": "sch-2", "name": "Paused", "state": "disabled", "registration": "new"},
    ]
    assert result["schedules_deregistered"] == [
        {"config_id": "sch-del", "name": "Old", "reason": "deleted"},
    ]
    assert result["schedules_summary"]["new"] == 2


def test_preview_reads_a_moved_folder_at_its_new_path(tmp_config_dir: Path, tmp_path: Path) -> None:
    """A dry run reads where the diff found the folder; the manifest is not changed."""
    from keboola_agent_cli.services._sync_schedules import finish_schedules

    env = _Env(tmp_config_dir)
    _write_local(tmp_path / "main", "s/new", "Nightly", "enabled")
    manifest = _mark(_manifest([(SCHED, "sch-1", "s/old", PROD_ID)]))
    diff_result = {
        "moves": [
            {
                "component_id": SCHED,
                "config_id": "sch-1",
                "branch_id": PROD_ID,
                "moved_from": "s/old",
                "moved_to": "s/new",
            }
        ]
    }
    result: dict[str, Any] = {"status": "dry_run"}
    finish_schedules(
        env.sync(), result, [], manifest, tmp_path, diff_result=diff_result, dry_run=True
    )

    assert [e["config_id"] for e in result["schedules_activated"]] == ["sch-1"]
    assert manifest.configurations[0].path == "s/old"
    env.scheduler.activate_schedule.assert_not_called()


def test_preview_skips_an_ignored_scheduler(tmp_config_dir: Path, tmp_path: Path) -> None:
    env = _Env(tmp_config_dir)
    _write_local(tmp_path / "main", "s/a", "Nightly", "enabled")
    manifest = _mark(_manifest([(SCHED, "sch-1", "s/a", PROD_ID)], ignored=[SCHED]))
    changes = [{"change_type": "added", "component_id": SCHED, "config_id": "n", "path": "s/a"}]
    result: dict[str, Any] = {"status": "dry_run"}
    env.sync().preview(result, changes, manifest, tmp_path / "main")
    assert result["schedules_activated"] == []


# ---------------------------------------------------------------------------
# push: wiring (init + pull + push against mocks)
# ---------------------------------------------------------------------------

VERIFY = TokenVerifyResponse(
    token_id="tok-001",
    token_description="kbagent-cli",
    project_id=258,
    project_name="Production",
    owner_name="My Org",
)
SCHED_COMPONENTS = [
    {
        "id": SCHED,
        "type": "other",
        "configurations": [
            _sched_cfg("sch-1", "Nightly", "enabled"),
            _sched_cfg("sch-2", "Paused", "disabled"),
        ],
    }
]


def _pulled_tree(tmp_config_dir: Path, project_root: Path, *, pr_mode: bool = False) -> Any:
    store = setup_single_project(tmp_config_dir)
    init_client = _ctx_mock()
    init_client.verify_token.return_value = VERIFY
    init_client.list_dev_branches.return_value = [
        {"id": PROD_ID, "name": "Main", "isDefault": True}
    ]
    SyncService(config_store=store, client_factory=lambda u, t: init_client).init_sync(
        alias="prod", project_root=project_root
    )
    pull_client = _ctx_mock()
    pull_client.list_components_with_configs.return_value = copy.deepcopy(SCHED_COMPONENTS)
    SyncService(config_store=store, client_factory=lambda u, t: pull_client).pull(
        alias="prod", project_root=project_root
    )
    if pr_mode:
        manifest = load_manifest(project_root)
        manifest.pr_mode = True
        save_manifest(project_root, manifest)
    return store


def _push_service(store: Any) -> tuple[SyncService, MagicMock, MagicMock, list[int]]:
    storage = _ctx_mock()
    storage.list_dev_branches.return_value = [{"id": PROD_ID, "isDefault": True}]
    storage.list_components_with_configs.return_value = copy.deepcopy(SCHED_COMPONENTS)
    storage.list_component_configs.return_value = copy.deepcopy(
        SCHED_COMPONENTS[0]["configurations"]
    )
    scheduler = _ctx_mock()
    scheduler.list_schedules.return_value = [{"id": "s1", "configurationId": "sch-1"}]
    built: list[int] = []

    def scheduler_factory(url: str, token: str) -> MagicMock:
        built.append(1)
        return scheduler

    svc = SyncService(
        config_store=store,
        client_factory=lambda u, t: storage,
        scheduler_client_factory=scheduler_factory,
    )
    return svc, storage, scheduler, built


def _remove_local(root: Path, config_id: str) -> None:
    manifest = load_manifest(root)
    entry = next(c for c in manifest.configurations if c.id == config_id)
    shutil.rmtree(root / manifest.branches[0].path / entry.path)


def _mark_on_disk(root: Path, *ids: str) -> None:
    save_manifest(root, _mark(load_manifest(root), *ids))


def _edit_local(root: Path, config_id: str) -> None:
    """Move the local schedule to 07:00: a real local change of the pulled file."""
    manifest = load_manifest(root)
    entry = next(c for c in manifest.configurations if c.id == config_id)
    path = root / manifest.branches[0].path / entry.path / CONFIG_FILENAME
    text = path.read_text(encoding="utf-8")
    assert "0 6 * * *" in text
    path.write_text(text.replace("0 6 * * *", "0 7 * * *"), encoding="utf-8", newline="")


def _accept_updates(storage: MagicMock) -> None:
    """The Storage API stores the PUT and answers with the new configuration."""

    def update(**kwargs: Any) -> dict[str, Any]:
        return {
            **_sched_cfg(kwargs["config_id"], kwargs["name"], None),
            "configuration": kwargs["configuration"],
            "version": 2,
        }

    storage.update_config.side_effect = update


class TestPushWiring:
    def test_an_updated_schedule_is_activated_and_no_other(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _edit_local(root, "sch-1")
        svc, storage, scheduler, _built = _push_service(store)
        _accept_updates(storage)
        # Saved before the PUT: a run killed right after it leaves the mark.
        seen: list[set[str]] = []
        accept = storage.update_config.side_effect
        storage.update_config.side_effect = lambda **kw: (
            seen.append(_marked(load_manifest(root))),
            accept(**kw),
        )[1]

        result = svc.push(alias="prod", project_root=root, activate_schedules=True)

        assert result["errors"] == []
        assert result["updated"] == 1
        scheduler.activate_schedule.assert_called_once_with("sch-1")
        assert seen == [{"sch-1"}]
        assert _marked(load_manifest(root)) == set()

    def test_the_first_push_of_a_pulled_tree_registers_nothing(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        svc, _storage, scheduler, built = _push_service(store)

        result = svc.push(alias="prod", project_root=root, activate_schedules=True)

        scheduler.activate_schedule.assert_not_called()
        assert result["schedules_activated"] == []
        # sch-1 is registered, sch-2 is disabled: the safety net names neither.
        assert built == [1] and "companion_warnings" not in result

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("pr_mode", [False, True])
    def test_a_schedule_that_does_not_run_is_named(
        self, tmp_config_dir: Path, tmp_path: Path, dry_run: bool, pr_mode: bool
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root, pr_mode=pr_mode)
        svc, storage, scheduler, _built = _push_service(store)
        storage.list_branch_metadata.return_value = []
        scheduler.list_schedules.return_value = []

        result = svc.push(alias="prod", project_root=root, dry_run=dry_run, activate_schedules=True)

        scheduler.activate_schedule.assert_not_called()
        assert result["errors"] == []
        (warning,) = result["companion_warnings"]
        assert warning["code"] == "SCHEDULE_NOT_REGISTERED"
        assert [(s["config_id"], s["problem"]) for s in warning["schedules"]] == [
            ("sch-1", "not registered")
        ]
        wanted = "kbagent change create" if pr_mode else "kbagent sync push --activate-schedules"
        assert wanted in warning["message"]

    @pytest.mark.parametrize(
        ("config_id", "registered", "problem"),
        [
            (
                "sch-1",
                {"cronTab": "0 9 * * *", "timezone": "UTC", "state": "enabled"},
                "registered with cronTab '0 9 * * *' instead of '0 6 * * *'",
            ),
            (
                "sch-1",
                {"cronTab": "0 6 * * *", "timezone": "Europe/Prague", "state": "disabled"},
                (
                    "registered with timezone 'Europe/Prague' instead of 'UTC', "
                    "state 'disabled' instead of 'enabled'"
                ),
            ),
            ("sch-2", {"cronTab": "0 6 * * *", "state": "enabled"}, "registered as enabled"),
        ],
    )
    def test_a_stale_registration_is_named(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        config_id: str,
        registered: dict[str, str],
        problem: str,
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        svc, _storage, scheduler, _built = _push_service(store)
        known = {"sch-1": {"cronTab": "0 6 * * *", "timezone": "UTC", "state": "enabled"}}
        known[config_id] = registered
        scheduler.list_schedules.return_value = [
            {"configurationId": key, "schedule": value} for key, value in known.items()
        ]
        result = svc.push(alias="prod", project_root=root, activate_schedules=True)
        (warning,) = result["companion_warnings"]
        assert [(s["config_id"], s["problem"]) for s in warning["schedules"]] == [
            (config_id, problem)
        ]

    @pytest.mark.parametrize(
        "listing",
        [
            KeboolaApiError("boom", status_code=500, error_code=ErrorCode.API_ERROR),
            [{"configurationId": f"c{i}"} for i in range(1000)],
        ],
    )
    def test_without_a_whole_list_no_schedule_is_named(
        self, tmp_config_dir: Path, tmp_path: Path, listing: Any
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        svc, _storage, scheduler, _built = _push_service(store)
        scheduler.list_schedules.side_effect = [listing]
        result = svc.push(alias="prod", project_root=root, activate_schedules=True)
        assert "companion_warnings" not in result and result["errors"] == []
        assert [w["code"] for w in result["warnings"]] == ["SCHEDULE_LIST_UNAVAILABLE"]

    def test_a_failed_update_leaves_no_mark(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """A refused update (412) is pushed again: the schedule is not activated meanwhile."""
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _edit_local(root, "sch-1")
        svc, storage, scheduler, _built = _push_service(store)
        storage.update_config.side_effect = KeboolaApiError(
            "no", status_code=400, error_code=ErrorCode.VALIDATION_ERROR
        )
        result = svc.push(alias="prod", project_root=root, activate_schedules=True)
        assert [e["config_id"] for e in result["errors"]] == ["sch-1"]
        scheduler.activate_schedule.assert_not_called()
        assert _marked(load_manifest(root)) == set()

    def test_an_update_with_a_lost_answer_is_activated(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The PUT may have landed: no later diff would show it, so it is activated now."""
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _edit_local(root, "sch-1")
        svc, storage, scheduler, _built = _push_service(store)
        storage.update_config.side_effect = KeboolaApiError(
            "timeout", status_code=0, error_code=ErrorCode.TIMEOUT
        )
        svc.push(alias="prod", project_root=root, activate_schedules=True)
        scheduler.activate_schedule.assert_called_once_with("sch-1")

    def test_a_pull_keeps_the_mark(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _mark_on_disk(root, "sch-2")
        svc, _storage, _scheduler, _built = _push_service(store)
        svc.pull(alias="prod", project_root=root)
        assert _marked(load_manifest(root)) == {"sch-2"}

    def test_nothing_to_write_still_activates_what_failed_before(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _mark_on_disk(root)
        svc, _storage, scheduler, _built = _push_service(store)

        result = svc.push(alias="prod", project_root=root, activate_schedules=True)

        assert _marked(load_manifest(root)) == set()
        assert result["status"] == "no_changes"
        assert [c.args[0] for c in scheduler.activate_schedule.call_args_list] == [
            "sch-1",
            "sch-2",
        ]
        scheduler.remove_schedule.assert_not_called()
        assert [e["state"] for e in result["schedules_activated"]] == ["enabled", "disabled"]
        assert result["errors"] == []

    def test_failed_activation_makes_the_push_fail(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _mark_on_disk(root)
        svc, _storage, scheduler, _built = _push_service(store)
        scheduler.activate_schedule.side_effect = KeboolaApiError(
            "denied", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )
        result = svc.push(alias="prod", project_root=root, activate_schedules=True)
        assert [e["change_type"] for e in result["errors"]] == [
            "schedule_activation",
            "schedule_activation",
        ]

    def test_ignored_scheduler_is_not_activated_by_push(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No-change push, ignored keboola.scheduler still in the manifest: untouched."""
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        manifest = load_manifest(root)
        manifest.ignored_components = [SCHED]
        save_manifest(root, _mark(manifest))
        svc, _storage, scheduler, _built = _push_service(store)

        result = svc.push(alias="prod", project_root=root, activate_schedules=True)

        scheduler.activate_schedule.assert_not_called()
        assert result["schedules_activated"] == []

    def test_without_the_flag_nothing_changes(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        svc, _storage, _scheduler, built = _push_service(store)

        result = svc.push(alias="prod", project_root=root)

        assert built == []
        assert "schedules_activated" not in result
        assert "prMode" not in (root / ".keboola" / "manifest.json").read_text(encoding="utf-8")

    def test_pr_mode_manifest_does_not_activate(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """Owner decision 1 (spec S8): only the flag activates, never ``prMode: true``."""
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root, pr_mode=True)
        svc, _storage, scheduler, built = _push_service(store)

        result = svc.push(alias="prod", project_root=root)

        assert built == []
        scheduler.activate_schedule.assert_not_called()
        assert "schedules_activated" not in result

    def test_dry_run_marks_new_and_existing(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _mark_on_disk(root, "sch-2")
        _edit_local(root, "sch-1")
        svc, _storage, scheduler, _built = _push_service(store)

        result = svc.push(alias="prod", project_root=root, dry_run=True, activate_schedules=True)

        scheduler.activate_schedule.assert_not_called()
        scheduler.remove_schedule.assert_not_called()
        assert {e["config_id"]: e["registration"] for e in result["schedules_activated"]} == {
            "sch-1": "existing",
            "sch-2": "new",
        }
        assert result["schedules_summary"]["new"] == 1
        assert result["schedules_deregistered"] == []

    def test_forced_delete_deregisters_before_the_delete(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _remove_local(root, "sch-2")
        svc, storage, scheduler, _built = _push_service(store)
        order: list[str] = []
        scheduler.remove_schedule.side_effect = lambda cid: order.append(f"deregister {cid}")
        storage.delete_config.side_effect = lambda *a, **k: order.append("delete")

        svc.push(alias="prod", project_root=root, force=True, activate_schedules=True)

        assert order[:2] == ["deregister sch-2", "delete"]

    def test_refused_deregistration_keeps_the_config(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        root = tmp_path / "project"
        root.mkdir()
        store = _pulled_tree(tmp_config_dir, root)
        _remove_local(root, "sch-2")
        svc, storage, scheduler, _built = _push_service(store)
        scheduler.remove_schedule.side_effect = KeboolaApiError(
            "denied", status_code=403, error_code=ErrorCode.ACCESS_DENIED
        )

        result = svc.push(alias="prod", project_root=root, force=True, activate_schedules=True)

        storage.delete_config.assert_not_called()
        failed = [e for e in result["errors"] if e["config_id"] == "sch-2"]
        assert failed and failed[0]["change_type"] == "deleted"
        assert any(c.id == "sch-2" for c in load_manifest(root).configurations)


def test_manifest_pr_mode_round_trips_and_is_written_only_while_true(tmp_path: Path) -> None:
    manifest = _manifest([], pr_mode=True)
    save_manifest(tmp_path, manifest)
    assert '"prMode": true' in (tmp_path / ".keboola" / "manifest.json").read_text("utf-8")
    assert load_manifest(tmp_path).pr_mode is True
    manifest.pr_mode = False
    save_manifest(tmp_path, manifest)
    assert "prMode" not in (tmp_path / ".keboola" / "manifest.json").read_text("utf-8")
    assert load_manifest(tmp_path).pr_mode is False


# ---------------------------------------------------------------------------
# reporting: a re-applied schedule is never called "activated" (#1069 E2E)
# ---------------------------------------------------------------------------


def test_an_updated_registered_schedule_reports_zero_new(tmp_config_dir: Path) -> None:
    """An update of a schedule already registered: 0 new, 1 already registered."""
    env = _Env(tmp_config_dir)
    env.storage.list_component_configs.return_value = [_sched_cfg("sch-1", "Paused", "disabled")]
    manifest = _mark(_manifest([(SCHED, "sch-1", "s/a", PROD_ID)]))
    result: dict[str, Any] = {"errors": []}
    env.sync().reconcile(result, manifest)
    assert result["schedules_summary"] == {
        "new": 0,
        "already_registered": 1,
        "unknown": 0,
        "deregistered": 0,
    }
    assert result["schedules_activated"][0]["registration"] == "existing"
    # The next run has nothing left to activate.
    env.sync().reconcile({"errors": []}, manifest)
    assert env.scheduler.activate_schedule.call_count == 1


def _applied_result(status: str) -> dict[str, Any]:
    return {
        "status": status,
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "errors": [],
        "summary": {"added": 0, "modified": 0, "deleted": 0},
        "schedules_activated": [
            {
                "config_id": "sch-1",
                "name": "Paused",
                "state": "disabled",
                "registration": "existing",
            },
            {"config_id": "sch-2", "name": "Nightly", "state": "enabled", "registration": "new"},
        ],
        "schedules_deregistered": [],
        "schedules_summary": {"new": 1, "already_registered": 1, "unknown": 0, "deregistered": 0},
    }


@pytest.mark.parametrize(("status", "would"), [("no_changes", ""), ("dry_run", " would be")])
def test_headline_names_new_and_reapplied(status: str, would: str) -> None:
    from keboola_agent_cli.commands._sync_push_render import push_summary

    headline = push_summary(_applied_result(status))
    assert headline.endswith(
        f"Schedules{would}: 1 new, 1 already registered (updated), 0 deregistered."
    )
    assert "activated" not in headline


def test_human_lines_do_not_call_reapplied_schedules_activated() -> None:
    from io import StringIO

    from rich.console import Console

    from keboola_agent_cli.commands._sync_push_render import print_schedule_sync

    buffer = StringIO()
    formatter = MagicMock()
    formatter.console = Console(file=buffer, width=200, no_color=True)
    print_schedule_sync(formatter, _applied_result("no_changes"))
    text = buffer.getvalue()

    assert "1 new, 1 already registered (updated)" in text
    assert "= keboola.scheduler/sch-1  Paused (already registered, updated, paused)" in text
    assert "+ keboola.scheduler/sch-2  Nightly (new)" in text
    assert "activated" not in text
