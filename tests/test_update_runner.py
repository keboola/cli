"""Tests for the self-reinstall runner (issue #528).

The original corruption is not reproducible here -- it needs a real `uv tool
install` losing a race against a real Windows file lock on a live environment.
So most contracts are pinned structurally: the waiter script's text, the
scheduling bookkeeping, and the one behaviour observable everywhere, that a slow
installer is never killed.

``TestWaiterScriptOnWindows`` goes further and *executes* the generated
PowerShell on the windows-latest CI runner, which is the only place it runs at
all. That is not decoration -- it is what caught the helper writing its log as
UTF-16LE.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from keboola_agent_cli.constants import (
    DEFERRED_UPDATE_ABANDONED_MARKER,
    DEFERRED_UPDATE_EXIT_FILENAME,
    DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT,
    DEFERRED_UPDATE_MARKER_FILENAME,
    DEFERRED_UPDATE_STALE_SECONDS,
    ENV_DEFER_UPDATE,
)
from keboola_agent_cli.services.version_service import build_kbagent_upgrade_command
from keboola_agent_cli.update_runner import (
    DeferredUpdateRequest,
    DeferredUpdateStatus,
    InstallStatus,
    build_helper_command,
    build_posix_waiter_script,
    build_waiter_script,
    collect_finished_deferred_update,
    is_update_pending,
    pending_update_target,
    quote_for_powershell,
    request_deferred_update,
    resolve_powershell,
    run_install,
    should_defer,
)

REQUEST = DeferredUpdateRequest(
    from_version="0.76.3",
    target_version="0.76.4",
    install_command=(
        r"C:\tools\uv.exe",
        "tool",
        "install",
        "--force",
        "--reinstall",
        "keboola-cli[server] @ https://example.invalid/keboola_cli-0.76.4-py3-none-any.whl",
    ),
    recovery_command="uv tool install --force --reinstall ...",
)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every bookkeeping file at a scratch directory."""
    monkeypatch.setattr("keboola_agent_cli.update_runner.state_dir", lambda: tmp_path)


class TestShouldDefer:
    """Which platforms must not install into their own live environment."""

    def test_defaults_to_windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ENV_DEFER_UPDATE, raising=False)
        monkeypatch.setattr("keboola_agent_cli.update_runner.os.name", "nt")
        assert should_defer() is True

    def test_defaults_off_on_posix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ENV_DEFER_UPDATE, raising=False)
        monkeypatch.setattr("keboola_agent_cli.update_runner.os.name", "posix")
        assert should_defer() is False

    @pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
    def test_env_forces_on(self, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_DEFER_UPDATE, value)
        monkeypatch.setattr("keboola_agent_cli.update_runner.os.name", "posix")
        assert should_defer() is True

    @pytest.mark.parametrize("value", ["0", "false", "NO", "off"])
    def test_env_forces_off(self, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ENV_DEFER_UPDATE, value)
        monkeypatch.setattr("keboola_agent_cli.update_runner.os.name", "nt")
        assert should_defer() is False


