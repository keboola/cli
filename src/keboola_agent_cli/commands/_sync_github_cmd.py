"""``sync pr-labels``, ``sync digest-publish`` and ``sync owners generate-codeowners`` (#1065).

Leadership visibility (W21) and ownership as code (W25) for a code-first
tree. They change GitHub (labels, the digest issue) or a local file
(CODEOWNERS), never Keboola. Lives in a private module because
``commands/sync.py`` is near the commands hard ceiling; mounted onto
``sync_app`` via :func:`register`, so the permission keys are
``sync.pr-labels``, ``sync.digest-publish`` and
``sync.owners.generate-codeowners``. Filesystem-local like ``sync status``:
no ``kbagent serve`` route.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..errors import ErrorCode
from ..services.sync_github_service import plan_data
from ._helpers import get_formatter, get_service, parse_json_file_arg, resolve_project_alias
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors

DIRECTORY_HELP = "Sync directory (must contain .keboola/)"
_STATUS_TEXT = {
    "written": "Written",
    "would_change": "Would write",
    "out_of_date": "Out of date",
    "unchanged": "Up to date",
}

owners_app = typer.Typer(help="Ownership as code: OWNERS.yml of a sync tree")


def _emit_warnings(formatter: Any, result: dict[str, Any]) -> None:
    for warning in result.pop("warnings", []) or []:
        formatter.warning(escape(warning["message"]), code=warning["code"])


def _json_file(formatter: Any, path: Path, label: str) -> Any:
    """A JSON file option (``-`` = stdin, spec I2); a bad file is INVALID_ARGUMENT, exit 2."""
    try:
        return parse_json_file_arg(path, label=label)
    except ValueError as exc:
        formatter.error(message=str(exc), error_code=ErrorCode.INVALID_ARGUMENT)
        raise typer.Exit(code=2) from None


def _project_root(directory: Path, alias: str | None) -> Path:
    from .sync import _resolve_project_root

    return _resolve_project_root(directory, alias)


@owners_app.command("generate-codeowners")
def owners_generate_codeowners(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the CODEOWNERS lines; write nothing"
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Write nothing; exit 1 when CODEOWNERS differs from what OWNERS.yml generates (CI)",
    ),
) -> None:
    """Write the GitHub CODEOWNERS block of this sync tree from its OWNERS.yml.

    Writes one block between '# BEGIN kbagent owners: DIR' and '# END
    kbagent owners: DIR' in the CODEOWNERS file GitHub reads (.github/,
    the repository root or docs/; .github/CODEOWNERS when there is none).
    Every line outside the block is kept; the block stays after every
    hand-written line, so its rules win (a hand-written line it overrides is
    a CODEOWNERS_OVERRIDES_MANUAL warning). A component rule is written as
    the directories of that component's configurations; meta_owners own
    OWNERS.yml, CODEOWNERS and the kbagent-*.yml workflows. --check exits 1
    when the file is out of date. Writes no Keboola object.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sync_github_service")
    with sync_errors(formatter):
        result = service.generate_codeowners(directory.resolve(), dry_run=dry_run, check=check)
    _emit_warnings(formatter, result)
    exit_code = 1 if check and not result["up_to_date"] else 0

    def render() -> None:
        formatter.console.print(
            f"{_STATUS_TEXT[result['status']]}: {escape(result['codeowners_path'])} "
            f"({result['rules']} rule(s) from {escape(result['owners_file'])})"
        )
        for line in result["lines"]:
            formatter.console.print(f"  {line}", markup=False)
        if exit_code:
            formatter.console.print(
                "Run 'kbagent sync owners generate-codeowners' and commit the CODEOWNERS file."
            )

    formatter.output(result, lambda _console, _data: render(), exit_code=exit_code)
    if exit_code:
        raise typer.Exit(code=exit_code)


