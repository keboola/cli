# Code-first workflow

In code-first mode (#1065) a synced project (`sync` tree, `.keboola/manifest.json`) changes
through reviewed GitHub pull requests: kbagent writes the local files, CI plans and, after the
merge, applies with `sync push`. Changes made outside git (Keboola UI, API) come back as Drift PRs
(branches `kbagent-drift/...`, commits starting `drift:`, label `kbagent-drift`).

## Drift

*(since vNEXT)*

Drift is a configuration changed in Keboola that the base branch tree (`gitBranching.defaultBranch`,
default `main`) does not hold. Three commands handle it:

```bash
# What changed in Keboola outside git, grouped into cascades (read-only)
kbagent sync drift --project prod --directory ./kbc

# Open or update the Drift PRs (CI: hourly, on a clean checkout of main)
kbagent sync drift --project prod --directory ./kbc --open-pr --dry-run
kbagent sync drift --project prod --directory ./kbc --open-pr

# A reviewer rejects Drift PR #42: write main's version back over production
kbagent sync reconcile --project prod --directory ./kbc --from-pr 42 --dry-run
kbagent sync reconcile --project prod --directory ./kbc --from-pr 42 --yes

# Two Drift PRs about one incident: fold #43 into #42
kbagent sync drift-merge --directory ./kbc --pr 42 --pr 43
```

How changes become PRs:

- `sync drift` diffs production against the tree. A config whose remote changed
  (`remote_modified`, rows count on their config), a config deleted in Keboola
  (`remote_deleted`) and a config created in Keboola (`remote_added`) are drift. A config that
  changed on BOTH sides (`conflict`) is a `DRIFT_CONFLICT` warning and never goes into a PR.
- Each drifted config's version history gives the changes: version, author
  (`creatorToken.description`), time and change description. Versions older than the last
  commit of the config's directory are not drift; neither is a version a code-first workflow wrote
  (change description starting `PR #N ` from the apply workflow or `deletions approved by ` from
  the deletions workflow).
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
- **Close** it without a merge to reject. `sync reconcile --from-pr N` (the reject workflow runs it
  in the production environment) writes the base branch version, read from a fresh
  `origin/<base>` (never the working tree), back over production. It takes only a Drift PR closed
  without a merge, of this repository, on the base branch, with a block of this project and sync
  directory. A config is overwritten only while production still has the version the PR was built
  from (else an `errors[]` `SYNC_CONFLICT` item, exit 1) and only when the PR changes its files.
  The write is `sync push --force` limited to those configs (secret encryption, `If-Match`); rows
  added in Keboola are deleted. A config created or deleted in Keboola, or one with a row deleted
  in Keboola, is refused (re-creating a row would give it a new id that flows do not know): use
  `config delete` / `config restore` or restore the row first. `reconcile` asks for confirmation
  unless `--yes` or `--json`. Name one config with `--component-id` and `--config-id`, or all of a
  PR with `--from-pr N`. Its writes carry the change description
  `Drift rejected: PR #N (kbagent sync reconcile)` (or `kbagent sync reconcile` for one config),
  which `sync drift` never counts as drift. A config deleted in Keboola gets its author and time from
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
