"""The caller's own RLS subject -- business logic for ``kbagent rls subject``.

A policy rule selects a Keboola user who reads through a Storage token by the subject
``keboola|<user id>``. The user id is the ``admin`` block of the token verification, so any
project token can learn its own subject without a Manage token. A token with no user behind it
(no ``admin`` block) has no subject: Query Service refuses a reader with no identity on every
governed table.
"""

from __future__ import annotations

from typing import Any

from .base import BaseService

KEBOOLA_SUBJECT_PREFIX = "keboola|"

NO_SUBJECT_MESSAGE = (
    "This token has no user behind it, so it has no RLS subject. "
    "Query Service refuses a reader with no identity on every governed table. "
    "Use a token of a project member (an admin token, or `kbagent auth login`) to read governed tables."
)


def keboola_subject(user_id: int) -> str:
    """The subject a policy rule uses for the Keboola user ``user_id``."""
    return f"{KEBOOLA_SUBJECT_PREFIX}{user_id}"


class RlsSubjectService(BaseService):
    """Reads the token verification of one project and derives the caller's RLS subject."""

    def get_subject(self, alias: str) -> dict[str, Any]:
        """The caller's own subject in project ``alias``; ``subject`` is ``None`` for a token without a user."""
        project = self.resolve_projects([alias])[alias]
        with self._client_factory(project.stack_url, project.token) as client:
            token = client.verify_token()
        user_id = token.admin_id
        return {
            "alias": alias,
            "project_id": token.project_id,
            "token_id": token.token_id,
            "token_description": token.token_description,
            "user_id": user_id,
            "user_name": token.admin_name,
            "subject": keboola_subject(user_id) if user_id is not None else None,
            "message": None if user_id is not None else NO_SUBJECT_MESSAGE,
        }
