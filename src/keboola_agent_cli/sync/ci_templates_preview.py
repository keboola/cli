"""The pull-request preview workflows ``kbagent sync ci-init`` writes (#1065 W24).

For matching same-repository PRs with KBAGENT_PREVIEW=1, a configured
KBAGENT_OUTPUT_CHECK triggers preview on open, reopen and synchronize.
Otherwise the preview label requests a run and opts into later updates.
Cleanup handles close with either the label or a contract and manual dispatch.
Both workflows require an environment with required reviewers because a PR
can change the workflow that receives the write token.

Both workflows share one concurrency group per pull request and never cancel
a run in progress: a cleanup waits for a running preview, so the branch is
not deleted under the push or its jobs. A job a preview left running past its
``--timeout`` keeps running; ``preview-delete`` then refuses
(``PREVIEW_BRANCH_BUSY``) and the cleanup can be run again by hand. The branch
carries kbagent's stamp for ``$GITHUB_REPOSITORY`` and the PR (``--repo``):
only a stamped branch is ever deleted.

This module only renders text. :mod:`.ci_templates` lists both files in its
``WORKFLOWS``; this module reads its shared helpers through the module object,
so either module can be imported first: the import of :mod:`.ci_templates` is at
the END of this file, after every name ``WORKFLOWS`` reads.
"""

from __future__ import annotations

from .ci_output_check import PREVIEW_GATE, PREVIEW_SETUP

# First line of the preview comment; `sync preview --format markdown` starts with it.
PREVIEW_MARKER = "<!-- kbagent-preview -->"
PREVIEW_FILENAME = "kbagent-preview.yml"
PREVIEW_CLEANUP_FILENAME = "kbagent-preview-cleanup.yml"
# Repository variable that turns the preview workflows on ("1").
PREVIEW_VARIABLE = "KBAGENT_PREVIEW"
# The label a reviewer adds to a pull request to preview it.
PREVIEW_LABEL = "kbagent-preview"
# The write token: an ENVIRONMENT secret of PREVIEW_ENVIRONMENT only.
PREVIEW_TOKEN_SECRET = "KBC_TOKEN_PREVIEW"
PREVIEW_ENVIRONMENT = "kbagent-preview"

_PR_NUMBER = "${{ github.event.pull_request.number || inputs.pr }}"
_ENABLED = f"vars.{PREVIEW_VARIABLE} == '1'"
_LABELED = f"contains(github.event.pull_request.labels.*.name, '{PREVIEW_LABEL}')"


def _concurrency(params: base.CiTemplateParams, key: str = _PR_NUMBER) -> str:
    return (
        "# One preview or cleanup at a time per pull request, never cancelled\n"
        "# half-way: a cleanup waits for a running preview.\n"
        "concurrency:\n"
        f"  group: kbagent-preview-{params.project_id}-{key}\n"
        "  cancel-in-progress: false\n"
    )


def _job_head(params: base.CiTemplateParams, condition: str) -> str:
    """Condition, runner, environment and env: the token of the environment only."""
    return (
        f"    if: ${{{{ {condition} }}}}\n"
        f"    runs-on: {params.runs_on_yaml}\n"
        "    # REQUIRED: required reviewers on this environment, and the token as its\n"
        "    # secret only. A pull request can edit this file; GitHub asks the reviewers\n"
        "    # before it exposes an environment secret to the job.\n"
        f"    environment: '{PREVIEW_ENVIRONMENT}'\n"
        "    env:\n"
        '      KBAGENT_PROJECT_FROM_ENV: "1"\n'
        f"      KBC_TOKEN: ${{{{ secrets.{PREVIEW_TOKEN_SECRET} }}}}\n"
        f"      KBC_STORAGE_API_URL: ${{{{ vars.{base.STACK_URL_VARIABLE} }}}}\n"
        f"{base._base_env(params)}"
    )