class TestRunInstall:
    """The installer subprocess is waited on, never terminated."""

    def test_success(self) -> None:
        run = run_install((sys.executable, "-c", "print('ok')"), timeout=30)
        assert run.status is InstallStatus.SUCCEEDED
        assert run.exit_code == 0
        assert "ok" in run.output

    def test_failure_reports_exit_code_and_output(self) -> None:
        run = run_install(
            (sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"),
            timeout=30,
        )
        assert run.status is InstallStatus.FAILED
        assert run.exit_code == 3
        assert "boom" in run.output

    def test_missing_executable_is_a_failure_not_a_crash(self, tmp_path: Path) -> None:
        run = run_install((str(tmp_path / "definitely-not-here"),), timeout=30)
        assert run.status is InstallStatus.FAILED
        assert run.exit_code is None

    def test_slow_installer_is_left_running(self, tmp_path: Path) -> None:
        """The deadline bounds our waiting, not the installer's work.

        ``subprocess.run(timeout=...)`` would kill the child here. For a package
        installer that is the corruption itself: uv terminated mid-transaction
        leaves the same half-removed environment a Windows lock does (#528).
        """
        sentinel = tmp_path / "finished.txt"
        program = (
            "import time, pathlib, sys;"
            "print('early-output', flush=True);"
            "time.sleep(1.5);"
            f"pathlib.Path({str(sentinel)!r}).write_text('done')"
        )

        run = run_install((sys.executable, "-c", program), timeout=0.5)

        assert run.status is InstallStatus.STILL_RUNNING
        assert run.exit_code is None
        assert not sentinel.exists(), "precondition: the child cannot have finished yet"
        # `run.output` was read while the child still holds the log open and the
        # parent has already closed its own handle. On Windows that combination
        # depends on file-sharing semantics, so this assertion is what proves it
        # -- the Windows CI job runs this suite.
        assert "early-output" in run.output

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not sentinel.exists():
            time.sleep(0.1)
        assert sentinel.exists(), "the installer was killed instead of being left to finish"


class TestQuoteForPowershell:
    """Single-quoted PowerShell literals: no expansion, quotes doubled."""

    def test_windows_path_passes_through_untouched(self) -> None:
        assert quote_for_powershell(r"C:\tools\uv.exe") == r"'C:\tools\uv.exe'"

    def test_embedded_quote_is_doubled(self) -> None:
        assert quote_for_powershell("it's") == "'it''s'"

    def test_dollar_is_not_expanded_because_it_is_single_quoted(self) -> None:
        assert quote_for_powershell("$env:PATH") == "'$env:PATH'"


class TestBuildWaiterScript:
    """The helper's contract: wait for every kbagent, then install once."""

    @pytest.fixture
    def script(self, tmp_path: Path) -> str:
        return build_waiter_script(
            REQUEST,
            pid=4321,
            exit_file=tmp_path / DEFERRED_UPDATE_EXIT_FILENAME,
            install_log=tmp_path / "install.log",
            max_wait_seconds=900,
            poll_milliseconds=200,
            process_name="kbagent",
        )

    def test_waits_for_the_scheduling_process_by_pid(self, script: str) -> None:
        """Covers a scheduler not named `kbagent` (`python -m keboola_agent_cli`)."""
        assert "Wait-Process -Id 4321 -Timeout 900" in script

    def test_then_waits_for_every_other_kbagent(self, script: str) -> None:
        """The PID wait cannot see a second shell holding the same venv open."""
        assert "Get-Process -Name 'kbagent'" in script
        assert "Start-Sleep -Milliseconds 200" in script
        assert "$idleSince = $null" in script
        assert "($timer.Elapsed.TotalSeconds - $idleSince) -ge 5" in script

    def test_gives_up_without_installing_when_kbagent_never_exits(self, script: str) -> None:
        """Doing nothing is always safe; a partial install never is."""
        abandon = f"Set-Content -LiteralPath $exitFile -Value '{DEFERRED_UPDATE_ABANDONED_MARKER}'"
        assert abandon in script
        # The abandon branch must precede the installer invocation.
        assert script.index(abandon) < script.index("$LASTEXITCODE")

    def test_installs_the_exact_prepared_command(self, script: str) -> None:
        expected = " ".join(quote_for_powershell(part) for part in REQUEST.install_command)
        assert f"$output = (& {expected} 2>&1 | Out-String -Width 4096)" in script

    def test_writes_the_log_as_utf8_not_a_redirection(self, script: str) -> None:
        """PowerShell 5.1 redirections are UTF-16LE; the log must be UTF-8.

        Every other writer and reader of that file assumes UTF-8, so a `*>>`
        redirection made it unreadable (caught by the Windows CI job).
        """
        assert "*>>" not in script
        assert "New-Object System.Text.UTF8Encoding $false" in script

    def test_records_the_installer_exit_code(self, script: str) -> None:
        # Captured immediately after the installer, before anything else runs.
        assert "$code = $LASTEXITCODE" in script
        assert "Set-Content -LiteralPath $exitFile -Value ([string]$code)" in script

    def test_a_powershell_level_error_is_recorded_as_a_failure(self, script: str) -> None:
        assert "Set-Content -LiteralPath $exitFile -Value 'failed'" in script

    def test_runs_the_installer_once_without_a_retry_command(self, script: str) -> None:
        """No retry command (pip, POSIX, user-set UV_LINK_MODE) -> one attempt (#786)."""
        assert "--link-mode" not in script
        assert script.count("$LASTEXITCODE") == 1

    def test_retries_in_copy_mode_only_after_a_hardlink_failure(self, tmp_path: Path) -> None:
        """Issue #786: one retry, and only when a failed install reports a hardlink error."""
        cmd = REQUEST.install_command
        retry = (*cmd[:-1], "--link-mode", "copy", cmd[-1])
        script = build_waiter_script(
            replace(REQUEST, hardlink_retry_command=retry),
            pid=4321,
            exit_file=tmp_path / DEFERRED_UPDATE_EXIT_FILENAME,
            install_log=tmp_path / "install.log",
        )
        guard = (
            "if (($code -ne 0) -and ($output -cmatch [regex]::Escape('failed to hardlink file'))) {"
        )
        quoted_retry = " ".join(quote_for_powershell(part) for part in retry)
        assert guard in script
        assert f"$output += (& {quoted_retry} 2>&1 | Out-String -Width 4096)" in script
        # Between the first attempt and the log write, so the recorded exit
        # code and the log cover both attempts.
        first_attempt = script.index("$code = $LASTEXITCODE")
        log_write = script.index("AppendAllText($logFile, $output")
        assert first_attempt < script.index(guard) < log_write


class TestBuildHelperCommand:
    """The helper must not read a profile, prompt, or show a window."""

    def test_flags(self) -> None:
        argv = build_helper_command("powershell.exe", "Write-Output 1")
        assert argv[0] == "powershell.exe"
        assert "-NoProfile" in argv
        assert "-NonInteractive" in argv
        assert argv[-2:] == ["-Command", "Write-Output 1"]


class TestRequestDeferredUpdate:
    """Scheduling writes evidence first, then spawns a detached helper."""

    def test_windows_uv_install_adds_force_only_to_the_collision_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uv = r"C:\tools\uv.exe"
        monkeypatch.setattr("keboola_agent_cli.services.version_service.APP_NAME", "keboola-cli")
        monkeypatch.setattr("keboola_agent_cli.services.version_service.shutil.which", lambda _: uv)
        command = build_kbagent_upgrade_command(target_version=REQUEST.target_version)
        assert command is not None
        assert "--force" not in command
        monkeypatch.setattr("keboola_agent_cli.update_runner.os.name", "nt")
        captured: list[list[str]] = []

        def fake_popen(argv: list[str], **kwargs: object) -> None:
            captured.append(argv)

        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", fake_popen)
        assert request_deferred_update(replace(REQUEST, install_command=tuple(command)))

        script = captured[0][-1]
        original = " ".join(map(quote_for_powershell, command))
        forced = " ".join(map(quote_for_powershell, [*command[:3], "--force", *command[3:]]))
        collision = "Executable already exists: kbagent.exe (use `--force` to overwrite)"
        guard = f"if (($code -ne 0) -and ($output -cmatch [regex]::Escape('{collision}'))) {{"
        assert script.index(f"$output = (& {original}") < script.index(guard)
        assert script.index(guard) < script.index(f"$output += (& {forced}")

    @pytest.fixture(autouse=True)
    def _powershell_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "keboola_agent_cli.update_runner.resolve_powershell", lambda: "powershell.exe"
        )

    def test_spawns_detached_and_records_the_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawned: list[dict] = []

        def fake_popen(argv: list[str], **kwargs: object) -> object:
            spawned.append({"argv": argv, "kwargs": kwargs})
            return object()

        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", fake_popen)

        assert request_deferred_update(REQUEST) is True

        assert len(spawned) == 1
        # No inherited console, no inherited descriptors: the helper has to
        # outlive this process, and a pipe whose reader is gone would block it.
        assert spawned[0]["kwargs"]["close_fds"] is True
        assert spawned[0]["kwargs"]["stdin"] is subprocess.DEVNULL
        assert spawned[0]["kwargs"]["stdout"] is subprocess.DEVNULL

        flags = spawned[0]["kwargs"]["creationflags"]
        detached = getattr(subprocess, "DETACHED_PROCESS", 0)
        # Both constants are 0 on POSIX, where this path is never taken, so the
        # guard below only bites on Windows -- and says so rather than
        # pretending to assert something everywhere (issue #571).
        assert not (detached and flags & detached), (
            "DETACHED_PROCESS leaves powershell without a console; it exits 0 having run nothing"
        )
        if os.name == "nt":
            assert flags & subprocess.CREATE_NO_WINDOW

        marker = json.loads((tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).read_text())
        assert marker["from_version"] == "0.76.3"
        assert marker["target_version"] == "0.76.4"
        assert marker["recovery_command"] == REQUEST.recovery_command

    def test_second_request_does_not_spawn_a_second_helper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Single-flight: two helpers would race into the corruption we prevent."""
        spawns = 0

        def fake_popen(argv: list[str], **kwargs: object) -> object:
            nonlocal spawns
            spawns += 1
            return object()

        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", fake_popen)

        assert request_deferred_update(REQUEST) is True
        assert request_deferred_update(REQUEST) is True
        assert spawns == 1

    def test_without_any_helper_shell_nothing_is_scheduled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The caller must be told, not silently given an unsafe inline install."""
        monkeypatch.setattr("keboola_agent_cli.update_runner.resolve_powershell", lambda: None)
        monkeypatch.setattr("keboola_agent_cli.update_runner.resolve_posix_shell", lambda: None)

        assert request_deferred_update(REQUEST) is False
        assert not (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).exists()

    def test_a_pending_update_for_another_target_is_not_this_request(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawns: list[object] = []
        monkeypatch.setattr(
            "keboola_agent_cli.update_runner.subprocess.Popen",
            lambda *a, **k: spawns.append(a) or object(),
        )
        assert request_deferred_update(REQUEST) is True

        other = replace(REQUEST, target_version="1.0.0", major_flag=True)
        assert request_deferred_update(other) is False
        assert pending_update_target() == "0.76.4"
        assert len(spawns) == 1

    def test_spawn_failure_clears_the_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing_popen(argv: list[str], **kwargs: object) -> object:
            raise OSError("no such file")

        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", failing_popen)

        assert request_deferred_update(REQUEST) is False
        assert not (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).exists()


class TestPosixHelper:
    """A major crossing is deferred on Linux and macOS too (CLI-40, #791 UP2)."""

    @pytest.mark.skipif(os.name == "nt", reason="POSIX helper selection")
    def test_posix_uses_sh_even_when_pwsh_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spawned: list[dict] = []

        def fake_popen(argv: list[str], **kwargs: object) -> object:
            spawned.append({"argv": argv, "kwargs": kwargs})
            return object()

        monkeypatch.setattr(
            "keboola_agent_cli.update_runner.resolve_powershell", lambda: "/usr/bin/pwsh"
        )
        monkeypatch.setattr(
            "keboola_agent_cli.update_runner.resolve_posix_shell", lambda: "/bin/sh"
        )
        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", fake_popen)

        assert request_deferred_update(replace(REQUEST, major_flag=True)) is True

        assert spawned[0]["argv"][:2] == ["/bin/sh", "-c"]
        assert 'pgrep -u "$(id -u)"' in spawned[0]["argv"][2]
        assert spawned[0]["kwargs"]["start_new_session"] is True
        marker = json.loads((tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).read_text())
        assert marker["major_flag"] is True


@pytest.mark.skipif(os.name == "nt", reason="exercises the POSIX sh helper")
class TestPosixWaiterScriptRuns:
    """Run the generated sh program for real; the installer is a harmless python call."""

    @staticmethod
    def _run(
        tmp_path: Path,
        *,
        pid: int,
        max_wait: int = 5,
        process_name: str = "kbagent-test-no-such-process",
    ) -> tuple[str, str]:
        installer = (sys.executable, "-c", "print('installed')")
        request = replace(REQUEST, install_command=installer)
        exit_file = tmp_path / "exit"
        log_file = tmp_path / "log"
        script = build_posix_waiter_script(
            request,
            pid=pid,
            exit_file=exit_file,
            install_log=log_file,
            max_wait_seconds=max_wait,
            poll_seconds=1,
            process_name=process_name,
        )
        subprocess.run(["/bin/sh", "-c", script], check=True, timeout=30)
        log = log_file.read_text() if log_file.exists() else ""
        return exit_file.read_text().strip(), log

    def test_installs_once_the_scheduling_process_is_gone(self, tmp_path: Path) -> None:
        finished = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            capture_output=True,
            text=True,
            check=True,
        )
        exit_code, log = self._run(tmp_path, pid=int(finished.stdout))

        assert exit_code == "0"
        assert "installed" in log

    def test_gives_up_without_installing_while_the_process_runs(self, tmp_path: Path) -> None:
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            exit_code, log = self._run(tmp_path, pid=sleeper.pid, max_wait=2)
        finally:
            sleeper.kill()
            sleeper.wait()

        assert exit_code == DEFERRED_UPDATE_ABANDONED_MARKER
        assert "installed" not in log

    @staticmethod
    def _dead_pid() -> int:
        finished = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            capture_output=True,
            text=True,
            check=True,
        )
        return int(finished.stdout)

    def test_hardlink_failure_is_retried_once(self, tmp_path: Path) -> None:
        fail = f"print('error: {DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT} x'); raise SystemExit(1)"
        request = replace(
            REQUEST,
            install_command=(sys.executable, "-c", fail),
            hardlink_retry_command=(sys.executable, "-c", "print('retried')"),
        )
        exit_file, log_file = tmp_path / "exit", tmp_path / "log"
        script = build_posix_waiter_script(
            request,
            pid=self._dead_pid(),
            exit_file=exit_file,
            install_log=log_file,
            max_wait_seconds=5,
            poll_seconds=1,
            process_name="kbagent-test-no-such-process",
        )
        subprocess.run(["/bin/sh", "-c", script], check=True, timeout=30)

        assert exit_file.read_text().strip() == "0"
        assert "retrying with --link-mode copy" in log_file.read_text()
        assert "retried" in log_file.read_text()

    def test_other_failures_are_not_retried(self, tmp_path: Path) -> None:
        request = replace(
            REQUEST,
            install_command=(sys.executable, "-c", "raise SystemExit(3)"),
            hardlink_retry_command=(sys.executable, "-c", "print('retried')"),
        )
        exit_file, log_file = tmp_path / "exit", tmp_path / "log"
        script = build_posix_waiter_script(
            request,
            pid=self._dead_pid(),
            exit_file=exit_file,
            install_log=log_file,
            max_wait_seconds=5,
            poll_seconds=1,
            process_name="kbagent-test-no-such-process",
        )
        subprocess.run(["/bin/sh", "-c", script], check=True, timeout=30)

        assert exit_file.read_text().strip() == "3"
        assert "retried" not in log_file.read_text()

    @pytest.mark.parametrize("home", ["home", "First Last"])
    def test_a_running_entry_point_holds_the_install(self, tmp_path: Path, home: str) -> None:
        """A live Python process running ``.../bin/<name>`` holds the install.

        The decoy is a real process of the same user; ``First Last`` covers a
        path with a space (macOS home directories).
        """
        name = f"kbagent-decoy-{uuid.uuid4().hex[:8]}"
        script = tmp_path / home / "bin" / name
        script.parent.mkdir(parents=True)
        script.write_text("import time\ntime.sleep(30)\n")
        holder = subprocess.Popen([sys.executable, str(script), "serve"])
        try:
            exit_code, log = self._run(
                tmp_path, pid=self._dead_pid(), max_wait=2, process_name=name
            )
        finally:
            holder.kill()
            holder.wait()

        assert exit_code == DEFERRED_UPDATE_ABANDONED_MARKER
        assert "installed" not in log

    @pytest.mark.parametrize(
        "argv",
        [
            lambda name: [sys.executable, "-c", "import time; time.sleep(30)", f"/x/{name}"],
            lambda name: ["sh", "-c", "sleep 30", f"/src/bin/{name}"],
        ],
        ids=["python-c", "sh-c"],
    )
    def test_an_unrelated_command_line_naming_the_path_does_not(self, tmp_path: Path, argv) -> None:
        name = f"kbagent-decoy-{uuid.uuid4().hex[:8]}"
        unrelated = subprocess.Popen(argv(name))
        try:
            exit_code, log = self._run(
                tmp_path, pid=self._dead_pid(), max_wait=5, process_name=name
            )
        finally:
            unrelated.kill()
            unrelated.wait()

        assert exit_code == "0"
        assert "installed" in log


