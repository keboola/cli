"""An untouched ``keboola.variables`` row is a row wherever its folder is (#1065).

Up to 1.5.0b3 ``sync pull`` wrote a row with an empty (or non-ASCII) name into
``rows/_config.yml``. Sync then read that file as a configuration and refused
it: "has top-level key(s) sync does not know: values".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import CONFIG_FILENAME
from keboola_agent_cli.services.sync_check_service import SyncCheckService
from keboola_agent_cli.sync.manifest import ManifestConfiguration, load_manifest, save_manifest
from test_sync_strict_local_files import _edit_yaml, _pulled_tree, _service

VARIABLES = "keboola.variables"
TOKYO = "東京"  # no ASCII letter: nothing is left after sanitizing


def _variables(*rows: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "id": VARIABLES,
            "type": "other",
            "configurations": [
                {
                    "id": "vars-1",
                    "name": "Variables",
                    "description": "",
                    "configuration": {"variables": [{"name": "x", "type": "string"}]},
                    "rows": [
                        {
                            "id": row_id,
                            "name": name,
                            "description": "",
                            "configuration": {"values": [{"name": "x", "value": row_id}]},
                        }
                        for row_id, name in rows
                    ],
                }
            ],
        }
    ]


TWO_ROWS = _variables(("row-1", ""), ("row-2", "Second"))


def _entry(root: Path) -> ManifestConfiguration:
    return next(c for c in load_manifest(root).configurations if c.id == "vars-1")


def _old_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, components: list[dict[str, Any]]
) -> tuple[ConfigStore, Path]:
    """The tree an older kbagent pulled: the unnamed row in ``rows/`` itself."""
    with monkeypatch.context() as patched:
        patched.setattr("keboola_agent_cli.sync.naming.UNNAMED_ROW", "")
        return _pulled_tree(tmp_path, components)


def _diff(store: ConfigStore, root: Path, components: list[dict[str, Any]]) -> dict[str, Any]:
    svc, _ = _service(store, components)
    return svc.diff(alias="prod", project_root=root)


def _assert_is_a_row(store: ConfigStore, root: Path, row_path: str) -> None:
    """Untouched, the tree is clean; edited, push sends one row update and nothing else."""
    result = _diff(store, root, TWO_ROWS)
    assert result.get("errors", []) == []
    assert result["changes"] == []

    _edit_yaml(
        root / "main" / _entry(root).path / row_path / CONFIG_FILENAME,
        lambda d: d["values"][0].update(value="edited"),
    )
    svc, client = _service(store, TWO_ROWS)
    result = svc.push(alias="prod", project_root=root, dry_run=True)
    assert result.get("errors", []) == []
    (change,) = result["changes"]
    assert (change["change_type"], change["is_row"]) == ("modified", True)
    assert change["config_id"] == "row-1"

    check = SyncCheckService(config_store=store, client_factory=lambda url, token: client)
    changed = check.validate(root, changed_only=True, offline=True)
    assert changed["errors"] == []
    assert changed["summary"]["configs"] == 1


def test_unnamed_row_pulled_by_an_older_kbagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root = _old_tree(tmp_path, monkeypatch, TWO_ROWS)
    entry = _entry(root)
    assert [r.path for r in entry.rows] == ["rows/", "rows/second"]
    assert (root / "main" / entry.path / "rows" / CONFIG_FILENAME).is_file()

    _assert_is_a_row(store, root, "rows")


def test_row_in_a_kbc_layout(tmp_path: Path) -> None:
    """``kbc`` keeps a variables row in ``values/<row>``; the manifest says it is a row."""
    store, root = _pulled_tree(tmp_path, TWO_ROWS)
    manifest = load_manifest(root)
    entry = next(c for c in manifest.configurations if c.id == "vars-1")
    config_dir = root / "main" / entry.path
    (config_dir / "values").mkdir()
    (config_dir / entry.rows[0].path).rename(config_dir / "values" / "default")
    entry.rows[0].path = "values/default"
    save_manifest(root, manifest)

    _assert_is_a_row(store, root, "values/default")


def test_unnamed_rows_get_a_folder_of_their_own(tmp_path: Path) -> None:
    components = _variables(("row-1", ""), ("row-2", TOKYO), ("row-3", "Third"))
    store, root = _pulled_tree(tmp_path, components)

    paths = [r.path for r in _entry(root).rows]
    assert paths == ["rows/untitled", "rows/untitled-row-2", "rows/third"]
    result = _diff(store, root, components)
    assert result.get("errors", []) == []
    assert result["changes"] == []


def test_a_pull_over_an_old_tree_keeps_its_row_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root = _old_tree(tmp_path, monkeypatch, TWO_ROWS)
    svc, _ = _service(store, TWO_ROWS)
    svc.pull(alias="prod", project_root=root)

    assert [r.path for r in _entry(root).rows] == ["rows/", "rows/second"]


def test_unnamed_row_no_longer_tracked_is_not_an_invalid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, root = _old_tree(tmp_path, monkeypatch, _variables(("row-1", "")))
    manifest = load_manifest(root)
    next(c for c in manifest.configurations if c.id == "vars-1").rows = []
    save_manifest(root, manifest)

    assert _diff(store, root, _variables()).get("errors", []) == []


def test_unknown_key_in_the_variables_config_is_still_refused(tmp_path: Path) -> None:
    """Only a row keeps ``values``; in the config file push would drop it."""
    components = _variables(("row-1", "Rows"))
    store, root = _pulled_tree(tmp_path, components)
    entry = _entry(root)
    assert entry.rows[0].path == "rows/rows"
    _edit_yaml(root / "main" / entry.path / CONFIG_FILENAME, lambda d: d.update(values=[]))

    (error,) = _diff(store, root, components)["errors"]
    assert error["config_id"] == "vars-1"
    assert "values" in error["message"]


def test_row_delete_in_a_change_keeps_the_sibling_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting the row in ``rows/`` itself must not take its siblings with it."""
    from keboola_agent_cli.services._config_sink_rows import LocalRowsMixin

    rows = tmp_path / "rows"
    for folder in (rows, rows / "second"):
        folder.mkdir()
        (folder / CONFIG_FILENAME).write_text(yaml.safe_dump({"name": "x"}), encoding="utf-8")
    sink = MagicMock()
    sink._row_dir.return_value = rows

    LocalRowsMixin.delete_config_row(sink, VARIABLES, "vars-1", "row-1")

    sink._record.assert_called_once_with(rows / CONFIG_FILENAME)
    assert not (rows / CONFIG_FILENAME).exists()
    assert (rows / "second" / CONFIG_FILENAME).is_file()


