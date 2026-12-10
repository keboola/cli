"""``data-app git-change`` / ``git-auth-set`` through the real services against mocked HTTP.

Checks the request bodies and the order of the calls: what the service reads
before it asks or sends, and what a failed or unclear answer leaves the user.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from keboola_agent_cli.cli import app
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.models import ProjectConfig

TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
DS = "https://data-science.keboola.com/v2/apps/42"
APP_URL = DS
CHANGE_URL = f"{DS}/git-repo/change"
DEPLOY_URL = f"{DS}/deployments"
STORAGE = "https://connection.keboola.com/v2/storage"
CONFIG_PATH = "components/keboola.data-apps/configs/c1"
REPO = "https://github.com/acme/dash"
SECRET = "s3cr3t-pass-do-not-leak"
SSH_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAsecretkey\n-----END OPENSSH PRIVATE KEY-----\n"
OK_RESULT = {
    "httpsUrl": REPO,
    "sshUrl": None,
    "isManagedGitRepo": False,
    "branch": "main",
    "authType": "organization",
    "configVersion": "7",
}
WARNING_CODE = "MANAGED_REPOSITORY_WILL_BE_DELETED"
ORG = ["--git-repo", REPO, "--git-auth", "organization"]

runner = CliRunner()


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    directory.mkdir()
    ConfigStore(config_dir=directory).add_project(
        "prod",
        ProjectConfig(
            stack_url="https://connection.keboola.com",
            token=TOKEN,
            project_name="prod",
            project_id=5725,
        ),
    )
    return directory


def _app_record(*, managed: bool = False, branch_id: str | None = None) -> dict:
    return {"id": "42", "configId": "c1", "hasManagedGitRepo": managed, "branchId": branch_id}


def _git_change(config_dir: Path, *args: str, json_mode: bool = True, **kwargs):
    head = ["--config-dir", str(config_dir), *(["--json"] if json_mode else [])]
    command = ["data-app", "git-change", "--project", "prod", "--app-id", "42"]
    return runner.invoke(app, [*head, *command, *args], **kwargs)


def _data(result) -> dict:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["data"]


def _error(result) -> dict:
    assert result.exit_code != 0, result.output
    return json.loads(result.stdout)["error"]


def _sent(httpx_mock, url: str = CHANGE_URL) -> list[dict]:
    return [json.loads(r.content) for r in httpx_mock.get_requests(method="POST", url=url)]


def _calls(httpx_mock) -> list[str]:
    return [f"{r.method} {str(r.url).split('/v2/')[1]}" for r in httpx_mock.get_requests()]


class TestRequest:
    def test_reads_the_app_before_the_change_and_sends_every_field(
        self, httpx_mock, config_dir, monkeypatch
    ) -> None:
        monkeypatch.setenv("MY_PAT", SECRET)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        _data(
            _git_change(
                config_dir,
                "--git-repo",
                REPO,
                "--git-branch",
                "release",
                "--entrypoint",
                "main.py",
                "--git-username",
                "bot",
                "--git-pat-env",
                "MY_PAT",
            )
        )
        assert _calls(httpx_mock) == ["GET apps/42", "POST apps/42/git-repo/change"]
        assert _sent(httpx_mock) == [
            {
                "target": "external",
                "repository": REPO,
                "branch": "release",
                "entrypoint": "main.py",
                "auth": {"type": "password", "username": "bot", "password": SECRET},
            }
        ]

    def test_read_timeout_of_the_change_is_above_the_services_git_timeout(
        self, httpx_mock, config_dir
    ) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        _data(_git_change(config_dir, *ORG))
        [post] = httpx_mock.get_requests(method="POST")
        assert post.extensions["timeout"]["read"] > 120

    def test_unreadable_app_stops_before_the_change(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, status_code=404, json={"error": "no"})
        _error(_git_change(config_dir, *ORG))
        assert _sent(httpx_mock) == []


class TestManagedDeletion:
    def test_leaving_a_managed_repository_warns(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=True))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        [warning] = _data(_git_change(config_dir, *ORG))["warnings"]
        assert warning["code"] == WARNING_CODE
        assert "will be deleted" in warning["message"]
        assert "credentials stop working at once" in warning["message"]
        assert "local clones, remotes, CI, scripts" in warning["message"]

    def test_switch_to_managed_does_not_warn(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=True))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        assert _data(_git_change(config_dir, "--managed"))["warnings"] == []

    def test_dry_run_reads_warns_and_sends_nothing(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=True))
        data = _data(_git_change(config_dir, *ORG, "--dry-run"))
        assert [w["code"] for w in data["warnings"]] == [WARNING_CODE]
        assert _calls(httpx_mock) == ["GET apps/42"]

    def test_dry_run_masks_the_ssh_key(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        result = _git_change(
            config_dir,
            "--git-repo",
            "git@github.com:acme/dash.git",
            "--git-ssh-key-stdin",
            "--dry-run",
            input=SSH_KEY,
        )
        assert _data(result)["request"]["auth"] == {"type": "sshKey", "sshKey": "***"}
        assert "AAAAsecretkey" not in result.output

    @pytest.mark.parametrize(
        ("managed", "target", "says_deleted"),
        [(True, ORG, True), (False, ORG, False), (True, ["--managed"], False)],
    )
    def test_prompt_says_what_this_app_loses(
        self, httpx_mock, config_dir, managed, target, says_deleted
    ) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=managed))
        asked: list[str] = []

        def decline(formatter, yes, message, **kwargs) -> None:
            asked.append(message)
            raise SystemExit(0)

        with patch("keboola_agent_cli.commands._data_app_git_change._confirm_or_abort", decline):
            _git_change(config_dir, *target, json_mode=False)
        [prompt] = asked
        assert ("will be deleted" in prompt) is says_deleted
        assert ("credentials stop working at once" in prompt) is says_deleted
        assert ("Copy the code first" in prompt) is says_deleted
        assert _sent(httpx_mock) == []

    def test_without_yes_and_no_terminal_nothing_is_changed(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=True))
        result = _git_change(config_dir, *ORG, json_mode=False, input="y\n")
        assert result.exit_code == 2, result.output
        assert "CONFIRMATION_REQUIRED" in result.stderr
        assert "will be deleted" in " ".join(result.stderr.split())
        assert _sent(httpx_mock) == []


class TestUnclearOutcome:
    def _fail(self, httpx_mock, failure) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=True))
        if isinstance(failure, int):
            httpx_mock.add_response(
                method="POST", url=CHANGE_URL, status_code=failure, json={"error": "Call again."}
            )
        else:
            httpx_mock.add_exception(failure, method="POST", url=CHANGE_URL)

    @pytest.mark.parametrize("failure", [502, 504, httpx.ReadTimeout("slow")])
    def test_says_the_switch_may_be_done_and_keeps_the_warning(
        self, httpx_mock, config_dir, failure
    ) -> None:
        self._fail(httpx_mock, failure)
        error = _error(_git_change(config_dir, *ORG, "--deploy"))
        assert "The switch may be done" in error["message"]
        assert "Run the same command again" in error["message"]
        assert "verify the resource state" not in error["message"]
        assert "will be deleted" in error["message"]
        assert error["retryable"] is False
        assert error["details"]["outcome_unknown"] is True
        assert [w["code"] for w in error["details"]["warnings"]] == [WARNING_CODE]
        assert len(_sent(httpx_mock)) == 1

    def test_connect_error_does_not_claim_a_switch(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_exception(
            httpx.ConnectError("down"), method="POST", url=CHANGE_URL, is_reusable=True
        )
        with patch("keboola_agent_cli.http_base.time.sleep"):
            error = _error(_git_change(config_dir, *ORG))
        assert "may be done" not in error["message"]

    def test_502_then_204_with_deploy_deploys_the_latest_version(
        self, httpx_mock, config_dir
    ) -> None:
        self._fail(httpx_mock, 502)
        _error(_git_change(config_dir, *ORG, "--deploy"))
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=204)
        with patch(
            "keboola_agent_cli.services.data_app_service.DataAppService.deploy_data_app",
            return_value={"deployment_id": "d9"},
        ) as deploy:
            data = _data(_git_change(config_dir, *ORG, "--deploy"))
        assert data["status"] == "unchanged"
        assert data["deployment"] == {"deployment_id": "d9"}
        assert data["deploy_required"] is False
        assert deploy.call_args.kwargs.get("config_version") is None


class TestDeployStep:
    def _changed(self, httpx_mock, *, managed: bool = False) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(managed=managed))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)

    def test_success_does_not_say_that_nothing_was_deployed(self, httpx_mock, config_dir) -> None:
        self._changed(httpx_mock)
        with patch(
            "keboola_agent_cli.services.data_app_service.DataAppService.deploy_data_app",
            return_value={"deployment_id": "d9"},
        ) as deploy:
            data = _data(_git_change(config_dir, *ORG, "--deploy"))
        assert "nothing was deployed" not in data["message"]
        assert "keeps the old repository" not in data["message"]
        assert deploy.call_args.kwargs["config_version"] == "7"

    def test_failure_keeps_version_warning_and_names_the_next_command(
        self, httpx_mock, config_dir
    ) -> None:
        self._changed(httpx_mock, managed=True)
        httpx_mock.add_response(method="GET", url=APP_URL, status_code=403, json={"error": "no"})
        error = _error(_git_change(config_dir, *ORG, "--deploy"))
        assert "data-app deploy --project prod --app-id 42 --config-version 7" in error["message"]
        assert error["details"]["config_version"] == "7"
        assert [w["code"] for w in error["details"]["warnings"]] == [WARNING_CODE]

    @pytest.mark.parametrize("extra", [[], ["--dry-run"]])
    def test_policy_that_denies_deploy_stops_before_the_change(
        self, httpx_mock, config_dir, extra
    ) -> None:
        from keboola_agent_cli.models import PermissionPolicy

        store = ConfigStore(config_dir=config_dir)
        config = store.load()
        config.permissions = PermissionPolicy(mode="allow", deny=["data-app.deploy"])
        store.save(config)
        result = _git_change(config_dir, *ORG, "--deploy", *extra)
        assert result.exit_code == 6, result.output
        assert httpx_mock.get_requests() == []


class TestInput:
    @pytest.mark.parametrize(
        "sources",
        [
            ["--git-username", "bot", "--git-pat-file", "{file}", "--git-pat-stdin"],
            ["--git-username", "bot", "--git-pat-env", "MY_PAT", "--git-pat-file", "{file}"],
            ["--git-ssh-key-file", "{file}", "--git-ssh-key-stdin"],
            ["--git-username", "bot", "--git-pat-stdin", "--git-ssh-key-stdin"],
        ],
    )
    def test_two_secret_sources_are_refused(
        self, httpx_mock, config_dir, tmp_path, sources
    ) -> None:
        secret_file = tmp_path / "secret"
        secret_file.write_text(SECRET)
        args = [a.replace("{file}", str(secret_file)) for a in sources]
        result = _git_change(config_dir, "--git-repo", REPO, *args, input=SECRET)
        assert result.exit_code == 2, result.output
        assert "mutually exclusive" in result.output
        assert httpx_mock.get_requests() == []

    def test_pat_stdin_is_read_hidden(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        with patch(
            "keboola_agent_cli.commands._data_app_git_change.read_password_stdin",
            return_value=SECRET,
        ) as read:
            _data(
                _git_change(
                    config_dir, "--git-repo", REPO, "--git-username", "bot", "--git-pat-stdin"
                )
            )
        read.assert_called_once()
        assert _sent(httpx_mock)[0]["auth"]["password"] == SECRET

    @pytest.mark.parametrize(
        "url",
        [
            f"https://bot:{SECRET}@github.com/acme/dash",
            f"https://{SECRET}@github.com/acme/dash",
            f"ssh://git:{SECRET}@github.com/acme/dash",
            f"git:{SECRET}@github.com:acme/dash",
        ],
    )
    @pytest.mark.parametrize("extra", [[], ["--dry-run"]])
    def test_url_with_credentials_is_refused_without_being_printed(
        self, httpx_mock, config_dir, url, extra
    ) -> None:
        result = _git_change(config_dir, "--git-repo", url, *extra, json_mode=False)
        assert result.exit_code == 2, result.output
        assert SECRET not in result.output
        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("url", ["git@github.com:acme/dash.git", "ssh://git@host/acme/dash"])
    def test_ssh_user_name_is_allowed(self, httpx_mock, config_dir, url) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        assert _data(_git_change(config_dir, "--git-repo", url, "--dry-run"))["status"] == "dry_run"


class TestErrorTexts:
    def _refuse(self, httpx_mock, status: int, body: dict) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(
            method="POST", url=CHANGE_URL, status_code=status, json=body, is_reusable=True
        )

    def test_missing_auth_names_the_flags(self, httpx_mock, config_dir) -> None:
        self._refuse(httpx_mock, 400, {"error": '"auth" is required when the repository changes.'})
        message = _error(_git_change(config_dir, "--git-repo", REPO))["message"]
        for flag in ("--git-auth", "--git-username", "--git-pat-", "--git-ssh-key-"):
            assert flag in message

    def test_403_names_both_causes(self, httpx_mock, config_dir) -> None:
        self._refuse(httpx_mock, 403, {"error": "denied"})
        message = _error(_git_change(config_dir, *ORG))["message"]
        assert "admin Storage token" in message
        assert "write to the branch" in message

    @pytest.mark.parametrize("reason", ["appBusy", "configurationChanged"])
    def test_conflicts_to_run_again_are_retryable(self, httpx_mock, config_dir, reason) -> None:
        self._refuse(httpx_mock, 409, {"error": "busy", "context": {"reason": reason}})
        with patch("keboola_agent_cli.data_science_client.time.sleep"):
            assert _error(_git_change(config_dir, *ORG))["retryable"] is True


def _stored_config(repo: str = REPO, **git) -> dict:
    block = {"repository": repo, "branch": "main", "username": "bot", "#password": "KBC::x"} | git
    return {"id": "c1", "version": 3, "configuration": {"parameters": {"dataApp": {"git": block}}}}


def _auth_set(config_dir: Path, *args: str):
    command = ["data-app", "git-auth-set", "--project", "prod", "--app-id", "42"]
    head = ["--config-dir", str(config_dir), "--json"]
    return runner.invoke(app, [*head, *command, "--git-auth", "organization", *args])


def _targets(result) -> list[int | None]:
    return [t["branch_id"] for t in json.loads(result.stdout)["targets"]]


class TestGitAuthSetBranch:
    def test_reads_the_apps_own_branch_and_reports_it(self, httpx_mock, config_dir) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id="4242"))
        httpx_mock.add_response(
            method="GET", url=f"{STORAGE}/branch/4242/{CONFIG_PATH}", json=_stored_config()
        )
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        result = _auth_set(config_dir)
        assert _data(result)["status"] == "switched"
        assert _targets(result) == [4242]

    @pytest.mark.parametrize(
        ("app_branch", "passed"), [(None, "4242"), ("4242", "0"), ("4242", "77")]
    )
    def test_refuses_another_branch(self, httpx_mock, config_dir, app_branch, passed) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id=app_branch))
        httpx_mock.add_response(
            method="GET",
            url=f"{STORAGE}/dev-branches",
            json=[{"id": 1, "isDefault": True}, {"id": 4242, "isDefault": False}],
            is_optional=True,
        )
        error = _error(_auth_set(config_dir, "--branch", passed))
        assert error["code"] == "VALIDATION_ERROR"
        assert "branch" in error["message"]
        assert _sent(httpx_mock) == []

    def test_accepts_the_default_branch_id_for_a_production_app(
        self, httpx_mock, config_dir
    ) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(
            method="GET", url=f"{STORAGE}/dev-branches", json=[{"id": 1, "isDefault": True}]
        )
        httpx_mock.add_response(method="GET", url=f"{STORAGE}/{CONFIG_PATH}", json=_stored_config())
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        result = _auth_set(config_dir, "--branch", "1")
        assert _data(result)["status"] == "switched"
        assert _targets(result) == [None]

    @pytest.mark.parametrize("private", [{}, {"private": True}])
    def test_organization_block_without_credentials_is_unchanged(
        self, httpx_mock, config_dir, private
    ) -> None:
        block = {"repository": REPO, "branch": "main", "authType": "organization"} | private
        stored = {"id": "c1", "version": 3, "configuration": {"parameters": {"dataApp": {}}}}
        stored["configuration"]["parameters"]["dataApp"]["git"] = block
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="GET", url=f"{STORAGE}/{CONFIG_PATH}", json=stored)
        data = _data(_auth_set(config_dir))
        assert data["status"] == "unchanged"
        assert "private" not in data["git"]

    def test_forbidden_names_git_auth_set(self, httpx_mock, config_dir) -> None:
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record())
        httpx_mock.add_response(method="GET", url=f"{STORAGE}/{CONFIG_PATH}", json=_stored_config())
        httpx_mock.add_response(
            method="POST", url=CHANGE_URL, status_code=403, json={"error": "denied"}
        )
        message = _error(_auth_set(config_dir))["message"]
        assert "git-auth-set" in message
        assert "git-change needs" not in message


class TestServeSecrets:
    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/data-apps/prod/42/git-repo/change", {"target": "external", "sshKey": SECRET}),
            ("/data-apps/prod/42/git-repo/change", {"password": SECRET}),
            ("/data-apps/prod", {"git_pat_plaintext": SECRET}),
        ],
    )
    def test_422_does_not_echo_the_input(self, config_dir, path, body) -> None:
        from fastapi.testclient import TestClient

        from keboola_agent_cli.server import create_app

        serve_app = create_app(config_dir=str(config_dir), auth_token="t")
        with TestClient(serve_app) as client:
            res = client.post(path, headers={"Authorization": "Bearer t"}, json=body)
        assert res.status_code == 422, res.text
        assert SECRET not in res.text


def _branches(httpx_mock) -> None:
    httpx_mock.add_response(
        method="GET",
        url=f"{STORAGE}/dev-branches",
        json=[{"id": 111, "isDefault": True}, {"id": 4242, "isDefault": False}],
        is_reusable=True,
        is_optional=True,
    )


class TestDeployOfADevBranchApp:
    """The configuration has version 8 in the app's branch and version 3 in production."""

    def _app(self, httpx_mock, change: dict | None) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(
            method="GET", url=APP_URL, json=_app_record(branch_id="4242"), is_reusable=True
        )
        for path, version in ((f"branch/4242/{CONFIG_PATH}", 8), (CONFIG_PATH, 3)):
            httpx_mock.add_response(
                method="GET",
                url=f"{STORAGE}/{path}",
                json={"version": version, "configuration": {}},
                is_optional=True,
            )
        if change is None:
            httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=204)
        else:
            httpx_mock.add_response(method="POST", url=CHANGE_URL, json=change)

    def test_unchanged_with_deploy_deploys_the_version_of_the_apps_branch(
        self, httpx_mock, config_dir
    ) -> None:
        self._app(httpx_mock, None)
        httpx_mock.add_response(method="POST", url=DEPLOY_URL, json={"id": "d9"})
        _data(_git_change(config_dir, *ORG, "--deploy"))
        assert _sent(httpx_mock, DEPLOY_URL) == [{"configVersion": "8"}]

    def test_next_step_names_the_returned_version(self, httpx_mock, config_dir) -> None:
        self._app(httpx_mock, OK_RESULT)
        next_step = _data(_git_change(config_dir, *ORG))["next_step"]
        assert next_step.endswith("--app-id 42 --config-version 7 --wait")

    @pytest.mark.parametrize(
        ("change", "option"), [(OK_RESULT, "--config-version 7"), (None, "--branch 4242")]
    )
    def test_failed_deploy_names_a_command_for_the_apps_branch(
        self, httpx_mock, config_dir, change, option
    ) -> None:
        self._app(httpx_mock, change)
        httpx_mock.add_response(
            method="POST", url=DEPLOY_URL, status_code=400, json={"error": "no"}
        )
        message = _error(_git_change(config_dir, *ORG, "--deploy"))["message"]
        assert f"kbagent data-app deploy --project prod --app-id 42 {option} --wait" in message

    def test_git_auth_set_next_step_names_the_returned_version(
        self, httpx_mock, config_dir
    ) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id="4242"))
        httpx_mock.add_response(
            method="GET", url=f"{STORAGE}/branch/4242/{CONFIG_PATH}", json=_stored_config()
        )
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        next_step = _data(_auth_set(config_dir))["next_step"]
        assert next_step.endswith("--app-id 42 --config-version 7 --wait")


