"""Context command - provides compact usage reference for AI agents.

Outputs a text block that any AI agent (Claude, Codex, Gemini, etc.) can
consume to understand how to use kbagent effectively. The command part of the
text (one section per top-level group or command: usage and the first help
paragraph) is generated from docs/cli-manifest.json into
`_context_commands.py` (AG1 of docs/cli-interface-spec.md). The hand-written
parts stay here: the header, the workflow notes per group (`GROUP_NOTES`) and
the tips for agents. `kbagent context <group>` prints one group.
"""

import typer

from .. import __version__
from ._context_commands import ALIASES, COMMAND_SECTIONS
from ._helpers import get_formatter

_HEADER = f"""\
# kbagent - Keboola Agent CLI v{__version__}

## What is kbagent?

AI-friendly CLI for managing Keboola projects. Connect to multiple projects
across stacks, browse configs/jobs/lineage, sync configs as local files,
create workspaces for SQL debugging, and manage dev branches -- all with
structured JSON output for programmatic consumption.

## IMPORTANT: Set Conversation ID

Identify the current conversation/session with a unique id. This is REQUIRED
for platform observability -- all API requests will include the
X-Conversation-ID header.

Pass it as a global flag on every call:

  kbagent --json --conversation-id "<unique-conversation-id>" <command>

Do NOT rely on a standalone `export`. Agent harnesses do not persist shell
state between tool calls, so the variable is gone by the next command -- and a
command starting with `export ...` no longer matches a `Bash(kbagent ...)`
permission allow-rule. To set it once for a whole session, put
KBAGENT_CONVERSATION_ID in the harness's own env block (Claude Code:
settings.json -> env). The flag takes precedence over the env var.

## Quick Start

  # Add a single project -- --token-stdin prompts (hidden) on a TTY and reads
  # a pipe otherwise, so the token stays out of the shell history
  kbagent --json project add --alias my-project --url https://connection.keboola.com --token-stdin

  # Or bulk-onboard all projects from an organization
  KBC_MANAGE_API_TOKEN=xxx kbagent --allow-env-manage-token --json org setup --org-id 123 --url https://connection.keboola.com --yes

  # Explore
  kbagent --json project list
  kbagent --json config list

## Global Flags

  --json / -j       JSON output (always use for programmatic parsing)
  --verbose / -v    Verbose output
  --no-color        Disable colors (auto-disabled in non-TTY)
  --config-dir      Override config directory path
  --deny-writes     Session-only firewall: block the WIDE NET -- every write, destructive, AND admin op (project add/remove/edit, org setup, all storage mutations)
  --deny-destructive  Session-only firewall: NARROW -- block only data-destructive ops in Keboola (delete-table/bucket/column, terminate-job, branch delete). Admin ops (project remove, org setup) stay allowed -- use --deny-writes for those

## All Commands

Use `kbagent <command> --help` for full flag details and examples.

Each `###` section below is one command group (or one top-level command). Its
command list, with every visible option and the first paragraph of the help, is
generated from the command manifest (docs/cli-manifest.json). The `####` notes
after it are hand-written workflow guidance.
`kbagent context <group>` prints one section, for example
`kbagent context storage` (since 1.0.0). A hidden alias such as `mr` works too.

"""

