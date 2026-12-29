"""Run the shell of generated workflow steps with fake ``kbagent`` / ``gh`` (#1065 v5 E2E).

The v5 live E2E found two steps whose log said nothing useful: the reject
preview printed only ``status: error`` (D4) and the apply dropped the
``sync receipt prs`` warnings (D2). These tests run the real ``run:`` script
of each step under bash, with ``kbagent`` and ``gh`` replaced by scripts on
``PATH``, and check what reaches the job log and the PR comment.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from keboola_agent_cli.sync.ci_templates import WORKFLOWS, CiTemplateParams

needs_jq = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None or os.name == "nt",
    reason="needs bash and jq",
)

PARAMS = CiTemplateParams(
    directory="keboola",
    base_branch="main",
    kbagent_version="1.4.0",
    environment="keboola-production",
    project_id="4321",
)


def _step(workflow: str, name: str) -> dict[str, Any]:
    template = next(t for t in WORKFLOWS if t.name == workflow)
    data = yaml.safe_load(template.render(PARAMS))
    for job in data["jobs"].values():
        for step in job["steps"]:
            if step.get("name") == name:
                return step
    raise AssertionError(f"no step {name!r}")


def _fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _run(tmp_path: Path, script: str, kbagent_output: str, kbagent_exit: int) -> Any:
    """Run ``script`` like GitHub does (``bash -e``); ``kbagent`` prints ``kbagent_output``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    payload = tmp_path / "kbagent-output.json"
    payload.write_text(kbagent_output, encoding="utf-8")
    # The fixture simulates the command after the rights preflight.
    _fake(
        bin_dir,
        "kbagent",
        f'if [ "$1 $2" = "sync doctor" ]; then exit 0; fi\ncat "{payload}"\nexit {kbagent_exit}',
    )
    # `gh pr comment N --body-file F` keeps the comment for the test.
    _fake(
        bin_dir,
        "gh",
        f'while [ $# -gt 0 ]; do [ "$1" = --body-file ] && cp "$2" "{tmp_path}/comment.md"; shift; done',
    )
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    output = tmp_path / "github-output"
    output.touch()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(output),
        "SYNC_DIR": "keboola",
        "PR_NUMBER": "23",
        "ENVIRONMENT": "keboola-production",
        "RUN_URL": "https://github.com/acme/kbc/actions/runs/1",
    }
    return subprocess.run(
        ["bash", "-e", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )


def _comment(tmp_path: Path) -> str:
    return (tmp_path / "comment.md").read_text(encoding="utf-8")


@needs_jq
class TestRejectPreviewLog:
    """D4: the log names the error code and message; the comment names the code only."""

    SCRIPT = _step("drift-reject", "Preview the rejection")["run"]

    def test_failed_preview_logs_code_and_message(self, tmp_path: Path) -> None:
        envelope = {
            "status": "error",
            "error": {
                "code": "CONFIG_ERROR",
                "message": "Cannot read origin/main: git fetch origin failed:\nfatal: could not "
                "read Username",
            },
        }
        result = _run(tmp_path, self.SCRIPT, json.dumps(envelope), 5)
        assert result.returncode == 5
        lines = result.stdout.splitlines()
        assert "status: error" in lines
        assert (
            "error: CONFIG_ERROR: Cannot read origin/main: git fetch origin failed: fatal: "
            "could not read Username" in lines
        )
        comment = _comment(tmp_path)
        assert "the preview failed (exit 5, CONFIG_ERROR)" in comment
        assert "step *Preview the rejection*" in comment
        # A short generic reason only: no message text, and no empty table.
        assert "could not read Username" not in comment
        assert "| Configuration |" not in comment

    def test_long_message_is_cut_and_one_line(self, tmp_path: Path) -> None:
        envelope = {"status": "error", "error": {"code": "X", "message": "a\r\n" + "b" * 1000}}
        result = _run(tmp_path, self.SCRIPT, json.dumps(envelope), 1)
        line = next(ln for ln in result.stdout.splitlines() if ln.startswith("error: X: "))
        assert len(line) == len("error: X: ") + 300
        assert "\r" not in line

    def test_error_code_that_is_not_an_identifier_never_reaches_the_comment(
        self, tmp_path: Path
    ) -> None:
        envelope = {"status": "error", "error": {"code": "<b>@team</b>", "message": "m"}}
        _run(tmp_path, self.SCRIPT, json.dumps(envelope), 1)
        comment = _comment(tmp_path)
        assert "the preview failed (exit 1)" in comment
        assert "@team" not in comment

    def test_unreadable_output_still_comments(self, tmp_path: Path) -> None:
        result = _run(tmp_path, self.SCRIPT, "Traceback (most recent call last)", 1)
        assert result.returncode == 1
        assert "the preview failed (exit 1)" in _comment(tmp_path)

    def test_refused_configs_and_warnings_are_logged(self, tmp_path: Path) -> None:
        payload = {
            "status": "ok",
            "warnings": [{"code": "BASE_NOT_FETCHED", "message": "local copy used"}],
            "data": {
                "status": "dry_run",
                "configs": [
                    {"config": "c/1", "remote_version": 8, "expected_version": 8,
                     "action": "overwrite"},
                    {"config": "c/2", "remote_version": 9, "expected_version": 7,
                     "action": "refused"},
                ],
                "errors": [{"config": "c/2", "error_code": "SYNC_CONFLICT",
                            "message": "changed again"}],
            },
        }  # fmt: skip
        result = _run(tmp_path, self.SCRIPT, json.dumps(payload), 1)
        assert "warning: BASE_NOT_FETCHED: local copy used" in result.stdout
        assert "refused: c/2 SYNC_CONFLICT: changed again" in result.stdout
        comment = _comment(tmp_path)
        assert "| `c/1` | 8 | 8 | overwrite |" in comment
        assert "- `c/2` refused: SYNC_CONFLICT" in comment

    def test_a_malicious_config_key_cannot_start_a_workflow_command(self, tmp_path: Path) -> None:
        """Review NB-2: a Drift PR body is editable; its keys reach the log and the comment."""
        payload = {
            "status": "ok",
            "data": {
                "status": "dry_run",
                "configs": [{"config": "x/y\n::add-mask::z`|", "remote_version": 8,
                             "expected_version": 7, "action": "refused"}],
                "errors": [{"config": "x/y\r\n::error::forged", "error_code": "A\nB",
                            "message": "m\u0007"}],
            },
        }  # fmt: skip
        result = _run(tmp_path, self.SCRIPT, json.dumps(payload), 1)
        assert not any(line.startswith("::") for line in result.stdout.splitlines())
        assert "refused: x/y ::error::forged A B: m " in result.stdout.splitlines()
        comment = _comment(tmp_path)
        assert not any(line.startswith("::") for line in comment.splitlines())
        assert "| `x/y ::add-mask::z__` | 8 | 7 | refused |" in comment
        assert "- `x/y ::error::forged` refused: A B" in comment

    def test_successful_preview_has_the_table(self, tmp_path: Path) -> None:
        payload = {
            "status": "ok",
            "data": {"status": "dry_run", "errors": [], "configs": [
                {"config": "c/1", "remote_version": 8, "expected_version": 8,
                 "action": "overwrite"}]},
        }  # fmt: skip
        result = _run(tmp_path, self.SCRIPT, json.dumps(payload), 0)
        assert result.returncode == 0
        comment = _comment(tmp_path)
        assert "After an approval of the `keboola-production` environment" in comment
        assert "| `c/1` | 8 | 8 | overwrite |" in comment


@needs_jq
class TestApplyPrsWarnings:
    """D2 (template part): the apply logs why a PR author or title is missing."""

    SCRIPT = _step("apply", "Find the merged pull requests")["run"]

    def test_warnings_reach_the_job_log(self, tmp_path: Path) -> None:
        payload = {
            "status": "ok",
            "warnings": [{"code": "GH_UNAVAILABLE", "message": "gh pr view 18 failed:\nHTTP 403"}],
            "data": {"change_description": "PR #18 6886439 by unknown:", "prs": [{"number": 18}]},
        }
        result = _run(tmp_path, self.SCRIPT, json.dumps(payload), 0)
        assert result.returncode == 0, result.stderr
        assert (
            "warning: GH_UNAVAILABLE: gh pr view 18 failed: HTTP 403" in result.stdout.splitlines()
        )
        outputs = (tmp_path / "github-output").read_text(encoding="utf-8")
        assert "PR #18 6886439 by unknown:" in outputs
        assert "included=--included-pr 18" in outputs

    def test_no_warnings_prints_nothing_extra(self, tmp_path: Path) -> None:
        payload = {"status": "ok", "data": {"change_description": "PR #1 a by b: t", "prs": []}}
        result = _run(tmp_path, self.SCRIPT, json.dumps(payload), 0)
        assert result.returncode == 0
        assert "warning:" not in result.stdout


class TestStepsWithoutJq:
    """The same steps, checked where jq is missing (the jq tests above skip there)."""

    def test_reject_preview_uses_the_sanitizing_filters(self) -> None:
        from keboola_agent_cli.sync import ci_templates

        script = _step("drift-reject", "Preview the rejection")["run"]
        for name in ("REJECT_LOG_JQ", "REJECT_TABLE_JQ", "REJECT_REFUSED_JQ"):
            jq = getattr(ci_templates, name)
            assert f"jq -r '{jq}' \"$RUNNER_TEMP/preview.json\"" in script
            assert "'" not in jq  # it sits inside single quotes in the shell
            # Every printed value goes through `one` (control characters, length).
            assert 'gsub("[[:cntrl:]]+"' in jq
        # No other jq call prints a value from the output into the comment.
        assert script.count("jq -r ") == 4  # log, error code, table, refused list

    def test_reject_preview_checks_out_the_base_branch_without_credentials(self) -> None:
        """D3: reconcile falls back to the origin/<base> this checkout writes."""
        template = next(t for t in WORKFLOWS if t.name == "drift-reject")
        preview = yaml.safe_load(template.render(PARAMS))["jobs"]["preview"]
        checkout = preview["steps"][0]
        assert checkout["with"] == {"ref": "main", "persist-credentials": False}

    def test_apply_prints_the_receipt_prs_warnings(self) -> None:
        from keboola_agent_cli.sync.ci_templates import RECEIPT_PRS_WARNINGS_JQ

        script = _step("apply", "Find the merged pull requests")["run"]
        lines = script.splitlines()
        logged = lines.index(f"jq -r '{RECEIPT_PRS_WARNINGS_JQ}' \"$RUNNER_TEMP/prs.json\" || true")
        assert "sync receipt prs" in lines[0] and logged < len(lines) - 1
        assert "'" not in RECEIPT_PRS_WARNINGS_JQ


@pytest.mark.skipif(not shutil.which("bash") or os.name == "nt", reason="requires bash")
@pytest.mark.parametrize(
    ("config", "job_exit", "verified", "expected"),
    [
        ("42", 0, "passed", 0),
        ("42", 0, "missing", 1),
        ("42", 2, "failed", 1),
        ("42", 4, "unverified", 1),
        ("42", 0, "wrong-version", 1),
        ("43", 0, "passed", 0),
    ],
)
def test_post_apply_contract(
    tmp_path: Path, config: str, job_exit: int, verified: str, expected: int
) -> None:
    script = _step("apply", "Verify applied transformation output")["run"]
    root = tmp_path / "keboola" / ".keboola"
    (root / "receipts").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "project": {"id": 1, "apiHost": "example.test"},
                "naming": {},
                "branches": [{"id": 7, "path": "main"}],
                "version": 3,
            }
        )
    )
    name = "20261201T000000Z-abcdef0-abcdef.json"
    target = root / "receipts" / name
    component = "keboola.snowflake-transformation"
    item = {
        "component_id": component,
        "config_id": config,
        "change_type": "modified",
        "written_version": 2,
        "version": 2,
    }
    target.write_text(
        json.dumps(
            {
                "receipt": name,
                "project_id": 1,
                "status": "ok",
                "source_sha": "abcdef0",
                "configs": [item],
            }
        )
    )
    payload = json.dumps(
        {
            "status": "ok",
            "data": {
                "receipt": {
                    "path": f".keboola/receipts/{name}",
                    "status": "ok",
                    "source_sha": "abcdef0",
                }
            },
        }
    )
    contract = json.dumps(
        {
            "config_id": "42",
            "component_id": component,
            "table_id": "out.c-pilot.t",
            "columns": ["v"],
            "rows": [["1"]],
        }
    )
    setup = f"""export GITHUB_STEP_SUMMARY="$RUNNER_TEMP/summary"
export CHECK_JSON='{contract}'
echo '{payload}' > "$RUNNER_TEMP/push.json"
uv() {{ echo "$PWD/tools"; }}
mkdir -p tools
ln -s "{sys.prefix}" tools/keboola-cli
"""
    data = {
        "id": "123",
        "config": "42",
        "status": "success",
        "branchId": 7,
        "result": {"configVersion": 3 if verified == "wrong-version" else 2},
        "verification": {
            "status": "passed" if verified == "wrong-version" else verified,
            "job_id": "123",
            "table_id": "out.c-pilot.t",
        },
    }
    output = json.dumps({"status": "ok", "data": data})
    if job_exit:
        output = json.dumps(
            {
                "error": {
                    "details": {
                        "job_id": "123",
                        "verification": verified,
                        "config_version": 2,
                        "branch_id": 7,
                    }
                }
            }
        )
    run = _run(tmp_path, setup + script, output, job_exit)
    assert bool(run.returncode) == bool(expected), run.stderr
    saved = json.loads(target.read_text())["configs"][0]
    if config == "43":
        assert "verification" not in saved
    else:
        assert saved["verification"]["status"] == (
            verified if verified in {"passed", "failed"} else "unverified"
        )
        assert saved["verification"]["job_id"] == "123"


