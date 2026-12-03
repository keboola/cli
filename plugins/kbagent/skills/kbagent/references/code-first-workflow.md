# Code-first mode (issue #1065)

A synced project (`sync` tree, `.keboola/manifest.json`) can be run code first:
changes go into the local files and reach Keboola only through a reviewed pull
request that CI applies with `sync push`. This file collects what an agent must
know about that mode. The sync basics are in `sync-workflow.md`.

Changes made outside git (Keboola UI) come back as Drift PRs
(branches `kbagent-drift/...`, commits starting `drift:`, label `kbagent-drift`). An emergency
write that skips the PR is a break-glass write, recorded in `.keboola/break-glass.log`.

## What git does not govern

`sync push` applies component configurations (and their rows) only. Some
objects that decide what a project does are not configurations, so they are
never pushed, and a pull request cannot change them:

| Object | Where it lives | How to change it |
|---|---|---|
| Table triggers (a table import starts a flow) | Storage API `/v2/storage/triggers`, production only | Keboola UI |
| Notification subscriptions (who gets the job-failed email or webhook) | Notification Service | `kbagent notification create / delete / replace-recipient / clone` |
| Storage tokens and their grants | Storage API `/v2/storage/tokens` | `kbagent token create / delete / refresh` |
| Storage buckets and tables | Storage API | `kbagent storage ...` (`storage/` holds a read-only export) |

*(since vNEXT)* To make the first three VISIBLE in git, turn on read-only
snapshots for the tree (manifest key `syncSnapshots`):

```bash
kbagent sync init --project prod --with-snapshots                    # new tree
kbagent sync init --project prod --adopt-existing --with-snapshots   # existing tree
kbagent sync init --project prod --adopt-existing --no-with-snapshots  # turn it off
```

Every `sync pull` then writes `snapshots/table-triggers.json`,
`snapshots/notifications.json` and `snapshots/tokens.json` at the tree root. Commit
them: a change made outside git (a trigger added in the UI, a webhook swapped,
a token minted with `canManageTokens`) shows up as a diff of these files in the
next drift pull request. Rules:

