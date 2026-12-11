# Code-first Workflow -- Keboola changes through reviewed pull requests

In code-first mode a synced project (`sync` tree, `.keboola/manifest.json`) is
changed through git: changes go into the local files, a pull request is
reviewed, CI checks it and posts a plan, and after the merge CI applies it with
`sync push`. This file collects the code-first commands; start from
`sync-workflow.md` for the sync tree itself.

## End-to-end quickstart

*(since vNEXT)* Verified 2026-12-03 on a sandbox project. Every command below is a kbagent
command: run it as `kbagent <command>` (the bare form keeps this page in step with the
commands of the whole code-first feature). `ALIAS` is the registered project alias, `DIR` the
sync directory in the git repository (the folder with `.keboola/`, e.g. `<repo>/keboola`),
`OWNER/REPO` the GitHub repository.

**Run every command from the sync directory** (`cd DIR`) **or pass `--directory DIR`.** The
code-first rule, the change commands and the sync commands find the tree from the current
folder; started elsewhere, they work on another folder or none.

### 1. Set up (once per repository)

1. `sync init --project ALIAS --directory DIR --gitops` -- the manifest gets `"gitops": true`, the
   code-first switch. Then `sync pull --project ALIAS --directory DIR` and commit the tree to the
   base branch (`gitBranching.defaultBranch`, default `main`).
2. `sync ci-init --directory DIR` -- writes the five workflows (see "CI" below); commit them.
3. In the GitHub repository set: secrets `KBC_TOKEN` (Storage token) and `KBC_TOKEN_READONLY`
   (read-only Storage token), variable `KBC_STORAGE_API_URL` (the stack URL), the GitHub
   Environment `keboola-production` with **required reviewers**, and either the setting
   "Allow GitHub Actions to create and approve pull requests" or the secret `KBAGENT_PUSH_TOKEN`
   (without one of them the Drift PRs are refused). Let `github-actions[bot]` push to the base
   branch, or use `KBAGENT_PUSH_TOKEN`.

Success: `sync status --directory DIR` prints "No local changes detected."

### 2. Change something (the loop)

Work on the base branch checkout, up to date (`git checkout main && git pull`).

| Step | Command | Success looks like |
|------|---------|--------------------|
| Start | `change create "TITLE"` | `Started change 'TITLE' on branch ...` |
| Edit | the usual governed command, e.g. `flow schedule --project ALIAS --flow-id ID --cron "0 6 * * *"` | `production unchanged; N file(s) changed in change 'TITLE'` -- it wrote the files, not Keboola |
| Review | `change detail` | the changed files under the sync tree |
| Check | `sync validate --project ALIAS --changed` | "Success: N config(s) validated", possibly followed by ", N warning(s)" or ", N check(s) not run (see skipped_checks)"; warnings and skipped checks do not fail it |
| Preview | `sync plan --project ALIAS` | the creates/updates the merge will apply, each with its risk |
| Submit | `change finish` | `committed and pushed on BRANCH` and `Opened: <PR URL>` |

Then: `kbagent-check.yml` posts the plan on the PR; a reviewer merges; `kbagent-apply.yml` (after
the environment approval) pushes to Keboola and commits back new IDs with `[skip ci]`. Verify
in Keboola (e.g. `flow triggers --project ALIAS --flow-id ID`; a read runs anywhere). Finally
return to the base branch: `git checkout main && git pull`.

A write on the base branch inside the tree is refused and names `change create`. That is the
rule working, not an error to work around.

### 3. Drift (changes made outside git)

`kbagent-drift.yml` opens a Drift PR (label `kbagent-drift`) within the hour, or at once with
`gh workflow run kbagent-drift.yml -R OWNER/REPO`.

- **Accept** = merge the Drift PR (git takes the Keboola state).
- **Reject** = close it without merging: `kbagent-drift-reject.yml` runs `sync reconcile` and
  Keboola gets the git version back (version history: "Drift rejected: PR #N").

### 4. Rules from the live run

- **Always pass `--project ALIAS`** (except `sync status`, `change *`, `sync ci-init`).
- **`sync status` is local only**: it never contacts Keboola; use `sync plan` / `sync diff` for
  the remote.
