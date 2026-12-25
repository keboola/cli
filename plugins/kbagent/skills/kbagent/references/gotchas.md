# Gotchas -- Response Parsing and Common Pitfalls

<!--
Versioning convention:
- `## Title (since vX.Y.Z)` -- standalone section header for a behavior that
  was introduced in vX.Y.Z and has not changed since.
- `(updated vX.Y.Z -- closes #N)` -- sub-bullet inside an existing
  `(since v...)` section, marking that the original behavior was refined or
  extended in vX.Y.Z. The "since" tag on the parent header stays at the
  introduction version so version-floor scanning still finds the original
  behavior; the inline `(updated vX.Y.Z)` records when the refinement landed.
-->

## Forms that work on 0.x and 1.x

From the release of kbagent 1.0.0 until its migration date (28 days later), the user can run 0.x or 1.x. Write every command so it works on both. `kbagent --version` tells which one runs. The migration page is `docs/migrate-to-1.0.md` in the repository.

- **Option and command names: use the 1.x names.** They work on 0.100.5 and later and on 1.x. When `kbagent --version` shows a 0.x release older than 0.100.5, ask the user to run `kbagent update` first: it stays on 0.x and installs 0.100.5 or a later 0.x release. The items below that name a difference still apply on 0.100.5.
- **`dev-portal create/patch`**: give the payload with `--data-file PATH`. Inline JSON in `--data` is 1.x only (on 0.x `--data` is a path).
- **`sharing share --target-project`**: give numeric project IDs. A registered alias is 1.x only.
- **List options**: repeat the option once per value (`--target-project 11 --target-project 22`). This works on both; 1.x refuses a comma in a value. Write the long name: `semantic-layer import/promote --type` has no `-t` on 0.x.
- **File input**: never give `@path` or a bare `-` to an inline option (`--configuration @f.json`, `--body -`). Use the `--X-file` option (`--configuration-file`, `--body-file`, `--definition-file`, ...); `-` as its path reads stdin. 1.x refuses `@path` and `-` inline with an error that names `--X-file`.
- **Fan-out reads** (`search`, `billing credits`, `component list`, `config list`, `config search`, `data-app list`, `job list`, `storage buckets`, `storage tables`, `sharing list`, `sharing edges`, `flow list`, `schedule list`, `schedule find`, `notification list`, `branch list`, `workspace list`, `project status`): always give `--project P`, or `--all-projects` for every project. An omitted `--project` reads all projects on 0.x and only the active project on 1.x.
- **Every command that uses a project gets `--project P`**, reads and writes alike. On 0.x most commands require it, and on 1.x a command without it silently uses the active project, which another terminal or agent conversation can change. This rule stays after the migration date too.
- **Root flags** (`--json`, `--deny-writes`, `--deny-destructive`) go before the subcommand: `kbagent --json config list --project P`. 0.x refuses them after it.
- **Help**: `--help`, not `-h`. Never run a bare group (`kbagent storage`): 0.x exits 0 with no output, 1.x exits 2.
- **Single-value options**: never give one twice (1.x refuses it on write, destructive and admin commands).
- **Confirmations**: run a destructive command under `--json` (consent on both), or with `--yes` where 0.x has it. `branch delete` and `workspace delete` have `--yes` and `--dry-run` only on 1.x: use `kbagent --json branch delete --project P --branch ID`. `sharing unlink` takes `--yes` and `--dry-run` on both; *(updated 1.0.0)* only 1.x asks for confirmation. Never pipe `y` into a prompt: 1.x refuses without a terminal.
- **Long option names**: write `--project`, `--limit`, `--column`, not short flags. On 0.x most commands have no `-p`, and 1.x removes the short flags listed in "One short flag per long option" below.
- **Results**: read failed items and the outcome from `--json` (`errors[]`, `failed[]`, `exit_code`, `error.code`), not from human output or the exit code alone. The `Error:` lines, the headline and several exit codes differ between the majors (migration page, rows 15, 21 and 31).
- **Removed keys**: read the error text of a failed item from `message` and fall back to `error` (0.x has only `error` or `reason`). Treat `source` `"pin"` (0.x) and `"active_project"` (1.x) of `project current` as the same. The other removed keys are in "Keys removed from `--json` output in 1.0.0" below.
- **REST** (`kbagent http`, `kbagent serve`): send `project=` or `all_projects=true` on list routes, and `branch_id` on the routes that use the active branch on 1.x. The 4 partial-update routes have no form that works on both: 0.x has only `PUT` there, and 1.x has only `PATCH` (*(updated 1.0.0)* its `PUT` answers HTTP 405). Check `kbagent --version` first. `PUT .../variables` with `replace: true` (the full replace) works on both. The REST route of `sharing unlink` has no `dry_run` on 0.x.
- **Removed forms** *(updated 1.0.0)*: 1.x refuses the old names, so never use them. This includes `stream delete --force` (use `--yes`), `semantic-layer import --yes` (omit it), `--id` on `merge-request`, `agent` and `semantic-layer reference-data` commands, the positional `TASK_ID` / `RUN_ID` of `agent` commands and `SOURCE_ID` of `stream detail/delete`, `branch merge`, and `semantic-layer scope request-delete` (use `request-cancel`). See "1.0.0 removes the deprecated forms" below.
- **Updates**: `kbagent update` stays on the running major. Ask the user before `kbagent update --major`.

## Keys removed from `--json` output in 1.0.0

*(since 1.0.0)*

1.0.0 removes the `--json` keys that 0.x kept only for compatibility, and renames one value. Read the replacement:

- `semantic-layer model delete`: `orphaned_children` is removed. Read `cascade.deleted`.
- `lineage show --column`: `column_filter` is removed. Read `column`.
- `permissions show`: the top-level `mode`, `allow` and `deny` are removed. Read `persisted.mode`, `persisted.allow` and `persisted.deny`. `GET /permissions/show` does not change.
- `config set-folder` and `POST /configs/{project}/{component_id}/{config_id}/folder`: `key`, `value` and `result` are removed. Read `folder` (`""` when cleared) and `configuration` (`{id, name, folder}`).
- `data-app` commands and the `/data-apps` routes: `desired_state` and `last_start_timestamp` are removed, and `data-app create` has no `managed_git_repo_id`. Read `state` and `deployment_id` (1.x only).
- A failed item or project in `failed[]`, `errors[]` or a similar list (`cascade.failures`, `cascaded_constraints`, `type_resolution_errors`, `bucket_errors`, `projects_failed`, the `projects` map of `sync push --all-projects`): `error` and `reason` with the error text are removed. Read `message`, with `error_code` and `retryable`. The `message` of an unexpected error is truncated. A `reason` that names a category stays (`skipped[]` of `storage describe` and `storage describe-migrate`: `orphan`, `conflict`, `delete_failed`).
- `project use` and `project current`: `source: "pin"` is `source: "active_project"`, the name that `resolved_source` and `targets[].project_source` use. `pinned` does not change.

These lists keep `error`, because their entries are not failed items with an error code: `fetch_errors` of `semantic-layer build`, `errors[]` of `flow schedule-remove`, `details.rollback.failed_deletes` of a failed semantic-layer push, the `error` of a `project status` row, and the `projects` map of `sync pull --all-projects` and `sync diff --all-projects`.

## One short flag per long option

*(since 1.0.0)* (#791, spec A2)

- **Every option with a long name in the short-flag table has its short flag**: `-p` `--project` (on all 225, before on 24 of 228), `-n` `--name`, `-t` `--type`, `-L` `--limit`, `-o` `--output`, `-e` `--email`, `-d` `--directory`, `-y` `--yes` and the others in `docs/cli-interface-spec.md` A2. A long name that is not in the table has no short flag.
- **Removed short flags** (a usage error, exit 2): `-c` (`permissions list --category`, `lineage show --column`), `-r` (`search` and `config search --regex`, `project invite` and `project member-set-role --role`), `-d` on `http post/patch --body`, `permissions set --deny` and `token create --description`, `-f` on `lineage show --format`, `-l` on `search --limit` and `-n` on `changelog` and `kai history --limit` (use `-L`), `-m` on `permissions set --mode`, and `-v` on `changelog --full` (`-v` is the global `--verbose`).
- **In documents and agent commands, use the long names.** They work on 0.x and 1.x.

## PR mode: the 1.5.0 beta names are refused

*(since vNEXT)* (#1065)

The 1.5.0 betas called the mode "code-first" (and `gitops` in the manifest and in `sync init`).
The stable release calls it **PR mode**. The old names are refused, never read as aliases:

- **`sync init --gitops` / `--no-gitops`** are a usage error (exit 2) naming `--pr-mode` /
  `--no-pr-mode`. **`sync gitops-status`** names `sync pr-mode-status`.
  **`sync reconcile --from-pr N`** names `--pr N` (like `drift-merge`, `preview`, `pr-labels`).
- **A `.keboola/manifest.json` with the beta key `"gitops"`** is `CONFIG_ERROR` (exit 5) for every
  command run in that tree. Fix it with `kbagent sync init --project ALIAS --adopt-existing --pr-mode`
  in the tree: it rewrites the manifest with `"prMode": true`.
- **The project marker is `KBC.kbagent.prMode`.** kbagent no longer reads the beta key
  `KBC.kbagent.codeFirst`, so a project marked only by a beta is not guarded until `sync init
  --pr-mode` runs again. That command (and `--no-pr-mode`) deletes the old key; the result's
  `marker.legacy_marker.status` is `removed`, `absent` or `failed`. `sync doctor` warns in its
  `project_marker` check while the old key is there.
- **Renamed outputs:** error code `PR_MODE_PROJECT` (was `CODE_FIRST_PROJECT`), warnings
  `PR_MODE_MARKER_UNKNOWN` / `_NOT_WRITTEN` / `_REPLACED`, `DIRECT_WRITE` (was `BREAK_GLASS_WRITE`),
  `NOT_VIA_PR` (was `NOT_GOVERNED`; also the write-result key `not_via_pr` and the `sync status` /
  `sync diff` key and `summary.not_via_pr`, was `not_governed`), the coverage class "Via pull request
  (reviewed before production, by convention)" (was "Governed ..."),
  `project_source` `pr_mode_tree`, the `--json` key `pr_mode` of `sync init` and
  `sync pr-mode-status` (one key; `code_first` and `gitops` are gone), the `sync report` key
  `direct_writes` (was `break_glass`), the `sync doctor` check `pr_mode`, the reconcile key `pr`
  (was `from_pr`), the permission keys `sync.init --pr-mode` / `--no-pr-mode`, and the serve
  routes `/pr-mode/overview` and `/pr-mode/report`.
- **The log of direct writes is `.keboola/direct-writes.log`.** The beta file
  `.keboola/break-glass.log` is not read: `sync report` and the team view start from an empty log.
- **Workflows written by a beta `sync ci-init`** still call `sync reconcile --from-pr`: run
  `sync ci-init --force` again (`sync doctor` reports them as out of date). Do not keep the beta
  pin: `sync ci-init --kbagent-version` below 1.5.0b3 is `INVALID_ARGUMENT` (exit 2), and the
  doctor's repair command pins the running version instead.
- **A permission policy saved with `sync.init --gitops` / `--no-gitops`** keeps applying to
  `sync.init --pr-mode` / `--no-pr-mode`; `permissions show` (`legacy_patterns`) and `kbagent
  doctor` name the new spelling. Set the policy again with the new names.
- **`sync init --adopt-existing --pr-mode` in a beta tree** uses the tree's project (matched by
  the manifest's project ID and stack), like every command inside a PR-mode tree.
- **The web UI team view** skips a tree with a beta manifest and names it in a
  `LEGACY_PR_MODE_MANIFEST` warning (or in the reason, when no other tree is found).

## PR mode: merge the open Drift PRs before changing the same objects

*(since vNEXT)* (#1065)

- **`sync plan` / `sync validate` on a plain git branch of a PR-mode tree target production** *(since vNEXT)*: a branch made with `git checkout -b` (not `change create`) and no dev-branch link used to fail `CONFIG_ERROR` "not linked to a Keboola branch". Plan warns `UNLINKED_BRANCH_PRODUCTION`; validate's `tree.chosen_by` says it. `sync pull` / `push` / `diff` still refuse it; outside a `prMode: true` tree plan and validate do too.
- **The apply workflow logs the `sync receipt prs` warnings** *(since vNEXT)*: a change description like `PR #18 6886439 by unknown:` (no author, no title) means gh could not read the PR; the step *Find the merged pull requests* now prints why (`warning: CODE: message`).
- **Merge every open Drift PR that touches the objects you want to change, then `git checkout main && git pull`, before `change create`.** A Drift PR adds what was created or changed in Keboola outside git. A change started from a tree without it does not know those configs: in the live run a schedule edited from such a tree was planned (and would have been applied) as a CREATE of a second schedule, not an UPDATE of the existing one. Check the open Drift PRs first (label `kbagent-drift`) and read the `sync plan` output: an unexpected CREATE of something that already exists in Keboola means the tree is stale.
- **After the change PR is open, return to the base branch** (`git checkout main && git pull`): the change command leaves you on the change branch, and the next change or report would read the old tree.

## `sync ci-init` writes CI workflows; deletions need a separate approved run

*(since vNEXT)* (#1065)

- **`sync ci-init` writes `.github/workflows/kbagent-check.yml`, `kbagent-apply.yml`, `kbagent-apply-deletions.yml`, `kbagent-drift.yml` and `kbagent-drift-reject.yml`** into the git repository holding the sync directory (local files only). A file that exists with other content is refused (`ALREADY_EXISTS`, exit 1, nothing written) unless `--force`; CRLF line endings alone are no difference. No git repository, or `.github` / `.github/workflows` / a workflow file that is a symbolic link, is `CONFIG_ERROR`, exit 5. See `pr-mode-workflow.md`.
- **`sync ci-init --runs-on` puts pull request code on that runner** `(since vNEXT)`: the PR check
  runs there, and a pull request can edit the workflow, so anyone with push access runs any command
  on it. Never a self-hosted runner for a public repository, and only an ephemeral one: on a machine
  that stays, a pull request can steal the production `KBC_TOKEN` of a later apply (warning
  `RUNNER_SHARED_WITH_PRODUCTION`). A re-run without
  `--runs-on` keeps the runner of the existing workflows, like `--environment` and
  `--plan-comment` / `--no-plan-comment`: a reset Environment has no reviewers, so the next apply
  would run unapproved. When the files disagree, `sync ci-init` asks for the option
  (`INVALID_ARGUMENT`); never guess the Environment, ask the user. `--force` never overwrites the workflows of
  another sync directory of the repository. See `pr-mode-workflow.md` > "Runners".
- **The PR check runs `sync validate --changed` without `--strict`**: a schema violation is only a warning there; secrets, flow semantics, schedule rules and invalid files still fail it. **The PR check uses a read-only token** (secret `KBC_TOKEN_READONLY`, on the validate and plan steps only); the production `KBC_TOKEN` is used only by the apply workflows. A fork PR gets no token: `sync validate --changed --offline` only, no plan, no comment.
- **PR review (since vNEXT).** A new PR requires `change finish --summary "what changes and why"` or `--summary-file PATH` (`-` reads stdin).
  Write the business result in the owner's language. Omit it for `--no-pr` or to keep an existing summary.
  Supplying it again replaces only that block. Attribution below it is self-declared. The title is the change title.
  Configuration names and deletions stay visible. The plan appears once, in CI's comment or in the description if comments are off.
  Preview compares production and dev-branch row counts. `new` means production returned 404 and `unknown` means unreadable.
  Without branched storage the outputs cannot be compared. Values are off by default. In a private GitHub repository
  `KBAGENT_PREVIEW_VALUES=1` passes `--values` and exposes small table contents to every repository reader.
  Both tables must fit 20 rows and 8 columns. Matching uses the primary key or a unique first column.
  Without a unique key the comment lists removals and additions. A successful run alone does not verify the result.
  Drift PRs show who edited what in Keboola and when (UTC), field differences and line counts.
  Merge to keep the edit. To restore the approved version, add `kbagent-reject` before closing.
- **The apply on merge never deletes.** Deletions are listed in its job summary; run the `kbagent-apply-deletions.yml` workflow by hand, the GitHub Environment's required reviewers approve it. A label on a PR cannot authorize a deletion: one apply run can cover several merges.
- **Closing a Drift PR without merging writes git back to Keboola only when it carries the label `kbagent-reject`** *(since vNEXT)*. `kbagent-drift-reject.yml` then posts a preview comment and, after the environment approval, runs `sync reconcile --pr N --yes` with the production token for a same-repository PR labelled `kbagent-drift` on a `kbagent-drift/...` branch; merge the Drift PR to keep the Keboola change instead. On a Drift PR opened with `github.token`, GitHub holds the `kbagent-check.yml` run as `action_required` (pending on the PR) until someone approves it in the Actions tab; set `KBAGENT_DRIFT_TOKEN` for automatic checks at PR creation only. Later pushes with `github.token` may require approval. Merged or closed before that approval, the run ends as `failure` with no jobs and the annotation "required approval but was not approved before it expired" -- an unapproved run, not a broken workflow file, and nothing was checked. A rejection preview on a private repository works without git credentials *(since vNEXT)*: `sync reconcile --dry-run` falls back to the `origin/<base>` its checkout wrote (warning `BASE_NOT_FETCHED`); before, the preview exited 5 and the rejection never ran. A real reconcile never falls back: a failed fetch is `CONFIG_ERROR`. A failed preview names the error code and message in the job log (step *Preview the rejection*), the PR comment only the error code. **With `github.token` the repository setting "Allow GitHub Actions to create and approve pull requests" (Settings > Actions > General, OFF by default) must be on**, or GitHub refuses the Drift PR after the branch was pushed; the drift run then fails with an error naming the setting and the secret.
- **The apply and reject workflows commit back what `sync push` rewrote** (new IDs, ciphertext, manifest) with `[skip ci]`, also after a failed push. If branch protection blocks `github-actions[bot]`, set the optional deployment Environment secret `KBAGENT_PUSH_TOKEN`; otherwise the job fails and leaves a `kbagent-state` artifact: apply it by hand before the next merge, or the next apply creates the same configurations again.
- **The workflows pin `--kbagent-version`** (default: the running version; a development build must pass it) and set `KBAGENT_AUTO_UPDATE=false`.
- The plugin's `kbagent-cicd-migration` generator no longer claims that `sync push --dry-run` catches encryption problems: the dry run does not encrypt; only the real push fails with `ENCRYPTION_FAILED` (before its first write).

## Flow checks agree with the job queue: `job run` on a flow, `flow validate`, exact task ids

*(since 1.4.1)*

- **`job run --component-id keboola.flow` reads the flow first** and refuses one the job queue refuses for every run (a repeated phase or task id, a transition to an undefined phase, not exactly one first phase) with `INVALID_FLOW_DEFINITION`, exit 1, before the job is created -- like `flow run` since 1.4.0. Before 1.4.1 the job was created and then failed. The read also serves the variables (no second read). Other components are not read. The SDK `Client.run_job` does not read the flow.
- **`flow validate`, `flow new` and `flow update` refuse a flow without exactly one first phase** (a phase no transition goes to; a transition back to the first phase leaves none) -- the job queue never runs such a flow. The unreachable-phase warning now starts from that first phase, not from the first phase listed.
- **Schema-less validation checks value types**: a phase or task `id` and a task `phase` must be a string or a number, `enabled` must be `true` or `false` (the string `"false"` used to count as enabled), and a transition `condition` must be an object (or absent / `null`). The live schema catches more when it can be fetched.
- **`config new --push`, `config update` and `config clone` on `keboola.flow` get the `flow new` / `flow update` checks** (semantic, no schema fetch): a body that leaves no phases, not exactly one first phase, a task in an undefined phase and the like is `INVALID_FLOW_DEFINITION`, exit 1, nothing written, `--dry-run` too. The REST routes and `kbagent http` go through the same check. Every body these commands write is checked, `{}` and a wrapped envelope too (they leave no phases). Not checked: `config new` without `--configuration` (the empty flow, like `flow new` without a definition), a name/description-only update, and a `config clone` without `--set` (a copy of the source as it is); `config new --no-validate` skips the check. `config update --merge --configuration '{}'` now merges nothing (before, it wrote an empty body over the configuration, for every component). A flow stored broken earlier can still be renamed, but its body can only be written when the new body is valid (send the fixed phases and tasks). `sync push` is not covered. Before 1.4.1 these commands wrote any flow body. Use the `flow` commands for flows anyway.
- **`flow run` selects ids exactly**: `--task-id " t1 "` is not `t1` (it used to be trimmed). An unknown id with spaces is quoted in the error, so the spaces are visible.

## `flow new` / `flow update` / `flow validate`: an empty or malformed definition is refused

*(since 1.4.0)*

- **A definition that is given must be a phases/tasks document, and the flow it leaves must have at least one phase.** (`flow update` may still send only `tasks` or only `phases`; the other side is kept.) `--definition ""`, an empty, whitespace-only or comments-only file (or stdin), a YAML `null`, a document with neither `phases` nor `tasks`, a top-level key other than those two (a typo like `task:`, or a whole `flow detail --json` envelope) and `phases: null` / `tasks: null` are `VALIDATION_ERROR`, exit 2, nothing written. `phases: []` (or a `tasks`-only `flow new`, or an update that leaves the flow with no phases) is `INVALID_FLOW_DEFINITION`, exit 1, "Flow definition has no phases". `flow validate` gives the same `VALIDATION_ERROR` for the first group and `valid: false` (exit 2) for no phases. Before 1.4.0 an empty file created a flow with no phases (exit 0), and `flow update --name X --definition-file empty.yaml` only renamed the flow.
- **Omitting the definition still creates an empty flow** (`flow new --name X` with no `--definition`/`--definition-file`, or REST `POST /flows/{project}` with neither `phases` nor `tasks`). Fill it with ONE `flow update` that has the phases AND their tasks: every phase needs an enabled task, so phases first and tasks later is refused.
- **Feed `flow update` the definition only**: take `phases` and `tasks` from `flow detail --json` (`.data.phases`, `.data.tasks`), not the whole output.
- **REST**: `POST /flows/{project}`, `PATCH /flows/{project}/{id}` and `POST /flows/validate` answer 422 for an unknown field (including the legacy `component_id`, which used to be dropped silently) and for `phases: null` / `tasks: null`.
- **Covered since 1.4.1**: `config new/update/clone --component-id keboola.flow` and `http` run the same semantic checks (see the section above). Use the `flow` commands for flows.

## `flow run`: partial flow runs ignore conditions; the flow status can hide a failed task

*(since 1.4.0)*

- **New command `kbagent flow run --project ALIAS --flow-id ID`** runs a whole flow, or with `--task-id` (repeatable) / `--from-phase-id` only some tasks (`onlyFlowTaskIds` on the Queue job, the UI's "Run selected tasks"). Older versions have no way to run part of a flow; `job run --component-id keboola.flow` always runs all of it.
- **A partial run does not evaluate transition conditions.** Every selected task runs, phase after phase, also after one failed; routing-only phases may run empty; only the selected tasks run, so unselected tasks of every type (job, variable, notification) do not run. Every partial run carries the `PARTIAL_RUN_IGNORES_CONDITIONS` warning.
- **A flow or selection the job queue would refuse is refused before the job is created, `--dry-run` included** *(since 1.4.0)*. Every run: a repeated phase or task id, a transition to an undefined phase, or not exactly one first phase (a phase no transition goes to) is `INVALID_FLOW_DEFINITION`, exit 1. A partial run: a selected phase not reachable from the first phase, or needed phases that form a loop, is `INVALID_ARGUMENT`, exit 2 (HTTP 400). Before 1.4.0 the dry run said yes and the real job failed after it was created; a repeated task id was silently selected once.
- **The flow job's status is the status of its last phase**, so a partial run can end `success` with a failed selected task. Under `--wait`, read `failed_task_ids` / `task_results` (a task absent from `result.tasks` is `missing`): kbagent exits 1 with the payload and a `SELECTED_TASK_FAILED` warning when that list is not empty -- also when the parent job is `terminated`, `cancelled` or `warning`. Over REST the answer is HTTP 200 with the same keys and the warning in `Kbagent-Warnings`. When the flow job itself ended in `error` (typically its last phase failed), the error stays `QUEUE_JOB_FAILED` (exit 1, REST 502) and `task_results` / `failed_task_ids` are in `error.details`; the warnings are still in the error envelope's `warnings`.
- **`--from-phase-id` follows default transitions only** (the `next[]` entry with no `condition` key; `condition: null` or `{}` counts as a condition). Phases with an enabled task that are not on the default path, and are reachable from it only through a conditional transition, are named in `CONDITIONAL_PHASES_SKIPPED`. A task id or phase id with a comma, and a selected task whose `phase` the flow does not define, are `INVALID_ARGUMENT`. Two default transitions is `INVALID_ARGUMENT`; a transition to an unknown phase is `INVALID_FLOW_DEFINITION` (since 1.4.0, see the next bullets); a phase retrying itself stops the path and sets `selection.default_path_cycle`. A retry back to an earlier phase on the route is a loop the job queue refuses for a partial run (since 1.4.0).
- **A blank `--task-id " "` is `INVALID_ARGUMENT`, never a whole-flow run**; over REST `task_ids: []` is HTTP 400 (`null` = no selector).
- **A `--timeout` never stops the job** (unlike `job run --wait`, which kills it and exits 7): `QUEUE_JOB_TIMEOUT`, exit 4, `retryable: false`; follow it with `kbagent job detail --project P --job-id ID`.
- **`job run --wait` and `flow run --wait`: a `QUEUE_JOB_FAILED` error now carries `details.job_id`** (additive), so the failed job can be read with `job detail` without parsing the message.
- **Permission key `flow.run` (write) also needs `job.run`** *(since 1.4.0)*. `flow run` creates a Queue job like `job run`, so a policy that denies `job.run` (or `job.*`) blocks `flow run` too, exit 6 / HTTP 403, also `--dry-run`; the message names `job.run`. An allow-list policy (`--mode deny`) must allow both `flow.run` and `job.run`. Before 1.4.0 a `job.run` deny did not stop `flow run`.

## `job run --wait` / `flow run --wait`: a failure while polling is not retryable

*(since 1.4.0)*

- **Every error after the job was created carries `details.job_id` and `retryable: false`.** That is: `QUEUE_JOB_FAILED` (the job ended `error`, exit 1); `JOB_TIMEOUT_TERMINATED` (a `job run` timeout whose kill request was accepted, or whose job a follow-up read showed already finished, exit 7; `details.job` and `details.logTail` stay; `details.job.status` is the last status seen and may still be `terminating`, so exit 7 does not prove the stop is complete); `QUEUE_JOB_TIMEOUT` (a `flow run` timeout, or a `job run` timeout whose kill failed or could not be confirmed, exit 4); and a connection error, HTTP 5xx, read timeout or exhausted retries while polling (`CONNECTION_ERROR` / `TIMEOUT` / `RETRY_EXHAUSTED` exit 4, `API_ERROR` exit 1). These codes and exit codes are unchanged. Except for `QUEUE_JOB_FAILED` and `JOB_TIMEOUT_TERMINATED`, the message says the job was created and may still be running, and names `kbagent job detail --project P --job-id ID`.
- **The job read, the kill and the log tail that enrich these errors are best effort.** An odd answer from one of them (a job detail that is not an object, a `null` event) no longer replaces the error with a crash: the error keeps its code and `details.job_id` (the log tail may be missing).
- **Do not start the job again.** Before 1.4.0 such an error could say `retryable: true` with no job id, and a retry created a second run. Read the job with `job detail` first. Over REST (`POST /flows/{project}/{flow_id}/run?wait=true`) the error body has the same `retryable` and `details.job_id`.
- **Behaviour change for errors the HTTP layer did not translate.** Before 1.4.0, a reset connection or protocol error while polling, and a poll answer that is not JSON or not a job object, crashed the command: `INTERNAL_ERROR`, exit 1, no job id. Now a transport error is `CONNECTION_ERROR` (exit **4**) and an unreadable answer is `API_ERROR` (exit 1), both with `retryable: false` and `details.job_id`.
- **SDK `Client.run_job(wait=True)` follows the same rule**: every error after the create (also `QUEUE_JOB_FAILED` and the local timeout, which never stops the job) has `retryable=False` and `details["job_id"]`; read the job with `Client.raw.get_job_detail(job_id)`.

## `project refresh` in a local directory takes the new token from the global config

*(since 1.4.0)* (#955)

- **`kbagent init --from-global` copies the tokens once.** After a token rotation in the global config, a local `.kbagent/` keeps the dead copies and every command there fails `INVALID_TOKEN`. Run `kbagent project refresh --project ALIAS` (or `--all-projects`) inside the local directory: for each project whose token the Storage API rejects as `INVALID_TOKEN`, it takes the global config's token of the same project (same project ID and stack) when exactly one such token exists and it verifies. No new flag, and no Manage token is needed for these. Before, refresh always minted a new token and always asked for the Manage token.
- **Only a definitively invalid token is replaced from the global config.** A valid local token is never touched, and a timeout, 5xx or other check error keeps the old path (a new token is minted). Several different global tokens for the project, a global token that fails verification or belongs to another project: the old path. `--force` never takes from the global config. A missing or unreadable global config is not an error. The global config is only read, never written.
- **The Manage token is asked for only when a token must be minted**, once, after every project was checked and before anything is written. A `--dry-run`, and a run where every dead token comes from the global config, never ask for it. An aborted prompt (Ctrl+C, EOF) writes nothing.
- **Without a Manage token (no terminal, no `--allow-env-manage-token`), a `--json` or `--yes` run still writes the tokens taken from the global config.** (Human mode without a terminal and without `--yes` stops earlier at the confirmation, `CONFIRMATION_REQUIRED`, exit 2, nothing written.) Each project that needs a new token is a `projects_failed` entry with `error_code` `MANAGE_TOKEN_REQUIRED` (`retryable: false`, `alias`, `project_id`, `project_name`, a message naming `kbagent project refresh --project ALIAS`), nothing is minted, and the run exits **1** with the full payload -- also for a single project. Before, such a run exited 2 (an `UNKNOWN_ERROR` envelope under `--json`) and wrote nothing, the adoptions included.
- **A global token with fewer rights than a new token is not taken.** It is adopted only when the verify response says `isMasterToken: true`, or `canManageBuckets`, `canReadAllFileUploads`, `canReadAllProjectEvents`, `canManageDevBranches` and `canManageTokens` are all `true` (the rights a minted token gets). The dead local token's rights cannot be read, so a scoped global token could silently narrow what the alias can do. Such a project is minted for instead, and its entry (in `projects_refreshed`, dry run included, or in `projects_failed`) carries `global_token_not_used: {global_alias, reason: "scoped"}`; human output prints "Global token of 'ALIAS' (global alias 'G') has fewer rights than a new token; not used.". A global token that does not verify or belongs to another project gets no such key.
- **New `--json` key `projects_adopted`**: `{alias, project_id, project_name, global_alias, action}`, `action` `adopted_from_global` or `would_adopt_from_global`. It carries no token, not even masked. The headline reads `N token(s) taken from the global config, M refreshed.` when N > 0; otherwise the old `M token(s) refreshed.`. The interactive confirmation asks "Proceed to update K token(s)?". When another process changed the alias between the check and the write, the project is in `projects_failed` (`CONFIG_ERROR`, "changed concurrently ... run again") and nothing is written for it.
- **A taken token may have a broader scope than the dead one** (never a narrower one than a minted token): it is whatever the global config holds for the project, and it keeps its own expiry. `--token-description` and `--token-expires-in` apply to minted tokens only.
- **With `--config-dir` or `KBAGENT_CONFIG_DIR`, the global config of the running user is consulted too** (unless the directory is the global config itself, compared by resolved path).
- **Agent procedure** (preview, ask, run, verify, and what not to do): [safe-write-workflow.md](safe-write-workflow.md#after-a-token-rotation-invalid_token-in-a-local-kbagent).
- **`project refresh` on the global config** that mints a token prints a reminder that local directories keep their own copies (human output only). `org setup --refresh` and `POST /org/refresh` do not look into the global config.

## Legacy Storage token input on `project add` / `project edit` needs `--legacy-token`

*(since vNEXT)*

- **Browser login is the primary way to connect a project**: `kbagent auth login --stack URL --register-projects` (PKCE; `--device-code` on a headless host with a human). The token options of `project add` / `project edit` (`--token`, `--token-stdin`, `--token-file`, `--token-env`, `KBC_TOKEN`, the interactive prompt) are the LEGACY path, grouped in the "Legacy" help panel and marked `[LEGACY]`.
- **Phase 1 (this release): everything still works, but a token source used without `--legacy-token` (or `KBAGENT_LEGACY_TOKEN=1`) emits a `LEGACY_TOKEN_DEPRECATED` warning** -- on stderr in human mode, in the top-level `warnings[]` envelope under `--json` (stdout stays one clean JSON document). A future release turns the missing flag into an error, so add `--legacy-token` to every script that passes a token now.
- **`project add` with no token and no TTY** exits 2 and the error names `auth login` first and the legacy flag second -- point the user at browser login, not at the prompt.
- **`project list` shows `static (legacy)`** in the Auth column for token-connected projects (`session` for browser-login ones); `doctor` has a `legacy_token_projects` check that warns with the aliases when any project still uses a token.
- **Already-connected projects and `KBAGENT_PROJECT_FROM_ENV` are untouched**: a stored token keeps working with every command; only the `project add` / `project edit` input path is gated.

## A SQL transformation statement that starts with SELECT never runs: `SQL_SELECT_SKIPPED_BY_RUNTIME`

*(since 1.4.0)*

- **The Snowflake and BigQuery transformation runtime skips every `script[]` statement whose text starts with `SELECT`** after comments and leading whitespace are removed (`keboola.snowflake-transformation`, `keboola.google-bigquery-transformation`). The job succeeds, even when the SELECT names a table that does not exist. So `SELECT * FROM missing_table;` is no way to test a failure: use `CREATE TABLE t AS SELECT * FROM missing_table;`. A SELECT has no effect in a transformation anyway.
- **Leading whitespace and comments do not matter**: `  SELECT`, a newline, `-- note` + newline and `/* x */ SELECT` are all skipped (Snowflake since keboola/snowflake-transformation#42; a Snowflake component release before it still ran them). **What runs**: `WITH ... SELECT`, `CREATE TABLE ... AS SELECT`, `INSERT ... SELECT`, and a statement after a `//` comment (SqlFormatter does not remove `//`). On Snowflake `SELECT` must be a whole word (`SELECTT ...` runs and fails); BigQuery compares the first 6 characters (`SELECTT ...` is skipped).
- **`transformation create` and `transformation edit` warn** (also with `--dry-run`): one `warnings[]` entry per skipped statement with `code: "SQL_SELECT_SKIPPED_BY_RUNTIME"`, `component_id`, `config_id` (edit), and `statement: {block, code, index, excerpt}` (`index` counts from 0 inside the code). Human mode prints a `Warning:` line on stderr. The write still happens. Over `kbagent serve` the entries are in the response body's `warnings` key.
- **`sync push` warns the same way** for each SQL transformation config it creates or updates (also `--dry-run`), with `path` (the config directory) in the entry. Unchanged configs are not checked.
- **A data check that must stop the job is `SET ABORT_TRANSFORMATION = (SELECT IFF(<ok>, '', '<message>') ...)`** (on BigQuery `IF` instead of `IFF`; the warning names the right one *(since vNEXT)*), never `SELECT ... 1/0`: the SELECT form is skipped, so the job succeeds with bad data and sends no failure notification. Until Snowflake transformation 1.7.1 a comment or line break before the SELECT made such a check run by accident. `kbagent doctor --check skipped-selects` lists every skipped SELECT in the connected projects (production branch; a plain `doctor` only names this optional check and its command), `ran_before_fix: true` for those that ran until 1.7.1. Details: [transformation-workflow.md](transformation-workflow.md).
- **`config update` / `config row-update` do not check.** Other SQL transformation components (Synapse, Redshift, ...) are not checked: their runtime was not verified.

## Data apps write to Storage through Writable Tables: `data-app writable-tables-add`, `create --writable-table`

*(since vNEXT)*

- **A data app that writes to Storage gets Writable Tables**, never a Storage API token in its secrets: `data-app writable-tables-add --app-id ID --table TABLE_ID` (or `data-app create --writable-table TABLE_ID`) writes a `{"destination": TABLE_ID, "unload_strategy": "direct-grant"}` entry to `storage.output.tables`. Every other key of the config stays as it was.
- **It needs the workspace on**: `runtime.workspace.enabled: true` (the `create --workspace` default). Without it the app gets no workspace and nothing is written; `add` and `list` add a `WORKSPACE_NOT_ENABLED` entry to `warnings[]` with the fix command, exit 0. `create --writable-table --no-workspace` is refused.
- **A governed app refuses writes**: with `runtime.workspace.rlsPolicies` or `clsPolicies` set, the governed workspace refuses every write (`GOVERNED_APP_REFUSES_WRITES` warning).
- **It takes effect on deploy.** The command never deploys; the result has `deploy_required: true` and `next_step` (`data-app deploy --wait`).
- **The table must exist; the platform never creates it** (it silently skips a missing table, and an alias table or a read-only, linked or external-schema bucket fails the whole deploy). `add` and `create --writable-table` refuse those cases with `VALIDATION_ERROR` (exit 2) before writing anything (create: before the app exists). Create the table first with `storage create-table`.
- **`writable-tables-remove` checks only the ID format**, so it also removes a table that was dropped or whose bucket became read-only or linked. It is destructive-class and asks unless `--yes`. `add` is write-class; `create --writable-table` (REST: `writable_tables`) also checks the `data-app.writable-tables-add` permission, so a policy that denies it refuses that create (`PERMISSION_DENIED`, exit 6 / HTTP 403).
- **`add` / `remove` write only if the configuration did not change since they read it.** An edit made in between (the UI, `secrets-set`, another add) stops the write with `CONFIG_CHANGED` (exit 1, `retryable: true`, nothing written): run the command again, it reads the configuration again.
- **A table already mapped with another unload strategy is not added** (`status` `conflict` per table, a `TABLE_ALREADY_MAPPED` warning, and a `message` naming it); change it in the Keboola UI if it should be a writable table.
- **The writable-tables commands work only in the app's own branch.** They read the app record first; leave `--branch` out. An app in a dev branch gets the grant only from `data-app deploy --branch <app branch>` (what `next_step` prints): without `--branch`, deploy reads the latest config version from production. A `--branch` that names another branch is refused with `VALIDATION_ERROR` (exit 2) before anything is read or written, `--dry-run` included (`0` and the default branch ID both mean production). The `Target:` line / `targets` name the app's branch, never the active branch (`branch use`).
- **`next_step` and the `WORKSPACE_NOT_ENABLED` hint always name the app's branch** (`--branch 0` for a production app), because `config update` would otherwise apply the active branch.

## `data-app git-change` moves an app between managed and external Git

*(since 1.4.5)*

- **Make ANY Git-related change of an existing data app (repository, branch, entrypoint, Git auth) with `kbagent data-app git-change`, never by editing the Git section of its configuration (`config update`, `sync push`; `git-auth-set` calls the same endpoint).** The service checks the target and the branch, refuses a change while drafts are open, and revokes credentials of a managed repository the app left; a config edit does none of that.
- **It changes the configuration only.** It never copies code and never deploys. A switch away from a managed repository adds a `MANAGED_REPOSITORY_WILL_BE_DELETED` entry to `data.warnings[]`, also in `--dry-run` (and a human line): the repository is deleted and its credentials stop working at once. `warnings` is `[]` otherwise. The command is destructive-class, so `--deny-destructive` blocks it, the dry run included. Copy the code first (`git-credentials-create --permissions readOnly`, `git clone --mirror`, then `git push <url> --all` and `git push <url> --tags` to the new repository, never `git push --mirror`; the Git username is the managed repository name, the HTTP token is the password and never part of the URL; if Git does not ask for the password it uses an old saved one, so run the push again and type the new one), then `git-change` (the Keboola-managed repository will be deleted afterwards: update every reference to it -- local clones, remotes, CI, scripts -- to the new repository), then `data-app deploy` (or `--deploy`). The branch must exist in the target (`branchNotFound` otherwise).
- **A 5xx or a timeout of the change means that the switch may be done.** Run the same command again; `unchanged` means that it is done, and `--deploy` then deploys the latest configuration version. kbagent never repeats the request by itself.
- **`status: unchanged` (HTTP 204, exit 0) is not an error.** For an external target it means the URL is the very string that is stored and the app already left managed Git. A request with a password or an SSH key always applies.
- **A 409 has a reason in `error.details.reason`**: `openDrafts` (publish or delete the drafts), `targetUnreachable`, `branchNotFound`, `appBusy` and `configurationChanged` (kbagent already repeated 3 times; run again), `configurationNotFound`, `managedRepositoryNotFound` (switch to external with `--git-repo`). A 403 means the Storage token is not an admin token, has a read-only role, or may not write to the branch of the app's configuration.
- **`data-app deploy` and `git-credentials-create` repeat a 409 `appBusy` 3 times** (1 s, 2 s, 4 s) while a change of the same app runs. `data-app deploy` on a managed app whose configuration names another repository answers 409; run `git-change` to change the repository.
- **`git-auth-set` on a managed app is refused**; its message names `git-change`.
- **The secrets never appear in argv or output**: `--git-pat-file` / `--git-pat-env` / `--git-pat-stdin` (password or token with `--git-username`), `--git-ssh-key-file` / `--git-ssh-key-stdin`. A repository URL with credentials in it is refused. Credentials on a managed repository the app left are revoked by the service.

## Data apps clone a private GitHub repo through the organization connection: `--git-auth organization`, `git-auth-set`

*(since 1.1.0)*

- **`data-app create --git-repo https://github.com/OWNER/REPO --git-auth organization`** writes `parameters.dataApp.git` as `{repository, branch, authType: "organization", private: true}` and stores NO credential: the platform mints a short-lived read-only token from the Keboola organization's GitHub App connection at deploy. Before, a private repo always needed `--git-username` plus a PAT, and kbagent never wrote `authType`. `--dry-run` and `POST /data-apps/{project}` with `git_auth: "organization"` show the same body.
- **Only an `https://HOST/OWNER/REPO` URL qualifies** (no port, query, fragment or embedded credentials; `DATA_APP_INVALID_GIT` otherwise). kbagent does not check `HOST`: the stack accepts `github.com` and the GitHub Enterprise hosts it is configured for, and it checks that the GitHub App covers the repo. Those errors appear at DEPLOY time (`data-app runs`), not at create. Dev-mode apps are refused by the backend.
- **`--git-auth organization` with `--git-public`, `--git-username`, a `--git-pat-*` flag or `--use-managed-git-repo` is `VALIDATION_ERROR`, exit 2**, before any API call. The backend rejects a git block that has `authType: organization` and a credential.
- **Switch an existing app with `data-app git-auth-set --app-id ID --git-auth organization`**, not `config update --merge --set 'parameters.dataApp.git.authType=organization'`: a merge cannot delete keys, so it would leave `username` / `#password` / `#sshKey` beside `authType` and the deploy would fail. `git-auth-set` sends the same repository with `auth: organization` to `git-repo/change` (since 1.4.5; before, a Storage PUT), the service removes them (`removed_credentials`), and it reports `status: switched`, `unchanged` (no call, or HTTP 204) or `dry_run` (`request`; was `put_storage_config_preview`). A 409 reason (`openDrafts`, ...) maps like `git-change`. Since 1.4.5 it needs an admin Storage token, the organization connection must be able to read the repository at the time of the switch, and a `--branch` that is not the app's own branch is refused. It refuses a dev-mode app (`VALIDATION_ERROR`, before any write): the platform does not deploy organization auth in dev mode, so the switch would remove a working credential. An `ssh://` URL needs `--git-repo https://...` too. It never deploys: run `data-app deploy --wait` after it. REST: `PATCH /data-apps/{project}/{app_id}/git-auth`.
- **`data-app validate-repo` never uses organization auth.** It reads the repo anonymously or with your PAT; validate an org-auth repo with a PAT that can read it.
- **`data-app detail` and `--json` redact `#sshKey`** like `#password` (`<encrypted>`). Before, an SSH-key app showed the ciphertext.

## `notification create --overtime-percent` writes the "job runs longer than usual" threshold

*(since 1.4.0)* (#989)

- **`--overtime-percent N` is a whole percent: 50 means the job runs at least 50 % longer than usual.** kbagent sends `{"field": "durationOvertimePercentage", "value": N/100, "operator": ">="}`, the filter the Keboola UI writes. Do not pass the ratio from `filters` (`0.5`): it is not a whole number and exits 2 with `INVALID_ARGUMENT`.
- **Only for `job-processing-long` and `phase-job-processing-long`.** Any other event with the option is `INVALID_ARGUMENT`, exit 2, before any API call: no other event carries the run-time overtime, so the subscription would never fire. REST: `overtime_percent` in the `POST /notifications/{project}` body (a strict integer: `true` or `"50"` is HTTP 422; a wrong event or range is HTTP 400).
- **The range is 1 to 10000.** kbagent refuses `0`: the job-queue daemon only reports overtime values above 0, so a 0 threshold matches every overtime step, the same as no threshold. (The service itself stores a 0 threshold, and the UI can set one; `--filter 'durationOvertimePercentage>=0'` is accepted too, since a generic filter has no local value rule, and behaves like no threshold. Use `--overtime-percent N` for a threshold.) Without the option no overtime filter is written, as before: the subscription then fires at every overtime step the job-queue daemon reports (each new whole percent up to 500 %, then every minute).
- **Rows of `notification list` / `detail` / `create` / `replace-recipient` carry `overtime_percent`**: the percent (`50`, or `12.5` when the stored ratio is not a whole percent) when the subscription has exactly one `durationOvertimePercentage` filter with operator `>=`; otherwise null. The raw `filters` stay in the row. `replace-recipient` copies the threshold filter verbatim.
- **Without `--branch` the service adds the default branch.** kbagent sends no `branch.id` filter (unless a `--filter 'branch.id=...'` gives one, since 1.4.0); the Notification Service stores one with the default branch's id (verified live, with and without an overtime filter). The 0.91.0 note that such a subscription fires on every branch was wrong.

## `notification create --filter` and `notification clone`

*(since 1.4.0)* (#989)

- **`--filter 'FIELD<OP>VALUE'` writes any filter the Notification Service accepts.** OP is `==`, `=` (same as `==`), `<=`, `>=`, `<` or `>`. Always quote it: `<` and `>` are shell redirections, and an unquoted `--filter averageDuration>60` writes a file named `60`. VALUE is sent as a STRING for every operator (`00123` stays `00123`; numeric fields compare `"60"` as 60). kbagent checks only the syntax; the service checks that FIELD exists for the event and refuses an unknown one (HTTP 400, passed through with its code). A malformed expression is `INVALID_ARGUMENT`, exit 2, naming `--filter`.
- **A dedicated option and a `--filter` on the same field are refused** (`--overtime-percent` + `--filter 'durationOvertimePercentage<5'`, `--config-id` + `--filter 'job.configuration.id=...'`), and so is one field+operator twice. A range (`>=` and `<` on one field) is allowed. REST: `filters: [{field, operator?, value}]` with typed values (`value` required, null allowed; list, object, NaN, extra keys are HTTP 422).
- **`branch_id` / `config_id` / `component_id` / `phase_id` in rows read only EQUALITY filters.** A `branch.id < 123` filter is not branch 123: `branch_id` stays empty. Likewise a `job.configuration.id >= 5` filter leaves `config_id` empty, so the row's `scope` is `project-wide` (scope comes from a config EQUALITY filter only) and `notification list --config-id` does not match it. The raw `filters` stay in the row.
- **`notification clone --subscription-id ID` always creates one more subscription** -- also with no override, and again on every run. Run `--dry-run` first (one read, nothing created; `--deny-writes` blocks it too) and ask the user before running it. After a lost response (5xx, timeout) the error says so: check `notification list` before running it again.
- **Clone replaces filters per field, as a group.** `--config-id`, `--component-id`, `--branch`, `--overtime-percent` and each `--filter` FIELD remove every source filter on that field and add the new ones; every other source filter (unknown fields, omitted operators, null values) is copied verbatim. The event and the project never change. Without `--branch` the source's `branch.id` stays -- the active branch (`branch use`) is NOT applied. When the config or component is overridden (`--config-id`, `--component-id`, or a `--filter` on `job.configuration.id` / `job.component.id`) and `phase.id` is not, a copied `phase.id` filter gets a warning: that phase may not exist in the new flow. No warning otherwise.
- **Clone recipient and expiry.** Untouched, the source recipient is copied as is. `--address` alone keeps the source channel; `--channel` without `--address` is `INVALID_ARGUMENT`. The source expiry is inherited, also when it is already past: pass `--expires-at` or `--clear-expires-at` (not both).

## `sync push` updates a config only at the version it read, and never writes over a local edit

*(since 1.4.0)* (#827)

- **A config UPDATE is conditional.** `sync push` sends the config version `sync diff` read as `If-Match` (a `modified` change of `sync diff --json` carries it as `remote_version`; on the promote path it is the target branch's version). The Storage API updates the config only while it is still at that version; an edit of the config or of one of its rows raises it. An edit made in the UI after push read the config gives an `errors[]` entry with `SYNC_CONFLICT` (exit 1): the remote edit stays, the local files and the manifest entry are left as they were, and no later step of the same push writes that config or its rows: its row creates, updates and deletes are skipped with their own entry naming the configuration (`parent_config_id`), and the promote rebind and the variable / flow link backfill leave it alone. The same holds for a config whose update failed in any other way. **To resolve a `SYNC_CONFLICT`** *(steps corrected in 1.4.0)*: A plain `kbagent sync pull` keeps a locally modified config, and a manual merge keeps the old baseline (the next diff calls it a conflict and push skips it), so neither resolves it. Copy the conflicting config folder(s) aside, run `kbagent sync pull --project ALIAS --theirs` (it overwrites every local change in the tree: keep a copy of any other unpushed edit too), re-apply the edit, run `kbagent sync diff --project ALIAS`, then `kbagent sync push --project ALIAS`. A skipped row carries the configuration's own error code *(since 1.4.0)*: `SYNC_CONFLICT` only when the configuration conflicted; `SYNC_LOCAL_FILE_CHANGED` (push again), `API_ERROR` after a 5xx (retry) and so on otherwise -- before, every such row said `SYNC_CONFLICT`. A new row under a new config folder whose create failed carries that create's code too (with `parent_path`), not `PARENT_CONFIG_NOT_TRACKED`. Before, the PUT had no precondition and such an edit was overwritten silently.
- **In a `syncWorkspaces` tree, a `SYNC_CONFLICT` on a shared SQL workspace is a real edit** *(since 1.4.0)*: the SQL Editor writes the workspace config only when a user saves the code (also its AI assistant); queries, sessions and table loads never do. Someone saved SQL after the diff read it -- resolve it like any other conflict.
- **A 412 is read back, and the "requested state" counts.** When the config then holds exactly what push sent (the configuration with its encrypted values as sent, name, description, and the enabled state when push sent one), the update counts as done: this is the case of a PUT whose answer was lost and that the transport repeated. It proves the state, not that this push wrote it. Without `version` in the listing push sends no precondition, as before.
- **Push reads a config's files once.** A `_config.yml` or companion file (`transform.sql`, `pyproject.toml`, ...) that changes while push reads it is not sent: `SYNC_LOCAL_FILE_CHANGED` in `errors[]` (exit 1), nothing written for that config. Run `sync push` again. Rows do the same *(since 1.4.0)*: a row's `_config.yml` is read once, a row file changed during the read is not created or updated (`SYNC_LOCAL_FILE_CHANGED` for that row), a row file edited during its create or update is not written over (`LOCAL_EDIT_DURING_PUSH`) and the row's baseline is the hash of the bytes push wrote or sent -- before, a new row's baseline was a fresh read after the write, so an edit saved in that moment was never pushed.
- **An edit saved during the update is kept.** Push then does not write the encrypted values and the id back into the folder; a `warnings[]` entry `code: LOCAL_EDIT_DURING_PUSH` names it, and the manifest records what was sent, so the newer content stays a local change for the next push (an edit of comments or formatting only has nothing to send and diffs clean). A file that had plain-text secrets still holds them (the warning says so). Before, the write-back replaced the edit with the version push had sent.
- **An edit saved right after push wrote the folder stays a local change.** The manifest baseline is the hash of the bytes push wrote (`_config.yml` and `pyproject.toml`), never a second read of the folder; the final stamp of a promote push uses the same record. Before, such an edit became the baseline and was never pushed. A comment-only edit still diffs clean (diff compares content).
- **Limits, not fixed:** an editor save that lands in the instant between push's last check and its write-back is overwritten (no file locking); the link backfill PUTs and data-app writes send no precondition; row writes send none either -- push checks the configuration's version before them instead (next sections but one). Two kbagent runs in one folder are now refused (`SYNC_DIRECTORY_BUSY`, next section).

## `sync pull` journals the folders it deletes

*(since 1.4.0)* (#827)

- **Pull saves the manifest before it deletes a folder.** A config or row the remote no longer lists is first dropped from `.keboola/manifest.json` and recorded under `pendingRemovals`, then its folder is deleted; the final save clears the record. Before, a pull killed between the delete and its final save left a manifest entry for a missing folder, and if the config or row was restored in the UI, the next `sync push --force` deleted it again.
- **A folder still listed under `pendingRemovals` is absent for `sync diff` / `sync push`** (with everything below it): never created, adopted, moved to or read as a new row.
- **The next pull finishes it first**, before it places any folder: it deletes the folder only while it is unchanged since the pull decided (same files, no symbolic link, no tracked config inside). Otherwise the folder is kept, reported in `warnings[]` (`PENDING_REMOVAL_KEPT`) and stays recorded: diff and push keep ignoring it and every pull checks it again, so a remotely deleted config is never re-created from it. Delete the folder, or move it out of the sync tree to keep its content. The same holds when pull itself finds a planned folder changed right before deleting it, and for a delete that fails (`PENDING_REMOVAL_FAILED`). A folder inside another planned folder goes with the outer one. A folder that became tracked again drops its record.
- **An older kbagent keeps `pendingRemovals` as an unknown key and ignores it, and that is a risk**: it reads a recorded folder as an untracked config. An older `sync push` then creates a copy of a config that was deleted remotely, or adopts and overwrites a restored one, from that folder. This also happens to a teammate who gets the manifest through git. Run the current version's `sync pull` before an older kbagent touches the tree.
- **A record with an unsafe path is never acted on.** An absolute or drive path, a `..` / `.` / empty segment, a tree that is not a branch tree of the manifest, a path that resolves outside its tree, or a row outside its configuration's rows folder: the record is dropped (`PENDING_REMOVAL_INVALID`) and nothing is deleted. A folder reached through a symbolic link is not deleted either, but keeps its record (`PENDING_REMOVAL_KEPT`). Pull also checks each folder again right before it deletes it -- an outer folder together with every recorded folder inside it, each against its own snapshot -- and keeps one that changed meanwhile. A recorded folder never hides a tracked config or row folder inside it. A recorded row folder follows its configuration when a pull renames or moves that configuration's folder. `sync pull --dry-run` lists the records it did not process (`PENDING_REMOVALS_NOT_PROCESSED`).
- **A folder is deleted in one step out of the tree.** Pull first renames it into `.keboola/removing/` and deletes it there. A delete that stops half-way (a permission error, a crash) therefore never leaves a partly deleted folder in the tree, which the next pull read as an edit and kept forever. What stays in `.keboola/removing/` (reported as `PENDING_REMOVAL_FAILED`) is outside the sync tree; the next pull deletes it. The folder carries a `.gitignore` of `*`, so nothing in it is committed. A quarantine pull cannot read is reported (`PENDING_REMOVAL_FAILED`); the pull goes on. Pull never uses a `.keboola` or `.keboola/removing` that is a symbolic link or resolves outside the project: then nothing is deleted, the folder stays recorded and every pull reports `PENDING_REMOVAL_FAILED`. A folder on another file system (a mount inside the tree) cannot be moved into `.keboola/removing/` either; it stays recorded the same way until the layout changes, so delete it yourself.
- **A dev-branch config promoted from a `main/` folder does not keep that folder.** When the production config is deleted remotely, a production pull deletes its folder although a promote entry (`push --branch DEV` from `main/`) points at it; the promote entry goes with the folder, and the dev-branch config stays as it is on the branch. Before, the folder was kept, its record dropped, and the next production push created the deleted config again. A promote entry never outlives the folder it reads from: also when the folder goes because its component is in `ignoredComponents`, and when a later pull finishes a removal that failed before. A removal that fails (the folder stays, recorded under `pendingRemovals`) drops the promote entry at once, so a `sync push --branch DEV --force` after you delete that folder yourself does not delete the dev-branch config.

## PR mode: PR-mode writes go to files, other writes warn `NOT_VIA_PR`

*(since vNEXT)* (#1065)

- **In a sync tree whose manifest has `prMode: true`, `flow schedule`, `flow update`, `config update`, `config row-create/row-update/row-delete` and `transformation edit` do not write to Keboola.** They write the local files of the open change (`kbagent change create`) and return `sink: "local"`, `production_unchanged: true`, `files_changed`. Production changes only after the pull request is merged and CI runs `sync push`. Do not report such a write as "done in Keboola".
- **On the base branch they are refused** with `USAGE_ERROR` (exit 2) naming `kbagent change create`. Create a change instead of retrying with `--direct`; `--direct --reason TEXT` is the direct write to production (logged to `.keboola/direct-writes.log`, `DIRECT_WRITE` warning) for an explicit user request only.
- (since vNEXT) PR mode refuses unsupported production CLI writes in config, flow and transformation (PR_MODE_PROJECT). **Other non-staged writes inside such a tree (also `http post/patch/delete`) writes to Keboola as before** and adds a top-level `NOT_VIA_PR` warning (`operation`, `object`, `directory`). Tell the user it skipped review. It is a guard rail, not a lock: `--direct` writes production, and so does any client that is not kbagent.
- **`sync` commands on a `change create` branch without a dev-branch link work on production** (the tree the PR-mode writes change); any other unlinked git branch is still refused with `sync branch-link`.
- **A PR-mode command never works from a remote-only object:** a config, row or flow the tree does not track is `NOT_FOUND` (merge its open Drift PR or `sync pull` first). `flow schedule` also reads production once and refuses with `CHANGE_REFUSED` (`details.schedule_ids`) when production already schedules the flow and the tree does not track that schedule, so a merge never creates a second schedule.
- **A dev-branch target is outside PR mode:** `--branch ID` / `branch use` writes to the dev branch as before, with a `NOT_VIA_PR` warning. `--direct` is destructive-class (`--deny-destructive` blocks it).
- **`change finish` refuses a plaintext `#` value in any commit of the change** (a commit made by hand), and a non-string value under a `#` key; it names commit, file and key path, never the value. Squash with `git reset --soft <base>` and finish again. `change delete` is destructive (`--dry-run` first) and refuses while a file that was already uncommitted at `change create` still is.
- **`kbagent serve` never writes the tree's files**, whatever directory the server runs in; for a project with the PR-mode marker (below) its PR-mode routes answer HTTP 409 `PR_MODE_PROJECT`.
- **Plaintext `#` secrets stay in the working tree until `change finish`**, which encrypts them before it commits. Never commit the sync tree by hand in PR mode.
- A tree without `prMode: true` (the default) behaves exactly as before. See `pr-mode-workflow.md`.

## PR mode: fixes from the live E2E run

*(since vNEXT)* (#1065)

- **`OWNERS.yml` and CODEOWNERS belong to a change.** `change create` / `finish` / `delete` treat `OWNERS.yml` of the sync directory and the one CODEOWNERS file GitHub honours (first of `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`) like the sync tree: the example `sync init --pr-mode` writes no longer makes `change create` refuse, and `change finish` commits it. `sync init --pr-mode` returns `next_step` saying to commit it. Editing either file adds `OWNERSHIP_FILES_CHANGED` (`change finish`, `sync plan`) and a "Changes who must review" line in the PR body and plan comment: tell the user the review rules change.
- **`change finish` regenerates CODEOWNERS from `OWNERS.yml`** (like `sync owners generate-codeowners`) and commits it, so a new config a `component` rule matches does not fail the PR's CODEOWNERS check; result key `codeowners`; an `OWNERS.yml` it cannot render is `CHANGE_REFUSED`, nothing committed.
- **`sync receipt prs` takes the PR author only from GitHub's API** (`gh pr view`, then `gh api .../commits/<sha>/pulls`); the merge commit gives only the title, so `by unknown` means the API did not answer (`PR_INFO_FALLBACK`, `prs[].source`). Titles and logins are cleaned and capped.
- **A no-op apply writes no receipt file** (`receipt.file_written: false`), so the workflow adds no state commit; Keboola's record is closed with `no_op: true` and starts the next apply's PR range.
- **`sync push` counts a config found by its `pending_creates` id in `adopted`, not `created`** (a narrower `created`; `adopted` is a new key). Diff / plan / `push --dry-run` show it as `adopt` only when that id is in Keboola at version 1; edited since -> a refused create (`SYNC_CONFLICT`, naming `sync pull`) in plan and dry run, as in the push; not in Keboola -> a create.
- **`config new` without `--push` adds no `NOT_VIA_PR`** (local files only).
- **The CLI `PR_MODE_PROJECT` envelope names the project** in `error.project` (was `""`), as the REST body does.

## PR-mode project marker: outside the tree a PR-mode write is `PR_MODE_PROJECT`

*(since vNEXT)* (#1065)

- **`sync init --pr-mode` also writes a marker on the project** (Storage branch metadata `KBC.kbagent.prMode` on the default branch: the repository as normalized `host/owner/repo`, the sync directory, when; `enabled_by` is always `kbagent`). The value is untrusted: one not in exactly that shape is an invalid marker (the project still counts as PR mode; nothing of it is shown). `sync pr-mode-status --project ALIAS` shows it; `sync init --adopt-existing --no-pr-mode` turns PR mode off and removes it (destructive-class).
- **Outside the marked tree** (another folder, a sync tree without `prMode: true`, another machine) **and over `kbagent serve`**, `flow schedule`, `flow update`, `config update`, `config row-create/row-update/row-delete` and `transformation edit` to production of a marked project are refused: `PR_MODE_PROJECT`, exit 1 (HTTP 409), `details.marker` names the repository. Clone it and make the change there with `kbagent change create`; `--direct --reason` (CLI only, explicit user request) still writes, with `DIRECT_WRITE` and no log file (the version comes back as a Drift PR). A dev-branch target and a `--dry-run` are not refused.
- **Every other write or destructive command of a marked project gets `NOT_VIA_PR`** (with `repo` and `sync_dir`), from any folder; over `kbagent serve` it is an entry in the `Kbagent-Warnings` header.
- **The marker never blocks on a failure:** it is read once per process (one GET, no retry, 5 s timeout, one in flight per project; `kbagent serve` re-reads it after 5 minutes, a failed read after 30 seconds). A failed read lets the write through; a PR-mode write then adds `PR_MODE_MARKER_UNKNOWN` (REST: a header warning). `config clone --target-project` and a REST body `project` / `target_project` are checked too. Reads never read the marker.
- **It is a guard rail, not security:** an older kbagent, the Keboola UI, the Storage API and any other client ignore it, and any write token can delete the entry.

## PR mode: closing a Drift PR rejects nothing unless it carries `kbagent-reject`

*(since vNEXT)* (#1065)

- **Rejecting a Drift PR is explicit:** add the label `kbagent-reject` FIRST, then close it without merging. Only the close starts `kbagent-drift-reject.yml` *(since vNEXT)*: before, the `labeled` event started a second run that failed with `SYNC_CONFLICT`; now a label added to an already closed Drift PR does nothing -- reopen it and close it again. `kbagent-drift-reject.yml` then posts a preview comment (`sync reconcile --pr N --dry-run`: configs, the version now, the version the PR was built from) and waits for the production environment's approval before `sync reconcile --pr N --yes` writes git back to Keboola. A plain close (duplicate, superseded, abandoned) changes nothing in Keboola.
- **`sync reconcile --pr N` refuses a Drift PR without the label** (`INVALID_ARGUMENT`). `sync drift --open-pr` creates the label in the repository.
- A preview that fails (a config refused, e.g. changed in Keboola since the PR was built) stops the rejection: nothing is written. Fix the cause, then re-run the workflow.

## One kbagent run at a time per sync directory: `SYNC_DIRECTORY_BUSY`

*(since 1.4.0)* (#827)

- **Every command that reads or writes a sync tree takes the directory's lock first** and holds it for its whole run: `sync init`, `pull` (also `--dry-run` and its auto-init), `push` (also `--dry-run`), `diff`, `status`, `branch-link`, `branch-unlink`, `branch-status`, `sync clone` (the source while it is copied, the target for the whole clone, also `--dry-run`; a source folder you cannot write, such as a read-only shared copy, is read without its lock and gets no `.keboola/lock/`, and the clone gets your write rights back (before, it copied the read-only modes and the push into it failed), but a source another run holds is still refused), `config new --output-dir` into a sync tree (with `--push` the lock is taken before the config is created in Keboola) and `config rename --directory` (before the remote rename). Before, two runs in one folder (a second push while the first ran, a pull during a push) silently undid each other's manifest and file changes.
- **A second run fails at once, writes nothing and creates nothing in Keboola:** `SYNC_DIRECTORY_BUSY`, exit 1, `error_type` `conflict`, `retryable: true`, `details.directory` and `details.lock_file`. **Wait for the other run to finish, then run the command again.** There is no waiting option. `--all-projects` reports a busy project as a failed project with the same code, `retryable` and `details`; the other projects run.
- **Never delete `.keboola/lock/`** to get past the error: the lock is an OS lock, not a marker file. A run that crashed or was killed releases it with its process, so a stale lock does not exist; deleting the file while a run holds it lets a third run in. The folder carries a `.gitignore` of `*` and is never committed.
- **The lock needs a local disk.** On a network drive (NFS, SMB) the OS lock may not exclude a run on another machine. A folder kbagent cannot create or lock (read-only disk, `.keboola/lock` that is a file or a link out of the project) is `CONFIG_ERROR`, exit 5, naming the lock file -- never `SYNC_DIRECTORY_BUSY`. **Every sync command needs write access to `.keboola/lock/`, the read-only ones too** (`status`, `diff`, `branch-status`, the source of `sync clone`): they take the lock there, and a run that cannot is refused rather than reading a tree another user's run may be rewriting. On a read-only checkout or mount, copy the tree to a writable place first.
- **`sync clone`:** the target must not be the source, inside it, or contain it (`CONFIG_ERROR`). A target that holds only `.keboola/lock/` (a clone that stopped before its copy) is still a fresh target; the source's lock folder is never copied. An existing target that is neither empty-but-locked nor a clone is refused before any lock folder is created in it.
- **`sync status` / `diff` / `push` / `branch-*` in a folder without `.keboola/`** stop with the missing-manifest error before they do anything, and leave nothing behind.
- **`config new --output-dir` / `config rename --directory` into a plain folder (no `.keboola/` when the command starts)** treat it as a plain folder for the whole command: no lock, no manifest read or written, the scaffold written flat (rename: no local folder rename). A first `sync pull` started into that folder at the same moment keeps its manifest intact, but the scaffold then sits flat in its tree: run `sync pull` before such a `config new`, not during it.

## `sync push` checks a configuration's version before it writes its rows

*(since 1.4.0)* (#827)

- **Row creates, updates and deletes take no `If-Match` in the Storage API**, so a change made in the Keboola UI to a configuration or its rows after the diff read it used to be overwritten silently. Push now reads the configuration right before its first row write and compares the version: the one `sync diff` read (`parent_remote_version` on every row change of `sync diff --json` / `push --dry-run`), or, for a configuration the same push updated, the version its own update answered. A configuration the push created is not checked; one an earlier push created (its answer was lost) and this push only found again is checked against the version it found.
- **Any doubt blocks the rows of that configuration:** a different version, an update that was confirmed only by reading the configuration back after a 412 (that proves its own fields, never its rows), a listing or read without a version, a 404 or a failed read. Each of its row changes gets an `errors[]` entry -- `SYNC_CONFLICT`, or the failed read's own code (`NOT_FOUND`, `API_ERROR`, ...) -- with `parent_config_id`; exit 1. Nothing is written for those rows: their files, their manifest entries, an adopted folder's registration all stay as they were, and no later step of the push writes that configuration. What the push already did for the configuration itself stays done.
- **What to do:** run `kbagent sync push --project ALIAS` again. Its diff reads the configuration's current version, so the check passes and the row is written; a row that was itself changed in Keboola then shows as a conflict and is not pushed (resolve that one like any other conflict). Do not run `sync pull --theirs` for a blocked row: it overwrites every local change.
- **The check narrows the window, it does not close it.** A UI edit between the check and the configuration's last row write is still overwritten, and that time is not bounded (many rows, HTTP retries). Rows are pushed grouped by configuration to keep it short. Only `If-Match` on the Storage row endpoints closes it (requested upstream).
- **A stack that reports no configuration version blocks every row write of that configuration** *(since 1.4.0)*: the `errors[]` entry says the stack "did not report a version" and that pushing again will not help. Current Keboola Storage always lists and returns `version`, so this should not happen: report it with the stack URL; the rows stay unwritten until the stack reports versions (a config-only change still pushes, without `If-Match`).
- **One extra read per configuration whose rows change.**

## `kbagent context <group>` prints one group

*(since 1.0.0)* (CLI-52, #791)

- **`kbagent --json context storage`** prints only the `storage` section: the commands with their options and the first paragraph of their help, then the notes for the group. A top-level command (`search`, `serve`) or a hidden alias (`mr`, `sl`) works too. `data.group` names the section, or is null without an argument. `data.context` holds the text as before.
- **An unknown group** is `INVALID_ARGUMENT` (exit 2), and the message lists the valid groups.
- **The command lists are generated from the command manifest**, so they always match `--help`. On 0.x, `kbagent context` takes no argument and prints the whole hand-written text.

## `branch create` on the `__env__` project succeeds without activating the branch

*(since 1.0.0)*

- **`branch create --project __env__`** (the headless project from
  `KBAGENT_PROJECT_FROM_ENV`) now exits 0 with the created branch,
  `activated: false`, and a top-level `warnings[]` entry `ACTIVE_BRANCH_NOT_STORED`
  whose `hint` is `--branch <id>`. Before, the branch was created, then storing it as
  the active branch failed: the command printed `status: error` and exited 5,
  although the branch existed. A retry created a second branch. Over `kbagent serve`,
  `POST /branches/__env__` answers 200 with the same warning in `Kbagent-Warnings`,
  whose hint there is `branch_id=<id>`.
- **An environment project has no active branch.** It lives only in memory, so pass
  `--branch <id>` (REST: `branch_id`) on every command that should use the branch.
- **`branch reset --project __env__`** exits 0 and changes nothing
  (`previous_branch_id: null`). Before, it was refused with exit 5.
- **`branch use --project __env__`** is refused with `CONFIG_ERROR` (exit 5) before any
  API call; the message names `--branch`. Before, it read the branch list first.
- **On an older version**, a failed `branch create` on `__env__` did create the branch:
  run `kbagent branch list --project __env__` and use its ID, never create it again.

## Deleting the last config of a pulled dev-branch folder is pushed

*(since 1.0.0)*

- **`sync pull --branch <dev>` then deleting the folder's only config** (or the last
  one left) and `sync push --branch <dev> --force` now deletes that config on the dev
  branch; a plain push lists it under `skipped_deletions`, and `sync diff` shows it
  `deleted`. Before, with no `_config.yml` left in `<dev>/`, push read `main/` instead
  (the promote path), returned `no_changes` with exit 0, and listed the config under
  `orphaned` with reason `tracked_on_other_branch` and a hint calling the synced branch
  "not the branch being synced". Deleting one of several configs always worked.
- **The folder decides, not its files**: a `<dev>/` folder that a pull of that branch
  created is the source while it is on disk, also when it is empty. So once `--force` has
  deleted the last config, the next `sync push --branch <dev>` reports `no_changes`
  instead of promoting `main/` onto the branch you just emptied. Without a `<dev>/`
  folder, push still promotes `main/`; an entry of the synced branch is then `orphaned`
  with a hint that says its folder was not read and names `sync pull --branch <dev>`.
- **On an older version**, keep one config directory in `<dev>/` and delete the config
  with `kbagent config delete --project <alias> --branch <dev> --component-id <component> --config-id <id>`, then `sync pull --branch <dev>`.

## A code edit after `sync push` created the config is pushed

*(since 0.100.4)*

- **`sync push` that CREATES a config** (a new local config, a promote push from `main/`
  to a dev branch, `sync clone`) now records the hashes of its code files (`transform.sql`,
  `transform.py`, `code.py`, `pyproject.toml`, `_description.md`) in the manifest, as
  `sync pull` does. Before, it recorded `_config.yml` only, so a later edit to one of those
  files diffed as unchanged: `sync diff` said "in sync", `sync push` said "No changes to
  push" with exit 0, and the remote kept the old code. An edit to `_config.yml` itself was
  always detected. The same gap let `sync pull --force` replace an edited code file with
  the remote code when the config had also changed remotely; that is now `SYNC_CONFLICT`.
- **On an older version**, run `kbagent sync pull` (with `--branch` for a dev branch) after
  every push that created a config, before you edit its code files. The pull records the
  missing hashes. `sync pull --branch <id>` writes the branch's configs to that branch's
  own folder (not `main/`), so edit the files there. If you already edited code files after
  such a push, copy them aside first: a pull that takes a remote change overwrites them.

## Deleting `is_disabled: true` re-enables a config on `sync push`

*(since 1.0.0)*

- **Re-enable by deleting the line.** `sync pull` writes `is_disabled: true` into the
  `_config.yml` of a disabled config or row and writes no key for an enabled one. Delete
  that line and run `sync push`: the config (or row) is enabled on the remote. Before, push
  read a missing key as "leave the remote alone", reported `updated`, changed nothing, and
  `sync diff` then said "in sync" while the config stayed disabled. `is_disabled: false`
  still works on every version.
- **How push knows.** The manifest records which pulled or pushed file had the line. A
  missing key re-enables only when that file had it. A config disabled in the UI is never
  enabled by an unrelated push.
- **After upgrading, run `sync pull` once before you re-enable by deleting the line.** A
  tree pulled with an older version has no record. Delete the line and push before any
  pull, and push leaves the remote alone: the config stays disabled and `sync diff` then
  says "in sync". A plain pull of the unedited file records it; or write
  `is_disabled: false` instead of deleting the line, which works on every version.
- **A plain `sync pull` keeps the deleted line deleted** (the config is locally modified),
  and the next push still re-enables. If the config was re-enabled in the UI meanwhile,
  diff shows nothing to push; if it was also changed there in another way, diff shows a
  conflict and push sends nothing.
- **`pyproject.toml` follows a rename and a create.** After `sync push` renames a Python
  transformation or custom Python app, or creates one, or `sync clone` copies one, the
  file's `[project] name` (and an app's `[tool.keboola] config_id`) are the values a pull
  would write. Nothing else in the file changes. A promote push (`push --branch <dev>`
  from `main/`) never writes the dev config id into `main/`.

## Sync treats a config's companion files as one set; a new config's rows go up with it

*(since 1.0.0)*

- **A companion file the remote no longer has is removed by `sync pull`.** When the
  description or the package list is cleared remotely (in the UI), pull now deletes
  `_description.md` / `pyproject.toml`. Before, it left the old file, `sync diff` said
  "in sync", and the next `sync push` of any edit to that config sent the old value back.
  A tree an older pull left in that state is repaired by the next `sync pull`, also when
  the remote has not changed since. Pull deletes only a file it can prove unchanged since
  the last sync: an edited file keeps the config `skipped` (its old baseline too, so
  `sync diff` shows the conflict), and a file pull cannot judge (a config created by a push
  that stopped half-way, an adopted directory) or one edited while pull runs is kept, with
  a `COMPANION_KEPT` entry in `warnings[]`. While that file exists, `sync diff` lists the
  config as a `conflict` and `sync push` never sends it: delete the file to accept the
  remote's cleared value, or run `sync pull --theirs`.
- **A new companion file is a local change.** Creating `_description.md` for a config
  pulled with an empty description (or any companion file that was not there at pull
  time) now shows as `modified` and `sync push` sends it. Deleting one shows as
  `modified` too and clears the value. The manifest records the companion set as
  `pull_extra_hashes` plus `pull_extra_hashes_version: 1`; older kbagent versions read
  such a manifest without any phantom change.
- **Only the files the component uses count**: `_description.md` for every config,
  plus `transform.sql` (SQL transformations), `transform.py` + `pyproject.toml` (Python
  transformations), `code.py` + `pyproject.toml` (custom Python apps). Any other of those
  file names in a config folder (a `code.py` beside an extractor, `transform.py` renamed
  to `code.py`) is never pushed, compared or deleted; `sync diff` and `sync push` (also
  with nothing to push, and `--dry-run`) report it as an `UNOWNED_COMPANION` entry in the
  top-level `warnings[]` (`--json`) or a warning line on stderr; with `--all-projects`
  each entry names its `project`.
- **Empty versus deleted:** a companion file always wins over the same value inline, so an
  empty `_description.md`, `code.py`, `transform.sql` or `transform.py` sends an empty
  value. `pyproject.toml` is read as TOML: its `[project].dependencies` list is the package
  list (`dependencies = []` is an empty one, a one-line list works). A file that states no
  such list -- no key, a Poetry-only file, not valid TOML -- never decides the packages:
  the inline `packages` apply, else push keeps the packages the remote config has (exactly,
  also a value an older kbagent wrote without escaping its quotes); a new config in that
  state is refused with `COMPANION_UNREADABLE` (`push --dry-run` and `clone --dry-run`
  print the same error with its remedy and count planned, refused and executable configs
  separately, also per project with `--all-projects`; the rows of a refused new config are
  refused too, as the real push skips them), as is an update whose remote cannot be read.
  `sync diff` reports a file that is not valid TOML (`COMPANION_UNREADABLE` warning). A deleted companion sends the value inline in
  `_config.yml` (pull writes `description: ''` and `packages: []` there when they are
  empty), or none. After a push that cleared the
  description, `_config.yml` has the `description: ''` line a fresh pull writes.
- **`_config.yml` deleted while an edited `transform.sql` (or another companion) is kept**
  is a local change: `sync pull` no longer re-creates the folder over it (reported
  `skipped`). Delete the whole folder, or use `--theirs`, to take the remote.
- **Changing `_keboola.component_id` in a tracked folder is refused** by `sync diff` and
  `sync push` (`CONFIG_ERROR`, exit 5). Restore it, or move the files to a new folder
  without `_keboola.config_id` to create a config of the other component.
- **A new config authored with `rows/` is created with its rows in one `sync push`**
  (production and `--branch`). Before, push created the config alone and reported success;
  a second push created the rows. `sync diff` and `push --dry-run` list those rows as
  `added` with `parent_path` (the folder) and an empty `parent_config_id`. When the config
  create fails, its rows fail with `PARENT_CONFIG_NOT_TRACKED`; when a row create fails or
  the push stops half-way, the next push creates only what is missing -- also when a row
  file carries a row id copied from another config (a copied id is never taken as the
  row's identity: on `--branch` the row is linked to its production row by its folder once
  production creates it). A row push creates now carries its
  `_keboola.row_id` in its file, as a pull writes it (not on `--branch` from `main/`), so a
  later `sync pull` finds it by id instead of writing a second copy. A create whose response was lost (the
  server created it, kbagent never saw the id) can still be created twice; check the
  remote before re-running after a network failure. (Not since 1.3.0: see "`sync push`
  does not create a config or row twice after a lost answer".)
- **Rows under a folder adopted by its config id** (no manifest entry, the file carries an
  existing config id) are compared by row id. A row that differs from the remote, or a
  remote row with no file, is a `conflict` -- never an update or a delete, because nothing
  records which side changed it. A row file carrying an id the remote no longer has is
  `remote_deleted`: push never creates it again, also after the adopted config was
  registered (its rows are registered with it, that one included). Two row folders of one
  config carrying the same row id (a copied row folder) are both a `conflict` naming both
  folders, and push creates neither. Delete every folder that is not that row: the one left
  with the row id IS the row (compared by id, `remote_deleted` when the remote lost it) and
  is never created again. To keep a copy as a NEW row, remove the `row_id` line from its
  `_config.yml` instead. This holds for a tracked row folder too: while two folders stand
  for one row id, both are a conflict, push updates and deletes neither, and the row is
  never inferred deleted. Any row folder that alone carries the id of a row the config has
  (on the remote, in the manifest, or recorded when the config was adopted) is that row --
  a moved or renamed row folder included. At a new path it has no proven baseline, so a
  difference is a conflict until `sync pull`, which tracks the row at its new path (keeping
  a local edit, which then pushes normally); when the remote deleted that row, pull removes
  the moved folder if it is unedited and keeps and reports it otherwise. When the remote
  deletes the whole CONFIG, pull keeps its folder (reported `skipped`) if any row folder in
  it holds work: an edited row at any path, moved ones included, a row folder no tracked
  row stands for (a new row), or several folders carrying one row's id. Another config's
  folder nested inside it is that config's, not this one's work: it is judged (and kept or
  removed) on its own. An outer config holding a nested one that stays is kept whole and
  reported `skipped`; a later pull removes it once the nested config is gone -- also when
  the nested config is reached through a link (`alias -> parent/child`). A config folder
  that is a symbolic link, or that contains one anywhere, is never traversed or deleted
  -- it is reported `skipped` instead, also under `--theirs`: kbagent does not decide what
  a folder owns through links. Containment is judged by the filesystem, so it holds on
  case-insensitive ones. What is kept is decided for every config before anything is
  deleted, so the manifest order never changes the outcome. A new row (no row id) under such a config is created
  when the config itself equals the remote; otherwise run `sync pull` first. Pushing the
  adopted config registers its rows, so a later push never creates them a second time.
- **A flow, orchestration or schedule created in the same push as a row it selects**
  (typical for `sync clone`) keeps `link_pending` in the manifest while that row is
  missing (also a new row under an existing config whose create failed), and the push that
  creates the row also sets `configRowIds` -- no edit needed.
  The same applies after a push that stopped before the links were set. That later push
  reads the config from the remote and rewrites only its references (a change made in the
  UI since survives); `sync diff` then shows the rewrite as a remote change unless the local
  file was in sync, in which case the file is updated too.
  A row created by an earlier push and deleted on the remote since is not a resolved
  target: the reference stays pending (`LINK_UNRESOLVED`) instead of naming the deleted id.
  The finishing push works from the references the REMOTE config holds: a link changed in
  the UI since is kept, one repaired in the UI clears `link_pending` without a write, and
  every config it is about to name is read first -- one that is gone or cannot be read
  (a 5xx) is never written; the link stays pending and the push reports it
  (`change_type: link_target`) -- once per push, not again for each link that names it.
  A row the selected config has on the target is never remapped, also not when an
  earlier create recorded that id as a placeholder.
- **A new config folder whose `_config.yml` carries an id nothing tracks** (a
  placeholder, e.g. `config_id: ex-ref`) is created as before, and now a flow created
  in the same push that selects it by that id -- and its rows by the `row_id`s in its
  row files -- is linked to the new config and rows. Those row ids count only under the
  new config: a flow that selects the ORIGINAL config's row by a copied id keeps it. A
  folder copied from a tracked config (its id is still tracked) is no placeholder, nor is
  one carrying the placeholder a config was already created from. Two new folders
  carrying the same free id link neither (`PLACEHOLDER_AMBIGUOUS` warning). A
  transformation's link to a variables config that exists on the target, or to a
  placeholder already created, is never re-pointed to the one variables config the push
  created; only an id nobody claims is -- a placeholder whose create failed keeps its
  links and stays `link_pending` (also when its folder is untracked), and the retry binds
  them. An explicit `variables_values_id` is never re-pointed to another row of the new
  variables config either: when its own row failed to create (or several rows carry it),
  it is left as it is, pending, until that row exists. Row ids work the same way under their config: a row
  folder carrying the id a row was already created from is a new row of its own, and two
  new row folders carrying one id under one config link neither (`PLACEHOLDER_AMBIGUOUS`).
  That decision is recorded on the config (`ambiguous_row_placeholders`): when one of
  the rows fails to create, the retry does not make the other the row by default -- the
  link stays pending and every push warns until no row file carries the id any more.
  When the fallback chose the variables config but the values row failed to create, the
  choice is recorded on the transformation (`fallback_links`) and the push that creates
  the row finishes the link -- unless the chosen config is gone or cannot be read by
  then (also after a `sync pull` dropped that config's entry): nothing is written, the
  link stays pending and the record is kept. An ambiguous
  row id is never resolved through that fallback either. A recorded choice is read only
  while the transformation on the remote still names the id it was recorded for
  *(since 1.3.0)*: after the link was repaired in the UI, a choice whose config was deleted since
  no longer gives a `LINK_UNRESOLVED` error (exit 1) for a link that no longer exists.
- **A transformation created in the same push as its variables values row or shared-code
  row** keeps `link_pending` the same way while that row is missing: the push that creates
  the row also sets `variables_values_id` / `shared_code_row_ids` and the `{{<row id>}}`
  placeholders -- before, the transformation kept the reference ids for good.
- **`sync pull --force` finds a moved row by its id** before it checks for conflicts: a
  row folder moved to another name and edited, whose remote row was edited too, is
  `SYNC_CONFLICT` -- before, the check looked only at the old folder and missed it.

## `sync push --force` never deletes a remote change; rows added in the UI are reported

*(since 1.0.0)*

- **A local delete is three-way.** A config or row folder you deleted is `deleted` only
  while the remote still equals the baseline of the last pull of that branch. Edited,
  renamed or disabled in the UI since -- or, for a config, any of its rows edited, added or
  deleted -- it is a `conflict`, and so is a delete with no trustworthy baseline recorded.
  `push --force` never deletes a conflict. Before, `push --force` deleted the config (or
  row) and the remote edit with it. The conflict's `details` start with `Cannot delete
  <component>/<config>[/rows/<row>] on branch <target>` and say the next step: `kbagent sync
  pull` (`--branch <id>` for a dev branch), review the restored files, delete them again,
  `sync push --force`. `sync push` (also `--dry-run`, with or without `--force`) lists every
  delete it refuses under `refused_deletions[]` (`component_id`, `config_id`,
  `parent_config_id`/`is_row` for a row, `path`, `message` = that text), and human mode
  prints the message; the change itself carries `refused_delete: true`.
- **A config delete covers its rows.** Push sends one DELETE for the config and none for its
  rows; the config change lists them as `covered_rows` (in `--dry-run` `changes`,
  `skipped_deletions` and `pushed_details`), and `--dry-run` `summary.deleted` counts the
  config once. Before, each row DELETE answered 404 after the config was gone, landed in
  `errors[]` and a successful push exited 1. A failed or timed-out config DELETE deletes no
  row and keeps the manifest entry: run the same `push --force` again.
- **`remote_only_rows[]`** (new `--json` key of `sync diff`, beside `remote_only[]`, with a
  `summary.remote_only_rows` count): rows added on the remote under a config the tree
  tracks, each `{component_id, parent_config_id, row_id, row_name}`. Before, such a row was
  invisible to `sync diff`. It is not a `changes[]` item (no new `change_type`); `sync pull`
  fetches it and push never creates or deletes it. `sync pull` `details[]` now has a record
  for every row file it writes (`action` `new` or `updated`, with `row_id`). Under a folder
  that carries a config id but has no manifest entry (adopted), a remote row no local row
  folder carries is listed here too -- before, it was a `conflict` (push never deleted it
  either way).
- **`summary.unchanged` of `sync diff` changed meaning.** It is now the number of local
  configs (tracked and adopted folders) with no config-level change -- a config whose only
  changes are in its rows counts as unchanged, and a config delete or `deleted` conflict
  is not a local config. Before, it was the local config count minus every `added`,
  `modified`, `remote_modified` and `conflict` change (rows included) and each
  `remote_deleted` config, so row changes
  lowered it and it could go negative. Count row changes from `changes[]` (`is_row`).
- **A retarget keeps production's deleted-row record.** After `sync pull --branch <dev>` and
  a production pull, `deleted_rows` is back on the config entry, so a later promote push
  still lists the rows production deleted as deletions.
- **After `sync pull --branch <dev>`, a plain `sync pull` no longer leaves a deleted row
  behind.** The bookkeeping of `main/`'s rows is kept in the manifest's branch metadata
  (`retired_rows`), so a row production deleted meanwhile is removed (or kept and reported
  when edited). Before, its folder stayed with no manifest entry and the next `sync push`
  created the row again. A row still on the remote keeps the old rule: an edited one is kept
  with an unknown base and is a `conflict`. A record is dropped once its config is in no
  manifest entry and no row folder on disk carries its row ids.
- **A promote push (`sync push --branch <dev>` reading `main/`) sees the rows production
  deleted.** A dev row whose production copy a pull removed is `deleted`
  (`skipped_deletions` without `--force`, three-way with it -- `conflict` when the dev row
  changed or no baseline is recorded), also after a promote push of the config itself
  recorded its dev-branch entry. The config entry records these rows under `deleted_rows`.
  A dev row `main/` never had is in `remote_only_rows[]`. Before, the diff was silent about
  both.
- **Ignoring a component keeps local work** (#927). `sync pull` after a component is added to
  `ignoredComponents` deletes only folders it can prove unchanged. An edited folder, or one
  with a file that has no baseline (an adopted config, a row without a hash -- also when
  the config's own `_config.yml` is gone or the row folder was moved), is kept with its
  manifest entry and reported
  `skipped` (reason names the component), also with `--force` and `--theirs`. Before, the
  folders were deleted with the unpushed edits. After un-ignoring, the kept folder diffs
  against its old baseline (`modified`, or `conflict` when the remote changed meanwhile).
  `keboola.sandboxes` in `ignoredComponents` follows this rule too; only a shared SQL
  workspace dropped because `syncWorkspaces` is off keeps the CLI-25 rule (`--theirs`
  deletes it).
- **A row file without a recorded hash is never deleted by a pull** (a push stopped between
  creating a row and saving its baseline leaves one): not when its config is deleted on the
  remote or its component ignored (also after the row folder was moved), and not when the
  remote deleted the row itself -- then it is kept, reported `skipped`, and `sync diff`
  lists it `remote_deleted`, so push never creates it again. Delete the folder yourself (or
  run `sync pull --theirs`, except under an ignored component) to drop it.
- **A config DELETE is conditional** *(since 1.3.0)*. `sync push --force` sends the config
  version it read as `If-Match`. The Storage API deletes the config only while it is still
  at that version; an edit of the config or of one of its rows raises the version. An edit
  made in the UI after push read the config gives an `errors[]` entry with `SYNC_CONFLICT`
  (exit 1): the config stays, with the edit and with its manifest entry. Run
  `kbagent sync pull`, review the files, delete them again and push. A `deleted` config
  change of `sync diff` carries that version as `remote_version`. On 1.0.0 to the last
  version before this one, kbagent sent the DELETE with no precondition, so such an edit
  was deleted with the config: there, check `sync diff` right before `sync push --force`.
  The text of those versions said that the Storage API has no conditional delete. That was
  wrong.
- **Limits, not fixed:** an edit that changes ONLY an encrypted value (`KBC::...`) is
  invisible to the comparison, so such a config is still `deleted`; and the Storage API has
  no precondition for a ROW delete, so a UI edit of a row made between the read and the
  DELETE of that row is not protected (a row deleted together with its config is). Check
  `sync diff` right before a `sync push --force` that deletes single rows.
- **On an older version**: run `kbagent sync pull` before every `sync push --force`, and
  `sync diff` after it; check the UI for rows added since the last pull; copy edited
  folders aside before adding their component to `ignoredComponents`.

## `sync push --branch <dev>` from `main/` no longer changes what production sees

*(since 1.0.0)*

- **The promote push** (`sync push --branch <dev>` with no `<dev>/` folder, so kbagent
  reads `main/`) now records what it wrote under the dev branch only. A dev branch made
  from production holds the same config ids, and before, the push re-stamped the
  production entry with the dev state: `sync diff` on production then called your
  un-promoted edit a remote change, `sync push` refused it, and the `sync pull` it
  recommended overwrote the edit in `main/`. Now production `sync diff` keeps showing the
  edit as a local `modified` change until you push it to production, and `sync pull`
  keeps it.
- **A row added in `main/` and pushed to the dev branch** is recorded for the dev branch.
  Before, production recorded it, and the next production `sync pull` deleted the new row
  folder.
- **A promote push never writes a dev config id into `main/`**, neither when it creates
  the config on the dev branch nor when it updates it later. The dev branch's record
  of the folder (`promoted_from` in `.keboola/manifest.json`) maps it to the dev id. A
  production config the dev branch lacks is created there with its rows (before, every
  row failed) and its `main/_config.yml` keeps the PRODUCTION id; before, the push wrote
  the dev id into it and the next production `sync pull` renamed the folder to
  `<name>-<id>`. A config authored in `main/` keeps no id at all, so a plain `sync push`
  later creates it in production as a new config (before, production `sync diff` called
  the folder an orphan and suggested deleting it).
- **Every promote push rewrites references to the dev ids** -- a flow's or
  orchestration's task `configId` and its `configRowIds` (mapped to the rows created
  on the dev branch), a schedule's target, a data app's `parameters.id` (the dev
  branch's own app), a
  transformation's `variables_id` / `variables_values_id` / `shared_code_id` /
  `shared_code_row_ids` and its `{{<row id>}}` placeholders -- for every config the
  promote pushes created on the dev branch, on creates and on later updates alike, all
  in one payload. Before, they kept the production ids, which do not exist there, and a
  later edit sent the production ids again. Only the dev branch's copy changes; the
  `main/` files keep the production ids. A config sent while a config it references
  was not created yet stays pending in the manifest (`rebind_pending` lists the missing
  references) until every one exists on the dev branch -- also when the push dies, the
  final rewrite fails, a create fails, or the config is edited again meanwhile; a
  reference leaves the list once it is rewritten. A task's config and the rows it selects
  (likewise a shared-code or variables link and its rows) switch to the dev ids together,
  only once all of them exist there (for a config the dev branch holds under the
  production id, kbagent reads which rows its dev copy holds only while it rewrites that
  dev copy; a row it selects that is neither there nor mapped, or rows it cannot read,
  keep the reference pending. A payload built from the `main/` files maps its rows
  through the row map alone). A dev config or row deleted on the dev branch is never
  used as a target: a reference to it stays pending in its production form. The next promote push then reads that config
  from the dev branch, rewrites only those references and sends only its configuration,
  so its name, description, enabled state and any other change made there are kept. A
  config deleted there, or of a component you have since added to `ignoredComponents`,
  is dropped from the rewrite.
- **A promote push reads the dev copy of every config it maps a reference to**
  *(since 1.3.0)*. A dev config or row that someone deleted on the dev branch is found also
  when no change of the diff names it (its local folder is gone too): the reference stays
  in its production form and pending. Before, such a reference was rewritten to the deleted
  dev row id. A reference to a config that the dev branch held under the production id and
  that was deleted there also stays pending when it selects no rows. Before, the pending
  record was dropped. This costs at least one read per referenced dev config and push.
- **A config created in `main/` and promoted** is no longer reported `removed` by the next
  production `sync pull`, which used to delete its folder. Pull keeps the folder and keeps
  the dev-branch record, and moves the record with the folder when production renames
  the config, so the next promote updates that dev config instead of creating another
  one. Its new rows are pushed by the second promote push, like on production. A row
  added on production to a config already promoted (and pulled into `main/`) is created
  under the dev copy with its production row id recorded, so a flow or other reference
  that selects it switches to the new dev row in the same push. Rows promoted before
  production created them are linked to their production ids when production does, so
  a reference to such a production row maps to the dev row that already exists. An edit to
  it after the promote is `modified`, not `modified` plus `conflict`. Production
  `sync diff` lists the record under `orphaned` with reason `promoted_from_this_tree`
  (nothing to do). Human output folds these records into one "nothing to do" line,
  but `--json` of diff and push keeps each one in `orphaned[]`, and `sync diff`
  counts it in `summary.orphaned` (since 1.0.0); its `reason` tells it apart from a config of
  another branch's tree, which needs a `sync pull`. A pull of any branch keeps the dev-branch record of a component you
  add to `ignoredComponents` as it is (diff and push skip it while it is ignored), so
  after you remove the ignore and pull, the next promote updates that dev config again.
  Before, the pull dropped the record and the promote created a second config there.
  The ignored production pull still removes the component's `main/` folders, so an
  edit that only lived there is gone after you un-ignore and pull. A record left
  without its production id by a push that died right after creating the config is
  linked by the next push, also one with nothing else to send. A `sync pull --branch
  <dev>` keeps a pending rewrite, so the next `sync push --branch <dev>` (now from the
  dev branch's own tree) still finishes it; the rewritten ids then show as a remote
  change for the next pull. When a promote push cannot save the manifest right after a
  create, its error names the dev config and the recovery: `kbagent sync pull --branch
  <dev>`, which tracks it in the dev branch's own tree (a plain retry would create it
  again). `sync status` reads a promoted config from `main/` instead of calling it
  deleted. A row folder that names a row id the manifest lost is adopted by pull under
  its tracked config too; when it differs from the remote it is a conflict, never a new
  row. A promoted config whose record still points at `main/` after a `sync pull
  --branch <dev>` left it out (its component was ignored then) is listed under
  `orphaned` with reason `promoted_from_other_tree` by a push from `dev/`; even `--force`
  never deletes it. Before, it read as deleted and `--force` deleted it on the branch.
- **Deleting a promoted folder from `main/`** is a local delete for the dev branch:
  `sync push --branch <dev>` lists it under `skipped_deletions`, and
  `sync push --force --branch <dev>` deletes the dev config only. Production is untouched.
- **A push that dies after creating a config or row** (a killed process, a crash) does not
  create it again on the retry: the manifest is saved right after every create, before
  anything else, and every save is atomic (a temp file renamed over the manifest, never
  a half-written one). When that save fails (permissions, full disk), push stops at once
  with `CONFIG_ERROR` (exit 5) naming the config it created; fix the cause before the
  next push. The manifest keeps an existing file's mode; a new one gets the mode a
  normal file write gives under your umask. A create whose response was lost (the
  server created it, kbagent never saw the id) can still be created twice. (Not since
  1.3.0: see "`sync push` does not create a config or row twice after a lost answer".)
- **`sync pull` reads only the records of the branch it pulls.** After
  `sync pull --branch <dev>`, a plain `sync pull` no longer judges `main/` by the dev
  branch's baselines (a false "locally modified") and no longer reuses a folder name the
  dev branch renamed (it left the old folder as a copy that `sync push` created again in
  production). It writes each config, and each row, into the folder whose `_config.yml`
  carries its id. A config folder that differs from production then has no baseline: pull
  keeps it (`skipped`) and `sync diff` calls it a `conflict`, as for any file with a
  config id and no manifest entry. A row file that differs is kept too (`skipped`, reason
  "row locally modified, not tracked in the manifest") with an unknown base: pull cannot
  tell a stale file from an edited one, so `sync diff` calls the row a `conflict`,
  `sync push` neither sends nor deletes it (so it can never overwrite a change made in
  the UI; deleting the row folder locally is a conflict too, also with `--force`), and a
  later pull never deletes it -- not when the row is deleted remotely, and not the
  config folder holding it when the whole config is deleted remotely. Only
  `sync pull --theirs`, or a pull that finds the file equal to the remote, resolves it. An id carried by two folders is adopted by neither: pull
  leaves both alone and adds a `warnings[]` entry (`ambiguous_config_id` /
  `ambiguous_row_id`).
- **`sync pull` never writes a new config or row into a folder that already belongs to
  another one** -- a tracked config, a promoted folder, a folder carrying an id, or a
  config authored locally and never pushed -- whatever order the remote lists them in.
  Before, a new remote config named like an existing one could be written into that
  folder. The new one gets a `<name>-<id>` folder (`<name>-<id>-2`, ... when that one is
  taken too).
  - *(updated 1.2.0, CLI-54)* In 1.0.0 to 1.1.0, every `sync pull` moved such a
    `<name>-<id>` folder to `<name>-<id>-2` and back, and changed its path in the
    manifest. The config did not change. Now the folder stays where it is. A folder left
    at `<name>-<id>-2` moves back to `<name>-<id>` once, on the next pull.
- **`sync pull --branch <other dev>` keeps the record of a promote to another dev
  branch**, so the next `sync push --branch <dev>` still updates the config it created
  there. Before, pulling a third branch dropped it and the next promote created the
  config again.
- **On an older version**, do not edit in `main/` and promote with `--branch` while you
  also push the same configs to production. Run `sync pull --branch <dev>` once and work
  in the `<dev>/` folder instead. If production `sync diff` shows `remote_modified` for a
  config you only promoted, do not run `sync pull`: copy the folder aside first.

## Config folder is the configuration's `folder` field, not the `KBC.configuration.folderName` metadata key

*(since 1.0.0)* (DMD-2348)

- **`config set-folder`** (and `POST /configs/{project}/{component_id}/{config_id}/folder`
  over `kbagent serve`) writes the configuration's `folder` field with a config PUT. The
  Storage API trims the name, rejects one over 400 characters (HTTP 400), stores an empty one
  as "no folder", and creates no configuration version. The `--json` result has `folder`
  (the folder as stored, `""` when cleared). The new `configuration` key holds
  `{id, name, folder}` from the PUT response. The keys `key`, `value` and `result` are
  removed in 1.0.0 (see "Keys removed from `--json` output in 1.0.0").
- **`config list`** reads `folder` from the components listing it already fetches. The
  `search/component-configurations` call (and the `dev-branches` lookup it needed) is gone,
  so one project costs one request instead of three.
- **`sync pull`** reads the folder the same way and stores it in the manifest under the old
  key name `KBC.configuration.folderName`, so existing trees and scaffolds keep working.
  When the listing carries no `folder` field at all (a stack without it), pull keeps each
  config's folder from the previous pull and reports `folder_lookup_failed: true`.
- **`sync push` / `sync clone`** send the manifest folder as the create POST's `folder`
  field. They no longer POST `KBC.configuration.folderName` to the metadata API; other
  `KBC.*` manifest keys still go there. Only the create path carries the folder: a plain
  push does not change the folder of an existing config, and `config clone` (server-side
  copy) does not copy it -- use `config set-folder` for both.
- Do not write `KBC.configuration.folderName` with `config set-metadata` any more. The
  metadata API keeps working for that key server-side (the `folder` column mirrors it),
  but first-party clients no longer read or write it.
- **Stack requirement:** the field comes with keboola/connection DMD-2347. A stack
  without it accepts and ignores the `folder` param, so kbagent checks the response:
  `config set-folder` fails with `FEATURE_NOT_ENABLED` (exit 5; HTTP 400 over
  `kbagent serve`) and changes nothing, `sync push` / `sync clone` still create the
  config but add a `folder_not_supported` entry to `warnings[]` (with `config_id` and
  `folder`), `sync pull` keeps the previous folders (`folder_lookup_failed: true`), and
  `config list` shows every folder as `""`. kbagent never falls back to the metadata key.
- `config set-folder --json` no longer returns the metadata entry (`id` of the metadata
  entry, `provider`, `timestamp`) because no metadata is written. Read `configuration.id`
  for the configuration id.

## One JSON document for every exit, root flags after the subcommand, `-h`, repeated options

*(since 1.0.0)* (CLI-44, #791)

- **The `--json` envelope has `schema_version` and, on success, `exit_code`.** Success: `{"status": "ok", "schema_version": "1.0", "exit_code": N, "targets"?, "warnings"?, "data"}`. Error: `{"status": "error", "schema_version": "1.0", "targets"?, "warnings"?, "error"}`, with no `exit_code`. `exit_code` equals the process exit code. `status: "ok"` with a non-zero `exit_code` is a negative answer (`flow validate`, `auth status`, `permissions check`, `data-app validate-repo`) or a failed item of a command that processes several items.
- **stdout holds one JSON document for every exit code under `--json`.** A malformed command line (unknown option, missing required option) and a bare group (`kbagent --json storage`) give `USAGE_ERROR`, exit 2. A bad option value (wrong type, a value not in the allowed list, a value the command refuses) gives `INVALID_ARGUMENT`, exit 2, naming the option. A crash gives `INTERNAL_ERROR`, exit 1, with the traceback on stderr. Ctrl+C gives `INTERRUPTED` (exit 130). A crash after the success envelope is written leaves that envelope as the only document. A `--stream` command (`agent run --stream`, `agent test --stream`) keeps stdout NDJSON: an interrupt or crash after its first line adds one line `{"event": "error", "data": {"code": "INTERRUPTED"|"INTERNAL_ERROR", "message"}}`. Before, stdout was empty or held help text.
- **A bare group exits 2 with its help on stderr**, also in human mode (before: exit 0 and no output). `kbagent --json` without a command does the same. A command that needs arguments and gets none (`kbagent search`) prints its help on stderr, not on stdout.
- **`--json`/`-j`, `--deny-writes` and `--deny-destructive` also work after the subcommand:** `kbagent project list --json`. Before, that was a usage error (`kbagent version --json` exited 2). kbagent does not rewrite the command line, so an option value `--json` (`--description --json`) stays a value. For 0.x installs, keep these flags before the subcommand.
- **`-h` works as `--help`.**
- **A single-value option given twice:** a write, destructive or admin command refuses it with `USAGE_ERROR` (exit 2) that names the option, so `storage delete-bucket --project x ... --project test` no longer acts on `test`. Read commands use the last value and add a `REPEATED_OPTION` entry (with `options`) to `warnings[]` (stderr in human mode). A flag without a `--no-` form (`--yes`) given twice is not reported.

## `auth login` notices on stderr, `--no-open`, one headline for multi-item commands, environment variables in `--help`

*(since 1.0.0)* (CLI-50, #791)

- **`auth login` prints its notices on stderr in every mode.** The device-login panel (verification URL and user code), the wait and fallback notices, the `auth register-projects` hint and the picker question go to stderr. The login result stays on stdout. Before, human mode printed the notices on stdout. Capture `2>&1` when you relay the URL and code.
- **`auth login --no-open`** uses the device-code flow and opens nothing; the result has `method: "device"` and `fallback_reason: "--no-open is set."`. Without it, `auth login` opens the browser as before, also under `--json` and without a terminal (an exception to the rule that a command opens no browser there). A foreground `--json auth login` blocks until the user approves in the browser (or on the device page with `--no-open`), so run it in a background shell and check `kbagent --json auth status`.
- **A command that processes several items ends its human output with one headline** on stdout, after the result (notices, hints and panels go to stderr): `Success: ...` or `Failed: N of M <noun>. ...` (the bulk `storage` deletes, `storage file-tag`, `storage describe-batch` and `describe-migrate`, `job terminate`, `sync push`/`clone` and the `--all-projects` runs, `org setup`, `project refresh`, bulk `project invite`, `workspace gc`, `flow schedule-remove`, `semantic-layer build`/`import`/`promote`/`edit metric`, `auth register-projects`, `token list --with-last-used`, `config detail` with several `--project`, and the 18 fan-out reads such as `config list` and `job list`). One form: `Success: 2 table(s) deleted.`, `Failed: 1 of 3 projects. 2 project(s) read.` A failed item is one `Error: <item>: <message>` line on stdout, before the headline (before: `Failed: <item>: ...` in the bulk `storage` commands, and a `Warning:` line on stderr in the fan-out reads, `config detail` with several `--project`, `sync push`/`clone` and `flow schedule-remove`). stderr holds only notices. Read failed projects from `--json` (`errors[]`), not from human output. `config detail` with several `--project` and `token list --with-last-used` now exit 1 when a project or a last-used lookup failed. The exit code and the `--json` output do not change. Do not parse human output: use `--json` and `exit_code`.
- **`--help` names the environment variable of an option** (`[env var: KBAGENT_CONFIG_DIR]` on `--config-dir`, `KBAGENT_CONVERSATION_ID` on `--conversation-id`). It never shows the value. The command reference of a release lists every variable that kbagent reads.
- **The help of every command with `--wait` states the default** ("Default: no wait." or "Default: wait.") and the default `--timeout` in seconds. The defaults did not change: 300 for `job run` and the `data-app` waits, 600 for the Storage import waits.

## A confirmation without a terminal refuses, and `branch delete` and `workspace delete` ask

*(since 1.0.0)* (CLI-46, #791)

- **Human mode without a terminal: a confirmation refuses unless `--yes`.** A command that asks before it changes something (the deletes, `token delete/refresh`, `job terminate`, `merge-request merge`, `auth logout`, `org setup`, `project refresh`, ...) now exits 2 with `CONFIRMATION_REQUIRED` when stdin or stderr is not a terminal and `--yes` is not given. The message names `--yes` and says "AI agents: ask the user before you retry with --yes." Before, the prompt read its answer from stdin, so a harness with an open stdin pipe (or `echo y |`) could answer it. Nothing changes under `--json`: `--json` is consent and there is no prompt. On a terminal the prompt now goes to stderr. A declined prompt still prints `Aborted.` and exits 0.
- **Exceptions that keep their own prompt.** The non-safety questions of `init` (copy the global projects) and of the `auth login` / `auth register-projects` project picker. The guards of `semantic-layer add metric` (a dataset that is not in the model) and `semantic-layer edit metric` (a rename that changes constraints) are in the service: without a terminal they refuse with `VALIDATION_ERROR` (exit 2) unless `--yes`, and on a terminal they ask also under `--json`.
- **`semantic-layer edit glossary --new-term`, `semantic-layer remove *` and `semantic-layer reference-data delete` refuse under `--json` too.** For these `--json` is no consent: without a terminal and without `--yes` they refuse with `VALIDATION_ERROR` under `--json` (as before) and with `CONFIRMATION_REQUIRED` in human mode. Both exit 2.
- **`storage delete-bucket` and `storage file-delete` without a terminal now refuse too.** Before, they deleted without asking when no terminal was attached. Give `--yes` (or `--json`).
- **`branch delete` and `workspace delete` ask for confirmation and take `--yes` / `-y` and `--dry-run`.** `--dry-run` reads the branch (`GET /v2/storage/dev-branches`) or the workspace (one `GET`) and deletes nothing. A missing branch or workspace is `NOT_FOUND`. Over `kbagent serve`, `DELETE /branches/{project}/{branch_id}` and `DELETE /workspaces/{project}/{workspace_id}` accept `dry_run=true` and never prompt. On older versions these two commands deleted without a prompt and had neither flag: on both, `kbagent --json branch delete ...` works without a prompt.
- *(updated 1.0.0)* **`stream delete --force` and `semantic-layer import --yes` are removed.** On 1.x they are `USAGE_ERROR` (exit 2), and the message names the replacement. On 0.x `--force` is an alias of `--yes`, and `semantic-layer import --yes` has no effect. Use `stream delete --yes` (it works on both), and drop `--yes` from `semantic-layer import`.
- **`workspace load` without a terminal does not ask about a large COPY.** It refuses with `WORKSPACE_LOAD_COPY_TOO_LARGE` and names `--force`, as under `--json`.

## The fan-out reads use the active project, exit 1 when a project failed, and `targets` names the project source

*(since 1.0.0)* (CLI-45, #791)

- **An omitted `--project` on the 18 fan-out reads uses the active project**, like every other command: `KBAGENT_PROJECT`, then `project use`, then the only registered project. With several projects and none of these, the read exits 5 with `CONFIG_ERROR` that names `--project`, `KBAGENT_PROJECT` and `project use`. The reads: `search`, `billing credits`, `component list`, `config list`, `config search`, `data-app list`, `job list`, `storage buckets`, `storage tables`, `sharing list`, `sharing edges`, `flow list`, `schedule list`, `schedule find`, `notification list`, `branch list`, `workspace list`, `project status`. Before, an omitted `--project` read all registered projects.
- **All projects need `--all-projects`** (since 0.100.0). Write it in scripts and agent calls that want every project: it works on 0.100.0 and later. `--branch` with `--all-projects` is still `INVALID_ARGUMENT` (exit 2). `--branch` without `--project` now works when the active project resolves, because the read targets one project.
- **A fan-out read exits 1 when a project failed**, after the full payload. The failure stays in `data.errors` (`project status`: a row with `status: "error"`), and the envelope has `exit_code: 1`. `PAYG_NOT_AVAILABLE` in `billing credits` is an answer, not a failure (exit 0). With no registered project the read exits 5 (`CONFIG_ERROR`), also with `--all-projects`. Before, these reads exited 0 and the failure was only in `data.errors`.
- **Every record in `targets` has `project_source`**, next to `branch_source`: `explicit`, `env` (`KBAGENT_PROJECT`), `active_project` (`project use`), `sole` (the only registered project) or `all` (`--all-projects`). `explicit` means that the command line named the project: `--project`, or another project option such as `config clone --target-project`, `sync clone --target` or the `semantic-layer promote/diff` project options. Treat an unknown value like `active_project`. A project for which the command chose no branch gets one record with `branch_source: "none"` and `branch_id: null`.
- **`project_source: null`** means that the command found the project in none of these ways (no project option, no `KBAGENT_PROJECT`, `project use` or sole-project fallback, no `--all-projects`). Every command with a `--project` option reports `explicit` when the option is given, and a command without `--project` that uses the chain reports the chain source. Treat null as unknown, like `active_project`.
- **A destructive command under `--json` whose project or branch is the saved active choice adds a warning** (*(updated 1.0.0)* an admin command too, for example `project edit` or `project remove`) `{"code": "TARGET_FROM_ACTIVE_CHOICE", "message", "hint"}` to the top-level `warnings[]`. The hint is the explicit flag (`--project prod`, `--branch 456`). The command still runs: `--json` is consent. Read and write commands, human mode and explicit flags give no such warning.
- *(updated 1.0.0 -- CLI-49)* **The `kbagent serve` list routes follow the same rule.** `GET /configs`, `GET /jobs` and the other list routes without `project` read the active project. `all_projects=true` reads all registered projects. A route in which a project failed still answers HTTP 200 with the failure in `errors`.
- *(updated 1.0.0 -- #791, spec T17)* **`POST /org/refresh` and `POST /workspaces/gc` follow it too.** Without a project (`aliases`, `project`) they use the active project. Before, `POST /org/refresh` with an empty body refreshed the tokens of all projects, and `POST /workspaces/gc` refused with HTTP 400. All projects need `all_projects=true`. *(updated 1.0.0)* The body field `refresh_all` and `project refresh --all` are removed: `refresh_all` answers HTTP 422 naming `all_projects`, and `--all` is `USAGE_ERROR` (exit 2) naming `--all-projects`.
- *(updated 1.0.0 -- #791, spec T17)* **No command requires `--project`; without it, every command uses the active project, writes and deletes too.** Before, 171 commands required `--project` and exited 2 without it (for example `job detail`, `config update`, `storage delete-table`, `sync init`), and `sync pull/diff/push`, `workspace gc`, `project refresh`, `config detail`, `config new --push` and the single-shot `project invite` asked for it. A destructive command still asks on a terminal, and so does `project remove`, which also got `--yes` and `--dry-run` (use `kbagent --json project remove --project P`, which works on 0.x too). Under `--json`, a destructive or admin command adds the `TARGET_FROM_ACTIVE_CHOICE` warning. `workspace gc` and `sync pull/diff/push` without `--project` and `--all-projects` work on the active project only. `sync init` binds the directory to the active project and names it in its output. `project add` and `project create` take the new alias as `--alias`. *(updated 1.0.0)* Their `--project` is removed (`USAGE_ERROR`, exit 2, naming `--alias`). `--alias` also works on 0.100.3 and later. `flow schema --full` and `flow validate` use the live schema of the active project; when no project is registered or chosen they work offline (the bundled schema, semantic checks only). With a registered project a failed fetch (expired token, no network) is an error for `flow schema --full`; `flow validate` falls back to the semantic checks with a note. Exceptions, where `--project` names no target project: `init`, `agent prompt-improve` and `lineage show`. Options that name a second project keep their own rules: `sync clone --target` and the project options of `semantic-layer promote` are required, `config clone --target-project` defaults to the source project, and `semantic-layer diff` takes a project or a file for each side. kbagent checks the other options first, so a missing required option is still `USAGE_ERROR` (exit 2). When no project resolves, the command exits 5 with `CONFIG_ERROR`. Agents still pass `--project` on every command (rule above).
- **"Active" is the one name for the saved choice.** `project use` prints `Active project: <alias>` (before: `Pinned: default project is <alias>`). The help texts, messages and REST summaries say "active project" and "active branch". The `--json` key `pinned` of `project current` and the `config.json` fields (`default_project`, `active_branch_id`) keep their names. The `source` value `"pin"` of `project use` and `project current` is `"active_project"` (see "Keys removed from `--json` output in 1.0.0").

## `kbagent serve`: the active branch, `Kbagent-Targets`, the CLI error fields, `PATCH` for partial updates

*(since 1.0.0)* (CLI-49, #791)

- **26 routes use the active branch when `branch_id` is omitted**, as their CLI commands do: the storage writes and `GET /storage/table-download/...`, `POST /jobs/{project}/run` and `/terminate` (filter form), the three `/transformations` routes, the `/configs/.../variables` routes and `POST /components/{component_id}/actions/{action}`. Before, they used production. Send `branch_id: 0` for production. The storage reads (`GET /storage/buckets`, `/tables`, `/table-detail/...`, `/files`, `/snapshots/...`) still read production.
- **A response carries the `Kbagent-Targets` header** (the `targets` record of the request, JSON) and the `Kbagent-Warnings` header (JSON list of `{code, message, ...}`), each only when not empty. An error body has the same lists as `targets` and `warnings` keys. `kbagent http` prints only the body, so it does not show the headers.
- **The REST `error` object has the CLI error fields:** `code`, `error_type`, `message`, `project`, `retryable`, `details`. The HTTP status follows `error_type`: `validation` and `configuration` 400, `authentication` 401, `authorization` 403, `not_found` 404, `conflict` 409, `api` and `network` 502 (400 for an `api` code that exits 2). Before, most codes answered 502 (for example `VALIDATION_ERROR`, `INVALID_TOKEN`, `FILE_NOT_FOUND`). Branch on `error.code`.
- **`POST /projects/use/{alias}`, `POST /branches/{project}/use` and `/reset` change the saved choice for every CLI call** of the same configuration directory. The responses add `active_project_set`, `active_branch_set` or `active_branch_cleared` and a `Kbagent-Warnings` entry `ACTIVE_CHOICE_SHARED` with `config_dir`.
- **A list route without `project` reads the active project**, as the CLI does: `GET /configs`, `/jobs`, `/storage/buckets`, `/storage/tables`, `/flows`, `/schedules`, `/data-apps`, `/workspaces`, `/branches`, `/components`, `/sharing`, `/notifications`, `/billing/credits`, `/search`, `/projects/status`, `/token/list` and the other routes that read several projects. Send `all_projects=true` for all projects. Before, an omitted `project` read all registered projects. With nothing to resolve the route answers HTTP 400 `CONFIG_ERROR`.
- **A destructive route on the active branch adds `TARGET_FROM_ACTIVE_CHOICE`** to `Kbagent-Warnings` (hint `branch_id=<id>`), as a destructive CLI command under `--json` does (*(updated 1.0.0)* an admin route too). Send `branch_id` to make the branch explicit. The route still runs.
- **Partial updates use `PATCH`:** `/semantic-layer/items/{kind}/{name}`, `/merge-requests/{project}/{merge_request_id}`, `/data-apps/{project}/{app_id}/secrets`, and the merge of `/configs/{project}/{component_id}/{config_id}/variables`. A `PATCH` body refuses an undeclared field (HTTP 422). *(updated 1.0.0)* The old `PUT` form is removed: it answers HTTP 405, and the error message names `PATCH`. `PUT .../variables` with `replace: true` is still the full replace. Without `replace: true` it answers HTTP 405. On 0.x only `PUT` exists on these routes.

## 1.0.0 removes the deprecated forms

*(since 1.0.0)* (#791, spec C3)

- **A removed form is `USAGE_ERROR` (exit 2), and the message names the replacement.** Example: `No such option: --force. stream delete --force was removed in 1.0.0. Use --yes to skip the confirmation.` There is no hidden alias and no `DEPRECATED` warning for these forms.
- **Removed options and their replacements:**
  - `project add --project` / `-p` and `project create --project` / `-p`: use `--alias`.
  - `project refresh --all`: use `--all-projects`.
  - `stream delete --force`: use `--yes`.
  - `semantic-layer import --yes` / `-y`: it had no effect. Omit it.
  - `--id` on the 10 `merge-request` commands that take a merge request: use `--merge-request-id`.
  - `--id` on the 7 `agent` commands that take a task: use `--task-id`.
  - The positional `TASK_ID` of `agent show`, `update`, `delete`, `run` and `runs`, and the positional `TASK_ID` / `RUN_ID` of `agent run-detail` and `run-events`: use `--task-id` / `--run-id`.
  - `--id` on `semantic-layer reference-data get` and `delete`: use `--reference-data-id`.
  - The positional `SOURCE_ID` of `stream detail` and `stream delete`: use `--source-id`. `stream detail --name` also matches a source id.
  - `storage describe-batch --from-file` and `project invite --from-csv`: use `--file`.
  - The file-input options (spec I1, I2): `lineage show/info/server --load` / `-l` use `--file`; `project description-set`, `storage describe-bucket` and `describe-table` `--text` / `--file` / `--stdin` use `--description` / `--description-file`; `branch metadata-set` `--text` / `--file` / `--stdin` use `--value` / `--value-file`; `workspace query --file` uses `--sql-file`; `agent create/test --from-file` uses `--definition` / `--definition-file`; `flow new/update/validate --file` uses `--definition` / `--definition-file`; `encrypt values --input` uses `--values` / `--values-file`; `data-app secrets-set --secrets-file` uses `--secret-file`; `dev-portal create/patch --data FILE` uses `--data-file FILE` (`--data` is now inline JSON). `-` reads stdin in every `--X-file` option; there is no `--stdin` flag.
  - `@file` and `-` inline in `config update/new --configuration`, `config row-create/row-update --configuration`, `config state-set --state`, `component sync-action --config-data`, `http post/patch --body`, `merge-request resolve --resolved`, `transformation edit --storage` and `agent run --runtime-input`: use the sibling `--configuration-file`, `--state-file`, `--config-data-file`, `--body-file`, `--resolved-file`, `--storage-file`, `--runtime-input-file`.
  - `storage create-table --not-null`: use `--not-null-column` (repeatable). `storage add-column --not-null` (a flag) does not change.
  - The plural list options (spec A4: a list option has a singular name and is repeated once per value): `org setup --project-ids` (use `--project-id`), `sharing share --target-project-ids` (use `--target-project`, which also takes a registered alias) and `--target-users` (use `--target-user`), `semantic-layer add constraint --metrics` (use `--metric`), `semantic-layer edit constraint --new-metrics` (use `--new-metric`), `semantic-layer build --tables` and `workspace load --tables` (use `--table-id`), `semantic-layer import --types` and `promote --types` (use `--type` / `-t`), and `--columns` of `storage download-table`, `storage unload-table` and `token list` (use `--column`).
- **`semantic-layer scope request-delete` is renamed to `semantic-layer scope request-cancel`.** The command cancels a pending scope-elevation request; it deletes no Keboola object. The old name is a usage error that names the new one. The permission key is `semantic-layer.scope.request-cancel`: a persisted policy that names `semantic-layer.scope.request-delete` matches nothing on 1.x. The REST route `DELETE /semantic-layer/scope/{context_id}/elevation-request` does not change.
- **`branch merge` is removed.** It only printed the merge URL of the Keboola UI and reset the active branch. Use `kbagent merge-request` (a project with the `branches-merge-requests` feature), or merge in the Keboola UI. Over `kbagent serve`, `GET /branches/{project}/merge-url` is removed too.
- **REST:** `PUT` on `/semantic-layer/items/{kind}/{name}`, `/merge-requests/{project}/{merge_request_id}` and `/data-apps/{project}/{app_id}/secrets` answers HTTP 405, and the error message names `PATCH`. `PUT .../variables` without `replace: true` answers HTTP 405 too (use `PATCH` to merge). The body field `refresh_all` of `POST /org/refresh` answers HTTP 422 naming `all_projects`.
- **Every replacement above also works on 0.100.5 and later.** On an older 0.x, ask the user to run `kbagent update` first. The exceptions are in "Forms that work on 0.x and 1.x" at the top of this file.

## `--branch 0` is production in `job terminate`, `swap-tables`, `clone-table` and `create-table --source-branch-id`

*(since 0.100.0)* (CLI-21, #791)

- **`job terminate --status ... --branch 0` terminates production jobs.** A production job carries the numeric ID of the default branch, so kbagent reads that ID (one `GET /v2/storage/dev-branches`) and matches only it. A job without a `branchId` is not matched. Before, the filter compared `branchId` with `"0"`, matched no job, and terminated nothing. `filter.branch_id` in the result stays `0`; `targets` names production with the default branch ID.
- **`storage swap-tables --branch 0` swaps in production.** The swap endpoint needs a branch ID in its path, so kbagent reads the default branch ID first and swaps on it; `branch_id` in the result is that ID (`--dry-run` reports `0` and makes no call). Before, the command refused with `CONFIG_ERROR` "requires a branch" (exit 5), and `POST /storage/tables/{project}/{table_id}/swap` with `branch_id: 0` called `/v2/storage/branch/0/...`.
- **`storage clone-table --branch 0` is a usage error.** The clone copies a production table into a dev branch, so production as the target has no meaning: `INVALID_ARGUMENT`, exit 2, before any API call, also with an active branch set. Over `kbagent serve`, `POST /storage/tables/{project}/{table_id}/pull` with `branch_id: 0` answers HTTP 400 `INVALID_ARGUMENT`. Before, the CLI exited 5 with `CONFIG_ERROR` asking for `--branch`, and the REST route called `/v2/storage/branch/0/.../pull`.
- **`storage create-table --source-branch-id 0` reads the source table from production.** In a production request kbagent leaves `source.branchId` out (the API then uses the request branch, which is production). In a dev-branch request (`--branch ID` or an active branch) it sends the default branch ID. Before, it sent `source.branchId: 0`. Both cases rely on an omitted `source.branchId` meaning the request branch, as kbagent's create-table code already assumed; the dev-branch case is not verified against a live BigQuery project. The `Source:` line and the `source` record in `targets` now name production.
- A project that reports no default branch fails `job terminate --branch 0`, `swap-tables --branch 0` and a dev-branch `create-table --source-branch-id 0` with `CONFIG_ERROR` (exit 5, HTTP 400 over `kbagent serve`) that names `kbagent branch list`.

## List options take one value per occurrence, `@<file>` in free text is refused, a bad input value is `INVALID_ARGUMENT`

*(since 1.0.0)* (CLI-48, #791)

- **A list option is repeated once per value, and a comma in a value is refused:** `--target-project 11 --target-project 22` shares with 11 and 22. A value with a comma in an option of IDs or fixed values (`org setup --project-id`, `sharing share --target-project` and `--target-user`, the semantic-layer `--metric`, `--new-metric`, `--table-id`, `--type` and `--target-project`, `workspace load --table-id`, `--column` of `storage download-table`, `storage unload-table` and `token list`) is `INVALID_ARGUMENT`, exit 2, and the message names the option and says to repeat it once per value. Before, nine of these options took one comma string and kept only the last of repeated values. A value given twice is used once. `sharing share --target-project` takes a registered alias or a numeric project ID, like the semantic-layer `--target-project`. `sharing share` adds `target_project_ids` or `target_users` to `data`. Free-form options (`--set`, `--var`, `--op`, `--secret`, JSON, SQL, text) are not checked for a comma.
- **`--description` of `project description-set`, `storage describe-bucket` and `storage describe-table`, `--value` of `branch metadata-set`, and `transformation create --sql`, refuse `@` followed by the path of an existing file** (a relative path is relative to the current directory): `INVALID_ARGUMENT`, exit 2, and the message names the file option (`--description-file`, `--value-file`, `--sql-file`). On 0.x kbagent stores the text `@notes.md`. Pass the file with the file option. To store text that starts with `@` while a file of that name exists, write the text to a file and pass that file with the file option. `@` followed by anything that is not a file is still stored as text. Only these 5 options refuse `@<file>`; every other free-text option (`--change-description`, `--prompt`, ...) still stores it as text. (JSON and YAML options refuse `@file` and `-` for another reason: see "Input from files" below.)
- **A bad input value is `INVALID_ARGUMENT`, exit 2, and the message names the option, never a traceback:** a non-integer in `org setup --project-id`, or a value of `sharing share --target-project` that is neither a registered alias nor a numeric project ID (before: a traceback with exit 1, or a usage error without `--json` output), a missing or bad `http post/patch --body` file, a binary or unreadable file in `--file`, `--sql-file`, `--configuration-file`, `workspace query --sql-file`, `data-app git-credentials-create --public-key-file`, `lineage server --file` (a missing `--file` stays `FILE_NOT_FOUND`), `dev-portal patch --value-file`, and a bad `dev-portal create/patch --data-file` file. A JSON option that already failed with exit 2 keeps its error code (`--configuration`, `--state`, `--config-data`: `VALIDATION_ERROR`; `encrypt values --values`: `INPUT_ERROR`; `agent --definition` / `--runtime-input`: `INVALID_FORMAT`) and no longer crashes on a binary or unreadable file; so do `data-app create --description-file` (`READ_ERROR`, exit 1), `data-app secrets-set --secret-file` (`DATA_APP_INVALID_SECRET`) and `semantic-layer reference-data set --members` / `--members-file` (`VALIDATION_ERROR`).
- **`config update/new --configuration` and `--configuration-file`, `config row-create/row-update --configuration`, `config state-set --state` and `component sync-action --config-data` refuse JSON that is not an object** (for example `[1]`): `VALIDATION_ERROR`, exit 2. Before, the value went to the API.

## Input from files: `--file`, or `--<field>` inline plus `--<field>-file`

*(since 1.0.0)* (#791)

- **One rule, like `git commit -m TEXT` / `-F FILE`.** The main input file of a command is `--file PATH`. A JSON, YAML or text value is `--X` inline, and its sibling `--X-file PATH` reads a file. `-` as the path reads stdin. There is no `--stdin` flag; the secret options `--token-stdin`, `--password-stdin`, `--token-file`, `--token-env`, `--git-pat-file` and `--git-pat-env` do not change.
- **`--X` and `--X-file` exclude each other.** Passing both is a usage error (exit 2) that names both options.
- **`@` never reads a file.** An inline value `@path` or `-` is refused: `USAGE_ERROR` / `INVALID_ARGUMENT`, exit 2, and the message names `--X-file`. The error code of a bad value stays per command (`VALIDATION_ERROR`, `INPUT_ERROR`, `INVALID_FORMAT`).
- **Renamed options:** `lineage show/info/server --load` / `-l` is `--file`. `--text` / `--file` / `--stdin` of `project description-set`, `storage describe-bucket` and `storage describe-table` is `--description` / `--description-file`. The same options of `branch metadata-set` are `--value` / `--value-file`. `workspace query --file` is `--sql-file`. `agent create/test --from-file` is `--definition` / `--definition-file`. `flow new/update/validate --file` is `--definition` / `--definition-file`. `encrypt values --input` is `--values` / `--values-file`. `data-app secrets-set --secrets-file` is `--secret-file`. `dev-portal create/patch --data` was a path and is now inline JSON, with `--data-file PATH` for a file.
- **New file siblings of an inline option:** `config row-create/row-update --configuration-file`, `config state-set --state-file`, `component sync-action --config-data-file`, `http post/patch --body-file`, `merge-request resolve --resolved-file` (hand `merge-request diff --output FILE` back with `resolve --resolved-file FILE`), `transformation edit --storage-file`, `agent run --runtime-input-file`, and an inline `semantic-layer reference-data set --members JSON` next to `--members-file`. `--configuration-file` of `config update/new`, `--op-file`, `--sql-file` of `transformation create`, `data-app create --description-file` and `dev-portal patch --value-file` also take `-` now.
- **Unchanged:** `storage upload-table --file`, `storage file-upload --file`, `dev-portal upload-icon --file`, `sync clone --bucket-map` / `--variable-values` / `--instance-rename`, `semantic-layer diff --file-a` / `--file-b`, the `--output*` options and the REST bodies of `kbagent serve`.
- **On 0.x** (0.100.5 and later) the new names work too, and `@file` / `-` inline still work. Never use `@file` or `-` inline: 1.x refuses them. See "Forms that work on 0.x and 1.x" at the top of this file.

## The updater stays on the running major version; `kbagent update --major`

*(since 0.100.0)* (CLI-40, #791)

- **The updater does not install a new major version on its own until its migration date.** The startup auto-update, `kbagent update` and `kbagent version` still read `/releases/latest`, but they take its version only when it is of the running major. When it names a higher major, they read the release list (`/releases?per_page=100`) and take the highest stable release of the running major; only when that page holds none they read up to two older pages. If three pages hold no release of the running major, `kbagent update` says so (`reason: same_major_not_found`) and names `kbagent update --major`, instead of reporting a network problem. A kbagent 0.x stays on 0.x. Before, they installed any newer version, so every 0.x client would have installed 1.0.0 within one hour of its release. They also read the release `v1.0.0` (`/releases/tags/v1.0.0`) at most once per 24 hours to find out if it exists; `kbagent update --major` reads it on every run.
- **Migration date (M):** the `published_at` of the GitHub release `v1.0.0` plus 28 days, in UTC. The current time is the `Date` header of the GitHub response, so a wrong local clock does not move M. At or after M the next startup check installs the newest 1.x release.
- **`kbagent update --major` installs the next major at once.** `kbagent update` without `--major` stays on the running major and prints the deprecation notice. `--beta` never installs a new major without `--major`; `--beta --major` can install a 1.x pre-release, also before a stable `v1.0.0` exists (no notice then).
- **A new major is installed after the command ends, on every OS.** A detached helper waits until no kbagent process runs, then installs. The current command finishes on 0.x, and the next run starts on 1.x. A 0.x command line never runs again under 1.x (there is no re-exec across a major). A running `kbagent serve` holds the install: the helper waits up to 15 minutes, then gives up and the next check tries again. Stop `kbagent serve` to let it finish. On Linux and macOS the helper is `/bin/sh` (also when PowerShell 7 is installed) and finds the user's other kbagent processes with `pgrep`; without `pgrep` it waits only for the process that scheduled it. `kbagent update --major` returns `deferred: true`; the next launch reports the result. When a deferred update to another version already waits, the new one is not scheduled: `update` reports `reason: other_update_pending` with the waiting version. The `/bin/sh` helper can run the one-time `--link-mode copy` retry after a uv hardlink error (#786) like the Windows helper, but kbagent builds that retry command only on Windows today.
- **The deprecation notice.** It starts when a published, stable `v1.0.0` exists. Human mode: one stderr line, once per 24 hours, and on every run in the last 72 hours before M; `kbagent version`, `update`, `doctor` and `context` show it on every run. With `KBAGENT_AUTO_UPDATE=false` only `version`, `update`, `doctor` and `context` show it, and it says the installation stays on 0.x. A native binary (Homebrew, apt/rpm, Chocolatey, winget, zip) names its package manager command instead.
- **`--json`: a top-level `warnings[]` entry on every run** while the notice applies: `{"code": "DEPRECATED_VERSION", "message", "hint": "kbagent update --major", "current_version", "next_version", "released_at", "migration_at", "url"}`. `released_at` and `migration_at` are ISO 8601 UTC, or `null` when the release date is unknown. `url` is the migration page (`docs/migrate-to-1.0.md`). The notice is not on stderr under `--json`.
- **Offline, proxy, rate limit:** a failed release lookup installs nothing. HTTP 403 and 429 count as offline, and so does a proxy URL with a scheme httpx does not support (for example `HTTPS_PROXY=ftp://...`). A GitHub answer without a `Date` header never starts the crossing. The notice then uses the date from the version cache, if there is one.
- **Release changes after publication:** if `v1.0.0` answers 404 after the client saw it, the client holds the migration and the notice says the release date is unknown. A release with a new ID and a later `published_at` starts the 28 days again.
- **Version cache (`version_cache.json`):** new keys `next_major_version`, `next_major_release_id`, `next_major_published_at`, `checked_at` (the release is read again at most once per 24 hours before M, and once more right before the install) and `notice_shown_at`. `latest_version` there is always a version of the running major, and a cached `latest_version` of a higher major (written by an older kbagent) is ignored. `kbagent version --beta` no longer writes the cache.
- **For agents:** when `kbagent --version` shows 0.x and the `DEPRECATED_VERSION` notice appears, ask the user before you run `kbagent update --major`. Do not run it on your own. To stay on 0.x, set `KBAGENT_AUTO_UPDATE=false`; in CI also pin `keboola-cli<1` for the install. A `keboola-cli<1` pin alone does not keep a self-updating install on 0.x: the updater reinstalls from an exact wheel URL and `uv tool` keeps no pin, and the startup check also runs in CI.

## The 1.x updater, and the first write after a major update

*(since 1.0.0)* (CLI-51, #791)

- **A 1.x client reads the release list filtered by its own major.** Until M, `/releases/latest` names the newest 0.x release. When it names a lower major than the running one, the updater reads the first page of `/releases?per_page=100` and takes the highest stable release of the running major. Without `--beta` it never takes a pre-release: a 1.x pre-release client without `--beta` stays where it is until a stable 1.x release exists. With `--beta` it finds newer 1.x pre-releases and stable 1.x releases. A 0.x client still reads only `/releases/latest`.
- **Own version cache per major.** A 1.x client keeps its version check in `version_cache_v1.json` (major N: `version_cache_v<N>.json`). 0.x keeps `version_cache.json`. A 0.x client older than 0.100.0 never reads a 1.x version there and installs it.
- **After an automatic update to a higher major, the first write or destructive command is refused once.** Error `UPDATED_ACROSS_MAJOR`, exit 6, `retryable: true`, `details` with `from_version`, `to_version` and `url` (the migration page). Nothing ran. Run the same command again: from then on every command runs. Until that command, every read (also in later runs, with no time limit) runs and gets a top-level `warnings[]` entry with the same code. kbagent records the update in `crossing_pending.json` in its config directory. It detects the update from `KBAGENT_UPDATED_FROM` with a lower major (set by a 0.x client before it runs the command again, and also by hand) and from the marker of a finished deferred update. Of several kbagent processes that start at once, at most one is refused. If kbagent cannot write, read or move that file, nothing is refused. An update started with `kbagent update --major` does not refuse. The refusal uses the risk class in `kbagent permissions list`: write and destructive only. Admin commands (`project add`, `init`, `serve`, `update`, ...) are not refused. The REST routes of `kbagent serve` are not covered. The check runs before the command reads its options.
- **The post-update banner lists the `BREAKING:` notes of every crossed version**, not only the notes of the target version. Under `--json`, the first command after any update that crossed versions with `BREAKING:` notes adds a `warnings[]` entry `{"code": "UPDATED_ACROSS_BREAKING", "message", "hint": "kbagent changelog --full", "from_version", "to_version", "versions"}`.
- **For agents:** on `UPDATED_ACROSS_MAJOR`, read the migration page in `url` and check the command against the changed defaults before you run it again. Do not retry blindly.

## Install kbagent from `install.sh` or a release tag, never from `main`

*(since 0.100.0)* (CLI-39, #791)

- **`main` can contain the next major version before it is released.** A git install without a tag (`uv tool install` of the `git+` URL of this repository with no `@v<version>`) builds `main`, so it can install unreleased 1.x code.
- **Use `curl -LsSf https://raw.githubusercontent.com/keboola/cli/main/install.sh | sh`** (it installs the highest stable version from PyPI, with the `[server]` extras), or a pinned tag: `uv tool install 'git+https://github.com/keboola/cli@v<version>'`. The README, the tutorial and the agent-task references now show these forms.
- **`kbagent --json version`, `upgrade_command`:** when neither uv nor pip is on `PATH`, it is now `uv tool install --force --reinstall 'keboola-cli @ git+https://github.com/keboola/cli@v<latest_version>'`. Before, it was an untagged git install.
- **`kbagent update` that cannot prepare an install command** points to the release page of the target version (`/releases/tag/v<version>`), not to `/releases/latest`, which can name another major.
- **`kbagent serve` without the `[server]` extras** prints `uv tool install --force 'keboola-cli[server]==<running version>'` (from PyPI), or `'keboola-cli[server]'` without a version for a development build. Before, it printed an untagged git install.
- **Standalone binary from a hand-unpacked archive:** `upgrade_hint` now names the releases list (`https://github.com/keboola/cli/releases`), not `/releases/latest`, which names the previous major until the migration date.
- **For agents:** never install kbagent from git without `@v<version>`.

## The self-update keeps the Python and the tool environment

*(since 1.2.0)*

- **`kbagent update` and the startup auto-update run `uv tool install --reinstall --compile-bytecode --python <interpreter of the running kbagent> <spec>`.** Before, they ran `uv tool install --force --reinstall --compile-bytecode <spec>`. `upgrade_command` in `kbagent --json version` and the recovery command after a failed uv update have the same form. When kbagent finds no uv on `PATH`, or was installed with pip, these commands still contain `--force` and no `--python`.
- **A failed download or build keeps the old version.** Before, a failed update could delete kbagent. With `--force`, uv 0.10.10 and newer builds a new tool environment and deletes it when the install fails. Without `--python`, uv could select a newly installed Python (for example 3.15 on Windows, where PyYAML has no prebuilt wheel and needs a C compiler) and build the environment again on it.
- **kbagent stays on the Python it was installed with.** To move it to another Python, install it again with `install.sh` or the PowerShell commands in the README.
- **A kbagent that runs from the legacy `keboola-agent-cli` tool** still uses `--force`: its update installs the new tool `keboola-cli`, which takes over the `kbagent` executable of the old tool.

## `--all-projects` on the fan-out reads, and a top-level `warnings[]` in `--json`

*(since 0.100.0)* (CLI-36, #791)

- **18 reads accept `--all-projects`:** `search`, `billing credits`, `component list`, `config list`, `config search`, `data-app list`, `job list`, `storage buckets`, `storage tables`, `sharing list`, `sharing edges`, `flow list`, `schedule list`, `schedule find`, `notification list`, `branch list`, `workspace list`, `project status`. On this version it does the same as an omitted `--project`: the same service call and the same output. `component list --query` uses the default project when `--project` is omitted, so with `--all-projects` it does too, and adds a warning that `--all-projects` has no effect there.
- **Why it exists:** from 1.0.0 an omitted `--project` on these reads reads only the active project (`KBAGENT_PROJECT`, then `project use`, then the sole project), and all projects need `--all-projects`. A script that writes `--all-projects` now works unchanged on 1.0.0. On an older kbagent the option does not exist (exit 2).
  - *(updated 1.0.0 -- CLI-45)* The 1.x line does this now: see "The fan-out reads use the active project" above.
- **`--all-projects` together with `--project` is `USAGE_ERROR`, exit 2** ("Cannot use --project with --all-projects"), as in `workspace gc`. `config detail` has no `--all-projects`: it requires `--project` (*(since 1.0.0)* without it, the active project). The `kbagent serve` routes of these reads do not change: they take no `all_projects` parameter.
- **The `--json` envelope has an optional top-level `warnings` key**, a list of entries with `code` and `message` (`code` is `WARNING` today); an entry can also carry `hint` and further fields, so read the keys you know and ignore the rest. It is in the success envelope (`status`, `targets`, `warnings`, `data`) and in the error envelope (`status`, `targets`, `warnings`, `error`), and only when a command gave a warning; without one the key is absent. Before, a warning in `--json` mode was dropped. Human mode is unchanged: warnings go to stderr.
- **A warning after the envelope is written is dropped**, so stdout stays one JSON document. Some commands warn only after their output (for example the `merge-request` group); their warnings stay in `data.warnings`.
- **Top-level `warnings` is not `data.warnings`.** Some commands return their own `warnings` inside `data` (`data-app deploy`, `sync clone`, `sync push`, `merge-request`, `flow new/update`, `project edit`, `lineage show`). That key is part of the command result and does not change. The top-level key is set by the output layer and has the same entry shape for every command. A command can fill both, or only one of them: read both.

## The web UI production view sends `branch_id: 0`, and `0` means production on every route it calls

*(since 0.100.0)* (CLI-43, #791)

- **In its production view (no branch selected), the web UI now sends `branch_id: 0` to each branch-aware route.** Before, it sent no `branch_id`. Some routes (configs, flows, schedules) then used the active branch saved by `kbagent branch use`, so a page that said "production" could show or change the active branch. From 1.0.0 the routes listed in spec rule V2 use the active branch when `branch_id` is omitted, and "Run job" in the production view would have run on the active branch. A REST client that wants production must send `branch_id: 0` too.
- **Re-run of a job without a branch** sends `branch_id: 0`. The Data Streams page sends `branch=0` / `branch_id: "0"`. The Local AI chat sends `branch_id: 0`, and its prompt then tells the AI to pass `--branch 0`, so the `kbagent` commands it runs do not use the active branch.
- **`job run --branch 0` (and `POST /jobs/{project}/run` with `branch_id: 0`) runs on production.** Before, kbagent sent `branchId: "0"` to the Queue API.
- **The `stream` commands and routes read `--branch 0` / `branch=0` as the default branch.** Before, kbagent sent the ref `0` to the Stream API.
- **`component sync-action --branch 0` (and `POST /components/{component_id}/actions/{action}` with `branch_id: 0`) runs on production.** Before, kbagent sent `branchId: 0` to the Sync Actions API.
- **`data-app create --branch 0` creates the app on production** (`branchId: null`, also in the `--dry-run` payload). Before, kbagent sent `branchId: 0`.
- **Not covered:** the workspace routes `POST /workspaces/{project}` (create), `DELETE`, `password` and `load` take no branch parameter and always use the active branch. So the Workspaces page still sends no branch: it shows and changes the workspaces of the active branch.

## `kbagent serve` refuses a `dry_run` that a write route does not declare

*(since 0.100.0)* (CLI-33)

- **A `POST`, `PUT`, `PATCH` or `DELETE` route answers HTTP 422 when the request sends `dry_run` and the route has no `dry_run` parameter.** This applies to the query string and to a top-level key of a JSON body. Before, the route ignored it and ran the real write: `DELETE /flows/{project}/{config_id}?dry_run=true` deleted the flow.
- **A false value is ignored and the real write runs.** False values are `false`, `0`, `no`, `off`, `f` and `n` in any case, and JSON `false` or `0`. Every other value is refused: `true`, `1`, `null`, an unknown string, an object.
- **A route that takes `dry_run` in one place refuses it in the other.** `DELETE /configs/...` takes it in the query string, so a body `{"dry_run": true}` gets 422 (a body `{"dry_run": false}` is ignored). The message names the right place.
- **The error body is the usual envelope**, `error.code` `HTTP_ERROR`. The message names the route and `dry_run`.
- Not checked: `GET` routes, a `dry_run` nested inside a JSON object, and the body of the multipart upload routes (their query string is checked).
- To preview a write over REST, check the route's parameters in `docs/web-server-endpoints.md` or `/openapi.json` first. Do not assume `dry_run` exists because the CLI command has `--dry-run`.

## `--json` API errors carry `retryable` and `details` from every command

*(since 0.100.0)* (CLI-34)

- **Every command now copies `retryable` and `details` of an API error into the `--json` error envelope.** Before, these commands sent `retryable: false` for a retryable error and left out `details`: the `kai` group, `dev-portal` (identity add and verify, list, get and the writes), `config restore`, `config trash-list`, the `--set` path check of `config update` and `config row-update`, and `search`. Most other commands sent `retryable` but left out `details`. Among them are the `config`, `project`, `storage`, `workspace`, `data-app`, `flow`, `branch`, `job`, `sync`, `auth`, `token`, `feature` and `stream` groups.
- **`search` keeps the code of the API error.** Before, it reported every API error as `API_ERROR`. Now it reports `TIMEOUT`, `INVALID_TOKEN`, `NOT_FOUND` and so on. The exit code stays 1.
- The envelope keys do not change: `details` is still left out when it is empty. Human output does not change.
- On an older kbagent, `retryable: false` from these commands does not prove that a retry is unsafe.

## `http`, `search` and three destructive effects now get the permission check

*(since 0.100.0)*

- **`kbagent http get/post/patch/delete` checks `http.<verb>` against the
  caller's own policy and `--deny-*` flags before it sends a request.**
  `--deny-writes` blocks `post`, `patch` and `delete`; `--deny-destructive`
  blocks `delete`. A denial exits 6 (`PERMISSION_DENIED`) and no request is
  sent. Before, only the policy of the `kbagent serve` that got the request
  applied, so `kbagent --deny-destructive http delete ...` still deleted.
- **`kbagent search` checks the `search` key (read class).** A policy that
  denies `search` now blocks it; before, the command ran with no check.
- **`token refresh` and `workspace password` are destructive-class** (they
  were `write` and `read`). Both make the old secret stop working.
  `--deny-destructive` now blocks both, and `--deny-writes` now also blocks
  `workspace password`. The `kbagent serve` routes `POST /token/{project}/refresh`
  and `POST /workspaces/{project}/{workspace_id}/password` use the same keys.
- **`config variables-set --replace` is destructive-class**
  (`config.variables-set --replace` in `FLAG_ESCALATIONS`): it drops every value
  that is not in `--var`. A merge without `--replace` stays write-class. The
  `kbagent serve` route `PUT /configs/{project}/{component_id}/{config_id}/variables`
  checks the same key when the body has `"replace": true`.
- **A session or policy that ran these commands before can now get exit 6
  (HTTP 403 over REST).** Run them without `--deny-destructive`, or allow the
  key in the policy.

## Every command that picks a branch names it: `Target:` line and `targets` key

*(since 0.96.1, #766)*

- **`kbagent branch use` sets an active branch per project, and commands
  apply it when `--branch` is omitted.** Before, some commands printed an
  `Info:` line in human mode only, and others applied the active branch with
  no notice (for example `workspace create`). A write could land on a
  development branch and the caller did not know.
- **Human mode prints one line on stderr** before the first API call to the
  project and before any confirmation prompt:
  - `Target: project 'prod', branch 456 'feature-x' (from 'kbagent branch use')`
  - `Target: project 'prod', branch 789 (from the command line)`
  - `Target: project 'prod', production (active branch 456 'feature-x' not
    used; pass --branch 456 to use it)` -- storage reads, Data Streams,
    data apps, branch metadata and git-branching `sync` do not use the
    active branch.
  - `Target: project 'prod', branch 388 (from .keboola/branch-mapping.json)`
    or `(from .keboola/manifest.json)` -- `sync` without an active branch.
  - `Source:` names the branch that a command reads from or merges from:
    the source project of `config clone`, the branch of a merge request
    (`merge-request *`, and `branch merge` before 1.0.0), the branch notification commands
    read config names from, and the source table branch of `storage
    create-table --source-branch-id` / `storage clone-table` (production).
    `merge-request merge` and an armed `merge-request auto-merge` also print
    `Target: project 'prod', production`.
  - A command that uses two branches prints a line for each:
    - `workspace from-transformation` reads the transformation from
      production.
    - `sync clone` creates the buckets in production.
- **`--json` adds `targets` to the success AND the error envelope**, before
  `data` / `error`, which do not change. Each entry is
  `{role, project_alias, branch_id, branch_name, branch_source, active_branch}`:
  - `branch_source`: `explicit` (`--branch` or `--target-branch`),
    `active_branch` (`branch use`), `git_mapping`
    (`.keboola/branch-mapping.json`), `manifest` (the first branch of
    `.keboola/manifest.json`), `merge_request` (the branch of the merge
    request given by `--merge-request-id`), `data_app` (since 1.4.5: the dev
    branch a data app is configured in) or `production`.
  - `production` can carry a numeric `branch_id` when the command read the
    default branch ID from the API (workspaces, config metadata).
  - `active_branch` is the project's `branch use` choice
    (`{branch_id, branch_name}` or null), also when the command did not use it.
  - `role` is `source` for the `Source:` cases above, else `target`.
- **No `targets` key means the command chose no branch**: it has no
  `--branch` and never uses the active branch (`project list`, `token list`,
  storage listings without `--project`), it failed on an unknown alias, or it
  refused to run because it needs a branch and got none. It does not mean
  production.
- **`--branch 0` means production.** The API clients always sent 0 to the
  production endpoint. Before 0.96.1 the config, flow, schedule and
  notification commands used the active branch for `--branch 0` instead.
- **`--dry-run` reports the same target as the real run.** `flow delete
  --dry-run` and `flow schedule-remove --dry-run` now put the resolved branch
  in `would_delete.branch_id` (before: the raw `--branch` value, so null under
  an active branch).
- **`workspace list` / `workspace detail` use the active branch.** The
  `Info: Using production branch for read` line they printed was wrong: the
  workspace service has used the active branch since v0.42.0. They now print
  `Target:` with the branch they use.
- **`branch use` and `branch create` save the branch name** next to the ID
  (`active_branch_name` in `config.json`). It shows in `Target:` and in
  `branch_name`. A branch renamed later keeps the saved name until the next
  `branch use`. An active branch set by an older version has no name.
- `kbagent serve` responses do not carry `targets` (REST reporting: #791).

## `--project` takes a project ID as well as an alias

*(since 0.96.1)* (CLI-22)

- **A registered project's numeric ID works wherever `--project` takes an
  alias.** `kbagent config list --project 9840` runs against the alias whose
  stored `project_id` is 9840. The same applies to `KBAGENT_PROJECT`,
  `kbagent project use 9840` (it pins the alias), and to the `kbagent serve`
  `{project}` / `{alias}` path parameters and `?project=` / `?alias=` /
  `?stack=` (on `/auth/*`) query parameters.
- **The other CLI options that name a registered alias take an ID too:**
  `config clone --target-project`, `sync clone --target`, `semantic-layer
  promote --from-project/--to-project`, `semantic-layer diff
  --project-a/--project-b`, and `--stack` of `auth login` / `login-password`
  / `status` / `logout` / `register-projects` (a stack URL is used as before).
- **`kbagent serve` translates path and query parameters only.** A project in
  a request body (for example `target_project` of the config clone route, or
  the semantic-layer `from_project` / `to_project` / `project_a` /
  `project_b`) still needs the alias.
- **An alias wins.** When the alias `1234` belongs to project 5555,
  `--project 1234` means that alias, not project 1234. The CLI then prints a
  warning on stderr, in `--json` mode too (stdout stays one JSON document):
  `'1234' is an alias of project 5555; project ID 1234 is registered as
  'prod'. Pass 'prod' to use that project.`
- **An ID registered more than once is an error, never a guess:**
  `CONFIG_ERROR`, exit 5 (HTTP 400 over serve), and the message lists each
  matching alias with its stack. A project ID is unique only per stack, and
  one project can be registered under two aliases (two tokens). One
  exception: when every match is on the same stack and exactly one of them is
  a session (`auth login`) alias, that alias is used.
- **Output names the alias, not the ID.** `targets[].project_alias` and the
  `project_alias` fields in results carry the resolved alias. Human mode also
  prints `Project ID 9840 resolved to alias 'prod'` on stderr, before the
  `Target:` line.
- **An ID that matches nothing is still "not found"**; the message names the
  missing alias and adds that `--project` and the other project options also
  take a registered project's ID. A project registered without a stored
  `project_id` (an old entry) is never matched by ID -- re-add it with
  `project add` to store the ID.
- **`project current` with an ambiguous `KBAGENT_PROJECT`** keeps the value as
  typed, reports `env_points_to_configured_project: false` (commands using it
  fail) and puts the ambiguity message in the new `env_error` field.
- **Not translated where `--project` is no registry lookup.** On 0.x,
  `project add --project` and `project create --project` take the value as
  the new alias. *(updated 1.0.0)* The option is `--alias` (also on 0.100.3
  and later), and 1.0.0 removes `--project` of these two commands.
  `lineage show --project` filters the aliases inside an offline graph file.
- **`project invite --file` changed:** a `project` column value now
  follows the same rules -- an alias wins over a project ID, and an ID
  registered more than once fails that row with the list of aliases. Before,
  an all-digit value was always taken as an ID, and the first project with
  that ID was used. A `project_id` column value is still only an ID. One
  difference from `--project`: when a digits-only alias is also the project ID
  of a different registered project, the row fails and names both, because an
  invite grants membership and a bulk run must not guess the project.

## A semantic-layer dataset `fqn` is the table's real warehouse location, not `"KEBOOLA"`

*(since 0.95.0, #761)*

- **`semantic-layer add dataset` and `semantic-layer build` used to write
  `"KEBOOLA"."<bucket-id>"."<table>"` for every dataset.** No project has a
  `KEBOOLA` database (Snowflake answers `Database 'KEBOOLA' does not exist or
  not authorized`), so the model looked valid while every consumer that pastes
  the `fqn` into SQL -- Kai, data apps, AI SQL generation from semantic
  context -- failed. Metrics generated by `build` embed the same `fqn` in
  their `sql` (`COUNT(*) FROM <fqn>`).
- **The `fqn` now comes from Storage**: the owning bucket's `backendPath`,
  exposed on `storage table-detail` as `backend_path` and the quoted
  `sql_path` (e.g. `"KBC_USE4_5024"."out.c-bucket"."table"`; the database is
  `KBC_<STACK>_<PROJECT>` on some stacks, `SAPI_<PROJECT>` on others). Never
  rebuild it from the tableId yourself.
- **A LINKED bucket's tables live in the SOURCE project's database AND
  schema.** `"<consumer-db>"."in.c-linked-bucket"."table"` does not resolve
  either; the working path is `"<source-db>"."<source-bucket-id>"."table"`,
  which is what `sql_path` returns.
- **Behavior change: `add dataset` now needs the table to exist** (one
  table-detail call). Pass `--fqn FQN` to store a value verbatim and skip the
  lookup (e.g. a view outside Storage). A table whose location Storage does
  not report fails with `VALIDATION_ERROR` naming `--fqn`; `build` aborts
  before any write in that case.
- **`build --types-workspace` / auto type resolution** queries
  `INFORMATION_SCHEMA.COLUMNS` in that same database and schema. Before, the
  Snowflake query also targeted `"KEBOOLA"` and every alias / linked table
  landed in `type_resolution_errors`.
- **Existing models are still broken until repaired.** `semantic-layer
  validate --deep` reports each affected dataset as an `FQN_MISMATCH`
  warning whose detail names the expected location. Repair: `semantic-layer
  export`, replace each dataset's `fqn` -- and the same string inside every
  metric `sql` -- with that table's `storage table-detail` `sql_path`, then
  `semantic-layer import --file ... --type datasets --type metrics --overwrite`.
  Do not just swap the database name: linked-bucket datasets need the schema
  changed too.

## An HTTP 401 is not automatically a bad token

*(since 0.92.0, #711)*

- **`INVALID_TOKEN` no longer covers every 401.** When the upstream 401 body
  says something that does not describe a bad or expired credential, kbagent
  reports `ErrorCode.AUTH_REJECTED` and a message that quotes the server
  verbatim instead of asserting the token is invalid. **Rotating the
  token does not fix an `AUTH_REJECTED`**; verify the token against another
  endpoint on the same stack, then escalate with the exceptionId.
- **The reported trigger case has its own, more specific mapping: a
  `semantic-layer` / `sl` WRITE needs a project-admin token.** The
  Metastore's 401 `{"exception": "Failed to create project scope"}` is its
  admin-token gate: writes (add/edit/remove/import/promote/build/scope
  add|remove|set|request-*) require the token's Storage Admin role to be
  `admin` -- a master token qualifies, so does any other project-admin
  user's token -- and this opaque 401 was how it answered a valid non-admin
  token, on every call, while `project status` reported the token healthy
  (issue #711; the underlying `MasterTokenRequiredError` was swallowed
  server-side). kbagent reclassifies exactly that 401 to
  `ErrorCode.MISSING_MASTER_TOKEN` with the remedy in the message. Fix:
  check `kbagent project info` -> `is_master_token`, and register a
  project-admin token (`kbagent project edit --project P --legacy-token --token-stdin` *(since vNEXT)*). Do NOT escalate
  this one to support -- it is by design.
  - **(updated 0.97.0 -- PSGO-282, go-monorepo#596):** the "every call"
    part above is now history. The Metastore no longer requires a master
    token for a plain read (`show`, `model list`, `search-context`,
    `get-context`, `validate`, `diff`, `scope get`, `scope request-list`) --
    any valid, non-disabled, non-expired Storage token works. Only writes
    still hit this gate. `MISSING_MASTER_TOKEN` on a read now means either
    an outdated kbagent replaying the old client-side reclassification, or
    a metastore deployment that predates the fix -- not a real requirement.
    See [Metastore no longer requires a master token for reads
    (PSGO-282)](#metastore-no-longer-requires-a-master-token-for-reads-psgo-282)
    below for the full writeup.
- **Exit code is unchanged: 3, same as `INVALID_TOKEN`.** All three are
  authentication-class failures; only the diagnosis differs. A script
  branching on `$?` sees nothing new -- one branching on
  `error.code == "INVALID_TOKEN"` must now also accept `AUTH_REJECTED`
  and (on metastore calls) `MISSING_MASTER_TOKEN`.
- **A 401 whose body is empty (or `{}`) still maps to `INVALID_TOKEN`.**
  Silence is the textbook rejected-credential response; only a server that
  actually said something else earns the new code.
- **401 / 403 / 404 now carry `[exceptionId: ...]`.** They used to raise
  before the id was appended (it reached only 5xx messages), so the one
  handle Keboola support traces an incident by was dropped on exactly the
  auth errors where the fault was server-side. Quote it when escalating.

## Workspace create/delete and `storage file-delete` run as Storage jobs

*(since 1.2.0)*

- **`workspace create` (headless), `workspace from-transformation`,
  `workspace delete` / `workspace gc` and `storage file-delete` send
  `?async=true` and wait for the Storage job.** The synchronous variants are
  deprecated in the Storage API. A missing workspace or file is still a 404
  on the request itself (the API checks existence before enqueueing).
- **A job that fails is `STORAGE_JOB_FAILED` (exit 1), one that outlasts the
  wait is `STORAGE_JOB_TIMEOUT` with `details.job_id`.** Workspace jobs wait
  up to 5 minutes. A timed-out create is NOT retryable (`retryable: false`):
  the job keeps running and may still produce a workspace, so its
  `keboola.sandboxes` config is kept -- check `workspace list` before
  retrying. A failed create job trashes the config like a refused request.
- **A timed-out `workspace delete` (`STORAGE_JOB_TIMEOUT`, `retryable:
  false`) still trashes the workspace's `keboola.sandboxes` config.** The drop
  keeps running; follow it with the `storage job-detail --wait` command in the
  message instead of deleting again. `details` carry `workspace_id`,
  `sandbox_config_id` and `sandbox_config_trashed`; when the config could not
  be trashed, `cleanup_command` is the `config delete` that removes it. If the
  drop fails later, the workspace has no config, so `workspace gc` removes it.
  A later `workspace delete` of the same workspace never purges the trashed
  config.
- **`storage file-delete` waits up to 60 s** for its job. The SDK's
  `Files.delete` waits the same way and raises the same two codes.
- **The create job's result omits the password** on Queue v2 projects
  without the `workspace-create-show-password` feature. Snowflake is
  unaffected (key-pair; the private key is generated locally). Other
  password-login backends get the password by an immediate reset, so the
  `password` field is still filled; if the reset fails, the workspace exists,
  `password` is empty and `warnings[]` names the `workspace password`
  command. BigQuery is never reset (its secret is a service-account key under
  `connection.credentials`, which `workspace create` does not return).
- **BigQuery `user` may now be filled.** When the job result omits the
  secret, the API keeps `connection.user` (the public part of the
  service-account JSON); a response that includes the secret drops it, so
  `user` used to be empty on BigQuery.

## "No schedules found" never meant "no trigger"

*(since 0.92.0, #714)*

- **A flow has at least three automatic trigger mechanisms and kbagent used to
  see one.** `schedule list` / `schedule find` / `search` read `keboola.scheduler`
  configs only. A **table trigger** lives in a separate Storage API resource
  (`GET /v2/storage/triggers`), not a component config, so nothing in kbagent
  saw it; a **cross-project trigger** is a trigger-queue app config in a
  *different* project. A flow that was demonstrably running got reported as
  having no trigger, twice in one investigation, because "no schedules found"
  reads as "no trigger of any kind".
- **`kbagent flow triggers --project P --flow-id ID`** answers cron + table
  triggers in one call.
- **Read `cross_project_triggers_checked` before concluding anything.** It is
  `false`, and cross-project triggers are deliberately NOT returned as an empty
  list -- an empty list would read as "checked, found none". Empty output from
  this command means *"no trigger that kbagent checked"*, never *"no trigger"*.
- **Table triggers are production-only.** The Storage route is declared
  `isAvailableInBranch: false`, so there is no branch-scoped variant. `--branch`
  narrows the cron half only, and `table_triggers_branch_scoped` is always
  `false`. A dev branch's triggers cannot be listed at all.
- **`last_run: null` means "exists, never fired"**, not "disabled". Do not read
  a blank last-run as evidence the trigger is inactive.
- **`component` on a trigger is not necessarily `keboola.flow`.** The Storage
  API's own example is the legacy `orchestration`; match on
  `configurationId`, not on the component id.
- **The `?configurationId=` filter is applied server-side, and kbagent still
  narrows client-side.** The server applies both filters (exact match,
  AND-ed), so a direct API caller can rely on them; kbagent re-narrows anyway
  as defense in depth after the Notification Service precedent (accepts
  `?event=`, ignores it -- #600).
- **Listing triggers needs no elevated privilege.** The list route is a plain
  read-only Storage action scoped to the token's project -- even a read-only
  token sees every trigger. Only create/update/delete require
  `canManageBuckets`, component access, or an admin token.
- **`job detail` on a flow job carries `trigger_hint`.** A run with no
  matching cron schedule is NOT necessarily manual; the hint points at
  `flow triggers` so the investigation does not dead-end into "someone ran it
  by hand". Human mode also shows "Created by token" -- the token that created
  the job (a human's email vs a scheduler's or trigger's token) is the one
  factual provenance signal the Queue payload carries.

## Programmatic auth (browser login) needs a human to approve; sentinel tokens; session scope (since v0.80.0)

- **`kbagent auth login` always needs a human at a browser (or a device to
  type a code into) -- there is no headless/unattended path for THIS
  command.** Two hard prohibitions follow: never run it in a **foreground**
  tool shell (it blocks until the human finishes, and a foreground shell
  timeout -- typically ~120s -- kills the flow mid-flight), and never run it
  from an **unattended/headless** task at all (use `auth login-password` or a
  static Storage token there). Session tokens are deliberately not readable
  through the CLI once issued.
- **In an ATTENDED session the agent SHOULD drive the login itself**, rather
  than handing the command to the user, whenever a background shell is
  available:
  1. Run `kbagent auth login --device-code --stack <URL> --register-projects`
     in a **background** shell.
  2. Relay the verification URL and the user code to the user in chat. Both
     are printed immediately, before polling starts, and flushed: to
     **stdout** in human mode, to **stderr** under `--json` (capture `2>&1`
     there; human mode is the easier read). The CLI also best-effort opens
     the browser on the host.
  3. Confirm completion by polling `kbagent --json auth status` -- **exit 0**
     means signed in (`live`/`refreshed`/`degraded`), **exit 3** means not
     yet (`missing`/`expired`). That exit code is the completion contract;
     never re-run login blind, always check `auth status` first.

  `auth.json` is written atomically on success only, so an abandoned or
  killed login attempt corrupts nothing. `--register-projects` is fully
  non-interactive. **With no background shell available**, fall back to
  handing the exact command to the user's own terminal and waiting for them
  to confirm. **`auth login-password` (since v0.84.0, below) is the headless
  counterpart** -- it did not exist when this rule was written and does not
  fall under it.
- **The device-login panel's one-click link is conditional -- relay only what
  is actually printed (since 0.92.0).** The panel prints a pre-filled
  `verification_uri_complete` link only when the stack's device response
  includes one; a stack that returns an empty `verificationUriComplete`
  prints neither the link nor its label. Don't promise the user a one-click
  link unconditionally when relaying the panel -- check what actually came
  back and relay only those lines. The verification URL and the code are
  always present regardless. **The panel's order changed in 0.95.0**: the
  pre-filled link is now the headline ("Open this link to finish signing in
  (code already filled in):") and the type-it-yourself URL is the fallback
  under it ("Or enter the code by hand at this URL:"). It used to be the
  other way round, with the link last under "Or open this link (code
  pre-filled):" -- so a relay that keys on that old label, or that assumes
  the first URL in the panel is the manual one, now picks the wrong line.
- **`press c to copy` is absent exactly when an agent is driving (since
  0.95.0).** In a real terminal the device-login panel is followed by
  `Press c to copy the link`, and the keypress is read inside the wait
  between device-token polls. The option disables itself -- printing
  nothing, output byte-for-byte as before -- in `--json` mode, when stdin or
  stdout is not a TTY, or when no native clipboard command is installed
  (`pbcopy` on macOS, `clip` on Windows, `wl-copy` / `xclip` / `xsel` /
  `clip.exe` on Linux and WSL). A background shell is not a TTY, so the
  login you drive will not offer it: relay the link itself, never "press c",
  and do not wait for a copy that cannot happen.
- **PKCE is the default; the device flow is a fallback, not a mode switch.**
  The CLI tries the browser (PKCE authorization-code) flow first and falls
  back to the RFC 8628 device flow ONLY on a *pre-exchange* failure: no
  usable loopback browser, a callback timeout, or an SSH/container/WSL
  heuristic. `--device-code` forces the device flow unconditionally. Once the
  browser callback succeeds (the authorization code was received), there is
  **no** fallback -- an exchange failure past that point is terminal.
  Before the browser wait starts, the CLI prints a notice (since 0.99.0; to
  stderr with `--json`): it waits up to 115 s, and a browser that shows the
  project list instead of "Login complete" cannot return. The way out is
  Ctrl+C and the command the notice names: `kbagent auth login --stack <URL>
  --device-code` for the same stack (plus `--register-projects` when the
  login used it).
- **A session is USER-scoped, not project-scoped.** One `auth login` covers
  every project the signed-in user can access; which project a given command
  talks to is still chosen the normal way (`--project` / `KBAGENT_PROJECT` /
  pin) and is bound to the request via `X-KBC-ProjectId`, not by re-logging-in.
- **`--register-projects` writes a SENTINEL, not a real token.**
  `config.json`'s `token` field becomes the literal string
  `kbc-session://{project_id}` for a session-registered project alias --
  `config.json`'s schema and `CURRENT_CONFIG_VERSION` are UNCHANGED (still 1).
  Seeing that string in `kbagent --json project list` or a raw `config.json` read is
  expected, not a corrupted token. An existing alias already pointing at the
  same project+stack is left untouched (`status: "exists"`). A *suggested*
  alias never collides in the first place -- it is computed against every
  existing `config.json` key and suffixes `-{project_id}` past any clash -- so
  `status: "skipped"` only arises when you force a taken alias with
  `--alias ID=ALIAS`, or request a second alias for an already-registered
  project. An existing entry is never overwritten either way.
- **Registered aliases derive from the project NAME, never the numeric
  project id.** Before 0.96.1 `--project 9840` never resolved; since then it
  resolves once the project is registered (see "`--project` takes a project
  ID as well as an alias"). `login`'s
  accessible-projects table shows a numeric `id`, but the alias
  `--register-projects` (or `auth register-projects`, or the login picker)
  writes is a slug of the project *name* (e.g. `jirka-bq-sox`), suffixed
  with `-{project_id}` only on a name collision. Passing the raw id as
  `--project` is the single most common mistake right after a first login;
  the fix is `kbagent project list` to see the real alias, not re-running
  login. `kbagent auth register-projects [--stack] [--all] [--project-id ID
  ...] [--alias ID=ALIAS ...] [--yes]` (0.80.0+) registers an EXISTING
  session's projects without re-logging-in -- `--all`/`--project-id` are
  non-interactive and safe for an agent to run once a human has confirmed
  the session is live; omitting both starts an interactive arrow-key +
  spacebar checkbox picker (every not-yet-registered project preselected,
  `a` toggles all, `enter` accepts) followed by a single `Edit aliases?`
  confirm (default no) that only opens a per-project alias prompt if opted
  into -- falls back to the original typed `numbers`/`ranges`/`all`/`none`
  prompt on a piped stdin or a terminal without real interactive
  capabilities. Either form needs a real terminal and is NOT for
  unattended/agent use -- it fails fast in a non-TTY or `--json` context
  instead of hanging on a prompt. Two
  accessible projects sharing the same name each get a distinct suggested
  alias (via the `-{project_id}` suffix) instead of the second one being
  silently skipped, unlike the original 0.80.0 `--register-projects` batch
  path. Collision handling matches `--register-projects` above: never
  overwrites an existing `config.json` entry.
- **A session works with almost every client** *(since 0.94.0)*. Only three
  features still require a static Storage token and fail FAST with
  `AUTH_NOT_SUPPORTED_ON_STACK` on a session project, naming the static-token
  fallback, rather than silently sending the `kbc-session://` sentinel as if it
  were a real credential. The authoritative list is
  `SESSION_UNSUPPORTED_FEATURES` in `services/_auth_registration.py`. `auth
  login` and `auth register-projects` print it and both ship it in `--json` as
  the additive key `session_unsupported_features` (`auth status` does **not**
  carry it), so read it from there instead of reconstructing it from memory.
  The three entries are `kbagent kai`,
  `kbagent semantic-layer token --project P --encrypt (Metastore Service)`, and the
  importable SDK (`keboola_agent_cli.Client`). `kai` needs the external
  `kai_client` library, which has no bearer path. `semantic-layer token
  --encrypt` encrypts the project's own token for reuse, and a sentinel is not a
  reusable credential. The SDK is stateless, with no config dir or session store
  to hold a bearer. Everything else now works on a session: the Scheduler
  (`flow schedule`, `flow schedule-remove`), Data Streams (`stream`), Data
  Science (`data-app`), the rest of `semantic-layer`, the AI Service
  (`docs query`, `config new`, `config examples`, `component detail`,
  `flow new`/`update`/`validate`), and Storage bucket `sharing` (the Storage API
  enforces the master privilege). If a task needs one of the three static-only
  features, register the same project again with a static Storage token
  (`project add --alias <alias2> --legacy-token --token-stdin`, 0.100.3 and later; since vNEXT the token sources need `--legacy-token`) instead of fighting the guard.
- **`dev-portal` is not on the list either.** It authenticates with its own
  Developer Portal identity (`dev-portal identity add`), never a project token,
  so a session project changes nothing there. And `flow` no longer splits:
  `flow list` / `flow detail` are plain Storage calls, `flow new` / `flow
  update` / `flow validate --project` reach the AI Service, and `flow schedule`
  / `flow schedule-remove` reach the Scheduler -- all of them accept a session's
  bearer token now.
- **`config new` works on a session project.** It fetches the component schema
  from the AI Service, which now accepts a session's bearer token, so every flag
  shape runs normally. The `--push` / `--no-files` / `--no-validate` flags still
  control which AI calls happen, but they no longer gate session support.
- **`kbagent serve` DOES serve session projects -- it is not on the fail-fast
  list.** It delegates to the same already-guarded services, so the REST API
  and web UI work against a sentinel-token project. Two things follow that are
  easy to get wrong: a session is a USER credential, so anyone holding
  `KBAGENT_SERVE_TOKEN` acts as the signed-in user for every session-backed
  project the server exposes (treat that token as equivalent to the user's own
  credential, or serve static-token projects instead); and when the session
  expires at runtime the server answers **HTTP 401 with
  `error_code: SESSION_EXPIRED`**, which no request payload can fix -- a
  browser login only completes on the host, so a human has to run
  `kbagent auth login` there.
- **`project refresh` and `org setup --refresh` SKIP session projects, and
  `--force` does not override that.** There is no static token to replace: the
  credential lives in `auth.json` and its access token rotates on its own. The
  project appears under `skipped` with that reason instead of raising or being
  silently converted. A deliberate single-project conversion to a static token
  is `project edit --legacy-token --token-stdin` (next bullet; `--legacy-token` since vNEXT).
- **A new token on a session project is allowed, warns, and converts.** The project becomes a static-token project, which means
  `auth logout --remove-projects` will no longer clean that alias up -- use
  `project remove` when done with it. The warning text is identical in
  `--dry-run`; in `--json` it arrives in an additive top-level `warnings`
  array, so a consumer must not assume the key is absent.
- **`--token VALUE` puts a Storage token in the user's shell history; use
  `--token-stdin` instead** (since 0.99.0). `project add` and `project edit`
  both take four mutually exclusive sources (a second one is exit 2):
  `--token-stdin` (hidden prompt on a TTY, reads a pipe otherwise),
  `--token-file PATH`, `--token-env NAME`, and `--token VALUE`. Never hand a
  person a `--token VALUE` command. If they can run it themselves, give them
  `--token-stdin`. If you must run it, ask them to write the token to a file
  and pass `--token-file`. In CI use `--token-env`. `--token VALUE` warns on a
  terminal that the token is now in the history. *(since vNEXT)* All token
  sources are legacy input: pass `--legacy-token` (or set
  `KBAGENT_LEGACY_TOKEN=1`) alongside, or the command emits a
  `LEGACY_TOKEN_DEPRECATED` warning; a future release requires the flag.
- **`--token-file` deletes the file it read** (since 0.99.0). Only after the
  command succeeds -- never on `--dry-run`, never after a failure, so a bad
  token does not cost the user the file. `--keep-token-file` turns the delete
  off for a read-only mount. A delete that fails is a warning, not an error.
  Note that this unlinks the file; it does not scrub the bytes off the disk.
- **`project edit` ignores `KBC_TOKEN`; `project add` reads it** (since
  0.99.0). Not an oversight. A new token rewrites the alias's `project_id` and
  `project_name` from whatever it verifies as, and nothing checks that the
  token belongs to the same project, so an exported `KBC_TOKEN` could silently
  repoint an alias at a different project during a plain `--new-alias`. Name
  the variable with `--token-env KBC_TOKEN` if you do want it read there.
- **`auth logout --remove-projects` needs the `admin` permission class, the
  bare `auth logout` only `write`** (since v0.80.0). The flag deletes
  `config.json` entries, the same observable effect as `project remove`, so a
  policy denying `cli:admin` blocks the flag while still letting the session be
  ended. `permissions list` shows it as its own row,
  `auth.logout --remove-projects`.
- **To find out which credential mode a project uses, read `auth_mode` --
  never parse the token.** `kbagent --json project list | jq '.data[].auth_mode'`
  (also on `project status` and `project info`, and over HTTP on `/projects`,
  `/projects/status`, `/projects/{alias}/info`). Exactly two values, `session`
  and `static`; the field is **always present and never empty**, including on a
  row synthesized for a project whose connection failed, so branch on it rather
  than testing for absence. The human tables show it as an `Auth` column
  (`project list`: before `Token`; `project status`: after `Status`) and
  `project info` as an `Auth` row above the Token rows. A session project's
  human `Token` cell is a dash -- the sentinel is not a credential and masked
  (`kbc-...9840`) it reads like a truncated real token. **`--json` `token` is
  unchanged** (`mask_token(...)`): that contract did not move, so do not expect
  a dash there. `project current` / `project add` / `project edit` carry no
  `auth_mode` by design -- `current` answers which alias is effective (and can
  report a `KBAGENT_PROJECT` override naming an alias absent from the config),
  the other two are write confirmations.
- **A session refresh that times out is a NETWORK error (exit 4), not a
  session error (exit 3) or a config error (exit 5).** `TIMEOUT` /
  `CONNECTION_ERROR` mean the auth service was slow or unreachable, not that
  the login died -- do not tell the user to log in again. The refresh is a
  single attempt under a short budget by design (a retry would re-present the
  same refresh token, which is exactly the replay the server's grace window
  forgives), so the remedy is simply to re-run the command. Only
  `SESSION_EXPIRED` / `SESSION_NOT_FOUND` mean "log in again".
- **An older (pre-0.80.0) kbagent build has no sentinel awareness at all.** A
  session-registered project opened on an old CLI gets an opaque 401 on a
  plain `X-StorageApi-Token` call; a few consumers that treat the token as
  *data* rather than a header (`semantic-layer token --encrypt`, `kai`,
  `sharing`'s master-token fallback) fail differently still. Upgrade first --
  do not try to work around it.
- **Tokens are plaintext in `auth.json` (0600), a sibling of `config.json`.**
  Deliberate RFC 8628 deviation, same posture as the static tokens already in
  `config.json` (see `docs/programmatic-auth-login-plan.md` section 4.2). CI
  and any headless/unattended runner has two options since v0.84.0: `auth
  login-password` (below) if account credentials for this purpose exist, or
  a static Storage token otherwise -- browser login (`auth login` itself)
  still has no non-interactive path by design, and is out of bounds for an
  unattended task regardless of how it is shelled out. An **attended**
  session is the other case entirely: there an agent may run it in a
  background shell and relay the code (see the first bullet of this section).
- **Feature-flagged per stack.** A 404 from any `auth` endpoint means browser
  login is not enabled on that stack (not a wrong URL or a bug) -- the CLI
  reports it as `AUTH_NOT_SUPPORTED_ON_STACK` and suggests a static token.
- See `auth-workflow.md` for the end-to-end login -> register -> status ->
  logout walkthrough and PKCE-vs-device troubleshooting.

## `auth login-password` is the CI-safe, headless exception to "browser login needs a human to approve" (since v0.84.0)

- **Password-grant login, no browser, safe for an unattended agent task**:
  `kbagent auth login-password --email E (--password-stdin | --password P |
  KBC_LOGIN_PASSWORD) [--totp-secret SEED | KBC_LOGIN_TOTP_SECRET]
  [--register-projects]`. This is the deliberate carve-out from every "human
  at a browser" rule above -- an agent MAY run it directly when the task was
  given real account credentials for this purpose, the same way it may run
  any other kbagent command with a supplied secret.
- **`--totp-secret` is the base32 TOTP *seed* (the enrollment secret), never
  a live 6-digit code.** kbagent computes the current code itself
  (stdlib-only RFC 6238); no human ever types a code into this flow. An
  account with WebAuthn/passkey-only MFA cannot be resolved here -- the
  server rejects it and the CLI raises `AUTH_MFA_INVALID` (new error code,
  exit 3, see the table below); fall back to `kbagent auth login` for that
  account -- backgrounded and relayed by the agent if the session is
  attended, handed to the user's terminal otherwise.
- **A wrong password reports a plain "invalid email or password", not the
  generic session-oriented `INVALID_TOKEN` wording** -- there is no
  client-level token in this flow, only a submitted credential the server
  rejected. A 403 (SSO-enforced account, or an admin whose MFA this grant
  cannot resolve) surfaces the server's own message and names `auth login`
  as the fallback. A 429 reports when the account's rate-limit window
  resets rather than a bare `API error 429`.
- **The session this produces is stored in `auth.json` exactly like a
  browser-login session** (same `auth_mode: session`, same
  `--register-projects` contract, same session-unsupported-feature restrictions above) with one
  privilege difference worth knowing: for an MFA-enabled account it carries
  a live 3-hour sudo window that a browser-login session usually does not
  (see `docs/auth.md`) -- treat the credentials backing it with the same
  care as any other long-lived secret, not as a lesser one than a scoped
  Storage token.

## `project create` makes a project nobody owns until a human clicks

*(since 0.95.0, DMD-1940)*

- **It is the only kbagent command that works from nothing** -- no account,
  no token, no `auth login` first: `kbagent project create --url URL
  [--project ALIAS] [--name NAME] [--backend snowflake|bigquery]
  [--sync-backend-init]`. One call provisions the project, stores the
  returned project-pinned session in `auth.json`, and registers it in
  `config.json` under the `kbc-session://` sentinel, becoming the default
  project when nothing else was registered.
- **The project it creates belongs to NOBODY, and stays that way until a
  human opens `confirm_url`.** That link is single-use, expires in days, and
  is the only path to ownership -- relay it to the user verbatim and do not
  treat the command as finished before they have used it. An unconfirmed
  project is a billable orphan that also holds a slot against the stack's
  unconfirmed-project cap.
- **Losing the terminal is recoverable; losing the claim window is not.**
  `kbagent auth status` re-prints the pending link (`agent_confirm_url` in
  `--json`) for as long as the claim is outstanding, and empty on every
  ordinary login session.
- **Confirming REVOKES the session `project create` gave you.** That is by
  design, not a failure: after the human confirms, run `kbagent auth login
  --stack URL`. The registered alias keeps working across it, because the
  sentinel keys on project id + stack, never on the session id. Do not
  blind-retry commands that start failing right after a confirmation -- check
  `auth status` first.
- **Refuses when a session for that stack already exists** (exit 5,
  `CONFIG_ERROR`). `auth.json` holds one session per stack, so provisioning
  would replace a real login -- and anyone who already has a session has an
  account, and should create the project in the Keboola UI instead. The same
  check runs again after the POST, and there it can fail with a project
  already created (a racing `project create`, or a `login` that finished
  first): that exit-5 message **carries the new project's id and its confirm
  link**. Read it and relay the link -- discarding it because the exit code
  was non-zero is what orphans the project.
- **The command is always registered; the CAPABILITY is not.** It is gated by
  the `agent-provisioning` stack feature
  (`STACK_FEATURES__AGENT_PROVISIONING`), which is off on most stacks, so
  `kbagent project create --help` working tells you nothing about whether the
  stack will accept it. A stack without the feature answers 404, mapped to
  `AUTH_NOT_SUPPORTED_ON_STACK` (exit 5 since 1.0.0, exit 1 before); the message names the missing
  feature, the flag an operator flips to enable it, and how to connect an
  existing project instead. That is a stack capability, not a broken URL and
  not a credential problem -- do not retry it, do not go looking for a token,
  and do not report it as a kbagent bug.
- **Never auto-retried, on any status.** The POST is not idempotent: every
  success creates an organization, a billable project and a credit grant, so
  a 5xx/429 comes straight back to the caller (a 503 is stack-wide
  provisioning contention and means nothing was created). Retry deliberately,
  once, if at all.
- **A timeout is two different events, and the error says which.** A connect
  timeout never reached the stack -- `retryable: true`, run it again. A READ
  timeout means the POST was delivered and may well have succeeded:
  `retryable: false`, and the message says not to repeat it. Do not re-run on
  that one -- check `kbagent auth status --stack URL` instead, which prints
  the stored session and its claim link if a project was in fact created.
  Branch on `error.retryable`, never on the word "timed out".
- **Without `--sync-backend-init` the storage backend initializes in the
  background** and the result carries a warning saying so -- the first Storage
  command against the new project may fail until it lands. Passing the flag
  holds the request open until the backend is ready and raises the read
  timeout to 300 s for that call, which can outlast an agent's own foreground
  tool-shell timeout -- prefer the async default there and poll Storage
  yourself.

## `doctor`'s `claude_plugin` check: `warn`/`skip` is not a setup failure (since v0.92.0, #704)

- **The plugin is an upgrade, not a prerequisite.** `kbagent context` gives
  any agent the full CLI surface without the plugin installed at all, so a
  `warn` (plugin missing) or `skip` (`~/.claude/` absent) on this check does
  not mean setup failed -- do not tell the user to stop and install the
  plugin before continuing.
- **The check sees only Claude Code's own on-disk cache**
  (`~/.claude/plugins/cache/...`). A plugin installed from another client of
  the same marketplace (e.g. Cursor) is invisible to it, so `warn`/`skip`
  there is a detection gap, not evidence the plugin is actually missing.

## MCP passthrough is REMOVED (since v0.85.0)

- **`tool call` / `tool list` / `agent --type mcp_tool` / the `/mcp/*` serve
  routes no longer exist** (epic #390 phase 3, deprecated since 0.74.0).
  Proposing any of them produces a usage error, not a warning. Every tool the
  catalog exposed has a native command: the full tool-to-command map is
  `docs/mcp-migration.md` in the kbagent repo -- consult it whenever a user,
  an old script or an old runbook names a tool (`update_config`, `get_configs`,
  `query_data`, ...).
- **`keboola-mcp-server` itself is unaffected** -- it is a separate
  distribution that still works with Claude Desktop / Cursor. What changed is
  that kbagent no longer installs or auto-updates it: keep it fresh with
  `uv tool install --upgrade --prerelease=allow keboola-mcp-server` (the
  pre-release flag is still required -- see #324). `kbagent version` reports
  kbagent only (no `dependencies` key) and `kbagent doctor` has no `--fix`.
- **Persisted `mcp_tool` agent tasks are tombstoned, not deleted.** They
  survive an `agents.json` load/save round-trip untouched, the scheduler skips
  them instead of firing them, a manual `agent run` records an error naming
  the migration guide, `agent list` marks the row, and `kbagent doctor`
  reports them as FAIL (`mcp_tool_tasks`; `details.tasks[]` in `--json` lists
  the task ids -- the native command is NOT in the payload, look it up in
  `docs/mcp-migration.md`).
- **There is NO migration command, by decision.** The old parity map knew
  which native command replaces a tool, but not how to map arguments:
  `mcp_tool` params are the tool's own `input` dict (`componentId`) while the
  CLI takes flags (`--component-id`), and for several tools the shape differs
  too. Guessing the argv of a scheduled WRITE task that then runs unattended
  is the worst place to be wrong.
- **Recipe for migrating one task** (this is the whole procedure):
  1. `kbagent --json doctor` -> `checks[].details.tasks[]` for the affected
     task ids.
  2. Read that task's `action.params.input` from `<config_dir>/agents.json`
     (or `kbagent --json agent show --task-id <id>`) -- those are the values to carry over.
  3. Look the tool up in `docs/mcp-migration.md`, then
     `kbagent <native command> --help` -> map each input key to its flag. This
     is the step no tooling does for you; the naming differs per tool.
  4. `kbagent agent create --name ... --cron ... --type cli_command --argv ...`
     with the result, verify it once with `kbagent agent run --task-id <new-id>`, then
     `kbagent agent delete --task-id <old-id>`.
- **`agent update` CANNOT change a task's action** -- it patches name, cron,
  enabled/manual and the trigger only, so `--type` / `--argv` are not options
  there and exit 2. Migration therefore means create-new + delete-old, which
  has one trap: **the task id changes**. `Trigger.task_id` chains tasks by id,
  so if any OTHER task has `--trigger-task-id <old-id>`, repoint it with
  `kbagent agent update --task-id <that-task> --trigger-task-id <new-id>` BEFORE deleting
  the old one, or the chain breaks silently. Check with
  `kbagent --json agent list` and grep the `trigger` blocks for the old id.
- **`tool:read` / `tool:write` / `tool:destructive` permission patterns are
  inert.** A persisted policy still LOADS with them, but they match nothing --
  so a `mode="deny"` policy whose only read allowance was `tool:read` now
  denies everything (fail-closed). Re-run `kbagent permissions set` with
  `cli:read` if that was your setup.

## Native parity commands

- **These commands are the native answers to tools the removed passthrough
  used to expose**: `docs query`, `config examples`, `semantic-layer schema`,
  `component sync-action`, `transformation create|show|edit`, `flow examples`.
  `query_data`'s CLI answer is `workspace query`. **VERSION GATE**: below
  0.73.0 they do not exist. (The passthrough itself is gone since 0.85.0 --
  see the removal section above; `tool:*` permission patterns are inert.)
- **`component sync-action --row-id` merge is SHALLOW**: row
  `parameters`/`storage` top-level keys replace the root's wholesale -- a row
  that sets `parameters.db` replaces the ENTIRE root `db` object, it does not
  deep-merge into it.
- **`component sync-action` forwards the root `authorization` and `runtime`
  blocks** *(since v0.89.0)*. `authorization.oauth_api.id` is the OAuth broker
  reference the sync-actions service resolves and decrypts before invoking the
  component. Below 0.89.0 kbagent sent only `parameters` + `storage`, so EVERY
  sync action on an OAuth / Service-Account component (`keboola.ex-linkedin-ads`
  and friends) died with an opaque **empty-body 400** -- the component crashed
  before its own error handling could name the missing credential, so the
  failure looked like a broken action rather than a missing block. If you see
  that empty 400 on an OAuth component, check the kbagent version first. Both
  blocks are taken from the ROOT configuration only -- a `--row-id` never
  overrides them (docker-runner contract) -- and are forwarded only when
  non-empty, so a component without them sends exactly the same body as before.
  Matches keboola-mcp-server's `run_sync_action`.
- **`transformation edit` ids are positional and renumber** after every
  structural op -- always `transformation show` immediately before `edit`
  (fresh-fetch rule). `--storage` REPLACES `configuration.storage` wholesale.
- **`semantic-layer schema` resolves the default schema VERSION** -- the bare
  metastore endpoint returns only a `{versions: [...]}` listing (the upstream
  keboola-mcp-server tool ships that listing as-is; the CLI fetches the real
  document and reports `schema_version`).
- **`docs query` vs `kai ask`**: `docs query` is documentation-only RAG (any
  token, no feature flag, no project data); `kai ask` sees project data but
  needs the master token + `agent-chat` feature.

## `token` group mints/rotates/revokes SCOPED Storage tokens; secret shown ONCE

- **`kbagent token create --project P --description D [--bucket-write B ...]
  [--bucket-read B ...] [--component-access ID ...] [--can-read-all-file-uploads]
  [--can-manage-buckets] [--can-manage-dev-branches] *(the last two since vNEXT)*
  [--expires-in N]`** mints a NEW Storage token scoped by bucket permissions,
  `token refresh --token-id ID` rotates the secret in place, `token delete
  --token-id ID` revokes. All three back the SDK facade
  (`Client.create_scoped_token` / `refresh_token` / `delete_token`) and the same
  service layer.
- **`create` requires a MASTER (admin) token — `canManageTokens` alone is NOT
  enough.** A non-master token carrying the flag is the Storage API's
  "impossible state" (`CreateTokenVoter` `LogicException` → generic 500, issue
  #599) — exactly the shape `org setup` / `project refresh` mint. Since v0.89.0
  `token create` pre-flights `isMasterToken` and fails fast with
  `MISSING_MASTER_TOKEN` (exit 3) naming the fix (`kbagent project edit
  --project ALIAS --legacy-token --token-stdin`; `--legacy-token` since vNEXT).
- **That defect is CREATE-ONLY — `refresh` / `list` / `delete` are NOT
  master-guarded.** `RefreshTokenVoter` lets any token rotate **itself** and a
  `canManageTokens` token rotate another, so rotating a leaked device token
  from an `org setup` project token works and kbagent deliberately does not
  block it (the incident path is the last place to add a credential upgrade
  step). Do not "fix" a failing `refresh` by hunting for a master token — read
  the actual error. A narrowly-scoped device token has neither privilege, so
  you still cannot bootstrap tokens from a token you just minted.
- **`token refresh` does not write the new secret back to `config.json`.** The
  value is printed once, exactly like `create`. Rotating the very token an
  alias uses therefore leaves that alias holding a dead value — follow it with
  `kbagent project edit --project ALIAS --token-stdin` or the next command
  fails on auth.
- **The secret is a ONE-TIME reveal.** `create` / `refresh` print the token value
  once (human mode: inside a Rich panel; `--json`: the `token` field). It is never
  retrievable again — persist only the `id` (to revoke/refresh later) and `expires`.
  Lost the secret? `token refresh --token-id ID` mints a new one.

## Files-upload permission: `canReadAllFileUploads` gates READING, not the UPLOAD

- **Any valid Storage token can upload its OWN Files.** Uploading is NOT gated by
  `canReadAllFileUploads` or by `componentAccess`. `canReadAllFileUploads` controls
  whether the token may *read/list other tokens'* file uploads — it has nothing to
  do with the upload action itself. `componentAccess` is unrelated to Files entirely
  (it scopes which components' configs the token may touch).
- **To scope a DEVICE token that uploads into a bucket, grant
  `bucketPermissions[<sinkBucket>]=write`** (`token create --bucket-write
  in.c-otlp-<source>`). That write grant on the destination bucket is the
  load-bearing scope — not `--component-access`, not `--can-read-all-file-uploads`.
- Practical enrollment pairing: `stream create-source` provisions the OTLP source +
  its `in.c-otlp-<source_id>` sink bucket, then `token create --bucket-write
  in.c-otlp-<source_id> --expires-in 3600` mints exactly the token the device holds.

## `stream create-source` uses a NORMAL Storage token — there is NO master-token gate

- Creating a Data Streams source (`kbagent stream create-source` /
  `Client.create_stream_source`) authenticates with the ordinary project Storage
  token — **NOT** a master token. There is **no `stream.api.masterTokenRequired`
  error code**; do not code against one or tell a user they need a master token.
- The documented create-time errors are `stream.api.sourceAlreadyExists` (HTTP 409
  — use `stream create-source --if-not-exists` to make it idempotent) and
  `stream.api.resourceLimitReached` (HTTP 422 — the project hit its source quota).

## `sync status` + `doctor` flag plaintext `#`-secrets in synced configs (since v0.55.0)

- **What it catches.** The v0.54.0 fix is forward-looking -- it does NOT
  retroactively encrypt secrets written by older versions. This audit finds
  them: an **in-sync** config/row (local file hash == manifest `pull_hash`)
  whose `#`-prefixed value is still plaintext means the remote holds it
  unencrypted (it passed through the sync baseline unencrypted).
- **`sync status`** adds a `plaintext_secret_warnings` array (`--json`) / red
  block (human) listing affected configs + key *paths* (never the secret
  values). It prints even when there are no local changes.
- **`doctor`** adds a `sync_secrets` check: `warn` (with the affected configs)
  when the current dir is a sync working tree (`.keboola/manifest.json`) holding
  plaintext secrets, else `pass`; `skip` outside a sync tree.
- **Pending edits are NOT flagged.** A locally-edited-but-unpushed config (hash
  != `pull_hash`) is skipped -- a `sync push` on >=0.54.0 encrypts it on write,
  so flagging it would be noise. Only already-synced plaintext is a real leak.
- **Remediation in the warning:** re-push on >=0.54.0 to encrypt AND **rotate**
  the credential -- config version history keeps the old plaintext. Read-only,
  no API call.

## `--change-description` is the version audit line; `--description` is the display name (since v0.77.0, #505)

- **Two different fields, similar names.** `config update` / `config row-update`
  accept both. `--description` overwrites the configuration's **display
  description** (the text shown in the UI, persisted on the config itself).
  `--change-description` writes the **new version's `changeDescription`** -- the
  one-line "why" in version history. Passing the wrong one either clobbers a
  description someone wrote, or buries the reason for the change.
- **Omitting it is safe.** Without the flag kbagent keeps the previous
  auto-generated default verbatim (`Updated metadata + configuration via kbagent
  config update`), so existing callers see no behavior change.
- **`--dry-run` echoes it.** The dry-run result carries `change_description`
  (JSON) / a `changeDescription:` line (human), so the audit text can be
  reviewed before the write -- unlike the version number, which does not exist
  until the PUT lands.
- **Read it back from the config, not a version list.** `config detail` returns
  the current version's `changeDescription` at the top level; there is no
  `config versions` command.
- **Not available on creates.** `config new`, `config row-create`, `flow new`,
  and `flow update` do NOT take the flag -- their client methods have no such
  parameter yet. Only the two update paths are covered.

## `config create/update` + rows auto-encrypt `#`-prefixed secrets before write (since v0.54.0, closes #378)

- **Before v0.54.0 this was a plaintext leak.** `config new --push`,
  `config update`, `config row-create`, and `config row-update` POSTed/PUT the
  configuration JSON straight to Storage **without encrypting** `#`-prefixed
  values. The Storage API stores config JSON verbatim -- it does NOT encrypt
  `#`-values server-side -- so a `#password` / `#api_token` landed readable in
  plaintext in Storage, in every config version, and was re-exposed on every
  read. (The `sync push` and variables paths already encrypted; only the
  interactive config paths skipped it.) Verified live on projects 4214 + 10539.
- **Since v0.54.0** these paths call the Encryption API first, so a read-back
  returns `KBC::ProjectSecure::...` (not the plaintext). Same service layer
  (`ConfigService`) backs the CLI and the `serve` REST config routes, so both
  are covered.
- **Fail-closed by default.** If encryption fails (or the project scope cannot
  be resolved) the write is aborted with `ENCRYPTION_FAILED` rather than
  writing plaintext. Pass `--allow-plaintext-on-encrypt-failure` (named to
  match `sync push`) to downgrade to a warning -- bootstrap/debug only.
- **Dry-run is NOT encrypted on purpose.** `config update --dry-run` shows the
  plaintext value in the diff so it stays readable and deterministic
  (ciphertext is non-deterministic); nothing is written to Storage.
- **`--set` targets a dot-path.** `--set '#password=...'` sets a *top-level*
  `#password` key, not `parameters.#password`. For a nested secret use
  `--set 'parameters.#password=...'` or a full `--configuration`. (Either way
  the value is now encrypted before write.)

## Encryption ciphertext has a different prefix per cloud; Azure was rejected (since v0.86.0, #607)

- **One project-scoped prefix per cloud.** The Encryption API returns
  `KBC::ProjectSecure::` on AWS, `KBC::ProjectSecureGKMS::` on GCP and
  `KBC::ProjectSecureKV::` on Azure (Key Vault). All three mean the same
  thing -- project-bound ciphertext -- and none of them is interchangeable
  across stacks. Never assert on a single literal prefix when checking
  whether a value is encrypted; match the whole family, or just `KBC::`.
- **Before v0.86.0 the Azure variant was missing from the data-app
  whitelist**, so on an Azure stack a *correctly* encrypted value was
  rejected as "not project-scoped" and the write aborted with
  `ENCRYPTION_FAILED` -- before anything reached Storage. Affected:
  `data-app create --git-pat-env / --git-pat-file / --git-pat-encrypted`
  (private repos were impossible on Azure) and `data-app secrets-set`.
  `data-app secrets-list --show-fingerprint` / `secrets-get` also returned an
  empty `fingerprint` + `encryption_prefix` for Azure ciphertext.
- **Fail-closed is unchanged.** Only the three project-scoped prefixes pass;
  look-alikes (`KBC::ProjectSecureKVX::`), the broader `KBC::ComponentSecure*`
  / `KBC::ConfigSecure*` scopes and plaintext are still refused, and plaintext
  is still never written to Storage.
- **The sync side had the same gap (#612).** `sync diff` / `sync status`
  redact ciphertext so it never shows up as a diff; until 0.86.0 the detector
  knew only the AWS-form prefixes, so on GCP/Azure an encrypted value stored
  under a **non-`#` key** was treated as plaintext. It now derives the whole
  family from the platform registry (8 scopes x 3 clouds + 3 legacy ciphers).
  One-time effect: such a config hashes as changed on the first run after the
  upgrade. `#`-prefixed keys were never affected.
- **If you hit `ENCRYPTION_FAILED` on a data app, check the kbagent version
  first** -- on Azure with <= 0.85.0 it is this bug, not a broken token or a
  broken Encryption API. Upgrade rather than reaching for
  `--allow-plaintext-on-encrypt-failure`, which would write the PAT in
  plaintext into Storage.

## `sync pull` / `diff` / `push` refuse a sync directory of another project

*(since 0.100.0, CLI-31)*

A sync directory belongs to one project. Its `.keboola/manifest.json` records
`project.id` and `apiHost`. `sync pull`, `sync diff` and `sync push` (also with
`--all-projects`) now compare both with the project that `--project` names. On
a difference they stop before any API call with `CONFIG_ERROR` (exit 5). The
message names both project IDs, and both hosts when the hosts differ.

Before this, only `sync init --adopt-existing` and `config new --push
--output-dir` compared the manifest project. A tree of project A used with
`--project B` was diffed against B. `push` then created A's configs in B, and
`pull` filled the tree with B's configs while the manifest still named A.

- A registered project without a stored `project_id` gets the ID from one
  token verification call. If that call fails, the command stops with
  `CONFIG_ERROR` and names `kbagent project edit --project P --legacy-token --token-stdin`
  (`--legacy-token` since vNEXT).
- A directory without a manifest behaves as before: `pull` initializes it,
  `diff` and `push` report `NOT_INITIALIZED`.
- To copy configs from one project to another, use `sync clone`. The
  promotion pipeline is not affected: its directory manifest belongs to the
  destination project.
- `sync clone` writes the target project ID into the copied manifest. For a
  target without a stored `project_id`, it reads the ID from token
  verification. An older clone of such a target wrote ID `0`; a re-run of
  `sync clone` sets the real ID.

## `sync pull` protects edits in `transform.sql` / `code.py` / `_description.md`, not only `_config.yml`

*(since 0.96.1, #792)*

`sync pull` decided "locally modified" from `_config.yml` alone. An edit that
lived only in a companion file -- `transform.sql`, `transform.py`, `code.py`,
`pyproject.toml`, `_description.md` -- was invisible to it, so when the remote
had also changed, the edit was **silently overwritten**: plain pull wrote the
remote version, and `pull --force` wrote it too instead of raising
`SYNC_CONFLICT`. `sync diff` / `sync push` always counted those files.

Now pull checks every file recorded in the manifest's `pull_extra_hashes`
(the same set diff/push merge back into the config):

- Plain pull: the config is `skipped` with reason `locally modified`, the edit
  stays, and it is still pending for `sync push`.
- `pull --force`: remote changed too -> exit 1, `SYNC_CONFLICT`, nothing written;
  remote unchanged -> preserved.
- `pull --theirs`: remote wins, as before.

Behavior change: deleting only a companion file now counts as a local edit, so
plain pull no longer re-creates it when the remote changed (diff/push already
treated it as a change). To drop local edits, use `sync pull --theirs` or delete
the whole config directory and pull.

## A procedural SQL block stays one statement

*(since 1.3.0, #954)*

kbagent splits SQL into one statement per `script[]` element in `config update` (the `sql_split` / `sql_resplit` normalizations), in `transformation create` / `edit` and in `sync push` (`transform.sql`). A procedural block now stays one element: `BEGIN ... END`, `IF ... THEN ... END IF`, `LOOP ... END LOOP`, `WHILE ... DO|LOOP ... END WHILE|LOOP`, `FOR ... DO|LOOP ... END FOR|LOOP`, `REPEAT ... UNTIL ... END REPEAT`, a `CASE ... END CASE` statement and the `BEGIN ... END` body of `CREATE ... PROCEDURE|FUNCTION|TRIGGER`. Before 1.3.0 every `;` inside the block was a boundary, and the fragments were invalid SQL. A BigQuery transformation failed at the next job run, also after a `config update` that changed only metadata (`--dry-run` showed an unrequested `parameters.blocks` change and a `sql_resplit` normalization).

- A block counts only when its opener starts a statement and its closer comes later. `BEGIN TRANSACTION;`, `BEGIN;`, `BEGIN` with a transaction mode (`READ WRITE`, `ISOLATION LEVEL ...`, `IMMEDIATE`, ...), `CASE ... END` and `IF(...)` inside an expression are not blocks. T-SQL `IF` and `WHILE` without `THEN` / `DO` split as before.
- A block that never closes splits on every `;`, as before, and so do the blocks after it.
- In an existing `sync` tree, a config whose remote `script[]` element holds a whole block shows once as `remote_modified` in `sync diff`. The local and remote SQL are the same: only the stored baseline was computed with the old splitting. Run `sync pull` once to refresh the baseline. A config that an older kbagent pushed as fragments shows as a local change, and the next `sync push` writes the whole block back. A `sync pull` of such a config instead writes the fragments to `transform.sql` with `/* ===== STATEMENT ===== */` markers between them.
- Snowflake Scripting `DECLARE ... BEGIN ... END` still splits the `DECLARE` section off. Wrap such a block in `EXECUTE IMMEDIATE $$ ... $$`.

## `sync push` no longer leaves phantom `REMOTE MODIFIED` drift; `transform.sql` carries statement boundaries

*(since 0.91.0, #686)*

`pull_config_hash` in `.keboola/manifest.json` is the 3-way diff's base, and it
means "the hash of this config **as the API returns it**". `sync pull` and the
remote side of `sync diff` always computed it that way. `sync push` computed it
from the **files on disk** instead -- and the two producers disagreed about
`parameters.blocks[].codes[].script`, so every multi-statement SQL
transformation deployed through `sync push` was reported
`~ REMOTE MODIFIED ... codes changed` by every later `sync diff`, forever, with
the working tree byte-identical to the remote. Only a real `sync pull` cleared
it, and the next deploy re-created it (field report: 18 phantom configs hiding
2 real UI changes across 21 projects).

- **What changed.** Push now stamps the baseline from the API's own view of
  what it just wrote -- at all six sites (config create/update, row
  create/update, and the Phase C/D link backfills). `pull_hash` and
  `pull_extra_hashes` stay disk-derived; they describe local files.
- **The same fix closes the `is_disabled` phantom.** A config (or row) disabled
  in the UI whose local YAML has no `is_disabled` key drifted permanently after
  every push for the same reason. No workaround needed any more.
- **If the config cannot be read back after the write** (a partial mutation
  response AND a failed re-read), `pull_config_hash` is left EXACTLY as it was
  and the push envelope carries a `warnings[]` entry telling you to run
  `sync pull`. Visibly stale beats confidently wrong -- push never falls back
  to a disk-derived baseline.
- **One `script[]` shape now, everywhere: one element = one executable
  statement.** That is what the Keboola runtime means by the array
  (#119/#120/#274), and `sync push` has produced it since 0.30.x. The API side
  used to collapse each code into ONE joined string, which no multi-statement
  SQL config could ever match. Non-SQL components (Python, R, custom apps) are
  unchanged -- there both sides always agreed on the single joined string.
- **`transform.sql` can now contain `/* ===== STATEMENT ===== */` marker
  lines.** They are written only when semicolons alone cannot recover the
  statement array -- i.e. when the API's elements carry no trailing `;`. A
  `;`-terminated file is byte-identical to what earlier versions wrote, so
  existing trees produce no spurious diff. This closes a SILENT failure: before
  0.91.0, a script like `["SELECT 1", "SELECT 2"]` lost its boundary on pull and
  push rewrote production as ONE statement (the `MULTI_STATEMENT_COUNT=1` crash
  shape) while `sync diff` reported "in sync".
  - Markers are guaranteed boundaries, but `;` splitting still runs INSIDE each
    marked segment -- typing `; SELECT ...` in a marked segment splits
    correctly.
  - Do not hand-write a line identical to the marker inside a statement: when
    extraction sees one it suppresses markers for that code entirely (logging a
    warning) rather than writing an ambiguous file.

**Migration -- one `sync pull` per project, then the noise is gone:**

- Each manifest entry now carries `metadata.config_hash_version` (currently
  `2`) next to a hash the current producer computed.
- An entry WITHOUT that key predates the fix, so it is compared **leniently**:
  a stored hash equal to the pre-fix hash of the SAME remote config counts as
  in sync. Every other field is pinned by that same hash, so the leniency
  cannot hide real drift -- a renamed or edited remote still reports
  `REMOTE MODIFIED`.
- `sync pull` re-runs extraction (writing the markers where needed) and stamps
  the version, which ends the leniency for that entry. `sync diff` stays
  read-only and migrates nothing.
- A migration pull will NOT overwrite an edited `transform.sql` /
  `_description.md`: unlike the ordinary overwrite-guard (which only ever
  checked `_config.yml`), the migration path checks the companion files too,
  and preserves the entry unstamped when any of them changed.
- **`sync push` refuses ONE specific legacy change** with
  `SYNC_LEGACY_BOUNDARY` (per-change error, exit 1, the rest of the push
  proceeds): a tree pulled before markers existed whose only difference from
  the remote is the lost statement boundaries. Pushing it would merge separate
  statements into one. Run `sync pull` for that project, then push again.
  Genuine SQL edits are never blocked by this guard.

## `sync push` runs the same script-shape guard as `config update`

*(since 0.91.0)*

`sync push` now runs `normalize_blocks_codes_script` -- the runtime-safety guard
`config update` and `transformation edit/create` have always run -- on every
config body it sends (create, update, and the Phase C variables backfill). After
the #686 fix above it is a no-op on the GitOps path by construction; it still
catches a hand-authored `_config.yml` that carries `parameters.blocks` inline
with NO companion `transform.sql`, which code merging passes through verbatim
(a `script` string, or one element packing several `;`-separated statements,
passes the Storage API and fails the JOB).

Each fix is surfaced -- never silent -- as a push-envelope `warnings[]` entry with
`change_type: "script_normalization"` carrying `path` / `action` / `after_length`
(printed in human mode like any other push warning, structured under `warnings`
in `--json`). `config update` keeps its own dedicated `normalizations` key.

## `sync push` fresh-CREATE writeback now updates placeholders in place

Before v0.47.0, `kbagent sync push` always **appended** new `ManifestConfiguration`
(and `ManifestConfigRow`) entries to `.keboola/manifest.json` on every CREATE.
The FIIA / scaffold emit pattern — pre-populating manifest entries with
placeholder ids before the first push — therefore produced manifests with
N placeholders + N real entries (= 2N) after one push, and every placeholder
still looked `added` on re-push (spurious duplicates on remote).

Starting in v0.47.0, the create path looks up an existing entry by
`(component_id, path)` and **updates it in place** (id, branch_id, pull_hash,
pull_config_hash refreshed; user-declared `KBC.configuration.*` metadata
preserved). When no placeholder is found, the legacy append path still fires
(so commands like `sync init` followed by direct push of newly-pulled remote
configs are unaffected).

Two follow-on contract notes:

- **Re-push idempotency comes for free.** After the first push the manifest
  holds the real ULID, so the diff engine matches against remote_configs and
  reports `status: no_changes, created: 0`. No more "every fresh-create
  emit doubles the manifest" workaround needed.
- **`KBC.configuration.*` metadata propagates on CREATE.** If a placeholder
  entry's `metadata` dict contains keys starting with `KBC.`, they are
  POSTed to the metadata API via `client.set_config_metadata` immediately
  after the create call. (updated 1.0.0) `KBC.configuration.folderName` is
  sent as the create call's `folder` field instead, never to the metadata API.
  Bookkeeping keys (`pull_hash`, `pull_config_hash`, ...) are filtered
  out by the `KBC.` prefix check. `_push_update` does **not** propagate
  metadata — use `kbagent config set-metadata` (or `config set-folder`
  for the folder) for that.

If a downstream consumer has been working around the duplication by
post-processing the manifest, drop that workaround. The single-entry
manifest is the new contract.

## `sync push` fresh-CREATE now resolves variable links, hoists row `values`, and `--branch` promotes the default tree

A transformation scaffolded alongside its sibling `keboola.variables` config +
default-values row is now **runnable after a single `sync push`** — no post-push
`config variables-set` workaround needed. Three things changed in the create pass:

- **Row `values` are no longer dropped.** A `keboola.variables` values row whose
  scaffold `_config.yml` has top-level `values: [...]` but no `_keboola` block
  now hoists `values` into the API body (the push callers pass the known
  `component_id` into `local_row_to_api`). Pre-0.47.2 the row was created with an
  empty `configuration.values`.
- **Rows whose parent config was created in the same push now succeed.** Push runs
  in ordered phases (configs first, then rows); a row's `parent_config_id` is
  remapped from the diff-time placeholder to the freshly-assigned ULID before
  `create_config_row`. Pre-0.47.2 this raised `PARENT_CONFIG_NOT_TRACKED`.
- **`variables_id` / `variables_values_id` are rebound to ULIDs.** After the
  variables config + its values row are created, a backfill pass PUTs the
  transformation's corrected `configuration.variables_id` / `variables_values_id`
  (via `update_config`, NOT `set_variables` — that would create a *second*
  variables config), rewrites the local `_configuration_extra`, and refreshes the
  manifest hashes so a re-push is clean. Pre-0.47.2 the remote kept placeholder
  strings and `job run` failed with `Variable configuration "<placeholder>" not
  found`. When the placeholder can't be matched exactly but exactly one
  `keboola.variables` config was created this push, it binds to that one with a
  warning; zero or ambiguous (>1) matches surface a `variable_link` entry in the
  push `errors` array rather than writing a broken link.

`sync push --branch <id>` now **promotes the local default tree** (`main/`) to the
target dev branch when no `<branch_name>/` subtree exists on disk, instead of
erroring with `Config file not found`. Source (where files are read) and target
(where the API writes) are decoupled; API calls still target the branch id. When a
per-branch subtree *does* exist, behaviour is unchanged.

## Repeating a promote `sync push --branch <dev>` no longer duplicates configs

*(since 0.96.1)*

When the dev branch lacks a production config (typically one created in
production after the branch was cut), the promote push above CREATEs a dev copy
under a new id. Before 0.96.1 the next `sync diff --branch <dev>` still reported
that config as `added`, and every further `sync push --branch <dev>` created
**another** dev copy -- N pushes, N copies of the same config on the branch.
Now the dev entry the first push recorded is what the `main/` directory is
compared against on that branch: a repeated push with no local change creates
nothing, and a later local edit UPDATEs that one dev copy (production is never
touched). Configs the dev branch already has under the production id (the
normal case: a branch starts as a copy of production) were never affected.
Cleanup on an older kbagent: list the branch's configs and delete the extra
copies with `kbagent config delete --project P --branch <dev>`.

## `sync push` / `sync pull` / `sync diff` accept `--branch <id>` for per-invocation dev-branch targeting

The `--branch` override wins over every other branch source: `manifest.branches[0]`,
`active_branch_id` (set by `kbagent branch use`), and the git-branching
`branch-mapping.json`. Required exactly one `--project` (branch id is per-project).
Useful for targeting a freshly-created dev branch without running `branch use` or
`sync branch-link` first. The override is per-invocation only — it does not persist
to the manifest or to the config store, so subsequent commands without `--branch`
fall back to the normal priority chain.

## `sync pull` / `sync clone` now keep the config folder (`KBC.configuration.folderName`)

*(since 0.94.0)*

A config's UI folder is config metadata under `KBC.configuration.folderName`. It
comes from a branch-only `search/component-configurations` call, not from the
`list_components_with_configs` body that pull reads for config data. Before 0.94.0
`sync pull` never fetched it, so `sync pull` and `sync clone` silently dropped the
folder and every config landed in the tree root. Nothing warned about it. On a
pre-0.94.0 kbagent a golden-reference `sync clone` still produces a folder-less
clone -- check the version, or verify the folders came across after a clone.

Since 0.94.0 pull fetches the folder for each config and stores
`KBC.configuration.folderName` in the manifest entry's `metadata`. `sync clone`
re-points its production configs onto the branch push resolves for the target,
so the create-path writeback matches the placeholder and the push create path
forwards the `KBC.*` metadata (see "`sync push` fresh-CREATE writeback now
updates placeholders in place" above) -- the folder is recreated in the target.
This holds for a plain clone, a `--branch` clone, and a git-branching production
clone (where push resolves the branch to `None`, normalized to `0`). Only the
CREATE path carries it: changing a folder on an existing config through a plain
`sync push` still does not propagate (`propagate_kbc_metadata` runs only on
create) -- use `config set-folder`.

If the folder lookup fails during a pull (API error, no resolvable branch, or a
non-dict body), pull keeps each config's folder from the previous pull instead of
stripping it, and reports `folder_lookup_failed: true` in the result. A `true`
value means the folders were not refreshed this pull -- it separates "no folders
configured" from "the lookup failed".

- (updated 1.0.0) Pull no longer makes the `search/component-configurations` call:
  the folder is the configuration's own `folder` field in the listing pull already
  reads, and push / clone send it on the create POST. `folder_lookup_failed: true`
  now means the listing carried no `folder` field. See "Config folder is the
  configuration's `folder` field" at the top.

## `storage create-table --if-not-exists` returns `action: skipped` instead of raising on duplicate display name

Opt-in flag (default `False`, so existing callers are unaffected). When set,
catches the specific `STORAGE_JOB_FAILED` + "already has the same display name"
error from the Storage API, probes `get_table_detail(target_id)`, and returns
`{action: "skipped", skip_reason: "table already exists", table_id: ...}` when
the table really exists at the expected id. A different table that happens to
share the display name still raises (real conflict to resolve). The response
envelope now always carries `action: "created" | "skipped"` so programmatic
callers can branch on outcome. Safe for parallel workers (e.g. FIIA's
8-worker scaffold pattern that previously surfaced ~12 spurious errors per run).

**Skipped envelope reports the ACTUAL existing schema (since v0.47.1, keboola/cli#349).**
When `action == "skipped"`, `columns` / `primary_key` / `name` reflect the
EXISTING table's real schema (read from the `get_table_detail` probe that
confirms the table exists), not the caller's request. The caller's requested
values are preserved under `requested_columns` and `requested_primary_key`, and
`schema_drift: true` flags when the existing table diverges from what was
requested. So the skipped envelope IS a valid discovery mechanism — a caller can
trust `columns` / `primary_key` as the real shape and inspect `schema_drift` to
detect "I hit a pre-existing table with a different shape". (Before v0.47.1 the
skipped envelope re-echoed the request, so older installs must still call
`kbagent storage table-detail` after a skip to get the real shape.)

## `sync push --no-name-drift-warnings` suppresses the cosmetic warnings array

When local directory names diverge from the canonical kbagent naming (e.g.
FIIA's `var-07-fi-daily-date-refresh` pattern), `sync push` normally returns
a `name_drift_warnings: [...]` array on the result envelope. The
`--no-name-drift-warnings` flag drops that field. The underlying detection
still runs, so a future operator who wants to audit can flip the flag off
without losing data.

*(updated 1.2.0, CLI-54)* The dir that `sync pull` gives the second of two same-named configs, `<name>-<id8>` (or `<name>-<id8>-<n>`), is no drift. Before, push reported it on every run.

## `sync` carries a data app's runtime type: pull records it, push and clone send it

A `keboola.data-apps` config's runtime type (`python-js` / `streamlit` / ...) lives only on the Data Science `/apps` record, never in the Storage config body. So `sync pull` used to drop it, and `sync push` / `sync clone` recreated the config through the Storage API alone. A cloned `python-js` app then deployed under the platform default, `streamlit` (since 0.94.0).

`sync pull` now reads the type from the DS `/apps` list and records it in the config's `_keboola` block as `data_app_type`. The config hash already ignores that key, so it adds no `sync diff` noise. `sync push` and `sync clone` route a `keboola.data-apps` CREATE through the Data Science `create_app` when the local config carries a `data_app_type`. That call sends the type and writes the new app's `parameters.id`. A config with no recorded type (hand-authored, or pulled before 0.94.0) is created as `python-js`, the default, through the same `create_app` call *(since 0.96.1)*. Before that it went through the plain `create_config` path and the platform picked `streamlit`. The push records the type in the local `_keboola` block and adds a `data_app_type_default` warning to the result. To keep a Streamlit app a Streamlit app, re-pull the source first or set `_keboola.data_app_type: streamlit`.

The DS `/apps` list also returns sandbox and workspace records. Each carries a parent component's id and a backend `type` such as `snowflake`. So kbagent builds the type map from `componentId == keboola.data-apps` records only.

## `sync clone` recreates the reference's storage buckets

`sync clone` copies component configs, not storage. The pulled `storage/` tree is a read-only snapshot, so a cloned config's input/output mappings point at buckets a fresh target project does not have. Clone *(since 0.96.1)* closes that gap for the buckets **by default**: it reads the `storage/buckets.json` pull export, maps each bucket id through `--bucket-map` (so a created bucket matches what the config refs were rewritten to), and creates the ones the target is missing. Pass `--no-create-buckets` to skip it -- a clone is a complete clone by default, so this is opt-out, never opt-in.

Idempotent by design -- an existing bucket is skipped, and a per-bucket API failure is collected in the result's `bucket_errors` rather than aborting the clone. It runs even on an idempotent re-run (existing `--target-dir`), so a re-clone fills in any bucket the target is still missing. Bucket creation happens before the config push, and buckets are created at production level (no branch scoping). Each bucket is created on the backend the export recorded. If the target cannot list its buckets, clone records one `bucket_errors` entry, creates no bucket, and still pushes the configs.

A linked (shared) bucket is **linked** in the target to the same source as in the reference, under the same id (or its `--bucket-map` id), with the stage taken from that id. It is not created as an empty bucket: nothing in the project writes into a linked bucket, so an empty one would stay empty. The source project's sharing settings decide whether the target may link it. A refused link lands in `bucket_errors` and the clone continues. Each link is listed in `linked_buckets` (`bucket_id`, `source_bucket_id`, `source_project_id`) and printed with its source project, so a link to an unexpected source is visible. A pull by an older version does not record the link, so clone cannot tell its linked buckets apart. Creating them empty would be permanent, because every later re-clone skips an existing bucket. So clone creates no bucket from such an export and records one `bucket_errors` entry. Re-pull the reference, or pass `--no-create-buckets`.

Only the buckets are created, never their tables or their data -- the pull export carries table metadata (columns / primary key) but no table data, only truncated samples. Move the actual data by bucket sharing, `storage upload-table`, or by running the flows that populate the output tables. The old Go CLI `kbc` did not materialize storage into the tree at all, so this is strictly more than parity.

## `sync push` resolves new targets of existing configurations

*(since vNEXT)*

When editing an existing flow, orchestration, schedule or transformation, you can refer to a new configuration in the same push by its unique placeholder ID. Push resolves the link before the version-checked update and writes the assigned IDs back to the local files, including task rows and shared-code placeholders in SQL and Python. An ID already live in the project keeps its meaning. If creation fails, the dependent update stays local. Fix the creation error and rerun `sync push`. For a `SYNC_CONFLICT`, reconcile the concurrent edit first.

## `sync clone` re-points shared code, orchestrator tasks and schedules, and lists what the target still needs

*(since 0.96.1)*

Before 0.96.1, `sync push` set only two kinds of links to the config IDs it created in the same push: `keboola.flow` job-task `configId`s and transformation `variables_id` / `variables_values_id`. All other links kept the reference IDs, and `sync clone` still reported `status: cloned` with `errors: []`: a transformation's `shared_code_id`, `shared_code_row_ids` and `{{<row id>}}` script placeholders, a legacy `keboola.orchestrator` task's `configId`, a task's `configRowIds`, and a `keboola.scheduler` config's `target.configurationId`.

Now push sets these to the new IDs too, for a clone and for a plain `sync push` of a fresh tree. It rewrites the placeholders in the remote scripts and in the local `transform.sql` / `transform.py`. A row ID is looked up under its own new parent config, so two shared-code configs with the same row ID do not swap rows. Push never registers a schedule with the Scheduler service, so a cloned project starts no jobs by itself.

A link push cannot set is an `errors[]` entry, never a silent skip: `change_type` `shared_code_link`, `flow_task_link` or `schedule_target_link` (next to the existing `variable_link`). A row ID with no new row (for example its create failed) has error code `LINK_UNRESOLVED` and keeps the old ID. When the PUT of a link fails, the local files already hold the new IDs and the manifest hash is left stale, so the next `sync push` (or `sync clone` re-run) sees a modified config and sends them. The push and clone results carry `link_remaps` with one count per kind (`flow_tasks`, `orchestrator_tasks`, `schedule_targets`, `shared_code`, `config_row_ids`). `flow_task_remaps` still counts flow tasks only.

`sync clone` (also with `--dry-run`) adds these entries to `warnings[]` and prints them in human mode. Each entry has `change_type`, `component_id`, `config_id`, `path` and `message`:

- `missing_task_target`: a flow or orchestrator task runs a config that is not in the tree, for example an ignored `keboola.sandboxes` config. The target has no such config. Extra fields: `task_id`, `task_name`, `target_component_id`, `target_config_id`.
- `encrypted_values_copied`: one entry per config. The paths are in the `_config.yml` shape (`authorization` is under `_configuration_extra`, a row's paths start with the row path), never the values. `secret_keys` are under a `#` key: put the plaintext into the clone's `_config.yml` and run `sync push`, which encrypts it for the target (`config clone --target-project` handles this for a single config with `--secret PATH=VALUE`). `unencryptable_keys` are under a plain key, which push does not encrypt: encrypt the value with `kbagent encrypt values` and set the result. `oauth_keys` are OAuth credentials: authorize the config again in the target. Clone reads these values before it pushes, so a plaintext `#` value in the reference is not reported.
- `data_app_not_deployed`: sync creates a data app but does not deploy it. `app_id` is the new app; run `kbagent data-app deploy --project T --app-id ID` (with `--branch` when the clone used it).
- `schedule_not_active`: `active: false`. `kbagent flow schedule --project T --flow-id F --cron '...'` updates that schedule and registers it; the hint adds `--disabled` for a disabled schedule and `--branch` when the clone used it. `flow schedule` updates only the first schedule of a flow, so when several cloned schedules run one flow the message says to activate them in the Keboola UI instead.

The clone `warnings[]` also carries the push warnings, which before were only in `push.warnings`. Only the run that creates the configs reports the warnings: a re-run that creates nothing returns `warnings: []`, so keep them from the first run. After a `--dry-run` the tree still has the reference IDs, so those messages give no command with an ID.

## `semantic-layer search-context` + `get-context` cover the upstream `search_semantic_context` / `get_semantic_context` parity

`kbagent semantic-layer search-context --project P [--pattern G ...] [--type T] [--limit N]`
is project-wide (not model-scoped). Patterns are **case-sensitive `fnmatch`** against
`attributes.name`, repeatable (union). Default `--type all` searches every CHILD
type (datasets, metrics, relationships, constraints, glossary) and does **not**
include semantic models — pass `--type model` to search those. The response
envelope is `{project, contexts: [{id, type, name, description, attributes}], total_count}`.
The `type` field is the CLI-friendly singular (no `semantic-` prefix on the wire form).

`kbagent semantic-layer get-context --project P --context-id ID` probes
`semantic-model` first then every child type until a 200 lands. A 404 on any
single probe is non-terminal (keeps trying); only a full miss across all 6
types raises `NOT_FOUND` (exit 1). **Non-404 errors propagate immediately**
without continuing the probe — a 500 on the dataset type does not get
swallowed by the subsequent metric probe.

These two subcommands cover the pre-flight pattern FIIA uses to verify a
project's semantic model is populated before kicking off a downstream
pipeline; the previous workaround (a `keboola-mcp-server` entry in `.mcp.json`
solely for these two tools) can be dropped.

## `semantic-layer reference-data` holds a whole dimension as ONE record; `set` is PUT-replace, not append

`semantic-reference-data` stores one record **per dimension** (e.g. a Chart
of Accounts), with the full member list in a `members[]` array — NOT one
record per member. Consequences an agent must internalize:

- **`set` replaces the entire members array.** `kbagent sl reference-data
  set --dimension chart_of_accounts --members-file coa.json` is
  create-or-replace, idempotent on the `dimension`. To add/remove a
  single account you must `get` the record, mutate the array client-side,
  and `set` the whole thing back. There is no per-member endpoint.
- **It uses the metastore's real `PUT`** (revisioned update, `meta.revision`
  increments, history preserved) when a record for that dimension already
  exists — as `edit metric|…` did from 0.97.0 (before, DELETE+POST; since 1.4.0
  `edit` sends a `PATCH` of only the changed keys).
  A brand-new dimension is `POST`-ed.
- **The envelope `name` is the dimension, unique per project per type, so
  the `set`/`get` lookup is project-wide.** Because the dimension name is the
  project-unique key, `set` finds and PUT-replaces an existing record
  regardless of which `--model` you pass (the resolved model is just stored
  on the record) — it does NOT POST and collide with `ALREADY_EXISTS`. For
  the same reason `get --dimension` needs no `--model` (one dimension name
  per project for this type). `get` rejects passing both
  `--reference-data-id` (`--id` before 1.0.0) and `--dimension` (exit 2).
- **Member field names mirror the `DIM_COA` columns 1:1 (snake_case):**
  `account_code` (required key), `account_name`, `parent_code`, `is_leaf`
  (integer 0/1, not bool), `level_1_code`, `cf_category`, … The metastore
  schema sets `additionalProperties: true` on members, so unknown columns
  are stored but not validated.
- **Deliberately invisible to `build` / `export` / `diff` / cascade /
  `PUSH_ORDER`.** Deleting a model does NOT cascade-delete its
  reference-data records (they are not model children in the snapshot
  sense); `export`/`diff` will not include them. Manage them only through
  the `reference-data` sub-app.
- **JSON Schema cannot enforce cross-member referential integrity** (every
  `parent_code` resolving to some member `account_code`). That stays an
  app/sync-layer concern.

## `workspace list` / `workspace detail` expose the creator token, last activity and retention dates

*(since 1.3.0)*

The Storage workspace endpoints return who created a workspace and when it
was last used; kbagent dropped those keys when it normalised the response.
Both commands now pass them through, with no extra API call:

| Key | Storage API field | Meaning |
|---|---|---|
| `creator_token_id`, `creator_token_description` | `creatorToken.id`, `.description` | Token that created the workspace. `id` is `0` when the creator is not backed by a token. |
| `actor` | `actor` | Who created it (`type`, `id`, `name`, `adminId`), verbatim; `null` when no creator is recorded. |
| `last_activity_at` | `lastActivityAt` | Last observed use (backend login or Storage job). |
| `state` | `state` | `active` or `deactivated`. |
| `warn_at`, `deactivate_at`, `delete_at` | `warnAt`, `deactivateAt`, `deleteAt` | Workspace retention dates. |

- Every key is `null` when the stack does not return it (an older Connection).
- `last_activity_at` can be a seeded floor for a workspace that was never
  used, and `null` when unknown. It is not proof of a real login.
- `deactivate_at` is `null` unless the owner was warned; `delete_at` is
  `null` unless the workspace is deactivated.
- A workspace without `component_id` / `config_id` was created by a direct
  Storage API call; `creator_token_description` names the token that did it.
- Human mode: `workspace list` adds `Token` and `Last activity` columns,
  `workspace detail` adds `Created by token:`, `Last activity:`, `State:`.
  The retention dates and `actor` are `--json` only.
- On older versions these keys are absent; read them from
  `GET /v2/storage/branch/{id}/workspaces`.

## `workspace list` / `workspace detail` now expose loginType + RO + qs_compatible (since v0.42.0, closes #304)

Before v0.42.0 the Storage workspace endpoint already returned
`connection.loginType` and `readOnlyStorageAccess`, but kbagent discarded
both fields when normalising the response. The only way for a data-app
developer to learn whether a workspace was Query-Service-compatible was to
fire a query and read the failure (`code:
storage.executeQuery.notSupportedLoginType`). v0.42.0 surfaces both fields
plus a derived `qs_compatible: bool`.

**Output shape (JSON):**

```jsonc
{
  "workspaces": [{
    "id": 2950518214,
    "name": "RO",
    "backend": "snowflake",
    "host": "...",
    "database": "sapi_901",
    "warehouse": "KEBOOLA_PROD",
    "schema": "WORKSPACE_...",
    "user": "...",
    "login_type": "snowflake-service-keypair",
    "read_only": true,
    "qs_compatible": true,
    "component_id": "keboola.sandboxes",
    "config_id": "01kj..."
  }],
  "errors": []
}
```

**Compatibility is keyed by (backend, loginType) -- since v0.58.0.** The same
`default` string means opposite things per backend, so there are two whitelists.

Snowflake (`constants.QUERY_SERVICE_COMPATIBLE_LOGIN_TYPES`):

- `snowflake-service-keypair` -- confirmed PASS
- `snowflake-person-sso` -- confirmed PASS
- `snowflake-person-keypair` -- confirmed PASS
- `snowflake-legacy-service` -- explicitly OFF the list (works on
  `connection.keboola.com` but FAILED on GCP us-east4 stack in the
  original #304 incident -- keep it off until cross-stack confirmation)
- `default` on Snowflake (legacy 2016 workspaces) -- confirmed FAIL
  (`JWT token is invalid`)

BigQuery (`constants.QUERY_SERVICE_COMPATIBLE_LOGIN_TYPES_BIGQUERY`):

- `default` on BigQuery -- confirmed PASS. Every BigQuery
  workspace carries loginType `default` (the sandbox API exposes no
  Snowflake-style variants for BigQuery), and the Query Service runs SELECTs
  against it -- verified live against project 9621 on `connection.keboola.com`.
  Before v0.58.0, kbagent's whitelist was Snowflake-only, so BigQuery
  workspaces were mislabeled `qs_compatible: false` and hidden by
  `workspace list --qs-compatible`, even though `workspace query` worked.

`qs_compatible: false` does NOT mean "broken"; it means "not on the
confirmed-good whitelist". For an unknown loginType, `workspace list`
renders it as `?` (yellow) in the QS column so callers know the policy
is uncertain rather than confirmed-bad.

## `workspace from-transformation` reads the transformation from the active branch

*(since 0.96.1, #807)* `workspace from-transformation` reads the transformation config from the
same branch the workspace is created and loaded in: the active branch (`branch use`), or the
default branch on production. Before, the workspace was created in the active branch but the
config was always read from **production**, so with a dev branch active:

- a transformation that exists only in the branch failed with a 404 (`NOT_FOUND`), and
- a transformation changed in the branch loaded **production's** input mapping, silently --
  the workspace held the wrong tables for the SQL you were debugging.

On an older version, debug a branch-changed transformation by creating a plain workspace
(`workspace create`) and loading the branch's input tables yourself (`workspace load`).

## `workspace query`: fast inline results vs `--full` CSV export

By default `workspace query` now reads the result set inline via the Query
Service `GET /api/v1/queries/{job}/{stmt}/results` endpoint (JSON `columns` +
`rows`) instead of materializing a CSV file through the warehouse UNLOAD path
(`.../export?fileType=csv`). The inline path skips the file round-trip, so
interactive queries are markedly faster.

- The inline path is **paginated**: it fetches at most `--limit` rows (default
  500), walking `offset` in pages. When the warehouse has more rows than
  fetched, the statement is marked `truncated: true` (with `total_rows` =
  the full count) and the CLI prints `Showing first N of TOTAL rows. Use --full`.
- The `/results` endpoint enforces **`100 <= pageSize <= 100000`** (a smaller
  `pageSize` 400s with `Invalid pageSize parameter, must be between 100 and
  100000`). kbagent therefore requests a fixed valid page size and trims the
  result to `--limit` locally -- `pageSize` is NOT derived from `--limit`, so a
  `--limit 5` still works (fetches one valid page, returns 5).
- Each statement carries structured `columns`, `rows`, `row_count`,
  `total_rows`, `truncated`, **and** a synthesized `csv_data` string. Parsers
  that read `csv_data` (the pre-0.59.0 shape) keep working unchanged.
  VARIANT/ARRAY/OBJECT (Snowflake) and STRUCT/ARRAY (BigQuery) cells are
  emitted in `csv_data` as compact JSON (`{"k":"v"}`) to match the warehouse
  CSV export, not Python `repr`.
- `--full` opts back into the complete CSV export -- slower (warehouse UNLOAD),
  but **uncapped**. Use it when you need every row, e.g. a bulk extract
  (`workspace query --full --json`). Under `--full` the statement carries only
  `csv_data` (no structured `columns`/`rows`).
- The `kbagent serve` `/workspaces/{p}/{w}/query` REST endpoint defaults to
  `full=True` so the web UI's "Download CSV" stays complete; REST clients can
  pass `full=false` (+ `limit`) in the JSON body to opt into the fast path.

## Snowflake `workspace create` returns `private_key`, not password

Headless `workspace create` on Snowflake requests
`loginType: snowflake-person-keypair`, generates an RSA key pair locally,
passes the public key to the Storage API, and returns the private key once in
the creation envelope:

```jsonc
{
  "backend": "snowflake",
  "user": "KEBOOLA_WORKSPACE_42",
  "password": "",
  "private_key": "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n"
}
```

For successful Snowflake creates, `private_key` is the credential to save and
use for key-pair authentication; `password` remains in the envelope for
backward compatibility but should be treated as empty/unusable. BigQuery
workspaces keep the previous password-based/default backend shape and do not
return `private_key`.

**Filter (data-app pre-selection):**

```bash
kbagent --json workspace list --project prod --qs-compatible
# returns only workspaces with login_type ∈ whitelist AND read_only=true
```

**Branch behaviour:**

`workspace list` / `workspace detail` use the alias's active branch
(`branch use`) when `--branch` is omitted, like `config list`. Up to 0.96.1
they printed `Info: Using production branch for read (active dev branch X
ignored; pass --branch X to override)`, but the workspace service used the
active branch: the line was wrong, the listing was not. Since 0.96.1 they
print `Target:` with the branch they use (see the #766 entry at the top).
`storage buckets` / `storage tables` are the reads that use production
under an active branch. `--branch` requires exactly one `--project`.

## `workspace create --governed` makes a workspace nobody can log in to

*(since 1.2.0)*

`workspace create --governed` requests `loginType: governed` (Snowflake or BigQuery, headless only). The workspace has no
login: the result has no `private_key`, an empty `password` and `governed: true` / `login_type: "governed"`.
Only Query Service can obtain its credentials, so `workspace password`, a direct warehouse connection, a public
key, an SSO login and Connection's native `/query` are all refused for every caller, administrators included;
read it through Query Service, which applies the project's row- and column-level policies. Creating one needs no
project feature and no step-up, but the stack's Connection must accept the type (an older one answers a
validation error naming the allowed `loginType` values): try it, do not assume. `--governed` with `--ui` and
`--governed` on a backend other than Snowflake or BigQuery are `INVALID_ARGUMENT` (exit 2); nothing is created in either case. A stack whose Connection ignores the type and answers a workspace with a login fails with `API_ERROR`: the workspace is deleted and the sandbox config trashed (`details.workspace_id`, `details.workspace_rolled_back`), so a credentialed workspace is never reported as governed.
BigQuery needs a Connection that accepts the type there too (it was refused on BigQuery until keboola/connection#9157): the same try-it rule
applies, and a BigQuery project is enforced only by a Query Service release that carries the BigQuery enforcement (AJDA-3653). The REST
route `POST /workspaces/{project}` takes `governed: true`. `workspace list` shows the workspace with login type
`governed`, and `qs_compatible` is true on Snowflake (false on BigQuery until a query against a governed one is verified): Query Service reads it. A query with a Storage token (`workspace query`,
local data-app development) is refused with `ACCESS_DENIED` when no policy rule selects the administrator
`keboola|<adminId>`, and also when the query is not one plain `SELECT` on Storage bucket tables (no writes,
`FLATTEN`, `INFORMATION_SCHEMA`/`SHOW` or UDFs): Query Service sends the same text for both, so an administrator
that a rule selects can still get it. `--qs-compatible` leaves governed workspaces out.

## `workspace create --no-read-only` makes a workspace that cannot read all Storage

*(since 1.3.0)*

`workspace create --no-read-only` sends `readOnlyStorageAccess: false`. The workspace reads only its own schema and what `workspace load` puts into it. Such a workspace cannot read Storage through a view: Storage turns `--load-type view` into CLONE or COPY for it, but the result still says `load_type: view` and kbagent skips the 1 GiB copy guard, so a large COPY can start without a prompt. Use `--load-type clone`, or the default, for a `read_only: false` workspace. Use this to give a SQL client access to a selected set of tables only. `--read-only` is the default and sends nothing, as before: the workspace gets the default of the project. On BigQuery that is read-only access to all project Storage. On Snowflake it is read-only access only when the project has the feature `input-mapping-read-only-storage`, otherwise no access to project Storage. The `read_only` key of the result is the value Storage stored, the same value that `workspace detail` shows. `--no-read-only` with `--ui` is `INVALID_ARGUMENT` (exit 2) and nothing is created, because the Queue job cannot request it. The REST route `POST /workspaces/{project}` takes `read_only: false` for the same effect as `--no-read-only`.

*(since 1.4.3)* A limited token (no admin rights, no `canManageBuckets`) gets no read-only access on a stack that enforces the workspace rules for limited tokens. A custom-role identity (a session or PAT of a member without a built-in role, or its minted token) in a project with the `custom-roles` feature gets the same on every stack, whatever the per-stack switch says. Storage refuses `readOnlyStorageAccess: true` with HTTP 403, and the default of the project gives `read_only: false`. kbagent never sends `true`, so `workspace create` with such a token succeeds and the result says `read_only: false`; the workspace reads only what `workspace load` puts into it (no views, see above). The same token can delete only the workspaces it created: `workspace delete` on another token's workspace is `ACCESS_DENIED` (exit 1; Storage answers HTTP 403, but `kbagent serve` answers HTTP 502 like every `ACCESS_DENIED`, so a REST caller branches on `error.code`, not on 403), and the message names the creator token (also in `details.creator_token_id`) when the token can read the workspace; a token whose custom role hides it gets no creator, and `details.creator_token_id` is `null`. Delete it with that token or an admin token; a custom-role identity usually has neither and asks a project administrator to delete it. `workspace gc` keeps going: such a workspace is an `errors[]` entry with `error_code` `ACCESS_DENIED` and the same message, but no `details` (exit 1; HTTP 200 over REST). A custom-role identity never gets that entry: its workspace list hides the workspaces of other tokens, so `workspace list` and `workspace gc` do not see them.

Before 1.3.0, kbagent never sent the flag. `--no-read-only` created a workspace with the default of the project, often read-only access to every bucket, and the result still said `read_only: false`. The result of `--read-only` and of a `--ui` create always said `read_only: true`. Check `workspace detail` for workspaces made that way.

## `workspace create --ui` cannot produce a UI-visible SQL workspace; a failed create no longer leaves a sandbox config behind

Applies since 0.99.0 (issue #755). The `--ui` path queues a `keboola.sandboxes`
job with `task: create`. That component **dropped Snowflake/BigQuery workspace
provisioning in March 2026**: the `create` task now only registers a
sandbox-service record and writes `parameters.id` back into the config -- no
Storage workspace is created, and the job still reports `success`. The Keboola
UI creates SQL workspaces through **SQL Editor sessions** (`editor` service,
`POST /sql/sessions`), which kbagent does not drive. So on a current SaaS
stack `--ui` ends in `WORKSPACE_NOT_FOUND` after ~15s, on every branch.

What changed in kbagent:

- The job is now queued **on the branch the config was created in** (`branchId`
  forwarded). Before, an alias pinned to a dev branch got a Queue 400
  `Cannot resolve job parameters: Configuration "..." not found` -- the config
  existed, in the dev branch; the job looked on the default one.
- **Rollback**: whenever step 2 (Storage workspace / Queue job) fails, the
  `keboola.sandboxes` config from step 1 is moved to the trash (restorable via
  `config restore`) -- headless and `--ui` alike. The error message says so;
  `--json` carries `error.details.sandbox_config_id`,
  `sandbox_config_rolled_back` (bool), `branch_id`, and for `--ui` `job_id`.
  A failed cleanup is reported (`sandbox_config_rolled_back: false`,
  `sandbox_config_cleanup_error`) with the exact `config delete` to run --
  it never masks the original failure. Exception: when the **outcome is
  unknown**, a workspace may exist or still appear, so the config is **kept**
  (`sandbox_config_rolled_back: false`,
  `sandbox_config_kept_reason: outcome_unknown`). Unknown means: a 5xx, a
  read/write `TIMEOUT` or `RETRY_EXHAUSTED` on the create POST (headless
  workspace or `--ui` job), or any error after the `--ui` job was queued
  except `QUEUE_JOB_FAILED` and the empty-lookup `WORKSPACE_NOT_FOUND`
  (`QUEUE_JOB_TIMEOUT`, a failed job poll, a failed workspace lookup after a
  green job). A 4xx refusal, a `CONNECTION_ERROR` or a connect timeout on
  the create POST is definite (the request was refused or never sent), so
  the config is trashed. The message names
  the config and job; run `workspace list --project ALIAS`, and if no
  workspace for that config appears, `config delete --component-id
  keboola.sandboxes --config-id ID`. Before, three failed `--ui` attempts
  left three orphaned configs that `workspace gc` cannot see (gc detects the
  inverse: a workspace whose config is gone).
- The `WORKSPACE_NOT_FOUND` message now names the job and explains WHY nothing
  is attached, instead of the bare "no workspace found for config".

**Do not retry `--ui`** on a `WORKSPACE_NOT_FOUND`; it is not a provisioning
race. Create the workspace headless (default mode, `private_key` for
Snowflake) and, if the team needs it in the UI Workspaces tab, create that one
in the Keboola UI. The job is still queued (not refused up front) because a
BYOC/private stack running an older `keboola.sandboxes` image may still
provision SQL workspaces through it. The sandbox-service record the green job
registered is not removed by the rollback (the UI lists only `python`/`r`
sandboxes, so it is invisible there).

## `workspace gc` needs `--project` or `--all-projects`, and skips a project it cannot list (CLI-28)

*(since 0.100.0)* `workspace gc` no longer cleans up every registered project
when `--project` is omitted. Name the projects with `--project` (repeatable)
or pass `--all-projects`. A bare `workspace gc` exits 2 with `USAGE_ERROR`,
and so does `--project` together with `--all-projects`. The default-project
chain (`KBAGENT_PROJECT`, `project use`) is not used. Over REST,
`POST /workspaces/gc` needs `project=` or `all_projects=true` and answers
HTTP 400 `INVALID_ARGUMENT` otherwise.

Orphan detection now fails closed. gc lists the `keboola.sandboxes` configs
of each project to decide which workspaces are orphans. Before, a failed
listing (expired token, 5xx, timeout) was read as "no configs", so every
sandbox workspace of that project counted as an orphan and gc deleted it.
Now that project goes to `errors[]`, nothing is deleted there, and the run
exits 1. `workspace list --orphaned` uses the same rule: the project is
reported in `errors[]` instead of listing its live workspaces as orphans.
A `NOT_FOUND` from the sandbox config listing is ambiguous. It is the
mapping of any HTTP 404, also of a deleted branch or a routing problem.
kbagent then lists the components of the branch. Only when that call
succeeds and shows no `keboola.sandboxes` configs does the 404 mean "no
configs left". Then every sandbox workspace there is an orphan and gc
deletes it. In every other case the project goes to `errors[]` and nothing
is deleted there. A plain `workspace list` still falls back to the internal
workspace names.

Before this version, `POST /workspaces/gc` was matched by
`POST /workspaces/{project}` (create a workspace in a project named `gc`),
so the gc route was never reached over REST.

## `config detail --component-id keboola.sandboxes` now annotates the misleading `parameters.id` (since v0.42.0, closes #304)

The sandbox config's `parameters.id` field (e.g. `1296392806`) looks like
a Storage workspace ID but is actually a sandbox-service-internal handle.
Passing it to `workspace detail --workspace-id 1296392806` returns 404.
The real mapping is the other way around: each Storage workspace exposes
`configurationId` pointing at its sandbox config.

`config detail --component-id keboola.sandboxes --config-id <ID>` now
appends a `sandbox_annotation` block:

```jsonc
{
  // ... original config detail fields unchanged ...
  "sandbox_annotation": {
    "sandbox_service_id": "1296392806",
    "storage_workspace_id": 2950518214,
    "note": "`parameters.id` in a keboola.sandboxes config is the sandbox-service internal ID, NOT the Storage workspace ID. Use `storage_workspace_id` with `kbagent workspace detail --project P --workspace-id ...`."
  }
}
```

When no workspace is currently backed by the sandbox config (orphan
sandbox), `storage_workspace_id` is `null` -- the annotation block still
appears so callers can distinguish "annotation did not run" from "ran but
no workspace found".

**Single-config mode only.** Bulk mode (`--config-id` omitted) skips the
annotation to avoid N+1 (one `list_workspaces` per config). Use
`workspace list --project NAME` as a one-shot lookup instead.

**HTTP / REST parity** (updated v0.43.1 -- closes #312): the annotation
now lives in `ConfigService.get_config_detail()` behind an opt-in
`include_sandbox_annotation: bool = False` parameter, not only in the
CLI command. `GET /configs/{project}/{component_id}/{config_id}` on
`kbagent serve` accepts `?include_sandbox_annotation=true` to switch it
on. Default off so existing programmatic / web UI consumers see the
unchanged shape -- a regression-free upgrade. The CLI command always
opts in to preserve v0.42.0 behavior. If `list_workspaces` fails (rate
limit, transient 5xx), the detail call still succeeds and
`storage_workspace_id` is set to `null` -- the annotation is UX, not a
contract.

## `kbagent job run --mode debug` redirects output to a Storage File, not the destination buckets

`kbagent job run` accepts `--mode run|debug` (default `run`). The flag is
threaded straight into the Queue API job-creation body as `"mode": "..."`;
`run` is the unchanged historical wire shape. `--mode debug` flips the Queue
worker into debug execution: the component starts with the same configuration
and inputs as a normal run, but its output stream is **not** written to the
configured destination buckets. Instead the worker uploads the output bytes
to a Storage File tagged `debug-<jobId>` (you can pull it down with
`kbagent storage file-download --project P --tag debug-<jobId>`). Useful for:

- **Dry-runs against production configs** -- reproduce a failing job exactly
  as it happened in prod without touching downstream tables, and inspect the
  worker's actual output bytes after the fact.
- **Seeding component test fixtures** -- harvest the debug output file as
  ground-truth input for a new VCR recording or a component test case (the
  intended use case that drove this flag).
- **Validating a config change before merging** -- run the new config in
  debug mode, diff the output file against the previous debug file, only
  promote once the diff is acceptable.

The CLI gates the flag with `click.Choice` so a typo like `--mode dry-run`
exits 2 with a Click usage error before any wire call -- it cannot reach the
Queue API and surface as an opaque 422. Service-layer also validates against
`VALID_JOB_MODES` so direct programmatic callers get a
`KeboolaApiError(INVALID_ARGUMENT)` rather than a silent passthrough.

The human-mode `Running ...` banner appends a bold-yellow `mode=debug` chip
when the flag is non-default, so operators see at a glance that a run is
diagnostic, not production. `--json` output shape is unchanged (the mode is
visible on the returned job dict via the Queue API's own response shape).

Before this release the `mode` parameter existed on `KeboolaClient.create_job`
but neither `JobService.run_job` nor `commands/job.py` exposed it, so every
job created via `kbagent` hard-coded `mode: "run"` on the wire.

## Metastore duplicate-name POST returns 409 OR 500 -- both map to `ALREADY_EXISTS`

`MetastoreClient.post_item` normalises **both** the post-go-monorepo-PR#513
HTTP 409 (`"Object with this name already exists in this project"`) and the
legacy HTTP 500 (`"Failed to create meta object"`) into
`ErrorCode.ALREADY_EXISTS` -- the user-facing message and command-layer
exit-code mapping stay the same across stacks during the rollout window.

**Why an AI agent might trip on this:** raw `httpx.post(...)` calls against
`metastore.*.keboola.com/v1/api/repository/...` (instead of going through
`kbagent semantic-layer add ...` / `MetastoreClient`) get the bare HTTP
status. Code that branched on `status_code == 500` to detect duplicates
silently breaks on a 409-enabled stack; code that only handles 409 silently
breaks on a legacy 500 stack. Use `kbagent semantic-layer ...` and let the
client do the mapping.

**Retry behaviour:** 500 is in `RETRYABLE_STATUS_CODES` so the legacy path
costs `MAX_RETRIES` round-trips before the normaliser fires; 409 is not, so
post-fix duplicates resolve in a single round-trip. No code change needed
in callers either way.

## `semantic-layer model delete` cascade-deletes children

`kbagent semantic-layer model delete --project P --model M` used to DELETE
only the parent `semantic-model` row, leaving every dataset / metric /
relationship / constraint / glossary term on the wire pointing at the
now-dead `modelUUID` (issue #306). The orphans were invisible until the next
`build` or `import` hit HTTP 422 `semantic-dataset with name 'X' already
exists in the target model` on a same-named dataset — names are unique
**per project**, not per model.

Since this release the command walks `reversed(PUSH_ORDER)` (constraints →
glossary → relationships → metrics → datasets) and deletes each child via
`client.delete_item` before the parent. `--yes` still skips the
confirmation prompt; the prompt text now warns explicitly that all children
will be deleted.

**Partial failure semantics (matches `push_built_model` rollback envelope):**

- Every child DELETE is wrapped individually; sibling failures do **not**
  abort the cascade.
- If ANY child fails, the parent is **preserved** and a `KeboolaApiError`
  is raised with `details.cascade = {attempted, deleted, failures: [{type,
  id, name, error_code, retryable, message}], parent_deleted: False,
  model_uuid}`.
- Re-run `kbagent semantic-layer model delete --project P --model <uuid>`
  after fixing the underlying error to finish the cascade.

**Response envelope changes:**

- New top-level `cascade` block on success: `{attempted, deleted: {datasets,
  metrics, relationships, glossary, constraints}, failures: [], parent_deleted}`.
- The legacy `orphaned_children` top-level key copied `cascade.deleted`.
  It was deprecated in v0.43.4. *(since 1.0.0)* it is removed. Read
  `cascade.deleted` instead (see "Keys removed from `--json` output in
  1.0.0").

**Implication for AI agents / scripts:** Scripts that called `model delete`
and then assumed they had to teardown children manually can drop that
follow-up.

## Web UI `Kai Chat` is gone — replaced by `Local AI`

The web UI dashboard tile / left-nav entry previously labelled **Kai
Chat** has been replaced by **Local AI** (PR #301, follow-up to #291
closed-wontfix and #288 closed-wontfix). The new tile is backed by
`POST /ai/chat/stream`, a third instance of the same stateless-helper
pattern as `POST /agents/prompt/improve/stream` and
`POST /workspaces/sql/improve/stream`. It spawns the user's local
`claude` / `codex` / `gemini` CLI with a meta-prompt grounding it as
a kbagent co-pilot.

**Why the swap:**

- Kai requires a **master** Storage API token. `kbagent org setup`
  generates non-master tokens by default for security reasons, so any
  project registered via that path had its Kai tile broken.
- Kai is per-project; cross-project work (lineage, migration assistant,
  multi-project comparison) was structurally impossible inside Kai.
- The local AI uses any Storage token kbagent already has AND handles
  multi-project flags natively (`--project NAME`).

**What stays:**

- `POST /kai/chat` and the rest of the `/kai/*` backend endpoints
  remain available for HTTP callers that explicitly want Kai's
  per-project session-state API. Only the dashboard UI tile + left
  nav entry was swapped. `kbagent kai ping|preflight|ask|chat`
  CLI commands are unchanged.

**Implication for AI agents:**

- If your script targets the web UI (e.g. screen-scraping or Playwright
  automation), the page id changed from `kai` to `localai` in
  `UIState.page` and the route from `KaiPage` to `LocalAiPage`. The
  endpoint flipped from `POST /kai/chat` (blocking JSON) to
  `POST /ai/chat/stream` (SSE) -- different wire protocol, different
  envelope.

## Dashboard `▶ run` button on scheduled agents uses BLOCKING `/agents/{id}/run`, NOT the SSE stream

The dashboard's Scheduled agents tile gained an inline `▶ run` button
per row (issue #292). It fires `POST /agents/{task_id}/run` -- the
blocking variant -- and invalidates the `['agents']` query cache on
completion so the row's `last_run_at` + status pill refresh inline.

The Agents PAGE (`/agents`) uses a different code path: when its `▶`
button fires, it opens the Run drawer that streams via
`POST /agents/{task_id}/run/stream` (SSE with late-attach support).

**Pick the right endpoint:**

- Need live tool_use / token-cost / `stream-json` events as they
  arrive? Use `/agents/{id}/run/stream`.
- Just need "fire and forget; tell me when it's done; let me move on"?
  Use `/agents/{id}/run`. This is what the dashboard tile uses.

Both endpoints persist the same `AgentRun` record on disk; the blocking
endpoint returns it once the run completes, the SSE endpoint streams
events and emits a final `done` SSE frame mirroring the same record.

## Semantic-layer constraint `rule` is a STRING, not an object

- The `sl-builder` skill docs (in `04_AI_Kit/ai-kit/`) describe range
  constraints with `ruleExpression: {bounds: {min: 0, max: 100}}` --
  that is **WRONG** against the live metastore. Probed 2026-05-14
  against `e2e-1143`: the API rejects the object shape with HTTP 400
  / `"got object, want string"`.
- The correct shape is a single SQL-ish string expression:
  ```json
  {"name": "revenue_non_negative", "constraintType": "inequality",
   "rule": "value >= 0", "metrics": ["revenue"], "severity": "warning"}
  ```
  Other examples: `"value BETWEEN 0 AND 100"` (range),
  `"value IS NOT NULL"` (equality/existence), `"prev_value <= value"`
  (temporal monotonic).
- The `constraintType` enum is a CLOSED list:
  `inequality | equality | range | composition | exclusion | temporal | conditional`.
  It classifies the SHAPE of the constraint -- the actual expression is
  always a string.
- `kbagent semantic-layer add constraint --project P --rule "..."` enforces the
  string contract at the CLI layer; if a user pastes a `{bounds: ...}`
  object the CLI exits 2 / `VALIDATION_ERROR` with a hint pointing at
  this gotcha.

## Constraint name regex `^[a-z][a-z0-9_]*$` AND the 3-vs-4 severity split

- Constraint NAMES must match `^[a-z][a-z0-9_]*$`: lowercase ASCII,
  digits, underscores; must start with a letter. UPPERCASE, hyphens,
  dots, or leading digits get rejected with HTTP 400.
- The 4-band health convention (`<name>_critical / _warning / _healthy
  / _review`) lives in the NAME SUFFIX. That suffix is what shows up
  downstream in `DIM_METRIC_THRESHOLD` joins on `CODE_CONSTRAINT`
  derivations -- it is **not** the same as the API `severity` field.
- The API `severity` field is a SEPARATE closed 3-value enum
  (`error | warning | info`).
- Typical pairing: a `_critical`-suffixed constraint typically carries
  `severity: "error"`; a `_warning`-suffixed one `severity: "warning"`;
  `_healthy` and `_review` typically carry `severity: "info"`. There is
  no automatic mapping in the API -- the operator sets both
  independently. kbagent's `semantic-layer validate` emits a warning
  when the suffix and the severity drift (e.g. a `_critical`-suffixed
  constraint with `severity: "info"`).
- `kbagent semantic-layer add constraint --project P --severity` only accepts the
  3 API values; the 4-band band lives in `--name` suffix.

## Metric rename auto-cascades through `CODE_METRIC`

- `kbagent semantic-layer edit metric --project P --new-name NEW` updates the metric
  and ALSO every constraint whose `metrics[]` referenced the old name
  (`metrics[]` rewritten to the new name). *(updated 0.97.0)* Each is an
  in-place update -- same id, scope, grants and revision history, and a refused
  update changes nothing; before, every "edit" was a delete-then-create with
  a rollback re-POST. *(since 1.4.0)* The update is a `PATCH` of only the
  changed keys (each constraint: only `metrics`), no longer a whole-record `PUT`.
- The `CODE_METRIC` derived value (used in downstream SQL joins on
  `DIM_METRIC_THRESHOLD` / `FACT_METRIC_*` lookups) is computed via
  ```python
  re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
  ```
  Renaming a metric from `revenue_growth` to `revenue_growth_qoq`
  changes `CODE_METRIC` from `REVENUE_GROWTH` to `REVENUE_GROWTH_QOQ`.
  Downstream SQL joining on `CODE_METRIC = 'REVENUE_GROWTH'` silently
  drops the row after the rename.
- kbagent `edit metric` ALWAYS prints the old/new CODE_METRIC values
  and the list of affected constraints, and requires Y/N confirm
  unless `--yes` is set. The CODE_METRIC change line is printed even
  with `--yes` -- treat it as a contract change that needs explicit
  audit of downstream SQL.
- When the metric update is refused (e.g. the new name is taken),
  nothing was written and no constraint is touched; the `rollback`
  field is always `null` (since 0.97.0 -- before, the service
  re-POSTed `original_attrs`).
- **Partial-state envelope signal (updated v0.41.10 -- closes #294)**:
  the cascade is per-item only (each constraint is updated on its own;
  *since 0.97.0* an in-place update, since 1.4.0 a `PATCH`, so there is nothing to roll back), NOT whole-operation atomicity. If the
  metric rename succeeds but M of N dependent constraints fail to
  repoint, the response envelope sets `partial_state: true` and
  `recovery_hint: "<text pointing at validate + manual re-cascade>"`
  at the TOP level (previously the partial-state condition was
  buried inside `cascaded_constraints[i].status == 'failed'`).
  Human-mode CLI prints a bright red `PARTIAL STATE` banner above
  the per-entry list. Atomic two-phase commit was intentionally NOT
  implemented: every
  cascade 'stage' is itself a write that can fail; true
  atomicity would require side-staging every cascade item, which is
  disproportionate for a rename. Recovery recipe: `kbagent
  semantic-layer validate` to surface the dangling refs, then
  re-run each failed cascade via `edit constraint --new-metric ...`.

## Removing a metric corrupts `DIM_METRIC_THRESHOLD` downstream

- `kbagent semantic-layer remove metric --project P --name N` runs a pre-deletion
  scan listing every constraint whose `metrics[]` includes N. Each
  such constraint becomes ORPHANED after the delete: it remains in
  the model but references a metric that no longer exists.
- Downstream impact: the typical Keboola semantic-layer pipeline
  pushes constraints into `DIM_METRIC_THRESHOLD` keyed by
  `CODE_METRIC` derived from the metric name. After an orphan, the
  threshold row points at a non-existent metric -- joins on
  `CODE_METRIC` from `FACT_METRIC_VALUES` silently drop the row (or
  crash on strict joins, depending on the pipeline).
- The orphan warning is ALWAYS printed (even with `--yes`) and lists
  the orphaned constraint names plus their `metrics[]` content.
  Non-TTY invocations without `--yes` refuse with exit 2 -- the
  warning is non-suppressible.
- Recommended recovery: either remove the orphaned constraints FIRST
  (so `metrics[]` shrinks to a list of still-existing metrics), or
  use `edit metric --new-name <archived_*>` for a SOFT-DELETE that
  keeps the constraint refs valid (and the CODE_METRIC alive in
  historical comparisons).

## `semantic-layer build` is a HEURISTIC fallback, not full AI

- The kbagent AI Service client (`ai_client.py`) only exposes
  `get_component_detail` and `suggest_components` as of v0.41.0 --
  no arbitrary-JSON endpoint. So `kbagent semantic-layer build`
  falls back to a DETERMINISTIC heuristic builder that synthesises:
  one dataset per `--table-id` value (FQN auto-derived from
  `tableId`; `fields[]` role-classified via the same PK_/FK_/*_DATE/
  *_DT/numeric-amount-name heuristics as `add dataset --deep-fields`),
  one `COUNT(*)` metric per dataset, one glossary entry per table.
  No relationships, no constraints.
- The response envelope carries `fallback_used: "heuristic"` so
  callers can detect the mode. Treat the output as a "best starting
  scaffold" and immediately follow up with `add metric`, `add
  relationship`, `add constraint` for real business logic.
- The push loop walks ALL FIVE child types in dependency order
  (datasets -> metrics -> relationships -> glossary -> constraints).
  This FIXES the long-standing `sl-build` skill bug where
  `semantic-constraint` was silently dropped from the push loop --
  the skill iterated only 4 of the 5 types.
- The full AI-assisted greenfield wizard (schema discovery, SQL
  analysis, LLM-generated metrics with rich business logic and
  paired range constraints) still lives in the `sl-build` skill in
  `04_AI_Kit/ai-kit/`. Bridge to that skill when the heuristic is
  not enough; the two are interoperable via the same metastore
  contract.
- **Field-type normalization**: warehouse-native
  column types from Storage (`VARCHAR(255)`, `NUMBER(38,2)`,
  `STRING`, `TIMESTAMP_NTZ`, ...) are mapped to the metastore's
  closed lowercase set (`string`, `integer`, `decimal`, `boolean`,
  `date`, `datetime`, `json`) before the model is POSTed. Untyped
  Storage columns (empty `basetype`) default to `string`. Before
  this fix `build` 422'd on every legacy untyped table because the
  metastore rejected the raw warehouse types verbatim.
- **Rollback + `--keep-on-failure` (updated v0.41.10 -- closes #295)**:
  the push loop now tracks every successfully-POSTed child in order
  and, on any subsequent POST failure, walks that list in REVERSE
  PUSH_ORDER calling `client.delete_item` per child. If the model
  itself was created during this call (caller did NOT pass `--model`),
  it is DELETEd last. Each cleanup DELETE is wrapped in its own
  try/except so a partial cleanup failure never masks the original
  error. The wrapped `KeboolaApiError` carries `details.rollback =
  {attempted, posted_children, deleted, failed_deletes,
  model_created_here, model_deleted, model_delete_error, model_uuid}`.
  Before v0.41.10, a build failing mid-push left the model + N
  successful children in the metastore; retry returned
  ALREADY_EXISTS and `model delete` refused while children existed,
  forcing per-child manual teardown. **`--keep-on-failure` flag**
  (mirrors `data-app create --keep-on-failure`) preserves the
  partial state for forensic inspection -- the wrapped error then
  carries `details.rollback.attempted=False, reason='keep_on_failure'`
  instead of running cleanup. When caller passes `--model EXISTING`
  the model itself is NEVER deleted on rollback (only the children
  WE POSTed during this call get torn down).

## `kbagent http` works only inside `kbagent serve` subprocesses

- `kbagent http get/post/patch/delete <PATH>` is a thin self-call client
  against the running `kbagent serve`. It requires both
  `KBAGENT_SERVE_URL` and `KBAGENT_SERVE_TOKEN` env vars; without them it
  refuses with exit code 2 -- the command has **no meaningful target**
  outside a serve subprocess context. Do not try to run it from an
  interactive shell unless you exported these env vars yourself.
- **Auto-injection from `kbagent serve`:** when the scheduler dispatches a
  scheduled agent task (action types `cli_command` and `ai_agent`), the
  subprocess env is overlaid with `KBAGENT_CONFIG_DIR`,
  `KBAGENT_SERVE_URL`, and `KBAGENT_SERVE_TOKEN`. This means:
  - An AI agent (claude / codex / gemini) can call `kbagent http get
    /projects` directly -- it talks to the live serve, sees the same
    Keboola tokens the operator configured, never the global
    `~/.config/keboola-agent-cli/` config.
  - Forking another `kbagent <cmd>` CLI also reads the aligned config
    (via `KBAGENT_CONFIG_DIR`) -- no more "expirovaný token" surprises
    where the child process loaded a different `config.json` than the
    parent serve.
- **Manage-token operations still require human interaction.**
  `KBAGENT_CONFIG_DIR` propagation does NOT bypass the `--allow-env-manage-token`
  default-deny (see entry "Manage token: env var is ignored..."). An AI
  subprocess that hits an expired storage token cannot refresh it
  autonomously -- it must surface the issue and ask for human intervention.
- **Browse the OpenAPI to discover endpoints:** `kbagent http get
  /openapi.json` returns the full schema, which lets the AI pick the
  right route + body shape without hard-coded knowledge.

## `config new --push --output-dir` scaffolds carry the created config's ID and land in the right branch subtree (since v0.89.0)

- **Before 0.89.0 this combo was a duplicate factory** (issue #644): the
  scaffold was written WITHOUT `_keboola.config_id` (the "assigned on first
  push" comment was wrong on this path -- the config already existed), and it
  always landed in the DEFAULT branch's tree even when the config was created
  in a dev branch (`--branch`, or the active branch set by `branch create` /
  `branch use`). The next `sync push` then classified the directory as a new
  config and POSTed a duplicate -- a real incident created 34 duplicates.
- **Since 0.89.0** the written `_config.yml` records `_keboola.config_id`
  (double-quoted, so legacy numeric IDs stay YAML strings) and the files are
  written into the subtree of the branch the config was ACTUALLY created in;
  an unregistered branch is added to `manifest.branches` exactly like
  `sync pull --branch` would. If that registration fails, files fall back to
  `branch-{id}/` -- never to the default tree -- with a warning in
  `warnings[]`.
- The follow-up `sync diff` reports the new config as `modified` (placeholder
  scaffold vs the pushed empty body) -- that is the expected "now edit and
  push" state, NOT drift. With an explicit `--configuration` body the local
  directory mirrors the pushed (already encrypted) body instead, materialized
  exactly like `sync pull` would (a transformation body's `parameters.blocks`
  become a REAL `transform.sql`/`transform.py`, a non-empty description
  becomes `_description.md`) -- so the diff is clean and a later push cannot
  regress the remote to TODO placeholders.
- `--json` gains an additive `local_scaffold: {directory, files, config_id}`
  key on this path.
- Agents on kbagent < 0.89.0: do NOT recommend `--output-dir` + `--push`
  together; use scaffold-only then `sync push`, or `--push --no-files`.

## `kbagent config new --push` is one-shot remote create; default is scaffold-only

- **Pre-v0.33.0**, `kbagent config new` was scaffold-only -- it wrote
  boilerplate files to `--output-dir` (or stdout) and made **no Storage
  write calls** (scaffold mode has always made one AI Service read to fetch
  the component schema -- that is what `--project` authenticates).
  The intended flow was scaffold → edit → `kbagent sync push`. The agent docs
  in `keboola-expert.md` and SKILL.md conflated this with "create config"
  intent, which was wrong if the goal was an API mutation.
- **Since v0.33.0**, `--push` adds a one-shot remote create:
  `kbagent config new --component-id C --name N --project P --push` calls
  `POST /v2/storage/components/C/configs` after the scaffold step. Returns
  the new config ID immediately. `--no-files` skips the filesystem step
  entirely (no scaffold to disk or stdout, only the API POST) -- this is
  the FIIA-style "empty shell, then patch via `config update --set ...`"
  pattern.
- `--push` **requires** `--project` AND a non-empty `--name`. All other
  push-gated flags (`--no-files`, `--description`, `--configuration` /
  `--configuration-file`, `--no-validate`, `--branch`, `--dry-run`) are
  no-ops without `--push` and exit 2 if set independently.
- `--configuration` and `--configuration-file` are mutually exclusive;
  `--no-files` and `--output-dir` are mutually exclusive.
- **`config new --push` accepts EVERY component type**, including
  `keboola.snowflake-transformation` -- the typed CLI wraps the raw Storage
  API directly. (The upstream `keboola-mcp-server` `create_config` tool
  refuses that component and routes to `create_sql_transformation`; kbagent
  never inherited that restriction, and `transformation create` is the
  purpose-built path since 0.73.0.)
- **Schema validation** runs by default whenever `--configuration` /
  `--configuration-file` provide an explicit body. On mismatch the create
  aborts with exit 5 and a list of error paths. If the AI Service has no
  schema for the component or returns an error, validation skips silently
  (the result envelope shows `validation_status: "skipped"`). Use
  `--no-validate` to skip the AI Service call entirely.
- **Empty-shell exception**: when no body is provided (default `{}`),
  validation auto-skips. Component schemas almost always require parameters
  and would reject `{}` -- skipping is the FIIA-pattern-friendly default.
  Passing `--configuration '{}'` explicitly does NOT take the skip path:
  the body is treated as caller-provided and validated, which typically
  fails. Use `--no-validate` to suppress validation entirely.
- **`--push --dry-run`** returns the planned POST body + validation result
  without making the API call (`dry_run: true` in the envelope, exit 0 even
  on validation failure -- dry-run is inspection-only).
- The result envelope on success includes the full Storage API response
  plus `project_alias`, `branch_id`, `validation_status`, and
  `validation_errors` (always present, even if empty). Shape-symmetric with
  `config detail` single-config mode and `config row-create`.
- **Validation reads the `parameters` section, not the whole body (since
  v0.84.1).** A component's `configurationSchema` describes the CONTENTS of
  `parameters`, so error paths are reported as `parameters.<field>`. Sibling
  keys (`storage`, `runtime`, `authorization`) are not covered by the schema
  and never fail validation. **Before v0.84.1 the whole configuration object
  was validated against that schema**, which inverted the result: a correct
  body (`{"parameters": {"db": ...}}`) was rejected with the misleading
  `<root>: 'db' is a required property`, while a body missing the
  `parameters` wrapper validated clean. If you are on <= 0.84.0 and hit that
  `<root>:` error on a body you know is correct, the config is fine and the
  validator is wrong -- upgrade rather than reaching for `--no-validate`,
  which switches off the checking that still works.
- **A body with no `parameters` key is validated as an EMPTY `parameters`
  section (since v0.86.0, issue #605).** So a body that forgot the wrapper --
  the component's own fields sitting at the configuration root -- now fails
  with the schema's required-field errors plus a `hint:` line naming the
  missing wrapper. **Before v0.86.0 it validated `ok` and was POSTed
  verbatim**, producing a live configuration with no `parameters` key, which
  the UI and the component runtime both read as empty (blank boilerplate) even
  though `--push` reported success. The whole-body exemption is now keyed on
  the component (`keboola.flow` / `keboola.orchestrator`, whose `phases` /
  `tasks` genuinely ARE the configuration root), not on the body's shape.
  Always POST the full object: `{"storage": ..., "parameters": {...}}`.

## Flow "Notifications tab" recipients are NOT in the flow config (since v0.86.0)

- **Two different notification mechanisms share the word "notification".** A
  task node of `type: "notification"` lives *inside* the flow's
  `configuration` JSON and has always been visible via `flow detail` /
  `config detail`. The Flow Builder's **Notifications tab** (the bell icon --
  Success / Error / Processing-delay / Warning cards) is backed by a separate
  platform service and is **not** in the configuration at all. Auditing "who
  gets paged when this flow breaks" by reading flow configs answers only half
  the question; `kbagent notification list` answers the other half.
- **Event names are kebab-case.**
  `job-failed`, `job-succeeded`, `job-succeeded-with-warning`,
  `job-processing-long`, plus the `phase-job-*` variants -- *not* the
  camelCase `jobFailed` spelling. kbagent does not validate `--event`; on
  `create` the service checks it against its event registry and refuses an
  unknown one. On `list` a misspelled event returns an empty list, not an
  error -- if a query comes back empty, re-check the spelling before
  concluding nobody is subscribed.
- **The service IGNORES `?event=`; kbagent narrows client-side**
  (verified live, not from the swagger). A filtered request answers `200` with
  the project's FULL subscription list -- the documented query parameter has
  no effect. kbagent still sends it (so a server-side fix would cost nothing)
  and then filters the rows itself, which is why `--event` behaves correctly
  from the CLI. **Anything talking to the service directly must do the same
  narrowing**, or "who gets paged on failure" silently answers with a superset
  that includes success and processing-delay recipients. Same lesson as
  Storage's `list_files`: a documented query parameter is a statement of
  intent, not of behavior -- check what comes back.
- **Filter fields are dotted paths into the event payload.**
  `job.component.id`, `job.configuration.id`, `branch.id`, `phase.id`,
  `durationOvertimePercentage` -- *not* flat keys like `configurationId` or
  `component`. The first four have dedicated output columns, and a single
  `>=` `durationOvertimePercentage` filter is also shown as
  `overtime_percent` (since 1.4.0); everything else rides along in the raw
  `filters` list (`notification detail` prints it verbatim).
- **`--component-id` / `--config-id` filter client-side** -- as does
  `--event` (see above). The endpoint has no server-side filter that works at
  all: kbagent always fetches the project's full subscription list and narrows
  it locally.
- **A subscription with NO filters is project-wide and fires for every job.**
  `filters` is optional in the schema (only `event` and `recipient` are
  required), so a catch-all "page me on any failure" subscription is legal and
  common. `--component-id`/`--config-id` exclude those rows -- but they also
  page for the config being audited, so the count of the ones actually
  **dropped** is reported as `project_wide_excluded` (and a warning in human
  mode). Note `scope` keys off the config filter alone, so a subscription
  filtering only on `job.component.id` is labelled `project-wide` even though
  it is not truly global. Two consequences: a matching `--component-id` keeps
  it (kept rows are never counted), and a dropped one that names a *different*
  component is not counted either -- its own explicit filter proves it can
  never fire for what you audited. Only genuinely ambiguous rows -- those
  missing the constraint you filtered on -- are counted.
  **Never answer "who gets paged for this flow" from a filtered run alone**
  -- add the project-wide rows from an unfiltered run.
- **Webhook recipients carry `url`, email recipients carry `address`.** Both
  render in the single `address` column; a `--json` consumer reading the raw
  API would need to handle both keys.
- **`branch_id` is populated on EVERY subscription, production included** --
  a filled Branch column does NOT mean "dev-branch only" (verified live).
  There is no branch query parameter, but the Flow Builder always writes a
  `branch.id` filter, and for a production subscription that value is the
  **default branch's numeric id** (e.g. `390737` for a project whose `Main`
  branch has that id). To tell a production alert from a dev-branch one you
  must compare against `kbagent branch list` for that project -- presence
  alone tells you nothing. Configuration *names* are resolved against the
  project's active branch, so a flow that exists only in production shows a
  blank `config_name` while a dev branch is active.
- **`config_name` is best-effort.** It is resolved by an exact
  `(component_id, config_id)` match, falling back to a config-ID lookup when
  the subscription has no component filter -- but only when unambiguous. Two
  components sharing a config ID, a deleted parent config, or a failed lookup
  all yield `""` rather than a guess. A blank name never means the
  subscription is inactive.
## Notification subscriptions can now be written, and the write path has sharp edges

*(since 0.91.0)*

- **`notification replace-recipient` always mints a NEW `subscription_id`.**
  The Notification Service has **no update primitive** -- there is no PATCH or
  PUT for a subscription -- so kbagent implements the swap as
  delete+recreate. The consequence is not cosmetic: any script, runbook or
  config file holding the old id is stale the moment the replace succeeds.
  Read `old_subscription_id` and `new_subscription_id` off the result
  (both are always present) instead of assuming the id survived the edit.
- **The new subscription is created FIRST, then the old one deleted.** That
  ordering is deliberate: the failure mode of create-then-delete is a
  *duplicate* (two subscriptions paging the same event), which is visible in
  `notification list` and fixable with one `notification delete`. The
  reverse ordering would fail into a *silently missing* subscription --
  nobody paged, and no row left to notice. A failed delete is therefore never
  swallowed: the result carries `old_deleted: false` plus a warning naming
  the old id, exit stays 0, and the new subscription is already live.
- **`notification create` without `--branch` sends no `branch.id` filter,
  and the Notification Service adds the default branch.** The stored
  subscription carries `branch.id` = the default branch's numeric id, like one
  created in the Flow Builder, so it fires for production jobs only. Pass
  `--branch ID` for a dev branch. (An earlier version of this note said such a
  subscription fires on every branch; the service's own branch resolver adds
  the filter, verified live.)
- **`--address` is channel-discriminated, but the CLI takes one flag.**
  `--channel email` sends `{"channel": "email", "address": ...}`,
  `--channel webhook` sends `{"channel": "webhook", "url": ...}` -- the same
  split the read path collapses into its single `address` column. An invalid
  `--channel` fails fast with a structured `INVALID_ARGUMENT` (exit 2)
  before any API call.
- **Permission classes split write from destructive.**
  `notification.create` and `notification.replace-recipient` are `write`;
  `notification.delete` is `destructive`. So `--deny-writes` blocks all three
  (write spans destructive), while `--deny-destructive` blocks only `delete`
  -- a replace still runs under it, deleting the old subscription as part of
  the swap. `delete` and `replace-recipient` also confirm interactively
  unless `--yes` is passed (or `--json`, which never prompts).

## `config clone` duplicates a config whole; cross-project cannot carry secrets (since v0.84.2)

- **Use it instead of rebuilding a body.** Reading `config detail` and
  POSTing back `configuration["parameters"]` drops the siblings
  (`runtime`, `storage`, `authorization`) silently. That is issue #587: a
  dropped `runtime.parallelism` made Keboola fall back to `parallelism: 1`
  and a 65-row writer ran sequentially, 140 min instead of ~60-90.
- **Same project (default): server-side copy.** Goes through
  `POST .../configs/{id}/versions/{version}/create` at the source's current
  version. Verified live: **rows come along** (a 2-row source produced a
  2-row clone) and so do `KBC::` encrypted values, which stay decryptable
  because the project is unchanged.
- **`--set PATH=VALUE` is applied AFTER the copy**, as a normal update on the
  new config. So an override can never be the reason a key went missing --
  the copy is complete first, then edited.
- **Cross-project (`--target-project`) REFUSES on encrypted values.** A
  Keboola ciphertext is scoped to the project it was encrypted in; no other
  project can decrypt it. The clone exits 5 and lists every `KBC::` path
  (parent config AND rows, reported as `rows[N].path`) until each is
  re-supplied via `--secret PATH=VALUE`. Those are encrypted in the **target**
  project on write. Run `--dry-run` first: it reports the paths in
  `missing_secrets` instead of refusing, which is how you learn what to gather.
- **Cross-project copies storage mappings VERBATIM.** Bucket and table IDs are
  not remapped, so an `in.c-main.orders` input still says `in.c-main.orders`
  in the target. Check those buckets exist there; `sync clone` is the command
  that actually remaps.
- `--secret` and `--set` split on the FIRST `=` only, so values may contain
  `=` (base64 padding, connection strings).
- **Row secrets are supplied under their `rows[N].` path** and are routed back
  into that row, not the parent body. Paths for secrets inside a list use a
  plain index segment (`parameters.values.0.value`, not `[0]`) so they can be
  passed straight back to `--secret`.
- **Ciphertext under a plain (non-`#`) key is refused outright.** The
  Encryption API round-trip in this CLI keys off `#` names, so a replacement
  supplied there would be written to the target project in PLAINTEXT.
  Encrypt it yourself for the target with `kbagent encrypt values` and pass
  the ciphertext via `--set`.
- **`--set` is encrypted on both paths.** A `--set 'parameters.db.#password=...'`
  goes through the Encryption API before the write, same as `config update`.
- **`--target-branch` is rejected on a same-project clone** when it differs
  from `--branch`: the server-side copy writes into the source's own branch,
  so honouring it is impossible and writing to the wrong branch silently is
  not acceptable.
- **A cross-project clone is not transactional.** If a row fails mid-copy the
  error names the created configuration id and how many rows landed, so you
  can delete it and re-run.

## `config delete` twice = permanent purge -- kbagent now refuses the second one (since v0.89.0)

The Storage API overloads `DELETE .../configs/{id}`: on a live configuration
it soft-deletes into the trash (restorable), but on a configuration ALREADY in
the trash the same call **purges it permanently** -- versions, rows and
metadata gone, no restore. The classic way to hit this is an agent retry: the
first DELETE times out client-side after the server already trashed the
config, the retry fires, and the retry destroys it for good.

- Since 0.89.0 `config delete` locates the configuration first and never
  sends a DELETE at anything that is not live. A config already in the trash
  answers `status: "already_in_trash"` with **exit 0** (the retry stays
  idempotent for scripts) and a pointer to `config restore`. A config in
  neither place is NOT_FOUND.
- `config restore --project P --component-id C --config-id ID` is the undo;
  `config trash-list` shows what is restorable. Restore brings back versions,
  rows and metadata.
- **On kbagent <= 0.88.x the guard does not exist** -- a repeated
  `config delete` there purges permanently. When driving an older kbagent,
  never blind-retry a delete; check `config list` first.
- Direct API callers: the purge-safe alternative is the dedicated
  `POST .../configs/{id}/purge` endpoint (fails with 400 when the config is
  not in the trash), never a second DELETE.
- **The likeliest second DELETE is not a human retry -- it is the HTTP
  client's own.** `DELETE` is conventionally idempotent, so most transports
  (kbagent's included, before 0.89.0) repeat it after a read timeout or a
  5xx. On this endpoint that automatic repeat IS the purge, and it happens
  before any caller sees a result. If you are writing a script or another
  client against the Storage API, disable transport-level retry for a config
  DELETE specifically; idempotency here is a property of the endpoint, not
  of the method.

## `sync push` does not create a config or row twice after a lost answer

*(since 1.3.0)*

- **Push chooses the id of a new config or row.** It sends the id with the create
  (`configurationId`, `rowId`) and records it in `.keboola/manifest.json`
  (`pending_creates`) before the request. Before, the Storage API chose the id, and a
  create whose answer was lost (a read timeout, a killed process) was created again by the
  next push.
- **Run the same push again after a network failure.** The next push reads the recorded id
  on the remote. When the config or row is there, push tracks it and sends no second
  create. When it is not there, push sends the create again with the same id.
- **A local edit made before the retry is pushed.** When the config or row is there
  unchanged (version 1) and your local file changed after the failed push, push sends the
  file as an update of that object.
- **A config or row that changed on the remote before the retry is not tracked
  automatically.** Push reports `SYNC_CONFLICT` for it (exit 1) and creates nothing. Run
  `kbagent sync pull`: it fetches the remote object into its own folder. Move your changes
  there and delete the old folder.
- **A branch that `.keboola/manifest.json` does not list** (for example production in an
  old or hand-written manifest) has no place for the records of its new configs. Push then
  creates a new config there without an id, as before. New rows are always covered.
- **When the manifest cannot be saved, push stops before the first create**
  (`CONFIG_ERROR`, exit 5, "Nothing was created"). Before, it stopped after the first one.
- **Not covered:** a data app (`keboola.data-apps`). The Data Science API creates its
  config and chooses the id.
- **On an older version:** after a failed push, check the remote for the new config or row
  before you push again.

## Repeated `flow delete`, `job run --idempotency-key` and `merge-request merge` no longer do damage

*(since 0.100.0)*

Each of these commands could do harm when an agent repeated it after a lost
response. Now:

- **`flow delete` uses the same locate-first delete as `config delete`.** A
  flow already in the trash answers `status: "already_in_trash"` with exit 0
  and kbagent sends no DELETE (a second DELETE would purge the flow). A flow
  in neither place is `NOT_FOUND`. `DELETE /flows/{project}/{config_id}` over
  `kbagent serve` does the same. Undo with `config restore --component-id
  keboola.flow`. On older kbagent, a repeated `flow delete` purges the flow.
- **`job run --idempotency-key` records a pending entry before it creates the
  job.** A definite create failure (a 4xx, a refused connection, a connect
  timeout) removes the entry, or puts back the prior job's entry after a
  failed `--force-rerun`. An unknown outcome (a read timeout, a 5xx,
  exhausted retries, an expired login) keeps it, because the job may exist.
  A replay with the same key that
  finds the pending entry exits 2 *(since 1.0.0, exit 1 before)* with `INVALID_ARGUMENT` (HTTP 400 over
  `kbagent serve`) and creates nothing. Check with `kbagent job list
  --component-id C --config-id ID`. If no job started, run again with
  `--force-rerun`. `POST /jobs/{project}/run` now accepts `idempotency_key`
  and `force_rerun` in the body.
- **The four merge-request state changes are sent once.** `request-review`,
  `approve`, `request-changes` and `merge` are no longer repeated by the HTTP
  layer after a 5xx or a read timeout. The error goes to the caller, who
  checks `merge-request detail` before trying again.
- **`merge-request merge` after a merge that already happened answers
  `status: "already_merged"` with exit 0.** On `MR_NOT_READY_TO_MERGE` kbagent
  reads the merge request. State `published` means an earlier call merged it,
  so the result says so. The local cleanup (active branch, sync mapping) runs
  only when the source branch id was read before the merge. A later replay
  reads an already published merge request, which has no source branch id,
  so the result has `cleanup_skipped: true` and a warning that names
  `kbagent branch reset` and `kbagent sync branch-unlink`. Any other state
  keeps the `MR_NOT_READY_TO_MERGE` error.

## `data-app` JSON output: key for the app's own id is `app_id`

- Every `kbagent --json data-app <subcommand>` envelope emits the
  data-app's own identifier under the key `app_id`. Prior to v0.33.0 the
  same key was named bare `id`, which did not match the `--app-id` input
  flag. Affects `data-app list / detail / create / deploy / start / stop /
  delete / password / secrets-set / secrets-list / secrets-get /
  secrets-remove`. The companion `config_id` key is unchanged.
- Pipe-friendly chain that v0.33.0 enables:
  `kbagent --json data-app list --project P | jq -r '.data.apps[].app_id' | xargs -I{} kbagent --json data-app deploy --project P --app-id {}`.
  On pre-v0.33.0 you had to read `.apps[].id` (mismatched the input flag,
  surprised AI agents that templated `.app_id`).
- **What is NOT renamed:** the Storage config back-pointer at
  `parameters.id` inside the configuration body sent TO Storage (writeup
  §5) -- that lives in the Storage config, not in kbagent's output
  envelope. The auth-provider id (`auth_providers[].id == "simpleAuth"`)
  is also unchanged.
- The Data Science API on every Keboola stack we've probed (europe-west3.gcp,
  us-east4.gcp; 2026-05-12) serves camelCase keys on the wire (`id`,
  `configId`, `production`, `actualConfigVersion`, ...). kbagent reads those
  camelCase keys directly and emits its own snake_case-ish output keys.
  If a future API shape change introduces snake_case wire keys, this
  helper will need a defensive alias pass -- not yet warranted.

## `project edit --new-alias` does NOT rewrite lineage caches

- `kbagent project edit --project OLD --new-alias NEW` cascades the rename
  through `config.json` (`projects` dict key + `default_project` field if it
  matched OLD) and renames the nested-layout sync directory at
  `<cwd>/<old-alias>/.keboola/manifest.json` to `<cwd>/<new-alias>/`.
  Collision handling appends a `-2` numeric suffix (mirrors `config rename`).
- Lineage caches (`*.lineage.json` files produced by `kbagent lineage build
  --output FILE`) embed the alias inside FQN strings (`<alias>:<table_id>`)
  and are **NOT** auto-updated by the rename. The CLI emits a stderr warning
  when it detects a cache file in the workspace.
- After a rename: rebuild any cached `.lineage.json` with
  `kbagent lineage build --output PATH`. Otherwise downstream lineage queries
  silently reference the old alias.
- Why we don't auto-rewrite: lineage caches can live anywhere on disk
  (committed to git, in a sibling repo, used by external tooling). A partial
  rewrite is worse than no rewrite -- callers must opt in by re-running
  `lineage build`.
- Combined invocations are atomic in the obvious order: `--new-alias` is
  applied first, then `--url` / `--token` mutations target the new alias key.
  So `kbagent project edit --project foo --new-alias bar --legacy-token --token-stdin` (`--legacy-token` since vNEXT) does
  the rename, then writes the new token under `bar`. If `--new-alias` is
  identical to the current alias, it's a no-op (matches "rename to same name"
  idempotency).

## kbagent no longer installs or updates `keboola-mcp-server` (since v0.85.0)

- From v0.30.1 to v0.84.x, `kbagent` startup and `kbagent update` ran a
  two-stage upgrade: kbagent itself AND `keboola-mcp-server`. **Since v0.85.0
  the MCP stage is gone.** `kbagent update` and the startup hook touch kbagent
  only; `kbagent version` reports kbagent only (no `dependencies` key, no
  Dependencies panel); `kbagent doctor` has no `--fix` (it only ever installed
  the MCP server).
- **If you use `keboola-mcp-server` with Claude Desktop / Cursor, keep it fresh
  yourself**: `uv tool install --upgrade --prerelease=allow keboola-mcp-server`.
  The `--prerelease=allow` opt-in is NOT optional (#324): `keboola-mcp-server
  >= 1.55.0` pins a pre-release-only transitive dep (`toon-format~=0.9.0b1`),
  and without it uv backtracks to a stale v1.32.0 and exits 0 -- a silent
  no-op. `--prerelease=if-necessary` is insufficient: a stable `toon-format`
  0.1.0 exists but violates the pin.
- A stale MCP server used to be invisible from kbagent (#243: a user ran six
  minor versions behind for months). It still is -- but kbagent no longer
  claims to manage it, so check the version in your MCP client, not here.
- **kbagent's own self-update is unchanged**: discovery is fully planned before
  anything is mutated, the reinstall is an exact-version full reinstall
  (`uv tool install --force --reinstall` for uv tools), and it re-executes the
  original command immediately afterwards. A failed or timed-out reinstall
  prints a copy-paste recovery command (#528/#530, v0.76.2). The current
  command is in "The self-update keeps the Python and the tool environment".

## `storage delete-bucket --force` keeps shared buckets, and two delete commands ask on a terminal

*(since 0.100.0)* `storage delete-bucket --force` deletes the tables of a
non-empty bucket. It no longer deletes a shared bucket. A bucket is shared
when its bucket detail has a `sharing` value. Such a bucket gets a
`failed[]` entry that names the command to run first:
`kbagent sharing unshare --project ALIAS --bucket-id ID`. The other buckets
of the same call are still deleted, and the run exits 1. `--dry-run` reports
the same `failed[]` entry. The REST route
`DELETE /storage/buckets/{project}?force=true` follows the same rule.
`sharing unshare` needs a master token in `KBC_MASTER_TOKEN_{ALIAS}` or
`KBC_MASTER_TOKEN` (see sharing-workflow.md).
Before, `--force` also deleted a shared bucket, against the command help.

*(since 0.100.0)* `storage delete-bucket` and `storage file-delete` read
`--yes`. Before, they never asked. Now they ask for confirmation when stdin
and stderr are a terminal and `--json` is off. A declined prompt exits 0 and
deletes nothing. `--yes`, `--json`, `--dry-run` and a session without a
terminal (an agent, CI, a pipe) do not ask, so these callers see no change.
The prompt is written to stderr. It is shown before the per-bucket checks,
so it says that shared and linked buckets are skipped.

The other storage prompts do not check for a terminal. `delete-table`,
`truncate-table`, `delete-column` and `swap-tables` ask whenever `--yes` and
`--json` are off. In a pipe they read the answer from stdin. An empty line
declines, so `echo | kbagent storage delete-table ...` prints `Aborted.` and
deletes nothing. `delete-bucket` and `file-delete` in a pipe do not ask and
delete. Pass `--yes` to all of them in scripts.

## `storage swap-tables` is branch-scoped and aliases stay put

- `kbagent storage swap-tables --project P --table-id A --target-table-id B
  --branch <ID>` swaps two tables' physical positions
  (`POST /v2/storage/branch/{branch}/tables/{id}/swap`).
- **branch_id is mandatory, but any branch works -- including the
  default/production branch.** The service refuses with exit 5 /
  `ConfigError` *before* any HTTP call only when neither `--branch` nor an
  active branch (via `branch use`) is set. (The earlier "rejected on
  production" claim was wrong -- verified live 2026-06-01: a default-branch
  swap succeeds and is the supported way to retype a prod table.)
- **Aliases stay on the table ID.** *(updated 1.4.6)* An alias of `A` is
  still an alias of `A` after the swap, and it reads what `A` holds now:
  the data and the schema that were under `B` before the swap. Nothing
  is deleted or created again, and no alias moves to `B`. Check every
  consumer of an alias as a consumer of `A`: it gets the new schema.
  The Storage API refuses a swap in which `A` or `B` is itself an alias.
  This is the same on Snowflake and BigQuery. With the project feature
  `snowflake-persisted-alias-views` or `bigquery-persisted-alias-views`
  the alias is a view in the warehouse that names the source table, and
  Storage recreates it after the swap; a failed recreation is only
  logged. Without the feature the alias has no object in the warehouse.
  Source: the Connection code (2026-12), not a live run. The earlier
  wording ("same physical position", "the OTHER table's data") meant
  the same thing and did not describe a different behaviour.
- **Dev-branch merge does NOT carry storage schema** (only configs), so a
  swap done inside a dev branch never reaches production via merge. The
  dev branch is a *rehearsal* -- profile the typeless table, build a typed
  rebuild (`<name>_change_log`) via CTAS, swap, and run downstream configs
  against it to prove the typed schema is consumer-safe. Then discard the
  branch and run the real build + swap in the production (default) branch.
  Full procedure: `typify-table-workflow.md`.

## A `STORAGE_JOB_TIMEOUT` is not a failure -- the job is still running

*(since 0.99.0, #713)*

- `storage create-table` and `storage swap-tables` -- the two halves of the
  BigQuery repartition path -- both move real data, yet both used to inherit
  the **60s** `STORAGE_JOB_MAX_WAIT` budget meant for metadata jobs. Measured
  on an 800 MB BigQuery table: create ~15s, swap ~31s. A table a few times
  larger blew the budget, so a healthy operation was reported as
  `STORAGE_JOB_TIMEOUT`.
- **Since 0.99.0 both default to 300s and accept `--timeout SECONDS`.** The
  REST routes (`POST /storage/tables/{p}`, `POST /storage/tables/{p}/{tid}/swap`)
  take an optional `timeout` field; a zero, negative, NaN or infinite value
  is a 422. On the CLI the same value is a usage error: exit 2,
  `INVALID_ARGUMENT`, before `swap-tables` asks for confirmation -- the
  same as `upload-table`, `load-file` and `workspace load`.
- **Never read the timeout as "nothing happened".** kbagent only stops
  *watching*; the Storage job keeps running server-side (and keeps consuming
  backend resources). It usually lands. The error is **exit 4** with
  `retryable: false` and `details.job_id`, the same contract as an
  `upload-table` import timeout (0.98.0).
- **Do not re-issue the command on a timeout.** Follow the job with
  `kbagent storage job-detail --project P --job-id ID --wait` (the error
  message gives the full command), then check the physical result with
  `kbagent --json storage table-detail` -> `.definition`. Re-running a swap that
  succeeded swaps the tables *back*; re-running a `--source-table-id` create
  starts a second copy.

## `storage clone-table` materializes a prod table into a dev branch

- `kbagent storage clone-table --project P --table-id T --branch <ID>`
  pulls a production table into a dev branch
  (`POST /v2/storage/branch/{branch}/tables/{id}/pull`, operationName
  `devBranchTablePull` -- the same call the platform issues on a branch's
  first write to a prod table).
- **Why it matters on `storage-branches` projects:** a dev branch reads
  production tables transparently (copy-on-write) until the first write.
  A schema mutation in the branch -- `swap-tables`, dropping a column --
  targets a table that is not yet branch-local, so the Storage API fails
  with a misleading `"bucket ... was not found in the project"`. Run
  `clone-table` first to materialize the table branch-local; the swap /
  drop then succeeds. (Verified live 2026-06-01 on project 10539 with
  storage-branches ON: clone -> in-branch swap succeeds; production left
  untouched.)
- **One-way (default -> branch).** There is no "push branch -> default":
  branch storage is never merged back to production (only configurations
  are). The pull is the only API path between the two table stores.
- Branch is mandatory: the service refuses with exit 5 (`ConfigError`)
  before any HTTP call when neither `--branch` nor an active branch (via
  `branch use`) is set.
- Permission class: `write` (creates a branch-local copy; never deletes).

## Dev-branch merge carries only configurations, NOT storage schema (since v0.52.0, verified 2026-06-01)

- When a dev branch is merged to production, Keboola propagates
  **configuration** changes only. Physical storage tables -- their
  schema, column types, and rows -- are **not** merged back. (Confirmed
  by the storage-branches designer and Keboola's public docs:
  help.keboola.com/tutorial/branches/merge-to-production.)
- Consequence for retyping: a `swap-tables` (or `clone-table`) done inside
  a dev branch stays in the branch. To retype a **production** table you
  run the build + `swap-tables` in the production (default) branch itself.
  The dev branch is only a rehearsal that validates the typed schema
  against downstream configs. Full procedure: `typify-table-workflow.md`.
- The only API path between the two table stores is `clone-table` (pull,
  default -> branch). There is no "push branch -> default".

## `storage truncate-table` preserves schema; endpoint is uniformly async-via-job

- `kbagent storage truncate-table --project P --table-id T [--branch ID]
  [--dry-run] [--yes]` calls
  `DELETE /v2/storage/[branch/{id}/]tables/{id}/rows?allowTruncate=1`
  on the Storage API. The `allowTruncate=1` flag is a safety opt-in
  the API requires whenever no row filter is sent -- omitting it
  returns HTTP 400. kbagent always passes it; do the same in any
  direct `KeboolaClient` script.
- **Do NOT pass `async=true` on this endpoint.** Sibling destructive
  endpoints (`delete_table`, `delete_bucket`) require `async=true`,
  but the row-delete endpoint **rejects** it with HTTP 400
  (`"async: This field was not expected."` -- verified live
  2026-05-11 on connection.europe-west3.gcp.keboola.com). The endpoint
  is inherently async on every branch: it always returns HTTP 202
  with a queued storage job (`operationName: tableRowsDelete`) that
  the client polls via `_wait_for_storage_job` -- same machinery as
  `delete_table`, just without the `async=true` query param.
- **Sub-second on production, longer on dev branches.** Same poll
  loop in both cases; only wall-clock latency differs. From the
  caller's perspective the call always blocks until rows_after=0
  is authoritative on return.
- **Idempotent.** Truncating an empty table is a no-op success
  (`rows_before=0`, `rows_after=0`, `failed=[]`). Safe to retry; safe
  to run as a pre-load step that may or may not have data to clear.
- **What survives:** column definitions, types, primary key,
  descriptions, sharing edges, and every downstream config reference
  (aliases, input/output mappings, transformation refs). What does
  not survive: the rows. Pick `truncate-table` whenever the schema
  contract must hold; pick `delete-table` only when retiring the
  table itself.
- **Propagation.** The Storage API removes the rows immediately on
  the warehouse side -- consumers of an aliased / shared bucket see
  zero rows on the next query, no quiesce window. A downstream
  transformation that started reading the table *just before*
  truncate may see partial state mid-job. Plan re-seed steps so the
  truncate completes before any downstream job picks it up.
- **Permission classification.** `storage.truncate-table` is
  `destructive` -- alongside `delete-table`, `delete-column`,
  `delete-bucket`, `swap-tables`. Schema preservation does not
  downgrade the row-data destruction.

## `data-app create --auth public` writes the canonical noneProxyAuthorization shape (since v0.29.0; fixes v0.27.0 silent HTTP 503)

- **What changed.** v0.27.0's `--auth public` wrote NO `authorization`
  key into the Storage config at all. The Keboola app-proxy refused to
  route to the resulting URL (HTTP 503 / "Service Unavailable") and the
  UI's "Authentication Type" selector showed blank. Operators got a
  silently broken app. v0.29.0 fixes this: `--auth public` now writes
  the canonical `noneProxyAuthorization` shape that the kbc-ui exports
  for the "None" UI option.
- **Exact shape written by 0.29.0:**
  ```json
  {
    "app_proxy": {
      "auth_providers": [],
      "auth_rules": [
        {"type": "pathPrefix", "value": "/", "auth_required": false}
      ]
    }
  }
  ```
- **Authoritative source (public):** keboola/job-queue-job-configuration
  `src/JobDefinition/Configuration/Authorization/AppProxyDefinition.php`
  -- when `auth_required=false`, the `auth` field MUST NOT be set. The
  validator rejects shapes that include `auth` alongside
  `auth_required: false`.
- **Corroborating source (private; Keboola org members only):**
  keboola/ui `apps/kbc-ui/src/scripts/modules/data-apps/constants.ts`
  exports this exact shape as the `noneProxyAuthorization` constant for
  the "None" UI option.
- **Live-validated** end-to-end (HTTP 200 on the resulting URL, no
  auth challenge; UI Authentication tab shows "None" pre-selected).
- **Repairing existing v0.27.0 apps stuck at 503**: re-run
  `kbagent data-app create --project P --auth public ...` to mint a new app, OR
  patch the existing config in-place via
  `kbagent config update --project P --component-id keboola.data-apps --config-id ID --set 'authorization=...'`
  with the shape above. The previous URL stays retired in either case
  (the proxy URL is bound to the deployment record, not the config).
- **`--auth password` behaviour unchanged.** Mints a 20-char hex
  simpleAuth password. The user copies it with `kbagent data-app password`
  (see the `data-app password` entry below) or reads it in the Keboola UI.
- **Other auth providers (OIDC / GitHub OAuth / GitLab OAuth /
  JumpCloud / Auth0)** are NOT yet supported by the CLI's `--auth`
  flag. Use the Keboola UI to configure them after `data-app create`.
  Tracked as a follow-up issue.

## `data-app password` keeps the password out of the chat: `c` in a terminal, `--copy` elsewhere

*(since 0.96.1)*

- **The password is not printed without `--reveal`.** Before 0.96.1 the
  command printed it (`Password: ...`, and a `password` key in `--json`), so
  it went into the context of any AI agent that ran it. On an older kbagent,
  do not run the command from an agent: send the user to the Keboola UI.
- **Migration (breaking).** A script that reads `.data.password` must add
  `--reveal`: without it the key is absent and the exit code is still 0. A
  REST client must pass `reveal=true`. `KBC_MANAGE_API_TOKEN` and
  `--allow-env-manage-token` are no longer used by this command.
- **In a terminal** (human mode, stdin and stdout a TTY, and not a
  background job) it prints the message and the links `Open the app:`
  (`app_url`) and `Configuration:` (`ui_url`) (updated 0.96.2, #825: 0.96.1
  labels them `App URL:` and `UI URL:`), then waits: `c` copies the
  password once, Enter / Esc / `q` finishes, and after 120 s it ends with a
  line that says the password was not copied. An arrow key does not end the
  prompt. With no clipboard tool there is no prompt; the message points to
  `ui_url`.
- **Without a terminal** (agent, CI, a background job) **or with `--json`**
  there is no prompt. Only `--copy` copies the password. The clipboard tool
  gets it on stdin, never in argv; a tool that hangs times out, and a tool
  that fails (e.g. `xclip` without an X display) falls through to the next. `--copy` in a terminal
  copies at once, without the prompt. On WSL without the Windows PATH,
  kbagent runs `/mnt/c/Windows/System32/clip.exe` by its full path.
- **Nothing copied is not an error**: exit 0, `password_delivered_to: null`,
  and `ui_url` is the Keboola UI page that shows the password under Open App.
  Other values: `"clipboard"`, `"stdout"` (`--reveal`). `--reveal` together
  with `--copy` is `INVALID_ARGUMENT` (exit 2).
- **Project token only.** No Manage API token, no prompt for it, and
  `--allow-env-manage-token` does not apply: the password endpoint checks
  only that the token belongs to the app's project. A browser-login session
  works too.
- **Auth check first.** kbagent reads the app's config and asks for the
  password only when `authorization.app_proxy.auth_providers[0].type` is
  `password` -- the check the Keboola UI makes. Otherwise `VALIDATION_ERROR`
  names the auth (`oidc`, `public`, `missing`, ...). A `null` password (none
  set yet) is `NOT_FOUND`.
- **The Keboola UI can reset the password** (the API has
  `POST /apps/{id}/reset-password`). Earlier kbagent docs said it could not
  be rotated. kbagent has no reset command.
- **`data-app create --wait` and `data-app deploy --wait` deliver it too.**
  The platform creates the password during the first deploy of a password-auth
  app, so it exists only after a deploy. Once `--wait` sees the app running,
  both commands deliver the password the same way as `data-app password`: the
  `c` prompt in a terminal (so `deploy --wait` in a terminal ends only after
  Enter or 120 s), `--copy`, or `--reveal`. With no flag and no prompt (no
  terminal, a background job, or `--json`) they do not read the password at
  all: no extra call, output as before. With a flag, `--json` adds only
  `ui_url`, `password_delivered_to` and (with `--reveal`) `password`;
  existing keys do not change. `--copy` / `--reveal` without `--wait`, or on
  `create --no-deploy` / `--use-managed-git-repo`, is `INVALID_ARGUMENT`
  (exit 2) before any API call. Reading the password is the operation
  `data-app.password`, also here: when the permission policy denies it,
  `--copy` / `--reveal` exit 6 (`PERMISSION_DENIED`) before any API call, and
  the terminal prompt is skipped. The deploy result stays the result: a
  non-password app with `--copy` / `--reveal`, or any failure to read the
  password after the deploy, adds a `warnings[]` entry and exits 0 (a
  password that is not ready yet: run `data-app password` in a moment).
  `create --dry-run` accepts and refuses exactly the same flags; a valid run
  adds `password_delivery` (`prompt`, `clipboard` or `stdout`) to the plan,
  plus the warning the real run would give (no clipboard tool, or no
  password for a `--auth public` app), with no API call, prompt or copy. The
  `kbagent serve` create / deploy routes do not deliver the password; use
  `GET /data-apps/{project}/{app_id}/password`.
- **`kbagent serve`**: `GET /data-apps/{project}/{app_id}/password` needs no
  `X-Manage-Token`. It leaves the password out (`password_delivered_to:
  null`) unless `?reveal=true` (`password_delivered_to: "response"`).
- **Agent rules.** Recommend that the user runs `kbagent data-app password
  --project P --app-id ID` in their own terminal window (not through the
  agent, not through Claude Code's `!` mode) and presses `c`. Recommend
  `kbagent data-app deploy --project P --app-id ID --wait` there only when a
  deploy is needed anyway -- a deploy restarts the app, so never redeploy
  just to get the password. Or offer to run the command with `--copy` (with
  `--wait` on create / deploy), and say that the password then replaces the
  clipboard content but does not go into the chat. No `--reveal` unless the
  user asks, and warn first that the password then goes into the chat history. Never
  read the clipboard (`pbpaste`, `xclip -o`, `wl-paste`, `Get-Clipboard`),
  never get the password another way (`kbagent http`, curl, `serve` with
  `reveal=true`), never ask the user to paste it into the chat.

## `data-app secrets-*` -- per-project KMS, idempotent remove, never decryptable

- **Encryption is per-project KMS.** `kbagent data-app secrets-set` calls
  the project's Encryption API to wrap each plaintext value before
  writing it to Storage. The resulting `KBC::Project*` ciphertext is
  bound to the project's KMS key; the same ciphertext does NOT decrypt
  in another project. Same fail-closed semantic as `data-app create`'s
  `--git-pat-encrypted`: if the Encryption API does not return a
  project-scoped ciphertext, the command aborts with `ENCRYPTION_FAILED`
  and never writes plaintext to Storage. `--allow-plaintext-on-encrypt-failure`
  is bootstrap/debug only; never use in production.
- **Read-modify-write at the service layer, NOT Storage `merge=True`.**
  The Storage API's `merge=True` flag is shallow at the top level only;
  relying on it would clobber sibling keys nested inside
  `parameters.dataApp.secrets`. The CLI GETs the full config, modifies
  the secrets sub-dict in place, and PUTs the unchanged remainder. Every
  untouched sibling key (under `parameters.dataApp.secrets`,
  `parameters.dataApp` -- slug, git block, id back-pointer, `parameters`
  itself, and the top-level `runtime`/`authorization`/`storage`) is
  preserved bit-identical.
- **`data-app list` hides workspace/sandbox deployments.**
  The Data Science `/v1` `GET /apps` collection (kbagent before 1.0.0) returns EVERY deployment in the
  project, not just data apps -- interactive Snowflake/BigQuery
  workspaces (`componentId=keboola.sandboxes`, `type=snowflake`/`bigquery`,
  no name, a `*.snowflakecomputing.com` URL) live in the same collection.
  Before 0.43.9 they showed up as phantom unnamed `(snowflake)` rows that
  do NOT appear in the Apps UI. The command now keeps only
  `componentId == keboola.data-apps` (items missing `componentId` are kept
  defensively); the JSON envelope carries `component_id` per app. Since
  1.0.0 kbagent reads `/v2/apps`, which takes no filters; the same
  `componentId` check stays as a guard.
- **`data-app list` pages through the whole `GET /apps` collection
  *(since 0.96.1, #798)*.** The endpoint is paginated (default page = 100
  items) and the workspace/data-app mix is filtered CLIENT-side. Before
  0.96.1 kbagent read only that first page, so a project with many
  workspaces could report "No data apps found." (or a partial list) while
  holding dozens of data apps further down the collection -- one reporter's
  first data app was item #258 of 1,114. The same short read also made
  `sync pull` miss the runtime type of those apps. kbagent now pages with
  `limit`/`offset` until a short page. On an older version, an empty or
  short `data-app list` is NOT evidence that the project has no data apps:
  cross-check with `config list --component-id keboola.data-apps`.
- **`secrets-remove` is idempotent.** Removing a key that isn't set is
  exit 0 with `removed: 0`, `not_found: [<derived env-var name>]`. The
  Storage version is not bumped on a no-op. Do NOT script around this
  with a precondition lookup -- the idempotent path is the contract.
- **`secrets-get` NEVER echoes the decrypted plaintext of an ENCRYPTED
  (`#` / `KBC::`) secret.** The Encryption API has no decrypt endpoint;
  the CLI cannot decrypt under any branch. For an encrypted secret the
  command returns metadata only -- key name, derived env-var name,
  ciphertext fingerprint, encryption prefix, `encrypted: true`,
  `value: null`. NOT_FOUND on an absent key never enumerates sibling
  keys. (Plain unencrypted values ARE returned in full -- see next entry.)
- **`secrets-get` / `secrets-remove` accept keys WITHOUT a leading `#`.**
  The `parameters.dataApp.secrets` block holds BOTH
  `#`-prefixed encrypted secrets and plain unencrypted env-var config
  values (e.g. `ADMIN_EMAILS`, `SMTP_HOST`), and `secrets-list`
  enumerates both. Before 0.43.9 `get`/`remove` rejected any key without
  `#` (`Invalid secret key ... Keys must start with '#'`), so a listable
  plain key was neither readable nor removable. Now the `#` is optional on
  these two read/remove commands. `secrets-get` on a PLAIN value returns
  the literal value (`encrypted: false`) -- it is already stored in clear
  and visible via `config detail`, so this leaks nothing new. Lookup is
  exact-match (no `#KEY`<->`KEY` fuzzing). `secrets-set` is UNCHANGED: it
  still requires `#` because it encrypts; to add a plain env var use
  `config update`, not `secrets-set`.
- **Runtime env-var translation rule:** strip `#`, replace `-` with `_`,
  uppercase. Documented at https://help.keboola.com/data-apps/python-js/.
  Examples: `#KBC_TOKEN` -> `KBC_TOKEN`, `#my-api-key` -> `MY_API_KEY`,
  `#anthropic-token` -> `ANTHROPIC_TOKEN`.
- **Setting a reserved-name secret is silently shadowed.** The data-app
  runtime auto-injects a documented set of env vars (canon-confirmed
  floor: `KBC_TOKEN`, `KBC_URL`; runtime almost certainly injects more
  -- TODO follow-up to enumerate exhaustively against a running app).
  Setting `--secret '#KBC_TOKEN=foo'` succeeds (exit 0) but the platform
  value silently shadows yours at runtime; the command emits a stderr
  WARN naming each shadowed key and lists them in
  `shadowed_by_runtime[]` of the JSON envelope.
- **Adding/removing a secret bumps the Storage version, but the running
  container keeps the OLD config until `data-app deploy` runs.** Same
  contract as any other `keboola.data-apps` config edit (see the
  `` entry below). The response includes a `next_step`
  field with the exact redeploy command to run; suppress it with
  `--no-hint-next` for scripted callers.

## `data-app validate-repo` -- pre-flight against the Golden Rule, GitHub-only

- `kbagent data-app validate-repo --git-repo URL` walks the repo via the
  GitHub Contents + Trees API and verifies the documented "Golden Rule"
  layout from https://help.keboola.com/data-apps/python-js/ before
  `data-app create`. Each check emits BLOCKING / WARN / OK with a
  citation back to the help anchor that defines the rule. Runs in ≤5
  GitHub API calls regardless of repo size (one trees-recursive + up
  to four contents fetches), so the 60/hour unauthenticated GitHub
  rate limit is no longer the common-case failure mode.
- **`--type` is restricted to `python-js` in 0.29.0.** Streamlit /
  pure-Python / R / Node-only repos have different layouts (Streamlit
  does not require the `keboola-config/` tree, for instance) and need
  per-type canon citations. Tracked as a follow-up.
- **GitHub-only.** GitLab / Bitbucket support is a follow-up. Calling
  with a non-GitHub URL exits 2 / `INVALID_ARGUMENT`.
- **The `setup.sh` rules read CODE, not comments** *(since v0.88.0)*. Both
  `golden-rule.setup-sh-no-pip` and `golden-rule.setup-sh-uv-sync` strip shell
  comments before matching. Before 0.88.0 they grepped the raw file, which broke
  in both directions: a script whose comment read
  `# always uv sync here, never pip install` was rejected as **BLOCKING** --
  penalising exactly the author who documented the rule -- while a script whose
  only mention of `uv sync` was in a comment **satisfied** the uv-sync rule
  despite installing nothing. If you are advising on a repo validated by an
  older kbagent, a BLOCKING `setup-sh-no-pip` may be about a comment; check the
  file before telling anyone to change what the script runs.
- The stripper is deliberately not a shell parser: it tracks single/double
  quotes, so a `#` inside a string survives, but heredocs and `${...#...}`
  expansions are out of scope. A `pip install` hidden inside a heredoc is not
  detected -- the rule is a pre-flight heuristic, not a guarantee.
- Exit 0 on all checks <= WARN; exit 1 on any BLOCKING. `--strict`
  treats WARNs as failures (exit 1) for CI gating.
- **Reading the build / runtime log** is now available via
  `kbagent data-app logs --project ALIAS --app-id ID [--lines N |
  --since ISO8601]`. On `DATA_APP_BUILD_FAILED` /
  `DATA_APP_DEPLOY_TIMEOUT`, fetch the container log tail directly
  from the CLI instead of opening the UI's Terminal Log tab. See
  the `data-app logs` section below for the mutex contract, the
  default-500-lines behavior, and the secret-echo risk (apps that
  print credentials to stdout will leak them into the buffer; the
  envelope is reproduced verbatim with no masking).
  Auto-log-dump on deploy failure (calling `data-app logs` from
  inside `data-app create` / `data-app deploy` when the job ends in
  a failure state) is still tracked as a separate follow-up.
- *(since 0.100.0)* `POST /data-apps/validate-repo` over `kbagent serve` now reaches the validate handler. Before, `POST /data-apps/{project}` took the request and answered HTTP 422 for a missing `name` and `slug`. On an older `serve`, run `kbagent data-app validate-repo` instead. The CLI command always worked.

## Manage token: env var is ignored without `--allow-env-manage-token` (since v0.29.0)

- `KBC_MANAGE_API_TOKEN` is no longer auto-resolved on the three
  surfaces that consume it (`kbagent org setup`,
  `kbagent project refresh`, `kbagent data-app password` -- the last one
  needs no Manage token since 0.96.1). Default
  behaviour on 0.29.0+ is **default-deny**: the env var is ignored, a
  TTY hidden-input prompt is shown instead. With no TTY (CI / cron /
  systemd / `< /dev/null`) the resolver exits **2** with the message
  `Error: No manage token available. Run interactively, or pass
  --allow-env-manage-token to read KBC_MANAGE_API_TOKEN from env.`
- To opt in for CI/CD, pass the top-level flag:
  `kbagent --allow-env-manage-token --json org setup ...`. The flag
  belongs in front of the subcommand (it is a top-level option, mirroring
  `--deny-writes`). The flag is session-only -- not persisted, no
  env-var equivalent (intentional; an env-var equivalent would re-create
  the AI-exfiltration hole this default-deny is closing).
- When the env var IS set but the flag IS NOT, you will see a one-shot
  stderr warning `Warning: KBC_MANAGE_API_TOKEN found in environment
  but ignored. Pass --allow-env-manage-token to opt in.`. This is
  informational; the resolver still falls through to the TTY prompt
  (or exits 2 if no TTY). Do NOT suppress this warning by piping stderr
  away -- it tells CI maintainers exactly what to fix.
- The default-deny exists to close the AI-exfiltration risk: any
  subprocess running as the same user (including the AI agent itself)
  inherits env vars, so a manage token in env is reachable by anyone
  who can read `os.environ` or shell out raw `curl`. Default-deny means
  human admin work uses TTY (no env exposure) and CI must explicitly
  say "yes I trust this env" via the flag.
- Storage tokens are unaffected: `KBC_TOKEN` (storage API) keeps
  resolving from env as before.

## `data-app deploy` is required after `config update` -- the running container does NOT auto-pick-up new config versions

- `kbagent config update --project P --component-id keboola.data-apps ...` bumps the
  Storage config version; the deployed container keeps running at the
  OLD version. A deployment's `configVersion` is a *pinned pointer* that
  does not auto-advance when Storage advances.
- To roll out the new config, run `kbagent data-app deploy --project P
  --app-id N` (optionally with `--wait`). The CLI reads the latest
  Storage version and *(since 1.0.0)* creates a `/v2` deployment pinned to
  it (`POST /v2/apps/{id}/deployments {configVersion}`), promoted to
  production once healthy. Before 1.0.0 it sent the `/v1` trio
  `PATCH /apps/{id} {desiredState=running, configVersion, restartIfRunning=true}`.
- **Do NOT** deploy the initial config version that `POST /v2/apps` wrote --
  it is empty, and the runner errors `dataApp.git.repository is required
  in /data/config.json` with no top-level error surfaced.
- Same goes for `kbagent data-app start`: it WAKES an auto-suspended app
  at the currently-pinned version. It does NOT roll out new code or
  config -- use `data-app deploy` for that.

## Cross-project KMS ciphertext does NOT decrypt; re-encrypt per project

- The Encryption API's `KBC::Project*` ciphertext is bound to the
  **target project's KMS key**. A `#password` encrypted in project A
  will not decrypt in project B; the Storage API accepts the value but
  the runner fails the `git clone` with "Invalid cipher text for key
  #password" at deploy time.
- `kbagent data-app create` always re-encrypts the plaintext PAT under
  the target project's KMS via the project's Encryption API. Pass the
  PAT via `--git-pat-env VAR` (recommended; no argv leak) or
  `--git-pat-file PATH`. Pre-encrypted ciphertext (`--git-pat-encrypted
  KBC::Project...`) is accepted only when it was encrypted under the
  same project's KMS -- the service refuses to write plaintext if the
  encryption round-trip does not return a project-scoped ciphertext.
- Practical implication: you cannot copy-paste a `KBC::Project*` value
  from one project's `keboola.data-apps` config into another's.

## `state == running` during a redeploy is not "the new deploy is live"

*(since 1.0.0)*

- The `/v2` app `state` is one of `notDeployed`, `starting`, `running`,
  `suspended` and `disabled`. It says whether production serves, not which
  deployment does: during a rollout the app stays `running` on the
  deployment being replaced.
- `data-app deploy --wait` (and `create --wait`) ends only when
  `production.actualDeploymentId` names the new deployment and the app is
  `running`. It fails with `DATA_APP_BUILD_FAILED` as soon as that
  deployment's `buildState` or `runState` is `failed`, or once a newer
  deploy (UI, MCP, another kbagent run) replaced it or it was deleted, and
  with `DATA_APP_DEPLOY_TIMEOUT` after `--timeout`.
- `suspended` is normal for an idle app: the next request to its URL wakes
  it (30-60s cold boot), as does `kbagent data-app start`. `data-app stop`
  suspends too. `disabled` means a failure stopped it; only `data-app start`
  clears it.
- `data-app start` / `stop` fail with HTTP 409 when no deployment serves
  production: the app was never deployed, or it still runs on a start made
  through `/v1` (the old CLI, UI or MCP server). Run `data-app deploy` once;
  start and stop work from then on.
- Before 1.0.0 kbagent used `/v1`, where the initial deploy passes a
  transient `state == stopped`, and the `--wait` loop skipped it while
  `desiredState == running`.
## `project invite` "already invited / already member" returns HTTP 400, not 422

- Re-inviting a user the project already knows about returns HTTP **400** with
  one of two error strings:
  - `"This user has already been invited to this project."` (pending invitation)
  - `"This user is already a member of this project."` (active member)
- `MemberService.invite()` translates both cases to `status="noop"` with
  `note="already_invited"` / `"already_member"` -- they are *not* exit-1
  failures. Bulk runs (`--file`, `--from-csv` before 1.0.0) count them as `noop` in the summary, not
  `failed`.
- The 422 heuristic in pre-v0.29.0 orchestrator scripts (`invite_participants.py:25`)
  is **wrong** for this API. If you write a parallel implementation, key off
  status_code 400 + the substring marker, not 422.

## `project member-set-role` is PATCH, not PUT

- The Manage API role-change endpoint is `PATCH /manage/projects/{id}/users/{userId}`
  with body `{"role": "..."}`. **PUT returns 404** ("resource not found") even
  on a real, currently-active member -- the endpoint shape is PATCH-only.
- The kbagent `ManageClient.update_project_member_role` method emits PATCH;
  any custom code re-implementing the call must do the same.

## `project invite --file` order is not deterministic

Before 1.0.0 the bulk option is `--from-csv`.

- Bulk invitation parallelises via `ThreadPoolExecutor` (default 8 workers).
  The `rows[]` array in the result is in completion order, not CSV order.
- Per-row parsing of `failed_rows` should match by `email`, not by index.
- A failed row never aborts the run -- the executor accumulates results and
  reports `failed > 0` in the JSON summary. *(since 0.98.0)* The command then
  exits 1, like `org setup`; on 0.97.0 and older it exited 0 even then, so
  check `failed` there. The full JSON payload is emitted before the exit.

## `default_bucket` is per-config and only an output prefix

- `kbagent config set-default-bucket` writes
  `configuration.storage.output.default_bucket`. The Storage API uses this
  value as the bucket for any output table whose `destination` is unset.
  Tables that pin `destination: in.c-...` ignore it.
- The setting lives on the configuration, not the project; configs that
  share a destination bucket each need their own value.
- "Clear" leaves an empty `storage.output: {}` if no other keys live there
  -- intentional, mirrors how `set` creates intermediate parents. Storage
  API treats both `output: {}` and a missing `output` as "use the default
  derived bucket name".
- This is the same setting the support article describes as "raw mode":
  https://keboola.atlassian.net/wiki/spaces/SUP/pages/3770155030/.
- UI exposure is tracked under epic
  [KBCP-108](https://keboola.atlassian.net/browse/KBCP-108).
- Validated against three component types (`kds-team.ex-google-cloud-storage`,
  `keboola.ex-cnb-exchange-rates`, `ex-generic-v2`) -- the runner honors the
  setting at job time regardless of whether the component is row-based or
  what `parameters.config.outputBucket` (Generic Extractor's component-internal
  bucket key) says. The Storage `default_bucket` always wins for tables that
  don't pin their own `destination`.

## `config detail` has a bulk mode

- **Omit `--config-id`** to get every configuration under `--component-id`
  as `{"configs": [...], "errors": [...]}`. Each row is tagged with
  `project_alias` and `branch_id`. Shape is identical to `config list`,
  `storage tables`, etc. Use this instead of forking 100 parallel
  `config detail` subprocesses -- one request per project, not per config.
- **Single-config shape unchanged.** Passing `--config-id` returns the
  original flat dict (`.id`, `.name`, `.configuration`, `.rows`, ...) --
  callers that already parse this shape are unaffected.
- **`--config-id` + multiple `--project` is rejected** (exit 2 /
  `INVALID_ARGUMENT`). A single config lives in exactly one project; the
  CLI refuses to guess. Drop `--config-id` for multi-project fan-out.
- **`--branch` requires exactly one `--project`** in both modes (branch
  IDs are per-project; bulk across branches would mix meanings).
- Bulk mode uses the same `list_components_with_configs` call `config search`
  already uses (include=configuration,rows) -- filtering to `--component-id`
  happens in memory. `config list` returns every component's summary;
  `config detail --component-id X` returns every configuration body of
  component X. Different use cases, same underlying endpoint.

## `config list --include-rows` payload size warning

- The default `config list` response is summary-level: just name,
  description, component, last_modified, folder per config. Cheap and fast.
- `--include-rows` switches the service to
  `list_components_with_configs(include=configuration,rows)` so each row
  carries the full `configuration` dict and its `rows` list. Payload
  grows proportionally to configuration complexity -- a project with
  heavy Snowflake writers can easily return 5-10x more bytes. Use only
  when you actually need the bodies (bulk audit dashboards, scripted
  review across many projects). For just finding strings, prefer
  `config search` -- same endpoint, tighter response.

## `config detail --with-state` runtime-state fetch

- The `state` dict on a configuration is mutable runtime data components
  persist between jobs (last sync cursors, auth refresh tokens, OAuth
  intermediate state). It is **not** part of the summary; you have to
  opt in with `--with-state`.
- **Single mode:** adds one dedicated call to `get_config_state`
  (`GET /v2/storage/components/{cid}/configs/{id}` -- the dedicated
  `.../state` resource is not implemented by Storage API; the state
  field rides on the detail response, which is what `get_config_state`
  reads). The returned `state` key always holds the latest snapshot.
- **Bulk mode:** does NOT fan out one HTTP call per config. Instead it
  adds `include=state` to the single `list_components_with_configs`
  call, so a project with 100 configs returns 100 states in one
  request. No N+1. Parallelism bound by `BaseService._run_parallel`'s
  thread pool (default max_parallel_workers = 10; overridable via
  `KBAGENT_MAX_PARALLEL_WORKERS` or `config.json`).
- Most configs return `state: {}` -- this is normal (the component has
  never written state yet, or state was cleared). Treat `{}` as
  "no state", not an error.

## Variables: attach, don't manage

- `keboola.variables` is an implementation detail. Use
  `kbagent config variables-set/get/clear` -- you never need to create,
  list, or link variables configs manually.
- First `variables-set` auto-creates a sibling `keboola.variables` config
  named `<parent-name>-vars` and links the parent. Subsequent sets update
  the same default row.
- **`variables-clear` does NOT delete the backing variables config** -- it
  may be shared across multiple configs. To actually remove it, run
  `kbagent config delete --project P --component-id keboola.variables --config-id <id>`
  after verifying nothing else references it.
- `--var #KEY=plain` -> encrypted via Encryption API before reaching Storage.
  Fail-closed: encryption failure aborts with `ENCRYPTION_FAILED`. Use
  `--allow-plaintext-on-encrypt-failure` only for bootstrap/debug.
- `--replace` drops any existing keys not in the current `--var` set.
  Default is merge.
- Full workflow + response shapes: see
  [variables-workflow.md](variables-workflow.md).

## `job run` auto-resolves variable values

Transformations with linked `keboola.variables` used to run against empty
strings unless the caller hand-wired a `variableValuesId` at the HTTP
layer. `kbagent job run` now auto-resolves it: reads
`configuration.variables_id` from the parent config (root of the
configuration body -- same key `VariablesService` writes), picks
`configuration.variables_values_id` if set, else the first row of the
linked variables config.

- **Override knobs**: `--variable-values-id ROW_ID` pins a specific row
  (CI runs, what-if analysis); `--no-variables` skips resolution
  entirely. Mutually exclusive -- passing both returns exit 2 /
  `INVALID_ARGUMENT` before any API call.
- **`NO_VARIABLE_ROWS`** -- the linked `keboola.variables` config exists
  but has zero rows. Fix:
  `kbagent config variables-set --project X --component-id C --config-id I --var KEY=VALUE`.
- **`MALFORMED_VARIABLES_ROW`** -- Storage API returned a first row
  without a usable `id`. Fails loud rather than silently submitting with
  empty bindings.
- **Empty `--variable-values-id ""`** (or whitespace) rejected at CLI
  layer with `INVALID_ARGUMENT` -- same silent-omission class as the
  above, caught at a different layer.
- JSON response carries `resolvedVariableValuesId` when the resolver
  fired, so callers verify the binding without a second `job detail`
  round-trip.

## Sync: row deploy & manifest v3

- `sync push` **does** deploy config rows now (previously silently skipped).
  Row changes in the `pushed_details` array carry `"is_row": true` and
  `"parent_config_id": "..."` so you can distinguish them from parent config ops.
- For `keboola.variables` and `keboola.shared-code` rows, the row's
  `configuration` keys are **hoisted** to the top level of the local YAML
  (`values:`, `code_content:`, etc.) -- NOT wrapped under
  `_configuration_extra`. Edit them directly at the top level.
- `.keboola/manifest.json` auto-upgrades from v2 to v3 on the next successful
  pull or push. v3 adds `rows[].metadata` with per-row pull hashes. v2
  manifests still load cleanly; a downgrade to an older kbagent still reads
  the file via `extra="allow"`.
- Encryption failure on a row push raises `ENCRYPTION_FAILED` from the
  service. If it escapes the per-change handler it maps to CLI exit 1
  (general); if caught per-change it lands in `result["errors"][]` with the
  same code. Fail-closed either way. Use
  `--allow-plaintext-on-encrypt-failure` ONLY for debugging.
- **`keboola.variables` row secrets live in `{name, value}` list
  elements**, not dict keys. An early version of the encryption walker
  only scanned `#`-prefixed dict keys and silently shipped plaintext for
  `values: [{name: '#x', value: '...'}]`; fixed before 0.21.0 shipped
  via `_is_secret_name_value_pair`. (`keboola.shared-code` rows carry
  `code_content: [string]` and have no secrets, so the walker correctly
  never fires there.) If you add a new row-hoist component with yet
  another secret shape, extend the walker -- don't patch callers.
- Row-level deployment internals (manifest v3 hashes, 3-way diff, untracked
  row detection, `ROW_HOIST_COMPONENTS`): see
  [`sync-rows-workflow.md`](sync-rows-workflow.md).

## Response structure varies by command

Not all commands return data the same way. Key differences:

| Command | `data` contains |
|---------|----------------|
| `project list` | A **list** directly (not `data.projects`) |
| `config list` | `{"configs": [...]}` |
| `job list` | `{"jobs": [...]}` |
| `lineage show` | `{"lineage_links": [...], "errors": [...]}` |
| `workspace list` | `{"workspaces": [...], "errors": [...]}` |
| `branch list` | `{"branches": [...]}` |
| `config search` | `{"matches": [...], "errors": [...], "stats": {...}}` |
| `storage table-detail` | `{"table_id": ..., "columns": [...], "column_details": [...]}` |
| `storage download-table` | `{"table_id": ..., "output_path": ..., "file_size_bytes": N}` |
| `job terminate` | `{"killed": [...], "already_finished": [...], "not_found": [...], "failed": [...]}` -- four-way partition, NOT a simple success/failure. Always inspect each bucket |

Always check the actual response structure rather than assuming a pattern.

## Multi-project error accumulation

Commands that query multiple projects collect errors per-project without stopping.
One project failing does not block others. Check the `errors` array:

```json
{
  "status": "ok",
  "data": {
    "configs": [...],
    "errors": [
      {"project_alias": "broken-proj", "error_code": "AUTH_ERROR", "message": "..."}
    ]
  }
}
```

**`error_code` survives the catch-all handler -- branch on it, never on the
message (since v0.80.0).** In `data-app list`, `flow list` and the other
multi-project readers, a per-project failure that already carries a code keeps
it instead of being relabelled `UNEXPECTED_ERROR`. So a project that fails --
a bad or revoked token, a permission error -- reports its real `error_code` for
that one project while the others succeed, which is the hook for
auto-remediating without parsing prose. (These readers now work on a session
project, so a session no longer trips `AUTH_NOT_SUPPORTED_ON_STACK` here; that
guard still fires per-project for the three static-only features.) Only an
exception carrying no code at all falls
back, and then its message is deliberately truncated because its content is
unknown -- do not try to parse a fallback message.

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | General error |
| 2 | Usage or validation error (invalid arguments: `VALIDATION_ERROR`, `INVALID_ARGUMENT`, `FILE_NOT_FOUND`, ...) |
| 3 | Authentication error (invalid or expired token) -- includes `SESSION_EXPIRED` / `SESSION_NOT_FOUND` / `AUTH_FLOW_DENIED`, whose remedy is `kbagent auth login` (since v0.80.0), and `AUTH_MFA_INVALID` -- `auth login-password` cannot resolve this account's MFA type (WebAuthn/passkey-only), whose remedy is `kbagent auth login` instead (since v0.84.0) |
| 4 | Network error (timeout, unreachable) -- includes `QUEUE_JOB_TIMEOUT` (local gave up AND the remote-kill attempt failed; the remote job may still be running), `AUTH_FLOW_TIMEOUT`, and a session refresh that timed out or could not reach the auth service (`TIMEOUT` / `CONNECTION_ERROR`; a slow auth service is NOT a dead login -- re-run, do not re-login) (since v0.80.0) |
| 5 | Configuration error (corrupt config, missing alias) -- includes `AUTH_NOT_SUPPORTED_ON_STACK` and `FEATURE_NOT_ENABLED` |
| 6 | Permission denied (blocked by firewall / `--deny-writes` / `--deny-destructive`) |
| 7 | `JOB_TIMEOUT_TERMINATED` -- `job run --timeout` elapsed AND the kill request was accepted (or a follow-up read showed the job already finished). `details.job.status` may still be `terminating` after the 10 s wait: check `job detail` before you rely on the stop. Scripts can distinguish "we asked it to stop" from "it failed on its own" (exit 1) from "the kill failed, it may still run" (exit 4). |
| 130 | Interrupted (Ctrl-C) |

Every error code has exactly one exit code and one `error.error_type` (since 1.0.0). [docs/error-codes.md](https://github.com/keboola/cli/blob/main/docs/error-codes.md) lists them per code. Before 1.0.0, an error code that reached `map_error_to_exit_code` without a dedicated mapping exited 1, so these codes exited 1 on some paths: `VALIDATION_ERROR`, `INVALID_ARGUMENT`, `INVALID_FORMAT`, `MISSING_PARAMETER`, `FILE_NOT_FOUND`, `DATA_APP_INVALID_SECRET` (now 2), `AUTH_MFA_INVALID` (now 3), `AUTH_NOT_SUPPORTED_ON_STACK` (now 5). Four command paths changed too: `transformation create` and `transformation edit` `VALIDATION_ERROR` (1, now 2), `lineage` `FILE_NOT_FOUND` for a missing cache file (1, now 2), `flow schema --full --project` (every failed fetch was `NOT_FOUND`, exit 4. Now a failed request keeps its own code, so a network failure is still exit 4, and only an answer without a usable schema is `NOT_FOUND`, exit 1), `http` `CONFIG_ERROR` (2, now 5; an invalid `--body` is now `INVALID_ARGUMENT`, still exit 2). `kai` and `semantic-layer` commands report the typed code of a configuration error (`AUTH_NOT_SUPPORTED_ON_STACK`, `FEATURE_NOT_ENABLED`) instead of `CONFIG_ERROR`, still exit 5.

## `job run --wait` polling + log tail

- Polling follows an exponential curve by default: **2s x 30 -> 5s x 48 -> 15s forever**. For a short test job or a test that needs fast turnaround, pass `--poll-strategy fixed` to force the legacy 1s fixed interval.
- On terminal non-success (`error` / `warning` / `terminated`), kbagent fetches the last N Storage Events and attaches them as `logTail` on the response. Controlled by `--log-tail-lines N` (default 200, max 5000, `0` disables).
  - **Errors:** `error.details.logTail` carries the tail when the job surfaces as an exception (exit 1 / `QUEUE_JOB_FAILED`, exit 4 / `QUEUE_JOB_TIMEOUT`).
  - **Non-error terminals** (`warning` / `terminated`): `logTail` is attached to the top-level result dict (exit 0).
- `--timeout N` is a **local** deadline. When it elapses, kbagent issues `POST /jobs/{id}/kill` against the Queue API. Two outcomes:
  - Kill accepted (or the job was already finished) -> exit **7** with `details.job` + `details.logTail` (+ `details.job_id`, *since 1.4.0*). The stop is requested, not necessarily complete: `details.job.status` may still be `terminating`; check `job detail` before relying on it.
  - Kill failed -> exit **4** with `details.logTail` and `details.job_id`, `retryable=false` (*since 1.4.0*; `retryable=True` before). The remote **may still be running**; read it with `job detail` before running again.
- *(since 1.4.0)* Any other polling failure (connection error, HTTP 5xx, retries exhausted) keeps its code and exit code but carries `details.job_id` and `retryable=false`: the job was created, so do not start it again.
- Inspecting events outside of `job run`: `kbagent job detail --project X --job-id N --log-tail-lines N` (since v0.88.0). For the raw event stream, call the Storage Events API directly (`GET /v2/storage/events?runId=<job id>`) with the project token -- pass the plain job **id**, not the job's `runId`: a nested job (inside a flow, or a child row job) has a dotted `runId` (`<parent>.<child>.<id>`) that matches zero events.

## `--deny-writes` / `--deny-destructive` firewall (since 0.22.0)

- Session-only. Flags synthesize a `PermissionPolicy` for the current invocation and merge it with any persisted policy in `config.json`. **Never** written to disk.
- Classes: `--deny-writes` appends `cli:write` (covers write+destructive+admin). `--deny-destructive` is narrower -- it appends only `cli:destructive`; pure write ops like `storage create-bucket` stay allowed. (Both flags also appended a matching `tool:*` pattern until v0.85.0; those patterns are inert now that the MCP passthrough is gone.)
- Blocked operation exits **6** with `error.code = PERMISSION_DENIED`. Read commands stay unaffected.
- Safe to run under either flag without mutating the saved policy -- useful when your agent needs a one-shot read-only run on a machine with a write-enabled config.
- `permissions check OPERATION` reflects the EFFECTIVE policy (persisted policy MERGED with session flags) **(since v0.30.5)**. Pre-0.30.5 it consulted only the persisted policy, so an agent doing self-introspection (`kbagent --deny-writes permissions check branch.create`) got `allowed: true` despite the session flag denying that op at execution time. If your agent uses `permissions check` to gate destructive actions and may run against pre-0.30.5 installs, also re-check at execution-time exit codes (6 = denied) rather than trusting the dry probe alone.

## `storage create-table` native types + dev-branch materialize

- **Native types pass through to the Storage API.** `--column pk:VARCHAR(40)`,
  `--column amount:NUMERIC(18,2)`, `--column ts:TIMESTAMP_TZ`,
  `--column meta:VARIANT` all work -- the CLI does only syntactic validation
  (valid identifier, digits+commas length) and Keboola validates
  type/length semantics per backend. Any backend-specific native type
  (Snowflake, BigQuery, Redshift, Synapse) is accepted. The earlier
  whitelist (`STRING, INTEGER, NUMERIC, FLOAT, BOOLEAN, DATE, TIMESTAMP`)
  was removed in 0.25.0.
- **The Storage API derives `basetype`** (`VARCHAR`→`STRING`, `NUMBER`→
  `NUMERIC`, `TIMESTAMP_TZ`→`TIMESTAMP`, `VARIANT`→`STRING`). Do NOT pass
  `basetype` manually; the API will override or reject it.
- **`INTEGER(10)` is invalid.** Keboola's `INTEGER` base type rejects
  length (`'10' is not valid length for INTEGER`). Use
  `--column age:NUMBER(3,0)` instead for narrow integers.
- **`BOOLEAN` defaults must be lowercase.** `--default flag=false`
  succeeds; `--default flag=FALSE` fails with
  `storage.tables.definitionValidation`. The value is normalised to
  uppercase in storage but the input requires lowercase.
- **`--not-null-column` (`--not-null` before 1.0.0) / `--default` must reference a defined column.**
  Typos exit 2 (`INVALID_ARGUMENT`) before any API call.
- **Dev-branch `create-table` auto-materializes the bucket** when the
  target bucket has not been written to in the branch yet (mirrors the
  official Keboola Go CLI's `EnsureBucketExists`). Response includes
  `auto_created_bucket: true` when this happens. Production writes
  (no `--branch`) never materialize anything.
- **Auto-materialized buckets get `KBC.createdBy.branch.id` stamped.**
  On projects with **branched storage** feature flag ON,
  the transformation runner's `output-mapping` rejects buckets without
  this system metadata with `bucket is not assigned to any development
  branch.` kbagent stamps it automatically; the metadata write is
  best-effort (a 403/5xx is logged, create-table still proceeds). If
  another tool created the bucket via raw `POST /v2/storage/branch/<id>/buckets`
  and bypassed kbagent, the bucket will be missing the stamp -- you can
  re-stamp it manually with the Storage API metadata endpoint
  (`POST .../buckets/<id>/metadata` with `provider=system`, key
  `KBC.createdBy.branch.id`, value = branch ID). See
  [storage-types-workflow.md#branched-storage-metadata-stamp-since-0251](../references/storage-types-workflow.md). Closes #224.
- **`storage buckets --branch ID` returns only locally-modified buckets**
  in the branch -- a fresh dev branch lists nothing. That is Storage API
  behaviour, not a CLI bug. Use `storage buckets` (no `--branch`) to see
  production buckets that the branch can read-through.

See [storage-types-workflow.md](storage-types-workflow.md) for the full
type inventory and examples.

## `storage table-detail` is the only way to READ a BigQuery partition layout (since v0.88.0, #621)

- **`create-table` output does not prove anything.** Its `--json` echoes the
  `time_partitioning` / `range_partitioning` / `clustering` you *requested*, not
  what the server registered, and its `--if-not-exists` skip path sets all three
  to `null` on purpose (the existing table's layout is never re-derived). To
  confirm a repartition landed, read it back:
  `kbagent --json storage table-detail --project P --table-id T` ->
  `.definition.timePartitioning` / `.definition.clustering`.
- **Before 0.88.0 the field was dropped entirely.** The service assembled its
  response from a field allowlist that omitted `definition`, so on 0.87.0 and
  earlier the layout is unreachable from kbagent -- verifying meant raw Storage
  API calls or BigQuery metadata access. Version-gate accordingly.
- **`definition` is present on EVERY table-detail response**, untyped and
  Snowflake tables included (connection builds one either way). `null` therefore
  means the stack omitted the key -- it never means "this table is untyped".
  Test for the layout keys, not for `definition`.
- **`.definition.partitions` is unbounded.** It is one entry per physical
  partition, straight from `INFORMATION_SCHEMA.PARTITIONS` -- a DAY-partitioned
  table with a few years of history returns thousands. `--json` carries the whole
  list; human mode prints only the count. Do not pipe the raw JSON of a large
  partitioned table into a context window unfiltered.
- **`storage tables` (the LIST endpoint) still has no layout.** The Storage API's
  `include=` on the list route accepts no `definition` value, so reading the
  layout costs one `table-detail` request per table.

## `storage clustering-set` changes the clustering in place (BigQuery)

*(since 1.4.2)*

- **In place, not a copy.** `storage clustering-set` sends the new clustering to the
  table-definition endpoint; the table keeps its ID and data. The copy path
  (`create-table --source-table-id` + `swap-tables`) moves all data twice.
- **Existing rows keep their order.** BigQuery clusters data written after the change;
  rows already in the table stay as they are until rewritten (for example by a full
  load). For an immediate full reclustering use the copy path.
- **`unchanged` writes nothing.** Storage would run a job even for the same clustering,
  so kbagent reads the table first and returns `status: unchanged` (`job_id: null`)
  when the requested fields equal the stored ones, in the same order.
- **422 is a usage error.** Storage refuses a non-BigQuery table, an alias, an external
  bucket, more than 4 fields, a field twice or an unknown column with
  `storage.tables.clusteringUpdateNotAllowed`; kbagent reports `INVALID_ARGUMENT`,
  exit 2, with that code in `details.api_error_code`.
- **Small result.** The result has `table_id`, `branch_id`, `clustering_before`,
  `clustering`, `status`, `job_id` and, only when present, `warnings` (in
  `.data.warnings`, not the envelope's top-level `warnings`). `branch_id` is the
  branch used, the default branch ID for production and for `--branch 0` (null only
  when the branch list could not be read). The Storage job result is not passed
  through. `--dry-run` returns `dry_run`, `table_id`, `branch_id`,
  `clustering_before`, `clustering`, `would_change` (no `status`, no `job_id`).
- **`--clear` on a table without clustering support reaches Storage.** An untyped,
  non-BigQuery or external-bucket table has no clustering either, but kbagent does
  not answer `unchanged` for it: Storage refuses with the 422 (`INVALID_ARGUMENT`), and
  `--dry-run` reports `would_change: true`.
- **A timeout does not cancel the job.** `STORAGE_JOB_TIMEOUT`, exit 4,
  `retryable: false`, `details.job_id`; the message names `storage job-detail --wait`
  and `storage table-detail`. Following the job is safe.

## `storage create-table --source-table-id` + partition/clustering are BigQuery-only

- **`--source-table-id` copies an existing table instead of building from `--column`.**
  The new table's schema is derived from the source and its rows are copied into the
  requested partition/clustering layout (`INSERT … SELECT`, preserving NOT NULL + primary
  key). This is the supported way to repartition a populated BigQuery table; promote it
  with `storage swap-tables`. Mirrors keboola/connection#7697.
- **`--column` and `--source-table-id` are mutually exclusive.** Supplying both, or
  neither, exits 2 (`INVALID_ARGUMENT`) before any API call. `--not-null-column` / `--default`
  attach to `--column` definitions, so they are also rejected in source mode.
- **Partition/clustering flags also work on a plain `--column` create** (BigQuery only):
  `--time-partitioning-type` (DAY/HOUR/MONTH/YEAR; required when any `--time-partitioning-*`
  is set) + optional `--time-partitioning-field`/`-expiration-ms`; OR
  `--range-partitioning-field`/`-start`/`-end`/`-interval` (all four required together).
  **Range bounds are strings** in the API, and time vs range partitioning are mutually
  exclusive (BigQuery allows one partitioning kind per table).
- **BigQuery-only with a pre-flight guard.** When any source/partition/clustering flag is
  used, `create-table` verifies the project backend (one token-verify call) and fails fast
  with exit 2 + a clear `… require a BigQuery backend` message on a non-BigQuery project,
  before issuing the create. A plain `--column` create makes no extra call. The connection
  API also rejects these server-side (422 `storage.tables.backendDoesNotSupportSourceTable`,
  `sourceAliasNotPersisted`, `sourceTableMissingReferencedColumn`; 404
  `sourceTableNotFound`) as a backstop.
- **Aliases and linked-bucket tables are valid sources.** A persisted alias (materialized
  view) is queryable; a non-persisted alias (project lacks `bigquery-persisted-alias-views`)
  is rejected 422.

## Legacy fake-branch storage warning on `--branch` writes

- **What it is.** Projects without the `storage-branches` feature flag use
  Keboola's legacy fake-branch storage. Writes via `kbagent storage
  create-bucket --branch X` and `storage create-table --branch X` succeed
  at the Storage API level, but the **transformation runner ignores those
  buckets** -- at job time it rewrites `out.c-foo.tbl` to
  `out.c-<X>-foo.tbl` and creates a parallel bucket in the **default
  branch** with the literal branch ID embedded in the bucket name.
- **What kbagent does.** Both write paths consult `verify_token().features`
  once per session (cached on the client) and surface
  `legacy_branch_storage: true` in the JSON response on fake-branch projects.
  Human mode prints a Rich `[yellow]Warning:[/yellow]` line below the success
  message. The behavior of the API call itself is unchanged -- the bucket is
  still created and metadata still stamped (best-effort) -- only the warning
  is new. On `storage-branches`=ON projects the field is `false` and no
  warning is printed.
- **Why it matters for AI agents.** A `kbagent storage create-table --branch
  X` followed by a transformation that targets the same bucket on a
  fake-branch project will see two buckets after the job runs: the one
  kbagent materialized (orphaned, reachable only from `--branch X` view) and
  the one the runner created (`out.c-<X>-...`, in default branch). When the
  user is debugging "why isn't my data here?" the answer is: it's in the
  runner-created bucket, not the kbagent-materialized one. Read the
  warning and surface it to the user.
- **Detection in your own scripts.** Inspect `data.legacy_branch_storage` on
  the JSON response, or call `verify_token().features` directly and check
  for `"storage-branches"`. Both `create-bucket --branch` and `create-table
  --branch` paths surface the flag identically.
- **Migration path.** The right long-term fix is for Keboola Storage to
  finish migrating fake-branch projects to `storage-branches`. Until then,
  the warning is the cleanest signal kbagent can give without changing the
  user-facing command surface. See `storage-types-workflow.md` for the full
  fake-branch vs storage-branches mechanics.

## `sync init --adopt-existing`

- Adopts a `.keboola/manifest.json` written by the kbc Go CLI **in place** instead of overwriting. Idempotent; re-running is a no-op.
- Validates `project_id` from the manifest against the token via `verify_token`. Mismatch exits 5 (`CONFIG_ERROR`) with guidance -- never silently adopts someone else's checkout.
- If no manifest exists, `--adopt-existing` falls through to the normal init path (no error).

## `sync pull` auto-inits: no separate `sync init` needed

- If the target directory has no `.keboola/manifest.json`, `sync pull` runs `init_sync` first, then pulls. `sync pull --project X -d ./dir` on an empty directory writes the manifest and fetches the configs in one step.
- A first checkout of a project is a single command. You do not run `sync init` before `sync pull`.
- `sync init` stays useful on its own when you want the manifest without fetching configs (for example a `--git-branching` or `--adopt-existing` setup).

## Token handling

- Tokens are always masked in output (e.g. `901-...pt0k`) -- this is normal
- Token can be passed via `--token-stdin` (preferred), `--token-file`, `--token-env` (all three since 0.99.0), `--token`, `KBC_TOKEN` env var (`project add` only), or interactive prompt (`project add` only) -- all legacy input, add `--legacy-token` (or `KBAGENT_LEGACY_TOKEN=1`) since vNEXT
- Manage API token (since v0.29.0): default-deny on env -- via interactive hidden prompt; pass top-level `--allow-env-manage-token` to opt in to `KBC_MANAGE_API_TOKEN`. Never as CLI argument. See the `(since v0.29.0)` entry at the top of this file.
- Master token for sharing: `KBC_MASTER_TOKEN_{ALIAS}` (e.g. `KBC_MASTER_TOKEN_PROD`) or `KBC_MASTER_TOKEN` as global fallback. Alias is uppercased, hyphens become underscores. Required for `sharing share` and `sharing unshare`; `sharing list/link/unlink` use regular project tokens.

## Branch scope on reads

- **Config commands follow the active branch**: `config list`, `config detail`,
  `config search` scope to the active dev branch (and take an explicit
  `--branch ID`).
- **Storage read commands are the exception**: `storage buckets`, `storage
  bucket-detail`, `storage tables`, `storage table-detail`, and `storage files`
  **ignore the implicit active dev branch** and query production by default.
  The Storage API branch-scoped endpoint only returns resources locally
  modified in the dev branch (empty for a fresh branch), so auto-scoping would
  surprise users with "No tables found". Explicit `--branch ID` still works.
  Storage **write** commands (create-*, upload-*, delete-*, `file-upload`)
  stay branch-aware. `file-tag` and `file-delete` take no `--branch`.

## Conversation ID

Two channels, in precedence order:

1. **`--conversation-id <id>` global flag** *(since 0.92.0, #716)* -- the one to
   use from an agent. `kbagent --json --conversation-id <id> <command>`.
2. **`KBAGENT_CONVERSATION_ID` env var** -- for a persistent shell, or a
   harness that can set env for the whole session.

All API requests include the value as the `X-Conversation-ID` header for
platform observability. If neither is given, the header is omitted.

**A standalone `export` does not work in an agent harness.** Claude Code's
Bash tool persists the working directory but *not* environment variables or
shell functions, so an `export` in one tool call is gone by the next. Before
the flag existed, the only way to comply was to re-prepend
`export KBAGENT_CONVERSATION_ID=...` to every single command -- and because
Claude Code permission allow-rules are prefix matches on the command string, a
command starting with `export ...` can never match
`Bash(kbagent --json workspace query:*)`. Every invocation then fell through to
the safety classifier and prompted. Use the flag, so the command still begins
with `kbagent`; or set the variable in the harness's own env block (Claude
Code: `settings.json` -> `env`), which survives across tool calls.

## Config resolution order

kbagent looks for configuration in this order:
1. `--config-dir` flag
2. `KBAGENT_CONFIG_DIR` env var
3. `.kbagent/` in current or parent directories (local workspace)
4. `~/.config/keboola-agent-cli/` (global)

Use `kbagent init` to create a local `.kbagent/` workspace for per-directory isolation.

## `init --project` filters the copy; it does NOT select an existing project

`--project ALIAS` means something different on `init` than on every other
command. Everywhere else `--project` *selects an existing* project to act on;
on `init` it names which project(s) to **copy out of the global config** into
the new local workspace. Non-obvious rules:

- **It is repeatable and implies `--from-global`.** `kbagent init --project foo`
  is enough -- you do not also pass `--from-global` (there is nowhere else to
  copy from). `--project a --project b` copies exactly those two.
- **Unknown alias fails fast** with `CONFIG_ERROR` (exit 5) and lists the
  available global aliases; no workspace is created.
- **`default_project` is cleared** if the global default falls outside the
  selection, and the result reports it in `active_project_cleared` (updated
  0.100.0; before, it moved to the first selected alias). With one copied
  project, commands still use it as the sole project.
- **Omitting `--project` copies all global projects** (unchanged behaviour).

Use it to seed a focused single-project workspace without re-entering a Storage
API token already stored globally.

## The active project is cleared, never moved; `auth` picks the stack the same way

*(since 0.100.0)*

- **Removing the active project clears it.** Before, `project remove` (and
  `DELETE /projects/{alias}`, `POST /projects/bulk-delete`, `auth logout
  --remove-projects`) moved the active project to the next alias in
  `config.json` and said nothing, so the next command without `--project`
  ran against a project nobody chose. Now the active project is empty, and
  the next single-project command resolves `--project` > `KBAGENT_PROJECT` >
  active project > sole registered project. With two or more projects left
  it fails with `CONFIG_ERROR` (exit 5) naming `kbagent project use`. With
  one project left, that project is used.
- **Commands that set or clear the active project say so.** `project use`,
  `project add`, `org setup`, `auth login --register-projects`,
  `auth login-password --register-projects`, `auth register-projects` and
  `project create` return `active_project_set` (the alias, or null when the
  command did not set it). `project remove`, `init --project` and `auth logout
  --remove-projects` return `active_project_cleared` (the alias, or null).
  Human mode prints one line (`project use` keeps its `Pinned:` line). Both
  keys are additive. `--dry-run` of the bulk
  REST delete reports null. `project edit --new-alias` keeps its
  `default_project_updated` key.
- **`KBAGENT_PROJECT_FROM_ENV` mode no longer saves a disk alias as the
  active project.** With no saved active project, `__env__` is the active
  project in memory. Before, any config write then saved the first disk
  alias as the active project, and from the next command on `__env__` was no
  longer the default.
- **`auth` commands take the stack in this order:** `--stack` as a registered
  alias or project ID > `--stack` as a URL > the stack of `KBAGENT_PROJECT` >
  the stack of the active project > the stack of the sole registered project
  > `CONFIG_ERROR` that names `--stack`, `KBAGENT_PROJECT` and `project use`.
  Before, `auth status`, `login`, `login-password`, `logout` and
  `register-projects` ignored `KBAGENT_PROJECT` and had no sole-project
  step. With `--stack` given, `KBAGENT_PROJECT` is not read. `kbagent serve`
  `GET /auth/status`, `GET /auth/projects` and `POST /auth/register-projects`
  without a stack follow the same order.
- **A `KBAGENT_PROJECT` that names no registered project** is `CONFIG_ERROR`
  (exit 5, HTTP 400 over `serve`) in `auth status` and `auth logout`. In
  `auth login`, `login-password` and `register-projects` the alias may not
  exist yet, so it is skipped and the result's `warnings` names it.
  `GET /auth/projects` (the picker's data source) skips it too; its result
  has no `warnings` key. Pass `--stack` to choose the stack explicitly.
  A project ID in `KBAGENT_PROJECT` that is registered under several aliases
  follows the same rule: `CONFIG_ERROR` listing the aliases in `auth status`
  and `auth logout`, a `warnings` entry in the other three. After a skipped
  value, the stack comes from the active project, then the sole project.

## `KBAGENT_PROJECT` environment variable

Lets callers override the default project for one shell/session without editing
`config.json`. A few non-obvious rules:

- **Empty string counts as unset.** `KBAGENT_PROJECT=""` (or a value consisting
  only of whitespace) is treated exactly like the variable not being set at
  all. This follows the standard Unix shell convention and prevents a stray
  `export KBAGENT_PROJECT=` from silently breaking every subsequent command.
- **Points to an unregistered alias -> hard fail.** If the env var names an
  alias that is NOT in your configured projects, write-ops (the ones that
  consult the pin) fail with `CONFIG_ERROR` and exit code 5. Repair either by
  running `kbagent project use <valid-alias>` and unsetting the env var, or by
  `unset KBAGENT_PROJECT`. The CLI will not fall back silently to the persisted
  pin -- that would mask a misconfiguration.
- **Precedence for resolving the target project** (highest wins):
  1. `--project <alias>` CLI flag (explicit per-command)
  2. `KBAGENT_PROJECT` env var
  3. Persisted pin (`default_project` in `config.json`, set via
     `kbagent project use <alias>`)
  4. Sole-project fallback (if exactly one project is configured)
  5. Hard fail with `CONFIG_ERROR` (no ambiguous defaulting)
- `kbagent project current` reports which of (2) or (3) is active and flags
  when the env var points to an unregistered alias, so you can diagnose
  precedence issues without reading the source.
  Since 0.100.0 it also reports `resolved_alias` and `resolved_source`
  (`env`, `active_project`, `sole`, or `none`): the project a command without
  `--project` would use, after all five steps.

## `config update` path semantics (paths start at the configuration ROOT)

`kbagent config update` paths are relative to the configuration ROOT, not to
`parameters`: write `--set 'parameters.db.host=...'`, never `--set 'db.host=...'`.
(The removed MCP `update_config` tool used parameters-relative paths, so an old
runbook that says `path: "db.host"` needs the `parameters.` prefix here, and one
that says `path: "parameters.tables"` would double-nest if copied verbatim.)

- `--merge` deep-merges and preserves sibling keys; `--set` implies merge.
- `--dry-run` shows the diff without applying.
- Input is inline JSON (`--configuration`), or a file or stdin (`-`) with `--configuration-file`. *(since 1.0.0)* `--configuration @file` and `--configuration -` are refused.
- There is no `str_replace` / `list_append` operation on `config update`. For
  SQL transformation bodies use `transformation edit` (9 ops incl.
  `str_replace`), which is the native replacement for the old
  `update_sql_transformation` tool.

**Examples:**
```bash
# Set a single nested value (--set implies merge)
kbagent --json config update --project P --component-id C --config-id ID \
  --set "parameters.db.host=new-host.example.com"

# Deep-merge a partial JSON (preserves all siblings)
kbagent --json config update --project P --component-id C --config-id ID \
  --configuration '{"parameters": {"tables": {"new": "data"}}}' --merge

# Preview changes before applying
kbagent --json config update --project P --component-id C --config-id ID \
  --set "parameters.config.debug=false" --dry-run

# Update from a file
kbagent --json config update --project P --component-id C --config-id ID \
  --configuration-file updated-config.json --merge
```

## Batch size limits for `str_replace` refactors

Keep a batch of `str_replace` operations to **50 maximum**. Larger batches
(150+) can trip a Storage Events API size limit: the replacements are applied
and a new config version is created, but logging the change event fails with
`400 Bad Request: Request too large` -- a confusing state where the changes
were saved but the call reports failure. (First observed against the old
`update_sql_transformation` MCP tool; the limit is server-side, so
`kbagent transformation edit` is subject to the same ceiling.)

Workaround for large refactors (e.g. removing `AS` from 200 table aliases):
1. Split operations into batches of 50.
2. Run one `kbagent transformation edit` per batch.
3. `kbagent transformation show` between batches -- positional ids renumber
   after structural ops -- and verify each batch before sending the next.

## SQL transformation file layout

When creating or editing SQL transformations via sync, SQL code must go in
`transform.sql`, NOT in `_config.yml`. The `_config.yml` for transformations
should have `parameters: {}` (empty).

**Wrong** -- putting SQL in `_config.yml` parameters:
```yaml
# DO NOT DO THIS -- SQL will be split per line and each line executed separately
parameters:
  blocks:
    - name: Block 1
      codes:
        - name: Code 1
          script:
            - CREATE TABLE foo AS
            - "    SELECT col1"
            - "    FROM bar;"
```

**Correct** -- SQL in `transform.sql`, config has empty parameters:
```yaml
# _config.yml
parameters: {}
```
```sql
-- transform.sql
/* ===== BLOCK: Block 1 ===== */

/* ===== CODE: Code 1 ===== */
CREATE TABLE foo AS
    SELECT col1
    FROM bar;
```

See `scaffold-workflow.md` for the complete file structure reference.

## `config update` auto-normalizes `script[]` (since v0.28.0, expanded v0.31.0)

The Storage API silently accepts shapes for `parameters.blocks[].codes[].script`
that crash at job runtime. Two distinct traps, each with the same observable
signature (200 OK on PUT, version increments, UI looks fine, crash only at
scheduler-time with no attribution back to the offending write).

**Trap 1 -- string vs array (since v0.28.0; #245)**. The runtime
validator rejects:

```
Invalid type for path "root.parameters.blocks.0.codes.X.script".
Expected "array", but got "string"
```

Reported in #245 after a programmatic refactor of 3 production Snowflake
transformations.

**Trap 2 -- list element packs multiple statements (since v0.31.0; #274)**.
The runtime requires exactly one statement per `script[i]` element. A
list like `["CREATE TABLE x AS ...; alter session unset week_start;"]`
(1 element, 2 statements) passes the array-shape validator but crashes
ODBC with:

```
odbc_prepare(): SQL error: Actual statement count 2 did not match the
desired statement count 1, SQL state 0A000 in SQLPrepare
```

Reported in #274 after a Slovak->Czech config migration where text-only
replacements left existing list elements untouched but already-packed
elements survived the round-trip. Live-reproduced against project 901
(`padak`) config `01km0sd189fdrcnjwk89cd1fkc` -- job 1307622107 crashed
with the exact ODBC message above.

`kbagent config update` (and any wrapper that takes a full configuration --
`--configuration`, `--configuration-file`, `--set parameters.blocks.0.codes.0.script=...`,
and dry-run preview) now closes the gap on the write side **before** the
Storage API touch:

- **SQL transformations** (Snowflake / Synapse / Oracle / Redshift /
  BigQuery / DuckDB, plus fragment fallback for `*-exasol-transformation`,
  `*-teradata-transformation`, etc.): the string is split on statement
  boundaries via the existing `split_statements()` state machine that
  already powers `kbagent sync push`. The splitter respects `'...'` /
  `"..."` / `$$...$$` / `--` / `#` / `//` / `/* ... */`, so semicolons
  inside string literals and block comments do NOT cause splits. Since
  v0.31.0, every **list element** is also passed through the same
  splitter -- multi-statement entries are replaced inline so the
  list-of-1-with-2-statements ODBC trap (#274) cannot survive the write.
- **Python / R / `kds-team.app-custom-python`** and any other component
  sharing the `parameters.blocks[].codes[].script` shape: the string is
  wrapped as a single-element array `[script]`. Statement-level split
  does not apply -- the runtime treats the script as one code chunk.
  Non-SQL list elements are never re-split (Python `;` is a valid
  intra-statement separator: `print('a'); print('b')`).
- **Already-correct list values pass through unchanged** (one statement
  per element).

Observability: every normalization is surfaced.
- JSON mode: the result envelope gains a `normalizations` array.
  Two record shapes:
  - **String -> array** (#245): `{"path": "parameters.blocks[0].codes[0].script",
    "action": "sql_split" | "wrap_array", "before_type": "str",
    "after_type": "list", "after_length": 3}` -- path points at the
    whole `script` field.
  - **List element re-split** (#274; since v0.31.0):
    `{"path": "parameters.blocks[0].codes[0].script[2]", "action":
    "sql_resplit", "before_type": "str", "after_type": "list",
    "before_length": 1, "after_length": 2}` -- path points at the
    **original** element index on input (not the post-split position;
    that's the only useful number for mapping the warning back to your
    source payload). Empty array when nothing was normalized.
- Human mode: a yellow `Auto-normalized N script field(s) to array
  (string -> list). See --json for details.` warning followed by a
  per-element trace. The warning line is action-agnostic so it fires
  for `sql_split`, `wrap_array`, AND `sql_resplit`.
- `--dry-run`: the `new_configuration` field already reflects the
  post-normalize shape, so the preview matches what would actually land.

**The trap still exists when bypassing kbagent.** Direct
`PUT /v2/storage/components/{component}/configs/{config}` calls (curl, custom
Python, any other client) do NOT inherit this normalization. If an LLM agent is
composing the configuration JSON itself, prefer `kbagent config update
--configuration ...` (or `kbagent transformation edit`) over raw REST for SQL
transformations -- that way the normalization fires regardless of what the
other client would have done.

Bonus fix in 0.28.0: `kbagent sync push` previously did NOT split semicolons
in BigQuery / DuckDB transformations because those component IDs were
missing from `SQL_TRANSFORMATION_COMPONENTS`. Push collapsed multiple
statements into one `script` element, mirroring closed issue #119 on a
different backend. The 0.28.0 registry now covers BQ / DuckDB explicitly,
plus fragment-based fallback for future / self-hosted SQL backends.

## Snowflake: MULTI_STATEMENT_COUNT

Keboola sends each code block to Snowflake as a single query batch via the ODBC
driver. Snowflake's default `MULTI_STATEMENT_COUNT = 1` means **only one SQL
statement per batch**. If a code block contains multiple statements (e.g.
`SET` + `CREATE TABLE` + `CREATE TABLE`), the job fails with:

```
Actual statement count N did not match the desired statement count 1
```

**Fix:** Add this as the **first code block** in your transformation:

```sql
ALTER SESSION SET MULTI_STATEMENT_COUNT = 0;
```

This allows unlimited statements per code block. The setting persists for the
entire transformation session. Many existing transformations already have this
-- check before adding a duplicate.

**Note:** This is NOT a Keboola bug. It is a Snowflake ODBC driver default.
Semicolons between statements are required and are NOT the problem -- the
session parameter is.

## Snowflake: identifier quoting (case sensitivity)

Snowflake converts **unquoted identifiers to UPPERCASE**. This means:
- `sapi_226` without quotes → Snowflake looks for `SAPI_226` → **not found**
- `"sapi_226"` with quotes → Snowflake uses `sapi_226` as-is → **works**

**Rule:** Always double-quote ALL parts of Snowflake direct-access paths:

```sql
-- CORRECT: all three parts quoted
SELECT * FROM "sapi_1507"."in.c-keboola-ex-db-mysql"."orders"

-- WRONG: database name unquoted → becomes SAPI_1507
SELECT * FROM sapi_1507."in.c-keboola-ex-db-mysql"."orders"
```

This applies to linked bucket paths (`sapi_NNNN`), native bucket paths, and
any identifier containing dots, hyphens, or lowercase letters.

## SQL editing: do NOT use global text replace on identifiers

This applies to ANY operation that rewrites a table or column name in SQL:

- **Renaming** -- changing a table name (`"orders"` → `"objednavky"`)
- **Migration** -- removing input mapping, replacing aliases with direct
  Snowflake paths (`"orders"` → `"sapi_1507"."in.c-db"."orders"`)
- **Refactoring** -- consolidating duplicate workspace tables, changing
  prefixes (`"tmp.X"` → `"stg.X"`)

In all of these, **never use global find & replace**. A table name like
`"orders"` almost always also appears as a **column name** somewhere
(FK reference in `JOIN ON`, aggregation alias in `SELECT`, `WHERE` clause).

Global replace corrupts every scenario:

```sql
-- BEFORE: rename table "orders" → "objednavky"
SELECT SUM(a."orders") AS "orders" FROM "orders" a

-- AFTER global replace (WRONG!):
SELECT SUM(a."objednavky") AS "objednavky" FROM "objednavky" a
-- The column reference and the SELECT alias were renamed too --
-- only the FROM table should have changed.
```

```sql
-- BEFORE: migrate "orders" alias to Snowflake path
SUM(a."orders") AS "orders"

-- AFTER global replace (WRONG!): column becomes a table path
SUM(a."tmp.orders") AS "tmp.orders"  -- no such column
```

```sql
-- BEFORE: "country_locality" is a FK column in JOIN ON
ON pcl."country_locality" = cl."id"

-- AFTER global replace (WRONG!): FK column becomes full path
ON pcl."sapi_1507"."in.c-keboola-ex-db-mysql"."country_locality" = cl."id"
```

**Safe approach (for any rename, migration, or refactor):**

1. Replace ONLY in **table-reference positions**:
   - After `FROM` keyword
   - After `JOIN` keyword
   - In `CREATE ... TABLE "name"` declarations
   - In `INSERT INTO "name"` / `UPDATE "name"` / `DELETE FROM "name"`
2. Do NOT replace in:
   - Column references: `a."orders"`, `SUM("orders")`, `"orders" AS "orders"`
   - `JOIN ON` conditions: `ON a."col_name" = b."id"`
   - `WHERE` conditions, string literals (`'... orders ...'`)
3. **Context detection heuristic:**
   - Preceded by a dot (`alias."name"`) → column, skip
   - Preceded by `FROM` / `JOIN` keyword → table, replace
   - Inside `SELECT` list (between commas, no FROM yet) → column, skip
4. After editing, verify with regex:
   - **Rename**: search for the new name in column positions
     (`alias\."newname"`, `SUM\("newname"\)`) -- must be zero hits
   - **Migration**: `alias\."sapi_\d+"`, `ON.*=\s*"sapi_\d+"`,
     `"tmp\.\w+"` used as column
   - Verify all old occurrences in table positions are gone
5. Workspace tables created by earlier code blocks (e.g. `"tmp.orders"`)
   must NOT be replaced -- they are runtime artifacts, not aliases.

For input mapping migration specifically, see
[sql-migration-workflow](sql-migration-workflow.md) for the full
step-by-step procedure including building the destination→source map.

## Workspace table name conflicts

When multiple code blocks in a transformation create a workspace table with
the **same name** but different schemas, downstream code blocks may fail
because they expect columns from the original version.

**Example:** Code 0 (Setup) creates `"tmp.carts"` with all MySQL columns.
Code 23 later creates `"tmp.carts"` with only 3 columns. Code 25 then fails
because it needs column `"user"` which Code 23's version doesn't have.

**Rule:** When a conflict exists, rename the **secondary** table by adding a
numeric postfix (`"tmp.carts2"`). Keep the original name for the "source"
table (typically the Setup/materialization code that creates the full copy).
Update all references in the code that creates and uses the renamed table.

## Auto-update

kbagent automatically checks for updates on every invocation. When a newer stable
GitHub Release is available, it prefers the release wheel, performs a full
exact-version reinstall, and re-executes the same command seamlessly. This is
transparent -- no user action is normally required.

- Opt-out: `KBAGENT_AUTO_UPDATE=false`. The opt-out skips the whole startup check and does not read or write the version cache. After you remove it, the next run checks again, unless a check ran in the last hour (for example `kbagent version`, which also writes the cache); then that result is used.
- Version cache: checks the release endpoints at most once per hour
- Skipped for: dev/editable installs, `update`/`version` commands
- Never crashes the CLI -- update failures leave the current invocation running
  and print a recovery command

### Windows updates are deferred, not immediate

`uv tool install` recreates a tool environment by **removing** it and then
building a fresh venv at the same path. It is not atomic and has no rollback.
On POSIX that is harmless; on Windows uv's `kbagent.exe` trampoline holds the
venv's interpreter locked, so the removal deletes what it can, hits a locked
file, and aborts -- leaving a **gutted** venv (`No module named
'rich._windows'`, `cannot import name 'rich_utils' from 'typer'`). Upstream:
astral-sh/uv#11930.

So on Windows kbagent never installs into its own live environment:

- Both `kbagent update` and the startup hook hand the reinstall to a detached
  helper, which waits until **every** kbagent process has exited and installs
  then. The current invocation continues on the old version.
- Consequence: the new version is active on the **next** launch, not this one.
  `kbagent --json update` marks this with `kbagent.deferred: true`; the summary
  line reads `(scheduled)`, which is **not** a failure.
- If a kbagent process (typically `kbagent serve` or `kbagent repl`) never
  exits, the helper installs nothing and reports `skipped` -- also not a
  failure; the environment is untouched and the next launch retries.
- The outcome is printed by the next launch, including a copy-paste recovery
  command when the install failed.
- `KBAGENT_DEFER_UPDATE=1` / `=0` forces the deferred path on or off,
  overriding the platform default.

A slow install is never killed on any platform (also since v0.78.0): the
timeout bounds only how long kbagent waits, because terminating uv mid-write
produces the same half-deleted environment a file lock does. When that happens
the banner says the install is *still running* and deliberately offers no
recovery command -- starting a second installer against an environment a live
uv is rewriting is the corruption itself.

## `lineage build` and sync layouts

`lineage build` reads synced data from disk and supports both layouts produced by
`kbagent sync pull`:

- **Flat** (after `sync pull --project X`): `./.keboola/manifest.json` directly in CWD.
- **Nested** (after `sync pull --all-projects`): `./<alias>/.keboola/manifest.json`
  for each project side by side.

Pass the matching directory to `--directory` / `-d`:

- Flat: `kbagent lineage build -d . -o lineage.json`
- Nested: `kbagent lineage build -d /path/to/parent -o lineage.json`

If the scan finds zero projects, the build still writes the cache file but
emits a warning (both in the human-readable output and as a `warnings` array
in `--json` mode) with a hint about the expected layouts. In JSON mode, inspect
`result["data"]["warnings"]` to detect this situation programmatically.

## Sync and dev branches

When an active branch is set (`branch use --branch ID`), sync commands automatically
scope to that branch:

- `sync pull` writes configs into a **separate directory** named after the branch
  (e.g. `fix-etl/` instead of `main/`)
- `sync diff` and `sync push` read/write from the correct branch directory
- The manifest tracks all branches in `manifest.branches[]`
- Switching back to main (`branch reset`) makes sync target `main/` again

This means you can have production and dev branch configs side by side on disk
without them overwriting each other.

## Common mistakes

- **Forgetting `--json`**: without it, output is human-formatted Rich text, not parseable
- **Assuming `data.projects`**: `project list` returns data as a flat list
- **Passing manage token as argument**: use the interactive prompt (default since v0.29.0), or `--allow-env-manage-token` + `KBC_MANAGE_API_TOKEN` env var for CI
- **Polling after branch create**: kbagent already waits for async completion
- **Not saving workspace password**: only returned once on creation
- **Putting SQL in _config.yml**: SQL transformations must use `transform.sql` with block markers (see above)
- **Auto-running jobs after config update**: never start a job automatically after pushing config changes -- let the user decide when to run

## Project description vs branch description

The "description" shown on the Keboola project dashboard is **not** the same
field as a branch's `description` attribute:

- **Dashboard project description** = `KBC.projectDescription` metadata on the
  **default (main) branch**. Set via `kbagent project description-set` (or
  generically `kbagent branch metadata-set --project P --key KBC.projectDescription --branch default`)
- **Dev branch description** = the `description` field on a dev branch record.
  Set via `kbagent branch create --project P --description "..."`; visible in the branch
  switcher and synced as `description.md` by the kbc CLI

They live at different endpoints in the Storage API
(`/v2/storage/branch/{id}/metadata` vs. `/v2/storage/dev-branches/{id}`),
so setting a branch's description will **not** update the dashboard.

## Storage descriptions: key convention + precedence + partial failures

`kbagent storage describe-bucket / describe-table / describe-column / describe-batch`
write descriptive metadata onto storage objects. Three behaviors are easy to miss:

- **Column descriptions go through the native definition endpoint** *(since
  v0.88.0)*. `describe-column` / `describe-batch` write via
  `PUT /v2/storage/branch/{branch}/tables/{id}/definition` -- the endpoint the
  web UI uses (async `tableDefinitionUpdate` storage job) -- with
  `isDescriptionSystemManaged: false`, which is what stops the next component
  run's Output Mapping from overwriting a hand-authored description. The backend
  mirrors the written value into `columnMetadata` `KBC.description` for typed AND
  untyped tables, so one write is visible to the Keboola UI, to the MCP server
  (`get_tables`), and in the Snowflake `COMMENT` / BigQuery column description.
  *Pre-0.88.0 behaviour:* kbagent stored each description as a flat
  `KBC.column.{name}.description` entry on the **table's** metadata. Nothing but
  kbagent itself ever read that key -- columns documented that way look blank in
  the UI, are invisible to the MCP server, and never reach the warehouse. That
  mirroring is one-way: a `POST .../metadata` write never reaches the native
  field. Convert leftovers with `kbagent storage describe-migrate` (bulk,
  scan-then-confirm, `--dry-run` first); `describe-column` / `describe-batch`
  also migrate remaining legacy entries on whatever table they touch. A column
  whose visible description already differs is skipped as `conflict` (newer value
  wins), an entry for a dropped column is skipped as `orphan` unless
  `--prune-orphans`. **Migrated flat entries are DELETED** -- that is deliberate:
  leaving them would let the read fallback resurrect an old description after
  someone clears the column's text. `table-detail` reads with the precedence
  native definition -> legacy flat key (since 1.2.0; 0.88.0 to the release
  before also consulted `columnMetadata` `KBC.description`), always returns `legacy_column_descriptions`, and warns in human mode when
  legacy keys remain (it never writes -- safe under a read-only token or
  `--deny-writes`). Its human-mode Columns table shows a `Description`
  column *(since v0.89.0)*. On 0.88.0 it did NOT -- there the descriptions were
  readable only through `--json` `column_details[].description`, so a
  blank-looking terminal table on that version does not mean the write failed.
  Unknown column names now fail fast BEFORE any write; the old
  flat write accepted typos silently. Bucket descriptions are unaffected:
  still `KBC.description` (provider=user) on the bucket's metadata. Table
  descriptions are native too (see the next bullet).
- **Table descriptions are native** *(since 1.2.0)*. `describe-table` (and the
  `tables:` section of `describe-batch`) write `definition.description` through
  `PUT .../tables/{id}/definition` with `isDescriptionSystemManaged: false` and
  create no `KBC.description` metadata row. The result has `status`:
  `"updated"` after a write, `"unchanged"` (with `result: null`; human output
  "Success: No change: ...") when the table already holds the text. Storage
  rejects such a no-op PUT with HTTP 400 code
  `storage.tables.definitionUpdateValidationFailed`, which it also uses for other
  validation failures, so kbagent reads the table again and reports `unchanged`
  only when the stored description equals the requested text; otherwise the
  400 is raised. `describe-batch` `applied[]` entries of the `tables:` section
  carry the same `status`. `storage table-detail` reads the table description
  from `definition.description` only -- not from `KBC.description` metadata, not
  from the top-level `description`, and with no `provider == "user"`
  preference -- so it shows what the UI shows. A description that exists only
  as a stale `KBC.description` row no longer appears; set it again with
  `describe-table`. On 0.99.x and older `describe-table` wrote the metadata row,
  which outranked later UI edits (DMD-2434).
- **Repeating a column description succeeds** *(since 1.3.0)*.
  `describe-column` and the `columns:` section of `describe-batch` report
  `status` the same way as `describe-table`: `"updated"` after a write,
  `"unchanged"` (with `result: null`; human output "Success: No change: ...")
  when Storage rejects the PUT with code
  `storage.tables.definitionUpdateValidationFailed` and a re-read shows every
  requested text. Any other 400 is raised. When the same write deleted a
  legacy `KBC.column.*.description` key, the status is `"updated"`. From
  0.88.0 up to 1.3.0, sending a column description that was already stored
  failed with that HTTP 400.
- **Column types of a typed table come from `definition`** *(since 1.2.0)*.
  `storage table-detail` `column_details[]` of a table with `isTyped: true`
  takes `type` (basetype), `native_type`, `length`, `nullable` and `default`
  from `definition.columns[]` and ignores `KBC.datatype.*`, so after a table
  swap it matches `definition` (on older versions it showed the pre-swap
  types). A non-typed table keeps `KBC.datatype.*` from `columnMetadata`. A
  typed table whose definition lacks a column reports no type for it.
- **`describe-batch` is partial-failure-tolerant.** Item-level errors are
  collected into `result.errors[]` but the batch keeps processing the remaining
  items. The CLI exits non-zero only if `error_count > 0`, so in scripts always
  inspect `errors[]` (or at least `error_count`) rather than relying solely on
  the exit code. *(since 0.98.0)* `--json` also exits 1 when `error_count > 0`;
  on 0.97.0 and older it exited 0 even then, so there never trust a zero-exit
  as "everything applied." That tolerance covers **API** failures only: a
  `--file` whose shape is wrong (a `tables:` / `buckets:` / `columns:`
  section that is a list instead of a mapping of ID to description, a column
  entry that is not a mapping, a document that is not a mapping at all) is a
  usage error *(since v0.89.0)* — the whole file is rejected before the first
  write with `INVALID_ARGUMENT` and exit 2, naming the offending key and its
  actual type. Nothing is half-applied. On 0.88.0 and earlier the same input
  raised an `AttributeError` traceback partway through, after some items had
  already been applied.
- **Bucket description precedence: metadata wins.** When both the native Storage
  API `description` field and a user-provided `KBC.description` (provider=user)
  metadata entry are present, `storage bucket-detail` surfaces the **metadata
  value**: a bucket has no native description write, so all user updates flow
  through the metadata endpoint. `KBC.description` entries whose provider is not
  `user` (e.g. `system`) are ignored during read-back and the native field is
  used as fallback. (`storage table-detail` does not follow this since 1.2.0;
  see "Table descriptions are native".)
- **`storage bucket-detail` is dialect-aware** **. Output adapts
  to the bucket's backend:
  - **Snowflake**: `snowflake_database` / `snowflake_schema` and per-table
    `snowflake_path` quoted with `"DB"."schema"."table"`.
  - **BigQuery**: `bigquery_dataset` (and `bigquery_project` when surfaced via
    API `databaseName`) and per-table `bigquery_path` quoted with backticks
    (`` `dataset`.`table` `` or `` `project`.`dataset`.`table` ``).
  Backend-agnostic keys `sql_dialect` (`"snowflake"` / `"bigquery"`) and
  per-table `sql_path` are always present -- prefer them in agent code instead
  of branching on backend yourself. The misleading `snowflake_database` /
  `snowflake_schema` / `snowflake_path` keys are **NOT** emitted on BigQuery
  results in 0.25.3+. *Pre-0.25.3 behaviour:* the function unconditionally
  emitted Snowflake-style keys with double quotes regardless of backend; on a
  BigQuery bucket this produced syntactically invalid SQL (BQ requires
  backticks) AND a fabricated `f"sapi_{project_id}"` database name (BQ has no
  such naming convention). If you see a 0.25.2-or-older bucket-detail JSON
  saved offline against a BQ project, treat the `snowflake_*` fields as
  garbage. The `f"sapi_{project_id}"` Snowflake fallback (when `backendPath`
  is missing) still fires for Snowflake buckets but no longer for BigQuery.
- **BigQuery `databaseName` is usually empty** **. On Keboola-
  managed BQ projects the Storage API returns `databaseName: ""`, so
  `bucket-detail` cannot construct a fully-qualified `project.dataset.table`
  path -- the resulting `bigquery_path` is dataset-qualified only
  (`` `dataset`.`table` ``) and `bigquery_project` is the empty string. If the
  user needs a full FQN (e.g. for a query against the GCP console or for an
  external tool), ask them for the GCP project name explicitly. On BYODB BQ
  projects `databaseName` is populated and the full FQN is emitted.

## `job terminate` quirks

Queue API's kill endpoint (`POST /jobs/{id}/kill`) has a few non-obvious behaviors the
CLI hides via its four-bucket response, but they matter when interpreting results:

- **Kill is asynchronous.** A successful `killed` entry has
  `desiredStatus=terminating` but the actual `status` does not change immediately.
  The job transitions to `cancelled` (if it was `waiting`) or `terminated`
  (if it was `processing`) within a few seconds. Poll `job detail` for
  `isFinished=true` before assuming it's done.
- **`processing` is transient in the middle of termination.** Between the
  accepted kill and the terminal state, you may briefly observe
  `status=terminating` -- still `isFinished=false`. Don't treat it as an error.
- **Re-terminating a finished job is safe.** Queue API returns HTTP 400 for
  already-terminal jobs; the CLI reports them in `already_finished` rather than
  `failed`. This also covers race conditions where a job finishes between
  `list` and `terminate`.
- **Bogus or already-`success`/`error` IDs hit an inconsistency:** Queue API
  returns HTTP 500 with body `code=404`. The CLI verifies via GET: if the job
  exists and is finished, it lands in `already_finished`; if GET returns 404,
  it lands in `not_found`.
- **`--status` filter is client-side for branches.** Queue API's `/search/jobs`
  does not accept a branch parameter, so `--branch ID` is applied by filtering
  the listed jobs on `branchId`. If you need pristine branch scoping, consider
  using the IDs returned from `job list --status processing` and passing them
  explicitly with `--job-id`.
- **`--status any` is the right default for runaway cleanup.** It fetches all
  recent jobs (no status filter) and keeps only `created`/`waiting`/`processing`
  client-side. Picking a single status misses the other killable states -- e.g.
  a runaway loop often piles up `waiting` jobs while you're typing
  `--status processing`.

## Parquet export: slices, not a single file

- `storage unload-table --file-type parquet` always produces a **sliced** output.
  With `--download`, the result is a **directory** (`./{project}/{table_id}.parquet/`),
  never a single `.parquet` file. If your code expects a single file, adapt it to
  read the directory as a Parquet dataset:
  ```python
  import pyarrow.parquet as pq

  t = pq.read_table("./ALIAS/in.c-bucket.table.parquet/")
  ```
- **Never concatenate Parquet slices.** Each slice is a self-contained Parquet
  file with its own footer. Binary concatenation (how CSV slices are merged)
  would produce an invalid file. For the same reason, `storage file-download`
  auto-detects sliced `.parquet` files and routes them to the per-slice
  downloader -- there is no flag to force single-file mode.
- The manifest sidecar is written as `_manifest.json` (**with a leading
  underscore**). This is intentional: Hive/Spark/pyarrow parquet readers skip
  files starting with `_` or `.` when scanning a directory as a dataset, so the
  manifest is preserved for traceability without breaking direct reads. Same
  convention as `_SUCCESS`, `_metadata`, `_common_metadata` in Hadoop.
- The default path `./{project_alias}/{table_id}.parquet/` mirrors Keboola
  addressing. When exporting multiple tables, each ends up in a predictable
  subdirectory and there is no risk of name collisions. Override with
  `--output DIR` if you need a custom location.

## Flow: conditional flows only; `--component-id` removed

- **RESOLVED:** the old foot-gun where `flow new` defaulted to
  `keboola.flow` but `flow detail/update/delete/schedule/...` defaulted to
  `keboola.orchestrator` is **gone**. The `flow` group now targets the single
  component `keboola.flow`, and `--component-id` has been **removed** from every
  `flow` subcommand. Passing it errors with "No such option".
- **`keboola.orchestrator` is dropped.** `flow list` does NOT
  list orchestrator configs; it reports their total as `legacy_orchestrator_count`
  (+ a warning) so you can see why a legacy flow "disappeared". There is no
  migration command (cross-component migration is out of scope).
- **IDs are STRINGS.** `phase.id`, `task.id`, `next.id`,
  `task.phase`, and `goto` are all JSON strings (`goto` is `string | null`).
  Integer ids fail Draft7 validation and are rejected with
  `INVALID_FLOW_DEFINITION`.
- **The old `dependsOn` phase-DAG template is invalid.** Phases
  use `next[].goto` (a phase id or `null` to end) with an optional `condition`;
  a phase with conditional transitions must end with a default (condition-less)
  transition. Tasks are typed (`job`/`notification`/`variable`).
- **`INVALID_FLOW_DAG` was renamed to `INVALID_FLOW_DEFINITION`.**
  Update any code/string matching on the old error code.
- **Validation:** `kbagent flow validate --definition-file flow.yaml [--project ALIAS]`.
  With `--project` it fetches the **live** JSON Schema from the stack and runs
  full structural + semantic checks; without `--project` it runs semantic-only
  and adds a note that structural validation was skipped (no schema source).
  Exit 0 valid, exit 2 on errors. Use it in a tight loop before
  `flow new`/`flow update`.
- **Schema is fetched live from the stack, NOT bundled.** The
  conditional-flow JSON Schema is served by the stack's component registry and
  read at runtime via the AI Service `configurationSchema` for `keboola.flow`
  (the same path `config new --push` uses). There is nothing vendored, pinned,
  or to re-sync. `flow schema --full` therefore **requires `--project`** (plain
  `flow schema` is still the offline YAML template). *(updated 1.0.0)* without
  `--project` it uses the active project, and the bundled snapshot when no
  project is registered or chosen.
- **Graceful semantic-only degradation.** If the live schema
  fetch fails (network error, or the AI Service returns no `configurationSchema`),
  `flow new`/`flow update`/`flow validate --project` do **not** block: structural
  validation is skipped, the semantic checks still run (Storage does not validate
  flow configs server-side), and a `structural schema validation skipped: <reason>`
  warning/note is surfaced. A genuine `INVALID_FLOW_DEFINITION` still rejects the
  write.

## `schedule find --cron-window` is an hour-field approximation

`kbagent schedule find --project P --cron-window "02:00-04:00"` is an **audit helper, not a real cron evaluator**. It parses the *hour* field of the cron expression and asks whether every hour at which the cron fires falls inside the passed window. It deliberately does **not** account for minute precision, day-of-month restrictions, or day-of-week restrictions.

- **Minutes in `--cron-window` are syntactic sugar, but still validated.** The spec `02:00-04:00` is accepted in the `HH:MM-HH:MM` format because it matches how people describe time windows; the matcher itself only uses the hour part. A cron expression `*/10 2-4 * * *` (every 10 minutes within hours 2-4) matches `--cron-window "02:30-04:30"` exactly the same as `--cron-window "02:00-04:00"`. Minute values outside `00-59` (e.g. `02:70-04:88`) are still rejected at parse time so obviously malformed inputs fail loudly.
- **Hour field `*` (fires every hour) never matches a bounded window.** This is intentional: from an audit standpoint, "fires every hour" is the opposite of "confined to a 2-hour window". If you wanted to catch those, pass `--cron-window "00:00-23:00"` (or skip the window filter entirely).
- **Wrap-around windows are not supported.** `--cron-window "22:00-02:00"` returns an error. The error message itself points you at the workaround: split into two passes (`22:00-23:00` and `00:00-02:00`) and union the results in your script.
- **`,` lists, `-` ranges, and `*/N` steps on the hour field are all expanded.** Unparseable inputs fail safe to "no match" rather than "match everything" -- cleanup audits should never accidentally widen.
- **Day-of-week / day-of-month restrictions are ignored.** A cron that only runs on Mondays is matched as if it fired every day. For most audit use-cases this is the right default: "which schedules *can* fire in this window?" is more operationally useful than "which schedules *will* fire today?".

If you need full cron semantics (e.g. "what's the next time this cron fires?") pipe the schedule list into `croniter` or a similar library from your own script -- the CLI deliberately stays out of that space.

## `schedule find` without filters -- `last_run_at` and `matches_cron_window` are `null`

`kbagent schedule find` always emits `last_run_at` and `matches_cron_window` on every row, but **populates them only when the corresponding filter is active**. Without filters both columns are `null`; with `--cron-window` only `matches_cron_window` is populated; with `--not-run-since` only `last_run_at` is populated.

Why not always populate? Because `last_run_at` costs one `list_jobs(limit=1)` Queue API call per unique parent config per project -- paying that unconditionally, to populate a column nobody asked for, is a pointless audit-wide latency hit. `matches_cron_window` is only meaningful relative to a user-supplied window.

- **LLM/agent callers:** do not treat `matches_cron_window: true` as an affirmative signal unless `filters.cron_window` in the response envelope is populated. Before 0.23.0 this defaulted to `true` everywhere, which was misleading.
- **Force `last_run_at` population without filtering:** pass `--not-run-since 0`. That fires the Queue API lookup for every row (N extra calls per project) and returns every row (no staleness filter applied because any past timestamp counts as stale at threshold 0 and `null` also counts as stale).
- **`--not-run-since` + `--branch <DEV_ID>`:** the Queue API has no branch parameter. The timestamp comparison still hits production jobs, so schedules in a dev branch that were freshly deployed will register as stale even if their parent ran on main moments ago.
- **`_fetch_latest_job_ts` silently returns `None` on Queue API errors** -- permission problems on Queue API are invisible in `errors[]`. If one project shows a suspiciously uniform "never ran" cluster, run `kbagent job list --project <alias>` to sanity-check the token.
- *(since 0.100.0)* `GET /schedules/find/query` over `kbagent serve` now reaches the find handler. Before, `GET /schedules/{project}/{schedule_id}` took the request and looked up a schedule `query` in a project `find`. On an older `serve`, run `kbagent schedule find` instead. The CLI command always worked.

## `schedule list` + `schedule find` payload size scales with project size, not schedule count

Both commands issue one `list_components_with_configs(branch_id=...)` call per project. That endpoint returns **every** component's configurations + rows + full configuration bodies -- not just `keboola.scheduler`. For a 50-component x 5-config project that is 250 configurations on the wire per project just to extract a handful of scheduler configs + parent names.

The trade-off is deliberate: one big call avoids the O(unique-parents) round-trip a smaller `list_component_configs("keboola.scheduler")` + per-parent `get_config_detail` path would cost, and the parent-name join happens in memory for free. For typical 14-project audits this finishes in seconds. If you encounter memory pressure on unusually large projects, split the audit per-project (`--project X`) instead of fanning out wide. `flow list --with-schedules` uses the lighter per-component path because it does not need the parent-name join that schedule-side audits do.

## Flow: use `keboola.data-app-control` tasks for data apps

*(since 1.4.6)*

`flow new`, `flow update`, `config new --push`, `config update`, and
`config clone` rewrite legacy `keboola.data-apps` tasks in flow bodies:
they resolve the Storage configuration's `parameters.id` on the target
branch, write it as a string in `configData.parameters.appId`, and remove
the legacy `configId`. Each rewrite emits a warning. `flow update` rewrites
only submitted tasks; phase-only updates leave existing tasks unchanged.
`config update` rewrites every legacy task in the resulting body, also with
`--set` or `--merge`.
An unresolved reference fails with `INVALID_FLOW_DEFINITION`; `flow validate` does not
check data-app references. For new tasks, use the app ID from
`kbagent data-app list` directly; it is not the Storage configuration ID.
`sync push` does not rewrite legacy data-app tasks: use the control task
with the app ID of the target deployment in the definition you push.

The control task starts the app (with `forceRestart: true` it restarts it) on
its current deployment. It does not deploy a new configuration version.
Use `kbagent data-app deploy` for that.

## Flow: `schedule` is an upsert (no `schedule-update`)

- `kbagent flow schedule` creates a `keboola.scheduler` config on first run
  and **updates the existing one in-place** on subsequent runs. Running it
  twice with different `--cron` values replaces the schedule — it does not
  create a second one. That's why there is no separate `flow schedule-update`
  command.
- To inspect or remove schedules: `kbagent flow schedule-remove` deletes all
  scheduler configs that target the flow. Pair it with `--dry-run` to see the
  affected configs (cron + timezone) without calling `delete_config`.

## Flow: `schedule` activates on the Scheduler Service

- `kbagent flow schedule` registers the `keboola.scheduler` config with the
  **Scheduler Service** (`POST /schedules`) after writing it — writing the
  Storage config alone leaves the cron trigger dormant. Older versions only
  wrote the config: a schedule they created shows `state: enabled` but never
  fires until `flow schedule` is re-run on v0.66.1+ (or the schedule is
  re-saved in the UI).
- Activation failure is **non-fatal**: the config stays written, the result
  carries `activated: false` + a warning, and the exit code stays 0. Typical
  cause is a Storage token without the schedule-management privilege — re-run
  with an admin token to activate.
- `flow schedule-remove` (v0.66.1+) deregisters each schedule from the
  Scheduler Service before deleting its config, so removal stops the trigger.

## `search` is a top-level command, not `config search`

`kbagent search QUERY` searches across **all item types** (tables, buckets, configs, flows, data apps, transformations) via the Storage API global-search endpoint. It is distinct from `kbagent config search --project P --query Q` which scans only configuration JSON bodies.
- `search --search-type config-based` delegates to `config search` internally but exposes the unified results shape. It matches **case-insensitively** (since v0.84.0) while `config search --query` stays case-sensitive unless `-i` is passed -- the same logical table is often mixed-case in a row name and upper-case in `storage.input.tables[].source`, so a case-sensitive body scan answers "is this referenced anywhere?" with a false no.
- Options (`--type`, `--project`, `--limit`) must come AFTER the QUERY argument: `kbagent search "text" --project P --type table --limit 10`.
- Textual search calls the global-search endpoint directly (since 1.4.3). Earlier versions first checked a `global-search` project feature that Connection has removed, so they answered every project with `FEATURE_NOT_ENABLED` and exit 1 and never searched. On those versions use `--search-type config-based`. A 403/404 from the endpoint is now a per-project error that names `--search-type config-based`.

## `config row-create` / `row-update` / `row-delete` lifecycle

Full CRUD for configuration rows is exposed as a separate `Rows` command panel:
- `row-create` returns the new row object including `id`. Capture this ID for subsequent `row-update` / `row-delete` calls.
- `row-update` preserves all unspecified fields — pass only the keys you want to change. `--is-disabled` and `--is-enabled` are mutually exclusive flags for toggling the row's active state.
- `row-delete` is **destructive**: `--deny-destructive` and `--deny-writes` block it. 404 from the API on a non-existent row comes back as `NOT_FOUND` exit 1 — deletion is **not** treated as idempotent success.
- `--json` mode auto-skips the interactive confirmation prompt on `row-delete`; in human mode pass `--yes` to skip.

## `project status` / `project list` expose `org_id` / `org_name`; `org_name` is Manage-API-only

`ProjectConfig` now persists `org_id` (int | None) and `org_name` (str | None);
both are surfaced verbatim in `kbagent project status` and `kbagent project
list` JSON output. The two fields are populated from **different sources**:

- **`org_id`** comes from `data.organization.id` at the **top level** of the
  Storage API `/v2/storage/tokens/verify` response (NOT under `owner`).
  Populated whenever a project is added / re-verified — including the
  opportunistic backfill that `/projects/status` performs for projects
  registered before this release. The API returns the id as a string
  (e.g. `"73"`); the parser normalises it to int.
- **`org_name`** is **Manage-API-only**. The Storage API never carries it.
  It is populated only when the project flows through `kbagent org setup`
  (which calls `/manage/organizations/{id}`) or when `kbagent project add`
  runs in a context that has a Manage API token. Projects registered via
  plain `kbagent project add` (Storage token only) keep `org_name: null`
  indefinitely.

**AI agent rule of thumb**: when reading `project status` JSON, ALWAYS
handle `org_name: null` even when `org_id` is set. Do not pattern-match on
both being present; the asymmetry is the steady state for the majority of
projects. The web UI Projects table renders `#<org_id>` (e.g. `#73`) as a
fallback when only the id is known, so any agent producing a human-readable
project list should do the same — never render the bare null.

## `config oauth-url` requires a master Storage API token

The OAuth wizard URL embeds a short-lived **child** Storage API token scoped
to the target component. Minting this child token via `POST /v2/storage/tokens`
requires a **master (admin) token** — `canManageTokens` alone is not enough
(issue #599: a non-master token carrying it makes the API 500 instead of 403).

- Pre-flight: `kbagent` calls `verify_token` first and refuses with
  `MISSING_MASTER_TOKEN` (exit 3) before any HTTP write happens. Without this
  guard the Storage API returns a vague 500 "Application error" that misleads
  operators into thinking the OAuth wizard is broken.
- Fix path: re-add the project with a master token
  (`kbagent project edit --project <ALIAS> --legacy-token --token-stdin`; `--legacy-token` since vNEXT) or open
  the OAuth flow via the Keboola UI instead.
- AI agents creating the project token via `kbagent project add` /
  `kbagent project refresh` get a non-master token by default — they must
  switch to a master token before calling `config oauth-url`. Granting the
  minted token `canManageTokens` would NOT help: issue #599 established the
  Storage API rejects a non-admin token carrying that flag with a 500
  (`CreateTokenVoter` "impossible state"), so a master token is the only
  working credential here. `token create` carries the same guard since
  v0.89.0 (`token refresh` does not — that endpoint has no such defect).

## `data-app logs` is the only unconstrained log surface

- The upstream `keboola-mcp-server` `get_data_apps` MCP tool hardcodes a
  20-line cap on log output (`_fetch_logs(..., lines=20)` in
  `keboola_mcp_server/tools/data_apps.py`), which is structurally too
  small to capture a data-app spin-up trace. The `[TIMING] git_clone` +
  `uv install` + supervisord boot stanza alone is 30+ lines on a healthy
  `python-js` app; the 20-line cap silently drops everything before
  supervisord. Use `kbagent data-app logs --project X --app-id Y`
  instead — same Data Science endpoint (`/apps/{id}/logs/tail`), no
  client-side cap. Default `--lines 500`; pass `--lines 0` to opt into
  the full current container buffer with no server-side limit.
- `--lines` and `--since` are mutually exclusive on the server (both ->
  HTTP 400 `Only one of "since" or "lines" can be set`); the CLI
  rejects the combination locally with exit 2 + `USAGE_ERROR` to save
  the round-trip. `--since` requires a timezone (`Z` or `+00:00`);
  naive datetimes are rejected at the command boundary via
  `datetime.fromisoformat` before the request.
- Apps that have never started (or were created with `--no-deploy`)
  surface the server's `App "X" is not running` 400 verbatim — recovery
  is `kbagent data-app start` or `data-app deploy`. Auto-suspended apps
  (default `auto_suspend_after_seconds: 900`) hit the same path.
- **Secret-echo risk**: the log buffer can contain runtime secrets the
  app printed to stdout/stderr. Real-world examples: pandas/SQLAlchemy
  tracebacks with embedded connection strings, debug `print(os.environ)`
  output, OAuth state dumped to console, accidental `print(api_key)` in
  dev branches. The `--json` envelope reproduces the body verbatim with
  NO masking — false confidence is worse than honest passthrough. Be
  mindful when piping `--json` output into AI agent context, scheduled-
  agent persisted event logs, or `kbagent serve` SSE streams. The
  permission classification is `read` (no side effects) which is correct
  under `--deny-writes` / `--deny-destructive`; the secret hygiene
  consideration is orthogonal to firewall semantics.
- JSON envelope shape:
  `{project_alias, app_id, lines_requested, since_requested, lines_returned, text}`.
  The `text` key carries the raw plain-text body (trailing `\n`
  preserved as the server emits it); `lines_returned` is
  `text.splitlines()` length. To split into a pipeline:
  `kbagent --json data-app logs --project P --app-id 42 | jq -r .data.text | head -50`.
- Human-mode rendering uses `Console.print(text, markup=False, highlight=False)`
  for the log body so literal `[TIMING]`, `[INFO]`, etc. aren't
  interpreted as Rich tags and timestamps/URLs/IPs aren't auto-colored.
  The header (`Logs for data app <id> in <project>`) keeps Rich
  styling and escapes the interpolated `app_id` / `project_alias`
  values via `rich.markup.escape` per the `commands/config.py`
  precedent.

## `kbagent agent` CRUD works offline; cron firing needs `kbagent serve` running

The `kbagent agent <verb>` command tree reads/writes `<config_dir>/agents.json`
directly via `AgentService`, so `agent list / show / create / update / delete /
run / runs / cron-preview / test / prompt-improve` all work without
`kbagent serve` running. But the cron loop that fires scheduled tasks lives
**inside** the FastAPI lifespan -- tasks created via CLI sit dormant until a
serve instance picks up the file on its next minute-tick.

- **Symptom**: `kbagent agent create --cron "*/5 * * * *" --type ...` returns
  the persisted task with `next_run_at` populated, but the task never
  actually runs. `agent runs --task-id <id>` stays empty hour after hour.
- **Cause**: no `kbagent serve` process is running, so the cron loop never
  ticks. The task is correctly persisted; the scheduler just isn't alive.
- **Fix**: start `kbagent serve` (with or without `--ui`) on the machine that
  owns the config directory. The scheduler picks up the new task on the
  next tick and fires it on the cron's schedule.
- **Diagnostic**: `kbagent agent run --task-id <id>` works offline (it dispatches via
  the in-process runner without consulting cron). If that runs the action
  successfully but cron-driven runs never happen, the scheduler is offline.

This is the SAME on-disk format the REST router writes via `POST /agents`,
so CLI-created tasks are interchangeable with UI-created and REST-created
tasks -- the only difference is who fires them.

## `agent` action helpers are shared between REST + CLI

The `validate_trigger` (cycle/self-loop check) and `merge_runtime_input`
(per-action-type runtime input merge) helpers live in
`keboola_agent_cli.server.agents_store` so the REST router and the CLI
`AgentService` share the exact same boundary behaviour. If you add a
new action type, update **both** the runner dispatcher (`agent_runner.py`)
**and** `merge_runtime_input` to keep CRUD parity. Tests in
`tests/test_agent_service.py` + `tests/test_agent_cli.py` catch drift.

## `feature` command group: super-admin token, no per-project endpoint, opaque schema

The `feature` group manages Keboola feature flags via the **Manage API**. Five
things trip up callers:

1. **Super-admin manage token required.** `feature list` (the stack catalogue)
   and every project/user mutation need a super-admin Manage API token -- the
   same kind `org setup` uses, NOT the per-project Storage token. It follows the
   default-deny policy: interactive hidden prompt by default; pass top-level
   `--allow-env-manage-token` + `KBC_MANAGE_API_TOKEN` for CI. Do NOT pass the
   token as a CLI flag. A non-super-admin token returns 403 (exit 3).

2. **`--project` is just a handle to the stack URL.** For `feature list` and the
   `user-*` commands the alias only resolves the stack URL -- the catalogue and
   user features are stack-wide, not project-scoped. For `project-*` commands it
   additionally resolves the numeric `project_id` from config. The alias must be
   registered (`kbagent project list`); `project-*` also requires it to carry a
   `project_id`.

3. **No dedicated "project features list" endpoint.** `feature project-show`
   reads the `features` array off `GET /manage/projects/{id}`; `feature
   user-show` reads it off `GET /manage/users/{email}`. There is no
   `/projects/{id}/features` GET. Only the add (`POST .../features`, body
   `{"feature": NAME}`) and remove (`DELETE .../features/{name}`) verbs are
   per-resource.

4. **Request body is `{"feature": NAME}`, not `{"name": NAME}`.** The add
   endpoints take the feature code under the key `feature`. (Some third-party
   notes claim `name` -- that is wrong for this API.)

5. **Feature schema is opaque + shape-variable.** The Manage API publishes no
   feature schema, and a `features` array may come back as a list of objects OR
   a list of bare strings depending on stack/endpoint. kbagent normalises both
   to `{name, title, description, type, ...}` (bare strings become
   `{"name": s}`) and passes unknown keys through unmodified. Treat `name` as
   the only stable field; do not depend on `title`/`type` being populated.

To inspect a project's *enabled* features without a super-admin token, use
`kbagent project info --project P` (read-only) instead -- it returns the enabled
feature list among other project metadata.

## Developer Portal: writes require a human, no exceptions (since v0.49.0)

`kbagent dev-portal {create,patch,upload-icon,publish,deprecate}` always print
the request preview and then require the user to type a random hex code on a
real terminal. There is no `--yes` flag. There is no env-var override. The
command exits 6 (`EXIT_PERMISSION_DENIED`) on a non-TTY shell.

For agentic use: stop at the preview. Use `--dry-run` to get a clean
exit-0 preview you can show the user. Then ask the user to run the same
command without `--dry-run` themselves.

Reads (`dev-portal list`, `dev-portal get`) are unrestricted — peer-research
patterns ("show me how MySQL and Postgres extractors configure themselves")
are agent-friendly via `list --vendor` + `get --app`.

## Headless / token-only invocation: the `__env__` project

A daemon, container, or CI job that has only a token in its environment can run
kbagent with **no `kbagent project add` and no `config.json` on disk**. Set all
three:

```bash
export KBAGENT_PROJECT_FROM_ENV=1
export KBC_TOKEN=<storage-api-token>
export KBC_STORAGE_API_URL=https://connection.<region>.keboola.com
kbagent --json storage file-upload --project __env__ --file screenshot.png
```

kbagent synthesizes an in-memory project under the reserved alias `__env__`.
Pass it as `--project __env__` (or rely on it being the sole/default project for
commands that fall back to the default).

Gotchas:
- **Opt-in is the flag, not the token.** `KBC_TOKEN` alone does nothing here —
  it stays a `project add` fallback. Only `KBAGENT_PROJECT_FROM_ENV` (truthy:
  `1`/`true`/`yes`/`on`) triggers injection. This avoids a phantom project on a
  dev machine that exported `KBC_TOKEN` for an unrelated `project add`.
- **Token is never persisted.** `__env__` is `ephemeral`; even if a write op
  triggers a `config.json` write, the env token is stripped first. There is no
  way to leak it to disk through normal operation.
- **Fail-fast.** Flag set but `KBC_TOKEN` or `KBC_STORAGE_API_URL` missing →
  exit 5 (`config error`) with a clear message, not a silent skip.
- **Same chokepoint for `serve`.** `kbagent serve` started with the same three
  env vars exposes `__env__` too — POST endpoints take `project=__env__`. Both
  CLI and serve resolve through `ConfigStore.load()`, so one env setup covers
  both consumption styles.
- The alias is literally `__env__` (double underscore both sides) — chosen so it
  cannot collide with a real user alias. A real project already registered under
  `__env__` wins; no injection happens.
- **`__env__` has no active branch.** `branch create` creates the branch but does
  not activate it (warning `ACTIVE_BRANCH_NOT_STORED`), `branch reset` is a no-op and
  `branch use` is refused; pass `--branch <id>` on each command *(since 1.0.0)*.
- **`__env__` shows `project_id` but a blank name in `project list`.** `load()`
  is offline, so the injection recovers `project_id` from the token prefix
  (`{projectId}-{tokenId}-{secret}`) but cannot fetch the real project name.
  Run `kbagent project status --project __env__` (or `project info`) to verify
  the token against the API and see the real name.
- **`KBC_STORAGE_API_URL` is forgiving.** A bare host
  (`connection.keboola.com`), a trailing slash, or a full project deep-link
  (`.../admin/projects/123/dashboard`) all normalize to `https://<host>`. Same
  normalization applies to `project add --url` / `project edit --url`. Explicit
  `http://` / `file://` is still rejected; a bad URL fails fast with a clean
  config error (exit 5), not a traceback.

## `stream`: two hosts, secret-in-URL, no auto-sinks

Data Streams has **two hosts**. The *control plane* is `stream.<region>` (derived
from `connection.<region>`, same scheme as `ai.`/`queue.`) and is what the CLI
calls, authenticated with the ordinary per-project **Storage** token — there is
no manage token and no extra prompt. The OTLP *ingestion* endpoint lives on a
**different** host, `stream-in.<region>/otlp/<projectId>/<sourceName>/<secret>`,
and is **returned by the API** in `source.otlp.url` — kbagent never derives it.

The ingest secret is **in the URL path**. `stream detail` / `create-source` mask
it by default in every surface (the `endpoint`, all three per-signal endpoints,
and the raw `source` object echoed in `--json`). Pass `--reveal` to print the
real secret — e.g. to wire `OTEL_EXPORTER_OTLP_ENDPOINT` for a daemon:
`kbagent --json stream detail --name SRC --project P --reveal`.

Creating an OTLP source **via the raw Stream API** creates only the bare source
— no sinks, no tables. So `kbagent stream create-source --project P --type otlp` (matching
the Keboola UI) **auto-provisions the three sinks** logs/metrics/traces into
bucket `in.c-otlp-<sourceId>`, mapping each record to `id` (uuid) + `datetime`
(ingest time) + `body` (the full flattened OTLP record as JSON), so data lands
out of the box. Provisioning is **idempotent** (only missing signals are added)
and `--no-sinks` opts out for a bare source. The destination tables themselves
materialize lazily on first import (the bucket/table appear in Storage seconds
after the first record arrives, not at create time). `create-source` / `delete`
/ sink creation are **async**: the API returns a Task that kbagent polls to
completion before returning.

## `dev-portal patch`: admin-only fields need an admin-role identity, vendor PATCH lies about why

`PATCH /vendors/{vendor}/apps/{app}` on apps-api `.forbidden()`s 9 fields:
`complexity`, `categories`, `category`, `features`, `forwardToken`,
`forwardTokenDetails`, `injectEnvironment`, `processTimeout`,
`requiredMemory`. Sending any of them via a vendor identity returns
`422 Parameter complexity must be one of: easy, medium, hard` (or the
analogous enum message for the other fields). **The message is a server
bug** — the enum-validation `.error()` annotation lives on the shared
admin schema before `clientAppSchema()` overrides with `.forbidden()`,
so when `.forbidden()` fires Joi reuses the unrelated enum message
instead of saying "this field is not allowed here".

To set any of these you need an admin identity that routes the PATCH
to `PATCH /admin/apps/{app}` instead:

```
kbagent dev-portal identity add --alias admin-keboola \
    --username admin@keboola.com --role-hint admin --password-stdin
kbagent dev-portal patch --app keboola.ex-foo \
    --data-file /tmp/patch.json --identity admin-keboola
```

With `role_hint: vendor` (the default), kbagent now pre-flights the
payload and fails fast with the same guidance instead of letting the
apps-api return the misleading 422. The 9 forbidden
fields are documented in
[keboola/developer-portal:src/lib/validation.js](https://github.com/keboola/developer-portal/blob/master/src/lib/validation.js)
under `clientAppSchema()`.

## `dev-portal identity add`: MFA logins for TOTP accounts need the `challenge` field explicit

The apiary spec calls `challenge` optional with default `SOFTWARE_TOKEN_MFA`
on the second-step `POST /auth/login`, but in practice the server 404s
when it is omitted on a personal-account TOTP login. kbagent now sends
`challenge: SOFTWARE_TOKEN_MFA` explicitly. Single attempt only:
`/auth/login` consumes the session, so any retry with a different
challenge type would always 404 with `Invalid code or auth state for
the user` and mask the real first failure. The raised error includes
the server response body and a hint about TOTP code rotation, so
"stale code" can be distinguished from "wrong code" / "expired session".

## `dev-portal identity {add,edit} --password-stdin` works in both TTY and pipe mode

Pre-0.51.1 the flag did `sys.stdin.read().strip()` unconditionally,
which waits for EOF rather than Enter — pasting a password and pressing
Enter just hung until Ctrl-C. The helper now branches on
`sys.stdin.isatty()`: TTY uses `getpass.getpass()` (hidden, line-based,
Enter confirms); pipe (`echo $PASS | kbagent dev-portal identity add
--password-stdin`) still reads to EOF.

## `sync pull --force` preserves un-pushed edits and aborts on conflict (since v0.53.0)

`--force` is **conflict-aware**, not a blind overwrite. Pre-0.53.0 a force-pull
run while you had un-pushed local edits to a config whose remote was unchanged
**silently corrupted the sync baseline**: it re-stamped the manifest `pull_hash`
from the *edited* on-disk file, so `sync diff` / `sync push` then reported "in
sync" and shipped nothing while the remote still held the old config -- the edits
were stranded with no signal. Fixed: `--force` now branches on the 3-way state.

- Local edited, remote unchanged -> **preserved** (pending delta stays pushable).
- Local edited AND remote also changed (true conflict) -> **aborts** with exit 1
  and error code `SYNC_CONFLICT`; the `--json` envelope carries
  `details.conflicts: [{scope, component_id, config_id, config_name, path, row_id?}]`.
  Resolve via `sync diff` then `sync push`-or-discard, then pull again.
- Local untouched, remote changed -> takes remote (unchanged behavior).

Consequence: `--force` no longer discards non-conflicting local edits. To
intentionally drop a local edit, delete the file (or the config dir) and pull.
Applies at config and row granularity. `--all-projects` reports a per-project
conflict as that project's error without aborting the rest of the batch.

## `ai_agent` `extra_args` need an opt-in env on the kbagent process

`extra_args` on an `ai_agent` task are passed **verbatim** to the underlying AI
CLI (claude/codex/gemini), so they can carry rail-disabling flags
(permission-skip / unrestricted-execution) that turn a contained headless agent
into arbitrary host command execution. Since v0.60.2 they are **ignored by
default** and only honored when the kbagent process running the task -- `kbagent
serve` for scheduled tasks, or a local `agent test` / `agent run` /
`prompt-improve` -- has a truthy `KBAGENT_ALLOW_AI_EXTRA_ARGS` (`1` / `true` /
`yes` / `on`); otherwise they are dropped and a warning is logged. Mirrors the
`--allow-env-manage-token` opt-in. Consequence: a task carrying
`"extra_args": [...]` (or `--extra-arg ...` on the CLI) is a **no-op on the
args** unless the env is set -- if your extra flags "do nothing", check the env
on the kbagent process running the task, not the task definition. (Private
advisory GHSA-777j-6p95-qv3m.)

Related: scheduled `ai_agent` subprocesses no longer inherit the
manage (`KBC_MANAGE_API_TOKEN`) or master (`KBC_MASTER_TOKEN*`) tokens from the
serve environment -- an AI agent reaches Keboola via `kbagent http` or by
forking `kbagent`, and never needs those super-admin credentials. `KBC_TOKEN`
(storage) is retained, and `cli_command` tasks are unchanged. (Private advisory
GHSA-wm54-r2hh-cxm9.)

## `data-app git-repo` needs a deployed app

The git-repo introspection command (sandboxes-service
`GET /apps/{id}/git-repo`) returns **409 "App has no Git repository
configured"** until the app has been **deployed at least once** -- even though
`data-app create --git-repo <url>` already wrote the git block into the Storage
config. The git block is synced from the Storage config into the Data Science
app record at *deploy* time; a `--no-deploy` app has no git repo from the
service's point of view. Fix: run `kbagent data-app deploy` (the sync happens
before the container build, so it works even if the build later fails), then
re-run the git-repo command.

> **Removed in v0.66.1:** `data-app git-branches` and `data-app git-entrypoints`
> were dropped -- the sandboxes-service backend removed the underlying
> `/git-repo/branches` and `/git-repo/entrypoints` endpoints (they cannot work
> for managed git repos and will be reworked via git-service). Use `git-repo`
> for clone-URL introspection.

Other behaviors of this family:

- `git-credentials` / `git-credentials-create` only apply to a **managed** git
  repo (`app.managedGitRepoId` set). Apps created via
  `data-app create --git-repo <url>` are **external**, so
  `git-credentials-create` returns **409 "no managed Git repository"** for them.
  These two endpoints also need an **admin** storage token
  (`CanManageAppRepoCredentials`), unlike `git-repo` which needs only the
  ordinary project storage token.
- For `--type http_token`, the create response carries a **one-time secret**
  that is printed once and can never be retrieved again; the
  `git-credentials` list never returns it. `--type
  ssh_key` requires a `--public-key` / `--public-key-file` and returns no secret.

## `data-app` managed-repo deploy: the platform injects clone creds; deploy backfills the git block (since v0.65.0; guidance corrected v0.65.1 -- no credential wiring needed)

*(since 0.99.0)* `data-app deploy` no longer omits configVersion for a pure
managed repo (CLI-15). It backfills `parameters.dataApp.git` and pins the
resulting version. Read the bullets below with that in mind; the last bullet
has the details.

`--use-managed-git-repo` provisions an **empty** Keboola-hosted git repo
(POST `useManagedGitRepo:true`) linked to the app via `app.managedGitRepoId`. It
writes **no** `parameters.dataApp.git` block at create and **forces `--no-deploy`**
(an empty repo has nothing to run). It is mutually exclusive with `--git-repo` and
every `--git-*`/PAT flag.

The end-to-end flow that is **verified to deploy and serve** (tic-tac-toe on
`data-science.us-east4.gcp`):

1. `data-app create --use-managed-git-repo` -> app + empty repo.
2. `data-app git-credentials-create --type http_token --permissions readWrite`
   -> one-time secret (needs an admin storage token). This token authenticates
   **your** `git push` in step 3 -- nothing else.
3. `git push https://<repo-name>@<managed-host>/.../<repo-name>.git <local>:main`
   (username = the managed repository name; Git asks for the password: the HTTP
   token. Keep the token out of the URL. If Git does not ask for the password, it
   uses an old saved one: run the push again and type the new password).
4. `data-app git-repo` introspects the repo immediately -- **unlike external
   repos, no prior deploy is needed** (managed resolves via `managedGitRepoId`,
   returns `is_managed_git_repo: true` + URLs).
5. `data-app deploy` -> clones + builds + runs. **No credential wiring needed:**
   the platform injects the `git clone` credentials at deploy time (per the
   sandboxes-service `tests/e2e/scripts/testManagedGitRepo.sh` contract), so a
   pure managed repo deploys straight from `app.managedGitRepoId`.

The actual bug fixed in 0.65.0 was **kbagent always-pinning `configVersion`**:

- **configVersion at deploy depends on the source location.** In 0.65.0 through
  the release before 0.99.0, `data-app deploy` **omitted** configVersion for a
  *pure* managed repo (no git block) and pinned the **latest** Storage
  configVersion only when a git block was present (external repos). Pinning a
  managed app's no-git-block Storage config made the runtime demand
  `dataApp.git.repository` and the deploy reverted to `stopped` -- that was the
  misdiagnosed "could not read Username" symptom, NOT a missing credential.
  Omitting configVersion fixed that crash. Since 0.99.0, deploy backfills the git
  block instead (last bullet). There is **no** cross-stack "platform doesn't inject
  credentials" gap (issue #454 closed as not-a-bug).
- **Diagnose a stopped-reverting deploy with `data-app runs`**, not `data-app
  logs`. `runs` returns each attempt's `failure_reason` + `startup_logs` --
  including setup-phase failures -- and works on never-started apps (where `logs`
  returns HTTP 400 "App is not running").
- **Historical note:** 0.65.0 briefly shipped a `data-app git-bind-credential`
  command on the misdiagnosis that a credential had to be wired into the config.
  It was removed in 0.65.1 -- it is unnecessary because no platform-injection gap
  exists.
- **Correction (since 0.99.0, CLI-15): omitting configVersion alone does NOT
  provision a workspace.** The 0.65.0 fix above solves the "could not read Username" crash,
  but a *pure* managed repo (no git block yet) still deployed with no
  `WORKSPACE_ID`/`KBC_WORKSPACE_MANIFEST_PATH`, even with
  `runtime.workspace.enabled: true` and `state: running` -- the same
  no-platform-diagnostic failure mode as the `--workspace` gotcha above. Root
  cause: workspace grant provisioning is gated on `parameters.dataApp.git` being
  present in Storage config, independent of `managedGitRepoId`/
  `hasManagedGitRepo`/`configVersion`. Fixed since 0.99.0: `data-app deploy` now
  resolves the managed repo's URL and backfills that git block (repository URL,
  branch from `--git-branch`) *before* pinning a version, for any pure managed
  repo -- no manual `config update --merge` step needed. No API returns the
  managed repo's default branch. So without `--git-branch`, deploy writes
  `main` only for an app with no runs (`data-app runs` empty). An app with
  runs deployed before from the repo's own default branch, which may not be
  `main`: deploy fails with `VALIDATION_ERROR` before any write and asks for
  `--git-branch` with the branch the code is on.
  `--git-branch` has no effect on a deploy that does not backfill. The deploy
  result reports it with `git_backfilled: true`, `git_branch` and a `warnings[]`
  entry. Push your code to that branch of the managed repo. `data-app detail`'s `Git: {}` (empty) on a `running` app is the tell
  for this on an older kbagent version; the workaround there is to merge the
  block manually, then redeploy.

## Core platform gotchas (version-independent)

These are Keboola-platform behaviors, not kbagent features, so they carry no
`since` tag -- they hold on every kbagent version. The `keboola-expert` agent
prompt keeps only a one-line trigger for each and links here for the full prose.

### `flow update --definition-file` is a full replace of phases + tasks

`kbagent flow update` preserves the body on metadata-only updates (rename,
description). BUT the definition (`--definition` / `--definition-file`) is a **full-replace** of `phases` + `tasks` -- if your
YAML omits a phase, task, transition, or per-task `retry` that existed before, it
is silently dropped. For structural edits, always fetch via
`kbagent --json flow detail` first, merge your diff locally, run
`kbagent flow validate --definition-file merged.yaml --project ALIAS`, then push via `--definition-file`.

### Primary keys on new output tables crash the first run

Keboola creates columns as nullable by default on first insert. A PK on a
nullable column crashes the first run. Pattern: strip PKs before first run,
run, restore PKs. Surface this to the user BEFORE they hit the crash.

### `source` vs `destination` in output mappings

`source` = the SQL alias your query creates (e.g. `SELECT ... FROM ... AS
my_out`, source is `my_out`). `destination` = the full storage bucket path
(`in.c-bucket.table`). Swapping them breaks the config SILENTLY -- no error at
save time, just garbage at runtime.

### Linked buckets exist only in the source project

`in.c-X` exists only in the SOURCE project; the destination project must
reference `out.c-X` of the local schema. If you see an input mapping
referencing `in.c-X` in a project that did not create the bucket, it is likely
a linked bucket and the reference needs rewriting to the local alias.

### Google Sheets Writer OAuth is not exportable

NOT exportable via API. On a cross-project migration, the user MUST manually
re-authenticate in the destination project UI. Flag this BEFORE starting the
migration, not after.

### `kbagent storage rename-table` does not exist

The Keboola Storage API does NOT support table renames. The only path is to
create a new table with the desired name and update all downstream configs
that reference the old name. Do NOT propose a rename in a plan -- it sets up
the user for an impossible step. Likewise `kbagent flow migrate` does not exist:
cross-project flow migration is a manual dance (`sync pull` source, edit,
`sync push` destination, or component-by-component via `config detail` +
`config new`).

### `column_metadata: {}` in a synced file is not authoritative

A `sync pull` without the right flags leaves column metadata empty in the local
JSON. That does NOT mean Keboola has no metadata -- always re-fetch via
`kbagent storage table-detail` when deciding about types.

The general rule: **never trust a synced file for write-path metadata.** The
sync tree is a snapshot of the last pull, and parts of it (column metadata,
descriptions, types, storage metadata) may be empty or stale. Before a write
that is based on such a value, read it from Keboola right before the write
(`storage table-detail`, `config detail`, `branch metadata-get`), never from the
synced file.

### `Client` library: `query()` needs a provisioned workspace; `branch_id=None` costs a branch-list call

The in-process library facade (`from keboola_agent_cli import Client`, 0.61.0+)
is a thin wrapper, not a workspace manager. Three non-obvious behaviors:

- **`query(workspace_id, sql)` does NOT create a workspace.** The `workspace_id`
  must already exist (make one via `kbagent workspace create` or the Storage
  API first). An unknown id surfaces the Query Service error verbatim.
- **`Client(url, token)` with no `branch_id` resolves the default branch lazily
  on the first `query()`** -- one extra `list_dev_branches` API call, cached
  after. Pass `branch_id=` to skip it (and to target a dev branch). Storage
  Files default to the production scope when `branch_id` is unset.
- **`query()` values are warehouse-serialized strings, NOT native types. (updated
  v0.61.1 -- closes #416)** The Query Service `/results` endpoint returns every
  Snowflake scalar as a JSON string -- `1` -> `"1"`, `1.5` -> `"1.5"`, `true` ->
  `"true"` -- with SQL `NULL` as `None`. The facade is transparent and does not
  coerce, so callers must cast (`int(row["x"])` etc.) for typed values. (Verified
  live against a Snowflake workspace; BigQuery behavior not yet verified.)

### `storage download-table` row filters send `whereValues[]` (array notation)

`--where-column` + `--where-value` + `--where-operator eq|neq` and
`--changed-since` / `--changed-until` filter the export server-side. If you call
the raw Storage API instead of the CLI, the values parameter is `whereValues[]`
(WITH the bracket suffix), not `whereValues`; `whereColumn`/`whereOperator` and
`changedSince`/`changedUntil` are plain. Repeat `--where-value` for an OR set.
This is the credential-only, no-workspace way to pull a filtered/incremental
slice -- `workspace query` with a `WHERE` clause needs a live workspace.

### `storage add-column --not-null` needs an empty table or `--default`

`storage add-column --column name:TYPE(length) [--not-null] [--default VALUE]`:
`--not-null` on a table that ALREADY HAS ROWS is rejected by the backend (not a
local validation error) unless you also pass `--default` -- the existing rows
need a value for the new non-null column. Add `--default` when the table is
non-empty. The rejection comes from the storage job, so before 1.0.0 kbagent
did not see it (next entry).

### `storage add-column` waits for the storage job

(since 1.0.0) `POST /v2/storage[/branch/{id}]/tables/{id}/columns` answers `HTTP 202` with a
queued `tableColumnAdd` storage job -- it is not synchronous. Before 1.0.0,
kbagent returned on that receipt: `add-column` reported success while the
column did not exist yet, so an immediate `storage table-detail` (most visibly
with `--branch` on a dev branch) did not list it, and a job that FAILED (for
example `--not-null` on a table with rows) was reported as success and the
column was never added. Since 1.0.0 the command waits for the Storage job, so
a following `table-detail` lists the column; a failed job is
`STORAGE_JOB_FAILED` (exit 1) with the backend's message; a job that runs past
the wait is `STORAGE_JOB_TIMEOUT` (exit 4, `retryable: false`,
`details.job_id`) -- the job keeps running server-side, so follow it with the
`storage job-detail --job-id ID --wait` command the message names instead of
adding the column again (a repeat queues a second add). On an
older kbagent, poll `table-detail` until the column appears, and treat a column
that never appears as a failed add.

### `job run --idempotency-key` is client-side dedup, scoped to one machine

The Keboola Queue API `POST /jobs` accepts **no** client-supplied idempotency /
dedup token -- verified against the live OpenAPI spec (v1.3.8) and the server
source (an internal `deduplicationId` exists but is daemon-only, never read from
the public create-job request). So `kbagent job run --project P --idempotency-key KEY`
de-duplicates **client-side**: a `<config-dir>/job_idempotency.json` map of
`key -> prior job`. Consequences to know:
- Dedup only works where that file is shared -- it is per config-dir / per
  machine. A replay from a *different* machine is NOT deduplicated.
- A prior run that is still running or finished non-failed is returned
  (`idempotent_replay: true`); a prior FAILED run is re-run; `--force-rerun`
  always creates fresh.
- Reusing a key for a *different* `--component-id`/`--config-id` exits
  `INVALID_ARGUMENT` (it refuses to return the wrong job), not silently.
- A create with an unknown outcome leaves a pending entry, and the next
  replay with that key refuses -- see "Repeated `flow delete`,
  `job run --idempotency-key` and `merge-request merge` no longer do damage".
- In-process SDK users get the same via `Client.run_job(idempotency_key=...,
  idempotency_store=JobIdempotencyStore(path))` -- the facade is config-dir-free,
  so you must supply the store path.

### The importable SDK is now typed (`py.typed` + result models)

`keboola_agent_cli` ships a PEP 561 `py.typed` marker, so `mypy`/`ty`/IDEs treat
the in-process library as typed. The high-traffic facade methods return pydantic
models (`JobResult`, `QueryResult`, `UploadTableResult`, `ConfigDetailResult`,
`SyncPushResult`) exported from the package root, instead of bare dicts. Every
model is `extra="allow"`, so a new backend field never raises -- the *named*
fields are the stable, semver-versioned surface and extras stay reachable via
attribute access / `model_dump()`. They also accept the raw API key or the
snake_case field name, so `JobResult.model_validate(service_dict)` works on a
service-layer dict directly. This is a typing/contract addition only; the dict
shapes returned by the service layer and the `--json` CLI output are unchanged.

### `sync clone` needs a fresh target; flow/variable links remap automatically

`sync clone` copies a reference synced tree into a **fresh** target project. Two
things to internalise:
- It does **not** reset config ids to placeholders. The reference's ids simply
  don't exist in the fresh target, so the push diff marks every config `added`
  and assigns new ULIDs. `created_id_map` (keyed by the reference id) then drives
  the Phase-C variable-link remap **and** the new Phase-D `keboola.flow`
  `task.configId` remap (reference→ULID). You do NOT need a separate
  "remap orchestrator/flow task" step — `sync push` now does it for ANY
  fresh-create push, not just clone.
- If the target project already contains configs with the reference's ids, clone
  **fails fast** (`CONFIG_ERROR`) rather than UPDATE them. Clone requires a
  new/empty target. Re-running clone with the same `--target-dir` is idempotent
  (`no_changes`), because after the first push the local manifest carries the new
  ULIDs that match the target remote.
- Override files (`--bucket-map` / `--variable-values` / `--instance-rename`)
  must be **flat `{id: scalar}` mappings** (since v0.89.0). A nested value —
  one fat-fingered colon away from valid YAML, e.g. `in.c-old:` followed by an
  indented `new: in.c-new` — is rejected with `CONFIG_ERROR` (exit 5) naming
  the offending key and its actual type. Older versions silently stringified
  it (`str(dict)` → `"{'new': 'in.c-new'}"`) and pushed that as a "bucket ID".

### `sync clone` defaults to the target's production branch

A fresh `sync clone` re-points the manifest onto the target project's own
default (production) branch. It resolves that branch from the API the same way
`sync init` does (since v0.93.1). So `--branch` is optional on a fresh clone. Pass
`--branch <id>` only to clone into a specific dev branch of the target.

An active branch set with `branch use` on the target wins over production. The
clone then pushes the configs into that dev branch. When the tree has
git-branching enabled, the Keboola branch linked to the current git branch wins
instead. Run `branch reset` on the target first, or pass `--branch`, to control
where the clone writes.

Before this fix, `repoint_manifest_project` left `manifest.branches` on the
SOURCE project's id. `_resolve_branch_id` then took `manifest.branches[0].id`,
the source branch. A clone with no `--branch` resolved that branch. The target
did not have that branch, so the clone failed with
`Branch id "..." does not exists`. On an older install that shows this error,
upgrade or pass `--branch` with the target's production branch id.

### Data apps after `sync clone --branch` land in the dev branch, not production

`sync clone --branch <dev-id>` writes the dev branch id as the manifest's first
branch, and every later `sync push` falls back to it. Push used to treat that
first manifest branch as production when it created a `keboola.data-apps`
config, so it sent `branchId: null` to the Data Science API. The data app was
created in PRODUCTION while every other config went to the dev branch.
*(since 0.96.1, #808)* push compares the push branch against the project's real
default branch from the API (one extra call, made only when the push creates a
data app). If that lookup fails, push sends the numeric branch id and adds a
`data_app_branch_lookup_failed` warning, so it never assumes production. On an
older install, check where any data app created after a `sync clone --branch`
ended up (`data-app list --branch <dev-id>` vs production).

### `search --regex` matches entity names only; `matched_columns` is textual-only

`kbagent search --project P --regex` opts into the Storage API `mode=regex` global-search
path. Three things verified live against a real stack (2026-07-02):
- Regex is a **whole-term, case-insensitive** match — `report` will NOT match
  `monthly_report`; you must write `.*report.*`. An invalid pattern returns a
  clean 400 (`storage.globalSearch.invalidQuery`), surfaced as an API error.
- Regex runs over **entity names only**, not column names. So `matched_columns`
  is **always empty under `--regex`** — column matching is a textual-mode signal.
- `--regex` is textual-only; combining it with `--search-type config-based` is a
  usage error (exit 2 from the CLI; HTTP 400 from the `serve` REST `/search`).
- On a stack whose Storage API predates the regex mode, the unknown `mode=regex`
  query param may be silently ignored — the search then runs as plain fulltext
  over the literal pattern string (typically 0 results) with no error or
  warning. An unexpectedly empty `--regex` result on an older stack is NOT
  proof that nothing matches; retry without `--regex` to distinguish.

In plain textual mode, a `table` that matched via one of its column names carries
`matched_columns: ["col", ...]` in `--json` output and a populated "Matched
columns" column in the human table. The key is present on **every** result for
shape consistency and is empty (`[]`) when the table matched on its own name
(only column matches populate it). The human table adds
the "Matched columns" column **only when at least one result actually matched via
a column** -- a plain search that hit nothing by column shows no extra column.

## Sync trust cluster: --theirs reconcile, manifest<->disk invariant, isDisabled round-trip, never-fetched guard (since v0.72.0)

Four related sync-engine behaviors landed together (issues #466 / #467 / #472 / #497):

- **`sync pull --theirs` is the supported "discard local, take production" path.**
  It overwrites locally-modified configs AND rows, restores deleted/missing
  files, and resolves true merge conflicts by taking the remote version instead
  of aborting. No `.keboola/manifest.json` hand-editing is ever needed to
  reconcile a drifted tree. Works standalone (does not require `--force`).
- **Plain `sync pull` re-materializes missing local dirs.** A tracked config
  whose directory/`_config.yml` was deleted locally is re-fetched on the next
  pull even when the remote is unchanged (manifest<->disk invariant). The old
  behavior silently reported "Already up to date". NOTE the interplay with the
  GitOps delete flow: delete-dir-then-PUSH still deletes the remote config
  (since 0.96.1 only with `push --force`, #792); delete-dir-then-PULL now
  restores it instead of doing nothing.
- **Config-level `isDisabled` round-trips.** Pull writes a sparse
  `is_disabled: true` line into `_config.yml` (absent key = enabled -- old trees
  do not mass-diff), `sync diff` surfaces enabled/disabled drift (a config
  disabled in production no longer looks "in sync"), and push sends the state:
  an explicit `is_disabled:` key in the local YAML updates the remote; an
  absent key leaves the remote state untouched. Same semantics for rows.
  *(updated 1.0.0)* An absent key re-enables when the last pulled or pushed file
  had `is_disabled: true` (you deleted the line); see "Deleting
  `is_disabled: true` re-enables a config on `sync push`".
- **Never-fetched guard.** A manifest entry with an EMPTY `pull_hash` and no
  local files (a phantom left by a pre-0.72 name-collision pull, issue #472) is
  excluded from delete planning: `sync push --force` will NOT delete that
  remote config. diff/push report it under `never_fetched` (JSON key + human
  warning); the next `sync pull` materializes it. A properly-pulled config
  (non-empty `pull_hash`) that you delete locally is still planned as a remote
  DELETE on push (applied since 0.96.1 only with `--force`, #792) -- the guard
  only protects entries that were never on disk.
- **Adopted-by-id push writes the manifest.** Pushing an untracked local file
  whose `_keboola.config_id` resolves on the target branch (the #482
  adopt-update path) now also creates the manifest entry (fresh
  `pull_hash`/`pull_config_hash`), so the very next `sync diff` reads a stable
  entry and a later local deletion is detected -- previously the config stayed
  untracked until the next pull (#497).
- **`sync status` wording.** The all-clear line now reads "No local changes
  detected ... Local check only -- run 'kbagent sync diff'": `status` never
  contacts the API, so it cannot see remote drift; treating it as a
  local-vs-production audit was the #466 trap.

## Table snapshots: restore is `tables-async`, `--name` is required, no overwrite

`kbagent storage table-from-snapshot` (issue #512) creates a NEW table from an
existing snapshot. Three traps, all verified live (us-east4.gcp, 2026-07-22):

- **`--name` is REQUIRED.** The API rejects an omitted or empty name with
  `Table create option "name" is required and cannot be empty` -- the reference
  PHP client's "defaults to the snapshotted table's name" docblock is stale.
- **No overwrite semantics.** Restoring onto an existing table name fails with
  a duplicate-name error. The safe pattern: restore under a new name, verify
  the data, then `storage swap-tables` (or `delete-table` + re-restore) to
  promote it. The destination bucket must already exist.
- **It is not a `create-table` flag.** Restore goes through the classic
  `tables-async` import endpoint; `create-table` uses `tables-definition`,
  which does not accept `snapshotId` -- hence the dedicated command.

Lifecycle: `snapshot-create` (write; receipt carries `snapshot_id`),
`snapshots` (read, per table), `snapshot-detail` (read; global snapshot ID ->
embeds the source `table` object), `snapshot-delete` (destructive: forecloses
restores, source tables untouched; batch-tolerant, exit 1 on any failure).
Snapshot create and restore are async storage jobs -- the CLI polls to
completion, so the receipt's `table.rowsCount` is authoritative.

## The standalone binary never self-updates; recommend its own channel

kbagent ships through two channels: a **Python distribution** (`uv tool install`
/ `pip`) and a **self-contained PyInstaller binary** with no Python runtime,
delivered by Chocolatey, WinGet, Homebrew, apt, dnf, or a signed zip. They are
upgraded in completely different ways, and the wrong advice is actively harmful.

- **Never tell a native-binary user to run `uv tool install` (or `pip install`,
  or `kbagent update`).** That does not upgrade the running binary at all -- it
  creates a SECOND, unrelated kbagent in the uv tool directory, which usually
  precedes the package manager's directory on `PATH`. The user silently starts
  running a different install than the one `choco` / `brew` / `apt` tracks,
  while the packaged binary stays stale. With no Python on the machine it just
  fails.
- **kbagent detects this itself now.** A frozen build is identified via
  `sys.frozen` / `sys._MEIPASS`, and the channel from the binary's own path.
  The startup auto-update hook prints a notification instead of reinstalling
  (throttled to once per version-cache TTL), and `kbagent update` refuses with
  the right command rather than running uv. This includes the deferred Windows
  helper from v0.78.0 -- the guard sits ahead of the `should_defer()` branch, so
  a frozen binary is never scheduled for an install it cannot receive either.
- **Read the channel out of `kbagent --json version`.** A frozen build carries
  two additive keys: `kbagent.install_channel` (`chocolatey` / `winget` /
  `homebrew` / `debian` / `rpm` / `system` / `archive`) and
  `kbagent.upgrade_hint` (always a human sentence). Both are **absent** on
  uv/pip installs -- so `install_channel` present is the reliable "this is a
  native binary" signal. `upgrade_command` stays runnable-or-empty: for
  `archive` and `system` there is no single correct command, so it is `""` and
  the sentence lives in `upgrade_hint`. **Never shell out to `upgrade_hint`**,
  and check `upgrade_command` is non-empty before running it.
- **`upgrade_command` is empty whenever `up_to_date` is not `false`** *(since
  v0.88.0)*. That covers `true` (nothing to upgrade to) and `null` (the release
  feed was unreachable, so kbagent cannot name a target). Before 0.88.0 it was
  built unconditionally, which made both states hand out a wrong command: a
  caller on a **pre-release** compares ahead of the stable release a
  non-`--beta` fetch returns (`0.44.0b1` >= `0.43.3`), so it read
  `up_to_date: true` next to a `--force --reinstall` command pinned to the
  OLDER stable wheel -- a silent downgrade off the beta. With `up_to_date:
  null` it fell through to an **unpinned `git+` source install**, resolving
  whatever the default branch happens to be, on the one path reached precisely
  because kbagent could not establish what the current release is. Gate on
  `up_to_date is False`, not on the string being present.
  Do not infer it from the version string; a frozen binary reports a perfectly
  normal version (PyInstaller bundles the dist metadata, so there is no
  `0.0.0-dev` tell).
- **Upgrade commands by channel:** `choco upgrade keboola-cli2` ·
  `winget upgrade Keboola.KeboolaCLI2` · `brew upgrade keboola-cli2` ·
  `sudo apt-get install --only-upgrade keboola-cli2` ·
  `sudo dnf upgrade keboola-cli2` · hand-unpacked archive -> re-download from
  the GitHub release page. Note the **package** is `keboola-cli2` while the
  **binary** is `kbagent`; the PyPI distribution is a third name, `keboola-cli`.
- **The macOS binary is not notarized** *(since 0.96.1)*. It has only the
  ad-hoc signature that PyInstaller adds, with no Apple Developer ID signature
  and no Apple notarization. A `darwin_arm64` zip that a browser downloads gets
  the macOS quarantine flag, and macOS refuses to open the binary. Recommend
  `brew install keboola-cli2` or `uv tool install keboola-cli` instead. A user
  who must use the zip can allow the binary in System Settings > Privacy &
  Security, or run `xattr -d com.apple.quarantine kbagent`.

## `--json` is written as UTF-8, independent of the console codepage

`--json` output no longer goes through the terminal's text encoder. It is
written straight to `sys.stdout.buffer` as UTF-8, so the bytes you parse never
depend on the active console codepage.

- **What this fixes (#546).** On a default Czech / Polish / Hungarian Windows
  console (cp1250), any non-ASCII character in the payload raised
  `UnicodeEncodeError` and killed the command -- an arrow in a flow name was
  enough to make `kbagent --json flow list` unusable. The crash hit the two
  pydantic paths (`model_dump_json` emits raw non-ASCII); `json.dumps` paths
  escaped to `\uXXXX` under its `ensure_ascii` default and so survived.
- **Covers all machine output**, not just the success envelope: the error
  envelope, the `kbagent --json agent run --stream` NDJSON event lines (which
  use `ensure_ascii=False` on purpose so event text stays readable), and
  `kbagent http`'s JSON printer.
- **Always decode as UTF-8.** Do not decode with `locale.getpreferredencoding()`
  on Windows -- that is cp1250 and will mangle or fail on the same characters
  the fix was written for.
- **Windows line endings changed for JSON only**: machine output now ends `LF`,
  not `CRLF`, because the binary buffer does no newline translation. Human
  (Rich) output is unaffected. No JSON/NDJSON parser cares, but a test that
  string-compares raw stdout bytes on Windows might.
- **Captured or replaced streams fall back to the plain text write** (there is
  no binary buffer to bypass), so in-process test harnesses behave as before.
- Human (Rich) output got the same guarantee later, by a different mechanism --
  see the next entry.

## Redirected human output is UTF-8 too, and no longer crashes (since v0.80.1)

When stdout is **not** a terminal, kbagent reconfigures it to UTF-8. So every
byte you capture from kbagent -- machine or human, `--json` or Rich table -- is
UTF-8 on every platform.

- **What this fixes.** Before v0.80.1, `kbagent semantic-layer --help` and
  `kbagent context` exited **1** with `UnicodeEncodeError` on Windows whenever
  their output was piped or redirected, and any Rich table truncated by width
  emitted a lone `0x85` byte for its ellipsis. An agent shelling out and
  capturing stdout got a crash or undecodable bytes; the same command typed
  into a terminal worked fine, which made it look unreproducible.
- **The split is terminal vs not, not which codepage is set.** Since PEP 528,
  CPython writes to a real Windows console through the console API and already
  reports `utf-8`, so interactive sessions were never affected. Only the
  redirected path fell back to the locale encoding (cp1252 / cp1250). Setting
  `chcp` changes nothing once stdout is a pipe.
- **Terminals are deliberately left untouched.** Forcing UTF-8 bytes at a
  console whose codepage is cp852 would replace a working display with
  mojibake. Do not "fix" this by forcing UTF-8 everywhere.
- **Always decode kbagent output as UTF-8**, never with
  `locale.getpreferredencoding()`. Same rule the `--json` entry above gives, now
  true for human output as well.
- **Redirected Windows output now matches POSIX byte for byte**, including the
  box-drawing characters Rich previously downgraded to ASCII when it thought the
  stream could not encode them. A test that string-compares captured human
  output across platforms will see them agree where they used to differ.
- **On kbagent older than v0.80.1**, the workaround is `PYTHONUTF8=1` or
  `PYTHONIOENCODING=utf-8` in the environment you spawn kbagent from.

## Two commands were broken on Windows until v0.80.1 (since v0.80.1)

Both failed on **every** invocation on Windows, and both worked fine on
macOS/Linux — so a failure report from a Windows user is not a project or
permission problem, it is the platform.

- **`kbagent job run --project P --idempotency-key ...`** raised
  `PermissionError: [WinError 5] Access is denied` before recording anything.
  The dedup store locked the same file it then renamed over, and Windows
  refuses to replace a file that still has an open handle. On kbagent older
  than v0.80.1, omit `--idempotency-key` on Windows and dedupe on your side;
  the flag never persisted a single entry there, so nothing was ever replayed.
- **`kbagent storage download-table`** (and any sliced download) raised
  `PermissionError: [Errno 13] Permission denied`. A temp file was reopened by
  name while still open, which Windows forbids. No workaround below v0.80.1
  other than `storage unload-table --download`.

## `doctor` no longer warns about config-file permissions on Windows (since v0.80.1)

The `config_file` check compared POSIX mode bits against `0600`. Windows
reports `0o666` for any writable file regardless of its ACL, so the check
returned `"status": "warn"` permanently, for every Windows user, with no
possible remedy.

- **If you parse `kbagent --json doctor`**, that check now returns
  `"status": "pass"` on Windows, with a message ending
  `(POSIX mode bits not checked on Windows)`. An agent that treated any `warn`
  as actionable was previously reporting an unfixable problem on every run.
- **POSIX behaviour is unchanged** — a config file that is not `0600` still
  warns there, because there the bits mean something.

## Windows auto-update did not work at all from 0.78.0 to 0.80.1 (since v0.80.2)

If a Windows user reports being on an old kbagent, this is why: between 0.78.0
and 0.80.1 inclusive, the deferred self-update was scheduled and then never
applied. `kbagent update` printed `(scheduled)` and every later launch printed
"Updating in the background", while the version never moved.

- **It fails safe.** Nothing is corrupted (unlike the original #528); the
  install stays complete and usable. The update simply never arrives, and the
  24-hour single-flight marker suppresses retries in the meantime — so the
  banner keeps promising an update that cannot happen.
- **Do not tell a stuck user to run `kbagent update`** on an affected version.
  It takes the same broken path. The reinstall is the only way out:

      uv tool install --force --reinstall "keboola-cli @ https://github.com/keboola/cli/releases/download/v0.80.2/keboola_cli-0.80.2-py3-none-any.whl"

- **A version between 0.78.0 and 0.80.1 on Windows means the user has been
  stuck for a while**, and is missing every Windows fix from 0.80.1 —
  `job run --idempotency-key`, `storage download-table`, `doctor`, and
  redirected-output encoding all landed there.
- POSIX was never affected; it uses the inline install plus re-exec.

## Windows self-update on a OneDrive / cloud-synced profile can delete kbagent

*(since 0.96.1, #786)*

If a Windows user reports that `kbagent` vanished after a background update,
check `%LOCALAPPDATA%\keboola-agent-cli\keboola-agent-cli\pending_update.log`
for `os error 396` ("The cloud operation cannot be performed on a file with
incompatible hardlinks"). The uv cache or tool directory sits on a
cloud-synced volume that cannot hardlink, and `uv tool install --force
--reinstall` had already removed the old tool venv when the install failed.

- **Fixed:** the Windows self-update keeps uv's default hardlink mode. When the
  install fails and uv reports a hardlink failure, the background helper runs
  the same install once more with `--link-mode copy`; `pending_update.log`
  holds both attempts. The recovery command kbagent prints after a failure
  also passes `--link-mode copy`. A `UV_LINK_MODE` the user set is respected
  (no retry, no flag). POSIX command lines are unchanged. The in-place path
  (`KBAGENT_DEFER_UPDATE=0`) gets no retry.
- **The update into the fixed release still runs the old code**, which has no
  retry. An affected user can set the variable permanently before that update
  (PowerShell, then open a new shell):
  `[Environment]::SetEnvironmentVariable('UV_LINK_MODE', 'copy', 'User')`.
- **A user stranded by an older version** must reinstall with copy mode; the
  printed recovery command fails identically without it. PowerShell:

      $env:UV_LINK_MODE="copy"; uv tool install --force --reinstall "keboola-cli @ https://github.com/keboola/cli/releases/download/v<version>/keboola_cli-<version>-py3-none-any.whl"

  POSIX-style shells (Git Bash): `UV_LINK_MODE=copy uv tool install ...`.

## Source files are read as UTF-8, not the host codepage (since v0.80.3)

`lineage build` reads `transform.sql` / `code.py` as UTF-8 regardless of the
machine's locale, and tolerates files that are not valid UTF-8.

- **Before v0.80.3** the reads used the platform default. On a Czech or Polish
  Windows box (cp1250) a single accented character in a SQL comment aborted the
  entire build with `UnicodeDecodeError`. Workaround on older versions:
  `PYTHONUTF8=1`.
- **A build is now reproducible across machines.** Previously the same synced
  tree could decode differently on Windows and on Linux, so a lineage graph was
  quietly host-dependent.
- **Undecodable bytes cost a comment, not the graph** -- `errors="replace"`.
  Table identifiers are ASCII, so references are never lost.
- **Data inputs stay strict**: `dev-portal create --data`, `patch
  --value-file`, and `semantic-layer reference-data set --members-file` read
  UTF-8 without a fallback, so a genuinely mis-encoded input file fails loudly
  and identically everywhere rather than being silently mis-parsed.

## `billing credits`: credits vs. minutes, array not object, feature-gated before it ever hits the network (since v0.84.2)

`billing credits [--project ALIAS ...]` is a read-only PAYG (pay-as-you-go)
balance check (`GET /credits` on `billing.{stack}`, plain Storage token).
Four things a coding agent will otherwise get wrong:

- **The API speaks credits; the Keboola UI speaks minutes.** `consumed` and
  `remaining` in the raw response are in PAYG credits. The CLI derives
  `consumed_minutes` / `remaining_minutes` as `credits * 60`
  (`MINUTES_PER_CREDIT` in `constants.py`) because that is the unit the UI
  actually displays. Always report the pre-computed `*_minutes` fields when a
  user asks "how many minutes do I have left" -- do not hand-multiply the
  credit fields yourself, and never assume the reverse conversion.
- **`stats.workspaceJobs` is an ARRAY, not the object shape the public
  Keboola docs show.** The real payload is
  `"workspaceJobs": [{"workspaceType": "sandbox-sql", "warehouseSize":
  "small", "consumed": 5.0}, ...]` -- one entry per workspace type/size
  combination, not a single object keyed by type. The CLI's `row.workspace_jobs`
  is already this list, projected to snake_case; do not try to read it as a
  dict.
- **`PAYG_NOT_AVAILABLE` is a feature-flag verdict, not a network failure.**
  Before calling the billing host at all, the service checks the
  `pay-as-you-go` flag in `owner.features` (`client.has_feature(PAYG_FEATURE)`).
  A project without that flag never makes a billing-host request -- on some
  stacks (e.g. a plain `eu-central-1` project) the `billing.{stack}` hostname
  does not even resolve (NXDOMAIN). Seeing `error_code: PAYG_NOT_AVAILABLE`
  in a project's `errors` entry means "this project isn't on PAYG," not "the
  billing service is down." A genuine connection/DNS failure past the
  feature gate is reported separately and mentions the host is unreachable.
- **Balance only -- no purchase history, no invoice IDs.** `billing credits`
  cannot answer "when did we last top up" or "what's our Stripe invoice ID."
  That data lives on `connection.{stack}` `/pay-as-you-go/billing/*`, which
  does not accept a Storage API token -- it is the still-open primary ask of
  issue #594. Do not imply this command covers billing/invoice history; tell
  the user it is out of reach from the CLI today.

## A Storage job that failed instantly used to report success (since v0.84.3)

Every async Storage operation -- table import/export, `create-table`,
`delete-table`, `truncate-table`, snapshot create/restore, dev-branch
create/delete, bucket share, workspace table load -- enqueues a Storage job and
waits on the same shared poller. Before v0.84.3 that poller checked for a
terminal state in **two** places, and they had drifted: the check on each
*polled* body raised `STORAGE_JOB_FAILED` on `status: error`, but the check on
the *initial* response body (the one the enqueuing POST/PUT/DELETE returns)
handed the job straight back to the caller.

So when the Storage API failed **fast** -- answering with an already-terminal
error instead of a queued `waiting` job -- the failure was swallowed. Every call
site returns either that job or `job.get("results", {})`, and an error job
carries no `results`, so the operation came back as an **empty success**: exit
code 0, no error output, nothing actually done. Jobs that failed after at least
one poll always raised correctly, which is why this never showed up in normal
use -- only fast failures were affected.

- **Since v0.84.3** the terminal state is evaluated once, at the top of the poll
  loop, so the initial body and every polled body travel identical code. A fast
  failure now raises `STORAGE_JOB_FAILED` like any other failed job.
- **If you have a script that treated an empty result as success**, it will now
  see the error it should always have seen. That is the intended change; check
  for `if not result:` style guards written against the old behaviour.
- **Nothing else moved**: wait budgets (`STORAGE_JOB_MAX_WAIT` 60 s,
  `IMPORT_JOB_MAX_WAIT` / `EXPORT_JOB_MAX_WAIT` 600 s), poll cadence, the
  up-to-one-interval deadline overshoot, error messages and exit codes are
  byte-identical.
- **Known narrowness, unchanged by the fix**: the poller recognises only
  `success` and `error`. Any other terminal status the Storage API might report
  would exhaust the whole budget and surface as `STORAGE_JOB_TIMEOUT`
  (`retryable: true`) rather than a failure -- so a wait that times out suspiciously
  fast against a small budget is worth reading as "unknown status", not "still
  running".

## `config update --set 'state...'` is now a hard error, not a silent no-op (since v0.84.2)

Before v0.84.2, `--set` on `config update` / `config row-update` applied every
path to `configuration` unconditionally. `state` is a **sibling** of
`configuration` in the Storage API response (see the `config detail
--with-state` entry above), not a child of it -- so
`--set 'state.storage.input.files[0].lastImportId=176200172'` silently wrote
to `configuration.state.storage...` instead. The command exited 0, bumped the
config version, and even showed a plausible-looking `--dry-run` diff, while
the actual runtime `state` was completely untouched (#593). A second,
independent bug compounded it: `set_nested_value` (`json_utils.py`) splits
paths on `.` only, so the `files[0]` segment became a literal dict key
`"files[0]"` rather than list index `0` -- the resulting structure wasn't
even shaped like a real state document.

- **Since v0.84.2**, any `--set PATH=VALUE` whose first dot-separated segment
  matches a known top-level field of the config detail response (`state`,
  `rows`, `name`, `description`, `id`, `version`, `currentVersion`,
  `changeDescription`, `created`, `creatorToken`, `isDeleted`, `isDisabled`)
  is **rejected before any network call**, exit code 2 (usage error). This
  fires under `--dry-run` too -- there is no way to preview your way past it.
- The error names the offending path and its first segment, and routes you to
  the right tool: `state.*` -> `kbagent config state-set`; `name` -> `--name`;
  `description` -> `--description`; `isDisabled` on a row -> `config
  row-update --is-disabled/--is-enabled` (the config-level flag is simply not
  settable via `--set`); anything else -> "not settable via --set". If a
  component genuinely has a `configuration.<prefix>` key with one of these
  names, pass the full body via `--configuration JSON` or `--configuration-file PATH` instead of
  `--set`.
- **A plain `--set 'parameters.x=y'` is unaffected** -- only paths whose
  *first* segment collides with a sibling field are rejected; the guard does
  not touch anything under `configuration`.
- **`files[0]` bracket syntax is now also rejected**, by the same guard, with
  the same exit 2, before any network call -- with a message pointing at the
  `files.0` form (which already worked, and still does, over an existing
  list). It no longer silently creates a literal `"files[0]"` key. Note the
  example path at the top of this entry contains BOTH mistakes at once: a
  `state` first segment and a `files[0]` segment. Either one alone is now
  enough to be rejected.
- If you hit the new exit-2 error on a script written before v0.84.2 and the
  intent really was to edit runtime state, switch to `kbagent config
  state-set --state ...` (see [config-state-workflow](config-state-workflow.md))
  -- do not work around the guard by nesting the path differently.

## `changed_since: adaptive` with empty state reloads the ENTIRE file history (since v0.84.2)

This is a platform behaviour, not a kbagent bug, but it is the trap that
motivated `config state-set` (#593) and it is easy to hit by accident on a
dev branch. Keboola is retiring `processed_tags` / `query` in file input
mapping in favor of `changed_since: adaptive`, which tracks a
`lastImportId`-style checkpoint in the configuration's runtime `state`
(see the `config detail --with-state` entry above for what `state` is).

- **`adaptive` with an empty `state` does not mean "start watching from
  now"** -- it means "there is no checkpoint", so the component downloads
  the component's entire file history from the very beginning. On a real
  project this can mean years of files; one reported case was killed after
  118 seconds with thousands of files already downloaded and no end in
  sight.
- **A dev branch always starts with `state: {}`** (`branch create` gives you
  a fresh runtime state, not a copy of production's). So testing the
  `processed_tags`/`query` -> `changed_since: adaptive` migration on a branch
  -- exactly the safe place you'd want to validate it before touching
  production -- reproduces the full-reload behaviour every time, unless the
  branch's state is seeded first.
- **The fix is to seed, not to skip validation**: `kbagent config state-set
  --branch <dev-branch-id> --state '{"storage": {"input": {"files": [{"tags":
  ["<tag>"], "lastImportId": "<known-recent-id>"}]}}}'` before the first `job
  run` on the branch. Note `tags` is an ARRAY, matching the file input
  mapping's own selection criteria. Do not copy the field types out of this
  example -- run `state-get` against an already-migrated production config
  and mirror what it actually returns. See
  [config-state-workflow](config-state-workflow.md) for the full seed -> run
  -> verify -> merge sequence.
- **An empty state is more dangerous than a seeded one for this input
  mapping type.** For most incremental components an empty/cleared state is
  the deliberate "reprocess everything" reset and is the well-understood,
  documented behaviour. `changed_since: adaptive` inverts the usual safety
  assumption: here the empty state is the expensive, surprising path, and a
  seeded checkpoint is the conservative one. Do not assume "no state = safe
  default" when adaptive is involved.

## A failed POST/PATCH is no longer retried -- and the error now says what to do (since v0.86.0)

kbagent used to retry every request on `429/500/502/503/504`, regardless of
HTTP method. That is safe for a read and unsafe for a write, because a 5xx does
not mean "nothing happened":

- **Keboola's token mint persists the token row before the step that can
  throw.** `POST /v2/storage/tokens` saves the new token, generates its secret,
  and only then resolves bucket permissions -- and that last block is outside
  any transaction. A 500 raised there leaves a live token behind that the
  caller never saw, so three attempts could leave three of them. This is what
  [issue #599](https://github.com/keboola/cli/issues/599) reported from the
  `europe-west3.gcp` stack.
- The same hazard applies to every other non-idempotent call: `job run`,
  `job terminate`, `config new`, `flow new`, `config oauth-url` (which mints a
  token of its own), `data-app deploy`.

What changed:

- **5xx is retried only on `GET/HEAD/OPTIONS/PUT/DELETE`.** A `POST`/`PATCH`
  answered with a 5xx fails on the first attempt.
- **429 is still retried on every method** -- the server is stating it did not
  process the request, so repeating it is safe.
- **Transport failures are split by what they prove.** A refused connection
  (`ConnectError`) or a connect/pool timeout never delivered the request and is
  still retried on any method. A read/write timeout means the request was sent
  and the outcome is unknown, so it is not retried on a `POST`/`PATCH`.

Two consequences for an agent reading an error:

1. **`retryable: false` on a 500 from a write is deliberate, not a
   misclassification.** Do not paper over it with a retry loop of your own. The
   correct next step is to check what the server already did -- for a token
   mint, `kbagent token list`; for a job, `kbagent job list`.
2. **A 5xx message now carries the `exceptionId`** the Keboola API returns
   alongside its generic `"Application error."`, plus one of two hints: the
   request was not retried because the method is not idempotent, or the same
   5xx survived all 3 attempts and is therefore an upstream incident. Quote the
   `exceptionId` when escalating to Keboola support -- it is the only handle
   that traces back to the actual server-side exception.

## Retrying a merge-request `PUT` cannot double-apply the transition -- but it can mask a success as a 4xx (since v0.86.0)

`RETRY_SAFE_METHODS` treats every `PUT` as repeatable on a 5xx, and
`client/merge_requests.py` uses `PUT` for four action-style transitions
(`/request-review`, `/approve`, `/request-changes`, `/merge`). Those read as
commands rather than replacements, so the obvious worry is that a 500 raised
*after* the transition already committed would be retried and fire the
transition -- and its notifications -- a second time. Verified against the
`keboola/connection` source: it cannot.

**The second call is refused structurally, not incidentally.** The MR
lifecycle is a Symfony Workflow `state_machine`
(`MergeRequestLifecycleStateMachine`), and a `state_machine` transition is
enabled only from its declared `from` places:

| Retried call | State after attempt 1 | What attempt 2 gets |
|---|---|---|
| `/request-review` | `in_review` (or `approved` via `skip_review`) | `request_review` is enabled only from `development` -> **422** |
| `/request-changes` | `development` | enabled only from `in_review` / `approved` -> **422** |
| `/merge` | `in_merge` | `MergeProcessor` checks `can(MERGE)` (enabled only from `approved`) behind a per-project MySQL table lock -> **409** `storage.mergeRequests.notReadyToMerge` |
| `/approve` | `in_review` (self-loop) or `approved` | `AddApprovalGuard` blocks: "This reviewer has already approved this request." -> **422** |

`approve` is the only self-loop (`in_review -> in_review`), which is exactly
why it carries a dedicated guard instead of relying on the place structure.

**Notifications cannot double-fire either.** Emails, audit-log entries and
storage events are emitted by `TransitionListener` on
`workflow.merge_request_lifecycle.completed` -- that is, from inside
`apply()`, inside `MergeRequestService`'s `transactional()`. The side effects
are welded to the transition: no transition, no notification.

**What the retry does cost you: the error you see is attempt 2's.** The retry
loop surfaces the last response, so an operation that *succeeded* on attempt 1
and merely lost its response (a 500 after commit, or a read timeout) is
reported as `422 Cannot approve in current state` or `409 not ready to merge`.
Read a 4xx state conflict on a merge-request transition as "check the MR, this
may already be done", never as "it failed": fetch the MR and read its `state`
before repeating anything. The same reasoning applies to every retried
`PUT`/`DELETE` in kbagent, not only to merge requests.

**One residual race, server-side and not kbagent's to fix.**
`AddApprovalGuard` reads the approvals list, and
`MergeRequestService::approve()` inserts the row later in the same
transaction; `bi_rMergeRequestsApprovals` carries indexes but no unique
constraint on `(mergeRequestId, idAdmin)`. Two *overlapping* approve requests
from the same admin could therefore both clear the guard -- and
`hasEnoughApprovals()` counts rows, not distinct admins, so a project
requiring two approvals could reach `approved` on one human. kbagent can only
produce that overlap through a read-timeout retry (30 s read timeout, 1 s
backoff) racing a much shorter transaction, so the window is very narrow.
**Read this as reported, not proven:** the missing constraint and the
row-counting come off the schema and the source, but no duplicate row was
reproduced and the transaction isolation level was not checked -- it may be
latent rather than live. It is tracked upstream as
[keboola/connection#8209](https://github.com/keboola/connection/issues/8209);
check there before relying on any of it.
Nothing was changed in kbagent for it, and there is deliberately no
per-call-site retry opt-out: one auditable method rule beats a flag anyone can
flip on the wrong endpoint.

Note that the merge-request namespace is Layer 3 only today -- no
`services/` entry and no CLI command group -- so it is reachable from the SDK
client, not from a `kbagent <group>` command.

## `token list` is the only way to see what exists -- and it never shows secrets (since v0.86.0)

`kbagent token list --project P` (`GET /v2/storage/tokens`) closes the gap where
the `token` group could mint, revoke, and rotate but not enumerate -- so there
was no way to obtain the `--token-id` that `delete` / `refresh` require without
the web UI.

- **Secrets are stripped from every row, including under `--json`.** On a
  project carrying the `force-decrypted-token` feature the Storage API embeds
  each token's live value in the listing. kbagent removes it at the service
  layer (and in the SDK facade) before anything is rendered: `token create` /
  `token refresh` are the only reveals, and a listing that dumped live values
  would break that contract for every token in the project at once. Do not
  reach for `kbagent http get` to work around this.
- **It needs `canManageTokens` — but unlike `create` it does NOT need a master
  token** (since v0.89.0 the mint is master-guarded, issue #599). A plain
  Storage token gets a 403 -> `ACCESS_DENIED`.
- The master token appears in the listing with `isMasterToken: true` and cannot
  be deleted -- the API refuses.
- SDK parity: `Client.list_tokens() -> list[TokenListEntryResult]`, secrets
  stripped there too.

## A data app without `runtime.workspace.enabled` deploys green and reads nothing (since v0.87.0)

- **`data-app create` now grants Storage access by default.** The new
  `--workspace / --no-workspace` flag writes
  `runtime.workspace.enabled: true` into the `keboola.data-apps` config, and
  `--workspace` is the default. That flag is the **single** switch that makes
  the platform provision the app's ephemeral workspace and inject
  `WORKSPACE_ID`, `QUERY_SERVICE_URL` and `KBC_WORKSPACE_MANIFEST_PATH`. No
  flag, no env vars, no Storage access -- for reads *and* writes.
- **Before v0.87.0 kbagent never wrote it and offered no option to.** Every
  app created with `data-app create` on 0.86.0 or earlier that reads Storage
  has a dead data path unless someone hand-patched the config afterwards.
  If you are debugging an app created by an older kbagent, **check this
  first**:

  ```bash
  kbagent --json config detail --project P --component-id keboola.data-apps \
    --config-id <cfg> | jq '.data.configuration.runtime'
  # missing "workspace": {"enabled": true}  ->  this is your bug
  ```

- **The failure is silent and every platform-level signal is green.** The
  deploy succeeds, `setup_sh` completes, `state=running`,
  `desiredState=running`, the health probe passes. **The platform emits no
  diagnostic at all** -- so do not read "the app is running" as "the app can
  read data".
- **The authoritative check is the config, not the log.** The platform gives
  you nothing to grep for, so read the flag directly:

  ```bash
  kbagent --json config detail --project P --component-id keboola.data-apps \
    --config-id <cfg> | jq '.data.configuration.runtime'
  # no "workspace": {"enabled": true}  ->  this is your bug
  ```

- **Any log line about the missing env var comes from the APP, not the
  platform.** An app that checks its own environment may say something like:

  ```
  [startup] initial cache load failed: Missing env vars: WORKSPACE_ID (or KBC_WORKSPACE_MANIFEST_PATH)
  ```

  That exact wording is the ai-kit DuckDB-cache template's. An app built from
  anything else may log a different message, a generic query error, or
  **nothing at all** -- so a `data-app logs` grep that comes back empty
  proves nothing, and must NOT be read as ruling the workspace flag out.
  Check the config (above) before believing a quiet log.
- **Which of the two bad outcomes you get depends on the app's own code.** An
  app that catches the failure serves an empty dashboard -- all zeros, no
  error banner. An app that does not crash-loops behind the health probe,
  which is *more* visible and therefore the better of the two. Defensive
  coding is currently punished.
- **Still worth reading `data-app logs` when a data app returns empty
  results**, not just when it fails to start -- but as a *possible* clue, with
  the config check as the decider. Nothing about this surfaces through
  `data-app detail`, `data-app runs`, or the job status.
- **`--no-workspace` omits the key rather than writing `enabled: false`.**
  The request body is byte-identical to 0.86.0, so an app deliberately
  created without Storage access carries no new config noise. Use it only for
  an app that never touches Storage.
- **The block is a SIBLING of `runtime.backend`, not a replacement.** The
  correct shape (matching what the UI and MCP's `modify_python_js_data_app`
  both write) is:

  ```json
  "runtime": {
    "backend":   {"size": "small"},
    "workspace": {"enabled": true}
  }
  ```

- **Retrofitting requires a redeploy, not just a config update.** A config
  change alone never reaches the running container:

  ```bash
  kbagent config update --project P --component-id keboola.data-apps \
    --config-id <cfg> --merge --set 'runtime.workspace.enabled=true'
  kbagent data-app deploy --project P --app-id <ID> --wait
  ```

  `data-app deploy` pins the LATEST config version, so the plain form is
  correct here -- do not pass `--config-version`.
- **Not gated on any project feature.** The config option is the sole
  control. kbagent deliberately does **not** implement MCP's legacy fallback
  of injecting `WORKSPACE_ID` through `parameters.dataApp.secrets` -- do not
  add it, and do not expect to see it.
- **`--json` reports it:** the create envelope gains a `workspace` boolean,
  and the human output prints the Storage-access state on every create --
  loudly when it is off. The REST surface mirrors the flag as
  `"workspace": true` in the `POST /data-apps/{project}` body.

## `token list --with-last-used`: `never` and `unknown` are not the same answer (since v0.88.0)

`--with-last-used` derives each token's most recent activity so you can tell
dormant tokens from live ones before revoking anything. Storage token payloads
carry no `lastUsed` field (only the Manage API's PAT response does), so the
value comes from each token's own event feed -- **one extra API call per
token**, which is why the flag is opt-in. Never add it to a `token list` whose
only purpose is finding a `--token-id`.

- **Read `lastUsedStatus`, never bare `lastUsed`.** Four values:
  - `used` -- `lastUsed` is a real timestamp.
  - `never` -- **proven** never used: minted inside the ~6-month event-retention
    window with no activity of its own. This is the finding worth surfacing; it
    usually means a mis-provisioning or an onboarding step that failed silently.
  - `unknown` -- older than retention, so the API genuinely cannot say. Do NOT
    report this as "never used"; it is exactly the population someone is about
    to revoke.
  - `error` -- that token's lookup failed. The row degrades and the error lands
    in the top-level `errors`; the rest of the audit still completes.
- **Dev-branch activity is invisible.** `GET /v2/storage/tokens/{id}/events` is
  not branch-addressable and always resolves to the default branch, narrowing to
  `idBranch == <production> OR NOT EXISTS idBranch`. A token used only inside a
  development branch therefore reads as dormant. On a project that uses branches,
  check `branch list` before recommending a revocation.
- **Do not hand-roll this against the raw endpoint.** The feed mixes events the
  token *performed* with events performed *on* it, so a fresh token's newest raw
  event is its own `storage.tokenCreated` and `events[0]` reports a never-used
  token as "used today" -- backwards. kbagent narrows server-side with
  `q=token.id:{id}`. Filtering client-side is not equivalent: right after a
  rotation the single event a `limit=1` fetch returns is that rotation, leaving
  the filter with nothing and calling an active token unused.
- `lastUsedEvent` distinguishes human traffic (`storage.tablesListed`,
  `storage.tableDetail`) from agent traffic
  (`ext.keboola.mcp-server-tool.*`) -- useful when deciding whether a token
  belongs to a person who left or to an automation still running.
- The default `token list` shape is unchanged: without the flag none of these
  keys appear and no `errors` list is added.
- SDK parity: `Client.list_tokens(with_last_used=True)`; the fields land on
  `TokenListEntryResult` as `last_used`, `last_used_event`, `last_used_status`.

## `token list --column` is human-output only (since v0.88.0)

*(updated 1.0.0)* 1.0.0 removes the old name `--columns`. Use `--column`.

`--column` (repeatable, e.g. `--column description --column last_used`)
selects *and orders* the Rich table. `Refreshed` is now part of the default
column set -- `--json` always returned it, the fixed table just had no way to
show it.

- **`--json` is deliberately unaffected.** The machine contract stays whole no
  matter what the human view is narrowed to, so never use `--column` to shape
  data you are about to parse.
- Valid names: `id`, `description`, `created`, `refreshed`, `expires`, `master`,
  `created_by`, `last_used`, `last_used_event`. An unknown name exits 2 and
  prints the valid list.
- An explicit `--column` is taken literally -- combining it with
  `--with-last-used` does *not* silently append the derived columns. Name
  `last_used` yourself if you want it.
- **`last_used` / `last_used_event` REQUIRE `--with-last-used`** and exit 2
  without it. They are derived per token, so with no derivation there is
  nothing honest to render -- and the alternative (a blank or a default
  label) would state something about data nobody fetched.
## `--include-usage` counts mappings, not SQL text (since v0.88.0)

`storage tables --include-usage` reports a table as used only when a
configuration names it in `storage.input.tables[].source` or
`storage.output.tables[].destination`. A transformation whose SQL says
`SELECT * FROM in.c-main.orders` but whose input mapping does not list the
table is **not** reported.

That is deliberate -- the question the column answers is "what breaks if this
table changes?", and matching free text would answer it with false positives.
It also means the column is not a complete "is this string anywhere?" audit:
for that, use `search --search-type config-based` (which scans whole bodies),
optionally narrowed with `--scope`.

Matching is case-insensitive but whole-id: `in.c-main.order` does not match
`in.c-main.orders`.

## `sharing link` does not inherit the source bucket's stage (since v0.88.0)

`--stage` defaults to `in`, the stage kbagent has always used. MCP's
`link_shared_bucket` instead derives the stage from the source bucket, so the
same link lands in different places depending on which tool you drive. If you
are porting an MCP call that relied on the derived stage, pass `--stage out`
explicitly for an `out.*` source.

## `job detail` needs `--log-tail-lines` to show logs (since v0.88.0)

The log tail is off by default so a plain `job detail` stays one API call.
`job run --wait` still attaches a tail on its own for terminal failures --
that behaviour is unchanged, and its `--log-tail-lines` is capped at the same
maximum as `job detail`'s.

## The five 0.88.0 read options are on `kbagent serve` too (since v0.88.0)

The five read options added in v0.88.0 (job log tail, `job list` paging and
sort, table usage, search scope, link stage) have the same parameter on their
REST route, with the same default:

| CLI | REST |
|---|---|
| `job detail --log-tail-lines N` | `GET /jobs/{project}/{job_id}?log_tail_lines=N` (default 0, no tail) |
| `job list --offset/--sort-by/--sort-order` | `GET /jobs?offset=&sort_by=&sort_order=` |
| `storage tables --include-usage` | `GET /storage/tables?include_usage=true` |
| `search --scope PATH` | `GET /search?scope=PATH` (repeatable) |
| `sharing link --stage in\|out` | `POST /sharing/{project}/link`, body `stage` (default `in`) |

## `logTail` was empty for nested jobs

Fixed (since 0.96.1). A job inside a flow, or a child row job of a row-based component, has a
dotted Queue `runId` (`<parent>.<child>.<job id>`). The Storage Events API
returns zero events for that dotted value, so `job detail --log-tail-lines`
and the `serve` job log stream came back with `logTail: []` for such jobs
(issue #787). kbagent now queries events by the job's own `id` (last `runId`
segment as a fallback). Top-level jobs, where `runId == id`, are unaffected.
`job run` starts only top-level jobs, so its failure tail was never affected.

## A scaffolded `keboola.flow` config can now be pushed from disk (since v0.89.0)

`config new --component-id keboola.flow` (no `--push`) used to write a
`_config.yml` with no `_keboola` block at all -- every other scaffold
category (extractor/writer, SQL/Python transformation, custom Python app)
always got `_keboola: {component_id: ...}` appended, but the flow builder
(`_build_flow_config_yml` in `services/component_service.py`) never emitted
one. `sync push` resolves the component of an untracked local config from
`_keboola.component_id` (the untracked-config walker in `sync/branch_scope.py`);
without it the config resolved to `"unknown"`, so a scaffolded flow could
never be pushed via the documented scaffold -> edit -> `sync push` workflow
(issue #650). Fixed by appending the same footer the other categories get.
If you were hand-patching scaffolded flow files with a `_keboola` block as a
workaround, that step is no longer necessary.

Mind the shape of the scaffolded file when you edit it: the flow definition
sits under `_configuration_extra:` in `_config.yml`, not at the top level.
`sync push` converts a local file back to an API body with
`local_config_to_api`, which promotes only `parameters` / `input` / `output` /
`processors` from the top level (everything else rides along from
`_configuration_extra`). A `phases:` / `tasks:` block added by hand at the top
level is therefore **silently dropped** on push -- no error, no diff entry, a
flow that pushes empty. This is the opposite of the `flow new --definition` body
shape, where `phases` / `tasks` ARE top-level; the two formats are not
interchangeable.

## A `sync diff` is scoped to ONE branch tree -- the rest is reported as `orphaned` (since v0.89.0)

`sync pull --branch <dev>` re-targets EVERY `manifest.configurations` entry to
that dev branch. The `main/` tree stays on disk and stops being tracked, so a
later **production** `sync diff` / `sync push` reads a tree the manifest no
longer knows about. Before this fix that combination classified the whole
orphaned `main/` tree as `added` with an EMPTY `config_id`, and dev-only configs
as `added` WITH an id -- one `sync push` away from duplicating an entire
production project. No scaffolding or hand-edited manifest was needed; the
documented multi-branch pull was enough (issue #649).

- **diff/push act on exactly one tree**, the source branch path (the target
  branch's own subtree, or `main/` when the target has none -- the KFR-07
  promote path). Manifest entries whose branch resolves to a DIFFERENT tree are
  excluded from the changeset and reported under a new `orphaned` bucket
  (`summary.orphaned` + a details list; human mode previews the first 10).
  This is not cosmetic: `push` already reads every file through the source
  path, so an entry diffed from another tree would be pushed from a different
  file than the one that produced the classification.
- **An orphaned file that still resolves on the target is ADOPTED**, not
  duplicated: the id-claim check now has a branch dimension. A claim by an entry
  in the SAME tree is still the #482/#497 fork-by-copy case (copy a tracked
  config dir -> the copy CREATEs). A claim only from another tree means the
  manifest was re-targeted, so the file is diffed against the remote config
  carrying its id -- `unchanged`/`modified`, never `added`.
- **An orphaned file whose id no longer exists on the target** is reported with
  `reason: "stale_branch_tree"` and acted on in no way at all.
- **A config that exists only on the dev branch** is reported with
  `reason: "tracked_on_other_branch"` and `exists_on_target: false`; its hint
  says to merge the dev branch first. *(updated 1.0.0)* `branch merge` is
  removed in 1.0.0: merge with `kbagent merge-request` or in the Keboola UI.
  Pushing it to production would have created a second, unrelated config there.
- **Production is spelled three ways** in manifests in the wild -- `None` (CLI
  `--branch` absent), `0` (`branchId: branch_id or 0` from a git-branching
  pull) and the default branch's numeric id (plain pull). All three normalize to
  the default tree before anything is compared, so a legacy `branchId: 0` entry
  is NOT an orphan.
- **The fix is one command**: `kbagent sync pull --project ALIAS` re-targets the
  manifest to the branch you are actually on. `--json` callers should treat a
  non-zero `summary.orphaned` as "the manifest is pointing at another branch",
  not as a per-config problem.

## `component detail` falls back to the Storage catalog for un-indexed components (since 0.90.0)

`component detail` reads the AI Service (`/docs/components/{id}`), which indexes
the **public** component catalog only. A private or deprecated component the
project can actually run -- `keboola.mcp-server-tool`, `keboola.data-apps` --
is listed by `component list` (Storage API) yet missing from that index, so the
command used to fail with `NOT_FOUND` for exactly the components an operator is
least likely to know by heart. Over `kbagent serve` it was worse: the global
handler mapped it to **HTTP 502**, so `GET /components/keboola.mcp-server-tool`
looked like an upstream outage worth retrying.

- **An AI Service `NOT_FOUND` now falls back to the project's Storage component
  catalog** and returns the same response shape filled from the catalog entry.
- **`documentation_source` is the discriminator**: `"ai_service"` (full detail)
  vs `"storage_catalog"` (fallback). It is present on BOTH paths, so a `--json`
  consumer can branch on it without a version check once it is on 0.90.0+.
- **The fallback carries no configuration examples.** `examples_count` /
  `row_examples_count` are always `0` there, and `schema_summary` counts are `0`
  unless the catalog entry itself ships a `configurationSchema`. Read
  `documentation_source` before concluding "this component has no examples" --
  use `config examples` / the component's own docs instead.
- **A NOT_FOUND is still raised when both sources miss** -- that is the case
  where the component id really is wrong. Any non-404 AI Service failure (auth,
  network, 5xx) is re-raised as itself and never masked by a catalog hit.
- **Over `serve`, a `KeboolaApiError` with code `NOT_FOUND` now answers HTTP
  404, not 502** (all routers, not just components). Branch on
  `error.code`, not on the HTTP status alone.

## `component detail` / `config new` without `--project` really uses the first project (since 0.90.0)

`component detail --component-id ID` and `config new --component-id ID`
(scaffold-only, no `--push`) have always documented `--project` as optional
("uses first available if not set" / "for AI Service auth; required with
--push"). On every version before 0.90.0 that promise was broken: omitting the
flag failed with `CONFIG_ERROR: Project 'None' not found ...`, because the
omitted alias was passed into project resolution as a literal `None` element
and took the strict-lookup path instead of the "first available project"
fallback (`config examples` already resolved it correctly).

- **0.90.0+**: omitting `--project` resolves to the first configured project;
  `component detail`'s `project_alias` reports the alias actually used (never
  `None`). With NO projects configured at all, the failure is an actionable
  `CONFIG_ERROR: No projects configured. Use 'kbagent project add' ...`.
  Since 0.93.0 the fallback is the `project use` pin, not the first project --
  see the gotcha on the `project use` pin (issue #684).
- **<= 0.89.x**: pass `--project` explicitly to these two commands -- the help
  text's "first available" promise does not work there.
- `component sync-action` is unaffected: its `--project` is genuinely required
  (exit 2 without it) on every version.

## Multi-project `job list` now merges chronologically, not grouped by project (since v0.90.1)

`kbagent job list --all-projects` (on 0.x before 0.100.0: without `--project`), and `kbagent serve`'s `GET /jobs`, fans
out to every resolved project's Queue API in parallel. Each project's own page
already comes back sorted server-side by `--sort-by`/`--sort-order`, but the
old aggregation step then re-sorted the MERGED list by
`(project_alias, str(id))` regardless of what sort the caller asked for -- so
the output read as "every job from project A, then every job from project B",
never interleaved by time. That made the aggregate view useless for "what ran
most recently across all my projects" (the driving use case for a cross-project
"All Jobs" feed) and made multi-project `job list` non-chronological even
though single-project `job list` looked correctly time-ordered.

- **Fixed**: the merged `jobs` list is now sorted globally by the SAME
  `sort_by`/`sort_order` passed to (and already applied per-project by) the
  Queue API -- default `startTime desc`, so the default view is one
  chronological feed interleaved across every project. `sort_by` accepts the
  same `JOB_SORT_FIELDS` as before (`startTime`, `endTime`, `createdTime`,
  `durationSeconds`, `id`).
- **Missing values always sort last, in both `asc` and `desc`.** A job with no
  `startTime` yet (e.g. still `waiting`) is "not yet comparable", not "the
  oldest job" -- it never gets pulled to the front of a `desc` sort just
  because the field is absent. Same rule for `endTime`/`createdTime` (empty or
  absent) and `durationSeconds` (`None`, not `0` -- a genuine `0`-second job is
  a real value and sorts normally).
- **Deterministic tiebreak**: ties on the sort field -- including the entire
  missing-value group, and jobs that happen to share the exact same
  timestamp across projects -- break on `(project_alias, str(id))` ascending.
  The result never depends on which project's worker thread happened to
  finish first.
- `id` sorts numerically when the value coerces to a number, else falls back
  to string comparison (defensive only -- Queue API ids are numeric in
  practice).
- Single-project `job list` is unaffected in practice (its one page was
  already server-sorted); the fix only changes behavior once 2+ projects are
  queried together.

## `kbagent serve` permission enforcement (since v0.90.1)

`create_app` builds a `PermissionEngine` from the persisted `permissions`
policy of **the config dir `serve` resolves** (its own `--config-dir`, then --
since 0.91.0 -- an explicit root-level `kbagent --config-dir`, then
`KBAGENT_CONFIG_DIR`, then the local/global chain), and `kbagent serve`
forwards only the session FLAGS of the invocation on top. The three `/auth/*`
routes (`server/routers/auth.py`) and the `/merge-requests/*` routes declare
`Depends(require_permission(...))` themselves; since 0.99.0 every other route is
checked through one central table (below) -- see `docs/web-server.md` for the
endpoint shapes.

- **`kbagent --deny-writes serve` cannot start the server** -- do not
  recommend it. `serve` is classified `admin` in `permissions.py`, and
  `--deny-writes` appends `cli:write`, which spans write+destructive+admin, so
  the CLI callback blocks the `serve` command itself: `Error: Operation
  'serve' is blocked by the active permission policy.`, exit code 6, no
  uvicorn. `--deny-destructive` does start the server, and since 0.99.0 it
  blocks every destructive route (no `/auth/*` operation is destructive).
- **The reachable recipe is a persisted policy in the SERVED config dir.**
  Verified live:

  ```bash
  # in a real terminal: `permissions set` demands a typed confirmation code
  kbagent --config-dir /path/to/cfg permissions set \
      --mode allow --deny auth.register-projects
  kbagent serve --config-dir /path/to/cfg --port 8001
  # POST /auth/register-projects -> 403 {"error":{"code":"PERMISSION_DENIED"}}
  # GET  /auth/status            -> 200
  # GET  /auth/projects          -> 200 (401 SESSION_NOT_FOUND when no session)
  ```

  A `--mode deny` policy works too, but then `serve` (and the reads you want to
  keep) must be in its allow list, or the server will not start either.
- **A deny policy firewalls the WHOLE REST surface (since 0.99.0, #655).**
  Every route is classified in `server/route_permissions.py` and checked by
  one app-level dependency against the served config dir's policy, so
  `permissions set --mode deny --deny cli:write` now blocks `POST
  /storage/tables/{project}` exactly like it blocks `POST
  /auth/register-projects` -- HTTP 403, `error_code: PERMISSION_DENIED`, same
  code the CLI exits on. **On 0.98.0 and older only `/auth/*` (0.90.1+) and
  `/merge-requests/*` (0.94.0+) were checked**;
  on those versions every other write/destructive route executed unchecked, so
  do not rely on a deny policy to contain a `serve` you did not upgrade.
  Bootstrap paths (`/health/ping`, `/health/auth-info`, `/ui-config`, `/docs`,
  `/redoc`, `/openapi.json`, SPA shell) are never checked, by design.
  A `--scope organization` write is destructive-class over REST too, as on the
  CLI: `PUT /semantic-layer/scope/{context_id}` with `"scope": "organization"`,
  and `models` / `items/{kind}` / `import` / `promote` asking for (or
  inheriting from the target model) `organization` scope, plus `build` into an
  organization-scope model, answer 403 under `--deny-destructive`.
- **`GET /permissions/show` (since 0.99.0)** reports the EFFECTIVE policy --
  the persisted block already merged with the `--deny-*` flags the daemon was
  launched with. Read-only: there is no REST way to change the policy, so an
  agent cannot widen the firewall that constrains it. Reachable under any
  policy (`permissions.*` is always allowed), but still needs the bearer token.
- **`semantic-layer` item routes check the per-kind leaf key, like the CLI.**
  `POST /semantic-layer/items/{kind}` and `PUT` / `DELETE
  /semantic-layer/items/{kind}/{name}` check the parent key
  (`semantic-layer.add`) and the leaf key built from `{kind}`
  (`semantic-layer.add.metric`). A deny of a leaf key or of a leaf glob like
  `semantic-layer.add.*` applies over REST too. A `mode: deny` policy must
  allow both keys.
- Four registry keys back a serve-only surface with no CLI leaf command:
  `auth.projects` (the terminal equivalent is `auth register-projects`'s
  interactive picker), `merge-request.by-branch` (the CLI resolves it behind an
  omitted `--merge-request-id`) plus `ai.chat` and `workspace.sql-improve` (since 0.99.0 --
  the dashboard's Local AI tile and the SQL editor's "improve this query"
  helper; both are `write`, because both spawn a local CLI process on the host
  exactly like `agent prompt-improve`). All four are exempted from
  `scripts/check_command_sync.py`'s dead-key check via `SERVE_ONLY_OPERATIONS`
  in `permissions.py`; see CONTRIBUTING.md's command-sync gate section before
  adding another.
- A route with no entry in `ROUTE_OPERATIONS` is **refused** (403), not
  exempted. A released build cannot reach that path -- a test asserts the
  table matches the live app in both directions -- so seeing it means a route
  was added without classifying it.

## `serve` honors the root-level `--config-dir`

*(since 0.91.0)* `serve` is the only subcommand carrying a `--config-dir` of its own, so the
flag has two possible positions. The precedence is **most specific wins**,
matching what `kbagent repl` does with the root flags:

1. `kbagent serve --config-dir X` -> serves `X`.
2. `kbagent --config-dir Y serve` -> serves `Y`.
3. neither -> `KBAGENT_CONFIG_DIR`, then the `.kbagent` walk-up, then global.

Passing both is not an error and produces no warning -- rule 1 simply wins.
Only an *explicit* root flag is forwarded; an env-var / walk-up / global
resolution is left to the server, which lands on the same directory anyway.

- **On 0.90.1 and older, rule 2 did not exist** (issue #679) and nothing was
  printed about it: `kbagent --config-dir A serve` served whatever rule 3
  resolved instead, so `GET /projects` listed a
  different set of aliases than the caller named, and the `permissions` policy
  enforced on `/auth/*` came from that other directory too. If you are on
  <= 0.90.1, always pass `--config-dir` to `serve` itself.
- Quick check on any version: start the server and
  `curl -s -H "Authorization: Bearer $KBAGENT_SERVE_TOKEN" localhost:PORT/projects`
  -- if the aliases are not the ones in the directory you named, the flag was
  in the position your version ignores.

## `workspace load` now auto-CLONEs eligible tables instead of always COPYing

*(since 0.91.0, closes #687)* Before this, `workspace load` always sent a plain `copy` (the API's own
default when `loadType` is omitted) -- a 282 GB table load burned warehouse
credits for hours where `clone` is metadata-only and finishes in seconds.
kbagent now mirrors the server's `LoadTypeDecider` per table.

**Default behavior (no `--load-type`):** for each requested table, kbagent
decides `clone` or `copy` independently:

- **Clone-eligible** requires ALL of: same backend as the workspace
  (`snowflake` or `bigquery`), a full load (kbagent never sends filters on
  `workspace load`, so this is never the blocker in practice), no
  external-schema source bucket, and -- on BigQuery only -- the source
  bucket is not Analytics-Hub-linked. An alias-based clone additionally
  needs column-auto-sync ON and an unfiltered load.
- **Otherwise:** falls back to `copy`. The JSON result names the reason per
  table in `tables[].clone_ineligible_reason` -- read it before assuming a
  slow load was a bug; it may be an honest ineligibility (e.g. an
  external-schema bucket).
- `load_type_requested` is `"auto"` at the top level when `--load-type` was
  omitted, vs. the literal value when it was forced.

**`--load-type clone|copy|view` forces one type for every requested table.**
An explicit choice that is ineligible for some table **fails with the
server's HTTP 400 message** -- it never silently degrades to a different
type the way the auto-default does. `view` is a zero-storage read-only
view: on BigQuery any same-backend bucket qualifies; on Snowflake only an
external-schema bucket AND the project feature
`input-mapping-read-only-storage` qualify. *(since 1.4.3)* Exception: on a
`read_only: false` workspace Storage turns `view` into CLONE or COPY, the
result still says `load_type: view` and the 1 GiB guard does not run (see
"`workspace create --no-read-only`").

**Size guard on `copy`:** a table resolved (auto) or forced (`--load-type
copy`) to `copy` whose `dataSizeBytes` exceeds 1 GiB requires confirmation
-- an interactive TTY prompt in human mode, or `--force` in JSON /
non-interactive mode. Without one of those, the load is refused before it
starts; a huge copy never begins silently.

**`--timeout SECONDS` (default 300 for `workspace load`; every other
storage-job command keeps 60).** On a timeout, the error message changed:
it now says the storage job **continues running server-side and keeps
consuming warehouse resources**, includes the job id, and tells you how to
poll it (`GET /v2/storage/jobs/{id}`). `STORAGE_JOB_TIMEOUT` now maps to
**exit code 4** (network/retryable) instead of exit 1 -- a caller retrying
only on exit 4 now correctly retries this case.

**JSON result additions** (existing keys unchanged): `tables[]` gains
`table_id`, `load_type` (`clone` | `copy` | `view`), `data_size_bytes`, and
`clone_ineligible_reason`; the top level gains `load_type_requested`.

**Cheaper alternative for analytics-only access:** if all you need is to
query production data (no writes, no need for a workspace-local copy), a
project with the read-only input-mapping feature exposes production
directly to a workspace with `read_only: true` via the `KBC_<STACK>_<PROJECT>`
shared database -- `workspace query` runs against it with zero load and zero
extra storage. A workspace with `read_only: false` (`--no-read-only`, or a
limited token on a stack that enforces the workspace rules, or a custom-role
identity on any stack) cannot read it;
load the tables instead.
Reach for `workspace load` only when the workflow actually needs the data
materialized inside the workspace.

## `permissions set` now rejects unknown patterns instead of silently persisting them

*(since 0.91.0)* Before this fix (issue #688), `kbagent permissions set --allow/--deny PATTERN`
accepted any string with zero validation. A typo like `tool.admin` or
`stroage.upload-table` (missing the `-` in `storage`) was written straight to
`config.json` as a dead rule that would never match anything -- the failure
was silent, and the only way to notice was reading `permissions show` (or
`kbagent doctor`) after the fact.

- **Now validated up front, before the interactive confirmation.** Every
  `--allow`/`--deny` pattern must be one of: a `cli:*` category
  (`cli:read`/`cli:write`/`cli:destructive`/`cli:admin`), an exact operation
  name (an `OPERATION_REGISTRY` key, or a flag-escalated string like
  `"auth.logout --remove-projects"`), or a glob that matches at least one
  known operation. Anything else fails fast with `VALIDATION_ERROR`, exit 2 --
  `--json` lists every offending pattern (deduplicated) in
  `error.details.invalid_patterns`. Nothing is persisted, and the random-code
  confirmation prompt is never shown for a call that was going to fail
  anyway.
- **`permissions show` / `kbagent doctor` detection is generalized the same
  way.** Both used to flag only the retired `tool:*` namespace (see the MCP
  removal gotcha above); they now flag ANY persisted pattern matching zero
  known operations, so a policy written before this gate existed (or one
  edited directly in `config.json`) still reports its typos. On 0.x the `tool:`
  patterns keep their specific "MCP passthrough removed, see
  docs/mcp-migration.md" hint; every other dead pattern gets a generic
  "check for typos against `kbagent permissions list`" hint instead. A policy
  mixing both kinds shows both hints. *(updated 1.0.0)* 1.x gives every inert
  pattern, `tool:` included, the one generic hint: check for typos against
  `kbagent permissions list`, or use a `cli:*` category.
- **`PermissionEngine` itself stays lenient at evaluation time** -- a dead
  pattern already on disk is a silent no-op when the policy is enforced, not
  a crash. Only `permissions set` is strict; this preserves backward
  compatibility for a pre-existing policy that happens to carry a typo.
- **Version skew is a real rejection case, not just a typo.** A pattern
  naming an operation that only exists on a newer kbagent version (a command
  added after the running build was installed) is rejected the same as a
  typo -- it would be inert on this build anyway -- so upgrade first, then
  persist the pattern.
- **`doctor --json`'s `inert_permission_patterns` check carries
  `details.inert_since` only when at least one offending pattern is
  `tool:`-prefixed** (since 0.91.0) -- a purely typo'd policy (e.g.
  `stroage.upload-table`) omits the key entirely, so JSON consumers must not
  assume `inert_since` is always present on `status: "warn"`.
  *(updated 1.0.0)* 1.x removes the key: `doctor` has no `details.inert_since`,
  and `GET /permissions/show` has no `inert_since_version`.

## `keboola.mcp-server-tool` is now always excluded from sync; `ignoredComponents` is live

*(since 0.91.0)* `ALWAYS_IGNORED_COMPONENTS` (`constants.py`) now includes `keboola.mcp-server-tool`
alongside `keboola.sandboxes`. The Keboola MCP server auto-creates one empty
workspace-record config per project it touches (`configuration: {}`, name like
`mcp-workspace-<hex>`); those configs carry no configuration and are managed
through separate APIs, so `sync pull` no longer materializes them and
`sync diff` / `sync push` no longer see them.

The manifest field `ignoredComponents` (`.keboola/manifest.json`) was declared
but dead before this change -- it is now **live**: components listed there are
unioned with `ALWAYS_IGNORED_COMPONENTS` and excluded from `sync pull`,
`sync diff`, and `sync push` (push builds on diff), letting a repo exclude
volatile components without waiting for an upstream kbagent release.

```json
{
  "ignoredComponents": ["keboola.some-noisy-component"]
}
```

- **`pull` cleans up stale entries for a newly-ignored component**: the next
  `sync pull` drops the manifest entry and removes the local directory,
  reported with pull action `"ignored"` -- a distinct action from `"removed"`
  (which means the config was genuinely deleted on remote). Do not conflate
  the two when reading pull output.
- **The delete-dir-then-push trap is closed for ignored components.** Because
  `sync diff` also filters the LOCAL side by the ignored set, a stale manifest
  entry for an ignored component can never classify as `DELETED` -- so
  hand-deleting the directory of e.g. a `keboola.mcp-server-tool` config and
  running `sync push` is now a no-op for that config instead of an accidental
  production delete.
- **On kbagent <= 0.90.1 the trap is still armed.** `keboola.mcp-server-tool`
  configs were tracked like any other config, so deleting the local directory
  and pushing DELETED the config in production. If you are stuck on an older
  version, do not delete-dir-then-push a `keboola.mcp-server-tool` (or any
  MCP-workspace) directory -- upgrade instead.

## `kai` / `docs query` / `component` / `config new` now honor the `project use` pin

*(since 0.93.0, closes #684)* These commands take an optional `--project`: the whole `kai` group,
`docs query`, `component detail`, `component list --query`, `config examples`,
and `config new` (scaffold mode). Before 0.93.0, they resolved an omitted
`--project` to the **first registered project**. They ignored the pin from
`kbagent project use`. With two or more projects registered, the command acted
on the wrong project and reported no warning.

An omitted `--project` now resolves through the same cascade as every other
single-project command:

1. explicit `--project`
2. `KBAGENT_PROJECT` env var
3. the `project use` pin
4. the sole registered project

- **New failure mode**: several projects and no pin now fail with
  `CONFIG_ERROR` (exit 5). The message names the three fixes. Before, the
  command silently used the first registered project.
- **On 0.90.1 and older**: pass `--project` explicitly whenever the pinned
  project is not the first row of `project list`.
- The fix also covers `kbagent serve`: the `/kai/*` routes, `POST /documentation/query`,
  and `GET /components?query=...` resolved the project the same wrong way.

## Usage telemetry: one `ext.keboola.cli.` event per command (opt-out with an env var)

*(since 0.93.0)* Every CLI command, every REPL line, and every **mutating** `kbagent serve`
request posts one best-effort usage event to the **acting project's own** Storage events
(`POST /v2/storage/events`), the same mechanism the original Keboola Go CLI uses.
Connection stores it as `ext.keboola.cli.` (CLI/REPL) or `ext.keboola.cli.serve` (serve).
It carries the command name, the outcome, and the duration -- never argument values.

- **It shows up in the project's own event log.** An agent auditing a project's events
  sees one `ext.keboola.cli.` entry per kbagent command. That is expected, not a stray write.
- **The event body also carries the kbagent version** *(since 0.93.2)*: `params.cliContext.userAgent`
  holds the `keboola-cli/<version> (<os>; <arch>; <impl> <pyver>)` User-Agent, and
  `params.cliContext.conversationId` holds the conversation id when one is set
  (`KBAGENT_CONVERSATION_ID` / `--conversation-id`; over `serve` the request's `X-Conversation-ID`).
  A usage report reads `userAgent` to segment by version. `conversationId` is whatever set
  `KBAGENT_CONVERSATION_ID`: an external agent harness, or `kbagent serve` itself, which generates a
  `serve-<timestamp>-<hex>` id and exports it to its child processes. So a `serve-`-prefixed id marks
  a serve session, not an external agent -- read the id's shape, not its mere presence, to split agent
  from human. Neither field holds argument values.
- **Over `serve`, only mutating requests are logged.** A read (GET) posts nothing -- UI
  polling would otherwise write hundreds of events an hour into the project's event log.
  The CLI still logs reads, where volume is one event per invocation.
- **It is best-effort and bounded.** The POST runs as a single attempt with a short timeout
  and no retry, so a blocked or unreachable events endpoint fails fast. It never changes a
  command's exit code, and it costs at most that one short timeout, once, never a retry loop.
- **Local-only commands never post.** `context`, `changelog` and `version` do no Storage work,
  so they never do a telemetry POST -- an offline `kbagent context` stays instant.
- **Opt-out**: set `KBAGENT_DISABLE_TELEMETRY=1` or `DO_NOT_TRACK=1`. Advise this for a
  restricted / air-gapped network, or whenever the extra event is unwanted.
- It fires only when the invocation resolves a project token and stack. A command with no
  registered project (fresh install, `init`, `auth login`) posts nothing.
- **A session (`auth login`) project is covered too, but telemetry never refreshes a
  token.** It posts the event with the session's current access token when that token is
  already fresh, and skips only the rare moment when the on-disk token is stale and only a
  refresh would make it usable. That refresh (a network call plus a cross-process lease
  wait) would run outside the event's short timeout, so telemetry never triggers it.
- **`auth status` exit 3 is recorded as an expected outcome, not a failure.** Exit 3 means
  signed out or no session, which the command's own help documents as normal. The event
  reads `type=info`, so a consumer never counts a routine signed-out check as an error. Keep
  this list aligned when another command documents a non-zero exit as an expected result.


## `merge-request` group: arming auto-merge IS a production merge

*(since 0.94.0, DMD-1900)*

`kbagent merge-request` (alias `mr`) merges a dev branch into production with review
(non-SOX "Branches 2.0", project feature `branches-merge-requests`). Full playbook:
`merge-request-workflow.md`. The parts that bite:

- **Destructive is a property of the COMMAND -- never of a flag or of the MR's state.**
  `request-review`, `approve`, `resolve`, `merge` and `auto-merge` are always destructive: each
  moves a merge request toward or into production (on the non-SOX default of 0 approvals,
  `request-review` lands the MR directly in `approved`; the last `approve` is what a merge waits
  for; `resolve` removes a merge blocker). `create`, `update`, `request-changes` are writes. So a
  policy is evaluated from the command name alone, before any network call, and
  `--deny-destructive` yields an agent that can observe and shape merge requests but never move
  one. Nothing about `--deny-destructive` depends on whether an MR happens to be armed.
- **Auto-merge is its own command, not a flag.** `merge-request auto-merge --strategy
  immediately|scheduled` arms a backend scheduler that runs every `approved` MR through the same
  merge processor `merge` uses -- on its own, retrying every tick, `merge` never called, the
  arming call answering 200 with nothing to say so. A delayed production merge, hence destructive
  and a consciously separate step (prompts in human mode). `--strategy none` disarms and rides
  the same command, same class -- a caller who could not arm never needs to disarm. `create` and
  `update` no longer take `--auto-merge-strategy`; a Typer "no such option" is the answer.
- **Every destructive command under `--json` needs `--merge-request-id` or `--branch`**, checked
  before anything is resolved. Every destructive kbagent command either prompts or is told its
  target; `--json` has no prompt. In human mode the active-branch fallback stays; `merge` and
  arming prompt, the other destructive commands do not (they warn afterwards when the MR turns
  out to be armed, read off the write's own result).
- **Targets are implicit everywhere else**: omit the id and the command uses the merge request
  OF the active branch (`branch use`). Both `--merge-request-id` and `--branch` at once -> exit 2.
- **`FEATURE_NOT_ENABLED` (exit 5) comes from reads too** -- from any command whose target was
  resolved implicitly on a project without the feature (the resolver runs the feature check when
  the branch has no MR). Two wordings: the feature is missing vs. the project is SOX
  (`protected-default-branch`), which kbagent does not support -- do not tell a SOX project to
  "enable the feature".
- **A scoped Storage token gets `ACCESS_DENIED` on everything but `list`** -- the
  detail/conflicts endpoints require an admin identity.
- **On a 0-approval project** (the non-SOX default): `merge` works straight from
  `development`; `request-review` lands directly in `approved`; `approve` answers 422 in every
  state. Requesting review with no reviewers selected emails EVERY project member.
- **There is no `close`.** `request-changes` by the creator is the UI's cancel; the MR stays in
  `development`. The `closed`/`rejected` derived states depend on reviewer status a 0-approval
  project never populates -- the same blind spot the web UI has (DMD-1988).
- **The change log is empty until the MR is sent for review** (backend behaviour); "what will
  this merge" is unavailable in `development`.
- **`detail` shows the storage changes of the source branch** (since 1.4.7). For an open MR it
  reads `GET /v2/storage/branch/{id}/changes/tables` into `storage_changes`: `counts` and
  `tables` (at most 20 ids per type) keyed by the backend's change type (`new`, `modified`,
  `deleted`, `removedInProduction`, unknown types kept by name), `tables_tracked_since`, and
  `warnings[]` (`TABLE_REMOVED_IN_PRODUCTION`, `TABLE_DELETED_IN_BRANCH`, `BRANCH_NOT_TRACKED`).
  Warning only: `mergeable`, `merge_blockers` and `merge` ignore it, and a merge never changes
  production storage. `removedInProduction` = the branch pulled the table and production has
  deleted it since, so the merged configurations will not find it: create the table in
  production first. `deleted` = deleted in the branch; the merge does not delete it in production.
  A failed read (403, 404 on an older stack, network) gives `available: false` with
  `unavailable_reason`, never an error. A terminal MR has `storage_changes: null` (not read). A
  branch created before tracking has `tables_tracked_since: null` and reports no removed tables.
  A stack whose response has no `tablesTrackedSince` key gives `tracked: null` and no warning.
  A project without branched storage (`storage-branches`) gets `available: false` with
  `unavailable_reason: "Storage Changes apply only to projects with branched storage."` (the
  endpoint's 400 `storage.tables.changesRequireBranchedStorage`) and no section in human mode.
  Human mode only: a `Next:` line that recommends `merge-request merge` starts with the
  removed-in-production warnings; under `--json` read `storage_changes.warnings` yourself.
  Every other human `Next:` line that recommends the merge starts with them too (since 1.4.8):
  `conflicts` with none left, `resolve`, and `create`, `update`, `request-review`, `approve`,
  `request-changes` and `auto-merge` when they list `merge-request merge`. A failed read prints
  `Storage changes: unavailable (...)` before that line and does not change the exit code. Their
  `--json` output has no `storage_changes` and makes no extra call: run `detail` before a merge.
- **`--reviewer-id` REPLACES the reviewer set** (never appends); `--description ""` /
  `--external-id ""` CLEAR on update; `update` with no fields is exit 2.
- **`diff --output FILE` writes all five keys** (`name`, `description` as explicit `null`,
  `isDisabled`, `configuration`, `rows`). Rebase REPLACES: `resolve --resolved` refuses a body
  missing any of them (a defaulted `isDisabled` would silently re-enable a disabled config).
  Edit values, never delete keys. A side that deleted the config wholesale is reported as a
  sentence recommending the `--take`, not as an empty table. No `--all`.
- **The source branch is deleted asynchronously** after a merge ("is being deleted", never
  "is deleted"); `merge` itself blocks up to 10 minutes, no `--wait`/`--timeout`. A timeout
  (`STORAGE_JOB_TIMEOUT`, exit 4) or `MR_NOT_READY_TO_MERGE` is reported **retryable** even
  though a merge is not idempotent -- accepted on purpose: the merge job keeps running
  server-side and the project-wide merge lock makes a premature retry answer
  `MR_NOT_READY_TO_MERGE` rather than start a second merge, so the retry is harmless. Wait
  and re-check with `merge-request detail` (state `in_merge` -> `merged`) before retrying.
  A retry after the merge finished answers `status: "already_merged"`, exit 0 (since 0.100.0).
  `MR_NOT_READY_TO_MERGE` is **not** retryable (and the message asks for the approvals) when the
  merge request still needs approvals: the re-read MR is `in_review` or lists an `approvals`
  blocker, or Connection says "has X of Y required approvals" (since 1.4.3).
  A retry while the merge job still runs answers `MR_MERGE_RUNNING` (exit 4, not retryable,
  `details.state: "in_merge"`) instead of `MR_NOT_READY_TO_MERGE` (exit 1): no second merge is
  started and no local cleanup runs -- the merge can still fail. Poll `detail`, do not merge
  again (since 1.4.2).
- **`merge_blockers` from the server are unioned with the live conflicts** (since 1.4.2). When
  Connection serializes `mergeBlockers` (DMD-1988), `detail` keeps every name in that list, unknown
  kinds included, and adds `conflicts` when its live conflicts list is non-empty. Before, the
  server list was taken as is, so an MR whose list was empty but which had live conflicts
  read `mergeable: true`. Any blocker, known or not, makes `mergeable` false.
- **Every result may carry `warnings[]`** (post-merge cleanup failure, a dropped
  `--change-description` on a delete resolution). A truncated conflict list inside
  `MR_MERGE_CONFLICT` carries `details.api_error_params_truncated: true` -- run `conflicts`.
- **A failed merge call is read back** (since 1.4.3). After a 5xx, a read/write timeout or a
  connection lost after sending, `merge` reads the MR once and never repeats the PUT:
  `in_merge` is `MR_MERGE_RUNNING` (exit 4), `published` is `already_merged` (exit 0, cleanup
  runs), anything else keeps the error with `details.outcome_unknown` -- check `detail` before
  merging again. A lost connection was `INTERNAL_ERROR` (exit 1), now `CONNECTION_ERROR` (exit 4).
  A 409 without a code and conflicts is `MR_MERGE_CONFLICT` only if the live list has conflicts
  or cannot be read, else `MR_NOT_READY_TO_MERGE`. `derived_state` is `unknown` for a raw
  state kbagent does not know.
- **`allowed_actions` are feature-blind in `list`, feature-aware in `detail`**: on a project
  where the feature was later switched off, list rows still recommend writes that fail
  `FEATURE_NOT_ENABLED` (state-derived; Layer 2 declined the per-list GET). `detail` carries
  `feature_enabled` and its hint respects it. Server-side fix is DMD-1988.
- **`cleanup_skipped: true` on a merge result** means the source branch id could not be read and
  the local active-branch reset / sync unlink did NOT run (`branch_from_id_raw` echoes the value).
  Key on the flag; recover with `kbagent branch reset` + `kbagent sync branch-unlink`.
- **`branch merge` is deprecated on 0.x** (still works, carries `deprecation` in `--json`): it
  only builds a UI URL and resets the active branch. *(updated 1.0.0)* 1.0.0 removes it: use
  `merge-request` or the Keboola UI.

## `sync pull` no longer deletes a re-created config or a locally edited directory (#792)

*(since 0.96.1)* Two data-loss paths in pull's stale-entry sweep (the step that
drops manifest entries whose config is gone from the remote) are closed:

- **Remote delete + re-create under the same name.** Before, the new config was
  written into the old config's directory and the sweep then deleted that same
  directory; the next `sync push` DELETEd the live new config. Now the new
  config lands in a suffixed directory (`<name>-<config id prefix>`), the old
  one is removed, and the manifest matches disk. The next pull renames the
  directory back to the plain name.
- **Remote delete + local edit.** Before, plain pull and `pull --force` deleted
  the edited directory silently. Now plain pull **keeps** it (manifest entry
  kept, pull action `skipped`, reason `locally modified, deleted on remote`);
  `pull --force` aborts with `SYNC_CONFLICT` and the conflict carries
  `reason: "deleted on remote"`. Only `pull --theirs` still deletes it (remote
  wins). "Edited" covers `_config.yml`, companion files (`transform.sql`,
  `code.py`, `_description.md`, ...) and row files. A kept directory is still
  tracked, but `sync push` does not re-create it (it is `remote_deleted`, see
  the next entry) -- delete the directory if the remote delete was intended.

## `sync push` deletes only with `--force` and never re-creates a config deleted on the remote (#792)

*(since 0.96.1)* Two changes to what `sync push` sends:

- **Deletions need `--force`.** Before, push deleted a remote config or row as
  soon as its local files were gone, with or without `--force`, although the
  `--force` help said it allows the deletion. Now a plain push deletes nothing.
  It lists each held-back deletion under `skipped_deletions`, with
  `skipped_deletions_reason`, also in `--dry-run`. The `--dry-run`
  `summary.deleted` counts only the deletions push would apply. `push --force`
  deletes as before. A script that deletes by removing a directory must add
  `--force`.
- **No silent re-create.** Before, a config or row deleted on the remote by
  someone else was created again under a new id by the next push, with no
  notice. Now `sync diff` reports it as `remote_deleted` (human: `- REMOTE
  DELETED`, `summary.remote_deleted`), push skips it and reports `skipped` with
  `skipped_reason`, and `sync pull` removes the local copy (or keeps a locally
  edited one, see the previous entry). Configs never fetched from the target
  are still created: a `sync clone` copy, a promote push from `main/`, a
  hand-written placeholder entry.
- `skipped` / `skipped_reason` now appear in every push result (`pushed`,
  `dry_run`), not only in `no_changes`.
- **To keep a config someone deleted on the remote**, restore it with
  `kbagent config restore` (a config deleted once is in the trash, and the
  restored config keeps its id, so the next diff matches it again). This also covers a dev
  copy that a promote push created and someone then deleted in the branch.
- **Pipelines.** The `kbagent-promotion-pipeline` workflows now pass `--force`
  in the validate dry-run and in the push, so a config deleted in the source is
  deleted in the destination. A pipeline generated earlier needs `--force` in
  both steps. The `kbagent-cicd-migration` push passes `--force` only when its
  `allow_delete` input is set.
- **`sync clone` re-runs.** A target directory written by an older kbagent
  whose first clone run failed part-way can report the configs it never
  created as `remote_deleted`. Delete that target directory and run the clone
  again.

## `sync` and a file that carries a config id but has no manifest entry (#792)

*(since 0.99.0, #792)* A `_config.yml` whose `_keboola.config_id` exists on the
target branch, but that has no manifest entry, is *adopted*: `sync diff`
compares it with that remote config, and `sync push` never creates a
duplicate of it. Examples: a `config new --push --output-dir` scaffold, a tree
whose manifest was lost or written again, a `main/` file that
`sync pull --branch` left behind. Such a file has no sync baseline.

- **No baseline: a difference is a `conflict`.** Before, diff read every
  difference as a local edit (`modified`), so `sync push` overwrote an edit
  made in the UI after the file was written. Now diff reports `conflict`, and
  push skips it (`skipped`, `skipped_reason`). Two files that carry the same id
  are both a `conflict`. Before, push sent both and the last one won.
- **A `config new --push --output-dir` scaffold records its baseline** in
  `_keboola.base_config_hash`: the created config as the API returned it. Its
  diff is 3-way: an edit of the scaffold is `modified` and push applies it, an
  edit in the UI is `remote_modified`, an edit on both sides is a `conflict`.
  After the first push the manifest holds the baseline, and push removes the
  key from the file. A scaffold written by an older kbagent has no key, so a
  difference from the remote is a `conflict`.
- **Pull keeps an adopted file with local changes.** Before, pull treated the
  file as a new config and overwrote it with no message. Now plain pull and
  `pull --force` keep the file, and report it as `skipped` with reason
  `locally modified, not tracked in the manifest`. The file stays untracked.
  "Local changes" means a difference from `_keboola.base_config_hash`, or,
  when the file has no such key, any difference from the remote. A scaffold
  with no local changes gets the remote version, as before.
- **To resolve such a `conflict`:** keep a copy of the local edit if you need
  it, run `kbagent sync pull --project P --theirs` (the remote wins and the file becomes
  tracked), apply the edit again, and push.
- Pull protects only a file in the directory where pull writes that config. A
  file with the same config id in another directory stays a separate copy
  after the pull, and push creates it as a new config (fork by copy, #482).

## A config directory moved by hand keeps its config id (#792)

*(since 1.0.0)* Before, a hand move (`mv`, `git mv`) of a tracked config
directory read as a deleted config plus a new one: `sync push` created a copy
with a new id, and `sync push --force` also deleted the original (job history,
schedules and flow references were lost). Now a tracked config whose directory
is gone, and whose `_keboola.config_id` and `_keboola.component_id` exactly ONE
untracked directory of the same branch tree carries, is a **move**:

- `sync diff` lists it under `moves[]` (`component_id`, `config_id`,
  `branch_id`, `moved_from`, `moved_to`; `summary.moved` counts them). The
  content is compared as usual, so a moved and edited config is `modified`
  (or `conflict` / `remote_modified` / `remote_deleted`), and that change
  carries `moved_from` / `moved_to`. A pure move is no change.
- `sync push` creates and deletes nothing for it, also with `--force`, and
  records the new path in the manifest -- also when nothing else changed
  (`status: no_changes` with `moves[]`). `--dry-run` and `sync diff` change
  nothing on disk. Rows move with their config. A promoted dev copy that
  shares the directory (`sync push --branch <dev>` from `main/`) moves too
  and keeps its id.
- `sync pull` pulls into the moved directory (`details[]` action `moved`) and
  then renames it to the name of the config (action `renamed`), as for any
  directory whose name differs from the config name. To change the directory
  name for good, use `kbagent config rename --project P --component-id C --config-id ID --name NAME --directory DIR`.
- `sync status` lists it under `moves[]` instead of a deleted plus an added
  config.
- The component is read from the file, not from the directory: a directory
  moved into another component's folder is a move too, and the next pull
  moves it back.
- **Ambiguous move.** When the original directory is gone and two or more
  directories carry its id (`mv A B; cp -r B C`), diff reports a `conflict`
  with `ambiguous_move: true` and `candidates[]` (also `ambiguous_moves[]`).
  Push creates and deletes nothing for it, also with `--force`; pull writes
  none of the directories and reports it `skipped`. Keep one directory, and
  remove the others or remove their `_keboola.config_id` (then they are new
  configs).
- **Swaps, rotations and symlinks are held, not resolved.** When a tracked
  directory's `_config.yml` carries the id of ANOTHER tracked config of the
  same component (two directories swapped, B moved away and A moved into B,
  a symlink to another config's directory), diff reports a `conflict` with
  `identity_conflict: true` for every config involved (also
  `identity_conflicts[]`: the configs, the directories, the hint). Push
  creates, updates and deletes nothing for them, also with `--force`; pull
  writes none of their directories (also with `--theirs`); nothing about
  them is saved, so the manifest and any promoted dev copy stay as they
  were. Move the directories back (the next diff is clean again), or use
  `config rename --directory`. A symlinked directory is never a move target.
- `config rename --directory` renames the directory of the entry of the
  target branch only. When the sync tree tracks the config on another branch
  only, the local tree is not changed and `--json` says so in
  `sync_skipped`.
- Not a move: the original directory still exists (a copy is a new config,
  fork by copy, as before; also when only its `_config.yml` was removed), the
  original `_config.yml` is there but is not valid YAML, or the component is
  ignored.

## `sync push` encrypts every secret before its first write (#792)

*(since 0.99.0, #792)* Before, push encrypted the `#` secrets of each config
just before its own write. An `ENCRYPTION_FAILED` on a later config stopped
the push after earlier configs were created or updated, and the manifest did
not record them. The retry then created those configs again.

- Now push encrypts the secrets of every config and row that it writes before
  the first write, one Encryption API call per component. An
  `ENCRYPTION_FAILED` stops the push before anything reaches the remote, and
  the error message ends with `Nothing was pushed.` The remote, the manifest
  and the local files do not change. Fix the cause and run the same push
  again.
- With `--allow-plaintext-on-encrypt-failure` nothing changes: push does not
  encrypt in advance, and a failed encryption writes plaintext with a warning.
- `--dry-run` calls no Encryption API, as before.

## `sync` can sync shared SQL workspaces, opt-in per tree (CLI-25)

*(since 0.96.1)* `keboola.sandboxes` is no longer skipped when the manifest sets
`"syncWorkspaces": true` (`sync init --with-workspaces`, or
`sync init --adopt-existing --with-workspaces` for an existing tree). Without
the key nothing changes. Full rules: `sync-workflow.md` > "Shared SQL
workspaces".

- **Only shared SQL workspaces.** A `keboola.sandboxes` config with no
  `parameters.id` and `runtime.shared: true`. Python/R workspaces and legacy
  SQL sandboxes carry `parameters.id` and stay skipped. `keboola.mcp-server-tool`
  stays ignored. An `ignoredComponents` entry for `keboola.sandboxes` wins.
- **Config only.** Push writes the Storage configuration, never a job, a SQL
  editor session or a table load. A `parameters.backendSize` change gets a
  `workspace_backend_size` warning: an open session keeps its old size.
- **A delete is not only a config delete.** `push --force` deletes the
  workspace's SQL editor sessions (every user's, in the push branch) before the
  config, and that drops their backend workspaces, which `config restore` does
  not bring back. Check `push --dry-run --force` first: its `workspace_sessions`
  warnings list the session ids. If the sessions cannot be listed or deleted,
  the config stays. A plain push deletes neither: the workspace is listed under
  `skipped_deletions`, like any other deletion, and `skipped_deletions_reason`
  says that `--force` also deletes the sessions.
- **`sync clone`** adds a `workspace_input_tables_missing` warning per cloned
  workspace whose input tables do not exist in the target (clone creates
  buckets, never tables).
- **`sync push --force` is destructive-class** (operation `sync.push --force`
  in `permissions list`): a policy denying `cli:destructive`, or
  `--deny-destructive`, blocks it, while a plain `sync push` stays write-class.
  An allow-list that names only `sync.push` now blocks `sync push --force`
  too (also in trees without `syncWorkspaces`): add
  `--allow "sync.push --force"` or a glob such as `sync.*`. The same applies to
  a default-allow policy that denies `cli:write` and allows `sync.push`.
- **Removing the key** makes the next `sync pull` drop the workspace entries
  with action `ignored`, except a workspace edited locally and not pushed: pull
  (also `--force`) keeps it and reports it as `skipped`; only `--theirs`
  deletes it. A `kbc` manifest save removes the key too (`kbc` writes back only
  the keys it knows).

## Metastore no longer requires a master token for reads (PSGO-282)

*(since 0.97.0)* Every `semantic-layer` read (`show`, `model list`,
`search-context`, `get-context`, `validate`, `diff`, `scope get`, `scope
request-list`) works with any valid, non-disabled, non-expired Storage token --
programmatic (`kbc_at_*`/`kbc_pat_*`) included. Before this, the metastore
rejected every non-master token with an opaque 401 `"Failed to create
project scope"` on every single endpoint, including plain reads (#711); a
valid non-master token used to get reclassified client-side to
`MISSING_MASTER_TOKEN` (0.92.0+, #717) because there was no other way to
succeed. That reclassification still fires, but now only on a genuine
authorization failure:

- **Writes still need a project-admin token.** `add`/`edit`/`remove`/
  `import`/`promote`/`build`/`scope add|remove|set`/`scope request-create`
  all require the token's Storage `Admin.Role` to be `admin` -- a master
  token qualifies, and so does any other project-admin user's token. A
  non-admin token gets 403 (or `MISSING_MASTER_TOKEN` if the install is still
  on the old reclassification path) on the write, never on a preceding read.
- **Do not pre-flight `isMasterToken` before a read.** That workaround
  predates the fix and now rejects tokens the server happily accepts --
  drop it if you see it in older automation.
- **401 body is honest now.** The metastore relays the Storage API's real
  error message instead of the generic "Failed to create project scope",
  so an actually-invalid/expired token surfaces as such rather than looking
  like a master-token gate.

## Metastore `scope` / `--target-project` / `scope set --scope organization` (PSGO-140)

*(since 0.97.0)* `model create` / `add <kind>` gained `--scope
project|organization|targeted` + `--target-project ALIAS|ID ...`, and a new
`semantic-layer scope <get|add|remove|set|request-create|request-delete|request-list>`
(*(updated 1.0.0)* 1.x renames `request-delete` to `request-cancel`)
sub-app (also `GET/PUT /semantic-layer/scope/...` over `kbagent serve`). See
[metastore-scope-workflow.md](metastore-scope-workflow.md) for worked
examples. Surprises worth knowing before you touch this:

- **kbagent never sends `schemaVersion` on create.** The metastore stores
  the version it resolved for the item, and checks a later elevation (`PATCH
  {"scope":"organization"}`, the elevation request) against that STORED
  version. Every `semantic-*` schema supports only `scope=project` at `1.0.0`
  (later schema versions add `organization`/`targeted`), so pinning `1.0.0` on a plain
  create would make the item impossible to elevate later. With the key
  omitted, the server uses the stack's default schema (`1.1.0` or later where
  the PSGO-140 migrations ran). An update (`PUT`, or since 1.4.0 the `PATCH` of `edit`) never changes the stored version.
- **`--scope` omitted means "inherit" for child items.** `add
  metric|dataset|relationship|constraint|glossary` take their model's scope
  (and, for `targeted`, its target projects) when `--scope` is not given;
  `model create` defaults to `project`. Pass `--scope` to override. Without
  this an org-level model would show up in consumer projects with no
  datasets or metrics. An INHERITED `organization` scope is gated exactly like
  a typed `--scope organization` (`--deny-destructive` blocks it), and a
  project-admin token that is not an org admin gets a 403 on it, with a hint
  to pass `--scope project`.
- **`import`, `promote` and `build --model` follow the same rule (since 0.98.0).**
  Their NEW items take the target model's scope and target projects, with the
  same permission gate. Before, they always created `project` items: an
  import into a `targeted` or `organization` model gave items that no other
  project could see. Items they overwrite keep their own scope. `import` and
  `promote` take `--scope` / `--target-project` to override the inherited
  scope, like `add <kind>`: a project-admin token that is not an org admin
  passes `--scope project` under an `organization` model, or every new item
  fails with a 403 (listed under `failed`; since 0.98.0 the command exits 1,
  on 0.97.0 and older it exited 0).
- **Item names are unique per project, not per model (since 0.98.0, message).**
  The metastore keeps names unique per object type across ALL models of a
  project (and across the organization at `organization` scope). A second
  model in the same project cannot reuse an item name: `ALREADY_EXISTS` now
  says "in this project" (it used to say "in the target model"). To copy a
  model within a project, delete the old one first, or rename the items.
- **An item stored at schema version `1.0.0` cannot be elevated (since 0.98.0,
  message).** Items created before 0.97.0 pinned `1.0.0`. `scope
  request-create` and `scope set --scope organization` on them fail with
  "scope not supported"; the error now names the stored version and the fix:
  `export`, `model delete`, `model create`, `import`. A `project` item also
  cannot become `targeted` (grants exist only on items created `targeted`),
  so the same steps apply to share it with chosen projects.
- **`add glossary` needs `--definition` (since 0.98.0).** Every
  `semantic-glossary` schema requires `definition`. Without it the metastore
  answered a bare 422 "Validation failed"; now it is a usage error (exit 2).
- **`--target-project` takes an alias or a numeric project ID** (repeated
  once per project), so the target need not be registered in kbagent. An alias
  must be on the owner project's stack (a project ID only means the same
  project on its own stack; a bare ID cannot be checked and is trusted).
  `--target-project` without `--scope targeted`, an unknown alias, or a bad
  `--scope`/`--type` value exits 2 -- never a traceback or a silent ignore.
- **`scope set --target-project` is a REPLACE on the wire; `scope add|remove`
  are a client-side merge.** The underlying `PUT .../target-projects` replaces
  the *whole* list (an empty array clears every grant); add/remove read the
  current grants, apply the delta and PUT the result -- **not atomic** against
  a concurrent grant change (last write wins). The server returns
  `meta.targetProjectIds` only to the OWNING project, so add/remove from any
  other project (an org admin elsewhere) is refused with exit 2 instead of
  silently replacing every grant -- use `scope set --target-project` there.
- **Creating directly at `--scope organization` needs the organization-admin
  ROLE**, the same role `scope set --scope organization` needs -- a normal
  project token gets `ACCESS_DENIED` (403) on both. `--scope targeted` needs a
  project-admin token (the same gate as every write).
- **Elevation is one-way, so `--scope organization` is destructive-class.**
  There is no downgrade endpoint: the only way "back" is deleting and
  re-creating the item as project-scoped (losing its revision history). The
  permission engine escalates `--scope organization` on `scope set`, `model
  create` and every `add <kind>` (`FLAG_ESCALATIONS`), so `--deny-destructive`
  blocks them, `scope set --scope organization --dry-run` included (same
  as `sync push --force`).
- **Elevating items created by an older kbagent can fail.** Those were created
  pinned to `schemaVersion 1.0.0`, which supports only `project`, and the
  server checks elevation against the STORED version, so `scope set --scope
  organization` / `scope request-create` fail with a scope-not-supported error
  until the metastore's schema sweep moves the item to the default version.
  *Read from the server source, not yet verified on a live stack.*
- **A 403 vs a 404 on a scope call encodes something deliberate.** The
  metastore returns 404 (not 403) when the caller cannot see the object at
  all -- not its owner, not a granted project, not viewing an
  organization-scoped object -- so a 403 never leaks "an object owned by
  some other project exists." Do not collapse the two when surfacing errors.
- **`edit`, `import --overwrite` and `promote` update in place** (`edit` a
  `PATCH` of the changed keys since 1.4.0, the other two a `PUT`). The
  item keeps its id, scope, grants and pending elevation request. They used to
  DELETE+POST, which reset an organization/targeted item to `project` scope
  (`import --overwrite`, `promote`) or could lose the item when the re-create
  was refused (`edit`). A refused write changes nothing. Note that `promote`'s
  diff compares `attributes` only, so a scope difference between source and
  target is neither shown nor copied.
- **No bulk-elevate.** There is no "promote every object in this project"
  endpoint -- each item needs its own `request-create` + `set --scope
  organization` call. Never loop this over a whole project's objects without
  the user having named which ones should become org-wide.

## Headless GitOps / CI deploy pipelines: known pitfalls

*(since 1.0.0)* A customer running `sync` unattended in a deploy pipeline on
0.100.4 hit a set of pitfalls; each is listed with the versions it affects, the
workaround and its fix in
[gitops-cicd-workflow.md](gitops-cicd-workflow.md). All were observed on
0.100.4. Fixed in 1.0.0: the unparseable and unknown-key `_config.yml` cases
(#941), `branch create` on `__env__` (#940), `add-column` (#939), deleting the
last config of a dev-branch tree (#938) and creating a data app in a dev branch
(#943); `flow schedule`, the dry-run shapes and the optional keys are not
changed. The ones that lose or hide work:

- A `_config.yml` that does not parse is skipped with only a stderr warning
  (exit 0); a tracked one counts as deleted and `sync push --force` deletes the
  remote config. Parse every file before the push (fix: #941).
- `sync push` drops every top-level key it does not know (flow `phases:` /
  `tasks:`, `runtime:`, a `config new` `storage:` block) -- put them under
  `_configuration_extra:` or top-level `input:` / `output:` (fix: #941).
- `flow schedule` exits 0 with `activated: false` when activation is refused;
  `sync push` never activates a schedule.
- `branch create --project __env__` exits 5 although it created the branch;
  check `branch list` before a retry (fix: #940).
- `storage add-column` returns before the asynchronous column job finished, and
  a failed job reported success (fix: #939).
- `sync push --dry-run` has two result shapes (`dry_run` / `no_changes`), and
  most list keys appear only when not empty.

## A partial failure is no longer reported as success

*(since 0.98.0, closes #745)* A command that keeps going after one item fails
used to print a green `Success:` line and exit **0**, with the failures only as
warnings below it. A `sync clone` where every config failed reported
`Success ... 0 created` and exit 0. A script could not tell a clean run from a
total failure by the exit code.

Now, when at least one item failed:

- the exit code is **1** (the convention `storage delete-table`,
  `storage file-tag` and `storage describe-migrate` already used);
- commands that used to print a green `Success:` headline (`sync push`,
  `sync clone`, `storage describe-batch`, `storage describe-migrate`,
  `flow schedule-remove`) now print `Failed:` and the failed count instead, for
  example `Failed: Pushed: 3 created, 0 updated, 0 deleted, 1 failed`. The
  other commands keep their output: `org setup`, `project refresh`,
  `project invite --from-csv` (`--file` since 1.0.0), `workspace gc` and the `semantic-layer`
  commands list the failed items in a table or in summary lines, and the
  `--all-projects` sync variants state the failed count in their summary line;
- `--json` output keeps its keys and is emitted before the exit. New keys:
  `org setup --refresh` lists failed token refreshes under
  `projects_refresh_failed`, and `flow schedule-remove` returns `errors[]`. Parse the
  payload, then check the exit code. Exit 1 here does not mean that nothing
  was written: the items that succeeded stay written, so read the payload
  before you run the command again.

Commands whose exit code changes from 0 to 1 (the key that holds the failures):

- `sync push` (`errors[]`);
- `sync push --all-projects` (`summary.failed`). `summary.failed` now also
  counts a project whose push returned a non-empty `errors[]`; before, that
  project counted in `summary.success` and its line read `OK`. Its line is now
  marked `x` and states the failed count;
- `sync pull --all-projects` (`summary.failed`);
- `sync clone` (`errors[]` and `bucket_errors[]`);
- `org setup` (`projects_failed`, and with `--refresh` also
  `projects_refresh_failed`: entries keyed by `alias`, fix them with
  `project refresh`);
- `project refresh` (`projects_failed`);
- `project invite --from-csv` (`--file` since 1.0.0) (`failed`);
- `workspace gc` (`errors[]`: a workspace that was not deleted, or a project
  that could not be listed);
- `semantic-layer import` / `semantic-layer promote` (`failed[]` of each type);
- `semantic-layer build` (`fetch_errors[]`: a table left out of the model
  because its schema could not be read; human mode now lists these tables);
- `semantic-layer edit metric --new-name` (a `cascaded_constraints[]` entry
  with `status: "failed"`);
- `storage describe-batch --json` (`errors[]`; human mode already exited 1);
- `flow schedule-remove` (`errors[]`, a new key: a schedule whose delete
  failed while other schedules were deleted. Before, that failure was dropped
  and the command printed `Success: Removed N schedule(s)`). The result always
  has the `errors` key, empty when nothing failed. A partial failure fills it
  and the command exits 1. When every schedule delete fails, the command
  still raises the error (`SCHEDULE_DELETE_FAILED`) and prints no result
  payload, as before.

`storage describe-migrate` keeps its exit code; its human headline now starts
with `Failed:` too.

A `--dry-run` of every command above exits 1 when it reports a failed item,
like the real run. `sync diff --all-projects` also exits 1 when a project
failed (`summary.failed > 0`); a read that fails is still a failure.

Not failures (exit 0, as before):

- a clean run and a `no_changes` result;
- other read-only fan-outs, where one unreachable project must not fail the
  whole read: `billing credits`, `job list`, `schedule list`, `notification list`, `config list`,
  `storage tables` and the other multi-project reads (check `errors[]`);
- one item with a documented partial outcome: `flow schedule`
  (`activated: false`), `notification replace-recipient`
  (`old_deleted: false`);
- `semantic-layer build` `type_resolution_errors[]`: the table stays in the
  model, and its columns without a type are classified as dimensions.

On 0.97.0 and older, exit 0 from these commands does not prove success. Parse
`--json` and check the keys above before you report the operation as done.

## Uploads above 64 MiB on AWS are multipart -- the 5 GiB ceiling is gone

*(since 0.98.0, #834)* On an AWS stack (S3 file storage), `storage upload-table`,
`storage file-upload` and the SDK `Client.upload_table` used to read the whole
file into memory and send it as ONE `PutObject`. That capped every upload at
5 GiB (the S3 single-PUT limit) and needed RAM the size of the file.

Now a file above 64 MiB goes up as an S3 **multipart** upload:

- 64 MiB parts, auto-scaled up so the file fits in S3's 10,000-part limit;
  4 parts in flight; each part is retried on 429 / 5xx / transport errors.
- Peak memory is about 4 x part size (~256 MiB), whatever the file size.
- Human mode shows a progress bar on stderr; `--json` output is unaffected.

What did NOT change, and the limits that remain:

- **Azure and GCP stacks are unchanged.** They already streamed the file; a
  chunked upload there is a follow-up in #834. Do not quote the AWS numbers
  for them.
- **The S3 credentials last 12 hours.** The federation token Storage hands out
  for the upload expires after 12 h, so the whole upload must finish inside
  that window: a 200 GB file needs about 5 MB/s sustained. Gzip the file first
  when the link is slow (a `.csv.gz` is uploaded byte-for-byte and Storage
  imports it).
- **The source file must not change during the upload.** Size and mtime are
  checked; a file that grows or is rewritten mid-upload fails the upload.
- **No resume.** A failed upload starts again from the first byte on the next
  run. An aborted multipart upload may leave orphaned parts behind -- the
  Storage token has no permission to abort them.
- **`kbagent serve`'s upload route** no longer holds the uploaded body in
  memory, but it streams it to a temp file -- the serve host needs free temp
  disk of the file's size.

## `upload-table` / `load-file --no-wait` and `storage job-detail`: never re-run an upload whose import is still running

*(since 0.98.0, #834)* A table upload is two phases: the cloud upload, then an
asynchronous Storage **import job**. For a big file the import can outlast any
reasonable wait. Both `storage upload-table` and `storage load-file` now take
`--wait/--no-wait` (default wait) and `--timeout SECONDS` (import wait budget,
default 600).

- `--no-wait` still waits for the cloud upload, then enqueues the import and
  returns immediately. The result gains `file_id`, `job_id` and `job_status`
  (additive keys; `imported_rows` is `null` while the job is pending). Human
  mode prints the job id and the follow-up command.
- Follow the job with the new read-only command
  `kbagent storage job-detail --project P --job-id ID [--wait] [--timeout N]`.
  Exit 0 while `waiting` / `processing` and on `success`; exit 1
  `STORAGE_JOB_FAILED` when the job ended in `error` (the details are still in
  the output); exit 4 when `--wait` times out. Job ids are project-scoped, so
  the command takes no `--branch` and ignores the active branch.
- **A wait timeout is no longer retryable.** For these imports
  `STORAGE_JOB_TIMEOUT` still exits **4**, but now carries
  `retryable: false`, says the import KEEPS RUNNING server-side, and names the
  `job_id`, the `file_id` and the `storage job-detail ... --wait` command. A
  caller that blindly retries on exit 4 must special-case this code: re-running
  the upload while the first import is `waiting` / `processing` imports the data
  twice. With `--incremental` that duplicates every row; a full load runs a
  second, redundant import of the whole file.
- **Recover without re-uploading.** If the import fails (or enqueueing it
  fails after the upload -- that error carries `file_id`), import the
  already-uploaded file with `storage load-file --file-id ID --table-id T`.
  The uploaded file is a regular Storage File and expires after 15 days.

On older versions there is no `--no-wait`, no `storage job-detail`, and a timed
out import was reported as retryable -- check `kbagent version` before relying
on any of this. See `large-upload-workflow.md` for the full procedure.

## `--progress` on storage uploads and downloads: progress on stderr, also with `--json` and in CI

*(since 0.98.0)* `storage upload-table`, `storage file-upload`,
`storage download-table`, `storage file-download` and
`storage unload-table --download` take `--progress`. A multi-hour transfer run
by an agent or in CI used to be silent until it finished: the progress bar only
appeared in human mode on a terminal.

- With `--progress`, progress always goes to **stderr**, also with `--json`
  and with no terminal. stdout is untouched, so
  `kbagent --json storage upload-table --project P ... --progress > result.json 2> progress.log`
  keeps a parseable result.
- On a terminal: a bar with percent, transferred/total, speed, elapsed and
  ETA. Otherwise: one plain line every 10 s plus a final line, e.g.
  `upload big.csv: 42.0% 4.20/10.00 GiB, 67.30 MiB/s, elapsed 0:01:03, ETA 0:01:27`.
  The final line carries the overall `avg` speed and ends in `done` or
  `failed`.
- Speed and ETA use the last 30 s, not the whole run. Uploads report once per
  finished S3 part (64 MiB+), so expect the count to move in steps.
- Downloads count the bytes read from the network (compressed size for a
  gzipped export), and the clock starts when the download starts -- the
  export job before it is not counted. A sliced export whose manifest lists no
  slice sizes shows bytes and speed only, with no percent and no ETA.
- Which terminal check applies: the bar needs stdout AND stderr on a terminal;
  with stdout redirected you get the plain lines even in an interactive shell.
- Without the flag nothing changed: a transient bar only in human mode on a
  terminal, nothing with `--json` or without a terminal.
- `kbagent serve` and the SDK have no progress surface; it is a terminal
  feature only.

On older versions `--progress` does not exist and the command fails with a
usage error (exit 2) -- check `kbagent version` before passing it.

## An OAuth authorization URL survives only as long as one visual row (SUPPORT-17391)

The `config oauth-url` link is ~200 chars (`token` + encoded `sapiUrl` +
`#/<component>/<config>`), so it fits no terminal row, and two layers then
truncate it. Both end in the same misleading browser message,
`Failed to load config data. Please contact us on support@keboola.com` --
`token`/`sapiUrl` come first and survive, the config id in the fragment does
not, so the wizard authenticates and then 404s on the configuration:

- **Rich layout.** `console.print(url)` inserts REAL newlines at the console
  width; a copy of one visual row, or a line-based parse of stdout, loses the
  tail. `soft_wrap=True` is mandatory for anything printing a URL.
- **Per-row link detection.** Terminals and chat renderers that autodetect URLs
  scope detection to one visual row, so a wrapped URL becomes a link to its
  first row only. Nothing kbagent prints can prevent that in a renderer it does
  not control (e.g. an assistant transcript).

Since 0.99.0 the command therefore opens the URL itself (interactive human mode
only; `--no-open` opts out) and prints it unwrapped as a copy fallback. It
skips the open where `auth login` skips it too: an SSH session (`webbrowser`
would start a console browser such as lynx or w3m on the terminal), a
container, and WSL without a working `wslview`. Under
WSL `open_browser` routes through `wslview`, because `webbrowser` keys its
Windows handling off `sys.platform == "win32"` -- `linux` inside WSL -- and
would otherwise find no handler or open a Linux-side browser that shares none
of the logins the flow needs.

## An install under the old package name `keboola-agent-cli` does not update to `keboola-cli`

*(since 0.99.0, #771)*

The package was named `keboola-agent-cli` up to 0.62.0 and is named `keboola-cli` from 0.63.0. Both install the `kbagent` executable, so uv treats an update to `keboola-cli` as a new tool. If a user reports a kbagent that never updates, run `uv tool list` and look for a `keboola-agent-cli` entry.

- **kbagent 0.59.x and older cannot update itself.** Every command prints `Auto-update failed; continuing with current version.` with no cause. Without the `[server]` extras the uv error is ``error: Executable already exists: kbagent (use `--force` to overwrite)``. The update code runs from the old install, so no release changes this.
- **Do not tell the user to run `kbagent update` or the `upgrade_command` from that old `kbagent --json version`.** Both run the same failing command.
- **Move the user with two commands, in this order:** `uv tool uninstall keboola-agent-cli`, then the install one-liner from the README. The configuration folder keeps the name `keboola-agent-cli` and is not touched.
- **The order is load-bearing.** kbagent 0.63.1 and newer updates by installing a second tool, `keboola-cli`, that takes over the `kbagent` executable. `uv tool uninstall keboola-agent-cli` after that also deletes the executable, and the shell reports `command not found`. Reinstall with `uv tool install --force --reinstall "keboola-cli[server] @ <release wheel URL>"`.
- **Failure banner.** A failed startup update now prints a `Cause:` line with the last line of the uv output, then `Recover with: <command>`, on stderr. Before, it printed only `Auto-update failed; continuing with current version.` and the recovery command. `kbagent update` is unchanged: its `update FAILED:` summary already ends with the last uv line.

## `lineage show` text tree, `--column` and diagrams were misleading

*(since 0.99.1, #848)*

- **The text tree nested nodes under the wrong parent.** It sorted edges by depth and indented each by depth, so a node appeared under whatever was printed last on the previous level -- e.g. two producers of two different input tables both shown under a third table with no producer. It is now a real tree; a node reached again is a leaf with `(see above)`.
- **The walk lost descendants.** A node first reached by a longer path was marked visited, and a shorter path could no longer expand it within `--depth`. Traversal is now breadth-first; `depth` on a JSON edge is the shortest distance.
- **`[table]` / `[transformation]` prefixes were swallowed by Rich markup** and edges showed the detection method (`(output_mapping)`, `(ai)`). Edges now read `reads` / `writes` / `shares` with an `[AI]` badge; JSON `detection` is unchanged.
- **`--column COL` was a filter, not a trace** -- it kept every edge without column info and dropped real hops. It now follows `column_mapping` hop by hop from a TABLE and stops where the mapping is unknown (`terminals[]` in JSON, `column mapping unknown beyond this point` in text). Do not read a short trace as "the column has no further lineage": check `terminals[].reason`. A config focus, or `--column` with `--format mermaid|html|er`, now exits 2 (it was silently ignored for diagrams).
- **Diagrams**: always `graph LR` (upstream used to be drawn right-to-left), focus node highlighted, AI edges dashed, table label = name + bucket, project alias only when the diagram spans several projects. `--format html` defaults to `--depth 3`; `--json`, text, mermaid and er keep 10.
- **`lineage server` "Both"** used to merge two rendered diagrams in the browser, which broke the ER view; it is now one server-side union (`direction=both`, also on `kbagent serve` `GET /lineage/walk` / `/lineage/mermaid`).
- **ER view always lists columns** *(since 0.99.1)*: `--format er` (and the server's ER view) used to show only a rows/cols count line per table without `--columns`; now every table lists its columns, and `--columns` only affects text and flowcharts. AI-recorded external systems appear as `ext:<system>` entities (before, the ER view dropped them and an external-only config rendered as an empty `erDiagram`).
- **`--columns` in the text tree is per edge** *(since 0.99.1)*: when two configs read the same table, both mappings used to print under the table's first occurrence and the second was a bare `(see above)`; each occurrence now shows its own edge's mapping. A config loading one table through several input mappings no longer loses all but the first mapping's columns (JSON edges are merged, not dropped). `external:` lines print under every configuration in the tree, not only the queried one. `--format html --columns` writes `..._columns.html` instead of overwriting the plain file.

## `lineage build`: branch trees, AI `outputs[]`, and exact `col_map` matching

*(since 0.99.1, #846, #847)*

- **Configs were always read from `main/`.** The scan now uses each manifest entry's branch tree (`branchId` missing / 0 / unknown -> `branches[0].path`). A manifest spanning several branch trees is scanned on the default tree only, with a build warning naming how many configs were skipped. Config rows are read relative to their configuration directory.
- **AI task `code_file` pointed at a non-existent path** for the flat layout and for aliases differing from the directory name. It is now the scanned file; a config whose code file is missing gets no task and is listed in `ai_status.ai_tasks_missing_code_file`.
- **AI `outputs[]` were silently ignored.** They are now `writes` edges. Use full table ids; a local name resolves through the output mapping, and an ambiguous / project-qualified / unmapped name lands in `ai_status.ai_outputs_unresolved` instead of being guessed. AI columns merge into an existing output-mapping edge rather than duplicating it.
- **AI `external[]`** (`{system, op: read|write}`) is stored on the configuration and shown in `lineage show` and the diagrams.
- **`col_map.in_table` matched by substring**, so a mapping could land on the wrong input edge. It must now be the full input table id, its `alias:`-qualified form, or a unique input-mapping destination; anything else is skipped and counted in `ai_col_map_skipped`.
- **Stale AI results are not applied** *(since 0.99.1)*: a result whose `_code_hash` differs from the config's current code hash describes code that no longer exists; it is skipped entirely and listed in `ai_status.ai_results_stale` (a fresh task is emitted for it). A result without `_code_hash` is still applied. A `col_map` naming a table the config reads under two aliases now maps onto both edges instead of being skipped as ambiguous.
- `ai_status` keys: `ai_edges_added` (reads + writes), `ai_reads_added`, `ai_writes_added`, `ai_columns_merged`, `ai_external_added`, `ai_col_map_skipped`, `ai_outputs_unresolved`, `ai_results_stale`, `ai_tasks_missing_code_file`.

## Row-Level and Column-Level Security (RLS, CLS): targeted by default, never project scope

*(since 1.2.0)*

`kbagent rls` authors metastore `rls-policy` objects -- one per protected table. It never
enforces anything itself: the actual SQL rewrite happens in the Query Service policy engine on a governed workspace
(`workspace create --governed`; the MCP server's `query_data` tool reaches it through a
governed workspace of its own). See [rls-workflow.md](rls-workflow.md) for full recipes, including the end-to-end
governed-workspace flow.

- **Availability depends on the stack's metastore.** The `rls-policy` and `cls-policy` object types are
  registered by the metastore's `2026-09-29` schema migrations. A stack whose metastore predates them
  answers `rls schema`/`cls schema` with a classified `NOT_FOUND` (schema-fetch failure) -- expected
  there, not a kbagent bug. Check with `kbagent --json rls schema --project P` / `cls schema`.
- **Scope is `targeted` unless you pass `--scope organization`; there is no `project` scope.** `targeted`
  (the metastore schema's own default) governs the owning project plus the `--target-project` grants.
  `organization` governs the table in EVERY project of the organization where it is enforced: the enforcement applies every policy the metastore lists for a project and does not re-check
  the owner, so an organization policy is never "only where it matches" (only a workspace binding or a Data App's `rlsPolicies` / `clsPolicies` can leave it out). Every listed policy applies to
  the listing project. `--scope organization` is destructive-class (`rls.create --scope organization` /
  `cls.create --scope organization` in `FLAG_ESCALATIONS`).
- **Who may write.** A project admin (master token, admin role) may create/update/delete `targeted`
  policies of its own project without grants. Grants (`--target-project`, `--clear-target-projects`) and
  `--scope organization` need the organization-admin role -- a master token alone gets a 403
  (`ACCESS_DENIED`). A project admin reads only the policies its project owns. On a
  governed workspace Query Service always enforces (every project, no switch), and the identity running
  `workspace query` needs a matching rule (default deny: an ordinary reader who may not read a table gets an
  empty result, an administrator behind a Storage token the 403 `Row-level security does not allow this
  query`). The MCP server's own workspace is created governed in a project with the
  `row-level-security` feature; it gets every policy unless bound (see `rls-workflow.md`, "The MCP server's
  workspace"). A Data App is bound by its configuration `runtime.workspace.rlsPolicies` / `clsPolicies`, not by `rls bind`.
- **Deploying a Data App with policy lists has two requirements.** The project needs the `row-level-security`
  feature: without it the deploy is refused with `Row-level security ("runtime.workspace.rlsPolicies") requires
  the "row-level-security" project feature, which this project does not have.` (`Column-level security` /
  `Row- and column-level security` for the other lists). One feature covers RLS and CLS. During the free public
  beta (until 28 February 2027) a project admin turns it on in Project settings → Features. The app must also
  log in every path with OAuth/OIDC: a `password` provider, a public path or no login rule is refused with
  `... requires an OAuth/OIDC login ...`.
- **Rules select readers by `subjects` or `groups`, never by email (since 1.2.0, schema 1.2.0).** A new
  `rls-policy` / `cls-policy` rule has exactly one of `subjects` (`<idp>|<sub>` entries, matched exactly)
  or `groups` (exact strings, any listed group matches); `["*"]` as the sole entry is every identified
  reader. `principal` / `principals` in `rls|cls create|update --rules` are refused with `INVALID_ARGUMENT`
  (exit 2) before anything is read or written, naming `subjects`; the stored rules of an `update` that
  keeps them (for example a change of `--default` only) are not refused. An administrator behind a Storage
  token is `keboola|<user id>` (your own: `rls subject`; another member's: the member `id` of
  `project member-list`); an app user is `<idp>|<sub>` as
  apps-proxy sends it and cannot be read off the identity provider, so group rules and `["*"]` are the
  practical selectors. `subjects` needs a metastore at schema 1.2.0 (go-monorepo #668): on an older one the
  write is refused locally and says so. Policies stored at 1.0.0/1.1.0 with `principal`/`principals` keep
  working in the enforcement and are listed flagged as legacy; recreate them to change their rules. The
  older 1.1.0 behaviour below still describes how stored policies combine.
- **Policy schema 1.1.0 is a superset of 1.0.0.** A rule selects identities by
  `principal`, `principals` or IdP `groups` (exact strings, any listed group matches). Within a policy,
  every rule matching one identity applies: RLS conditions combine with OR, CLS `visible_columns` are
  united -- so one identity in several rules is no longer an error. Several policies on one table combine
  with AND (CLS: intersection), so a policy added to a table that is already readable narrows access (a
  workspace binding that leaves a policy out loosens it again); a reader with no identity is
  always refused. RLS `--default` is the condition for
  identities no rule matches (absent = an ordinary reader gets no rows and an administrator the 403; `{"false": true}` = no rows for both); an `update` cannot remove a
  default (recreate the policy). `value: {"$identity": "email"}` and `values: {"$identity": "groups"}` are
  resolved per reader by the enforcement. `dialect` is optional in the schema and the Query Service
  engine does not read it (it compiles for the workspace's own backend), so kbagent leaves it out of a new
  policy unless `--dialect` is passed, refuses a `--dialect` other than the project backend
  (`INVALID_RLS_POLICY` / `INVALID_CLS_POLICY`), and sends the project backend only to a schema that
  requires it (1.0.0) or one it could not read. `rls|cls update` with a changed `--target-project` writes the
  grants first; when the rules PATCH then fails the old grants are put back and the error says whether that
  worked.
- **Wildcard `"*"` and default deny (since 1.2.0).** `principal: "*"`, `principals: ["*"]` or `groups: ["*"]`
  (schema 1.1.0) matches every identified reader (never a reader with no identity); it must be the only entry
  of its list (`INVALID_RLS_POLICY` / `INVALID_CLS_POLICY` otherwise) and is refused against a metastore
  whose schema is older than 1.1.0, where `"*"` is a literal that matches nobody. In a governed workspace
  the platform denies by default: a table with no policy (rls or cls) is not readable (an ordinary reader gets
  an empty result, an administrator the 403 refusal; a `cls-policy` alone opens the table for the readers it
  names with every row and only its columns, and refuses one it does not name), so a table is
  opened to everyone only by an explicit wildcard policy with
  `{"true": true}`. Workflow: `rls-workflow.md` > "Default deny and the wildcard".
- **One `rls-policy` object per protected table**, never one blob per project, named by its table: a
  second policy on the same table in the same project answers `ALREADY_EXISTS` (update or delete the
  first). `rls setup` creates one policy per selected table, all sharing the same rules.
- **`condition` is a fixed six-shape primitive vocabulary, never a free-text predicate.**
  Comparison (`eq`/`ne`/`gt`/`gte`/`lt`/`lte`), membership (`in`/`not_in` with `values`), nullness
  (`is_null`/`is_not_null`), `and`/`or` (2+ nested conditions each, no `not`), or the `{"true": true}` /
  `{"false": true}` sentinels. A `null` comparison value (or `null` in `values`) is refused: the
  enforcement renders `col = NULL`, which matches nothing -- use `is_null`. A principal with whitespace or
  control characters, or a group with control characters, is refused.
- **Typed range conditions (since 1.5.0, `rls-policy` schema 1.3.0).** On a policy of schema 1.3.0 or later
  every `gt`/`gte`/`lt`/`lte` condition must say how the column is compared: `"type": "number" | "date" |
  "text"`, and for `date` an optional `"format"` (`YYYY-MM-DD` when absent, `MM/DD/YYYY`, `DD.MM.YYYY`,
  `ISO8601`). An untyped range is refused locally with a hint showing the typed form. The value is written
  in the cells' own format: `number` a JSON number or a decimal string (`"-12.5"`, no exponent, at most 29
  integer and 9 fraction digits -- in a decimal string leading and trailing zeros count, so
  `"0.1000000000"` is refused --, not a boolean); `date` a zero-padded value that is a real date
  (`"01/05/2024"` for `MM/DD/YYYY`, `"02/30/2024"` is refused), or an ISO 8601 value (no offset = UTC);
  `text` a string or `{"$identity": "email"}` (the placeholder is allowed with `text` only). The engine
  casts each cell; a cell it cannot cast is NULL, so the row is hidden (fail-closed). `type`/`format` on
  `eq`/`ne`/`in`/`not_in`/`is_null`/`is_not_null`, or `format` without `type: "date"`, are refused on every
  version. The version is the policy's own: a create uses the stack's default schema, an `update` keeps the
  stored version, so a policy stored at 1.2.0 refuses `type` (recreate it to use typed ranges) and keeps
  comparing natively, and one stored at 1.3.0 requires it. When the schema cannot be read, both forms pass
  the local checks (with the "Live schema validation was skipped" warning). `rls setup` asks `Compare as
  (number/date/text)` and the date format for a range when the default schema is 1.3.0 or later. The
  `--dry-run` preview shows the cast (`TRY_CAST(CAST("c" AS VARCHAR) AS DECIMAL(38, 9)) >= 2.5`,
  `` SAFE.PARSE_DATE('%m/%d/%Y', CAST(`c` AS STRING)) >= CAST('2024-01-05' AS DATE) ``, ...).
- **The `--dry-run` preview follows the enforcement's rendering but is not the enforcement.** Columns
  are quoted per dialect (`"col"` / `` `col` ``, so matching is case-exact), booleans render
  `TRUE`/`FALSE`, `$identity` placeholders `<identity.email>` / `(<identity.groups>)`, a default as
  `default_preview`. The compiler that decides what a query returns is the Query Service policy engine's
  `services/query/policy-engine/keboola_sql_policy/rls.py::_compile_primitive` in go-monorepo (sqlglot).
- **`rls update` sends a partial update (`PATCH`) of only the changed keys.** It still reads the policy
  first: the metastore's PATCH validates only the keys it receives, so kbagent validates the MERGED
  policy (and builds the `--dry-run` preview from it). A stored key the update does not name and concurrent
  changes to other keys survive; a key the schema does not know is refused (metastore v0.15.2, before it the key
  was saved into the policy) and `null` removes a key. Grants change before the rules, so a refused grant writes nothing, and the result is re-read
  after the write. An `update` with nothing to change is `INVALID_ARGUMENT` (exit 2).
- **`--target-project` takes an alias or a project ID**, repeatable or comma-separated, de-duplicated
  (the metastore requires unique, positive IDs). An alias must be on the owner's stack. On `create` the
  grants go in the create request itself (one transaction); on `update` the list replaces the grants of a
  `targeted` policy and `--clear-target-projects` revokes them. An `organization` policy has no grants
  and cannot be narrowed.
- **`delete` is destructive-class and has `--dry-run`.** `rls.delete` / `cls.delete` are `destructive`
  (removing a policy removes the filter it enforced), so `--deny-destructive` blocks them.
  `create`/`update`/`setup` stay `admin`; `cli:write` spans write, destructive AND admin.
- **`rls setup` is interactive-terminal-only and has no REST route.** Under `--json` or without an
  interactive terminal it exits 2 with an `INVALID_ARGUMENT` error (a JSON envelope under `--json`)
  pointing at `rls create`. A prompted value is read as JSON when it is one (`42`, `true`); quote it to
  keep a string. Exits non-zero when any selected table's policy could not be created.
- **REST mirror.** `POST /rls/{project}` (`table_id`, `rules`, `default?`, `dialect?`, `scope`,
  `target_projects`), `PATCH /rls/{project}/{policy_id}` (partial; `target_projects: []` revokes), `DELETE ...?dry_run=true`;
  same for `/cls`. Every route is permission-gated; `scope: "organization"` is also checked as
  `<group>.create --scope organization`.
- **`cls` is the column-level sibling of `rls`.** `kbagent cls list|detail|schema|create|update|delete`
  author `cls-policy` objects (`{table, dialect, rules: [{subjects|groups, visible_columns}]}`)
  with the same scope, permissions, checks and partial `update` as `rls`. Differences: `visible_columns` is
  a non-empty allowlist of `[A-Za-z0-9_]+` names (masking is not supported), `--dry-run` prints each
  selector's projection, validation failures raise `INVALID_CLS_POLICY`, there is no `default`, and there
  is no `cls setup`.
- **Reduced validation is reported.** If the live schema could not be fetched, writes still run every
  local check but add a `warnings` entry; an authentication/permission failure while fetching the schema
  is raised as that error.

## Policy bindings (`rls bind`): no binding means every policy; a wrong stack id fails silently

*(since 1.2.0)*

- A `policy-binding` restricts one governed workspace to some of the project's rls/cls policies. It is
  named by the workspace KID `KID:<stack>:project-<id>:workspace-<id>` (no branch segment). **No binding =
  the workspace gets every policy of the project**; a binding is an allowlist: it never opens a table that none of its policies covers (a governed
  workspace is deny-by-default), but a policy it leaves out stops applying, also an `organization` one, so it can loosen access. Binding only `--cls-policy` drops every `rls-policy` (the readers a cls-policy names get every row of its tables); binding only `--rls-policy` drops every `cls-policy` (every column of the rls-covered tables). A table covered only by a policy the binding leaves out becomes unreadable, not open. Query Service re-reads it on every governed query, so `bind` /
  `unbind` apply to the next query.
- **`--stack-id` (env `KBAGENT_STACK_ID`) is required and kbagent cannot check it.** No Storage, Manage or
  Connection API exposes the stack segment; it must equal Query Service's `QUERY_RLS_STACK_ID` (AWS dev:
  `dev-keboola-aws-eu-west-1`). A different value writes a binding nothing reads: the workspace silently
  keeps every policy. Verify a binding with a `workspace query` by the bound identity.
- `bind` replaces both lists (a rebind with only `--rls-policy` drops the old CLS list). A policy listed in
  a binding cannot be deleted (`onDelete: restrict`, HTTP 409); `rls delete` / `cls delete` then name
  `rls bindings` -- rebind without it or `rls unbind` first.
- Deleting a workspace does not delete its binding: unbind first, or run `rls bindings-sweep` (report;
  `--yes` deletes). The sweep deletes only a workspace KID of this project whose workspace 404s in
  production and every dev branch and that was last updated more than `--older-than` days ago (default
  30); any other error is a failed item, never a delete, and app KIDs are never swept. The metastore has no
  reverse-reference lookup, so references to a binding are not checked first; it refuses (409) a delete
  that one blocks.

## `rls subject` prints your own RLS subject without a Manage token

*(since 1.4.3)*

- `kbagent rls subject --project P` reads the project token's verification and prints `keboola|<user id>`,
  the subject to put into the first policy of a table so you can still read it. Before, the only documented
  way was the member `id` of `project member-list`, which needs a Manage token most users do not have.
- An administrator's own token has one: a personal token, or a `kbagent auth login` session (its token
  verification carries the `admin` block).
- A token with no user behind it (no `admin` block) answers `subject: null` with a `message`, exit 0 -- not
  an error. Such a token is refused on every governed table; check `subject` before writing it into a rule.
  Human mode then prints nothing on stdout (a warning on stderr), so scripts use `--json` and test `subject`.
- Only your own subject. Another member's id still comes from `project member-list`.

## Sync reads `_config.yml` strictly: a bad file is an error, never a delete

*(since 1.0.0)* Before, a `_config.yml` that was not valid YAML (or empty, or
not a mapping) was read as "no file": a tracked config was then `deleted` in
`sync diff`, and `sync push --force` deleted it on the remote (#827 item 9).
An untracked one was skipped without a word. A top-level key sync does not
know (`storage:`, `runtime:`, a typo) was dropped on push without a word.
Now:

- `sync diff`, `sync push` and `sync push --dry-run` report every such file,
  of a config or of a row, as one `errors[]` entry: `change_type`
  `invalid_local_file`, `error_code` `SYNC_LOCAL_FILE_INVALID`, `path` (the
  file), `component_id`, `config_id`, and a `message` that names the unknown
  keys. `sync diff` also counts them in `summary.invalid`.
- The config and all its rows are held: nothing is created, updated or
  deleted for it, also with `--force`. The other configs are pushed.
- The command exits **1** (`--json` still prints the result first).
  `sync diff --all-projects` counts such a project as failed.
- The keys sync reads are `version`, `name`, `description`, `is_disabled`,
  `parameters`, `input`, `output`, `processors`, `_configuration_extra` and
  `_keboola` -- exactly what `sync pull` writes. Put any other configuration
  key under `_configuration_extra`. Rows of `keboola.variables` and
  `keboola.shared-code` keep their top-level `values` / `code_content`.
- `sync pull` keeps such a file (local work); `--theirs` overwrites it.
- A `_config.yml` (config or row) without `description:` is the same as
  `description: ''`. Before, a row without it diffed as "description
  removed" on every push.
- When `_description.md` and a different non-empty `description:` in
  `_config.yml` both exist, the file still wins and diff/push add a
  `DESCRIPTION_SHADOWED` entry to `warnings[]` naming both paths.
- `kbagent config new` writes the table mappings as top-level `input:` /
  `output:`, as pull does. Its old top-level `storage:` block was dropped by
  push; a scaffold written by an older version now fails with
  `SYNC_LOCAL_FILE_INVALID` -- move `storage.input` / `storage.output` to
  the top level.

## `data-app create --branch` and `sync push` of a data app in a dev branch failed with HTTP 422

*(since 1.0.0)* `kbagent data-app create --project ALIAS --branch <dev-branch-id> ...`
failed with HTTP 422 from the Data Science API, because kbagent sent `branchId`
in `POST /apps` as a number and the API takes only a string. Without `--branch`
(production) it worked. `sync push` (and `sync clone`) into a dev branch went
through the same request, so a new data-app config in a dev-branch tree failed
the same way. Now a dev branch id is sent as a string (`"branchId": "12345"`);
production and `--branch 0` stay `null`. The `--dry-run` body of `data-app
create` shows the same string. On an older version, create the app in
production or in the Keboola UI.

## `sync pull` can snapshot triggers, notifications and tokens, read-only (`syncSnapshots`)

*(since vNEXT)* With `"syncSnapshots": true` in the manifest (`sync init --with-snapshots`,
or `--adopt-existing --with-snapshots`) a pull writes `snapshots/table-triggers.json`,
`snapshots/notifications.json` and `snapshots/tokens.json`. Details:
`pr-mode-workflow.md` > "What git does not govern".

- **They are not desired state.** Editing a file and pushing does nothing;
  `sync push` never reads `snapshots/`. While `syncSnapshots` is on, `sync status` /
  `sync diff` list the files under `not_via_pr`. Change the object with `notification` / `token`
  commands or the UI, then pull.
- **Webhook URLs are fingerprinted** (`url_scheme`, `url_host`, `url_sha256`),
  never stored; to see which URL a subscription uses, run
  `kbagent notification detail`.
- **A token without `canManageTokens` is not refused by the API**: it gets
  200 with only itself. kbagent detects that (verify + listing of exactly the
  caller) and skips `tokens.json` with a `SNAPSHOT_SKIPPED` warning
  (`ACCESS_DENIED`), keeping the old file. A payload that is not a list is
  skipped the same way (`INVALID_FORMAT`). Do not read an unchanged
  `snapshots/tokens.json` as "no token changed" when that warning is present.
- **Named `snapshots`, not `state`**: `state` already means a configuration's
  runtime state (`config state-get` / `config detail --with-state`).
- **Triggers are production only**, also in a dev-branch pull.

## `--import-method` chooses how a Snowflake import writes the table

*(since 1.4.2)*

`storage upload-table` and `storage load-file` take `--import-method auto|single_statement|multi_statement`
(serve: `import_method` on the upload form and the load-to-table body). `auto`, the default, sends
nothing and keeps the platform default. Details and the output-mapping key `import_method`:
`import-method-workflow.md`.

- **Snowflake only.** Another value than `auto` on a table of another backend is `INVALID_ARGUMENT`,
  exit 2 (HTTP 400 over serve), and nothing is imported. Run the import again without the option.
- **`upload-table` refuses before it writes.** It reads the bucket's backend first (for a bucket it
  would auto-create: the project's default backend), so nothing is created or uploaded. A failed read
  (403, or 404 with `--no-auto-create`) never stops the upload. Only when no
  backend can be read does Storage refuse the import itself (HTTP 400
  `storage.tables.importMethodNotSupported`); the file is then already in Storage, and the error names
  the `storage load-file` command that imports it without the method and any bucket or table it
  auto-created. `load-file` relies on that 400 (it writes nothing before the import).
- **The result echoes what you asked for, not what ran.** `import_method` in the result is the
  requested value. The `tableImportDone` event of the table has the method Storage used
  (`importMethod`) and why (`importMethodSource`: `request`, `projectFeature` or `default`).

## `semantic-layer edit` overwrote a concurrent change to another field

*(since 1.4.0)* `semantic-layer edit metric|dataset|constraint|relationship|glossary`
read the whole item, applied the change and wrote the WHOLE record back with a
metastore `PUT`. A change that someone else made to another field between the
read and the write was silently overwritten: two concurrent `edit metric` runs,
one with `--new-description`, the other with `--new-sql`, lost one of the two
changes in 4 of 5 live rounds (#833). The same applied to the metric-rename
cascade, which rewrote each affected constraint whole.

Now `edit` sends a metastore `PATCH` with only the keys you passed (for the
rename cascade: only the constraint's `metrics`). The server merges them under
a row lock and checks references and the schema rules that combine several
fields on the merged record (not `required` / `additionalProperties`; an edit only
sets keys, so it cannot drop a required one), so a concurrent change to another
key survives. Unchanged: the item keeps its id, scope, grants, pending elevation
request and revision history; the result shape is the same; `serve`'s
`PATCH /semantic-layer/items/{kind}/{name}` behaves the same way.

- When every value you pass equals the stored one (also with no `--new-*`
  option) nothing is written (no new revision) and the result has
  `status: "unchanged"`, exit 0; human mode prints `No change: ...` instead of
  `Updated ...`. A real write has `status: "updated"` (spec R6). Same over `serve`.
- Still racy: two edits of the SAME key (last one wins), two concurrent renames
  of one metric, and a constraint that starts referencing the metric while the
  rename runs (the cascade misses it -- run `semantic-layer validate` after a rename).
- A `PATCH` is not retried on a 5xx or a read timeout (it may have been applied):
  re-read with `semantic-layer show` before repeating an edit.
- `import --overwrite` and `promote` still use a whole-record `PUT`: they make the
  target equal to the source, so do not run them while someone edits the target.

## `sync push --change-description` and `--activate-schedules`

*(since vNEXT)*

- **`--change-description TEXT` / `--change-description-file PATH`** stamps every config and
  row version that push creates or updates (the later link fixes too) with the text, for
  example `PR #42 abc1234 by jane: ...`. Without it nothing changes: the fixed
  "Updated via kbagent sync push" texts stay and creates send none. Over 65,535 bytes is cut
  (start kept). A new data app's FIRST version stays unlabeled: the Data Science API that
  creates it takes no change description (`warnings[]` `change_description_first_version`). Blank text, an empty file or both options at once: `INVALID_ARGUMENT`, exit 2.
- **A schedule pushed from git does not fire by itself.** Writing a `keboola.scheduler`
  config is not enough; the Scheduler service must activate it. `--activate-schedules`
  activates the scheduler configs THIS push created or updated, and those whose activation
  failed in an earlier push (manifest mark `schedule_activation_pending`; also when there was
  nothing to push). `schedule.state: disabled` stays registered but paused (like
  the UI's pause); to stop a schedule for good, delete its config with `--force`, which
  deregisters it first (if that fails it is not deleted). A schedule whose new target id
  could not be linked is not activated. A failure is an `errors[]` item and exit 1, never
  a warning.
- **Production only**: on a dev branch the flag is `INVALID_ARGUMENT` (exit 2) before any
  write; the default branch is the one Storage marks `isDefault`, not the manifest's first.
  An ignored `keboola.scheduler` (`ignoredComponents`) is never touched. Always explicit:
  `prMode: true` does not turn it on. A policy denying `flow.schedule` blocks it.
  `sync clone` never activates.
- **A schedule the push did not write is never touched** *(since vNEXT; BREAKING: the 1.5.0 betas
  re-applied every tracked schedule on every push, so the first apply registered all of them)*.
  To register one, change its config in the same push, or use the Keboola UI. A push without the
  option leaves nothing behind for a later one to activate. Every push with the option names the
  ones that do not run as their files say in one top-level `SCHEDULE_NOT_REGISTERED` warning
  (`schedules[]`: `config_id`, `name`, `path`, `problem`); it never activates them.
- **Activation needs an admin token with the project role admin or share** *(since vNEXT: the error
  says so)*; the Scheduler service refuses every limited token (`ACCESS_DENIED`).
- **A new schedule starts to run.** Every activation carries
  `registration` `new` / `existing` / `unknown` (one `GET /schedules`); a `new` enabled
  schedule fires from now on. Run `--dry-run --activate-schedules` first and read
  `schedules_summary.new`. `unknown` + `warnings[]` `SCHEDULE_LIST_UNAVAILABLE` = the list
  could not be read (or hit its 1,000-item page).
- Read `schedules_activated` / `schedules_deregistered` in the result; `--dry-run` lists
  them from the local files and only reads `GET /schedules` (no write).

## PR mode: a red apply, and push / pull on a change branch

*(since vNEXT)*

- **The apply fails for a merged change it did not apply.** A production `sync push` in a PR-mode
  tree lists each config or row it holds back because Keboola changed it too in `errors[]`
  (`SYNC_CONFLICT`, `change_type: conflict`) and exits 1. Before, it only counted them in
  `skipped_conflicts` and ended green. A tree without PR mode is unchanged. The receipt says
  `partial` exactly when the push has `errors[]`. No Drift PR brings such a config: run
  `sync reconcile` for it (git wins) or revert the merged change (Keboola wins). Also an error: an
  edited config or row deleted in Keboola (`remote_deleted`), and an edit of only an encrypted
  value (`secret_edit`; diff does not see it, so change something else in the file too).
- **`sync push` and `sync pull` on a `kbagent change` branch are `CHANGE_REFUSED`** (exit 1, dry run
  too), unless the target is a dev branch. Before, the push wrote the unreviewed change to
  production and the pull overwrote the change. Run `change finish`; pull on the base branch.
- **`ACCESS_DENIED` before anything was pushed** is the apply record: a limited token needs
  `canManageDevBranches`. Mint one with `token create --can-manage-buckets --can-manage-dev-branches`,
  without `--component-access` (that hides every other component from kbagent). Schedules need an
  admin token. See pr-mode-workflow.md, "What each token must be allowed to do".

## `sync validate` / `sync plan`: the read-only PR checks of a PR-mode tree

*(since vNEXT)*

- **`sync plan` is read-class, `sync push --dry-run` is write-class.** Under
  `--deny-writes` (or a CI token policy without writes) use `sync plan`; it computes
  the same changes from the same diff and push planning and writes nothing.
- **Schema findings are warnings unless `--strict`.** Storage does not enforce
  component schemas: many running configs do not match theirs (`enum: []` dropdowns are
  skipped). CI runs `sync validate --changed` without `--strict`.
- **No project = offline.** Without a registered project (or with `--offline`) the
  component schemas, the live flow schema and remote schedule targets are not
  checked; read `skipped_checks[]` before calling a tree valid. Without a project and
  without `--offline` a `CHECKS_SKIPPED` warning says so (a CI job with a missing
  secret would otherwise pass).
- **A plaintext `#` value is an error** (`SYNC_PLAINTEXT_SECRET`) even though
  `sync push` would encrypt it: in a PR-mode repo it is already in git history.
  An empty value is not reported.
- **A Vault reference in a `#` key is not a secret** *(since vNEXT)*. A value that is
  exactly one reference, `"{{ vault.KEY }}"`, is never reported, masked or sent to the
  Encryption API (sync, `change finish`, Drift PRs, every config write). Quote it in YAML.
  A value that only contains one (`"user:{{ vault.KEY }}"`) is a plaintext secret: the
  platform encrypts such a value whole and does not render it. Store the whole string
  in the Vault variable instead. A config variable (`{{ name }}`) does not count either.
- **A row with an empty name** *(since vNEXT)*: `sync pull` writes it to `rows/untitled/`.
  An older kbagent wrote it to `rows/_config.yml`; for a `keboola.variables` values row
  `sync plan` / `push` then refused that untouched file (top-level key `values`). Such a
  file, and a row of a tree `kbc` made (`values/<row>/`), is now read as the row it is. Do
  not move or edit the file to get rid of the old error. When such a row is deleted in
  Keboola, pull deletes only its own file, never the rows beside it. A file whose
  `_keboola` footer has a `row_id` and no `config_id` is never pushed as a new
  configuration: to make one from a copied row file, remove the `row_id`.
- **`sync plan` deletions are in `skipped_deletions`, not `changes`.** A plain push
  holds them back; only `sync push --force` (destructive) applies them.
- **`sync plan --format markdown` on stdout is the whole comment.** The `Success:` /
  `Failed:` line goes to stderr there; do not merge stderr into the comment file.
- **Read `skipped_checks[]`.** Components with no row schema, configs of an unknown
  component and (offline) the network checks are listed there, not checked.
- **A new schedule for an already scheduled flow is `DUPLICATE_SCHEDULE`.** The tree
  may not track the existing schedule (its Drift PR is not merged); push would create
  a second one and the flow would run twice. Pull the existing schedule and edit it.
- **The impact is local.** `impact.scope` is `local_tree`: a flow or schedule that is
  not in the synced tree is not seen.
- Older versions have neither command (`No such command`).

(since vNEXT) sync report apply_evidence[].changes[] shows apply-time PR evidence, self-declared actor, history_status and output_verification. Unknown evidence stays unverified. Missing paths, row entries and ambiguous changes stay unknown.

## `sync report`: activity counts, partial answers and what it does not see

*(since vNEXT)*

- Commit and PR counts are **activity, not productivity**. Never rank people by them.
- `failures[].pr` comes from the change description of the configuration version the job ran
  (`PR #N <sha> by <login>: <title>`, written by the PR-mode apply workflow). `pr: null` with
  `pr_reason` means the change description names no PR, the job recorded no version, the
  configuration was deleted, or the version-read budget (50 per report) was used up -- not that
  no PR exists. A failed version read is also an `errors[]` entry (exit 1).
- A shallow clone (`GIT_SHALLOW_CLONE`) or a failed git read (`STALE_FLOWS_UNKNOWN`) means stale
  flows are NOT reported (`stale_flows_checked: false`), never that none are stale. In CI check out
  with `fetch-depth: 0`.
- `unowned.untriggered_flows` sees cron schedules and table triggers of production only; a
  trigger-queue config in another project is not checked. Confirm a flow with `flow triggers`.
- It reads the git history of `HEAD`: run it on the base branch.
- Without a project, a missing `gh`, or a tree that is not a git repository, the report degrades
  with a warning (`NO_PROJECT`, `GH_UNAVAILABLE`, `GIT_HISTORY_UNAVAILABLE`) and exits 0. A failed
  Keboola read is an `errors[]` entry and exits 1 after the full report.

## `sync drift` / `reconcile` / `drift-merge`: what Drift PRs see and what they do not

*(since vNEXT)*

- `sync drift` measures drift against the CHECKED-OUT tree, on production = the branch Keboola marks
  default. `--open-pr` refuses anywhere but a clean checkout of the base branch equal to
  `origin/<base>`.
- A config changed in Keboola AND in the tree (or in one of its rows) is never a Drift PR. A change
  both sides made never applies (`SYNC_CONFLICT`): `sync reconcile` keeps git's version, reverting
  the merge Keboola's. *(since vNEXT)* `sync drift` lists it in `conflicts[]` (`DRIFT_CONFLICT`)
  with that command and the real ids and exits 1; it was a warning with exit 0 that advised
  `sync push`. Doctor and `change detail` no longer say "the next apply retries" for a held-back
  change (the apply record gains `held`).
- *(since vNEXT)* Files equal to Keboola are in sync whatever a stale baseline says: `sync pull`
  stamps them instead of skipping them as locally modified (never when an encrypted value
  differs), and `sync reconcile` refreshes the baseline of what it wrote in its directory
  (`baseline`, else `BASELINE_NOT_REFRESHED`). The refreshed manifest must reach the base branch
  (the reject workflow commits it back; locally carry it in a change), or CI drift still calls the
  next Keboola edit a conflict. `REMOTE_CHANGED_SINCE_BASE` / `OVERLAPS_OPEN_DRIFT` count only
  configs the checked-out branch changed (git merge base), when git can tell.
- (since vNEXT) A clean `sync diff` can still mean drift. With a recorded version, drift
  checks newer versions even if the files match. Reconcile leaves gaps visible. For an older
  manifest that missed a rejection, drift checks the immediately following reconcile note
  against the closed, labelled Drift PR, its files and its recorded version. If GitHub cannot
  verify the rejection, the edit stays visible. When the version history cannot be read, the run puts all drift into ONE Drift PR
  (`DRIFT_HISTORY_UNAVAILABLE`).
- (since vNEXT) Drift excludes the whole configuration on any plaintext finding,
  even under a `#` key. Follow the `DRIFT_PLAINTEXT_SECRET` paths in Keboola,
  encrypt or remove the value, then rerun drift. An unchanged finding from an
  earlier unconfirmed apply needs a matching fresh production pull to warn only.
  Older masked files still need repair before push.
- A Drift PR body ends with a `<!-- kbagent-drift {...} -->` block. Never edit it by hand. A PR with
  a malformed block, from a fork, with another base branch or with a head outside `kbagent-drift/`
  is not used (`DRIFT_PR_SKIPPED`). A reviewed PR is not rewritten: new changes arrive as a comment.
- `sync reconcile` overwrites production with `origin/<base>`, never with the working tree.
  `--pr` only takes a Drift PR closed WITHOUT a merge. It refuses a config whose production
  version differs from the PR's, a config the PR does not change, a config with a row deleted in
  Keboola (restore it first), and never deletes a config created in Keboola nor restores one deleted
  there. Rows added in Keboola ARE deleted.
- "No drift" means production matches the tree. Configs that differ but are already in an open
  Drift PR are listed as "already in open Drift PR #X" (`summary.in_open_prs`). `--open-pr` rebuilds
  a stale Drift PR (behind `origin/<base>`): in place when only kbagent committed to it, else as a
  replacement PR.
- `sync drift`, `drift --open-pr` and `drift-merge` are `read` for permission policies: they change
  git and GitHub, never Keboola (spec S1). Only `reconcile` is `destructive`.
- `--json` values (`author`, `config_name`, `change_description`) are the raw Keboola text; only
  the GitHub text (titles, commit messages, the PR table) has `@`/`#N` neutralised.
- `gh` missing or signed out, or an `origin` that is not a GitHub repository, is `GH_UNAVAILABLE`
  (exit 5); the message says which. Without `--open-pr`, `sync drift` only
  warns and does not join open PRs.

## PR mode: `sync doctor`, the tree's project, `change finish` checks

*(since vNEXT)* (#1065)

- **Inside a PR-mode tree the tree's project is the default `--project`** of every command
  (`project_source` `pr_mode_tree`), ahead of `project use`. A `--project` or
  `KBAGENT_PROJECT` naming another project refuses a write, destructive or admin command with
  `PROJECT_MISMATCH` (exit 5) BEFORE it runs: run such a write from outside the tree. A READ of
  another project runs and adds a `PROJECT_OUTSIDE_TREE` warning (`warnings[]`; one stderr line in
  human mode). With no registered project that is the tree's project, an omitted `--project`
  follows the same split (register it with `project add`). A project registered without a project ID (the headless
  `__env__` project in CI) is never refused.
- `sync doctor` reads secret NAMES only (`gh secret list`, organization secrets, the Environment's
  secrets for `KBC_TOKEN`); it never sees a value. Listing secrets, Environments and branch
  protection needs admin access to the repository: without it the check is `warn` ("cannot
  read"), not `pass`; an unreadable list (or an old `gh` without `--json`) is unknown, never
  "missing". Organization secrets and variables are read page by page; when they cannot be read a
  missing repository secret is `warn`. Branch protection is read from classic protection AND
  rulesets (the rulesets need no admin access); a rule that requires pull requests, status checks,
  signatures, a merge queue, deployments, code scanning or workflows stops `github-actions[bot]`
  from pushing the state commit, so without `KBAGENT_PUSH_TOKEN` that is `fail` -- unless a
  ruleset lists it as a bypass actor, which the API does not show. `ok` is false when the GitHub
  checks were skipped.
- `sync doctor`'s `workflows` check renders `sync ci-init` for the version and Environment the
  files pin and compares; a hand-edited workflow is `warn`, never rewritten. `kbagent_version`
  only warns (never fails) below the first release with PR mode, vNEXT; until that
  release the doctor compares with a guessed 1.5.0, and a pre-release of it counts as supported.
- A missing project marker (`KBC.kbagent.prMode`) is only `warn`: the marker is a guard rail
  for writes outside the tree, not security.
- `change finish` refuses on a `sync validate --changed` error BEFORE it commits or pushes
  (`CHANGE_REFUSED`); fix the files rather than reaching for `--skip-checks`. It checks the
  production tree, also on a change linked to a dev branch, and does not refuse a plaintext `#`
  value (it encrypts it before the commit; CI still refuses one that reaches a commit). Without a project
  the validation runs offline. When CI posts a plan, read it there. Otherwise the new PR
  includes the plan if it could be computed. Since vNEXT, keep `KBC_TOKEN` and optional
  `KBAGENT_PUSH_TOKEN` only in the deployment Environment. Use a separate
  `KBAGENT_DRIFT_TOKEN` (Pull requests: write only, no bypass) for Drift PRs.
  Every repository writer can read production data via `KBC_TOKEN_READONLY`.
- `change detail` reads GitHub through `gh` when it is installed; a failed read is a
  `GH_STATUS_UNAVAILABLE` warning and the local part is still shown. The apply receipt is read from
  the local `origin/<base>` ref without a fetch: fetch first after a merge. With the tree's
  registered project it also reads the record Keboola keeps of the last apply (`apply_record`);
  a `started` or unknown-outcome record means the next apply refuses until `sync recover` runs.
- `change finish` names `OVERLAPS_OPEN_DRIFT` / `REMOTE_CHANGED_SINCE_BASE` in its refusal:
  merge the Drift PR (or pull) first, never `--skip-checks` around it.
- `sync receipt prs|finalize` and `sync recover` are CI-only too: hidden from `kbagent sync
  --help`, still runnable, documented in `kbagent context sync`.
- `sync reconcile` and `sync drift-merge` are hidden from `kbagent sync --help` (CI-only) but work as
  before.
- Coverage: say "auditable by convention", never "enforced"; drift is scheduled hourly.
  GitHub can delay it by hours. Run `kbagent-drift.yml` manually for an immediate check.
  GitHub disables schedules after 60 days without repository activity. Table data, jobs, tokens, table
  triggers and notifications are not reviewed (snapshots only show them).

## PR-mode apply receipts, recovery and overlap checks

- (since vNEXT) For deletions, distinguish the merged PR author from the person who
  started the workflow. Neither proves who approved the environment. An unconfirmed
  origin has a reason. Never treat a candidate number as a confirmed PR. Deleted
  configurations have no readable version history. A row deletion leaves the parent history.
- (since vNEXT) `sync report` warns when the last successful drift run is older than
  24 hours, absent or unknown. Without `gh` or Actions read access, unknown does
  not mean the workflow never ran. Give existing digest workflows `actions: read`.

*(since vNEXT)*

- A production `sync push` in a PR-mode tree (not `--dry-run`, not a dev branch) refuses with
  `APPLY_RECOVERY_REQUIRED` (exit 1, nothing written) when the last apply did not finish or its
  commit-back never reached git. Do not retry the push: run `sync recover` in a change on the base
  branch and merge it (see `pr-mode-workflow.md` > "Apply receipts and recovery").
- With `--change-description` the push writes `.keboola/receipts/<UTC>-<sha>.json` and the record
  `KBC.kbagent.applyReceipt` (default branch metadata); the apply token must be able to write branch
  metadata, else the push stops before its first write.
- An apply of several merged PRs writes `PRs #41, #42 <sha> by alice, bob: ...`; `sync report` reads
  `pr` (the first) and `prs` (all), `sync drift` treats it as git's.
- In a PR-mode tree `sync plan` and `sync validate` exit 1 with `OVERLAPS_OPEN_DRIFT` (a touched
  config is in an open Drift PR) or `REMOTE_CHANGED_SINCE_BASE` (changed in Keboola since the
  baseline). Read `skipped_checks` before calling a tree clean: without `gh` or with `--offline`
  those two checks did not run.
- `sync drift --open-pr` dismisses the approvals of a Drift PR whose content it changed.
- In GitHub Actions the overlap checks fail when they cannot run (`gh` or the API failed); locally they
  become `skipped_checks` notes.
- In a tree with receipts, `sync drift` judges by the versions the receipts record, not by the change
  description: a UI edit described as `PR #1 ...` is drift.
- `sync recover` never adopts a data app (`manual`): the Data Science API chooses its id.
## Weekly digest, PR labels and `OWNERS.yml`: what they do and do not do

*(since vNEXT)*

- `sync pr-labels` owns the `risk:*` and `area:*` label namespaces: a label with one of those
  prefixes that the plan no longer supports is removed, also one a person added by hand. It never
  adds `kbagent-change` to a Drift PR and never adds or removes `kbagent-drift`.
- The labels describe the PLAN, not the diff: a PR whose plan cannot be computed (no token, fork)
  is not relabelled. A Drift PR usually gets no `risk:*` label: merging it changes nothing in
  Keboola.
- `sync digest-publish` finds its issue by the `kbagent-digest` LABEL plus the marker line; an
  issue that lost the label is not found and a new one is created. Do not edit the first two
  body lines. Run it under the workflow's concurrency group: two runs started at the same moment
  with no digest issue yet both create one (the next run warns `DIGEST_DUPLICATE_ISSUES`).
- Without a signed-in `gh` both commands warn `GH_UNAVAILABLE` and exit 0 with nothing changed --
  read `applied` / `published` in the JSON before saying the labels or the issue were updated.
- `OWNERS.yml` paths are relative to the production tree (`main/`), not to the sync directory or
  the repository. The LAST matching rule wins. A rule that matches nothing is only a warning
  (`OWNERS_RULE_UNMATCHED`) -- check it, a typo silently leaves configurations unowned.
- `generate-codeowners` expands a `component` rule to today's configuration directories: run it
  again after a pull adds configurations of that component. It appends its block to a CODEOWNERS
  that has none, so its rules win over earlier hand-written lines for the sync tree's paths.
- Ownership routes reviews and reports; it is not an access control (CODEOWNERS only takes
  effect when branch protection requires code-owner review).
- `sync digest-publish` refuses a PUBLIC repository (`CONFIG_ERROR`, nothing posted) unless
  `--allow-public`: the digest names authors, PRs, configuration IDs, direct writes and failed
  jobs. Do not add `--allow-public` to the workflow without the user's explicit decision.
- In `OWNERS.yml` a rule whose team has no handles writes a line WITHOUT owners: it removes the
  owners of earlier lines for those paths (nobody is asked to review). A hand-written CODEOWNERS
  line the kbagent block overrides is a `CODEOWNERS_OVERRIDES_MANUAL` warning -- the block always
  comes last.

## `sync preview`: a pull request run in a dev branch

*(since vNEXT)*

- `sync preview` WRITES Keboola: a dev branch `kbagent-pr-<N>`, the PR's configs in it, and jobs
  that cost credits. Ask the user before running it; `--dry-run` reads only.
- It runs the PR's code with a write token: in CI only from the GitHub Environment
  `kbagent-preview` with required reviewers, token `KBC_TOKEN_PREVIEW` as that environment's
  secret only. With `KBAGENT_PREVIEW=1`, a configured `KBAGENT_OUTPUT_CHECK` requests
  preview without a label on open, reopen and push for matching same-repository PRs.
  Otherwise use the label `kbagent-preview`. Never suggest a repository secret.
- Lifecycle: every run deletes and recreates the branch, and only a branch whose description
  carries kbagent's stamp for this repository and PR (`kbagent-preview {"pr": N, "repo": ...}`).
  An unstamped `kbagent-pr-<N>` is `PREVIEW_BRANCH_FOREIGN`: never deleted; tell the user to
  rename or delete it. Pass `--repo` (CI: `$GITHUB_REPOSITORY`) when the checkout has no origin.
- The working tree and `.keboola/manifest.json` are never written (the push goes to a copy).
- What runs is decided from the component ID only, never the folder. Transformations by default,
  flows with `--run-flows` (never a flow with a data app task: in a dev branch it still names the
  production app), extractors and writers never. At most 20 jobs
  (`PREVIEW_JOBS_CAPPED` warning).
- A changed config the push did not write to the dev branch (conflict, remote change) is
  `not_pushed`, an error: kbagent never runs the version the branch inherited from production.
- A job is never killed: past `--timeout` it is `timeout` and keeps running, the rest are
  `not_started` (the first job always starts). Until it ends, `sync preview` and
  `sync preview-delete` refuse with `PREVIEW_BRANCH_BUSY` (`retryable: true`).
- `preview-delete` on a PR with no branch is `status: not_found`, exit 0 (safe on every close).
- The PR comment never quotes job error messages; read them with `--json` or `job detail`.
- Without branched storage, a dev-branch job reads production tables: row counts can be missing
  (`rows_count: null`) or differ from production.

## PR mode: a change of only an encrypted value, and the plan comment

- **A pull request that changes only an encrypted value is applied** *(since vNEXT)*. Before, the check was green,
  the plan said "No changes" and the apply failed with `secret_edit`. Now such an edit is an update
  ("update, encrypted value" in `sync plan`, `secret_only: true` in `sync diff`) when the file, with
  Keboola's current ciphertext put back, equals the file of the last pull or push byte for byte
  (`pull_hash`). No secret and no new hash is stored: the existing baseline is enough.
- **Keboola changed it too** (a secret rotated in the UI), or the file changed in other ways diff
  does not see (a comment, formatting): still held back (`secret_edit`, `SYNC_CONFLICT`), and now
  an error of `sync plan` too, so the pull-request check fails before the apply. Change something
  else in the same file too (git wins), or copy Keboola's value into the file (Keboola wins).
- **A ciphertext pasted into two keys of one file proves nothing** and is held back.
- **The check workflow checks out the full history** (`fetch-depth: 0`), so the plan comment says
  "Changes who must review" when a PR edits `OWNERS.yml` / `CODEOWNERS`. Run `sync ci-init --force`
  to get it; `sync doctor` reports the older workflow as different. The plan comment no longer
  prints an empty "Owners" heading.


### PR mode evidence

*(since vNEXT, #1065)*

Use `change create TITLE --actor autonomous:agent:owner` for delegated work or
`assisted:agent:owner` for collaboration. Only use a known owner. Missing attribution
is unknown. This label is self-declared. Keep the GitHub author separately.
For an isolated test output pass `--verify-output trusted.json` to `sync preview`
and `job run --wait`. Require `verification.status=passed` before reporting verified data.

*(since vNEXT)* In PR mode a held conflict on a dev branch also fails `sync push` with `SYNC_CONFLICT`. Check the exit code and errors even when the write count is zero. Keep the local edit and reapply against a fresh dev baseline.

- (since vNEXT) PR-mode `sync clone` checks the prepared target before creating
  buckets or configurations. `--dry-run` shows credential paths. Encrypt or add
  a reviewed allowlist entry for a public fixture. Fix the prepared copy on retry.
  Manual apply-deletions uses the successful Storage checkpoint. Without evidence, findings block.

- (since vNEXT) Unmarked credentials only warn outside PR mode. In PR mode, validation,
  change finish and push block added or edited files. Unchanged files warn.
  See existing plaintext credentials in sync doctor and sync report. A reverted literal can still be in Git history. Report paths only.
  For confirmed public fixtures see the file-bound exception in the [PR mode guide](pr-mode-workflow.md).

- (since vNEXT) A failed preview can still be merged without branch rules. Require
  `kbagent-check` and, with `KBAGENT_OUTPUT_CHECK`, `kbagent-output-check`. Regenerate workflows
  with `sync ci-init --force` and review the diff. Check both `required_checks`
  and the state writer's `branch_protection` in `sync doctor`. A GitHub Pro
  refusal is a plan limitation. Unknown bypass actors leave enforcement uncertain.
- (since vNEXT) A successful SQL job can fail output verification before apply.
  Read `sync report` → `stopped_before_production` for current-head failures of open
  and closed unmerged PRs. Missing GitHub access means coverage is unknown.
- (since vNEXT) With `KBAGENT_OUTPUT_CHECK` set, fork PRs always fail
  `kbagent-output-check` because preview skips forks. Keep credentials private.
  If `KBAGENT_PREVIEW` is missing or differs from `1`, every PR fails that check.
  `sync doctor` warns about this combination. Secure the preview Environment first.
- (since vNEXT) Replace generic required contexts after the new jobs run. A foreign
  `check` cannot satisfy doctor's `kbagent-check` requirement. Report names stay
  stable across upgrades. A malformed PR produces a warning and only that PR is skipped.
- (since vNEXT) GitHub only returns secret names. Use `sync doctor --workflow apply -p ALIAS`
  with the actual deployment credential. Regenerate workflows to verify each job's own
  credential on the runner. A filtered component list hides configurations from drift.

- **Plain close leaves drift undecided (since vNEXT).** It never restores Git.
  Check `sync report --project ALIAS` on current main, including
  `undecided_drift` and coverage warnings. Review the replacement Drift PR,
  then merge it to keep production or add `kbagent-reject` and close it.
