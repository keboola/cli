"""The pull-request preview workflows ``kbagent sync ci-init`` writes (#1065 W24).

- ``kbagent-preview.yml`` (``pull_request`` opened / synchronize / reopened,
  same repository only): ``sync preview --pr N --format markdown`` puts the
  pull request's tree into the Keboola dev branch ``kbagent-pr-<N>``, runs the
  changed transformations there and posts ONE pull request comment whose first
  line is :data:`PREVIEW_MARKER`, updated in place.
- ``kbagent-preview-cleanup.yml`` (``pull_request`` ``closed``, plus
  ``workflow_dispatch`` with the PR number): ``sync preview-delete --pr N
  --yes`` deletes that dev branch. Idempotent: no branch, nothing to do.

Opt-in: both jobs run only when the repository variable
:data:`PREVIEW_VARIABLE` is ``1``; without it ``ci-init`` still writes the
files and GitHub skips their jobs. Unlike the check workflow, the preview
writes Keboola (a dev branch, configs in it, jobs), so it uses a WRITE token:
secret :data:`PREVIEW_TOKEN_SECRET`, else ``KBC_TOKEN``. The job runs in the
GitHub Environment :data:`PREVIEW_ENVIRONMENT`: give it required reviewers to
approve every preview run (a pull request can change this workflow file too).

Both workflows share one concurrency group per pull request and never cancel
a run in progress: a cleanup waits for a running preview, so the branch is
not deleted under the push or its jobs. A job a preview left running past its
``--timeout`` keeps running; ``preview-delete`` then refuses
(``PREVIEW_BRANCH_BUSY``) and the cleanup can be run again by hand.

This module only renders text. :mod:`.ci_templates` lists both files in its
``WORKFLOWS``; this module reads its shared helpers through the module object,
so either module can be imported first: the import of :mod:`.ci_templates` is at
the END of this file, after every name ``WORKFLOWS`` reads.
"""

from __future__ import annotations

# First line of the preview comment; `sync preview --format markdown` starts with it.
PREVIEW_MARKER = "<!-- kbagent-preview -->"
PREVIEW_FILENAME = "kbagent-preview.yml"
PREVIEW_CLEANUP_FILENAME = "kbagent-preview-cleanup.yml"
# Repository variable that turns the preview on ("1").
PREVIEW_VARIABLE = "KBAGENT_PREVIEW"
# Optional write token for previews; KBC_TOKEN when it is not set.
PREVIEW_TOKEN_SECRET = "KBC_TOKEN_PREVIEW"
PREVIEW_ENVIRONMENT = "kbagent-preview"

_PR_NUMBER = "${{ github.event.pull_request.number || inputs.pr }}"
_ENABLED = f"vars.{PREVIEW_VARIABLE} == '1'"


def _concurrency(params: base.CiTemplateParams) -> str:
    return (
        "# One preview or cleanup at a time per pull request, never cancelled\n"
        "# half-way: a cleanup waits for a running preview.\n"
        "concurrency:\n"
        f"  group: kbagent-preview-{params.project_id}-{_PR_NUMBER}\n"
        "  cancel-in-progress: false\n"
    )


def _write_env(params: base.CiTemplateParams) -> str:
    """Job env: headless auth with the preview write token, the sync directory."""
    return (
        "    env:\n"
        '      KBAGENT_PROJECT_FROM_ENV: "1"\n'
        f"      KBC_TOKEN: ${{{{ secrets.{PREVIEW_TOKEN_SECRET} || secrets.{base.TOKEN_SECRET} }}}}\n"
        f"      KBC_STORAGE_API_URL: ${{{{ vars.{base.STACK_URL_VARIABLE} }}}}\n"
        f"{base._base_env(params)}"
    )


