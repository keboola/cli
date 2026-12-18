"""Change commands - create, detail, finish and delete a code-first change (#1065).

Thin CLI layer: parses arguments, calls ChangeService, formats output.
"""

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._helpers import (
    _confirm_or_abort,
    check_cli_operation,
    check_cli_permission,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
)

change_app = typer.Typer(
    help="Work on a code-first sync tree through reviewed changes (git branch + pull request)."
)

DIRECTORY_HELP = "A directory inside the code-first sync tree (default: the current one)."


@change_app.callback(invoke_without_command=True)
def _change_permission_check(ctx: typer.Context) -> None:
    check_cli_permission(ctx, "change")


def _call(formatter: Any, method: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run a ChangeService method; report its error and exit on failure."""
    try:
        return method(*args, **kwargs)
    except ConfigError as exc:
        formatter.error(
            message=exc.message, error_code=getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        )
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None


def _warn(formatter: Any, result: dict[str, Any]) -> None:
    for warning in result.get("warnings", []):
        formatter.warning(escape(warning["message"]), code=warning["code"])


@change_app.command("create")
def change_create(
    ctx: typer.Context,
    title: str = typer.Argument(..., help="Title of the change (also the commit and PR title)."),
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    with_dev_branch: bool = typer.Option(
        False,
        "--with-dev-branch",
        help="Also link a Keboola dev branch to the change branch (like 'sync branch-link').",
    ),
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help="Project alias or ID; used only with --with-dev-branch (default: the registered "
        "project of the sync tree, then KBAGENT_PROJECT and the active project).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the branch it would create; change nothing."
    ),
) -> None:
    """Create a change: a git branch from the base branch, checked out.

    The branch is named after the title and starts at the base branch
    (gitBranching.defaultBranch of the manifest, default main). Uncommitted
    files of the sync tree come along ('change delete' never discards them).
    Refused on a detached HEAD, inside another change, or with uncommitted
    files outside the sync tree.

    \b
    Examples:
      kbagent change create "Run the orders flow hourly"
      kbagent change create "New SQL filter" --with-dev-branch --project prod
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    if with_dev_branch:  # it creates a Keboola dev branch, like `sync branch-link`
        check_cli_operation(ctx, "sync.branch-link")
    result = _call(
        formatter,
        service.create,
        directory,
        title,
        with_dev_branch=with_dev_branch,
        alias=project,
        dry_run=dry_run,
    )
    _warn(formatter, result)
    if formatter.json_mode:
        formatter.output(result)
        return
    if dry_run:
        formatter.console.print(
            f"Dry run: would create branch {escape(result['branch'])} from "
            f"{escape(result['base_branch'])} for change '{escape(result['title'])}'."
        )
        return
    formatter.success(
        f"Created change '{escape(result['title'])}' on branch {escape(result['branch'])} "
        f"(from {escape(result['base_branch'])})."
    )
    dev = result.get("dev_branch")
    if dev:
        formatter.console.print(
            f"  Keboola dev branch: {dev.get('keboola_branch_id')} "
            f"({escape(str(dev.get('keboola_branch_name')))})"
        )
    formatter.console.print(
        "  Next: run the write commands, then 'kbagent change finish'.", markup=False
    )


@change_app.command("detail")
def change_detail(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
) -> None:
    """Show the open change: title, branch, base and the files changed under the sync tree."""
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    result = _call(formatter, service.detail, directory)
    if formatter.json_mode:
        formatter.output(result)
        return
    if not result["open"]:
        formatter.console.print(
            f"No change is open (branch: {result.get('branch') or 'detached HEAD'}). "
            "Create one with 'kbagent change create \"<title>\"'.",
            markup=False,
        )
        return
    formatter.console.print(f"[bold]{escape(result['title'])}[/bold]")
    formatter.console.print(
        f"  Branch: {escape(result['branch'])} (base {escape(result['base_branch'])} "
        f"at {escape(result['base_commit'][:12])})"
    )
    files = result["files_changed"]
    formatter.console.print(f"  {len(files)} file(s) changed under the sync tree:")
    for path in files:
        formatter.console.print(f"    {escape(path)}")


@change_app.command("finish")
def change_finish(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    draft: bool = typer.Option(False, "--draft", help="Open the pull request as a draft."),
    no_pr: bool = typer.Option(False, "--no-pr", help="Commit and push only; open no PR."),
    project: str = typer.Option(
        None,
        "--project",
        "-p",
        help="Project alias or ID; used only to encrypt plaintext secrets (default: the "
        "registered project of the sync tree, then KBAGENT_PROJECT and the active project).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would be encrypted, committed, pushed and opened; change nothing.",
    ),
) -> None:
    """Finish the change: encrypt secrets, commit the sync tree, push, open the PR.

    Every plaintext '#' value in a changed _config.yml is encrypted first and
    written back, so plaintext is never committed. Only files under the sync
    tree are committed (refused when other files are uncommitted). The pull
    request goes to the base branch through 'gh'; without gh the command
    prints the compare URL. Safe to re-run: an existing commit, pushed branch
    or open pull request is reused.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    result = _call(
        formatter,
        service.finish,
        directory,
        draft=draft,
        no_pr=no_pr,
        alias=project,
        dry_run=dry_run,
    )
    _warn(formatter, result)
    if formatter.json_mode:
        formatter.output(result)
        return
    if dry_run:
        _print_finish_plan(formatter, result)
        return
    commit = "committed and pushed" if result["committed"] else "pushed (nothing new to commit)"
    formatter.success(f"Change '{escape(result['title'])}' {commit} on {escape(result['branch'])}.")
    if result["secrets_encrypted_in"]:
        formatter.console.print(
            f"  Encrypted secrets in {len(result['secrets_encrypted_in'])} file(s)."
        )
    pr = result.get("pull_request")
    if pr and pr.get("url"):
        label = {"created": "Opened", "exists": "Already open"}.get(pr["status"], "Open")
        formatter.console.print(f"  {label}: {escape(pr['url'])}")


@change_app.command("delete")
def change_delete(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what it would discard; change nothing."
    ),
) -> None:
    """Abort the open change: return to the base branch and delete the change branch.

    The change's own commits and the sync-tree files it changed are discarded.
    Refused when files outside the sync tree are uncommitted, or when a file
    that was already uncommitted at 'change create' still is. The break-glass
    log is kept. A branch that was already pushed stays on the remote (and so
    does its pull request).
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    plan = _call(formatter, service.delete, directory, dry_run=True)
    if dry_run:
        if formatter.json_mode:
            formatter.output(plan)
            return
        formatter.console.print(
            f"Dry run: delete would discard {plan['commits_discarded']} commit(s) and "
            f"{len(plan['files_discarded'])} file change(s) of change '{escape(plan['title'])}', "
            f"and delete branch {escape(plan['branch'])}."
        )
        for path in plan["files_discarded"]:
            formatter.console.print(f"  {escape(path)}")
        return
    _confirm_or_abort(
        formatter,
        yes,
        f"Discard change '{plan['title']}' ({plan['commits_discarded']} commit(s), "
        f"{len(plan['files_discarded'])} file change(s)) and delete branch {plan['branch']}?",
    )
    result = _call(formatter, service.delete, directory)
    if formatter.json_mode:
        formatter.output(result)
        return
    formatter.success(
        f"Deleted change '{escape(result['title'])}'; back on {escape(result['base_branch'])}."
    )
    if result["remote_branch_kept"]:
        formatter.console.print(
            f"  The pushed branch origin/{escape(result['branch'])} was kept; delete it "
            "and close its pull request on the git host if you no longer need them."
        )


def _print_finish_plan(formatter: Any, plan: dict[str, Any]) -> None:
    """Human output of `change finish --dry-run`."""
    formatter.console.print(
        f"Dry run: change '{escape(plan['title'])}' on {escape(plan['branch'])}"
    )
    formatter.console.print(f"  Commit: {len(plan['files_to_commit'])} file(s)")
    for path in plan["files_to_commit"]:
        formatter.console.print(f"    {escape(path)}")
    if plan["secrets_to_encrypt_in"]:
        formatter.console.print(
            f"  Encrypt plaintext secrets in {len(plan['secrets_to_encrypt_in'])} file(s) first"
        )
    if plan["refusals"]:
        for refusal in plan["refusals"]:
            formatter.console.print(f"  Would refuse: {escape(refusal)}")
    formatter.console.print(f"  Push: {escape(plan['push'])}")
    formatter.console.print(f"  Pull request: {escape(plan['pull_request'])}")
