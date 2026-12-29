# PR mode (issue #1065)

A synced project (`sync` tree, `.keboola/manifest.json`) can run in PR mode:
changes go into the local files and reach Keboola only through a reviewed pull
request that CI applies with `sync push`. This file collects what an agent must
know about that mode. The sync basics are in `sync-workflow.md`.

*(since vNEXT)* The 1.5.0 betas called this mode "code-first" (`sync init --gitops`,
manifest key `gitops`, marker `KBC.kbagent.codeFirst`). Those names are refused now:
see gotchas.md "PR mode: the 1.5.0 beta names are refused".

Changes made outside git (Keboola UI) come back as Drift PRs
(branches `kbagent-drift/...`, commits starting `drift:`, label `kbagent-drift`). An emergency
write that skips the PR is a direct write, recorded in `.keboola/direct-writes.log`.

## Coverage: what PR mode covers

*(since vNEXT)* PR mode makes changes **auditable by convention**; it does not enforce
them (a guard rail, not a lock). State the coverage when you describe the mode; `sync report`
prints it as its header line and `sync doctor` under its checks.

| Class | What | How |
|---|---|---|
| Via pull request (reviewed before production, by convention) | component configurations and their rows (flows, schedules, transformations, extractors, writers) changed through a `kbagent change` in the PR-mode tree | a pull request, reviewed when the repository requires review (branch protection), then the apply workflow (`sync push`) after the Environment approval |
| Detected after the fact | configurations changed in Keboola outside git: the UI, the API, another token, `kbagent serve`, a write outside the tree, a `--direct` write | `sync drift` opens a Drift PR when it detects changes. Drift is scheduled hourly. GitHub can delay it by hours. Run the workflow manually for an immediate check. GitHub disables schedules after 60 days without repository activity; snapshots show trigger, notification and token changes as a diff |
| Not covered | table data, jobs and their runs, Storage buckets and tables, tokens, table triggers and notification subscriptions (read-only snapshots only), any write through `kbagent serve` or another token before the next drift run | their own commands and the Keboola audit log |

