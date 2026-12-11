"""`sync ci-init --runs-on` and the workflows of another sync directory (#1065, b4)."""

from __future__ import annotations

import dataclasses
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.services.sync_ci_service import ci_init
from keboola_agent_cli.services.sync_doctor_service import SyncDoctorService
from keboola_agent_cli.sync.ci_templates import WORKFLOWS, CiTemplateParams, is_runner_label

runner = CliRunner()

PARAMS = CiTemplateParams(
    directory="kbc",
    base_branch="main",
    kbagent_version="1.5.0",
    environment="keboola-production",
    project_id="77",
)
SELF_HOSTED = ("self-hosted", "linux", "x64")


def _sync_tree(path: Path) -> Path:
    (path / ".keboola").mkdir(parents=True)
    manifest = {
        "version": 2,
        "project": {"id": 77, "apiHost": "connection.keboola.com"},
        "naming": {},
        "gitBranching": {"enabled": True, "defaultBranch": "main"},
        "prMode": True,
    }
    (path / ".keboola" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def tree(repo: Path) -> Path:
    return _sync_tree(repo / "kbc")


def _runners(repo: Path) -> list[Any]:
    """``runs-on`` of every job of every workflow file in the repository."""
    return [
        job["runs-on"]
        for template in WORKFLOWS
        for job in yaml.safe_load((repo / template.path).read_text(encoding="utf-8"))[
            "jobs"
        ].values()
    ]


def _edit(repo: Path, change: Callable[[str], str], names: set[str] | None = None) -> None:
    for template in WORKFLOWS:
        if names is None or template.name in names:
            path = repo / template.path
            path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {t.path: (repo / t.path).read_bytes() for t in WORKFLOWS}


class TestTemplates:
    @pytest.mark.parametrize("template", WORKFLOWS, ids=lambda t: t.name)
    @pytest.mark.parametrize(
        ("labels", "expected"),
        [
            (("ubuntu-latest",), "ubuntu-latest"),
            (("kbc-runner",), "kbc-runner"),
            (SELF_HOSTED, list(SELF_HOSTED)),
            # YAML would read these as a boolean, a number or null.
            (("true",), "true"),
            (("24.04", "null"), ["24.04", "null"]),
        ],
    )
    def test_every_job_uses_the_runner(
        self, template: Any, labels: tuple[str, ...], expected: Any
    ) -> None:
        params = dataclasses.replace(PARAMS, runs_on=labels)
        jobs = yaml.safe_load(template.render(params))["jobs"]
        assert [job["runs-on"] for job in jobs.values()] == [expected] * len(jobs)

    def test_the_default_renders_as_before(self) -> None:
        # Unquoted, so a workflow an older kbagent wrote is still `unchanged`.
        for template in WORKFLOWS:
            assert "    runs-on: ubuntu-latest\n" in template.render(PARAMS)

    @pytest.mark.parametrize(
        "label",
        [
            *("", "-x", "a b", "a,b", "x\n", "x\n    steps: []", "${{ vars.R }}"),
            *("a'b", "[a]", "a: b", "#x", "*x", "x" * 101, "\u00e9"),
        ],
    )
    def test_unsafe_labels(self, label: str) -> None:
        assert not is_runner_label(label)


class TestRunsOn:
    def test_option_lands_in_every_job(self, repo: Path, tree: Path) -> None:
        result = ci_init(tree, kbagent_version="1.5.0", runs_on=SELF_HOSTED)
        assert result.runs_on == list(SELF_HOSTED)
        assert result.runs_on_source == "option"
        assert all(value == list(SELF_HOSTED) for value in _runners(repo))

    def test_default(self, repo: Path, tree: Path) -> None:
        result = ci_init(tree, kbagent_version="1.5.0")
        assert (result.runs_on, result.runs_on_source) == (["ubuntu-latest"], "default")

    @pytest.mark.parametrize("force", [False, True])
    def test_rerun_keeps_the_runner(self, repo: Path, tree: Path, force: bool) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=SELF_HOSTED)
        result = ci_init(tree, kbagent_version="1.5.0", force=force)
        assert {f.status for f in result.files} == {"unchanged"}
        assert (result.runs_on, result.runs_on_source) == (list(SELF_HOSTED), "workflows")

    def test_upgrade_with_force_keeps_the_runner(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"])
        ci_init(tree, kbagent_version="1.5.1", force=True)
        assert set(_runners(repo)) == {"kbc-runner"}

    def test_hand_edited_runner_with_crlf_is_kept(self, repo: Path, tree: Path) -> None:
        """What the testers did by hand: another runs-on form, a Windows checkout."""
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, lambda t: t.replace("runs-on: ubuntu-latest", "runs-on: [self-hosted, linux]"))
        for template in WORKFLOWS:
            path = repo / template.path
            path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        ci_init(tree, kbagent_version="1.5.0", force=True)
        assert all(value == ["self-hosted", "linux"] for value in _runners(repo))

    def test_a_workflow_an_older_kbagent_did_not_write_gets_the_runner(
        self, repo: Path, tree: Path
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"])
        (repo / WORKFLOWS[-1].path).unlink()
        ci_init(tree, kbagent_version="1.5.0")
        assert set(_runners(repo)) == {"kbc-runner"}

    @pytest.mark.parametrize(
        ("change", "names", "reason"),
        [
            (lambda t: t.replace("ubuntu-latest", "kbc-runner"), {"check"}, "different runners"),
            (lambda t: t.replace("ubuntu-latest", "${{ vars.R }}"), None, "plain labels"),
            (lambda t: t.replace("ubuntu-latest", "{group: kbc}"), None, "plain labels"),
            (lambda t: t.replace("ubuntu-latest", "[]"), None, "plain labels"),
            (lambda t: "<<<<<<< HEAD\n" + t, {"digest"}, "not valid YAML"),
        ],
        ids=["mixed", "expression", "group", "empty", "broken"],
    )
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_a_runner_it_cannot_keep_needs_the_option(
        self, repo: Path, tree: Path, change: Any, names: Any, reason: str, dry_run: bool
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, change, names)
        before = _snapshot(repo)
        with pytest.raises(KeboolaApiError, match=reason) as exc:
            ci_init(tree, kbagent_version="1.5.0", force=True, dry_run=dry_run)
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert exc.value.details == {"options": ["--runs-on"]}
        assert _snapshot(repo) == before
        # The option repairs it.
        ci_init(tree, kbagent_version="1.5.0", force=True, runs_on=["kbc-runner"])
        assert set(_runners(repo)) == {"kbc-runner"}

    def test_another_runner_needs_force_like_any_change(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        with pytest.raises(KeboolaApiError) as exc:
            ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"])
        assert exc.value.error_code == ErrorCode.ALREADY_EXISTS
        assert set(_runners(repo)) == {"ubuntu-latest"}

    @pytest.mark.parametrize("form", ['"kbc-runner"', "[kbc-runner]", "kbc-runner  # ours"])
    def test_another_notation_of_the_same_runner_is_unchanged(
        self, tmp_path: Path, repo: Path, tree: Path, form: str
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"])
        _edit(repo, lambda t: t.replace("runs-on: 'kbc-runner'", f"runs-on: {form}"))
        result = ci_init(tree, kbagent_version="1.5.0")
        assert {f.status for f in result.files} == {"unchanged"}
        assert TestDoctor()._check(tmp_path, tree)["status"] == "pass"


GATED = {"apply", "apply-deletions", "drift-reject"}


def _environments(repo: Path) -> list[Any]:
    return [
        yaml.safe_load((repo / t.path).read_text(encoding="utf-8"))["jobs"]["apply"]["environment"]
        for t in WORKFLOWS
        if t.name in GATED
    ]


def _posts_comment(repo: Path) -> bool:
    return "Post the plan comment" in (repo / WORKFLOWS[0].path).read_text(encoding="utf-8")


class TestEnvironmentAndPlanAreKept:
    """A reset Environment has no reviewers: the next apply would run unapproved."""

    def test_force_keeps_both_and_says_so(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate", plan_comment=False)
        result = ci_init(tree, kbagent_version="1.5.1", force=True)
        assert _environments(repo) == ["prod-gate"] * 3
        assert not _posts_comment(repo)
        assert (result.environment, result.environment_source) == ("prod-gate", "workflows")
        assert (result.plan_comment, result.plan_comment_source) == (False, "workflows")
        assert result.required_settings["environment"] == "prod-gate"

    def test_rerun_without_options_is_unchanged(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate", plan_comment=False)
        result = ci_init(tree, kbagent_version="1.5.0")
        assert {f.status for f in result.files} == {"unchanged"}

    def test_the_options_change_both(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate", plan_comment=False)
        result = ci_init(
            tree, kbagent_version="1.5.0", environment="other", plan_comment=True, force=True
        )
        assert _environments(repo) == ["other"] * 3
        assert _posts_comment(repo)
        assert (result.environment_source, result.plan_comment_source) == ("option", "option")

    def test_first_run_uses_the_defaults(self, repo: Path, tree: Path) -> None:
        result = ci_init(tree, kbagent_version="1.5.0")
        assert (result.environment, result.environment_source) == ("keboola-production", "default")
        assert (result.plan_comment, result.plan_comment_source) == (True, "default")

    @pytest.mark.parametrize("form", ["prod-gate", '"prod-gate"', "{name: prod-gate}"])
    def test_hand_edited_notation(self, repo: Path, tree: Path, form: str) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate")
        _edit(repo, lambda t: t.replace("environment: 'prod-gate'", f"environment: {form}"))
        ci_init(tree, kbagent_version="1.5.0", force=True)
        assert _environments(repo) == ["prod-gate"] * 3

    @pytest.mark.parametrize(
        ("change", "names"),
        [
            (lambda t: t.replace("'keboola-production'", "'prod-gate'"), {"apply"}),
            (lambda t: t.replace("    environment: 'keboola-production'\n", ""), {"apply"}),
            (lambda t: t.replace("    environment: 'keboola-production'\n", ""), GATED),
            (lambda t: t.replace("'keboola-production'", "${{ vars.E }}"), GATED),
            (lambda t: t.replace("'keboola-production'", "Prod gate"), GATED),
        ],
        ids=["mixed", "one-ungated", "all-ungated", "expression", "unwritable"],
    )
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_an_environment_it_cannot_keep_needs_the_option(
        self, repo: Path, tree: Path, change: Any, names: set[str], dry_run: bool
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, change, names)
        before = _snapshot(repo)
        with pytest.raises(KeboolaApiError, match="pass --environment") as exc:
            ci_init(tree, kbagent_version="1.5.0", force=True, dry_run=dry_run)
        assert exc.value.error_code == ErrorCode.INVALID_ARGUMENT
        assert exc.value.details == {"options": ["--environment"]}
        assert _snapshot(repo) == before
        ci_init(tree, kbagent_version="1.5.0", force=True, environment="prod-gate")
        assert _environments(repo) == ["prod-gate"] * 3

    @pytest.mark.parametrize("remove", [False, True])
    def test_a_plan_it_cannot_keep_needs_the_option(
        self, repo: Path, tree: Path, remove: bool
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0", plan_comment=False)
        if remove:
            (repo / WORKFLOWS[0].path).unlink()
        else:
            _edit(repo, lambda t: t.replace("Write the plan to the job", "Renamed"), {"check"})
        with pytest.raises(KeboolaApiError, match="--plan-comment or --no-plan-comment") as exc:
            ci_init(tree, kbagent_version="1.5.0", force=True)
        assert exc.value.details == {"options": ["--plan-comment"]}
        ci_init(tree, kbagent_version="1.5.0", force=True, plan_comment=False)
        assert not _posts_comment(repo)

    def test_missing_apply_workflows_need_the_environment(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate")
        for template in WORKFLOWS:
            if template.name in GATED:
                (repo / template.path).unlink()
        with pytest.raises(KeboolaApiError, match="pass --environment"):
            ci_init(tree, kbagent_version="1.5.0")

    def test_several_unknown_settings_are_named_at_once(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, lambda t: "<<<<<<< HEAD\n" + t)
        with pytest.raises(KeboolaApiError) as exc:
            ci_init(tree, kbagent_version="1.5.0", force=True)
        wanted = ["--runs-on", "--environment", "--plan-comment"]
        assert exc.value.details == {"options": wanted}

    def test_doctor_repair_commands_repeat_both(
        self, tmp_path: Path, repo: Path, tree: Path
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate", plan_comment=False)
        check = TestDoctor()._check
        _edit(repo, lambda t: t + "# edited\n", {"digest"})
        wanted = "--environment prod-gate --no-plan-comment"
        assert f"{wanted} --force" in check(tmp_path, tree)["fix"]
        _edit(repo, lambda t: t.replace('"1.5.0"', '"1.4.0"'))
        assert f"{wanted} --force" in check(tmp_path, tree, "kbagent_version")["fix"]

    def test_doctor_asks_for_an_ungated_apply(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, lambda t: t.replace("    environment: 'keboola-production'\n", ""), {"apply"})
        check = TestDoctor()._check(tmp_path, tree)
        assert check["status"] == "warn"
        assert "--environment NAME" in check["fix"]

    def test_cli_pair_and_verify(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        run = TestCli()._ci_init
        run(tmp_path, tree, "--no-plan-comment", "--environment", "prod-gate")
        result = run(tmp_path, tree, "--force", "--verify")
        report = json.loads(result.stdout)["data"]["verify"]
        assert report["environment"] == "prod-gate"
        assert next(c for c in report["checks"] if c["check"] == "workflows")["status"] == "pass"
        result = run(tmp_path, tree, "--force", "--plan-comment")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data"]["plan_comment_source"] == "option"
        assert _posts_comment(repo)

    def test_human_output_says_what_was_kept(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", environment="prod-gate", plan_comment=False)
        result = runner.invoke(
            app,
            ["--config-dir", str(tmp_path / "cfg"), "sync", "ci-init", "-d", str(tree),
             "--kbagent-version", "1.5.0"],
        )  # fmt: skip
        text = " ".join(result.output.split())
        assert "Environment: prod-gate (kept from the existing workflows)." in text
        assert "Plan: the job summary (kept from the existing workflows)." in text


class TestOtherSyncDirectory:
    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_refused_and_named(self, repo: Path, tree: Path, force: bool, dry_run: bool) -> None:
        second = _sync_tree(repo / "other")
        ci_init(tree, kbagent_version="1.5.0")
        before = _snapshot(repo)
        with pytest.raises(KeboolaApiError, match="'kbc'") as exc:
            ci_init(second, kbagent_version="1.5.0", force=force, dry_run=dry_run)
        assert exc.value.error_code == ErrorCode.ALREADY_EXISTS
        assert exc.value.details is not None
        assert exc.value.details["directories"] == ["kbc"]
        assert set(exc.value.details["files"]) == {t.path for t in WORKFLOWS}
        assert _snapshot(repo) == before

    def test_root_tree_owns_its_workflows(self, repo: Path) -> None:
        _sync_tree(repo)
        nested = _sync_tree(repo / "nested")
        ci_init(repo, kbagent_version="1.5.0")
        with pytest.raises(KeboolaApiError, match="'\\.'"):
            ci_init(nested, kbagent_version="1.5.0", force=True)

    @pytest.mark.parametrize(
        "form",
        [
            'SYNC_DIR: "kbc"',
            "SYNC_DIR: kbc",
            "SYNC_DIR: kbc/",
            "SYNC_DIR: './kbc'  # ours",
            "\"SYNC_DIR\": 'kbc'",
            "'SYNC_DIR' : kbc",
        ],
    )
    def test_hand_edited_directory(self, repo: Path, tree: Path, form: str) -> None:
        second = _sync_tree(repo / "other")
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, lambda t: t.replace("SYNC_DIR: 'kbc'", form))
        assert form in (repo / WORKFLOWS[0].path).read_text()
        with pytest.raises(KeboolaApiError, match="'kbc'"):
            ci_init(second, kbagent_version="1.5.0", force=True)
        # The directory itself may still repair its files.
        ci_init(tree, kbagent_version="1.5.0", force=True)

    @pytest.mark.parametrize("env", ["{SYNC_DIR: kbc}", "{A: '1', \"SYNC_DIR\": \"kbc\", B: '2'}"])
    def test_flow_style_env(self, repo: Path, tree: Path, env: str) -> None:
        text = f"jobs:\n  check:\n    runs-on: ubuntu-latest\n    env: {env}\n"
        assert yaml.safe_load(text)["jobs"]["check"]["env"]["SYNC_DIR"] == "kbc"
        path = repo / WORKFLOWS[0].path
        path.parent.mkdir(parents=True)
        path.write_text(text)
        second = _sync_tree(repo / "other")
        with pytest.raises(KeboolaApiError, match="'kbc'"):
            ci_init(second, kbagent_version="1.5.0", force=True)

    def test_a_renamed_directory_may_take_its_workflows_over(self, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        renamed = repo / "keboola"
        tree.rename(renamed)
        ci_init(renamed, kbagent_version="1.5.0", force=True)
        apply = yaml.safe_load((repo / ".github/workflows/kbagent-apply.yml").read_text())
        assert apply["jobs"]["apply"]["env"]["SYNC_DIR"] == "keboola"


class TestDoctor:
    def _check(self, tmp_path: Path, directory: Path, name: str = "workflows") -> dict[str, Any]:
        service = SyncDoctorService(
            ConfigStore(config_dir=tmp_path / "cfg"), gh_path=lambda _name: None
        )
        return next(c for c in service.run(directory)["checks"] if c["check"] == name)

    def test_the_runner_is_not_a_difference(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=SELF_HOSTED)
        check = self._check(tmp_path, tree)
        assert check["status"] == "pass"
        assert "self-hosted, linux, x64" in check["message"]

    def test_repair_commands_keep_the_runner(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=SELF_HOSTED)
        wanted = "--runs-on self-hosted --runs-on linux --runs-on x64"
        _edit(repo, lambda t: t + "# edited\n", {"check"})
        assert f"{wanted} --force" in self._check(tmp_path, tree)["fix"]
        _edit(repo, lambda t: t.replace('"1.5.0"', '"1.4.0"'))
        assert f"{wanted} --force" in self._check(tmp_path, tree, "kbagent_version")["fix"]
        (repo / WORKFLOWS[0].path).unlink()
        assert wanted in self._check(tmp_path, tree)["fix"]

    def test_mixed_runners_warn(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        ci_init(tree, kbagent_version="1.5.0")
        _edit(repo, lambda t: t.replace("ubuntu-latest", "kbc-runner"), {"check"})
        check = self._check(tmp_path, tree)
        assert check["status"] == "warn"
        assert "different runners" in check["message"]
        assert "--runs-on LABEL" in check["fix"]

    def test_workflows_of_another_directory_fail(
        self, tmp_path: Path, repo: Path, tree: Path
    ) -> None:
        second = _sync_tree(repo / "other")
        ci_init(tree, kbagent_version="1.5.0")
        check = self._check(tmp_path, second)
        assert check["status"] == "fail"
        assert "'kbc'" in check["message"]
        assert "--force" not in (check.get("fix") or "")
        assert self._check(tmp_path, second, "kbagent_version")["status"] == "skip"


def _shared_runner_warnings(result: Any) -> list[dict[str, Any]]:
    warnings = json.loads(result.stdout).get("warnings") or []
    return [w for w in warnings if w["code"] == "RUNNER_SHARED_WITH_PRODUCTION"]


class TestCli:
    def _invoke(self, tmp_path: Path, *args: str) -> Any:
        return runner.invoke(app, ["--config-dir", str(tmp_path / "cfg"), *args])

    def _ci_init(self, tmp_path: Path, tree: Path, *args: str) -> Any:
        return self._invoke(
            tmp_path, "--json", "sync", "ci-init", "-d", str(tree),
            "--kbagent-version", "1.5.0", *args,
        )  # fmt: skip

    def test_repeated_option(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        result = self._ci_init(tmp_path, tree, "--runs-on", "self-hosted", "--runs-on", "linux")
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["runs_on"] == ["self-hosted", "linux"]
        assert data["runs_on_source"] == "option"
        assert all(value == ["self-hosted", "linux"] for value in _runners(repo))

    @pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--verify"]])
    def test_runner_shared_with_production_warns(
        self, tmp_path: Path, repo: Path, tree: Path, extra: list[str]
    ) -> None:
        result = self._ci_init(tmp_path, tree, "--runs-on", "kbc-runner", *extra)
        (warning,) = _shared_runner_warnings(result)
        assert warning["runs_on"] == ["kbc-runner"]
        assert "ephemeral" in warning["message"]
        if "--verify" not in extra:  # exit 1 there is the doctor's
            assert result.exit_code == 0, result.output

    def test_kept_runner_warns_again_and_the_default_never(
        self, tmp_path: Path, repo: Path, tree: Path
    ) -> None:
        assert _shared_runner_warnings(self._ci_init(tmp_path, tree)) == []
        ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"], force=True)
        assert len(_shared_runner_warnings(self._ci_init(tmp_path, tree))) == 1

    @pytest.mark.parametrize("value", ["", "a,b", "${{ vars.R }}", "x\n    steps: []"])
    def test_bad_label_exits_2(self, tmp_path: Path, repo: Path, tree: Path, value: str) -> None:
        result = self._ci_init(tmp_path, tree, "--runs-on", value)
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["error"]["code"] == "INVALID_ARGUMENT"
        assert not (repo / ".github").exists()

    def test_verify_accepts_the_runner(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        result = self._ci_init(tmp_path, tree, "--runs-on", "kbc-runner", "--verify")
        checks = json.loads(result.output)["data"]["verify"]["checks"]
        assert next(c for c in checks if c["check"] == "workflows")["status"] == "pass"

    def test_human_output_says_the_runner_was_kept(
        self, tmp_path: Path, repo: Path, tree: Path
    ) -> None:
        ci_init(tree, kbagent_version="1.5.0", runs_on=["kbc-runner"])
        result = self._invoke(
            tmp_path, "sync", "ci-init", "-d", str(tree), "--kbagent-version", "1.5.0"
        )
        assert result.exit_code == 0, result.output
        text = " ".join(result.output.split())
        assert "Runner: kbc-runner (kept from the existing workflows)." in text
        assert "Warning:" in text
        assert "ephemeral" in text

    def test_other_directory_exits_1(self, tmp_path: Path, repo: Path, tree: Path) -> None:
        second = _sync_tree(repo / "other")
        ci_init(tree, kbagent_version="1.5.0")
        result = self._ci_init(tmp_path, second, "--force")
        assert result.exit_code == 1, result.output
        error = json.loads(result.output)["error"]
        assert error["code"] == "ALREADY_EXISTS"
        assert error["details"]["directories"] == ["kbc"]

    @pytest.mark.parametrize(
        ("options", "code"),
        [
            (["--runs-on", "x"], "USAGE_ERROR"),
            (["--pr-mode", "--runs-on", "x"], "USAGE_ERROR"),
            (["--pr-mode", "--ci", "--runs-on", "${{ x }}"], "INVALID_ARGUMENT"),
        ],
    )
    def test_init_checks_the_option_before_it_writes(
        self, tmp_path: Path, repo: Path, options: list[str], code: str
    ) -> None:
        target = repo / "new"
        target.mkdir()
        result = self._invoke(
            tmp_path, "--json", "sync", "init", "--project", "demo", "-d", str(target), *options
        )
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["error"]["code"] == code
        assert not (target / ".keboola").exists()

    def test_init_ci_passes_the_runner_on(
        self, tmp_path: Path, repo: Path, tree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`sync init --pr-mode --ci --runs-on` hands the labels to its ci-init step and warns."""
        seen: dict[str, Any] = {}

        def fake_ci_init(directory: Path, **kwargs: Any) -> Any:
            seen.update(kwargs)
            return ci_init(directory, kbagent_version="1.5.0", **kwargs)

        class FakeSync:
            def init_sync(self, **_kwargs: Any) -> dict[str, Any]:
                return {"project_alias": "demo", "project_id": 77}

            def pull(self, **_kwargs: Any) -> dict[str, Any]:
                return {}

            def run(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:  # the doctor step
                raise ConfigError("stop here")

        monkeypatch.setattr("keboola_agent_cli.commands._sync_init_ci.ci_init", fake_ci_init)
        for module in ("sync", "_sync_init_ci"):
            monkeypatch.setattr(
                f"keboola_agent_cli.commands.{module}.get_service", lambda *_a: FakeSync()
            )
        result = self._invoke(
            tmp_path, "--json", "sync", "init", "--project", "demo", "-d", str(tree),
            "--pr-mode", "--ci", "--runs-on", "self-hosted", "--runs-on", "linux",
        )  # fmt: skip
        assert seen == {"runs_on": ("self-hosted", "linux")}
        assert all(value == ["self-hosted", "linux"] for value in _runners(repo))
        assert len(_shared_runner_warnings(result)) == 1
        assert result.exit_code == 5, result.output
