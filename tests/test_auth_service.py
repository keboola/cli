"""Tests for `AuthService` -- login/status/logout business logic.

Every network call is served by `_FakeAuthClient` (a plain stand-in, not a
mock library, so PKCE/device call sequencing is asserted precisely) and every
environment/browser/sleep seam is injected, so these tests never open a
browser, sleep for real, or hit a real stack.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import pytest
from pytest_httpx import HTTPXMock

from keboola_agent_cli.auth.environment import BrowserEnvironment
from keboola_agent_cli.auth.models import (
    AgentProvisioningResponse,
    AuthProject,
    AuthUser,
    CliTokenResponse,
    DeviceAuthorization,
    IntrospectResponse,
    MfaChallengeResult,
    ProvisionedProject,
    RevokeResult,
    StackSession,
)
from keboola_agent_cli.auth.pkce import (
    LoopbackCallback,
    PkceAuthorizationError,
    PkceCallbackTimeout,
    PkceSetupError,
    PkceStateMismatch,
)
from keboola_agent_cli.auth.state_store import AuthStateStore
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import AUTH_CALLBACK_TIMEOUT
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig
from keboola_agent_cli.services import auth_service as svc_mod
from keboola_agent_cli.services.auth_service import (
    SESSION_UNSUPPORTED_FEATURES,
    AuthService,
    ProjectSelection,
)

STACK_URL = "https://connection.keboola.com"
VERIFY_URL = f"{STACK_URL}/v2/storage/tokens/verify"
ALIAS = "padak"
STATIC_TOKEN = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"


# ----------------------------------------------------------------------------
# Fakes
# ----------------------------------------------------------------------------


class _FakeAuthClient:
    """Stand-in for `AuthClient` recording every call it receives, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.closed = False
        self.authorize_url_value = "https://connection.keboola.com/admin/auth/pkce/authorize?..."
        self.exchange_response: CliTokenResponse | None = None
        self.exchange_side_effect: Exception | None = None
        self.introspect_response: IntrospectResponse | None = None
        self.introspect_side_effect: Exception | None = None
        self.refresh_response: CliTokenResponse | None = None
        self.refresh_side_effect: Exception | None = None
        self.revoke_result = RevokeResult(confirmed=True)
        self.delete_session_result = RevokeResult(confirmed=True)
        self.login_password_response: CliTokenResponse | MfaChallengeResult | None = None
        self.login_password_side_effect: Exception | None = None
        self.verify_mfa_response: CliTokenResponse | None = None
        self.verify_mfa_side_effect: Exception | None = None
        self.provision_response: AgentProvisioningResponse | None = None
        self.provision_side_effect: Exception | None = None
        # Runs while `provision_project` is 'in flight', so a test can make
        # the world change under the call (e.g. another process writing a
        # session) without reassigning a bound method.
        self.provision_during_call: Callable[[], None] | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def close(self) -> None:
        self.closed = True

    def authorize_url(self, **kwargs: Any) -> str:
        self.calls.append(("authorize_url", kwargs))
        return self.authorize_url_value

    def exchange_pkce_code(self, **kwargs: Any) -> CliTokenResponse:
        self.calls.append(("exchange_pkce_code", kwargs))
        if self.exchange_side_effect is not None:
            raise self.exchange_side_effect
        assert self.exchange_response is not None
        return self.exchange_response

    def introspect(self, access_token: str) -> IntrospectResponse:
        self.calls.append(("introspect", access_token))
        if self.introspect_side_effect is not None:
            raise self.introspect_side_effect
        assert self.introspect_response is not None
        return self.introspect_response

    def refresh(self, refresh_token: str) -> CliTokenResponse:
        self.calls.append(("refresh", refresh_token))
        if self.refresh_side_effect is not None:
            raise self.refresh_side_effect
        assert self.refresh_response is not None
        return self.refresh_response

    def login_password(self, email: str, password: str):
        self.calls.append(("login_password", (email, password)))
        if self.login_password_side_effect is not None:
            raise self.login_password_side_effect
        assert self.login_password_response is not None
        return self.login_password_response

    def verify_mfa_totp(self, mfa_token: str, code: str) -> CliTokenResponse:
        self.calls.append(("verify_mfa_totp", (mfa_token, code)))
        if self.verify_mfa_side_effect is not None:
            raise self.verify_mfa_side_effect
        assert self.verify_mfa_response is not None
        return self.verify_mfa_response

    def revoke(self, token: str, *, token_type_hint: str = "refreshToken") -> RevokeResult:
        self.calls.append(("revoke", (token, token_type_hint)))
        return self.revoke_result

    def delete_session(self, session_id: str, access_token: str) -> RevokeResult:
        self.calls.append(("delete_session", (session_id, access_token)))
        return self.delete_session_result

    def provision_project(self, **kwargs: Any) -> AgentProvisioningResponse:
        self.calls.append(("provision_project", kwargs))
        if self.provision_during_call is not None:
            self.provision_during_call()
        if self.provision_side_effect is not None:
            raise self.provision_side_effect
        assert self.provision_response is not None
        return self.provision_response


class _FakeCallbackServer:
    """Stand-in for `PkceCallbackServer`: succeeds with a fixed callback."""

    build_error: Exception | None = None
    wait_error: Exception | None = None
    wait_state_override: str | None = None

    def __init__(self, *, expected_state: str) -> None:
        build_error = type(self).build_error
        if build_error is not None:
            raise build_error
        self._expected_state = expected_state
        self.redirect_uri = "http://127.0.0.1:1/callback"

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> LoopbackCallback:
        wait_error = type(self).wait_error
        if wait_error is not None:
            raise wait_error
        state = type(self).wait_state_override or self._expected_state
        return LoopbackCallback(code="auth-code", state=state)


def _reset_fake_callback_server() -> None:
    _FakeCallbackServer.build_error = None
    _FakeCallbackServer.wait_error = None
    _FakeCallbackServer.wait_state_override = None


