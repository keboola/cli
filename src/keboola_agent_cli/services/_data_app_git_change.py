"""Request body, validation and error mapping of ``data-app git-change``.

Contract: sandboxes-service ``POST /v2/apps/{id}/git-repo/change``. The
secrets of the request (password, SSH key) live only in the body that goes to
the service; nothing here puts them in a result or an error message.
"""

from __future__ import annotations

from typing import Any

from ..errors import ErrorCode, KeboolaApiError

CHANGE_TARGETS = ("external", "managed")
CHANGE_AUTH_TYPES = ("organization", "password", "sshKey", "none")

_CONFLICT_HINTS = {
    "openDrafts": ("The app has open drafts. Publish or delete them, then run git-change again."),
    "targetUnreachable": (
        "The target repository cannot be reached with the given URL and credentials."
    ),
    "branchNotFound": (
        "The branch does not exist in the target repository. Push it first, or pass "
        "--git-branch with an existing branch."
    ),
    "appBusy": (
        "The app stayed busy with another change after several tries. "
        "Wait a moment and run git-change again."
    ),
    "configurationChanged": (
        "The app configuration changed during the switch, again after several tries. "
        "Run git-change again."
    ),
    "configurationNotFound": "The configuration of the app does not exist in Storage.",
    "managedRepositoryNotFound": (
        "The managed repository of the app does not exist in the Git service. "
        "Switch the app to an external repository with --git-repo."
    ),
}
_FORBIDDEN_HINT = "git-change needs an admin Storage token whose role is not read-only."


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
        body["repository"] = repository
        auth = _auth_body(auth_type, username, password, ssh_key)
        if auth is not None:
            body["auth"] = auth
    for key, value in (("branch", branch), ("entrypoint", entrypoint)):
        if value is not None:
            body[key] = value
    return body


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


def map_change_error(exc: KeboolaApiError) -> KeboolaApiError:
    """Give a 403 and each 409 reason its own message; the server text stays at the end."""
    reason = exc.details.get("api_error_reason") if exc.details else None
    if exc.status_code == 403:
        hint = _FORBIDDEN_HINT
    elif exc.status_code == 409 and reason in _CONFLICT_HINTS:
        hint = _CONFLICT_HINTS[reason]
    else:
        return exc
    details = {
        key: value for key, value in (exc.details or {}).items() if key != "api_error_reason"
    }
    if reason:
        details["reason"] = reason
    return KeboolaApiError(
        message=f"{hint} ({exc.message})",
        status_code=exc.status_code,
        error_code=exc.error_code,
        retryable=False,
        details=details,
    )


def managed_deletion_warning() -> dict[str, str]:
    return {
        "code": "MANAGED_REPOSITORY_WILL_BE_DELETED",
        "message": (
            "The Keboola-managed repository will be deleted. Update every reference to it "
            "(local clones, remotes, CI, scripts) to the new repository."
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
        "next_step": f"kbagent data-app deploy --project {alias} --app-id {app_id} --wait",
        "message": (
            "Git repository changed. No code was copied and nothing was deployed; "
            "the running app keeps the old repository until you deploy."
        ),
    }


def dry_run_result(alias: str, app_id: str, body: dict[str, Any]) -> dict[str, Any]:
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
        "message": "Dry run -- nothing was sent. This is the request that would be made.",
    }
