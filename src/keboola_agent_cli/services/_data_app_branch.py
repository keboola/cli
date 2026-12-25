"""The Storage branch of a data app: commands that read or write its config use only that branch.

A data app lives in one branch (``branchId`` of its Data Science record; none
means production), and ``data-app deploy`` reads the config from there. A
command that edits the config in another branch reports success for a change
that no deploy ships, so a ``--branch`` other than the app's own is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..effective_branch import BranchSource, record_branch
from ..errors import ErrorCode, KeboolaApiError
from .base import find_default_branch_id

if TYPE_CHECKING:
    from ..config_store import ConfigStore

GIT_CHANGE_RULE = "The change always writes the app's own branch: omit --branch."


def refuse_other_branch(
    storage_client: Any,
    app_id: str,
    app_branch: int | None,
    requested: int | None,
    rule: str = GIT_CHANGE_RULE,
) -> None:
    """Refuse a ``requested`` branch that is not the app's own; ``rule`` ends the message.

    ``requested`` 0 is production, and so is the ID of the default branch.
    """
    if requested is None or requested == app_branch:
        return
    if requested == 0 or app_branch is None:
        default_id = find_default_branch_id(storage_client.list_dev_branches())
        production = (None, default_id)
        if app_branch in production and (requested == 0 or requested == default_id):
            return
    where = "the production branch" if app_branch is None else f"branch {app_branch}"
    raise KeboolaApiError(
        message=f"Data app {app_id} is configured in {where}, not in branch {requested}. {rule}",
        status_code=0,
        error_code=ErrorCode.VALIDATION_ERROR,
        retryable=False,
    )


def record_app_branch(
    config_store: ConfigStore,
    alias: str,
    storage_client: Any,
    app_branch: int | None,
    requested: int | None = None,
) -> int | None:
    """Report the app's branch as the command target and return it, or ``None`` for production.

    The app record names the default branch by its ID too.
    """
    source: BranchSource = "explicit" if requested == app_branch else "data_app"
    if app_branch is not None:
        try:
            if app_branch == find_default_branch_id(storage_client.list_dev_branches()):
                source = "production"
        except KeboolaApiError:
            pass
    record_branch(config_store, alias, app_branch, source, fixed=True)
    return None if source == "production" else app_branch