- **Read-only.** Editing a file changes nothing in Keboola; `sync push` never
  reads them. While the manifest sets `syncSnapshots`, `sync status` and
  `sync diff` list them under `not_governed` ("not governed: read-only
  snapshot"); after the key is removed, files left behind are not listed.
  Change the object with its own command, then pull.
- **No secrets.** A token row keeps only `id`, `description`, `created`,
  `expires`, `refreshed`, `isMasterToken`, `canManageBuckets`, `canManageTokens`,
  `canReadAllFileUploads`, `bucketPermissions`, `componentAccess` and
  `creatorToken` (id + description) -- never the token value. A webhook
  recipient keeps `url_scheme`, `url_host` and `url_sha256` (first 12 hex
  digits of the SHA-256 of the whole URL): a changed URL shows as a changed
  fingerprint, the URL never reaches git. Email addresses are kept.
- **No churn.** `lastRun` (triggers), `lastUsed*` and `isExpired` (tokens) are
  left out, items are sorted by id and keys sorted, so an unchanged project
  gives byte-identical files and the pull does not rewrite them.
- **Triggers are production only** (the API has no branch-scoped variant): a
  pull of a dev branch writes the production triggers, and the file says
  `"production_only": true`.
- **A partial or failed source is skipped, never written.** A token that
  is neither a master token nor has `canManageTokens` does NOT get 403: the
  Storage API answers 200 with a list that holds only that token. kbagent
  checks the acting token first (`tokens/verify`) and refuses a listing of
  exactly the calling token without the grant, so `tokens.json` is never
  rewritten as "every other token deleted". The pull continues, keeps the old
  file and adds a `SNAPSHOT_SKIPPED` warning (`file`, `reason`, `error_code`
  `ACCESS_DENIED`). The same holds for a payload that is not a list
  (`INVALID_FORMAT`), an API error (its own code), a missing notification
  service (`CONFIG_ERROR`), a connection error (`CONNECTION_ERROR`) and any
  other failure (`UNKNOWN_ERROR`). With `--all-projects` each entry also
  carries `project`. Run the drift pull with a token that can manage tokens,
  or accept that `tokens.json` stays stale.
- `sync pull --no-snapshots` skips the snapshots for one run; `--dry-run` never
  writes them.
- **Never written through a link.** A `snapshots/` directory or snapshot file that
  is a symbolic link is refused with a `SNAPSHOT_SKIPPED` warning
  (`CONFIG_ERROR`); replace it with a real directory or file. Files are
  written to a temp file and moved into place.
- **`sync clone` does not copy `snapshots/`.** The snapshots describe the source
  project; the target's own pull writes its own.

## The pull-request checks: `sync validate` and `sync plan`

*(since vNEXT)* Both are read-class (allowed under `--deny-writes`) and write nothing.

| Step | Command | Fails the check when |
|---|---|---|
| 1. Validate the changed files | `kbagent sync validate --project ALIAS --changed` | any `errors[]` entry (exit 1) |
| 2. Post the plan as a PR comment | `kbagent sync plan --project ALIAS --format markdown > plan.md` | a config is held back by an invalid file (exit 1) |
| 3. After the merge | `kbagent sync push --project ALIAS` (`--force` only when the plan's held-back deletions were approved) | push `errors[]` |

### `sync validate`

Runs on the tree the commands would push from (the active / `--branch` branch, else
`main/`) the same checks the write commands run:

| Check | Code | Level |
|---|---|---|
| `_config.yml` is valid YAML, a mapping, with known top-level keys, a mapping `_configuration_extra` | `SYNC_LOCAL_FILE_INVALID` | error; the config's other checks are skipped |
| keboola.flow definition (ids, phase refs, gotos, the live flow schema when online) | `INVALID_FLOW_DEFINITION` | error |
| body against the component's JSON schema; rows against its row schema when it publishes one; `enum: []` skipped | `CONFIG_SCHEMA_INVALID` | warning; error with `--strict` (names the keyword and constraint, never a value) |
| component schema could not be read or is malformed; no keboola.flow schema | `SCHEMA_UNAVAILABLE` | warning; error with `--strict` |
| component publishes no schema (keboola.scheduler, keboola.variables, ...) | `skipped_checks` note | never an error |
| keboola.scheduler rules of the Scheduler service (5-field cron or an `@daily`-style macro, timezone, `state`, target keys, no unknown keys); target in the tree or the project | `INVALID_SCHEDULE` | error |
| a `#` key whose non-empty value is not `KBC::` ciphertext (configs and rows) | `SYNC_PLAINTEXT_SECRET` | error |
| a SQL statement starting with SELECT (the runtime skips it) | `SQL_SELECT_SKIPPED_BY_RUNTIME` | warning |
| a new keboola.scheduler config for a flow the project already schedules (one listing of the project's schedules) | `DUPLICATE_SCHEDULE` | warning; error with `--strict` (`sync plan` warns too) |

- **CI runs `sync validate --changed` without `--strict`.** Secrets, flow semantics,
  schedule rules and invalid files fail it; schema findings are warnings (Storage does
  not enforce component schemas, and many running configs do not match theirs).
- **Use `--changed` in CI.** It checks only configs whose files differ from the
  manifest baseline, plus new config directories. A config pulled from Keboola and
  never edited can fail its own component schema (the UI does not enforce it), and
  that is not the pull request's fault.
- **`--offline`** (or no registered project, e.g. a CI job without a token) skips the
  component and row schemas, the live flow schema and the lookup of schedule targets
  that are not in the tree; `skipped_checks[]` lists them. The tree is still the one
  the active project, branch or git mapping selects. `skipped_checks[]` also names the
  components with no row schema and the configs of an unknown component -- read it
  before calling a tree checked.
- **A plaintext secret is an error, not something push fixes later.** `sync push`
  would encrypt it, but by then it is in git history. Encrypt it with
  `kbagent encrypt values` (see `encrypt-workflow.md`) and commit the `KBC::` value. The output
  names the key paths, never the values.
- Timezones are checked against the IANA list kbagent ships (the `tzdata` package),
  case-insensitive like the Scheduler, legacy names such as `US/Pacific` included -- the
  same answer on every host.

### `sync plan`

Computed from the same diff and push planning as `sync push --dry-run`, so it never
disagrees with push; unlike `push --dry-run` it needs no write permission.

- `refused_creates`: new configs (and their rows) push would refuse; the reason is in
  `errors[]`, and the plan exits 1.
- `changes[]`: what a plain push applies. `action` create/update/delete, `risk`
  `write` (create, update) or `destructive` (delete), and `changes_what_runs: true`
  for keboola.flow and keboola.scheduler configs.
- `impact.flows`: flows of the tree whose job tasks run a changed config (a deleted
  one too). `impact.schedules`: schedules whose target is a changed flow or a flow in
  `impact.flows` -- these will run differently from their next run. A flow that runs a
  flow is followed, and a new config is matched by its placeholder `_keboola.config_id`.
  The impact covers the flows and schedules of the local tree only.
- `skipped_deletions`: local deletes a plain push holds back; they need
  `sync push --force` (destructive). `conflicts`: both sides changed -- run
  `sync pull` and resolve before merging. `remote_changes`: changed in Keboola, not
  in the PR -- a Drift to pull.
- `--format markdown` puts only the comment on stdout; its first line is
  `<!-- kbagent-sync-plan -->`, and config names are escaped so a pull request cannot
  add markup, HTML or @mentions to the comment CI posts. The `Success:` / `Failed:`
  line goes to stderr. CI finds its earlier comment by that line and updates
  it instead of adding a new one. `--json` returns the same data structured.

### GitHub Actions sketch

```yaml
- run: kbagent sync validate --project prod --changed
- run: kbagent sync plan --project prod --format markdown > plan.md
- run: |
    id=$(gh api repos/$GITHUB_REPOSITORY/issues/$PR/comments \
      --jq '.[] | select(.body | startswith("<!-- kbagent-sync-plan -->")) | .id' | head -1)
    if [ -n "$id" ]; then
      gh api -X PATCH repos/$GITHUB_REPOSITORY/issues/comments/$id -F body=@plan.md
    else
      gh pr comment "$PR" --body-file plan.md
    fi
```

The project token in CI needs read access only for these two steps.

## Reporting

*(since vNEXT)*

`kbagent sync report` answers "who changes what, how often, and what breaks" for one sync tree.
It only reads: the git history of the directory, the break-glass log, `gh` (optional) and the
project's jobs, configuration versions, schedules and table triggers.

```bash
# Last week, in the terminal
kbagent sync report --project prod --directory ./kbc

# Weekly digest to commit or to post (stdout is plain markdown; warnings go to stderr)
kbagent sync report --project prod --directory ./kbc --days 7 --format markdown > reports/$(date +%F).md

# Structured data for an agent or a dashboard
kbagent --json sync report --project prod --directory ./kbc --days 30
```

Sections (`--json` keys):

| Key | What it holds |
| --- | --- |
| `activity` | Commits in the window per author, per top-level folder (component type, a proxy for a team) and per configuration (a config no longer in the manifest is counted by its path, with an empty `config_id`); merged PRs (`Merge pull request #N` merge commits and `... (#N)` squash commits). |
| `drift` | Drift commits, merged Drift PRs, and `github` counts (open now, opened / merged / closed unmerged in the window) when `gh` works. |
| `break_glass` | Log entries in the window (`time`, `command`, `reason`, `user`, `outcome`). The log is JSON Lines, one object per line, appended after the API call; `outcome` is `ok` or the error code. |
| `failures` | Jobs that ended (`endTime`) in error in the window. Each is joined to the configuration version it ran: `pr` (and `pr_commit`, `pr_author`) when the version's change description says `PR #N <sha> by <login>: <title>`, as the apply workflow writes it; otherwise `pr_reason` says why there is no PR (the change description names no PR, no version recorded, the configuration was deleted, the version-read budget was used up). A version read that fails is also an `errors[]` entry. |
| `unowned` | Production `keboola.flow` configs with no commit for `--stale-days` (default 90) AND no description (`_config.yml` `description` or `_description.md`); flows with no cron schedule and no table trigger. |
| `errors` | Keboola reads that failed (`section`, `error_code`, `message`). |

Rules for presenting it:

- The counts are **activity, not productivity**. Never rank people by commit counts.
- `untriggered_flows` does not see cross-project triggers (`cross_project_triggers_checked:
  false`), and triggers are production only. Treat a listed flow as "no trigger kbagent
  checked", then confirm with `kbagent flow triggers`.
- Run it on the base branch (`main`): it reads the history of `HEAD`.
- Without a project (none registered, or several and none active) the report still runs the
  git sections and warns `NO_PROJECT`; pass `--project` for failures and untriggered flows.
- A missing `gh`, an unauthenticated `gh`, a tree that is not a git repository or an unreadable
  break-glass log are warnings (`GH_UNAVAILABLE`, `GIT_HISTORY_UNAVAILABLE`,
  `BREAK_GLASS_LOG_UNREADABLE`), exit 0; a missing log is simply no entries. A failed Keboola
  read (jobs, versions, schedules, triggers) is an `errors[]` entry and exit 1, after the whole
  report.
- A shallow clone (CI checkouts default to depth 1) cuts the history: the report warns
  `GIT_SHALLOW_CLONE` and does not report stale flows. In GitHub Actions check out with
  `fetch-depth: 0`. When git cannot give the last commits (`STALE_FLOWS_UNKNOWN`), stale flows are
  not reported either -- a flow is never called stale because history was missing.
- The version a job ran comes from the job's `result.configVersion`; each version is read once
  (`GET .../versions/{version}`), at most 50 reads per report (`VERSION_READ_BUDGET_REACHED`).
- The job listing reads the newest 500 jobs in error; `failures.truncated: true` means older
  failures in the window were not read. Shorten `--days`.

## Code-first workflow (`kbagent change`)

*(since vNEXT)* (#1065)

A synced project can run in **code-first mode**: kbagent's write commands change
the local files of the sync tree, the change goes to a GitHub pull request, and
Keboola gets it only after review, when CI runs `sync push` on the merge. The
switch is `gitops: true` in `.keboola/manifest.json`; a tree without it behaves
exactly as before.

### Turn it on (once per repository)

```bash
kbagent sync init --project ALIAS --gitops          # new tree (implies --git-branching)
kbagent sync init --project ALIAS --adopt-existing --gitops   # existing tree
git add -A && git commit -m "Code-first sync tree" && git push
```

The base branch is `gitBranching.defaultBranch` (default `main`).

### The journey (human or agent)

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

### Rules an agent must know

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

### Errors

| Code | Exit | Meaning |
|---|---|---|
| `USAGE_ERROR` | 2 | Governed write with no open change, or `--direct` without `--reason` |
| `CHANGE_REFUSED` | 1 | Detached HEAD, already in a change, dirty files outside the tree, no open change, nothing to finish, no `origin` remote |
| `GIT_COMMAND_FAILED` | 1 | A `git` / `gh` command failed (`details.command`, `details.stderr`); re-run `change finish` after fixing it |
| `CONFIG_ERROR` | 5 | The directory is not in a code-first tree |

## Drift

*(since vNEXT)*

Drift is a configuration changed in Keboola that the base branch tree (`gitBranching.defaultBranch`,
default `main`) does not hold. Three commands handle it:

```bash
# What changed in Keboola outside git, grouped into cascades (read-only)
kbagent sync drift --project prod --directory ./kbc

# Open or update the Drift PRs (CI: hourly, on a clean checkout of main)
kbagent sync drift --project prod --directory ./kbc --open-pr --dry-run
kbagent sync drift --project prod --directory ./kbc --open-pr

# A reviewer rejects Drift PR #42: write main's version back over production
kbagent sync reconcile --project prod --directory ./kbc --from-pr 42 --dry-run
kbagent sync reconcile --project prod --directory ./kbc --from-pr 42 --yes

# Two Drift PRs about one incident: fold #43 into #42
kbagent sync drift-merge --directory ./kbc --pr 42 --pr 43
```

How changes become PRs:

- `sync drift` diffs production against the tree. A config whose remote changed
  (`remote_modified`, rows count on their config), a config deleted in Keboola
  (`remote_deleted`) and a config created in Keboola (`remote_added`) are drift. A config that
  changed on BOTH sides (`conflict`) is a `DRIFT_CONFLICT` warning and never goes into a PR.
- Each drifted config's version history gives the changes: version, author
  (`creatorToken.description`), time and change description. Versions older than the last
  commit of the config's directory are not drift; neither is a version a code-first workflow wrote
  (change description starting `PR #N ` from the apply workflow or `deletions approved by ` from
  the deletions workflow).
- Cascades: changes sorted by time; one 60 minutes or more (`--gap-minutes`) after the previous one
  starts a new cascade. One cascade = one Drift PR.
- A config already in an OPEN Drift PR joins that PR whatever the gap (two PRs must not write one
  config). A new cascade that starts within the gap of the newest open Drift PR joins it, but only
  while that PR has no submitted review; after a review it opens a new PR.
- Without version history (a failed read) the whole run is one Drift PR, with the warning
  `DRIFT_HISTORY_UNAVAILABLE`.

What `--open-pr` does:

- Refuses (`CONFIG_ERROR`, exit 5) when the checkout is not the base branch, the sync directory
  has uncommitted changes, or the checkout differs from `origin/<base>`. Needs `git` and a signed-in `gh` (`GH_UNAVAILABLE`, exit 5); in GitHub
  Actions give the job `contents: write` and `pull-requests: write` and set `GH_TOKEN`.
- Pulls the remote state into a scratch copy (`sync pull --theirs`, no jobs, no storage), then for
  each cascade builds the branch `kbagent-drift/<UTC date>-<n>` (or the joined PR's branch) in a
  temporary git worktree (new branches start at a fresh `origin/<base>`), copies only that
  cascade's config directories and manifest entries (only configs actually written go into the
  block), masks plaintext `#` values (`DRIFT_PLAINTEXT_SECRET`; `sync push` then refuses that config until
  the secret is set again as an encrypted value),
  commits `drift: N change(s) by A, B (HH:MM-HH:MM UTC)`, pushes and opens the PR
  `Drift: N changes by A, B (HH:MM-HH:MM UTC)` with the label `kbagent-drift` (created if
  missing), or updates the joined one: an unreviewed PR gets its generated section replaced (your
  text outside it is kept), a reviewed one only its block plus a comment listing the new changes. The base checkout and Keboola are never written.
- The PR body is a table (config, version, author, time, change description) and a block
  `<!-- kbagent-drift {"configs": [...], "base_versions": {...}, ...} -->`. The block is the source
  of truth: `base_versions` are the remote versions the PR was built from. Do not edit it.
- A failed git or `gh` step of one cascade is an `errors[]` item (`GIT_COMMAND_FAILED`, exit 1);
  the other cascades still run. Run the command again: it finds the open PRs and continues. A
  branch that was pushed but whose PR could not be opened is reused (its last commit carries the
  same block), so no second branch is created for those configs.
- An open Drift PR whose branch is behind `origin/<base>` (another PR merged since, so the
  manifest conflicts) is rebuilt: a branch holding only kbagent's `drift:` commits is rebuilt from
  `origin/<base>` with its configs re-applied from production and force-pushed (`--force-with-lease`,
  action `rebuilt`); a branch with any other commit is left alone and a replacement PR is opened
  (`replaces: N`), the old one loses its label (so the reject workflow does not fire) and is closed
  with a link. A stale Drift PR that would hold nothing after the rebuild (main already matches
  production for its configs) loses its label and is closed with "Nothing left to apply"
  (action `closed_empty`); a failed close is the `DRIFT_PR_NOT_CLOSED` warning.
- Without `--open-pr`, configs whose current state an open Drift PR already holds are reported as
  `summary.in_open_prs` ("N config(s) already in open Drift PR #X"), not as "No drift".

Accept or reject:

- **Merge** a Drift PR to accept the change. The tree then matches production for those configs.
- **Close** it without a merge to reject. `sync reconcile --from-pr N` (the reject workflow runs it
  in the production environment) writes the base branch version, read from a fresh
  `origin/<base>` (never the working tree), back over production. It takes only a Drift PR closed
  without a merge, of this repository, on the base branch, with a block of this project and sync
  directory. A config is overwritten only while production still has the version the PR was built
  from (else an `errors[]` `SYNC_CONFLICT` item, exit 1) and only when the PR changes its files.
  The write is `sync push --force` limited to those configs (secret encryption, `If-Match`); rows
  added in Keboola are deleted. A config created or deleted in Keboola, or one with a row deleted
  in Keboola, is refused (re-creating a row would give it a new id that flows do not know): use
  `config delete` / `config restore` or restore the row first. `reconcile` asks for confirmation
  unless `--yes` or `--json`. Name one config with `--component-id` and `--config-id`, or all of a
  PR with `--from-pr N`. Its writes carry the change description
  `Drift rejected: PR #N (kbagent sync reconcile)` (or `kbagent sync reconcile` for one config),
  which `sync drift` never counts as drift. A config deleted in Keboola gets its author and time from
  the trash (the version that deleted it). The result `status` is `reconciled` when it wrote, `unchanged` when it wrote
  nothing (a repeat, or every config refused); each `configs[]` item has `action` `overwritten`,
  `unchanged` or `refused`, and each `errors[]` item `retryable`.
- **Combine** related Drift PRs with `sync drift-merge --pr N --pr M`: the configs of the others are
  copied into the first PR's branch, the blocks are united, the others are closed with a link.
  Refused (`SYNC_CONFLICT`) when one config carries two base versions or the PRs belong to two
  sync directories. A failed close is a warning; running it again finishes the job.

Rules for an agent:

- Run `sync drift` (no `--open-pr`) to answer "what changed in the UI". Never run `reconcile`
  without a `--dry-run` and the user's explicit yes: it overwrites production.
- `--json` keys of `sync drift`: `cascades[]` (`configs`, `authors`, `start`, `end`, `title`,
  `pr`, `changes[]`), `prs[]` (`action` created / updated / unchanged / would_create /
  would_update, `branch`, `url`, `configs`, `base_versions`), `errors[]`, `summary`.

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
2. `sync ci-init --directory DIR` -- writes the six workflows (see "CI" below); commit them.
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
| `kbagent-digest.yml` | `schedule` (Monday 06:00 UTC) + `workflow_dispatch` | One run at a time per project. Full history checkout (`fetch-depth: 0`), `sync report --days 7 --format markdown` with the READ-ONLY token, then `sync digest-publish` updates the pinned issue "kbagent weekly digest" (see "Weekly digest and PR labels"). Posts a one-line summary and the issue link to Slack when the secret `SLACK_WEBHOOK_URL` is set. A report that could not read part of Keboola is still published, then the job fails. |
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

## Weekly digest and PR labels

*(since vNEXT)* Leadership visibility (W21): who changed what reaches GitHub without anyone
opening a terminal.

**Labels on every kbagent PR.** `change finish` labels its PR `kbagent-change` plus one
`area:<component type>` per type it touches (`extractor`, `writer`, `transformation`,
`application`, `other`); a Drift PR gets `kbagent-drift` from `sync drift`. On every push the check
workflow runs `sync pr-labels --pr N --file plan.json` on the plan its check job already
computed (no second plan, no Keboola token in the job that writes) and sets `risk:write` (creates or
updates) or `risk:destructive` (any delete, also one a plain push holds back), and the `area:*`
labels of the plan and of ALL the PR's changed files (read paginated). Without `--file` the
command computes `sync plan` itself. Rules:

- `risk:*` and `area:*` are kbagent's: a re-label removes the ones that no longer apply. Other
  labels are never touched. `kbagent-change` is never added to a Drift PR.
- Missing labels are created; a label another run created at the same moment counts as created,
  and an existing label keeps the color and description the repository gave it.
- A failed labelling never fails the check (`continue-on-error`). `change finish` reports it as a
  `GH_LABELS_NOT_SET` warning; the PR stays open.
- The check workflow has two jobs. `check` is read-only (workflow `permissions: contents: read`):
  validate, the CODEOWNERS check, `sync plan` (one `--json --format markdown` run: the data for the
  labels and its `markdown` for the comment). `publish` (same repository only) is the only job with
  `issues: write` / `pull-requests: write`: it downloads the plan (artifact `kbagent-plan-data`),
  posts the comment and sets the labels; it has no Keboola token.

**The weekly digest issue.** `kbagent-digest.yml` runs `sync digest-publish --file report.json`
on the output of `kbagent --json sync report --project ALIAS --days 7 --format markdown`
(`--file -` reads it from stdin).

**What the digest shows** (everyone who can read the repository sees it): commit counts per author
name and per folder, the merged PRs with their titles, the Drift PR counts, every break-glass
write (time, user, command, reason, outcome), the failed jobs with their configuration IDs and
the PR that made the version they ran, the flows without an owner / a trigger / stale, and per
team and service the commits and failed jobs. No configuration content, no secrets, no tokens.
**A public repository is refused** (`CONFIG_ERROR`, exit 5, nothing posted; checked with
`gh repo view --json visibility`) unless `--allow-public`; the workflow never passes it. The
workflow keeps only the rendered digest (`digest.md`) as the `kbagent-digest` artifact, never the
raw report JSON (job messages, version descriptions).

- ONE issue per sync directory, titled "kbagent weekly digest" ("kbagent weekly digest: DIR" when
  the sync directory is not the repository root), label `kbagent-digest`, pinned. It is found by
  the label (only people with triage rights can set it) and a body whose first line is
  `<!-- kbagent-digest -->`; the second line is `<!-- kbagent-digest-meta {"directory": ..., "week": ...} -->`.
  Do not edit those two lines.
- Each run replaces the body. When the body held an earlier ISO week, that week is first kept as
  one comment (it starts with an archive marker, so a run that failed after the comment does not
  post it again). Two runs in one week only replace the body. A closed digest issue is reopened.
- Several matching issues: the oldest open one is used, warning `DIGEST_DUPLICATE_ISSUES`; close
  the others. A repository pins at most 3 issues: a failed pin is the `DIGEST_NOT_PINNED`
  warning, the issue is still updated.
- A body over 60000 characters is cut; the full report is the `kbagent-digest` artifact.
- The JSON result carries `summary` (counts only, no names) for the Slack post.
- Without a signed-in `gh`, `pr-labels` and `digest-publish` warn `GH_UNAVAILABLE`, change
  nothing and exit 0; any other failed `gh` call is `GIT_COMMAND_FAILED` (exit 1).

## Ownership: `OWNERS.yml`

*(since vNEXT)* Ownership as code (W25). `OWNERS.yml` sits at the root of the sync directory, next
to `.keboola/`. `sync init --gitops` (also with `--adopt-existing`) writes a commented example;
it never overwrites an existing file.

```yaml
version: 1
teams:
  data-eng:
    github: ["@acme/data-eng"]
  analytics:
    github: ["@acme/analytics"]
rules:
  - path: "extractor/**"            # relative to the production tree (main/)
    team: data-eng
    service: Data ingestion
  - component: keboola.snowflake-transformation   # component ID, globs allowed
    team: analytics
    service: Reporting
    github: ["@alice"]              # optional: else the team's handles
```

- `meta_owners` (optional): a team of `teams`, or a list of handles, that owns `OWNERS.yml`, the
  CODEOWNERS file and `.github/workflows/kbagent-*.yml` in the generated block. Without it those
  files get no line there.
- `version` must be the integer `1`; `teams` must be a mapping and `rules` a list (an empty
  mapping where a list belongs is refused, never read as "no rules").
- Rules are read in order and the **last matching rule wins** (like CODEOWNERS). A `path` rule
  matches a configuration directory or any of its parents (`extractor` owns all of
  `extractor/`); `*` stops at `/`, `**` does not, `?` is one character. `!`, `[ ]`, backslashes,
  whitespace, `.` / `..` segments and absolute paths are refused.
- When `teams` is given, every rule's team must be listed there.
- **`sync plan`** adds `owner` (`team`, `service`, `github`, `rule`) to each change (null = no
  rule owns it) and `ownership` {`checked`, `teams`, `cross_team`, `unowned`}. `cross_team` lists a
  flow of one team whose task runs a changed configuration of another team (from the plan's
  impact, so the flows of the local tree only). The plan comment shows owners and handles as
  text: nobody is mentioned.
- **`sync report`** adds `ownership` (`teams` and `services`: `config_commits` -- each commit
  counted once per configuration it touched -- and `failures`; an empty team is what no rule
  owns) and splits "Unowned production": flows without an owner (no rule; `ownerless_flows`,
  `owners_checked`), flows without a trigger (no schedule, no table trigger; `untriggered_flows`)
  and stale flows (no commit for `--stale-days` and no description).
- An invalid `OWNERS.yml` is an `OWNERS_FILE_INVALID` warning in plan and report (the sections
  say `checked: false`); a missing one just `checked: false`.

```bash
kbagent sync owners generate-codeowners --directory ./kbc --dry-run   # the lines
kbagent sync owners generate-codeowners --directory ./kbc             # write them
kbagent sync owners generate-codeowners --directory ./kbc --check     # CI: exit 1 when out of date
```

`generate-codeowners` writes one block, `# BEGIN kbagent owners: DIR` ... `# END kbagent owners:
DIR`, into the CODEOWNERS file GitHub reads (`.github/CODEOWNERS`, else `CODEOWNERS`, else
`docs/CODEOWNERS`; a new `.github/CODEOWNERS` when there is none). Every line outside the block
is kept byte for byte (CRLF, LF or mixed; the block's own lines use CRLF only in a pure CRLF
file). **The block always comes after every hand-written line**, so its rules win for the sync
tree: it is appended to a file that has none, replaced in place while nothing hand-written
follows it, else moved to the end (blocks of other sync directories do not count, so two trees
in one repository do not swap places). A hand-written line whose path is the same as, or inside, a
generated pattern stops applying: warning `CODEOWNERS_OVERRIDES_MANUAL` with its line number --
move that ownership into `OWNERS.yml`. The file's mode is kept. Component rules are expanded
against the configurations on disk (a new config folder without an id yet is included), not only
the manifest. A CODEOWNERS file, temp file or parent directory that is a symbolic link, or a path
that leaves the repository, is refused. A `component` rule is written as the directories of that component's configurations
(run the command again after a pull adds some). Warnings: `OWNERS_RULE_UNMATCHED` (a rule matches
no configuration; a path rule is still written for future configs), `OWNERS_NO_GITHUB` (no
handles: the line is written WITHOUT owners, which in CODEOWNERS clears the owners of earlier
lines -- "last rule wins" holds there too, and nobody is asked to review those paths). `--check`
writes nothing and exits 1 (`status: out_of_date`) when the file differs from what `OWNERS.yml`
generates; the check workflow runs it whenever the tree has an `OWNERS.yml`. Refused with `SYNC_LOCAL_FILE_INVALID` (exit 1): no or an invalid
`OWNERS.yml`, a CODEOWNERS that is a symbolic link or not UTF-8, unbalanced markers (fix them by
hand). Ownership routes reviews and reports; it is not an access control.
