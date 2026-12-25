# kbagent Error Code Reference

All machine-readable codes emitted via `--json` output.  Every code is a member
of `ErrorCode` in `src/keboola_agent_cli/errors.py`.

This page is the one list of error codes, their exit codes and their error types *(since 1.0.0)*. Other documents link here. `ERROR_CODE_TABLE` in `src/keboola_agent_cli/errors.py` holds the same pairs, and `make check-error-codes` fails when the two disagree ([CLI spec E1, E2](cli-interface-spec.md#E1)).

## Exit codes

| Exit | Meaning |
|---|---|
| 0 | Success. Also a prompt declined at a terminal. |
| 1 | General failure, or a partial failure: at least one item or project failed. |
| 2 | Usage or validation error. |
| 3 | Authentication error. |
| 4 | Network error, a local wait that timed out while the server job keeps running, or an operation that is already running on the server (`MR_MERGE_RUNNING`). |
| 5 | Configuration error, for example no project resolves (`CONFIG_ERROR`). |
| 6 | Denied by a permission policy (`PERMISSION_DENIED`), or a refused random-code confirmation. |
| 7 | The job timed out and a kill was accepted (`JOB_TIMEOUT_TERMINATED`). |
| 130 | Interrupted (Ctrl-C). |

A command that fails with an error code exits with the code's `Exit` value below. A command that processes several items or projects exits 1 when one of them failed, and each failed item carries its own `error_code` ([CLI spec E4, E5](cli-interface-spec.md#E4)).

## Error types

`error.error_type` in the `--json` error envelope is a broad category of the code: `api`, `authentication`, `authorization`, `configuration`, `conflict`, `network`, `not_found` or `validation`. The `Type` column below gives it per code.

## Versioning

| Change | Version impact |
|---|---|
| Add a new code | Minor bump |
| Rename or remove a code | Breaking change: the old code keeps working for at least 28 days, then a minor release removes it ([CLI spec C3, C8](cli-interface-spec.md#C8)) |
| Change the exit code or the type of a code | Breaking change ([CLI spec C1](cli-interface-spec.md#C1)) |

## Code catalogue

### Auth / access

| Code | Exit | Type | Description |
|---|---|---|---|
| `INVALID_TOKEN` | 3 | `authentication` | Storage API token is invalid or expired |
| `ACCESS_DENIED` | 1 | `api` | Token lacks the required permission for this API call |
| `PERMISSION_DENIED` | 6 | `authorization` | Operation blocked by the active kbagent permission policy |
| `MISSING_MASTER_TOKEN` | 3 | `authentication` | Operation requires a master (admin) Storage token (e.g. `token create`, `config oauth-url` pre-flight, and a `semantic-layer` WRITE against a non-admin token -- `semantic-layer` reads work with any valid token since PSGO-282; the Metastore's opaque 401 `Failed to create project scope` was its master-token gate pre-PSGO-282 and is reclassified to this code as a safety net); maps to exit 3 |
| `UNAUTHORIZED` | 1 | `api` | `kbagent serve` rejected the request's Bearer token |
| `AUTH_REJECTED` | 3 | `authentication` | Upstream answered HTTP 401 but its own error text did not blame the credential. Same exit 3 as `INVALID_TOKEN`; rotating the token is not the fix. (The Metastore's `Failed to create project scope` 401 has a known cause and lands on `MISSING_MASTER_TOKEN` instead) |

### Network / transport

| Code | Exit | Type | Description |
|---|---|---|---|
| `TIMEOUT` | 4 | `network` | HTTP request timed out |
| `CONNECTION_ERROR` | 4 | `network` | TCP-level connection failure |
| `RETRY_EXHAUSTED` | 4 | `network` | All retry attempts failed (typically after 429/5xx) |

### API / generic

| Code | Exit | Type | Description |
|---|---|---|---|
| `API_ERROR` | 1 | `api` | Unexpected HTTP error from the Keboola API |
| `NOT_FOUND` | 1 | `not_found` | Requested resource does not exist (404) |
| `ALREADY_EXISTS` | 1 | `conflict` | Resource or file already exists and was not overwritten |
| `VALIDATION_ERROR` | 2 | `validation` | Request failed API-side validation |
| `INVALID_ARGUMENT` | 2 | `validation` | Caller supplied an invalid argument value |
| `INVALID_FORMAT` | 2 | `api` | Input is not in the expected format |
| `USAGE_ERROR` | 2 | `validation` | Incorrect CLI flag combination or missing required argument |
| `CONFIRMATION_REQUIRED` | 2 | `validation` | A command that asks for confirmation ran in human mode without a terminal and without `--yes`. Nothing was changed. Run the command again with `--yes`. An AI agent asks the user first (since 1.0.0) |
| `MANAGE_TOKEN_REQUIRED` | 2 | `validation` | `project refresh` needs a new Storage token for a project and no Manage API token is available: no terminal to ask on, and `KBC_MANAGE_API_TOKEN` is read only with `--allow-env-manage-token`. Reported per project in `projects_failed` (the run exits 1); tokens taken from the global config are still written. Run `kbagent project refresh --project ALIAS` in a terminal (since 1.4.0) |
| `MISSING_PARAMETER` | 2 | `validation` | A required parameter was not supplied |
| `UNKNOWN_ERROR` | 1 | `api` | Catch-all for unclassified errors |
| `UNEXPECTED_ERROR` | 1 | `api` | Per-project fallback in a multi-project command: that project raised an error carrying no code of its own. Other projects in the same run still report their own outcome |
| `HTTP_ERROR` | 1 | `api` | Generic HTTP-layer error in the `kbagent serve` envelope (HTTPException passthrough) |
| `INTERNAL_ERROR` | 1 | `api` | Uncaught exception inside a `kbagent serve` route handler (HTTP 500), or a crash of a CLI command under `--json` (exit 1) |
| `INTERRUPTED` | 130 | `api` | The command was interrupted under `--json`: Ctrl+C (exit 130) or an aborted prompt (exit 1) |

### Configuration

| Code | Exit | Type | Description |
|---|---|---|---|
| `CONFIG_ERROR` | 5 | `configuration` | kbagent config problem (e.g. unknown project alias) |
| `PROJECT_MISMATCH` | 5 | `configuration` | A write, destructive or admin command run inside a PR-mode tree names another project (`--project` or `KBAGENT_PROJECT`), or no registered project is the tree's project (a read only gets the `PROJECT_OUTSIDE_TREE` warning) |
| `NOT_INITIALIZED` | 1 | `api` | `.keboola/manifest.json` not found; run `sync init` first |
| `INIT_ERROR` | 1 | `api` | Error during `sync init` auto-init path |
| `CONFIG_CHANGED` | 1 | `conflict` | A Keboola component configuration changed after the command read it (`data-app writable-tables-add` / `-remove`), so its conditional update answered 412 and nothing was written. `retryable: true`: run the command again, it reads the configuration again *(since vNEXT)* |
| `FEATURE_NOT_ENABLED` | 5 | `configuration` | A client-side pre-flight found the project lacks a required feature flag (e.g. `branches-merge-requests` for `merge-request` writes); the server would answer an opaque 403/404 |

### Jobs

| Code | Exit | Type | Description |
|---|---|---|---|
| `QUEUE_JOB_FAILED` | 1 | `api` | Queue API job finished with status `error` or `warning` |
| `QUEUE_JOB_TIMEOUT` | 4 | `api` | Polling timed out waiting for a Queue job |
| `STORAGE_JOB_FAILED` | 1 | `api` | Storage API async job finished in a failed state |
| `STORAGE_JOB_TIMEOUT` | 4 | `api` | Polling timed out waiting for a Storage async job |
| `QUERY_JOB_FAILED` | 1 | `api` | Query Service job finished in a failed state |
| `QUERY_JOB_TIMEOUT` | 1 | `api` | Polling timed out waiting for a Query Service job |
| `JOB_TIMEOUT_TERMINATED` | 7 | `api` | `job run --wait` timeout expired and the kill request was accepted, or a follow-up read showed the job already finished. `details.job.status` is the last status seen and may still be `terminating`: exit 7 does not guarantee the stop is complete (distinct from `QUEUE_JOB_TIMEOUT`, exit 4, where the kill failed or its result is unknown) |

### Variables

| Code | Exit | Type | Description |
|---|---|---|---|
| `NO_VARIABLE_ROWS` | 1 | `api` | Linked `keboola.variables` config has no rows (fix: `config variables-set`) |
| `MALFORMED_VARIABLES_ROW` | 1 | `api` | Variables row returned by the API is missing a usable `id` |

### Storage

| Code | Exit | Type | Description |
|---|---|---|---|
| `UPLOAD_FAILED` | 1 | `api` | Cloud storage upload to S3/Azure/GCS failed |
| `EXPORT_EMPTY_MANIFEST` | 1 | `api` | Sliced export manifest contains no slices |
| `EXPORT_NO_FILE` | 1 | `api` | Export manifest lists no downloadable file |
| `EXPORT_NO_URL` | 1 | `api` | Export entry has no download URL |
| `NOT_SLICED` | 1 | `api` | Attempted a sliced-file operation on a non-sliced file |
| `FILE_NO_URL` | 1 | `api` | File metadata has no usable download URL |

### I/O

| Code | Exit | Type | Description |
|---|---|---|---|
| `FILE_NOT_FOUND` | 2 | `not_found` | Local file path does not exist |
| `DIR_NOT_FOUND` | 1 | `api` | Local directory path does not exist |
| `READ_ERROR` | 1 | `api` | Error reading a local file |
| `WRITE_ERROR` | 1 | `api` | Error writing a local file |
| `INPUT_ERROR` | 2 | `api` | Invalid or unparseable input data |

### Lineage

| Code | Exit | Type | Description |
|---|---|---|---|
| `NODE_NOT_FOUND` | 1 | `api` | Requested node not found in the lineage graph |

### Sharing

| Code | Exit | Type | Description |
|---|---|---|---|
| `INVALID_SHARING_TYPE` | 1 | `api` | Unsupported bucket sharing type |
| `NOT_LINKED_BUCKET` | 1 | `api` | Bucket is not a linked bucket |

### KAI (AI Service)

| Code | Exit | Type | Description |
|---|---|---|---|
| `KAI_ERROR` | 1 | `api` | AI Service request failed |
| `KAI_NOT_ENABLED` | 1 | `api` | KAI is not enabled on this project |

### Workspace / Query

| Code | Exit | Type | Description |
|---|---|---|---|
| `MISSING_QUERY` | 2 | `api` | No SQL query was provided |
| `WORKSPACE_NOT_FOUND` | 1 | `api` | Workspace not found in the project |
| `WORKSPACE_LOAD_COPY_TOO_LARGE` | 1 | `validation` | `workspace load` refused to COPY a table over the 1 GB guard without confirmation; re-run with `--force` (or `--load-type clone` where the backend supports it) |

### Sync

| Code | Exit | Type | Description |
|---|---|---|---|
| `PARENT_CONFIG_NOT_TRACKED` | 1 | `api` | Row operation references a parent config not in the manifest |
| `VARIABLE_LINK_UNRESOLVED` | 1 | `api` | `sync push` could not resolve a transformation's variables link to a tracked config |
| `LINK_UNRESOLVED` | 1 | `api` | `sync push` could not re-point a shared-code row id or a task `configRowIds` entry to a row created in the same push; the id keeps its old value |
| `SYNC_CONFLICT` | 1 | `conflict` | `sync pull --force` aborted: local and remote both changed since the last pull (`details.conflicts` lists them); or `sync push` refused one config (an `errors[]` entry): it changed in Keboola after push read it, so the conditional DELETE or update answered 412. Run `sync pull` |
| `SYNC_LEGACY_BOUNDARY` | 1 | `conflict` | `sync push` refused one config: the working tree predates statement-boundary tracking, so pushing it would merge separate SQL statements into one. Run `sync pull` first |
| `COMPANION_UNREADABLE` | 1 | `conflict` | `sync push` refused one config: its `pyproject.toml` states no usable `[project].dependencies` list (no key, not valid TOML), `_config.yml` has no inline `packages`, and the remote packages could not be read, so a push would drop them. Fix the file or add `packages` inline |
| `SYNC_LOCAL_FILE_INVALID` | 1 | `validation` | `sync diff` / `sync push` held one config back: its `_config.yml` (or a row's) is not valid YAML, is not a mapping, or has a top-level key sync does not know (`path` names the file). Nothing is created, updated or deleted for that config. Fix the file; put extra configuration keys under `_configuration_extra` |
| `SYNC_LOCAL_FILE_CHANGED` | 1 | `conflict` | `sync push` did not send one config: its `_config.yml` or a companion file changed while push read it, so push could not tell which version to send. Nothing was written for that config. Run `sync push` again |
| `SYNC_DIRECTORY_BUSY` | 1 | `conflict` | Another kbagent run is using this sync directory (`sync` pull/push/diff/status/init/clone/branch-*, `config new --output-dir`, `config rename --directory`), so this run did nothing. `retryable: true`; `details` has `directory` and `lock_file`. Wait for the other run to finish, then run the command again. Never delete `.keboola/lock` |
| `SYNC_PLAINTEXT_SECRET` | 1 | `validation` | `sync validate` found a `#` key in a local `_config.yml` whose value is not `KBC::` ciphertext (an empty value is not reported). `path` names the file, `secret_keys` the keys, never the values. Encrypt it with `kbagent encrypt values` before it is committed |
| `CONFIG_SCHEMA_INVALID` | 1 | `validation` | `sync validate` found a local configuration body (or a row body, against the component's row schema) that the component's JSON schema rejects (the check `config new --push` makes; `enum: []` is skipped). A `warnings[]` entry; an `errors[]` entry with `--strict`. `details` lists each violation by path, keyword and constraint; a value is never quoted |
| `INVALID_SCHEDULE` | 1 | `validation` | `sync validate` found a `keboola.scheduler` configuration the Scheduler service would refuse (cron that is not 5 fields or an `@` macro, unknown timezone, bad `state`, missing target key, unknown key), or whose target configuration is in neither the local tree nor the project |
| `DUPLICATE_SCHEDULE` | 1 | `validation` | `sync plan` / `sync validate`: a new `keboola.scheduler` config in the tree starts a flow (or config) that already has a schedule in the project, so push would create a second schedule and it would run twice. `existing_schedule_ids` names the existing ones. A `warnings[]` entry; an `errors[]` entry with `sync validate --strict`. Pull the existing schedule and edit it instead |
| `SCHEMA_UNAVAILABLE` | 1 | `validation` | `sync validate` could not use a component's configuration schema (the AI Service lookup failed, the schema is malformed, or no keboola.flow schema came back), so the body was not checked against it. A `warnings[]` entry; an `errors[]` entry with `--strict` |
| `CHANGE_REFUSED` | 1 | `conflict` | `kbagent change` refused because of the git state: detached HEAD, uncommitted files outside the sync directory, already inside a change (`change create`), or no open change (`detail` is fine; `finish` / `delete`); or a PR-mode `flow schedule` found a production schedule of the flow that the tree does not track (`details.schedule_ids`; merge the Drift PR or `sync pull` first). Nothing was changed. Fix the state the message names and run the command again |
| `PR_MODE_PROJECT` | 1 | `conflict` | A PR-mode write (`flow schedule`, `flow update`, `config update`, `config row-create` / `row-update` / `row-delete`, `transformation edit`) to the production branch of a project whose PR-mode marker (Storage branch metadata `KBC.kbagent.prMode`, written by `sync init --pr-mode`) is set, run outside that project's PR-mode tree or through `kbagent serve` (HTTP 409). `details.marker` names the repository and sync directory. Nothing was written. Make the change in that repository (`kbagent change create`); for an incident the CLI takes `--direct --reason TEXT` |
| `GIT_COMMAND_FAILED` | 1 | `api` | A `git` or `gh` command that `kbagent change` ran failed (`details.command`, `details.stderr`). What ran before it stays done: re-running `change finish` reuses the commit, the pushed branch and an open pull request. The same code when a `git` or `gh` command of `sync drift --open-pr` / `sync drift-merge` fails, for example a rejected push (`details` has `command` and `stderr`, credentials in URLs redacted). Drift PRs completed before it stay; run the command again |
| `APPLY_RECOVERY_REQUIRED` | 1 | `conflict` | A production `sync push` in a PR-mode tree refused before any write: the last apply (its record, branch metadata `KBC.kbagent.applyReceipt` on the default branch) did not finish, or created configs or rows this tree does not track (its commit-back did not reach git). `details` has `receipt`, `source_sha`, `status`, `directory`, `missing`, `by_name` and `recovery_command`. Run `sync recover` in a change, merge it; nothing is created twice |
| `OVERLAPS_OPEN_DRIFT` | 1 | `conflict` | `sync plan` / `sync validate`: a config the change touches is also in an open Drift PR (`drift_pr`, `drift_pr_url`). Merge or resolve that Drift PR first, then update the branch |
| `REMOTE_CHANGED_SINCE_BASE` | 1 | `conflict` | `sync plan` / `sync validate`: a config the change touches changed in Keboola since the tree's baseline (a concurrent UI edit). Merge the Drift PR that brings it (or `sync pull` on the base branch), then update the branch |
| `GH_UNAVAILABLE` | 5 | `configuration` | `sync drift --open-pr`, `sync reconcile --pr` or `sync drift-merge` needs the GitHub CLI: `gh` is not installed, not signed in (`gh auth login`, or `GH_TOKEN` in CI), or the repository's `origin` is not a GitHub repository (the message says which). Nothing was changed |
| `PREVIEW_BRANCH_BUSY` | 1 | `conflict` | `sync preview` or `sync preview-delete` found jobs still running in the pull request's preview dev branch (`kbagent-pr-<N>`), for example a job an earlier preview left running when its time ran out. kbagent never kills them, so it neither recreates nor deletes the branch. `retryable: true`; `details` has `branch_id` and `job_ids`. Wait for the jobs to end (or stop them with `kbagent job terminate --project ALIAS --job-id ID`), then run the command again. Also when the running-job check could not read every active job (more than 40 pages of 500) |
| `PREVIEW_BRANCH_FOREIGN` | 1 | `conflict` | `sync preview` or `sync preview-delete` found a dev branch named `kbagent-pr-<N>` whose description does not carry kbagent's stamp for this repository and pull request (`kbagent-preview {"repo": ..., "pr": N}`): someone else made it, or another repository's preview of the same PR number. kbagent never deletes or reuses it. `details` has `branch_id`. Rename or delete that branch yourself, or pass the right `--repo` |

### Encryption

| Code | Exit | Type | Description |
|---|---|---|---|
| `ENCRYPTION_FAILED` | 1 | `api` | Secret encryption via the Encryption API failed |

### Flow

| Code | Exit | Type | Description |
|---|---|---|---|
| `SCHEDULE_DELETE_FAILED` | 1 | `api` | Deleting or deregistering a flow schedule failed |
| `INVALID_FLOW_DEFINITION` | 1 | `api` | Flow definition failed schema or semantic validation (`flow new` / `update`), or `flow run` found a flow the job queue refuses for every run (repeated phase or task id, transition to an undefined phase, not exactly one first phase) |

### Data Apps

| Code | Exit | Type | Description |
|---|---|---|---|
| `DATA_APP_BUILD_FAILED` | 1 | `api` | Data app deploy/start poll loop ended in a failed build or setup state, or a newer deploy replaced the deployment |
| `DATA_APP_DEPLOY_TIMEOUT` | 1 | `api` | Polling timed out waiting for a data app deploy or start |
| `DATA_APP_INVALID_GIT` | 1 | `api` | Data app git repository configuration is invalid or inaccessible |
| `DATA_APP_INVALID_SECRET` | 2 | `api` | Data app secret key or value failed validation |
| `DATA_APP_INVALID_REPO` | 1 | `api` | Reserved: repository failed data-app validation (not currently emitted; `validate-repo` reports findings with exit 1) |
| `DATA_APP_REPO_VALIDATION_BLOCKING` | 1 | `api` | Reserved: blocking repo-validation findings (not currently emitted; `validate-repo` reports findings with exit 1) |

### Developer Portal

| Code | Exit | Type | Description |
|---|---|---|---|
| `DP_LOGIN_FAILED` | 1 | `authentication` | Developer Portal login failed (bad credentials or unexpected auth response) |
| `DP_MFA_REQUIRED` | 1 | `authentication` | Developer Portal account requires MFA, which the CLI login flow does not support |
| `DP_APP_NOT_FOUND` | 1 | `not_found` | Developer Portal app not found under the vendor |
| `DP_PUBLISH_REQUIREMENTS_MISSING` | 1 | `validation` | App is missing required fields for publishing (fix via `dev-portal patch` first) |
| `DP_ICON_UPLOAD_FAILED` | 1 | `api` | Uploading the app icon to the Developer Portal failed |

### Programmatic Auth (browser login)

| Code | Exit | Type | Description |
|---|---|---|---|
| `AUTH_NOT_SUPPORTED_ON_STACK` | 5 | `configuration` | Browser login is not enabled on this Keboola stack, or the code path only understands static Storage tokens (`kbc-session://` sentinel rejected) |
| `AUTH_FLOW_TIMEOUT` | 4 | `authentication` | The PKCE callback or device-authorization poll deadline elapsed before the user completed login |
| `AUTH_FLOW_DENIED` | 3 | `authentication` | The user (or the authorization server) denied the login request |
| `AUTH_FLOW_EXPIRED` | 1 | `authentication` | The device code / authorization code expired before it was used |
| `AUTH_BROWSER_UNAVAILABLE` | 1 | `authentication` | No usable browser was found for the PKCE loopback flow (falls back to device authorization) |
| `AUTH_STATE_MISMATCH` | 1 | `authentication` | The PKCE callback's `state` parameter did not match the one generated at login start |
| `SESSION_EXPIRED` | 3 | `authentication` | The programmatic-auth session's refresh token expired or was revoked; run `kbagent auth login` again |
| `SESSION_NOT_FOUND` | 3 | `authentication` | No programmatic-auth session is persisted for this stack; run `kbagent auth login` |
| `AUTH_MFA_INVALID` | 3 | `authentication` | `auth login-password` hit an MFA factor it cannot resolve without a browser (e.g. WebAuthn-only) -- use `kbagent auth login` for that account instead |

### Billing (Pay-As-You-Go)

| Code | Exit | Type | Description |
|---|---|---|---|
| `PAYG_NOT_AVAILABLE` | 1 | `configuration` | The project does not have the `pay-as-you-go` feature, so it has no credit balance; the billing host may not even resolve on this stack |

### Merge requests

| Code | Exit | Type | Description |
|---|---|---|---|
| `MR_NOT_READY_TO_MERGE` | 1 | `conflict` | Merge answered 409 with `storage.mergeRequests.notReadyToMerge`: a project merge lock is held, the MR is in a state that cannot merge, or another MR in the project is already processing. Transient -- retryable, except when the merge request still needs approvals (re-read state `in_review`, a server `approvals` blocker, or the message "X of Y required approvals"): then not retryable, get the approvals first |
| `MR_MERGE_CONFLICT` | 1 | `conflict` | Merge answered 409 with `storage.mergeRequests.validation` (or no code, when the body or the live conflicts list names conflicts or that list cannot be read; a code-less 409 without any is `MR_NOT_READY_TO_MERGE`): configurations changed on both branches; `details.api_error_params.errors` lists them. Not retryable -- resolve the conflicts and merge again |
| `MR_MERGE_RUNNING` | 4 | `conflict` | The re-read merge request is `in_merge` after a not-ready 409 (a merge started earlier: lost response, a concurrent call, the auto-merge scheduler) or after a merge call whose outcome is unclear (5xx, read/write timeout, connection lost after sending; this call may have started it). Not a refusal and not a success: the merge PUT is never repeated and no local cleanup ran. `details.state` / `derived_state`. Not retryable -- do not merge again; poll `merge-request detail` until `merged` (or `approved` if the merge failed) |

### Updates

| Code | Exit | Type | Description |
|---|---|---|---|
| `UPDATED_ACROSS_MAJOR` | 6 | `authorization` | After an automatic update to a higher major version (for example from 0.x to 1.x), the first write or destructive command was refused once, with exit code 6. Every later command runs. Reads before that command run and get the same code as a `warnings[]` entry. Admin commands and an update started with `kbagent update --major` do not refuse. See [migrate-to-1.0.md](migrate-to-1.0.md) |
| `UPDATED_ACROSS_BREAKING` | 1 | `api` | Only a `warnings[]` entry, in the first command after an update, never an error exit: the update crossed versions with `BREAKING:` changelog notes. `versions` lists them. `kbagent changelog --full` shows the notes |

### Row-Level and Column-Level Security

| Code | Exit | Type | Description |
|---|---|---|---|
| `INVALID_CLS_POLICY` | 2 | `validation` | A `cls create`/`update` candidate body (`table`/`dialect`/`rules`/`visible_columns`) failed validation -- either the schema-independent local checks (`subjects`/`groups` not exactly one, a malformed subject, empty or non-identifier `visible_columns`) or the live JSON-Schema check against the metastore's `cls-policy` schema when reachable. The message lists every violation found; nothing was written. Not retryable |
| `INVALID_RLS_POLICY` | 2 | `validation` | An `rls create`/`update` candidate body (`table`/`dialect`/`rules`/`condition`) failed validation -- either the schema-independent local checks (unknown op, `subjects`/`groups` not exactly one, a malformed subject, a `"*"` wildcard that is not the sole entry of its list, or one used against a metastore whose `rls-policy` schema is older than 1.1.0, or `subjects` against one older than 1.2.0) or the live JSON-Schema check against the metastore's `rls-policy` schema when reachable. The message lists every violation found; nothing was written. Not retryable |
