"""Shared test fixtures for Keboola Agent CLI tests."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import platformdirs
import pytest
from rich.console import Console

from keboola_agent_cli import output
from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.constants import ENV_CONFIG_DIR, ENV_KBAGENT_PROJECT
from keboola_agent_cli.output import OutputFormatter


@pytest.fixture(autouse=True)
def _isolated_config_dir(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every test starts with an empty configuration directory, never the developer's own.

    A command without --project uses the active project (spec T17), so a test
    that chooses no configuration would otherwise read, and could change, the
    projects registered on the machine that runs it. A test that removes
    KBAGENT_CONFIG_DIR falls back to the global directory, so that one points
    to an empty directory too; a test that needs a global configuration patches
    ``platformdirs.user_config_dir`` itself.
    """
    monkeypatch.setenv(ENV_CONFIG_DIR, str(tmp_path_factory.mktemp("kbagent-config")))
    monkeypatch.delenv(ENV_KBAGENT_PROJECT, raising=False)
    user_config = tmp_path_factory.mktemp("user-config")
    monkeypatch.setattr(
        platformdirs,
        "user_config_dir",
        lambda appname=None, *_args, **_kwargs: str(user_config / (appname or "")),
    )


@pytest.fixture(autouse=True)
def _deterministic_console_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the width Rich renders at, so assertions do not depend on the host.

    Rich truncates table cells to fit the console and infers that width from
    the environment. A test asserting a value appears in a rendered table
    therefore passes or fails according to the machine it runs on -- which is
    how `organization-project` came to be silently cut in half on Windows CI
    while passing locally. Wide enough that nothing under test is elided.
    """
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture
def force_colour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the CLI print ANSI colour codes under ``CliRunner``.

    ``OutputFormatter`` turns the terminal off when stdout is not a TTY, and
    ``CliRunner`` is not one, so a test that pins a Rich style would otherwise
    only see plain text.
    """
    real_console = output.Console

    def _colour_console(**kwargs: Any) -> Console:
        kwargs.update(force_terminal=True, color_system="standard", no_color=False)
        return real_console(**kwargs)

    monkeypatch.setattr(output, "Console", _colour_console)


@pytest.fixture(autouse=True)
def _clear_updated_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent auto-update changelog leaking between tests."""
    monkeypatch.delenv("KBAGENT_UPDATED_FROM", raising=False)


@pytest.fixture(autouse=True)
def _no_wheel_asset_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the prebuilt-wheel HEAD probe to "asset absent" (issue #353).

    ``resolve_kbagent_wheel_url`` makes a live HEAD request to GitHub. Without
    this guard every test exercising an update path would hit the network and
    its result would depend on which versions have wheel assets. The patched
    ``head`` returns 404 ONLY for the kbagent release-asset URL (so the resolver
    yields None -> the ``git+`` path existing tests assert). Any OTHER
    ``httpx.head`` call raises loudly rather than silently returning 404, so a
    future caller that leans on this fixture by accident fails visibly instead of
    getting a surprise 404. Wheel-path tests override ``httpx.head`` (or patch
    the resolver) themselves to simulate a present asset.
    """
    from types import SimpleNamespace

    from keboola_agent_cli.services import version_service

    def _head(url: str, *args: object, **kwargs: object) -> SimpleNamespace:
        if "keboola/cli/releases/download" in str(url):
            return SimpleNamespace(status_code=404)
        raise RuntimeError(
            f"unexpected httpx.head({url!r}) in tests -- add an explicit mock; "
            "the _no_wheel_asset_probe fixture only stubs the kbagent wheel-asset probe"
        )

    monkeypatch.setattr(version_service.httpx, "head", _head)


@pytest.fixture(autouse=True)
def _reset_update_notice() -> Iterator[None]:
    """The deprecation notice is module state (CLI-40); no test may leak it to the next."""
    from keboola_agent_cli import update_notice

    update_notice.reset()
    yield
    update_notice.reset()


