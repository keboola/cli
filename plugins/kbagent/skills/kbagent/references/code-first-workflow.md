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