- **Run a "UI-like" WRITE (one meant to change Keboola directly, like a colleague in the UI)
  outside the tree** (e.g. from `~`). Only writes inside a code-first tree are governed: there a
  write goes to the files of a change, or is refused on the base branch. Reads (`flow detail`,
  `flow triggers`, ...) are not governed and run anywhere. The only direct write inside the
  tree is the break-glass form `--direct --reason TEXT`, which is logged and comes back as a
  Drift PR.
- **Merge the open Drift PRs (then `git checkout main && git pull`) before changing the same
  objects.** A change started from a tree that lacks a config the Drift PR adds can create a
  second copy instead of updating the existing one.
- **After `change finish`, return to the base branch** (`git checkout main && git pull`); it
  leaves you on the change branch.
- **Deletions run only through `kbagent-apply-deletions.yml`** (by hand, approved in the
  environment). The apply on merge never deletes; it lists the held-back deletions in its job
  summary.

## CI: `kbagent sync ci-init`

*(since vNEXT)*

`sync ci-init` writes the GitHub Actions workflows into the git repository that
holds the sync directory. It writes only local files (no API call, no token);
commit them in a pull request like any other change.

```bash
# Preview: which files, which version, which branch.
kbagent sync ci-init --directory ./my-project --dry-run

# Write them (pins the running kbagent version unless --kbagent-version is given).
kbagent sync ci-init --directory ./my-project [--kbagent-version 1.5.0] \
  [--environment keboola-production] [--no-plan-comment]
```

What it writes (into `<git root>/.github/workflows/`):

| File | Trigger | What it does |
|------|---------|--------------|
| `kbagent-check.yml` | `pull_request` touching the sync directory | `sync validate --changed` (without `--strict`: a schema violation is a warning; a plaintext secret, a broken flow, a schedule rule or an invalid file fails the check), then `sync plan --format markdown`. Both steps get the READ-ONLY token `KBC_TOKEN_READONLY`; no other step and no job-level setting has a token. The plan becomes ONE PR comment whose first line is `<!-- kbagent-sync-plan -->`, updated on every push to the PR (via `gh api`, no third-party action), or with `--no-plan-comment` the job summary. A plan over 60 kB is cut on a UTF-8 character boundary and the full plan is uploaded as the `kbagent-plan` artifact, linked from the cut. A PR from a fork gets no token: `sync validate --changed --offline` only, no plan, no comment. |
| `kbagent-apply.yml` | `push` to the base branch (`gitBranching.defaultBranch` from the manifest, default `main`) touching the sync directory | Runs in the GitHub Environment `--environment` (default `keboola-production`), one at a time per project (`concurrency: kbagent-apply-<project id>`, never cancelled in progress). Finds the merged PR of the commit and runs `sync push --activate-schedules --change-description "PR #N <sha> by <login>: <title>"`. It NEVER passes `--force`: the deletions push holds back are listed in the job summary. |
| `kbagent-drift.yml` | `schedule` (hourly) + `workflow_dispatch` | One run at a time per project (`concurrency: kbagent-drift-<project id>`). Checks out the base branch and runs `sync drift --open-pr` with the READ-ONLY token: changes made outside git (Keboola UI) become Drift PRs (label `kbagent-drift`, branches `kbagent-drift/...`). |
| `kbagent-drift-reject.yml` | `pull_request` `closed` | Only for a Drift PR closed WITHOUT merging (label `kbagent-drift`, head branch `kbagent-drift/...`, not from a fork). In the production environment and the apply concurrency group, runs `sync reconcile --from-pr N --yes` with the write token: Keboola goes back to what git holds. The PR number reaches the script through `env:`. |
| `kbagent-apply-deletions.yml` | `workflow_dispatch` (run by hand) | Same environment and concurrency group. Runs `sync push --force --activate-schedules --change-description "deletions approved by <actor> in run <url>"` on the base branch tip, so each deletion run waits for the environment's required reviewers. |

