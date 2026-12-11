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
