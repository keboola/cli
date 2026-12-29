"""``kbagent sync ci-init`` (#1065, PR mode): write the GitHub Actions workflows.

Declared here (file-size budget of ``commands/sync.py``) and mounted onto the
``sync`` group by :func:`register`, so it shares the group's permission
namespace (``sync.ci-init``) and ``--help``. Filesystem-local, like
``sync init``: no API call, no ``kbagent serve`` route.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from ..services.sync_ci_service import DEFAULT_ENVIRONMENT, check_runs_on, ci_init
from ..sync.ci_templates import DEFAULT_RUNNER
from ..sync.ci_token_rights import APPLY_TOKEN_RIGHTS, READONLY_TOKEN_RIGHTS
from ._helpers import check_cli_operation, get_formatter, split_multi
from ._project_ref import PROJECT_HELP
from ._sync_doctor import finish_doctor, run_doctor
from ._sync_errors import sync_errors

_STATUS_LABEL = {
    "created": "Created",
    "overwritten": "Overwrote",
    "unchanged": "Unchanged",
    "would_create": "Would create",
    "would_overwrite": "Would overwrite",
    "conflict": "Exists with other content (needs --force)",
}

# The warnings[] code for a runner other than the GitHub-hosted default.
RUNNER_SHARED_CODE = "RUNNER_SHARED_WITH_PRODUCTION"


def checked_runs_on(formatter: Any, values: list[str] | None) -> tuple[str, ...] | None:
    """The labels of a repeatable ``--runs-on`` (a bad one exits 2); None when not given."""
    if values is None:
        return None
    labels = split_multi(values, label="--runs-on")
    if not labels:
        raise typer.BadParameter("--runs-on needs a runner label.")
    with sync_errors(formatter):
        return check_runs_on(labels)


def sync_ci_init(
    ctx: typer.Context,
    directory: Path = typer.Option(
        Path("."),
        "--directory",
        "-d",
        help="Sync directory (must contain .keboola/) inside a git repository",
    ),
    kbagent_version: str | None = typer.Option(
        None,
        "--kbagent-version",
        help="kbagent version the workflows install (default: the running version)",
    ),
    environment: str | None = typer.Option(
        None,
        "--environment",
        help="GitHub Environment the apply workflow runs in, with required reviewers "
        f"(default: the one the existing workflows use, else {DEFAULT_ENVIRONMENT})",
    ),
    runs_on: list[str] | None = typer.Option(
        None,
        "--runs-on",
        metavar="LABEL",
        help="Label of the GitHub runner every job runs on, for example a self-hosted one; "
        "repeat it for several labels (default: the runner the existing workflows use, else "
        f"{DEFAULT_RUNNER})",
    ),
    force: bool = typer.Option(
        False, "--force", help="Overwrite workflow files that exist with other content"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the files that would be written without writing them"
    ),
    verify: bool = typer.Option(
        False,
        "--verify",
        help="After writing, run 'sync doctor' (GitHub settings, workflows, project) and "
        "exit 1 when a check fails",
    ),
    project: str | None = typer.Option(
        None,
        "--project",
        "-p",
        help=f"{PROJECT_HELP}; used only by --verify (the token and marker checks)",
    ),
    plan_comment: bool | None = typer.Option(
        None,
        "--plan-comment/--no-plan-comment",
        help="Post the plan as a PR comment, which shows configuration to everyone who can read "
        "the repository, or write it to the job summary (default: what the existing workflows "
        "do, else a comment)",
    ),
) -> None:
    """Write GitHub Actions workflows that check pull requests and apply merges.

    Writes .github/workflows/kbagent-check.yml (pull requests: sync validate
    --changed and sync plan with a read-only token, posted as one PR comment or,
    with --no-plan-comment, the job summary; a fork PR gets offline validation
    only) and kbagent-apply.yml (push to the base branch from
    gitBranching.defaultBranch: sync push --activate-schedules in a GitHub
    Environment, never deleting; then commits back the state the push rewrote)
    and kbagent-apply-deletions.yml (run by hand: sync push --force, approved
    by the environment's reviewers) into the git repository that holds the sync
    directory. Also kbagent-drift.yml (sync drift --open-pr with the
    read-only token, scheduled hourly). GitHub can delay drift by hours. Run
    the workflow manually for an immediate check. Also kbagent-drift-reject.yml (a Drift PR closed without
    merging: sync reconcile --pr N --yes, then commit back). Only local
    files are written. Existing files with other content need --force; the
    workflows of another sync directory are never overwritten.
    --runs-on, --environment and --plan-comment / --no-plan-comment stay as
    the existing workflows have them when left out. A pull request can run any code
    on the runner, so a self-hosted one must be ephemeral and never serve a public repository.
    --verify then runs 'sync doctor' on the result.
    """
    formatter = get_formatter(ctx)
    runner = checked_runs_on(formatter, runs_on)
    if verify and not dry_run:  # before anything is written
        check_cli_operation(ctx, "sync.doctor")
    with sync_errors(formatter):
        result = ci_init(
            directory,
            kbagent_version=kbagent_version,
            environment=environment,
            force=force,
            dry_run=dry_run,
            plan_comment=plan_comment,
            runs_on=runner,
        ).to_dict()
    warn_shared_runner(formatter, result["runs_on"])

    if verify and not dry_run:
        report = run_doctor(ctx, formatter, directory, project, result["environment"])
        result["verify"] = report
        if not formatter.json_mode:
            _print_result(formatter, result)
            formatter.console.print("")
        finish_doctor(formatter, result if formatter.json_mode else report, report)
        return
    if formatter.json_mode:
        formatter.output(result)
        return
    _print_result(formatter, result)


def _print_result(formatter: Any, result: dict[str, Any]) -> None:
    formatter.console.print(f"Git repository: {result['git_root']}")
    for entry in result["files"]:
        label = _STATUS_LABEL.get(entry["status"], entry["status"])
        formatter.console.print(f"  {label}: {entry['path']}")
    s = result["required_settings"]
    formatter.console.print(
        f"\nkbagent {result['kbagent_version']}, base branch '{result['base_branch']}', "
        f"sync directory '{result['directory']}'."
    )
    _print_choices(formatter, result)
    formatter.console.print("Set up in the GitHub repository before the first run:")
    formatter.console.print(
        f"  - secret {s['secret']}: a Storage API token of the project, as an ENVIRONMENT "
        f"secret of {s['environment']} (not a repository secret), so only the jobs that "
        f"environment admits (apply, deletions, reject) can read it. It needs: {APPLY_TOKEN_RIGHTS}"
    )
    formatter.console.print(
        f"  - secret {s['readonly_secret']}: a READ-ONLY Storage token (pull request checks, "
        f"drift, digest): {READONLY_TOKEN_RIGHTS}"
    )
    formatter.console.print(s["readonly_exposure"])
    formatter.console.print(f"  - variable {s['variable']}: {s['variable_value']}")
    formatter.console.print(
        f"  - environment {s['environment']}: required reviewers (gate every apply, deletion "
        f"and rejection) and a deployment branch policy that allows only "
        f"'{result['base_branch']}'. For Drift PR rejection this must also be the repository default branch."
    )
    formatter.console.print(
        f"  - deletions: the apply never deletes; run the '{s['deletions_workflow']}' "
        "workflow by hand, the environment reviewers approve it"
    )
    formatter.console.print(
        # "\\[" keeps Rich from reading "[bot]" as a style tag.
        f"  - branch protection: optional {s['optional_push_secret']} only in the "
        f"{s['environment']} Environment if github-actions\\[bot] cannot push state commits. Remove any repository or organization copy."
    )
    formatter.console.print(
        f"  - Drift PRs: turn on '{s['actions_pr_setting']}' or use {s['optional_drift_secret']} "
        "for a dedicated bot whose reviews do not count towards required approvals. "
        "Pull requests: write only, no branch bypass. Updates (synchronize) via github.token "
        "may need manual approval (action_required)."
    )
    formatter.console.print(
        f"  - weekly digest (optional Slack): set the secret {s['optional_slack_secret']} "
        "to post a summary; the pinned issue 'kbagent weekly digest' is updated either way"
    )
    formatter.console.print(
        "  - KBAGENT_PREVIEW_VALUES=1 shares small table values with everyone who can read the private repository (off by default).\n"
        f"  - optional PR preview (off until variable {s['preview_variable']}=1). "
        "KBAGENT_OUTPUT_CHECK requests preview without a label on open, reopen and push "
        "for matching same-repo PRs and runs the matching transformation after apply. "
        f"Otherwise use the label {s['preview_label']}. It runs the PR's code with a "
        "WRITE token, so before you turn it on, REQUIRED: environment "
        f"{s['preview_environment']} with required reviewers, and {s['preview_secret']} as a "
        "secret of that environment ONLY (never a repository secret)"
    )
    if result["dry_run"]:
        if result["conflicts"]:
            formatter.warning(
                "The real run refuses the files that exist with other content; "
                "pass --force to overwrite them."
            )
        formatter.success("Dry run: nothing written.")
    else:
        formatter.success("Workflows written. Commit them in a pull request.")


def _print_choices(formatter: Any, result: dict[str, Any]) -> None:
    """The choices a re-run keeps, and what a self-hosted runner must be."""

    def kept(name: str) -> str:
        source = result[f"{name}_source"]
        return " (kept from the existing workflows)" if source == "workflows" else ""

    labels = result["runs_on"]
    plan = "a PR comment" if result["plan_comment"] else "the job summary"
    formatter.console.print(f"Runner: {', '.join(labels)}{kept('runs_on')}.")
    formatter.console.print(f"Environment: {result['environment']}{kept('environment')}.")
    formatter.console.print(f"Plan: {plan}{kept('plan_comment')}.")
    if labels != [DEFAULT_RUNNER]:
        formatter.console.print(
            "  If the runner is self-hosted: Linux with bash, git, gh, jq, curl and python3, and "
            "network to GitHub, PyPI and Keboola, and never for a public repository."
        )


def warn_shared_runner(formatter: Any, labels: list[str]) -> None:
    """Warn that pull requests and applies share a runner that may keep its state."""
    if labels == [DEFAULT_RUNNER]:
        return
    formatter.warning(
        f"Pull request checks and production applies both run on {', '.join(labels)}: a runner "
        "that keeps its state between jobs lets a pull request reach the production token of "
        "a later apply, so use ephemeral runners.",
        code=RUNNER_SHARED_CODE,
        runs_on=labels,
    )


def register(app: typer.Typer) -> None:
    """Mount ``ci-init`` onto the ``sync`` group's app."""
    app.command("ci-init")(sync_ci_init)
