---
name: kbagent-bigquery-repartition
description: >
  Use when converting one existing Keboola Storage table on BigQuery to a
  partitioned and/or clustered layout. Covers: the copy into a new layout and
  the swap into the production name, the in-place clustering change of a
  cluster-only table, a date held in a STRING column (the
  type-change path), a table over 5 TiB (a measured sample copy decides
  between one copy and a copy in ranges of the partition column), the preflight of security objects (policy tags, table IAM
  bindings, row access policies, search indexes), validation before the swap,
  rollback with a second swap, and recovery of a half-moved swap. Triggers:
  partition table, repartition, recluster, clustering, BigQuery partitioning,
  time partitioning, swap tables, convert table layout, partition by date,
  STRING date to DATE, integer range partitioning, partition by id,
  RANGE_BUCKET, table over 5 TiB, ranged copy, copy in date ranges, several
  tables, list of tables to convert.
---

# Convert a BigQuery table to a partitioned and clustered layout

Converts **one** existing Storage table on a BigQuery project to a partitioned
and/or clustered layout. The conversion runs from the client over the existing
Storage API: copy the table into a new table with the requested layout,
validate the copy, swap the two tables, keep the old table for 7 days. A table
that needs only clustering is not copied: its clustering is changed in place.

A list of tables is converted one table per run. Runbook section 11 gives the
order of the runs, the windows of tables that share a writer, and one record
for the list.

The procedure is in [references/runbook.md](references/runbook.md). Follow it
section by section, in order. This file holds the scope, the classification,
the inputs and the guardrails.

Requires kbagent 1.0.0 or later. The runbook relies on the table detail
returning the Storage `definition` (layout and policy tag state), on
`--timeout` of the copy and the swap, and on `swap-tables --branch 0`.
The in-place path of a cluster-only table needs `kbagent storage clustering-set`
*(since 1.4.2)*. On an older kbagent the runbook falls back to copy and swap.

General kbagent usage (output parsing, exit codes, other workflows) is in the
main skill: [../kbagent/SKILL.md](../kbagent/SKILL.md).

## What this skill does and does not do

It does:

- Convert one table per run.
- Copy, validate, swap, and keep the old table for 7 days.
- Roll back with a second swap while the old table exists.
- Change the clustering of a cluster-only table in place, without a copy and
  without a swap, and roll it back by setting the previous clustering.

It does not:

- Change a writer configuration. The owner does that.
- Pause or resume writers. The owner does that.
- Delete the old table before day 7.
- Run a `bq` command that writes. A person runs it (see Guardrails).
- Set a policy tag on the BigQuery schema directly. That bypasses Storage.
- Copy and swap a table that has a row access policy. Such a table is not
  copied in v1: the copy-and-swap preflight stops, and the table stays as it
  is (the same rule as for a table created from time travel). The in-place
  clustering change of a cluster-only table is allowed: it keeps the table and
  its row access policies.

## Classification

Classify the table before anything else. The class decides the path.

| Class | Condition | Path |
|---|---|---|
| Cluster only | The table needs clustering columns and no partitioning change. | In place with `kbagent storage clustering-set` (runbook section 4, in-place path). Copy and swap (the route in runbook section 4, in-place path, "Trade-off") only when the owner wants the existing rows reclustered at once, and always for an untyped table. |
| Partition, column ready | The partition column is DATE, DATETIME or TIMESTAMP. | Copy path (runbook section 4, path A). |
| Partition, integer column | The partition column is INTEGER (INT64), for example an `id`. | Copy path with integer-range partitioning (runbook section 4, path A, range flags). |
| Partition, column not ready | The date is held in a STRING column, or the table is untyped. | Type-change path (runbook section 4, path B). |
| Any class, with a column default | At least one column has a default, whatever the partition column is. | Runbook section 4, path B: the copy path cannot set a default. Without a type change when the partition column is ready or the table is cluster only. A cluster-only table converted in place (runbook section 4, in-place path) is not copied and keeps its defaults, so this row does not apply to it. |
| Over 5 TiB | `data_size_bytes` is over 5 TiB. | Size check (runbook section 2a): a sample copy is measured and extrapolated. Path A when the copy is estimated under 4 hours, otherwise the ranged copy (runbook section 4, path C: the empty table of path B, filled range by range, each range under 4 hours). A table that needs path B takes path C. Path C refuses a cluster-only table and a table partitioned by ingestion time. A cluster-only table converted in place is not copied, so this row does not apply to it. |
| Under 5 TiB, size check asked | The owner asks for the measured decision for a smaller table (a table near 5 TiB that grows, a pilot). | Size check (runbook section 2a), then path A or path C as above. |
| Ranged copy by choice | The owner chose a copy in ranges for a smaller table. | Runbook section 4, path C. |
| No key | No partition column and no clustering column is confirmed. | Stop. Ask the table owner. |

