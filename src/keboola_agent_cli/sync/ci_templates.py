"""GitHub Actions workflows that ``kbagent sync ci-init`` writes (#1065, PR mode).

Pure rendering: every function here takes :class:`CiTemplateParams` and
returns the text of one workflow file. Nothing reads or writes the disk.

The workflows:

- ``kbagent-check.yml`` (``pull_request`` touching the sync directory). A
  pull request from a branch of the repository runs ``sync validate
  --changed`` and ``sync plan --format markdown`` with the READ-ONLY token
  (secret ``KBC_TOKEN_READONLY``, set only on those two steps, never on the
  job; the workflow references no write token) and posts the plan as ONE pull
  request comment whose first line is :data:`PLAN_MARKER`, updated in place --
  or, with ``--no-plan-comment``, writes it to the job summary (a comment
  shows configuration to everyone who can read the repository). A plan over
  :data:`COMMENT_BYTE_LIMIT` is cut at a UTF-8 character boundary and the full
  plan is uploaded as the ``kbagent-plan`` artifact, linked from the cut. A
  pull request from a fork gets no token at all: only ``sync validate
  --changed --offline``, no plan, no comment.
- ``kbagent-apply.yml`` (``push`` to the base branch): one ``concurrency``
  group per project, never cancelled in progress; a GitHub Environment so the
  repository can require reviewers; ``sync push --activate-schedules
  --change-description "PR #N <sha> by <login>: <title>"``, NEVER with
  ``--force``: the deletions it holds back are listed in the job summary.
- ``kbagent-apply-deletions.yml`` (``workflow_dispatch``, same environment and
  concurrency group): applies the held-back deletions with ``sync push
  --force`` on the base branch tip, so a deletion always needs its own run
  that the environment's reviewers approve. One label on one pull request
  cannot authorize it, since one apply run can cover several merges.

The apply workflows and the drift reject ALWAYS (also after a failure or a cancel) commit
back the files the push rewrote under the sync directory, plus its
``.keboola/``, with ``[skip ci]``, so the next run never loses that state and
creates configurations twice.

- ``kbagent-drift.yml`` (hourly ``schedule`` + ``workflow_dispatch``, one run
  at a time per project): ``sync drift --open-pr`` on the base branch with the
  READ-ONLY token; changes made outside git (Keboola UI) come back as Drift
  PRs (label ``kbagent-drift``, branches ``kbagent-drift/...``).
- ``kbagent-drift-reject.yml`` (``pull_request`` ``closed`` only):
  rejection is EXPLICIT (#1065 W16, D6 = B). Only a Drift PR closed WITHOUT
  merging that ALREADY carries :data:`DRIFT_REJECT_LABEL` when it is closed
  (same repository, drift label and branch prefix checked) means "keep git";
  a plain close changes nothing, and so does the label added after the close
  (one event, one run: reopen and close again to reject a closed PR).
  The ``preview`` job posts ``sync reconcile --pr N --dry-run`` (configs
  and versions) as a PR comment with the read-only token; the ``apply`` job then
  waits for the production environment's approval and runs ``sync reconcile
  --pr N --yes`` with the write token, and commits back like the apply.
  The reject workflow has NO workflow-level concurrency: GitHub admits a run
  into a group before any job ``if:`` is evaluated, so a group shared with
  the apply would let every PR ``closed`` event replace a
  waiting apply run (one pending run per group) and leave a merge unapplied.
  Only the ``apply`` job has a group, job-level (evaluated after its ``if:``
  and ``needs``), and one per Drift PR (``kbagent-reject-<project>-<PR>``), so
  a rejection never replaces a pending apply nor another PR's rejection. A
  rejection may then run beside an apply: both write through ``If-Match`` /
  the reconcile's version guard, so a config both touch is refused
  (``SYNC_CONFLICT``), never silently overwritten, and the commit-back
  rebases and retries. kbagent's own closes (drift rebuild / replace /
  close_empty, ``drift-merge``) remove the drift label first and never add the
  reject label, so they never trigger it.

- ``kbagent-digest.yml`` (weekly) and the check's PR label step live in
  :mod:`.ci_templates_digest` (#1065, W21).

Adding a workflow: write a ``_render_<name>`` function and add a
:class:`WorkflowTemplate` to :data:`WORKFLOWS`. ``ci-init`` writes every
entry of that tuple.

Authentication is kbagent's headless mode: ``KBAGENT_PROJECT_FROM_ENV=1``,
``KBC_TOKEN`` from a repository secret, ``KBC_STORAGE_API_URL`` from the
repository variable of that name, and ``--project __env__``. The token
reaches kbagent only as an environment variable; GitHub masks secrets.

Values are interpolated into YAML and shell text, so the service checks each
one against a strict pattern first (directory, branch, version,
environment, runner labels). Untrusted values (pull request titles, logins) never appear in
``${{ }}`` expressions inside ``run:`` scripts: they travel through ``env:``
and step outputs, which the shell reads as data.

Third-party actions are pinned by full commit SHA (a moved tag cannot change
what runs next to the production token); ``actions/*`` by major version.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .ci_output_check import POST_APPLY
from .ci_templates_digest import (
    DIGEST_FILENAME,
    label_step,
    owners_check_step,
    render_digest,
)

# First line of the plan comment. `sync plan --format markdown` starts its
# output with it; the check workflow finds its own earlier comment by it.
PLAN_MARKER = "<!-- kbagent-sync-plan -->"

# Repository secrets and variable the workflows read.
TOKEN_SECRET = "KBC_TOKEN"
READONLY_TOKEN_SECRET = "KBC_TOKEN_READONLY"
PUSH_TOKEN_SECRET = "KBAGENT_PUSH_TOKEN"
STACK_URL_VARIABLE = "KBC_STORAGE_API_URL"

WORKFLOWS_DIR = ".github/workflows"
CHECK_FILENAME = "kbagent-check.yml"
APPLY_FILENAME = "kbagent-apply.yml"
DELETIONS_FILENAME = "kbagent-apply-deletions.yml"
DELETIONS_WORKFLOW_NAME = "kbagent apply deletions"
DRIFT_FILENAME = "kbagent-drift.yml"
DRIFT_REJECT_FILENAME = "kbagent-drift-reject.yml"
# `sync drift --open-pr` labels its PRs with this and names their branches so.
DRIFT_LABEL = "kbagent-drift"
DRIFT_REJECT_LABEL = "kbagent-reject"
# First line of the reject preview comment.
REJECT_PREVIEW_MARKER = "<!-- kbagent-reject-preview -->"
DRIFT_BRANCH_PREFIX = "kbagent-drift/"
# The repository setting without which github.token cannot open a PR (off by default).
ACTIONS_PR_SETTING = (
    "Settings > Actions > General > Workflow permissions > "
    "Allow GitHub Actions to create and approve pull requests"
)
# Two causes fail the drift run (#1065 b5 D3): a conflict, or a refused Drift PR.
# No backtick: the hint is inside a double-quoted shell echo.
DRIFT_PR_FAILURE_HINT = (
    "If the log lists a configuration changed in Keboola AND in git (SYNC_CONFLICT), no "
    "Drift PR can carry it: keep git's version with the 'kbagent sync reconcile' command "
    "the log prints for it, or keep Keboola's by reverting the merged change in a pull "
    "request. If the drift run failed creating or updating a Drift PR: GitHub refuses pull requests "
    f"from github.token unless '{ACTIONS_PR_SETTING}' is on. Turn it on, or set the "
    f"{PUSH_TOKEN_SECRET} secret to a GitHub App or fine-grained token that may open pull "
    "requests (then kbagent-check.yml runs on the Drift PRs without a manual approval). "
    "The kbagent-drift/... "
    "branch may already be pushed; the next run opens its PR."
)
# Hourly, off the full hour (GitHub delays runs scheduled at :00 most).
DRIFT_CRON = "17 * * * *"

# A GitHub comment holds at most 65536 characters; leave room for the note.
COMMENT_BYTE_LIMIT = 60000

_CHECKOUT = "actions/checkout@v5"
_UPLOAD_ARTIFACT = "actions/upload-artifact@v4"
# Third-party: full commit SHA, version in the comment.
_SETUP_UV = "astral-sh/setup-uv@37802adc94f370d6bfd71619e3f0bf239e1f3b78  # v7.6.0"

_STATE_COMMIT_SUBJECT = "kbagent: record sync push state"

_SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"
_FORK = "github.event.pull_request.head.repo.full_name != github.repository"

# Cuts a UTF-8 file to at most LIMIT bytes on a character boundary (never in
# the middle of a multibyte character) and prints `true` when it cut. Runs as
# `python3 - SRC DST LIMIT` on the runner; tests run the same text.
TRUNCATE_PLAN_PY = """\
import sys

