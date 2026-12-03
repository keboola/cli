"""``kbagent sync receipt prs|finalize`` and ``kbagent sync recover`` (#1065, W14).

Thin CLI layer over :class:`services.sync_receipt_service.SyncReceiptService`.
Lives in a private module because ``commands/sync.py`` is near its size
ceiling. Mounted onto ``sync_app`` via :func:`register`: the permission keys
are ``sync.receipt.prs``, ``sync.receipt.finalize`` and ``sync.recover``.

``receipt prs`` and ``receipt finalize`` are the apply workflow's helpers
(``sync ci-init``). All three are filesystem-local like ``sync push``: no
``kbagent serve`` route.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from ._helpers import (
    check_cli_permission,
    finish_items,
    get_formatter,
    get_service,
    resolve_project_alias,
)
from ._project_ref import PROJECT_HELP
from ._sync_errors import sync_errors

DIRECTORY_HELP = "Sync directory (must contain .keboola/)"

receipt_app = typer.Typer(
    name="receipt",
    help="Apply receipts of a code-first sync tree (used by the apply workflow).",
    no_args_is_help=True,
)


@receipt_app.callback(invoke_without_command=True)
def _receipt_permission_check(ctx: typer.Context) -> None:
    check_cli_permission(ctx, "sync.receipt")


def _emit_warnings(formatter: Any, result: dict[str, Any]) -> None:
    for warning in result.pop("warnings", []) or []:
        formatter.warning(escape(warning["message"]), code=warning["code"])


# CI-only (W20): hidden from the default help; `kbagent context sync` documents it.
@receipt_app.command("prs", hidden=True)
def receipt_prs(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
) -> None:
    """List the pull requests the next apply includes, and its change description.

    The merge and squash commits of the base branch since the source commit of
    the newest receipt with status ok (only HEAD without one). Authors and
    titles come from gh; without it the numbers are still listed. Reads git
    and gh only.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sync_receipt_service")
    with sync_errors(formatter):
        result = service.included_prs(directory.resolve())
    _emit_warnings(formatter, result)
    if formatter.json_mode:
        formatter.output(result)
        return
    console = formatter.console
    for pr in result["prs"]:
        console.print(f"#{pr['number']} {pr['login']}: {pr['title']}", markup=False)
    console.print(result["change_description"], markup=False)


@receipt_app.command("finalize", hidden=True)
def receipt_finalize(
    ctx: typer.Context,
    directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
    persisted: bool = typer.Option(
        True,
        "--persisted/--not-persisted",
        help=(
            "Whether the apply's state (new IDs, ciphertext, manifest) reached git. "
            "The workflow sets it before the commit-back and resets it when that push fails"
        ),
    ),
    receipt: str | None = typer.Option(
        None,
        "--receipt",
        help="The receipt file name (in .keboola/receipts/); default: the newest",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Say whether the receipt would change, write nothing"
    ),
) -> None:
    """Record on a receipt whether its state reached git (state_persisted).

    Writes the local receipt file only (write class: --deny-writes stops it). It
    writes back to the file it read and validated under .keboola/receipts/,
    never through a symbolic link.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "sync_receipt_service")
    with sync_errors(formatter):
        result = service.finalize(directory.resolve(), persisted, receipt, dry_run=dry_run)
    if formatter.json_mode:
        formatter.output(result)
    elif result["receipt"] is None:
        formatter.console.print("No receipt in this tree.", markup=False)
    else:
        formatter.console.print(
            f"{result['receipt']}: state_persisted={str(persisted).lower()} ({result['status']})",
            markup=False,
        )


def _print_recover(formatter: Any, result: dict[str, Any]) -> None:
    console = formatter.console
    if result["status"] == "nothing_to_recover":
        console.print("Nothing to recover: the last apply's state is in the tree.", markup=False)
        return
    console.print(
        f"Receipt {result['receipt']} (commit {str(result['source_sha'] or '?')[:12]}, "
        f"{result['record_status']}):",
        markup=False,
    )
    for item in result["items"]:
        label = f"{item['component_id']}/{item.get('config_id') or item.get('path') or ''}"
        if item.get("row_id") or item.get("row_path"):
            label += f" row {item.get('row_id') or item.get('row_path')}"
        if item["action"] in ("ambiguous", "manual"):
            formatter.item_error(label, item["message"])
        else:
            console.print(f"  {item['action']}: {label} -- {item['message']}", markup=False)


def register(app: typer.Typer) -> None:
    """Mount ``receipt`` and ``recover`` onto ``app`` (the ``sync`` Typer group)."""
    # CI-only (W20): the whole group is hidden; `kbagent context sync` documents it.
    app.add_typer(receipt_app, name="receipt", hidden=True)

    # CI-only (W20): the apply recovery step; hidden, documented in `kbagent context sync`.
    @app.command("recover", hidden=True)
    def sync_recover(
        ctx: typer.Context,
        project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
        directory: Path = typer.Option(Path("."), "--directory", "-d", help=DIRECTORY_HELP),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Print what would be recorded, write nothing"
        ),
    ) -> None:
        """Let the next apply adopt what an unfinished apply created (APPLY_RECOVERY_REQUIRED).

        Reads the last apply's record (branch metadata on the default branch).
        Each config or row it created that the tree does not track gets a
        pending_creates record in .keboola/manifest.json: the next sync push
        finds it by its id and tracks it, never creates it again. After a
        killed run the creates are matched by name among the configs created
        since it started; a name with several matches is an error and nothing
        is written for it. Run it in a change on the base branch, then finish
        and merge the change.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_receipt_service")
        alias = resolve_project_alias(ctx, formatter, project)
        with sync_errors(formatter):
            result = service.recover(alias, directory.resolve(), dry_run=dry_run)
        errors = result["errors"]
        finish_items(
            formatter,
            result,
            failed=len(errors),
            total=len(result["items"]),
            noun="objects",
            summary=f"{len(result['items'])} object(s) checked ({result['status']}).",
            render=lambda: _print_recover(formatter, result),
        )
