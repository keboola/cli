# Code-first workflow -- Keboola changes through reviewed pull requests

In code-first mode a synced project (the `sync` tree with `.keboola/manifest.json`)
changes only through git: kbagent writes the local files, a pull request is reviewed,
CI checks it and posts a plan, and after the merge CI applies it with `sync push`.
This file grows with the feature (issue #1065); this section covers the pull-request
checks.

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
