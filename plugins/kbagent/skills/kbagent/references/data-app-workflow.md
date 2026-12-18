# Data App Workflow -- Python/JS App Lifecycle

Data apps in Keboola are deployed from a git repo into a managed container
that auto-suspends after idle. **`python-js` is the default and recommended
runtime type** -- one contract for Python, Node, and mixed Python + Node apps
(<https://help.keboola.com/data-apps/python-js/>). Build new apps on it.
`streamlit`, `r`, and the other types still work, but only when you pass
`--type` explicitly.

**Never run `keboola.data-apps` as a job.** Start an app with `data-app start` / `data-app deploy`. To start or restart it on a schedule or after other jobs, add a `keboola.data-app-control` task (`configData.parameters.appId`, optional `forceRestart`) to a flow.

Two API surfaces own them:

| Layer | What it owns |
|---|---|
| **Storage API** (`keboola.data-apps` config) | git block, encrypted secrets, slug, runtime size, name, description |
| **Data Science API** (`/v2/apps`, since 1.0.0) | app record and its deployments: state, url, which deployment (and config version) serves production |

On 0.x the `data-app` commands use the older Data Science API. There `stop` sets the
app to stopped until `data-app start`, `deploy --wait` waits until `state` is
`running`, and the `--json` output has `desired_state` and `last_start_timestamp`
but no `deployment_id`. Check `kbagent --version` before you rely on the `/v2`
behavior on this page.

`kbagent data-app` orchestrates both, plus the project's Encryption API for
git PATs. The CLI encapsulates the documented footguns so callers cannot
hit them; see "Gotchas encoded" below.

## What goes IN the repo: the `dataapp-developer` skill (read before authoring)

This file covers the **lifecycle** -- create, deploy, secrets, credentials,
rollback -- i.e. what `kbagent data-app` does to an app. It does NOT specify
what the git repo must contain. That is the base image's contract, and it is
owned by Keboola's official skill:

    keboola/ai-kit -> plugins/dataapp-developer/skills/dataapp-development/
      SKILL.md
      references/python-js-apps.md     <- the /app contract, nginx, supervisord
      references/storage-access.md
      references/troubleshooting.md
      templates/{python-app,nodejs-app,python-node-app}/

Read `references/python-js-apps.md` before authoring or reviewing a repo. The
rules that bite hardest are not discoverable from a failed deploy, because a
container that never becomes ready produces **no logs at all** -- the deploy
just dies as `StartupDeadlineExceeded` after ten minutes:

- **nginx must `listen 8888`.** Hardcoded by the platform; the proxy routes
  external traffic there and nowhere else. Only ports >= 1024 work at all
  (the container does not run as root).
- **Never declare `[program:nginx]`** in `keboola-config/supervisord/`. The
  base image manages nginx; declaring it too makes one of the two fail to
  start.
- **The health check polls `GET /`**, not `/health`. Blocking work on that
  path stalls it and the container never reports ready.
- Required paths are fixed: `keboola-config/nginx/sites/*.conf` and
  `keboola-config/supervisord/services/*.conf`. The repo is cloned to `/app`.

`kbagent data-app validate-repo` checks a SUBSET of that contract (see
"Pre-flight repo validation" below) -- notably it does not inspect the nginx
`listen` port, so **0 BLOCKING is not a promise that the app will start**.
Treat the skill as the specification and validate-repo as a cheap first pass.

The templates under `templates/` are the fastest correct starting point: copy
one rather than assembling `keboola-config/` by hand.

## Storage access: `runtime.workspace.enabled` (read this first)

Any data app that reads Storage needs `runtime.workspace.enabled: true` in
its `keboola.data-apps` configuration. That flag -- and nothing else -- is
what makes the platform provision the app's ephemeral workspace and inject:

| Env var | Purpose |
|---|---|
| `WORKSPACE_ID` | the provisioned workspace the app queries through |
| `QUERY_SERVICE_URL` | Query Service endpoint for reads/writes |
| `KBC_WORKSPACE_MANIFEST_PATH` | path to the workspace manifest in the container |

**Since 0.87.0 `data-app create` sets it by default.** Pass
`--no-workspace` only for an app that never touches Storage.

```jsonc
// what --workspace (default) writes -- a SIBLING of backend
"runtime": {
  "backend":   { "size": "small" },
  "workspace": { "enabled": true }
}
```

**Why this has its own section:** before 0.87.0 kbagent never wrote the flag
and offered no option to. An app missing it **deploys successfully** --
`state=running`, health probe green, `setup_sh`
completed -- and cannot read a row. **The platform emits no diagnostic**, so
the only reliable check is the config itself:

```bash
kbagent --json config detail --project P --component-id keboola.data-apps \
  --config-id <cfg> | jq '.data.configuration.runtime'
```

An app that checks its own env may log something like `Missing env vars:
WORKSPACE_ID (or KBC_WORKSPACE_MANIFEST_PATH)` -- that phrasing is the ai-kit
DuckDB-cache template's, and an app built from anything else may log something
different or nothing at all. An empty `data-app logs` grep therefore does not
rule this out.

An app that does *not* catch the failure crash-loops behind the health probe
instead, which is at least visible. Silently serving zeros is the dangerous
outcome, and it is the one you get from the DuckDB-cached read-only dashboard
pattern -- the `dataapp-developer` skill's default.

**Retrofitting an app created before 0.87.0** (or by any other path):

```bash
kbagent config update --project P --component-id keboola.data-apps \
  --config-id <cfg> --merge --set 'runtime.workspace.enabled=true'
kbagent data-app deploy --project P --app-id <ID> --wait   # pins the LATEST version
```

The redeploy is required -- a config change alone does not reach the running
container.

> Not gated on any project feature: the config option is the sole control.
> kbagent deliberately does **not** implement MCP's legacy
> `parameters.dataApp.secrets.WORKSPACE_ID` fallback.

## Write back to Storage: Writable Tables

*(since vNEXT)*

An app that writes results to Storage gets **Writable Tables**: entries of
`storage.output.tables` in its `keboola.data-apps` config, each exactly
`{"destination": "<table id>", "unload_strategy": "direct-grant"}` (the shape
the Keboola UI writes). At **deploy** time the platform grants the app's
workspace direct write access to those tables. Never put a Storage API token
into the app secrets to write to Storage.

```bash
# The table must exist first: the platform never creates it.
kbagent storage create-table --project P --bucket-id out.c-app --name results --column id:INTEGER
kbagent data-app writable-tables-add --project P --app-id <ID> --table out.c-app.results
kbagent data-app deploy --project P --app-id <ID> --wait     # the grant takes effect here
# An app in a dev branch: deploy --branch <app branch>, as `next_step` prints; without
# --branch, deploy reads the latest config version from production.
kbagent data-app writable-tables-list --project P --app-id <ID>   # exists / grantable per table
kbagent data-app writable-tables-remove --project P --app-id <ID> --table out.c-app.results --yes
# At create time: data-app create ... --writable-table out.c-app.results
```

- **Needs Storage access** (`runtime.workspace.enabled: true`, see above) and an
  app that is **not governed** (`runtime.workspace.rlsPolicies` /
  `clsPolicies`): a governed workspace refuses writes. Both come back as
  `warnings[]` (`WORKSPACE_NOT_ENABLED` with the fix command,
  `GOVERNED_APP_REFUSES_WRITES`), exit 0. `create --writable-table` with
  `--no-workspace` is refused.
- `add` and `create --writable-table` refuse (`VALIDATION_ERROR`, exit 2,
  nothing written; create checks before the app exists) a bad ID, a missing
  table or bucket, an alias table, and a read-only, linked or external-schema
  bucket. The platform silently skips a missing table and fails the WHOLE
  deploy on an alias table or such a bucket.
- `remove` checks only the ID format: it is how you drop a table that is gone
  or whose bucket became read-only or linked.
- Every other key of the config stays bit-identical (input mapping,
  `default_bucket`, output entries with another strategy). No auto-deploy:
  results carry `deploy_required` and `next_step`.
- `add` / `remove` write only while the configuration is at the version they
  read. A change in between (UI, `secrets-set`, a parallel add) fails with
  `CONFIG_CHANGED` (exit 1, `retryable: true`, nothing written): run the
  command again.

## Quick recipes

### Public-repo Python/JS app from scratch (no auth gate)

```bash
# Keboola's public Python + JS example app.
# --type defaults to python-js, so it is omitted here.
kbagent --json data-app create \
  --project prod \
  --name "Hello World" \
  --slug hello-world \
  --git-repo https://github.com/keboola/data-app-python-js-hello-world \
  --git-public \
  --auth public \
  --wait
```

An existing Streamlit repo still deploys, but you must pass `--type streamlit`.
Without it the app is created as `python-js` and the Streamlit repo fails that
contract.

Three calls under the hood: `POST /v2/apps` (mint id + configId) → `PUT
Storage config` (full body with git block + parameters.id back-pointer) →
`POST /v2/apps/{id}/deployments {configVersion}` (deploy and promote to
production). The `--wait` flag polls until that deployment serves production
(`production.actualDeploymentId` names it and `state == running`), or fails.

### Private-repo simpleAuth app

```bash
export GITHUB_PAT_DATAAPP=ghp_xxxxxxxxxxxxxxxxxxxx

kbagent --json data-app create \
  --project prod \
  --name "Internal Dashboard" \
  --slug internal-dashboard \
  --git-repo https://github.com/myorg/dashboard \
  --git-username myuser \
  --git-pat-env GITHUB_PAT_DATAAPP \
  --auth password \
  --wait
```

`--git-pat-env` is the recommended PAT input mode -- the plaintext token
never appears in argv. The service encrypts it under THIS project's KMS via
the Encryption API before writing it to Storage. `--auth password` (the
default) makes the platform generate a 20-character hex simpleAuth password
during the deploy, so the password exists only after a deploy. The user copies
it to the clipboard with (since 0.96.1; project token only, no Manage token):

```bash
kbagent data-app password --project prod --app-id <ID>
# In a terminal: press c to copy, Enter to finish. The password is never printed.
kbagent --json data-app password --project prod --app-id <ID> --copy
# No terminal (agent, CI): --copy copies it; password_delivered_to says where it went.
```

`create --wait` and `deploy --wait` deliver it the same way once the app
runs: the `c` prompt in a terminal (the command then ends after Enter or
120 s), `--copy`, or `--reveal`. Without `--wait` (or with `--no-deploy`)
`--copy` / `--reveal` are refused with exit 2, because no password exists
yet; `create --dry-run` refuses the same flags and otherwise reports the
planned delivery as `password_delivery`. With no flag and no prompt (no
terminal, `--json`) the password is not read and the output is as before.
With a flag, the `--json` result gains only `ui_url`,
`password_delivered_to` and, with `--reveal`, `password`. If the password
cannot be read after a successful deploy, the result carries a
`warnings[]` entry and the command still exits 0. The `kbagent serve`
create / deploy routes do not deliver the password.

The password must not go into an AI agent's chat. An agent recommends that
the user runs the first command in their own terminal window, or offers the
`--copy` form (the password then replaces the clipboard content). Only when
a deploy is needed anyway does the agent recommend `kbagent data-app deploy
--project prod --app-id <ID> --wait` there instead: a deploy restarts the
app, so it is never a way to get the password. When `password_delivered_to`
is `null`, `ui_url` is the Keboola UI page that shows the password under
Open App. `--reveal` prints it, for scripts and CI only (a script that read
`.data.password` must add `--reveal` since 0.96.1). The Keboola UI can reset
the password.

### Roll out a new code version (no Storage edit)

```bash
git push origin main             # the app's configured branch
kbagent data-app deploy --project prod --app-id 12345678 --wait
```

`deploy` reads the latest Storage config version and creates a deployment pinned to it.
The runner clones the configured git ref at container start, so a fresh
`git push` is picked up by the next deploy without any Storage edit.

### Roll out a new config (e.g. change size or auto-suspend)

```bash
kbagent --json config update \
  --project prod \
  --component-id keboola.data-apps \
  --config-id 01abcdefghijklmnopqrstuvwxyz \
  --set 'runtime.backend.size="medium"' --merge

kbagent data-app deploy --project prod --app-id 12345678 --wait
```

`config update` bumps the Storage version; `data-app deploy` reads the
latest and pins the deployment to it. Without the deploy step, the running
container keeps the OLD config (a deployment pins its `configVersion` and
never follows Storage).

### Wake an auto-suspended app

```bash
kbagent data-app start --project prod --app-id 12345678 --wait
```

Distinct from `deploy`: `start` (`POST /v2/apps/{id}/resume`) does NOT bump
the deployed configVersion. It wakes an app the platform parked after
`autoSuspendAfterSeconds` of inactivity, and it is the only way to clear
`state=disabled` (stopped by a failure). Hitting the URL of a `suspended` app
also wakes it (cold-boot ~30-60s). `stop` (`POST /v2/apps/{id}/suspend`, since 1.0.0) parks
the app the same way: the next request to its URL wakes it again.

### Rollback to an older config version

```bash
kbagent data-app deploy --project prod --app-id 12345678 \
  --config-version 5 --wait
```

`--config-version` pins the deployment to a specific Storage version
(rollback). Subsequent deploys without the flag will jump back to the
latest.

### Private GitHub repo through the organization connection (no PAT)

*(since 1.1.0)* When the Keboola organization has a GitHub App connection,
a private GitHub repo needs no PAT at all:

```bash
kbagent --json data-app create \
  --project prod \
  --name "Internal Dashboard" \
  --slug internal-dashboard \
  --git-repo https://github.com/myorg/dashboard \
  --git-auth organization \
  --wait
```

The git block written is `{repository, branch, authType: "organization",
private: true}` -- no `username`, `#password` or `#sshKey`. At deploy the
platform mints a short-lived, single-repository, read-only token from the
organization's GitHub App installation. Rules:

- The URL must be `https://HOST/OWNER/REPO` (no port, query, fragment or
  embedded credentials). `HOST` is `github.com` or a GitHub Enterprise host
  the stack is configured for. kbagent checks the URL shape; the stack
  checks the host and whether the GitHub App covers the repo, so those
  errors appear at DEPLOY time (`data-app runs` shows them), not at create.
- `--git-auth organization` cannot be combined with `--git-public`,
  `--git-username`, the `--git-pat-*` flags or `--use-managed-git-repo`.
- Not supported for dev-mode apps: the backend refuses them, and
  `git-auth-set` refuses a dev-mode app before it writes anything.

Switch an existing PAT or SSH-key app over. The command needs an admin Storage
token, and the organization connection must already be able to read the
repository. The service also removes the stored credentials (a `config update --merge` cannot remove keys, and
the backend rejects a git block with both `authType` and a credential):

```bash
kbagent --json data-app git-auth-set --project prod --app-id <ID> \
  --git-auth organization --dry-run          # inspect the change request
kbagent --json data-app git-auth-set --project prod --app-id <ID> \
  --git-auth organization                    # status: switched
kbagent --json data-app deploy --project prod --app-id <ID> --wait
```

An app with an `ssh://` URL needs `--git-repo https://github.com/OWNER/REPO`
too. Running it again on a switched app reports `status: unchanged` and
writes nothing.

### Pre-flight repo validation

```bash
kbagent data-app validate-repo \
  --git-repo https://github.com/myorg/dashboard \
  --git-branch main \
  --git-pat-env GITHUB_PAT_DATAAPP \
  --type python-js
```

Walks the repo via the GitHub Contents + Trees API and emits
BLOCKING / WARN / OK per check (Golden-Rule structure, no `pip install`
in `setup.sh`, `requires-python` consistency, nginx/app port match,
etc.). The two `setup.sh` rules match **comment-stripped code** *(since
v0.88.0)*, so documenting the rule in a comment (`# never pip install`)
no longer trips it -- and, in the other direction, a commented-out
`uv sync` no longer satisfies the dependency-install rule. Each check carries a citation back to the help-doc anchor
(<https://help.keboola.com/data-apps/python-js/>). Run before
`data-app create` so you don't burn a deploy cycle on a misconfigured
repo. Public repos: drop `--git-pat-env` and use `--git-public`. Total
GitHub call budget per run is ≤5 (1 tree + ≤4 contents) regardless of repo size, so the
60/hour unauth limit rarely fires; pass a PAT for CI loops. `validate-repo`
never uses organization GitHub auth: validate a repo that an app clones via
`--git-auth organization` with a PAT that can read it.

### Inspect the deployed-from git repo

```bash
# Clone URLs + whether the repo is managed by Keboola:
kbagent data-app git-repo --project prod --app-id 12345678
#   ssh_url / https_url / is_managed_git_repo
```

This reads the repo *the app is actually deployed from*, via the
sandboxes-service (`GET /apps/{id}/git-repo`). It complements `validate-repo`,
which inspects an arbitrary repo URL via the GitHub API *before* you create an
app; `git-repo` inspects the repo of an *existing* app server-side.

**Precondition:** the app must have been **deployed at least once**. The git
block is synced from the Storage config into the Data Science app record at
deploy time, so a fresh `--no-deploy` app returns 409 "no Git repository
configured". Run `data-app deploy` first.

### Manage git credentials for a managed repo

```bash
# List credentials of a MANAGED git repo (the secret is never returned):
kbagent data-app git-credentials --project prod --app-id 12345678

# Mint an HTTP token (the one-time secret is printed once, never again):
kbagent data-app git-credentials-create \
  --project prod --app-id 12345678 \
  --type http_token --permissions readOnly --name ci-readonly --yes

# Register an SSH public key instead:
kbagent data-app git-credentials-create \
  --project prod --app-id 12345678 \
  --type ssh_key --permissions readWrite --public-key-file ./deploy_key.pub
```

Credential management applies **only to managed git repos**
(`app.managedGitRepoId` set, provisioned in the UI or via
`data-app create --use-managed-git-repo`). Apps created via
`data-app create --git-repo <url>` are **external**, so `git-credentials-create`
returns 409 "no managed Git repository" for them. Both credential commands also
need an **admin** storage token (`CanManageAppRepoCredentials`), unlike `git-repo`
above which needs only the ordinary project storage token.

### Create an app on a Keboola-MANAGED git repo

```bash
# 1. Provision the app + an EMPTY Keboola-hosted repo (no external URL).
#    Writes no git block; forces --no-deploy (nothing to run yet).
kbagent --json data-app create \
  --project prod --name "My App" --slug my-app \
  --use-managed-git-repo --type python-js --auth public

# 2. Mint a readWrite HTTP token (one-time secret, admin storage token needed).
#    this token authenticates your push in step 3 -- nothing else; the deploy
#    uses the platform's injected credentials.
kbagent --json data-app git-credentials-create \
  --project prod --app-id 12345678 \
  --type http_token --permissions readWrite --name deploy --yes

# 3. Read the managed repo URL and push your code to its default branch (main).
kbagent --json data-app git-repo --project prod --app-id 12345678   # -> https_url
#    The username is the managed repository name (the last part of the URL, here
#    app-7329024-6b16995fe2bb2). The token from step 2 is the password; Git asks for it.
#    Never put the token in the URL: it lands in .git/config and shell history.
#    If Git does not ask for the password, it uses an old saved one. Run the push again and type the new password.
#    (Git saves credentials per host and username, so a shared username brings back
#    old tokens of other managed repositories.)
git push "https://app-7329024-6b16995fe2bb2@<managed-host>/keboola/app-7329024-6b16995fe2bb2.git" HEAD:main

# 4. Deploy. The platform injects the clone credentials at deploy time, so no
#    credential is wired into the config. Since 0.99.0 (CLI-15), this step also
#    backfills parameters.dataApp.git from the managed repo's URL before
#    pinning a version -- required for the app to get a workspace at all.
kbagent data-app deploy --project prod --app-id 12345678 --wait
```

`--use-managed-git-repo` is mutually exclusive with `--git-repo` and every
`--git-*`/PAT flag (managed repos carry no credentials in the config). This flow
is **verified working** -- a tic-tac-toe app deployed and serves from a
Keboola-managed repo with no credential wiring.

**No credential wiring is needed.** The platform injects the `git clone`
credentials at deploy time (the sandboxes-service `testManagedGitRepo.sh`
contract), so `data-app deploy` on a pure managed repo deploys straight from
`app.managedGitRepoId`. If a deploy ever fails, diagnose it with
`data-app runs` (`failure_reason` + `startup_logs`).

**Workspace access is a separate concern from cloning (since 0.99.0; CLI-15).**
Cloning needs no credential wiring, as above -- but an app that also reads
Storage (`runtime.workspace.enabled: true`, the `--workspace` default) needs a
workspace grant, and that grant is gated on `parameters.dataApp.git` being
present in Storage config, independent of `managedGitRepoId`. Step 4 above now
backfills that block automatically before the first deploy, so this flow needs
no extra manual step. **Push to the backfilled branch:** the block sets
`branch` from `data-app deploy --git-branch` (since 0.99.0), because the
managed repo's `git-repo` lookup returns no branch to read. Without the flag,
deploy writes `main` for an app with no runs. An app that has runs deployed
before from the repo's own default branch, so deploy fails with
`VALIDATION_ERROR` before any write; pass `--git-branch` with the branch the
code is on. The deploy result reports the branch it wrote (`git_branch`). `--git-branch` has
no effect on a deploy that does not backfill. Code pushed only to another
branch is never deployed. On an older kbagent version, the tell for the
unpatched gap is `data-app detail` showing `Git: {}` (empty) on a `running`
app with no `WORKSPACE_ID` -- see the gotchas reference for the manual
workaround.

### Move an app between Keboola-managed and external Git (`git-change`)

**Make any Git-related change of an existing app (repository, branch, entrypoint, Git auth) with `git-change`, never by editing the Git section of its configuration** (`config update`, `sync push`; `git-auth-set` calls the same endpoint): the service checks the target and branch, refuses while drafts are open and revokes credentials of a managed repository the app left. `git-change` switches the repository the app's configuration names. It does
**not** copy code and does **not** deploy. A managed app can move to your own
repository, and an external app can move to a new managed one.

```bash
# 1. Managed -> external: read-only credential for the managed repo, then copy EVERYTHING.
kbagent --json data-app git-credentials-create \
  --project prod --app-id 12345678 --type http_token --permissions readOnly --yes
kbagent --json data-app git-repo --project prod --app-id 12345678      # -> https_url
#    The username is the managed repository name (the last part of the URL, here
#    app-7329024-6b16995fe2bb2). Git asks for the password: paste the HTTP token.
#    Never put the token in the URL: it lands in .git/config and in shell history.
#    If Git does not ask for the password, it uses an old saved one. Run the push again and type the new password.
git clone --mirror "https://app-7329024-6b16995fe2bb2@<managed-host>/keboola/app-7329024-6b16995fe2bb2.git" old.git && \
cd old.git && \
git push https://github.com/acme/dashboard.git --all && \
git push https://github.com/acme/dashboard.git --tags
#    Do not use `git push --mirror`: it deletes branches in the target and pushes
#    hidden refs that GitHub refuses.

# 2. Switch the configuration (the branch must exist in the target; --dry-run shows the request).
#    After the switch the Keboola-managed repository will be deleted. Update every
#    reference to it (local clones, remotes, CI, scripts) to the new repository.
printf '%s' "$GH_TOKEN" | kbagent data-app git-change --project prod --app-id 12345678 \
  --git-repo https://github.com/acme/dashboard --git-branch main \
  --git-username bot --git-pat-stdin --yes
#   or: --git-auth organization (Keboola GitHub connection), --git-auth none (public repo),
#       --git-ssh-key-file ./key with an SSH URL.  Never put a secret in argv.

# 3. Deploy (or pass --deploy to git-change to deploy the returned config_version).
kbagent data-app deploy --project prod --app-id 12345678 --wait

# External -> managed (a new EMPTY managed repository; the first push creates its branch):
kbagent data-app git-change --project prod --app-id 12345678 --managed --yes
```

After the switch the Keboola-managed repository will be deleted and its credentials stop working at once, so copy the code before the switch. Update every reference to it (local clones, remotes, CI, scripts) to the new repository.

`status: unchanged` (HTTP 204) means there was nothing to change. A 409 carries
`details.reason`: `openDrafts` (publish or delete the drafts first),
`targetUnreachable`, `branchNotFound`, `appBusy` / `configurationChanged` (kbagent
repeats these 3 times; run again), `configurationNotFound`,
`managedRepositoryNotFound` (switch to an external repository). It needs an
admin Storage token. The service revokes credentials still open on a managed
repository the app left. `git-auth-set` refuses a managed app and points here.

### Manage app-runtime secrets

```bash
# Set two secrets at once. Plaintext values; the CLI encrypts under
# THIS project's KMS via the Encryption API before writing to Storage.
kbagent --json data-app secrets-set \
  --project prod --app-id 12345678 \
  --secret '#ANTHROPIC_API_KEY=sk-ant-...' \
  --secret '#my-database-url=postgres://...'

# Then redeploy so the running container picks up the new env. The
# JSON envelope from secrets-set carries a `next_step` field with the
# exact command; suppress it with --no-hint-next for scripted callers.
kbagent data-app deploy --project prod --app-id 12345678 --wait

# Inspect what's set -- lists BOTH encrypted (#) secrets and plain env-var
# values; never echoes the encrypted ciphertext in full:
kbagent data-app secrets-list --project prod --app-id 12345678
# -> #ANTHROPIC_API_KEY -> env ANTHROPIC_API_KEY
# -> #my-database-url   -> env MY_DATABASE_URL
# -> ADMIN_EMAILS       -> env ADMIN_EMAILS   (plain, unencrypted)

# Read one key. Leading '#' is OPTIONAL. Encrypted secret
# -> metadata only (NEVER decrypts). Plain value -> the literal value:
kbagent data-app secrets-get --project prod --app-id 12345678 --key '#ANTHROPIC_API_KEY'  # metadata only
kbagent data-app secrets-get --project prod --app-id 12345678 --key ADMIN_EMAILS          # shows value

# Remove (idempotent -- absent keys exit 0 with removed=0). '#' optional:
kbagent data-app secrets-remove --project prod --app-id 12345678 \
  --key '#my-database-url' --key ADMIN_EMAILS --yes
```

The runtime exposes each secret as an env var with `#` stripped, `-`
replaced with `_`, and uppercased
(<https://help.keboola.com/data-apps/python-js/>). `secrets-set` does
read-modify-write at the service layer (Storage `merge=True` is
shallow at the top level only and would clobber siblings nested under
`parameters.dataApp.secrets`); every untouched key in the config body
is preserved bit-identical. Encryption is per-project KMS, fail-closed:
if the Encryption API does not return a `KBC::Project*` ciphertext,
the command aborts with `ENCRYPTION_FAILED` and Storage is never
written. Setting a key whose derived env-var name collides with the
runtime-injected set (`KBC_TOKEN`, `KBC_URL` for sure; more TODO
follow-up) emits a stderr WARN -- the platform value silently shadows
yours at runtime.

## Gotchas encoded in the CLI (so you don't have to think about them)

1. **Redeploy contract** — `data-app deploy` always pins the deployment to
   an explicit Storage `configVersion` (the latest, or `--config-version`).
   The version from `POST /v2/apps` is the empty initial config; a deploy of
   it errors `dataApp.git.repository is required in /data/config.json`.

2. **Per-project KMS encryption** — `data-app create` re-encrypts the PAT
   under the target project's KMS via the Encryption API. Pre-encrypted
   PATs (`--git-pat-encrypted KBC::Project...`) MUST already be encrypted
   under the same project; ciphertext does not cross projects (writeup §8
   row 1). The service refuses to write plaintext if the encryption step
   does not return a project-scoped ciphertext.

3. **Cleanup-in-finally** — if the Storage PUT or initial deploy fails
   after the `POST /v2/apps` app was created, the orphan app is deleted
   automatically. Pass `--keep-on-failure` to preserve it for forensics.

4. **`running` is not "the deploy is live"** — while a new deployment rolls
   out, the app keeps `state=running` on the deployment it replaces. The
   CLI's `--wait` ends only when `production.actualDeploymentId` names the
   new deployment; it fails as soon as that deployment's `buildState` or
   `runState` is `failed`.

5. **Auto-injected `parameters.id`** — after `POST /v2/apps`, the platform
   writes the numeric app id into the Storage config's `parameters.id`. The
   service preserves it on every subsequent update. Stripping it breaks
   the URL minting and produces inconsistent state.

6. **Storage access on by default** (since 0.87.0) — `data-app create`
   writes `runtime.workspace.enabled: true` unless you pass
   `--no-workspace`. Omitting it produces an app that deploys, reports
   `running`, passes its health probe and reads nothing. See "Storage
   access" at the top of this file.

## When to use what

| Goal | Command |
|---|---|
| Inventory: "what data apps does this project have?" | `data-app list` |
| Inspect one: "is this app running? what's its URL?" | `data-app detail --app-id N` |
| Bring a new app online from a git repo | `data-app create` (encrypts + PUTs + deploys; Storage access ON by default since 0.87.0) |
| Grant Storage access to an app that lacks it | `config update --merge --set 'runtime.workspace.enabled=true'` → `data-app deploy` |
| Roll out new code already pushed to git | `data-app deploy --app-id N` |
| Roll out a new Storage config | `config update` (any field) → `data-app deploy` |
| Wake an auto-suspended app | `data-app start --app-id N` |
| Pause a running app (wakes on the next request; since 1.0.0) | `data-app stop --app-id N` |
| Give the user the simpleAuth password | `data-app password --app-id N` in the user's terminal (press `c`; `deploy --wait` does the same when a deploy is needed anyway), or `--copy` (since 0.96.1; never printed without `--reveal`) |
| Set or rotate app-runtime secrets | `data-app secrets-set --app-id N --secret '#KEY=VAL'` then `data-app deploy --wait` |
| Inspect what's set (secrets + plain env vars) | `data-app secrets-list --app-id N` (metadata only, never decrypts) |
| Read one key | `data-app secrets-get --app-id N --key KEY` (`#` optional; encrypted → metadata only, plain → value) |
| Remove a key | `data-app secrets-remove --app-id N --key KEY --yes` (`#` optional; idempotent) |
| Let the app write to Storage tables | `data-app writable-tables-add --app-id N --table TABLE_ID` (table must exist) then `data-app deploy --wait` (since vNEXT; `create --writable-table` at create time) |
| Pre-flight a repo before create | `data-app validate-repo --git-repo URL` (GitHub-only, python-js for now) |
| Triage a stuck deploy or runtime crash | `data-app logs --app-id N [--lines N \| --since ISO8601]` (since 0.43.8; plain-text container log tail, default `--lines 500`, `--lines 0` for full buffer) |
| Tear it all down | `data-app delete --app-id N` (Storage config goes to the trash) |

## What this command group deliberately does NOT cover

- **Auto-log-dump on deploy failure** — `data-app deploy --wait` does
  not yet auto-call `data-app logs` when the job ends in
  `DATA_APP_BUILD_FAILED` / `DATA_APP_DEPLOY_TIMEOUT`. After such a
  failure, run `kbagent data-app logs --project P --app-id N` manually
  to fetch the container log tail (since 0.43.8; before that the only
  path was opening the Keboola UI's "Terminal Log" tab at
  https://help.keboola.com/data-apps/terminal-log-tab/). Tracked as a
  follow-up.
- **Updating size / auto-suspend / git settings** — those live on the
  Storage config body, not the deployment record. Use
  `kbagent config update --component-id keboola.data-apps --config-id ID
  --set 'runtime.backend.size="medium"' --merge` then `data-app deploy`.
  The `/v2` API has no endpoint that edits an app's config.
- **Resetting the simpleAuth password** — done in the Keboola UI; kbagent
  has no command for it.

## Endpoints used

| HTTP | Path | When |
|---|---|---|
| `POST` | `data-science.<stack>/v2/apps` | `data-app create` step 1 |
| `GET` | `data-science.<stack>/v2/apps` | `data-app list` (no filters; paged, branch picked client-side) |
| `GET` | `data-science.<stack>/v2/apps/{id}` | `data-app detail`, poll loop, `data-app password` |
| `POST` | `data-science.<stack>/v2/apps/{id}/deployments` | `data-app deploy`, `data-app create` (pinned `configVersion`, promoted to production) |
| `GET` | `data-science.<stack>/v2/apps/{id}/deployments/{deploymentId}` | `--wait` poll loop of a deploy |
| `POST` | `data-science.<stack>/v2/apps/{id}/resume` | `data-app start` |
| `POST` | `data-science.<stack>/v2/apps/{id}/suspend` | `data-app stop` |
| `DELETE` | `data-science.<stack>/v2/apps/{id}` | `data-app delete` (Storage config to the trash) |
| `GET` | `data-science.<stack>/v2/apps/{id}/password` | `data-app password` (project token only, since 0.96.1) |
| `GET` | `data-science.<stack>/v2/apps/{id}/logs/tail` | `data-app logs` (since 0.43.8; `lines` / `since` mutex) |
| `GET` | `data-science.<stack>/v2/apps/{id}/runs` | `data-app runs` (since 0.65.0; deployment attempts + failure_reason / startup_logs) |
| `GET` / `POST` | `data-science.<stack>/v2/apps/{id}/git-repo[/credentials]` | `data-app git-repo`, `git-credentials-list`, `git-credentials-create` |
| `POST` | `encryption.<stack>/encrypt` | `data-app create` step 2 (private repo) |
| `PUT` | `connection.<stack>/v2/storage/.../keboola.data-apps/configs/{id}` | `data-app create` step 3, also `config update` |
| `GET` | `connection.<stack>/v2/storage/.../keboola.data-apps/configs/{id}` | `data-app detail` (latest version), `data-app deploy` (read latest), `data-app password` (auth check) |

## Data apps in a sync / CI deploy pipeline

`sync push` creates a new data app but never deploys it, and does not redeploy a
changed one. `sync push --force` and `config delete` remove only the Storage
configuration; kbagent does not stop or delete the app there.
Up to 1.0.0rc4, `data-app create --branch <dev>` -- and a `sync push` / `sync clone`
that creates a data app in a dev branch -- fails with HTTP 422: create the app in
the default branch (fixed *(since 1.0.0)* by #943). Manage the app with
`data-app create` / `deploy` / `delete`. See
[gitops-cicd-workflow.md](gitops-cicd-workflow.md) pitfalls 4.1 and 4.3.
