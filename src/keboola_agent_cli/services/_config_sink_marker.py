"""A governed write outside the project's code-first tree (#1065 W17).

:func:`._config_sink.choose_sink` calls :func:`outside_tree_choice` when the
command does not run inside a code-first tree of its project: a CLI command
started elsewhere, or any ``kbagent serve`` route. The project marker
(:mod:`.code_first_marker`) decides:

- no marker, or a dry run: the API, as before;
- the marker could not be read: the API, with ``marker_unknown`` (fail open);
- a dev-branch target: the API, with ``not_governed`` (CLI only);
- ``--direct --reason`` (CLI only): the API, as a break-glass write that has no
  log file here (the version comes back as a Drift PR);
- otherwise ``CODE_FIRST_PROJECT`` (exit 1, HTTP 409 over REST), naming the
  repository and the sync directory.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..errors import ErrorCode, KeboolaApiError
from .base import find_default_branch_id
from .code_first_marker import ProjectMarker, read_marker

if TYPE_CHECKING:
    from ._config_sink import SinkChoice
    from .base import BaseService


def code_first_project_error(
    alias: str, command: str, marker: ProjectMarker, *, cli: bool
) -> KeboolaApiError:
    """``CODE_FIRST_PROJECT``: the project is code first and this is not its tree."""
    bypass = (
        " For an incident, pass --direct --reason TEXT to write to production without review."
        if cli
        else " The REST API has no break-glass form; use the CLI's --direct --reason TEXT."
    )
    return KeboolaApiError(
        message=(
            f"Project '{alias}' is code first: '{command}' is reviewed in git "
            f"({marker.where()}). Clone that repository, run 'kbagent change create "
            f'"<title>"\' in its sync directory and run the command there.{bypass}'
        ),
        status_code=409,
        error_code=ErrorCode.CODE_FIRST_PROJECT,
        retryable=False,
        details={"marker": marker.to_dict(), "operation": command},
        project=alias,
    )


def _targets_production(client: Any, branch_id: int | None) -> bool:
    """True for production; a listing that fails counts as a dev branch (fail open)."""
    if not branch_id:
        return True
    try:
        return find_default_branch_id(client.list_dev_branches()) == branch_id
    except Exception:
        return False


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
    """The sink of a governed command outside its code-first tree (module docstring).

    Raises:
        KeboolaApiError: ``CODE_FIRST_PROJECT`` for a production write of a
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
            not_governed={"directory": None, "branch_id": branch_id, "repo": marker.where()},
        )
    if cli and direct_reason is not None:
        return SinkChoice(
            sink=client,
            break_glass={
                "reason": direct_reason.strip(),
                "log": None,
                "root": None,
                "user": "",
                "command": command,
                "repo": marker.where(),
            },
        )
    raise code_first_project_error(alias, command, marker, cli=cli)