def _post_comment_step() -> str:
    """Upsert the one preview comment found by its first line (like the plan comment)."""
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
        '          body="$RUNNER_TEMP/body.md"\n'
        '          if [ -s "$out" ] && [ "$(head -n 1 "$out")" = "$MARKER" ]; then\n'
        "            # Cut on a UTF-8 character boundary, like the plan comment.\n"
        f'            python3 - "$out" "$body" {base.COMMENT_BYTE_LIMIT} > /dev/null <<\'PY\'\n'
        # The script and its terminator start the line once YAML strips the block indent.
        f"{base._indent(base.TRUNCATE_PLAN_PY, 10)}"
        "          PY\n"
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
    paths = base._paths_block(params, "    ", extra=(f"{base.WORKFLOWS_DIR}/{PREVIEW_FILENAME}",))
    return (
        "# Generated by `kbagent sync ci-init`. Opt-in (repository variable\n"
        f"# {PREVIEW_VARIABLE}=1): runs the pull request's changed transformations in\n"
        "# the Keboola dev branch kbagent-pr-<N> and comments the job results.\n"
        "# It WRITES Keboola (a dev branch, its configs, jobs) and costs job time.\n"
        "name: kbagent preview\n"
        '"on":\n'
        "  pull_request:\n"
        "    types:\n"
        "      - opened\n"
        "      - synchronize\n"
        "      - reopened\n"
        f"{paths}"
        "permissions:\n"
        "  contents: read\n"
        "  issues: write\n"
        "  pull-requests: write\n"
        f"{_concurrency(params)}"
        "jobs:\n"
        "  preview:\n"
        "    # Forks never: the job holds a write token.\n"
        f"    if: ${{{{ {_ENABLED} && {base._SAME_REPO} }}}}\n"
        "    runs-on: ubuntu-latest\n"
        "    # Add required reviewers to this environment to approve each preview.\n"
        f"    environment: '{PREVIEW_ENVIRONMENT}'\n"
        f"{_write_env(params)}"
        "    steps:\n"
        f"      - uses: {base._CHECKOUT}\n"
        f"{base._install_steps(params)}"
        "      # Exits 1 when a job failed; the comment is posted either way.\n"
        "      - name: Preview in a Keboola dev branch\n"
        "        env:\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "        run: |\n"
        '          kbagent sync preview --pr "$PR_NUMBER" --project __env__ '
        '--directory "$SYNC_DIR" --format markdown > "$RUNNER_TEMP/preview.md"\n'
        f"{_post_comment_step()}"
    )


def render_preview_cleanup(params: base.CiTemplateParams) -> str:
    """``kbagent-preview-cleanup.yml``."""
    return (
        "# Generated by `kbagent sync ci-init`. Deletes the preview dev branch\n"
        "# kbagent-pr-<N> when the pull request closes (merged or not). Run it by\n"
        "# hand with the PR number when a preview job was still running then.\n"
        "name: kbagent preview cleanup\n"
        '"on":\n'
        "  pull_request:\n"
        "    types:\n"
        "      - closed\n"
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      pr:\n"
        "        description: Pull request number whose preview branch to delete\n"
        "        required: true\n"
        "        type: number\n"
        "permissions:\n"
        "  contents: read\n"
        f"{_concurrency(params)}"
        "jobs:\n"
        "  cleanup:\n"
        f"    if: ${{{{ {_ENABLED} && (github.event_name == 'workflow_dispatch' "
        f"|| {base._SAME_REPO}) }}}}\n"
        "    runs-on: ubuntu-latest\n"
        f"{_write_env(params)}"
        "    steps:\n"
        f"{base._install_steps(params)}"
        "      - name: Delete the preview dev branch\n"
        "        env:\n"
        f"          PR_NUMBER: {_PR_NUMBER}\n"
        "        run: |\n"
        '          kbagent sync preview-delete --pr "$PR_NUMBER" --yes --project __env__\n'
    )


# At the end on purpose (see the module docstring): `ci_templates` builds WORKFLOWS
# from the names above while it imports this module.
from . import ci_templates as base  # noqa: E402
