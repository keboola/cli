# Sync Workflow -- GitOps for Keboola Configurations

Sync lets you manage Keboola configurations as local files with full git integration.

PR mode (changes only through reviewed PRs, Drift PRs, direct writes, and the
`sync report` activity report) is in [pr-mode-workflow.md](pr-mode-workflow.md).

PR mode (changes reach Keboola only through a reviewed pull request, applied by CI;
`sync ci-init` writes the GitHub Actions workflows): see `pr-mode-workflow.md`.

## Variable values deployment

`sync push` now deploys **config rows**, not just parent configs. This unlocks the
most common GitOps use case: deploying `keboola.variables` values through git.

```bash
# 1. Pull a project that contains a keboola.variables config + values row.
kbagent sync pull --project prod

# 2. Edit the row YAML directly. For keboola.variables and keboola.shared-code
#    rows, the configuration keys (`values`, `code_content`, etc.) are hoisted
#    to the top level of the YAML so edits are natural.
cat > main/variables/<name>/values/main/_config.yml <<EOF
version: 2
name: main
description: ""
values:
  - {name: year_start, value: "2025", type: string}
  - {name: region, value: "us-west", type: string}
_keboola:
  component_id: keboola.variables
  row_id: <row_id>
EOF

# 3. Push -- the row is written to
#    PUT /v2/storage/components/keboola.variables/configs/{id}/rows/{rowId}
#    with the configuration set to {"values": [...]} verbatim.
kbagent sync push --project prod
```

`#`-prefixed secret keys inside row YAMLs are encrypted via the Encryption API
before push, same as parent configs. Encryption failure aborts the push
(fail-closed); use `--allow-plaintext-on-encrypt-failure` only for debugging.

For the row-level internals (manifest v3, per-row hashes, hoisted payloads,
untracked row detection, secret encryption contract), see
[`sync-rows-workflow.md`](./sync-rows-workflow.md). For the ergonomic
alternative that skips the YAML round-trip entirely, see
[`variables-workflow.md`](./variables-workflow.md).

## All-projects workflow (recommended)

```bash
# Download all configured projects in one command
# Includes: configs, storage metadata (buckets/tables), per-config job history
mkdir keboola && cd keboola
kbagent sync pull --all-projects

# Include data samples (CSV previews from largest tables)
kbagent sync pull --all-projects --with-samples

# Customize what gets pulled
kbagent sync pull --all-projects --job-limit 10        # more job history per config
kbagent sync pull --all-projects --no-storage --no-jobs # configs only (faster)

# Check status across all projects (compact one-liner per project)
kbagent sync diff --all-projects

# Push changes from all projects
kbagent sync push --all-projects --dry-run   # preview
kbagent sync push --all-projects             # apply
```

Each project gets its own subdirectory (named by alias). Projects are processed in parallel.

A project that fails does not stop the others. *(since 0.98.0)* `sync pull --all-projects` and `sync push --all-projects` then exit 1, and push counts a project whose push returned per-config `errors[]` as failed (its line is marked `x`, not `OK`). `sync diff --all-projects` exits 1 too when a project failed (`summary.failed`). A `--dry-run` exits 1 when it reports a failed project, like the real run.

## Reconciling a drifted tree with production (since v0.72.0)

When production was edited directly (by people or other tooling) and the local
tree no longer matches, `--theirs` is the supported reset -- never hand-edit
`.keboola/manifest.json`:

```bash
# Audit drift first (3-way: local vs pull-time snapshot vs remote)
kbagent sync diff --project prod

# Remote wins everywhere: overwrites locally-modified configs/rows, restores
# deleted/missing files, resolves true merge conflicts by taking remote.
kbagent sync pull --project prod --theirs

# Verify: must report "No differences found"
kbagent sync diff --project prod
```

Related semantics (all since v0.72.0):

