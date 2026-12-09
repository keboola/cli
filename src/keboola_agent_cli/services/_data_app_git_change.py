"""Request body, validation and error mapping of ``data-app git-change``.

Contract: sandboxes-service ``POST /v2/apps/{id}/git-repo/change``. The
secrets of the request (password, SSH key) live only in the body that goes to
the service; nothing here puts them in a result or an error message.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from ..errors import ErrorCode, KeboolaApiError, request_outcome_unknown

CHANGE_TARGETS = ("external", "managed")
CHANGE_AUTH_TYPES = ("organization", "password", "sshKey", "none")

_CONFLICT_HINTS = {
    "openDrafts": "The app has open drafts. Publish or delete them, then run {command} again.",
    "targetUnreachable": (
        "The target repository cannot be reached with the given URL and credentials."
    ),
    "branchNotFound": (
        "The branch does not exist in the target repository. Push it first, or pass "
        "--git-branch with an existing branch."
    ),
    "appBusy": (
        "The app stayed busy with another change after several tries. "
        "Wait a moment and run {command} again."
    ),
    "configurationChanged": (
        "The app configuration changed during the switch, again after several tries. "
        "Run {command} again."
    ),
    "configurationNotFound": "The configuration of the app does not exist in Storage.",
    "managedRepositoryNotFound": (
        "The managed repository of the app does not exist in the Git service. "
        "Switch the app to an external repository with `data-app git-change --git-repo`."
    ),
}
_RUN_AGAIN_REASONS = ("appBusy", "configurationChanged")
_FORBIDDEN_HINT = (
    "{command} needs an admin Storage token whose role is not read-only. The same answer "
    "means that the token may not write to the branch of the app's configuration."
)
_AUTH_REQUIRED_TEXT = '"auth" is required'
_AUTH_REQUIRED_HINT = (
    "A new repository URL needs its authentication: --git-auth organization|none, or "
    "--git-username with one of --git-pat-file/--git-pat-env/--git-pat-stdin, or "
    "--git-ssh-key-file/--git-ssh-key-stdin."
)
_OUTCOME_UNKNOWN_HINT = (
    "The switch may be done. Run the same command again; `unchanged` means that it is done."
)


def _invalid(message: str) -> KeboolaApiError:
    return KeboolaApiError(
        message=message,
        status_code=0,
        error_code=ErrorCode.INVALID_ARGUMENT,
        retryable=False,
    )


def build_change_body(
    *,
    target: str,
    repository: str | None,
    branch: str | None,
    entrypoint: str | None,
    auth_type: str | None,
    username: str | None,
    password: str | None,
    ssh_key: str | None,
) -> dict[str, Any]:
    """Return the request body, or raise ``INVALID_ARGUMENT`` for a combination the API refuses."""
    if target not in CHANGE_TARGETS:
        raise _invalid(f"target must be one of {', '.join(CHANGE_TARGETS)} (got {target!r}).")
    if auth_type is not None and auth_type not in CHANGE_AUTH_TYPES:
        raise _invalid(f"auth type must be one of {', '.join(CHANGE_AUTH_TYPES)}.")
    has_credentials = any(value is not None for value in (username, password, ssh_key))
    body: dict[str, Any] = {"target": target}
    if target == "managed":
        if repository is not None or auth_type is not None or has_credentials:
            raise _invalid("A managed target takes no repository URL and no authentication.")
    else:
        if not repository:
            raise _invalid("An external target needs a repository URL.")
        _refuse_credentials_in_url(repository)
        body["repository"] = repository
        auth = _auth_body(auth_type, username, password, ssh_key)
        if auth is not None:
            body["auth"] = auth
    for key, value in (("branch", branch), ("entrypoint", entrypoint)):
        if value is not None:
            body[key] = value
    return body


def _refuse_credentials_in_url(repository: str) -> None:
    """Refuse user information before the URL can reach a prompt or an output.

    An SSH URL needs its user name; in an HTTP URL the user name can be the token.
    """
    if "://" not in repository:
        user_info = repository.rpartition("@")[0]
        has_credentials = ":" in user_info
    else:
        try:
            parts = urlsplit(repository)
        except ValueError:
            raise _invalid("The repository URL is not a valid URL.") from None
        has_credentials = parts.password is not None or (
            parts.scheme != "ssh" and parts.username is not None
        )
    if has_credentials:
        raise _invalid(
            "The repository URL carries credentials. Remove them from the URL and pass "
            "--git-username with --git-pat-file/--git-pat-env/--git-pat-stdin."
        )


def _auth_body(
    auth_type: str | None, username: str | None, password: str | None, ssh_key: str | None
) -> dict[str, Any] | None:
    if auth_type is None:
        if any(value is not None for value in (username, password, ssh_key)):
            raise _invalid("Credentials need an authentication type.")
        return None
    if auth_type == "password":
        if not username or not password or ssh_key is not None:
            raise _invalid("Password authentication takes a username and a password only.")
        return {"type": "password", "username": username, "password": password}
    if auth_type == "sshKey":
        if not ssh_key or username is not None or password is not None:
            raise _invalid("SSH key authentication takes an SSH key only.")
        return {"type": "sshKey", "sshKey": ssh_key}
    if any(value is not None for value in (username, password, ssh_key)):
        raise _invalid(f"Authentication type {auth_type!r} takes no credentials.")
    return {"type": auth_type}


def map_change_error(
    exc: KeboolaApiError,
    *,
    command: str = "git-change",
    warnings: list[dict[str, str]] | None = None,
) -> KeboolaApiError:
    """Say what the user can do next; the server text stays at the end."""
    details = dict(exc.details or {})
    reason = details.pop("api_error_reason", None)
    retryable = False
    if request_outcome_unknown(exc):
        hint = " ".join([_OUTCOME_UNKNOWN_HINT, *(w["message"] for w in warnings or [])])
        details |= {"outcome_unknown": True, "warnings": warnings or []}
        # The generic note of the HTTP layer says to check the state before a repeat.
        cause = exc.message.split(" POST is not idempotent")[0]
    else:
        cause = exc.message
        if exc.status_code == 403:
            hint = _FORBIDDEN_HINT.format(command=command)
        elif exc.status_code == 400 and _AUTH_REQUIRED_TEXT in exc.message:
            hint = _AUTH_REQUIRED_HINT
        elif exc.status_code == 409 and reason in _CONFLICT_HINTS:
            hint = _CONFLICT_HINTS[reason].format(command=command)
            retryable = reason in _RUN_AGAIN_REASONS
        else:
            return exc
    if reason:
        details["reason"] = reason
    return KeboolaApiError(
        message=f"{hint} ({cause})",
        status_code=exc.status_code,
        error_code=exc.error_code,
        retryable=retryable,
        details=details,
    )


def managed_deletion_warning() -> dict[str, str]:
    return {
        "code": "MANAGED_REPOSITORY_WILL_BE_DELETED",
        "message": (
            "The Keboola-managed repository will be deleted and its credentials stop working "
            "at once. Update every reference to it (local clones, remotes, CI, scripts) to the "
            "new repository."
        ),
    }


def change_result(
    alias: str,
    app_id: str,
    raw: dict[str, Any] | None,
    warnings: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Map the API answer (``None`` for 204) to the snake_case result of the command."""
    if raw is None:
        return {
            "project_alias": alias,
            "app_id": app_id,
            "status": "unchanged",
            "warnings": [],
            "message": "Nothing changed: the app already uses this Git repository setting.",
        }
    return {
        "project_alias": alias,
        "app_id": app_id,
        "status": "changed",
        "warnings": warnings or [],
        "https_url": raw.get("httpsUrl"),
        "ssh_url": raw.get("sshUrl"),
        "is_managed_git_repo": bool(raw.get("isManagedGitRepo", False)),
        "branch": raw.get("branch"),
        "git_auth": raw.get("authType"),
        "config_version": str(raw.get("configVersion", "") or ""),
        "deploy_required": True,
        "next_step": deploy_command(alias, app_id, str(raw.get("configVersion", "") or "")),
        "message": (
            "Git repository changed. No code was copied and nothing was deployed; "
            "the running app keeps the old repository until you deploy."
        ),
    }


def deploy_command(
    alias: str, app_id: str, config_version: str | None, branch_id: int | None = None
) -> str:
    """Without a version, ``data-app deploy`` reads the latest one of ``--branch``."""
    command = f"kbagent data-app deploy --project {alias} --app-id {app_id}"
    if config_version:
        command += f" --config-version {config_version}"
    elif branch_id is not None:
        command += f" --branch {branch_id}"
    return f"{command} --wait"


def dry_run_result(
    alias: str, app_id: str, body: dict[str, Any], warnings: list[dict[str, str]]
) -> dict[str, Any]:
    """The request that would be sent, with the password and the SSH key masked."""
    request = dict(body)
    if "auth" in request:
        request["auth"] = {
            key: "***" if key in ("password", "sshKey") else value
            for key, value in request["auth"].items()
        }
    return {
        "project_alias": alias,
        "app_id": app_id,
        "status": "dry_run",
        "dry_run": True,
        "request": request,
        "warnings": warnings,
        "message": "Dry run -- nothing was changed. This is the request that would be made.",
    }
