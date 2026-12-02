# Code-first workflow

In code-first mode (#1065) a synced project (`sync` tree, `.keboola/manifest.json`) changes
through reviewed GitHub pull requests: kbagent writes the local files, CI plans and, after the
merge, applies with `sync push`. Changes made outside git (Keboola UI) come back as Drift PRs
(branches `kbagent-drift/...`, commits starting `drift:`, label `kbagent-drift`). An emergency
write that skips the PR is a break-glass write, recorded in `.keboola/break-glass.log`.

## Reporting

*(since vNEXT)*

`kbagent sync report` answers "who changes what, how often, and what breaks" for one sync tree.
It only reads: the git history of the directory, the break-glass log, `gh` (optional) and the
project's jobs, configuration versions, schedules and table triggers.

```bash
# Last week, in the terminal
kbagent sync report --project prod --directory ./kbc

# Weekly digest to commit or to post (stdout is plain markdown; warnings go to stderr)
kbagent sync report --project prod --directory ./kbc --since 7 --format markdown > reports/$(date +%F).md

# Structured data for an agent or a dashboard
kbagent --json sync report --project prod --directory ./kbc --since 30
```

Sections (`--json` keys):

| Key | What it holds |
| --- | --- |
| `activity` | Commits in the window per author, per top-level folder (component type, a proxy for a team) and per configuration; merged PRs (`Merge pull request #N` merge commits and `... (#N)` squash commits). |
| `drift` | Drift commits, merged Drift PRs, and `github` counts (open now, opened / merged / closed unmerged in the window) when `gh` works. |
| `break_glass` | Log entries in the window (`time`, `command`, `reason`, `user`). |
| `failures` | Jobs that ended in error in the window. Each is joined to the configuration version it ran: `pr` (and `pr_commit`, `pr_author`) when the version's change description says `PR #N <sha> by <login>: <title>`, as the apply workflow writes it; otherwise `pr_reason` says why there is no PR (changed outside git, no version recorded, versions unreadable). |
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
- A missing `gh`, an unauthenticated `gh`, a tree that is not a git repository or a missing
  break-glass log are warnings (`GH_UNAVAILABLE`, `GIT_HISTORY_UNAVAILABLE`), exit 0. A failed
  Keboola read is an `errors[]` entry and exit 1, after the whole report.
- The job listing reads the newest 500 jobs in error; `failures.truncated: true` means older
  failures in the window were not read. Shorten `--since`.
