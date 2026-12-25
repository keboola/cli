"""Configuration rows in a PR-mode tree (#1065): the row half of ``LocalTreeSink``.

``config row-create``, ``config row-update`` and ``config row-delete`` go
through the same sink as the configuration commands. A row lives in a
directory under its configuration (``naming.configRow``, ``rows/<name>``)
with its own ``_config.yml``, the layout ``sync pull`` writes. A row is found
through its manifest entry (``rows[]`` of the configuration's entry) or, for a
row this change created, its ``local:<path>`` id. A created row has no row id
until ``sync push`` creates it; a deleted row directory is deleted in Keboola
only by ``sync push --force``.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync.config_format import api_row_to_local, dump_config_yaml, local_row_to_api
from ..sync.naming import config_row_path

if TYPE_CHECKING:
    from ..sync.manifest import ManifestConfiguration
    from ..sync.pr_mode import PrModeTree

LOCAL_ID_PREFIX = "local:"


class LocalRowsMixin:
    """Row methods of the client interface, over the tree of ``LocalTreeSink``."""

    tree: PrModeTree
    files_changed: list[str]

    # Provided by LocalTreeSink.
    @property
    def tree_dir(self) -> Path:  # pragma: no cover - overridden
        raise NotImplementedError

    def _config_dir(self, component_id: str, config_id: str) -> Path:  # pragma: no cover
        raise NotImplementedError

    def _read(self, config_dir: Path) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def _record(self, path: Path) -> None:  # pragma: no cover
        raise NotImplementedError

    def _tracked(self) -> list[ManifestConfiguration]:  # pragma: no cover
        raise NotImplementedError

    def _rel(self, path: Path) -> str:  # pragma: no cover
        raise NotImplementedError

    # ---- client interface -------------------------------------------

    def get_config_row(
        self, component_id: str, config_id: str, row_id: str, branch_id: int | None = None
    ) -> dict[str, Any]:
        row_dir = self._row_dir(component_id, config_id, row_id)
        return self._row_detail(component_id, row_dir, self._read(row_dir))

    def create_config_row(
        self,
        component_id: str,
        config_id: str,
        name: str,
        configuration: dict[str, Any],
        description: str = "",
        is_disabled: bool = False,
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Scaffold a row directory without a row id; ``sync push`` creates the row."""
        config_dir = self._config_dir(component_id, config_id)
        base = config_row_path(self.tree.manifest.naming.config_row, name)
        rel = base
        suffix = 2
        while (config_dir / rel).exists():
            rel = f"{base}-{suffix}"
            suffix += 1
        row_dir = config_dir / rel
        body = {
            "name": name,
            "description": description,
            "configuration": configuration,
            "isDisabled": is_disabled,
        }
        local = api_row_to_local(body, component_id)
        local["_keboola"] = {"component_id": component_id}
        self._write_row(row_dir, local)
        return self._row_detail(component_id, row_dir, self._read(row_dir))

    def update_config_row(
        self,
        component_id: str,
        config_id: str,
        row_id: str,
        name: str | None = None,
        description: str | None = None,
        configuration: dict[str, Any] | None = None,
        is_disabled: bool | None = None,
        change_description: str = "",
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        row_dir = self._row_dir(component_id, config_id, row_id)
        existing = self._read(row_dir)
        current = self._row_detail(component_id, row_dir, existing)
        body = {
            "id": current["id"],
            "name": current["name"] if name is None else name,
            "description": current["description"] if description is None else description,
            "configuration": current["configuration"] if configuration is None else configuration,
            "isDisabled": current["isDisabled"] if is_disabled is None else is_disabled,
        }
        local = api_row_to_local(body, component_id)
        local["_keboola"] = existing.get("_keboola") or local["_keboola"]
        self._write_row(row_dir, local)
        return self._row_detail(component_id, row_dir, self._read(row_dir))

    def delete_config_row(
        self, component_id: str, config_id: str, row_id: str, branch_id: int | None = None
    ) -> None:
        """Remove the row directory; ``sync push --force`` deletes the row in Keboola."""
        row_dir = self._row_dir(component_id, config_id, row_id)
        own_file = row_dir / CONFIG_FILENAME
        if any(f != own_file for f in row_dir.rglob(CONFIG_FILENAME)):
            # An unnamed row an older kbagent pulled into ``rows/`` itself: its
            # sibling rows are below it, so only its own file goes.
            self._record(own_file)
            own_file.unlink()
            return
        for path in sorted(p for p in row_dir.rglob("*") if p.is_file()):
            self._record(path)
        shutil.rmtree(row_dir)

    # ---- helpers -------------------------------------------------------

    def _row_detail(self, component_id: str, row_dir: Path, data: dict[str, Any]) -> dict[str, Any]:
        name, description, configuration = local_row_to_api(data, component_id)
        row_id = str((data.get("_keboola") or {}).get("row_id") or "")
        return {
            "id": row_id or f"{LOCAL_ID_PREFIX}{self._rel(row_dir)}",
            "name": name,
            "description": description,
            "configuration": configuration,
            "isDisabled": bool(data.get("is_disabled")),
            "path": self._rel(row_dir),
        }

    def _row_dir(self, component_id: str, config_id: str, row_id: str) -> Path:
        config_dir = self._config_dir(component_id, config_id)
        candidate: Path | None = None
        if row_id.startswith(LOCAL_ID_PREFIX):
            resolved = (self.tree_dir / row_id[len(LOCAL_ID_PREFIX) :]).resolve()
            if resolved.is_relative_to(config_dir.resolve()):
                candidate = resolved
        else:
            entry = next(
                (
                    c
                    for c in self._tracked()
                    if c.component_id == component_id and str(c.id) == str(config_id)
                ),
                None,
            )
            row = next((r for r in entry.rows if str(r.id) == str(row_id)), None) if entry else None
            candidate = config_dir / row.path if row is not None else None
        if candidate is not None and (candidate / CONFIG_FILENAME).is_file():
            return candidate
        raise KeboolaApiError(
            message=(
                f"Row '{row_id}' of configuration '{config_id}' ({component_id}) is not tracked "
                f"in the PR-mode tree {self.tree_dir}, so this change cannot edit it. If an "
                "open Drift PR brings it, merge that PR first; else run 'kbagent sync pull' on "
                "the base branch. Or check the id."
            ),
            status_code=404,
            error_code=ErrorCode.NOT_FOUND,
        )

    def _write_row(self, row_dir: Path, local: dict[str, Any]) -> None:
        content = dump_config_yaml(local)
        path = row_dir / CONFIG_FILENAME
        if path.is_file() and path.read_bytes() == content.encode("utf-8"):
            return
        row_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        self._record(path)