def _post_comment_step() -> str:
    """Upsert the one preview comment found by its first line (like the plan comment).

    When the preview printed no comment (it stopped with an error), the
    comment names the two refusals a reviewer can act on, from the error code
    on stderr -- never the error text.
    """
    return (
        "      - name: Post the preview comment\n"
        "        if: ${{ !cancelled() }}\n"
        "        env:\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        f"          MARKER: '{PREVIEW_MARKER}'\n"
        f"          RUN_URL: {base._RUN_URL}\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "        run: |\n"
        '          out="$RUNNER_TEMP/preview.md"\n'
        '          err="$RUNNER_TEMP/preview.err"\n'
        '          body="$RUNNER_TEMP/body.md"\n'
        '          if [ -s "$out" ] && [ "$(head -n 1 "$out")" = "$MARKER" ]; then\n'
        "            # Cut on a UTF-8 character boundary, like the plan comment.\n"
        f'            python3 - "$out" "$body" {base.COMMENT_BYTE_LIMIT} > /dev/null <<\'PY\'\n'
        # The script and its terminator start the line once YAML strips the block indent.
        f"{base._indent(base.TRUNCATE_PLAN_PY, 10)}"
        "          PY\n"
        '          elif grep -q PREVIEW_BRANCH_BUSY "$err" 2>/dev/null; then\n'
        '            printf "%s\\n**kbagent preview not run:** a job of an earlier preview still '
        "runs in the dev branch kbagent-pr-%s (PREVIEW_BRANCH_BUSY). kbagent never kills "
        'jobs. Run this workflow again when it ends. Run log: %s\\n" '
        '"$MARKER" "$PR_NUMBER" "$RUN_URL" > "$body"\n'
        '          elif grep -q PREVIEW_BRANCH_FOREIGN "$err" 2>/dev/null; then\n'
        '            printf "%s\\n**kbagent preview not run:** a dev branch kbagent-pr-%s exists '
        "that kbagent did not create for this repository (PREVIEW_BRANCH_FOREIGN); it is "
        'never deleted. Rename or delete it in Keboola. Run log: %s\\n" '
        '"$MARKER" "$PR_NUMBER" "$RUN_URL" > "$body"\n'
        "          else\n"
        '            printf "%s\\n**kbagent sync preview failed.** See the run log: %s\\n" '
        '"$MARKER" "$RUN_URL" > "$body"\n'
        "          fi\n"
        '          jq -Rs "{body: .}" "$body" > "$RUNNER_TEMP/payload.json"\n'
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


def render_preview(params: base.CiTemplateParams) -> str:
    """``kbagent-preview.yml``."""
    condition = (
        f"{_ENABLED} && {base._SAME_REPO} && (vars.KBAGENT_OUTPUT_CHECK != '' || {_LABELED})"
    )
    return (
        "# Generated by `kbagent sync ci-init`. Opt-in (repository variable\n"
        f"# {PREVIEW_VARIABLE}=1, with KBAGENT_OUTPUT_CHECK or the {PREVIEW_LABEL} label):\n"
        "# runs the pull request's changed transformations in the Keboola dev branch\n"
        "# kbagent-pr-<N> and comments the job results. It runs the PR's code with a\n"
        f"# WRITE token, so the environment {PREVIEW_ENVIRONMENT} must have required\n"
        "# reviewers. It writes Keboola (a dev branch, its configs, jobs) and costs job time.\n"
        "name: kbagent preview\n"
        '"on":\n'
        "  pull_request:\n"
        "    types:\n"
        "      - opened\n"
        "      - synchronize\n"
        "      - reopened\n"
        "permissions:\n"
        "  contents: read\n"
        "  issues: write\n"
        "  pull-requests: write\n"
        f"{_concurrency(params)}"
        "jobs:\n"
        + _preview_job(params, condition)
        + PREVIEW_GATE.replace("RUNNER_LABEL", params.runs_on_yaml)
    )


def _preview_job(params: base.CiTemplateParams, condition: str, *, manual: bool = False) -> str:
    permissions = (
        "    permissions:\n      contents: read\n      issues: write\n      pull-requests: write\n"
        if manual
        else ""
    )
    return (
        "  preview:\n"
        "    name: kbagent-preview\n"
        f"{permissions}"
        f"{_job_head(params, condition)}"
        "    steps:\n"
        f"      - uses: {base._CHECKOUT}\n"
        "        with:\n"
        "          fetch-depth: 0\n"
        f"{base._install_steps(params)}"
        f"{PREVIEW_SETUP}"
        "      # Exits 1 when a job failed; the comment is posted either way.\n"
        "      - name: Verify Storage rights\n"
        '        run: kbagent sync doctor --workflow preview --project __env__ --directory "$SYNC_DIR"\n'
        "      - name: Preview in a Keboola dev branch\n"
        "        env:\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "          SHOW_VALUES: ${{ vars.KBAGENT_PREVIEW_VALUES }}\n"
        "          CHECK_JSON: ${{ vars.KBAGENT_OUTPUT_CHECK }}\n"
        "        run: |\n"
        "          check=()\n"
        '          if [[ -n "$CHECK_JSON" ]]; then check=(--verify-output "$RUNNER_TEMP/expected.json"); fi\n'
        '          if [[ "$SHOW_VALUES" == "1" ]]; then check+=(--values); fi\n'
        '          kbagent sync preview --pr "$PR_NUMBER" --repo "$GITHUB_REPOSITORY" '
        '--project __env__ --directory "$SYNC_DIR" --format markdown "${check[@]}" '
        '> "$RUNNER_TEMP/preview.md" 2> >(tee "$RUNNER_TEMP/preview.err" >&2)\n'
        f"{_post_comment_step()}"
    )


def render_preview_cleanup(params: base.CiTemplateParams) -> str:
    """``kbagent-preview-cleanup.yml``."""
    condition = (
        f"{_ENABLED} && (github.event_name == 'workflow_dispatch' "
        f"|| (github.event.action == 'closed' && {base._SAME_REPO} && ({_LABELED} || vars.KBAGENT_OUTPUT_CHECK != '')))"
    )
    # Label events must never publish another (skipped) required check on the same SHA.
    manual = (
        f"github.event.action == 'labeled' && {_ENABLED} && {base._SAME_REPO} && "
        f"vars.KBAGENT_OUTPUT_CHECK == '' && github.event.label.name == '{PREVIEW_LABEL}'"
    )
    # Ignore unrelated labels without displacing a pending automatic preview.
    group = _concurrency(
        params,
        "${{ github.event.action == 'labeled' && !("
        + manual
        + ") && github.run_id || github.event.pull_request.number || inputs.pr }}",
    )
    return (
        "# Generated by `kbagent sync ci-init`. Runs manual label previews and deletes the dev branch\n"
        "# kbagent-pr-<N> when a previewed pull request closes (merged or not). Run it\n"
        "# by hand with the PR number when a preview job was still running then.\n"
        "name: kbagent preview cleanup\n"
        '"on":\n'
        "  pull_request:\n"
        "    types:\n"
        "      - closed\n"
        "      - labeled\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      pr:\n"
        "        description: Pull request number whose preview branch to delete\n"
        "        required: true\n"
        "        type: number\n"
        "permissions:\n"
        "  contents: read\n"
        f"{group}"
        "jobs:\n"
        "  cleanup:\n"
        "    name: kbagent-preview-cleanup\n"
        f"{_job_head(params, condition)}"
        "    steps:\n"
        f"{base._install_steps(params)}"
        "      - name: Delete the preview dev branch\n"
        "        env:\n"
        f"          PR_NUMBER: {_PR_NUMBER}\n"
        "        run: |\n"
        '          kbagent sync preview-delete --pr "$PR_NUMBER" --repo "$GITHUB_REPOSITORY" '
        "--yes --project __env__\n" + _preview_job(params, manual, manual=True)
    )


# At the end on purpose (see the module docstring): `ci_templates` builds WORKFLOWS
# from the names above while it imports this module.
from . import ci_templates as base  # noqa: E402