def register(app: typer.Typer) -> None:
    """Mount the commands onto ``app`` (the ``sync`` Typer group)."""
    app.add_typer(owners_app, name="owners")

    @app.command("pr-labels")
    def sync_pr_labels(
        ctx: typer.Context,
        pr: int = typer.Option(..., "--pr", min=1, help="Pull request number"),
        project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        plan_file: Path | None = typer.Option(
            None,
            "--file",
            help="The output of 'kbagent --json sync plan' ('-' = stdin; no Keboola call, "
            "no --project)",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Compute the labels; change nothing on GitHub"
        ),
    ) -> None:
        """Label a pull request from its plan: kbagent-change, risk:*, area:*.

        Reads the plan from --file (the check workflow's own 'sync plan'
        JSON), else computes 'sync plan' for the checked-out tree. Sets with
        gh: kbagent-change (not on a Drift PR), risk:write or risk:destructive
        (a delete, also one a plain push holds back), and area:<component
        type> for every type the plan or the PR's files touch. Removes risk:*
        and area:* labels that no longer apply; creates missing labels.
        Without a signed-in gh it warns and changes nothing. Writes no Keboola
        object.
        """
        formatter = get_formatter(ctx)
        loaded = _json_file(formatter, plan_file, "--file") if plan_file else None
        with sync_errors(formatter):
            if loaded is not None:
                project_root = _project_root(directory, project)
                plan = plan_data(loaded)
            else:
                alias = resolve_project_alias(ctx, formatter, project)
                project_root = _project_root(directory, alias)
                plan = get_service(ctx, "sync_check_service").plan(alias, project_root)
            result = get_service(ctx, "sync_github_service").pr_labels(
                project_root, pr, plan, dry_run=dry_run
            )
        _emit_warnings(formatter, result)

        def render() -> None:
            what = "Would set" if dry_run else ("Set" if result["applied"] else "Computed")
            formatter.console.print(
                f"{what} labels of PR #{pr}: {escape(', '.join(result['labels']) or 'none')}"
            )
            if result["added"] or result["removed"]:
                formatter.console.print(
                    f"  added: {escape(', '.join(result['added']) or '-')}; "
                    f"removed: {escape(', '.join(result['removed']) or '-')}"
                )

        formatter.output(result, lambda _console, _data: render())

    @app.command("digest-publish")
    def sync_digest_publish(
        ctx: typer.Context,
        file: Path = typer.Option(
            ...,
            "--file",
            help="The output of 'kbagent --json sync report --project ALIAS --days 7 "
            "--format markdown'; '-' reads stdin",
        ),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        allow_public: bool = typer.Option(
            False,
            "--allow-public",
            help="Publish also when the repository is public (the digest names people, "
            "configurations and failed jobs)",
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Find the issue and say what would change; change nothing"
        ),
    ) -> None:
        """Create or update the pinned 'kbagent weekly digest' issue from a report.

        One issue per sync directory, labelled kbagent-digest and pinned. Its
        body is replaced by this week's digest; the previous week's body is
        first kept as a comment (once). Two runs in one week only replace the
        body. The digest holds commit authors, merged PRs, configuration
        paths, break-glass writes and failed jobs, so a PUBLIC repository is
        refused (CONFIG_ERROR) unless --allow-public. Prints a one-line
        summary (counts and the issue link) for a Slack post. Without a
        signed-in gh it warns and changes nothing. Writes no Keboola object.
        """
        formatter = get_formatter(ctx)
        report = _json_file(formatter, file, "--file")
        with sync_errors(formatter):
            result = get_service(ctx, "sync_github_service").digest_publish(
                directory.resolve(), report, dry_run=dry_run, allow_public=allow_public
            )
        _emit_warnings(formatter, result)

        def render() -> None:
            issue = result.get("issue") or {}
            status = result.get("status") or "not published"
            where = f" #{issue['number']} {issue.get('url') or ''}" if issue else ""
            formatter.console.print(f"Digest {result['week']}: {escape(status)}{escape(where)}")
            if result.get("archived_week"):
                formatter.console.print(f"  {result['archived_week']} kept as a comment")
            formatter.console.print(escape(result.get("summary", "")))

        formatter.output(result, lambda _console, _data: render())
