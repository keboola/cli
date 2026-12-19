# Formal models of the `kbagent sync` engine (issue #792)

Pilot: can a small model checker find real bugs in `sync pull | diff | push`?
`tla/` holds a TLA+ model checked with TLC. `lean/` is a separate Lean
effort, not covered here.

## What the TLA+ model covers

`tla/SyncEngine.tla` is a small finite model of the engine. Every operator
names the Python function and line range it mirrors.

- **Remote**: 2 branches (`prod`, plus `dev` as a copy of prod). There are
  2 initial config ids, and 2 more ids for configs created during the run.
  Content versions are 0..2. One component (`mcp`) can become ignored.
- **Local**: 2 trees (`main/`, `devt/`) and 5 directory paths. Each
  `_config.yml` is a record with fields for the component, the id, the name
  and the content. It also carries two abstract bits:
  - `cosm`: a byte-only edit. It changes the RAW sha256 (`pull_hash`) but
    not `config_hash`.
  - `drift`: the local form of the content hashes differently from the
    API's view of the same content (#686).
- **Manifest**: one entry per id: `branchId`, `path`, `componentId`,
  `pull_hash` (the RAW hash) and `pull_config_hash` (the normalized base).
- **Actors**:
  - **User**: edit content, cosmetic edit, `rm -rf` a directory,
    `config new` scaffold, `config new --push --output-dir`, mark a
    component ignored.
  - **Remote**: edit, delete (trash looks the same to sync), create a
    config, optionally reusing an existing config's name.
  - **Sync**: `sync pull` (plain / `--force` / `--theirs`), `sync push`, and
    `sync push` aborted by `ENCRYPTION_FAILED` after some of its changes
    were already applied. Any of these can use `--branch` for either
    branch, which also covers `branch use`.
  - `diff` is a pure function that every invariant can call.
- **Ghost fields**, used only by invariants:
  - lineage (which config a file or remote config descends from);
  - `ed`: the file holds work that is on no remote;
  - `sv`: the remote version the file was last synced with;
  - the user-deleted directories;
  - flags for the last operation.

**Abstracted away**:
- rows, so I10 is not checked;
- renames and the name-collision suffix (a pull where two configs land on
  one path is disabled);
- `config_hash_version` / legacy-shape migration;
- companion code files;
- dry-run;
- baseline read-back failures;
- variable and flow-task backfill.

The id pool is bounded: a push that needs more new ids than are free is
disabled. `PushAbort` applies an arbitrary strict prefix of the changes in
path/id order. That over-approximates the diff order the code uses.

## How to run

The model needs Java 17 and `tla2tools.jar`.

```sh
cd formal/sync/tla
java -XX:+UseParallelGC -cp ~/tools/tla/tla2tools.jar tlc2.TLC -workers auto \
     -config SyncEngine.cfg SyncEngine.tla   # clean run: invariants that hold
./run_all.sh                                 # every invariant, one TLC run each (~15 min)
./trace.py out/<NAME>.json                   # compact counterexample
```

The depth is bounded by `MaxSteps` (a state constraint). `MaxSteps = 4`
explores traces of up to 5 actions. BFS returns the shortest counterexample.

## Results (MaxSteps = 4; up to 153k distinct states per run)

| Invariant | Result |
|---|---|
| I3 ignored component never planned | **holds** (153,077 states; 196,569 at depth 5 on prod only) |
| I4 diff/push act only on the source tree | **holds** (153,077 states) |
| I7 never-fetched entry never deleted | **holds** (104,809 states, never-fetched initial entry) |
| I1 no double create | violated: a promote push re-creates configs on every run; a resurrect followed by an `ENCRYPTION_FAILED` abort also creates a copy |
| I2 push deletes only user-removed dirs | violated: **pull's stale-entry sweep deletes a directory the same pull just wrote, and the next push deletes the live remote config** |
| I2b delete requires `--force` | violated: `push()` never reads `force` (S1). Fixed in the code (G); the model is unchanged |
| I5 pull keeps local work | violated: a remote delete plus a local edit ends with plain or `--force` pull deleting the edited directory silently |
| I6 push then diff is clean | violated on `--branch` promote (finding D, since fixed in the engine; the TLA model is unchanged). Holds on production only (30,334 states) |
| I8 manifest matches disk | violated: the stale sweep, and a promote write-back that records a `devt/` entry for a file in `main/` |
| I9 an aborted push is atomic | violated (strong reading): the changes before the failing one reached the API and the manifest was never saved. Fixed in the code (F: push encrypts before its first write); the model is unchanged |
| I11 no lost remote update | violated: an adopted file with a config id is diffed 2-way, so push reverts a UI edit. Fixed in the code (E); the model is unchanged |
| I11b no silent resurrect | violated: a remote delete followed by any push re-creates the config, even with no local edit (S2). Fixed in the code (H); the model is unchanged |
| I12 a pull resolves REMOTE MODIFIED | violated: after a cosmetic edit, plain pull skips the file forever and `--force` raises a conflict (S3) |

