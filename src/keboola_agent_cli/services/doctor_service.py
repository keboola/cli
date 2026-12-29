"""Doctor service - health check logic for CLI configuration and connectivity.

Runs checks for:
1. Config file existence and permissions (0600)
2. Config file valid JSON and parseable
3. Token verification for each project (API call with response time)
4. CLI version
...
10. Optional, only with ``--check skipped-selects``: SQL transformation
    statements the runtime skips as a SELECT (one config listing per SQL
    transformation component and connected project). Without it, a ``skip``
    entry names the command.

Extracted from commands/doctor.py to respect the 3-layer architecture.
"""

import json
import os
import stat
import time
from enum import StrEnum
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from .. import __version__
from ..config_store import ConfigStore
from ..constants import ENV_CONVERSATION_ID, ENV_PROJECT_ALIAS
from ..errors import KeboolaApiError
from ..models import AppConfig
from ..permissions import (
    UNMATCHED_PATTERN_HINT,
    find_inert_patterns,
    find_legacy_patterns,
)
from .base import ClientFactory, make_client_factory
from .project_service import AUTH_MODE_STATIC, auth_mode_of

# Cap on how many offending items a single check names inline; the rest are
# summarised as "+N more" and the full list travels in `details` for --json.
_MAX_LISTED_TASKS = 5
AGENTS_FILENAME = "agents.json"


class OptionalCheck(StrEnum):
    """A doctor check that runs only when asked for (``doctor --check NAME``).

    These read more than the CLI setup (every SQL transformation of every
    project), so a plain ``doctor`` stays fast. Instead it lists each one as a
    ``skip`` entry with ``optional: true`` and the exact command to run it, so
    the caller -- often an AI agent -- learns what can be checked and how.
    """

    SKIPPED_SELECTS = "skipped-selects"


# What each optional check looks for, shown in the skip entry of a plain doctor.
OPTIONAL_CHECK_PURPOSE: dict[OptionalCheck, str] = {
    OptionalCheck.SKIPPED_SELECTS: (
        "SQL transformation statements that start with SELECT and therefore never run, "
        "including data checks (SELECT ... 1/0) that stopped jobs only until Snowflake "
        "transformation 1.7.1. Reads every Snowflake/BigQuery SQL transformation of each "
        "connected project."
    ),
}


