"""A PR-mode tree in a real temporary git repository (#1065 tests).

The tree has one tracked flow (``keboola.flow`` / ``555``), one SQL
transformation (``keboola.snowflake-transformation`` / ``777``) and a bare
``origin`` remote, all committed on ``main``. ``PROJECT_ID`` and ``STACK``
match the project :func:`register_project` adds.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.models import ProjectConfig

PROJECT_ID = 123
STACK = "https://connection.keboola.com"
FLOW_DIR = "main/other/keboola.flow/my-flow"
TRANSFORMATION_DIR = "main/transformation/keboola.snowflake-transformation/my-sql"
EXTRACTOR_DIR = "main/extractor/keboola.ex-http/api"

EXTRACTOR_YAML = """version: 2
name: API
description: ''
parameters:
  baseUrl: https://example.com
_keboola:
  component_id: keboola.ex-http
  config_id: '321'
"""

ROW_YAML = """version: 2
name: Users
description: ''
parameters:
  endpoint: users
_keboola:
  component_id: keboola.ex-http
  row_id: r1
"""

FLOW_YAML = """version: 2
name: My flow
description: ''
parameters: {}
_configuration_extra:
  phases:
  - id: p1
    name: Phase
    next: []
  tasks:
  - id: t1
    name: Task
    phase: p1
    task:
      mode: run
      componentId: keboola.ex-http
      configId: '1'
    enabled: true
_keboola:
  component_id: keboola.flow
  config_id: '555'
"""

TRANSFORMATION_YAML = """version: 2
name: My SQL
description: ''
parameters:
  blocks:
  - name: Blocks
    codes:
    - name: Code
      script:
      - CREATE TABLE "out" AS SELECT * FROM "orders";
_keboola:
  component_id: keboola.snowflake-transformation
  config_id: '777'
"""


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def manifest(pr_mode: bool = True, project_id: int = PROJECT_ID) -> dict[str, Any]:
    return {
        "version": 3,
        "project": {"id": project_id, "apiHost": STACK.removeprefix("https://")},
        "gitBranching": {"enabled": True, "defaultBranch": "main"},
        "prMode": pr_mode,
        "naming": {},
        "branches": [{"id": 1, "path": "main"}],
        "configurations": [
            {
                "branchId": 1,
                "componentId": "keboola.flow",
                "id": "555",
                "path": "other/keboola.flow/my-flow",
            },
            {
                "branchId": 1,
                "componentId": "keboola.snowflake-transformation",
                "id": "777",
                "path": "transformation/keboola.snowflake-transformation/my-sql",
            },
            {
                "branchId": 1,
                "componentId": "keboola.ex-http",
                "id": "321",
                "path": "extractor/keboola.ex-http/api",
                "rows": [{"id": "r1", "path": "rows/users"}],
            },
        ],
    }


def make_repo(tmp_path: Path, *, pr_mode: bool = True, project_id: int = PROJECT_ID) -> Path:
    """A committed PR-mode tree with an ``origin`` bare remote; returns the repo root."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "tester@example.com")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "remote", "add", "origin", str(origin))
    (repo / ".keboola").mkdir()
    (repo / ".keboola" / "manifest.json").write_text(
        json.dumps(manifest(pr_mode, project_id), indent=2), encoding="utf-8"
    )
    for rel, body in (
        (FLOW_DIR, FLOW_YAML),
        (TRANSFORMATION_DIR, TRANSFORMATION_YAML),
        (EXTRACTOR_DIR, EXTRACTOR_YAML),
        (f"{EXTRACTOR_DIR}/rows/users", ROW_YAML),
    ):
        (repo / rel).mkdir(parents=True)
        (repo / rel / "_config.yml").write_text(body, encoding="utf-8", newline="")
    (repo / "README.md").write_text("project\n", encoding="utf-8", newline="")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def register_project(
    config_dir: Path, alias: str = "demo", project_id: int = PROJECT_ID
) -> ConfigStore:
    store = ConfigStore(config_dir=config_dir)
    if alias in store.load().projects:
        return store
    store.add_project(
        alias,
        ProjectConfig(stack_url=STACK, token="901-test-token", project_id=project_id),
    )
    return store


def start_change(repo: Path, branch: str = "my-change", title: str = "My change") -> None:
    """Open a change by hand, the way `kbagent change create` records it."""
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", branch)
    git(repo, "config", f"branch.{branch}.kbagentChange", title)
    git(repo, "config", f"branch.{branch}.kbagentChangeBase", base)
