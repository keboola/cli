"""`kbagent serve` is never governed by code-first mode (#1065, D1).

A server whose working directory is inside a code-first tree (with an open
change, even) still writes a config update to the API: REST routes always use
the remote sink and never add a NOT_GOVERNED warning.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

if importlib.util.find_spec("fastapi") is None:  # pragma: no cover
    pytest.skip(
        "FastAPI not installed; run `uv pip install -e '.[server]'`", allow_module_level=True
    )

from fastapi.testclient import TestClient

from code_first_repo import FLOW_DIR, make_repo, register_project, start_change
from keboola_agent_cli.server import create_app
from keboola_agent_cli.services.config_service import ConfigService

AUTH = {"Authorization": "Bearer test-token"}


def test_config_update_route_in_code_first_cwd_writes_to_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path)
    start_change(repo)
    monkeypatch.chdir(repo)
    config_dir = tmp_path / "cfg"
    store = register_project(config_dir)
    api = MagicMock()
    api.update_config.return_value = {"id": "555", "name": "From REST"}
    app = create_app(config_dir=str(config_dir), auth_token="test-token")
    app.state.registry.config = ConfigService(
        config_store=store, client_factory=lambda url, token: api
    )
    before = (repo / FLOW_DIR / "_config.yml").read_bytes()

    with TestClient(app) as client:
        res = client.patch(
            "/configs/demo/keboola.flow/555", json={"name": "From REST"}, headers=AUTH
        )

    assert res.status_code == 200, res.text
    api.update_config.assert_called_once()
    assert "production_unchanged" not in res.text
    assert "NOT_GOVERNED" not in res.headers.get("Kbagent-Warnings", "")
    assert (repo / FLOW_DIR / "_config.yml").read_bytes() == before