The project marker (branch metadata `KBC.kbagent.prMode`, when set) makes kbagent flag or
refuse writes from outside the tree too; it is a guard rail as well, not security.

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
  `sync diff` list them under `not_via_pr` ("not via PR: read-only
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
| 2. Post the plan as a PR comment | `kbagent sync plan --project ALIAS --format markdown > plan.md` | a config is held back by an invalid file, or (PR mode) overlaps an open Drift PR or changed in Keboola (exit 1) |
| 3. After the merge | `kbagent sync push --project ALIAS` (`--force` only when the plan's held-back deletions were approved) | push `errors[]` |

### Overlap with Drift PRs and concurrent edits

*(since vNEXT)* In a PR-mode tree (`prMode: true`; any other tree is unchanged) both checks
fail the pull request when a config it touches (a changed config, or a row of it):

| Code | Meaning | What to do |
|---|---|---|
| `OVERLAPS_OPEN_DRIFT` | the config is also in an open Drift PR of this project and sync directory (`drift_pr`, `drift_pr_url`) | merge or resolve the Drift PR first, update the branch, change the config again |
| `REMOTE_CHANGED_SINCE_BASE` | the config changed in Keboola since the tree's baseline (a concurrent UI edit; the diff calls it a conflict or a remote change) | merge the Drift PR that brings it (or `sync pull` on the base branch; on the change branch it is refused), update the branch |

- The open Drift PRs are read with `gh api --paginate` (every page, never cut at a limit; a
  listing that cannot be read whole is not a pass). Cross-repository PRs are never Drift PRs.
- **In GitHub Actions (`GITHUB_ACTIONS=true`) a check that cannot run fails**: a `gh` failure is an
  `errors[]` `GH_UNAVAILABLE` item, a failed remote read an `API_ERROR` item, so a required check
  never passes because its token is misconfigured. Locally and with `--offline` they are
  `skipped_checks` notes (`drift_overlap`, `remote_changed_since_base`). The check workflow gives
  both steps `GH_TOKEN` and `pull-requests: read`.
- The pull request being checked is skipped by its number (`GITHUB_REF` `refs/pull/<N>/merge`, else
  `pull_request.number` of `GITHUB_EVENT_PATH`), never by its branch name; locally by the checked-out
  branch.
- A touched config is any config whose files differ from the baseline, also one deleted in Keboola
  (an edit that cannot be applied is `REMOTE_CHANGED_SINCE_BASE`), and a row added in Keboola
  (`remote_only_rows`) counts on its config. *(since vNEXT)* only when the checked-out branch
  changed its files (against the merge base of HEAD and `origin/<base>`, else `<base>`, committed
  or not): a merged change the apply held back on the base branch no longer blocks every other
  change. When git cannot tell (no base ref, e.g. a shallow CI checkout) every config that differs
  from the baseline still counts. The finding names the config and the way out (Drift PR, or for a
  held-back change `sync reconcile` / revert); `change finish` repeats each finding. The same rule
  applies to a held `secret_edit` in `sync plan`: one of a config the branch did not change is a
  warning there, not an error (the apply still fails on it). Reconcile / revert advice is given for
  a production target only.
  `sync plan` in a PR-mode tree lists each conflict with its way out (`hint`), not "run sync pull".
- **An apply that holds a merged change back fails** *(since vNEXT)*. A config or row changed in
  Keboola after review is never overwritten: the diff calls it a conflict, or the update's `If-Match`
  is refused. Either way it is an `errors[]` `SYNC_CONFLICT` item, the push exits 1, and the apply
  run is red; its job summary lists the config as `NOT APPLIED (SYNC_CONFLICT)`. (The 1.5.0 betas
  only counted a conflict in `skipped_conflicts` and ended green.) No Drift PR can bring such a
  config: `sync drift` reports it as `DRIFT_CONFLICT`. Two ways out, the user decides:
  - keep git's version: `kbagent sync reconcile --project ALIAS --component-id C --config-id ID` on a
    checkout of the base branch -- destructive, it overwrites the change made in Keboola. *(since
    vNEXT)* the apply, `sync drift`, `sync plan` and `sync doctor` print the command with the
    config's real ids. Reconcile also writes a difference in an encrypted value only (the diff
    alone cannot see one). Afterwards it refreshes the baseline of what it wrote in the directory
    it ran in (`baseline.refreshed`), when the files there equal Keboola; otherwise a
    `BASELINE_NOT_REFRESHED` warning. Get that `.keboola/manifest.json` into the base branch: the
    drift-reject workflow commits it back; on your machine carry it in a change (`change create`,
    `change finish`). Until it is there, a new edit in Keboola reads as a conflict in CI. In any
    tree `sync pull` gives a config (or row) whose files equal Keboola a fresh baseline instead of
    skipping it as locally modified (not when an encrypted value differs);
  - keep Keboola's version: revert the merged change in a pull request; the next Drift PR then brings
    Keboola's version, and the change can be made again on top of it.
- **What else makes an apply red** *(since vNEXT)*. An apply is never green when a merged change
  did not reach Keboola. Besides a conflict and every failed write:
  - an edited config or row that was deleted in Keboola after review (`remote_deleted`,
    `SYNC_CONFLICT`). A config: `config restore` it and run the apply again; a row: add it as a new
    row; or accept the deletion by merging its Drift PR. A deletion in Keboola of something the tree
    did not change is drift and stays green;
  - an edit of ONLY an encrypted value that git did not provably make (`secret_edit`,
    `SYNC_CONFLICT`). *(since vNEXT)* An edit of only encrypted values is pushed like any other
    update when the file, with Keboola's current ciphertext put back, is byte for byte the file of
    the last pull or push (its `pull_hash`): then nothing else changed and Keboola still holds the
    old value. `sync diff` lists it as `modified` with `secret_only: true`, `sync plan` as
    `update, encrypted value`. When Keboola's value changed too (a secret rotated in the UI), or the
    file changed in other ways diff does not see (comments, formatting), it is held back: `sync
    diff` lists it under `secret_edits`, and `sync plan` (so the pull-request check) and the apply
    fail with it. Ways out: change something else in the same file too in a pull request (push
    then sends the whole file, git wins), or copy Keboola's value into the file (Keboola wins).
    Before vNEXT every such edit was held back, and `sync plan` and the check did not see it;
  - a file push would not read as written (`SYNC_LOCAL_FILE_INVALID`): a `_config.yml` in a `rows/`
    folder of no configuration, a config whose id the manifest tracks on another branch only, a
    `_description.md` and an inline description that differ, an unreadable `pyproject.toml`.
  - Green by design: deletions (they wait for the deletions workflow), components in
    `ignoredComponents`, files that are no configuration (`storage/`, `snapshots/`, an unowned code
    file), and schedules the push did not write (they get a `SCHEDULE_NOT_REGISTERED` warning).
- When `sync drift` changes what an open Drift PR holds (new versions, a rebuild), it dismisses the
  PR's approvals and says so in a comment: an approval covers the versions it saw. A dismissal the
  token may not make is a `DRIFT_APPROVAL_NOT_DISMISSED` warning (the comment is still posted).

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
  names the key paths, never the values. A value that is exactly one Vault reference,
  `"{{ vault.KEY }}"` (quoted in YAML), is not a secret *(since vNEXT)*: nothing reports, masks or
  encrypts it. Text around the reference makes the whole value plaintext again.
- Timezones are checked against the IANA list kbagent ships (the `tzdata` package),
  case-insensitive like the Scheduler, legacy names such as `US/Pacific` included -- the
  same answer on every host.

### `sync plan`

Computed from the same diff and push planning as `sync push --dry-run`, so it never
disagrees with push; unlike `push --dry-run` it needs no write permission.

In a PR-mode tree `sync plan` and `sync validate` treat a git branch with no dev-branch link
as production, like a `change create` branch *(since vNEXT)*: a pull request branch made with
plain git (one that adds `OWNERS.yml`, which a change cannot carry) can be planned. They say so:
`sync plan` adds a `UNLINKED_BRANCH_PRODUCTION` warning and `sync validate`'s `tree.chosen_by`
ends with "unlinked git branch 'X' in a PR-mode tree -> production". `sync pull` /
`push` / `diff` still refuse such a branch (`CONFIG_ERROR`, "not linked to a Keboola branch"),
and so do plan and validate in a tree without `prMode: true`.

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
It only reads: the git history of the directory, the direct write log, `gh` (optional) and the
project's jobs, configuration versions, schedules and table triggers.

```bash
# Last week, in the terminal
kbagent sync report --project prod --directory ./kbc

# Weekly digest to commit or to post (stdout is plain markdown; warnings go to stderr)
kbagent sync report --project prod --directory ./kbc --days 7 --format markdown > reports/$(date +%F).md

# Structured data for an agent or a dashboard
kbagent --json sync report --project prod --directory ./kbc --days 30
```

For an executive brief follow [Chief of Staff](../../chief-of-staff/SKILL.md). sync report apply_evidence[].changes[] shows apply-time PR evidence, self-declared actor, history_status and output_verification. Unknown evidence stays unverified.

Sections (`--json` keys):

| Key | What it holds |
| --- | --- |
| `activity` | Commits in the window per author, per top-level folder (component type, a proxy for a team) and per configuration (a config no longer in the manifest is counted by its path, with an empty `config_id`); merged PRs (`Merge pull request #N` merge commits and `... (#N)` squash commits). |
| `drift` | Drift commits, merged Drift PRs, and `github` counts (open now, opened / merged / closed unmerged in the window) when `gh` works. |
| `direct_writes` | Log entries in the window (`time`, `command`, `reason`, `user`, `outcome`). The log is JSON Lines, one object per line, appended after the API call; `outcome` is `ok` or the error code. |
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
  direct write log are warnings (`GH_UNAVAILABLE`, `GIT_HISTORY_UNAVAILABLE`,
  `DIRECT_WRITES_LOG_UNREADABLE`), exit 0; a missing log is simply no entries. A failed Keboola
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

## PR-mode workflow (`kbagent change`)

*(since vNEXT)* (#1065)

A synced project can run in **PR mode**: kbagent's write commands change
the local files of the sync tree, the change goes to a GitHub pull request, and
Keboola gets it only after review, when CI runs `sync push` on the merge. The
switch is `prMode: true` in `.keboola/manifest.json`; a tree without it behaves
exactly as before.

### Turn it on (once per repository)

```bash
kbagent sync init --project ALIAS --pr-mode          # new tree (implies --git-branching)
kbagent sync init --project ALIAS --adopt-existing --pr-mode   # existing tree
git add -A && git commit -m "PR-mode tree" && git push
```

The base branch is `gitBranching.defaultBranch` (default `main`).

### The journey (human or agent)

```bash
kbagent change create "Run the orders flow hourly"     # git branch from main, named after the title
kbagent flow schedule --project ALIAS --flow-id 123 --cron "0 * * * *"
kbagent config update --project ALIAS --component-id C --config-id ID --set 'parameters.x=1'
kbagent change detail                                  # what changed under the sync tree
kbagent change finish --project P --summary "Refresh orders hourly so sales sees new orders sooner."
```

- `change create TITLE [--with-dev-branch] [--project ALIAS] [--dry-run]` creates
  and checks out a branch from the base branch. TITLE is required.
  `--with-dev-branch` also links a Keboola dev branch (like `sync branch-link`,
  same permission); a failed link is a `DEV_BRANCH_NOT_LINKED` warning, the
  change stays created.
- **PR-mode commands** -- `flow schedule`, `flow update`, `config update`,
  `config row-create`, `config row-update`, `config row-delete`,
  `transformation edit` -- write the production tree of the sync dir instead of
  the API and print `production unchanged; N file(s) changed in change
  '<title>'` (`--json`: `sink: "local"`, `production_unchanged`, `change`,
  `files_changed`). They run the same validation as before, on the LOCAL file.
  A new schedule or row is a folder without an id (`local:<path>`); `sync push`
  creates it. Nothing is activated until then (`sync push --activate-schedules`).
  *(since vNEXT)* That option activates only the schedules the push created or updated,
  plus those whose activation failed before. A tracked schedule that does not run as its file
  says (not registered, or registered with another cron, timezone or state) is named by one
  `SCHEDULE_NOT_REGISTERED` warning and in the apply's job summary; change it in a pull request
  (its description is enough) to activate it.
  A deleted row is a removed folder: `sync push --force` deletes it in Keboola.
  A target the tree does not track is `NOT_FOUND`: merge the open Drift PR that
  brings it, or `sync pull` on the base branch, first. `flow schedule` refuses
  (`CHANGE_REFUSED`) when production already has an untracked schedule for the flow.
  `--change-description` is not kept in the files (`CHANGE_DESCRIPTION_IGNORED`).
- **`sync push` and `sync pull` are refused on a change branch** *(since vNEXT)* (`CHANGE_REFUSED`,
  exit 1, before anything is read or written; also with `--dry-run`, `--force` or
  `--activate-schedules`): the branch works on the production tree, so a push would apply the change
  with no review, and a pull would overwrite the change with production. Push: `change finish`, the
  apply workflow pushes after the merge (`sync plan` previews it). Pull: on the base branch. A
  linked dev branch (`--with-dev-branch`) or `--branch DEV_ID` still works, and so do `sync diff`,
  `status`, `plan` and `validate`.
(since vNEXT) A new PR requires `change finish --summary "what changes and why"` or `--summary-file PATH` (`-` reads stdin).
Write the business result in the owner's language. Omit it for `--no-pr` or to keep an existing summary.
Supplying it again replaces only that block. Attribution below it is self-declared. The title is the change title.
Configuration names and deletions stay visible. The plan appears once, in CI's comment or in the description if comments are off.

Drift PRs show who edited what in Keboola and when (UTC), field differences and line counts.
Merge to keep the edit. To restore the approved version, add `kbagent-reject` before closing.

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
  `change create` make it refuse; `.keboola/direct-writes.log` is kept. A pushed branch and
  its PR stay on the remote.
- `change finish` refuses to push when a commit of the change holds a plaintext `#`
  value (a commit made by hand) or a `#` key has a non-string value; it names the
  commit, file and key path, never the value. Squash with `git reset --soft <base>`
  and run `change finish` again.

### Checks before the pull request, and following it

*(since vNEXT)*

- `change finish` first runs `sync validate --changed` (offline when no project resolves) on the
  PRODUCTION tree and branch -- the target of the PR-mode writes, also when the change is linked
  to a dev branch. A validate error refuses the finish with `CHANGE_REFUSED` before anything is
  committed; fix the files (`sync validate --changed` lists them). An `OVERLAPS_OPEN_DRIFT` or
  `REMOTE_CHANGED_SINCE_BASE` finding is named in the refusal with what to do (merge the Drift PR
  / pull first; `error.details.codes`). A plaintext `#` value is not
  an error here: `change finish` encrypts it before the commit (`checks.validate.will_encrypt`
  lists the configs); CI still rejects one that reaches a commit. `--skip-checks` skips the
  checks (CI still runs them).
- `sync plan` runs AFTER the encryption and the commit, so it reads ciphertext only, and its
  Markdown is masked once more with the plaintext values the tree held. It goes into the body of
  a new pull request when `kbagent-check.yml` does not post plan comments. A plan that cannot be computed is a `PLAN_NOT_AVAILABLE` warning. The result has
  `checks` (`validate`: `configs`, `failed`, `warnings`, `offline`, `summary`, `errors`,
  `will_encrypt`; `plan`: `summary`, `changes`, `errors`; `plan_in_body`). The body goes to `gh`
  as a file.
- `change finish --return-to-base` checks out the base branch once the pull request is opened or
  found (or with `--no-pr`): `returned_to_base`. A failed checkout is a `RETURN_TO_BASE_FAILED`
  warning; the change is submitted either way.
- `change detail --json` keys: `open`, `directory`, `branch`, `base_branch`, `title`,
  `base_commit`, `files_changed`, `configs_changed`, `last_checks` (what the last `change finish`
  checked, with `checked_at` and `head`), `pull_request` (`number`, `url`, `state`
  OPEN/MERGED/CLOSED, `draft`, `checks` passing/failing/pending/none, `checks_count`; `null`
  before `change finish`), `overlapping_drift_prs` (`number`, `url`, `configs`: merge them first),
  `receipt` (after the merge: `path`, `receipt`, `source_sha`, `included_prs`, `status`
  ok/partial/failed/started, `unknown_outcome`, `state_persisted`, `configs`, `created`,
  `errors`, `finished_at` of the newest receipt on `origin/<base>` whose `included_prs` names the
  PR; read without a fetch), `apply_record` (the same fields of the record Keboola keeps of the
  last apply of this sync directory, read with the tree's registered project; a failed read is
  an `APPLY_RECORD_UNAVAILABLE` warning),
  `next_step` (one line) and `warnings` (`GH_STATUS_UNAVAILABLE` when `gh` is missing or fails).

### Rules an agent must know

- **On the base branch (or a detached HEAD, or any branch not created by
  `change create`) a PR-mode command is refused** with `USAGE_ERROR` (exit 2)
  naming `kbagent change create`. Create a change; do not switch to `--direct`.
- `--dry-run` of `config update` / `transformation edit` works without a change:
  it reads the local tree and writes nothing.
- *(since vNEXT)* **What a change holds:** `.keboola/` (receipts included), the branch folders,
  `OWNERS.yml` of the sync directory and the ONE CODEOWNERS file GitHub honours at the
  repository root (the first of `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`; with none,
  `.github/CODEOWNERS`). An uncommitted `OWNERS.yml` (the example `sync init --pr-mode` writes)
  comes along into `change create` and is committed by `change finish`; any other uncommitted
  file outside these (a stray second CODEOWNERS too) refuses with `CHANGE_REFUSED`. A change that
  edits `OWNERS.yml` or CODEOWNERS changes who must review: `change finish` adds an
  `OWNERSHIP_FILES_CHANGED` warning (`files`), and the PR body and the `sync plan` markdown start
  with "Changes who must review: OWNERS.yml / CODEOWNERS". `sync ci-init` puts the CODEOWNERS
  paths into the check workflow's `paths:` filter, so a CODEOWNERS-only PR is checked too.
  *(since vNEXT)* When the sync directory has an `OWNERS.yml`, `change finish` regenerates the
  CODEOWNERS block first (the same code as `sync owners generate-codeowners`) and commits it with
  the change, so a new configuration a `component` rule matches never fails the PR's CODEOWNERS
  check. The result's `codeowners` (`status` `written` / `unchanged`, `--dry-run`: `would_change`,
  `codeowners_path`, `rules`) says so; a changed file adds `OWNERSHIP_FILES_CHANGED`. An
  `OWNERS.yml` it cannot render refuses the finish with `CHANGE_REFUSED` before any commit. The generated lines of one `component` rule are sorted by path (rule order is
  kept), so every machine renders the same text and `--check` agrees with `change finish`.
- **Direct write:** `--direct --reason TEXT` (or `--reason-file PATH`) on a PR-mode command writes to
  Keboola as before, appends one JSON line (`time`, `command`, `reason`, `user`,
  `outcome`: `ok` or the error code) to `.keboola/direct-writes.log` AFTER the
  API call, and adds a `DIRECT_WRITE` warning. Only on an
  explicit user request (an incident); the log is committed with the next change.
- (since vNEXT) PR mode refuses unsupported production CLI writes in config, flow and transformation (PR_MODE_PROJECT).
- **Other non-staged writes** run inside a PR-mode tree of
  its project (also `http post/patch/delete`) still writes to Keboola and adds a
  top-level `NOT_VIA_PR` warning naming the command and object. Not for a
  `--dry-run`, `job run` or `flow run`, and *(since vNEXT)* not for `config new` without
  `--push` (it writes local files only). Tell the user the write skipped review.
- **A guard rail, not a lock** (ADR 0002): inside the tree, PR mode depends on the
  working directory of a CLI command. Outside it, the project marker (below) refuses
  the PR-mode commands; `--direct`, an older kbagent and any other client still
  reach production.
- A dev-branch target (`--branch ID`, `branch use`) writes to that branch as before,
  with a `NOT_VIA_PR` warning. `--direct` is destructive-class (blocked by
  `--deny-destructive`). Write results mask plaintext `#` values (`***`) and list them
  in `plaintext_written`. `transformation show` reads the local files, so its block
  ids match what `transformation edit` applies.
- `kbagent serve` never writes the tree's files, whatever directory the server runs
  in. Its routes follow the project marker (below): HTTP 409 `PR_MODE_PROJECT` for
  a PR-mode route, a `NOT_VIA_PR` header warning for other writes.
- A change commits only the sync tree. Uncommitted files elsewhere in the repo
  make `create`, `finish` and `delete` refuse with `CHANGE_REFUSED`.
- Plaintext secrets sit in the working tree until `change finish` encrypts them;
  never `git commit` the sync tree by hand in PR mode.

### Errors

| Code | Exit | Meaning |
|---|---|---|
| `USAGE_ERROR` | 2 | PR-mode write with no open change, or `--direct` without `--reason` |
| `CHANGE_REFUSED` | 1 | Detached HEAD, already in a change, dirty files outside the tree, no open change, nothing to finish, no `origin` remote |
| `GIT_COMMAND_FAILED` | 1 | A `git` / `gh` command failed (`details.command`, `details.stderr`); re-run `change finish` after fixing it |
| `CONFIG_ERROR` | 5 | The directory is not in a PR-mode tree |
| `PR_MODE_PROJECT` | 1 (HTTP 409) | PR-mode write to production of a marked project outside its tree, or over `kbagent serve` |

Warning codes (`warnings[]`, exit 0):

| Code | Where | Meaning |
|---|---|---|
| `NOT_VIA_PR` | any write in / of a PR-mode tree | the write reached Keboola without review |
| `DIRECT_WRITE` | `--direct` | the direct write and where it was logged |
| `GH_PR_NOT_OPENED` | `change finish` | the branch is pushed, no PR opened; the compare URL |
| `DEV_BRANCH_NOT_LINKED` | `change create --with-dev-branch` | no Keboola dev branch linked |
| `OWNERSHIP_FILES_CHANGED` *(since vNEXT)* | `change finish`, `sync plan` | the change edits `OWNERS.yml` or the CODEOWNERS file GitHub honours (`files`): it changes who must review. The PR body and the `sync plan` markdown start with "Changes who must review: OWNERS.yml / CODEOWNERS" |
| `PR_INFO_FALLBACK` *(since vNEXT)* | `sync receipt prs` | a PR's title came from the GitHub API or the merge commit; a merge commit never gives the author |
| `RECEIPT_RECORD_UNREAD` *(since vNEXT)* | `sync receipt prs` | Keboola's record of the last apply was not read; the PR range starts at the newest receipt file |

### Project marker

*(since vNEXT)* (#1065 W17)

The `prMode: true` switch lives in the tree; a colleague on another machine, a script
in another folder or a `kbagent serve` never sees it. So `sync init --pr-mode` also
marks the PROJECT: Storage branch metadata `KBC.kbagent.prMode` on the default
branch, JSON `{"repo", "sync_dir", "enabled_at", "enabled_by"}`: `repo` is the `origin`
remote normalized to `host/owner/repo` (lower case; no user, password, port, query, fragment or
`.git`, so the HTTPS and SSH remotes of one repository give one value; a local path gives `""`),
`sync_dir` the sync directory in the repository, `enabled_at` the UTC time, `enabled_by` always
`kbagent` (nothing personal is stored).

**The value is untrusted** (any write token can set the key). kbagent accepts it only in exactly
that shape: a JSON object with those four string keys, `repo` matching `host/owner/repo`,
`sync_dir` a relative path without `..`, `enabled_at` `YYYY-MM-DDTHH:MM:SSZ`, at most 2000
characters. Anything else is an INVALID marker: the project still counts as PR mode, but no
field of it is kept, shown or compared (messages say "a marker whose value is not valid";
`pr-mode-status` shows `valid: false`).

```bash
kbagent sync init --project ALIAS --adopt-existing --pr-mode      # writes it (write-class)
kbagent sync pr-mode-status --project ALIAS                       # shows it, and whether this tree is the marked one
kbagent sync init --project ALIAS --adopt-existing --no-pr-mode   # turns PR mode off, removes it (destructive-class)
```

What every kbagent write path does with it, outside the marked tree (another folder,
a sync tree without `prMode: true`, another machine) and on every `kbagent serve`
request:

| Write | Marked project | REST |
|---|---|---|
| PR-mode command (`flow schedule`, `flow update`, `config update`, `config row-*`, `transformation edit`) to production | Refused: `PR_MODE_PROJECT`, exit 1, `details.marker` | HTTP 409 |
| The same with `--direct --reason` | Writes; `DIRECT_WRITE` (no log file outside the tree; the version comes back as a Drift PR) | no direct write form |
| The same to a dev branch, or `--dry-run` | Writes / previews; a dev branch adds `NOT_VIA_PR` | writes |
| Unsupported CLI config, flow or transformation write | Refused on a marked project | Existing REST behavior |
| Other write or destructive command | Writes; `NOT_VIA_PR` with `project`, `repo`, `sync_dir` | `Kbagent-Warnings` header |
| Reads | Never read the marker | same |

Which project a write is checked for: the CLI checks `--project` (filled from the active
project when omitted, as every single-project command does) and `config clone
--target-project`; a command without a single project (none today among the writes) is not
checked. A REST route is checked for its `{project}` path parameter, every `project` query
parameter, the top-level `project` / `target_project` of its JSON body or the `project` form
field (`POST /storage/files/upload`, `POST /components/{id}/actions/{action}`, `POST
/configs/.../clone`), else the active project (`KBAGENT_PROJECT`, `project use`, the only
project). A project ID in a body is matched to its alias. A `dry_run` true in the query string or
the top-level body skips the check (a preview writes nothing).

- **Read once per process.** One GET of the branch metadata, no retry, a 5 s read
  timeout, one read in flight per project (concurrent `kbagent serve` requests wait for
  it); the answer is kept for the process (`kbagent serve`: 5 minutes, so turning it off is
  seen without a restart). A FAILED read is kept only 30 seconds.
- **A failed read never blocks.** The write goes through (fail open); a PR-mode write
  adds `PR_MODE_MARKER_UNKNOWN` (CLI `warnings[]`, REST `Kbagent-Warnings` header). `sync pr-mode-status` reports the failure as an
  error.
- `sync init --pr-mode` keeps an existing marker of the same repository and directory
  (`marker.status: unchanged`), replaces one of another tree with the
  `PR_MODE_MARKER_REPLACED` warning, and reports a failed write as the
  `PR_MODE_MARKER_NOT_WRITTEN` warning (exit 0; the local tree is set up, re-run it).

**Coverage** (guard rails, not security, D1): the marker reaches kbagent only. The
Keboola UI, the Storage API, an older kbagent and any other client ignore it, and any
token that may write branch metadata can delete it. Changes made that way are
detected after the fact by `sync drift`. Drift is scheduled hourly. GitHub can delay it by hours.
Run `kbagent-drift.yml` manually for an immediate check.

## Drift

*(since vNEXT)*

Drift is a configuration changed in Keboola that the base branch tree (`gitBranching.defaultBranch`,
default `main`) does not hold. Three commands handle it:

```bash
# What changed in Keboola outside git, grouped into cascades (read-only)
kbagent sync drift --project prod --directory ./kbc

# Open or update the Drift PRs (CI on a clean checkout of main)
kbagent sync drift --project prod --directory ./kbc --open-pr --dry-run
kbagent sync drift --project prod --directory ./kbc --open-pr

# A reviewer rejects Drift PR #42: write main's version back over production
kbagent sync reconcile --project prod --directory ./kbc --pr 42 --dry-run
kbagent sync reconcile --project prod --directory ./kbc --pr 42 --yes

# Two Drift PRs about one incident: fold #43 into #42
kbagent sync drift-merge --directory ./kbc --pr 42 --pr 43
```

How changes become PRs:

- `sync drift` diffs production against the tree. A config whose remote changed
  (`remote_modified`, rows count on their config), a config deleted in Keboola
  (`remote_deleted`) and a config created in Keboola (`remote_added`) are drift. A config that
  changed on BOTH sides (`conflict`) never goes into a PR. *(since vNEXT)* it is a `conflicts[]`
  item (`code` `DRIFT_CONFLICT`, `error_code` `SYNC_CONFLICT`) that names the config and the two
  ways out with its real ids, and the run exits 1 (the scheduled drift workflow stays red while it
  lasts); "No drift" is never printed next to one. Before, it was a warning that advised `sync
  push` and the run exited 0.
- Each drifted config's version history gives the changes: version, author
  (`creatorToken.description`), time and change description. With no open Drift PR, drift uses
  the manifest's `observed_version` when available and otherwise the directory's last commit
  time. This catches edits even when someone restores the previous content. Apply receipts
  identify Git writes. Without receipts, drift uses the legacy `PR #N ` description.
  The deletions workflow uses `deletions started by ` (formerly `deletions approved by `).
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
- `sync reconcile` and `sync drift-merge` are CI steps *(since vNEXT: hidden from `kbagent sync
  --help`, still runnable)*.
- **Reject** it explicitly *(since vNEXT, W16)*: add the label `kbagent-reject` FIRST, then close it
  without a merge (`gh pr edit N --add-label kbagent-reject && gh pr close N`). Only the `closed`
  event runs the reject workflow *(since vNEXT)*: one rejection, one run. A label added to an
  already closed Drift PR does nothing; reopen it (`gh pr reopen N`) and close it again. A plain
  close (duplicate, superseded, abandoned) changes nothing in Keboola.
  `kbagent-drift-reject.yml` first posts a preview comment (first line
  `<!-- kbagent-reject-preview -->`: each config, its version now, the version the PR was built
  from, the action) from `sync reconcile --pr N --dry-run` with the read-only token, then waits
  for the production environment's approval and runs `sync reconcile --pr N --yes`, which
  writes the base branch version, read from a fresh `origin/<base>` (never the working tree), back
  over production. When `git fetch` is impossible (the preview checkout keeps no credentials, so a
  private repository refuses it), the `--dry-run` preview reads the `origin/<base>` that the job's
  checkout of the base branch just wrote and adds a `BASE_NOT_FETCHED` warning naming the commit
  *(since vNEXT)*; with no such ref it stays `CONFIG_ERROR`. A real reconcile (`--yes`) never
  does that: a failed fetch there is always `CONFIG_ERROR` (the apply job's checkout keeps its
  token, so it can fetch). A failed preview (a refused config) stops it: nothing
  is written; the job log of step *Preview the rejection* names the status, the error code and
  message, the warnings and each refused config (control characters removed, at most 300
  characters, so a config key from the editable PR body cannot start a `::` workflow command), and
  the PR comment names the exit code and error code only *(since vNEXT)*. Fix the cause and re-run the
  workflow. `sync reconcile --pr` takes only a Drift PR closed without a merge
  AND labelled `kbagent-reject` (else `INVALID_ARGUMENT`), of this repository, on the base branch,
  with a block of this project and sync directory. `sync drift --open-pr` creates the label. kbagent's
  own closes (rebuild, replacement, `closed_empty`, `drift-merge`) never add it. A config is overwritten only while production still has the version the PR was built
  from (else an `errors[]` `SYNC_CONFLICT` item, exit 1) and only when the PR changes its files.
  The write is `sync push --force` limited to those configs (secret encryption, `If-Match`); rows
  added in Keboola are deleted. A config created or deleted in Keboola, or one with a row deleted
  in Keboola, is refused (re-creating a row would give it a new id that flows do not know): use
  `config delete` / `config restore` or restore the row first. `reconcile` asks for confirmation
  unless `--yes` or `--json`. Name one config with `--component-id` and `--config-id`, or all of a
  PR with `--pr N`. Its writes carry the change description
  `Drift rejected: PR #N (kbagent sync reconcile)` (or `kbagent sync reconcile` for one config).
  *(since vNEXT)* Reconcile advances the manifest version only when the rejected PR and confirmed
  writes account for every intervening version, including row writes. Manual reconcile covers
  only the version shown in the plan and its own writes. A config deleted in Keboola gets its author and time from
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

## Apply receipts and recovery

*(since vNEXT)* Every production `sync push` with `--change-description` in a PR-mode tree
(the apply workflows) writes an apply receipt, `.keboola/receipts/<UTC time>-<sha>.json`, and the
same record in Keboola (branch metadata `KBC.kbagent.applyReceipt` on the default branch):

| Key | What it holds |
|---|---|
| `source_sha` | the commit the apply pushed |
| `included_prs` | the PRs merged since the last receipt with status `ok` (`--included-pr`) |
| `change_description` | the text every version of the apply carries |
| `status` | `started` (written before the first write; stays when the run was killed), `ok`, `partial` (something to apply was not applied: the push has `errors[]`, a held-back conflict included *(since vNEXT)*; the PR is named again by the next apply), `failed` (the push raised or was interrupted) |
| `configs[]` | per config or row: `change_type`, `version_before`, resulting `version`, `schedule` (`new` / `existing` / `unknown`), `error` |
| `versions` | `component/config` -> `[low, high]`: the versions this apply wrote (`low` exclusive); `sync drift` treats exactly these as git's |
| `created[]` | configs and rows the apply created; `outcome: "unknown"` when the answer was lost but the id was recorded before the POST (#926: the next push reads that id and adopts the object) |
| `unknown_outcome`, `unknown_creates[]` | a create whose answer was lost with no id recorded beforehand (a data app), or a push that raised part-way: recovery by name is required |
| `directory` | the sync directory in the repository; each directory has its own record |
| `state_persisted` | whether the commit-back carried this state into git |
| `schedules_pending` | *(since vNEXT)* schedules written but not activated yet (the activation failed or the run was cancelled); the next push with `--activate-schedules` activates them. Written before the first update, so a killed run leaves them too; a rejection (`sync reconcile`) whose activation failed adds its schedules |

The workflow commits the receipt back with the state, shows it in the job summary and uploads it
as the `kbagent-receipt` artifact. *(since vNEXT)* An apply with nothing to push (push status
`no_changes`, no errors) leaves no receipt file, so the workflow makes no state commit for it;
the record in Keboola is still closed as `ok` (with `no_op: true`), and the push result's
`receipt.file_written` is `false`. The record is written first; the `started` file is removed
only when the manifest was read and the record was closed, else it stays. `sync receipt prs`
starts the next apply's PR range at the record's `source_sha` when that commit is newer than
the newest `ok` receipt file, so a no-op apply's PRs are not named again and a first no-op
apply still leaves a start (a record that cannot be read: `RECEIPT_RECORD_UNREAD` warning, the
files decide). Receipt file names end in 6 random hex characters, so two applies started in the
same second at one commit never share a file; the apply workflow also runs in one
non-cancelling concurrency group per project.

**Recovery.** Before its first write, every production push in a PR-mode tree reads the record.
When the last apply did not finish (`started`) or created configs or rows the tree does not track
(its commit-back never reached git), the push refuses with `APPLY_RECOVERY_REQUIRED` (exit 1,
`details.missing`, nothing written) -- it never creates a config twice. Fix it on the base branch:

```bash
git checkout main && git pull
kbagent change create "Recover the apply of <sha>"
kbagent sync recover --project ALIAS --dry-run   # what it would record
kbagent sync recover --project ALIAS             # pending_creates in .keboola/manifest.json
kbagent change finish --project P --summary "Record the last deployment so the next one avoids duplicate orders."
```

`sync recover` writes a `pending_creates` record per created config or row; the next push reads
each id, finds the object and tracks it instead of creating it. *(since vNEXT)* `sync diff`,
`sync plan` and `push --dry-run` say what push will do with such a folder (its change carries
`pending_create_id`), from the remote listing the diff already read:
the id is in Keboola at version 1 -> `adopt: true`, plan `action: "adopt"` (`= ADOPT`,
`summary.adopt`), the config leaves `remote_only`; at another version (edited in Keboola since)
-> `pending_create_conflict` (the message): plan and `push --dry-run` list it as a refused create
(`SYNC_CONFLICT`, the fix: `sync pull`, move the changes, delete the folder), exactly what the
push returns, and the config stays in `remote_only` so `sync drift` still sees the edit; not in Keboola -> a
create under that id. The push counts an adopted config in `adopted`, not `created` (its
`pushed_details[]` entry carries the real `config_id` and `adopted_pending: true`, its receipt
item the id, the version and `adopted: true`). After a killed run or an unknown
outcome the creates are not all listed: recover matches the change's new folders (and new rows) by
name among the objects created since the run started, minus a 10-minute clock margin (Keboola's
`created` has second precision and comes from the server's clock). This is a heuristic and says so.
Two matches, or a candidate without a creation time, are an error (nothing written for that
folder; delete the extra one in Keboola or set the id by hand). A data app is never adopted (the
Data Science API chooses its id, so a push would create a second app): recover stops with
`manual` and names the fix (`sync pull`, move the changes into the app's folder). A created config
or row that no longer exists in Keboola (deleted since, e.g. by an accepted Drift PR) needs no
recovery. The record is per sync directory (branch metadata `KBC.kbagent.applyReceipt` for a
directory at the repository root, `KBC.kbagent.applyReceipt.<hash>` otherwise), carries the
project ID, and is cut to fit Storage's 65,535-character metadata value. A tree of another
project is refused before any record is read or written. A config that also got new rows has a version above 1, so
the next push stops with `SYNC_CONFLICT` for it instead of creating anything: then `sync pull`.
Applying the `kbagent-state` patch by hand fixes it as well. Every `sync pull` named here runs on
the base branch: on a change branch it is refused.

- `sync drift` ignores exactly the versions a receipt or the record says an apply wrote, so a failed
  or partial apply never becomes a reverting Drift PR. Once a tree has receipts, a change
  description no longer decides it: a UI edit described as `PR #1 ...` is still drift. A tree
  without receipts keeps the old rule (a `PR #N ` description is git's).
- A dev-branch push, a `--dry-run`, a `sync reconcile` push (it creates nothing; the reject
  workflow runs it) and a tree without `prMode` neither check nor write receipts.
- Agents: never re-run an apply by hand to get past `APPLY_RECOVERY_REQUIRED`.

## End-to-end quickstart

*(since vNEXT)* Verified 2026-12-03 on a sandbox project. Every command below is a kbagent
command: run it as `kbagent <command>` (the bare form keeps this page in step with the
commands of the whole PR-mode feature). `ALIAS` is the registered project alias, `DIR` the
sync directory in the git repository (the folder with `.keboola/`, e.g. `<repo>/keboola`),
`OWNER/REPO` the GitHub repository.

**Run every command from the sync directory** (`cd DIR`) **or pass `--directory DIR`.** The
PR-mode rule, the change commands and the sync commands find the tree from the current
folder; started elsewhere, they work on another folder or none.

### 1. Set up (once per repository)

*(since vNEXT)* Shortcut: `sync init --project ALIAS --directory DIR --pr-mode --ci` runs steps 1
and 2 (init, pull, `sync ci-init`) and then `sync doctor`, which lists what step 3 still needs,
each with the command that fixes it. Own runners: add `--runs-on LABEL` (see "Runners" below). A failed step stops the run and names the steps done.

1. `sync init --project ALIAS --directory DIR --pr-mode` -- the manifest gets `"prMode": true`, the
   PR-mode switch, and the project gets the PR-mode marker (`sync pr-mode-status --project
   ALIAS` shows it). Then `sync pull --project ALIAS --directory DIR` and commit the tree to the
   base branch (`gitBranching.defaultBranch`, default `main`).
2. `sync ci-init --directory DIR` -- writes the workflows (see "CI" below); commit them.
3. In the GitHub repository set: secret `KBC_TOKEN` (the production write token, as an
   ENVIRONMENT secret of `keboola-production`, see "CI" below) and `KBC_TOKEN_READONLY`
   (read-only Storage token), variable `KBC_STORAGE_API_URL` (the stack URL), the GitHub
   Environment `keboola-production` with **required reviewers**, and either the setting
   "Allow GitHub Actions to create and approve pull requests" or `KBAGENT_DRIFT_TOKEN`.
   Every repository writer can read `KBC_TOKEN_READONLY` and use it to read production data.

**Separate identities (since vNEXT).** Put `KBC_TOKEN` and optional `KBAGENT_PUSH_TOKEN`
(state commits with branch bypass) only in the protected deployment Environment.
Run `gh secret set KBC_TOKEN --env keboola-production -R OWNER/REPO` and, if needed,
`gh secret set KBAGENT_PUSH_TOKEN --env keboola-production -R OWNER/REPO`.
Remove repository and organization copies and rotate exposed credentials. Regenerate
workflows with `sync ci-init --force`. Drift pushes its own branches with `github.token`.
For automatic checks on PR creation use a separate repository secret `KBAGENT_DRIFT_TOKEN`
limited to Pull requests: write on this repository, without branch bypass. Use a dedicated
bot whose approvals do not count toward required reviews. Never use a reviewer's personal
token. Branch updates still use `github.token`, so [synchronize may need manual approval](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
Choose **Approve workflows to run** for the latest head before merging.

Success: `sync status --directory DIR` prints "No local changes detected.", and
`sync doctor --directory DIR` *(since vNEXT)* has no `FAIL` line.

### 2. Change something (the loop)

Work on the base branch checkout, up to date (`git checkout main && git pull`).

| Step | Command | Success looks like |
|------|---------|--------------------|
| Start | `change create "TITLE"` | `Started change 'TITLE' on branch ...` |
| Edit | the usual PR-mode command, e.g. `flow schedule --project ALIAS --flow-id ID --cron "0 6 * * *"` | `production unchanged; N file(s) changed in change 'TITLE'` -- it wrote the files, not Keboola |
| Review | `change detail` | the changed files under the sync tree |
| Check | `sync validate --project ALIAS --changed` | "Success: N config(s) validated", possibly followed by ", N warning(s)" or ", N check(s) not run (see skipped_checks)"; warnings and skipped checks do not fail it |
| Preview | `sync plan --project ALIAS` | the creates/updates the merge will apply, each with its risk |
| Submit | `change finish` | `committed and pushed on BRANCH` and `Opened: <PR URL>` |
| Follow | `change detail` | the PR state, its checks, Drift PRs on the same configs, the next step |

Then: `kbagent-check.yml` posts the plan on the PR; a reviewer merges; `kbagent-apply.yml` (after
the environment approval) pushes to Keboola and commits back new IDs with `[skip ci]`. Verify
in Keboola (e.g. `flow triggers --project ALIAS --flow-id ID`; a read runs anywhere). Finally
return to the base branch: `git checkout main && git pull`.

A write on the base branch inside the tree is refused and names `change create`. That is the
rule working, not an error to work around.

Since vNEXT, deletion receipts keep the former path, including the row folder for
a deleted row. `sync report` separates the PR author (`origin.pr_author`) from
the workflow starter (`workflow_actor`). The latter is not evidence of environment
approval. A PR is confirmed only when GitHub matches its merge to the removal.
Otherwise read `origin.reason` and leave attribution unconfirmed. A deleted
configuration’s Keboola history is unavailable. Deleting a row preserves the
parent configuration’s history.

### 3. Drift (changes made outside git)

`kbagent-drift.yml` opens a Drift PR (label `kbagent-drift`) when it detects changes.
It is scheduled hourly. GitHub can delay it by hours. For an immediate check, run it manually with
`gh workflow run kbagent-drift.yml -R OWNER/REPO`.

Since vNEXT, `sync report` shows the last successful run of `kbagent-drift.yml`
(`drift.last_success_at`, from GitHub Actions). It warns after 24 hours or if no
success is recorded. Missing `gh` or Actions access makes the time unknown.
Existing digest workflows need `actions: read` to include this check.

- **Accept** = merge the Drift PR (git takes the Keboola state).
- **Reject** = add the label `kbagent-reject` first, then close it without merging (only the
  close starts the workflow; labelling a closed PR does nothing -- reopen and close it again):
  `kbagent-drift-reject.yml` posts a preview comment, waits for the environment approval, runs
  `sync reconcile` and Keboola gets the git version back (version history: "Drift rejected: PR
  #N"). A close without the label changes nothing.

### 4. Rules from the live run

- **Inside the tree `--project` may be left out** *(since vNEXT)*: the tree's project is the
  default of every command. Passing it is still fine. A `--project` (or `KBAGENT_PROJECT`) naming
  ANOTHER project: a write, destructive or admin command is `PROJECT_MISMATCH` (exit 5) -- run it
  outside the tree; a read runs and adds a `PROJECT_OUTSIDE_TREE` warning.
- **`sync status` is local only**: it never contacts Keboola; use `sync plan` / `sync diff` for
  the remote.
- **A "UI-like" WRITE (one meant to change Keboola directly, like a colleague in the UI)
  is no longer a kbagent command** *(since vNEXT)*: the project marker refuses the PR-mode
  commands outside the tree too (`PR_MODE_PROJECT`). Unsupported configuration CLI writes stop too. Other writes warn
  `NOT_VIA_PR`. Make such a change in the Keboola UI; it comes back as a Drift PR. Reads
  (`flow detail`, `flow triggers`, ...) are not PR-mode commands and run anywhere. The only direct
  kbagent write is the direct write form `--direct --reason TEXT` (logged inside the tree), which
  comes back as a Drift PR.
- **Merge the open Drift PRs (then `git checkout main && git pull`) before changing the same
  objects.** A change started from a tree that lacks a config the Drift PR adds can create a
  second copy instead of updating the existing one.
- **After `change finish`, return to the base branch** (`git checkout main && git pull`); it
  leaves you on the change branch unless you pass `--return-to-base` *(since vNEXT)*.
- **Deletions run only through `kbagent-apply-deletions.yml`** (by hand, approved in the
  environment). The apply on merge never deletes; it lists the held-back deletions in its job
  summary.

## Readiness: `kbagent sync doctor`

*(since vNEXT)* Read-only. Run it after the setup, after `sync ci-init` (or `sync ci-init
--verify`), and whenever a workflow fails for a reason that is not the change itself.

```bash
kbagent sync doctor --directory DIR [--project ALIAS] [--environment keboola-production]
```

| Check | `fail` / `warn` when | Fix it prints |
|---|---|---|
| `pr_mode` | the manifest has no `prMode: true` | `sync init --adopt-existing --pr-mode` |
| `git_repository` | no git repository, or `origin` is not on GitHub | add a GitHub `origin` remote |
| `github` | (`skip`) `gh` missing or cannot read the repository | `gh auth login` |
| `secrets` | Missing deployment Environment `KBC_TOKEN`, any repository or organization copy, or missing read-only credential | `gh secret set KBC_TOKEN --env keboola-production -R OWNER/REPO`; remove exposed copies |
| `push_token` | Repository or organization `KBAGENT_PUSH_TOKEN` fails; missing optional token or unreadable scope warns | Keep only in deployment Environment |
| `variable` | `KBC_STORAGE_API_URL` missing or another stack than the manifest | `gh variable set ...` |
| `environment` | the Environment is missing or has no required reviewers | `gh api -X PUT .../environments/NAME` + reviewers |
| `actions_pull_requests` | "Allow GitHub Actions to create and approve pull requests" off and no `KBAGENT_DRIFT_TOKEN` | `gh api -X PUT .../actions/permissions/workflow ...` |
| `branch_protection` | `warn`: base branch unprotected, or protection / rulesets unreadable, or the push token unknown; `fail`: classic protection or a ruleset (pull request, status checks, signatures, merge queue, deployments, code scanning, workflows) stops `github-actions[bot]` pushing the state commit and no push token is set -- a ruleset bypass actor also fixes it (the API does not show bypass actors) | protect the branch / set the push token |
| `workflows` | a file missing, or the workflows belong to another sync directory (`fail`); not equal to what `sync ci-init` writes for its pinned version and runner, or no single runner in all of them (`warn`) | `sync ci-init ... --force` |
| `kbagent_version` | (`warn`) pinned below the first release with PR mode (vNEXT; the doctor uses 1.5.0 until the release PR confirms it, and a pre-release of it counts) or older than the running kbagent | `sync ci-init --kbagent-version X --force` |
| `project` | the token's project is not the manifest's project | register the right project |
| `preview` | `KBC_TOKEN_PREVIEW` is a repository or organization secret (`fail`, also when preview is off); with `KBAGENT_PREVIEW=1`: the `kbagent-preview` Environment is missing, has no required reviewers, or lacks the secret (`fail`) | keep the token only in that Environment |
| `last_apply` | the record of the last apply says `started`, an unknown outcome, or creates the tree does not track (`fail`: the next apply refuses with `APPLY_RECOVERY_REQUIRED`); `partial` / `failed` (`warn`) | `sync recover --project ALIAS --directory DIR` |
| `project_marker` | (`warn`) no `KBC.kbagent.prMode` marker, or it names another repository or directory | `sync init --adopt-existing --pr-mode` |

It reads secret names only, never values. Anything it cannot read (no admin access, an old `gh`,
an unreadable organization listing) makes the answer unknown: `warn`, never `fail`. Without `gh`
or a registered project those checks are `skip`. Exit 1 when any check is `fail`; `--json` gives
`checks[]` (`check`, `status`, `message`, `fix`), `summary` (`total`, `passed`, `warnings`,
`failed`, `skipped`), `skipped_checks` and `ok` -- `ok` is true only when nothing failed AND the
GitHub checks ran (with `gh` missing every GitHub check is `skip` and `ok` is false).

## CI: `kbagent sync ci-init`

*(since vNEXT)*

`sync ci-init` writes the GitHub Actions workflows into the git repository that
holds the sync directory. It writes only local files (no API call, no token);
commit them in a pull request like any other change.

```bash
# Preview: which files, which version, which branch.
kbagent sync ci-init --project prod --directory ./my-project --dry-run

# Write them (pins the running kbagent version unless --kbagent-version is given).
kbagent sync ci-init --project prod --directory ./my-project [--kbagent-version 1.5.0] \
  [--environment keboola-production] [--plan-comment | --no-plan-comment] [--runs-on LABEL ...]
```

What it writes (into `<git root>/.github/workflows/`):

| File | Trigger | What it does |
|------|---------|--------------|
| `kbagent-check.yml` | every `pull_request` update | `sync validate --changed` (without `--strict`: a schema violation is a warning; a plaintext secret, a broken flow, a schedule rule or an invalid file fails the check), then `sync plan --format markdown`. Both steps get the READ-ONLY token `KBC_TOKEN_READONLY`; no other step and no job-level setting has a token. The plan becomes ONE PR comment whose first line is `<!-- kbagent-sync-plan -->`, updated on every push to the PR (via `gh api`, no third-party action), or with `--no-plan-comment` the job summary. A plan over 60 kB is cut on a UTF-8 character boundary and the full plan is uploaded as the `kbagent-plan` artifact, linked from the cut. A PR from a fork gets no token: `sync validate --changed --offline` only, no plan, no comment. |
| `kbagent-apply.yml` | `push` to the base branch (`gitBranching.defaultBranch` from the manifest, default `main`) touching the sync directory | Runs in the GitHub Environment `--environment` (default `keboola-production`), one at a time per project (`concurrency: kbagent-apply-<project id>`, never cancelled in progress). Finds the merged PR of the commit and runs `sync push --activate-schedules --change-description "PR #N <sha> by <login>: <title>"` (it activates only schedules this push created or updated, and those whose activation failed before *(since vNEXT)*). It fails when a merged change was not applied, also for a conflict with Keboola *(since vNEXT)*. It NEVER passes `--force`: the deletions push holds back are listed in the job summary. |
| `kbagent-drift.yml` | Scheduled hourly. GitHub can delay it by hours. Run manually for an immediate check (`workflow_dispatch`) | One run at a time per project (`concurrency: kbagent-drift-<project id>`). Checks out the base branch and runs `sync drift --open-pr` with the READ-ONLY token: changes made outside git (Keboola UI) become Drift PRs (label `kbagent-drift`, branches `kbagent-drift/...`). |
| `kbagent-drift-reject.yml` | `pull_request_target` `closed` | Only for an explicit rejection: a Drift PR closed WITHOUT merging that already carries both `kbagent-drift` and `kbagent-reject` when it is closed (head branch `kbagent-drift/...`, not from a fork). Until vNEXT `labeled` also triggered it, so "label, then close" started two runs and the second failed with `SYNC_CONFLICT`; now a label added after the close does nothing (reopen and close again). Job `preview` (read-only token, no environment, job permissions `contents: read` + `pull-requests: write`, checkout without persisted credentials) posts `sync reconcile --pr N --dry-run` as a PR comment; job `apply` (needs `preview`, in the production environment) runs `sync reconcile --pr N --yes` with the write token: Keboola goes back to what git holds. The PR number reaches the scripts through `env:`. No workflow-level concurrency: GitHub admits a run into a concurrency group before job `if:` filters, so a group shared with the apply would let any PR event replace a waiting apply run. The `apply` job has a job-level group per Drift PR (`kbagent-reject-<project id>-<PR>`); it may run beside an apply, and a config both write is refused by `If-Match` / the version guard, never overwritten. |
| `kbagent-digest.yml` | `schedule` (Monday 06:00 UTC) + `workflow_dispatch` | One run at a time per project. Full history checkout (`fetch-depth: 0`), `sync report --days 7 --format markdown` with the READ-ONLY token, then `sync digest-publish` updates the pinned issue "kbagent weekly digest" (see "Weekly digest and PR labels"). Posts a one-line summary and the issue link to Slack when the secret `SLACK_WEBHOOK_URL` is set. A report that could not read part of Keboola is still published, then the job fails. |
| `kbagent-apply-deletions.yml` | `workflow_dispatch` (run by hand) | Same environment and concurrency group. Runs `sync push --force --activate-schedules --change-description "deletions started by <actor> in run <url>"` on the base branch tip, so each deletion run waits for the environment's required reviewers. |
| `kbagent-preview.yml` | `pull_request` opened / synchronize / reopened in the same repository | Set `KBAGENT_PREVIEW=1`. A configured `KBAGENT_OUTPUT_CHECK` runs without a label. Otherwise use the `kbagent-preview` label. `sync preview --pr N --repo $GITHUB_REPOSITORY --format markdown` in the GitHub Environment `kbagent-preview` with the WRITE token `KBC_TOKEN_PREVIEW`, a secret of that environment ONLY (no repository-level fallback); the environment MUST have required reviewers. Then ONE PR comment whose first line is `<!-- kbagent-preview -->`. See "Pull-request preview" below. |
| `kbagent-preview-cleanup.yml` | Manual preview on `labeled`, cleanup on `pull_request` `closed` of a same-repository PR with the label or an output contract + `workflow_dispatch` (input `pr`) | Same environment and token as the preview. `sync preview-delete --pr N --repo $GITHUB_REPOSITORY --yes`: deletes the dev branch `kbagent-pr-<N>` kbagent stamped. Shares one concurrency group per PR with the preview and never cancels, so it waits for a running preview. |

The two apply workflows and the drift reject then ALWAYS -- also after a failed or cancelled push -- commit
back what the push rewrote (new IDs, ciphertext, manifest): only the files that
changed under the sync directory during the push, plus its `.keboola/`, never
the rest of the repository. The commit carries `[skip ci]`.

### What each token must be allowed to do

*(since vNEXT)* Read from the platform sources (keboola/connection, keboola/platform-libraries), not
tried with a live token of each kind.

| Workflow | Secret | What it calls | Least privilege |
|---|---|---|---|
| check, drift, digest, reject preview | `KBC_TOKEN_READONLY` | reads every configuration, branch metadata, versions, jobs, schedules | the token of a project member with the **read-only** role |
| preview (automatic and label), cleanup | `KBC_TOKEN_PREVIEW` in the preview Environment only | writes dev configurations, runs jobs and removes the branch | separate limited credential with `canManageBuckets` and `canManageDevBranches`. Check job rights on protected projects. |
| apply, deletions: the apply record | `KBC_TOKEN` | writes Storage branch metadata on the default branch before the first change | limited token: `canManageDevBranches`; admin token: any project role but read-only |
| apply, deletions, reject: configurations and rows | `KBC_TOKEN` | creates, updates, deletes configurations of every component | limited token: `canManageBuckets` (Keboola has no narrower permission that reaches every component); admin token: role admin, share or guest |
| apply, deletions, reject: **schedules** | `KBC_TOKEN` | Scheduler service: activates, deregisters | **an admin token with the project role admin or share**; a limited token is always refused (`Role "none" is insufficient`) |

(since vNEXT) Run `kbagent sync doctor --workflow apply -p ALIAS -d DIR` with the
credential intended for that job. Substitute `check`, `drift`, `digest`, `preview`,
`apply-deletions` or `drift-reject` as appropriate. The ordinary doctor sees only
GitHub secret names. Regenerate workflows with `sync ci-init --force` to run the check
where each secret is available. The cleanup job has no checkout and shares the preview
Environment. A fork gets offline checks only. Verification checks the stack, project
and declared grants, never writes test data or prints the credential. Runtime policies
and target-specific permissions can still deny the operation.
If a network or Storage error prevents rights verification, apply stops before any write. Rerun the workflow.

Provision the read-only member first. A limited credential with `canCreateJobs`
can read component configurations but can also start jobs. Avoid that grant on PRs.
For the two writers use distinct credentials, created in a trusted provisioning session.
Keep the apply secret in the protected deployment Environment. No workflow needs
`canManageTokens`. Reject uses the read credential to preview and the writer for
configuration changes. It does not write an apply record.

- No full admin token is needed for pull requests that change no schedule. Mint the limited one with a
  master token: `kbagent token create --project ALIAS --description 'kbagent apply' --can-manage-buckets
  --can-manage-dev-branches`. A token's permissions cannot be added later; mint a new one.
- **Never give a CI token a component list (`--component-access`).** The Storage API then lists only
  those components, so kbagent would see every other configuration as deleted in Keboola: the drift run
  would open a PR that deletes their files.
- Pull requests that change schedules need an admin token (best of a dedicated user with the role
  share or admin). With a limited token the configuration is written, the activation fails
  (`errors[]` `schedule_activation`, `ACCESS_DENIED`) and every later apply tries it again: replace
  `KBC_TOKEN`, then run the apply workflow again.
- For a protected Keboola default branch (SOX), check `canManageProtectedDefaultBranch` for
  limited production writers and `canCreateJobs` for dev preview. The standard minting
  command does not grant these. A production manager needs branch metadata access for
  the apply record. Only a production manager can change schedules. Confirm provisioning
  and effective rights on the target stack. These policies are separate from GitHub rules.
- Unverified: whether a read-only member can be given a Storage token on every stack.

Set up in the GitHub repository before the first run (the command prints these; `--verify`
*(since vNEXT)* runs `sync doctor` right after writing and exits 1 when a check fails):

- secret `KBC_TOKEN`: the production WRITE token (a Storage API token of the project), used only by
  the apply, deletions and reject jobs. Store it as an **environment secret of the production
  environment** (Settings > Environments > `keboola-production` > Environment secrets), not as a
  repository secret: then only a job that the environment admits (its reviewers approved, from an
  allowed branch) can read it, and a workflow added in a pull request cannot;
- secret `KBC_TOKEN_READONLY`: a READ-ONLY Storage token of the same project, used by the PR check and the drift run;
- variable `KBC_STORAGE_API_URL`: the stack URL (the manifest's `apiHost`);
- environment `keboola-production` (or your `--environment`): add **required reviewers** so every
  apply, deletion run and rejection waits for an approval, and a **deployment branch policy** that
  allows only the base branch (`main`), so no other branch's run can use the environment or its
  secret;
- branch protection: the apply jobs push their state commit to the base branch. If needed,
  set the optional deployment Environment secret `KBAGENT_PUSH_TOKEN` to a GitHub App
  or fine-grained token that may push (the checkout then uses it). On a Drift PR opened with `github.token`, GitHub creates the
  `kbagent-check.yml` run with the conclusion `action_required`: it waits (pending /
  blocked on the PR) until someone approves it in the Actions tab. Approve it by hand, or
  set `KBAGENT_DRIFT_TOKEN` for automatic checks at PR creation only. A Drift PR merged or closed before anyone
  approved the run leaves it as `failure` with **no jobs** and the annotation "This workflow
  run required approval but was not approved before it expired". That is the unapproved run,
  not a broken workflow file (GitHub's "likely failed because of a workflow file issue" note
  is misleading there); nothing ran, so nothing was checked.
- Drift PRs: GitHub refuses a pull request opened with `github.token` unless **Settings >
  Actions > General > Workflow permissions > "Allow GitHub Actions to create and approve pull
  requests"** is on, and it is OFF by default. Turn it on, or set `KBAGENT_DRIFT_TOKEN` (with it the
  initial check runs without manual approval). Without either, the drift run pushes the
  `kbagent-drift/...` branch and then fails; its last step prints an error naming the setting
  and the secret.

The workflows run kbagent headless (`KBAGENT_PROJECT_FROM_ENV=1`, `--project __env__`); a token is
never written to a file or echoed.

Rules and pitfalls:

- **All repository readers can see the plan.** With `--no-plan-comment` it moves to the PR description and CI job summary. A plan never carries a
  `#` value: it names key paths only, and its Markdown is masked against the tree's plaintext
  values before it leaves the machine.
- **Deletions need their own approved run.** The apply on merge never deletes, because one apply
  run can cover several merges (GitHub keeps only the newest waiting run of a concurrency group),
  so no single pull request can authorize a deletion. Read the job summary, then run
  the `kbagent-apply-deletions.yml` workflow.
- **Existing files are kept.** A workflow file that exists with other content is refused
  (`ALREADY_EXISTS`, exit 1, `details.files`, nothing written) unless `--force`. A re-run with
  the same options reports `unchanged` (a CRLF checkout of the same content too). `--dry-run`
  marks a differing file `conflict`.
- **A re-run keeps your choices** *(since vNEXT)*, also with `--force`: the runner (`--runs-on`),
  the GitHub Environment (`--environment`) and where the plan goes (`--plan-comment` /
  `--no-plan-comment`) stay as the existing workflows have them unless the option is given, and
  the output says which were kept (`runs_on_source`, `environment_source`, `plan_comment_source`:
  `option` / `workflows` / `default`). A silent reset of the Environment would name one without
  reviewers, so the next apply would run unapproved. When the files disagree or do not say (an
  apply job without an `environment`, a missing or broken file), the command refuses
  (`INVALID_ARGUMENT`, exit 2, `details.options`) until each named option is given. The fix
  commands of `sync doctor` repeat these choices.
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
  applies all of them, and *(since vNEXT)* its change description names all of them
  (`PRs #41, #42 <sha> by alice, bob: ...`, from `sync receipt prs`). *(since vNEXT)* The author
  comes only from GitHub's API: `gh pr view` (up to 3 tries; a 404, a rate limit or a signed-out
  `gh` is not retried, and once `gh` is unavailable it is not called again), then `gh api
  repos/{owner}/{repo}/commits/<sha>/pulls`. The merge commit gives the title only (a merge
  commit's body, a squash subject); its `from <owner>/` part and its git author are never taken
  as the author, so without the API the description says `by unknown`. Each fallback adds a
  `PR_INFO_FALLBACK` warning and `prs[].source` names it (`gh_pr_view`, `github_api`, `commit`,
  `none`). Titles and logins are cleaned (control and bidi characters removed, whitespace
  collapsed) and capped (title 200, login 100 characters) in the description, the receipt and
  `prs[]`.
- **A commit-back that cannot be pushed** (branch protection, a conflicting commit) fails the job
  with a message that names the fix and uploads the state as the `kbagent-state` artifact (a
  `git format-patch` file): apply it to the base branch by hand before the next merge.
  *(since vNEXT)* Until the state reaches git, the next apply refuses with
  `APPLY_RECOVERY_REQUIRED` instead of creating the configurations again (see "Apply receipts and
  recovery").
- **One sync directory per repository**: the file names and secret names are fixed. *(since vNEXT)*
  When the workflows in the repository belong to another sync directory (their `SYNC_DIR`, and
  that directory still has a `.keboola/manifest.json`), `sync ci-init` refuses with
  `ALREADY_EXISTS` (exit 1, `details.directories`), also with `--force` and `--dry-run`:
  overwriting them would silently stop applying and watching that project. `sync doctor` run in
  such a second directory reports `workflows` as `fail`. Use a separate repository. A renamed sync
  directory takes its workflows over with `--force`.
- **Rejecting a Drift PR changes Keboola.** Closing it without merging WITH the label
  `kbagent-reject` runs `sync reconcile` with the production token (after a preview comment and
  the environment's approval); merge it to keep the change made in Keboola. A close without the
  label changes nothing.

### Runners: `--runs-on`

*(since vNEXT)* Every job of every generated workflow runs on `ubuntu-latest`, a GitHub-hosted
runner. An organization that does not allow hosted runners passes its own label:

```bash
kbagent sync ci-init --project prod --directory ./my-project --runs-on self-hosted --runs-on linux
```

Repeat `--runs-on` for several labels; a job then needs a runner that has all of them. A label has
letters, digits, `.`, `_` and `-`; an expression (`${{ vars.RUNNER }}`) or a runner group is not
supported. `sync init --pr-mode --ci --runs-on LABEL` takes it too. A later `sync ci-init` without
the option keeps the runner of the existing workflows, also with `--force`, and says so
(`runs_on`, `runs_on_source`: `option` / `workflows` / `default`). When the existing files use
different runners (one was edited by hand) or a runner it cannot write, it refuses
(`INVALID_ARGUMENT`, exit 2) until `--runs-on` names one for all.

What a self-hosted runner needs, from what the workflows call:

- Linux (the scripts use GNU `sort -z`, `comm -z` and `find`; macOS and Windows runners do not
  work) and the Actions runner 2.327.1 or newer (the actions run on Node 24);
- `bash`, `git`, `gh`, `jq`, `curl` and `python3` on the `PATH`. `uv` is installed by the
  workflow, which installs kbagent (and a Python, if needed) into the home directory of the runner's
  user: that user must have no other kbagent install, and two runners must not share one user;
- network out to GitHub (`github.com`, `api.github.com`, `raw.githubusercontent.com`, release assets
  on `*.githubusercontent.com`, Actions artifacts on `*.actions.githubusercontent.com` and
  `*.blob.core.windows.net`), PyPI (`pypi.org`, `files.pythonhosted.org`) and the services of the
  Keboola stack (`connection.`, `encryption.`, `ai.`, `scheduler.`, `queue.` and the others of its
  domain); `hooks.slack.com` when the digest posts to Slack.

**Security: a pull request runs code on the runner.** The check workflow runs on every pull
request, and a pull request can change the workflow file, so anyone with push access can run any
command on that machine, before any review. Therefore:

- never use a self-hosted runner for a **public** repository: there anyone on the internet can open
  a pull request;
- make the runner **ephemeral** (a fresh machine or container per job). On a machine that stays,
  a pull request can leave a process behind that reads the production `KBC_TOKEN` of the next apply
  job, and the Environment's required reviewers do not stop that;
  `sync ci-init` and `sync init --ci` add a `RUNNER_SHARED_WITH_PRODUCTION` warning whenever
  the runner is not `ubuntu-latest`;
- keep the machine away from other systems and credentials (cloud roles, SSH keys, an internal
  network).

## Pull-request preview (`sync preview`)

(since vNEXT) Preview compares production and dev-branch row counts. `new` means production returned 404 and `unknown` means unreadable.
Without branched storage the outputs cannot be compared. Values are off by default. In a private GitHub repository
`KBAGENT_PREVIEW_VALUES=1` passes `--values` and exposes small table contents to every repository reader.
Both tables must fit 20 rows and 8 columns. Matching uses the primary key or a unique first column.
Without a unique key the comment lists removals and additions. A successful run alone does not verify the result.

*(since vNEXT, #1065 W24)* See what a pull request does before the merge: its changed
transformations run in a Keboola dev branch and the PR gets a comment with each job's status,
duration, output row counts and a link to the job.

**Preview runs the pull request's code with a write token. Configure required
reviewers before enabling it.** A pull request can edit the workflow file itself, and the only guard GitHub
enforces before it hands a secret to a job is an Environment with required reviewers. So:

- the token is `KBC_TOKEN_PREVIEW`, a secret of the GitHub Environment `kbagent-preview` ONLY,
  never a repository secret (the workflows have no fallback to `KBC_TOKEN`);
- the environment `kbagent-preview` MUST have required reviewers: every preview and every cleanup
  waits for one;
- set `KBAGENT_PREVIEW=1` to enable preview and cleanup for same-repository PRs.
  A configured `KBAGENT_OUTPUT_CHECK` requests preview on open,
  reopen and push without a label. Label events do not repeat it. Otherwise add
  `kbagent-preview` to request preview and keep it for later updates and cleanup.

Use `sync doctor` to check environment reviewers and secret placement. A label
does not enforce approval. See [automatic verification](#targeted-output-verification)
before enabling production jobs.

```bash
# Locally, in a checkout of the PR (writes Keboola: a dev branch, configs in it, jobs).
kbagent sync preview --pr 42 --project prod --directory ./my-project --dry-run
kbagent sync preview --pr 42 --project prod --directory ./my-project [--values] [--run-flows] [--timeout 1800]

# After the PR is closed (CI does it in kbagent-preview-cleanup.yml).
kbagent sync preview-delete --pr 42 --project prod --directory ./my-project --yes
```

`--repo OWNER/NAME` names the repository (CI passes `$GITHUB_REPOSITORY`); without it kbagent
reads the `origin` remote of `--directory` (a GitHub remote becomes `owner/name`). No remote and
no `--repo` = `INVALID_ARGUMENT`.

What `sync preview --pr N` does:

1. Finds the changed configs: files that differ from the manifest baseline (offline, the same
   set as `sync validate --changed`). What runs is decided from the COMPONENT ID only, never from
   the folder (a writer placed under `transformation/` is still a writer): transformations
   (`*-transformation`, `*-transformation-vN`) run; flows only with `--run-flows`; extractors
   (`ex-`), writers (`wr-`) and everything else never. At most 20 jobs per preview; the rest are
   listed under `skipped` with a `PREVIEW_JOBS_CAPPED` warning. Nothing to run = no branch and no
   push.
2. Deletes the dev branch `kbagent-pr-<N>` that an earlier preview of THIS repository and PR
   made, then creates it again. kbagent stamps the branch description with
   `kbagent-preview {"pr": N, "repo": "<repo>"}` and only ever deletes a branch carrying that exact
   stamp; a `kbagent-pr-<N>` without it (made by hand, or another repository's preview of the same
   PR number) is refused with `PREVIEW_BRANCH_FOREIGN` and never touched. A branch is never
   reused: configs an earlier preview created there have IDs only that run knew.
3. Pushes a COPY of the tree into the branch (`sync push --branch`, never `--force`, so nothing
   is deleted). Your working tree and its manifest are not changed. `#` values are encrypted
   before the first write, as in every push; a tree from git already holds `KBC::` ciphertext
   of this project, which the dev branch can read.
4. Runs each changed config under the ID push recorded for the DEV BRANCH. A config the push did
   not write there (a conflict with a change made in Keboola, a remote change, a push error) is
   an error item with status `not_pushed`, never run: running it would run the version the
   branch inherited from production and look green. Jobs run one after the other.
5. Reads the row count of each table a job wrote (from the job result, else the config's output
   mapping), in production and the dev branch, right after that job and before the next one.

Rules and pitfalls:

- **It costs.** It writes Keboola and spends job time on every push to a labelled PR. Remove the
  label to stop previewing a PR.
- **A flow with a data app task never runs** *(since vNEXT)*, also with `--run-flows`: an enabled
  `keboola.data-app-control` (or `keboola.data-apps`) task, in the flow or in a flow it runs,
  puts it under `skipped`. Such a task names its app by app ID, and a push into a dev branch
  remaps configuration IDs only, so the task keeps the PRODUCTION app ID there: running the flow
  would act on the production app. A sub-flow that the tree does not hold, or a task list that
  cannot be read, holds the flow too. The flow is still pushed. A manual `sync push --branch ID`
  has the same limitation, in a tree without PR mode too: before you run such a flow in a dev
  branch yourself, check the `appId` of its tasks.
- **Jobs are never killed.** `--timeout` (default 1800 seconds) is the budget for all jobs
  together; the first job always starts (with at least 10 seconds). A job still running at the
  end is reported `timeout` (`QUEUE_JOB_TIMEOUT`) and keeps running; the jobs after it are
  `not_started`. While a job runs in the branch (created, waiting, processing or terminating),
  `sync preview` and `sync preview-delete` refuse with `PREVIEW_BRANCH_BUSY` (exit 1,
  `retryable: true`); the PR comment says so. Wait, or stop the job with
  `kbagent job terminate --project ALIAS --job-id ID`, then run the workflow again by hand
  (cleanup: `workflow_dispatch` with the PR number). kbagent reads every page of active jobs; if
  it cannot read them all it counts the branch as busy.
- **A closed PR waits for its preview.** The preview and the cleanup share one concurrency group
  per PR and never cancel each other, so the branch is not deleted under a running push.
- **The PR comment never quotes a job error** (it can contain source data, and every reader of the
  repository sees the comment): it shows status, duration, the job link and "see the job in
  Keboola". The full message is in `--json` and the terminal only.
- **Branched storage changes the numbers.** With the project feature for branched storage the
  dev branch has its own tables. Without it, dev-branch jobs read production tables and write to
  branch-prefixed buckets. The preview reports the counts as incomparable.
- **Data volumes.** A transformation runs on the data its input mapping reads; on a large table
  the preview costs as much as a production run.
- Exit 1 when a job failed, timed out, was not started or a config was not pushed (one `errors[]`
  item each); `--json` keys: `status` (`previewed`, `no_changes`, `nothing_to_run`, `dry_run`),
  `repo`, `branch` (`name`, `id`, `replaces`), `planned`, `skipped`, `warnings`, `push`
  (`created`, `updated`, `errors`, `warnings`, `skipped`, `skipped_reason`), `jobs` (`config`,
  `status`, `job_id`, `duration_seconds`, `url`, `tables[]` with `table_id`, `production_rows`, `rows_count` and optional `values` or `reason`,
  `error_code` / `message` on failure), `errors`, `notes`, `summary`.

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
name and per folder, the merged PRs with their titles, the Drift PR counts, every direct write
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

## Team view in the web UI

*(since vNEXT)* `kbagent serve --ui` started in the repository of a PR-mode tree shows
**PR mode > Team**: needs attention (PRs waiting for review, failing checks, merged but not
applied, failed or unfinished applies, open Drift PRs, direct writes with no PR opened since,
configurations without an owner), people (by name, no rank, no effort measure), changes (PR ->
receipt -> config versions -> failed jobs as a *possible link*) and a Markdown report. Read-only:
no button writes; it links to GitHub and Keboola. REST: `GET /pr-mode/overview?days=N` and
`GET /pr-mode/report?days=N` (read-class `sync.report`; `refresh=true` skips the five-minute
cache). Gotchas: receipts come from the LOCAL checkout (pull first; a warning names a Keboola apply
record the checkout lacks); an apply that changed nothing commits no receipt and shows as applied
from Keboola's record of the last apply, or as "apply ran, no receipt"; a source or control that
could not be read (no `gh`, no project registered, no admin access to branch protection) is
`unknown`, never OK. People are matched to emails (direct write log, Drift PR titles) through the
merge commits of PRs they merged on GitHub; an unmatched email is shown as the email.

## Ownership: `OWNERS.yml`

*(since vNEXT)* Ownership as code (W25). `OWNERS.yml` sits at the root of the sync directory, next
to `.keboola/`. `sync init --pr-mode` (also with `--adopt-existing`) writes a commented example;
it never overwrites an existing file. *(since vNEXT)* The result's `next_step` (human: `Next:`)
says to commit it; it is part of a change, so the first `change create` carries it.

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


### Evidence

*(since vNEXT, #1065)*

Use `change create TITLE --actor autonomous:agent:owner` for delegated work or
`assisted:agent:owner` for collaboration. Only use a known owner. Missing attribution
is unknown. This label is self-declared. Keep the GitHub author separately.
For an isolated test output pass `--verify-output trusted.json` to `sync preview`
and `job run --wait`. Require `verification.status=passed` before reporting verified data.

Example contract from a trusted source outside the pull request

```json
{"table_id":"out.c-pilot.revenue","columns":["country","total"],"rows":[["CZ","100"],["DE","60"]]}
```

The check compares the current CSV export, including column order and duplicate
counts, ignoring row order. Use string cells, up to 1000 rows and 1 MB. Keep
other writers off this table during verification. A successful job alone
does not assert data correctness. No contract means no check. Preview checks
one reported table from one job. After merge, inspect the apply workflow first.
With automatic verification configured it runs the matching transformation.
Only run a manual check if no job ran and execution is authorized. If an export
fails after job success, use `error.details.job_id` to investigate. The data
remains unverified. Repeating `job run` would create a second job.

In PR mode, pull and commit a fresh clean baseline for older trees before
relying on version-only drift detection. A Drift PR may change only the
manifest after a reverted edit. Review version history before merging.

### Targeted output verification

*(since vNEXT, #1065)*

Regenerate workflows with `sync ci-init` and review the diff. Set
`KBAGENT_PREVIEW=1` and `KBAGENT_OUTPUT_CHECK` to an independently supplied
JSON contract or an array of contracts, one per component and configuration.
Use synthetic rows only. Approval must cover the exact tested head and workflow
changes. A PR can edit its workflow. Require environment reviewers, restrict
production to the deployment branch and protect the workflow files themselves.
The `kbagent-output-check` job requires preview to complete on configured same-repository
updates. It does not certify every configuration in the PR.

```json
{"component_id":"keboola.snowflake-transformation","config_id":"42","table_id":"out.c-pilot.revenue","columns":["country","total"],"rows":[["CZ","100"],["DE","60"],["UNKNOWN","40"]]}
```

Automatic preview selects matching changed transformations. It creates no job
when none match. Manual `--verify-output` with a single object remains strict.
After a successful apply the workflow runs each matching modified transformation
on Main. Enable only safe, repeatable jobs with isolated outputs. A verification
timeout leaves the remote job running. Check its ID before any retry.

The apply status and data assertion are separate. The workflow records job,
version, branch, timestamp and outcome before committing back, even for failed
assertions. A failed assertion leaves the deployment in place. Interrupted or
unavailable checks stay unverified. A report checks recorded versions and change
descriptions against Keboola within the shared 50-read budget. Missing history
requires manual review. PR attribution needs a complete first-parent range from
the previous successful apply (up to 500 commits), one contributing PR and a
matching GitHub merge SHA. Older receipts stay unattributed.

**Known audit limitation (since vNEXT).** If one apply creates a target and a
later apply finishes its link, `sync report` can flag the later workflow state
commit as a direct commit. The audit reconstructs ID substitutions from the
current receipt only. Compare the earlier receipt's `created` IDs with the later
commit's diff before attributing the change. Keep any unrelated edits under review.

Unsupported config, flow and transformation writes in a recognized PR project
require a confirmed dev branch. State resets, restores and metadata have no
production override here. Use an authorized incident process. The CLI guard
does not enforce policy on HTTP calls, native merges, secrets, the REST API,
SDK or UI. Enforce access on the platform.

*(since vNEXT)* In PR mode a held conflict on a dev branch also fails `sync push` with `SYNC_CONFLICT`. Check the exit code and errors even when the write count is zero. Keep the local edit and reapply against a fresh dev baseline.

### Checking an upgraded workflow

(since vNEXT) Regenerate the workflows with `sync ci-init --force` and review the diff before merging.
Changing the installer alone leaves old steps in place. Both PR discovery and **Push to Keboola**
need GitHub access. Check for **Verify applied transformation output** before enabling
`KBAGENT_OUTPUT_CHECK`. An unconfirmed apply stays an exception. When the original candidate,
unique path and GitHub merge SHA agree later, `sync report` adds `confirmed_later` with
`pr` and `pr_sha` (up to 20 lookups in the latest 500 first-parent commits). This does
not change the receipt, identify the original actor or establish independent approval.

### Unmarked credentials

(since vNEXT) Before validation or push, scan the selected sync branch, including rows and separate
code files. Even `--changed`, `--force` and plaintext fallback do not waive this check.
`change finish` checks edited files and the history it is about to publish, including
earlier commits subsequently reverted. Manual Git pushes bypass this pre-publication check.
Keep repository secret scanning enabled. Before publishing, `sync drift --open-pr`
excludes configurations with plaintext findings, including `#` fields. Only a
reviewed unmarked fixture matching the base branch policy by path, key and
exact SHA-256 of the pulled bytes is exempt. Symbolic links must be unchanged,
relative and point to unchanged tracked files inside the sync tree. Follow the paths in `DRIFT_PLAINTEXT_SECRET`, remove the
literal or use an encrypted field or Vault in Keboola, then rerun drift.
If a previous drift was merged despite a failed check, an unrelated production
apply may warn for that unchanged file only after a fresh private pull verifies
the entire configuration against Keboola. A reviewed sibling edit may differ
when production matches the complete pre-merge version and the finding file is unchanged. Differences or missing proof block it.

Outside PR mode these findings only warn in `sync validate` and `sync push`.
In PR mode a suspected password, token, private key or URI with a password blocks
only added or modified files. Editing any part of that file requires cleanup.
Validation warns for unchanged files. Production apply also checks the configuration as a whole.
`sync doctor` and `sync report` list **Existing plaintext credentials** by path.
Actions compares bytes with the PR base or pre-push commit. An ordinary
production apply independently checks unchanged findings against a fresh pull.
Git receipts and manifest hashes alone cannot authorize production writes.
Verification adds a pull only when there are findings to verify. Windows pull
hashes also match LF checkouts. For manual deletion dispatch, ID and link
rewrites can be replayed against the successful Storage checkpoint.
An unrelated merge cannot turn a refused edit into an applied edit. Preview and
drift rejection read Git evidence from their original checkout. Git checkout CRLF is compared against LF as well as exact bytes.
The manual `kbagent-apply-deletions.yml` workflow has no event base. Its guarded
production push with `--force` uses the last successful Storage record for this
project and sync directory. Missing or invalid evidence exempts no findings.
Local validation and push use per-file pull hashes. Scheduled and manual
doctor/report inventories use pull hashes when there is no event base. This
read-only fallback never exempts a write. Restore missing history or
refresh a clean checkout before retrying.

In a PR-mode tree `sync clone` treats the target as a new project. It checks the
prepared files after overrides, before creating any bucket or configuration.
`--dry-run` lists the paths and reports failure too. Encrypt the value or add a
reviewed allowlist entry for a verified public fixture. On retry the already
prepared target directory is reused, so fix that copy or use a fresh directory.
A refused clone or dry run still requires a fresh project on retry.
Clones outside PR mode retain their previous behavior.
Only file and JSON Pointer paths are reported. Remove the literal, use a whole Vault
reference where supported, or move credentials to a supported encrypted field.
If a real credential ever entered Git, rotate it and remove it from unpublished history.
Do not paste suspected values into chat or a PR. These heuristics cannot identify
arbitrary opaque strings under unrelated names or credentials assembled at runtime.

For a verified public fixture only, review a record in
`.keboola/credential-allow.json` in the same commit as the fixture. Protect this
file with required owner review. Use a sync-root-relative file path, the exact
reported key (`/code` for source files), a nonempty reason and the lowercase SHA-256 of the entire
file with CRLF converted to LF. For a cross-platform digest run
`python -c 'import hashlib,pathlib,sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes().replace(b"\r\n",b"\n")).hexdigest())' FILE`.
Exact byte digests still work when Git preserves those bytes. No glob or global exemption.
Any other edit invalidates the approval. Each historical commit needs its own matching
exception. No exception unlocks plaintext `#` values. If `change finish` encrypts
a field in the same file, it stops before staging an invalidated approval.
Review the encrypted file, update the fixture digest and retry. The CLI never
updates its own approval.

```json
[{"file":"main/example/_config.yml","key":"/parameters/password","sha256":"REPLACE_WITH_FILE_DIGEST","reason":"Public example in the vendor manual"}]
```

### Require checks before merging

(since vNEXT) Regenerate and review all workflow files with `sync ci-init --force`.
Run `sync doctor` against the base branch. The `required_checks` check combines classic
protection with active rulesets. Require `kbagent-check` on every PR. With a nonempty
`KBAGENT_OUTPUT_CHECK`, also enable `KBAGENT_PREVIEW=1` and require `kbagent-output-check`.
Commit the regenerated workflows and let CI publish the new names before replacing
the old required contexts. A different workflow can also publish a generic `check`.
In Settings → Rules → Rulesets, target the base branch, enable the rule and
select Require status checks to pass → Add checks. Review administrator bypasses.
The private repository may require GitHub Pro. A red job alone cannot prevent a merge.

With `KBAGENT_OUTPUT_CHECK` set, fork PRs cannot pass `kbagent-output-check`.
Preview skips forks to protect credentials. Review the code and use a trusted
same-repository branch. Never expose the preview token to a fork. If
`KBAGENT_PREVIEW` is missing or different from `1`, every PR fails that check.
Secure the preview Environment before enabling preview. `sync doctor` warns
about the disabled preview.

The separate `branch_protection` check covers writing state after apply. Allow the
dedicated state writer to push without giving contributors a general bypass.
The check workflow also runs outside the sync directory so a required check resolves.
Label events use the preview job in the cleanup workflow and never publish a
second, skipped `kbagent-output-check`. Regenerate the digest too for read access to checks.

### Stopped before production

(since vNEXT) `sync report --days 7` lists open and closed unmerged PRs touching this
tree whose current head has a failed kbagent `check`, `preview` or `output-check`
completed in the window. Inspect `stopped_before_production[].failed_checks` in JSON
or follow the run links in the terminal or Markdown digest. Count each PR once.
A failed preview does not establish a data mismatch. Inspect the failed step.
Earlier heads and merged PRs are excluded. The search covers up to 500 updated
PRs. Missing GitHub access or incomplete coverage produces a warning.
A malformed PR is skipped with its own warning. The other results remain available.
GitHub jobs `kbagent-check`, `kbagent-preview` and `kbagent-output-check` keep
the same report names as older workflows (`check`, `preview`, `output-check`).

### Undecided drift

(since vNEXT) Closing a Drift PR without `kbagent-reject` leaves production alone. If the
difference persists, the next successful `sync drift --open-pr` proposes it
again. An unchanged scan reuses that open PR. A later UI edit updates it.
Run `sync report --project ALIAS` on an up-to-date base checkout. For plain
closures it compares the tree to production even outside the activity window.
`undecided_drift` gives the configuration path (component/id for remote-only
configs), closure time, closed link, current PR when available and next step.
Review the current diff. Merge the replacement to keep Keboola's version or
label it `kbagent-reject` and close it to request restoration from Git.
A missing project, incomplete GitHub history (latest 500 labeled PRs) or
failed diff means coverage is incomplete. Check warnings before declaring zero.

Since vNEXT the reject workflow runs on the trusted default branch and both
jobs check out the configured base. Keep that base as the default branch
for a base-only deployment policy. Never authorize pull request merge refs
for the production environment. Regenerate workflows with `sync ci-init --force`.
The plan JSON passed to the label job includes paths and risk, omitting diff values.
A cross-project `config clone` checks the destination for PR mode. Unsupported
production config, flow and transformation writes remain refused.
