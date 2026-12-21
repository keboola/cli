"""Validation, blocker mapping and secret scrubbing for ``data-app git-check``.

Contract: read-only pre-check of ``data-app git-change``. Calls
``GET /v2/apps/{id}/drafts`` (when an app is given) and ``POST /git/repository``
(for external targets), reporting every blocker at once. Secrets (password,
SSH key) are sent once to ``POST /git/repository`` and scrubbed from any
returned or raised message.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from ..errors import ErrorCode, KeboolaApiError
from ._data_app_git_change import (
    CHANGE_AUTH_TYPES,
    CHANGE_TARGETS,
    _auth_body,
    _invalid,
    _refuse_credentials_in_url,
)

SUPPORTED_APP_TYPES = ("python-js", "streamlit")

_NO_GITHUB_APP_ERRORS = ("no github app is registered", "cannot issue git tokens")
_FIX_ORGANIZATION_CONNECTION = (
    "Someone who is both a Keboola organization admin and an owner of the GitHub "
    "organization installs the Keboola GitHub App on the GitHub organization, then "
    "connects it to the Keboola organization: "
    "https://help.keboola.com/management/organization/#connect-github"
)


def validate_git_check_args(
    *,
    target: str,
    app_id: str | None,
    repository: str | None,
    auth_type: str | None,
    username: str | None,
    password: str | None,
    ssh_key: str | None,
) -> dict[str, str] | None:
    """Validate arguments and return the probe auth dict (None for ``managed``)."""
    if target not in CHANGE_TARGETS:
        raise _invalid(f"target must be one of {', '.join(CHANGE_TARGETS)} (got {target!r}).")
    has_credentials = any(value is not None for value in (username, password, ssh_key))
    if target == "managed":
        if not app_id:
            raise _invalid(
                "--app-id is required with target 'managed': the check reads the app's drafts."
            )
        if repository is not None or auth_type is not None or has_credentials:
            raise _invalid("A managed target takes no repository URL and no authentication.")
        return None
    if not repository:
        raise _invalid("An external target needs a repository URL.")
    _refuse_credentials_in_url(repository)
    resolved_auth = auth_type if auth_type is not None else "organization"
    if resolved_auth not in CHANGE_AUTH_TYPES:
        raise _invalid(f"auth type must be one of {', '.join(CHANGE_AUTH_TYPES)}.")
    auth = _auth_body(resolved_auth, username, password, ssh_key)
    assert auth is not None
    if resolved_auth == "organization" and not repository.lower().startswith("https://"):
        raise _invalid('auth_type "organization" needs an HTTPS GitHub repository URL.')
    return auth


def validate_app_for_check(app: dict[str, Any], app_id: str) -> None:
    """Refuse unsupported app types or legacy draft apps."""
    app_type = app.get("type")
    if app_type and app_type not in SUPPORTED_APP_TYPES:
        raise _invalid(
            f'git-check supports python-js or streamlit data apps, but app "{app_id}" '
            f'is type "{app_type}".'
        )
    if app.get("isDraft"):
        raise _invalid(
            f'App "{app_id}" is a draft. Check its prod app: a draft serves a branch of the '
            "prod app's repository."
        )


def collect_secrets(password: str | None, ssh_key: str | None) -> list[str]:
    """Return raw and URL-encoded forms of any provided secret for scrubbing."""
    return [
        form for value in (password, ssh_key) if value for form in (value, quote(value, safe=""))
    ]


def scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    """Replace every secret form in ``text`` with ``[redacted]``."""
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


def scrub_api_error(exc: KeboolaApiError, secrets: Sequence[str]) -> KeboolaApiError:
    """Return ``exc`` with any secrets scrubbed from its message."""
    if not secrets:
        return exc
    scrubbed = scrub_secrets(exc.message, secrets)
    if scrubbed == exc.message:
        return exc
    return KeboolaApiError(
        message=scrubbed,
        status_code=exc.status_code,
        error_code=exc.error_code or ErrorCode.API_ERROR,
        retryable=exc.retryable,
        details=exc.details,
    )


def open_drafts_blocker(drafts: Sequence[dict[str, Any]]) -> dict[str, str]:
    """Blocker when the app has one or more live drafts."""
    listed = ", ".join(
        f"{d.get('id') or '?'} (branch {d.get('gitBranch') or d.get('git_branch') or '?'})"
        for d in drafts
    )
    return {
        "reason": "openDrafts",
        "message": f"The app has open drafts, which serve the current repository: {listed}.",
        "fix": (
            "Delete each open draft in the Keboola UI before switching the repository. "
            "Any project member who may edit the app can do it."
        ),
    }


def drafts_unknown_blocker() -> dict[str, str]:
    """Blocker when drafts could not be read and therefore cannot be ruled out."""
    return {
        "reason": "draftsUnknown",
        "message": "The app's drafts could not be read, so open drafts cannot be ruled out.",
        "fix": (
            "Retry the check. If it keeps failing, look at the app's drafts in the Keboola UI "
            "and delete any open one."
        ),
    }


def branch_not_found_blocker(branch: str, branches: Sequence[str]) -> dict[str, str]:
    """Blocker when the repository has branches and the requested one is absent."""
    return {
        "reason": "branchNotFound",
        "message": f'The repository has no branch "{branch}". It has: {", ".join(branches)}.',
        "fix": "Push the branch to the repository, or pass --git-branch with an existing branch.",
    }


def empty_target_and_source_blocker() -> dict[str, str]:
    """Blocker when both the managed source and target repositories have no branch."""
    return {
        "reason": "branchNotFound",
        "message": (
            "The current Keboola-managed repository has no code on any branch, and the new "
            "repository has no branch either. The switch is refused until the new repository "
            "has a branch."
        ),
        "fix": (
            "Push a first commit to a branch of the new repository (there is no code to copy, "
            "so any initial commit will do), then check again."
        ),
    }


def map_git_check_blocker(
    exc: KeboolaApiError, *, repository: str, secrets: Sequence[str]
) -> dict[str, str] | None:
    """Map a ``POST /git/repository`` refusal to a blocker, or None if not a blocker.

    Mapped by HTTP status and oauth-service/git error text; a reworded 400 falls
    back to ``targetUnreachable`` with the scrubbed platform message.
    """
    status = exc.status_code
    message = scrub_secrets(exc.message, secrets)
    lowered = message.lower()
    if status == 403:
        return {
            "reason": "notAdmin",
            "message": "Organization Git authentication is available only to project administrators.",
            "fix": (
                "A project administrator (a role other than read-only) must run the check "
                "and the change."
            ),
        }
    if status != 400:
        return None
    if "no github connection for" in lowered or "found no github connection" in lowered:
        return {
            "reason": "noGitHubConnection",
            "message": (
                f"The Keboola organization has no GitHub connection for the owner of "
                f"{repository}. {message}"
            ),
            "fix": _FIX_ORGANIZATION_CONNECTION,
        }
    if (
        "no github connection in this organization covers" in lowered
        or "not covered by this github" in lowered
    ):
        return {
            "reason": "repositoryNotCovered",
            "message": f"The Keboola GitHub App does not cover {repository}. {message}",
            "fix": (
                "An owner of the GitHub organization adds the repository to the Keboola "
                "GitHub App installation (GitHub organization settings, GitHub Apps, Configure). "
                "https://help.keboola.com/management/organization/#connect-github"
            ),
        }
    if (
        any(fragment in lowered for fragment in _NO_GITHUB_APP_ERRORS)
        or 'cannot use "authtype: organization"' in lowered
    ):
        return {
            "reason": "hostNotSupported",
            "message": (
                f"Organization git authentication is not available for the host of "
                f"{repository}. {message}"
            ),
            "fix": (
                "For a host other than the ones named in the message, use password auth "
                "(--git-username with --git-pat-file/--git-pat-env/--git-pat-stdin) or "
                "SSH key auth (--git-ssh-key-file/--git-ssh-key-stdin). If the host is a "
                "GitHub host this stack has no GitHub App for, contact Keboola support."
            ),
        }
    return {
        "reason": "targetUnreachable",
        "message": f"The platform could not read {repository}. {message}",
        "fix": (
            "Check the URL and the credentials. For a private GitHub repository use "
            "--git-auth organization with the Keboola GitHub App installed on the owner."
        ),
    }


def build_check_result(
    *,
    alias: str,
    app_id: str | None,
    target: str,
    repository: str | None,
    blockers: list[dict[str, str]],
    repository_empty: bool | None,
    branches: list[str],
    source_repository_empty: bool | None = None,
) -> dict[str, Any]:
    """Assemble the snake_case result of ``data-app git-check``."""
    can_change = not blockers
    hint_parts: list[str] = []
    if can_change:
        hint_parts.append("No blocker found.")
        if source_repository_empty:
            hint_parts.append(
                "The current Keboola-managed repository has no code on any branch, so there is "
                "nothing to copy. The app keeps its current deployment, if any. The empty "
                "repository is deleted when the app switches. After the switch, the next deploy "
                "builds from the new repository."
            )
    else:
        hint_parts.append(
            "Resolve every blocker before copying code or confirming a managed repository deletion."
        )
    if repository_empty and not source_repository_empty:
        hint_parts.append(
            "The repository is readable and empty. The branch is checked when you run "
            "`data-app git-change`, after the code is copied."
        )
    return {
        "project_alias": alias,
        "app_id": str(app_id) if app_id is not None else None,
        "target": target,
        "repository": repository,
        "can_change": can_change,
        "blockers": blockers,
        "repository_empty": repository_empty,
        "source_repository_empty": source_repository_empty,
        "branches": branches,
        "hint": " ".join(hint_parts),
    }