# Hand-written workflow notes per top-level group or command (AG1: the command
# lists come from _context_commands.py). A key must be a key of COMMAND_SECTIONS.
# tests/test_cli.py::TestContext checks it.
GROUP_NOTES: dict[str, str] = {
    "agent": """\
#### Agent Tasks (CLI parity with the `/agents` REST surface)

  Reads/writes <config_dir>/agents.json -- the same on-disk format the
  cron loop inside `kbagent serve` consumes. CLI CRUD + ad-hoc `run`
  work offline; cron firing still requires the live server.

  A task is named with `--task-id`, a run with `--run-id` (run-detail /
  run-events), like `--job-id` and `--config-id` in the rest of the CLI.
  Since 1.0.0 the positional TASK_ID / RUN_ID and `--id` are removed
  (usage error, exit 2, naming the option). 0.x takes the positional form
  and `--task-id` / `--run-id`, so the options work on both.

  agent list
    List all registered tasks (id, name, cron, type, state, last/next run).

  agent show
    Full task detail including the action payload.

  agent create
    Persist a new scheduled task. --manual skips the cron loop. Use
    --definition JSON or --definition-file PATH for the full
    {"type":..., "params":...} JSON envelope when prompts/args grow large. --extra-arg on an ai_agent task is
    honored only when the kbagent process (serve, or this `agent` run)
    has a truthy KBAGENT_ALLOW_AI_EXTRA_ARGS env;
    otherwise the args are dropped with a warning.

  agent update
    Patch one or more fields. Omitted flags leave the field unchanged.
    --manual nulls next_run_at; --auto recomputes it from the cron expr.

  agent delete
    Permanent removal. Run history on disk is preserved.

  agent run
    Trigger immediately. --stream emits live events (one line per event;
    NDJSON in --json mode). --runtime-prompt appends ad-hoc text to an
    ai_agent's persisted prompt for this run only; --runtime-input merges
    arbitrary JSON into the action params.

  agent runs
    Run history (newest first).

  agent run-detail
    Single AgentRun record (status, summary, output, error).

  agent run-events
    Replay the persisted ai_agent event timeline.

  agent test
    Execute an action ad-hoc -- nothing is persisted. Useful for
    sanity-checking a prompt or argv before saving.

  agent cron-preview
    Validate a cron expression and show the next N firings (UTC, max 20).

  agent prompt-improve
    AI-polished single-shot prompt for an unattended agent task. Spawns
    the chosen AI CLI with a meta-prompt; the final `done` event's
    `data.prompt` carries the cleaned body ready to paste into
    `agent create --prompt ...`. --extra-arg follows the same
    KBAGENT_ALLOW_AI_EXTRA_ARGS opt-in as `agent create`.

  See agent-tasks-cli-workflow.md skill reference for full walkthroughs.
""",
    "auth": """\
#### Programmatic Auth (Browser Login) (since v0.80.0)

  Browser-based login (PKCE authorization-code by default; RFC 8628 device
  authorization on SSH/containers/WSL, or with --device-code) as an
  alternative to a long-lived static Storage API token.

  IMPORTANT FOR AI AGENTS: `auth login` (PKCE / device flow) needs a HUMAN
  AT A BROWSER to APPROVE, but driving the command is not the human's part.
  In an ATTENDED session (a human is in the chat) an agent SHOULD complete
  it when its harness has a background shell: run `auth login --device-code
  --stack URL --register-projects` in a BACKGROUND shell capturing stdout
  and stderr (the verification URL and user code go to stderr in every mode,
  since 1.0.0; before, to stdout in human mode), relay the
  URL + code printed before polling starts, then confirm with `auth status`
  (exit 0 = signed in, exit 3 = not yet). NEVER run it in a FOREGROUND tool
  shell -- a ~120s timeout kills the flow mid-flight and the kill tells you
  nothing. NEVER run it from an UNATTENDED task -- nobody is there to
  approve. NEVER re-run it blind: check `auth status` first, or you orphan
  a session. With no background shell available, hand the plain command to
  the user's own terminal. Session tokens are deliberately not readable
  through the CLI. `auth login-password` (below) is the unattended path: it
  is safe to run headlessly given the credentials it needs, and is what
  CI/automation should use to get a full session (as opposed to a
  single-project static Storage token via `project add --token-stdin` /
  `KBAGENT_PROJECT_FROM_ENV`).

  auth login
    Opens the Keboola login page in a browser (or falls back to the RFC 8628
    device flow: prints a short user_code + verification URL) and stores the
    resulting "programmatic session" (kbc_at_* access token + kbc_rt_*
    refresh token) in auth.json (0600), a sibling of config.json. A session
    is USER-scoped: one login covers every project the signed-in user can
    access; the target project for a given command is still selected the
    usual way (--project / KBAGENT_PROJECT / pin) and bound to the request
    via X-KBC-ProjectId. --stack accepts a stack URL or an existing project
    alias (its stack is used). Without --stack, every `auth` command takes
    the stack of KBAGENT_PROJECT, then of the active project, then of the
    sole registered project (since 0.100.0; before, only the active project).
    A KBAGENT_PROJECT that names no registered project is CONFIG_ERROR in
    `auth status` / `auth logout`, and is skipped with a `warnings` entry in
    `auth login`, `login-password` and `register-projects`. --device-code forces the device flow even on
    a desktop with a browser. --register-projects additionally writes every
    accessible project into config.json with the sentinel token
    `kbc-session://{project_id}` (config.json schema and
    CURRENT_CONFIG_VERSION are unchanged; an existing alias for the same
    project+stack is left alone. A suggested alias never collides -- it is
    computed against every existing config.json key and suffixes
    `-{project_id}` past any clash -- so a "skipped" status only arises for
    an alias you force via --alias, or a second alias for an already-registered
    project; an existing entry is never overwritten). Without --register-projects, and on a TTY
    with human output, login now offers the same picker interactively right
    after reporting success -- see `auth register-projects` below for the
    full picker/--all/--project-id/--alias contract, which this shares.
    PKCE auto-falls-back to the device flow ONLY on a pre-exchange
    failure (no loopback browser, callback timeout, SSH/container/WSL
    detected) -- once the browser callback succeeds there is no fallback.
    The browser opens also with --json and without a terminal, as before;
    --no-open uses the device flow and opens nothing (since 1.0.0). A
    foreground `--json auth login` blocks until the user approves, so run
    it in a background shell and check `auth status`.
    Notices, the device panel and hints go to stderr, the result to stdout
    (since 1.0.0; before, notices went to stdout in human mode). Every
    command that processes several items, the fan-out reads included, ends
    with one `Success:` or `Failed: N of M` line on stdout, after its result
    (since 1.0.0), e.g. `Failed: 1 of 3 projects. 2 project(s) read.`
    Before the browser wait, login prints a notice on stderr: it
    waits up to 115 s. If the browser shows the project list and not
    "Login complete", the sign-in cannot return; the way out is Ctrl+C and
    the command the notice names: `kbagent auth login --stack <URL>
    --device-code` for the same stack (plus --register-projects when the
    login used it).
    A 404 from any auth endpoint means browser login is not enabled on that
    stack yet (per-stack feature flag); use a static token instead.

  auth login-password
    Sign in via a password grant -- no browser, safe to run unattended from
    a CI secret-backed workflow. Prefer --password-stdin (or
    KBC_LOGIN_PASSWORD) over --password: a value on the command line lands
    in shell history and process listings. --password and --password-stdin
    are mutually exclusive (ConfigError if both are given). --email/
    --password/--totp-secret also read from
    KBC_LOGIN_EMAIL/KBC_LOGIN_PASSWORD/KBC_LOGIN_TOTP_SECRET env vars
    (same convention as KBC_TOKEN), so a workflow sets them once in a
    step's env: block instead of passing flags. --totp-secret is the
    account's base32 TOTP SEED (from its authenticator enrollment), NOT a
    6-digit code -- kbagent computes the current code itself
    (auth/totp.py, stdlib RFC 6238) so no human ever types a live code.
    Only resolves TOTP-based MFA this way; a WebAuthn/passkey-only account
    gets AUTH_MFA_INVALID and must use `auth login` instead (that ceremony
    needs a real browser). Stores the resulting session in auth.json
    exactly like `auth login` does -- same downstream command support,
    same `project list` "session" auth-mode column, same
    --register-projects contract. AN AI AGENT MAY run this command
    UNATTENDED when given real credentials for this purpose (unlike
    `auth login`, which always needs a human to approve in a browser),
    but must never invent, guess, or reuse credentials from another
    context.
    Storing an account's password (and TOTP seed) as CI secrets is a
    bigger blast radius than one scoped project token -- use a dedicated,
    least-privileged service account, never a real human's own login.

  auth status
    Show the current session's state (live/refreshed/degraded/expired/missing),
    signed-in user, accessible projects, and token expiry. Proactively
    refreshes the access token if it is stale -- a healthy session routinely
    has an expired 1h access token alongside a valid 30-day refresh token.

  auth logout
    Revoke the refresh token server-side and delete the local session from
    auth.json. --remove-projects also removes config.json project aliases
    pointing at this session (sentinel-token projects only -- a static-token
    project sharing the same stack is never touched).

  auth register-projects
    Register accessible projects as local config.json aliases from an
    EXISTING session, without re-running login. Fixes the usability trap
    where `login` prints an accessible-project table but nothing gets
    registered unless --register-projects was passed, and where the
    suggested alias is slugified from the project NAME, never the numeric
    project id (e.g. 9840). Once registered, `--project 9840` resolves to
    that alias too (since 0.96.1; see Tips 3).
    --all registers every accessible project. --project-id ID (repeatable)
    registers specific ones (an id the session cannot access raises a
    ConfigError naming it). Omitting both starts an interactive arrow-key +
    spacebar checkbox picker (every not-yet-registered project preselected;
    up/down or j/k move, space toggles, 'a' selects/deselects all, enter
    accepts, q/esc/ctrl-c cancels), then a single "Edit aliases?" confirm
    (default no) that only opens the old per-project alias prompt if you opt
    in -- each row already shows its suggested alias. On a piped stdin or a
    terminal without real interactive capabilities, this falls back to the
    original typed prompt (numbers / ranges like 1-3 / 'all' / 'none'). This
    needs a real TTY and non-JSON output; in a non-interactive or --json
    context with neither --all nor --project-id, the command fails fast and
    tells you to pass one of them instead of hanging on a prompt. --alias
    ID=ALIAS (repeatable) overrides the suggested alias for a given project
    id in every mode, including as the picker's prefilled default. --yes
    skips only the picker's final "register these N projects?" confirmation.
    Never overwrites an existing config.json entry: a project already
    registered under an alias for this project+stack reports status
    "exists" (no-op, even if you request a different alias -- rename via
    `project edit --new-alias` instead); an alias already claimed by a
    DIFFERENT project or a static-token project reports status "skipped"
    with a note, never clobbered. `auth login` (without --register-projects)
    now also offers this same picker right after a successful login, when
    stdout is a TTY and --json was not passed; otherwise it just prints the
    hint to run this command later. A failure in this optional follow-up
    never changes login's own (already-successful) exit code.

  Storage posture: session tokens live in PLAINTEXT in auth.json (0600), a
  sibling of config.json -- the same posture as the static Storage tokens
  already kept there (deliberate RFC 8628 deviation; see
  docs/programmatic-auth-login-plan.md section 4.2).

  A session now works with nearly every command. `kbagent serve` reaches
  them too -- it delegates to the same already-guarded services -- so a
  session project is usable over the REST API and web UI. Two consequences:
  whoever holds KBAGENT_SERVE_TOKEN acts as the signed-in USER (a session is
  a user credential, not a project one), and a session that expires while the
  server runs answers HTTP 401 with error_code SESSION_EXPIRED, which only a
  human on the host can fix by re-running `auth login`.

  Only three features still fail fast on a sentinel-token (`kbc-session://...`)
  project with AUTH_NOT_SUPPORTED_ON_STACK, naming the static-token fallback --
  they do not understand bearer sessions. SESSION_UNSUPPORTED_FEATURES in
  services/_auth_registration.py is the in-code copy of this list. `auth login`
  and `auth register-projects` print it, and both ship it in --json as the
  additive key session_unsupported_features (`auth status` does NOT carry it):
    - kbagent kai
    - kbagent semantic-layer token --encrypt (Metastore Service)
    - the importable SDK (keboola_agent_cli.Client)

  Everything else now works on a session over bearer auth: the Scheduler
  (flow schedule, flow schedule-remove), Data Streams (stream), Data Science
  (data-app), the rest of semantic-layer, the AI Service (docs query,
  config new, config examples, component detail, flow new/update/validate),
  and Storage bucket sharing (sharing share/unshare, where the Storage API
  enforces the master privilege).

  `dev-portal` is NOT on that list: it authenticates with its own Developer
  Portal identity (`dev-portal identity add`), never a project token, so a
  session project changes nothing there. The whole `flow` group works on a
  session -- `flow list` / `flow detail` are plain Storage calls, `flow new` /
  `update` / `validate` reach the AI Service, and `flow schedule` /
  `flow schedule-remove` reach the Scheduler.

  An older kbagent build has no
  sentinel-token support at all: it gets an opaque 401 on a plain
  `X-StorageApi-Token` call, or a different failure on a token-as-data path
  (e.g. semantic-layer `token --encrypt`, kai, sharing's master-token
  fallback) -- upgrade first.

  New error codes: AUTH_NOT_SUPPORTED_ON_STACK, AUTH_FLOW_TIMEOUT,
  AUTH_FLOW_DENIED, AUTH_FLOW_EXPIRED, AUTH_BROWSER_UNAVAILABLE,
  AUTH_STATE_MISMATCH, SESSION_EXPIRED, SESSION_NOT_FOUND. Exit codes:
  SESSION_EXPIRED / SESSION_NOT_FOUND / AUTH_FLOW_DENIED -> 3 (auth error);
  AUTH_FLOW_TIMEOUT -> 4 (network error); AUTH_NOT_SUPPORTED_ON_STACK -> 5
  (config error since 1.0.0, before: 1 from `auth login`); others -> 1. A session refresh that
  times out or cannot reach the auth service reports TIMEOUT /
  CONNECTION_ERROR -> 4, never a session/config error: a slow auth service is
  a network problem, so do NOT treat it as "log in again". The refresh is a
  single attempt under a short budget by design (a retry would re-present the
  same refresh token); just run the command again.

  In multi-project commands (`data-app list`, `flow list`, `storage tables`)
  a per-project failure keeps its real error_code in the --json `errors[]`
  array instead of being relabelled UNEXPECTED_ERROR -- branch on that code
  to auto-remediate rather than parsing the message text. These readers now
  work on a session project, so a per-project AUTH_NOT_SUPPORTED_ON_STACK
  comes only from one of the three static-only features. Only an exception
  carrying no code at all gets the fallback, and its message is truncated
  because its content is unknown.
""",
    "billing": """\
#### Billing / PAYG Credits (since v0.84.2)

  billing credits
    Read-only PAYG (pay-as-you-go) credit balance of the active project.
    --project (repeatable) names projects, --all-projects reads all of them
    in parallel (since 1.0.0, before that an omitted --project read all). Per-project failures degrade individually
    and never abort the run -- check the "errors" array in --json output.
    A project without the `pay-as-you-go` owner.features flag never touches
    the billing host (it can be NXDOMAIN on non-PAYG stacks) -- it gets a
    per-project error entry with error_code PAYG_NOT_AVAILABLE instead of a
    generic network error.
    Units: the API speaks credits; rows also carry derived minutes
    (1 credit = 60 minutes, matching what the Keboola UI displays) -- never
    hand-convert, use the minutes fields already in the row.
    This command gives the CURRENT BALANCE only. Purchase history / Stripe
    invoice IDs are NOT available -- that data lives on connection.{stack}
    /pay-as-you-go/billing/*, which does not accept a Storage token
    (issue #594, still open). Do not imply invoices are retrievable.
""",
    "branch": """\
#### Development Branches

  branch list
    List dev branches. --project repeatable.

  branch create
    Create dev branch and auto-activate it. Async, CLI waits for completion.
    Exception since 1.0.0: on the environment project `__env__`
    (KBAGENT_PROJECT_FROM_ENV) the branch is created but NOT activated --
    `activated: false` and a warnings[] entry ACTIVE_BRANCH_NOT_STORED. Pass
    `--branch <id>` on every later command, or it runs on production.

  branch use
    Set existing branch as active for subsequent commands (refused on `__env__`:
    pass --branch instead; `branch reset` there is a no-op). Every command that
    then picks a branch names it: `Target: project 'P', branch ID 'NAME' (from
    'kbagent branch use')` on stderr, `targets` in --json (see Tips 2).

  branch reset
    Reset to main/production branch.

  branch delete
    Delete branch (async). Auto-resets to main if it was active. Since 1.0.0 it
    asks for confirmation unless --yes or --json. --dry-run reads the branch and
    deletes nothing.

  branch merge
    Removed since 1.0.0 (deprecated since 0.94.0): it only built a Keboola UI merge
    URL. Merge with `merge-request create` + `merge-request merge` below, or in the
    Keboola UI.

  branch metadata-list
    List all metadata entries on a branch (id, key, value, provider, timestamp).

  branch metadata-get
    Read a single metadata value by key. Exits with NOT_FOUND if absent.

  branch metadata-set
    Set a metadata key/value. Useful for KBC.projectDescription and similar
    dashboard-visible fields. --branch defaults to "default" (main branch).

  branch metadata-delete
    Delete a metadata entry by its numeric ID (from metadata-list).
""",
    "changelog": """\
  changelog
    Show recent changelog (what changed in each version). Default: last 5
    versions, the first sentence of every BREAKING note, plus of the first other
    notes until at least two show; --full (-v) expands every note.
""",
    "cls": """\
#### Column-Level Security (CLS)

Author `cls-policy` metastore objects: one object per protected table, a
`visible_columns` allowlist per rule (unlisted columns are omitted from
that reader's result; masking is not supported). Rules select by
`subjects` (`<idp>|<sub>`) or `groups`, never by email; within a policy an identity several rules
match sees the union of their columns, several policies intersect; there is
no `default`. Sibling of RLS -- same scope default, permissions, checks,
partial update and enforcement path (the Query Service policy engine on a governed
workspace, which composes RLS and CLS); no `setup` wizard. A column policy
alone opens the table for the readers it names (every row, only its columns); a reader it
does not name is refused. With an `rls-policy` too, rows come from the `rls-policy` and columns from the `cls-policy`.

  cls create
    --rules is a JSON array of {subjects|groups,
    visible_columns: [col, ...]} objects. --dry-run prints each selector's
    allowed projection without writing.
""",
    "component": """\
#### Component Discovery

  component list
    List or AI-search available components. --type: extractor, writer, transformation, application.

  component detail
    Show component docs, config schema, and examples count.
    (since 0.90.0) The AI Service indexes the PUBLIC catalog only, so a private
    or deprecated component the project can run (keboola.mcp-server-tool,
    keboola.data-apps) used to 404 here while `component list` showed it. A
    NOT_FOUND now falls back to the project's Storage component catalog.
    documentation_source ("ai_service" vs "storage_catalog") is present on BOTH
    paths and tells them apart; the fallback carries NO configuration examples
    (examples_count / row_examples_count always 0), so check
    documentation_source before reading 0 as "this component ships none".
    NOT_FOUND is still raised when both sources miss.

  component sync-action
    Run a synchronous component action (testConnection, getTables,
    ...) on the dedicated sync-actions service. ACTION_NAME is freeform --
    valid names are component-defined (see component detail synchronous_actions).
    --row-id shallow-merges the row over the root config at TOP level only
    (row parameters/storage keys replace root wholesale -- NOT a deep merge;
    MCP run_sync_action parity). --config-data sends explicit configData
    verbatim and skips the config fetch. Response shape is action-specific
    (opaque pass-through).
    (since 0.89.0) The ROOT configuration's authorization and runtime blocks
    are forwarded into configData as well -- root only (a --row-id never
    overrides them) and only when non-empty. authorization.oauth_api.id is the
    OAuth broker reference the sync-actions service resolves and decrypts, so
    before 0.89.0 sync actions on OAuth / Service-Account components (e.g.
    keboola.ex-linkedin-ads) failed with an opaque empty-body 400.
""",
    "config": """\
#### Configuration Browsing

  config list
    List configs from one/many/all projects. --project repeatable. Branch-aware.
    --include-rows extends each row with full configuration + rows bodies
    (significantly larger payload -- use only when bodies are needed).

  config detail
    Full config detail. TWO MODES:
      - Single (--config-id given): returns the full config dict (shape unchanged).
      - Bulk (--config-id omitted): returns {"configs": [...], "errors": [...]}
        with every config of --component-id. --project repeatable for multi-project
        fan-out (one API call per project, not per config).
    --with-state attaches the runtime state dict. Single: dedicated get_config_state
    call. Bulk: include=state ridesalong (no N+1, still one call per project).
    --branch needs one project: a branch ID belongs to one project.
    Sandbox annotation (since v0.42.0, single-config mode only):
    --component-id keboola.sandboxes adds a sandbox_annotation block with
    sandbox_service_id (the misleading parameters.id) and storage_workspace_id
    (the actual Storage workspace ID -- resolved via workspace list lookup).
    Use storage_workspace_id with `kbagent workspace detail --project P --workspace-id ID`,
    NOT parameters.id (which 404s).

  config update
    Update config metadata and/or configuration content. --set targets a
    nested key (e.g. parameters.db.host=new-host). --merge deep-merges into
    existing config (preserves sibling keys). --dry-run previews changes.
    Paths are always relative to the configuration root. #-prefixed secrets
    auto-encrypt via the Encryption API before write (fail-closed; since
    0.54.0); --allow-plaintext-on-encrypt-failure overrides. --dry-run keeps
    plaintext in the diff. Note --set '#k=v' sets a top-level key; for a
    nested secret use --set 'parameters.#k=v'.
    Auto-normalize (0.28.0+; #245): parameters.blocks[].codes[].script
    strings are silently rewritten to arrays before pushing to Storage --
    SQL transformations split on statement boundaries (state machine
    respects 'string' / "ident" / $$..$$ / -- / # / // / /* */; a
    procedural block such as BEGIN..END or IF..END IF stays one
    statement); Python /
    R / kds-team.app-custom-python wrap as [script]. The result envelope
    gains a normalizations: [{path, action, before_type, after_type,
    after_length}] field listing every change (empty when input was
    already valid). Closes the runtime "Expected array, got string" trap
    that the lax Storage API silently lets through.

  config set-default-bucket
    Set or clear configuration.storage.output.default_bucket on a config without
    raw-mode JSON edits. --bucket/--clear are mutually exclusive. Read-modify-write
    that preserves sibling keys under storage.output and the rest of the config.
    status is "updated" after a write, or "unchanged" (no write, exit 0) when the
    value is already what you'd be setting. The older changed=false stays.

  config rename
    Rename a configuration. Updates name via API. If a local sync directory
    exists (.keboola/manifest.json), renames the directory and updates the
    manifest path. Uses git mv when inside a git repo for cleaner history.

  config delete
    Soft-delete a configuration into the Storage trash (restorable). Branch-aware.
    Locates the config first: one already in the trash is NOT deleted again
    (the raw API would purge it permanently on the second DELETE -- the classic
    retry-after-timeout trap); it reports status "already_in_trash" and exits 0.
    --dry-run reports the located state without writing.

  config restore
    Restore a trashed configuration -- the undo for `config delete`. Only works
    on a config currently in the trash; brings back versions, rows and metadata.

  config trash-list
    List configurations in the trash (what `config restore` can bring back).

  config new
    Default: generate boilerplate config from component schema (scaffold to --output-dir or stdout).
    With --push (0.33.0+): also create the config remotely via Storage API in one shot.
    --push requires a non-empty --name. --no-files skips the filesystem step
    entirely for FIIA-style one-shot creates. Schema validation runs by default when an explicit
    --configuration body is given (fail-closed; --no-validate opts out). Default body is {}
    (empty shell, validation auto-skipped). Works for ALL component types including
    keboola.snowflake-transformation. With --push AND --output-dir the written scaffold
    records the created config's identity (_keboola.config_id) and lands in the subtree
    of the branch the config was created in (--branch or the active branch; the branch
    is registered in the manifest if missing) -- the next sync push adopts the config
    instead of creating a duplicate. With an explicit --configuration body the local
    directory mirrors the pushed (already encrypted) body exactly like sync pull would
    materialize it (real transform.sql/.py extracted from the body) instead of
    placeholder scaffolding. The scaffold also records _keboola.base_config_hash (the
    created config as the API returned it; since 0.99.0, #792 E), so sync diff compares
    it 3-way and push never overwrites an edit made in the UI.

  config clone
    and rebuilding a body by hand -- that drops siblings of parameters (runtime, storage,
    authorization) silently, and a lost runtime.parallelism means Keboola falls back to
    parallelism 1 (issue #587).
    Same project (default): server-side copy; rows and KBC:: encrypted values come along.
    Cross project (--target-project): reassembled client-side. Encrypted values CANNOT travel
    (ciphertext is project-scoped), so the clone is REFUSED until each path is re-supplied via
    --secret PATH=VALUE; they are encrypted in the TARGET project on write. Run --dry-run first
    to list exactly which paths need one. Storage bucket/table IDs are copied verbatim, NOT
    remapped -- use sync clone for that.

  config search
    Search config bodies for string/regex. Reports match location in JSON tree. Branch-aware.

  config examples
    Sample root/row configurations for a component, straight from
    the AI-service component detail (same data the UI shows). --row limits to
    row examples. --json emits {component_id, root_examples, row_examples} --
    structured dicts, ideal as a starting point before config new / row-create.

  config variables-set
    Assign variables to any config. Auto-creates the backing keboola.variables + default row
    on first call and links the parent; subsequent calls update the same row (merge by default;
    --replace for full overwrite). Prefix KEY with # to auto-encrypt as a secret.

  config variables-get
    Read variable values attached to a config. Returns linked, variables_id, values_id, values.

  config variables-clear
    Unlink variables from a config. Does NOT delete the underlying keboola.variables config
    (it may be shared). Delete it explicitly via `kbagent config delete` if needed.

#### Config Metadata (folder organisation + arbitrary key/value)

  config metadata-list
    List all metadata entries on a configuration. Each entry: id, key, value, provider, timestamp.

  config get-metadata
    Read a single metadata value by key. Exits 1 (NOT_FOUND) if absent.

  config set-metadata
    Set (upsert) a metadata key/value on a configuration.

  config delete-metadata
    Delete a configuration metadata entry by numeric ID (from metadata-list).

  config set-folder
    Sets the configuration's `folder` field (no new version). Groups the config in the Keboola UI.
    Pass --name "" to remove the folder assignment. Do not write the KBC.configuration.folderName
    metadata key with set-metadata: the folder is a configuration field now. A stack without
    the field: set-folder exits 5 FEATURE_NOT_ENABLED; sync push/clone add a
    `folder_not_supported` entry to warnings[].

  config row-create
    Create a new configuration row. Returns the new row ID. Optional --configuration takes inline JSON; --configuration-file reads a file (- for stdin). #-prefixed secrets auto-encrypt before write (fail-closed; since 0.54.0).

  config row-update
    Update an existing configuration row. Pass only the fields you want to change. #-prefixed secrets auto-encrypt before write (fail-closed; since 0.54.0).

  config row-delete
    Delete a configuration row. Destructive; --yes to skip confirmation prompt.

  config oauth-url
    Return the OAuth authorization URL for a component that uses OAuth authentication.
    Open the URL in a browser to complete the OAuth flow.
    Opens it in the default browser in interactive human mode (never with --json); --no-open only prints it (since 0.99.0).

  config state-get
    Read a configuration's runtime state (the same dict --with-state attaches
    to config detail). Without --row-id returns the root config's state; with
    --row-id returns that row's state. For row-based components the root
    state is unused -- read/write the row state instead.

  config state-set
    Write a configuration's runtime state via the dedicated PUT .../state
    endpoint (branch-scoped). --state must be a JSON object under 4 MB.
    --row-id targets a row's state instead of the root. --dry-run previews
    the current-vs-new diff without writing. status is "updated" after a
    write, or "unchanged" (no write, exit 0) when the new state equals the
    current one; the older changed key stays. Guarded write: prompts for
    confirmation unless --yes or --json. Use this to seed/reset/backfill
    state (e.g. seeding a dev branch's lastImportId before testing
    changed_since: adaptive) -- `config update --set 'state...'` does NOT
    reach this endpoint (see gotchas).
""",
    "context": """\
  context
    Without GROUP: this whole reference. With GROUP (since 1.0.0): one
    section, for example `kbagent context storage` -- a top-level group or
    command, or a hidden alias such as `mr` or `sl`. An unknown GROUP is
    INVALID_ARGUMENT (exit 2) and the message lists the valid ones. Under
    --json, `data.context` holds the text and `data.group` the section name
    (null for the whole reference). On 0.x, `context` takes no GROUP.
""",
    "data-app": """\
#### Data Apps (Python/JS by default; Streamlit via --type)

Lifecycle for `keboola.data-apps`. New apps default to `--type python-js`
(Python, Node, or both), the recommended runtime. Combines the Storage API (config body --
git block, slug, runtime size, encrypted secrets) with the Data Science API
(/v2/apps -- app record, deployments, state, URL). Every deploy pins an
explicit Storage config version, never the empty shell the create writes.
To start or restart an app from a flow, add a `keboola.data-app-control` task
(`configData.parameters.appId`, optional `forceRestart`). Do NOT run
`keboola.data-apps` as a job.

  data-app list
    List data apps across one or many projects. Merges Data Science /apps
    index with Storage config names. Multi-project parallel.

  data-app detail
    Full merged view: state, url, deployed configVersion, slug,
    runtime size, git settings (PAT redacted as <encrypted>).

  data-app create
    Create + configure + deploy in one call. Default `--auth password` mints
    a 20-char hex simpleAuth password during the deploy. With --wait the
    password is delivered like `data-app password` once the app runs (see
    there); --copy / --reveal need --wait and a deploy. --dry-run accepts
    the same flags and adds `password_delivery` (prompt|clipboard|stdout).
    PAT input (private repo): env var (recommended) > file > pre-encrypted.
    Pre-encrypted PATs MUST start with KBC::Project (project-scoped KMS).
    --git-auth organization (1.1.0) replaces the PAT for a private GitHub repo:
    the git block is {repository, branch, authType: organization, private:
    true} and holds NO credential -- the platform mints a short-lived read-only
    token from the Keboola organization's GitHub App connection at deploy.
    Needs an https://HOST/OWNER/REPO URL (github.com or a GitHub Enterprise
    host the stack is configured for; the stack, not kbagent, checks the host).
    Mutually exclusive with --git-public, --git-username, --git-pat-* and
    --use-managed-git-repo. A host or repo the organization's GitHub App does
    not cover fails at DEPLOY time, not at create.
    Cleanup-in-finally if PUT or initial deploy fails (orphan shell deleted
    by default; --keep-on-failure preserves it for forensics).
    --use-managed-git-repo (0.65.0+) provisions an EMPTY Keboola-hosted repo
    instead of cloning an external one; create writes no git block, forces
    --no-deploy, mutually exclusive with --git-repo and all --git-*/PAT flags.
    Managed deploy works via: create --use-managed-git-repo ->
    git-credentials-create --type http_token --permissions readWrite + push
    code to the `main` branch of the managed repo URL -> deploy. The platform
    injects the clone credentials at deploy time, so no credential wiring is
    needed. Deploy writes the git block itself (0.99.0+, CLI-15): for a managed
    app with no parameters.dataApp.git it backfills repository URL + branch
    into the Storage config, then pins the new version. The branch is
    deploy --git-branch; without it, `main` for an app with no runs, and a
    VALIDATION_ERROR before any write for an app that has runs (its branch
    is unknown -- pass --git-branch with the branch the code is on). The
    platform provisions the workspace only when that block exists. The result
    has git_backfilled: true, git_branch and a warnings[] entry; code on any
    other branch is not deployed.
    --workspace (0.87.0+, DEFAULT ON) writes runtime.workspace.enabled=true --
    the single switch that makes the platform provision the ephemeral workspace
    and inject WORKSPACE_ID / QUERY_SERVICE_URL / KBC_WORKSPACE_MANIFEST_PATH.
    Any app that reads Storage needs it. Before 0.87.0 kbagent never wrote it,
    so apps deployed, reported state=running, passed the health probe, and then
    served no data, with NO platform-side diagnostic: verify by reading
    `config detail` -> `configuration.runtime`, not by grepping `data-app logs`
    (a `Missing env vars: WORKSPACE_ID` line comes from the app's own code, so
    its absence rules nothing out). Pass --no-workspace only for an app that
    never touches Storage. Retrofit an existing app with:
      kbagent config update --project P --component-id keboola.data-apps
        --config-id ID --merge --set 'runtime.workspace.enabled=true'
    then redeploy (deploy pins the LATEST version, so the change takes effect).

  data-app deploy
    With --wait on a password app (0.96.1+): the password is delivered like
    `data-app password` (the c prompt in a terminal, which then waits for
    Enter or 120 s; --copy / --reveal need --wait). Without a flag and
    without the prompt (no terminal, --json) nothing is read: output as
    before. With a flag, JSON adds only ui_url, password_delivered_to
    (+ password with --reveal); a failed password read or a non-password
    app with --copy is a `warnings[]` entry, exit 0.
    POST /v2/apps/{id}/deployments pinned to a Storage config version and
    promoted to production. Default reads the latest Storage config version
    and pins to it; --config-version pins an older version (rollback) and
    skips the git-block backfill. --git-branch only sets the branch of
    that backfill; it has no effect otherwise. --wait blocks until the new
    deployment serves production.

  data-app start
    Wake a suspended or disabled data app at the deployment production
    already serves. Distinct from deploy: does NOT bump the version.

  data-app stop
    Suspend a running data app now. Preserves URL and Storage config; the
    next request to the URL wakes it again.

  data-app delete
    Delete the app: stops its deployments, Storage config to the trash.
    URL is permanently retired. Confirmation prompt unless --yes.

  data-app password
    Give the user the password of a password-protected app WITHOUT printing
    it (0.96.1+; older versions printed it and needed a Manage API token).
    Project token only (static or session), no Manage token. In a terminal
    (human mode, stdin + stdout a TTY, not a background job) it prints the
    links `Open the app:` (`app_url`) and `Configuration:` (`ui_url`), then
    waits: `c` copies the password, Enter / Esc / q finishes, 120 s timeout.
    Without a terminal or with --json there is no prompt: only --copy copies
    it (the clipboard tool gets it on stdin). Nothing copied -> exit 0 with
    `password_delivered_to: null`; `ui_url` is the Keboola UI page that shows
    the password under Open App. --reveal prints it (human + JSON,
    `password_delivered_to: "stdout"`); --reveal + --copy = INVALID_ARGUMENT.
    --open also opens `app_url` in the browser (`app_opened`). JSON keys:
    project_alias, app_id, auth, app_url, ui_url, password_delivered_to,
    app_opened, message (+ password with --reveal). VALIDATION_ERROR when the
    app's auth is not `password` (e.g. oidc, public); NOT_FOUND when the app
    has no password yet. The Keboola UI can reset the password.
    BREAKING: scripts that read `.data.password` must add --reveal (without
    it the key is absent, exit 0); REST clients pass reveal=true;
    KBC_MANAGE_API_TOKEN / --allow-env-manage-token are no longer used here.
    AGENT RULES -- the password must not go into the chat:
      1. Recommend that the user runs `kbagent data-app password --project P
         --app-id ID` in their own terminal window (not through you, not
         through Claude Code's `!` mode) and presses c. Recommend
         `kbagent data-app deploy --project P --app-id ID --wait` there
         only when a deploy is needed anyway (c after the deploy); a deploy
         restarts the app, so never redeploy just to get the password.
      2. Offer to run it yourself with --copy (plus --wait on create /
         deploy); say that the password then replaces the clipboard content
         but does not go into the chat. When `password_delivered_to` is
         null, give the user `ui_url`.
      3. Do not pass --reveal unless the user asks for it, and warn first
         that the password then goes into the chat history.
      4. Never read the clipboard (pbpaste, `xclip -o`, wl-paste,
         Get-Clipboard), never get the password another way (`kbagent http`,
         curl, `serve` with reveal=true), never ask the user to paste it into
         the chat, never repeat it.

  data-app logs
    Tail the container log buffer (Data Science /apps/{id}/logs/tail).
    Plain-text body covering the full spin-up trace ([TIMING] git_clone,
    Cloning into /app, uv install, supervisord boot, runtime stack traces).
    Default --lines 500; pass --lines 0 to fetch the full current buffer
    (no server-side cap). --lines and --since are mutually exclusive;
    --since requires a timezone (Z or +00:00). App must be running or
    recently-stopped -- never-started apps return 400 "App X is not
    running"; recover with 'kbagent data-app start' or 'data-app deploy'.
    Closes the gap where the upstream keboola-mcp-server's get_data_apps
    tool hardcodes a 20-line cap on log output (structurally too small to
    capture a healthy spin-up). The log buffer can echo runtime secrets
    the app printed to stdout/stderr -- consider hygiene before piping
    --json output into AI agent context.

  data-app runs
    List deployment attempts (runs) newest-first with failure_reason +
    startup_logs, including setup-phase failures (e.g. git-clone errors)
    that produce no container logs. Works on never-started/failed apps
    where 'data-app logs' returns HTTP 400 -- the canonical way to find
    WHY a deployment failed. Project storage token only.

  data-app secrets-set
    Encrypt and write '#'-prefixed secrets into parameters.dataApp.secrets.
    Per-project KMS via the Encryption API; ciphertext does not cross
    projects (writeup §8). Read-modify-write at the service layer to
    preserve sibling keys; never use Storage merge=True for nested edits.
    The runtime exposes each key as an env var with '#' stripped, '-'
    replaced with '_', uppercased ('#my-api-key' -> 'MY_API_KEY').
    Adding a secret bumps the Storage version; the running container
    keeps the OLD config until the next 'kbagent data-app deploy'.

  data-app secrets-list
    List the keys in parameters.dataApp.secrets with derived runtime
    env-var names. Never echoes encrypted ciphertext in full and never
    decrypts. --show-fingerprint includes a short fingerprint per key.

  data-app secrets-get
    Show ONE key from parameters.dataApp.secrets. Leading '#' is OPTIONAL
    -- the block holds both encrypted secrets (#) and plain env-var
    values, both enumerated by secrets-list. ENCRYPTED secret -> metadata
    only (encrypted: true, value: null); the decrypted plaintext is NEVER
    echoed (Encryption API has no decrypt endpoint). PLAIN value -> the
    literal value (encrypted: false), already visible via config detail.
    NOT_FOUND on absent key (exact match); never enumerates siblings.

  data-app secrets-remove
    Remove one or more keys (encrypted secrets OR plain env vars; leading
    '#' optional). Idempotent (missing keys -> exit 0, removed: 0).
    Destructive: a removal can break the running app at next deploy if it
    depends on the value. Confirmation prompt unless --yes or --json.

  data-app writable-tables-list / writable-tables-add / writable-tables-remove
    Writable Tables: the app writes back to Storage. Each is a
    {"destination": TABLE_ID, "unload_strategy": "direct-grant"} entry of
    storage.output.tables; at DEPLOY time the platform grants the app's
    workspace write access to it (never auto-deployed: run `data-app deploy`).
    Prerequisite: runtime.workspace.enabled=true (create --workspace, the
    default) and an app that is NOT governed (rlsPolicies / clsPolicies: a
    governed workspace refuses writes); both are warnings[], exit 0. The
    platform never creates a table: add (and create --writable-table) refuse
    a missing table or bucket, an alias table and a read-only, linked or
    external-schema bucket (VALIDATION_ERROR, exit 2). remove checks only the ID format, so
    it also drops a table that is gone. add/remove write only while the
    config is at the version they read; else CONFIG_CHANGED (exit 1,
    retryable, nothing written): run again. Never put a Storage API token into
    app secrets to write to Storage; use writable tables.

  data-app validate-repo
    Pre-flight check that a git repo follows the Keboola data-app
    Golden Rule (https://help.keboola.com/data-apps/python-js/). Walks
    the repo via GitHub Contents + Trees API (<=5 calls -- 1 tree +
    up to 4 contents -- regardless of
    repo size); each check emits BLOCKING / WARN / OK with a help-doc
    citation. --type currently restricted to python-js; streamlit /
    pure-Python / R / Node-only follow-up. --strict treats WARNs as
    failures (exit 1). Reads the repo anonymously or with YOUR PAT only --
    organization GitHub auth is never used here, so a repo an app clones via
    --git-auth organization needs a PAT that can read it to be validated.

  data-app git-repo
    Show the clone URLs (ssh_url / https_url) of the app's configured git
    repository plus is_managed_git_repo (sandboxes-service
    GET /apps/{id}/git-repo). Read-only; project storage token only.
    GOTCHA: returns 409 "no Git repository configured" until the app has
    been DEPLOYED at least once -- the git block is synced from the Storage
    config into the Data Science app record at deploy time, so a fresh
    --no-deploy app has no git repo from the service's point of view.

  data-app git-credentials
    List the credentials of the app's MANAGED git repository (id, type,
    permissions, name, owner_admin_id, created_at). The secret is NEVER
    returned here. Needs an admin storage token. External repos (the kind
    `data-app create --git-repo` produces) have no managed credentials.

  data-app git-credentials-create
    Mint a git credential for the app's MANAGED git repository. ssh_key
    requires a public key; http_token returns a ONE-TIME secret printed
    once and never retrievable again. Requires
    an admin storage token. Apps created via `data-app create --git-repo`
    are EXTERNAL (not managed) -> 409 "no managed Git repository".
    Confirmation prompt unless --yes or --json.

  data-app git-auth-set
    Switch an EXTERNAL repo to organization GitHub auth (1.1.0). Since 1.4.5 it
    sends the stored repository with auth organization to git-repo/change (the
    service removes username / #password / #sshKey); dry_run shows `request`.
    Needs an admin Storage token. --branch must be the app's own branch (omit it).
    Do not use `config update --merge --set` for this. --git-repo replaces the URL
    (an ssh:// URL must become https://HOST/OWNER/REPO), --git-branch the
    branch. status: switched | unchanged (already on org auth, no write) |
    dry_run. Never deploys: run `data-app deploy --wait` after it. Refuses a
    Keboola-managed repo and a dev-mode app (VALIDATION_ERROR, no write); its
    message names git-change.

  data-app git-change
    Make ANY Git-related change of an existing app (repository, branch,
    entrypoint, Git auth) with this command, never by editing the Git section
    of its configuration. Switches an app between a Keboola-managed and an
    external Git repository (1.4.5): `--git-repo URL` (external) or `--managed`. Never copies code and
    never deploys (--deploy deploys the new config version afterwards). Copy
    the code first: git-credentials-create --permissions readOnly, git clone
    --mirror, then git push URL --all and git push URL --tags (not --mirror).
    After leaving the managed repository it will be deleted and its credentials
    stop working at once: update every reference to it (clones, remotes, CI,
    scripts). Destructive: run --dry-run, show its warnings[], then ask.
    A 5xx or timeout may mean done: run the same command again. Omitted
    --git-branch / --entrypoint / auth keep the stored value. Secrets: --git-pat-file /
    --git-pat-env / --git-pat-stdin, --git-ssh-key-file / --git-ssh-key-stdin; never argv.
    status: changed | unchanged (nothing to change, exit 0) | dry_run. A 409
    has details.reason (openDrafts, targetUnreachable, branchNotFound, appBusy,
    configurationChanged, configurationNotFound, managedRepositoryNotFound); appBusy
    is retried 3 times first. Needs an admin storage token.
""",
    "dev-portal": """\
#### Developer Portal

  The `dev-portal` command group talks to `apps-api.keboola.com` (the Keboola
  Developer Portal) and lets component developers register and update components
  without leaving the terminal.

  **Safety contract**: reads are unrestricted. Writes (`create`, `patch`,
  `upload-icon`, `publish`, `deprecate`) always print the full pending request
  and then require the user to type a random hex code on a real TTY. There is
  no `--yes` flag and no env-var bypass; non-TTY shells exit 6. Use `--dry-run`
  to get a clean exit-0 preview (the agent-safe path).

  **Identity management** -- portal logins are stored per-alias in `config.json`:

    kbagent dev-portal identity add --alias vendor-keboola \\
      --username service.keboola.xxxxx --password ... --vendor keboola \\
      --role-hint vendor    # default; restricts PATCH to vendor endpoint
    kbagent dev-portal identity add --alias admin-keboola \\
      --username admin@keboola.com --role-hint admin --password-stdin
    kbagent dev-portal identity use vendor-keboola

  **`role_hint` is load-bearing**: `vendor` (default) routes
  `dev-portal patch` to `PATCH /vendors/{vendor}/apps/{app}` (restricted
  schema); `admin` routes it to `PATCH /admin/apps/{app}` (permissive
  schema). The admin endpoint is the **only** way to set the 9 fields
  apps-api `.forbidden()`s on vendor: `complexity`, `categories`, `category`,
  `features`, `forwardToken`, `forwardTokenDetails`, `injectEnvironment`,
  `processTimeout`, `requiredMemory`. Sending any of those with a `vendor`
  identity fails fast at preflight with the exact command to switch
  identity (server-side it would have returned a misleading 422 saying
  "must be one of: easy, medium, hard"; that message is a known apps-api
  bug -- the field is actually `forbidden()`, not enum-validated).

  **`--password-stdin`** works on TTY (hidden line-based
  prompt, Enter to confirm) AND on a pipe (`echo $PASS | … --password-stdin`,
  reads to EOF). Pre-0.51.1 the flag hung interactively because it always
  waited for EOF.

  **Read commands** (unrestricted; good for peer-config research):

    kbagent --json dev-portal list --vendor keboola
      List all apps for a vendor. Use for peer research: compare how existing
      extractors configure uiOptions, encryption, defaultBucket, etc.

    kbagent --json dev-portal get --app keboola.ex-db-mysql
      Full portal entry for one component. Pull two peers and compare.

  **Write commands** (require random-code TTY confirm; use --dry-run first):

    kbagent dev-portal create --vendor V --data FILE [--dry-run]
    kbagent dev-portal patch --app VENDOR.APP_ID (--data FILE | --property KEY ...) [--dry-run]
    kbagent dev-portal upload-icon --app VENDOR.APP_ID --file PATH [--dry-run]
    kbagent dev-portal publish --app VENDOR.APP_ID [--dry-run]
    kbagent dev-portal deprecate --app VENDOR.APP_ID [--dry-run]

  **Identity lifecycle**:

    kbagent dev-portal identity add / list / remove / edit / use / current / verify

  **Identity selection**: pass `--identity <alias>` on any command, or set the
  default with `dev-portal identity use <alias>`.
""",
    "docs": """\
#### Documentation Q&A

  docs query "QUESTION"
    Answer a natural-language question from the Keboola documentation via the
    AI Service (server-side RAG; no local corpus). Returns the answer text
    plus source URLs. --json emits {query, text, source_urls}. Unlike
    `kai ask` this does NOT see project data -- it is documentation-only,
    works with any token, and is the right tool for "how do I ..." questions.
""",
    "doctor": """\
  doctor
    Health checks (no --fix since 0.85.0 -- it only installed the MCP server).
    Inside a sync working tree, the sync_secrets check warns about
    in-sync configs that still hold plaintext #-secrets (#378); skipped outside a
    sync tree. The mcp_tool_tasks check FAILs on agent tasks still using the
    removed `--type mcp_tool`; recreate them as `--type cli_command`.
""",
    "encrypt": """\
#### Encryption

  encrypt values
    Encrypt #-prefixed secret values via Keboola Encryption API (one-way, no decrypt).
    Scope: project-scoped ProjectSecure cipher, bound to this project + component.
    The prefix is cloud-specific: KBC::ProjectSecure:: (AWS), ::ProjectSecureGKMS::
    (GCP), ::ProjectSecureKV:: (Azure) -- match the family, never one literal.
    Use when ciphertext must exist before a `config update` / `config new` /
    `config clone` write.
    --values takes inline JSON; --values-file reads a file (- for stdin). `@` reads no file.
    Already-encrypted values (KBC:: prefix) pass through unchanged.
""",
    "feature": """\
#### Feature Flags

  Requires a SUPER-ADMIN Manage API token (same kind as `org setup`). Same
  default-deny token policy: interactive hidden prompt by default; pass
  top-level --allow-env-manage-token to read KBC_MANAGE_API_TOKEN from env.
  --project resolves the stack URL (and, for project ops, the numeric
  project_id) from config -- the alias is the only handle you pass.

  feature list
    Stack-wide feature catalogue (GET /manage/features).
  feature project-show
    Features assigned to a project.
  feature project-add
  feature project-remove
    Enable / disable a feature on a project. add=admin, remove=destructive.
  feature user-show
  feature user-add
  feature user-remove
    Per-user features (GET/POST/DELETE /manage/users/{email}/features).
""",
    "flow": """\
#### Flows (Conditional Flows -- keboola.flow only; orchestrator dropped in 0.57.0)

  flow list
    List conditional flows (keboola.flow) across projects. Legacy keboola.orchestrator
    flows are NOT listed; their count is surfaced as legacy_orchestrator_count + a warning.
    --with-schedules enriches each row with {schedule_id, cron, timezone, enabled}
    entries from keboola.scheduler (one extra API call per project, NOT per flow).

  flow detail
    Show phases, transitions (next[].goto + conditions), typed tasks, and full configuration.

  flow schema
    Plain: print the offline conditional-flow YAML template. --full with --project
    fetches the live JSON Schema from the stack (source=live); --full WITHOUT
    --project serves the bundled authoritative snapshot (source=bundled,
    since 0.73.0 -- previously an error).

  flow examples
    Bundled example flow configurations (vendored from
    keboola-mcp-server), fully offline. Default keboola.flow (conditional);
    keboola.orchestrator serves legacy examples with an informational-only
    warning (kbagent cannot create or edit orchestrator flows). --json emits
    the bare list of example configs.

  flow validate
    With --project: fetch the live schema from the stack -> full structural + semantic
    validation (fetch failure degrades to semantic-only + a note). Without --project:
    semantic-only validation + a note that structural validation was skipped (no schema
    source). Exit 0 valid, exit 2 on errors. --json adds {valid, errors, warnings, notes}.

  flow new
    Create a new conditional flow. --definition (inline) or --definition-file PATH (- for
    stdin) takes YAML/JSON with 'phases' and 'tasks' keys.
    Validated against the LIVE conditional-flow schema fetched from the stack
    (INVALID_FLOW_DEFINITION on failure). A schema-fetch failure does NOT block the write:
    structural check skipped, semantic checks still run, a warning is surfaced.
    IDs are STRINGS; phases use next[].goto (a phase id or null); tasks are typed
    (job/notification/variable). Execute with: flow run --flow-id ID.
    Omit the definition to create an EMPTY flow on purpose; a given definition that
    is empty, null, has a key other than phases/tasks, or has no phases is refused
    (VALIDATION_ERROR exit 2 / INVALID_FLOW_DEFINITION exit 1), nothing written.
    Fill an empty flow with ONE flow update carrying the phases AND their tasks.

  flow update
    Update a flow's name, description, or phases/tasks. --definition / --definition-file
    replaces the side(s) it carries (phases and/or tasks); the other is kept.
    Omitting the definition leaves the flow body unchanged. Validated against the live conditional-flow
    schema on write (merge-aware; INVALID_FLOW_DEFINITION on failure; schema-fetch failure ->
    semantic-only + warning).
    Both flow new and flow update rewrite submitted legacy keboola.data-apps tasks into
    keboola.data-app-control tasks and warn per rewrite (since 1.4.6). Phase-only updates
    leave existing tasks unchanged.

  flow delete
    Soft-delete a flow into the trash. Does NOT remove associated keboola.scheduler configs.
    Run 'flow schedule-remove' first if you want to clean up schedules. A flow already
    in the trash answers status "already_in_trash", exit 0, and is not deleted again.

  flow schedule
    Upsert a cron schedule: updates the existing keboola.scheduler config if one exists, creates one
    otherwise. Calling twice with a new cron replaces the old schedule — no duplicates created.
    The config is then activated on the Scheduler Service so the cron trigger fires; an activation
    failure (e.g. token cannot manage schedules) keeps the config written, sets activated=false, and
    surfaces a warning (exit stays 0). Re-run with a capable token to activate.

  flow schedule-remove
  flow triggers
    # Cron schedules AND table triggers in one call. Cross-project triggers are
    # NOT checked -- the result says so via cross_project_triggers_checked=false
    # rather than returning an empty list. Table triggers are production-only.
    Remove all schedules bound to this flow: each schedule is deregistered from the Scheduler
    Service, then its keboola.scheduler config is deleted. Idempotent: safe to run when no
    schedules exist.

  flow run
    Run a whole flow, or only some tasks: --task-id (repeat) and/or --from-phase-id (that phase
    plus the phases reached by DEFAULT transitions -- never conditional ones). A partial run does
    NOT evaluate conditions: every selected task runs, also after a failure, and the flow status
    can hide a failed task. Run --dry-run first (reads the flow, creates nothing; selection.phases
    is membership, not execution order). With --wait read failed_task_ids / task_results: exit 1
    when a selected task failed or left no result; when the flow job itself ended in error
    (QUEUE_JOB_FAILED) they are in error.details. A --timeout never stops the job (exit 4).
    Refused before any job is created, --dry-run too, because the job queue would refuse it:
    a repeated phase/task id, a goto to an undefined phase or not exactly one first phase
    (INVALID_FLOW_DEFINITION, exit 1); a selected phase the first phase cannot reach, or
    needed phases that form a loop (INVALID_ARGUMENT, exit 2). Only the selected tasks run.
""",
    "http": """\
#### Self-call HTTP (inside `kbagent serve` subprocesses)

  http get
  http post
  http patch
  http delete
    Raw HTTP client against the running `kbagent serve`. Reads KBAGENT_SERVE_URL +
    KBAGENT_SERVE_TOKEN env vars (auto-injected into AI-agent / cli_command
    subprocesses by the scheduler). Example:
      kbagent http get /openapi.json     # browse server's OpenAPI schema
      kbagent http get /projects         # list projects via HTTP
      kbagent http post /agents/test --body-file task.json
    Prefer this over forking `kbagent` CLI inside scheduled-agent tasks --
    `kbagent http` calls the serve directly so you always see the same config
    the operator configured (not the global ~/.config one). Outside a serve
    subprocess context the command refuses to run.
    Serve routes (since 1.0.0): a route that takes `branch_id` uses the active
    branch (`branch use`) when it is omitted, as the CLI does. Send
    `branch_id: 0` for production. A list route (GET /configs, /jobs, ...)
    without `project` reads the active project. Pass all_projects=true for
    all projects. A destructive route on the active branch adds a
    TARGET_FROM_ACTIVE_CHOICE warning. An error body carries "targets" and the CLI
    error fields (code, error_type, message, project, retryable). Its HTTP
    status follows error_type. The four partial updates use PATCH (PUT
    /semantic-layer/items/..., /merge-requests/{project}/{id},
    /data-apps/.../secrets, the merge of /configs/.../variables). Since 1.0.0 the
    old PUT answers HTTP 405, and the message names PATCH. `kbagent http`
    prints only the body, not the Kbagent-Targets / Kbagent-Warnings headers.
""",
    "init": """\
  init
    Create local .kbagent/ workspace. --from-global copies existing projects
    (a one-time copy of the tokens: after a rotation in the global config,
    run `project refresh` in the workspace);
    --project ALIAS (repeatable) copies only the named project(s) and implies
    --from-global. When the global active project is not copied, the
    workspace has no active project (`active_project_cleared`, since 0.100.0).
""",
    "job": """\
#### Job History

  job run --wait --verify-output FILE checks one isolated CSV output against trusted JSON (table_id, columns, rows of strings).

  job list
    List jobs from Queue API. --status: processing, terminated, cancelled, success, error.
    With --all-projects the fan-out over every registered project is merged GLOBALLY by
    --sort-by/--sort-order (default startTime desc), missing values last, deterministic
    (project_alias, id) tiebreak -- since 0.90.1 it is one chronological feed, NOT rows
    grouped per project. Group them yourself if you need per-project blocks.

  job detail
    Full job detail including result message and timing. A keboola.flow /
    keboola.orchestrator job also carries trigger_hint: if no cron schedule
    explains the run, check `kbagent flow triggers` before concluding it was
    manual -- table triggers and cross-project triggers never appear in
    `schedule list`. Human mode shows "Created by token" (the one factual
    signal of HOW a run started).

  job run
    Run a Queue API job. --row-id selects specific config rows (repeatable; omit to run entire config).
    --wait polls until job finishes. --timeout sets max wait in seconds (default 300). Branch-aware.
    For keboola.flow it reads the flow first: one the job queue refuses for every run is
    INVALID_FLOW_DEFINITION (exit 1) before any job is created. Prefer `flow run` for flows.
    When the config has linked variables (configuration.variables_id), kbagent auto-resolves
    a variableValuesId so the job binds to the deployed values row. --variable-values-id
    overrides; --no-variables skips resolution. Error code NO_VARIABLE_ROWS when the linked
    variables config has zero rows (run `kbagent config variables-set` to create one).
    Polling under --wait uses an exponential curve by default (2s x 30 -> 5s x 48 -> 15s);
    --poll-strategy fixed keeps a constant 1s interval. On FAILED/WARNING/TERMINATED, the last
    --log-tail-lines events (default 200, 0 disables -- recommended for automation pipelines) are
    surfaced as `logTail` in --json output.
    --mode run (default) writes to mapped output tables. --mode debug runs the component but
    redirects the output to a Storage File tagged `debug-<jobId>` instead of into destination
    buckets -- safe for dry-runs and for reproducing a failing run on a production configuration
    without touching production data. Invalid values exit 2 via Click choice gate.
    --idempotency-key records a pending entry before the create. An unknown outcome (read
    timeout, 5xx, exhausted retries) keeps it, and a replay with the same key then exits 1
    (INVALID_ARGUMENT) without creating a job: check `job list`, then pass --force-rerun.
    --json response shapes by exit code:
      - exit 0 (success): {status:"ok", data:{..., logTail?:[...]}}
      - exit 1 (QUEUE_JOB_FAILED, remote job status=error):
        {status:"error", error:{code:"QUEUE_JOB_FAILED", retryable:false, details:{job_id, logTail:[...]}}}
      - exit 4 (QUEUE_JOB_TIMEOUT, local timeout + remote kill failed or unconfirmed):
        {status:"error", error:{code:"QUEUE_JOB_TIMEOUT", retryable:false, details:{job_id, logTail:[...]}}}
      - exit 7 (JOB_TIMEOUT_TERMINATED, local timeout + kill accepted, or the job was
        already finished; details.job.status is the last status seen, may be `terminating`):
        {status:"error", error:{code:"JOB_TIMEOUT_TERMINATED", retryable:false, details:{job_id, job:{...}, logTail:[...]}}}
      - any other error after the job was created (connection error, 5xx, exhausted retries while
        polling): code and exit code as usual, retryable:false, details.job_id. The job may still be
        running: check `job detail --job-id ID`, never start it again (a retry is a second run).
    jq pattern: `.error.details.logTail? // .data.logTail? // []` picks up the tail regardless of exit.

  job terminate
    Kill running jobs via Queue API (POST /jobs/{id}/kill). Use to stop runaway loops or pile-ups.
    Two modes: single/batch by --job-id, or bulk by --status. --status any covers all killable states
    (created+waiting+processing). Response partitions into killed / already_finished / not_found / failed.
    Idempotent: re-running on terminal jobs reports them as already_finished rather than failing.
""",
    "kai": """\
#### Kai -- Keboola AI Assistant (BETA)

  Requires the project to be added with its MASTER Storage API token (the
  auto-generated 'owner' token, not a custom one) and the 'AI Agent Chat'
  feature flag enabled on the project. Custom Storage API tokens cannot
  access Kai -- all `kbagent kai *` calls will fail with KAI_NOT_ENABLED.

  kai ping
    Check Kai server health and MCP connection status.
    Fails with KAI_NOT_ENABLED if the project lacks the 'agent-chat' feature
    or was added with a non-master token.

  kai preflight
    Inspect the configured token's Kai readiness WITHOUT raising. Returns
    {ok, is_master_token, has_agent_chat_feature, token_description, error}.
    Use this when you need to render a warning instead of failing — UIs and
    automation pre-flight checks should use this instead of `ping`.

  kai chat-detail
    Fetch the full message history of a single Kai chat. Returns a flat list
    of {role, content, created_at} records. Use to restore / continue a
    conversation with `kai chat --chat-id ID` or to export a transcript.

  kai ask
    One-shot question to Kai. Collects full response. Use --json for structured output.
    Kai has MCP access to project data -- use for Keboola-specific questions
    (e.g. "What tables do I have?", "Is it safe to drop bucket X?").

  kai chat
    Send message in a chat session. Use --chat-id to continue a conversation.
    Without --chat-id starts a new chat. Returns chat_id for continuation.

  kai history
    List recent Kai chat sessions. Default limit: 10.
""",
    "lineage": """\
#### Data Lineage

  lineage build
    Build column-level lineage graph from sync'd data. Scans all sync'd projects,
    detects dependencies via config mappings and SQL parsing, saves to cache file.
    Auto-detects both sync layouts: flat (./.keboola/manifest.json from
    sync pull --project X) and nested (./<alias>/.keboola/manifest.json from
    sync pull --all-projects). Emits a warning in response data if no projects
    are found. --refresh runs sync pull first. --ai generates
    .lineage_ai_tasks.json with AI analysis tasks for an AI agent to process
    (2-step flow).

  lineage show
    Query upstream/downstream from cached lineage graph (from lineage build).
    Node identifiers: full FQN project-alias:bucket_id.table_name or just table_id.
    Text output is a real tree (repeats shown as "(see above)"); edges are
    labelled reads / writes / shares, "[AI]" = AI-detected. --columns shows
    column-level mapping. --column COL traces one column of a TABLE hop by hop
    through mappings recorded by `lineage build --ai` and stops where no
    mapping is known (JSON: terminals[] with node, column, reason); a config
    focus, or --column with mermaid/html/er, is a usage error (exit 2). Diagrams are
    always left-to-right with the queried node highlighted. --depth defaults
    to 3 for --format html, 10 otherwise.

  lineage info
    Show what's in a cached lineage graph: projects, tables, most connected nodes.

  lineage server
    Start interactive lineage browser in the web browser. Sidebar-based node
    picker with mermaid/ER diagram rendering and export. "Both" directions is
    one server-side union rendered once (direction=both).
""",
    "merge-request": """\
#### Merge Requests (Branches 2.0, non-SOX)

  Merge a dev branch into production with review. Hidden alias: `mr`. Every command
  except list/create takes [--merge-request-id N] [--branch B]; omitted, the
  target is the merge request OF the active branch (`branch use`). A branch has at most
  one merge request, ever. Both flags at once -> exit 2. Status is the DERIVED state the
  web UI shows (in_development|in_review|approved|in_merge|merged|closed|rejected), or `unknown`.

  merge-request list
    List merge requests, newest first. --state filters client-side (unknown value -> exit 2).
    Empty list on a project without the feature says so (feature_enabled: false).

  merge-request detail
    Readiness (mergeable / merge_blockers), viewer flags, allowed_actions, feature_enabled, reviewers,
    approvals, change log (EMPTY until sent for review -- by design), live conflicts, and
    storage_changes: the source branch's tables vs production (new, modified, deleted,
    removedInProduction) with warnings. Warning only, never a blocker. removedInProduction =
    the merged configurations will not find that table in production: create it there first.

  merge-request create
    Open a merge request from --branch (or the active branch) into production. Write.

  merge-request update
    Omitted fields stay; "" clears description/external-id; --reviewer-id REPLACES the set.
    No fields -> exit 2. Write; auto-merge is NOT a field here (see auto-merge).

  merge-request request-review
    DESTRUCTIVE (moves the MR toward production): on a 0-approval project it lands directly
    in `approved`, where an armed auto-merge fires. `merge` works without it. With no
    reviewers selected the email goes to EVERY project member. --json needs an explicit target.

  merge-request approve
    DESTRUCTIVE (the last approval is what a merge waits for). Only from in_review -- 422 on
    a 0-approval project (in_review is unreachable there). --json needs an explicit target.

  merge-request request-changes
    Back to development, approvals removed. Also the closest thing to "close" (no cancel
    endpoint; the MR stays in development). --reason max 1000 chars. Write.

  merge-request auto-merge
    DESTRUCTIVE: immediately/scheduled ARM a backend scheduler that merges the MR into
    production on its own once approved -- a delayed production merge, `merge` never called.
    `none` disarms (same command, same class). Prompts in human mode when arming; --json needs
    an explicit target. Not a flag on create/update -- arming is its own conscious step.

  merge-request merge
    DESTRUCTIVE: merges into production and deletes the source branch. Blocks up to 10 min.
    Under --json an explicit target (--merge-request-id or --branch) is REQUIRED.

  merge-request conflicts
    Configurations changed on both sides (live). isDeleted = the DEV branch side's flag.

  merge-request diff
    Per-path classification: both changed / only you / only production. A side deleted
    wholesale is reported with the --take to pick. --output writes resolution_candidate
    (your content, all five keys) to edit and hand back with `resolve --resolved-file PATH`.

  merge-request resolve
    DESTRUCTIVE (removes a blocker the merge waits on). Rebase one conflicting config onto
    production's version. Rebase REPLACES: a --resolved body must carry name, description,
    isDisabled, configuration, rows. No --all. --json needs an explicit target.

  DESTRUCTIVE IS A PROPERTY OF THE COMMAND -- never of a flag or of the MR's state -- so a
  policy is evaluated from the command name alone, before any network call. Destructive:
  request-review, approve, resolve, merge, auto-merge (anything that moves an MR toward or
  into production). Write: create, update, request-changes. --deny-destructive = an agent
  that can observe and shape merge requests but never move one. Under --json every
  destructive command requires an explicit target (--merge-request-id or --branch).
  Errors: FEATURE_NOT_ENABLED (exit 5) from any command whose target was resolved implicitly
  on a project without the feature; MR_MERGE_CONFLICT / MR_NOT_READY_TO_MERGE / MR_MERGE_RUNNING from merge;
  a scoped token 403s on everything but list. Every result may carry warnings[].
  A merge repeated after an earlier merge already landed answers status "already_merged", exit 0;
  repeated while that merge still runs, it answers MR_MERGE_RUNNING (exit 4): do not merge
  again, poll `merge-request detail`. After a merge that failed with a 5xx, a timeout or a lost
  connection, the same read decides; with `details.outcome_unknown` check detail first.
""",
    "notification": """\
#### Notification Subscriptions (Flow Notifications Tab)

  notification list
    Fleet-wide list of Notification Service subscriptions -- the recipients
    behind the Flow Builder's Notifications tab (bell icon: Success / Error /
    Processing-delay / Warning cards). These live in a SEPARATE platform
    service, not in the flow's configuration JSON, so flow detail and
    config detail never show them. The in-flow task of type "notification"
    IS in the configuration and stays visible there -- different mechanism.
    Columns: project_alias, subscription_id, event, component_id, config_id,
    config_name (resolved), branch_id, phase_id, channel, address, expires_at,
    scope, filters.
    Event names are kebab-case: job-failed, job-succeeded,
    job-succeeded-with-warning, job-processing-long, and the phase-job-*
    variants. --event is NOT validated by kbagent (the service checks it
    against its own registry on create).
    ALL filtering is CLIENT-SIDE, --event included: the service accepts
    ?event= and then IGNORES it, answering 200 with the project's full
    subscription list (verified live). kbagent still sends the parameter and
    narrows the rows itself, so --event is correct from the CLI -- anything
    calling the service directly must narrow too, or it gets a superset.
    --component-id / --config-id match the subscription's own
    job.component.id / job.configuration.id filter values.
    A subscription with NO filters is project-wide (scope="project-wide") and
    fires for every job -- those are excluded by --component-id/--config-id
    and reported as project_wide_excluded so the "who gets paged for this
    flow" answer is never silently incomplete.
    branch_id is populated on EVERY row, production included: the Flow
    Builder always writes a branch.id filter and uses the DEFAULT branch's
    numeric id for production. A filled Branch column does NOT mean
    "dev-branch only" -- cross-check `branch list` to tell them apart.
    The component_id/config_id/branch_id/phase_id columns read only EQUALITY
    filters (since 1.4.0): a branch.id < 123 filter leaves branch_id empty.

  notification detail
    One subscription with every filter printed verbatim, including the
    durationOvertimePercentage threshold (also in overtime_percent).

  notification create
    Create a subscription (since 0.91.0). --address carries the email address
    (--channel email) or the webhook URL (--channel webhook) -- the wire shape
    is channel-discriminated, the CLI takes one flag either way. An invalid
    --channel is a structured INVALID_ARGUMENT, exit 2.
    WITHOUT --branch (and without a --filter 'branch.id=...') kbagent sends
    no branch.id filter; the Notification Service stores the default
    branch's id itself (production only).
    --overtime-percent N: the "job runs longer than usual" threshold, a whole
    percent 1-10000 (50 = 50 % longer; kbagent refuses 0, which would match
    every overtime step like no threshold), only for job-processing-long and
    phase-job-processing-long (else INVALID_ARGUMENT, exit 2). Rows carry
    overtime_percent.
    --filter 'FIELD<OP>VALUE' (since 1.4.0, repeatable, OP ==,=,<=,>=,<,>):
    any filter the service accepts for the event, e.g.
    --filter 'averageDuration>=60'. QUOTE it (< and > are shell
    redirections). VALUE is sent as a string. The service refuses an unknown
    field. A --filter on a field a dedicated option sets, or one
    field+operator twice, is INVALID_ARGUMENT, exit 2, before any call.

  notification delete
    Delete a subscription (since 0.91.0). Confirms unless --yes or --json.

  notification replace-recipient
    Swap a subscription's recipient (since 0.91.0), keeping the event, filters
    and expiry. This is delete+recreate -- the API has NO update primitive.
    The NEW subscription is created FIRST, then the old one deleted, so a NEW
    subscription_id is ALWAYS minted: never cache the old id, read
    old_subscription_id / new_subscription_id off the result. If the delete
    fails, the old subscription survives beside the new one -- a recoverable
    duplicate, reported as old_deleted=false plus a warning, never a lost
    subscription. --channel defaults to the old subscription's channel.
    Confirms unless --yes or --json.

  notification clone
    Create a NEW subscription from an existing one with overrides (since
    1.4.0), e.g. the same alert on another flow: --config-id K. Event and
    project never change; the source is untouched. Each override
    (--component-id, --config-id, --branch, --overtime-percent, each --filter
    FIELD) replaces EVERY source filter on that field; the rest is copied
    verbatim. Without --branch the source's branch.id is kept (the active
    branch is NOT applied). --address alone keeps the channel; --channel needs
    --address; expiry inherited unless --expires-at / --clear-expires-at.
    Warnings: a copied phase.id when the config or component is overridden
    (option or --filter) and phase.id is not; no branch filter. No prompt,
    and EVERY run creates one more subscription: --dry-run first (one read,
    returns `planned`), ask the user, then run once. After a lost response
    check `notification list` before re-running.

  Permission classes: notification.create, notification.replace-recipient and
  notification.clone are `write`, notification.delete is `destructive`.
  --deny-writes blocks all of them (clone --dry-run too); --deny-destructive
  blocks only delete. list/detail stay `read`.
""",
    "org": """\
#### Organization Management

  org setup
    Bulk-onboard all org projects. Requires org-admin manage token. Idempotent.
    --refresh also refreshes tokens for already-registered projects with invalid tokens.
    --refresh skips browser-login (session) projects with an explicit reason
    instead of minting a static token over their sentinel.

  kbagent org setup --project-id 901 --project-id 9621 --url URL [--dry-run] [--yes] [--refresh]
    Non-admin mode: onboard specific projects by ID. Works with Personal Access Token (PAT).
    Use --org-id OR --project-id (at least one required; repeat --project-id per project).
    Token via interactive hidden prompt by default; pass top-level
    --allow-env-manage-token to read KBC_MANAGE_API_TOKEN from env (CI/CD).
    Default-deny since 0.29.0 -- closes the AI-exfiltration risk where
    subprocesses inherit the manage token via env.
""",
    "permissions": """\
  permissions list
    List all operations with risk categories and current allowed/denied status.

  permissions show
    Show current active permission policy. The persisted policy also applies
    to every route of `kbagent serve` (denial = HTTP 403 PERMISSION_DENIED),
    against the config dir the SERVER resolved; `GET /permissions/show` over
    serve reports that effective policy. No REST route can change it.

  permissions set
    Set firewall-style permission policy. Patterns: exact (branch.delete),
    glob (sync.*), category (cli:read, cli:write, cli:destructive).
    NOTE: `tool:*` patterns are INERT since 0.85.0 -- the MCP passthrough
    they matched is gone. A persisted policy still loads with them, but they
    match nothing, so a mode=deny policy whose only allowance was `tool:read`
    now denies everything. Rewrite such a policy with `cli:read`.
    Since 0.91.0 (issue #688): every pattern is validated BEFORE the
    interactive confirmation -- it must be a cli:* category, an exact
    operation name, or a glob matching >=1 known operation, or the whole
    call fails with VALIDATION_ERROR (exit 2, invalid patterns listed) and
    nothing is written. `permissions show` / `kbagent doctor` likewise flag
    ANY dead pattern already on disk, not only `tool:*`.

  permissions reset
    Remove all restrictions.

  permissions check
    Check if operation is allowed. Exit 0=allowed, 6=denied. Reflects the
    EFFECTIVE policy: persisted policy MERGED with --deny-writes /
    --deny-destructive session flags (since 0.30.5; pre-0.30.5 consulted
    only the persisted policy and could mislead self-introspection).
""",
    "project": """\
#### Project Management

  project create
    Create a BRAND-NEW Keboola project from a machine with no Keboola
    identity -- no account, no token, no `auth login` first. The only command
    here that works from nothing. Needs the `agent-provisioning` stack feature
    (STACK_FEATURES__AGENT_PROVISIONING), which is OFF on most stacks. The
    command is always registered, so its presence in --help proves nothing
    about the stack; without the feature the stack answers 404 and the command
    exits 5 (since 1.0.0, 1 before) with AUTH_NOT_SUPPORTED_ON_STACK, naming the flag an operator
    flips and how to connect an existing project instead.
    What it does in one call: provisions the project, stores the returned
    project-pinned session in auth.json, and registers the project in
    config.json under a session sentinel (as `auth login --register-projects`
    would). If nothing was registered before, it also becomes the default
    project -- so the next command needs no --project.
    THE RESULT IS NOT FINISHED UNTIL A HUMAN CLICKS. The project it creates
    is owned by NOBODY: `confirm_url` in the result is a single-use link a
    human must open and sign in at to take ownership, and it expires in days.
    Relay that URL to the user verbatim -- it is the only path to ownership,
    and an unclaimed project is a billable orphan. `auth status` re-prints it
    (`agent_confirm_url`) for as long as it is pending, so a lost terminal is
    recoverable.
    Confirmation REVOKES this session. After the human confirms, run
    `kbagent auth login --stack URL`; the registered alias keeps working
    because the sentinel is keyed by project id + stack, not by session.
    Refuses (exit 5, CONFIG_ERROR) when a session for that stack already
    exists: auth.json holds one session per stack, and anyone who has one has
    an account already. `--backend` omitted keeps the stack's own default.
    `--sync-backend-init` waits for backend initialization instead of letting
    the stack finish it in the background (the async default warns that the
    first Storage command may fail until it lands).

  project add
    Add a new project connection. Token verified against API.
    See "Getting a Storage token in" below before you pick a flag.

  HOW TO GET A STORAGE TOKEN IN (applies to `project add` and `project edit`)

    Never put a Storage API token on the command line. The `--token <value>`
    form writes the token into the user's shell history, into the kbagent
    REPL history file, and into a process listing.

    Use this order:

    1. If the person can run the command, give them the command with
       `--token-stdin` and let them run it. The prompt hides the input.
    2. If you must run the command yourself, ask the person to write the
       token into a file. Then pass `--token-file <path>`. kbagent reads the
       file and deletes it after the command succeeds. Pass
       `--keep-token-file` only for a read-only mount.
    3. In CI, where the runner sets the variable, pass `--token-env <NAME>`.
       `project add` also still reads KBC_TOKEN on its own; `project edit`
       does not.
    4. Use `--token <value>` only when nothing else works. Then tell the
       person that the token is in their shell history, and that they must
       delete that entry or invalidate the token.

    The four sources are mutually exclusive. Passing two is exit 2.

  project list
    List all connected projects (tokens always masked). An `Auth` column
    (before `Token`) shows how each project authenticates, and every --json
    entry carries `auth_mode`: exactly "session" (browser login) or "static"
    (Storage token). The field is always present and never empty, including on
    a row synthesized for a project whose connection failed, so a consumer can
    depend on it instead of testing for absence. This is the answer to "which
    mode is this project in":
      kbagent --json project list | jq '.data[].auth_mode'
    In the human table a session project's `Token` cell is a dash: the stored
    sentinel is not a credential, and masked (`kbc-...9840`) it reads like a
    truncated real token. The --json `token` value is unchanged -- still
    mask_token(...) -- because that is a stable contract; the sentinel's body
    is the project id, which has its own column.

  project remove
    Remove a project connection and its stored token. It asks on a terminal;
    --yes or --json skips the question, --dry-run shows the project it would
    remove. Removing the active project clears it; it
    is not moved to another alias (since 0.100.0). The result carries
    `active_project_cleared` (the alias, or null). Commands without
    --project then resolve KBAGENT_PROJECT > active project > sole project,
    and with 2+ projects left fail with CONFIG_ERROR naming `project use`.
    `project add`, `project use`, `org setup` and the `auth` registration
    commands report `active_project_set` when they set it.

  project edit
    Edit project connection. Re-verifies token if changed. The token is
    optional here, so with no token flag the command changes no credential
    and never prompts. Unlike `project add`, this command ignores KBC_TOKEN:
    a new token rewrites the alias's project_id and project_name from
    whatever it verifies as, so an exported variable could silently repoint
    the alias at another project during an unrelated edit such as
    --new-alias. --new-alias renames
    the alias and cascades the rename through config.json and the nested sync
    directory at <cwd>/<old-alias>/. Lineage cache embeds the alias in FQNs
    and is NOT auto-updated; rebuild via `kbagent lineage build` after rename.
    Passing a new token for a browser-login (session) project is allowed and
    converts it to a static-token project, but it emits a warning: once
    converted, `auth logout --remove-projects` no longer cleans that alias up
    (use `project remove`). In --json mode the warning is carried in an
    additive top-level "warnings" array; --dry-run previews the same text.

  project status
    Test connectivity. Shows OK/ERROR with response time. Carries the same
    `auth_mode` field (and an `Auth` column right after `Status`) as
    `project list`, including on an ERROR row.

  project refresh
  kbagent project refresh --all-projects [--dry-run] [--force] [--yes] [--token-description ...] [--token-expires-in N]
    Refresh project tokens via Manage API. --all-projects refreshes all projects (since 1.0.0 --all is removed);
    without --project and --all-projects, the active project. --force replaces non-expiring tokens.
    In a local .kbagent/ directory an INVALID_TOKEN project first takes the
    one verified token the global config holds for it (`projects_adopted`);
    the Manage token is asked for only when a token must be minted. Without
    one (no terminal, no --allow-env-manage-token) a --json or --yes run fails
    those projects MANAGE_TOKEN_REQUIRED (exit 1) and still writes the adoptions. A
    global token with fewer rights than a new one is not taken
    (`global_token_not_used`, reason `scoped`).
    Agents: --dry-run first, then ask the user; never edit config.json and
    never add --force for this (it mints new tokens and needs a Manage token).
    Browser-login (session) projects are reported under "skipped" with the
    reason that there is no static token to replace -- their access token
    rotates on its own from auth.json. --force does NOT convert them either;
    use `project edit --token-stdin` for a deliberate one-project conversion.

  project description-get
    Read the Keboola dashboard project description (markdown). Backed by
    the KBC.projectDescription metadata key on the default branch. Returns
    an empty string if no description has been set.

  project description-set
    Set the dashboard project description. Pass exactly one of --description or
    --description-file (- for stdin). Writes KBC.projectDescription to the default branch.

  project use
    Set ALIAS as the active project. Persists to config.json. A registered
    project ID sets that project's alias (since 0.96.1; see Tips 3).
    Env var KBAGENT_PROJECT=ALIAS overrides the active project for a single
    shell/session. An explicit --project flag overrides both.

  project current
    Print the active project and its source (env / active_project / none;
    "pin" before 1.0.0). Resolution order: --project > KBAGENT_PROJECT >
    active project > sole project. `resolved_alias` / `resolved_source` (env / active_project /
    sole / none) name the project a command without --project would use
    (since 0.100.0).

  project info
    Return full project details: ID, name, stack URL, default backend, enabled features,
    quota limits, and usage metrics. Useful for auditing project capabilities.
    Carries `auth_mode` too, rendered as an `Auth` row above the Token rows --
    on a session project those describe the rotating access token.
    `project current`, `project add` and `project edit` do NOT carry
    `auth_mode`: `current` answers which alias is effective (and reports a
    KBAGENT_PROJECT override that may name an alias absent from the config),
    and the other two are write confirmations.

#### Project Members & Invitations

  Requires KBC_MANAGE_API_TOKEN (Manage API auth). Allowed roles: admin, guest, readOnly, share.

  project invite
    Send an invitation email. Re-inviting an existing invitee or member is a no-op
    (HTTP 400 from the Manage API; the service returns status="noop" with note
    "already_invited" / "already_member").

  kbagent project invite --file FILE [--default-role ROLE] [--workers N] [--dry-run]
    Bulk invite (--from-csv before 1.0.0; the old name is a usage error, exit 2).
    CSV must have a header row with columns: email, project (alias or
    numeric ID -- an alias wins, see Tips 3; since 0.96.1) or project_id (ID only),
    role (optional if --default-role is given), reason (optional).
    Parallelised with ThreadPoolExecutor (default 8 workers). Per-row results in
    `rows[]` with status=ok|noop|failed; `failed_rows` ordering is not deterministic.

  project member-list
    List active project members. --include-pending also fetches pending invitations.

  project invitation-list
    List pending (unaccepted) invitations only.

  project invitation-cancel
    Cancel a pending invitation. Without --invitation-id, the service resolves the
    ID by listing pending invitations and matching --email (case-insensitive).

  project member-remove
    Remove an active member (destructive). Service resolves --email to user_id.

  project member-set-role
    Change an existing member's role via PATCH /manage/projects/{id}/users/{userId}.
""",
    "rls": """\
#### Row-Level Security (RLS)

Author `rls-policy` metastore objects: one object per protected table, a
declarative condition primitive per rule (never free-text SQL). Policy schema
1.2.0: a rule selects readers by `subjects` (`<idp>|<sub>`; an administrator behind a Storage token is `keboola|<user id>`) or IdP `groups`, never by email (principal/principals are refused, exit 2; stored legacy policies are still shown);
`kbagent rls subject --project P` prints YOUR subject from an administrator's own token, also an `auth login`
session (no Manage token; `subject: null` + message, exit 0, for a token without a user -- human mode then prints
nothing on stdout, so test `subject` under --json); put it into the first policy of a table;
`project member-list` gives another member's id;
within a policy every rule matching one identity applies and the conditions
combine with OR; several policies on one table combine with AND (a policy added
to an already readable table narrows it; a workspace binding that leaves one out
loosens it again); a reader with no identity is always refused; the
wildcard `"*"` (sole entry of `subjects`/`groups`) matches every
identified reader and is how a table is opened to everyone under default deny.
In a governed workspace (the platform denies by default, admins never exempt)
a table with no policy (rls or cls) is refused, while a cls-policy alone opens
the table for the readers it names (all rows, its columns). An optional policy `default` covers an
identified reader no rule matches (absent = no rows for an ordinary reader, the 403 for an administrator).
From policy schema 1.3.0 a gt/gte/lt/lte condition needs `type` (number|date|text; a date
also `format`: YYYY-MM-DD default, MM/DD/YYYY, DD.MM.YYYY, ISO8601) and a value written like
the cells; a cell that cannot be cast hides the row; an update keeps the policy's stored
version (below 1.3.0 `type`/`format` are refused). Same metastore/master-token
requirements as Semantic Layer.
**Scope**: `targeted` by default (the owning project plus --target-project
grants); `--scope organization` governs the table in EVERY project of the
organization (a workspace binding or a Data App's policy lists can leave it out;
destructive-class, organization-admin only) -- use it only
when the user asks for org-wide. There is NO project scope. A project admin
may write `targeted` policies of its own project without grants; grants and
organization scope need the organization-admin role (403 otherwise).
A new policy carries no dialect unless --dialect is passed (optional from schema
1.1.0, the engine does not read it); a --dialect other than the project backend is
refused. A stack whose metastore predates the
`rls-policy`/`cls-policy` schemas answers `rls schema` with a classified
NOT_FOUND schema-fetch error -- expected there, not a kbagent bug.
**Enforcement** (the actual SQL rewrite) is never done by kbagent, which only
authors policies. Query Service enforces them (its policy-engine sidecar) on a governed
workspace (`workspace create --governed`, then `workspace query` -- no
`workspace load`: the engine reads the Storage table by its bucket name); it always enforces a governed workspace, whatever the project.
In a project with the `row-level-security` feature the MCP server creates such a
workspace for its `query_data` tool. The same feature is required to deploy a Data
App whose config sets `runtime.workspace.rlsPolicies` / `clsPolicies` (refused
otherwise: `... requires the "row-level-security" project feature, which this
project does not have.`); during the public beta (until 28 February 2027) a
project admin turns it on in Project settings -> Features. Such an app must also log in
every path with OAuth/OIDC (a `password` provider, a public path or no login rule is
refused). An ordinary reader
who may not read a table (no policy on it, or no rule selects them) gets an empty result;
an administrator behind a Storage token gets the refusal `Row-level security does not
allow this query`. The identity that queries needs a matching rule.

  rls list
    Policies visible to -- and applied in -- a project (id, table, dialect,
    rule_count, scope, owner_project_id, target_project_ids).
  rls create
    --rules is a JSON array of {subjects|groups, condition}
    objects -- condition is a primitive tree (column/op/value, in/not_in,
    is_null/is_not_null, and/or nesting, `{"true": true}` or
    `{"false": true}`), never a raw predicate string; use is_null, never
    value null; `value: {"$identity": "email"}` / `values: {"$identity":
    "groups"}` are resolved per reader. --default (e.g. `{"false": true}` =
    no rows) covers identities no rule matches. --dialect is left out of a
    new policy unless passed (optional from schema 1.1.0; a schema that
    requires it, 1.0.0, gets the project backend). --target-project (alias or ID, repeatable or
    comma-separated) grants other projects. --dry-run previews the compiled
    condition (columns quoted like the enforcement) without writing.
  rls update
    Partial update (PATCH of the changed keys only); the merged policy is
    validated first and the result is re-read after the write. A default
    cannot be removed by an update -- recreate the policy.
  rls delete
    Does not open its table: with no other policy the table is unreadable (destructive-class).
  rls schema
    Live-only: no offline bundled snapshot (unlike `flow schema`).
  rls setup
    INTERACTIVE-TERMINAL-ONLY wizard: checkbox table picker (reuses
    `storage tables`), then the interactive column/op/value condition
    builder or the same --rules escape hatch `create` takes, then a preview
    + confirm, then one `rls create` call per selected table. Under --json or
    without an interactive terminal it exits 2 (INVALID_ARGUMENT) pointing at
    `rls create`.
  rls bind
    Restricts ONE governed workspace to the listed policies (a `policy-binding`
    named by the KID `KID:<stack>:project-<id>:workspace-<id>`, printed). No
    binding = the workspace gets every policy of the project; a binding is an
    allowlist (a policy it leaves out stops applying, so it can loosen access; a
    cls-only binding drops every rls-policy); Query Service re-reads it on every query (since 1.2.0). Upsert:
    replaces both lists. --stack-id (env KBAGENT_STACK_ID) is required -- no
    API exposes it; it must equal Query Service's QUERY_RLS_STACK_ID (AWS dev:
    dev-keboola-aws-eu-west-1), or nothing reads the binding and the workspace
    silently keeps every policy. A bound policy cannot be deleted.
  rls unbind
    Destructive-class; the workspace gets every policy again.
  rls bindings-sweep
    Reports orphaned bindings (workspace gone in production and every dev
    branch, older than --older-than days); --yes deletes them (destructive).
    Never deletes on any other error; app KIDs are never swept; references to
    a binding cannot be checked first (the metastore refuses such a delete).
    Delete a workspace's binding with it: `rls unbind` before `workspace delete`.
""",
    "schedule": """\
#### Schedule Discovery & Audit (Fleet-Wide)

  schedule list
    Fleet-wide list of every keboola.scheduler config across one, many, or all
    projects (no --project means the active project, --all-projects means all,
    since 1.0.0). Each row shows
    project_alias, schedule_id, schedule_name, parent_component_id, parent_config_id,
    parent_name, cron, timezone, and enabled. Use --enabled-only to hide disabled
    schedules. Answers issue #195: "which flows are on cron triggers across N projects?".

  schedule detail
    Full detail for a single schedule: cron, timezone, enabled state, plus the
    parent config's component_id/config_id/name. Orphaned schedules (parent
    deleted) still return with parent_name="" -- never hard-fails.

  schedule find
    Audit filters, combinable with AND:
    * --cron-window "02:00-04:00" matches schedules whose cron's hour field
      is entirely inside the window. Hour-level approximation -- see gotchas.md.
    * --not-run-since N matches schedules whose parent config's latest job is
      older than N days (or never ran). Pass N=0 to force last_run_at lookup
      without applying a staleness filter.
    Columns last_run_at and matches_cron_window are ALWAYS present in the
    output but populated only when the corresponding filter is active --
    they stay None otherwise so LLM consumers do not treat unevaluated
    cells as positive match signals. Queue API is not branch-aware:
    --branch + --not-run-since still compares against production jobs.
""",
    "search": """\
#### Cross-Project Search

  search
    Search for items across one or more projects. Textual mode (default) searches item names
    via the Storage API global-search endpoint. Config-based mode scans full configuration JSON bodies.
    --type is repeatable. --limit applies per project in textual mode (1-100, default 50).
    --regex (0.67.0+): opt-in regex mode. Case-insensitive whole-term match on ENTITY NAMES only
    ('report' != 'monthly_report'; use '.*report.*'). Textual only (error with --search-type config-based);
    regex does NOT match columns, so matched_columns stays empty under --regex. In textual mode, tables
    matched via a column name carry matched_columns (JSON) / a "Matched columns" column.
    BOTH modes match case-insensitively; use `kbagent config search --project P --query` for a case-sensitive
    body scan (it has its own --ignore-case).
""",
    "semantic-layer": """\
#### Semantic Layer (Metastore)

Manage Keboola metastore models: datasets, metrics, relationships, constraints,
glossary terms. Metastore URL derived from stack URL by replacing `connection.`
with `metastore.`. Auth: same `X-StorageApi-Token` as Storage. READS work with
any valid, non-disabled, non-expired token (PSGO-282); WRITES (add, edit,
remove, import, promote, build, scope add|remove|set|request-*) need a
project-admin token (master, or any admin-role user's). A non-admin write is
the metastore's opaque 401 "Failed to create project scope", reclassified by
kbagent to MISSING_MASTER_TOKEN (exit 3) with the remedy (#711). Pre-flight:
`kbagent --json project info --project P` -> is_master_token. Alias:
`kbagent sl ...` (hidden) is equivalent to `kbagent semantic-layer ...`.

  semantic-layer model list
    List all semantic-layer models in a project.

  semantic-layer model create
    Create a new model (default sql-dialect: Snowflake). --scope omitted =
    "project" (owner-only). "targeted" = owner + explicit --target-project
    grants (alias or numeric project ID; repeat --target-project per project;
    an alias must be on the owner's stack; a project-admin token is needed).
    "organization" = visible to every project in the org from creation -- the
    schema's ACL requires the organization-admin ROLE to create directly at
    this scope (a normal project token gets 403 ACCESS_DENIED); an ordinary
    caller instead creates at project/targeted scope and uses
    `scope request-create` + an org-admin's `scope set --scope organization`
    (below). `--scope organization` is irreversible and is gated as
    destructive. ASK THE USER which project(s) before ever passing --scope
    organization|targeted -- never guess. --target-project without --scope
    targeted exits 2. With --scope targeted and no --target-project: on a
    real terminal this launches an interactive picker over the other projects
    on the stack; in --json/non-interactive it fails fast (exit 2).

  semantic-layer model delete
    Delete a model. Fails if the model still has child entities.

  semantic-layer show
    Show a model's entities. --type filter: dataset|metric|relationship|constraint|glossary.
    Without --type prints a per-type count summary.

  semantic-layer schema
    Live JSON Schema per semantic object type, fetched from the
    deployed metastore (never bundled -- cannot drift). Exactly one of
    --type/--all. --json emits {project, schemas: [{type, schema}]}.

  semantic-layer search-context
    Project-wide glob search across semantic-layer entity names.
    Mirrors the upstream keboola-mcp-server search_semantic_context tool so a
    downstream caller can verify the model is populated without an MCP dependency.
    Patterns are case-sensitive fnmatch, repeatable (union). Default pattern is "*".
    Default --type is "all" (every CHILD type; "model" searches semantic models).
    Returns {project, contexts: [{id, type, name, description, attributes}], total_count}.

  semantic-layer get-context
    Single-entry fetch by id, irrespective of type. Probes model first,
    then datasets/metrics/relationships/constraints/glossary in order; raises NOT_FOUND
    if no type matches (exit 1).

  semantic-layer validate
    Basic structural checks (duplicates, dangling refs, sum-on-pct,
    constraint orphans, severity-suffix). --deep adds parallel Snowflake
    column-existence checks for phantom fields, phantom column refs, and
    AGG-on-STRING via in-process StorageService, plus an FQN_MISMATCH warning
    for a dataset `fqn` that is not the table's Storage location (since 0.95.0;
    models built before 0.95.0 carry a nonexistent "KEBOOLA" database).

  semantic-layer export
    Snapshot the model to a self-describing JSON file. Default path:
    ./sl_export_{model_name}_{YYYYMMDD_HHMMSS}.json.

  semantic-layer diff
    Three-way diff: project<->project, project<->file, file<->file. Output
    groups changes per entity type: added, removed, changed (with diff_keys).

  semantic-layer reference-data list|get|set|delete ...
    Dimension-member records (semantic-reference-data): one record per
    dimension holding the full member list in a members[] array (e.g. a
    Chart of Accounts). Deliberately OUTSIDE build/export/diff/cascade.
    list --project P [--model M] -> dimension summaries (id, dimension,
    member_count). get --project P (--reference-data-id ID | --dimension D)
    -> one record + all members (dimension is project-unique, so no model
    needed). set --project P [--model M] --dimension D
    --members-file PATH ('-' = stdin) [--dataset-id T] [--description X] ->
    create-or-replace, idempotent on dimension (project-wide lookup): an
    existing record is replaced in place via PUT (revision++), else POST.
    delete --project P --reference-data-id ID [--yes]. Member keys mirror
    the DIM_COA columns (account_code, account_name, parent_code, is_leaf,
    ...). Since 1.0.0 `--id` is removed (usage error, exit 2); use
    `--reference-data-id`.

  semantic-layer add metric|dataset|relationship|constraint|glossary ...
    Add one entity. Dataset `fqn` is the table's warehouse location read from
    Storage (bucket backendPath = `storage table-detail` sql_path; a linked
    bucket points at the SOURCE project's database + schema), so the table must
    exist; `--fqn FQN` stores a value verbatim instead. --deep-fields
    fetches the storage schema and synthesises role-classified fields
    (PK_/FK_->key, *_DATE/*_DT->timestamp, numeric amount/value/rate->measure,
    else dimension). Constraint name regex `^[a-z][a-z0-9_]*$`, severity is
    error|warning|info (the 4-band health convention lives in the NAME suffix
    `_critical/_warning/_healthy/_review`, not the API severity). `--rule` is
    a STRING expression (e.g. "value >= 0"), NEVER an object. --scope /
    --target-project: same semantics as `model create --scope` above --
    ASK THE USER before ever passing --scope organization|targeted.

  semantic-layer edit metric|dataset|constraint|relationship|glossary ...
    In-place PATCH of only the keys passed (same id, scope and grants).
    Metric rename cascades through every constraint referencing the old name
    (each a PATCH of its metrics[] only); CODE_METRIC warning shown
    (re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")). The `rollback`
    field is always null.
    --yes skips the confirm prompt. `edit relationship` accepts --new-from /
    --new-to / --new-on / --new-type (left|inner). `edit glossary` accepts
    --new-term (destructive cascade; requires --yes in non-TTY) / --new-definition.
    Partial-state envelope: when metric rename succeeds but
    one or more dependent constraints fail to repoint, the response sets
    `partial_state: true` at the top level + `recovery_hint: "<text>"`
    pointing at `semantic-layer validate` + manual `edit constraint
    --new-metric ...`. Human-mode CLI prints a red `PARTIAL STATE` banner
    above the per-entry list. `edit_simple` (no-cascade variants) carries
    `partial_state: false, recovery_hint: null` for envelope uniformity.
    Edits PATCH only the keys passed, in place (a concurrent change to another
    key survives; import --overwrite / promote PUT the whole item): it keeps its id, scope,
    target-project grants (`scope get` below), pending elevation request and
    revision history -- editing an organization/targeted item never
    downgrades it. A refused edit changes nothing; a PATCH whose response was
    lost (5xx, read timeout) may have been applied and is not retried --
    re-read with `show` first. Two edits of the SAME key: the last one wins.
    Run `validate` after a metric rename (a constraint that starts
    referencing the metric while the rename runs is missed). When every
    value passed equals the stored one nothing is written and the result has status "unchanged" (exit 0), else "updated".

  semantic-layer remove metric|dataset|constraint|relationship|glossary ...
    Destructive. `remove metric` pre-scans constraints whose metrics[] includes
    the target; warns about dangling DIM_METRIC_THRESHOLD refs. --yes skips the
    prompt but the orphan warning is always printed. Non-TTY without --yes
    refuses with exit 2. `remove relationship` and `remove glossary` are leaf
    removes -- no orphan-check (those entities aren't referenced by others).
    `remove glossary` identifies the entity by --term, not --name.

  semantic-layer import
    Replay a snapshot. Default: skip on conflict. --yes never had an effect here,
    and since 1.0.0 it is removed (usage error, exit 2). --overwrite opts into
    an in-place update (keeps the existing item's scope). Dependency-ordered push (datasets -> metrics -> relationships
    -> glossary -> constraints).

  semantic-layer promote
    Cross-project copy with modelUUID rewrite. Classifies items NEW / IDENTICAL
    / CHANGED (deep-equality after stripping modelUUID + timestamps).
    Additive + overwrite only -- NEVER deletes target items absent from source.

  semantic-layer build
    Non-interactive heuristic builder. AI caveat: the ai_client has no
    arbitrary-JSON endpoint, so `build` falls back to a deterministic
    heuristic (one dataset + one COUNT(*) metric + one glossary entry per
    table; FQN from the table's Storage location; fields[] role-classified). Response carries
    `fallback_used: "heuristic"`. Push loop iterates all 5 child types in
    dependency order (fixes the long-standing sl-build skill bug where
    semantic-constraint was silently dropped). On push failure rolls back
    every successfully-POSTed child in reverse order + deletes the model
    if we created it; pass --keep-on-failure to preserve
    the partial state for forensic inspection (mirrors data-app create).

  semantic-layer token
    Encrypt the project's storage token for transformation `user_properties`.
    Builds {"#metastore_token": <token>} and delegates to EncryptService.
    --encrypt is currently required; other modes refused with USAGE_ERROR.

  semantic-layer scope get
    Show an item's current scope ("project"|"organization"|"targeted"),
    target_project_ids, and any pending scope_elevation_requested_at.
    --type is one of model|dataset|metric|relationship|constraint|glossary.

  semantic-layer scope add
  semantic-layer scope remove
    Attach / detach target projects of a --scope targeted item (alias or
    numeric ID; repeat --target-project per project). A client-side merge (read the
    grants, apply the delta, PUT) -- NOT atomic against a concurrent grant
    change. Refused (exit 2) from a project that does not own the item: the
    server hides the grants from a non-owner, so a merge would overwrite them
    -- use `scope set --target-project` there. The item must have been created
    with scope="targeted" (400 otherwise).

  semantic-layer scope set
    Write the scope. Exactly ONE of: --target-project (REPLACES the whole
    list), --clear (revokes every grant; owner-only again), or --scope
    organization (elevate; the only value --scope accepts). A mixed
    request exits 2. Elevating REQUIRES the organization-admin ROLE (403
    otherwise), is ONE-WAY (no downgrade), and is gated as destructive;
    it prompts unless --yes/--json, and --dry-run shows the change without
    applying it. NEVER elevate without the user explicitly naming the item
    -- it makes the item (and its full revision history) visible to every
    project in the organization, irreversibly.

  semantic-layer scope request-create
    Owner-only. Flags a project-scoped item as awaiting an organization
    admin's step-up decision (`scope set --scope organization`). Idempotent --
    calling again just refreshes the timestamp.

  semantic-layer scope request-cancel
    Owner-only. Clears a pending elevation request. Idempotent no-op if
    none is pending.

  semantic-layer scope request-list
    One page (default --limit 50) of items of --type awaiting an elevation
    decision, across the whole organization; returns {items, limit, offset,
    has_more}. The org-admin's discovery queue.

  Child items (`add metric|dataset|...`) with --scope omitted INHERIT their
  model's scope and target projects; pass --scope to override. An inherited
  organization scope is gated as destructive like a typed one, and a
  non-org-admin token gets a 403 on it (pass --scope project). `import`,
  `promote` and `build --model` create their NEW items at the target model's
  scope too, with the same gate; `import` / `promote --scope` (and
  --target-project) override it, as on `add`. Overwritten items keep their scope.

  Item names are unique per type across ALL models of a project: a second
  model in the same project cannot reuse an item name (ALREADY_EXISTS, "in
  this project"). An item stored at schema version 1.0.0 (created before
  0.97.0) cannot be elevated; recreate it: export, delete the model, create
  it again, import.

  Elevating an EXISTING project's semantic-layer objects in bulk: there is no
  bulk-elevate endpoint -- each object needs its own `scope request-create` +
  an org-admin's `scope set --scope organization`, one call per item. Do this
  deliberately, one object at a time, only when the user has named which
  objects should become org-wide; never loop this over every object in a
  project speculatively.

  Over `kbagent serve`: GET/PUT /semantic-layer/scope/{context_id},
  POST/DELETE .../target-projects, PUT/DELETE .../elevation-request,
  GET /semantic-layer/scope/elevation-requests; POST /semantic-layer/models
  and /items/{kind} take `scope` + `target_projects`.
""",
    "serve": """\
  serve
    Launch the FastAPI HTTP server backing the web UI. Two modes:

    - `--ui` (single-process, recommended): bundles the built React SPA from
      `--ui-dist PATH` (default: shipped `web/frontend/dist`) and mounts it at
      `/`. The bearer token is injected via an HttpOnly `kbagent_session`
      cookie on the SPA bootstrap, so the browser is already authenticated
      and no token leaves the terminal. EventSource SSE connections use the
      same cookie; nothing leaks into URLs or proxy logs.
    - No `--ui`: API-only mode; the SPA must be served separately (the
      legacy three-process dev setup with web/backend + web/frontend).

    Prints the bearer token to stdout on startup (use it for `kbagent http`
    subprocesses). Requires the optional 'server' extra:
    `uv pip install -e ".[server]"`.

    Config directory served -- most specific wins: `serve --config-dir X`,
    then an explicit root-level `kbagent --config-dir Y serve`, then the
    normal chain (KBAGENT_CONFIG_DIR, .kbagent walk-up, global). Passing both
    is not an error; the serve-level flag wins. That directory decides which
    projects the REST surface exposes AND which persisted `permissions`
    policy its routes enforce (every route since 0.99.0; only /auth/* and
    /merge-requests/* on 0.98.0 and older). NOTE for older installs: up to 0.90.1
    `serve` ignored the root-level flag entirely, silently serving a
    different directory -- there, always pass --config-dir to `serve` itself.

    --no-banner (since 0.90.0) suppresses the web UI's "What's new" popup --
    a curated per-version highlights modal the UI shows once per version
    (dismissal persisted in localStorage `kbagent.whatsnew.seen`). The SPA
    reads the switch from `GET /ui-config` -> {"banner": bool}; nothing is
    injected into index.html. It governs only the UNSOLICITED popup: the
    command palette's "What's new" action still opens it on request.
""",
    "sharing": """\
#### Sharing (Cross-Project)

  sharing list
    List shared buckets available for linking. Multi-project, uses regular token.

  sharing share
    Enable sharing on a bucket. Requires master token (KBC_MASTER_TOKEN_{ALIAS} or KBC_MASTER_TOKEN).
    Types: organization, organization-project, selected-projects, selected-users.

  sharing unshare
    Disable sharing. Fails if linked buckets exist. Requires master token.

  sharing link
    Link a shared bucket into a project (read-only). Uses regular token.

  sharing unlink
    Remove a linked bucket from a project. Uses regular token. Destructive since 1.0.0:
    it asks for confirmation (--yes skips it), and --dry-run checks that the bucket is a
    linked bucket and deletes nothing.

  sharing edges
    Show cross-project data flow edges via bucket sharing. --project repeatable.
""",
    "storage": """\
#### Storage

Note on branches: storage READ commands (buckets, bucket-detail, tables,
table-detail, files, file-detail) use the production endpoint by default,
even when a dev branch is active via `branch use`. The Storage API
branch-scoped endpoint returns only resources that were locally modified
in the dev branch, so a freshly-created branch lists nothing. Pass
`--branch ID` explicitly to query dev-branch-local tables/buckets.
Storage WRITE commands (create-*, upload-*, delete-*, file-upload, etc.)
remain branch-aware because modifying a dev branch is the expected intent.

  storage buckets
    List buckets with sharing/linked info. Shows source project for linked buckets.
    Uses production by default; pass --branch to query a dev branch explicitly.

  storage bucket-detail
    Bucket detail with backend-native direct-access paths. Resolves linked bucket source DB/dataset.
    Output adapts to the bucket's backend:
      - Snowflake -> snowflake_database / snowflake_schema / per-table snowflake_path quoted with "..."
      - BigQuery  -> bigquery_dataset (and bigquery_project when surfaced via API databaseName) /
                     per-table bigquery_path quoted with backticks `dataset`.`table` (or
                     `project`.`dataset`.`table` when project is known).
    Always-present backend-agnostic keys: sql_dialect ("snowflake" | "bigquery") and per-table sql_path.
    Prefer sql_path/sql_dialect in agent code instead of branching on backend yourself.
    Uses production by default; pass --branch to query a dev branch explicitly.

  storage tables
    List storage tables from one or more projects (in parallel). Omit --project
    to query all connected projects. Repeat --project for a specific subset.
    Multi-project by default, matching `storage buckets`, `config list`, `job list`.
    Each row is tagged with project_alias; per-project errors accumulate in the
    response envelope. --branch is only valid with a single --project.
    --bucket-id is applied independently per project; missing buckets are
    reported as per-project errors, not fatal.
    Uses production by default; pass --branch to query a dev branch explicitly.

  storage table-detail
    Show detailed table info: columns (with types if available), primary key, row count, size, last import date.
    Uses production by default; pass --branch to query a dev branch explicitly.
    Also surfaces the raw Storage API `definition` (0.88.0+, #621) -- for a BigQuery table
    that is the ONLY readable record of the registered timePartitioning / rangePartitioning /
    clustering layout, so it is how you VERIFY a `create-table --source-table-id` +
    `swap-tables` repartition actually landed (`create-table` only echoes what you REQUESTED).
    Human mode prints Time partitioning / Range partitioning / Clustering / Partition filter
    required / Partitions (a COUNT; --json carries the full partitions[] list, one entry per
    physical partition -- thousands on a long-lived daily table). `definition` is present on
    EVERY response, untyped tables included, so null means the stack omitted it, NOT "untyped".
    `storage tables` (the list endpoint) has no layout: the API offers no `definition` include.
    Human mode also renders a Description column in the Columns table (0.89.0+, #642), shown only
    when at least one column carries a description; long text wraps instead of truncating. On
    0.88.0 column descriptions were readable through --json column_details[].description only.
    Also returns `backend_path` (the owning bucket's Storage backendPath, verbatim) and `sql_path`
    (the quoted, directly queryable table path; null when Storage reports no location) (since
    0.95.0, #761). A linked bucket's path is the SOURCE project's database + schema.

  storage clustering-set
    Change the clustering of a typed BigQuery table IN PLACE (no copy, no swap): --clustering-field
    COL (repeatable, 1 to 4, order matters) replaces it, --clear removes it. Waits for the job,
    then reads `table-detail`; the result has `status` updated | unchanged (unchanged = the table
    already has that clustering, nothing written), `table_id`, `branch_id` (the branch used; the
    default branch ID for production, also for --branch 0), `clustering_before`, `clustering`,
    `job_id`, and `warnings` (in the data, not the envelope) only when present. The Storage job
    result is not passed through. --dry-run returns `dry_run`, `table_id`, `branch_id`,
    `clustering_before`, `clustering`, `would_change` (no `status`, no `job_id`).
    Storage's 422 `storage.tables.clusteringUpdateNotAllowed` (not BigQuery, alias, external
    bucket, unknown column, more than 4 fields) is INVALID_ARGUMENT, exit 2, with
    `details.api_error_code`. BigQuery clusters data written after the change; existing rows keep
    their order until rewritten. For an immediate full reclustering use the
    `create-table --source-table-id` + `swap-tables` path.

  storage create-bucket
    Create a new storage bucket. Stage must be "in" or "out". Branch-aware.
    On projects WITHOUT the `storage-branches` feature (legacy fake-branch), --branch
    writes succeed at the API level but the transformation runner ignores the bucket
    and creates a parallel `out.c-<branch_id>-*` bucket in the default branch at job
    time. Response includes `legacy_branch_storage: true` and human mode prints a
    warning when this applies. See storage-types-workflow.md.

  storage create-table
    Create a typed table. --column repeatable.
    - --timeout SECONDS (since 0.99.0, default 300): budget for the async create job. A
      --source-table-id copy moves real data and used to inherit the 60s metadata-job
      default, so a large BigQuery table reported STORAGE_JOB_TIMEOUT for a copy that was
      still running and would succeed. A local timeout NEVER cancels the job -- it keeps
      running server-side. The error is STORAGE_JOB_TIMEOUT, exit 4, retryable: false,
      details.job_id; follow it with `storage job-detail --job-id ID --wait`, verify with
      table-detail, and never re-run the create (a second copy).
    - --if-not-exists: opt-in idempotency. On a duplicate-display-name failure,
      probe get-table-detail at the expected id and, if the table really exists, return
      `action: "skipped", skip_reason: "table already exists"` instead of raising. A different
      table with the same display name still surfaces the original error. Safe for parallel workers.
      Since 0.47.1: the skipped envelope reports the EXISTING table's actual `columns`/`primary_key`/`name`
      (not the request); requested values are mirrored under `requested_columns`/`requested_primary_key`,
      and `schema_drift: true` flags when the existing table diverges from what was requested.
    - Base types: STRING, INTEGER, NUMERIC, FLOAT, BOOLEAN, DATE, TIMESTAMP. Type defaults to STRING if omitted.
    - Native backend types with length pass through to the Storage API: VARCHAR(40), NUMBER(18,2), CHAR(10), TIMESTAMP_TZ, TIMESTAMP_NTZ, VARIANT, OBJECT, ARRAY, etc.
      The API validates type/length per backend; e.g. INTEGER(10) is rejected with "'10' is not valid length for INTEGER".
    - --not-null-column COL marks a column NOT NULL (nullable=false). Must match a defined --column
      name. Repeatable. Before 1.0.0 it was --not-null (now a usage error, exit 2).
    - --default NAME=VALUE sets a DEFAULT expression. Booleans must be lowercase (true/false).
    - --source-table-id (since 0.66.0, BigQuery only): create the table by COPYING an existing
      table's data into the requested partition/clustering layout instead of from --column specs.
      The schema is derived from the source, so --column (and --not-null-column/--default) must NOT be used;
      the two are mutually exclusive. --source-branch-id resolves the source in another branch.
      This is the supported way to repartition a populated BigQuery table -- then promote it with
      `storage swap-tables`. Aliases and linked-bucket tables are valid sources.
    - Partition/clustering layout (since 0.66.0, BigQuery only; works in BOTH --column and
      --source-table-id mode): --time-partitioning-type (DAY/HOUR/MONTH/YEAR; required when any
      --time-partitioning-* is set) + optional --time-partitioning-field/-expiration-ms; OR
      --range-partitioning-field/-start/-end/-interval (all four required together; range bounds
      are strings). Time and range partitioning are mutually exclusive. --clustering-field repeatable.
    - BigQuery pre-flight guard: when any source/partition/clustering flag is used, create-table
      verifies the project backend first and fails fast (exit 2) on a non-BigQuery project before
      issuing the create. Plain --column creates are unaffected.
    - In a dev branch, the bucket is auto-materialized if it has not yet been written to in the branch
      (response includes auto_created_bucket=true). Mirrors the official Keboola Go CLI's EnsureBucketExists.
    - Auto-materialized buckets get KBC.createdBy.branch.id system metadata stamped on them,
      so transformation runners on branched-storage projects accept them as output destinations.
      A 403/5xx on the metadata write is logged and the create-table call still proceeds.
    - On legacy fake-branch projects (no `storage-branches` feature), response carries
      `legacy_branch_storage: true` and human mode prints a warning. The bucket and
      metadata stamp still happen but the runner will not use them -- it creates a
      parallel `out.c-<branch_id>-*` bucket in the default branch at job time.
    Branch-aware. Examples:
      --column pk:VARCHAR(40) --column amount:NUMERIC(18,2) --not-null-column pk --default amount=0
      --column ts:TIMESTAMP_TZ --column meta:VARIANT
      # BigQuery repartition: copy a populated table into a new layout, then swap it in place
      --name events_repart --source-table-id in.c-main.events --time-partitioning-type DAY \\
        --time-partitioning-field created_at --clustering-field tenant_id --primary-key id
      then: kbagent storage swap-tables --table-id in.c-main.events --target-table-id in.c-main.events_repart --branch ID

  storage upload-table
    Upload CSV (or .csv.gz, uploaded as-is) into a table. Auto-creates bucket and table if missing (columns inferred
    as STRING from the CSV header; read through gzip for .csv.gz). Use --no-auto-create to require the table to exist.
    Full load by default; --incremental to append rows. Branch-aware. Two phases: cloud upload, then an async
    Storage import job.
    Cloud upload (since 0.98.0): on AWS stacks a file above 64 MiB goes up as an S3 MULTIPART upload (64 MiB parts,
    auto-scaled to fit 10,000 parts, 4 in parallel, per-part retry; peak memory ~4 x part size). The old 5 GiB
    single-PUT ceiling is gone. Azure/GCP stacks are unchanged. Human mode shows a progress bar on stderr.
    The S3 credentials last 12 h (a 200 GB file needs ~5 MB/s sustained); the source file must not change during
    the upload (error if size/mtime moves); a failed upload restarts from zero (no resume).
    Import (since 0.98.0): --wait (default) waits up to --timeout SECONDS (default 600) for the import job.
    --no-wait still waits for the upload, then enqueues the import and returns at once with file_id, job_id,
    job_status (imported_rows is null while pending) -- poll with `storage job-detail --job-id ID --wait`.
    A wait timeout is STORAGE_JOB_TIMEOUT (exit 4, retryable=false): the import KEEPS RUNNING server-side; the
    error names job_id + file_id. NEVER re-run the upload while that job is waiting/processing -- an incremental
    re-run duplicates rows. If the import fails or its enqueue fails after the upload, re-import the already
    uploaded file with `storage load-file --file-id ID` instead of uploading again.
    For a 100+ GB file use --no-wait and poll (see the large-upload workflow in the kbagent skill).
    --progress (since 0.98.0): ALWAYS report progress on stderr, also with --json and without a terminal: a bar on
    a terminal, else one line every 10 s + a final line, e.g.
    `upload big.csv: 42.0% 4.20/10.00 GiB, 67.30 MiB/s, elapsed 0:01:03, ETA 0:01:27`. stdout stays clean JSON.
    For long runs: `kbagent --json storage upload-table --project P ... --progress 2>progress.log`, then read the log.
    --import-method auto|single_statement|multi_statement: how a Snowflake import writes the table (one MERGE /
    INSERT OVERWRITE, or a deduplication table + separate statements). auto (default) sends nothing. Another value
    on a non-Snowflake table: INVALID_ARGUMENT, exit 2, refused before anything is created or uploaded -- re-run
    without it. Output-mapping key import_method: see import-method-workflow.

  storage download-table
    Export table data to a local CSV file. Async export with streaming download.
    --where-column + --where-value (repeatable) + --where-operator eq|neq filter rows; --changed-since/--changed-until (unix ts or strtotime) filter by import time.
    Default filename: TABLE_NAME.csv. Use --column (repeatable) to select columns (see table-detail for names).
    Use --limit to cap row count. Handles sliced files and gzip decompression transparently. Branch-aware.
  storage add-column
    Add a single column to an existing table. Same name:TYPE(length) grammar as create-table --column.
    Waits for the Storage job, so a following table-detail lists the column. A failed job exits 1 (STORAGE_JOB_FAILED).
    A wait timeout (exit 4, not retryable) leaves the job running: follow it with storage job-detail --job-id ID --wait; do not add the column again.

  storage delete-table
    Delete one or more tables. Batch: repeat --table-id. --force to cascade-delete aliased tables. --dry-run to preview. Branch-aware.

  storage truncate-table
    Truncate one or more tables (delete all rows; preserve schema, primary key, descriptions, sharing edges, and dependents).
    Batch: repeat --table-id. Endpoint is async-via-job on every branch (the client polls to completion before returning;
    do not pass async=true -- the API rejects it). Idempotent (truncating an empty table is a no-op). Use this when re-seeding
    a table without losing the schema contract.

  storage delete-column
    Delete one or more columns from a table. Batch: repeat --column. --force when column is referenced by aliases. --dry-run to preview. Branch-aware.

  storage delete-bucket
    Delete one or more buckets. --force cascade-deletes tables. Linked and shared buckets are never deleted, also not with --force:
    they get a failed[] entry (exit 1). Unshare a shared bucket first with `sharing unshare`. Without --yes it asks on a terminal;
    --json, --dry-run and a session without a terminal never ask. Branch-aware.

  storage swap-tables
    Swap two storage tables in any branch, including the default/production branch (POST /tables/{id}/swap). Both tables exchange physical positions;
    aliases are NOT transferred (they keep pointing at the same physical position and therefore expose the
    OTHER table's data after the swap). Use to promote a typed rebuild back into the original name without
    touching downstream config references. branch_id is mandatory (--branch or active branch via 'kbagent
    branch use'); service guards before any HTTP call when none is set. Any branch works, INCLUDING the
    default/production branch -- a default-branch swap is how a typed rebuild reaches prod (dev-branch merge
    does not carry storage schema).
    --timeout SECONDS (since 0.99.0, default 300): budget for the async swap job. A swap on a large
    BigQuery table outlasts the old 60s metadata-job default. A local timeout NEVER cancels the swap --
    it keeps running server-side and usually lands. The error is STORAGE_JOB_TIMEOUT, exit 4,
    retryable: false, details.job_id; follow it with `storage job-detail --job-id ID --wait` and never
    re-issue the swap (a repeat after it lands swaps the tables back).

  storage clone-table
    Clone (pull) a production table into a dev branch (POST /tables/{id}/pull). On storage-branches projects a
    dev branch reads prod tables transparently until first write, so mutating a table's schema in the branch
    (swap-tables, dropping columns) first needs a branch-local copy. This materializes that copy (one-way:
    default -> branch). Branch is mandatory; service guards before any HTTP call when no branch is set.

#### Table Snapshots (point-in-time backup + restore-as-new-table)

  storage snapshot-create
    Create a snapshot of a table: data + columns + primary key at a point in time (async job; polls to
    completion). The receipt carries the new snapshot_id -- keep it, restores are addressed by it.

  storage snapshots
    List snapshots of a table (id, createdTime, description, creator). Production endpoint by default.

  storage snapshot-detail
    One snapshot's detail. Snapshot IDs are global (not table-scoped); the detail includes the source
    table object (id, columns, primaryKey), so this is how a bare snapshot ID is traced back to its table.

  storage table-from-snapshot
    Create a NEW table from an existing snapshot (snapshot restore; async job). Restores the snapshot's
    data, columns, and primary key into --bucket-id under --name. --name is REQUIRED (the API rejects an
    omitted/empty name). The destination bucket must exist; a table with the same name must not (no
    overwrite semantics -- restore under a new name, verify, then swap or delete the old table yourself).
    Goes through the classic tables-async endpoint, NOT tables-definition -- so it is a separate command,
    not a flag on create-table.

  storage snapshot-delete
    Delete one or more snapshots (destructive: forecloses restores; source tables untouched).
    Batch-tolerant: one failure does not abort the rest; exit 1 if any ID failed.

#### Storage Descriptions

  storage describe-bucket
    Set the KBC.description metadata on a bucket (upsert). Visible in bucket-detail.

  storage describe-table
    Set the native table description through PUT .../tables/{id}/definition (upsert, async storage job) with
    isDescriptionSystemManaged=false; no KBC.description metadata row is created. Result status is "updated"
    after a write, "unchanged" (result null) when the table already holds the text. Readable via table-detail --json .data.description (definition.description).

  storage describe-column
    Set per-column descriptions via the native PUT .../tables/{id}/definition endpoint (0.88.0+, upsert,
    async storage job). Writes isDescriptionSystemManaged=false so the next component run's Output Mapping
    cannot overwrite the text, so the Keboola UI, the MCP server and the warehouse COMMENT all see it. Unknown column names fail fast before
    any write. Legacy flat KBC.column.*.description entries on the same table are migrated in the same write
    (conflict/orphan entries skipped) and the migrated flat keys deleted. Result status is "updated" after a
    write, "unchanged" (result null) when every column already holds the text; before 1.3.0 that case failed.
    Readable via table-detail --json .data.column_details[].description, and (since 0.89.0) in the
    human table-detail Columns table, which grows a Description column when any column has one.

  storage describe-batch
    Apply bucket/table/column descriptions from a YAML file (--file; --from-file before 1.0.0,
    now a usage error, exit 2). Sections: buckets, tables, columns (all optional;
    absent or empty sections are skipped). Columns go through the same native write as describe-column.
    File shape is validated BEFORE any write: a section that is not a mapping of ID to description, a null
    description, a non-mapping columns entry, or two keys colliding after str() coercion (1 vs "1") aborts
    with INVALID_ARGUMENT and exit 2, naming the offending key -- nothing is half-applied. During application, per-item API failures are collected and reported
    (one error does not abort the remaining items); the command exits 1 when error_count > 0.

  storage describe-migrate
    Bulk-convert legacy pre-0.88.0 flat KBC.column.*.description metadata to the native endpoint.
    Scope: explicit --table-id (repeatable), one --bucket-id, or the whole project. Scans and prints a
    summary, then asks for confirmation (--dry-run reports only; --yes skips the prompt). A column whose
    visible description already differs is skipped as "conflict"; an entry for a dropped column is skipped
    as "orphan" unless --prune-orphans. Per-table errors are accumulated, never abort the run.

#### Storage Files

  storage files
    List Storage Files. --tag filters by tags (AND logic, repeat for multiple). --query for full-text search on name.
    Uses production by default; pass --branch to query a dev branch explicitly.
    --progress: as on upload-table (network bytes; the clock starts when the download starts, after the export).

  storage file-upload
    Upload any file to Storage Files. --tag assigns tags (repeatable). --permanent prevents auto-deletion after 15 days.
    --name overrides the filename (default: local filename). Branch-aware. --progress as on upload-table.
    Since 0.98.0: same S3 multipart upload as upload-table on AWS stacks (above 64 MiB; no 5 GiB ceiling).

  storage file-download
    Download a Storage File. Either --file-id (by ID) or --tag (latest file matching all tags).
    --output sets local path (default: original filename). Handles sliced and gzipped files transparently.
    --progress as on download-table.

  storage file-detail
    Show file metadata: name, size, tags, sliced/permanent status, creator token. Does not download.

  storage file-delete
    Delete one or more Storage Files. Batch: repeat --file-id. --dry-run to preview. Without --yes it asks on a terminal;
    --json, --dry-run and a session without a terminal never ask.

  storage file-tag
    Add and/or remove tags on a file in a single operation. Both --add and --remove are repeatable.

  storage load-file
    Import an already-uploaded Storage File into a table. Useful for files uploaded by components or file-upload,
    and the recovery path after a failed upload-table import (no re-upload). --incremental to append rows.
    Since 0.98.0: --wait/--no-wait + --timeout SECONDS (default 600) behave exactly as on upload-table
    (--no-wait returns job_id; a wait timeout is STORAGE_JOB_TIMEOUT, exit 4, the import keeps running). Branch-aware.
    --import-method: as on upload-table (Snowflake only; auto sends nothing).

  storage job-detail
    imported_rows, warnings, results, error. --wait polls until the job finishes (--timeout budget).
    Exit 0 for success/waiting/processing; exit 1 STORAGE_JOB_FAILED when the job ended in error (details are
    still returned); exit 4 on a --wait timeout. Job ids are project-scoped (no --branch; the active branch does
    not matter). Read-only. Use it to follow `upload-table --no-wait` / `load-file --no-wait`.

  storage unload-table
    Export a table to a Storage File. The file stays in Keboola for other components to use.
    --tag assigns tags to the exported file. --download also saves it locally. Branch-aware.
    --progress reports the --download transfer as on download-table (nothing to report without --download).
    --file-type parquet produces a sliced Parquet file (CSV default). With --download, --output
    is a directory that will hold one .parquet file per slice plus _manifest.json.
    Default parquet directory: ./{project}/{table_id}.parquet/ (mirrors Keboola addressing).
""",
    "stream": """\
#### Data Streams (OpenTelemetry / OTLP)

  stream list
    List Data Streams sources (id, name, type, secret-free base endpoint).
  stream create-source
    Create an OTLP (default) or HTTP source; polls the async task and returns the endpoint.
    For OTLP, auto-provisions the logs/metrics/traces sinks (bucket in.c-otlp-<source>) so data
    lands in Storage (idempotent; --no-sinks for a bare source).
    --if-not-exists returns an existing same-named source as status=skipped.
  stream detail
    Takes --source-id ID or --name NAME (the positional SOURCE_ID is removed since 1.0.0).
    Show base + per-signal endpoints (/v1/logs|/v1/traces|/v1/metrics), protocol http/protobuf,
    and destination bucket/tables (from sinks). The secret embedded in the OTLP URL is MASKED
    by default; pass --reveal to print it (e.g. to wire OTEL_EXPORTER_OTLP_ENDPOINT).
  stream delete
    Takes --source-id ID. Since 1.0.0 the positional SOURCE_ID is removed (usage error, exit 2).
    Delete a source (destructive, async task polled to completion). Use --yes to
    skip the confirmation. Since 1.0.0 its old name --force is removed (usage
    error, exit 2).
  Notes: uses the per-project Storage token (no manage token). Control plane = stream.<region>
  derived from connection.<region>. The OTLP ingest host is stream-in.<region>, returned in
  source.otlp.url -- never derived. The raw Stream API does not auto-create sinks, so kbagent
  provisions the 3 OTLP sinks itself on create-source --type otlp (--no-sinks to opt out). Send
  OTLP/HTTP to <endpoint>/v1/logs|/v1/traces|/v1/metrics; data lands in in.c-otlp-<source>.* tables.
""",
    "change": """\
#### PR-mode changes (#1065)

  Use --actor human, assisted:agent:owner or autonomous:agent:owner on change create. Self-declared, default unknown.

  A sync tree whose manifest has "prMode": true (`sync init --pr-mode`) takes changes through git:
    change create "<title>"   -> git branch from the base branch (gitBranching.defaultBranch)
    flow schedule / flow update / config update / transformation edit
                             -> write the LOCAL files of the change, not Keboola
                                ("production unchanged; N file(s) changed in change '<title>'")
    change finish            -> encrypt plaintext # values, commit only the sync tree, push, open PR
                                (the sync tree = .keboola/, the branch folders, OWNERS.yml and
                                the repository's CODEOWNERS file, which finish regenerates
                                from OWNERS.yml; since vNEXT)
  Production changes only after the PR is merged and CI runs `sync push`. Never report a PR-mode
  write as applied in Keboola.
  On the base branch a PR-mode write is USAGE_ERROR naming `kbagent change create`: create a
  change, do not reach for --direct. `--direct --reason TEXT` is a direct write (writes to Keboola,
  logged in .keboola/direct-writes.log, DIRECT_WRITE warning): only on the user's explicit ask.
  PR mode refuses unsupported production CLI writes in config, flow and transformation (PR_MODE_PROJECT).
  Other non-staged writes add a NOT_VIA_PR warning:
  tell the user it skipped review (not `config new` without --push: local files only). A dev-branch target (--branch, branch use) is outside PR mode.
  The config row-* commands are PR-mode commands too. PR mode is a guard rail, not a lock.
  Project marker (since vNEXT): `sync init --pr-mode` also writes Storage branch metadata
  KBC.kbagent.prMode (host/owner/repo, sync dir); `sync pr-mode-status` shows it, `sync init
  --adopt-existing --no-pr-mode` removes it. OUTSIDE the marked tree (another folder or machine)
  and over `kbagent serve`, a PR-mode write to production of that project is PR_MODE_PROJECT
  (exit 1, HTTP 409): clone the named repository and make a change there; do not reach for
  --direct. Unsupported configuration CLI writes stop here too. Other writes get NOT_VIA_PR (REST: Kbagent-Warnings header). A failed marker read
  never blocks (PR_MODE_MARKER_UNKNOWN on a PR-mode write).
  (since vNEXT) The 1.5.0 betas called this mode code-first / gitops: `sync init --gitops`,
  `sync gitops-status` and `sync reconcile --from-pr` are refused (use --pr-mode,
  pr-mode-status, --pr). A manifest with the key "gitops" is CONFIG_ERROR: run `sync init
  --adopt-existing --pr-mode` there (it also deletes the old marker KBC.kbagent.codeFirst).
  `change create/finish --dry-run` show the plan. `change finish` without gh prints the
  compare URL (warning, exit 0) and is safe to re-run; it refuses a plaintext # value in any
  commit of the change (squash first). `change delete` (destructive, --dry-run) discards it.
  Git state refusals are CHANGE_REFUSED (exit 1); a failed git/gh call is GIT_COMMAND_FAILED.
  (since vNEXT) A new PR requires `change finish --summary "what changes and why"` or `--summary-file PATH` (`-` reads stdin).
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
  (since vNEXT) `change finish` first runs `sync validate --changed` on the production tree: a
  validate error refuses it (fix the files; --skip-checks only on the user's ask), a plaintext #
  value is encrypted, not refused; `sync plan` runs after the encryption and goes into the PR
  body only when kbagent-check.yml does not post plan comments; --return-to-base checks out the base branch afterwards (else it prints the git command).
  `change detail` shows last_checks, pull_request (state, checks), overlapping_drift_prs (merge
  them first), the apply receipt after the merge and next_step: read next_step to say what to do.
  Inside a PR-mode tree its project is the default --project of every command; a --project or
  KBAGENT_PROJECT naming another project refuses a WRITE with PROJECT_MISMATCH (exit 5): run that
  write outside the tree. A read of another project runs, with a PROJECT_OUTSIDE_TREE warning.
  Coverage (state it, never say "enforced"): via pull request (reviewed before production, by
  convention) = configurations changed through a change; detected after the fact =
  configurations changed outside git (drift is scheduled hourly. GitHub can delay it by hours.
  Run kbagent-drift.yml manually for an immediate check. GitHub disables schedules after 60 days without repository activity); not covered = table data, jobs, tokens, triggers and notifications
  (snapshots only), writes through kbagent serve or other tokens until the next drift run.
""",
    "sync": """\
#### Project Sync

  Opt-in CI checks (since vNEXT): KBAGENT_OUTPUT_CHECK and KBAGENT_PREVIEW=1. See the change skill.

  sync preview --verify-output FILE checks one reported output against trusted JSON (table_id, columns, rows of strings).

  sync init
    Initialize sync working directory. --git-branching enables git-to-Keboola branch mapping.
    --pr-mode turns on PR mode ("prMode": true, implies --git-branching; with
    --adopt-existing turns it on in an existing manifest): see `kbagent context change`.
    --with-workspaces (since 0.96.1, CLI-25) sets "syncWorkspaces": true in the manifest
    (with --adopt-existing: turns it on in an existing one; --no-with-workspaces turns it off). pull/diff/push/clone then also
    sync shared SQL workspaces: keboola.sandboxes configs with no parameters.id and
    runtime.shared true (Python/R and legacy SQL sandboxes carry parameters.id and stay
    skipped). Config only: push never runs a job, opens a SQL editor session or loads
    tables; a parameters.backendSize change adds a workspace_backend_size warning (an open
    session keeps its size). A `push --force` DELETE removes the workspace's SQL editor
    sessions of every user in the push branch, then the config (a plain push holds it back
    under skipped_deletions); if listing/deleting sessions fails the config stays and the
    error is reported. push --dry-run --force lists them (warnings[] workspace_sessions:
    session_count, session_ids). sync clone warns per workspace whose
    input tables the target lacks (workspace_input_tables_missing). Removing the key makes
    the next pull drop the entries as "ignored", except a locally edited workspace, which
    pull (also --force) keeps and reports as "skipped" (only --theirs deletes it). An
    ignoredComponents entry wins.
    --with-snapshots (#1065) sets "syncSnapshots": true (with --adopt-existing; --no-with-snapshots turns it off). Every
    pull then writes READ-ONLY snapshots snapshots/table-triggers.json (production only),
    snapshots/notifications.json and snapshots/tokens.json -- no token value, a webhook URL is
    stored as url_scheme + url_host + url_sha256. Push never applies them; sync status /
    sync diff list them under not_via_pr (only while syncSnapshots is on). Any failing source
    (a token without canManageTokens -- the API answers 200 with only itself --, a connection
    error, a payload that is not a list) keeps its old
    file and adds a SNAPSHOT_SKIPPED warning; pull --no-snapshots skips them for one run.

  sync pull
    Download configs as local files. Idempotent, protects local modifications.
    --force (semantics corrected since 0.53.0): re-pull over locally-modified configs.
    A config edited locally whose remote is UNCHANGED is PRESERVED (its pending delta stays
    pushable -- NOT discarded, NOT silently re-stamped). A true merge conflict (the config
    changed BOTH locally and on the remote since the last pull) ABORTS the pull (exit 1,
    SYNC_CONFLICT) listing each conflict; resolve via sync diff then push-or-discard, then pull.
    --theirs (since 0.72.0): remote wins everywhere -- overwrites locally-modified configs
    and rows, restores deleted/missing files, resolves conflicts by taking remote (no abort).
    The supported way to reconcile a drifted tree with production (no manifest surgery).
    Since 0.72.0 plain pull also re-materializes a tracked config whose local dir is missing
    (manifest<->disk invariant), so delete-dir-then-pull refetches. Applies to rows too.
    Config-level isDisabled round-trips as sparse `is_disabled: true` in
    _config.yml -- absent key means enabled; pull writes it, diff surfaces drift, push sends it.
    --job-limit controls max recent jobs per config (default 5). For large projects,
    automatically falls back to per-config job fetching to ensure all configs get job history.
    Auto-detects renamed configs and renames local directories to match (uses git mv in git repos).
    A config dir moved by hand keeps its id (since 1.0.0, #792): diff lists moves[]
    (moved_from/moved_to), push creates and deletes nothing for it and saves the new path;
    a missing dir whose id 2+ dirs carry is an ambiguous move (conflict, nothing pushed).
    A swap/rotation/symlink (a tracked dir carrying another tracked config's id) is held as
    an identity conflict: nothing pushed, pulled or saved until the dirs are moved back.
    Strict local files (since 1.0.0): a _config.yml (config or row) that is not valid YAML,
    not a mapping, or has an unknown top-level key is an errors[] entry
    (SYNC_LOCAL_FILE_INVALID, path) in diff/push: the config is held (never deleted, created
    or updated) and the command exits 1. Extra configuration keys go under
    _configuration_extra. A missing description: equals ''.
    --branch: per-invocation dev-branch override. Same semantics as sync push/diff.
    Ignored components (since 0.91.0, #689): keboola.sandboxes + keboola.mcp-server-tool are
    always excluded (except shared SQL workspaces under syncWorkspaces, since 0.96.1),
    unioned with the manifest's ignoredComponents list
    (.keboola/manifest.json) -- a per-tree exclusion knob honored by pull/diff/push. A
    component newly ignored has its manifest entry dropped and local dir removed on the next
    pull, reported with details[].action "ignored" -- distinct from "removed", which means
    the config was genuinely deleted on the remote.
    One project per directory (since 0.100.0, CLI-31): sync pull, diff and push (also
    --all-projects) refuse a directory whose manifest project.id or apiHost differs from
    the --project project -- CONFIG_ERROR (exit 5) naming both project IDs, before any API
    call. A project registered without project_id costs one token verification call. To
    copy configs between projects, use sync clone.

  sync ci-init
    (PR mode, #1065) Writes the GitHub Actions workflows into the git repo holding the
    sync dir. kbagent-check.yml (PR): sync validate --changed + sync plan --format
    markdown with the READ-ONLY secret KBC_TOKEN_READONLY on those two steps only; the plan
    is ONE PR comment marked <!-- kbagent-sync-plan --> (or the job summary with
    --no-plan-comment: a comment shows configuration to every reader of the repository).
    Fork PRs: validate --changed --offline only. kbagent-apply.yml (push to
    gitBranching.defaultBranch): sync push --activate-schedules --change-description "PR #N
    <sha> by <login>: <title>" in GitHub Environment --environment, NEVER --force (skipped
    deletions listed in the job summary), then commits back what the push rewrote.
    kbagent-apply-deletions.yml (run by hand, approved by the environment reviewers): sync
    push --force. kbagent-drift.yml runs sync drift --open-pr with the read-only token.
    Scheduled hourly, it can be delayed by GitHub for hours. Run it manually for an immediate check. kbagent-digest.yml (Monday 06:00 UTC): sync report + sync digest-publish, optional
    Slack via secret SLACK_WEBHOOK_URL (a PUBLIC repo is refused by digest-publish). The check
    has a read-only check job (validate, CODEOWNERS --check, one plan run) and a publish job
    (comment + sync pr-labels --file; the only job that writes, no Keboola token). kbagent-drift-reject.yml: only a Drift PR closed without merging AND labelled
    kbagent-reject is rejected (a plain close changes nothing; add the label BEFORE the close,
    only the close triggers it, a label on a closed PR does nothing): a preview comment (reconcile
    --dry-run), then after the environment approval sync reconcile --pr N --yes with the
    write token. kbagent-preview.yml / kbagent-preview-cleanup.yml: sync preview /
    preview-delete, opt-in (variable KBAGENT_PREVIEW=1). --runs-on LABEL (repeatable, since vNEXT):
    the runner of every job (default ubuntu-latest); a re-run without it keeps the existing one,
    like --environment and --plan-comment / --no-plan-comment; when the files disagree it is
    INVALID_ARGUMENT naming the option to pass (ask the user, never guess the environment).
    A pull request runs code on that runner: a self-hosted one must be ephemeral, never for a
    public repository; tell the user (any other runner adds warnings[] RUNNER_SHARED_WITH_PRODUCTION).
    Workflows of another sync directory of the repository are
    refused, also with --force. Local files only. Existing files with other content: ALREADY_EXISTS (exit
    1) unless --force; no git repo or a symlinked .github: CONFIG_ERROR (exit 5). Tell the
    user to put KBC_TOKEN and optional KBAGENT_PUSH_TOKEN only in the deployment Environment
    with required reviewers. Set KBC_STORAGE_API_URL. Every repository writer can access
    KBC_TOKEN_READONLY and read production data. Optional KBAGENT_DRIFT_TOKEN needs
    Pull requests: write only, without bypass rights.

  sync doctor (since vNEXT, #1065)
    --workflow NAME checks only the supplied project credential. Regenerate CI to check each secret on its runner.
    Read-only readiness check of a PR-mode repository; each check pass|warn|fail|skip with
    `fix` (the exact command): pr_mode, git_repository, github (gh), secrets KBC_TOKEN +
    KBC_TOKEN_READONLY (names only), push_token KBAGENT_PUSH_TOKEN (deployment
    Environment only), variable KBC_STORAGE_API_URL, environment (required
    reviewers), actions_pull_requests, branch_protection (can github-actions[bot] push),
    workflows (every file sync ci-init writes, equal to its output), kbagent_version, preview
    (KBC_TOKEN_PREVIEW only in the kbagent-preview Environment with required reviewers; a
    repository copy fails), project (token = manifest project), project_marker
    (KBC.kbagent.prMode), last_apply (the record of the last apply: started / unknown outcome /
    creates the tree lacks = the next apply refuses with APPLY_RECOVERY_REQUIRED). Unknown answers
    (no admin, old gh) are warn, never fail; ok is false when GitHub was not checked.
    Exit 1 when a check fails. Run it after setup and when a workflow
    fails; relay each fix to the user (secrets and settings are theirs to set).
    `sync ci-init --verify` runs it after writing; `sync init --pr-mode --ci` = init + pull +
    ci-init + doctor.

  CI-only (hidden from `kbagent sync --help`, still runnable): `sync reconcile` (the
  kbagent-drift-reject.yml workflow), `sync drift-merge`, `sync receipt prs`, `sync receipt
  finalize` (steps of kbagent-apply.yml) and `sync recover` (after APPLY_RECOVERY_REQUIRED). See
  "sync drift / sync reconcile / sync drift-merge" and "sync receipt prs / sync receipt finalize
  / sync recover" below.

  sync status
    Show local changes since last pull (SHA256-based). LOCAL check only --
    it never contacts the API, so it cannot see remote drift; use sync diff
    for a local-vs-remote audit (human output says so since 0.72.0).
    Also returns plaintext_secret_warnings (since 0.55.0): in-sync
    configs/rows whose #-secrets are still plaintext on the remote
    (pre-0.54.0 leak; #378). Fix = re-push on >=0.54.0 + rotate (version
    history keeps the plaintext).

  sync diff
    3-way diff: local vs pull-time snapshot vs remote. Detects conflicts.
    --branch: per-invocation dev-branch override. Wins over
    manifest.branches[0] / 'branch use' active branch / git-branching mapping.
    Requires exactly one --project.
    Branch-scoped (since v0.89.0, #649): the local side is read from exactly ONE tree --
    the target branch's subtree, or main/ when the target has none. `sync pull --branch
    <dev>` re-targets the WHOLE manifest to that branch, so a later production diff
    reads a main/ tree the manifest no longer tracks. Entries belonging to another
    branch's tree are excluded from the changeset and reported under `orphaned`
    (summary.orphaned + details: component_id, config_id, path, branch_id, branch_path,
    exists_on_target, reason, hint); human mode previews the first 10. An orphaned FILE
    whose _keboola.config_id still resolves on the target is ADOPTED (unchanged/modified),
    never re-created; a same-tree id claim keeps the #482 fork-by-copy CREATE. An adopted
    file has no baseline unless it records _keboola.base_config_hash (a config new --push
    scaffold): without one a difference is a CONFLICT, never modified, and two files with
    one id are both conflicts (since 0.99.0, #792 E). sync pull keeps such a file with
    local changes (skipped, "locally modified, not tracked in the manifest"); --theirs
    overwrites it. Fix a non-zero summary.orphaned with `sync pull`; promote dev-only
    configs with a branch merge (merge-request, or the Keboola UI), never by pushing
    them to production.
    Ignored components (since 0.91.0, #689) are excluded from BOTH sides of the comparison,
    so a stale manifest entry or leftover dir for one of them contributes nothing --
    not added, not deleted, not orphaned. Push builds on this diff, so it plans nothing
    for them either (closes the delete-dir-then-push trap for ignored components).

  sync push
    Push local changes. Auto-encrypts secrets. Skips conflicts (pull first).
    Deletes are 3-way (since 1.0.0): --force never deletes a config or row changed remotely
    (a config's rows included) or one without a trustworthy baseline -- it is a CONFLICT,
    listed with its next step in refused_deletions[]. sync diff lists rows added in the UI
    under remote_only_rows[] (push never creates or deletes them).
    A config DELETE and a config UPDATE are conditional (If-Match on the version push read):
    a config edited in the UI after that read is neither deleted nor overwritten -- errors[]
    entry SYNC_CONFLICT, exit 1, local files and manifest untouched, and its rows are not
    pushed either (one entry each, with the config's own error code). A plain pull or a
    manual merge keeps the old baseline: copy the folder(s) aside, pull --theirs (overwrites
    every local change), re-apply, sync diff, sync push.
    Push reads a config's files once: a file changed while it reads is SYNC_LOCAL_FILE_CHANGED
    (nothing sent; push again). A file edited during the update is not overwritten
    (warnings[] LOCAL_EDIT_DURING_PUSH) and stays a local change for the next push.
    Do not edit the tree while push runs; never re-run push blindly after SYNC_CONFLICT.
    Rows (since 1.4.0): push reads the parent config right before its first row write and
    blocks all its rows (errors[] SYNC_CONFLICT or the read's code, nothing written) unless
    the version matches what diff read (parent_remote_version) or what push's own update
    answered. The window after that check is not bounded: run sync diff right before push.
    One run per folder (since 1.4.0): every sync command (and config new --output-dir /
    config rename --directory into a tree) holds .keboola/lock; a second run fails at once
    with SYNC_DIRECTORY_BUSY (exit 1, retryable): wait for the other run, then run it again.
    Never delete .keboola/lock (a crashed run frees it). Needs a local disk.
    sync pull records folders it deletes under manifest pendingRemovals first: never edit
    that key, never run an older kbagent on such a tree (it re-creates them);
    PENDING_REMOVAL_KEPT = ask the user to delete or move the folder.
    Fails if encryption fails (plaintext secrets never pushed). Use escape hatch flag only if you know what you are doing.
    --change-description TEXT (or --change-description-file) stamps every config/row version
    the push writes (CI: "PR #42 abc1234 by jane: title"); without it the fixed texts stay.
    --activate-schedules (production only; INVALID_ARGUMENT on a dev branch) activates the
    keboola.scheduler configs this push created or updated, and those whose activation failed
    before, with the Scheduler service; any other schedule is left alone (the token needs the
    project role admin or share; limited tokens are refused):
    schedule.state enabled fires, disabled stays registered but paused (the UI's pause). A
    --force delete deregisters first. A schedule whose new target id is not linked yet is not
    activated. Every failure is an errors[] item (exit 1). Read schedules_activated (with state)
    / schedules_deregistered. Each activation has registration new|existing|unknown (read from
    GET /schedules; schedules_summary: new / already_registered (updated) /
    unknown / deregistered): a NEW enabled schedule starts to run, so run
    --dry-run first. Always explicit (prMode: true does not set it); needs flow.schedule.
    PR-mode tree: a production push exits 1 for each merged change it holds back because
    Keboola changed it too (errors[] SYNC_CONFLICT: sync reconcile keeps git's version,
    reverting the merge Keboola's), for an edited config or row deleted in Keboola, and for an
    edit of only an encrypted value whose side is not proven (Keboola changed it too: change
    something else in the file too). Such an edit that git provably made is an update
    ("update, encrypted value" in sync plan) and is pushed.
    Warning SCHEDULE_NOT_REGISTERED names tracked schedules the push left alone that do not run
    as their files say; tell the user. sync push / sync pull on a `kbagent change` branch:
    CHANGE_REFUSED (push: change finish; pull: on the base branch).
    Every secret is encrypted BEFORE the first write (since 0.99.0, #792 F): an
    ENCRYPTION_FAILED stops the push before anything reaches the remote (message ends
    "Nothing was pushed."), so run the same push again after the fix -- it creates
    nothing twice.
    Workspace delete (since 0.96.1, syncWorkspaces trees): a --force push that deletes a shared
    SQL workspace also deletes its SQL editor sessions (every user's, push branch) and their
    backend workspaces, which config restore does not bring back; check
    `sync push --dry-run --force` (warnings[] workspace_sessions) first. --force is destructive-class (a policy denying
    cli:destructive or --deny-destructive blocks it; plain push stays write-class).
    Fresh-CREATE behavior: if the manifest contains a placeholder entry at
    (component_id, path), the create path updates it in place (no manifest duplication)
    and propagates any KBC.configuration.* metadata via set_config_metadata. Re-pushes
    against the now-real config id are naturally idempotent.
    Fresh-CREATE variable binding: when a keboola.variables config + its
    values row are created alongside a transformation in the same push, the transformation's
    variables_id / variables_values_id are rebound to the assigned ULIDs (not placeholder
    dirnames), the row's values are hoisted even when the scaffold row file has no _keboola
    block, and the row's placeholder parent is remapped before POST. job run then succeeds
    without a post-push config variables-set step.
    --branch: per-invocation dev-branch override. Same semantics as sync diff.
    When no <branch_name>/ subtree exists on disk, the local default tree
    (main/) is read as the source and promoted to the target branch; API writes still target
    the branch id.
    --no-name-drift-warnings: suppress the cosmetic name_drift_warnings
    array from the result envelope.
    Never-fetched guard: a manifest entry with an empty pull_hash and no
    local files (pre-0.72 name-collision phantom) is NEVER planned as a remote DELETE;
    diff/push exclude it and report it under never_fetched with a warning -- run sync pull
    to materialize it. Local deletion of a properly-pulled config deletes on push --force
    only (#792): a plain push deletes nothing and lists the deletion under skipped_deletions,
    also in --dry-run. A config or row deleted on the remote since the last pull is
    remote_deleted: push never re-creates it, sync pull removes the local copy.
    Adopted-by-id writeback: pushing an untracked local file whose
    _keboola.config_id resolves on the branch (adopt-update, #482) now also writes the
    manifest entry, so follow-up diffs are stable and a later local delete is detected.
    Branch-scoped (since v0.89.0, #649): push consumes the diff's changeset, so configs
    tracked on another branch's tree are never planned as creates -- they ride along on
    the result envelope under `orphaned` instead (see sync diff). --dry-run agrees.

  sync clone
    Since vNEXT, PR-mode clones check credentials before bucket creation. --dry-run lists blocked paths.
    Clone a reference synced tree into a fresh target project + parameterize it
    (bucket_map / variable_values / instance_rename overrides), then push so every
    config CREATEs fresh. keboola.flow task configIds + variable links remap
    reference->ULID; since 0.96.1 also shared-code links, legacy keboola.orchestrator
    task configIds, task configRowIds and schedule targets (link_remaps counts each
    kind; an unset link is an errors[] entry, a failed PUT is sent by the next push).
    Idempotent (re-run -> no_changes); needs a fresh target.
    Read warnings[] after a clone (also --dry-run, 0.96.1+): missing_task_target (a
    flow/orchestrator task runs a config not in the tree), encrypted_values_copied
    (KBC:: paths the target cannot decrypt; secret_keys: plaintext in _config.yml +
    sync push, unencryptable_keys: encrypt values, oauth_keys: authorize again),
    data_app_not_deployed (run data-app deploy), schedule_not_active (clone never
    activates schedules; flow schedule does). Only the run that creates the configs
    reports them -- a re-run returns warnings: [], so keep them from the first run.
    Override files must be flat {id: scalar} mappings (0.89.0+); a nested/list/null
    value -> CONFIG_ERROR naming the key + type.
    Clone recreates the reference's storage buckets in the target from
    storage/buckets.json BY DEFAULT (--no-create-buckets skips it; buckets only,
    not tables/data). A linked (shared) bucket is linked to the same source as in
    the reference (listed in linked_buckets; a refused link -> bucket_errors).
    Note: --dry-run still creates --target-dir on disk (copy + overrides + manifest)
    but does not push.

  sync branch-link
    Link git branch to Keboola dev branch. Auto-creates if needed.

  sync branch-unlink
    Remove git-to-Keboola branch mapping.

  sync branch-status
    Show current branch mapping status.

  sync validate (since vNEXT, #1065)
    Unmarked credentials only block new or edited PR-mode files. See sync doctor/report for old findings. Review .keboola/credential-allow.json for public fixtures only.
    Read-only check of the local tree, meant as the CI check of a PR-mode PR.
    Runs the checks the write commands run: strict _config.yml reading
    (SYNC_LOCAL_FILE_INVALID, also a non-mapping _configuration_extra), the
    keboola.flow checks (INVALID_FLOW_DEFINITION; live flow schema when online),
    the component JSON schema, rows against the row schema when the component
    publishes one (CONFIG_SCHEMA_INVALID: a WARNING unless --strict, because Storage
    does not enforce schemas; `enum: []` is skipped; messages never quote a value; a
    schema that cannot be read or used is SCHEMA_UNAVAILABLE, an error with --strict;
    a component with no published schema is only noted), keboola.scheduler rules as the Scheduler applies them (5-field cron
    or @daily-style macro, timezone, state, target keys; the target in the tree or
    the project: INVALID_SCHEDULE), a '#' key whose value is neither KBC:: ciphertext
    nor exactly one {{ vault.KEY }} reference
    (SYNC_PLAINTEXT_SECRET; key paths only, never values), and SELECT statements
    the runtime skips (warning), and a new keboola.scheduler config for a flow the
    project already schedules (DUPLICATE_SCHEDULE: a warning, an error with
    --strict; `sync plan` warns too). Use --changed in CI: an unchanged config pulled
    from Keboola can fail its own schema. The active project / branch / git
    mapping pick the tree in every mode; --offline (or no registered project)
    only skips schemas and remote schedule targets, listed under skipped_checks
    (also: components with no schema or row schema, configs of an unknown
    component). Without a project a CHECKS_SKIPPED warning says so; `tree` names
    the branch tree read. Timezones come from the bundled tzdata list.
    Exit 1 on any error.

  sync plan (since vNEXT, #1065)
    What a plain `sync push` would do, read-only: needs no write permission
    (push --dry-run is write-class) and writes nothing (no write, no encrypt
    call). In a PR-mode tree plan and validate read an unlinked git branch (not
    only a change branch) as production (warning UNLINKED_BRANCH_PRODUCTION / chosen_by);
    pull/push/diff still refuse it. Each change: action create|update, risk write|destructive (the
    permission vocabulary), changes_what_runs for keboola.flow /
    keboola.scheduler. Creates push would refuse are in refused_creates (reason
    in errors[]). impact (scope local_tree) = flows of the tree whose tasks run a
    changed config (a task with componentId + configId, type job or none), also
    through flows that run flows and new configs by their placeholder id; schedules whose target is a changed or impacted flow.
    skipped_deletions (need --force), conflicts, remote_changes and remote_only
    (new in Keboola) are listed apart. --format markdown: stdout holds only a PR comment starting with
    `<!-- kbagent-sync-plan -->` (names escaped); the Success:/Failed: line goes
    to stderr. Exit 1 when errors[] is non-empty.

  sync report
    sync report apply_evidence[].changes[] shows apply-time PR evidence, self-declared actor, history_status and output_verification. Unknown evidence stays unverified.
    (since vNEXT, #1065) Who changes what, how often, and what breaks, from the git history of
    the sync directory plus Keboola jobs. Read-only, no lock. Sections: activity (commits and
    merged PRs per author, top-level folder and config in the last --days days; ACTIVITY, never
    present it as productivity), drift (commits starting "drift:", PRs from kbagent-drift/
    branches, and `gh` counts of label kbagent-drift when gh works), direct writes
    (.keboola/direct-writes.log), failures (jobs in error joined to the config version that ran;
    `pr` is set when the version's changeDescription names "PR #N", else `pr_reason` says why),
    unowned production (flows with no commit for --stale-days and no description; flows with no
    schedule and no table trigger -- cross-project triggers are not checked). Without a project
    only the git sections run (warning NO_PROJECT). A failed Keboola read is an errors[] entry,
    exit 1 after the report. Run it on the base branch: it reads the history of HEAD.
    --format markdown prints a weekly digest to commit or post.
    (since vNEXT, W25) With OWNERS.yml in the sync dir: `ownership` (config_commits and failed
    jobs per team and service; an empty team = no rule owns it) and unowned.ownerless_flows.
    Unowned production is split: flows without an owner (no OWNERS.yml rule) vs flows without a
    trigger (no schedule, no table trigger) vs stale flows.

  Ownership and visibility (since vNEXT, #1065 W21/W25; GitHub or local files only, never
  Keboola; read-class)
    OWNERS.yml at the sync dir root: version 1, teams {name: {github: [@org/team]}}, rules
    [{path GLOB | component ID-GLOB, team, service, github?}]. Paths are relative to the
    production tree (main/), match a config dir or a parent; `*` stops at `/`, `**` does not;
    the LAST matching rule wins (CODEOWNERS order). `sync init --pr-mode` writes a commented
    example (never over an existing file). An invalid file is an OWNERS_FILE_INVALID warning in
    plan/report, SYNC_LOCAL_FILE_INVALID in generate-codeowners. `sync plan` adds owner per
    change and ownership.cross_team (a flow of team A runs a changed config of team B).
    meta_owners (team or handles) own OWNERS.yml, CODEOWNERS and kbagent-*.yml workflows; a rule
    without handles is a bare line (clears earlier owners). `sync owners generate-codeowners
    [--dry-run] [--check]` (--check: exit 1 when out of date) writes one block, always after every
    hand-written line (CODEOWNERS_OVERRIDES_MANUAL names a hand line it overrides),
    `# BEGIN kbagent owners: DIR` .. `# END kbagent owners: DIR` into the CODEOWNERS GitHub reads
    (.github/, root, docs/; else .github/CODEOWNERS); lines outside the block are kept;
    unbalanced markers are refused; a rule matching nothing warns OWNERS_RULE_UNMATCHED.
    `sync pr-labels --pr N [--file FILE]` (CI, check workflow; --file = the check job's
    `--json sync plan`, no Keboola call): plan -> labels kbagent-change (never on a
    Drift PR), risk:write | risk:destructive, area:<component type>; stale risk:*/area:* are
    removed, missing labels created. `sync digest-publish --file FILE [--allow-public]` (refuses a PUBLIC
    repository, CONFIG_ERROR, nothing posted, unless --allow-public; CI, weekly
    kbagent-digest.yml): FILE = `kbagent --json sync report --project ALIAS --days 7 --format markdown`;
    updates ONE pinned issue "kbagent weekly digest" (label kbagent-digest, first body line
    `<!-- kbagent-digest -->`), the previous week's body kept as one comment; returns a Slack
    `summary`. Both: no signed-in gh = GH_UNAVAILABLE warning, exit 0, nothing changed.
    `change finish` labels its PR kbagent-change + area:* (failure = GH_LABELS_NOT_SET warning).

  sync pr-mode-status
    (since vNEXT, #1065) Whether the project is in PR mode: its marker (repo, sync dir, who,
    when), read fresh, and whether the tree at --directory is the marked one. Read-only.
  sync drift / sync reconcile / sync drift-merge
    (since vNEXT, #1065, PR mode) Drift = configs changed in Keboola outside git.
    `sync drift` compares production with the base branch tree, reads each drifted config's
    version history (author, time, change description) and groups changes into cascades: a
    change --gap-minutes (60) or more after the previous one starts a new cascade; a config
    already in an open Drift PR joins it; a new cascade joins the newest open Drift PR only while
    that PR has no submitted review. Read-only without --open-pr. With --open-pr (clean checkout
    of the base branch, git + signed-in gh) it pushes kbagent-drift/<date>-<n> branches and opens
    or updates PRs labelled kbagent-drift; the PR body ends with a `<!-- kbagent-drift {...} -->`
    block (configs, base_versions, project, directory). It never writes Keboola; plaintext `#`
    values are masked (DRIFT_PLAINTEXT_SECRET). `sync reconcile --pr N` (a Drift PR closed
    without a merge AND labelled kbagent-reject; a plain close changes nothing) is DESTRUCTIVE: it writes origin/<base> over production, only where
    production still has the PR's base version (else errors[] SYNC_CONFLICT); configs added or
    deleted in Keboola, or with a row deleted there, are refused; rows added there are deleted. Dry-run first and confirm with the user. `sync drift-merge --pr N --pr M` folds
    Drift PRs into the first one (refused when a config has two base versions).
    reconcile --dry-run that cannot fetch origin/<base> (CI checkout without credentials)
    reads the local origin/<base> ref, warning BASE_NOT_FETCHED; a real reconcile: CONFIG_ERROR.
    A Drift PR whose versions a drift run changed loses its approvals (a comment says so).

  sync receipt prs / sync receipt finalize / sync recover
    (since vNEXT, #1065) Apply receipts. A production `sync push` in a PR-mode tree first
    reads the last apply's record (branch metadata KBC.kbagent.applyReceipt) and refuses with
    APPLY_RECOVERY_REQUIRED (exit 1, nothing written) when that apply did not finish or created
    configs the tree does not track (its commit-back never reached git). With
    --change-description it writes .keboola/receipts/<UTC>-<sha>.json (PRs, per config change
    type + version + schedule + error, created, state_persisted). `receipt prs` lists the PRs
    merged since the last ok receipt and the change description ("PRs #41, #42 <sha> by ...");
    `receipt finalize` sets state_persisted (CI helpers of kbagent-apply.yml). `sync recover`
    (write) lets the next push adopt the created ids instead of creating them twice: run it
    on the base branch inside `change create`, then `change finish` and merge. Never re-run an
    apply by hand to "fix" APPLY_RECOVERY_REQUIRED.
    sync plan / sync validate in a PR-mode tree also fail with OVERLAPS_OPEN_DRIFT (a
    touched config is in an open Drift PR: merge that first) and REMOTE_CHANGED_SINCE_BASE
    (changed in Keboola since the baseline); without gh or with --offline: skipped_checks.

  sync preview / sync preview-delete
    (since vNEXT, #1065 W24, PR mode) Run a pull request before the merge.
    `sync preview --pr N` deletes the dev branch kbagent-pr-<N> an earlier preview of this
    repository and PR made (only a branch whose description carries kbagent's stamp; an
    unstamped one is PREVIEW_BRANCH_FOREIGN, never deleted), creates it again, pushes a COPY of
    the tree into it (sync push --branch, never --force; the working tree and manifest are
    untouched) and runs the changed transformations there one after another (by component ID,
    never the folder; flows with --run-flows; extractors and writers never; at most 20). A config
    the push did not write to the branch is not_pushed: an error, never run. A job still running
    at --timeout (1800 s for all jobs; the first job always starts) keeps running, is `timeout`,
    the rest `not_started`: never killed. It runs the PR's code with a write token and costs job
    time: ask the user first. A branch with running jobs is refused (PREVIEW_BRANCH_BUSY,
    retryable). `--repo OWNER/NAME` (default: the origin remote). `--format markdown` is the PR
    comment (<!-- kbagent-preview -->; it never quotes job errors). `sync preview-delete --pr N`
    (destructive, --yes) deletes the stamped branch; none is status not_found, exit 0.
    CI: kbagent-preview.yml / kbagent-preview-cleanup.yml from `sync ci-init`: variable
    KBAGENT_PREVIEW=1 enables preview and cleanup. For matching same-repo PRs, setting
    KBAGENT_OUTPUT_CHECK accepts one contract or an array. Matching transformations run in preview
    and after apply. Other changes create no verification jobs. Protect workflows and review the exact SHA. Otherwise use the kbagent-preview label.
    Use Environment kbagent-preview with REQUIRED reviewers and KBC_TOKEN_PREVIEW only there.
    Without branched storage a dev-branch job reads production tables, so row counts can differ.
""",
    "token": """\
#### Scoped Storage Tokens

  token list
    List the project's Storage API tokens (id, description, created, refreshed, expires, master
    flag, creating token). Secrets are never listed -- `token create` is the only reveal. This is
    where the --token-id for delete/refresh comes from. Acting token needs canManageTokens
    (master NOT required -- unlike `token create`).
    --with-last-used (0.88.0+) answers "which of these are still in use": it derives each token's
    most recent activity from its own event feed and sorts dormant-first, so reading order is
    cleanup order. Opt-in -- it is ONE EXTRA API CALL PER TOKEN (fanned out in parallel).
    Adds lastUsed / lastUsedEvent / lastUsedStatus per token plus a top-level `errors` list;
    without the flag the response shape is byte-for-byte what it was before.
    lastUsedStatus is used | never | unknown | error -- and the distinction MATTERS:
      never   = provably never used (minted inside the ~6-month event-retention window, no activity)
      unknown = older than retention, so the API genuinely cannot say -- do NOT read as "never"
      error   = that token's lookup failed; the row degrades, the audit still completes
    lastUsedEvent tells human traffic (storage.*) from agent traffic (ext.keboola.mcp-server-tool.*).
    CAVEAT: activity inside a DEVELOPMENT BRANCH is invisible to this feed (the endpoint always
    resolves to the default branch), so a branch-only token reads as dormant. Check `branch list`
    before revoking on a project that uses branches.
    --column (repeatable, human output only -- --json is unaffected) selects and orders the table.
    Names: id, description, created, refreshed, expires, master, created_by, last_used,
    last_used_event. An unknown name exits 2 and lists the valid ones. last_used /
    last_used_event REQUIRE --with-last-used (exit 2 otherwise) -- they are derived, so without
    the derivation there is no honest value to show.
  token create
    Create a scoped Storage API token (Keboola single-bucket-write pattern). --bucket-write /
    --bucket-read (repeatable) grant per-bucket write/read; write wins when a bucket is on both.
    --component-access (repeatable) restricts to named components. --can-manage-buckets: all
    buckets and every component's configurations; --can-manage-dev-branches: dev branches and
    branch metadata (a PR-mode apply workflow needs both, and no --component-access, which hides
    every other component). The token secret is printed ONCE
    in a Rich Panel -- store it now, it is never retrievable again. REQUIRES A MASTER (admin)
    token -- canManageTokens alone gets MISSING_MASTER_TOKEN (pre-flight guard, exit 3; a
    non-master token with that flag makes the API 500, issue #599).
  token delete
    Revoke a token by its numeric id (destructive; confirms unless --yes / --json).
  token refresh
    Rotate a token's secret (new secret printed ONCE; confirms unless --yes / --json).
    Needs canManageTokens only -- NOT master-guarded (that API defect is create-only). The new
    secret is NOT written back to config.json: rotating the alias's own token leaves it dead
    until `project edit --project ALIAS --token-stdin` (paste the new secret at the hidden
    prompt; see "HOW TO GET A STORAGE TOKEN IN").
  Notes: uses the per-project Storage token (no manage token). `token create` requires a MASTER
  (admin) token; list/delete/refresh only need the canManageTokens privilege. The importable SDK
  (Client(url,token)) has NO pre-flight guard and mirrors these as
  create_scoped_token / delete_token / refresh_token (dicts on .raw, typed ScopedTokenResult on the facade).
""",
    "transformation": """\
#### SQL Transformations

  transformation create
    Create a SQL transformation. Component id derived from the project
    default_backend (snowflake -> keboola.snowflake-transformation,
    bigquery -> keboola.google-bigquery-transformation; other backends
    require --component-id). SQL is split one statement per script element;
    a single block "Blocks" with one code "Code" is created (UI/MCP parity).
    Each --created-table T adds output mapping T -> out.c-<cleaned-name>.<T>.

  transformation show
    Print the block/code tree with synthetic positional ids b{i} / b{i}.c{j}
    plus storage mappings. Without --component-id every known SQL
    transformation component is probed (404s skipped). ALWAYS run show
    before edit -- ids renumber after every structural change.

  transformation edit
    Apply structured ops to blocks/codes: add_block, remove_block,
    rename_block, add_code, remove_code, rename_code, set_code, add_script,
    str_replace. Ops in one batch apply sequentially against BATCH-START ids
    (mid-batch structural changes do not renumber within the batch).
    --storage REPLACES configuration.storage wholesale -- include every
    mapping you want to keep. --dry-run previews the resulting tree + op
    summary without writing.

  BigQuery partitioning / clustering of an output table: PARTITION BY /
  CLUSTER BY in the SQL only shape the workspace table. The Storage table
  gets its layout from the output mapping -- each storage.output.tables[]
  entry accepts `time_partitioning` {type: HOUR|DAY|MONTH|YEAR, field?,
  expiration_ms?} (no field = ingestion time) OR `range_partitioning`
  {field, range: {start, end, interval}}, plus `clustering` {fields: [1-4
  columns]}. Set them with `transformation edit --storage` BEFORE the first
  run: they apply only when output mapping creates the table. An existing
  table keeps its layout (a load never changes or drops it), so for a table
  that already exists use `storage clustering-set` or the
  kbagent-bigquery-repartition skill. Example entry:
    {"source": "SALES_DAILY", "destination": "out.c-sales.SALES_DAILY",
     "time_partitioning": {"type": "DAY", "field": "report_date"},
     "clustering": {"fields": ["deal_id"]}}
  Verify after the run: `storage table-detail` -> .definition.

  Skipped SELECTs: the Snowflake / BigQuery runtime skips every statement
  that starts with SELECT, so a job whose SQL only SELECTs succeeds even
  when a table is missing. create / edit / `sync push` add a
  SQL_SELECT_SKIPPED_BY_RUNTIME warnings[] entry, `doctor --check
  skipped-selects` lists them in all connected projects. A data check that must stop the job is
  SET ABORT_TRANSFORMATION = (SELECT IFF(<ok>, '', '<message>') ...)
  (BigQuery: IF instead of IFF),
  never SELECT ... 1/0.
""",
    "update": """\
  update
    Upgrade kbagent. Since 0.85.0 this is the ONLY thing `update` touches --
    keboola-mcp-server is neither installed nor refreshed by kbagent; keep it
    fresh yourself with `uv tool install --upgrade --prerelease=allow
    keboola-mcp-server` (see docs/mcp-migration.md). The same flow runs
    automatically on every kbagent startup -- the explicit `update` command
    forces a fresh check.
    Since 0.79.0 a STANDALONE (PyInstaller) binary -- Chocolatey / WinGet /
    Homebrew / apt / dnf / signed zip -- refuses the kbagent stage and reports
    that channel's own upgrade command instead; a uv/pip reinstall there
    installs a SECOND, unrelated kbagent rather than upgrading the packaged
    one. `version --json` then carries kbagent.install_channel and
    kbagent.upgrade_hint; upgrade_command is empty for a hand-unpacked
    archive.
    --beta opts into pre-release versions (PEP 440 betas/rc,
    e.g. 0.43.0b1). Without --beta the auto-update path skips every
    pre-release -- stable users never silently land on a beta. Set
    KBAGENT_INCLUDE_PRERELEASE=1 in env to make every update in the session
    treat betas as installable without re-typing --beta.
    Major versions (since 0.100.0): the updater stays on the running major.
    It installs the next major (0.x -> 1.x) only 28 days after the GitHub
    release v1.0.0 is published, or with `update --major`; --beta alone
    never does. The new major is installed after the command ends and all
    other kbagent processes have exited (a running `serve` holds it). While v1.0.0 exists,
    human mode prints a deprecation notice on stderr and --json adds a
    top-level warnings[] entry with code DEPRECATED_VERSION (keys message,
    hint, current_version, next_version, released_at, migration_at, url).
    AGENTS: when `kbagent --version` is 0.x and this notice appears, ASK THE
    USER before you run `kbagent update --major`. Never run it on your own.
    After an automatic update to a higher major (since 1.0.0): the first
    write or destructive command is refused once with UPDATED_ACROSS_MAJOR
    (exit 6, details.url = migration page). Reads before it get a warnings[]
    entry with that code. Then every command runs. Not after `update --major`,
    not for admin commands, not for `serve` REST routes. The first command
    after an update across BREAKING changelog notes adds a warnings[] entry
    UPDATED_ACROSS_BREAKING (versions = the versions with such notes).
    AGENTS: on UPDATED_ACROSS_MAJOR read the migration page before you run the
    command again.
""",
    "version": """\
  version
    Version info for kbagent. Reports both the locally installed version and
    the latest available; flags any staleness. Since 0.85.0 it reports kbagent
    only -- keboola-mcp-server is a separate distribution kbagent no longer
    tracks, so there is no `dependencies` key in --json.
    --beta reports the latest pre-release (beta / rc) instead
    of the latest stable. Same env override: KBAGENT_INCLUDE_PRERELEASE=1.
""",
    "workspace": """\
#### Workspaces (SQL Debugging)

  workspace create
    Create workspace. Backend auto-detected from project (or override with --backend). Default: headless (Storage API job). --ui: visible in KBC UI (~15s).
    --governed: Snowflake or BigQuery, headless only. A workspace with no login and no credentials (loginType governed) that only Query Service reads, with the project's row/column policies applied; needs a stack whose Connection accepts it (workspace password / direct warehouse login are refused).
    --ui is BROKEN on current SaaS stacks (#755): the keboola.sandboxes create job no longer provisions SQL workspaces, so it ends in WORKSPACE_NOT_FOUND -- do not retry, use headless. A failed create (either mode) trashes the sandbox config it created; when the outcome is unknown (5xx / read-write TIMEOUT / RETRY_EXHAUSTED on the create POST, or any error after the --ui job was queued except QUEUE_JOB_FAILED / WORKSPACE_NOT_FOUND) it keeps the config (a workspace may exist -- check 'workspace list', then 'config delete' if nothing appears); --json error.details carries sandbox_config_id / sandbox_config_rolled_back / sandbox_config_kept_reason / job_id.
    Since 0.47.1, Snowflake headless creates return private_key and an empty password field; use key-pair auth.
    --no-read-only: the workspace reads only its own schema and what is loaded into it (readOnlyStorageAccess false). --read-only (the default) keeps the default of the project (BigQuery: read-only access to all Storage; Snowflake: only with the project feature input-mapping-read-only-storage). The result's read_only is what Storage stored. --no-read-only cannot be combined with --ui.
    A limited token (no admin rights, no canManageBuckets) gets no read-only access on a stack that enforces the workspace rules for limited tokens, and a custom-role identity (a session or PAT of a member without a built-in role, or its minted token; project feature custom-roles) gets none on any stack: Storage refuses readOnlyStorageAccess true with HTTP 403, and the default gives read_only false. kbagent never sends true, so the create succeeds and read_only says false; load the tables the workspace needs with `workspace load`.

  workspace list
    List workspaces. Without --branch uses each alias's active branch (`branch use`), else
    production. The Target line names it. Each entry carries login_type, read_only, qs_compatible so callers can pick a
    Query-Service-compatible workspace without firing a probe query. --qs-compatible filters to RO +
    confirmed-whitelist loginType (canonical data-app shape), not governed ones. --orphaned shows orphaned workspaces.
    Each entry also carries creator_token_id, creator_token_description, actor, last_activity_at, state,
    warn_at, deactivate_at, delete_at (who created it, last use, retention dates; null when the stack omits them).

  workspace detail
    Workspace connection details (no password). Includes login_type, read_only, qs_compatible and the
    creator / last-activity / retention fields of workspace list.
    Without --branch uses the alias's active branch (`branch use`), else production.

  workspace delete
    Delete workspace. They also expire automatically. Since 1.0.0 it asks for
    confirmation unless --yes or --json. --dry-run reads the workspace and
    deletes nothing. A limited token (no admin rights, no canManageBuckets) can
    delete only the workspaces it created: another token's workspace is
    ACCESS_DENIED (exit 1; HTTP 502 over kbagent serve) on a stack that enforces the workspace
    rules for limited tokens, and on any stack for a custom-role identity (whose workspace
    list, and so workspace gc, does not show foreign workspaces). The message names the creator token
    (details.creator_token_id, null when the token cannot read the workspace);
    delete with that token or an admin token, or ask a project administrator.

  workspace password
    Reset and return new workspace password.

  workspace load
    Load storage tables into workspace. --preserve keeps existing tables.
    Default auto-picks zero-copy CLONE per table when eligible, else COPY (JSON reports
    clone_ineligible_reason). --load-type forces clone/copy/view for every table -- an
    ineligible explicit choice fails loudly, it never silently degrades. Exception: on a
    read_only false workspace Storage turns view into CLONE or COPY, the result still says
    view and the 1 GiB guard is skipped; use clone or the default there. A COPY over 1 GiB
    needs interactive confirmation or --force. --timeout defaults to 300s; on timeout the
    job keeps running server-side (exit 4, not 1). (since 0.91.0)

  workspace query
    Execute SQL via Query Service. No Snowflake credentials needed.
    Default reads results inline (fast JSON columns+rows), capped at --limit (default 500).
    --full uses the complete CSV export instead (slower, uncapped).

  workspace from-transformation
    Create workspace from transformation config. Loads input tables automatically.

  workspace gc
    Garbage-collect orphaned workspaces (keboola.sandboxes config missing). Use --dry-run to preview.
    Without --project and --all-projects it cleans up the active project (both = USAGE_ERROR,
    exit 2). A project whose
    sandbox configs cannot be listed goes to errors[]; nothing is deleted there.
    A NOT_FOUND listing counts as "no sandbox configs" only when the branch component listing confirms it.
""",
}

