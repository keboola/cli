"""``sync receipt prs|finalize`` and ``sync recover`` (#1065, W14): apply receipts and recovery.

The receipt and the record Keboola keeps of the last apply are explained in
:mod:`._sync_apply_receipt`. This service adds the commands around them:

- ``included_prs``: the pull requests an apply includes and its change
  description (git + ``gh``), for the apply workflow;
- ``finalize``: ``state_persisted`` on the newest local receipt;
- ``recover``: what to do when the last apply's state never reached git. The
  configs and rows it created get a ``pending_creates`` record in the local
  manifest -- the record ``sync push`` already keeps for a create whose answer
  was lost (#926) -- so the next push finds each one by its id and tracks it
  instead of creating it again. After a killed run the created objects are
  not listed anywhere; they are found by name among the configs created since
  the run started. A name that matches more than one is never guessed.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..config_store import ConfigStore
from ..constants import APPLY_RECOVER_CLOCK_MARGIN_SECONDS, CONFIG_FILENAME
from ..errors import ConfigError, ErrorCode
from ..sync.branch_scope import branch_tree_path, find_branch_entry, is_production
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.manifest import Manifest, load_manifest, save_manifest
from . import _sync_apply_receipt as apply_ops
from . import _sync_apply_record as record_ops
from . import _sync_receipt_prs as receipt_prs
from ._data_app_bodies import DATA_APP_COMPONENT_ID
from ._drift_github import GitHub
from ._drift_model import parse_time
from ._sync_models import PENDING_CREATES_KEY
from ._sync_project_guard import load_project_manifest
from ._sync_push_create import pending_config_creates
from .base import BaseService, ClientFactory

Runner = Callable[..., subprocess.CompletedProcess]

# Item actions of `sync recover`.
ADOPT = "adopt"  # a pending_creates record is written: the next push tracks it
TRACKED = "already_tracked"
NOT_CREATED = "not_created"  # killed run: no config of that name was created
AMBIGUOUS = "ambiguous"  # several candidates: nothing written for it (an error)
# A data app: the Data Science API chooses its id, so a push cannot adopt one
# by a pending id and would create a second app. Fixed by hand (an error).
MANUAL = "manual"
BLOCKING = (AMBIGUOUS, MANUAL)
DATA_APP_MANUAL = (
    "A data app: its id is chosen by the Data Science API, so the next push cannot adopt it "
    "and would create a second app. Nothing written for it. Run `kbagent sync pull` on the "
    "base branch (it tracks the existing app in its own folder), move this folder's changes "
    "there and delete this folder, then run `sync recover` again."
)
MISSING_FOLDER = "missing_folder"  # created, but its folder is gone from the tree
PULL_REQUIRED = "pull_required"  # a row of a config that is itself recovered


class SyncReceiptService(BaseService):
    """Apply receipts and their recovery. git and ``gh`` run through an injectable runner."""

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
        runner: Runner = subprocess.run,
        sync_service: Any = None,
    ) -> None:
        super().__init__(config_store=config_store, client_factory=client_factory)
        self._runner = runner
        self._sync = sync_service

    def _sync_service(self) -> Any:
        if self._sync is None:
            from .sync_service import SyncService

            self._sync = SyncService(self._config_store, client_factory=self._client_factory)
        return self._sync

    def included_prs(self, project_root: Path) -> dict[str, Any]:
        """The PRs merged since the last ``ok`` apply and the apply's change description.

        The last apply is the newest ``ok`` receipt file, or Keboola's record
        of the tree when it is newer: a no-op apply writes no file, only the
        record (#1081 review NB-4), so the next apply does not name its PRs
        again, and a first no-op apply still leaves a start for the range.
        """
        manifest = load_manifest(project_root)  # FileNotFoundError outside a sync tree
        warnings: list[dict[str, str]] = []
        checkpoint = self._record_checkpoint(project_root, manifest, warnings)
        result = receipt_prs.included_pull_requests(
            project_root, GitHub(project_root, self._runner), checkpoint
        )
        result["warnings"] = warnings + result["warnings"]
        return result

    def _record_checkpoint(
        self, project_root: Path, manifest: Manifest, warnings: list[dict[str, str]]
    ) -> str | None:
        """``source_sha`` of Keboola's record of this tree when the last apply was ``ok``.

        Read only in a code-first tree whose project resolves (CI: ``__env__``);
        without one the receipt files alone decide, silently. A record that
        cannot be read is a ``RECEIPT_RECORD_UNREAD`` warning, never an error.
        """
        if not manifest.gitops:
            return None
        try:
            alias = self.resolve_pinned_alias()[0]
            project = self.resolve_projects([alias])[alias]
        except ConfigError:
            return None
        try:
            with self._client_factory(project.stack_url, project.token) as client:
                record = record_ops.read_record(
                    client, record_ops.sync_directory(project_root), manifest.project.id
                )
        except Exception as exc:  # a failed read only narrows the range back to the files
            message = getattr(exc, "message", None) or str(exc)
            warnings.append(
                {
                    "code": "RECEIPT_RECORD_UNREAD",
                    "message": f"Keboola's record of the last apply was not read ({message}); "
                    "the PR range starts at the newest receipt file.",
                }
            )
            return None
        if not record or record.get("status") != "ok" or not record.get("source_sha"):
            return None
        return str(record["source_sha"])

    def finalize(
        self, project_root: Path, persisted: bool, name: str | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """Set ``state_persisted`` on receipt *name* (default: the newest local receipt)."""
        load_manifest(project_root)
        return apply_ops.finalize(project_root, persisted, name, dry_run)

    def recover(self, alias: str, project_root: Path, dry_run: bool = False) -> dict[str, Any]:
        """Let the next push adopt what the last apply created, instead of creating it again."""
        manifest = load_manifest(project_root)
        if not manifest.gitops:
            raise ConfigError(
                f"{project_root} is not a code-first sync tree (no `gitops: true` in "
                ".keboola/manifest.json); there are no apply receipts to recover."
            )
        sync = self._sync_service()
        branch_id = sync._resolve_branch_id(alias, manifest, project_root, None)
        if not is_production(manifest, branch_id):
            raise ConfigError(
                "`sync recover` works on the production tree: check out the base branch "
                "(and `branch reset`), then run it again."
            )
        project = self.resolve_projects([alias])[alias]
        # A tree of another project never reads or rewrites this project's record.
        manifest = load_project_manifest(sync, alias, project, project_root)
        directory = record_ops.sync_directory(project_root)
        with self._client_factory(project.stack_url, project.token) as client:
            record = record_ops.read_record(client, directory, manifest.project.id)
            need = record_ops.recovery_need(record, manifest, branch_id)
            if need is not None and not need.by_name:
                need = record_ops.drop_absent(client, branch_id, need)
            if record is None or need is None:
                return _result("nothing_to_recover", record, [], dry_run)
            items = _listed(manifest, project_root, need.missing, branch_id)
            if need.by_name:
                # The creates are not all listed (killed run, unknown outcome,
                # truncated record): new folders are matched by name too.
                listed = {(i["component_id"], i.get("path") or "") for i in items}
                diff = sync.diff(alias, project_root)
                listing = client.list_components_with_configs(branch_id=branch_id)
                items += [
                    i
                    for i in _match_by_name(manifest, record, diff, listing, branch_id)
                    if i.get("row_path") or (i["component_id"], i.get("path") or "") not in listed
                ]
            for item in items:
                if item["component_id"] == DATA_APP_COMPONENT_ID and item["action"] == ADOPT:
                    item.update(action=MANUAL, message=DATA_APP_MANUAL)
            blocked = any(i["action"] in BLOCKING for i in items)
            if dry_run:
                return _result("dry_run", record, items, dry_run)
            with sync_dir_lock(project_root, outside=REFUSE):
                fresh = load_manifest(project_root)
                if _write_pending(fresh, items, branch_id):
                    save_manifest(project_root, fresh)
            if not blocked:
                kept = [i for i in items if i["action"] in (ADOPT, TRACKED)]
                settled = {
                    k: v
                    for k, v in record.items()
                    if k not in ("truncated", "unknown_outcome", "unknown_creates")
                }
                record_ops.write_record(
                    client,
                    {
                        **settled,
                        "directory": directory,
                        "status": "recovered",
                        "created": [_record_item(i) for i in kept],
                        "recovered_at": datetime.now().astimezone().isoformat(),
                    },
                )
        return _result("blocked" if blocked else "recovered", record, items, dry_run)


def _result(
    status: str, record: dict[str, Any] | None, items: list[dict[str, Any]], dry_run: bool
) -> dict[str, Any]:
    errors = [
        {
            "error_code": ErrorCode.SYNC_CONFLICT.value,
            "component_id": i["component_id"],
            "path": i.get("path", ""),
            "message": i["message"],
        }
        for i in items
        if i["action"] in BLOCKING
    ]
    counts: dict[str, int] = {}
    for item in items:
        counts[item["action"]] = counts.get(item["action"], 0) + 1
    return {
        "status": status,
        "dry_run": dry_run,
        "receipt": (record or {}).get("receipt"),
        "source_sha": (record or {}).get("source_sha"),
        "record_status": (record or {}).get("status"),
        "items": items,
        "errors": errors,
        "summary": counts,
    }


def _record_item(item: dict[str, Any]) -> dict[str, Any]:
    keys = ("component_id", "config_id", "path", "row_id", "row_path")
    return {k: item[k] for k in keys if item.get(k)}


def _listed(
    manifest: Manifest, root: Path, missing: list[dict[str, Any]], branch_id: int | None
) -> list[dict[str, Any]]:
    """Recovery of a finished apply: its record lists every create."""
    tree = root / branch_tree_path(manifest, branch_id)
    configs = {(m["component_id"], m["config_id"]) for m in missing if not m.get("row_id")}
    items = []
    for item in missing:
        out = {**item}
        component_id, config_id = str(item["component_id"]), str(item["config_id"])
        if item.get("row_id"):
            parent = find_branch_entry(manifest, component_id, config_id, branch_id)
            if (component_id, config_id) in configs or parent is None:
                out.update(
                    action=PULL_REQUIRED,
                    message="A row of a configuration that is itself recovered: the next push "
                    "finds the configuration changed (a version above 1) and stops with "
                    "SYNC_CONFLICT for it instead of creating anything; then run `kbagent sync "
                    "pull` on the base branch.",
                )
            else:
                out.update(action=ADOPT, message="The next push tracks this row.")
        elif (tree / str(item.get("path") or "") / CONFIG_FILENAME).is_file() and item.get("path"):
            out.update(action=ADOPT, message="The next push tracks this configuration.")
        else:
            out.update(
                action=MISSING_FOLDER,
                message="Created in Keboola, but its folder is no longer in the tree; a Drift "
                "PR brings it back.",
            )
        items.append(out)
    return items


def _match_by_name(
    manifest: Manifest,
    record: dict[str, Any],
    diff: dict[str, Any],
    listing: list[dict[str, Any]],
    branch_id: int | None,
) -> list[dict[str, Any]]:
    """Recovery of a killed apply: new local folders matched to configs created since it started."""
    known = record_ops.TreeIds.of(manifest, branch_id)
    since = _window_start(record)
    remote: dict[str, list[dict[str, Any]]] = {}
    for component in listing or []:
        if isinstance(component, dict):
            configs = [c for c in component.get("configurations") or [] if isinstance(c, dict)]
            remote[str(component.get("id"))] = configs
    items: list[dict[str, Any]] = []
    for change in diff.get("changes") or []:
        if change.get("change_type") != "added":
            continue
        component_id = str(change.get("component_id") or "")
        if change.get("is_row"):
            items.append(_match_row(manifest, change, remote, known, branch_id, since))
            continue
        name = str(change.get("config_name") or "")
        candidates = [
            c
            for c in remote.get(component_id, [])
            if str(c.get("name") or "") == name
            and (component_id, str(c.get("id"))) not in known.configs
        ]
        item = _decide(component_id, str(change.get("path") or ""), name, candidates, since)
        if "found_id" in item:
            item["config_id"] = item.pop("found_id")
        items.append(item)
    return items


def _match_row(
    manifest: Manifest,
    change: dict[str, Any],
    remote: dict[str, list[dict[str, Any]]],
    known: record_ops.TreeIds,
    branch_id: int | None,
    since: datetime | None,
) -> dict[str, Any]:
    component_id = str(change.get("component_id") or "")
    parent_id = str(change.get("parent_config_id") or "")
    name = str(change.get("config_name") or "")
    parent = find_branch_entry(manifest, component_id, parent_id, branch_id) if parent_id else None
    base = {"component_id": component_id, "path": change.get("parent_path") or ""}
    if parent is None:
        return {
            **base,
            "row_path": change.get("path"),
            "action": PULL_REQUIRED,
            "message": "A row of a new configuration: recovered with its configuration.",
        }
    config = next((c for c in remote.get(component_id, []) if str(c.get("id")) == parent_id), {})
    rows = [
        r
        for r in config.get("rows") or []
        if isinstance(r, dict)
        and str(r.get("name") or "") == name
        and (component_id, parent_id, str(r.get("id"))) not in known.rows
    ]
    item = _decide(component_id, parent.path, name, rows, since)
    item.update(config_id=parent_id, row_path=change.get("path"))
    if "found_id" in item:
        item["row_id"] = item.pop("found_id")
    return item


def _window_start(record: dict[str, Any]) -> datetime | None:
    """Objects created from here on may be the apply's: its start minus the clock margin (B-1).

    Keboola's ``created`` has second precision and comes from the server's
    clock, the start time from the runner's; the margin keeps a config created
    in the same second, or under clock skew, inside the window. Over-matching
    is caught by the ambiguity check (two candidates are never guessed).
    """
    started = parse_time(record.get("started_at"))
    if started is None:
        return None
    return started - timedelta(seconds=APPLY_RECOVER_CLOCK_MARGIN_SECONDS)


def _decide(
    component_id: str,
    path: str,
    name: str,
    candidates: list[dict[str, Any]],
    since: datetime | None,
) -> dict[str, Any]:
    """Adopt the one object of that name created in the window; never guess (B-1, NB-2).

    An object created before the window is never the apply's. One whose
    creation time is unknown (no ``created`` in the listing, or no start time
    in the record) cannot be told apart, so it blocks the folder like a second
    candidate would. Name matching is a heuristic: the output says so.
    """
    item: dict[str, Any] = {"component_id": component_id, "path": path, "name": name}
    inside: list[dict[str, Any]] = []
    undated: list[dict[str, Any]] = []
    for candidate in candidates:
        created = parse_time(candidate.get("created"))
        if created is None or since is None:
            undated.append(candidate)
        elif created >= since:
            inside.append(candidate)
    if undated:
        ids = ", ".join(str(c.get("id")) for c in undated)
        item.update(
            action=AMBIGUOUS,
            message=f"An object named {name!r} ({ids}) has no creation time to compare with the "
            "apply's start, so it cannot be told whether the apply created it; nothing written "
            "for it. Set the right id in the manifest by hand, or delete the object if it is a "
            "duplicate, then run `sync recover` again.",
        )
    elif not inside:
        item.update(
            action=NOT_CREATED,
            message="No object of this name was created since the apply started (matched by "
            "name); the next push creates it.",
        )
    elif len(inside) == 1:
        item.update(
            action=ADOPT,
            found_id=str(inside[0].get("id")),
            message="Matched by name among the objects created since the apply started (a "
            "heuristic: check it is the apply's); the next push tracks it instead of creating "
            "it again.",
        )
    else:
        ids = ", ".join(str(c.get("id")) for c in inside)
        item.update(
            action=AMBIGUOUS,
            message=f"{len(inside)} objects named {name!r} were created since the apply "
            f"started ({ids}); nothing written for it. Delete the extra ones in Keboola, or "
            "set the right id in the manifest by hand, then run `sync recover` again.",
        )
    return item


def _write_pending(manifest: Manifest, items: list[dict[str, Any]], branch_id: int | None) -> bool:
    """Write a ``pending_creates`` record per adopted item; True when something changed."""
    changed = False
    holder = pending_config_creates(manifest, branch_id)
    for item in items:
        if item["action"] != ADOPT:
            continue
        component_id = str(item["component_id"])
        if item.get("row_id"):
            parent = find_branch_entry(manifest, component_id, str(item["config_id"]), branch_id)
            if parent is None:
                continue
            records = parent.metadata.setdefault(PENDING_CREATES_KEY, {})
            key, value = str(item["row_path"]), str(item["row_id"])
        else:
            if holder is None:
                raise ConfigError(
                    "The manifest has no production branch entry; run `kbagent sync pull` "
                    "on the base branch first."
                )
            records = holder.setdefault(PENDING_CREATES_KEY, {})
            key, value = f"{component_id}/{item['path']}", str(item["config_id"])
        if records.get(key) != value:
            records[key] = value
            changed = True
    return changed