Each violation was checked against the code. The main ones were replayed
against the real `SyncService` with a stateful fake API (the scratch harness
from the #792 pilot). Details are in the pilot report.

## Consolidated findings (A..K)

The spec's suspicious spots (S1..S5), the Lean refutations (F1..F8) and the
TLA+ counterexamples (I1..I12) overlap heavily -- several independently
rediscover the same code path. This table is the deduplicated result, with
the regression test for each in `tests/test_sync_formal_counterexamples.py`.

| ID | Finding | Sources | Severity | Test |
|----|---------|---------|----------|------|
| A | Remote delete + recreate under the same name: pull writes the new config into the old directory, the stale sweep then deletes that directory; the next push DELETEs the live new config | Lean F8, TLA I2 | HIGH -- **fixed** (#792 A/C PR) | `test_a_recreate_under_same_name_does_not_delete_new_config` |
| B | Pull compares only `_config.yml`: local edits in `transform.sql`/`code.py`/`_description.md` are silently overwritten when the remote changed, no SYNC_CONFLICT | Lean F6 | HIGH -- **FIXED** (pull's local-modification check now covers every `pull_extra_hashes` companion file) | `test_b_pull_never_overwrites_local_sql_edit` (unmarked regression guard) + `tests/test_sync_pull_companion_files.py` |
| C | Remote delete + local edit: pull (plain/`--force`) deletes the locally-edited directory with no conflict | Lean F7, TLA I5 | HIGH -- **fixed** (#792 A/C PR) | `test_c_pull_never_deletes_locally_edited_dir_on_remote_delete` |
| D | `sync push --branch dev` (promote) creates another dev copy of a prod-only config on every push. **Fixed** (fix/792-dev-promote-duplicates): on the promote path the target-branch entry shadows the production entry for the same `main/` dir (`sync/branch_scope.py::_promoted_paths`) | TLA I6/I1 | HIGH | `test_d_promote_push_is_idempotent`, `test_d_promote_push_diff_is_clean_and_edits_update_the_dev_copy` (regression guards) |
| E | An untracked file carrying a config id (`config new --push --output-dir` scaffold / adopted orphan) is diffed 2-way: push overwrites a UI edit made after the scaffold was written | TLA I11, Lean F4/F5 | MED -- **fixed** (without a baseline a difference is a `conflict`; the scaffold records `_keboola.base_config_hash`; pull keeps such a file) | `test_e_adopted_scaffold_push_does_not_overwrite_remote_edit` + `tests/test_sync_adopted_files.py` |
| F | A push aborted by `ENCRYPTION_FAILED` leaves the manifest unsaved; the retry duplicates the change(s) the aborted push already applied | TLA I1b (model trace only; replayed live for this pilot) | MED -- **fixed** (push encrypts every secret before its first write, so the abort writes nothing) | `test_f_aborted_push_does_not_duplicate_already_created_config` + `tests/test_sync_push_encrypt_first.py` |
| G | `sync push` deletes remote configs with no `--force`; the CLI help text says `--force` gates deletion (soft delete to trash since 0.89.0, restorable) | Spec S1, Lean F1, TLA I2b | MED -- **fixed** (push deletes only with `--force`) | `test_g_push_without_force_does_not_delete_remote_config` |
| H | A config deleted remotely by another actor is silently re-created by the next push, no warning | Spec S2, Lean F2, TLA I11b | MED -- **fixed** (diff reports `remote_deleted`, push skips it) | `test_h_push_does_not_silently_resurrect_deleted_config` |
| I | Moving a config's directory by hand (`mv`/`git mv`) is seen as remote DELETE + CREATE under a new id | Lean F3 | LOW-MED | `test_i_moving_config_dir_is_not_delete_plus_create` |
| J | `sync pull --branch dev` reports untouched production configs as "removed" | Spec S4 | LOW | `test_j_branch_scoped_pull_does_not_report_other_branch_configs_removed` |
| K | A cosmetic local edit (raw vs normalized hash) blocks pull from ever applying a real remote change; `--force` raises a conflict | Spec S3, TLA I12 | LOW (documented, conservative behavior) | `test_k_cosmetic_edit_is_conservative_not_unsafe` (unmarked regression guard, not xfail) |

**A and C are fixed**: a new config never lands on a stale entry's directory
(it gets a suffixed path), the sweep never deletes a path an entry of the same
pull owns, and a locally edited directory whose remote vanished is kept and
reported as `skipped` by plain pull, raises `SYNC_CONFLICT` under `--force`,
and is deleted only by `--theirs`. That is what the I2 (sweep half), I5 and I8
(sweep half) counterexamples needed; the models themselves are unchanged, so a
TLC/Lean rerun still reports them until the model's `Pull` is updated to match.
Their tests are ordinary regression guards now.

I reproduces on current code and is `xfail(strict=True)` (D, E, F, G and H
are fixed) -- flipping to a hard failure the moment a fix lands is the point:
delete the `xfail` marker to adopt the fix. F's test reaches the aborted
create through a promote push, because push no longer re-creates the
remote-deleted config its first version used; since the F fix the aborted
push creates nothing. J reproduces and is `xfail`. K is deliberate, documented behavior, so it is an ordinary
(unmarked) regression guard instead. B is fixed: its marker was removed
and the test is now an ordinary regression guard.

## PR mode lifecycle (#1065, work in progress)

Run `cd formal/sync/tla && ./run_all.sh pr` with Java 17 and TLA_JAR set
(default ~/tools/tla/tla2tools.jar). The pilot checks remain the default.
`./run_pr.sh literal` separately checks unconditional equality after work
drains. It currently exits nonzero. Inspect with `python3 trace.py out/PR_literal.json`.
Replay the saved TLC witness on RTX with `tests/test_pr_lifecycle.py`.

PRLifecycle.tla splits the state space into finite scenarios. Queue has
three ordered developer PRs (targets 1, 2, 1), a single active apply and a
replaceable pending run. The other scenarios use two developer PRs and
two configurations. One PR head may be updated once; check and preview
must run again. Delete models a separate approval and forced run. UI
and secret model one external change, one drift cycle and at most one
refresh. At most one interruption occurs at admission, before or between
writes, after the last write, after the receipt or before state publication.
The state graph has no depth cutoff. Weak fairness of Next assumes enabled
work eventually proceeds, including operator actions. This does not give
a real-time bound.

| Slice | Distinct states | TLC result |
|---|---:|---|
| queue | 3,139 | no violation in the bounded checks |
| delete | 1,387 | no violation in the bounded checks |
| secret | 5,723 | no violation in the bounded checks |
| ui | 56,081 | no violation in the bounded checks |
| literal | 112 before early exit | Convergence fails |

Settled checks equality only after draining and without recorded exceptions.
It is weaker than Convergence. NoLostUpdate checks stale writes, NoDouble
counts repeated effective writes of the same reviewed revision, Attribution
compares recorded and expected owner or unknown. Recoverability and Liveness
use leads-to under fairness. These are checks on abstractions, not proofs
of the Python implementation. In particular _sync_apply_receipt and
ci_templates are represented by phases. Conditional writes, unique recoverable
identities, attribution lookup and redaction are assumptions. Containment
currently covers drift publication only. Checks do not yet explore actual
report/comment/upload rendering, matching ambiguous creates, arbitrary PR
ordering, a second crash, identical-value ABA, jobs, rows or runner loss.
No claim of unconditional recovery or complete credential containment.

### PR1 — plain close does not restore production (decision required)

TLC witness `plain_close.json` from e694123d: Edit → Scan → CloseDrift.
Production has the UI version, Git still has the old version, no PR is
open. At d4403090 the replay `test_plain_close_trace` uses real Git, drift,
reconcile planning and diff with FakeStorage and FakeGh. It fails on
`remote_modified != unchanged` after the label guard correctly refuses.
The existing `test_plain_close_without_the_reject_label_changes_nothing`
protects duplicate/superseded PRs against destructive writes. No change
to that behavior is authorized. An excluded credential also cannot be
published to force equality. Resolve the product contract before changing
either invariant or implementation. The replay is intentionally red in
this draft, not skipped or marked xfail.
