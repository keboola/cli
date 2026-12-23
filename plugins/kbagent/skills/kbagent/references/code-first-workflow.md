# Code-first workflow (`kbagent change`)

*(since vNEXT)* (#1065)

A synced project can run in **code-first mode**: kbagent's write commands change
the local files of the sync tree, the change goes to a GitHub pull request, and
Keboola gets it only after review, when CI runs `sync push` on the merge. The
switch is `gitops: true` in `.keboola/manifest.json`; a tree without it behaves
exactly as before.

## Turn it on (once per repository)

```bash
kbagent sync init --project ALIAS --gitops          # new tree (implies --git-branching)
kbagent sync init --project ALIAS --adopt-existing --gitops   # existing tree
git add -A && git commit -m "Code-first sync tree" && git push
```

The base branch is `gitBranching.defaultBranch` (default `main`).

## The journey (human or agent)

```bash
kbagent change create "Run the orders flow hourly"     # git branch from main, named after the title
kbagent flow schedule --project ALIAS --flow-id 123 --cron "0 * * * *"
kbagent config update --project ALIAS --component-id C --config-id ID --set 'parameters.x=1'
kbagent change detail                                  # what changed under the sync tree
kbagent change finish                                  # encrypt secrets, commit, push, open the PR
```

- `change create TITLE [--with-dev-branch] [--project ALIAS] [--dry-run]` creates
  and checks out a branch from the base branch. TITLE is required.
  `--with-dev-branch` also links a Keboola dev branch (like `sync branch-link`,
  same permission); a failed link is a `DEV_BRANCH_NOT_LINKED` warning, the
  change stays created.
- **Governed commands** -- `flow schedule`, `flow update`, `config update`,
  `config row-create`, `config row-update`, `config row-delete`,
  `transformation edit` -- write the production tree of the sync dir instead of
  the API and print `production unchanged; N file(s) changed in change
  '<title>'` (`--json`: `sink: "local"`, `production_unchanged`, `change`,
  `files_changed`). They run the same validation as before, on the LOCAL file.
  A new schedule or row is a folder without an id (`local:<path>`); `sync push`
  creates it. Nothing is activated until then (`sync push --activate-schedules`).
  A deleted row is a removed folder: `sync push --force` deletes it in Keboola.
  A target the tree does not track is `NOT_FOUND`: merge the open Drift PR that
  brings it, or `sync pull` on the base branch, first. `flow schedule` refuses
  (`CHANGE_REFUSED`) when production already has an untracked schedule for the flow.
  `--change-description` is not kept in the files (`CHANGE_DESCRIPTION_IGNORED`).
- `change finish [--draft] [--no-pr] [--dry-run]` encrypts every plaintext `#` value in the
  changed `_config.yml` files (Encryption API; the ciphertext is written back),
  commits only `.keboola/` and the branch folders, pushes, and opens the PR with
  `gh` (title = change title, body lists the changed configs). Without `gh` it
  prints the GitHub compare URL in a `GH_PR_NOT_OPENED` warning and exits 0
  (also when `gh` fails after the push). Re-running it reuses the commit, the
  pushed branch and an open PR. `--dry-run` prints the plan: files to commit,
  secrets to encrypt, refusals, the push and the PR.
- `change delete [--dry-run] [--yes]` (destructive) discards the change's own work: back to
  the base branch, the change branch deleted. Files that were already uncommitted at
  `change create` make it refuse; `.keboola/break-glass.log` is kept. A pushed branch and
  its PR stay on the remote.
- `change finish` refuses to push when a commit of the change holds a plaintext `#`
  value (a commit made by hand) or a `#` key has a non-string value; it names the
  commit, file and key path, never the value. Squash with `git reset --soft <base>`
  and run `change finish` again.

## Rules an agent must know

- **On the base branch (or a detached HEAD, or any branch not created by
  `change create`) a governed command is refused** with `USAGE_ERROR` (exit 2)
  naming `kbagent change create`. Create a change; do not switch to `--direct`.
- `--dry-run` of `config update` / `transformation edit` works without a change:
  it reads the local tree and writes nothing.
- **Break-glass:** `--direct --reason TEXT` (or `--reason-file PATH`) on a governed command writes to
  Keboola as before, appends one JSON line (`time`, `command`, `reason`, `user`,
  `outcome`: `ok` or the error code) to `.keboola/break-glass.log` AFTER the
  API call, and adds a `BREAK_GLASS_WRITE` warning. Only on an
  explicit user request (an incident); the log is committed with the next change.
- **Every other write or destructive command** run inside a code-first tree of
  its project (also `http post/patch/delete`) still writes to Keboola and adds a
  top-level `NOT_GOVERNED` warning naming the command and object. Not for a
  `--dry-run`, `job run` or `flow run`. Tell the user the write skipped review.
- **A guard rail, not a lock** (ADR 0002): governance depends on the working
  directory of a CLI command. Run from outside the tree, with `--direct`, or
  through `kbagent serve`, a write still reaches production.
- A dev-branch target (`--branch ID`, `branch use`) writes to that branch as before,
  with a `NOT_GOVERNED` warning. `--direct` is destructive-class (blocked by
  `--deny-destructive`). Write results mask plaintext `#` values (`***`) and list them
  in `plaintext_written`. `transformation show` reads the local files, so its block
  ids match what `transformation edit` applies.
- Only the CLI is governed. `kbagent serve` REST routes always write to Keboola
  (no sink, no `NOT_GOVERNED`), whatever directory the server runs in.
- A change commits only the sync tree. Uncommitted files elsewhere in the repo
  make `create`, `finish` and `delete` refuse with `CHANGE_REFUSED`.
- Plaintext secrets sit in the working tree until `change finish` encrypts them;
  never `git commit` the sync tree by hand in code-first mode.

## Errors

| Code | Exit | Meaning |
|---|---|---|
| `USAGE_ERROR` | 2 | Governed write with no open change, or `--direct` without `--reason` |
| `CHANGE_REFUSED` | 1 | Detached HEAD, already in a change, dirty files outside the tree, no open change, nothing to finish, no `origin` remote |
| `GIT_COMMAND_FAILED` | 1 | A `git` / `gh` command failed (`details.command`, `details.stderr`); re-run `change finish` after fixing it |
| `CONFIG_ERROR` | 5 | The directory is not in a code-first tree |