def _rows_by_id(root: Path) -> dict[str, dict[str, Any]]:
    """Every tracked row's file, by row id."""
    entry = _entry(root)
    return {
        row.id: yaml.safe_load(
            (root / "main" / entry.path / row.path / CONFIG_FILENAME).read_text(encoding="utf-8")
        )
        for row in entry.rows
    }


def _assert_own_folders(store: ConfigStore, root: Path, components: list[dict[str, Any]]) -> None:
    """Every remote row has its own folder with its own content; the tree diffs clean."""
    rows = components[0]["configurations"][0]["rows"]
    paths = [r.path for r in _entry(root).rows]
    assert len(set(paths)) == len(paths) == len(rows)
    for row_id, data in _rows_by_id(root).items():
        assert data["values"] == [{"name": "x", "value": row_id}]
        assert data["_keboola"]["row_id"] == row_id
    result = _diff(store, root, components)
    assert result.get("errors", []) == []
    assert result["changes"] == []
    folder = root / "main" / _entry(root).path
    assert len([f for f in folder.rglob(CONFIG_FILENAME) if f.parent != folder]) == len(rows)


def _set_layout(root: Path, layout: str) -> None:
    manifest = load_manifest(root)
    manifest.naming.config_row = layout
    save_manifest(root, manifest)


LAYOUTS = ["rows/{config_row_name}", "values/{config_row_name}", "{config_row_name}"]
# The new row and the tracked one get the same folder name; ids with one prefix.
OLD, NEW = ("row-old-1", "Untitled"), ("row-old-2", "")


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
@pytest.mark.parametrize("listing", [(OLD, NEW), (NEW, OLD)], ids=["old-first", "new-first"])
def test_a_new_row_never_takes_an_existing_rows_folder(
    tmp_path: Path, layout: str, tracked: bool, listing: tuple[tuple[str, str], ...]
) -> None:
    store, root = _pulled_tree(tmp_path, _variables())
    _set_layout(root, layout)
    svc, _ = _service(store, _variables(OLD))
    svc.pull(alias="prod", project_root=root)
    old_path = _entry(root).rows[0].path
    if not tracked:  # the manifest lost the row; its file still carries the id
        manifest = load_manifest(root)
        next(c for c in manifest.configurations if c.id == "vars-1").rows = []
        save_manifest(root, manifest)

    svc, _ = _service(store, _variables(*listing))
    svc.pull(alias="prod", project_root=root)

    assert {r.id: r.path for r in _entry(root).rows}["row-old-1"] == old_path
    _assert_own_folders(store, root, _variables(*listing))


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("listing", [(OLD, NEW), (NEW, OLD)], ids=["old-first", "new-first"])
def test_two_new_rows_with_one_name_get_two_folders(
    tmp_path: Path, layout: str, listing: tuple[tuple[str, str], ...]
) -> None:
    store, root = _pulled_tree(tmp_path, _variables())
    _set_layout(root, layout)
    svc, _ = _service(store, _variables(*listing))
    svc.pull(alias="prod", project_root=root)

    _assert_own_folders(store, root, _variables(*listing))


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_new_row_never_takes_a_tracked_rows_missing_folder(tmp_path: Path, layout: str) -> None:
    store, root = _pulled_tree(tmp_path, _variables())
    _set_layout(root, layout)
    svc, _ = _service(store, _variables(OLD))
    svc.pull(alias="prod", project_root=root)
    entry = _entry(root)
    (root / "main" / entry.path / entry.rows[0].path / CONFIG_FILENAME).unlink()
    (root / "main" / entry.path / entry.rows[0].path).rmdir()

    svc, _ = _service(store, _variables(NEW, OLD))
    svc.pull(alias="prod", project_root=root)

    _assert_own_folders(store, root, _variables(NEW, OLD))