@pytest.mark.parametrize("conclusion", ["skipped", "failure", "cancelled", "success"])
def test_required_preview_result(tmp_path: Path, conclusion: str) -> None:
    script = _step("preview", "Require a completed preview")["run"]
    # Exercise the generated shell in Git Bash instead of the Windows WSL stub.
    bash = "bash"
    if os.name == "nt":
        git = shutil.which("git")
        assert git
        bash = str(Path(git).parents[1] / "bin" / "bash.exe")
    run = subprocess.run(
        [bash, "-e", "-c", script],
        env={**os.environ, "PREVIEW_RESULT": conclusion},
        cwd=tmp_path,
        check=False,
    )
    assert (run.returncode == 0) == (conclusion == "success")


@needs_jq
def test_plan_artifact_projection(tmp_path: Path) -> None:
    row = {"path": "example", "risk": "write", "details": ["synthetic-private-diff"]}
    payload = json.dumps(
        {
            "data": {
                "markdown": "summary",
                "branch_path": "main",
                "changes": [row],
                "remote_changes": [row],
                "conflicts": [row],
                "skipped_deletions": [row],
                "refused_creates": [row],
            }
        }
    )
    result = _run(tmp_path, _step("check", "Plan")["run"], payload, 0)
    assert result.returncode == 0
    data = json.loads((tmp_path / "runner/plan.json").read_text())
    assert "synthetic-private-diff" not in str(data)
    assert data["changes"] == [{"path": "example", "risk": "write"}]
    assert data["branch_path"] == "main"
    assert data["refused_creates"] == data["skipped_deletions"] == [{"path": "example"}]
    assert (tmp_path / "runner/plan.md").read_text().strip() == "summary"
