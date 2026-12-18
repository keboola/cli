"""``kbagent rls subject``: the caller's own RLS subject.

Mounted onto ``rls_app`` by ``rls.py`` (that module is near the commands-file size ceiling), so it
shares the ``rls.*`` permission namespace. Business logic:
:class:`~keboola_agent_cli.services.rls_subject_service.RlsSubjectService`.
"""

from __future__ import annotations

import typer

from ._helpers import get_formatter, get_service, handle_service_call

SERVICE = "rls_subject_service"


def register(app: typer.Typer) -> None:
    """Mount ``subject`` onto ``app`` (the ``rls`` Typer group)."""

    @app.command("subject")
    def rls_subject(
        ctx: typer.Context,
        project: str = typer.Option(
            None, "--project", "-p", help="Project alias (default: the active project)"
        ),
    ) -> None:
        """Show your own RLS subject, for the 'subjects' list of a policy rule.

        It is 'keboola|<user id>', read from the project token: no Manage token is needed.
        An administrator's own token has one (a personal token or a `kbagent auth login` session).

        Put it into the first policy of a table to keep reading that table.

        A token without a user has no subject. Human mode then prints nothing on stdout and a
        warning on stderr, exit code 0: scripts should use --json and test 'subject' (null).

        Another member's user ID: `kbagent project member-list`.
        """
        formatter = get_formatter(ctx)
        result = handle_service_call(ctx, get_service(ctx, SERVICE).get_subject, project)
        if formatter.json_mode:
            formatter.output(result)
            return
        if result["subject"] is None:
            formatter.warning(result["message"])
            return
        formatter.console.print(result["subject"], markup=False, highlight=False)
        formatter.err_console.print(
            f"User: {result['user_name'] or '-'} (ID {result['user_id']}), "
            f"token: {result['token_description'] or '-'} (ID {result['token_id']})",
            markup=False,
            highlight=False,
        )
