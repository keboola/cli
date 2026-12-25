---
name: change
description: Drive a reviewed Keboola PR-mode pipeline change from a requested result to verified output and cleanup. Use when asked to change a tracked transformation or flow via GitHub. For an investigation, job lookup or project setup use the kbagent skill.
---

# Deliver a reviewed Keboola change

Work in the project's sync directory. Use the installed CLI's `kbagent context sync`
and `kbagent change create --help` to confirm PR mode, `--actor` and
`--verify-output` support. If missing, stop and identify the installed version.
See [PR mode](../kbagent/references/pr-mode-workflow.md) for recovery and flags.

## Before editing

1. Resolve the requested project, checkout, base, current Git SHA and effective
   Keboola branch. Check `git status --short --branch`, `kbagent --json sync
   pr-mode-status --project P --directory .` and `kbagent --json sync plan
   --project P --directory .`. Keep other people's edits intact. Resolve conflicting
   drift and incomplete applies first. Refuse an unmarked or mismatched project.
2. Write down the intended outcome and an independent acceptance test before
   changing SQL. Include at least one assertion that a plausible wrong result
   fails, such as a country split as well as the total. Use an owner-approved
   contract outside the PR or an existing trusted test. Do not derive expected
   values from the new output or weaken checks to pass. Use only isolated tables
   for exact CSV comparisons. Never commit customer rows or credentials.
3. Create a change using `kbagent change create "Outcome" --actor
   autonomous:AGENT:OWNER` for delegated work or `assisted:AGENT:OWNER`
   for joint work. Use known identities only. This is self-declared. Keep the
   authenticated account separate. If the owner is unknown, leave attribution
   unknown and report it.

## Review and verification

1. Read the current config. Dry-run the edit, apply it to the local tree and
   inspect `git diff`. Stop if it would write production. Never use `--direct`,
   `--force`, another client or a changed branch to get around a refusal.
2. Write the summary in the owner's language. Explain the business result and
   why it matters. Leave files and IDs for the technical details. For example,
   "Order 6 was paid. Including it raises German sales from 75 to 105 and leaves Czech sales at 100."
   Run `kbagent change finish --project P --dry-run`. Once authorized, run
   `kbagent change finish --project P --summary "…"` or use `--summary-file PATH`.
   Use the preview to check the expected outcome. Never enable
   `KBAGENT_PREVIEW_VALUES=1` without permission to share rows with every repository reader. Record the PR URL and head
   SHA. Check the preview and output check for that SHA. For a manual preview
   with permission to run dev jobs, use `kbagent --json sync preview --pr N
   --project P --directory . --verify-output FILE`. Never start a second
   preview while CI owns that branch. Treat skipped, missing or stale checks as
   unverified. When a check fails, fix the change and repeat on the new SHA.
3. Present the diff, tests and unresolved risks. Wait for the owner's decision
   on that SHA. On rejection leave production unchanged. Never approve your own
   change for another person. Merge only with explicit authorization and green
   required checks on the reviewed SHA.
4. After merge follow the apply run. Match the receipt to the PR, version and
   target. Distinguish an applied change from verified data. Confirm the
   post-apply check on the intended job. If it did not run, do not claim success.
   Only when a production run is authorized and safe, use `kbagent --json job
   run --project P --component-id C --config-id K --wait --verify-output FILE`
   and require `data.verification.status == "passed"`. Do not repeat a job
   with unknown side effects. For a partial apply inspect the receipt and
   `sync recover --help` before taking any recovery action.
5. Confirm the preview branch was removed. If CI did not clean up, dry-run
   `sync preview-delete --project P --pr N --directory . --dry-run` and remove
   only the matching preview with authorization. Recheck drift and the plan.

Return one short record with the requested outcome, account, agent and owner,
approval decision, PR and SHA, apply and version, job and asserted result,
manual interventions, remaining risks and cleanup. Use explicit states
**awaiting approval**, **rejected**, **applied but unverified**, **verification
failed** or **verified**. Include evidence links and no raw data.

Example owner-supplied fixture for a small isolated table

```json
{"component_id":"keboola.snowflake-transformation","config_id":"42","table_id":"out.c-pilot.revenue","columns":["country","total"],"rows":[["CZ","100"],["DE","60"],["UNKNOWN","40"]]}
```

If observed rows disagree even when CI skipped a check, report verification
failed. Fix it on the existing change branch. Repeat the dry run and
`change finish` there to reuse the open PR. Confirm the new head SHA.