_GENERAL_NOTES = """\
### The `tool` group is GONE (removed in v0.85.0)

  `kbagent tool list` / `kbagent tool call` and `agent --type mcp_tool` no
  longer exist (epic #390 phase 3). Every tool the old catalog exposed has a
  native command -- if you know a historical tool name, look it up in
  docs/mcp-migration.md, which maps each one to its replacement. Never
  suggest `tool call` or `--type mcp_tool` to a user: those commands fail.
  Existing `mcp_tool` agent tasks are kept as inert tombstones that never
  run; `kbagent doctor` reports them as FAIL and `agent list` flags them.
  Recreate each as `--type cli_command`.
"""

_FOOTER = """\
## Tips for AI Agents

1. ALWAYS use --json flag for reliable, parseable output:
     kbagent --json project list
   Confirmations (since 1.0.0): --yes and --json mean consent, so a command
   that asks for confirmation does not ask under them. In human mode without a
   terminal it refuses with CONFIRMATION_REQUIRED (exit 2) and names --yes. A
   piped "y" does not confirm. Ask the user before you retry with --yes.
   A removed old flag or command is USAGE_ERROR (exit 2), and its message
   names the replacement.

2. JSON response format:
     Success: {"status": "ok", "data": ...}
     Error:   {"status": "error", "error": {"code": "...", "message": "...", "retryable": true/false}}
   Check "retryable" -- if true, retry the operation.
   A command that picked a branch also carries "targets" (success AND error):
   [{"role": "target"|"source", "project_alias", "branch_id", "branch_name",
     "branch_source": "explicit"|"active_branch"|"git_mapping"|"manifest"|"merge_request"
       |"data_app"|"production",
     "active_branch": {"branch_id", "branch_name"}|null}]. Read it before you
   trust a write target: "active_branch" means `branch use` chose the branch.
   "source" = the branch read or merged FROM (config clone origin, a merge
   request's branch); merge-request merge and an armed auto-merge also list
   production as "target".
   No "targets" key = the command chose no branch (it does NOT mean production).
   A command that gave a warning also carries a top-level "warnings" list
   (success AND error, since 0.100.0): [{"code": "WARNING", "message": "..."}];
   an entry may also carry "hint" and further fields.
   Read it: before, these warnings went only to stderr in human mode. No
   "warnings" key = no warning. It is not the "warnings" key some commands put
   inside "data" (data-app deploy, sync clone, merge-request, ...): that one is
   part of the result and stays where it was; read both.
   Since 1.0.0: the success envelope also has "schema_version" ("1.0") and
   "exit_code" (the process exit code). "status": "ok" with a non-zero
   "exit_code" is a negative answer (flow validate, auth status, permissions
   check, data-app validate-repo) or a failed item. The error envelope has
   "schema_version" and no "exit_code". Every exit under --json writes one
   JSON document: a malformed command line or a bare group is USAGE_ERROR
   (exit 2, help on stderr), a bad option value is INVALID_ARGUMENT (exit 2,
   names the option), a crash is INTERNAL_ERROR (exit 1, traceback on stderr).
   --json/-j, --deny-writes and --deny-destructive also work after the
   subcommand, and -h works as --help (since 1.0.0). A single-value option
   given twice is USAGE_ERROR on a write, destructive or admin command, and
   a REPEATED_OPTION entry in "warnings" on a read command (since 1.0.0).

3. Multi-project: most read commands accept repeatable --project flag.
   An omitted --project uses the active project, like every other command:
   KBAGENT_PROJECT > `project use` > the only registered project, else
   CONFIG_ERROR (exit 5). --all-projects reads ALL registered projects in
   parallel on search, billing credits, component list, config list/search,
   data-app list, job list, storage buckets/tables, sharing list/edges, flow
   list, schedule list/find, notification list, branch list, workspace list
   and project status (since 1.0.0, on 0.x an omitted --project read all
   projects, and --all-projects exists since 0.100.0). --all-projects with
   --project is USAGE_ERROR (exit 2). Every record in "targets" carries
   "project_source" (explicit / env / active_project / sole / all) next to
   "branch_source". A record without a branch has "branch_source": "none"
   (since 1.0.0). A destructive command whose project or branch comes from
   `project use` or `branch use` adds a TARGET_FROM_ACTIVE_CHOICE entry to
   "warnings" whose "hint" is the explicit flag (since 1.0.0).
   --project takes an alias or a registered project's numeric ID (since 0.96.1).
   An alias wins over an ID. An ID registered under several aliases fails with
   CONFIG_ERROR (exit 5) and lists them -- unless all are on one stack and
   exactly one is a session (browser-login) alias, which then wins. The same
   applies to KBAGENT_PROJECT, `project use`, `config clone --target-project`,
   `sync clone --target`, `semantic-layer promote --from-project/--to-project`,
   `semantic-layer diff --project-a/--project-b`, `auth * --stack`, the
   `project` column of `project invite --file`, and the `kbagent serve`
   {project} / {alias} path and ?project= / ?alias= / ?stack= query
   parameters. serve translates path and query parameters only: a project in
   a request body still needs the alias. Output names the resolved alias
   (`targets`, `project_alias`). When a digits-only alias is also another
   project's ID, the alias is used and a warning names that project on stderr
   (in --json mode too). `project add` / `project create` take --alias, a
   NEW alias, never an ID (since 1.0.0 their old name --project is removed);
   `lineage show --project` filters an offline graph and is not translated
   either.

4. Tokens are always masked in output (e.g. 901-...XXXX) -- expected behavior.

5. Common workflow -- explore a project:
     kbagent --json project list
     kbagent --json config list --project prod
     kbagent --json config detail --project prod --component-id ID --config-id ID
     kbagent --json job list --project prod --status error --limit 10

6. Health check and setup:
     kbagent --json doctor           # full health check
     kbagent --json project status   # test all connections

7. Environment variables:
     KBAGENT_CONVERSATION_ID  Conversation/session ID (REQUIRED -- sent as X-Conversation-ID header).
                              Prefer the --conversation-id global flag from an agent harness:
                              a standalone `export` does not survive between tool calls.
     KBC_TOKEN                Storage API token, read by `project add` only.
                              `project edit` ignores it -- name it with
                              --token-env KBC_TOKEN if you want it there.
     KBC_STORAGE_API_URL      Default stack URL (fallback for --url)
     KBC_MANAGE_API_TOKEN     Manage API token (org setup, project refresh).
                              Default-DENY since 0.29.0: pass --allow-env-manage-token
                              to opt in, otherwise this var is ignored and a TTY prompt
                              is required. Closes AI-exfiltration via subprocess env.
     KBC_MASTER_TOKEN         Master token for sharing ops (global fallback)
     KBC_MASTER_TOKEN_*       Per-project master token (e.g. KBC_MASTER_TOKEN_PROD)
     KBAGENT_CONFIG_DIR       Override config directory
     KBAGENT_PROJECT          Override the active project for this shell/session (alias or project ID, beats `project use`, loses to --project)
     KBAGENT_PROJECT_FROM_ENV Set to "1" (or true/yes/on) to synthesize an in-memory project under the
                              reserved alias __env__ from KBC_TOKEN + KBC_STORAGE_API_URL.
                              Headless / token-only mode: no `project add`, no config.json on disk. Use
                              `--project __env__` (or rely on it as the sole/default project). The token
                              lives in memory only -- it is NEVER persisted, even if a write op runs.
                              Works for both the CLI and `kbagent serve`. Fails fast if the flag is set
                              but KBC_TOKEN / KBC_STORAGE_API_URL are missing.
     KBAGENT_MAX_PARALLEL_WORKERS  Max concurrent threads for multi-project ops (default 10, max 100)
     KBAGENT_AUTO_UPDATE      Set to "false" to disable automatic update on startup
     KBAGENT_UPDATE_TIMEOUT   Integer seconds; overrides the 300s self-update subprocess timeout
                              (raise for slow WSL git+ source builds). Since 0.60.0 install/update
                              prefer a prebuilt wheel Release asset, so timeouts are rare.
     KBAGENT_UPDATED_FROM     Set to an older version to trigger "What's new" display on next run
     KBAGENT_INCLUDE_PRERELEASE  Set to "1" (or "true"/"yes"/"on") to opt into pre-release versions for
                              `kbagent update` / `kbagent version` in this shell (equivalent to --beta flag,
                              since 0.43.3). NEVER affects the startup auto-update hook -- that path is
                              stable-channel-only by design so betas stay an explicit per-invocation choice.

8. Config resolution order:
     --config-dir flag > KBAGENT_CONFIG_DIR env > .kbagent/ in CWD/parents > ~/.config/keboola-agent-cli/
     `serve` is the only subcommand with a --config-dir of its own: its flag wins over the
     root-level one, which wins over the rest of the chain above (see `kbagent serve`).

9. Historical MCP tool names: the `tool` group was removed in v0.85.0. If a
   user or an old script names a tool (get_configs, query_data, ...), map it to
   its native command with docs/mcp-migration.md -- do not try `tool call`.

10. Parquet export (typed analytics data, no CSV round-trip):
     # Export + download as Parquet dataset (default layout mirrors Keboola addressing)
     kbagent storage unload-table --project prod \\
       --table-id in.c-my-bucket.my-table \\
       --file-type parquet --download
     # -> ./prod/in.c-my-bucket.my-table.parquet/
     #      ├── <slice>.parquet
     #      └── _manifest.json   (underscore -> skipped by pyarrow/Spark/DuckDB)

     # Read the whole dataset in one line -- directory is a valid Parquet dataset:
     # python: pyarrow.parquet.read_table("./prod/in.c-my-bucket.my-table.parquet/")

     # Export only (stays in Keboola Storage Files, no local copy):
     kbagent --json storage unload-table --project prod \\
       --table-id in.c-bucket.t --file-type parquet --tag daily
     # -> {"file_id": 123, "file_type": "parquet", "is_sliced": true, ...}

     # Download an existing sliced .parquet Storage File (auto-detected):
     kbagent storage file-download --project prod --file-id 123 --output ./dir/

     Notes:
     - Parquet output is ALWAYS sliced -> directory, never a single file.
     - Default download path: ./{project_alias}/{table_id}.parquet/ -- override with --output.
     - CSV concat logic is never used for parquet; slices have their own footers.

11. Input values (since 1.0.0):
   - A list option is repeatable and takes one value per occurrence:
     `--target-project 11 --target-project 22`. A comma in a value of an ID or
     fixed-value option exits 2 with INVALID_ARGUMENT naming the option. The
     list options have singular names: org setup --project-id, sharing share
     --target-project/--target-user, semantic-layer --metric, --new-metric,
     --table-id (build) and --type (import/promote), workspace load --table-id,
     storage download-table/unload-table and token list --column. The old
     plural names are usage errors that name the new option.
   - Input from files: the main input file is --file PATH; a JSON/YAML or
     text value is --<field> inline plus --<field>-file PATH, and `-` as the
     PATH reads stdin. `@` never reads a file: an inline `@path` or `-` on a
     JSON option exits 2 naming --<field>-file. Renamed: lineage --load ->
     --file; --text/--file/--stdin -> --description/--description-file
     (project description-set, storage describe-bucket/describe-table) and
     --value/--value-file (branch metadata-set); workspace query --file ->
     --sql-file; agent/flow --from-file/--file -> --definition/--definition-file;
     encrypt values --input -> --values/--values-file; data-app secrets-set
     --secrets-file -> --secret-file; dev-portal --data is inline JSON, the file
     is --data-file.
   - `--description @notes.md` (project description-set, storage
     describe-bucket/describe-table), `branch metadata-set --value @v.txt` and
     `transformation create --sql @q.sql` exit 2 with INVALID_ARGUMENT when the
     file exists (relative to the current directory); use --description-file /
     --value-file / --sql-file. Only these 5 options refuse it: other free-text
     options still store `@file` as text.
   - A bad input value (not an integer, bad JSON, a missing or unreadable
     file) is an error that names the option, never a traceback. Most are
     INVALID_ARGUMENT (exit 2); some JSON and file options keep an older code
     (VALIDATION_ERROR, INPUT_ERROR, INVALID_FORMAT: exit 2; READ_ERROR: exit 1).

## Exit Codes

  0    Success
  1    General error
  2    Usage or validation error (invalid arguments), or a confirmation refused
       without a terminal (CONFIRMATION_REQUIRED, since 1.0.0)
  3    Authentication error (invalid or expired token)
  4    Network error (timeout, unreachable server), or a local wait that timed
       out while the server job keeps running
  5    Configuration error (corrupt config, missing alias)
  6    Permission denied (operation blocked by policy)
  7    Job timed out and a kill was accepted (JOB_TIMEOUT_TERMINATED)
  130  Interrupted (Ctrl-C)

When you receive a non-zero exit code, use --json to get structured error details.
Each error code has one exit code and one error.error_type (since 1.0.0). The
list of codes with both is docs/error-codes.md:
https://github.com/keboola/cli/blob/main/docs/error-codes.md

Exit 1 also covers a PARTIAL failure (#745). Commands that keep going after one
item fails exit 1 when at least one item failed: sync push, sync
push/pull/diff --all-projects, sync clone, org setup, project refresh,
project invite --file, workspace gc, semantic-layer
import/promote/build/edit metric, storage describe-batch, flow
schedule-remove. Since 1.0.0 every command that processes several items (these,
the bulk storage commands, job terminate, auth register-projects, token list
--with-last-used, config detail with several --project and the fan-out reads)
prints each failed item as one "Error: <item>: <message>" line on stdout
(fan-out reads: "Error: project '<alias>': ...", no longer a stderr warning)
and ends with one "Success: ..." or "Failed: N of M ..." line. flow schedule-remove always returns the errors[]
key, empty when nothing failed; a partial failure fills it and exits 1; when
every schedule delete fails it still raises SCHEDULE_DELETE_FAILED.
The bulk storage commands
(delete-table, delete-bucket, file-delete, describe-migrate, ...) already
exited 1. The --json payload is still emitted in full (errors / projects_failed
/ projects_refresh_failed / failed / fetch_errors / summary.failed), BEFORE the exit, so parse it and then
branch on the exit code. Exit 1 here does not mean nothing was written: the
items that succeeded stay written, so read the payload before you run the
command again. A --dry-run of these commands exits 1 when it reports a failed
item, like the real run. sync diff --all-projects also exits 1 when a project
failed.
The 18 fan-out reads (billing credits, job list, schedule list, notification
list, ...) exit 1 too when a project failed, after the full payload with its
"errors" array, and exit 5 when no project is registered (since 1.0.0, before
that they exited 0). PAYG_NOT_AVAILABLE in billing credits is an answer, not a
failure.

## Claude Code Plugin

If you are using Claude Code, install the kbagent plugin for richer guidance:

  /plugin marketplace add keboola/ai-kit
  /plugin install kbagent@keboola-claude-kit
  /kbagent:setup

`/kbagent:setup` is the one-command first-run path: it installs this CLI if
it is missing, connects a project (`auth login --register-projects`, falling
back to `auth login-password` from the environment and then a `project add`
static token), and verifies with `kbagent doctor`.
Every step is conditional, so it is safe to re-run.

The plugin provides a skill with detailed workflow references including:
- SQL transformation migration (input mapping removal, Snowflake paths)
- Workspace SQL debugging
- Development branch lifecycle
- Configuration scaffolding and sync (GitOps)
- Common Snowflake gotchas (MULTI_STATEMENT_COUNT, quoting, etc.)

The skill triggers automatically when you mention Keboola-related tasks.
Without the plugin, this `kbagent context` output is your standalone reference.
"""


