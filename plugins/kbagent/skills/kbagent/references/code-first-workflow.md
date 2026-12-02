# Code-first Workflow -- Keboola changes through reviewed pull requests

In code-first mode a synced project (`sync` tree, `.keboola/manifest.json`) is
changed through git: changes go into the local files, a pull request is
reviewed, CI checks it and posts a plan, and after the merge CI applies it with
`sync push`. This file collects the code-first commands; start from
`sync-workflow.md` for the sync tree itself.

## CI: `kbagent sync ci-init`

*(since vNEXT)*

`sync ci-init` writes the GitHub Actions workflows into the git repository that
holds the sync directory. It writes only local files (no API call, no token);
commit them in a pull request like any other change.

```bash
# Preview: which files, which version, which branch.
kbagent sync ci-init --directory ./my-project --dry-run

# Write them (pins the running kbagent version unless --kbagent-version is given).
kbagent sync ci-init --directory ./my-project [--kbagent-version 1.5.0] [--environment keboola-production]
```

What it writes (into `<git root>/.github/workflows/`):

| File | Trigger | What it does |
|------|---------|--------------|
| `kbagent-check.yml` | `pull_request` touching the sync directory | `sync validate --strict` (a failure fails the check), then `sync plan --format markdown`, posted as ONE PR comment that starts with `<!-- kbagent-sync-plan -->` and is updated on every push to the PR (via `gh api`, no third-party action). A plan longer than ~60 kB is cut, with a link to the run log. |
| `kbagent-apply.yml` | `push` to the base branch (`gitBranching.defaultBranch` from the manifest, default `main`) touching the sync directory | Runs in the GitHub Environment `--environment` (default `keboola-production`), one at a time per project (`concurrency: kbagent-apply-<project id>`, never cancelled in progress). Finds the merged PR of the commit and runs `sync push --activate-schedules --change-description "PR #N <sha> by <login>: <title>"`; `--force` (deletes) only when the merged PR carries the label `allow-delete`. Then ALWAYS -- also after a failed push -- commits back what the push rewrote (new IDs, ciphertext, manifest) with `[skip ci]` and pushes it to the base branch. |

Set up in the GitHub repository before the first run (the command prints these):

- secret `KBC_TOKEN`: a Storage API token of the project (the workflows run kbagent headless:
  `KBAGENT_PROJECT_FROM_ENV=1`, `--project __env__`; the token is never written to a file or echoed);
- variable `KBC_STORAGE_API_URL`: the stack URL (the manifest's `apiHost`);
- environment `keboola-production` (or your `--environment`): add **required reviewers** so every apply waits for an approval;
- label `allow-delete`: put it on a PR that should delete configurations or rows in Keboola;
- branch protection: the apply job pushes its state commit to the base branch as
  `github-actions[bot]`; allow that actor to push (or the commit-back fails, see below).

Rules and pitfalls:

- **Existing files are kept.** A workflow file that exists with other content is refused
  (`ALREADY_EXISTS`, exit 1, `details.files`, nothing written) unless `--force`. A re-run with
  the same options reports `unchanged`. `--dry-run` marks such a file `conflict`.
- **Refusals:** no `.keboola/manifest.json` = `NOT_INITIALIZED` (exit 1); the sync directory not
  inside a git repository = `CONFIG_ERROR` (exit 5, run `git init` or clone first); a
  `--kbagent-version` that is not a release (`1.5.0`, `1.5.0b1`, `1.5.0.post1`) or a bad
  `--environment` = `INVALID_ARGUMENT` (exit 2). On a development build pass `--kbagent-version`.
- **The version is pinned and stays pinned.** The workflows install the release wheel of that
  version (PyPI as the fallback) and set `KBAGENT_AUTO_UPDATE=false`. Raise it by running
  `sync ci-init --kbagent-version X --force` in a PR.
- **The apply job checks out the branch tip**, not the merged commit, so it sees the state the
  previous apply committed back. GitHub keeps only the newest waiting run of a concurrency
  group: when several PRs merge while an apply runs, the last waiting run applies all of them,
  and its change description names only its own PR.
- **A commit-back that cannot be pushed** (branch protection, a conflicting commit) fails the
  job and uploads the state as the `kbagent-state` artifact (a `git format-patch` file): apply
  it to the base branch by hand before the next merge, or the next apply creates the new
  configurations again.
- **Fork PRs get no secrets**: the check fails on a PR from a fork. Run code-first changes from
  branches of the repository.
- One sync directory per repository: the file names and the `KBC_TOKEN` secret are fixed.
- There is no drift workflow yet (changes made in the Keboola UI); a later version adds
  `kbagent-drift.yml`.
