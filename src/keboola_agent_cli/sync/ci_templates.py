"""GitHub Actions workflows that ``kbagent sync ci-init`` writes (#1065, code-first mode).

Pure rendering: every function here takes :class:`CiTemplateParams` and
returns the text of one workflow file. Nothing reads or writes the disk.

The workflows:

- ``kbagent-check.yml`` (``pull_request`` touching the sync directory):
  ``sync validate --strict`` (the job fails when it fails), then
  ``sync plan --format markdown``, posted as ONE pull request comment found
  again by its first line :data:`PLAN_MARKER` and updated in place.
- ``kbagent-apply.yml`` (``push`` to the base branch): one ``concurrency``
  group per project, never cancelled in progress; a GitHub Environment so the
  repository can require reviewers; ``sync push --activate-schedules
  --change-description "PR #N <sha> by <login>: <title>"``, with ``--force``
  only when the merged pull request has the label ``allow-delete``; then
  ALWAYS (also after a failed push) commits back the files and manifest the
  push rewrote (new IDs, ciphertext) with ``[skip ci]``, so the next run on a
  fresh runner never loses that state and creates configurations twice.

Adding a workflow (the drift workflow, ``kbagent-drift.yml``, comes in a
later slice): write a ``_render_<name>`` function and add a
:class:`WorkflowTemplate` to :data:`WORKFLOWS`. ``ci-init`` writes every
entry of that tuple.

Authentication is kbagent's headless mode: ``KBAGENT_PROJECT_FROM_ENV=1``,
``KBC_TOKEN`` from the repository secret ``KBC_TOKEN``,
``KBC_STORAGE_API_URL`` from the repository variable of that name, and
``--project __env__``. The token is never echoed: it reaches kbagent only as
an environment variable, and GitHub masks secrets in the log.

Values are interpolated into YAML and shell text, so :mod:`ci_init` checks
each one against a strict pattern first (directory, branch, version,
environment). Untrusted values (pull request titles, logins) never appear in
``${{ }}`` expressions inside ``run:`` scripts: they travel through ``env:``
and step outputs, which the shell reads as data.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

# First line of the plan comment. `sync plan --format markdown` starts its
# output with it; the check workflow finds its own earlier comment by it.
PLAN_MARKER = "<!-- kbagent-sync-plan -->"

# Repository secret and variable the workflows read.
TOKEN_SECRET = "KBC_TOKEN"
STACK_URL_VARIABLE = "KBC_STORAGE_API_URL"

# The label on a merged pull request that lets the apply workflow delete.
ALLOW_DELETE_LABEL = "allow-delete"

WORKFLOWS_DIR = ".github/workflows"

# Action majors, the ones the plugin's cicd-migration generator uses.
_CHECKOUT = "actions/checkout@v5"
_SETUP_UV = "astral-sh/setup-uv@v7"
_UPLOAD_ARTIFACT = "actions/upload-artifact@v4"

# A GitHub comment holds at most 65536 characters; leave room for the note.
_COMMENT_BYTE_LIMIT = 60000


@dataclass(frozen=True)
class CiTemplateParams:
    """Everything a workflow template needs.

    Attributes:
        directory: The sync directory relative to the git root, POSIX style;
            ``"."`` when the sync directory is the repository root.
        base_branch: The branch merges land on (``gitBranching.defaultBranch``).
        kbagent_version: The kbagent version the workflows install.
        environment: The GitHub Environment the apply job runs in.
        project_id: The Keboola project ID from the manifest (concurrency key).
    """

    directory: str
    base_branch: str
    kbagent_version: str
    environment: str
    project_id: str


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


def _job_env(params: CiTemplateParams) -> str:
    """Job-level env: headless auth, the sync directory, no self-update."""
    return (
        "    env:\n"
        '      KBAGENT_PROJECT_FROM_ENV: "1"\n'
        f"      KBC_TOKEN: ${{{{ secrets.{TOKEN_SECRET} }}}}\n"
        f"      KBC_STORAGE_API_URL: ${{{{ vars.{STACK_URL_VARIABLE} }}}}\n"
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


def _render_check(params: CiTemplateParams) -> str:
    paths = _paths_block(params, "    ", extra=(f"{WORKFLOWS_DIR}/kbagent-check.yml",))
    return (
        "# Generated by `kbagent sync ci-init`. Validates a pull request and posts\n"
        "# the plan of what merging it changes in Keboola as one PR comment.\n"
        "name: kbagent check\n"
        '"on":\n'
        "  pull_request:\n"
        f"{paths}"
        "permissions:\n"
        "  contents: read\n"
        "  issues: write\n"
        "  pull-requests: write\n"
        "concurrency:\n"
        "  group: kbagent-check-${{ github.event.pull_request.number }}\n"
        "  cancel-in-progress: true\n"
        "jobs:\n"
        "  check:\n"
        "    runs-on: ubuntu-latest\n"
        f"{_job_env(params)}"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        f"{_install_steps(params)}"
        "      # A failed validation fails the job; the plan is still posted.\n"
        "      - name: Validate\n"
        '        run: kbagent sync validate --strict --directory "$SYNC_DIR"\n'
        "      - name: Plan\n"
        "        id: plan\n"
        "        if: ${{ always() }}\n"
        "        run: |\n"
        '          kbagent sync plan --project __env__ --directory "$SYNC_DIR" '
        '--format markdown > "$RUNNER_TEMP/plan.md"\n'
        "      - name: Post the plan comment\n"
        "        if: ${{ always() }}\n"
        "        env:\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "          PR_NUMBER: ${{ github.event.pull_request.number }}\n"
        "          RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/"
        "${{ github.run_id }}\n"
        f"          MARKER: '{PLAN_MARKER}'\n"
        "        run: |\n"
        '          plan="$RUNNER_TEMP/plan.md"\n'
        '          body="$RUNNER_TEMP/comment.md"\n'
        '          if [ -s "$plan" ] && [ "$(head -n 1 "$plan")" = "$MARKER" ]; then\n'
        f'            if [ "$(wc -c < "$plan")" -gt {_COMMENT_BYTE_LIMIT} ]; then\n'
        f'              head -c {_COMMENT_BYTE_LIMIT} "$plan" | iconv -c -f utf-8 -t utf-8 > "$body"\n'
        '              printf "\\n\\n_Plan truncated. The full plan is in the run log: %s_\\n" '
        '"$RUN_URL" >> "$body"\n'
        "            else\n"
        '              cp "$plan" "$body"\n'
        "            fi\n"
        "          else\n"
        '            printf "%s\\n**kbagent sync plan failed.** See the run log: %s\\n" '
        '"$MARKER" "$RUN_URL" > "$body"\n'
        "          fi\n"
        '          jq -Rs "{body: .}" "$body" > "$RUNNER_TEMP/payload.json"\n'
        "          # Only our own comment: another user's comment with the marker\n"
        "          # cannot be edited with this token.\n"
        '          id=$(gh api --paginate "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/comments" \\\n'
        '            --jq \'.[] | select(.user.login == "github-actions[bot]") '
        "| select(.body | startswith(env.MARKER)) | .id' | head -n 1)\n"
        '          if [ -n "$id" ]; then\n'
        '            gh api -X PATCH "repos/${GITHUB_REPOSITORY}/issues/comments/${id}" \\\n'
        '              --input "$RUNNER_TEMP/payload.json" > /dev/null\n'
        "          else\n"
        '            gh api -X POST "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/comments" \\\n'
        '              --input "$RUNNER_TEMP/payload.json" > /dev/null\n'
        "          fi\n"
    )


def _render_apply(params: CiTemplateParams) -> str:
    paths = _paths_block(params, "    ")
    return (
        "# Generated by `kbagent sync ci-init`. Applies a merged pull request to\n"
        "# Keboola with `sync push`, then commits back what the push rewrote.\n"
        "name: kbagent apply\n"
        '"on":\n'
        "  push:\n"
        "    branches:\n"
        f"      - '{params.base_branch}'\n"
        f"{paths}"
        "permissions:\n"
        "  contents: write\n"
        "  pull-requests: read\n"
        "# One apply at a time per project, never cancelled half-way. GitHub keeps\n"
        "# only the newest waiting run; it checks out the branch tip, so it applies\n"
        "# every merge before it too.\n"
        "concurrency:\n"
        f"  group: kbagent-apply-{params.project_id}\n"
        "  cancel-in-progress: false\n"
        "jobs:\n"
        "  apply:\n"
        "    runs-on: ubuntu-latest\n"
        "    # Require reviewers on this environment to gate every apply.\n"
        f"    environment: '{params.environment}'\n"
        f"{_job_env(params)}"
        f"      BASE_BRANCH: '{params.base_branch}'\n"
        "    steps:\n"
        f"      - uses: {_CHECKOUT}\n"
        "        with:\n"
        "          # The branch tip, not the triggering commit: it holds the state\n"
        "          # the previous apply committed back.\n"
        f"          ref: '{params.base_branch}'\n"
        f"{_install_steps(params)}"
        "      - name: Find the merged pull request\n"
        "        id: pr\n"
        "        env:\n"
        "          GH_TOKEN: ${{ github.token }}\n"
        "        run: |\n"
        '          short="${GITHUB_SHA::7}"\n'
        '          pr=$(gh api "repos/${GITHUB_REPOSITORY}/commits/${GITHUB_SHA}/pulls" \\\n'
        "            --jq '[.[] | select(.merged_at != null)][0] // empty')\n"
        '          if [ -n "$pr" ]; then\n'
        '            description=$(jq -r --arg short "$short" '
        '\'"PR #\\(.number) \\($short) by \\(.user.login): \\(.title[0:200])"\' <<< "$pr")\n'
        f"            allow_delete=$(jq -r 'any(.labels[]; .name == \"{ALLOW_DELETE_LABEL}\")' "
        '<<< "$pr")\n'
        "          else\n"
        '            subject=$(git log -1 --format=%s "$GITHUB_SHA" 2>/dev/null | cut -c1-200)\n'
        '            description="Commit ${short} by ${GITHUB_ACTOR}: ${subject}"\n'
        "            allow_delete=false\n"
        "          fi\n"
        "          {\n"
        '            echo "description<<KBAGENT_EOF"\n'
        '            echo "$description"\n'
        '            echo "KBAGENT_EOF"\n'
        '            echo "allow_delete=$allow_delete"\n'
        '          } >> "$GITHUB_OUTPUT"\n'
        "      - name: Push to Keboola\n"
        "        id: push\n"
        "        env:\n"
        "          CHANGE_DESCRIPTION: ${{ steps.pr.outputs.description }}\n"
        "          ALLOW_DELETE: ${{ steps.pr.outputs.allow_delete }}\n"
        "        run: |\n"
        '          args=(sync push --project __env__ --directory "$SYNC_DIR" --activate-schedules\n'
        '                --change-description "$CHANGE_DESCRIPTION")\n'
        f"          # Deletes only with the `{ALLOW_DELETE_LABEL}` label on the merged PR.\n"
        '          if [ "$ALLOW_DELETE" = "true" ]; then args+=(--force); fi\n'
        '          kbagent "${args[@]}"\n'
        "      # ALWAYS, also after a failed push: a partial push already created\n"
        "      # configurations, and their IDs must reach git, or the next run\n"
        "      # creates them again.\n"
        "      - name: Commit back the pushed state\n"
        "        if: ${{ always() }}\n"
        "        run: |\n"
        '          git config user.name "github-actions[bot]"\n'
        '          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"\n'
        '          git add -A -- "$SYNC_DIR"\n'
        "          if git diff --cached --quiet; then\n"
        '            echo "Nothing to commit back."\n'
        "            exit 0\n"
        "          fi\n"
        '          git commit -m "kbagent: record sync push state for ${GITHUB_SHA::7} [skip ci]"\n'
        "          for attempt in 1 2 3; do\n"
        '            if git push origin "HEAD:${BASE_BRANCH}"; then exit 0; fi\n'
        '            git pull --rebase origin "$BASE_BRANCH" || { git rebase --abort 2>/dev/null || true; break; }\n'
        "          done\n"
        '          git format-patch -1 HEAD -o "$RUNNER_TEMP/kbagent-state"\n'
        '          echo "::error::Could not push the sync state back to ${BASE_BRANCH}. '
        'Apply the patch in the kbagent-state artifact by hand."\n'
        "          exit 1\n"
        "      - name: Keep the state that could not be pushed\n"
        "        if: ${{ failure() }}\n"
        f"        uses: {_UPLOAD_ARTIFACT}\n"
        "        with:\n"
        "          name: kbagent-state\n"
        "          path: ${{ runner.temp }}/kbagent-state/\n"
        "          if-no-files-found: ignore\n"
    )


# Every workflow `ci-init` writes, in the order it writes them. A later slice
# adds the drift workflow (kbagent-drift.yml) here.
WORKFLOWS: tuple[WorkflowTemplate, ...] = (
    WorkflowTemplate(name="check", filename="kbagent-check.yml", render=_render_check),
    WorkflowTemplate(name="apply", filename="kbagent-apply.yml", render=_render_apply),
)