@pytest.fixture(autouse=True)
def _patch_pkce_server(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Replace the real loopback listener with the in-memory fake for every test."""
    _reset_fake_callback_server()
    monkeypatch.setattr(svc_mod, "PkceCallbackServer", _FakeCallbackServer)
    yield
    _reset_fake_callback_server()


@pytest.fixture
def store(tmp_config_dir: Path) -> ConfigStore:
    return ConfigStore(config_dir=tmp_config_dir)


@pytest.fixture
def state_store(tmp_config_dir: Path) -> AuthStateStore:
    return AuthStateStore(tmp_config_dir)


def _usable_env() -> BrowserEnvironment:
    return BrowserEnvironment(loopback_browser_usable=True, reason="", opener="xdg-open")


def _unusable_env(reason: str = "remote session") -> BrowserEnvironment:
    return BrowserEnvironment(loopback_browser_usable=False, reason=reason, opener="")


def _make_service(
    store: ConfigStore,
    state_store: AuthStateStore,
    client: _FakeAuthClient,
    *,
    browser_env: BrowserEnvironment | None = None,
    browser_opener: Callable[[str], bool] | None = None,
) -> AuthService:
    env = browser_env or _usable_env()
    return AuthService(
        store,
        auth_client_factory=lambda _stack_url: client,  # ty: ignore[invalid-argument-type]
        state_store=state_store,
        browser_env_detector=lambda: env,
        browser_opener=browser_opener or (lambda _url: True),
        sleep=lambda _seconds: None,
    )


def _tokens(
    *,
    session_id: str = "sess-1",
    access: str = "at-1",
    refresh: str = "rt-1",
    expires_in: int = 3600,
) -> CliTokenResponse:
    return CliTokenResponse(
        accessToken=access,
        refreshToken=refresh,
        expiresIn=expires_in,
        sessionId=session_id,
        user=AuthUser(email="user@example.com", name="Test User"),
    )


def _introspect(
    projects: list[AuthProject] | None = None, session_id: str = "sess-1"
) -> IntrospectResponse:
    return IntrospectResponse(
        active=True,
        sessionId=session_id,
        user=AuthUser(email="user@example.com", name="Test User"),
        projects=projects or [AuthProject(id=101, name="Prod Project", role="admin")],
    )


# ----------------------------------------------------------------------------
# Stack resolution
# ----------------------------------------------------------------------------


class TestResolveStackUrl:
    def test_explicit_url_is_normalized(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        assert service._resolve_stack_url("connection.keboola.com") == STACK_URL

    def test_explicit_alias_wins_over_hostname_reading(self, store, state_store) -> None:
        store.add_project(
            ALIAS, ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_name="P")
        )
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        assert service._resolve_stack_url(ALIAS) == STACK_URL

    def test_default_project_used_when_no_stack_given(self, store, state_store) -> None:
        store.add_project(
            ALIAS, ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_name="P")
        )
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        assert service._resolve_stack_url(None) == STACK_URL

    def test_no_stack_no_default_raises_config_error(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        with pytest.raises(ConfigError):
            service._resolve_stack_url(None)

    def test_garbage_stack_raises_config_error(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        with pytest.raises(ConfigError):
            service._resolve_stack_url("http://insecure.example.com")


OTHER_STACK_URL = "https://connection.north-europe.azure.keboola.com"


class TestResolveStackUrlChain:
    """Implicit stack order: KBAGENT_PROJECT > active project > sole project (CLI-32).

    Two projects on different stacks make every step observable: ``a`` is on
    STACK_URL and is the active project (first added), ``b`` is on
    OTHER_STACK_URL.
    """

    @pytest.fixture(autouse=True)
    def _no_env_project(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("KBAGENT_PROJECT", raising=False)

    def _two_stacks(self, store: ConfigStore) -> None:
        store.add_project("a", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=1))
        store.add_project(
            "b", ProjectConfig(stack_url=OTHER_STACK_URL, token=STATIC_TOKEN, project_id=2)
        )

    def test_explicit_stack_alias_wins_over_env(self, store, state_store, monkeypatch) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "b")
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url("a") == STACK_URL

    def test_explicit_stack_url_wins_and_env_is_not_read(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        # An unregistered env value would raise if it were read.
        monkeypatch.setenv("KBAGENT_PROJECT", "not-registered")
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url(OTHER_STACK_URL) == OTHER_STACK_URL

    def test_env_project_wins_over_active_project(self, store, state_store, monkeypatch) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "b")
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url(None) == OTHER_STACK_URL

    def test_env_project_id_resolves_to_its_alias(self, store, state_store, monkeypatch) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "2")
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url(None) == OTHER_STACK_URL

    def test_active_project_used_without_env(self, store, state_store) -> None:
        self._two_stacks(store)
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url(None) == STACK_URL

    def test_sole_project_used_without_active_project(self, store, state_store) -> None:
        store.add_project(
            "b", ProjectConfig(stack_url=OTHER_STACK_URL, token=STATIC_TOKEN, project_id=2)
        )
        config = store.load()
        config.default_project = ""
        store.save(config)
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service._resolve_stack_url(None) == OTHER_STACK_URL

    def test_stale_active_project_raises_instead_of_using_the_sole_project(
        self, store, state_store
    ) -> None:
        """Same refusal as resolve_pinned_alias: never fall through to another stack."""
        store.add_project(
            "b", ProjectConfig(stack_url=OTHER_STACK_URL, token=STATIC_TOKEN, project_id=2)
        )
        config = store.load()
        config.default_project = "gone"
        store.save(config)
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError) as exc_info:
            service._resolve_stack_url(None)
        assert "'gone' is not registered" in str(exc_info.value)

    def test_status_with_stale_active_project_is_config_error(self, store, state_store) -> None:
        store.add_project(
            "b", ProjectConfig(stack_url=OTHER_STACK_URL, token=STATIC_TOKEN, project_id=2)
        )
        config = store.load()
        config.default_project = "gone"
        store.save(config)
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError, match="'gone' is not registered"):
            service.status()

    def _ambiguous_id(self, store: ConfigStore) -> None:
        """Project ID 7 under two static aliases on two stacks; ``a`` stays active."""
        self._two_stacks(store)
        store.add_project("x", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=7))
        store.add_project(
            "y", ProjectConfig(stack_url=OTHER_STACK_URL, token=STATIC_TOKEN, project_id=7)
        )

    def test_status_with_ambiguous_env_id_is_config_error(
        self, store, state_store, monkeypatch
    ) -> None:
        self._ambiguous_id(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "7")
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError) as exc_info:
            service.status()
        assert "'x'" in exc_info.value.message
        assert "'y'" in exc_info.value.message

    def test_login_with_ambiguous_env_id_warns_and_uses_active_project(
        self, store, state_store, monkeypatch
    ) -> None:
        self._ambiguous_id(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "7")
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login()

        assert result.stack_url == STACK_URL
        assert any(
            "KBAGENT_PROJECT='7'" in w and "ignored when choosing the stack" in w
            for w in result.warnings
        )

    def test_several_projects_without_active_project_raise(self, store, state_store) -> None:
        self._two_stacks(store)
        store.add_project("c", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=3))
        store.remove_project("a")  # clears the active project; b and c are left
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError) as exc_info:
            service._resolve_stack_url(None)
        message = exc_info.value.message
        assert "--stack" in message
        assert "KBAGENT_PROJECT" in message
        assert "project use" in message

    def test_unregistered_env_raises_without_warning_sink(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "ghost")
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError, match="KBAGENT_PROJECT='ghost'"):
            service._resolve_stack_url(None)

    def test_unregistered_env_is_skipped_with_warning_sink(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "ghost")
        service = _make_service(store, state_store, _FakeAuthClient())
        warnings: list[str] = []
        assert service._resolve_stack_url(None, warnings) == STACK_URL
        assert len(warnings) == 1
        assert "KBAGENT_PROJECT='ghost'" in warnings[0]

    def test_status_uses_env_stack(self, store, state_store, monkeypatch) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "b")
        service = _make_service(store, state_store, _FakeAuthClient())
        assert service.status().stack_url == OTHER_STACK_URL

    def test_logout_with_unregistered_env_is_config_error(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        monkeypatch.setenv("KBAGENT_PROJECT", "ghost")
        service = _make_service(store, state_store, _FakeAuthClient())
        with pytest.raises(ConfigError):
            service.logout()
        # Nothing was revoked or cleared.
        assert state_store.get_session(STACK_URL) is not None

    def test_login_with_unregistered_env_warns_and_uses_active_project(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        monkeypatch.setenv("KBAGENT_PROJECT", "ghost")
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login()

        assert result.stack_url == STACK_URL
        assert any("KBAGENT_PROJECT='ghost'" in w for w in result.warnings)

    def test_register_projects_with_unregistered_env_warns(
        self, store, state_store, monkeypatch
    ) -> None:
        self._two_stacks(store)
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        monkeypatch.setenv("KBAGENT_PROJECT", "ghost")
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.register_projects(select_all=True)

        assert result.stack_url == STACK_URL
        assert any("KBAGENT_PROJECT='ghost'" in w for w in result.warnings)


class TestActiveProjectReporting:
    """`active_project_set` / `active_project_cleared` on auth results (CLI-32)."""

    def test_first_registration_sets_active_project(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.register_projects(stack=STACK_URL, select_all=True)

        assert result.active_project_set == "prod-project"
        assert store.load().default_project == "prod-project"

    def test_registration_keeps_existing_active_project(self, store, state_store) -> None:
        store.add_project("a", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=1))
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.register_projects(stack=STACK_URL, select_all=True)

        assert result.active_project_set is None
        assert store.load().default_project == "a"

    def test_login_register_projects_reports_active_project_set(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL, register_projects=True)

        assert result.active_project_set == "prod-project"

    def test_logout_remove_projects_clears_active_project(self, store, state_store) -> None:
        store.add_project(
            "sess-alias",
            ProjectConfig(stack_url=STACK_URL, token="kbc-session://101", project_id=101),
        )
        store.add_project(
            "static", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=2)
        )
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.revoke_result = RevokeResult(confirmed=True)
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL, remove_projects=True)

        assert result.removed_projects == ["sess-alias"]
        assert result.active_project_cleared == "sess-alias"
        # Cleared, not moved to the remaining project.
        assert store.load().default_project == ""


# ----------------------------------------------------------------------------
# login -- PKCE / device selection
# ----------------------------------------------------------------------------


class TestLoginMethodSelection:
    def test_pkce_happy_path(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL)

        assert result.method == "pkce"
        assert result.fallback_reason == ""
        assert result.session_id == "sess-1"
        assert result.user_email == "user@example.com"
        assert [name for name, _ in client.calls] == [
            "authorize_url",
            "exchange_pkce_code",
            "introspect",
        ]
        session = state_store.get_session(STACK_URL)
        assert session is not None
        assert session.access_token == "at-1"
        assert session.refresh_token == "rt-1"

    def test_no_token_field_anywhere_in_result(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.exchange_response = _tokens(access="super-secret-at", refresh="super-secret-rt")
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)
        result = service.login(stack=STACK_URL)
        import dataclasses

        rendered = repr(dataclasses.asdict(result))
        assert "super-secret-at" not in rendered
        assert "super-secret-rt" not in rendered

    def test_environment_forces_device_flow(self, store, state_store, monkeypatch) -> None:
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(
            store, state_store, client, browser_env=_unusable_env("Detected SSH session.")
        )

        outcome_tokens = _tokens(session_id="sess-device")
        prompted: list[DeviceAuthorization] = []

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            authorization = DeviceAuthorization(
                deviceCode="dc",
                userCode="ABCD-EFGH",
                verificationUri="https://connection.keboola.com/device",
                expiresIn=600,
            )
            on_prompt(authorization)
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            return DeviceFlowOutcome(tokens=outcome_tokens, polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)

        result = service.login(stack=STACK_URL, on_device_prompt=prompted.append)

        assert result.method == "device"
        assert result.fallback_reason == "Detected SSH session."
        assert len(prompted) == 1
        # PKCE was never attempted: authorize_url/exchange were never called.
        assert [name for name, _ in client.calls] == ["introspect"]

    def test_device_code_flag_skips_environment_check(
        self, store, state_store, monkeypatch
    ) -> None:
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        env_calls: list[None] = []

        def _tracking_env() -> BrowserEnvironment:
            env_calls.append(None)
            return _usable_env()

        service = AuthService(
            store,
            auth_client_factory=lambda _s: client,  # ty: ignore[invalid-argument-type]
            state_store=state_store,
            browser_env_detector=_tracking_env,
            browser_opener=lambda _url: True,
            sleep=lambda _s: None,
        )

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            return DeviceFlowOutcome(tokens=_tokens(), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)

        result = service.login(stack=STACK_URL, device_code=True)

        assert result.method == "device"
        assert env_calls == []  # --device-code bypasses environment detection entirely

    def test_no_open_forces_device_flow_without_opening(
        self, store, state_store, monkeypatch
    ) -> None:
        """--no-open: device flow, no browser (also not the verification link), the reason told."""
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        opened: list[str] = []
        notices: list[str] = []

        def _record_open(url: str) -> bool:
            opened.append(url)
            return True

        service = _make_service(store, state_store, client, browser_opener=_record_open)

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            on_prompt(
                DeviceAuthorization(
                    deviceCode="dc",
                    userCode="ABCD-EFGH",
                    verificationUri="https://connection.keboola.com/device",
                    verificationUriComplete="https://connection.keboola.com/device?code=X",
                    expiresIn=600,
                )
            )
            return DeviceFlowOutcome(tokens=_tokens(), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)
        result = service.login(stack=STACK_URL, on_notice=notices.append, no_open=True)

        assert result.method == "device"
        assert result.fallback_reason == "--no-open is set."
        assert opened == []
        assert notices == ["Using device login: --no-open is set."]
        assert [name for name, _ in client.calls] == ["introspect"]


class TestLoginPkceFallback:
    def test_setup_error_falls_back_to_device(self, store, state_store, monkeypatch) -> None:
        _FakeCallbackServer.build_error = PkceSetupError("could not bind loopback listener")
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            return DeviceFlowOutcome(tokens=_tokens(session_id="sess-fallback"), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)

        result = service.login(stack=STACK_URL)

        assert result.method == "device"
        assert "could not bind loopback listener" in result.fallback_reason
        assert client.calls[0][0] == "introspect"  # PKCE never reached authorize_url

    def test_callback_timeout_falls_back_to_device(self, store, state_store, monkeypatch) -> None:
        _FakeCallbackServer.wait_error = PkceCallbackTimeout("timed out")
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            return DeviceFlowOutcome(tokens=_tokens(), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)

        result = service.login(stack=STACK_URL)

        assert result.method == "device"
        assert "timed out" in result.fallback_reason
        assert "exchange_pkce_code" not in [c[0] for c in client.calls]

    def test_state_mismatch_is_terminal_no_fallback(self, store, state_store, monkeypatch) -> None:
        _FakeCallbackServer.wait_error = PkceStateMismatch("state did not match")
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        def _unexpected_device_flow(*args, **kwargs):
            raise AssertionError("device flow must never run after a state mismatch")

        monkeypatch.setattr(svc_mod, "run_device_flow", _unexpected_device_flow)

        with pytest.raises(KeboolaApiError) as exc_info:
            service.login(stack=STACK_URL)
        assert exc_info.value.error_code == ErrorCode.AUTH_STATE_MISMATCH
        assert "exchange_pkce_code" not in [c[0] for c in client.calls]

    def test_authorization_error_is_terminal_no_fallback(
        self, store, state_store, monkeypatch
    ) -> None:
        _FakeCallbackServer.wait_error = PkceAuthorizationError("access_denied", "user cancelled")
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        def _unexpected_device_flow(*args, **kwargs):
            raise AssertionError("device flow must never run after an authorization error")

        monkeypatch.setattr(svc_mod, "run_device_flow", _unexpected_device_flow)

        with pytest.raises(KeboolaApiError) as exc_info:
            service.login(stack=STACK_URL)
        assert exc_info.value.error_code == ErrorCode.AUTH_FLOW_DENIED

    def test_exchange_failure_after_callback_is_terminal_no_fallback(
        self, store, state_store, monkeypatch
    ) -> None:
        client = _FakeAuthClient()
        client.exchange_side_effect = KeboolaApiError(
            "boom", error_code=ErrorCode.API_ERROR, status_code=500
        )
        service = _make_service(store, state_store, client)

        def _unexpected_device_flow(*args, **kwargs):
            raise AssertionError(
                "device flow must never run after a post-callback exchange failure"
            )

        monkeypatch.setattr(svc_mod, "run_device_flow", _unexpected_device_flow)

        with pytest.raises(KeboolaApiError) as exc_info:
            service.login(stack=STACK_URL)
        assert exc_info.value.error_code == ErrorCode.API_ERROR


# ----------------------------------------------------------------------------
# login -- the wait for the browser callback is announced (issue #780)
# ----------------------------------------------------------------------------


class TestLoginPkceWaitNotice:
    """The authorize URL is never printed, so the wait itself has to be reported.

    The platform can lose the return step after a fresh sign-in (issue #780):
    the browser then shows the project list, and the terminal must not look hung.
    """

    @staticmethod
    def _install_recording_server(
        monkeypatch: pytest.MonkeyPatch, notices: list[str]
    ) -> list[list[str]]:
        """Replace the fake listener with one that records what was reported before `wait()`."""
        seen_at_wait: list[list[str]] = []

        class _RecordingServer(_FakeCallbackServer):
            def wait(self, timeout: float | None = None) -> LoopbackCallback:
                seen_at_wait.append(list(notices))
                return super().wait(timeout)

        monkeypatch.setattr(svc_mod, "PkceCallbackServer", _RecordingServer)
        return seen_at_wait

    def test_wait_is_announced_before_it_starts(self, store, state_store, monkeypatch) -> None:
        notices: list[str] = []
        seen_at_wait = self._install_recording_server(monkeypatch, notices)
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        service.login(stack=STACK_URL, on_notice=notices.append)

        assert len(seen_at_wait) == 1
        assert len(seen_at_wait[0]) == 1
        announcement = seen_at_wait[0][0]
        assert f"{AUTH_CALLBACK_TIMEOUT:.0f} s" in announcement
        assert '"Login complete"' in announcement
        assert f"`kbagent auth login --stack {STACK_URL} --device-code`" in announcement
        assert notices == seen_at_wait[0]

    def test_wait_notice_keeps_register_projects(self, store, state_store, monkeypatch) -> None:
        notices: list[str] = []
        self._install_recording_server(monkeypatch, notices)
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        service.login(stack=STACK_URL, register_projects=True, on_notice=notices.append)

        expected = f"`kbagent auth login --stack {STACK_URL} --device-code --register-projects`"
        assert expected in notices[0]

    def test_timeout_reports_the_wait_and_then_the_fallback(
        self, store, state_store, monkeypatch
    ) -> None:
        _FakeCallbackServer.wait_error = PkceCallbackTimeout("timed out")
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            return DeviceFlowOutcome(tokens=_tokens(), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)
        notices: list[str] = []

        service.login(stack=STACK_URL, on_notice=notices.append)

        assert len(notices) == 2
        assert notices[0].startswith("Waiting up to ")
        assert notices[1] == "Falling back to device login: timed out"


# ----------------------------------------------------------------------------
# login -- the device flow's best-effort browser open (review F4)
# ----------------------------------------------------------------------------


class TestDeviceVerificationLinkOpen:
    """`verificationUriComplete` is server-supplied; only https may be opened."""

    @staticmethod
    def _login_with_complete_uri(
        store, state_store, monkeypatch, *, complete_uri: str
    ) -> tuple[list[str], list[str]]:
        client = _FakeAuthClient()
        client.introspect_response = _introspect()
        opened: list[str] = []
        notices: list[str] = []

        def _record_open(url: str) -> bool:
            opened.append(url)
            return True

        service = _make_service(store, state_store, client, browser_opener=_record_open)

        def _fake_run_device_flow(_client, *, on_prompt, sleep):
            from keboola_agent_cli.auth.device import DeviceFlowOutcome

            on_prompt(
                DeviceAuthorization(
                    deviceCode="dc",
                    userCode="ABCD-EFGH",
                    verificationUri="https://connection.keboola.com/device",
                    verificationUriComplete=complete_uri,
                    expiresIn=600,
                )
            )
            return DeviceFlowOutcome(tokens=_tokens(), polls=1)

        monkeypatch.setattr(svc_mod, "run_device_flow", _fake_run_device_flow)
        service.login(stack=STACK_URL, device_code=True, on_notice=notices.append)
        return opened, notices

    def test_https_link_is_opened(self, store, state_store, monkeypatch) -> None:
        target = "https://connection.keboola.com/device?code=ABCD-EFGH"
        opened, notices = self._login_with_complete_uri(
            store, state_store, monkeypatch, complete_uri=target
        )

        assert opened == [target]
        assert notices == []

    @pytest.mark.parametrize(
        "hostile_uri",
        [
            "file:///etc/passwd",
            "http://connection.keboola.com/device",
            "keboola-evil://run",
            "--remote-debugging-port=9222",
            "javascript:alert(1)",
        ],
    )
    def test_non_https_link_is_reported_and_never_opened(
        self, store, state_store, monkeypatch, hostile_uri: str
    ) -> None:
        opened, notices = self._login_with_complete_uri(
            store, state_store, monkeypatch, complete_uri=hostile_uri
        )

        assert opened == []
        assert any("non-https" in message for message in notices)

    def test_absent_complete_uri_opens_nothing_and_says_nothing(
        self, store, state_store, monkeypatch
    ) -> None:
        """An omitted optional field is normal, not a hostile stack."""
        opened, notices = self._login_with_complete_uri(
            store, state_store, monkeypatch, complete_uri=""
        )

        assert opened == []
        assert notices == []


# ----------------------------------------------------------------------------
# login -- session replacement (review B-1)
# ----------------------------------------------------------------------------


class TestLoginSessionReplacement:
    def test_replaces_and_revokes_previous_session(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="old-sess", refresh_token="old-rt"))
        client = _FakeAuthClient()
        client.exchange_response = _tokens(session_id="new-sess")
        client.introspect_response = _introspect(session_id="new-sess")
        client.revoke_result = RevokeResult(confirmed=True)
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL)

        assert result.replaced_session_id == "old-sess"
        assert result.orphaned_session_id == ""
        assert result.warnings == []
        revoke_calls = [c for c in client.calls if c[0] == "revoke"]
        assert revoke_calls == [("revoke", ("old-rt", "refreshToken"))]
        session = state_store.get_session(STACK_URL)
        assert session.session_id == "new-sess"
        assert session.orphaned_session_ids == []

    def test_unconfirmed_revoke_is_recorded_as_orphan_and_warned(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="old-sess", refresh_token="old-rt"))
        client = _FakeAuthClient()
        client.exchange_response = _tokens(session_id="new-sess")
        client.introspect_response = _introspect(session_id="new-sess")
        client.revoke_result = RevokeResult(confirmed=False, message="network blip")
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL)

        assert result.orphaned_session_id == "old-sess"
        assert len(result.warnings) == 1
        session = state_store.get_session(STACK_URL)
        # The NEW session must survive even though the old one's revoke failed.
        assert session.session_id == "new-sess"
        assert session.orphaned_session_ids == ["old-sess"]

    def test_orphans_recorded_by_an_earlier_login_survive_the_next_login(
        self, store, state_store
    ) -> None:
        """An orphan is the only record a live session exists -- a login must not drop it.

        Starts from a session that ALREADY carries an orphan, so the assertion
        distinguishes "the list was preserved" from "the list happened to be
        empty all along".
        """
        state_store.put_session(
            _existing_session(
                session_id="old-sess", refresh_token="old-rt", orphaned_session_ids=["orphan-a"]
            )
        )
        client = _FakeAuthClient()
        client.exchange_response = _tokens(session_id="new-sess")
        client.introspect_response = _introspect(session_id="new-sess")
        client.revoke_result = RevokeResult(confirmed=True)
        service = _make_service(store, state_store, client)

        service.login(stack=STACK_URL)

        session = state_store.get_session(STACK_URL)
        assert session.session_id == "new-sess"
        assert session.orphaned_session_ids == ["orphan-a"]

    def test_third_login_accumulates_orphans_instead_of_forgetting_the_first(
        self, store, state_store
    ) -> None:
        """Two consecutive unconfirmed revokes must leave BOTH sessions revocable.

        The failure this pins down: `put_session` replaces the whole per-stack
        row, so a login that rebuilt `orphaned_session_ids` from scratch left
        the first orphan live on the server with nothing left to name it.
        """
        state_store.put_session(_existing_session(session_id="sess-a", refresh_token="rt-a"))
        client = _FakeAuthClient()
        client.revoke_result = RevokeResult(confirmed=False, message="network blip")

        client.exchange_response = _tokens(session_id="sess-b")
        client.introspect_response = _introspect(session_id="sess-b")
        _make_service(store, state_store, client).login(stack=STACK_URL)

        client.exchange_response = _tokens(session_id="sess-c")
        client.introspect_response = _introspect(session_id="sess-c")
        _make_service(store, state_store, client).login(stack=STACK_URL)

        session = state_store.get_session(STACK_URL)
        assert session.session_id == "sess-c"
        assert session.orphaned_session_ids == ["sess-a", "sess-b"]

    def test_new_pair_persisted_before_revoke_is_attempted(self, store, state_store) -> None:
        """Durability ordering: put_session happens before the revoke call."""
        state_store.put_session(_existing_session(session_id="old-sess", refresh_token="old-rt"))
        client = _FakeAuthClient()
        client.exchange_response = _tokens(session_id="new-sess")
        client.introspect_response = _introspect(session_id="new-sess")

        seen_session_at_revoke_time: list[str] = []
        original_revoke = client.revoke

        def _tracking_revoke(token, *, token_type_hint="refreshToken"):
            stored = state_store.get_session(STACK_URL)
            seen_session_at_revoke_time.append(stored.session_id if stored else "")
            return original_revoke(token, token_type_hint=token_type_hint)

        client.revoke = _tracking_revoke  # ty: ignore[invalid-assignment]
        service = _make_service(store, state_store, client)

        service.login(stack=STACK_URL)

        assert seen_session_at_revoke_time == ["new-sess"]


class TestLoginRefreshExpiry:
    """Login must record a server-sent refresh expiry, not hardcode "unknown".

    Before `CliTokenResponse.refresh_expiry` existed, rotation honoured
    `refreshExpiresIn` while login wrote None, so a backend that started sending
    it would have been ignored until the first refresh -- and `auth status`
    would have reported no refresh expiry for a session that had one.
    """

    def test_absent_field_leaves_the_expiry_unknown(self, store, state_store) -> None:
        """Today's real wire shape: nothing is guessed, so the server stays the authority."""
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL)

        assert result.refresh_expires_at == ""
        session = state_store.get_session(STACK_URL)
        assert session.refresh_expires_at is None

    def test_server_sent_seconds_are_persisted_and_reported(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.exchange_response = CliTokenResponse.model_validate(
            {
                "accessToken": "at-1",
                "refreshToken": "rt-1",
                "expiresIn": 3600,
                "sessionId": "sess-1",
                "refreshExpiresIn": 30 * 24 * 3600,
            }
        )
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        before = datetime.now(UTC)
        result = service.login(stack=STACK_URL)

        session = state_store.get_session(STACK_URL)
        assert session.refresh_expires_at is not None
        assert session.refresh_expires_at >= before + timedelta(days=30)
        assert session.refresh_expires_at <= datetime.now(UTC) + timedelta(days=30)
        # Whatever was persisted is exactly what `auth status`/`--json` reports.
        assert result.refresh_expires_at == session.refresh_expires_at.isoformat()


def _existing_session(
    *, session_id: str, refresh_token: str, orphaned_session_ids: Sequence[str] = ()
):
    from datetime import UTC, datetime, timedelta

    from keboola_agent_cli.auth.models import StackSession

    now = datetime.now(UTC)
    return StackSession(
        stack_url=STACK_URL,
        session_id=session_id,
        user_email="old@example.com",
        user_name="Old User",
        access_token="old-at",
        refresh_token=refresh_token,
        access_expires_at=now + timedelta(hours=1),
        refresh_expires_at=now + timedelta(days=30),
        created_at=now,
        orphaned_session_ids=list(orphaned_session_ids),
    )


# ----------------------------------------------------------------------------
# login -- --register-projects
# ----------------------------------------------------------------------------


class TestRegisterProjects:
    def test_registers_new_alias(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect(
            projects=[AuthProject(id=555, name="My Cool Project", role="admin")]
        )
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL, register_projects=True)

        assert len(result.registered_projects) == 1
        reg = result.registered_projects[0]
        assert reg.status == "registered"
        assert reg.alias == "my-cool-project"
        project = store.get_project("my-cool-project")
        assert project is not None
        assert project.token == "kbc-session://555"
        assert project.project_id == 555

    def test_existing_alias_same_project_reports_exists_and_does_not_write(
        self, store, state_store
    ) -> None:
        store.add_project(
            "my-cool-project",
            ProjectConfig(
                stack_url=STACK_URL,
                token="kbc-session://555",
                project_name="My Cool Project",
                project_id=555,
            ),
        )
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect(
            projects=[AuthProject(id=555, name="My Cool Project", role="admin")]
        )
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL, register_projects=True)

        assert result.registered_projects[0].status == "exists"
        assert result.warnings == []

    def test_existing_alias_collision_suffixes_instead_of_skipping(
        self, store, state_store
    ) -> None:
        """Deliberate behaviour change: a name collision with an existing
        static-token project used to skip-with-warning; it now gets a
        `-{id}` suffixed alias instead, and the static project is left
        completely untouched (never overwritten)."""
        store.add_project(
            "my-cool-project",
            ProjectConfig(
                stack_url=STACK_URL, token=STATIC_TOKEN, project_name="Unrelated", project_id=1
            ),
        )
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect(
            projects=[AuthProject(id=555, name="My Cool Project", role="admin")]
        )
        service = _make_service(store, state_store, client)

        result = service.login(stack=STACK_URL, register_projects=True)

        assert result.registered_projects[0].status == "registered"
        assert result.registered_projects[0].alias == "my-cool-project-555"
        assert result.warnings == []
        # The static-token project must be left completely untouched.
        untouched = store.get_project("my-cool-project")
        assert untouched.token == STATIC_TOKEN
        new_project = store.get_project("my-cool-project-555")
        assert new_project is not None
        assert new_project.token == "kbc-session://555"


# ----------------------------------------------------------------------------
# status
# ----------------------------------------------------------------------------


class TestStatus:
    def test_missing_session(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        result = service.status(stack=STACK_URL)
        assert result.status == "missing"

    def test_live_session_not_rotated(self, store, state_store, httpx_mock: HTTPXMock) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = _introspect(session_id="sess-1")
        service = _make_service(store, state_store, client)
        httpx_mock.add_response(url=VERIFY_URL, json={"owner": {"id": 101}})

        result = service.status(stack=STACK_URL)

        assert result.status == "live"
        assert result.session_id == "sess-1"
        assert [c[0] for c in client.calls] == ["introspect"]  # no refresh call

    def test_status_verifies_rls_for_each_accessible_project(
        self, store, state_store, httpx_mock: HTTPXMock
    ) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = _introspect(
            [
                AuthProject(id=103, name="Unavailable", role="admin"),
                AuthProject(id=101, name="Governed", role="admin"),
                AuthProject(id=102, name="Ordinary", role="readOnly"),
            ]
        )
        httpx_mock.add_response(
            url=VERIFY_URL,
            status_code=401,
            match_headers={"X-KBC-ProjectId": "103"},
        )
        httpx_mock.add_response(
            url=VERIFY_URL,
            json={"owner": {"id": 101, "features": ["row-level-security"]}},
            match_headers={"X-KBC-ProjectId": "101"},
        )
        httpx_mock.add_response(
            url=VERIFY_URL,
            json={"owner": {"id": 102, "features": []}},
            match_headers={"X-KBC-ProjectId": "102"},
        )

        result = _make_service(store, state_store, client).status(stack=STACK_URL)

        assert result.status == "live"
        assert result.accessible_projects == [
            {"id": 103, "name": "Unavailable", "role": "admin", "row_level_security": None},
            {"id": 101, "name": "Governed", "role": "admin", "row_level_security": True},
            {"id": 102, "name": "Ordinary", "role": "readOnly", "row_level_security": False},
        ]
        assert [c[0] for c in client.calls] == ["introspect"]
        for request in httpx_mock.get_requests():
            assert request.method == "GET"
            assert request.headers["Authorization"] == f"Bearer {client.calls[0][1]}"
            assert "X-StorageApi-Token" not in request.headers

    def test_status_without_accessible_projects_does_not_verify(
        self, store, state_store, httpx_mock: HTTPXMock
    ) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = IntrospectResponse(sessionId="sess-1", projects=[])

        result = _make_service(store, state_store, client).status(stack=STACK_URL)

        assert result.status == "live"
        assert result.accessible_projects == []
        assert httpx_mock.get_requests() == []

    def test_stale_access_token_triggers_refresh_and_reports_refreshed(
        self, store, state_store, httpx_mock: HTTPXMock
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from keboola_agent_cli.auth.models import StackSession

        now = datetime.now(UTC)
        stale = StackSession(
            stack_url=STACK_URL,
            session_id="sess-1",
            access_token="stale-at",
            refresh_token="rt-1",
            access_expires_at=now - timedelta(minutes=5),
            refresh_expires_at=now + timedelta(days=10),
            created_at=now - timedelta(hours=2),
        )
        state_store.put_session(stale)
        client = _FakeAuthClient()
        client.refresh_response = _tokens(access="fresh-at", refresh="fresh-rt")
        client.introspect_response = _introspect(session_id="sess-1")
        service = _make_service(store, state_store, client)
        httpx_mock.add_response(
            url=VERIFY_URL,
            json={"owner": {"id": 101}},
            match_headers={"Authorization": "Bearer fresh-at", "X-KBC-ProjectId": "101"},
        )

        result = service.status(stack=STACK_URL)

        assert result.status == "refreshed"
        session = state_store.get_session(STACK_URL)
        assert session.access_token == "fresh-at"

    def test_expired_refresh_token_reports_expired(self, store, state_store) -> None:
        from datetime import UTC, datetime, timedelta

        from keboola_agent_cli.auth.models import StackSession

        now = datetime.now(UTC)
        dead = StackSession(
            stack_url=STACK_URL,
            session_id="sess-1",
            access_token="stale-at",
            refresh_token="rt-1",
            access_expires_at=now - timedelta(days=1),
            refresh_expires_at=now - timedelta(minutes=1),
            created_at=now - timedelta(days=40),
        )
        state_store.put_session(dead)
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        result = service.status(stack=STACK_URL)

        assert result.status == "expired"
        assert state_store.get_session(STACK_URL) is None

    def test_server_rejected_refresh_reports_expired_and_purges(self, store, state_store) -> None:
        """A live-looking session whose refresh the SERVER rejects must self-heal.

        Regression test for the real production failure: the refresh token
        had not reached any locally known expiry (`refresh_expires_at` is
        None, as it is for every session today since the token response
        carries no refresh-expiry field), so the local pre-check in
        `_refresh_locked` step 6 could not catch it -- only the server's
        answer could. When that answer was misclassified as `INVALID_TOKEN`
        rather than `SESSION_EXPIRED`, `status()` re-raised instead of
        reporting, and the dead session was never purged, so every
        subsequent command failed the same opaque way indefinitely.
        """
        from datetime import UTC, datetime, timedelta

        from keboola_agent_cli.auth.models import StackSession

        now = datetime.now(UTC)
        state_store.put_session(
            StackSession(
                stack_url=STACK_URL,
                session_id="sess-1",
                access_token="stale-at",
                refresh_token="rt-revoked",
                access_expires_at=now - timedelta(minutes=30),
                refresh_expires_at=None,
                created_at=now - timedelta(hours=12),
            )
        )
        client = _FakeAuthClient()
        client.refresh_side_effect = KeboolaApiError(
            "Your Keboola login expired or was revoked. Run `kbagent auth login` to sign in again.",
            status_code=401,
            error_code=ErrorCode.SESSION_EXPIRED,
            retryable=False,
        )
        service = _make_service(store, state_store, client)

        result = service.status(stack=STACK_URL)

        assert result.status == "expired"
        assert "kbagent auth login" in result.detail
        assert state_store.get_session(STACK_URL) is None

    def test_network_failure_reports_degraded_not_expired(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_side_effect = KeboolaApiError(
            "cannot connect", error_code=ErrorCode.CONNECTION_ERROR, retryable=True
        )
        service = _make_service(store, state_store, client)

        result = service.status(stack=STACK_URL)

        assert result.status == "degraded"
        assert result.session_id == "sess-1"
        # On-disk data still gets surfaced even though the live check failed.
        assert result.access_expires_at != ""


# ----------------------------------------------------------------------------
# logout
# ----------------------------------------------------------------------------


class TestLogout:
    def test_no_session_raises_session_not_found(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        with pytest.raises(KeboolaApiError) as exc_info:
            service.logout(stack=STACK_URL)
        assert exc_info.value.error_code == ErrorCode.SESSION_NOT_FOUND

    def test_confirmed_revoke_clears_local_session(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.revoke_result = RevokeResult(confirmed=True)
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL)

        assert result.remote_revoked is True
        assert state_store.get_session(STACK_URL) is None
        assert ("revoke", ("rt-1", "refreshToken")) in client.calls

    def test_unconfirmed_revoke_reported_distinctly_but_still_clears_local(
        self, store, state_store
    ) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.revoke_result = RevokeResult(confirmed=False, message="timed out")
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL)

        assert result.remote_revoked is False
        assert "may still be active" in result.detail
        # Local cleanup still proceeds even though the remote outcome is uncertain.
        assert state_store.get_session(STACK_URL) is None

    def test_retries_recorded_orphans_via_delete_session(self, store, state_store) -> None:
        session = _existing_session(session_id="sess-1", refresh_token="rt-1")
        session = session.model_copy(update={"orphaned_session_ids": ["orphan-a", "orphan-b"]})
        state_store.put_session(session)
        client = _FakeAuthClient()

        def _delete_session(session_id, access_token):
            client.calls.append(("delete_session", (session_id, access_token)))
            if session_id == "orphan-a":
                return RevokeResult(confirmed=True)
            return RevokeResult(confirmed=False, message="unknown session")

        client.delete_session = _delete_session  # ty: ignore[invalid-assignment]
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL)

        assert result.orphans_revoked == ["orphan-a"]
        assert result.orphans_remaining == ["orphan-b"]
        # Orphan retry uses the session-id primitive with a bearer access
        # token -- never the public token-revoke body contract.
        delete_calls = [c for c in client.calls if c[0] == "delete_session"]
        assert {c[1][0] for c in delete_calls} == {"orphan-a", "orphan-b"}
        assert all(c[1][1] == "old-at" for c in delete_calls)
        # Orphan cleanup must run BEFORE the current session's own refresh
        # token is revoked (delete_session needs the still-live access token).
        revoke_index = [c[0] for c in client.calls].index("revoke")
        delete_indices = [i for i, c in enumerate(client.calls) if c[0] == "delete_session"]
        assert all(i < revoke_index for i in delete_indices)

    def test_orphan_retry_skipped_when_current_session_cannot_produce_a_live_token(
        self, store, state_store
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from keboola_agent_cli.auth.models import StackSession

        now = datetime.now(UTC)
        dead = StackSession(
            stack_url=STACK_URL,
            session_id="sess-1",
            access_token="stale-at",
            refresh_token="rt-1",
            access_expires_at=now - timedelta(days=1),
            refresh_expires_at=now - timedelta(minutes=1),  # refresh token itself expired
            created_at=now - timedelta(days=40),
            orphaned_session_ids=["orphan-a"],
        )
        state_store.put_session(dead)
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL)

        # No live access token could be obtained -> orphan retry skipped, but
        # local cleanup (and the current session's own revoke attempt) still
        # completes.
        assert result.orphans_revoked == []
        assert result.orphans_remaining == ["orphan-a"]
        assert "orphaned session" in result.detail
        assert not any(c[0] == "delete_session" for c in client.calls)
        assert any(c[0] == "revoke" for c in client.calls)
        assert state_store.get_session(STACK_URL) is None

    def test_remove_projects_deletes_only_matching_session_aliases(
        self, store, state_store
    ) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        store.add_project(
            "session-alias",
            ProjectConfig(
                stack_url=STACK_URL, token="kbc-session://555", project_name="P", project_id=555
            ),
        )
        store.add_project(
            "static-alias", ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_name="S")
        )
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        result = service.logout(stack=STACK_URL, remove_projects=True)

        assert result.removed_projects == ["session-alias"]
        assert store.get_project("session-alias") is None
        assert store.get_project("static-alias") is not None

    def test_resets_provider_registry(self, store, state_store, monkeypatch) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)
        calls: list[None] = []
        monkeypatch.setattr(svc_mod, "reset_provider_registry", lambda: calls.append(None))

        service.logout(stack=STACK_URL)

        assert calls == [None]


# ----------------------------------------------------------------------------
# register_projects -- selection modes
# ----------------------------------------------------------------------------


class TestRegisterProjectsSelectionModes:
    """The three selectors of `AuthService.register_projects`.

    Which selector applies (and whether the accessible set has to be fetched)
    is a service decision, so it is pinned here rather than through the command
    layer. `test_auth_register_projects.py` covers the `selections` mode's
    exists/skip/overwrite rules in depth; these tests cover mode dispatch.
    """

    def _service(self, store, state_store, projects):
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        client = _FakeAuthClient()
        client.introspect_response = _introspect(projects=projects)
        return _make_service(store, state_store, client), client

    def _two_projects(self) -> list[AuthProject]:
        return [
            AuthProject(id=101, name="Prod Project", role="admin"),
            AuthProject(id=202, name="Dev Project", role="guest"),
        ]

    def test_select_all_registers_every_accessible_project(self, store, state_store) -> None:
        service, client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(stack=STACK_URL, select_all=True)

        assert [r.project_id for r in result.registered_projects] == [101, 202]
        assert [r.alias for r in result.registered_projects] == ["prod-project", "dev-project"]
        assert all(r.status == "registered" for r in result.registered_projects)
        # One introspect for the whole call, regardless of the selector.
        assert [name for name, _ in client.calls] == ["introspect"]

    def test_project_ids_registers_only_those_ids(self, store, state_store) -> None:
        service, client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(stack=STACK_URL, project_ids=[202])

        assert [r.project_id for r in result.registered_projects] == [202]
        assert store.get_project("prod-project") is None
        assert store.get_project("dev-project") is not None
        # `--project-id` must not cost a second introspection round trip.
        assert [name for name, _ in client.calls] == ["introspect"]

    def test_unknown_project_id_raises_config_error_and_writes_nothing(
        self, store, state_store
    ) -> None:
        service, _client = self._service(store, state_store, self._two_projects())

        with pytest.raises(ConfigError, match="9999"):
            service.register_projects(stack=STACK_URL, project_ids=[101, 9999])

        # Validated up front against the full candidate set, so the valid id in
        # the same batch must not have been partially applied.
        assert store.get_project("prod-project") is None

    def test_explicit_selections_are_used_verbatim(self, store, state_store) -> None:
        service, _client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(
            stack=STACK_URL, selections=[ProjectSelection(project_id=101, alias="picked")]
        )

        assert [r.alias for r in result.registered_projects] == ["picked"]
        assert store.get_project("picked") is not None

    def test_alias_overrides_apply_to_select_all(self, store, state_store) -> None:
        service, _client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(
            stack=STACK_URL, select_all=True, alias_overrides={202: "dev"}
        )

        aliases = {r.project_id: r.alias for r in result.registered_projects}
        assert aliases == {101: "prod-project", 202: "dev"}

    def test_alias_overrides_apply_to_project_ids(self, store, state_store) -> None:
        service, _client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(
            stack=STACK_URL, project_ids=[101], alias_overrides={101: "prod"}
        )

        assert [r.alias for r in result.registered_projects] == ["prod"]

    def test_an_alias_already_on_the_selection_wins_over_an_override(
        self, store, state_store
    ) -> None:
        """The picker resolves aliases itself, so its answer must not be overwritten."""
        service, _client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(
            stack=STACK_URL,
            selections=[ProjectSelection(project_id=101, alias="from-picker")],
            alias_overrides={101: "from-flag"},
        )

        assert [r.alias for r in result.registered_projects] == ["from-picker"]

    def test_two_selectors_together_raise_before_any_network_call(self, store, state_store) -> None:
        service, client = self._service(store, state_store, self._two_projects())

        with pytest.raises(ConfigError, match="mutually exclusive"):
            service.register_projects(stack=STACK_URL, select_all=True, project_ids=[101])

        assert client.calls == []

    def test_no_selector_raises_before_any_network_call(self, store, state_store) -> None:
        service, client = self._service(store, state_store, self._two_projects())

        with pytest.raises(ConfigError, match="No project selection given"):
            service.register_projects(stack=STACK_URL)

        assert client.calls == []

    def test_result_discloses_the_session_restrictions(self, store, state_store) -> None:
        service, _client = self._service(store, state_store, self._two_projects())

        result = service.register_projects(stack=STACK_URL, select_all=True)

        assert result.session_unsupported_features == list(SESSION_UNSUPPORTED_FEATURES)


# ----------------------------------------------------------------------------
# logout helper return shapes
# ----------------------------------------------------------------------------


class TestLogoutHelperResults:
    """The two logout helpers return named fields, not positional tuples."""

    def test_live_access_token_carries_the_token_on_success(self, store, state_store) -> None:
        state_store.put_session(_existing_session(session_id="sess-1", refresh_token="rt-1"))
        service = _make_service(store, state_store, _FakeAuthClient())

        outcome = service._try_get_live_access_token(STACK_URL)

        assert outcome.token == "old-at"
        assert outcome.unavailable_reason == ""

    def test_live_access_token_carries_the_reason_on_failure(self, store, state_store) -> None:
        service = _make_service(store, state_store, _FakeAuthClient())

        outcome = service._try_get_live_access_token(STACK_URL)

        assert outcome.token is None
        assert outcome.unavailable_reason != ""

    def test_orphan_retry_outcome_splits_revoked_from_remaining(self, store, state_store) -> None:
        class _PartialClient(_FakeAuthClient):
            def delete_session(self, session_id: str, access_token: str) -> RevokeResult:
                self.calls.append(("delete_session", (session_id, access_token)))
                return RevokeResult(confirmed=session_id == "gone")

        client = _PartialClient()
        service = _make_service(store, state_store, client)

        outcome = service._retry_orphans(client, ["gone", "stuck"], "at-1")  # ty: ignore[invalid-argument-type]

        assert outcome.revoked == ["gone"]
        assert outcome.remaining == ["stuck"]


class TestLoginPassword:
    def test_no_mfa_finalizes_like_any_other_login(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.login_password_response = _tokens(session_id="sess-pw")
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        result = service.login_password(stack=STACK_URL, email="svc@example.com", password="s3cr3t")

        assert result.method == "password"
        assert result.session_id == "sess-pw"
        assert client.calls[0] == ("login_password", ("svc@example.com", "s3cr3t"))
        assert not any(c[0] == "verify_mfa_totp" for c in client.calls)
        assert state_store.get_session(STACK_URL) is not None

    def test_totp_challenge_resolved_before_finalizing(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.login_password_response = MfaChallengeResult(
            mfaRequired=True, mfaType="totp", mfaToken="kbc_mfa_xyz", allowedMethods=["totp"]
        )
        client.verify_mfa_response = _tokens(session_id="sess-pw")
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)

        # RFC 6238 test-vector seed at T=59s -> 8-digit ref 94287082, so the
        # 6-digit code (compute_totp_code's default) is its last 6 digits.
        with patch("keboola_agent_cli.auth.totp.time.time", return_value=59):
            result = service.login_password(
                stack=STACK_URL,
                email="svc@example.com",
                password="s3cr3t",
                totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
            )

        assert result.method == "password"
        assert client.calls[0] == ("login_password", ("svc@example.com", "s3cr3t"))
        assert client.calls[1] == ("verify_mfa_totp", ("kbc_mfa_xyz", "287082"))

    def test_totp_challenge_without_code_raises_config_error(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.login_password_response = MfaChallengeResult(
            mfaRequired=True, mfaType="totp", mfaToken="kbc_mfa_xyz", allowedMethods=["totp"]
        )
        service = _make_service(store, state_store, client)

        with pytest.raises(ConfigError):
            service.login_password(stack=STACK_URL, email="svc@example.com", password="s3cr3t")
        assert not any(c[0] == "verify_mfa_totp" for c in client.calls)

    def test_malformed_totp_secret_raises_config_error_not_value_error(
        self, store, state_store
    ) -> None:
        """A bad --totp-secret must surface as ConfigError, never a raw
        ValueError/pydantic traceback (PR #565 review C1)."""
        client = _FakeAuthClient()
        client.login_password_response = MfaChallengeResult(
            mfaRequired=True, mfaType="totp", mfaToken="kbc_mfa_xyz", allowedMethods=["totp"]
        )
        service = _make_service(store, state_store, client)

        with pytest.raises(ConfigError, match="--totp-secret"):
            service.login_password(
                stack=STACK_URL,
                email="svc@example.com",
                password="s3cr3t",
                totp_secret="not-valid-base32!!!",
            )
        assert not any(c[0] == "verify_mfa_totp" for c in client.calls)

    def test_webauthn_challenge_raises_mfa_invalid(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.login_password_response = MfaChallengeResult(
            mfaRequired=True,
            mfaType="webauthn",
            mfaToken="kbc_mfa_xyz",
            allowedMethods=["webauthn"],
        )
        service = _make_service(store, state_store, client)

        with pytest.raises(KeboolaApiError) as exc_info:
            service.login_password(stack=STACK_URL, email="svc@example.com", password="s3cr3t")
        assert exc_info.value.error_code == ErrorCode.AUTH_MFA_INVALID


# ----------------------------------------------------------------------------
# Agent provisioning (`kbagent project create`)
# ----------------------------------------------------------------------------


def _provisioned(
    *,
    project_id: int = 9840,
    project_name: str = "Agent Project",
    backend: str = "snowflake",
    async_backend: bool = False,
) -> AgentProvisioningResponse:
    return AgentProvisioningResponse(
        project=ProvisionedProject(id=project_id, name=project_name, backend=backend),
        accessToken="kbc_at_sess9_secret",
        refreshToken="kbc_rt_sess9_secret",
        accessTokenExpiresIn=3600,
        sessionId="sess-9",
        confirmUrl="https://connection.keboola.com/agent-project/confirm?token=kbc_apc_7_s",
        claimId="7",
        backendInitDispatchedAsync=async_backend,
    )


class TestProvisionProject:
    def test_persists_session_and_registers_alias(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        result = service.provision_project(stack=STACK_URL, backend="snowflake")

        assert result.status == "ok"
        assert result.project_id == 9840
        assert result.backend == "snowflake"
        assert result.confirm_url.endswith("token=kbc_apc_7_s")

        session = state_store.get_session(STACK_URL)
        assert session is not None
        assert session.session_id == "sess-9"
        assert session.refresh_token == "kbc_rt_sess9_secret"
        # The claim link is unrecoverable once this terminal is gone, and the
        # project it unlocks is billable and owned by nobody until it is used.
        assert session.agent_confirm_url == result.confirm_url

        registered = store.get_project("agent-project")
        assert registered is not None
        assert registered.token == "kbc-session://9840"
        assert registered.project_id == 9840
        assert [p.status for p in result.registered_projects] == ["registered"]

    def test_first_project_becomes_the_default(self, store, state_store) -> None:
        """The fresh-machine acceptance: one command, then the CLI just works."""
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        service.provision_project(stack=STACK_URL)

        assert store.load().default_project == "agent-project"

    def test_explicit_alias_wins(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        result = service.provision_project(stack=STACK_URL, alias="scratch")

        assert store.get_project("scratch") is not None
        assert result.registered_projects[0].alias == "scratch"

    def test_passes_options_through_to_the_client(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        service.provision_project(
            stack=STACK_URL,
            project_name="My Project",
            backend="bigquery",
            sync_backend_init=True,
        )

        assert client.calls == [
            (
                "provision_project",
                {
                    "project_name": "My Project",
                    "backend": "bigquery",
                    "sync_backend_init": True,
                },
            )
        ]

    def test_next_steps_name_the_confirm_link_and_relogin(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        result = service.provision_project(stack=STACK_URL)

        assert result.confirm_url in result.next_steps[0]
        # Confirmation revokes this session -- the user must be told what to
        # run afterwards, not left with a credential that silently dies.
        assert "auth login" in result.next_steps[1]

    def test_async_backend_init_is_warned_about(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned(async_backend=True)
        service = _make_service(store, state_store, client)

        result = service.provision_project(stack=STACK_URL)

        assert any("background" in warning for warning in result.warnings)

    def test_refuses_when_a_session_already_exists(self, store, state_store) -> None:
        """auth.json holds one session per stack: provisioning here would
        replace (and orphan) a real user's login."""
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)
        service.login(stack=STACK_URL)
        client.provision_response = _provisioned()

        with pytest.raises(ConfigError) as excinfo:
            service.provision_project(stack=STACK_URL)

        assert "already exists" in excinfo.value.message
        assert "auth logout" in excinfo.value.message
        assert ("provision_project", {}) not in client.calls

    def test_requires_a_stack(self, store, state_store) -> None:
        client = _FakeAuthClient()
        service = _make_service(store, state_store, client)

        with pytest.raises(ConfigError):
            service.provision_project(stack="")

    def test_api_failure_leaves_no_session_and_no_alias(self, store, state_store) -> None:
        client = _FakeAuthClient()
        client.provision_side_effect = KeboolaApiError(
            "Creating a Keboola project is not enabled on this stack.",
            error_code=ErrorCode.AUTH_NOT_SUPPORTED_ON_STACK,
        )
        service = _make_service(store, state_store, client)

        with pytest.raises(KeboolaApiError) as excinfo:
            service.provision_project(stack=STACK_URL)

        assert excinfo.value.error_code == ErrorCode.AUTH_NOT_SUPPORTED_ON_STACK
        assert state_store.get_session(STACK_URL) is None
        assert store.load().projects == {}

    def test_bad_alias_is_rejected_before_the_network_call(self, store, state_store) -> None:
        """The POST is not idempotent: a typo in --project must not cost an
        organization, a billable project and a credit grant to discover."""
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        with pytest.raises(ConfigError):
            service.provision_project(stack=STACK_URL, alias="not a valid alias")

        assert client.calls == []
        assert state_store.get_session(STACK_URL) is None

    def test_a_session_appearing_mid_flight_is_not_overwritten(self, store, state_store) -> None:
        """A racing `project create` (or a `login` that finished first) must not
        have its session clobbered -- and the project this call created must be
        reported with its claim link, never silently orphaned."""
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        winner = StackSession(
            stack_url=STACK_URL,
            session_id="sess-winner",
            access_token="at-w",
            refresh_token="rt-w",
            created_at=datetime.now(UTC),
        )

        def _another_process_writes_a_session() -> None:
            state_store.put_session(winner)

        client.provision_during_call = _another_process_writes_a_session

        with pytest.raises(ConfigError) as excinfo:
            service.provision_project(stack=STACK_URL)

        message = excinfo.value.message
        assert "9840" in message
        assert "kbc_apc_7_s" in message  # the claim link, not lost
        # The session that was already there is still the one on disk.
        session = state_store.get_session(STACK_URL)
        assert session is not None
        assert session.session_id == "sess-winner"

    def test_next_steps_do_not_promise_an_alias_that_was_skipped(self, store, state_store) -> None:
        """A taken alias comes back as `skipped` while still echoing the name
        that was asked for -- the next step must not call that registered."""
        store.add_project(
            "taken",
            ProjectConfig(stack_url=STACK_URL, token=STATIC_TOKEN, project_id=1, project_name="X"),
        )
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)

        result = service.provision_project(stack=STACK_URL, alias="taken")

        assert result.registered_projects[0].status == "skipped"
        assert "keeps the alias" not in result.next_steps[1]
        assert "No local alias was registered" in result.next_steps[1]
        assert "register-projects" in result.next_steps[1]

    def test_status_resurfaces_the_confirm_link(
        self, store, state_store, httpx_mock: HTTPXMock
    ) -> None:
        client = _FakeAuthClient()
        client.provision_response = _provisioned()
        service = _make_service(store, state_store, client)
        result = service.provision_project(stack=STACK_URL)

        client.introspect_response = _introspect(
            [AuthProject(id=9840, name="Agent Project", role="admin")], session_id="sess-9"
        )
        httpx_mock.add_response(url=VERIFY_URL, json={"owner": {"id": 9840}})
        status = service.status(stack=STACK_URL)

        assert status.agent_confirm_url == result.confirm_url

    def test_status_of_an_ordinary_login_has_no_confirm_link(
        self, store, state_store, httpx_mock: HTTPXMock
    ) -> None:
        client = _FakeAuthClient()
        client.exchange_response = _tokens()
        client.introspect_response = _introspect()
        service = _make_service(store, state_store, client)
        service.login(stack=STACK_URL)
        httpx_mock.add_response(url=VERIFY_URL, json={"owner": {"id": 101}})

        assert service.status(stack=STACK_URL).agent_confirm_url == ""