class TestCollectFinishedDeferredUpdate:
    """A scheduled update is reported exactly once, and never optimistically."""

    @staticmethod
    def _write_marker(tmp_path: Path, *, age_seconds: float = 0.0) -> None:
        (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).write_text(
            json.dumps(
                {
                    "requested_at": time.time() - age_seconds,
                    "pid": 1,
                    "from_version": "0.76.3",
                    "target_version": "0.76.4",
                    "recovery_command": "uv tool install --force --reinstall x",
                }
            )
        )

    def test_nothing_scheduled(self) -> None:
        assert collect_finished_deferred_update() is None

    def test_still_waiting_reports_nothing_yet(self, tmp_path: Path) -> None:
        self._write_marker(tmp_path)
        assert collect_finished_deferred_update() is None
        assert (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).exists()
        assert is_update_pending() is True

    def test_success(self, tmp_path: Path) -> None:
        self._write_marker(tmp_path)
        (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).write_text("0")

        report = collect_finished_deferred_update()

        assert report is not None
        assert report.status is DeferredUpdateStatus.SUCCEEDED
        assert report.from_version == "0.76.3"
        assert report.target_version == "0.76.4"
        # Reported once: the bookkeeping is gone afterwards.
        assert not (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).exists()
        assert not (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).exists()
        assert collect_finished_deferred_update() is None

    def test_non_zero_exit_is_a_failure_carrying_recovery(self, tmp_path: Path) -> None:
        self._write_marker(tmp_path)
        (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).write_text("2")

        report = collect_finished_deferred_update()

        assert report is not None
        assert report.status is DeferredUpdateStatus.FAILED
        assert report.exit_code == 2
        assert report.recovery_command == "uv tool install --force --reinstall x"

    def test_abandoned_is_not_a_failure(self, tmp_path: Path) -> None:
        """Nothing was installed, so the environment is untouched."""
        self._write_marker(tmp_path)
        (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).write_text(DEFERRED_UPDATE_ABANDONED_MARKER)

        report = collect_finished_deferred_update()

        assert report is not None
        assert report.status is DeferredUpdateStatus.ABANDONED

    def test_unparseable_result_is_treated_as_a_failure(self, tmp_path: Path) -> None:
        """An unreadable outcome is exactly when the recovery command matters."""
        self._write_marker(tmp_path)
        (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).write_text("something went sideways")

        report = collect_finished_deferred_update()

        assert report is not None
        assert report.status is DeferredUpdateStatus.FAILED

    def test_helper_that_never_reported_is_reported_as_lost(self, tmp_path: Path) -> None:
        """Machine rebooted mid-wait: report it once rather than wait forever."""
        self._write_marker(tmp_path, age_seconds=DEFERRED_UPDATE_STALE_SECONDS + 60)

        report = collect_finished_deferred_update()

        assert report is not None
        assert report.status is DeferredUpdateStatus.LOST
        assert not (tmp_path / DEFERRED_UPDATE_MARKER_FILENAME).exists()

    def test_a_stale_marker_does_not_block_a_new_schedule(self, tmp_path: Path) -> None:
        self._write_marker(tmp_path, age_seconds=DEFERRED_UPDATE_STALE_SECONDS + 60)
        assert is_update_pending() is False