The two apply workflows and the drift reject then ALWAYS -- also after a failed or cancelled push -- commit
back what the push rewrote (new IDs, ciphertext, manifest): only the files that
changed under the sync directory during the push, plus its `.keboola/`, never
the rest of the repository. The commit carries `[skip ci]`.

Set up in the GitHub repository before the first run (the command prints these):

- secret `KBC_TOKEN`: a Storage API token of the project, used only by the two apply workflows;
- secret `KBC_TOKEN_READONLY`: a READ-ONLY Storage token of the same project, used by the PR check and the drift run;
- variable `KBC_STORAGE_API_URL`: the stack URL (the manifest's `apiHost`);
- environment `keboola-production` (or your `--environment`): add **required reviewers** so every
  apply, and every deletion run, waits for an approval;
- branch protection: the apply jobs push their state commit to the base branch. Allow
  `github-actions[bot]` to push, or set the optional secret `KBAGENT_PUSH_TOKEN` to a GitHub App
  or fine-grained token that may push (the checkout then uses it). The drift run also opens
  its PRs with it. On a Drift PR opened with `github.token`, GitHub creates the
  `kbagent-check.yml` run with the conclusion `action_required`: it waits (pending /
  blocked on the PR) until someone approves it in the Actions tab. Approve it by hand, or
  set `KBAGENT_PUSH_TOKEN` for automatic checks.
- Drift PRs: GitHub refuses a pull request opened with `github.token` unless **Settings >
  Actions > General > Workflow permissions > "Allow GitHub Actions to create and approve pull
  requests"** is on, and it is OFF by default. Turn it on, or set `KBAGENT_PUSH_TOKEN` (with it the
  check on the Drift PRs also runs without a manual approval). Without either, the drift run pushes the
  `kbagent-drift/...` branch and then fails; its last step prints an error naming the setting
  and the secret.

The workflows run kbagent headless (`KBAGENT_PROJECT_FROM_ENV=1`, `--project __env__`); a token is
never written to a file or echoed.

Rules and pitfalls:

- **Plan comments are visible to every reader of the repository.** In a public repository pass
  `--no-plan-comment`: the plan then goes to the job summary of the run.
- **Deletions need their own approved run.** The apply on merge never deletes, because one apply
  run can cover several merges (GitHub keeps only the newest waiting run of a concurrency group),
  so no single pull request can authorize a deletion. Read the job summary, then run
  the `kbagent-apply-deletions.yml` workflow.
- **Existing files are kept.** A workflow file that exists with other content is refused
  (`ALREADY_EXISTS`, exit 1, `details.files`, nothing written) unless `--force`. A re-run with
  the same options reports `unchanged` (a CRLF checkout of the same content too). `--dry-run`
  marks a differing file `conflict`.
- **Refusals:** no `.keboola/manifest.json` = `NOT_INITIALIZED` (exit 1); the sync directory not
  inside a git repository, or `.github`, `.github/workflows` or a workflow file that is a
  symbolic link = `CONFIG_ERROR` (exit 5); a `--kbagent-version` that is not a release (`1.5.0`,
  `1.5.0b1`, `1.5.0.post1`) or a bad `--environment` = `INVALID_ARGUMENT` (exit 2). On a
  development build pass `--kbagent-version`.
- **The version is pinned and stays pinned.** The workflows install the release wheel of that
  version (PyPI as the fallback) and set `KBAGENT_AUTO_UPDATE=false`. Raise it by running
  `sync ci-init --kbagent-version X --force` in a PR. Third-party actions are pinned by commit SHA.
- **The apply jobs check out the branch tip**, not the merged commit, so they see the state the
  previous apply committed back. When several PRs merge while an apply runs, the last waiting run
  applies all of them, and its change description names only its own PR.
- **A commit-back that cannot be pushed** (branch protection, a conflicting commit) fails the job
  with a message that names the fix and uploads the state as the `kbagent-state` artifact (a
  `git format-patch` file): apply it to the base branch by hand before the next merge, or the next
  apply creates the new configurations again.
- One sync directory per repository: the file names and secret names are fixed.
- **Rejecting a Drift PR changes Keboola.** Closing it without merging runs
  `sync reconcile` with the production token (after the environment's approval); merge it
  to keep the change made in Keboola.
