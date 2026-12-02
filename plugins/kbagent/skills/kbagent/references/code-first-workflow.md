# Code-first mode (issue #1065)

A synced project (`sync` tree, `.keboola/manifest.json`) can be run code first:
changes go into the local files and reach Keboola only through a reviewed pull
request that CI applies with `sync push`. This file collects what an agent must
know about that mode. The sync basics are in `sync-workflow.md`.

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

*(since vNEXT)* To make the first three VISIBLE in git, turn on read-only state
snapshots for the tree (manifest key `syncState`):

```bash
kbagent sync init --project prod --with-state                    # new tree
kbagent sync init --project prod --adopt-existing --with-state   # existing tree
```

Every `sync pull` then writes `state/table-triggers.json`,
`state/notifications.json` and `state/tokens.json` at the tree root. Commit
them: a change made outside git (a trigger added in the UI, a webhook swapped,
a token minted with `canManageTokens`) shows up as a diff of these files in the
next drift pull request. Rules:

- **Read-only.** Editing a file changes nothing in Keboola; `sync push` never
  reads them. While the manifest sets `syncState`, `sync status` and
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
- **A source that fails is skipped, not fatal.** A token without
  `canManageTokens` gets 403 on the token listing: the pull continues, keeps
  the old `state/tokens.json` and adds a `STATE_SNAPSHOT_SKIPPED` warning
  (`file`, `reason`, `error_code`). The same holds for any other failure of
  one source (a missing notification service: `CONFIG_ERROR`; a connection
  error: `CONNECTION_ERROR`; a payload of an unexpected shape:
  `UNKNOWN_ERROR`). With `--all-projects` each entry also carries `project`.
  Use a token that can list tokens in the drift job, or accept that file
  staying stale.
- `sync pull --no-state` skips the snapshots for one run; `--dry-run` never
  writes them.
- **Never written through a link.** A `state/` directory or snapshot file that
  is a symbolic link is refused with a `STATE_SNAPSHOT_SKIPPED` warning
  (`CONFIG_ERROR`); replace it with a real directory or file. Files are
  written to a temp file and moved into place.
- **`sync clone` does not copy `state/`.** The snapshots describe the source
  project; the target's own pull writes its own.