@pytest.mark.skipif(os.name != "nt", reason="exercises the real PowerShell helper")
class TestWaiterScriptOnWindows:
    """Run the generated helper for real on the Windows CI runner.

    Everything above pins the script's *text*. This runs it, which is the only
    way to know the PowerShell actually parses and behaves -- the script is
    authored on machines that cannot execute it.
    """

    @staticmethod
    def _already_exited_pid() -> int:
        """A PID that is guaranteed gone, so `Wait-Process` takes its error path."""
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait()
        return process.pid

    def _run_helper(self, script: str) -> None:
        powershell = resolve_powershell()
        assert powershell is not None, "Windows must always provide an in-box PowerShell"
        subprocess.run(build_helper_command(powershell, script), check=True, timeout=180)

    def test_the_real_spawn_produces_a_helper_that_stays_alive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Script and spawn together -- the combination that actually ships.

        Everything else here either pins the script's text or mocks `Popen`, so
        this exact pairing was never executed, and that is where #571 lived:
        with `DETACHED_PROCESS` the helper died in under a second having run
        nothing, leaving only a marker. "Never spawned" and "spawned and died
        instantly" leave identical evidence on disk, which is why three rounds
        of investigation failed to separate them -- so this asserts on the
        process, not on a file.

        The spy calls straight through to the real `subprocess.Popen`, so the
        creation flags under test are the shipped ones.
        """
        real_popen = subprocess.Popen
        spawned: list[subprocess.Popen[Any]] = []

        def spy(argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
            process = real_popen(argv, **kwargs)
            spawned.append(process)
            return process

        monkeypatch.setattr("keboola_agent_cli.update_runner.subprocess.Popen", spy)

        request = DeferredUpdateRequest(
            from_version="1.0.0",
            target_version="2.0.0",
            # Never reached: this process is alive, so the helper stays parked
            # in its `Wait-Process` on our own PID for the whole assertion.
            install_command=(sys.executable, "-c", "pass"),
            recovery_command=None,
        )
        assert request_deferred_update(request) is True
        assert len(spawned) == 1
        helper = spawned[0]

        try:
            with pytest.raises(subprocess.TimeoutExpired):
                helper.wait(timeout=15)
            assert not (tmp_path / DEFERRED_UPDATE_EXIT_FILENAME).exists(), (
                "the helper must install nothing while a watched process is alive"
            )
        finally:
            helper.kill()
            helper.wait(timeout=30)

    def test_installer_exit_code_is_recorded(self, tmp_path: Path) -> None:
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        install_log = tmp_path / "install.log"
        request = DeferredUpdateRequest(
            from_version="1.0.0",
            target_version="2.0.0",
            install_command=(sys.executable, "-c", "print('installed')"),
            recovery_command=None,
        )

        self._run_helper(
            build_waiter_script(
                request,
                pid=self._already_exited_pid(),
                exit_file=exit_file,
                install_log=install_log,
                max_wait_seconds=60,
                idle_seconds=1,
                process_name="kbagent",
            )
        )

        assert exit_file.read_text(encoding="utf-8").strip() == "0"
        # The log must be plain UTF-8. PowerShell 5.1's `*>>` wrote UTF-16LE
        # with a BOM, which `_tail` -- and the user -- read as mojibake.
        assert not install_log.read_bytes().startswith(b"\xff\xfe")
        assert "installed" in install_log.read_text(encoding="utf-8")

    def test_failing_installer_is_reported_not_swallowed(self, tmp_path: Path) -> None:
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        request = DeferredUpdateRequest(
            from_version="1.0.0",
            target_version="2.0.0",
            install_command=(sys.executable, "-c", "import sys; sys.exit(3)"),
            recovery_command=None,
        )

        self._run_helper(
            build_waiter_script(
                request,
                pid=self._already_exited_pid(),
                exit_file=exit_file,
                install_log=tmp_path / "install.log",
                max_wait_seconds=60,
                idle_seconds=1,
                process_name="kbagent",
            )
        )

        assert exit_file.read_text(encoding="utf-8").strip() == "3"

    def _run_with_retry(
        self, tmp_path: Path, first_install: str, retry_install: str
    ) -> tuple[str, str]:
        """Run the helper with a retry command; return (exit file, log)."""
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        install_log = tmp_path / "install.log"
        request = DeferredUpdateRequest(
            from_version="1.0.0",
            target_version="2.0.0",
            install_command=(sys.executable, "-c", first_install),
            recovery_command=None,
            hardlink_retry_command=(sys.executable, "-c", retry_install),
        )
        self._run_helper(
            build_waiter_script(
                request,
                pid=self._already_exited_pid(),
                exit_file=exit_file,
                install_log=install_log,
                max_wait_seconds=60,
                idle_seconds=1,
                process_name="kbagent",
            )
        )
        return (
            exit_file.read_text(encoding="utf-8").strip(),
            install_log.read_text(encoding="utf-8"),
        )

    # uv writes its errors to stderr, which PowerShell 5.1 wraps as ErrorRecords
    # under `2>&1`, so the fake installers below write to stderr too.

    def test_hardlink_error_runs_the_retry_command(self, tmp_path: Path) -> None:
        """Issue #786: a uv hardlink error runs the retry, and its exit code counts."""
        exit_code, log = self._run_with_retry(
            tmp_path,
            first_install=(
                "import sys; sys.stderr.write('Caused by: failed to hardlink file from a to b: "
                "The cloud operation cannot be performed (os error 396)'); sys.exit(2)"
            ),
            retry_install="print('RETRY-RAN')",
        )

        assert exit_code == "0"
        assert "failed to hardlink file" in log
        assert "retrying with --link-mode copy" in log
        assert "RETRY-RAN" in log

    def test_other_install_failures_are_not_retried(self, tmp_path: Path) -> None:
        """Copy mode cannot fix a network or resolver error, so no retry runs."""
        exit_code, log = self._run_with_retry(
            tmp_path,
            first_install=(
                "import sys; sys.stderr.write('error: network unreachable'); sys.exit(3)"
            ),
            retry_install="print('RETRY-RAN')",
        )

        assert exit_code == "3"
        assert "RETRY-RAN" not in log

    def test_the_fallback_warning_alone_does_not_trigger_the_retry(self, tmp_path: Path) -> None:
        """uv's "falling back to full copy" warning means copy mode already ran."""
        exit_code, log = self._run_with_retry(
            tmp_path,
            first_install=(
                "import sys; sys.stderr.write('warning: Failed to hardlink files; falling back "
                "to full copy.\\nerror: network unreachable'); sys.exit(1)"
            ),
            retry_install="print('RETRY-RAN')",
        )

        assert exit_code == "1"
        assert "RETRY-RAN" not in log

    def test_uv_executable_conflict_retries_with_force(self, tmp_path: Path) -> None:
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        install_log = tmp_path / "install.log"
        request = replace(
            REQUEST, install_command=("uv.exe", *REQUEST.install_command[1:3], "spec")
        )
        fake_uv = (
            f"function uv.exe {{ & {quote_for_powershell(sys.executable)} '-c' "
            + quote_for_powershell(
                "import sys; "
                "sys.stderr.write('Executable already exists: kbagent.exe (use `--force` to overwrite)') "
                "if '--force' not in sys.argv else print('installed'); "
                "sys.exit(0 if '--force' in sys.argv else 2)"
            )
            + " @args }\n"
        )
        self._run_helper(
            fake_uv
            + build_waiter_script(
                request,
                pid=self._already_exited_pid(),
                exit_file=exit_file,
                install_log=install_log,
                idle_seconds=1,
            )
        )
        assert exit_file.read_text(encoding="utf-8").strip() == "0"
        log = install_log.read_text(encoding="utf-8")
        assert "Executable already exists: kbagent.exe" in log
        assert "retrying with --force" in log
        assert "installed" in log

    def test_a_new_invocation_resets_the_quiet_window(self, tmp_path: Path) -> None:
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        request = replace(REQUEST, install_command=(sys.executable, "-c", "print('installed')"))
        processes = (
            "$script:samples = 0\n"
            "function Get-Process {\n"
            "  $script:samples++\n"
            "  if ($script:samples -eq 2) { return $true }\n"
            "  if ($script:samples -eq 3 -and $null -ne $idleSince) {\n"
            "    throw 'The next process did not reset the quiet window'\n"
            "  }\n"
            "}\n"
        )
        script = build_waiter_script(
            request,
            pid=self._already_exited_pid(),
            exit_file=exit_file,
            install_log=tmp_path / "install.log",
            idle_seconds=1,
            poll_milliseconds=100,
        )
        # Sample 1 is the gap, sample 2 the next command. Require a new full
        # quiet period from sample 3 instead of counting the initial gap.
        script = script.replace(
            "  $output = (",
            "  if ($script:samples -lt 4 -or $timer.Elapsed.TotalSeconds - $idleSince -lt 1) {\n"
            "    throw 'Installed without waiting through a new quiet window'\n"
            "  }\n"
            "  $output = (",
            1,
        )
        self._run_helper(processes + script)
        assert exit_file.read_text(encoding="utf-8").strip() == "0"

    def test_gives_up_without_installing_while_a_process_is_still_running(
        self, tmp_path: Path
    ) -> None:
        """The branch that protects the environment: something is still holding it.

        Watching this very interpreter's own name guarantees the loop keeps
        finding a live process, which is the situation a `kbagent serve` creates.
        """
        exit_file = tmp_path / DEFERRED_UPDATE_EXIT_FILENAME
        sentinel = tmp_path / "must-not-exist.txt"
        request = DeferredUpdateRequest(
            from_version="1.0.0",
            target_version="2.0.0",
            install_command=(
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('ran')",
            ),
            recovery_command=None,
        )

        self._run_helper(
            build_waiter_script(
                request,
                pid=self._already_exited_pid(),
                exit_file=exit_file,
                install_log=tmp_path / "install.log",
                max_wait_seconds=3,
                poll_milliseconds=100,
                process_name=Path(sys.executable).stem,
            )
        )

        assert exit_file.read_text(encoding="utf-8").strip() == DEFERRED_UPDATE_ABANDONED_MARKER
        assert not sentinel.exists(), "the installer must not touch a live environment"