@pytest.fixture(autouse=True)
def _redirect_global_state_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep auto-update bookkeeping out of the developer's real config directory.

    Both writers below resolve through ``platformdirs.user_config_dir``, so
    neither honours ``--config-dir``: they always address the machine's own
    files. That is correct for the shipped CLI -- the version cache and a
    pending update are per-machine, not per-project -- and exactly why the
    test suite has to redirect them rather than the production code.

    ``auto_update._get_cache_path`` backs ``version_cache.json``. Any test
    reaching the real ``_write_cache`` -- ``TestMaybeAutoUpdate`` has two that
    mock ``_read_cache`` but not the write -- stamps the canonical fake latest
    version ``1.0.0`` into it. The CLI then believes for a full
    ``AUTO_UPDATE_CHECK_INTERVAL`` (1 hour) that a release tag which does not
    exist is available, prints an update banner on every command, and fails
    the reinstall: running ``make test`` broke auto-update for whoever ran it.

    ``update_runner.state_dir`` backs the deferred-update marker / exit / log
    files. No test reaches it today (the deferral tests mock
    ``request_deferred_update``, and ``should_defer()`` is False off Windows),
    but it is the same latent bug: on Windows ``should_defer()`` defaults to
    True, and ``report_finished_deferred_update`` -- which runs ahead of every
    skip gate -- consumes and unlinks a genuine pending report while reading
    it, so a developer's own update outcome would vanish into a test run.

    Redirecting the module attributes (not the top-level import in
    ``test_auto_update.py``, which ``TestGetCachePath`` still exercises
    against the real resolver) covers tests written later that forget to mock
    the writer. ``test_suite_never_resolves_to_the_real_user_cache`` fails if
    this fixture is removed.
    """
    from keboola_agent_cli import auto_update, update_runner

    cache_file = tmp_path / "version_cache.json"
    monkeypatch.setattr(auto_update, "_get_cache_path", lambda: cache_file)
    monkeypatch.setattr(update_runner, "state_dir", lambda: tmp_path)


@pytest.fixture
def interactive_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A safety prompt sees a terminal and asks (spec S4).

    A CliRunner has no terminal, so without this fixture `_confirm_or_abort`
    refuses with CONFIRMATION_REQUIRED instead of reading the test input.
    """
    from keboola_agent_cli.commands import _helpers, workspace

    monkeypatch.setattr(_helpers, "is_interactive_terminal", lambda: True)
    monkeypatch.setattr(workspace, "is_interactive_terminal", lambda: True)


@pytest.fixture
def tmp_config_dir(tmp_path: Path) -> Path:
    """Provide a temporary directory for configuration files."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    return config_dir


@pytest.fixture
def config_store(tmp_config_dir: Path) -> ConfigStore:
    """Provide a ConfigStore backed by a temporary directory."""
    return ConfigStore(config_dir=tmp_config_dir)


@pytest.fixture
def json_formatter() -> OutputFormatter:
    """Provide an OutputFormatter in JSON mode."""
    return OutputFormatter(json_mode=True, no_color=True)


@pytest.fixture
def human_formatter() -> OutputFormatter:
    """Provide an OutputFormatter in human (Rich) mode."""
    return OutputFormatter(json_mode=False, no_color=True)


@pytest.fixture(autouse=True)
def _no_code_first_marker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test reads a real code-first project marker (#1065 W17).

    Every write command outside a code-first tree (and every ``kbagent serve``
    write route) reads the project's Storage branch metadata. Without this, a
    CLI test of a write command would send that GET to the fake stack of its
    registered project. The marker tests replace ``_fetch`` themselves.
    """
    from keboola_agent_cli.services import code_first_marker

    code_first_marker.clear_marker_cache()
    monkeypatch.setattr(
        code_first_marker,
        "_fetch",
        lambda project, client_factory: code_first_marker.MarkerLookup(marker=None),
    )
    yield
    code_first_marker.clear_marker_cache()