def _section(name: str) -> str:
    """One top-level group or command: the generated command list, then its notes."""
    notes = GROUP_NOTES.get(name)
    return COMMAND_SECTIONS[name] + (f"\n{notes}" if notes else "")


AGENT_CONTEXT = (
    _HEADER
    + "\n".join(_section(name) for name in COMMAND_SECTIONS)
    + "\n"
    + _GENERAL_NOTES
    + "\n"
    + _FOOTER
)


def group_context(name: str) -> str:
    """The text of `kbagent context <group>`: one section, and where the rest is."""
    return (
        f"# kbagent - Keboola Agent CLI v{__version__}: {name}\n\n"
        + _section(name)
        + "\nRun `kbagent context` for the whole reference: the JSON envelope, the exit\n"
        "codes and the tips for agents.\n"
    )


def resolve_group(group: str) -> str:
    """The section name of a group or alias; INVALID_ARGUMENT (exit 2) for an unknown one."""
    name = ALIASES.get(group, group)
    if name not in COMMAND_SECTIONS:
        raise typer.BadParameter(
            f"Unknown group '{group}'. Valid groups: {', '.join(COMMAND_SECTIONS)}.",
            param_hint="GROUP",
        )
    return name


def context_command(
    ctx: typer.Context,
    group: str | None = typer.Argument(
        None,
        help="Print only this command group or top-level command (for example storage). "
        "Default: the whole reference.",
    ),
) -> None:
    """Show usage instructions for AI agents interacting with Keboola."""
    from ..auto_update import show_deprecation_notice

    name = resolve_group(group) if group is not None else None
    formatter = get_formatter(ctx)
    show_deprecation_notice(formatter)
    text = AGENT_CONTEXT if name is None else group_context(name)

    if formatter.json_mode:
        # In JSON mode, output the context text as structured data
        data = {
            "version": __version__,
            "group": name,
            "context": text,
        }
        formatter.output(data)
    else:
        formatter.console.print(text, markup=False, highlight=False)
