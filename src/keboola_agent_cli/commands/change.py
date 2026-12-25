"""Change commands - create, detail, finish and delete a PR-mode change (#1065).

Thin CLI layer: parses arguments, calls ChangeService, formats output.
"""

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._change_checks import ChangeChecks, run_change_checks
from ._helpers import (
    RefuseAtFile,
    _confirm_or_abort,
    check_cli_operation,
    check_cli_permission,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    text_input,
)

change_app = typer.Typer(
    help="Work on a PR-mode tree through reviewed changes (git branch + pull request)."
)

DIRECTORY_HELP = "A directory inside the PR-mode tree (default: the current one)."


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
    actor: str | None = typer.Option(
        None,
        "--actor",
        help="Self-declared human, assisted:agent:owner or autonomous:agent:owner. Default unknown.",
    ),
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
        actor=actor,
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
    """Show the open change: its files, last checks, pull request, Drift PRs and next step.

    Local: title, branch, base and the files changed under the sync tree, and
    the result of the checks the last 'change finish' ran. Through gh (when
    installed; a failure is a warning): the pull request with its state and
    checks, open Drift PRs that hold a configuration of the change, and
    after the merge the apply receipt that names the pull request. Ends with
    the next step.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    result = _call(formatter, service.detail, directory)
    if not formatter.json_mode:
        _warn(formatter, result)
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
    _print_status(formatter, result)


@change_app.command("finish")
def change_finish(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    summary: str | None = typer.Option(
        None,
        "--summary",
        callback=RefuseAtFile("--summary-file").callback,
        help="What changes and why, in the owner's language. Required for a new PR.",
    ),
    summary_file: Path | None = typer.Option(
        None, "--summary-file", help="Read --summary from a UTF-8 file or - for stdin."
    ),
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
    skip_checks: bool = typer.Option(
        False,
        "--skip-checks",
        help="Do not run sync validate --changed and sync plan first (CI still runs them).",
    ),
    return_to_base: bool = typer.Option(
        False,
        "--return-to-base",
        help="After the pull request is opened (or found), check out the base branch.",
    ),
) -> None:
    """Finish the change: check, encrypt secrets, commit the sync tree, push, open the PR.

    First runs 'sync validate --changed' and 'sync plan' on the tree: a
    validate error refuses the finish (--skip-checks skips both), and the
    plan goes in the new PR only if CI does not comment. Every plaintext '#'
    value in a changed _config.yml is encrypted first and written back, so
    plaintext is never committed. Only files under the sync tree are
    committed (refused when other files are uncommitted). The pull request
    goes to the base branch through 'gh'; without gh the command prints the
    compare URL. Safe to re-run: an existing commit, pushed branch or open
    pull request is reused. --return-to-base then checks out the base branch.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "change_service")
    try:
        summary = text_input(summary, summary_file, label="--summary")
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    checks = ChangeChecks()
    if not skip_checks:
        _call(formatter, service.check_can_finish, directory)
        check_cli_operation(ctx, "sync.validate")
        check_cli_operation(ctx, "sync.plan")
        checks = run_change_checks(ctx, formatter, directory, project)
    result = _call(
        formatter,
        service.finish,
        directory,
        draft=draft,
        summary=summary,
        no_pr=no_pr,
        alias=project,
        dry_run=dry_run,
        checks=checks.record,
        plan_provider=checks.plan if checks.record is not None else None,
        return_to_base=return_to_base,
    )
    for warning in (checks.record or {}).get("warnings", []):
        result.setdefault("warnings", []).append(warning)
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
    _print_codeowners(formatter, result.get("codeowners"))
    _print_checks(formatter, result.get("checks"))
    pr = result.get("pull_request")
    if pr and pr.get("url"):
        label = {"created": "Opened", "exists": "Already open"}.get(pr["status"], "Open")
        formatter.console.print(f"  {label}: {escape(pr['url'])}")
    if result.get("returned_to_base"):
        formatter.console.print(f"  Back on {escape(result['base_branch'])}.")
    else:
        formatter.console.print(
            f"  Next: git checkout {result['base_branch']} && git pull "
            "(or pass --return-to-base next time).",
            markup=False,
        )