class DoctorService:
    """Business logic for health checks.

    Accepts ConfigStore and client_factory via DI for easy testing with mocks.
    """

    def __init__(
        self,
        config_store: ConfigStore,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self._config_store = config_store
        self._client_factory = client_factory or make_client_factory(config_store)

    def run_checks(self, optional_checks: tuple[OptionalCheck, ...] = ()) -> dict[str, Any]:
        """Run all health checks and return structured results.

        Args:
            optional_checks: The optional checks to run as well. Each optional
                check not named here is listed as a ``skip`` entry that says
                how to run it.

        Returns:
            Dict with 'checks' list and 'summary' dict.
        """
        all_checks: list[dict[str, Any]] = []

        # Check 0: Config source (local vs global)
        source_check = self._check_config_source()
        all_checks.append(source_check)

        # Check 1: Config file exists with correct permissions
        file_check = self._check_config_file()
        all_checks.append(file_check)

        # Check 2: Config file is valid JSON and parseable
        valid_check, config = self._check_config_valid()
        all_checks.append(valid_check)

        # Check 3: Project connectivity
        connectivity_checks = self._check_connectivity(config)
        all_checks.extend(connectivity_checks)

        # Check 4: CLI version
        version_check = self._check_version()
        all_checks.append(version_check)

        # Check 5: Conversation ID
        conversation_check = self._check_conversation_id()
        all_checks.append(conversation_check)

        # Check 6: Claude Code plugin installation
        plugin_check = self._check_claude_plugin()
        all_checks.append(plugin_check)

        # Check 7: Plaintext #-secrets in synced configs (issue #378)
        sync_secret_check = self._check_sync_secrets()
        all_checks.append(sync_secret_check)

        # Check 8: scheduled tasks still using the removed mcp_tool action
        mcp_tool_task_check = self._check_mcp_tool_tasks()
        all_checks.append(mcp_tool_task_check)

        # Check 9: persisted permission patterns that can no longer match
        inert_patterns_check = self._check_inert_permission_patterns(config)
        all_checks.append(inert_patterns_check)

        # Check 10: projects still connected with a legacy static token
        legacy_token_check = self._check_legacy_token_projects(config)
        all_checks.append(legacy_token_check)

        # Check 11 (optional): SQL transformation statements skipped as a SELECT
        if OptionalCheck.SKIPPED_SELECTS in optional_checks:
            all_checks.append(self._check_skipped_selects(config, connectivity_checks))
        else:
            all_checks.append(_optional_check_not_run(OptionalCheck.SKIPPED_SELECTS))

        # Build summary
        total = len(all_checks)
        passed = sum(1 for c in all_checks if c["status"] == "pass")
        failed = sum(1 for c in all_checks if c["status"] == "fail")
        warnings = sum(1 for c in all_checks if c["status"] == "warn")
        skipped = sum(1 for c in all_checks if c["status"] == "skip")

        return {
            "checks": all_checks,
            "summary": {
                "total": total,
                "passed": passed,
                "failed": failed,
                "warnings": warnings,
                "skipped": skipped,
                "healthy": failed == 0,
            },
        }

    def _check_sync_secrets(self) -> dict[str, Any]:
        """Check 7: flag plaintext ``#``-secrets in synced configs (issue #378).

        Only meaningful inside a sync working tree (a directory containing
        ``.keboola/manifest.json``); skipped otherwise. Read-only -- filesystem
        and manifest only, no API call. An in-sync config whose ``#``-secret is
        still plaintext means the remote holds it unencrypted.
        """
        # Local import: sync_service is heavy and most doctor runs are not in a
        # sync tree, so keep it off the cold-start path.
        from .sync_service import scan_synced_plaintext_secrets

        cwd = Path.cwd()
        if not (cwd / ".keboola" / "manifest.json").exists():
            return {
                "check": "sync_secrets",
                "name": "Synced config secrets",
                "status": "skip",
                "message": "Not a sync working tree (no .keboola/manifest.json in current dir).",
            }

        try:
            warnings = scan_synced_plaintext_secrets(cwd)
        except Exception as exc:
            return {
                "check": "sync_secrets",
                "name": "Synced config secrets",
                "status": "warn",
                "message": f"Could not scan synced configs for plaintext secrets: {exc}",
            }

        if not warnings:
            return {
                "check": "sync_secrets",
                "name": "Synced config secrets",
                "status": "pass",
                "message": "No plaintext #-secrets in synced configs.",
            }

        shown = ", ".join(w["path"] for w in warnings[:5])
        more = f" (+{len(warnings) - 5} more)" if len(warnings) > 5 else ""
        return {
            "check": "sync_secrets",
            "name": "Synced config secrets",
            "status": "warn",
            "message": (
                f"{len(warnings)} synced config(s) hold #-secrets in PLAINTEXT (issue #378): "
                f"{shown}{more}. Re-push on kbagent >=0.54.0 to encrypt, then ROTATE the "
                f"credential -- config version history keeps the old plaintext."
            ),
        }

    def _check_mcp_tool_tasks(self) -> dict[str, Any]:
        """Check 8: flag scheduled tasks that still use the REMOVED MCP passthrough.

        ``agent --type mcp_tool`` was removed in the version named by
        :data:`REMOVED_IN_VERSION` (epic #390 phase 3). Such a task still
        round-trips through ``agents.json`` -- so it is not silently deleted --
        but it no longer runs: every firing is persisted as an errored run.
        Because it runs unattended, nobody is present to see that; this check is
        the standing reminder in the one command people run when something feels
        off. Read-only: filesystem only, no API call.
        """
        # Local import: keeps the server package off the doctor cold-start path.
        from ..server.agents_store import REMOVED_IN_VERSION, AgentStore

        agents_path = self._config_store.config_dir / AGENTS_FILENAME
        if not agents_path.exists():
            return {
                "check": "mcp_tool_tasks",
                "name": "Removed mcp_tool agent tasks",
                "status": "skip",
                "message": f"No {AGENTS_FILENAME} in the config dir -- no agent tasks registered.",
            }

        # AgentStore.load_tasks() is deliberately forgiving -- it swallows a
        # corrupt file and an invalid entry alike and returns whatever it could
        # parse. That is right for the scheduler (one bad entry must not stop
        # the rest) and wrong for a health check: "0 tasks" from an unreadable
        # file would render as a clean bill of health for someone whose
        # soon-to-break tasks we simply could not see. So read the raw file
        # ourselves and report what we could NOT account for.
        try:
            raw = json.loads(agents_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "check": "mcp_tool_tasks",
                "name": "Removed mcp_tool agent tasks",
                "status": "warn",
                "message": (
                    f"Could not read {AGENTS_FILENAME} ({exc}), so tasks using the "
                    f"removed 'mcp_tool' action could not be checked. Fix the file to "
                    f"find out whether any need migrating."
                ),
            }
        if not isinstance(raw, list):
            return {
                "check": "mcp_tool_tasks",
                "name": "Removed mcp_tool agent tasks",
                "status": "warn",
                "message": (
                    f"{AGENTS_FILENAME} is not a JSON list, so it holds no usable tasks and "
                    f"none could be checked for the removed 'mcp_tool' action."
                ),
            }

        tasks = AgentStore(config_dir=self._config_store.config_dir).load_tasks()
        unreadable = len(raw) - len(tasks)

        affected = [t for t in tasks if getattr(t.action, "type", None) == "mcp_tool"]
        if not affected:
            if unreadable > 0:
                return {
                    "check": "mcp_tool_tasks",
                    "name": "Removed mcp_tool agent tasks",
                    "status": "warn",
                    "message": (
                        f"{unreadable} of {len(raw)} entries in {AGENTS_FILENAME} could not be "
                        f"parsed and were skipped, so they could not be checked for the "
                        f"removed 'mcp_tool' action. The {len(tasks)} readable task(s) are "
                        f"clean."
                    ),
                }
            return {
                "check": "mcp_tool_tasks",
                "name": "Removed mcp_tool agent tasks",
                "status": "pass",
                "message": f"No tasks use the removed 'mcp_tool' action ({len(tasks)} checked).",
            }

        shown = ", ".join(
            f"{t.id} ({t.action.params.get('tool', '?')})" for t in affected[:_MAX_LISTED_TASKS]
        )
        more = (
            f" (+{len(affected) - _MAX_LISTED_TASKS} more)"
            if len(affected) > _MAX_LISTED_TASKS
            else ""
        )
        return {
            "check": "mcp_tool_tasks",
            "name": "Removed mcp_tool agent tasks",
            "status": "fail",
            "message": (
                f"{len(affected)} scheduled task(s) use the REMOVED 'mcp_tool' action "
                f"(removed in v{REMOVED_IN_VERSION}) and NO LONGER RUN: {shown}{more}. "
                f"Recreate each with --type cli_command -- see docs/mcp-migration.md."
            ),
            "details": {
                "removed_in": REMOVED_IN_VERSION,
                "tasks": [
                    {
                        "id": t.id,
                        "name": t.name,
                        "tool": t.action.params.get("tool"),
                        "cron": None if t.manual else t.cron,
                        "enabled": t.enabled,
                    }
                    for t in affected
                ],
            },
        }

    @staticmethod
    def _check_inert_permission_patterns(config: AppConfig | None) -> dict[str, Any]:
        """Check 9: flag persisted permission patterns that can never match.

        Generalized (issue #688): any pattern matching zero known operations is
        flagged, not only the retired ``tool:`` namespace -- ``permissions set``
        now rejects such patterns at write time, but a policy persisted before
        that gate existed can still carry dead rules of either kind. WARN rather
        than FAIL -- the policy is still enforced, it is just narrower than its
        author intended. Read-only: config.json only, no API call.
        """
        policy = config.permissions if config is not None else None
        if policy is None:
            return {
                "check": "inert_permission_patterns",
                "name": "Inert permission patterns",
                "status": "skip",
                "message": "No persisted permission policy in config.json.",
            }

        inert = find_inert_patterns(policy)
        legacy = find_legacy_patterns(policy)
        if legacy:
            renames = ", ".join(f"'{old}' -> '{new}'" for old, new in legacy.items())
            return {
                "check": "inert_permission_patterns",
                "name": "Inert permission patterns",
                "status": "warn",
                "message": (
                    f"The persisted permission policy uses 1.5.0 beta operation names ({renames}); "
                    "they still apply under the new name. Set the policy again with the new names."
                    + (f" Also inert: {', '.join(inert)}." if inert else "")
                ),
                "details": {"mode": policy.mode, "patterns": inert, "legacy_patterns": legacy},
            }
        if not inert:
            return {
                "check": "inert_permission_patterns",
                "name": "Inert permission patterns",
                "status": "pass",
                "message": "No inert patterns in the persisted permission policy.",
            }

        return {
            "check": "inert_permission_patterns",
            "name": "Inert permission patterns",
            "status": "warn",
            "message": (
                f"{len(inert)} pattern(s) in the persisted permission policy match no known "
                f"operation: {', '.join(inert)}. {UNMATCHED_PATTERN_HINT}"
            ),
            "details": {"mode": policy.mode, "patterns": inert},
        }

    @staticmethod
    def _check_legacy_token_projects(config: AppConfig | None) -> dict[str, Any]:
        """Check 10: flag projects still connected with a legacy static token.

        ``auth login`` (PKCE browser login) is the primary way to connect a
        project; a static Storage API token still works, but token input on
        ``project add`` / ``project edit`` is deprecated and will require
        ``--legacy-token`` in a future release. Informational WARN, not a
        failure: the token is valid and every command works with it.
        Read-only: config.json only, no API call.
        """
        if config is None or not config.projects:
            return {
                "check": "legacy_token_projects",
                "name": "Legacy token projects",
                "status": "skip",
                "message": "No projects configured.",
            }

        legacy = sorted(
            alias
            for alias, project in config.projects.items()
            if alias != ENV_PROJECT_ALIAS and auth_mode_of(project.token) == AUTH_MODE_STATIC
        )
        if not legacy:
            return {
                "check": "legacy_token_projects",
                "name": "Legacy token projects",
                "status": "pass",
                "message": "No project uses a legacy Storage API token (all are browser-login sessions).",
            }

        shown = ", ".join(legacy[:_MAX_LISTED_TASKS])
        more = (
            f" (+{len(legacy) - _MAX_LISTED_TASKS} more)" if len(legacy) > _MAX_LISTED_TASKS else ""
        )
        return {
            "check": "legacy_token_projects",
            "name": "Legacy token projects",
            "status": "warn",
            "message": (
                f"{len(legacy)} project(s) still use a legacy Storage API token: {shown}{more}. "
                "Consider 'kbagent auth login --stack URL --register-projects' to re-register "
                "them with a browser login; token input on 'project add' / 'project edit' "
                "will require --legacy-token in a future release."
            ),
            "details": {"aliases": legacy},
        }

    def _check_config_source(self) -> dict[str, Any]:
        """Check 0: Report which config source is active."""
        return {
            "check": "config_source",
            "name": "Config source",
            "status": "pass",
            "message": f"Using {self._config_store.source} config at {self._config_store.config_path}",
        }

    def _check_config_file(self) -> dict[str, Any]:
        """Check 1: Config file exists and has correct permissions (0600).

        Returns:
            Dict with check name, status (pass/fail/warn), and message.
        """
        config_path = self._config_store.config_path

        if not config_path.exists():
            return {
                "check": "config_file",
                "name": "Config file",
                "status": "warn",
                "message": f"Config file not found at {config_path}. Run 'kbagent project add' to create it.",
            }

        # POSIX only, and enforced as such -- the comment used to say "Unix only"
        # while the code ran everywhere. Windows reports 0o666 for any writable
        # file no matter how the ACL actually reads, so this check warned every
        # Windows user about permissions they had no way to "fix". Access there
        # is governed by the profile ACL, not by mode bits; same reasoning as
        # `auth/state_store.py::_fix_permissions_if_needed`.
        if os.name == "nt":
            return {
                "check": "config_file",
                "name": "Config file",
                "status": "pass",
                "message": f"Config file exists at {config_path} (POSIX mode bits not checked on Windows).",
            }

        try:
            file_stat = os.stat(config_path)
            mode = stat.S_IMODE(file_stat.st_mode)
            if mode != 0o600:
                return {
                    "check": "config_file",
                    "name": "Config file",
                    "status": "warn",
                    "message": f"Config file exists at {config_path} but has permissions {oct(mode)} (expected 0o600).",
                }
        except OSError:
            # On platforms where permission checking is not reliable
            pass

        return {
            "check": "config_file",
            "name": "Config file",
            "status": "pass",
            "message": f"Config file exists at {config_path} with correct permissions.",
        }

    def _check_config_valid(self) -> tuple[dict[str, Any], AppConfig | None]:
        """Check 2: Config file is valid JSON and parseable.

        Returns:
            Tuple of (check result dict, parsed AppConfig or None on failure).
        """
        config_path = self._config_store.config_path

        if not config_path.exists():
            return {
                "check": "config_valid",
                "name": "Config parseable",
                "status": "skip",
                "message": "No config file to validate.",
            }, None

        try:
            raw = config_path.read_text(encoding="utf-8")
        except OSError as exc:
            return {
                "check": "config_valid",
                "name": "Config parseable",
                "status": "fail",
                "message": f"Cannot read config file: {exc}",
            }, None

        try:
            json.loads(raw)
        except json.JSONDecodeError as exc:
            return {
                "check": "config_valid",
                "name": "Config parseable",
                "status": "fail",
                "message": f"Config file is not valid JSON: {exc}",
            }, None

        try:
            config = self._config_store.load()
        except Exception as exc:
            return {
                "check": "config_valid",
                "name": "Config parseable",
                "status": "fail",
                "message": f"Config file has invalid structure: {exc}",
            }, None

        project_count = len(config.projects)
        return {
            "check": "config_valid",
            "name": "Config parseable",
            "status": "pass",
            "message": f"Config file is valid JSON with {project_count} project(s).",
        }, config

    def _check_connectivity(
        self,
        config: AppConfig | None,
    ) -> list[dict[str, Any]]:
        """Check 3: For each project, verify token via API call.

        Returns:
            List of check result dicts, one per project.
        """
        if config is None or not config.projects:
            return [
                {
                    "check": "connectivity",
                    "name": "Project connectivity",
                    "status": "skip",
                    "message": "No projects configured.",
                }
            ]

        results = []
        for alias, project in config.projects.items():
            client = self._client_factory(project.stack_url, project.token)
            start_time = time.monotonic()
            try:
                token_info = client.verify_token()
                elapsed = time.monotonic() - start_time
                results.append(
                    {
                        "check": "connectivity",
                        "name": f"Project '{alias}'",
                        "status": "pass",
                        "message": (
                            f"Connected to {project.stack_url} "
                            f"(project: {token_info.project_name}, id: {token_info.project_id}) "
                            f"in {round(elapsed * 1000)}ms"
                        ),
                        "alias": alias,
                        "response_time_ms": round(elapsed * 1000),
                    }
                )
            except KeboolaApiError as exc:
                elapsed = time.monotonic() - start_time
                results.append(
                    {
                        "check": "connectivity",
                        "name": f"Project '{alias}'",
                        "status": "fail",
                        "message": f"Failed: {exc.message}",
                        "alias": alias,
                        "error_code": exc.error_code,
                        "response_time_ms": round(elapsed * 1000),
                    }
                )
            finally:
                client.close()

        return results

    def _check_skipped_selects(
        self,
        config: AppConfig | None,
        connectivity_checks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Check 10: SQL statements the Snowflake / BigQuery runtime never runs.

        A ``script[]`` statement that starts with SELECT is skipped without an
        error, so a data check written as ``SELECT ... 1/0`` never stops the job.
        Snowflake transformation 1.7.1 (keboola/snowflake-transformation#42)
        made this independent of formatting: a check with a comment above it ran
        until then and is skipped since. ``ran_before_fix`` marks those.

        One config listing per component and project that passed the
        connectivity check; production branch only. A listing that fails is
        reported, the other projects are still checked.
        """
        from ..sync.sql_select_skip import SELECT_SKIPPING_COMPONENTS, skipped_selects_in_configs

        name = "Skipped SELECT statements"
        connected = [c["alias"] for c in connectivity_checks if c.get("status") == "pass"]
        if config is None or not connected:
            return {
                "check": "skipped_selects",
                "name": name,
                "status": "skip",
                "optional": True,
                "message": "No connected project to check.",
            }

        findings: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for alias in connected:
            project = config.projects[alias]
            client = self._client_factory(project.stack_url, project.token)
            try:
                for component_id in sorted(SELECT_SKIPPING_COMPONENTS):
                    try:
                        configs = client.list_component_configs(component_id)
                    except KeboolaApiError as exc:
                        errors.append(
                            {
                                "project_alias": alias,
                                "component_id": component_id,
                                "error_code": exc.error_code,
                                "message": exc.message,
                            }
                        )
                        continue
                    for finding in skipped_selects_in_configs(component_id, configs):
                        findings.append({"project_alias": alias, **finding})
            finally:
                client.close()

        details = {"statements": findings, "errors": errors}
        if not findings:
            status = "warn" if errors else "pass"
            unread = f" {len(errors)} listing(s) could not be read." if errors else ""
            return {
                "check": "skipped_selects",
                "name": name,
                "status": status,
                "optional": True,
                "message": (
                    f"No SQL transformation statement starts with SELECT in "
                    f"{len(connected)} project(s).{unread}"
                ),
                "details": details,
            }

        configs_hit = {(f["project_alias"], f["component_id"], f["config_id"]) for f in findings}
        changed = [f for f in findings if f["ran_before_fix"]]
        shown = ", ".join(
            f"{f['project_alias']}/{f['config_id']} ({f['config_name']})"
            for f in (changed or findings)[:_MAX_LISTED_TASKS]
        )
        changed_note = (
            f" {len(changed)} of them have a comment or whitespace before SELECT: they ran "
            f"until Snowflake transformation 1.7.1 and are skipped since, so a data check "
            f"written that way no longer stops the job."
            if changed
            else ""
        )
        return {
            "check": "skipped_selects",
            "name": name,
            "status": "warn",
            "optional": True,
            "message": (
                f"{len(findings)} statement(s) in {len(configs_hit)} SQL transformation(s) "
                f"start with SELECT, so the runtime skips them without running them."
                f"{changed_note} For example: {shown}. To stop a job on purpose use "
                f"SET ABORT_TRANSFORMATION; see the kbagent skill reference "
                f"transformation-workflow.md."
            ),
            "details": details,
        }

    @staticmethod
    def _check_version() -> dict[str, Any]:
        """Check 4: CLI version information.

        Returns:
            Check result dict with the current CLI version.
        """
        return {
            "check": "version",
            "name": "CLI version",
            "status": "pass",
            "message": f"kbagent v{__version__}",
        }

    @staticmethod
    def _check_conversation_id() -> dict[str, Any]:
        """Check 5: Conversation ID env var is set.

        Returns:
            Check result dict with warn if not set, pass if set.
        """
        conversation_id = os.environ.get(ENV_CONVERSATION_ID, "")
        if not conversation_id:
            return {
                "check": "conversation_id",
                "name": "Conversation ID",
                "status": "warn",
                "message": (
                    f"{ENV_CONVERSATION_ID} not set. "
                    "API requests will not include X-Conversation-ID header."
                ),
            }
        return {
            "check": "conversation_id",
            "name": "Conversation ID",
            "status": "pass",
            "message": f"X-Conversation-ID: {conversation_id}",
        }

    @staticmethod
    def _check_claude_plugin() -> dict[str, Any]:
        """Check 6: Claude Code plugin installation.

        Detects whether the kbagent Claude Code plugin is installed under
        ``~/.claude/plugins/cache/``, from either marketplace: the current
        one (``keboola-claude-kit``, published from keboola/ai-kit) or this
        repo's deprecated ``keboola-agent-cli`` shim. Emits a 'skip' if
        Claude Code is not detected at all on the host; 'warn' with
        copy-pasteable install commands if Claude Code is present but the
        plugin is missing; 'pass' with the installed version otherwise --
        plus a reinstall-from-ai-kit note when the copy came from the shim.

        With BOTH marketplaces installed, every cached version dir under both
        is considered and the NEWEST one wins by PEP 440 ordering, whichever
        marketplace it sits under. The reported version, path, marketplace
        name, drift hint and migration note therefore all describe the same
        copy -- a newest-copy-under-the-shim install gets the migration note,
        and the drift hint names the marketplace it should be updated from.

        Intentionally does NOT auto-fix: Claude Code's plugin install flow
        goes through the user's in-session ``/plugin`` commands, which a
        background CLI cannot invoke. The most we can do is surface the
        gap and show the exact commands to run.

        This check recognizes only Claude Code's on-disk cache layout
        (``~/.claude/plugins/cache/...``); it cannot see plugin installs
        made by other clients of the same marketplace, e.g. Cursor. The
        plugin itself is optional -- ``kbagent context`` is the
        client-agnostic substitute that teaches any agent the full CLI
        surface without a plugin install at all.
        """
        claude_home = Path.home() / ".claude"
        if not claude_home.is_dir():
            return {
                "check": "claude_plugin",
                "name": "Claude Code plugin",
                "status": "skip",
                "message": (
                    "Claude Code not detected (~/.claude/ absent). "
                    "Install instructions: https://github.com/keboola/cli#claude-code-plugin "
                    "This check only covers Claude Code -- other clients (e.g. Cursor) install "
                    "the same marketplace plugin elsewhere and are not detectable here. The "
                    "plugin is optional: `kbagent context` teaches any agent the full CLI "
                    "surface without it."
                ),
            }

        # Claude Code caches each plugin version under its own subdir
        # (~/.claude/plugins/cache/<marketplace>/<plugin>/<version>/), so the
        # marketplace the user installed FROM is visible in the path. Two
        # marketplaces can ship this plugin: the current one
        # (`keboola-claude-kit`, published from keboola/ai-kit) and the legacy
        # one (`keboola-agent-cli`, this repo's own deprecated shim). An install
        # from the shim still works and still passes, it just earns a migration
        # note.
        #
        # Collect version dirs from EVERY marketplace dir that exists rather than
        # stopping at the first one that holds any: a user who installed from both
        # keeps two independent copies, and the one worth reporting is the NEWEST,
        # whichever marketplace it came from. Short-circuiting on the first hit
        # meant that while ai-kit trails a cli release -- with a newer copy under
        # the legacy dir -- doctor reported the OLDER `keboola-claude-kit` copy,
        # suppressed the migration note, and aimed the drift hint at a path the
        # user was not actually running.
        cache_root = claude_home / "plugins" / "cache"
        marketplaces: tuple[tuple[str, bool], ...] = (
            ("keboola-claude-kit", False),
            ("keboola-agent-cli", True),
        )
        # (version dir, came-from-the-legacy-marketplace)
        candidates: list[tuple[Path, bool]] = []
        for marketplace, is_legacy in marketplaces:
            plugin_root = cache_root / marketplace / "kbagent"
            if not plugin_root.is_dir():
                continue
            candidates.extend((p, is_legacy) for p in plugin_root.iterdir() if p.is_dir())

        if not candidates:
            return {
                "check": "claude_plugin",
                "name": "Claude Code plugin",
                "status": "warn",
                "message": (
                    "kbagent Claude Code plugin not installed. In Claude Code, run:\n"
                    "  /plugin marketplace add keboola/ai-kit\n"
                    "  /plugin install kbagent@keboola-claude-kit\n"
                    "This enables the /keboola slash command and the "
                    "keboola-expert specialist subagent. "
                    "This check only covers Claude Code -- if you installed the plugin "
                    "from another client (e.g. Cursor) that install is not detectable here. "
                    "The plugin is optional: `kbagent context` teaches any agent the full "
                    "CLI surface without it."
                ),
            }

        # Newest cached version across every marketplace dir, so the reported
        # version, the path, the drift hint and the migration note all describe
        # the SAME copy. Ordered by PEP 440 (`packaging.version`, as
        # version_service does) rather than by dir name: a plain string compare
        # sorts "0.100.0" below "0.90.0", which would report a stale copy as the
        # newest exactly once the minor version rolls past 99. Unparseable names
        # sort below every real version but stay eligible, so a hand-made dir
        # never hides a real install. Ties -- the same version cached under both
        # marketplaces -- resolve to the current marketplace: same code, no
        # reason to nag about the shim.
        latest, from_legacy_marketplace = max(
            candidates,
            key=lambda c: (DoctorService._plugin_version_sort_key(c[0].name), not c[1]),
        )
        plugin_version = latest.name
        manifest = latest / ".claude-plugin" / "plugin.json"
        if manifest.is_file():
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                plugin_version = data.get("version", plugin_version)
            except (OSError, json.JSONDecodeError):
                pass

        # cache/<marketplace>/kbagent/<version> -- name the marketplace the
        # REPORTED copy came from, so a user with both installs can tell which of
        # the two the rest of this message is talking about.
        marketplace_name = latest.parent.parent.name

        cli_version = __version__
        # Qualify the update command with the marketplace of the reported copy:
        # with both marketplaces installed a bare `/plugin update kbagent` is
        # ambiguous, and the whole point of the hint is to name the copy that is
        # actually behind.
        drift = (
            ""
            if plugin_version == cli_version
            else (
                f" (CLI is v{cli_version} -- run "
                f"`/plugin update kbagent@{marketplace_name}` in Claude Code to sync)"
            )
        )
        # Installed from this repo's deprecated marketplace shim: still a pass (it
        # keeps working and keeps updating), but the shim's entry goes away in a few
        # releases, so say so now while there is time to move.
        migration = (
            ""
            if not from_legacy_marketplace
            else (
                " -- installed from the deprecated keboola-agent-cli marketplace; "
                "reinstall from keboola/ai-kit: /plugin marketplace add keboola/ai-kit "
                "then /plugin install kbagent@keboola-claude-kit"
            )
        )
        return {
            "check": "claude_plugin",
            "name": "Claude Code plugin",
            "status": "pass",
            "message": (
                f"kbagent plugin v{plugin_version} installed at {latest} "
                f"(from the {marketplace_name} marketplace){drift}{migration}"
            ),
            "plugin_path": str(latest),
            "plugin_version": plugin_version,
            "plugin_marketplace": marketplace_name,
        }

    @staticmethod
    def _plugin_version_sort_key(name: str) -> tuple[int, Version | None, str]:
        """PEP 440 sort key for a Claude Code plugin cache dir name.

        Claude Code names each cached version dir after the version it holds, so
        picking the newest install means ordering those names. Plain string
        ordering gets it wrong across a digit-count change ("0.100.0" < "0.90.0"),
        which matters as soon as two marketplaces are compared against each other.

        Returns:
            ``(1, Version, "")`` for a PEP 440-parseable name, ordering by
            version; ``(0, None, name)`` for anything else, which sorts below
            every real version but is still eligible to be picked (a lone
            unparseable dir is better reported than treated as no install).
        """
        try:
            return (1, Version(name.lstrip("v")), "")
        except InvalidVersion:
            return (0, None, name)


def _optional_check_not_run(check: OptionalCheck) -> dict[str, Any]:
    """The ``skip`` entry a plain doctor shows for an optional check."""
    command = f"kbagent doctor --check {check.value}"
    return {
        "check": check.value.replace("-", "_"),
        "name": f"Optional check '{check.value}'",
        "status": "skip",
        "optional": True,
        "command": command,
        "message": f"Not run. Checks {OPTIONAL_CHECK_PURPOSE[check]} Run: {command}",
    }