- Plain `sync pull` re-materializes a tracked config whose local dir was
  deleted (delete-dir-then-pull refetches; delete-dir-then-`push --force`
  deletes the remote config -- the direction of the command picks the winner).
  *(since 0.96.1, #792)* A plain `sync push` deletes nothing: it lists the
  deletion under `skipped_deletions` and says to add `--force`.
- Config-level enabled/disabled state round-trips: `_config.yml` carries
  `is_disabled: true` for disabled configs (absent = enabled), `sync diff`
  shows the drift, push updates the remote state when the key is present.
  *(since 1.0.0)* Deleting the `is_disabled: true` line that pull wrote and
  pushing re-enables the config (or row); a missing key in a file that never
  had the line still leaves the remote state alone.
- A manifest entry that was registered but never materialized (empty
  `pull_hash`, no files -- pre-0.72 name-collision phantom) is excluded from
  push delete-planning and reported as `never_fetched`; pull heals it.
- `sync status` is a LOCAL-only check (says so explicitly) -- use `sync diff`
  for a local-vs-production audit.

In PR mode, drift (changes made in Keboola outside git) is turned into reviewed Drift PRs
by `sync drift --open-pr` and rejected with `sync reconcile` -- see
[pr-mode-workflow](pr-mode-workflow.md) "Drift" *(since vNEXT)*.

## Per-invocation dev-branch override

`sync push`, `sync pull`, and `sync diff` accept `--branch <id>` to target a
dev branch for a single invocation. The override beats every other branch
source: `manifest.branches[0]`, the project's `active_branch_id` (`branch use`),
and the git-branching `branch-mapping.json`.

```bash
# Push the current working tree to dev branch 388072 without `branch use`
# or `sync branch-link` first. Required exactly one --project.
kbagent sync push --project prod --branch 388072

# Same dev branch on pull (`sync diff` accepts it too).
kbagent sync pull --project prod --branch 388072
kbagent sync diff --project prod --branch 388072
```

Use cases:
- Spin up a throwaway dev branch via `kbagent branch create`, push a
  candidate change to it for testing, then `kbagent branch delete` to clean
  up — all without touching the persisted active-branch state.
- Scripted / scheduled flows where the branch id comes from an upstream
  job (e.g. a CI pipeline computes the branch id and passes it via env).

Mutually exclusive with `--all-projects` at the CLI layer (branch id is
per-project; the validator returns exit 2 + `USAGE_ERROR` if combined).
The override is per-invocation only — it does not write into the manifest
or the config store, so a subsequent command without `--branch` falls back
to the normal priority chain.

**Promote the default tree to a target branch.** When the
target branch has no materialized `<branch_name>/` subtree on disk, `sync push
--branch <id>` reads the **default tree** (`main/`) as the source and promotes
it to the target branch, instead of failing with `Config file not found`.
Source (read) and target (API write) are decoupled; API calls still target the
branch id. So the common "I only have `main/` locally, push it to a fresh dev
branch" flow now works with a single command:

```bash
# main/ on disk, no feature-x/ subtree -> main/ is promoted to branch 388072
kbagent sync push --project prod --branch 388072
```

When a per-branch subtree *does* exist (multi-branch-directory users), the
target subtree is used as before — behaviour is unchanged.

A subtree that `sync pull --branch <id>` wrote stays the source after you delete
its last config directory (since 1.0.0): `sync push --branch <id>` lists that config
under `skipped_deletions`, and `--force` deletes it on the branch. Before, push read
`main/` instead, reported the config as `orphaned` (`tracked_on_other_branch`) and
deleted nothing. The emptied folder stays the source, so a later push does not
promote `main/` onto the branch. Deleting the whole `<branch_name>/` folder still
means "promote `main/`".

Promoting is idempotent (since 0.96.1): a config the dev branch lacks is created
there once, and the manifest records that dev copy for the same `main/`
directory. Re-running the same push creates nothing; a later edit in `main/`
updates the dev copy, never production. Older versions created another dev copy
on every push (see gotchas.md).

The dev branch's record of each promoted `main/` folder is its own (since 1.0.0):
the production record is never changed by a `--branch` push, so production
`sync diff` keeps showing an edit you only promoted as a local `modified` change,
and a production `sync pull` neither overwrites it nor deletes a promoted folder.
A promote push never writes a dev id into `main/`: a production config keeps its
production id, a config authored there keeps none (a plain `sync push` later
creates it in production), and the dev-branch record (`promoted_from` in the
manifest) maps the folder to the dev id. A production rename moves that record
with the folder; deleting the folder is a local delete for the dev branch
(`--force` deletes the dev config). Every promote push rewrites the references
of what it sends (flow tasks, schedule targets, variables and shared-code links)
to the dev ids of the configs promote pushes created there; `main/` keeps the
production ids.

## Switching back to production after a `--branch` pull (since v0.89.0)

`sync pull --branch <dev>` does two things: it materializes the
`<branch_name>/` subtree **and** it re-targets every `manifest.configurations`
entry to that dev branch. The `main/` tree stays on disk but is no longer
tracked — it is an orphan of the branch the manifest left behind.

So after `branch reset` (or any production `sync diff` / `sync push`), the
manifest and the tree you are diffing disagree. kbagent detects that and reports
it instead of acting on it:

```bash
kbagent sync pull --project prod --branch 51406   # manifest now tracks 51406
kbagent branch reset --project prod
kbagent sync diff --project prod                  # target: production
# Warning: 17 config(s) belong to a different branch than the one being synced.
#   They are excluded from the diff and from push planning -- run
#   'kbagent sync pull' to re-target the manifest to this branch, or remove
#   the stale directory
```

- Configs whose id **does** exist on the target branch are still diffed, from
  the file in the target's own tree (`main/`) — so an ordinary production diff
  after a dev pull reports `unchanged`, not a create. Such a file has no
  baseline for the target, so a file that differs is a `conflict`, and push
  does not send it *(since 0.99.0, #792)*; see "Files with a config id and no
  manifest entry" below.
- Configs that exist **only** on the dev branch are excluded entirely. Promote
  them with a merge of the dev branch (`kbagent merge-request`, or the Keboola
  UI), never by pushing them to production.
- `--json` carries the full list under `orphaned` (`component_id`, `config_id`,
  `path`, `branch_id`, `branch_path`, `exists_on_target`, `reason`, `hint`) plus
  a `summary.orphaned` counter; human mode previews the first 10.
- The fix: `kbagent sync pull --project prod` re-targets the manifest back to
  production. Then diff/push behave normally and the warning disappears. That pull
  reads no dev-branch baselines (since 1.0.0): it writes each config into the `main/`
  folder whose `_config.yml` carries its id, and keeps (`skipped`) a folder that
  differs from production, which then diffs as a `conflict`.

Before this landed, that production diff classified the whole orphaned `main/`
tree as `added` with an empty `config_id`, and `sync push` would have created a
duplicate of every production config (issue #649).

## Fresh-CREATE writeback

If you (or a tool like FIIA) seed `.keboola/manifest.json` with placeholder
entries before the first `sync push`, the writeback updates each placeholder
**in place** rather than appending a new entry. Pre-v0.47.0 this produced
manifests of length 2N after one push (placeholders + new entries both
retained); from v0.47.0 the manifest stays at length N and the placeholder
entry's id is updated to the API-assigned ULID. Re-pushes against the
now-real id are naturally idempotent.

If a placeholder entry's `metadata` dict contains `KBC.configuration.*`
keys, they are propagated to the metadata API immediately after the create
call. The folder key `KBC.configuration.folderName` is the exception: since
1.0.0 it is sent on the create call as the configuration's `folder` field and
never written to the metadata API. This was the previous "set the folder via
`config set-folder` after push" workaround for fresh-create flows; from
v0.47.0 a single push handles it.

**Variable links are resolved on fresh CREATE.** When the
placeholder tree includes a `keboola.variables` config + default-values row and
a transformation that cross-references them, one `sync push` now produces a
*runnable* transformation:

- the row's top-level `values: [...]` reach the API body even when the scaffold
  row file has no `_keboola` block (KFR-04);
- a row whose parent `keboola.variables` config is created in the same push is
  POSTed against the assigned ULID, not the placeholder (KFR-05, previously
  `PARENT_CONFIG_NOT_TRACKED`);
- the transformation's `configuration.variables_id` / `variables_values_id` are
  rebound from placeholders to the assigned ULIDs via a post-create
  `update_config` PUT (KFR-03, previously `job run` failed with `Variable
  configuration "<placeholder>" not found`).

This removes the need for a post-push `config variables-set` step. If a
placeholder can't be matched and the binding is ambiguous (zero or >1
`keboola.variables` configs created this push), the link is left untouched and a
`variable_link` entry appears in the push `errors` array — never a silently
broken link. A clean re-push reports `no_changes`.

`sync push --no-name-drift-warnings` suppresses the
cosmetic `name_drift_warnings` array on the result envelope. The
detection still runs; only the report is dropped. Useful for downstream
tools that already audit drift their own way (e.g. FIIA's
`var-07-fi-daily-date-refresh` pattern legitimately differs from the
canonical kbagent naming and the warnings are noise).

## Adopting an existing kbc Go CLI checkout

If you already have a `.keboola/manifest.json` produced by the official
`kbc` Go CLI (keboola-as-code), `kbagent` can adopt it in place instead of
overwriting:

```bash
cd /path/to/existing-kbc-checkout

# Adopt the manifest as-is; validates project_id against the alias token
kbagent sync init --project prod --adopt-existing
```

Behavior:

- **Idempotent.** The existing `manifest.json` is re-used, not rewritten.
  Re-running `--adopt-existing` is a no-op.
- **Validated.** `project_id` from the manifest is checked against the
  token's project via `verify_token`. A mismatch exits 5 (`CONFIG_ERROR`)
  with a clear message -- no silent adoption of someone else's checkout.
- **Fall-through.** If no manifest exists, `--adopt-existing` falls
  through to the normal init path.
- **Without the flag**, `sync init` still refuses to overwrite an
  existing manifest (prior behavior unchanged).

Use this when migrating a team from the Go CLI to kbagent without
re-pulling all configs.

## Single-project workflow

```bash
# Pull auto-inits if no manifest exists
kbagent --json sync pull --project prod

# Edit locally -- configs are in _config.yml, description in _description.md,
# SQL in transform.sql, Python in code.py
# Use any IDE, get git diffs, code review, etc.

# Review changes
kbagent --json sync status                         # what changed locally
kbagent --json sync diff --project prod            # 3-way diff vs remote

# Push
kbagent --json sync push --project prod --dry-run  # preview
kbagent --json sync push --project prod            # apply
```

## Pushing from CI: change description and schedules

*(since vNEXT)*

Two `sync push` options for a pipeline that applies a merged pull request
(PR mode, #1065):

```bash
# Every config/row version this push writes carries the PR in its changeDescription,
# so the version history (and `job detail` of the jobs that ran it) traces back to it.
kbagent --json sync push --project prod \
  --change-description "PR #42 abc1234 by jane: Move revenue to 06:00"
# Long text: --change-description-file PR_BODY.txt (- reads stdin)

# Register the tree's schedules with the Scheduler service after the push.
kbagent --json sync push --project prod --activate-schedules
kbagent --json sync push --project prod --activate-schedules --dry-run   # what it would do
```

- **`--change-description TEXT`** (or `--change-description-file PATH`): the
  Storage changeDescription of every config and row create and update of this
  push, including the link fixes push makes afterwards. Without it push keeps
  its fixed texts ("Updated via kbagent sync push", ...) and creates send none.
  One exception: a new data app's first version is made by the Data Science
  API, which takes no change description; that version stays unlabeled (the
  next one, with the full configuration, carries the text) and the result has a
  `warnings[]` entry `change_description_first_version`.
  More than 65,535 bytes (the Storage column) is cut, keeping the start. Blank
  text, an empty file, both options together, or `@file` inline is
  `INVALID_ARGUMENT` (exit 2).
- **`--activate-schedules`**: a `keboola.scheduler` configuration written by
  push does not fire until the Scheduler service is told about it. After the
  writes, push activates the scheduler configs **this push created or updated**,
  and those whose activation failed in an earlier push. Any other schedule of the
  tree is left alone, also one that is not registered *(since vNEXT; BREAKING: the
  1.5.0 betas re-applied every tracked schedule on every push)*. The service
  applies the config's own `schedule.state`: `enabled` fires, `disabled` stays
  registered but paused (the same pause as in the UI). A schedule that is
  written but not activated (the activation failed, the run was cancelled) keeps the
  manifest mark `schedule_activation_pending`; the next push with the option, also
  one with nothing to write, activates it and removes the mark. A push WITHOUT the
  option leaves no mark: a later push does not activate what it wrote.
  The same holds for a tree made by `sync clone` and for schedules tracked before: to
  register one, change its config (its description is enough) and push with the option.
  Every push with the option, dry run too, warns once (`SCHEDULE_NOT_REGISTERED`, exit
  code unchanged) about the tracked schedules it left alone that do not run as their
  files say: an enabled one that is not registered, or one registered with another cron,
  timezone or state. With
  `--force`, a scheduler config push deletes is
  deregistered **before** its delete; if that fails the config is not deleted.
  A schedule whose target is a config created in the same push gets the new id
  first; when that link could not be written (`schedule_target_link` error) the
  schedule is not activated (it would run a config that does not exist), and
  the next push links and activates it. Every failure is an `errors[]` item
  (`change_type` `schedule_activation` or `deleted`), so the push exits 1. The
  result lists `schedules_activated` (`{config_id, name, state, registration}`) and
  `schedules_deregistered` (`{config_id, name, reason: deleted}`); `--dry-run`
  lists the same from the local files and only reads `GET /schedules`.
- **Production only.** The Scheduler service reads only the default branch, so
  `--activate-schedules` on a dev branch (`--branch`, `branch use`, a linked git
  branch) is `INVALID_ARGUMENT`, exit 2, before anything is written. A numeric
  branch id is checked against the branch Storage marks `isDefault` (one call),
  not the manifest -- a `sync clone --branch` tree lists its dev branch first.
- **Ignored components**: when `keboola.scheduler` is in the manifest's
  `ignoredComponents`, its schedules are out of scope like in diff and are
  never activated or deregistered.
- **New vs already registered.** Push reads `GET /schedules` once and marks
  every activation `registration: new` (not registered before: an enabled one
  starts to run), `existing` or `unknown` (the list could not be read, or came
  back as a full 1,000-item page that may be cut; a `warnings[]` entry
  `SCHEDULE_LIST_UNAVAILABLE` says so). `schedules_summary` counts `new`,
  `already_registered` (updated), `unknown` and
  `deregistered`, and the headline reads `Schedules: N new, M already registered
  (updated), K deregistered`.
- **Always explicit.** `prMode: true` in `.keboola/manifest.json` does not turn
  it on (spec S8); the CI apply step passes `--activate-schedules`. `sync clone`
  never activates schedules. A permission policy that denies `flow.schedule`
  also blocks `--activate-schedules` (exit 6).
- A failed activation is not repeated by the HTTP layer (spec R3: a POST is not
  retried); the next push activates it again.
- The token must be an admin token with the project role admin or share
  (production manager in a project with a protected default branch). The Scheduler
  service refuses every limited token with a 403 per schedule, reported in `errors[]`.

## File format

Every config directory contains:

| File | Purpose |
|------|---------|
| `_config.yml` | YAML config (name, parameters, storage) |
| `_description.md` | Description as readable Markdown (always separate) |
| `_jobs.jsonl` | Recent jobs for this config (JSONL: id, status, timing, errors) |

Depending on component type, additional files are extracted:

| Component type | Extra files |
|---------------|-------------|
| Snowflake transformation | `transform.sql` (SQL with `/* ===== BLOCK: ... ===== */` markers) |
| Python transformation | `transform.py` + `pyproject.toml` (dependencies) |
| Custom Python app | `code.py` + `pyproject.toml` |
| Flow/orchestrator | phases, tasks, schedules inline in `_config.yml` |

*(since 1.0.0)* These companion files are one set per config. Creating one (for example
`_description.md` for a config without a description) or deleting one is a local change
that `sync diff` lists and `sync push` sends. When the remote clears a value, `sync pull`
removes its file -- unless you edited it, then the config is `skipped` and diff shows the
conflict. Only the files of the config's component count; any other of these names in
the folder is ignored and reported as an `UNOWNED_COMPANION` warning. A companion file
always wins over the same value inline; `pyproject.toml` counts only when it states
`[project].dependencies` (`dependencies = []` is an empty list; a file without a usable
list never decides them -- the inline or the remote packages are kept). An empty description is written inline as `description: ''`.

A new config folder with a `rows/` subfolder is created with all its rows by one
`sync push` (`--dry-run` lists the rows as `added`) *(since 1.0.0)*. On 0.x the first
push creates only the config: run `sync push` again, then check that `sync diff` is clean. If a create fails or the push stops
half-way, run `sync push` again: it creates only what is still missing.

Storage metadata is also pulled (read-only, not tracked in manifest):

| Path | Purpose |
|------|---------|
| `storage/buckets.json` | All buckets with metadata |
| `storage/tables/{bucket}/{table}.json` | Per-table schema, columns, row count, size |
| `storage/samples/{bucket}/{table}/sample.csv` | Data samples (opt-in: `--with-samples`) |

## Branch use workflow (simple dev branches)

Use `branch use` to work with dev branches without git-branching setup.
Each branch gets its own directory on disk.

```bash
# Pull production first
kbagent sync pull --project prod --force

# Create a dev branch (auto-activates)
kbagent --json branch create --project prod --name "fix-etl"
# -> Branch 'fix-etl' activated

# Pull the dev branch -- configs go into a separate directory
kbagent sync pull --project prod --force
# -> Pulled 42 configurations into fix-etl/

# Edit configs in fix-etl/, push changes
kbagent sync push --project prod

# When done, merge (project feature branches-merge-requests; else merge in the Keboola UI)
kbagent --json merge-request create --project prod --title "Fix ETL"
kbagent --json merge-request merge --project prod --merge-request-id 42
kbagent sync pull --project prod --force      # refresh main/
```

### How it works

- `sync pull` detects the active branch and auto-registers it in `manifest.json`
- Each dev branch gets a sanitized directory name (e.g. branch "My Feature" -> `my-feature/`)
- The manifest tracks which branch each config belongs to
- Switching branches (`branch use` / `branch reset`) changes where pull writes and push reads
- `sync diff` and `sync push` also respect the active branch
- Each pull re-targets `manifest.configurations` to the branch it pulled, so
  after switching back you must `sync pull` again before diff/push is meaningful
  — see "Switching back to production after a `--branch` pull" above

### Directory structure

```
project-root/
  .keboola/manifest.json   # branches: [{id: 123, path: "main"}, {id: 456, path: "fix-etl"}]
  main/                     # production configs
    extractor/...
    transformation/...
  fix-etl/                  # dev branch configs (separate directory)
    extractor/...
    transformation/...
```

## Git-branching workflow (recommended for teams)

Maps git branches to Keboola dev branches for safe parallel development.

```bash
# Initialize with git-branching
git init
kbagent --json sync init --project prod --git-branching
kbagent --json sync pull --project prod
git add -A && git commit -m "initial sync"

# Create feature branch
git checkout -b feature/new-etl
kbagent --json sync branch-link --project prod
# -> Creates Keboola dev branch "feature/new-etl"
# -> All sync commands now auto-target this dev branch

# Work on the feature branch
# Edit _config.yml, transform.sql, etc.
kbagent --json sync diff --project prod     # compares vs dev branch
kbagent --json sync push --project prod     # pushes to dev branch ONLY

# Production is NEVER touched from feature branches
# Unlinked branches are BLOCKED from sync operations
```

### Branch mapping

Stored in `.keboola/branch-mapping.json`:

```json
{
  "mappings": {
    "main": {"id": null, "name": "Main"},
    "feature/new-etl": {"id": "123456", "name": "feature/new-etl"}
  }
}
```

- `id: null` = production (default branch)
- `id: "123456"` = Keboola dev branch
- Sync commands auto-resolve the target branch from the current git branch

### Merge back to production

1. Merge the dev branch: `kbagent merge-request` (see [merge-request-workflow.md](merge-request-workflow.md)), or in the Keboola UI
2. Git merge: `git checkout main && git merge feature/new-etl`
3. Sync merged state: `kbagent --json sync pull --project prod`
4. Cleanup: `kbagent sync branch-unlink` + delete git branch

## 3-way diff

`sync diff` uses a 3-way comparison (local vs pull-time base vs remote):

| Change type | Meaning | Action |
|------------|---------|--------|
| MODIFIED | Local changed, remote unchanged | Safe to push |
| REMOTE MODIFIED | Remote changed, local unchanged | Run pull to fetch |
| CONFLICT | Both sides changed, or a file with a config id and no manifest entry differs from the remote *(since 0.99.0, #792)* | Resolve manually, then push |
| ADDED | New local config | Push creates it |
| DELETED | Local file removed, and the remote still equals the last pull *(since 1.0.0)* | `push --force` deletes from remote; a plain push lists it under `skipped_deletions` *(since 0.96.1)* |
| REMOTE DELETED | Deleted on the remote since the last pull | Run pull; push never re-creates it *(since 0.96.1)* |

Not a change type: `remote_only[]` lists configs created on the remote and
`remote_only_rows[]` *(since 1.0.0)* lists rows created on the remote (in the
UI) under a config the tree tracks. `sync pull` fetches both; push never
creates or deletes them.

### Local deletes are three-way

*(since 1.0.0)*

A config or row whose local folder is gone is `DELETED` only while the remote
still equals the baseline the last pull recorded for this branch. When the
remote changed since (edited, renamed, disabled -- or, for a config, any of its
rows edited, added or deleted in the UI) it is a `CONFLICT`, and when no
trustworthy baseline is recorded it is a `CONFLICT` too. `push --force` enables
deletions; it never overrides a conflict. The conflict's `details` say what to
do: run `kbagent sync pull` (with `--branch <id>` for a dev branch), review the
restored files, then delete them again and `sync push --force`. Before, such a
delete was `DELETED` and `push --force` deleted the remote edit with it.
`sync push` lists each refused delete with that message under
`refused_deletions[]` (also `--dry-run`).

A config delete covers its rows: push sends one DELETE for the config and none
for its rows (they used to fail with 404 and make a successful push exit 1).
The rows are listed on the config change as `covered_rows` (`--dry-run`,
`skipped_deletions`, `pushed_details`), and `--dry-run` counts the config once.
When the config DELETE fails (a 403, a timeout), its rows are not deleted one
by one and its manifest entry stays, so the next `push --force` retries it.

The config DELETE is conditional *(since 1.3.0)*: push sends the config version
it read as `If-Match`, and the Storage API deletes the config only while it is
still at that version. An edit of the config or of one of its rows raises the
version. When someone edits the config in the UI after push read it, the
Storage API refuses the DELETE, and push reports it under `errors[]` with
`SYNC_CONFLICT` and exits 1. The config stays, with the edit. Run
`kbagent sync pull`, review the restored files, delete them again and push.
Before, kbagent sent the DELETE with no precondition and such an edit was
deleted with the config.

Limits: an edit that changes ONLY an encrypted value is invisible to the
comparison (ciphertexts compare equal), so such a delete is still `DELETED`;
and the Storage API has no precondition for a row delete, so a UI edit of a
row made between the read and the DELETE of that single row is not protected.
Review `sync diff` right before a `sync push --force` that deletes single rows.

### A config update is conditional, and an edit during push is kept

*(since 1.4.0)* (#827)

Push sends the version `sync diff` read (`remote_version` of a `modified`
change; on the promote path the target branch's version) as `If-Match` on the
config PUT. When the config or one of its rows was edited in the UI after that
read, the Storage API answers 412. Push reads the config back: if it holds
exactly what push sent (configuration with the ciphertexts as sent, name,
description, enabled state when sent) the update counts as done -- the case of
a PUT the transport repeated after a lost answer. Otherwise push reports
`SYNC_CONFLICT` under `errors[]` (exit 1), leaves the local files and the
manifest entry as they were, and no later step of that push writes the config
or its rows (each skipped row gets its own entry with the configuration's
error code, *since 1.4.0*: `SYNC_CONFLICT` only for a conflict).
A plain `kbagent sync pull` keeps the locally modified config, and a manual
merge keeps the old baseline (the next diff calls it a conflict and push skips
it). The one working path: copy the conflicting config folder(s) aside, run
`kbagent sync pull --project ALIAS --theirs` (it overwrites every local change
in the tree -- keep a copy of any other unpushed edit too), re-apply the edit,
`kbagent sync diff --project ALIAS`, `kbagent sync push --project ALIAS`. A listing without `version` sends
no precondition.

Push reads each config's files once; a file that changes while push reads it
is not sent (`SYNC_LOCAL_FILE_CHANGED`, push again). A file edited while the
update runs is not written back over (`warnings[]` entry
`LOCAL_EDIT_DURING_PUSH`): the manifest records what was sent, so
the newer content stays a local change for the next push (a comment-only edit
has nothing to send). The baseline is
always the hash of the bytes push wrote, never a second read of the folder.

Limits: an editor save in the instant between push's last check and its
write-back is overwritten (no file locking); the link backfill PUTs and
data-app writes send no precondition; row writes send none either, push checks
the configuration's version before them (below).

Rules for an agent:

- Do not edit files of the sync tree while `sync push` runs (also not from a
  parallel tool call or a background job). Push would hold the config
  (`SYNC_LOCAL_FILE_CHANGED`) or keep the edit unpushed
  (`LOCAL_EDIT_DURING_PUSH`); after either, run `kbagent sync diff` and push
  again.
- On `SYNC_CONFLICT` do not re-run push and do not force the local version over
  the UI edit. Show the user what changed in Keboola (`kbagent sync diff`),
  then copy the conflicting folder(s) aside, `sync pull --theirs` (it
  overwrites every local change: keep a copy of other unpushed edits), re-apply,
  `sync diff`, `sync push`. A plain `sync pull` or a manual merge does not
  help: the baseline stays old and the next push skips the conflict.

### One kbagent run at a time per directory

*(since 1.4.0)* (#827)

Every command that reads or writes a sync tree holds its lock
(`.keboola/lock/sync.lock`, an OS lock) for the whole run: `sync init`,
`pull` (with its auto-init and `--dry-run`), `push` (also `--dry-run`),
`diff`, `status`, `branch-link`, `branch-unlink`, `branch-status`, `clone`
(source while copied -- a source you cannot write is read without the lock --,
target for the whole clone), `config new --output-dir`
into a sync tree (taken before `--push` creates the config) and
`config rename --directory` (before the remote rename). A second run in the
same folder stops at once with `SYNC_DIRECTORY_BUSY` (exit 1,
`retryable: true`, `details.directory`, `details.lock_file`) and changes
nothing, locally or in Keboola. `--all-projects` reports it per project.

Rules for an agent:

- On `SYNC_DIRECTORY_BUSY` wait for the other run (another tool call, a
  background job, a teammate's terminal) to finish, then run the command
  again. Do not run two sync commands on one folder in parallel.
- Never delete `.keboola/lock/`: a crashed run frees the lock with its
  process, so the error always means a live run. The folder ignores itself
  in git.
- The lock needs a local disk. On a network drive it may not exclude a run on
  another machine. A lock kbagent cannot create is `CONFIG_ERROR` (exit 5).
  Every sync command needs write access to `.keboola/lock/` -- `status`,
  `diff`, `branch-status` and the source of `sync clone` too, since they take
  the lock there. On a read-only checkout, copy the tree to a writable place
  first.
- `sync clone` refuses a target that is the source, inside it or contains it.

### Row writes check the configuration's version first

*(since 1.4.0)* (#827)

Row creates, updates and deletes take no `If-Match` in the Storage API. Push
therefore reads the parent configuration right before its first row write and
compares its version with the one `sync diff` read (`parent_remote_version` on
row changes), or with the version push's own update of that configuration
answered. A configuration created in the same push is not checked. A
different version, an update confirmed only by reading it back after a 412, a
missing version, a 404 or a failed read blocks all its rows: `errors[]`
entries (`SYNC_CONFLICT`, or the read's own code) with `parent_config_id`,
nothing written for them, their files and manifest entries unchanged. Run
`kbagent sync push --project ALIAS` again: its diff reads the current version,
so the check passes and the row is written; a row that was itself changed in
Keboola then shows as a conflict and is not pushed. Do not run
`sync pull --theirs` for a blocked row (it overwrites every local change).

The check narrows the window, it does not close it: a UI edit between the
check and the configuration's last row write is still overwritten, and that
time is not bounded (many rows, retries). Rows are pushed grouped by
configuration. Only `If-Match` on the row endpoints closes it.

### `sync pull` journals the folders it deletes

*(since 1.4.0)* (#827)

Pull drops a config or row the remote no longer lists from the manifest and
records it under `pendingRemovals` BEFORE it deletes the folder; its final save
clears the record. A pull killed in between no longer leaves an entry for a
missing folder that a later `push --force` deletes on the remote. While a
record exists, diff and push treat the folder (and everything below it) as
absent. The next pull finishes the removal first, and only while the folder is
unchanged; an edited folder is kept and stays recorded (`warnings[]`
`PENDING_REMOVAL_KEPT`; diff and push keep ignoring it, so a remotely deleted
config is never re-created from it -- delete the folder or move it out of the
sync tree), a failed delete is reported (`PENDING_REMOVAL_FAILED`) and retried
by the next pull. A folder inside another planned folder goes with the outer
one.

Pull deletes a folder by first renaming it into `.keboola/removing/` (one step)
and then deleting it there, so an interrupted delete never leaves a partly
deleted folder in the tree; the next pull empties `.keboola/removing/`. A
promote entry of a dev branch (`push --branch DEV` from `main/`) does not keep
the `main/` folder of a production config deleted remotely: the folder and the
promote entry go, the dev-branch config is not touched.

Rules for an agent: never edit or delete `pendingRemovals` in
`.keboola/manifest.json` by hand, and never run an older kbagent on a tree whose
manifest has it (an older push re-creates or adopts the recorded folders). On
`PENDING_REMOVAL_KEPT`, ask the user whether to delete the folder or move it out
of the sync tree; do not push it back as a new config.

### Rows across `sync pull --branch` and promote pushes

*(since 1.0.0)*

- After `sync pull --branch <dev>` re-targets the manifest, the next plain
  `sync pull` judges each row in `main/` by the baseline it had there: a row
  production deleted meanwhile is removed (kept and reported `skipped` when you
  edited it), so the next push no longer creates it again. The baselines are
  kept in the manifest's branch metadata (`retired_rows`). A row still on
  the remote keeps the old rule (kept with an unknown base when edited, a
  `CONFLICT`). A record is dropped once its config is in no manifest entry and
  no row folder carries its row ids.
- A promote push (`sync push --branch <dev>` reading `main/`) lists a dev row
  that production deleted and a pull removed from `main/` as a `DELETED` row
  (`skipped_deletions` without `--force`; three-way with it). A dev row that
  `main/` never had is in `remote_only_rows[]`, never a deletion.

### A directory moved by hand keeps its config id

*(since 1.0.0)*

A hand move (`mv`, `git mv`) of a tracked config directory is a move, not a
delete plus a create: when the old directory is gone and exactly one untracked
directory of the same branch tree carries the config's `_keboola.config_id`
and `_keboola.component_id`, diff lists it under `moves[]` (`moved_from`,
`moved_to`) and classifies the content as usual. Push creates and deletes
nothing for the move (also with `--force`) and saves the new path in the
manifest. The next pull renames the directory to the config name; to keep a
new name, rename the config with `kbagent config rename --project P --component-id C --config-id ID --name NAME --directory DIR`.
When two or more directories carry the id of a missing directory, the move is
ambiguous: a `CONFLICT` with `ambiguous_move` and `candidates`, nothing pushed
or deleted, nothing pulled into them -- keep one and remove the others.
A swap, a rotation or a symlink -- a tracked directory whose `_config.yml`
carries another tracked config's id -- is held the same way as an identity
conflict (`identity_conflict`, `identity_conflicts[]`) until the directories
are moved back.

### A `_config.yml` sync cannot read is held, never deleted

*(since 1.0.0)*

`sync diff` and `sync push` check every `_config.yml` of the tree first. A file
(config or row) that is not valid YAML, is empty or not a mapping, or has a
top-level key sync does not know is an `errors[]` entry with `error_code`
`SYNC_LOCAL_FILE_INVALID` and the file's `path`. Its config and rows are held:
not created, updated or deleted, also with `--force`, and the command exits 1.
Before, a broken tracked file read as a deleted config, and `push --force`
deleted it on the remote; an unknown key was dropped on push. The keys sync
reads are the ones pull writes: `version`, `name`, `description`,
`is_disabled`, `parameters`, `input`, `output`, `processors`,
`_configuration_extra`, `_keboola`. Put any other configuration key under
`_configuration_extra`. A missing `description:` is `''`. When
`_description.md` and a different inline `description:` both exist, the file
wins and a `DESCRIPTION_SHADOWED` warning names both paths.

## Key behaviors

- **One project per directory** *(since 0.100.0, CLI-31)*: pull, diff and push
  (also `--all-projects`) refuse a directory whose manifest `project.id` or
  `apiHost` differs from the `--project` project, with `CONFIG_ERROR` (exit 5)
  that names both project IDs. Before, a tree of another project was diffed
  against the `--project` project, and push created its configs there. To copy
  configs between projects, use `sync clone` or the promotion pipeline below
- **Pull is idempotent**: re-running pull when nothing changed writes zero files
- **Pull protects local edits**: locally-modified files are skipped by default
  -- and "locally modified" covers the whole config, not only `_config.yml`:
  an edit to a companion file (`transform.sql`, `code.py`, `_description.md`,
  ...) protects the config the same way *(since 0.96.1, #792)*. Before, such an
  edit was silently overwritten whenever the remote changed, plain or `--force`
- **Pull keeps an untracked file that carries the config id** and has local
  changes (`skipped`, reason `locally modified, not tracked in the manifest`)
  *(since 0.99.0, #792)*; only `--theirs` overwrites it. Before, pull
  overwrote it with no message. See "Files with a config id and no manifest
  entry" below
- **`--force` is conflict-aware**: see below -- it no longer blindly overwrites
- **Push only sends local changes**: remote_modified, conflict and remote_deleted
  changes are skipped (`skipped` in the result), and local deletions are applied
  only with `--force` (`skipped_deletions` otherwise) *(since 0.96.1, #792)*
- **Push encrypts every secret before its first write** *(since 0.99.0, #792)*:
  an `ENCRYPTION_FAILED` stops the push before anything reaches the remote
  (the message ends with `Nothing was pushed.`), so running the same push
  again after the fix is safe. Before, the push stopped after earlier configs
  were created, and the retry created them again
- **Push does not create a config or row twice after a lost answer**
  *(since 1.3.0)*: push chooses the id of each new config and row, records it
  in the manifest (`pending_creates`) and sends it with the create. After a
  network failure, run the same push again: it finds the object by the recorded
  id and tracks it, or sends the create again with the same id. Before, the
  retry created the config or row a second time. A data app is not covered
- **Push records the API's own view of what it wrote (since 0.91.0, #686)**: the
  manifest baseline (`pull_config_hash`) comes from the API response (or a
  read-back), never from the files on disk. Before 0.91.0 the two producers
  disagreed and every pushed multi-statement SQL transformation showed
  permanent phantom `REMOTE MODIFIED` drift
- **Push runs the same runtime-safety script normalization as `config update`
  (since 0.91.0)**: `parameters.blocks[].codes[].script` is normalized to the
  runtime's shape (one element = one executable statement) before every write.
  A no-op for a normally pulled tree; it catches a hand-authored `_config.yml`
  with inline `parameters.blocks` and no `transform.sql`. Any fix is reported
  in the push envelope's `warnings[]` as `change_type: "script_normalization"`
  (human mode prints it; `--json` carries `path` / `action` / `after_length`)
- **Encrypted values**: nonce differences are ignored in diff (no false positives)
- **New configs**: push auto-assigns IDs from the API, updates manifest
- **Storage metadata is read-only**: not tracked in manifest, excluded from diff/push
- **Jobs are per-config**: `_jobs.jsonl` shows recent N jobs (default 5) with status + timing
- **Data samples auto-trim**: tables with >30 columns export only first 30 (API sync limit)
- **Encrypted columns masked**: columns starting with `#` show `***ENCRYPTED***` in samples

## Files with a config id and no manifest entry

*(since 0.99.0, #792)* A `_config.yml` whose `_keboola.config_id` exists on the
target branch but has no manifest entry is adopted: diff compares it with that
remote config, and push never creates a duplicate. A `config new --push
--output-dir` scaffold is such a file, and so is a file in a tree whose
manifest was lost.

| The file | `sync diff` / `sync push` | `sync pull` (plain, `--force`) |
|---|---|---|
| Records `_keboola.base_config_hash` (a scaffold) | 3-way against that hash: `modified` is pushed, `remote_modified` and `conflict` are skipped | Local changes: kept, `skipped`. No local changes: remote version written, file tracked |
| Has no baseline, same as the remote | `unchanged` | Remote version written, file tracked |
| Has no baseline, differs from the remote | `conflict`, skipped by push | Kept, `skipped` |
| Two files with the same id | Both `conflict` | The file in the directory pull writes to: as above. The other file: not changed |

`sync pull --theirs` writes the remote version over the file in every case,
and the manifest then tracks it. After the first push of a scaffold, the
manifest holds the baseline and push removes `base_config_hash` from the
file. Older versions read every difference as `modified`, so push overwrote
an edit made in the UI, and pull overwrote a local edit.

## Ignored components

*(since 0.91.0)* Some components are excluded from every sync operation (`pull`, `diff`,
`push`) because they are managed through separate APIs and have volatile
internal state:

- **Always ignored** -- `keboola.sandboxes` (Workspaces API) and
  `keboola.mcp-server-tool` (the Keboola MCP server auto-creates one empty
  workspace-record config per project it touches, `configuration: {}`, name
  like `mcp-workspace-<hex>`). This is a hardcoded floor. The one exception
  *(since 0.96.1)*: the manifest key `syncWorkspaces` takes `keboola.sandboxes`
  off the list for its shared SQL workspaces, see
  [Shared SQL workspaces](#shared-sql-workspaces). `keboola.mcp-server-tool`
  stays ignored.
- **Project-configurable** -- the manifest field `ignoredComponents` in
  `.keboola/manifest.json` adds project-specific exclusions on top of the
  hardcoded list, without waiting for an upstream kbagent release:

  ```json
  {
    "ignoredComponents": ["keboola.some-noisy-component"]
  }
  ```

  The two sets are **unioned**: a component is ignored if it is hardcoded OR
  listed in `ignoredComponents`.

- **Pull cleanup.** When a component becomes ignored (either newly hardcoded
  by a kbagent upgrade, or newly added to `ignoredComponents`), the next
  `sync pull` drops its manifest entries and removes their local directories.
  Those removals are reported with pull action `"ignored"` -- distinct from
  `"removed"`, which means the config was genuinely deleted on the remote.
  *(since 1.0.0)* A dev-branch record a promote push made (`sync push --branch
  <dev>` from `main/`) is kept untouched instead, so un-ignoring the component
  does not make the next promote create a duplicate dev config.
- **Diff/push never see ignored configs**, on either side of the comparison:
  a stale local directory for an ignored component is filtered out too, so it
  can never be classified as `DELETED` and pushed as a remote deletion.
- **Local work survives ignoring** *(since 1.0.0, #927)*. The cleanup deletes
  only a directory pull can prove unchanged since the last pull. One that is
  edited, or has no baseline to compare with (an adopted config, a row of
  unknown base), is kept with its manifest entry and reported `skipped`
  (reason names the component and `ignoredComponents`), on a plain pull,
  `--force` and `--theirs` alike. Before, the cleanup deleted it with the
  unpushed edits. To drop the kept work, delete the directory yourself. After
  un-ignoring, the kept directory diffs against its old baseline: `MODIFIED`
  when only you changed it, `CONFLICT` when the remote changed meanwhile.
  A row without a hash counts as unproven even when the config's own
  `_config.yml` is gone. `keboola.sandboxes` named in `ignoredComponents`
  follows this rule too; only a shared SQL workspace dropped because
  `syncWorkspaces` is off keeps the CLI-25 rule (`--theirs` deletes it).
- **Un-ignoring** a component: remove it from `ignoredComponents` and run
  `sync pull` again -- it re-materializes like any newly-tracked config.

## Shared SQL workspaces

*(since 0.96.1)* A tree can sync the shared SQL workspaces (Snowflake,
BigQuery) of a project. It is opt-in per tree, with the manifest key
`syncWorkspaces`:

```bash
kbagent sync init --project prod --with-workspaces        # new tree
kbagent sync init --project prod --adopt-existing --with-workspaces   # existing tree
```

or set `"syncWorkspaces": true` in `.keboola/manifest.json`. Without the key,
sync skips `keboola.sandboxes` exactly as before.

- **Scope.** Only `keboola.sandboxes` configs WITHOUT `parameters.id` and with
  `runtime.shared: true`. A config with `parameters.id` is a Python/R
  (container) workspace, or a legacy SQL sandbox from before the SQL editor;
  both stay skipped. The official CLI tells SQL from Python/R by the same key.
  A non-shared workspace is visible only to its creator in the UI, so pull
  does not fetch it. A workspace already tracked stays tracked when someone
  turns `runtime.shared` off: diff reports the change as `remote_modified`.
- **Pull / diff.** A normal `_config.yml`: `parameters.blocks` (the SQL
  scripts), `parameters.backendSize`, `input` / `output` (including
  `read_only_storage_access` when it is off), and under
  `_configuration_extra` the `runtime.shared` flag and the
  `shared_code_id` / `shared_code_row_ids` / `variables_id` /
  `variables_values_id` links of a workspace created from a transformation.
  The config holds no credentials.
- **Push create / update** writes the Storage configuration only: no Queue
  job, no SQL editor session, no table load. The UI creates the session when
  a user opens the workspace. When `parameters.backendSize` changes, push adds
  a `workspace_backend_size` warning: an existing session keeps its size, the
  new size applies only to a session created later. Dev branches work the
  same way (config only).
- **A `SYNC_CONFLICT` on a shared workspace is a real concurrent edit**
  *(since 1.4.0)*. The SQL Editor raises the workspace config's version only
  when a user saves the code (also when its AI assistant saves); running
  queries, opening sessions and loading tables do not write the config. So
  someone saved SQL in the editor after the diff read it: resolve it like any
  other conflict (copy the folder aside,
  `kbagent sync pull --project ALIAS --theirs`, re-apply, `sync diff`, push).
- **Push delete** needs `--force`, like every delete: a plain push lists the
  workspace under `skipped_deletions` and touches neither its sessions nor its
  configuration; `skipped_deletions_reason` then says what `--force` also
  deletes. `push --force` first deletes the workspace's SQL editor
  sessions in the push branch, of every user, then the configuration, like
  `kbc remote workspace delete`. Deleting a session also drops its backend
  workspace, which a config restore does not bring back. When the sessions
  cannot be listed, or one cannot be deleted (for example it is still
  initializing), push keeps the configuration and reports the error. The
  deleted session ids are in `pushed_details[].deleted_session_ids`.
  `push --dry-run --force` adds one `workspace_sessions` warning per deleted
  workspace with `session_count` and `session_ids`; a plain `push --dry-run`
  previews no session delete. A tracked workspace whose
  config now has `parameters.id` (backed by a Data Science app) is not
  deleted: push reports a `VALIDATION_ERROR`, and `push --dry-run --force`
  reports `workspace_delete_refused` for it instead of a session list. When
  the config delete fails after the sessions were deleted, the error names
  those sessions. `sync push --force` needs the
  destructive permission class (`--deny-destructive` blocks it).
- **Clone** creates the workspace configs like other configs; `bucket_map`
  rewrites their input mapping. Clone creates buckets, never tables, so the
  clone result carries one `workspace_input_tables_missing` warning per
  workspace whose input tables do not exist in the target.
- **Turning it off.** Remove the key: the next `sync pull` drops the workspace
  entries and their directories with action `"ignored"`. A workspace edited
  locally and not pushed is kept instead (entry and directory), reported with
  action `"skipped"` and the reason; plain pull and `--force` both keep it,
  only `--theirs` deletes it. Diff and push ignore the kept entry, so set the
  key again and push to apply the edit. An `ignoredComponents` entry for
  `keboola.sandboxes` wins over the key.
- **Mixed trees.** `kbc` reads the manifest with unknown keys ignored, so the
  key does not break it. A manifest save by `kbc` writes only the keys `kbc`
  knows, so it removes `syncWorkspaces`. `kbc` itself always ignores
  `keboola.sandboxes`: it logs a warning for each workspace entry in the
  manifest and skips it.

## Snapshots of triggers, notifications, tokens (read-only)

*(since vNEXT)* Table triggers, notification subscriptions and Storage tokens
are not configurations, so sync never pushes them. With the manifest key
`syncSnapshots` (`sync init --with-snapshots`, or `--adopt-existing --with-snapshots` for
an existing tree; `--no-with-snapshots` turns it off) every `sync pull` writes read-only JSON snapshots of them to
`snapshots/table-triggers.json`, `snapshots/notifications.json` and `snapshots/tokens.json`
at the tree root, next to `storage/`. Without the key nothing changes.

- Push never applies them; while `syncSnapshots` is on, `sync status` /
  `sync diff` list them under `not_via_pr` (`summary.not_via_pr` in diff).
- No token value, no webhook URL (scheme + host + `url_sha256` fingerprint
  instead); emails stay.
- Byte-stable: volatile fields (`lastRun`, `lastUsed*`, `isExpired`) are left
  out and an unchanged file is not rewritten (`snapshots.unchanged` in the pull
  result, `snapshots.written` for the changed ones).
- Triggers are production only (`"production_only": true`), also in a
  dev-branch pull.
- A failing or partial source (a token without `canManageTokens`, which the API answers
  with only itself, not 403; a connection error; a payload that is not a list) keeps its
  old file and is a
  `SNAPSHOT_SKIPPED` warning (`file`, `reason`, `error_code`) in the
  `--json` envelope's `warnings[]`; the pull still exits 0. `--no-snapshots` skips
  the snapshots for one run.

Full rules and the PR-mode context: `pr-mode-workflow.md` > "What git
does not govern".

## `sync pull --force` is conflict-aware (since 0.53.0)

`--force` no longer blindly overwrites locally-modified configs. It branches on
the 3-way diff state per config (and per row). "Local edited" means any file
of the config -- `_config.yml` or a companion file such as `transform.sql`
*(since 0.96.1, #792)*; before, a companion-only edit was never a conflict and
was overwritten:

- **Local edited, remote UNCHANGED** -> the file and its sync baseline are
  **preserved**. The pending delta stays visible to `sync diff` / `sync push`.
  `--force` does **not** discard the edit and does **not** silently re-stamp the
  baseline (that was the pre-0.53.0 data-loss bug).
- **Local edited AND remote also changed** since the last pull (a true merge
  conflict) -> the pull **aborts before writing anything** with exit code 1 and
  error code `SYNC_CONFLICT`, listing every conflicting config/row. Resolve with
  `sync diff`, then `sync push` your edits (or discard them), then pull again.
- **Local untouched, remote changed** -> `--force` takes remote as before.
- **Local edited, remote DELETED** *(since 0.96.1, #792)* -> `--force` aborts
  with `SYNC_CONFLICT` (conflict `reason: "deleted on remote"`). Plain pull
  keeps the edited directory and its manifest entry and reports it as
  `skipped` (`locally modified, deleted on remote`). Only `--theirs` deletes it.
  A kept directory stays tracked, but `sync push` does not re-create the config
  (it diffs as `remote_deleted`); delete the directory if the remote delete was
  intended, or restore the config with `kbagent config restore` to keep it.

> A config deleted and re-created remotely under the same name *(since 0.96.1,
> #792)* is written to a suffixed directory while the old one is removed; the
> next pull renames it back. Before, the sweep deleted the new config's files
> and the next push deleted the new config remotely.

> Safe to run `sync pull --force` to refresh an unrelated config even while you
> have un-pushed edits elsewhere: non-conflicting edits survive; a real conflict
> stops you loudly instead of losing work. To intentionally drop a local edit,
> run `sync pull --theirs`, or delete the whole config directory and pull.
> Deleting only a companion file (`transform.sql`, ...) counts as a local edit
> *(since 0.96.1, #792)* -- `sync diff` / `sync push` read it that way too -- so
> plain pull keeps it deleted.

## Migrating a legacy sync tree (#686)

*Applies to any tree last pulled before 0.91.0.*

`sync push` used to stamp the manifest baseline from the files on disk while
`sync pull` / `sync diff` computed it from the API. Any config the two
producers disagreed about -- in practice every SQL transformation with two or
more statements, plus anything disabled in the UI whose local YAML has no
`is_disabled` key -- came back as `~ REMOTE MODIFIED` after every deploy, with
the tree byte-identical to the remote.

**What to do once per project: `kbagent sync pull --project <alias>`.**

That single pull re-extracts the code files (writing
`/* ===== STATEMENT ===== */` boundary markers where semicolons cannot recover
the statement array) and stamps `metadata.config_hash_version` on each manifest
entry. Commit the resulting `manifest.json` (plus any `transform.sql` that
gained markers) and the phantom entries are gone for good -- no more
content-free "refresh the baseline" PR after each deploy.

Until that pull happens, kbagent is lenient with unversioned entries: a stored
hash that matches the pre-0.91.0 hash of the same remote config is treated as in
sync. The leniency covers ONLY that difference -- a genuinely changed remote
still reports `REMOTE MODIFIED`.

One case is refused rather than pushed: if a pre-markers tree's only difference
from the remote is the lost statement boundaries, `sync push` aborts THAT change
with `SYNC_LEGACY_BOUNDARY` (other changes in the same push still go through)
because pushing it would merge separate SQL statements into one -- the
`MULTI_STATEMENT_COUNT=1` runtime failure. Pull the project, then push.

If a config cannot be read back after a successful write, push leaves its
baseline untouched and reports it under `warnings[]` in the result envelope;
run `sync pull` to refresh it.

## Cloning a reference project (`sync clone`, since v0.63.0)

`sync clone` builds a new customer/instance project by **copying a golden
reference tree and parameterizing it**, instead of re-implementing the copy +
id-rewrite + push surgery by hand.

```bash
kbagent sync clone \
  --source ./golden-reference \
  --target new-customer-alias \
  --target-dir ./clones/new-customer \
  --bucket-map ./overrides/buckets.json \
  --variable-values ./overrides/vars.json \
  --instance-rename ./overrides/rename.json
```

Override files are JSON or YAML objects:
- `--bucket-map` → `{ "in.c-ref": "in.c-prod", "out.c-ref": "out.c-prod" }` — rewrites the bucket prefix of every storage input `source` / output `destination`.
- `--variable-values` → `{ "db_host": "prod-db", "api_base": "https://..." }` — overrides matching `keboola.variables` row values.
- `--instance-rename` → `{ "extractor/keboola.ex-db/Acme": "extractor/keboola.ex-db/Globex" }` — renames config dirs + manifest paths.

All three files must be **flat `{id: scalar}` mappings** (since v0.89.0) — a
nested mapping, list, or empty (`null`) value is rejected with `CONFIG_ERROR`
(exit 5) naming the offending key and its actual type, instead of being
silently stringified into a bogus ID.

**Storage buckets (since 0.96.1):** clone copies configs, not storage — a cloned
config's input/output mappings point at buckets a fresh target does not have. By
default clone reads the `storage/buckets.json` pull export and creates the missing
buckets in the target. Pass `--no-create-buckets` to skip it — a clone is a
complete clone by default, so bucket creation is opt-out, not opt-in. It is
idempotent: an existing bucket is skipped, a per-bucket API failure is collected
in `bucket_errors`, and the created id is `--bucket-map`-remapped so it matches the
rewritten refs. Each bucket is created on the backend the export recorded. A
**linked (shared) bucket is linked** to the same source as in the reference, under
the same id: nothing in the project writes into a linked bucket, so an empty bucket
in its place would stay empty. The source project's sharing settings decide whether
the target may link it — a refused link is collected in `bucket_errors`. Each link
is listed in `linked_buckets` with its source project and bucket id. A tree pulled
by an older version does not record which buckets are linked, so clone creates no
bucket from it and records one `bucket_errors` entry — re-pull the reference, or
pass `--no-create-buckets`. Only the buckets are created — their **tables and data are not** in
the export, so populate tables by bucket sharing, `storage upload-table`, or by
running the flows. Pull the source **with** its storage (`sync pull` without
`--no-storage`) so `buckets.json` exists in the reference tree.

**Why it just works on a fresh target:** the reference's config ids do not exist
in the target project, so the push diff classifies every config as `added` and
assigns new ULIDs. Because the push's `created_id_map` is keyed by the reference
id, the **Phase-C** transformation variable links **and the Phase-D
`keboola.flow` task `configId`s** remap reference→ULID automatically — no manual
"remap orchestrator task" pass. The push result carries `flow_task_remaps`.

Since 0.96.1 push also remaps a transformation's shared code (`shared_code_id`, `shared_code_row_ids` and the `{{<row id>}}` script placeholders), legacy `keboola.orchestrator` task `configId`s, task `configRowIds`, and a schedule's `target.configurationId`. The result carries `link_remaps` with one count per kind. A link push cannot set is an `errors[]` entry (`shared_code_link`, `flow_task_link`, `schedule_target_link`). After a failed PUT the next `sync push` or clone re-run sends the link again.

**Check `warnings[]` after a clone (since 0.96.1).** Some configs need an action in the target. The clone result lists each one in `warnings[]` next to the push warnings, also for `--dry-run`, and human mode prints them. Only the run that creates the configs reports them, so keep them from the first run:

- `missing_task_target`: a flow or orchestrator task runs a config that is not in the tree, for example an ignored `keboola.sandboxes` config.
- `encrypted_values_copied`: `KBC::` values that only the reference project can decrypt, as `_config.yml` paths. For `secret_keys` put the plaintext into the clone's `_config.yml` and run `sync push`. `unencryptable_keys` need `kbagent encrypt values`, `oauth_keys` a new authorization.
- `data_app_not_deployed`: run `kbagent data-app deploy`.
- `schedule_not_active`: clone never activates a schedule, so the new project starts no jobs by itself. `kbagent flow schedule --project new-customer-alias --flow-id ...` activates it; with several schedules on one flow, use the Keboola UI.

**Idempotent:** re-running with an existing `--target-dir` skips the copy +
overrides and just pushes, so a completed clone reports `no_changes` /
`created: 0`. Re-running is safe.

**Fresh-target requirement:** clone refuses (`CONFIG_ERROR`) if the target
project already contains the reference's configs — it will not UPDATE a
stranger's config. Use a new/empty target project.

**Target branch:** a fresh clone re-points the manifest onto the target
project's default (production) branch. It resolves that branch from the API the
same way `sync init` does (since v0.93.1). So `--branch` is optional. Pass
`--branch <id>` only to clone into a specific dev branch of the target. Before
this fix the copied manifest kept the source project's branch id. A clone with
no `--branch` then failed with `Branch id "<source-branch>" does not exists`
(CLI-5).

**In-process SDK:** `SyncService.clone_project(source, target_alias, target_dir,
overrides={...})` returns a typed `CloneResult` (exported from
`keboola_agent_cli`). This is the tested SDK surface a scaffold/provisioning tool
should call instead of hand-rolling the mechanics.

> **`--dry-run` still writes to disk.** A clone dry-run copies the reference tree
> into `--target-dir`, applies the overrides, and saves the manifest -- it only
> skips the *push*. So `--target-dir` exists on disk afterward (the diff it
> reports is computed from that materialised tree). Use a throwaway path, or
> delete it after inspecting.

## Headless deploy pipelines (GitOps / CI/CD)

To deploy configs from a git repository in CI (`KBAGENT_PROJECT_FROM_ENV=1`,
`--project __env__`, `--branch <id>` on every command, an empty folder per run),
follow [gitops-cicd-workflow.md](gitops-cicd-workflow.md). It lists the sync
pitfalls such a pipeline hits, per version: a `_config.yml` that does not parse
(a tracked one is deleted by `push --force` up to 1.0.0rc4), top-level keys push
drops, the two `--dry-run` result shapes, keys that appear only when not empty,
and plaintext secrets that create a new version on every push.

## Promoting between two live projects (dev -> prod) in CI

`sync clone` seeds a *fresh* target once. For an ongoing **promotion loop**
between two already-live projects -- pull from source, review the
destination-side diff in a PR, merge to ship -- there is a dedicated sibling
skill: [kbagent-promotion-pipeline](../../kbagent-promotion-pipeline/SKILL.md).
It generates the three GitHub Actions workflows (pull / validate / push) around
the same `sync pull` + `sync push --dry-run` + `sync push` primitives described
above, using `KBAGENT_PROJECT_FROM_ENV=1` + `--project __env__` so no token is
ever written to `config.json`.

The one non-obvious mechanic it encodes: the tracked directory's
`.keboola/manifest.json` stays bound to the **destination** project's config
ids forever, so the source pull goes through a throwaway scratch directory and
only its *content* is merged in. Pulling the source straight into the tracked
directory would overwrite that id mapping and make every later push create
duplicates in the destination instead of updating.