## How to run this

Ask the operator for every input before any write. Do not guess one.

1. Project alias.
2. Table ID.
3. Partition column. None for a cluster-only table that is not partitioned;
   an already partitioned table takes its existing partition column (runbook
   section 4, in-place path, "Trade-off").
4. Granularity. The runbook gives the default in section 2 from the data
   (DAY when the table has at most 4,000 day partitions). The owner may
   choose a coarser one (MONTH, YEAR). For an INTEGER column section 2
   computes the range start, end and interval from `MIN` and `MAX` of the
   column; the owner may choose a wider interval.
5. Clustering columns, at most 4, in order.
6. Primary key of the table.
7. The owner who pauses and resumes the writers.
   When the partition column is a STRING: the date format string of its
   values (default `%Y-%m-%d`).
8. Confirmation that the operator has BigQuery access to the project's
   dataset for the `bq` steps. Without it the runbook refuses the table.

Then follow [references/runbook.md](references/runbook.md) from section 0.
For a cluster-only table that is converted in place, inputs 6 and 8 are not
needed (the owner of input 7 still says yes to the change), and the runbook
goes from section 0 to the in-place path of section 4.

## Incremental loads after an integer-range conversion

An integer-range layout lets an incremental load read only the partitions
that its rows touch, but only with partition-aware import: the partition
column must be in the table's primary key, and the output mapping of the
writer sets `partition_aware_import: true` (in `storage.output.tables`, not
in a component's `parameters`). One load may touch at most 4,000 partitions.
Tell the owner this after the swap; changing the writer is the owner's step.

## Guardrails

- **Every write waits for a yes.** Show the command, say what it changes, and
  wait for an explicit yes from the operator. One yes covers one command.
- **`--json` on every call**, before the subcommand.
- **Never put `--timeout` on a ranged-copy `job run`.** When it expires,
  kbagent kills the job (exit 7). Path C runs each range without `--wait` and
  reads it with `job detail` until `isFinished` is true.
- **A timeout is not a failure.** `STORAGE_JOB_TIMEOUT` (exit 4) means the job
  still runs on the server. Follow it with `storage job-detail --wait`. The
  one exception is the job of `workspace create`: its result holds the
  workspace key, so it is read only through the filter of runbook section 1.
  Never
  re-run a swap: a second swap swaps the tables back. Never re-run a copy: it
  starts a second copy. This also holds for the in-place clustering change.
- **A half-moved swap stops the run.** On the error
  `storage.tables.swapMetadataFailed`, stop and go to runbook section 9. Do
  not re-run the swap and do not write to either table.
- **A person runs every `bq` write.** The runbook prints each `bq` command
  that writes (table IAM policy, search index) in full,
  with an explicit `--project_id=GCP_PROJECT` and the full `DATASET.TABLE`.
  The skill and the agent that follows it never run such a command. They wait
  for the person to confirm that it was run, then read the result.
- **Refuse instead of improvising.** The runbook lists the conditions under
  which a table is refused (section 1). A refused table stays as it is.