class TestInstallOutputBelongsToItsOwnRun:
    """`output` must be this run's transcript, not the shared log's tail.

    The log is appended to by every update -- an earlier `kbagent update` run
    writes to it, and the Windows deferred helper appends to it too. Reporting
    the tail of the whole file attributed someone else's output to this
    command. (Before v0.85.0 the keboola-mcp-server stage wrote to it moments
    before the kbagent stage in the very same invocation.)
    """

    def test_second_run_output_excludes_the_first(self) -> None:
        first = run_install((sys.executable, "-c", "print('FIRST-RUN-MARKER')"), timeout=30)
        second = run_install((sys.executable, "-c", "print('SECOND-RUN-MARKER')"), timeout=30)

        assert "FIRST-RUN-MARKER" in first.output
        assert "SECOND-RUN-MARKER" in second.output
        assert "FIRST-RUN-MARKER" not in second.output

    def test_log_keeps_every_run_even_though_output_does_not(self, tmp_path: Path) -> None:
        """Trimming the *report* must not trim the *log* -- it is the diagnosis."""
        run_install((sys.executable, "-c", "print('FIRST-RUN-MARKER')"), timeout=30)
        run_install((sys.executable, "-c", "print('SECOND-RUN-MARKER')"), timeout=30)

        log = (tmp_path / "pending_update.log").read_text(encoding="utf-8")
        assert "FIRST-RUN-MARKER" in log
        assert "SECOND-RUN-MARKER" in log

    def test_oversized_log_is_rolled(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every update appends here, so the file cannot grow without bound."""
        monkeypatch.setattr("keboola_agent_cli.update_runner.DEFERRED_UPDATE_LOG_MAX_BYTES", 64)
        log = tmp_path / "pending_update.log"
        log.write_text("x" * 500, encoding="utf-8")

        run = run_install((sys.executable, "-c", "print('AFTER-ROLL')"), timeout=30)

        assert "x" * 100 not in log.read_text(encoding="utf-8")
        assert "AFTER-ROLL" in run.output