def _print_checks(formatter: Any, checks: dict[str, Any] | None) -> None:
    if not checks:
        formatter.console.print("  Checks: skipped (--skip-checks).")
        return
    validate = checks["validate"]
    where = " (offline)" if validate.get("offline") else ""
    formatter.console.print(f"  Validate{where}: {escape(validate['summary'])}")
    if validate.get("will_encrypt"):
        formatter.console.print(
            f"  Plaintext secrets encrypted before the commit in: "
            f"{escape(', '.join(validate['will_encrypt']))}"
        )
    if checks.get("plan_in_body") is False:
        formatter.console.print("  Plan: not in the pull request body (CI posts a plan comment).")
    if checks.get("plan"):
        formatter.console.print(f"  Plan: {escape(checks['plan']['summary'])}")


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
    that was already uncommitted at 'change create' still is. The direct write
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


def _print_codeowners(formatter: Any, codeowners: dict[str, Any] | None) -> None:
    """The CODEOWNERS file `change finish` regenerates from OWNERS.yml (or would)."""
    if not codeowners or codeowners["status"] == "unchanged":
        return
    verb = "Would regenerate" if codeowners["status"] == "would_change" else "Regenerated"
    formatter.console.print(
        f"  {verb} {escape(codeowners['codeowners_path'])} from OWNERS.yml "
        f"({codeowners['rules']} rule(s)); it is part of the commit."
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
    _print_codeowners(formatter, plan.get("codeowners"))
    if plan["refusals"]:
        for refusal in plan["refusals"]:
            formatter.console.print(f"  Would refuse: {escape(refusal)}")
    _print_checks(formatter, plan.get("checks"))
    formatter.console.print(f"  Push: {escape(plan['push'])}")
    formatter.console.print(f"  Pull request: {escape(plan['pull_request'])}")


def _print_status(formatter: Any, result: dict[str, Any]) -> None:
    """Human view of what `change detail` read besides the files."""
    console = formatter.console
    checks = result.get("last_checks")
    if checks:
        validate = checks.get("validate") or {}
        console.print(
            f"  Last checks ({escape(str(checks.get('checked_at')))}): "
            f"{escape(str(validate.get('summary', 'validate not run')))}"
        )
        if (checks.get("plan") or {}).get("summary"):
            console.print(f"    Plan: {escape(checks['plan']['summary'])}")
    else:
        console.print("  Last checks: none ('change finish' runs them).")
    pr = result.get("pull_request")
    if pr:
        console.print(
            f"  Pull request #{pr.get('number')}: {escape(str(pr.get('state')))}"
            f"{' (draft)' if pr.get('draft') else ''}, checks {escape(str(pr.get('checks')))} "
            f"{escape(str(pr.get('url') or ''))}"
        )
    for drift in result.get("overlapping_drift_prs") or []:
        console.print(
            f"  Drift PR #{drift['number']} holds {escape(', '.join(drift['configs']))} "
            f"{escape(str(drift.get('url') or ''))}"
        )
    receipt = result.get("receipt")
    if receipt:
        console.print(
            f"  Apply receipt {escape(str(receipt['path']))}: {escape(str(receipt['status']))}, "
            f"{receipt['configs']} config(s), {receipt['errors']} error(s), state persisted: "
            f"{receipt.get('state_persisted')}"
        )
    record = result.get("apply_record")
    if record:
        console.print(
            f"  Last apply in Keboola: {escape(str(record['status']))}"
            f"{' (unknown outcome)' if record.get('unknown_outcome') else ''}, "
            f"PRs {escape(', '.join(f'#{n}' for n in record['included_prs']) or '-')}"
        )
    console.print(f"  Next: {escape(result.get('next_step', ''))}")