class TestReportedBranch:
    def _targets(self, result) -> list[tuple[int | None, str]]:
        return [(t["branch_id"], t["branch_source"]) for t in json.loads(result.stdout)["targets"]]

    @pytest.mark.parametrize(
        ("app_branch", "expected"),
        [(None, (None, "production")), ("111", (111, "production")), ("4242", (4242, "data_app"))],
    )
    def test_git_change_reports_the_apps_branch(
        self, httpx_mock, config_dir, app_branch, expected
    ) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id=app_branch))
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        assert self._targets(_git_change(config_dir, *ORG)) == [expected]

    @pytest.mark.parametrize(
        ("app_branch", "line"),
        [("111", "production branch 111"), ("4242", "branch 4242 (from the data app)")],
    )
    def test_target_line_does_not_claim_a_flag(
        self, httpx_mock, config_dir, app_branch, line
    ) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id=app_branch))
        result = _git_change(config_dir, *ORG, "--dry-run", json_mode=False)
        assert line in result.stderr
        assert "from the command line)" not in result.stderr.split("branch", 1)[1]

    @pytest.mark.parametrize(
        ("passed", "expected"),
        [([], (4242, "data_app")), (["--branch", "4242"], (4242, "explicit"))],
    )
    def test_git_auth_set_says_explicit_only_for_a_typed_branch(
        self, httpx_mock, config_dir, passed, expected
    ) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(method="GET", url=APP_URL, json=_app_record(branch_id="4242"))
        httpx_mock.add_response(
            method="GET", url=f"{STORAGE}/branch/4242/{CONFIG_PATH}", json=_stored_config()
        )
        httpx_mock.add_response(method="POST", url=CHANGE_URL, json=OK_RESULT)
        assert self._targets(_auth_set(config_dir, *passed)) == [expected]


class TestDeployOfAProductionApp:
    """The app record names the default branch by its ID; the deploy stays on production."""

    @pytest.mark.parametrize("extra", [[], ["--yes"]])
    def test_unchanged_with_deploy_has_no_branch(self, httpx_mock, config_dir, extra) -> None:
        _branches(httpx_mock)
        httpx_mock.add_response(
            method="GET", url=APP_URL, json=_app_record(branch_id="111"), is_reusable=True
        )
        httpx_mock.add_response(
            method="GET", url=f"{STORAGE}/{CONFIG_PATH}", json={"version": 3, "configuration": {}}
        )
        httpx_mock.add_response(method="POST", url=CHANGE_URL, status_code=204)
        httpx_mock.add_response(
            method="POST", url=DEPLOY_URL, status_code=400, json={"error": "no"}
        )
        message = _error(_git_change(config_dir, *ORG, "--deploy", *extra))["message"]
        assert _sent(httpx_mock, DEPLOY_URL) == [{"configVersion": "3"}]
        assert "data-app deploy --project prod --app-id 42 --wait" in message
