"""A PR-mode write outside the project's PR-mode tree (#1065 W17).

:func:`._config_sink.choose_sink` calls :func:`outside_tree_choice` when the
command does not run inside a PR-mode tree of its project: a CLI command
started elsewhere, or any ``kbagent serve`` route. The project marker
(:mod:`.pr_mode_marker`) decides:

- no marker, or a dry run: the API, as before;
- the marker could not be read: the API, with ``marker_unknown`` (fail open);
- a dev-branch target: the API, with ``not_via_pr`` (CLI only);
- ``--direct --reason`` (CLI only): the API, as a direct write that has no
  log file here (the version comes back as a Drift PR);
- otherwise ``PR_MODE_PROJECT`` (exit 1, HTTP 409 over REST), naming the
  repository and the sync directory.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..errors import ErrorCode, KeboolaApiError
from .base import find_default_branch_id
from .pr_mode_marker import ProjectMarker, read_marker

if TYPE_CHECKING:
    from ._config_sink import SinkChoice
    from .base import BaseService


def pr_mode_project_error(
    alias: str, command: str, marker: ProjectMarker, *, cli: bool
) -> KeboolaApiError:
    """``PR_MODE_PROJECT``: the project is in PR mode and this is not its tree."""
    bypass = (
        " For an incident, pass --direct --reason TEXT to write to production without review."
        if cli
        else " The REST API has no direct write form; use the CLI's --direct --reason TEXT."
    )
    return KeboolaApiError(
        message=(
            f"Project '{alias}' is in PR mode: '{command}' is reviewed in git "
            f"({marker.where()}). Clone that repository, run 'kbagent change create "
            f'"<title>"\' in its sync directory and run the command there.{bypass}'
        ),
        status_code=409,
        error_code=ErrorCode.PR_MODE_PROJECT,
        retryable=False,
        details={"marker": marker.to_dict(), "operation": command},
        project=alias,
    )


def _targets_production(client: Any, branch_id: int | None) -> bool:
    """Only a confirmed non-default branch is safe for an unreviewed write."""
    if not branch_id:
        return True
    try:
        branches = client.list_dev_branches()
        default = find_default_branch_id(branches)
        return (
            not default
            or default == branch_id
            or not any(str(b.get("id")) == str(branch_id) for b in branches)
        )
    except Exception:
        return True


def unsupported_write_blocked(
    operation: str, branch_id: int | None, config_store: Any, project: Any
) -> bool:
    """Called for non-staged write operations on a known PR-mode project."""
    from .base import make_client_factory

    if not operation.startswith(("config.", "flow.", "transformation.")):
        return False
    if not branch_id or project is None or operation == "config.clone":
        return True
    with make_client_factory(config_store)(project.stack_url, project.token) as client:
        return _targets_production(client, branch_id)


def outside_tree_choice(
    service: BaseService,
    alias: str,
    client: Any,
    branch_id: int | None,
    *,
    command: str,
    direct_reason: str | None,
    dry_run: bool,
    cli: bool,
) -> SinkChoice:
    """The sink of a PR-mode command outside its PR-mode tree (module docstring).

    Raises:
        KeboolaApiError: ``PR_MODE_PROJECT`` for a production write of a
            marked project without ``--direct``.
    """
    from ._config_sink import SinkChoice

    if dry_run:  # a preview writes nothing
        return SinkChoice(sink=client)
    # Not resolve_projects: the service resolved (and recorded) the alias already.
    project = service._config_store.get_project(alias)
    if project is None:
        return SinkChoice(sink=client)
    lookup = read_marker(project, service._client_factory)
    if not lookup.known:
        return SinkChoice(sink=client, marker_unknown=lookup.error if cli else None)
    marker = lookup.marker
    if marker is None:
        return SinkChoice(sink=client)
    if not _targets_production(client, branch_id):
        if not cli:
            return SinkChoice(sink=client)
        return SinkChoice(
            sink=client,
            not_via_pr={"directory": None, "branch_id": branch_id, "repo": marker.where()},
        )
    if cli and direct_reason is not None:
        return SinkChoice(
            sink=client,
            direct_writes={
                "reason": direct_reason.strip(),
                "log": None,
                "root": None,
                "user": "",
                "command": command,
                "repo": marker.where(),
            },
        )
    raise pr_mode_project_error(alias, command, marker, cli=cli)