src, dst, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(src, "rb") as fh:
    data = fh.read()
cut = len(data)
if cut > limit:
    cut = limit
    # data[cut] is the first byte left out: a continuation byte (10xxxxxx)
    # means the character straddles the limit, so leave it out whole.
    while cut > 0 and data[cut] & 0xC0 == 0x80:
        cut -= 1
with open(dst, "wb") as fh:
    fh.write(data[:cut])
print("true" if cut < len(data) else "false")
"""

# The runner of every job unless `sync ci-init --runs-on` names another.
DEFAULT_RUNNER = "ubuntu-latest"
_RUNNER_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


# GitHub Environment names; also safe inside single quotes in YAML.
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,255}")


def is_environment_name(name: str) -> bool:
    """Whether *name* can go into a workflow as a GitHub Environment."""
    return _ENVIRONMENT_NAME.fullmatch(name) is not None


def is_runner_label(label: str) -> bool:
    """Whether *label* can go into a workflow: no YAML syntax, no ``${{ }}`` expression."""
    return _RUNNER_LABEL.fullmatch(label) is not None


@dataclass(frozen=True)
class CiTemplateParams:
    """Everything a workflow template needs.

    Attributes:
        directory: The sync directory relative to the git root, POSIX style;
            ``"."`` when the sync directory is the repository root.
        base_branch: The branch merges land on (``gitBranching.defaultBranch``).
        kbagent_version: The kbagent version the workflows install.
        environment: The GitHub Environment the apply jobs run in.
        project_id: The Keboola project ID from the manifest (concurrency key).
        plan_comment: Post the plan as a PR comment (else the job summary).
        runs_on: The runner labels of every job (a job needs a runner with all of them).
    """

    directory: str
    base_branch: str
    kbagent_version: str
    environment: str
    project_id: str
    plan_comment: bool = True
    runs_on: tuple[str, ...] = (DEFAULT_RUNNER,)

    @property
    def runs_on_yaml(self) -> str:
        """The ``runs-on:`` value. Quoted, so a label like ``true`` stays a string."""
        if self.runs_on == (DEFAULT_RUNNER,):
            return DEFAULT_RUNNER
        quoted = [f"'{label}'" for label in self.runs_on]
        return quoted[0] if len(quoted) == 1 else f"[{', '.join(quoted)}]"


@dataclass(frozen=True)
class WorkflowTemplate:
    """One workflow file ``ci-init`` writes."""

    name: str
    filename: str
    render: Callable[[CiTemplateParams], str]

    @property
    def path(self) -> str:
        """The file path relative to the git root."""
        return f"{WORKFLOWS_DIR}/{self.filename}"


def _paths_block(params: CiTemplateParams, indent: str, extra: tuple[str, ...] = ()) -> str:
    """The ``paths:`` filter for the sync directory; empty at the repository root."""
    if params.directory == ".":
        return ""
    lines = [f"{indent}paths:", f"{indent}  - '{params.directory}/**'"]
    lines += [f"{indent}  - '{p}'" for p in extra]
    return "\n".join(lines) + "\n"


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "".join(f"{pad}{line}\n" if line else "\n" for line in text.splitlines())


def _headless_env(secret: str, indent: str) -> str:
    """kbagent headless auth from *secret* (``--project __env__``)."""
    return (
        f'{indent}KBAGENT_PROJECT_FROM_ENV: "1"\n'
        f"{indent}KBC_TOKEN: ${{{{ secrets.{secret} }}}}\n"
        f"{indent}KBC_STORAGE_API_URL: ${{{{ vars.{STACK_URL_VARIABLE} }}}}\n"
    )


def _base_env(params: CiTemplateParams) -> str:
    """Job-level env every workflow has: the sync directory, no self-update."""
    return (
        "      # The pinned version must stay: no startup self-update in CI.\n"
        '      KBAGENT_AUTO_UPDATE: "false"\n'
        f"      SYNC_DIR: '{params.directory}'\n"
    )


def _install_steps(params: CiTemplateParams) -> str:
    """Install the pinned kbagent: the release wheel first, PyPI as the fallback.

    Same order as ``install.sh``: the prebuilt wheel attached to the GitHub
    release needs no source build; it is attached a few minutes after the
    release, so a missing asset falls back to the same version from PyPI.
    """
    return (
        "      - name: Install uv\n"
        f"        uses: {_SETUP_UV}\n"
        "        with:\n"
        "          # Only `uv tool install` runs here: no lock file to key a cache on.\n"
        "          enable-cache: false\n"
        "      - name: Install kbagent\n"
        "        env:\n"
        f'          KBAGENT_VERSION: "{params.kbagent_version}"\n'
        "        run: |\n"
        '          wheel="https://github.com/keboola/cli/releases/download/'
        'v${KBAGENT_VERSION}/keboola_cli-${KBAGENT_VERSION}-py3-none-any.whl"\n'
        '          if curl -fsSL -I "$wheel" >/dev/null 2>&1; then\n'
        '            uv tool install "keboola-cli @ ${wheel}"\n'
        "          else\n"
        '            uv tool install "keboola-cli==${KBAGENT_VERSION}"\n'
        "          fi\n"
        "          kbagent version\n"
    )


# --------------------------------------------------------------------------- #
# kbagent-check.yml
# --------------------------------------------------------------------------- #

_RUN_URL = "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
# validate / plan read the open Drift PRs with gh (OVERLAPS_OPEN_DRIFT, W15).
_GH_READ = "          GH_TOKEN: ${{ github.token }}\n"
_PUBLISH_IF = f"${{{{ !cancelled() && {_SAME_REPO} }}}}"


def _prepare_plan_step() -> str:
    """plan.md -> body.md: the marker first, cut on a UTF-8 boundary when too long."""
    return (
        "      - name: Prepare the plan\n"
        "        id: body\n"
        f"        if: {_PUBLISH_IF}\n"
        "        env:\n"
        f"          MARKER: '{PLAN_MARKER}'\n"
        f"          RUN_URL: {_RUN_URL}\n"
        "        run: |\n"
        '          plan="$RUNNER_TEMP/plan.md"\n'
        '          body="$RUNNER_TEMP/body.md"\n'
        '          if [ -s "$plan" ] && [ "$(head -n 1 "$plan")" = "$MARKER" ]; then\n'
        f'            truncated=$(python3 - "$plan" "$body" {COMMENT_BYTE_LIMIT} <<\'PY\'\n'
        f"{_indent(TRUNCATE_PLAN_PY, 10)}"
        "          PY\n"
        "            )\n"
        "          else\n"
        '            printf "%s\\n**kbagent sync plan failed.** See the run log: %s\\n" '
        '"$MARKER" "$RUN_URL" > "$body"\n'
        "            truncated=false\n"
        "          fi\n"
        '          echo "truncated=$truncated" >> "$GITHUB_OUTPUT"\n'
        "      # A cut plan links the whole plan, kept as an artifact.\n"
        "      - name: Keep the full plan\n"
        "        id: full_plan\n"
        f"        if: ${{{{ !cancelled() && {_SAME_REPO} "
        "&& steps.body.outputs.truncated == 'true' }}\n"
        f"        uses: {_UPLOAD_ARTIFACT}\n"
        "        with:\n"
        "          name: kbagent-plan\n"
        "          path: ${{ runner.temp }}/plan.md\n"
    )


def _truncation_note() -> str:
    return (
        '          if [ "$TRUNCATED" = "true" ]; then\n'
        '            printf "\\n\\n_Plan truncated. The full plan: %s_\\n" '
        '"${ARTIFACT_URL:-$RUN_URL}" >> "$body"\n'
        "          fi\n"
    )


# The name of the step that posts the plan as a PR comment. `change finish`
# looks for it: the plan goes into a PR body only when the check workflow
# posts plan comments (one switch, `sync ci-init --no-plan-comment`, governs both).
PLAN_COMMENT_STEP = "Post the plan comment"
PLAN_SUMMARY_STEP = "Write the plan to the job summary"


def plan_comments_enabled(git_root: Path) -> bool:
    """True when the repository's check workflow posts the plan as a PR comment."""
    try:
        text = (git_root / WORKFLOWS_DIR / CHECK_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return f"- name: {PLAN_COMMENT_STEP}" in text


def _publish_plan_step(params: CiTemplateParams) -> str:
    """The plan in the job summary (check job) or as ONE PR comment (publish job)."""
    if not params.plan_comment:
        return (
            f"      - name: {PLAN_SUMMARY_STEP}\n"
            f"        if: {_PUBLISH_IF}\n"
            "        env:\n"
            f"          MARKER: '{PLAN_MARKER}'\n"
            f"          RUN_URL: {_RUN_URL}\n"
            "          TRUNCATED: ${{ steps.body.outputs.truncated }}\n"
            "          ARTIFACT_URL: ${{ steps.full_plan.outputs.artifact-url }}\n"
            "        run: |\n"
            '          body="$RUNNER_TEMP/body.md"\n'
            f"{_truncation_note()}"
            '          cat "$body" >> "$GITHUB_STEP_SUMMARY"\n'
        )
    return (
        f"      - name: {PLAN_COMMENT_STEP}\n"
        "        env:\n"
        f"          MARKER: '{PLAN_MARKER}'\n"
        f"          RUN_URL: {_RUN_URL}\n"
        "          TRUNCATED: ${{ needs.check.outputs.truncated }}\n"
        "          ARTIFACT_URL: ${{ needs.check.outputs.artifact_url }}\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "        run: |\n"
        '          body="$RUNNER_TEMP/body.md"\n'
        f"{_truncation_note()}"
        '          jq -Rs "{body: .}" "$body" > "$RUNNER_TEMP/payload.json"\n'
        "          # Only our own comment whose FIRST LINE is the marker: another\n"
        "          # user's comment cannot be edited with this token.\n"
        '          id=$(gh api --paginate "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/comments" \\\n'
        '            --jq \'.[] | select(.user.login == "github-actions[bot]") '
        '| select((.body | split("\\n")[0] | rtrimstr("\\r")) == env.MARKER) '
        "| .id' | head -n 1)\n"
        '          if [ -n "$id" ]; then\n'
        '            gh api -X PATCH "repos/${GITHUB_REPOSITORY}/issues/comments/${id}" \\\n'
        '              --input "$RUNNER_TEMP/payload.json" > /dev/null\n'
        "          else\n"
        '            gh api -X POST "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/comments" \\\n'
        '              --input "$RUNNER_TEMP/payload.json" > /dev/null\n'
        "          fi\n"
    )


_DOWNLOAD_ARTIFACT = "actions/download-artifact@v4"
PLAN_DATA_ARTIFACT = "kbagent-plan-data"


def _plan_step() -> str:
    """One ``sync plan`` run: the JSON for the labels, its ``markdown`` for the comment."""
    return (
        "      - name: Plan\n"
        f"        if: {_PUBLISH_IF}\n"
        "        env:\n"
        f"{_headless_env(READONLY_TOKEN_SECRET, '          ')}"
        f"{_GH_READ}"
        "        run: |\n"
        '          kbagent sync doctor --workflow check --project __env__ --directory "$SYNC_DIR"\n'
        '          raw=$(mktemp "$RUNNER_TEMP/kbagent-plan.XXXXXXXX")\n'
        "          trap 'rm -f -- \"$raw\"' EXIT\n"
        "          set +e\n"
        '          kbagent --json sync plan --project __env__ --directory "$SYNC_DIR" '
        '--format markdown > "$raw"\n'
        "          status=$?\n"
        "          set -e\n"
        "          jq -r '.data.markdown // empty' \"$raw\" "
        '> "$RUNNER_TEMP/plan.md" || : > "$RUNNER_TEMP/plan.md"\n'
        # Only label inputs may cross the job boundary, never diff details.
        "          jq '.data | {branch_path, changes: [.changes[]? | {path,risk}], "
        "skipped_deletions: [.skipped_deletions[]? | {path}], "
        "refused_creates: [.refused_creates[]? | {path}]}' "
        '  "$raw" > "$RUNNER_TEMP/plan.json"\n'
        '          exit "$status"\n'
    )


def _render_check(params: CiTemplateParams) -> str:
    # A required check must resolve even for PRs outside the sync directory.
    publish = "one PR comment" if params.plan_comment else "the job summary"
    return (
        "# Generated by `kbagent sync ci-init`. Validates a pull request and writes\n"
        f"# the plan of what merging it changes in Keboola to {publish}.\n"
        "name: kbagent check\n"
        '"on":\n'
        "  pull_request:\n"
        "# Read-only by default: only the publish job may write (comment, labels).\n"
        "permissions:\n"
        "  contents: read\n"
        "concurrency:\n"
        "  group: kbagent-check-${{ github.event.pull_request.number }}\n"
        "  cancel-in-progress: true\n"
        "jobs:\n"
        "  check:\n"
        "    name: kbagent-check\n"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    # pull-requests: read -- validate and plan list the open Drift PRs (W15).\n"
        "    permissions:\n"
        "      contents: read\n"
        "      pull-requests: read\n"
        "    outputs:\n"
        "      truncated: ${{ steps.body.outputs.truncated }}\n"
        "      artifact_url: ${{ steps.full_plan.outputs.artifact-url }}\n"
        "    # No token at job level: only the two steps that need Keboola get the\n"
        f"    # READ-ONLY token ({READONLY_TOKEN_SECRET}); a fork pull request gets none.\n"
        "    env:\n"
        f"{_base_env(params)}"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        "        # Full history: the plan compares the PR with origin/<base> to see an\n"
        "        # edit of OWNERS.yml / CODEOWNERS (a shallow checkout has no base ref).\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        f"{_install_steps(params)}"
        "      # A failed validation fails the job; the plan is still written.\n"
        "      - name: Validate\n"
        f"        if: ${{{{ {_SAME_REPO} }}}}\n"
        "        env:\n"
        f"{_headless_env(READONLY_TOKEN_SECRET, '          ')}"
        f"{_GH_READ}"
        "        run: |\n"
        '          kbagent sync doctor --workflow check --project __env__ --directory "$SYNC_DIR"\n'
        '          kbagent sync validate --changed --project __env__ --directory "$SYNC_DIR"\n'
        "      # A fork gets no secrets: local checks only, no plan, no comment.\n"
        "      - name: Validate offline (fork)\n"
        f"        if: ${{{{ {_FORK} }}}}\n"
        '        run: kbagent sync validate --changed --offline --directory "$SYNC_DIR"\n'
        f"{owners_check_step()}"
        f"{_plan_step()}"
        f"{_prepare_plan_step()}"
        f"{'' if params.plan_comment else _publish_plan_step(params)}"
        "      - name: Keep the plan for the publish job\n"
        f"        if: {_PUBLISH_IF}\n"
        f"        uses: {_UPLOAD_ARTIFACT}\n"
        "        with:\n"
        f"          name: {PLAN_DATA_ARTIFACT}\n"
        "          path: |\n"
        "            ${{ runner.temp }}/plan.json\n"
        "            ${{ runner.temp }}/body.md\n"
        "          if-no-files-found: ignore\n"
        "  # The only job that may write: the PR comment and the PR labels.\n"
        "  publish:\n"
        "    name: kbagent-publish\n"
        "    needs: check\n"
        f"    if: {_PUBLISH_IF}\n"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    permissions:\n"
        "      contents: read\n"
        "      issues: write\n"
        "      pull-requests: write\n"
        "    env:\n"
        f"{_base_env(params)}"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        f"{_install_steps(params)}"
        "      - name: Get the plan\n"
        f"        uses: {_DOWNLOAD_ARTIFACT}\n"
        "        with:\n"
        f"          name: {PLAN_DATA_ARTIFACT}\n"
        "          path: ${{ runner.temp }}\n"
        f"{_publish_plan_step(params) if params.plan_comment else ''}"
        f"{label_step()}"
    )


# --------------------------------------------------------------------------- #
# kbagent-apply.yml / kbagent-apply-deletions.yml
# --------------------------------------------------------------------------- #


def _apply_header(
    params: CiTemplateParams,
    name: str,
    trigger: str,
    comment: str,
    job_if: str = "",
    *,
    pre_jobs: str = "",
    needs: str = "",
    pr_permission: str = "read",
    job_concurrency: str = "",
    job_permissions: str = "",
) -> str:
    job_condition = f"    if: {job_if}\n" if job_if else ""
    job_needs = f"    needs: {needs}\n" if needs else ""
    if job_concurrency:
        workflow_group = ""
        job_group = (
            "    # Job-level: GitHub evaluates it after the job's if/needs, so only a\n"
            "    # real rejection enters it, and one group per Drift PR never replaces\n"
            "    # a pending apply run or another PR's rejection.\n"
            "    concurrency:\n"
            f"      group: {job_concurrency}\n"
            "      cancel-in-progress: false\n"
        )
    else:
        workflow_group = (
            "# One apply at a time per project (both apply workflows share the group),\n"
            "# never cancelled half-way. GitHub keeps only the newest waiting run and\n"
            "# cancels an older waiting one; the newest checks out the branch tip, so it\n"
            "# applies every merge of the replaced run too.\n"
            "concurrency:\n"
            f"  group: kbagent-apply-{params.project_id}\n"
            "  cancel-in-progress: false\n"
        )
        job_group = ""
    return (
        f"{comment}"
        f"name: {name}\n"
        '"on":\n'
        f"{trigger}"
        "permissions:\n"
        "  contents: write\n"
        f"  pull-requests: {pr_permission}\n"
        f"{workflow_group}"
        "jobs:\n"
        f"{pre_jobs}"
        "  apply:\n"
        f"    name: {name.replace(' ', '-')}\n"
        f"{job_needs}"
        f"{job_condition}"
        f"{job_group}"
        f"{job_permissions}"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    # Require reviewers on this environment to gate every apply.\n"
        f"    environment: '{params.environment}'\n"
        "    env:\n"
        f"{_headless_env(TOKEN_SECRET, '      ')}"
        f"{_base_env(params)}"
        f"      BASE_BRANCH: '{params.base_branch}'\n"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        "        with:\n"
        "          # The branch tip, not the triggering commit: it holds the state\n"
        "          # the previous apply committed back.\n"
        f"          ref: '{params.base_branch}'\n"
        "          # Full history: the receipt names every PR since the last apply.\n"
        "          fetch-depth: 0\n"
        f"          # Optional {PUSH_TOKEN_SECRET}: a token branch protection lets push.\n"
        f"          token: ${{{{ secrets.{PUSH_TOKEN_SECRET} || github.token }}}}\n"
        f"{_install_steps(params)}"
        "      - name: Verify Storage rights\n"
        f'        run: kbagent sync doctor --workflow {name.removeprefix("kbagent ").replace(" ", "-")} --project __env__ --directory "$SYNC_DIR"\n'
        "      - name: Record the tree before the push\n"
        "        run: |\n"
        "          export LC_ALL=C\n"
        '          git ls-files -m -o -d --exclude-standard -z -- "$SYNC_DIR" '
        '| sort -zu > "$RUNNER_TEMP/kbagent-dirty-before"\n'
    )


def _push_step(force: bool) -> str:
    """``sync push`` with its JSON result kept for the summary; exits like the push."""
    flag = " --force" if force else ""
    return (
        "      - name: Push to Keboola\n"
        "        id: push\n"
        "        env:\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "          CHANGE_DESCRIPTION: ${{ steps.pr.outputs.description }}\n"
        "          # --included-pr N per PR (digits only, from `sync receipt prs`).\n"
        "          INCLUDED_PRS: ${{ steps.pr.outputs.included }}\n"
        "        run: |\n"
        "          set +e\n"
        f'          kbagent --json sync push --project __env__ --directory "$SYNC_DIR"{flag} '
        '--activate-schedules --change-description "$CHANGE_DESCRIPTION" $INCLUDED_PRS '
        '> "$RUNNER_TEMP/push.json"\n'
        "          status=$?\n"
        "          set -e\n"
        '          cat "$RUNNER_TEMP/push.json"\n'
        '          exit "$status"\n'
    )


def _commit_back_steps() -> str:
    """Stage only what the push rewrote under the sync directory, plus its .keboola/."""
    script = (
        "export LC_ALL=C\n"
        'before="$RUNNER_TEMP/kbagent-dirty-before"\n'
        'after="$RUNNER_TEMP/kbagent-dirty-after"\n'
        'rewritten="$RUNNER_TEMP/kbagent-rewritten"\n'
        '[ -f "$before" ] || : > "$before"\n'
        'git ls-files -m -o -d --exclude-standard -z -- "$SYNC_DIR" | sort -zu > "$after"\n'
        'comm -z -13 "$before" "$after" > "$rewritten"\n'
        'if [ ! -s "$rewritten" ]; then\n'
        '  echo "Nothing to commit back."\n'
        "  exit 0\n"
        "fi\n"
        'git config user.name "github-actions[bot]"\n'
        'git config user.email "41898282+github-actions[bot]@users.noreply.github.com"\n'
        "# This run's receipt (none when the push refused first). It reaches git only\n"
        "# with this state, so state_persisted is true there.\n"
        'receipt=$(find "$SYNC_DIR/.keboola/receipts" -maxdepth 1 -name "*.json" -newer "$before" '
        "2>/dev/null | sort | tail -n 1)\n"
        'finalize() { [ -z "$receipt" ] || kbagent sync receipt finalize "$1" --receipt '
        '"$(basename "$receipt")" --directory "$SYNC_DIR" > /dev/null || true; }\n'
        "finalize --persisted\n"
        'xargs -0 git add -A -- < "$rewritten"\n'
        'git add -A -- "$SYNC_DIR/.keboola"\n'
        "if git diff --cached --quiet; then\n"
        '  echo "Nothing to commit back."\n'
        "  exit 0\n"
        "fi\n"
        f'git commit -m "{_STATE_COMMIT_SUBJECT} for ${{GITHUB_SHA::7}} [skip ci]"\n'
        "for attempt in 1 2 3; do\n"
        '  if git push origin "HEAD:${BASE_BRANCH}"; then exit 0; fi\n'
        '  git pull --rebase origin "$BASE_BRANCH" || { git rebase --abort 2>/dev/null || true; break; }\n'
        "done\n"
        'git format-patch -1 HEAD -o "$RUNNER_TEMP/kbagent-state"\n'
        "finalize --not-persisted\n"
        'echo "::error::Could not push the sync state (new IDs, ciphertext, manifest) back to '
        "${BASE_BRANCH}. Most likely branch protection blocks this workflow: allow "
        f"github-actions[bot] to push to ${{BASE_BRANCH}}, or set the {PUSH_TOKEN_SECRET} "
        "secret to a GitHub App or fine-grained token that may push. Until then, apply the "
        "patch in the kbagent-state artifact by hand BEFORE the next merge, or the next "
        'apply creates the same configurations again."\n'
        "exit 1\n"
    )
    return (
        "      # always(), not !cancelled(): a push that failed or was cancelled may\n"
        "      # already have created configurations, and their IDs must reach git,\n"
        "      # or the next run creates them again.\n"
        "      - name: Commit back the pushed state\n"
        "        if: ${{ always() }}\n"
        "        run: |\n"
        f"{_indent(script, 10)}"
        "      - name: Keep the state that could not be pushed\n"
        "        if: ${{ failure() }}\n"
        f"        uses: {_UPLOAD_ARTIFACT}\n"
        "        with:\n"
        "          name: kbagent-state\n"
        "          path: ${{ runner.temp }}/kbagent-state/\n"
        "          if-no-files-found: ignore\n"
        f"{_receipt_steps()}"
    )


RECEIPT_SUMMARY_JQ = (
    '"### Apply receipt \\(.receipt)\\n\\nStatus: **\\(.status)**, commit '
    '\\(.source_sha[0:12]), PRs: \\(.included_prs | map("#\\(.)") | join(", ")), state '
    'persisted: \\(.state_persisted)\\n", (.configs[] | "- `\\(.component_id)/\\(.config_id)` '
    '\\(.change_type) version \\(.version // "?")" + (if .error != "" then " -- NOT APPLIED (\\(.error_code // "error"))" else "" '
    "end))"
)


def _receipt_steps() -> str:
    """The receipt this run wrote: job summary, then the ``kbagent-receipt`` artifact (W14).

    Found as the newest receipt file changed after the push started (the
    marker file of "Record the tree before the push"), so an older receipt is
    never shown for a run whose push refused before writing one.
    """
    script = (
        'marker="$RUNNER_TEMP/kbagent-dirty-before"\n'
        'dir="$SYNC_DIR/.keboola/receipts"\n'
        '[ -d "$dir" ] && [ -f "$marker" ] || exit 0\n'
        'f=$(find "$dir" -maxdepth 1 -name "*.json" -newer "$marker" | sort | tail -n 1)\n'
        '[ -n "$f" ] || exit 0\n'
        'echo "path=$f" >> "$GITHUB_OUTPUT"\n'
        f'jq -r \'{RECEIPT_SUMMARY_JQ}\' "$f" >> "$GITHUB_STEP_SUMMARY" || true\n'
    )
    return (
        "      - name: Show the apply receipt\n"
        "        id: receipt\n"
        "        if: ${{ always() }}\n"
        "        run: |\n"
        f"{_indent(script, 10)}"
        "      - name: Keep the apply receipt\n"
        "        if: ${{ always() && steps.receipt.outputs.path != '' }}\n"
        f"        uses: {_UPLOAD_ARTIFACT}\n"
        "        with:\n"
        "          name: kbagent-receipt\n"
        "          path: ${{ steps.receipt.outputs.path }}\n"
    )


# `sync receipt prs` warnings (top-level `warnings` of the --json envelope) as
# job-log lines; control characters (CR/LF too) -> space, at most 300 characters.
RECEIPT_PRS_WARNINGS_JQ = (
    r'def one: tostring | gsub("[[:cntrl:]]+"; " ") | .[0:300]; '
    r'.warnings // [] | .[] | "warning: \(.code // "?" | one): \(.message // "" | one)"'
)


# The SCHEDULE_NOT_REGISTERED warning of `sync push` as job-summary Markdown. Names come
# from configurations: control characters and the Markdown that ends a code span go.
UNREGISTERED_SUMMARY_JQ = (
    r'def cell: tostring | gsub("[[:cntrl:]`|<>]+"; " ") | .[0:200]; '
    r'.warnings // [] | .[] | select(.code == "SCHEDULE_NOT_REGISTERED") | '
    r'"### \(.schedules | length) schedule(s) do not run as their files say\n", '
    r'(.schedules[] | "- `\(.config_id | cell)` \(.name | cell): \(.problem | cell)"), '
    r'"\nThis apply did not change them. To activate one, change it in a pull request '
    r'(its description is enough).\n"'
)


def _render_apply(params: CiTemplateParams) -> str:
    trigger = (
        f"  push:\n    branches:\n      - '{params.base_branch}'\n{_paths_block(params, '    ')}"
    )
    # Every PR merged since the last applied receipt (a run that waited covers
    # several merges): the change description names them all (W14).
    find_pr = (
        '          kbagent --json sync receipt prs --directory "$SYNC_DIR" > "$RUNNER_TEMP/prs.json"\n'
        "          # Why an author or title is missing (gh could not read the PR) goes to\n"
        "          # the job log, one line per warning.\n"
        f"          jq -r '{RECEIPT_PRS_WARNINGS_JQ}' \"$RUNNER_TEMP/prs.json\" || true\n"
        "          description=$(jq -r '.data.change_description' \"$RUNNER_TEMP/prs.json\")\n"
        '          included=$(jq -r \'[.data.prs[].number | "--included-pr \\(.)"] | join(" ")\' '
        '"$RUNNER_TEMP/prs.json")\n'
    )
    skipped = (
        'f="$RUNNER_TEMP/push.json"\n'
        '[ -s "$f" ] || exit 0\n'
        "n=$(jq '.data.skipped_deletions // [] | length' \"$f\" 2>/dev/null || echo 0)\n"
        '[ "$n" -gt 0 ] || exit 0\n'
        "{\n"
        '  echo "### ${n} deletion(s) not applied"\n'
        "  echo\n"
        f'  echo "This workflow never deletes. Run **{DELETIONS_WORKFLOW_NAME}** '
        f'({DELETIONS_FILENAME}); the environment reviewers approve it."\n'
        "  echo\n"
        '  jq -r \'.data.skipped_deletions[] | "- `\\(.component_id)/\\(.config_id)`" '
        '+ (if .is_row then " (row)" else "" end) + " \\(.config_name // "")"\' "$f"\n'
        '} >> "$GITHUB_STEP_SUMMARY"\n'
    )
    unregistered = (
        'f="$RUNNER_TEMP/push.json"\n'
        '[ -s "$f" ] || exit 0\n'
        f'jq -r \'{UNREGISTERED_SUMMARY_JQ}\' "$f" >> "$GITHUB_STEP_SUMMARY" || true\n'
    )
    return (
        _apply_header(
            params,
            "kbagent apply",
            trigger,
            "# Generated by `kbagent sync ci-init`. Applies merged pull requests to\n"
            "# Keboola with `sync push` (never deletes), then commits back what the\n"
            f"# push rewrote. Deletions: {DELETIONS_FILENAME}.\n",
        )
        + "      - name: Find the merged pull requests\n"
        "        id: pr\n"
        "        env:\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "        run: |\n"
        f"{find_pr}"
        "          {\n"
        '            echo "description<<KBAGENT_EOF"\n'
        '            echo "$description"\n'
        '            echo "KBAGENT_EOF"\n'
        '            echo "included=$included"\n'
        '          } >> "$GITHUB_OUTPUT"\n'
        f"{_push_step(force=False)}"
        "      - name: List the deletions not applied\n"
        "        if: ${{ !cancelled() }}\n"
        "        run: |\n"
        f"{_indent(skipped, 10)}"
        "      - name: List the schedules that do not run\n"
        "        if: ${{ !cancelled() }}\n"
        "        run: |\n"
        f"{_indent(unregistered, 10)}" + POST_APPLY + _commit_back_steps()
    )


def _render_deletions(params: CiTemplateParams) -> str:
    return (
        _apply_header(
            params,
            DELETIONS_WORKFLOW_NAME,
            "  workflow_dispatch:\n",
            "# Generated by `kbagent sync ci-init`. Applies the deletions that\n"
            "# kbagent-apply.yml held back: `sync push --force` on the base branch tip.\n"
            "# Run it by hand; the environment's required reviewers approve it.\n",
        )
        + "      - name: Describe the approval\n"
        "        id: pr\n"
        "        env:\n"
        f"          RUN_URL: {_RUN_URL}\n"
        "        run: |\n"
        "          {\n"
        '            echo "description<<KBAGENT_EOF"\n'
        '            echo "deletions approved by ${GITHUB_ACTOR} in run ${RUN_URL}"\n'
        '            echo "KBAGENT_EOF"\n'
        '          } >> "$GITHUB_OUTPUT"\n'
        f"{_push_step(force=True)}"
        f"{_commit_back_steps()}"
    )


# --------------------------------------------------------------------------- #
# kbagent-drift.yml / kbagent-drift-reject.yml
# --------------------------------------------------------------------------- #

_GIT_IDENTITY = (
    '          git config user.name "github-actions[bot]"\n'
    '          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"\n'
)


def _render_drift(params: CiTemplateParams) -> str:
    return (
        "# Generated by `kbagent sync ci-init`. Turns changes made outside git (the\n"
        "# Keboola UI) into Drift PRs: `sync drift --open-pr`, read-only token.\n"
        "name: kbagent drift\n"
        '"on":\n'
        "  schedule:\n"
        f"    - cron: '{DRIFT_CRON}'\n"
        "  workflow_dispatch:\n"
        "permissions:\n"
        "  contents: write\n"
        "  pull-requests: write\n"
        "# One drift run at a time per project; a run is never cancelled half-way.\n"
        "concurrency:\n"
        f"  group: kbagent-drift-{params.project_id}\n"
        "  cancel-in-progress: false\n"
        "jobs:\n"
        "  drift:\n"
        "    name: kbagent-drift\n"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    env:\n"
        f"{_base_env(params)}"
        f"      BASE_BRANCH: '{params.base_branch}'\n"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        "        with:\n"
        f"          ref: '{params.base_branch}'\n"
        f"          # {PUSH_TOKEN_SECRET} (optional): kbagent check runs on the Drift PRs.\n"
        "          # On a PR opened with github.token GitHub holds the check run as\n"
        "          # action_required until someone approves it in the Actions tab; a PR\n"
        "          # merged or closed first leaves that run as `failure` with no jobs.\n"
        f"          token: ${{{{ secrets.{PUSH_TOKEN_SECRET} || github.token }}}}\n"
        f"{_install_steps(params)}"
        "      - name: Open or update Drift PRs\n"
        "        env:\n"
        f"{_headless_env(READONLY_TOKEN_SECRET, '          ')}"
        f"          GH_TOKEN: ${{{{ secrets.{PUSH_TOKEN_SECRET} || github.token }}}}\n"
        "        run: |\n"
        f"{_GIT_IDENTITY}"
        '          kbagent sync doctor --workflow drift --project __env__ --directory "$SYNC_DIR"\n'
        '          kbagent sync drift --open-pr --project __env__ --directory "$SYNC_DIR"\n'
        "      # GitHub refuses `gh pr create` with github.token unless the repository\n"
        "      # allows it; the branch is pushed by then, so say what to change.\n"
        "      - name: Explain a refused Drift PR\n"
        "        if: ${{ failure() }}\n"
        "        run: |\n"
        f'          echo "::error::{DRIFT_PR_FAILURE_HINT}"\n'
    )


# An explicit rejection: the `closed` event of a PR closed without a merge that
# already carries the drift and reject labels, on a kbagent-drift/ branch of
# this repository. Only `closed` triggers it (v5 E2E N2): with `labeled` too,
# "add the label, then close" started two runs, and the second one failed with
# SYNC_CONFLICT against the version the first had just written. A label added
# to an already closed PR therefore does nothing: reopen it, then close it.
_REJECTED = (
    "github.event.pull_request.state == 'closed'"
    " && github.event.pull_request.merged == false"
    f" && contains(github.event.pull_request.labels.*.name, '{DRIFT_LABEL}')"
    f" && contains(github.event.pull_request.labels.*.name, '{DRIFT_REJECT_LABEL}')"
    f" && startsWith(github.event.pull_request.head.ref, '{DRIFT_BRANCH_PREFIX}')"
    f" && {_SAME_REPO}"
    " && github.event.action == 'closed'"
)


# The reject preview's job log (D4) and PR comment. Every value from the
# reconcile output -- config keys come from the Drift PR body, which anyone with
# write access can edit -- goes through `one`: control characters (CR/LF too)
# become a space, at most 300 characters. So each log line starts with its own
# plain word and never with a `::` workflow command, and a key cannot break out
# of its comment line. `cell` also replaces the markdown that ends a code span or
# a table cell (backtick, pipe) with `_`. None of the filters holds a single quote
# (they sit in single quotes in the shell). The PR comment gets the error code only.
_JQ_DEFS = (
    r'def one: tostring | gsub("[[:cntrl:]]+"; " ") | .[0:300]; '
    r'def cell: one | gsub("[`|]"; "_"); '
)
REJECT_LOG_JQ = _JQ_DEFS + (
    r'"status: \(.data.status? // .status // "error" | one)", '
    r'(.error // empty | "error: \(.code // "?" | one): \(.message // "" | one)"), '
    r'(.warnings // [] | .[] | "warning: \(.code // "?" | one): \(.message // "" | one)"), '
    r"((.data.errors // .error.details.errors // [])[]? | "
    r'"refused: \(.config // "?" | one) \(.error_code // "?" | one): \(.message // "" | one)")'
)
REJECT_TABLE_JQ = _JQ_DEFS + (
    r'.data.configs[]? | "| `\(.config // "?" | cell)` | \(.remote_version // "?" | cell) | '
    r'\(.expected_version // "?" | cell) | \(.action // "?" | cell) |"'
)
REJECT_REFUSED_JQ = _JQ_DEFS + (
    r"(.data.errors // .error.details.errors // [])[]? | "
    r'"- `\(.config // "?" | cell)` refused: \(.error_code // "?" | cell)"'
)


def _reject_preview_job(params: CiTemplateParams) -> str:
    """Post the ``reconcile --dry-run`` plan (configs and versions) on the Drift PR."""
    script = (
        "set +e\n"
        'kbagent --json sync reconcile --pr "$PR_NUMBER" --dry-run --project __env__ '
        '--directory "$SYNC_DIR" > "$RUNNER_TEMP/preview.json"\n'
        "status=$?\n"
        "set -e\n"
        "# The outcome in the log, not the whole plan: the status, the error code\n"
        "# and message, the warnings and each refused config (one line each).\n"
        f"jq -r '{REJECT_LOG_JQ}' \"$RUNNER_TEMP/preview.json\" 2>/dev/null || true\n"
        "# Only the error code (an upper-case identifier) reaches the PR comment.\n"
        "code=$(jq -r '.error.code // empty' \"$RUNNER_TEMP/preview.json\" 2>/dev/null "
        "| grep -E '^[A-Z][A-Z0-9_]{0,63}$' || true)\n"
        'reason="exit ${status}${code:+, ${code}}"\n'
        "configs=$(jq '.data.configs // [] | length' \"$RUNNER_TEMP/preview.json\" "
        "2>/dev/null || echo 0)\n"
        "{\n"
        f'  echo "{REJECT_PREVIEW_MARKER}"\n'
        '  echo "### Rejecting Drift PR #${PR_NUMBER}"\n'
        "  echo\n"
        '  if [ "$status" -eq 0 ]; then\n'
        '    echo "After an approval of the \\`${ENVIRONMENT}\\` environment in [this run]'
        '(${RUN_URL}), Keboola gets the base branch version of these configurations back:"\n'
        "  else\n"
        '    echo "**Nothing will be written:** the preview failed (${reason}). The reason is '
        "in the log of [the run](${RUN_URL}), step *Preview the rejection*. Fix it and "
        're-run the workflow."\n'
        "  fi\n"
        '  if [ "${configs:-0}" -gt 0 ]; then\n'
        "    echo\n"
        '    echo "| Configuration | Version now | Version the PR was built from | Action |"\n'
        '    echo "|---|---|---|---|"\n'
        f"    jq -r '{REJECT_TABLE_JQ}' \"$RUNNER_TEMP/preview.json\" 2>/dev/null || true\n"
        "  fi\n"
        "  echo\n"
        f"  jq -r '{REJECT_REFUSED_JQ}' \"$RUNNER_TEMP/preview.json\" 2>/dev/null || true\n"
        '} > "$RUNNER_TEMP/preview.md"\n'
        'gh pr comment "$PR_NUMBER" --body-file "$RUNNER_TEMP/preview.md"\n'
        'exit "$status"\n'
    )
    return (
        "  # The plan first, with the READ-ONLY token, so the environment reviewers\n"
        "  # see what the rejection writes before they approve it.\n"
        "  preview:\n"
        "    name: kbagent-drift-reject-preview\n"
        f"    if: ${{{{ {_REJECTED} }}}}\n"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    # Reads the repository, comments on the PR; nothing else.\n"
        "    permissions:\n"
        "      contents: read\n"
        "      pull-requests: write\n"
        "    env:\n"
        f"{_base_env(params)}"
        f"      BASE_BRANCH: '{params.base_branch}'\n"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        "        with:\n"
        "          # The base branch tip: it also writes origin/<base>, which reconcile\n"
        "          # reads when it cannot fetch (no credentials are kept here).\n"
        f"          ref: '{params.base_branch}'\n"
        "          persist-credentials: false\n"
        f"{_install_steps(params)}"
        "      - name: Preview the rejection\n"
        "        env:\n"
        f"{_headless_env(READONLY_TOKEN_SECRET, '          ')}"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        f"          ENVIRONMENT: '{params.environment}'\n"
        f"          RUN_URL: {_RUN_URL}\n"
        "        run: |\n"
        '          kbagent sync doctor --workflow check --project __env__ --directory "$SYNC_DIR"\n'
        f"{_indent(script, 10)}"
    )


def _render_drift_reject(params: CiTemplateParams) -> str:
    trigger = (
        "  pull_request_target:\n"
        "    types:\n"
        "      - closed\n"
        "    branches:\n"
        f"      - '{params.base_branch}'\n"
    )
    return (
        _apply_header(
            params,
            "kbagent drift reject",
            trigger,
            "# Generated by `kbagent sync ci-init`. Rejecting a Drift PR is explicit:\n"
            f"# add the label `{DRIFT_REJECT_LABEL}` FIRST, then close it without merging\n"
            "# (only the close runs it; a label added later does nothing). A plain\n"
            "# close changes nothing in Keboola. The preview job posts the plan; after\n"
            "# the environment approval `sync reconcile --pr` writes the git state\n"
            "# back to Keboola, then the state it rewrote is committed back.\n",
            pre_jobs=_reject_preview_job(params),
            needs="preview",
            pr_permission="write",
            # Least privilege per job: commit back + read the Drift PR, nothing else.
            job_permissions=(
                "    permissions:\n      contents: write\n      pull-requests: read\n"
            ),
            job_concurrency=(
                f"kbagent-reject-{params.project_id}-${{{{ github.event.pull_request.number }}}}"
            ),
        )
        + "      - name: Reconcile Keboola with git\n"
        "        env:\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "          # reconcile reads the Drift PR (its block names the configs).\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "        run: |\n"
        '          kbagent sync reconcile --pr "$PR_NUMBER" --yes --project __env__ '
        '--directory "$SYNC_DIR"\n'
        f"{_commit_back_steps()}"
    )


# The preview workflows live in their own module, which reads the helpers above
# through this module object (so either module can be imported first).
from . import ci_templates_preview as _preview  # noqa: E402

# Every workflow `ci-init` writes, in the order it writes them.
WORKFLOWS: tuple[WorkflowTemplate, ...] = (
    WorkflowTemplate(name="check", filename=CHECK_FILENAME, render=_render_check),
    WorkflowTemplate(name="apply", filename=APPLY_FILENAME, render=_render_apply),
    WorkflowTemplate(name="apply-deletions", filename=DELETIONS_FILENAME, render=_render_deletions),
    WorkflowTemplate(name="drift", filename=DRIFT_FILENAME, render=_render_drift),
    WorkflowTemplate(
        name="drift-reject", filename=DRIFT_REJECT_FILENAME, render=_render_drift_reject
    ),
    WorkflowTemplate(name="digest", filename=DIGEST_FILENAME, render=render_digest),
    # Pull-request preview in a dev branch (#1065 W24), opt-in by repository variable.
    WorkflowTemplate(
        name="preview", filename=_preview.PREVIEW_FILENAME, render=_preview.render_preview
    ),
    WorkflowTemplate(
        name="preview-cleanup",
        filename=_preview.PREVIEW_CLEANUP_FILENAME,
        render=_preview.render_preview_cleanup,
    ),
)
