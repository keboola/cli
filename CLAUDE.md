# CLAUDE.md / AGENTS.md - Development Context for AI Coding Agents

> **Contributors**: Read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting a PR.
> It covers coding style, security principles, Keboola API best practices,
> and the full checklist for adding new CLI commands.

## Build and Run

```bash
# Install in development mode (editable)
uv pip install -e ".[dev]"

# Or install dependencies only
uv sync

# Run the CLI
kbagent --help
uv run kbagent --help

# Run a specific command
kbagent --json project list
```

A `Makefile` provides shortcuts for common tasks. Run `make help` to see all targets, or use:

```bash
make install        # install in dev mode
make test           # run all tests
make lint           # run ruff linter
make format         # format code
make check          # lint + format-check + changelog-check + test (CI-like)
make hooks          # install pre-commit hook
make pr-interface-skeleton            # print an `## Interface changes` section for this branch (spec C10)
make pr-interface-check BODY=body.md  # check a PR description before `gh pr create`
make clean          # remove caches and build artifacts
```

## Testing

```bash
# Run all tests
uv run pytest tests/ -v

# Run a specific test file
uv run pytest tests/test_cli.py -v

# Run a specific test class or method
uv run pytest tests/test_cli.py::TestProjectAdd -v
uv run pytest tests/test_cli.py::TestProjectAdd::test_project_add_success_json -v
```

## Project Structure

```
src/keboola_agent_cli/
  __init__.py           # PUBLIC SDK ENTRYPOINT + __version__. Re-exports the importable
                        #   facade (Client, Files, FileEntry) and the typed result models
                        #   (JobResult, QueryResult, UploadTableResult, SyncPushResult,
                        #   ConfigDetailResult, CloneResult, JobIdempotencyStore). Everything
                        #   in __all__ is committed public API (semver). __version__ is read
                        #   at runtime via importlib.metadata; never hardcoded. See docs/sdk.md.
  lib.py                # In-process SDK facade: Client (query/run_job/config_detail/
                        #   upload_table + .files + .raw) over KeboolaClient. Stateless,
                        #   config-dir-free, token passed at construction (issue #415). See docs/sdk.md.
  result_models.py      # Typed pydantic return contracts for the SDK facade (extra="allow",
                        #   populate_by_name); the semver-stable shapes consumers type against (issue #428).
  py.typed              # PEP 561 marker -- ships in the wheel so downstream mypy/ty treat the SDK as typed.
  __main__.py           # python -m support
  cli.py                # Typer root app, global options; ctx.obj builds a service on first use
  constants.py          # Shared constants + dynamic APP_NAME resolution (retry params, timeouts, defaults)
  json_utils.py         # Deep-merge, set_nested_value, compute_diff utilities
  models.py             # Pydantic models shared across layers
  effective_branch.py   # resolve_branch(): the ONLY code that applies the `branch use` active branch;
                        #   records project + branch for the `Target:` line / `targets` key (#766)
  project_ref.py        # resolve_project_ref(): a project ID given where an alias is expected -> the
                        #   alias (CLI-22); applied by commands/_project_ref.py and serve's dependency
  output.py             # OutputFormatter: JSON vs Rich dual-mode output
  root_command.py       # RootGroup: one --json document per exit, root flags after the subcommand,
                        #   -h, the repeated-option check (#791 O1/O7/A6/H5)
                        #   COMMANDS: the top-level commands; a module is imported on first use (#801)
  errors.py             # KeboolaApiError, ConfigError, ErrorCode enum, mask_token()
  config_store.py       # JSON persistence for config.json (0600 permissions)
  permissions.py        # PermissionEngine (--deny-writes / --deny-destructive session firewall)
  changelog.py          # Version changelog data + helpers (update on every release)
  auto_update.py        # Auto-update on startup + "What's new" display

  # LAYER 3 -- HTTP clients (all inherit BaseHttpClient in http_base.py:
  #            shared 429/5xx retry + exponential backoff)
  http_base.py          # BaseHttpClient - shared retry/backoff + common HTTP infra
  client/               # Storage API + Queue API package (X-StorageApi-Token);
                        #   split by endpoint family (storage_tables/storage_files/configs/
                        #   queue/tokens/branches/stream/query/workspaces/editor/misc + _core/_transfer),
                        #   composed into one KeboolaClient via mixins (#520)
  manage_client.py      # Manage API                   (X-KBC-ManageApiToken)
  ai_client.py          # AI Service API               (component schemas, Kai)
  data_science_client.py # Data Science API            (data apps)
  metastore_client.py   # Metastore API                (semantic layer)
  dev_portal_client.py  # Developer Portal API
  stream_client.py      # Stream / Data Streams API    (OTLP/HTTP sources)

  commands/             # LAYER 1 -- thin Typer commands, one file per group (31 modules):
                        #   project config job storage flow branch workspace data_app
                        #   sync semantic_layer agent stream feature dev_portal kai
                        #   sharing lineage schedule search org component encrypt
                        #   permissions serve http_client repl init doctor version
                        #   changelog context
                        # _helpers.py = formatter/service-factory/error-mapping; _*.py = private helpers
  services/             # LAYER 2 -- business logic, one <group>_service.py per command group
                        #   (DI: receives ConfigStore + client_factory; base.py = parallel infra;
                        #    member_service, variables_service, repo_validate_service,
                        #    deep_lineage_service are extra non-1:1 services)
  server/               # FastAPI app behind `kbagent serve` (REST API + Web UI mount + SSE)
  sync/                 # GitOps sync engine (manifest v3, pull/push/diff, branch-linking)
  _ui_dist/             # bundled React SPA served by `kbagent serve --ui`

tests/                  # ~137 files; mirror the layers (one test_<module>.py per command/service)
  conftest.py           # Shared fixtures (tmp_config_dir, config_store, formatters)
  helpers.py            # Shared test utilities
  test_cli.py           # End-to-end CLI tests via typer.testing.CliRunner
  test_e2e*.py          # E2E tests against a real API (make test-e2e; needs E2E_API_TOKEN + E2E_URL)
  test_integration.py   # Integration tests (edge cases, linting)
```

## Architecture: 3-Layer Design

```
CLI Commands (commands/)  -->  Services (services/)  -->  API Client (client/, manage_client.py)
  Typer, output                 Business logic             HTTP, endpoints
```

- API changes: modify only the relevant LAYER 3 client (`client/` package, `manage_client.py`, ...)
- Business logic changes: modify only `services/`
- UI changes: modify only `commands/`

### HTTP Clients

Seven clients, all inheriting `BaseHttpClient` (`http_base.py`) which provides shared retry/backoff logic (429/5xx, exponential backoff, 3 retries) and common HTTP infrastructure:

- **KeboolaClient** (`client/` package): Storage API + Queue API, auth via `X-StorageApi-Token`
- **ManageClient** (`manage_client.py`): Manage API, auth via `X-KBC-ManageApiToken`
- **AiServiceClient** (`ai_client.py`): AI Service API (component schemas, Kai), URL derived as `ai.{stack_suffix}`
- **DataScienceClient** (`data_science_client.py`): Data Science API (data apps)
- **MetastoreClient** (`metastore_client.py`): Metastore API (semantic layer)
- **DeveloperPortalClient** (`dev_portal_client.py`): Developer Portal API (component publishing)
- **StreamClient** (`stream_client.py`): Stream / Data Streams API (OTLP/HTTP sources)

### No MCP passthrough (removed in 0.85.0)

kbagent used to proxy `keboola-mcp-server` tools through a `tool` command group. That
passthrough -- the group, `McpService`, the `/mcp/*` routes, the `--type mcp_tool` agent
flavour and the MCP server install/auto-update -- was removed in 0.85.0 (epic #390 phase 3).
Every tool the catalog exposed has a native command; the historical tool-to-command map is
`docs/mcp-migration.md`. Do not reintroduce an MCP client here: add a native command instead.
`keboola-mcp-server` itself is unaffected and still works with Claude Desktop / Cursor -- it
is simply a separate distribution kbagent no longer manages.

## Versioning

**Single source of truth: `pyproject.toml`** (`version = "X.Y.Z"`).

- `src/keboola_agent_cli/__init__.py` reads the version at runtime via `importlib.metadata.version(APP_NAME)`. `APP_NAME` is resolved **dynamically** in `constants.py` (`_resolve_app_name()`: prefers the current distribution `keboola-cli`, falls back to the legacy `keboola-agent-cli` so the #424 migration-bridge wheel keeps working) -- it is **not** a fixed literal. **Never hardcode a version string in `__init__.py`.**
- `plugins/kbagent/.claude-plugin/plugin.json` must match. Run `make version-sync` (or `python scripts/sync_version.py`) to update it.
- The pre-commit hook and CI automatically check version consistency.

### Version bumps happen ONLY in a dedicated release PR

**Feature/fix PRs MUST NOT bump the version and MUST NOT add a `changelog.py`
entry.** PRs are routinely developed in parallel (separate AI sessions, one per
issue); when each of them bumps `pyproject.toml`, every merge is a version
conflict and the merge order silently renumbers releases. The historical
`KNOWN_UNRELEASED` list in `scripts/generate_changelog.py` -- 18 versions whose
content shipped with no release notes -- is exactly what that pattern produces.

The flow is instead:

1. **Feature PR**: merges to `main` with NO change to `pyproject.toml`
   `version` and NO `changelog.py` entry. When the PR documents version-gated
   behavior (gotchas.md, commands-reference.md, this file), it tags it with
   the literal placeholder **`vNEXT`** -- `(since vNEXT)` / `vNEXT+`.
   `make version-gate-check` ignores the placeholder (it only matches numeric
   versions) but rejects a guessed numeric version with no changelog entry,
   so a numeric future tag cannot even pass CI. Writing `vNEXT` in a feature
   PR is correct and stays green -- the placeholder only becomes fatal in a
   version-raising PR (below).
2. **Release PR** (its only job): bump `pyproject.toml`, review everything
   merged since the last release (`git log v<last>..origin/main`), write ONE
   changelog entry covering all of it (one bullet per logical change, with
   `(#PR)` references), replace every `vNEXT` placeholder with the real
   version (`make vnext-check` verifies it -- CI runs the same check
   automatically on any PR that raises the version, so a missed placeholder
   is a red build, not a silent ship), add the curated What's-new entry to
   `web/frontend/src/whatsnew.ts` when the release ships UI-visible features
   (skipping it errors nowhere -- the popup falls back to the previous reel
   and the release's UI work ships dark), run `make version-sync`. Merge,
   then tag the merge commit -- **the tag push is the ONLY manual action**:
   the pipeline renders the release notes from the changelog entry
   (`scripts/gen_release_notes.py`; never write them by hand), publishes
   PyPI + native binaries, and creates + fills the GitHub Release. Verify
   afterwards: pipeline green, `gh release view` shows a non-empty body and
   both wheels. Full checklist: `CONTRIBUTING.md` >
   "Releasing a new version".

**Inside the release PR**: edit `pyproject.toml`, add the changelog entry to `src/keboola_agent_cli/changelog.py`, then run `make version-sync`. Do not edit `__init__.py` or `plugin.json` manually. `make changelog-check` (release-time, needs `gh`) enforces changelog completeness in both directions.

The one exception is a **beta/pre-release** (below): there the bump deliberately
rides the feature branch, because the pre-release tag and GitHub Release are cut
from that branch -- the branch temporarily *is* the release PR.

### Beta / pre-release versions

Beta and release-candidate versions follow **PEP 440**: `0.44.0b1`, `0.44.0rc1`, ... -- **not** the SemVer `-beta.1` form (hatchling + uv require PEP 440 syntax in `pyproject.toml`). Three independent gates keep stable users safe from accidentally landing on a beta:

1. **PEP 440 pre-release suffix.** pip / uv default to **skipping** pre-releases unless told otherwise (`--pre` for pip, `--prerelease=allow` for uv).
2. **GitHub Release `prerelease: true` flag.** The auto-update startup hook reads `/releases/latest`, which never names a release marked `prerelease`; when it reads the release list, it skips every release marked `prerelease` (and every PEP 440 pre-release version) unless `--beta` is given. Marking the release `--prerelease` makes it invisible to the auto-update path.
3. **Tag-pinned install URL.** When `--beta` opts into a pre-release, the install command appends `@v<version>` to the git+ source URL so uv pulls the **exact commit** the tag points to. Without this, uv would resolve the default branch (`main`) and -- if the beta lives on a feature branch -- silently install the stale main HEAD even though the version fetcher advertised the beta tag.

**Author workflow (release a beta from a feature branch):**

```bash
# 1. Bump pyproject.toml to PEP 440 pre-release form on the feature branch
#    version = "0.44.0b1"
make version-sync                          # propagates to plugin.json / marketplace.json

# 2. Add a changelog entry under that key in src/keboola_agent_cli/changelog.py
# 3. Commit + push to PR (NOT to main -- main stays on the stable channel)
git push origin feat/my-feature

# 4. Tag the PR head SHA + push tag
git tag v0.44.0b1 && git push origin v0.44.0b1

# 5. KEY STEP: create the GitHub Release WITH --prerelease pointing at the tag
gh release create v0.44.0b1 --prerelease \
    --title "v0.44.0 — Beta 1" \
    --notes-file release-notes-0.44.0b1.md
```

When the beta cooks long enough, merge the PR (stable squash) and ship `0.44.0` from main with a normal release **without** `--prerelease` -- auto-update picks it up on next startup.

**User opt-in (consume betas):**

- One-shot: `kbagent update --beta` -- resolver opts into pre-releases for this invocation only.
- Per-shell: `export KBAGENT_INCLUDE_PRERELEASE=1` -- every `kbagent update` / `kbagent version` in that shell treats betas as installable.
- **No persistent setting.** Each beta install is an active choice; never a forgotten "I once typed --beta six months ago" foot-gun.

The startup auto-update hook is **never** affected by `--beta` / env opt-in -- it uses the stable channel only. Beta installs only come from explicit `kbagent update --beta`.

Full author checklist: see `CONTRIBUTING.md` > "Releasing a beta (pre-release) version".

## Coding Conventions

> **0. (BINDING) Follow [CONTRIBUTING.md](CONTRIBUTING.md) in full.** Every code change -- human or AI agent -- must satisfy the rules in `CONTRIBUTING.md`. Specifically, the "Code Quality Patterns" section is non-negotiable: dataclasses (not bare tuples) for multi-value returns; categorical arguments before variable ones; `ErrorCode` enum (never raw strings); file-size budgets (measured in CODE LINES -- docstrings and comments are free; `make loc-check`); context managers over lambdas; named functions over assigned anonymous functions; `ty` clean for new code. The `.claude/settings.json` post-edit hooks run `ruff check --fix`, `ruff format`, and `ty check` after every edit -- when an AI agent edits a file in this repo, those checks fire automatically and any failure must be addressed before continuing. If a rule conflicts with an existing pattern in legacy code, **fix it in the PR you are touching** or open a follow-up issue; do not propagate the pattern.

1. **Typer commands** are thin - they parse arguments, call a service, and format output. No business logic in commands.

2. **Services** receive `ConfigStore` and a `client_factory` callable via dependency injection. This enables easy testing with mocks.

3. **All data models** use Pydantic 2.x (`BaseModel`). Models are defined in `models.py` and shared across layers.

4. **Dual output**: every command supports `--json` for structured output and Rich formatting for human-readable output. Use `OutputFormatter.output(data, human_formatter)`.

5. **Error handling**: commands catch `KeboolaApiError` and `ConfigError`, map them to the appropriate exit code, and output structured errors in JSON mode. Report a `KeboolaApiError` with `emit_api_error(formatter, exc)` (`commands/_helpers.py`), which keeps its `retryable` and `details`. `tests/test_error_forwarding.py` fails on a handler that drops them.

6. **Exit codes**: 0=success, 1=general error, 2=usage error, 3=auth error, 4=network error, 5=config error, 6=permission denied, 7=job timed out and a kill was accepted (`JOB_TIMEOUT_TERMINATED`), 130=interrupted. [`docs/error-codes.md`](docs/error-codes.md) is the one list of error codes with their exit code and error type. `ERROR_CODE_TABLE` in `errors.py` holds the same pairs and `map_error_to_exit_code` reads it. `make check-error-codes` keeps the two equal.

7. **Token masking**: tokens are never printed in full. Use `mask_token()` from `errors.py`.

8. **Config file**: stored at `~/.config/keboola-agent-cli/config.json` with `0600` permissions. Managed by `ConfigStore`.

9. **Tests**: use `typer.testing.CliRunner` for CLI tests, `unittest.mock` for mocking services and clients, `pytest` fixtures from `conftest.py`.

10. **Dependencies**: typer, rich, httpx, pydantic, platformdirs, jsonschema, pyyaml. Dev: pytest, pytest-httpx, pytest-asyncio, ruff.

11. **Error accumulation**: multi-project operations collect per-project errors without stopping. One project failing doesn't block others (see `lineage_service.py`, `org_service.py`).

12. **Manage token security**: never persisted, never passed as CLI argument, never logged. Default-deny since 0.29.0: only via interactive hidden prompt; the `KBC_MANAGE_API_TOKEN` env var is **ignored** unless the top-level `--allow-env-manage-token` flag is passed. Default-deny closes the AI-exfiltration risk where any subprocess (including the AI agent itself) inherits the manage token via env. CI/CD callers must opt in explicitly.

13. **Idempotency**: `org setup` skips already-registered projects by matching `project_id`. Safe to re-run.

14. **Protected main branch**: direct pushes to `main` are blocked. Always create a feature branch, commit there, push, create a PR via `gh pr create`, merge via `gh pr merge`, then switch back to main and pull.

15. **Pre-commit checks are mandatory.** Before every `git commit`, run `ruff check` and `ruff format --check` on changed files. A pre-commit hook (`scripts/pre-commit`, install via `make hooks`) does this automatically. **Never commit without passing lint + format.** If using sub-agents that write code, always run `make check` (or at minimum `ruff check src/ tests/ && ruff format . --check`) before committing their output.

16. **E2E test coverage**: Every new CLI command MUST have a corresponding E2E test in `tests/test_e2e.py`. Run `make test-e2e` to verify. E2E tests require `E2E_API_TOKEN` and `E2E_URL` env vars and exercise the full CLI against a real Keboola project.

17. **Plugin & agent sync are mandatory, NOT CI-enforced.** When adding/removing/renaming any command -- and at every version bump -- follow `CONTRIBUTING.md` sections "Documentation changes (mandatory!)", "Plugin synchronization map", and "Releasing a new version". CI catches drift only in `SKILL.md` (decision table), `plugin.json` (version), and `changelog.py` (release entries). The following files are **silent-drift risks** that ship broken if you forget them:
    - `src/keboola_agent_cli/commands/context.py` (`GROUP_NOTES` and the tips. The command lists of `AGENT_CONTEXT` are generated by `make cli-manifest` and CI-checked)
    - `CLAUDE.md` `## All CLI Commands` section (this file)
    - `plugins/kbagent/agents/keboola-expert.md` -- **highest risk** (Rule 6 VERSION GATE, tool selection matrix, inline gotchas)
    - `plugins/kbagent/skills/kbagent/SKILL.md` -- description triggers and workflow links (the auto-generated table is CI-checked, the rest is not)
    - `plugins/kbagent/skills/kbagent/references/commands-reference.md`
    - `plugins/kbagent/skills/kbagent/references/gotchas.md` (every new gotcha **MUST** be tagged with a version -- `(since v0.90.1)` in a feature PR, replaced with the real `(since vX.Y.Z)` by the release PR; the *replacement* is now CI-enforced on any version-raising PR, the *tagging* still is not)
    - `plugins/kbagent/skills/kbagent/references/<topic>-workflow.md` (e.g. `semantic-layer-workflow.md`, `workspace-workflow.md`, `sync-workflow.md`)

    Forgetting any of these does not fail tests or lint -- it ships an AI agent that quietly recommends commands that do not exist on the user's installed kbagent version, or refuses commands that do. Treat the change as **not done** until every applicable file has been updated.

18. **Session-sentinel guards are CI-enforced.** `make check-sentinel-guards`
    (in `make check`) rejects three kinds of drift: a `config.json` credential
    write that is not sentinel-aware, a `BaseHttpClient` subclass that neither
    declares `SESSION_AUTH_FEATURE` nor is recorded as bearer-capable, and a
    `require_static_token` guard missing from `SESSION_UNSUPPORTED_FEATURES`
    (`services/_auth_registration.py`) -- the tuple `auth login` /
    `auth register-projects` disclose and every doc surface defers to. Run
    `python scripts/check_sentinel_guards.py --list` to see the inventory.

19. **Only `effective_branch.resolve_branch()` applies the active branch.**
    Commands and services get the branch ID from it and never read
    `ProjectConfig.active_branch_id` themselves: the function records the
    project and branch, and `OutputFormatter` reports them (a `Target:` line
    on stderr, `targets` in the `--json` envelope, also for `--dry-run`).
    `tests/test_effective_branch.py` fails on a new direct read. A read that
    only shows or manages the active branch must be on its list, with a reason.

20. **Services receive project aliases, never project IDs.** `--project`
    (and `project use`, `KBAGENT_PROJECT`, serve's `{project}` / `?project=`)
    also takes a project ID; the root command group
    (`commands/_project_ref.py`) translates it to the alias before the command
    runs. A new command gets this without extra code. A new command whose
    `--project` is not a registry lookup (an offline filter like `lineage
    show`, the only entry now) must be added to `NO_LOOKUP_COMMANDS` there, and an option with another name that takes an existing alias (like
    `config clone --target-project`) to `ALIAS_OPTIONS`.
    `tests/test_project_ref.py` fails on a new option whose flag contains
    `project`, `alias` or `stack` until it is in `ALIAS_OPTIONS` or in the
    test's `NOT_AN_ALIAS` list; an option with any other name (like
    `sync clone --target`) needs that decision by hand.
    A command that takes one project declares
    `project: str = typer.Option(None, "--project", "-p", ...)`, never a
    required `--project`: `LeafCommand.invoke` fills an omitted value from the
    T1 chain before the body runs (`use_active_project`, spec T17, blocking
    rule `target.project-not-required`), for writes and deletes too. A command
    that decides in its body what an omitted `--project` means (`flow schema`,
    `project invite`) goes into `OWN_PROJECT_DEFAULT_COMMANDS`; a command with
    an all-projects option resolves its projects in its body. The plugin tells
    agents to pass `--project` on every command anyway.

21. **The CLI interface spec is binding.** Every change to the command-line interface or the `kbagent serve` REST API follows [`docs/cli-interface-spec.md`](docs/cli-interface-spec.md); `make cli-spec-check` enforces the rules that a machine can check.

22. **Every PR that can change the interface has `## Interface changes` in its description** ([spec C10](docs/cli-interface-spec.md#C10)).
    Start the section with `make pr-interface-skeleton`, which lists the commands, options, error codes, routes and environment variables that the branch changes.
    For each item, say what changed, the spec rules, additive or breaking (C1, with `BREAKING` and C3 or C4), and the R1 class of a command that is not `read`.
    The assessment names the existing commands and options that you compared the change with, and says that it matches them or why it differs.
    Run `make pr-interface-check BODY=body.md` before `gh pr create`.
    The workflow `.github/workflows/pr-description.yml` runs the same check on every PR and again after each edit of the description.

## Claude Code Plugin

The plugin lives here in `plugins/kbagent/` and is **published through `keboola/ai-kit`**. It exposes: a CLI (`kbagent`), six skills (`chief-of-staff`, `change`, `kbagent`, `kbagent-cicd-migration`, `kbagent-promotion-pipeline`, `kbagent-bigquery-repartition`), three slash commands (`/kbagent:setup`, `/keboola`, `/kbagent:review`), and two specialist subagents (`keboola-expert`, `kbagent-pr-reviewer`). All are namespaced under `kbagent:`. `/kbagent:setup` is the documented one-command first-run path (install CLI -> connect project -> `doctor`); it runs in the main context and spawns no subagent.

**Source here, publication there.** The source stays in this repo because four CI gates validate it against the live command tree (`make skill-gen` / `make skill-check`, `scripts/sync_version.py`, `scripts/check_command_sync.py`, `make version-check`) -- none of which exist in ai-kit. What ai-kit owns is the *catalogue*: its `keboola-claude-kit` marketplace carries an external `git-subdir` entry pointing at `plugins/kbagent` in this repo, pinned to a release tag. Keboola has ONE Claude Code marketplace, and it is not this one.

**Install path users are told to use:**
```
/plugin marketplace add keboola/ai-kit
/plugin install kbagent@keboola-claude-kit
/kbagent:setup
```

**The sync mechanism** is the `ai-kit-marketplace` job in `.github/workflows/release-kbagent.yml`: on every stable tag it rewrites the kbagent entry's `version` + `source.ref` in ai-kit and opens a PR there (a PR, not a push -- ai-kit's evals must see it). It needs `secrets.AI_KIT_TOKEN` in the `release` environment. No-op safe: an entry already at this version opens nothing.

**`.claude-plugin/marketplace.json` in this repo is a DEPRECATED SHIM.** Do not delete it and do not remove its `kbagent` entry: existing installs from `keboola-agent-cli` resolve updates through it, and `scripts/sync_version.py` + `make version-check` still keep its `version` in lock-step with `pyproject.toml`. Its entry `description` carries the migration notice users see in `/plugin` listings. Plan: keep for ~3 releases, then drop the entry and leave a `renames` tombstone. `renames` cannot redirect across marketplaces, so the migration is necessarily a manual two-line user action -- which is why the notice lives in the description. Its relative `source` follows the default branch, so it must be pinned to the last 0.x tag before 1.x documents reach `main` (`CONTRIBUTING.md` > "Releasing a new major version"); for a 1.x version `scripts/sync_version.py` refuses an unpinned shim and never changes the version of a pinned one.

**Update rules** -- see `CONTRIBUTING.md` > "Documentation changes (mandatory!)", "Plugin synchronization map", and "Releasing a new version" for the binding checklists. Coding convention #17 above is the short version. Do **not** maintain a parallel update list here -- it always drifts.

**Structure:**
```
.claude-plugin/marketplace.json                        # DEPRECATED shim marketplace (kept so old installs keep updating)
plugins/kbagent/
  .claude-plugin/
    plugin.json                                        # Plugin manifest (auto-synced from pyproject.toml)
    CLAUDE.md                                          # Operational guidance for Claude Code main agents
  agents/
    keboola-expert.md                                  # Specialist subagent system prompt (HIGHEST silent-drift risk)
    kbagent-pr-reviewer.md                             # Read-only PR-review subagent system prompt
  commands/
    setup.md                                           # /kbagent:setup slash command (one-command first-run setup)
    keboola.md                                         # /keboola slash command
    review.md                                          # /kbagent:review slash command
  skills/
    kbagent/
      SKILL.md                                         # Trigger rules + auto-generated decision table
      references/
        commands-reference.md                          # Per-command notes (hand-maintained)
        gotchas.md                                     # Response parsing + (since vX.Y.Z) behavior log
        <topic>-workflow.md                            # One file per workflow (workspace, branch, sync, ...)
    kbagent-cicd-migration/                            # CI/CD migration skill
    chief-of-staff/                                # Read-only executive brief
    change/                                        # Reviewed change skill
    kbagent-promotion-pipeline/                        # Promotion-pipeline skill
    kbagent-bigquery-repartition/                          # BigQuery partition/cluster conversion skill (runbook)
```

`SKILL.md` instructs Claude to run `kbagent context` as its first step, which dynamically loads the full CLI documentation. That keeps command *signatures* in sync automatically -- but it does **not** save the agent's tool-selection matrix, the gotchas log, or the version-gate examples in `keboola-expert.md`. Those are static and must be updated by hand whenever the CLI changes.

## All CLI Commands

> **Hand-maintained, no CI freshness check.** When you add/remove/rename a
> command, you must edit this section AND the other silent-drift surfaces
> listed in convention #17 above. See `CONTRIBUTING.md` >
> "Plugin synchronization map" for the full list.

```
# Global options: --json, --verbose, --no-color, --config-dir, --conversation-id, --deny-writes, --deny-destructive, --allow-env-manage-token
# Short flags (#791, spec A2): one short flag per long option, on every option of that long name:
#   -p --project, -n --name, -t --type, -L --limit, -o --output, -e --email, -d --directory, -y --yes,
#   ... (SHORT_FLAGS in scripts/check_cli_spec.py; blocking rules args.short-flag-one-meaning and
#   args.short-flag-on-every-option). A long name outside the registry has no short flag. Removed in 1.0.0:
#   -c, -r, and -d/-f/-l/-m/-n/-v where they meant another option. Version gate lives in gotchas.md.
# Environment variables (CLI-50, spec EV1): every variable kbagent reads is in ENV_VARS in
#   src/keboola_agent_cli/env_vars.py (name, purpose, secret, added in, option); a new read needs an
#   entry there (blocking rule env.registry-complete). An option that a variable sets declares it with
#   envvar= (--config-dir: KBAGENT_CONFIG_DIR, --conversation-id: KBAGENT_CONVERSATION_ID, ...), so
#   --help names it; precedence stays flag > variable > saved choice > default.
# Root command class (CLI-44, #791; root_command.py): --json/-j, --deny-writes and --deny-destructive are
#   also accepted after the subcommand (hidden copies on every group and command, argv not rewritten);
#   -h = --help. Under --json every exit writes one JSON document: a malformed command line or a bare
#   group is USAGE_ERROR (exit 2, help on stderr), a bad option value (Click's BadParameter, also from a
#   command body) INVALID_ARGUMENT (exit 2), a crash INTERNAL_ERROR (exit 1). A bare group exits 2 with
#   its help on stderr in human mode too. Success envelope adds schema_version ("1.0") and exit_code;
#   error envelope adds schema_version only. A site that exits non-zero after formatter.output() passes
#   exit_code= (blocking rule output.ok-then-exit-declares-exit-code). A single-value option given twice
#   is USAGE_ERROR on write/destructive/admin commands, a REPEATED_OPTION warnings[] entry on reads.
#   Version gate in gotchas.md.
# Confirmations (CLI-46, spec S4): the safety prompts go through `_confirm_or_abort` in commands/_helpers.py
#   (also the preview-then-confirm of `org setup` and `project refresh`). --yes and --json skip it. On a
#   terminal it asks on stderr. In human mode without a terminal (stdin or stderr not a TTY) it refuses with
#   CONFIRMATION_REQUIRED, exit 2, naming --yes -- a piped "y" no longer confirms. Not through the helper:
#   the non-safety questions of `init` and of the `auth login` / `auth register-projects` project picker;
#   the `workspace load` size guard (asks on a terminal only, refuses without one); and the service guards
#   of `semantic-layer add metric` / `edit metric` (VALIDATION_ERROR without a terminal, and they still ask
#   on a terminal under --json). `branch delete` and `workspace delete` now ask too, and take --yes and a read-only --dry-run
#   (REST: `dry_run` query parameter, no prompt). Deprecated flags (spec C3) are hidden options from
#   `deprecated_option()` with a `DEPRECATIONS` entry. They add a DEPRECATED warning (`replacement`,
#   `remove_after`). None exists now. 1.0.0 removed every old form (#791): `stream delete --force` (use
#   --yes), `semantic-layer import --yes`/-y (no effect), `project add/create --project`/-p (use --alias),
#   `project refresh --all` (use --all-projects), `--id` on merge-request, agent and
#   semantic-layer reference-data get/delete commands, `branch merge`, `semantic-layer scope
#   request-delete` (use request-cancel), the positional SOURCE_ID of `stream detail/delete`
#   (use --source-id), the positional TASK_ID / RUN_ID of `agent` commands (use --task-id /
#   --run-id), `storage describe-batch --from-file` and
#   `project invite --from-csv` (use --file), `storage create-table --not-null` (use
#   --not-null-column), the plural list options (spec A4) and the old file-input options (spec
#   I1/I2/I6; both in "Input forms" below). Each keeps a `DEPRECATIONS` entry with removed_in="1.0.0".
#   `removed_form()` (an option) and `removed_argument()` (a positional, key "<path> METAVAR")
#   look it up, and LeafCommand/CommandGroup in root_command.py put its message into the
#   USAGE_ERROR (exit 2), so the error names the replacement. Version gate lives in gotchas.md.
# --conversation-id ID (#716): sets the X-Conversation-ID observability header for the
#   invocation; equivalent to KBAGENT_CONVERSATION_ID and takes precedence over it. Exists because an
#   agent harness does not persist shell state between tool calls, so the documented one-time `export`
#   was unsatisfiable -- and re-prepending `export ...` to every command stops it matching a
#   `Bash(kbagent ...)` permission allow-rule, so every call fell through to the safety classifier.
#   For a whole session, set the env var in the harness's own env block instead (Claude Code:
#   settings.json -> env). Neither set = header omitted, as before. Version gate for this entry
#   lives in gotchas.md -- a `(since vNEXT)` tag cannot be written on these `# ` comment lines,
#   because check_version_gates.py parses them as ATX markdown headings (where a `vNEXT` is fatal).
# --project (CLI-22) takes a registered alias OR a project ID. An alias wins; an ID registered under
#   several aliases is CONFIG_ERROR (exit 5) listing them, unless all are on one stack and exactly one is a
#   session alias. Same for KBAGENT_PROJECT, `project use`, `config clone --target-project`,
#   `sync clone --target`, the `semantic-layer promote/diff` project options, `auth * --stack`, and
#   serve's {project} / ?project= / ?stack= (path and query only, not request bodies). Not for
#   `project add --alias` / `project create --alias` (new alias) or `lineage show` (offline filter). Version gate in
#   gotchas.md.
# Headless / token-only (0.50.0+): export KBAGENT_PROJECT_FROM_ENV=1 + KBC_TOKEN + KBC_STORAGE_API_URL to synthesize an in-memory `__env__` project (no `project add`, no config.json on disk; token never persisted). Use `--project __env__`. Same env setup also powers `kbagent serve`.

kbagent auth login [--stack URL|alias] [--device-code] [--register-projects] [--no-open]
# auth login (CLI-50): notices, the device panel, hints and the picker question go to stderr in
#   every mode; the result stays on stdout. The browser opens as before, also under --json and
#   without a terminal (the auth login exception to spec HO5); --no-open uses the device flow and
#   opens nothing. Version gate lives in gotchas.md.
kbagent auth login-password --email EMAIL (--password PASSWORD | --password-stdin) [--totp-secret SECRET] [--stack URL|alias] [--register-projects]
kbagent auth status [--stack URL|alias]
kbagent auth logout [--stack URL|alias] [--remove-projects] [--yes]
kbagent auth register-projects [--stack URL|alias] [--all] [--project-id ID ...] [--alias ID=ALIAS ...] [--yes]
# auth stack (CLI-32): without --stack every auth command (and serve's /auth/* without ?stack=) takes the
#   stack of KBAGENT_PROJECT > active project > sole registered project > CONFIG_ERROR naming --stack,
#   KBAGENT_PROJECT and `project use`. Before, only the active project. With --stack given,
#   KBAGENT_PROJECT is not read. A KBAGENT_PROJECT that names no registered project is CONFIG_ERROR in
#   status/logout and is skipped with a `warnings` entry in login/login-password/register-projects.
#   Version gate lives in gotchas.md.
# auth login-password (0.84.0+): the deliberate unattended exception to auth login's "needs a human at
#   a browser" rule -- email + password (+ TOTP if the account has MFA) grant, no browser, safe to run
#   from a CI secret-backed workflow step. Prefer --password-stdin (or KBC_LOGIN_PASSWORD) over
#   --password -- a value on the command line lands in shell history and process listings;
#   --password/--password-stdin are mutually exclusive (ConfigError if both given).
#   --email/--password/--totp-secret also read from
#   KBC_LOGIN_EMAIL/KBC_LOGIN_PASSWORD/KBC_LOGIN_TOTP_SECRET env vars (mirroring KBC_TOKEN's convention),
#   so a workflow can set them once in a step's env: block. --totp-secret is the base32 TOTP SEED (not
#   a 6-digit code) -- kbagent computes the current code itself (auth/totp.py, stdlib-only RFC 6238),
#   so no human ever types a live code. Only the TOTP factor is resolvable this way; a WebAuthn/passkey-
#   only account gets AUTH_MFA_INVALID and must use `auth login` (needs a browser) instead. Stores the
#   session in auth.json exactly like `auth login` does -- same auth-mode, same "session" column in
#   `project list`, same downstream command support. Storing an account's password (and TOTP seed) as
#   CI secrets is a bigger blast radius than a single scoped project token: use a dedicated,
#   least-privileged service account, never a real human's own credentials. New error code:
#   AUTH_MFA_INVALID.
# auth (since 0.80.0): browser-based login -- PKCE authorization-code by default (falls back to the
#   RFC 8628 device flow ONLY on a pre-exchange failure: no loopback browser, callback timeout, or an
#   SSH/container/WSL heuristic; --device-code forces it). APPROVAL REQUIRES A HUMAN AT A BROWSER,
#   but driving the command does not: in an ATTENDED session an agent MAY run
#   `auth login --device-code` in a BACKGROUND shell, relay the verification URL + user code it prints
#   before polling starts, and confirm with `auth status` (exit 0 = signed in, exit 3 = not yet). Never
#   in a foreground tool shell (~120s timeout kills the flow mid-flight), never from an unattended task
#   (nobody can approve), never blind-retry without checking `auth status` first (orphans a session);
#   use `auth login-password` or a static Storage token for CI/headless instead. Issues a
#   USER-scoped "programmatic session" (kbc_at_* access token + kbc_rt_* refresh token) stored in
#   auth.json (0600), a sibling of config.json -- config.json's schema and CURRENT_CONFIG_VERSION are
#   unchanged. --register-projects writes each accessible project into config.json with the sentinel
#   token `kbc-session://{project_id}`. A session now works with nearly every command -- the Storage
#   and Manage client paths plus (added by CLI-13) the Scheduler (flow schedule / schedule-remove),
#   Data Streams (stream), Data Science (data-app), the semantic-layer group, the AI Service, and
#   Storage bucket sharing (sharing share / unshare). `serve` reaches them too, because it delegates to
#   the same already-guarded services (see server/dependencies.py). Only three features still fail fast
#   on a sentinel-token project (AUTH_NOT_SUPPORTED_ON_STACK) naming the static-token fallback: the
#   authoritative list is SESSION_UNSUPPORTED_FEATURES in services/_auth_registration.py, shipped to
#   callers as `session_unsupported_features` in --json -- do not re-derive it by hand. `dev-portal` is NOT on it
#   (it authenticates with its own identity, never a project token). Over `serve`, a session that
#   expires at runtime answers HTTP 401 with
#   error_code SESSION_EXPIRED -- a browser login only completes on the host. Serving session projects
#   means whoever holds KBAGENT_SERVE_TOKEN acts as the signed-in USER; see docs/web-server.md.
#   New error codes: AUTH_NOT_SUPPORTED_ON_STACK, AUTH_FLOW_TIMEOUT, AUTH_FLOW_DENIED, AUTH_FLOW_EXPIRED,
#   AUTH_BROWSER_UNAVAILABLE, AUTH_STATE_MISMATCH, SESSION_EXPIRED, SESSION_NOT_FOUND.
# `auth register-projects` (0.80.0+): fixes the usability gap where nothing was registered unless
#   --register-projects was passed at login, and where the alias offered was a slug of the project
#   NAME (never the numeric id; the id itself resolves as `--project` once registered, CLI-22). Lists every project the session
#   can access with a collision-free suggested alias, then lets the caller pick which to register.
#   --all selects every candidate; --project-id ID (repeatable) selects specific ones (unknown id ->
#   ConfigError); omitting both runs an interactive arrow-key + spacebar checkbox picker (every
#   not-yet-registered project preselected, [a] toggles all, [enter] accepts) followed by a single
#   "Edit aliases?" confirm (default No) that opens the old per-project alias prompt only if opted
#   into -- each row already shows its suggested alias. On a piped stdin or a terminal without real
#   interactive capabilities, it falls back to the original numbers/ranges/'all'/'none' typed prompt.
#   In a non-TTY or --json context with neither --all nor --project-id, it fails fast telling the
#   caller to pass --all or --project-id. --alias ID=ALIAS (repeatable) overrides the
#   suggested alias in every mode. --yes skips only the picker's final confirmation. Never overwrites
#   an existing alias: same project+stack already registered -> status "exists" (no-op); alias taken by
#   something else -> status "skipped" with a rename hint. `auth login` (no --register-projects) also
#   offers this same picker interactively right after a successful login when stdout is a TTY and
#   --json was not used; otherwise it just prints the `auth register-projects` hint. Same picker fix
#   applies retroactively to `auth login --register-projects` (now suffixes on an alias collision
#   instead of silently skipping the second project). See docs/programmatic-auth-login-plan.md
#   section 4.5 for the full design.
# `auth` over `kbagent serve` (since v0.90.1): `register-projects` / `status` / the project-candidate
#   listing get a `server/routers/auth.py` counterpart -- `POST /auth/register-projects`,
#   `GET /auth/status`, `GET /auth/projects` (the interactive picker's data source; no CLI leaf
#   command of its own). `login` / `login-password` / `logout` deliberately have NO endpoint -- a
#   browser login only completes on the host, a password grant must never sit behind the serve
#   bearer token, and revoking the session is a host-operator action, not a remote one. `/auth/*`
#   is also the FIRST router to enforce the `permissions` policy: every route declares
#   `Depends(require_permission(...))`, so a denial answers HTTP 403 `PERMISSION_DENIED` over REST
#   exactly as on the CLI. Every other route is checked too since #655 (see `permissions` below).
#   The policy comes from the config dir `serve` RESOLVES (its own `--config-dir`, then -- since
#   0.91.0, #679 -- an explicit root `kbagent --config-dir`, then KBAGENT_CONFIG_DIR, then the
#   local/global chain) plus the session flags of the invocation. On 0.90.1 the root-level
#   `--config-dir` was IGNORED here, so a policy stored beside the projects the caller named was
#   silently not the one enforced; on that version pass --config-dir to `serve` itself.
#   Reachable ways to enforce: a persisted narrow policy
#   (`kbagent permissions set --mode allow --deny auth.register-projects`, needs a real
#   terminal for the confirmation code), or `--mode deny` with `serve` (and the reads you want) in
#   the allow list. `kbagent --deny-writes serve` does NOT work: `serve` is admin-class and
#   `--deny-writes` appends `cli:write`, which spans write+destructive+admin, so the CLI callback
#   blocks the `serve` command itself (exit 6) and no server ever starts. `--deny-destructive`
#   starts the server and blocks every destructive route (none of them under `/auth/*`).
#   See docs/web-server.md.

kbagent project create --url URL [--alias ALIAS] [--name NAME] [--backend snowflake|bigquery] [--sync-backend-init]
# project create (since 0.95.0, DMD-1940): the ONLY kbagent command that works from nothing --
#   no account, no token, no `auth login`. POSTs the unauthenticated provisioning endpoint
#   (`/manage/programmatic-projects`, gated by the `agent-provisioning` stack feature
#   / `STACK_FEATURES__AGENT_PROVISIONING`, off on most stacks -- the COMMAND is always
#   registered, so `--help` proves nothing about the stack; without the feature the stack 404s
#   and this exits 5 (1 before 1.0.0) with AUTH_NOT_SUPPORTED_ON_STACK, naming the flag and the browser path),
#   stores the returned project-pinned session in auth.json, and registers the project in
#   config.json under the `kbc-session://` sentinel -- becoming the default project when nothing
#   else was registered. THE PROJECT IT CREATES IS OWNED BY NOBODY: the result's `confirm_url` is a
#   single-use, days-limited link a human must open and sign in at to take ownership; relay it
#   verbatim. `auth status` re-prints it as `agent_confirm_url` while it is pending, so losing the
#   terminal is recoverable -- losing the claim window is not. Confirming REVOKES this session, so
#   the documented next step is `kbagent auth login --stack URL`; the alias survives it (the
#   sentinel keys on project id + stack, never on the session). Refuses with exit 5 when a session
#   for that stack already exists -- auth.json holds one session per stack, and whoever has one has
#   an account and should create the project in the UI. `--backend` omitted keeps the stack
#   maintainer's own default; `--sync-backend-init` waits for backend init instead of the async
#   default (which warns that the first Storage command may fail until it lands). The provisioning
#   POST is never auto-retried on 5xx/429 -- it is not idempotent, and each success creates an
#   organization, a billable project and a credit grant. A timeout is classified rather than
#   lumped together: a connect timeout never reached the stack (retryable), a READ timeout was
#   delivered and may have succeeded (retryable:false, message says not to repeat -- check
#   `auth status`, whose stored session + claim link is the evidence). `--sync-backend-init`
#   raises that call's read timeout to 300s, which can outlast an agent's foreground shell.
# project add/edit: the primary way to connect a project is `auth login --stack URL
#   --register-projects` (PKCE browser login, no token to paste). The token options of `project add` /
#   `project edit` are the LEGACY path, grouped in the "Legacy" help panel: they still work without
#   --legacy-token but print a LEGACY_TOKEN_DEPRECATED warning (stderr / warnings[] in --json); a future
#   release will require --legacy-token (or KBAGENT_LEGACY_TOKEN=1) for token input. Version gate in gotchas.md.
kbagent project add --alias NAME --url URL [--legacy-token] [--token-stdin | --token-file PATH [--keep-token-file] | --token-env NAME | --token TOKEN]
kbagent project list
kbagent project remove [--project NAME] [--dry-run] [--yes]
kbagent project edit [--project NAME] [--url URL] [--legacy-token] [--token-stdin | --token-file PATH [--keep-token-file] | --token-env NAME | --token TOKEN] [--new-alias NEW] [--dry-run]
kbagent project status [--project NAME | --all-projects]
kbagent project refresh [--project ALIAS] [--dry-run] [--force] [--yes] [--token-description DESC] [--token-expires-in N]
kbagent project refresh --all-projects [--dry-run] [--force] [--yes] [--token-description DESC] [--token-expires-in N]
# project refresh (#955): in a local .kbagent/ (config dir not the global one, compared by resolved
#   path; also with --config-dir / KBAGENT_CONFIG_DIR) a project whose token is INVALID_TOKEN first takes
#   the one distinct verified token the global config holds for the same project_id + normalized stack
#   (projects_adopted: alias, project_id, project_name, global_alias, action; never a token). A transient
#   check error, --force, several global tokens or a failed verify mint as before. A global token is
#   taken only when it is a master token or has all five rights a minted token gets (canManageBuckets,
#   canReadAllFileUploads, canReadAllProjectEvents, canManageDevBranches, canManageTokens); a weaker one
#   is minted for, entry key global_token_not_used {global_alias, reason: scoped}. Two phases: check and
#   plan, then the Manage token (lazy provider manage_token_if_available, once, only when minting, before
#   any write; a provider exception = nothing written; None = adoptions written, every mint is a
#   projects_failed MANAGE_TOKEN_REQUIRED entry, exit 1), then writes. An adoption is written only if the
#   alias is unchanged since the plan (else projects_failed, CONFIG_ERROR). The global config is never
#   written. org setup --refresh and POST /org/refresh do not consult it. Version gate lives in gotchas.md.
kbagent project description-get [--project NAME]
kbagent project description-set [--project NAME] (--description STR | --description-file PATH)
kbagent project use ALIAS
kbagent project current
# Active project (CLI-32): `project remove` (and DELETE /projects/{alias}, bulk-delete, `auth logout
#   --remove-projects`) CLEARS the active project instead of moving it to the next alias; `init --project`
#   that leaves it out clears it too. Results carry `active_project_cleared` / `active_project_set`
#   (project use/add, org setup, auth registration, project create). `project current` adds
#   `resolved_alias` + `resolved_source` (env|active_project|sole|none). In 1.0.0 the `source` value
#   `pin` of `project use` / `project current` is `active_project`. Version gate lives in gotchas.md.
kbagent project info [--project NAME]
kbagent project invite [--project ALIAS] --email EMAIL --role admin|guest|readOnly|share [--reason TEXT] [--dry-run]
kbagent project invite --file FILE [--default-role ROLE] [--workers N] [--dry-run]
kbagent project member-list [--project ALIAS] [--include-pending]
kbagent project invitation-list [--project ALIAS]
kbagent project invitation-cancel [--project ALIAS] --email EMAIL [--invitation-id ID] [--dry-run] [--yes]
kbagent project member-remove [--project ALIAS] --email EMAIL [--yes]
kbagent project member-set-role [--project ALIAS] --email EMAIL --role admin|guest|readOnly|share [--dry-run]

kbagent config list [--project NAME | --all-projects] [--component-type TYPE] [--component-id ID] [--branch ID] [--include-rows]
kbagent config detail [--project NAME] [--project NAME ...] --component-id ID [--config-id ID] [--branch ID] [--with-state]
kbagent config search --query PATTERN [--project NAME | --all-projects] [--component-type TYPE] [--ignore-case] [--regex] [--branch ID]
kbagent config update [--project NAME] --component-id ID --config-id ID [--name N] [--description D] [--configuration JSON | --configuration-file PATH] [--set PATH=VALUE ...] [--merge] [--change-description TEXT] [--dry-run] [--branch ID] [--allow-plaintext-on-encrypt-failure] [--direct (--reason TEXT | --reason-file PATH)]
kbagent config set-default-bucket [--project NAME] --component-id ID --config-id ID (--bucket BUCKET_ID | --clear) [--dry-run] [--branch ID]
# set-default-bucket / state-set (since 1.2.0, spec R6): `status` is "updated" after a write, or
#   "unchanged" when the value or state already matches (no write, exit 0). The older boolean
#   `changed` stays for compatibility; read `status`.
kbagent config rename [--project NAME] --component-id ID --config-id ID --name "New Name" [--branch ID] [--directory DIR]
kbagent config delete [--project NAME] --component-id ID --config-id ID [--branch ID] [--dry-run]
kbagent config restore [--project NAME] --component-id ID --config-id ID [--branch ID]
kbagent config trash-list [--project NAME] [--component-id ID] [--branch ID]
# config new --push / update / clone on keboola.flow: the body (after --set / merge) gets the semantic
#   checks of flow new/update (services/_flow_config_check.py, no schema fetch) -> INVALID_FLOW_DEFINITION,
#   exit 1, nothing written, dry run too; every written body is checked ({} too); not checked: config new
#   without --configuration (empty flow), a metadata-only update, clone without --set; config new
#   --no-validate skips it. config update / row-update --merge '{}' merge nothing (was: an empty full
#   replace). sync push is not covered. Version gate in gotchas.md.
# config delete (0.89.0+ safety): SOFT delete into the Storage trash, with a locate-first guard.
#   The raw API purges PERMANENTLY when DELETE hits a config already in the trash -- the classic
#   agent retry after a timeout. kbagent now looks the config up first: live -> trash it;
#   already trashed -> status "already_in_trash", exit 0, NO second DELETE ever sent; absent
#   from both -> NOT_FOUND. Undo with `config restore`; browse candidates with `config
#   trash-list`. Before 0.89.0 the second delete destroyed the config permanently. CLAUDE.md
#   did not list `config delete` at all until 0.89.0 (silent drift) -- the command itself has
#   existed for a long time.
kbagent config variables-set [--project NAME] --component-id ID --config-id ID --var KEY=VALUE [--var ...] [--replace] [--variables-id ID] [--values-id ID] [--branch ID] [--dry-run]
kbagent config variables-get [--project NAME] --component-id ID --config-id ID [--branch ID]
kbagent config variables-clear [--project NAME] --component-id ID --config-id ID [--branch ID] [--yes]
kbagent config metadata-list [--project NAME] --component-id ID --config-id ID [--branch ID]
kbagent config get-metadata [--project NAME] --component-id ID --config-id ID --key KEY [--branch ID]
kbagent config set-metadata [--project NAME] --component-id ID --config-id ID --key KEY --value VALUE [--branch ID]
kbagent config delete-metadata [--project NAME] --component-id ID --config-id ID --metadata-id ID [--branch ID] [--yes]
kbagent config set-folder [--project NAME] --component-id ID --config-id ID --name FOLDER [--branch ID]
# set-folder (DMD-2348): writes the configuration's `folder` field (PUT, no new version); empty
#   --name clears it. kbagent no longer reads or writes the KBC.configuration.folderName metadata key:
#   `config list` and `sync pull` read `folder` from the listing they already fetch (no extra
#   search/component-configurations call), `sync push` / `sync clone` send it on the create POST.
#   The sync manifest still stores the folder under that key name. The set-folder JSON has
#   `folder` and `configuration` (the PUT response subset {id, name, folder}). The metadata-era
#   keys `key`, `value` and `result` are removed in 1.0.0.
#   Needs keboola/connection DMD-2347 on the stack: without it set-folder fails FEATURE_NOT_ENABLED
#   (exit 5) and push/clone add a `folder_not_supported` warnings[] entry. No metadata fallback.
#   Version gate in gotchas.md.
kbagent config row-create [--project NAME] --component-id ID --config-id ID --name ROW_NAME [--description D] [--configuration JSON | --configuration-file PATH] [--is-disabled] [--branch ID] [--allow-plaintext-on-encrypt-failure]
kbagent config row-update [--project NAME] --component-id ID --config-id ID --row-id ID [--name N] [--description D] [--configuration JSON | --configuration-file PATH] [--change-description TEXT] [--is-disabled | --is-enabled] [--branch ID] [--allow-plaintext-on-encrypt-failure]
kbagent config row-delete [--project NAME] --component-id ID --config-id ID --row-id ID [--branch ID] [--yes]
kbagent config oauth-url [--project NAME] --component-id ID --config-id ID [--redirect-url URL] [--no-open]
# oauth-url: opens the link in the default browser (interactive human mode only; never with
#   --json, over SSH, in a container or in WSL without wslview); --no-open only prints it.
#   Version gate in gotchas.md.
kbagent config state-get [--project NAME] --component-id ID --config-id ID [--row-id ID] [--branch ID]
kbagent config state-set [--project NAME] --component-id ID --config-id ID [--row-id ID] (--state JSON | --state-file PATH) [--branch ID] [--dry-run] [--yes]
# state-get/state-set (0.84.2+, #593): read/write a config's runtime state via the dedicated
#   PUT .../state endpoint -- closes the gap where `config update --set 'state...'` looked
#   successful but silently wrote to configuration.state.* instead (runtime state untouched).
#   Since 0.84.2, `config update --set` / `config row-update --set` REJECT (exit 2) any path
#   whose first segment is a top-level API field (state, rows, name, description, id, version,
#   currentVersion, changeDescription, created, creatorToken, isDeleted, isDisabled) -- use
#   state-set / --name / --description / row-update --is-disabled instead, or --configuration
#   for a genuine configuration.<prefix> key.
kbagent config clone [--project P] --component-id ID --config-id ID --name NAME [--target-project P2] [--description D] [--set PATH=VALUE ...] [--secret PATH=VALUE ...] [--branch ID] [--target-branch ID] [--dry-run] [--allow-plaintext-on-encrypt-failure]
# clone (0.84.2+, #587): duplicates a configuration WHOLE. Hand-rebuilding a body from `config
#   detail` drops siblings of `parameters` (`runtime`, `storage`, `authorization`) silently -- a
#   lost `runtime.parallelism` makes Keboola fall back to parallelism 1 (a 65-row writer then ran
#   sequentially, 140 min instead of ~60-90, with nothing reported).
#   SAME project (default): server-side copy (`POST .../configs/{id}/versions/{v}/create`) --
#   rows AND `KBC::` values come along (verified live). `--set` edits are applied as a follow-up
#   update on the copy, so an override can never be why a key went missing.
#   CROSS project (`--target-project`): reassembled client-side, rows recreated one by one.
#   Encrypted values CANNOT travel (ciphertext is project-scoped), so the clone is REFUSED,
#   listing every path, until each is re-supplied via `--secret PATH=VALUE`; those are encrypted
#   in the TARGET project on write. `--dry-run` reports the paths instead of refusing -- that is
#   how you discover what to gather. Storage bucket/table IDs are copied VERBATIM, never remapped
#   (`sync clone` is the command that remaps).

# Target selection (CLI-45, spec T1/T2/T6/T12/E4): the 20 fan-out reads (search, billing credits, component
#   list, config list/search, data-app list, job list, storage buckets/tables, sharing list/edges, flow list,
#   schedule list/find, notification list, branch list, workspace list, project status, sync pull/diff) use the active
#   project when --project is omitted (KBAGENT_PROJECT > `project use` > sole project > CONFIG_ERROR, exit 5,
#   commands/_all_projects.fanout_projects). --all-projects reads all registered projects (with --project:
#   USAGE_ERROR, exit 2). A read in which a project failed exits 1 after the full payload (finish_fanout,
#   PAYG_NOT_AVAILABLE counts as read; headline `Success: N project(s) read.`). No registered project = exit 5.
#   Every `targets` record has `project_source`
#   (explicit|env|active_project|sole|all). effective_branch.record_project records it, called by the --project
#   option callback, resolve_pinned_alias, resolve_projects and fanout_projects. A project without a branch record
#   gets one record with branch_source "none". A destructive or admin command under --json whose project or branch
#   is the active choice adds a TARGET_FROM_ACTIVE_CHOICE warnings[] entry (OutputFormatter, category set by
#   root_command.LeafCommand). REST list routes follow the same chain since CLI-49. --json envelopes have an optional top-level
#   `warnings` list ({code, message, ...}), not the same as `data.warnings`. Version gate in gotchas.md.
kbagent search QUERY [--project NAME | --all-projects] [--type table|bucket|config|flow|data-app|transformation] [--search-type textual|config-based] [--regex] [--scope PATH ...] [--limit N]
# --regex (0.67.0+): opt-in regex mode (mode=regex). Case-insensitive whole-term match on ENTITY NAMES
#   only ('report' != 'monthly_report'; use '.*report.*'). Textual only -- error with --search-type
#   config-based. Regex does NOT match column names, so matched_columns is always empty under --regex.
#   In textual mode, table results matched via a column name carry matched_columns (JSON) / a
#   "Matched columns" table column.
# BOTH modes match case-insensitively (config-based was case-sensitive until #569, which made
#   "is this referenced anywhere" miss a table spelled DCFAmount in one config and DCFAMOUNT in
#   another). `kbagent config search --query` stays case-sensitive by default (it has --ignore-case).

kbagent job list [--project NAME | --all-projects] [--component-id ID] [--config-id ID] [--status STATUS] [--limit N] [--offset N] [--sort-by startTime|endTime|createdTime|durationSeconds|id] [--sort-order asc|desc]
# job list (0.90.1+, #675): a multi-project fan-out (--all-projects) is merged GLOBALLY by
#   --sort-by/--sort-order (default startTime desc), missing values last in both directions,
#   deterministic (project_alias, id) tiebreak. Before 0.90.1 rows came back grouped alias-then-id,
#   which destroyed the chronological order the fan-out exists to produce. Same change applies to
#   `kbagent serve`'s GET /jobs. Anything relying on per-project blocks must group them itself.
kbagent job detail [--project NAME] --job-id ID [--log-tail-lines N]
kbagent job run [--project NAME] --component-id ID --config-id ID [--row-id ID ...] [--wait] [--timeout N] [--branch ID] [--mode run|debug] [--variable-values-id ID] [--no-variables] [--poll-strategy exponential|fixed] [--log-tail-lines N] [--idempotency-key KEY] [--force-rerun]
kbagent job terminate [--project NAME] (--job-id ID [--job-id ID ...] | --status any|created|waiting|processing [--component-id ID] [--config-id ID] [--branch ID] [--limit N]) [--dry-run] [--yes]
# job terminate --status --branch 0 (CLI-21): matches only jobs whose branchId is the default branch
#   ID (read from GET /v2/storage/dev-branches). Before, it matched no job. Version gate in gotchas.md.
# job run --component-id keboola.flow: reads the flow first and refuses one the job queue refuses for
#   every run (repeated phase/task id, goto to an undefined phase, not exactly one first phase) with
#   INVALID_FLOW_DEFINITION, exit 1, before the create (check_runnable_flow, shared with flow run; the
#   same read resolves the variables). Version gate in gotchas.md.
# job run --idempotency-key: a pending entry is recorded BEFORE the create. A definite failure (4xx,
#   refused connection, connect timeout) removes it; an unknown outcome (read timeout, 5xx, exhausted
#   retries) keeps it, because the job may exist. A replay that finds the pending entry exits with INVALID_ARGUMENT (1 before 1.0.0, 2 from 1.0.0, HTTP 400 over serve) and
#   creates nothing; check `job list`, then `--force-rerun`. Version gate lives in gotchas.md.

kbagent storage buckets [--project NAME | --all-projects] [--branch ID]
kbagent storage bucket-detail [--project NAME] --bucket-id ID [--branch ID]
kbagent storage tables [--project NAME ... | --all-projects] [--bucket-id ID] [--branch ID] [--include-usage]
kbagent storage table-detail [--project NAME] --table-id ID [--branch ID]
# table-detail (0.88.0+, #621): also returns the raw Storage API `definition`. On BigQuery
#   that object (timePartitioning / rangePartitioning / clustering / requirePartitionFilter /
#   partitions[]) is the ONLY readable record of the registered layout, so it is how a
#   `create-table --source-table-id ...` + `swap-tables` repartition is VERIFIED -- the table
#   ID is unchanged either way, and `create-table` only echoes the layout you REQUESTED (its
#   --if-not-exists skip path nulls the layout keys outright). Human mode adds Time
#   partitioning / Range partitioning / Clustering / Partition filter required / Partitions
#   (a COUNT) and prints nothing new when there is no layout. The human
#   Columns table also carries a Description column (0.89.0+, #642; NOT on 0.88.0), populated from
#   `column_details[].description` and shown only when some column has one -- the one
#   surface #624 left blank, so `describe-column` then `table-detail` now verifies
#   itself (long text wraps, never truncates). --json passes `definition`
#   through verbatim, including the unbounded `partitions[]` (one entry per physical
#   partition from INFORMATION_SCHEMA.PARTITIONS). `definition` is present on EVERY response
#   -- untyped tables get one too -- so null means the stack omitted the key, NOT "untyped".
#   `storage tables` (the LIST endpoint) is unaffected: the API has no `definition` include.
#   table-detail also returns `backend_path` (the owning bucket's Storage backendPath, verbatim)
#   and `sql_path` (quoted, directly queryable path; null when Storage reports no location) --
#   see the semantic-layer dataset fqn note (#761); version gate in gotchas.md.
kbagent storage create-bucket [--project NAME] --stage STAGE --name NAME [--description D] [--backend B] [--branch ID]
kbagent storage create-table [--project NAME] --bucket-id ID --name NAME [--column COL:TYPE[(length)] ...] [--primary-key COL] [--not-null-column COL ...] [--default NAME=VALUE ...] [--source-table-id ID] [--source-branch-id N] [--time-partitioning-type DAY|HOUR|MONTH|YEAR] [--time-partitioning-field COL] [--time-partitioning-expiration-ms MS] [--range-partitioning-field COL --range-partitioning-start S --range-partitioning-end E --range-partitioning-interval I] [--clustering-field COL ...] [--branch ID] [--if-not-exists] [--timeout SECONDS]
# --column XOR --source-table-id (0.66.0+, BigQuery only): --source-table-id copies an existing table's data into the requested partition/clustering layout (schema derived from source) -> swap into place with swap-tables. Partition/clustering flags work in both modes (BigQuery only); time vs range partitioning are mutually exclusive. A non-BigQuery project fails fast (pre-flight backend check).
kbagent storage upload-table [--project NAME] --table-id ID --file PATH [--incremental] [--delimiter D] [--enclosure E] [--no-auto-create] [--import-method auto|single_statement|multi_statement] [--wait/--no-wait] [--timeout SECONDS] [--branch ID] [--progress]
# upload-table / file-upload cloud upload (#834): on AWS stacks a file above 64 MiB goes up as an S3
#   MULTIPART upload -- 64 MiB parts (auto-scaled so the file fits in 10,000 parts), 4 in parallel,
#   per-part retry on 429/5xx/transport errors, peak memory ~4 x part size. Before, the whole file was
#   read into RAM and sent as one PutObject (hard 5 GiB ceiling). Also covers the SDK
#   Client.upload_table. Azure/GCP stacks unchanged (they already stream; chunked upload there is a
#   follow-up in #834). Limits: S3 federation credentials last 12 h (200 GB needs ~5 MB/s sustained);
#   the source file must not change during the upload (size/mtime checked); no resume across runs; an
#   aborted multipart upload may leave orphaned parts (the token cannot abort). A .csv.gz is uploaded
#   byte-for-byte and imported by Storage; auto-create reads its header through gzip. Human mode shows
#   a progress bar on stderr. `serve`'s upload route streams the body to a temp file (needs temp disk
#   of the file size) instead of holding it in memory.
# upload-table / load-file async import (#834): --wait (default) waits --timeout SECONDS (default 600)
#   for the Storage import job; --no-wait still waits for the cloud upload, then enqueues the import and
#   returns file_id / job_id / job_status (imported_rows null while pending; keys are additive). A wait
#   timeout is STORAGE_JOB_TIMEOUT, exit 4, retryable=false: the import KEEPS RUNNING server-side, the
#   error names job_id + file_id and `storage job-detail --job-id ID --wait`. Never re-run the upload
#   while that job is waiting/processing -- an incremental re-run duplicates rows. An enqueue failure
#   after the upload carries file_id -> `storage load-file --file-id` instead of re-uploading.
#   Workflow: plugins/kbagent/skills/kbagent/references/large-upload-workflow.md. Version gate for this
#   entry lives in gotchas.md.
kbagent storage download-table [--project NAME] --table-id ID [--output FILE] [--column COL ...] [--limit N] [--where-column COL --where-value VAL ... [--where-operator eq|neq]] [--changed-since WHEN] [--changed-until WHEN] [--branch ID] [--progress]
# --progress on upload-table / file-upload / download-table / file-download / unload-table (with
#   --download): ALWAYS report transfer progress on stderr -- also with --json and with no terminal.
#   A terminal gets a Rich bar (percent, transferred/total, speed, elapsed, ETA); otherwise one plain line
#   every 10 s plus a final line, e.g. `upload big.csv: 42.0% 4.20/10.00 GiB, 67.30 MiB/s, elapsed
#   0:01:03, ETA 0:01:27` (last line: `avg` speed + `done`/`failed`). stdout (the JSON envelope) is
#   untouched. Speed/ETA use a trailing 30 s window; downloads count network (compressed) bytes and start
#   the clock when the download starts, not during the export job; a sliced download with no sizes in
#   its manifest shows bytes + speed only. Without the flag nothing changes: a transient bar only in
#   human mode on a terminal. Terminal-only: no serve / SDK surface. Version gate in gotchas.md.
kbagent storage add-column [--project NAME] --table-id ID --column COL:TYPE[(length)] [--not-null] [--default VALUE] [--branch ID]
kbagent storage delete-table [--project NAME] --table-id ID [--table-id ...] [--force] [--dry-run] [--yes] [--branch ID]
kbagent storage truncate-table [--project NAME] --table-id ID [--table-id ...] [--dry-run] [--yes] [--branch ID]
kbagent storage delete-column [--project NAME] --table-id ID --column COL [--column ...] [--force] [--dry-run] [--yes] [--branch ID]
kbagent storage delete-bucket [--project NAME] --bucket-id ID [--bucket-id ...] [--force] [--dry-run] [--yes] [--branch ID]
# delete-bucket / file-delete (CLI-30): both read --yes. Without it they ask on a terminal (stdin and
#   stderr are a terminal, --json off). --json, --dry-run and a session without a terminal never ask.
#   A declined prompt exits 0 and deletes nothing. delete-bucket --force cascade-deletes tables only:
#   a shared bucket (`sharing` set in the bucket detail) is never deleted, also not with --force or
#   over REST (DELETE /storage/buckets/{project}?force=true). It gets a failed[] entry that names
#   `kbagent sharing unshare --project ALIAS --bucket-id ID`, the other buckets are still processed,
#   and the run exits 1. Version gate lives in gotchas.md.
kbagent storage swap-tables [--project NAME] --table-id ID --target-table-id ID --branch ID [--dry-run] [--yes] [--timeout SECONDS]
    # --timeout SECONDS on create-table and swap-tables (since 0.99.0, #713): both halves
    #   of the repartition path move real data yet used to inherit the 60s metadata-job
    #   budget, so a large BigQuery table reported STORAGE_JOB_TIMEOUT for a job that was
    #   still running and would succeed. Default is now 300s on both. A local timeout
    #   NEVER cancels the job -- it keeps running server-side. The error is
    #   STORAGE_JOB_TIMEOUT, exit 4, retryable=false, details.job_id, and the message
    #   names `storage job-detail --job-id ID --wait` (create-table also names
    #   `storage table-detail`). Never re-run: a repeated swap swaps the tables back,
    #   a repeated --source-table-id create starts a second copy.
kbagent storage clustering-set [--project NAME] --table-id ID (--clustering-field COL [--clustering-field COL ...] | --clear) [--branch ID] [--dry-run] [--timeout SECONDS]
# clustering-set: in-place BigQuery clustering change (PUT .../definition, no copy, no swap); version gate in gotchas.md.
kbagent storage clone-table [--project NAME] --table-id ID --branch ID [--dry-run]
# --branch 0 / --source-branch-id 0 (CLI-21): swap-tables --branch 0 swaps on the default branch ID it
#   reads first (was: exit 5 "requires a branch"); clone-table --branch 0 is INVALID_ARGUMENT, exit 2, no
#   API call (HTTP 400 over serve; the target must be a dev branch); create-table --source-branch-id 0
#   omits source.branchId in a production request and sends the default branch ID in a dev-branch
#   request (was: source.branchId 0). Version gate in gotchas.md.
kbagent storage snapshot-create [--project NAME] --table-id ID [--description D] [--branch ID]
kbagent storage snapshots [--project NAME] --table-id ID [--limit N] [--branch ID]
kbagent storage snapshot-detail [--project NAME] --snapshot-id ID
kbagent storage snapshot-delete [--project NAME] --snapshot-id ID [--snapshot-id ...] [--dry-run] [--yes]
kbagent storage table-from-snapshot [--project NAME] --snapshot-id ID --bucket-id ID --name NAME [--branch ID] [--dry-run]
# Snapshots (0.75.0+, #512): point-in-time table backup (data+columns+PK) and restore as a NEW table.
#   table-from-snapshot goes through the classic tables-async endpoint (NOT tables-definition), --name is
#   REQUIRED (API rejects empty), no overwrite -- restore under a new name, then swap/delete yourself.
kbagent storage describe-bucket [--project NAME] --bucket-id ID (--description STR | --description-file PATH) [--branch ID]
kbagent storage describe-table [--project NAME] --table-id ID (--description STR | --description-file PATH) [--branch ID]
kbagent storage describe-column [--project NAME] --table-id ID --column NAME=DESC [--column ...] [--branch ID]
kbagent storage describe-batch [--project NAME] --file YAML [--branch ID]
kbagent storage describe-migrate [--project ALIAS] [--table-id ID ...] [--bucket-id ID] [--prune-orphans] [--dry-run] [--yes] [--branch ID]
# Table descriptions and column types (since 1.2.0, DMD-2439): describe-table (and describe-batch `tables:`)
#   write `definition.description` through the same definition PUT as describe-column, with
#   isDescriptionSystemManaged=false and no KBC.description row; the result reports status "updated", or
#   "unchanged" (result null, human "Success: No change: ...") when Storage rejects the PUT with code
#   storage.tables.definitionUpdateValidationFailed AND a re-read shows the same text; any other 400
#   (same code, different stored text) is raised. table-detail reads the table description from `definition.description` only, column
#   descriptions from `definition.columns[]` then the legacy flat key (columnMetadata KBC.description is
#   not read), and the column types of a typed table (isTyped) from `definition.columns[]` + `basetype`;
#   a non-typed table keeps KBC.datatype.*. Bucket descriptions stay on bucket metadata. Version gate in
#   gotchas.md.
# Column descriptions (0.88.0+, #624): describe-column/describe-batch write through the native
#   `PUT .../tables/{id}/definition` endpoint (async job) with `isDescriptionSystemManaged: false`
#   (stops the next Output Mapping run from overwriting the text). The backend mirrors the value into
#   `columnMetadata` `KBC.description`, so the UI, the MCP server and the Snowflake COMMENT /
#   BigQuery description all see it. Before 0.88.0 kbagent wrote a flat `KBC.column.{name}.description`
#   key on the TABLE's metadata -- read by nothing but kbagent, so documented columns looked blank
#   everywhere else. Unknown column names now FAIL FAST before any write (behavior change; the flat
#   write accepted typos silently). `table-detail` reads with precedence native definition ->
#   columnMetadata KBC.description -> legacy flat key, always returns `legacy_column_descriptions`
#   and warns in human mode when legacy keys remain; it never writes. `describe-migrate` converts
#   legacy keys in bulk (scope: --table-id / --bucket-id / whole project; scan-then-confirm,
#   --dry-run reports only; per-table errors accumulate). describe-column/describe-batch also migrate
#   leftovers on the table they touch. describe-column and describe-batch `columns:` report `status`
#   like describe-table: "unchanged" (result null) when Storage rejects the PUT with the same code AND a
#   re-read shows every requested text; before, that case failed with HTTP 400. Version gate in gotchas.md.
#   Rules: a column whose visible description already differs is
#   skipped as `conflict` (newer value wins), an entry for a dropped column is skipped as `orphan`
#   unless --prune-orphans. Migrated flat entries are DELETED so a later clear cannot be resurrected
#   by the read fallback.
# describe-batch --file shape check (0.89.0+, #645, issue #640): the WHOLE file is validated
#   before the first write. A tables:/buckets:/columns: section given as a list instead of a mapping
#   of ID to description, a column entry that is not a mapping, a null description, a non-mapping
#   document, or two keys colliding after str() coercion (1 vs "1") -> structured INVALID_ARGUMENT,
#   exit 2, naming the key and its actual type; nothing is half-applied. Behavior change: before
#   0.89.0 the same input raised an AttributeError traceback PARTWAY THROUGH the batch. Empty
#   sections (absent, null, [], '', {}) stay silent no-ops; per-item API failures during
#   application are still accumulated into errors[] (exit 1) -- shape is a usage error, an API
#   refusal is not.
kbagent storage files [--project NAME] [--tag TAG ...] [--limit N] [--offset N] [--query Q] [--branch ID]
kbagent storage file-upload [--project NAME] --file PATH [--name NAME] [--tag TAG ...] [--permanent] [--branch ID] [--progress]
kbagent storage file-download [--project NAME] [--file-id ID | --tag TAG ...] [--output FILE] [--progress]
kbagent storage file-detail [--project NAME] --file-id ID
kbagent storage file-delete [--project NAME] --file-id ID [--file-id ...] [--dry-run] [--yes]
kbagent storage file-tag [--project NAME] --file-id ID [--add TAG ...] [--remove TAG ...]
kbagent storage load-file [--project NAME] --file-id ID --table-id ID [--incremental] [--delimiter D] [--enclosure E] [--import-method auto|single_statement|multi_statement] [--wait/--no-wait] [--timeout SECONDS] [--branch ID]
# --import-method on upload-table / load-file (DMD-2856): sent to import-async as importMethod, except auto (the
#   default: nothing is sent, the platform default applies). single_statement = one MERGE / INSERT OVERWRITE,
#   multi_statement = deduplication table + separate statements. Snowflake only: upload-table (and the SDK
#   Client.upload_table) first read the bucket's backend (a missing bucket it will create: the project default
#   backend; services/_import_method.py) and refuse another backend with INVALID_ARGUMENT (exit 2, HTTP 400 over
#   serve) before creating or uploading anything. When no backend can be read, Storage's 400
#   storage.tables.importMethodNotSupported is mapped to the same INVALID_ARGUMENT (services/_storage_jobs.py), whose
#   load-file recovery command leaves the method out; load-file relies on that 400 (it writes nothing first). With
#   auto that 400 stays an API error. The result carries import_method. serve: import_method form field (upload) / body field (load-to-table). Output-mapping key
#   import_method: plugins/kbagent/skills/kbagent/references/import-method-workflow.md. Version gate in gotchas.md.
kbagent storage job-detail [--project NAME] --job-id ID [--wait] [--timeout SECONDS]
# storage job-detail (#834): read-class; shows a Storage API job (status, operation_name, table_id,
#   file_id, times, imported_rows, warnings, results, error). Exit 0 success/waiting/processing, exit 1
#   STORAGE_JOB_FAILED when the job ended in error (details still returned), exit 4 on --wait timeout.
#   Job ids are project-scoped, independent of the active branch (no --branch). Serve:
#   GET /storage/jobs/{project}/{job_id}?wait=&timeout=. Version gate for this entry lives in gotchas.md.
kbagent storage unload-table [--project NAME] --table-id ID [--column COL ...] [--limit N] [--tag TAG ...] [--download] [--output FILE|DIR] [--file-type csv|parquet] [--branch ID] [--progress]

# stream: Data Streams (OpenTelemetry/OTLP). Storage token from config (no manage token).
# Control plane = stream.<region> (derived from connection.<region>); the OTLP ingest URL
# (stream-in.<region>/otlp/<projectId>/<sourceName>/<secret>) is returned in source.otlp.url
# with the secret in the path -- MASKED by default, --reveal to print it. create-source --type otlp
# auto-provisions the logs/metrics/traces sinks (bucket in.c-otlp-<source>) so data lands; --no-sinks opts out.
kbagent stream list [--project NAME] [--branch ID]
kbagent stream create-source [--project NAME] --name NAME [--type otlp|http] [--branch ID] [--if-not-exists] [--no-sinks] [--reveal]
kbagent stream detail [--source-id ID | --name NAME] [--project NAME] [--branch ID] [--reveal]
kbagent stream delete --source-id ID [--project NAME] [--branch ID] [--dry-run] [--yes]

kbagent lineage build --directory PATH --output PATH [--ai] [--refresh]
kbagent lineage show --file PATH [--upstream NODE] [--downstream NODE] [--column COL] [--columns] [--project ALIAS] [--depth N] [--format text|mermaid|html|er]
kbagent lineage info --file PATH
kbagent lineage server --file PATH [--port N] [--host HOST]

kbagent sharing list [--project NAME | --all-projects]
kbagent sharing share [--project ALIAS] --bucket-id ID --type TYPE [--target-project ALIAS|ID ...] [--target-user EMAIL ...]
# Input forms (CLI-48, #791, spec A4): a list option is repeated once per value and has a singular
#   name. split_multi() in commands/_helpers.py reads it and refuses a comma in a value of an ID or
#   fixed-value option (INVALID_ARGUMENT, exit 2, naming the option; 0.x took one comma string and a
#   repeat kept the last value). Free-form options (--set, --var, --op, --secret, JSON, SQL) are not
#   checked. 1.0.0 renamed the plural options (old name = removed form naming the new one): org setup
#   --project-id, sharing share --target-project (alias or ID, resolved like the semantic-layer
#   --target-project) / --target-user, semantic-layer add constraint --metric, edit constraint
#   --new-metric, build --table-id, import/promote --type, workspace load --table-id, and --column of
#   storage download-table/unload-table and token list.
#   Input from files (spec I1/I2/I6), one rule like `git commit -m TEXT` / `-F FILE`: the main input
#   file of a command is --file PATH; a JSON/YAML or text value is --<field> inline plus a sibling
#   --<field>-file PATH; `-` as the PATH reads stdin. The two are mutually exclusive (usage error
#   naming both). `@` never reads a file. Structured values go through structured_input() /
#   parse_json_arg() / parse_json_file_arg() in commands/_helpers.py; an inline value `@path` or `-`
#   is refused with a message that names --<field>-file. Text values go through text_input() /
#   read_input_file(). 1.0.0 renamed (old name = removed form naming the new one): lineage
#   show/info/server --load (-l) -> --file; storage describe-bucket/describe-table and project
#   description-set --text/--file/--stdin -> --description/--description-file; branch metadata-set
#   --text/--file/--stdin -> --value/--value-file; workspace query --file -> --sql-file; agent
#   create/test --from-file -> --definition/--definition-file; flow new/update/validate --file ->
#   --definition/--definition-file; encrypt values --input -> --values/--values-file; data-app
#   secrets-set --secrets-file -> --secret-file. New --<field>-file siblings: config row-create/row-update
#   --configuration-file, config state-set --state-file, component sync-action --config-data-file,
#   http post/patch --body-file, merge-request resolve --resolved-file, transformation edit
#   --storage-file, agent run --runtime-input-file, semantic-layer reference-data set --members
#   (inline, next to --members-file), dev-portal create/patch --data (now inline JSON) + --data-file.
#   Secrets keep --token-file/--token-stdin/--token-env, --git-pat-file/--git-pat-env, --password-stdin.
#   The free-text options --description / --value of those commands and `transformation create --sql`
#   refuse `@<existing file>` with INVALID_ARGUMENT, exit 2, naming --description-file / --value-file /
#   --sql-file (RefuseAtFile in commands/_helpers.py, spec I3). A bad input value exits 2 naming the
#   option, never a traceback. Version gate lives in gotchas.md.
kbagent sharing unshare [--project ALIAS] --bucket-id ID
kbagent sharing link [--project ALIAS] --source-project-id ID --bucket-id ID [--name NAME] [--stage in|out]
kbagent sharing unlink [--project ALIAS] --bucket-id ID [--dry-run] [--yes]
# sharing unlink is destructive-class (spec S1): it deletes the linked bucket from the project.
#   It asks for confirmation (--yes skips it); --dry-run reads the bucket, checks that it is a
#   linked bucket and deletes nothing. REST: POST /sharing/{project}/unlink/{bucket_id}?dry_run=,
#   no prompt. Version gate lives in gotchas.md.
kbagent sharing edges [--project NAME | --all-projects]

kbagent org setup --org-id ID --url URL [--dry-run] [--yes] [--token-description PREFIX] [--refresh]
kbagent org setup --project-id ID [--project-id ID ...] --url URL [--dry-run] [--yes] [--token-description PREFIX] [--refresh]

kbagent billing credits [--project ALIAS ... | --all-projects]
# billing credits (0.84.2+, issue #594 secondary ask): read-only PAYG credit balance, fanned out
#   across the --project projects or, with --all-projects, all registered projects in parallel. A project
#   without the `pay-as-you-go` owner.features flag never touches the billing host (NXDOMAIN on some
#   non-PAYG stacks) -- it gets a per-project error_code PAYG_NOT_AVAILABLE instead; per-project
#   failures degrade individually, the run never aborts. Rows report the API's native unit (credits)
#   AND derived minutes (1 credit = 60 min, matching the Keboola UI). Purchase history / Stripe
#   invoice IDs are NOT available here -- that data lives on connection.{stack}
#   /pay-as-you-go/billing/*, which does not accept a Storage token (issue #594 primary ask, open).

# feature: requires a super-admin Manage API token (inline hidden prompt; never persisted; --allow-env-manage-token for CI). --project resolves the stack URL (+ project_id for project ops) from config.
kbagent feature list [--project ALIAS]
kbagent feature project-show [--project ALIAS]
kbagent feature project-add [--project ALIAS] --feature NAME [--dry-run] [--yes]
kbagent feature project-remove [--project ALIAS] --feature NAME [--dry-run] [--yes]
kbagent feature user-show [--project ALIAS] --email EMAIL
kbagent feature user-add [--project ALIAS] --email EMAIL --feature NAME [--dry-run] [--yes]
kbagent feature user-remove [--project ALIAS] --email EMAIL --feature NAME [--dry-run] [--yes]

# token: scoped Storage tokens (Keboola single-bucket-write pattern; secret shown once).
# create REQUIRES a MASTER (admin) token -- pre-flight MISSING_MASTER_TOKEN guard (exit 3)
#   since #599: a non-master token with canManageTokens is CreateTokenVoter's "impossible state"
#   and the API answers a generic 500. That defect is CREATE-ONLY: list/delete/refresh need only
#   canManageTokens and are deliberately NOT guarded (RefreshTokenVoter also lets any token
#   rotate itself), so rotating a leaked device token from an org-setup token keeps working.
kbagent token list [--project NAME] [--with-last-used] [--column NAME ...]
kbagent token create [--project NAME] --description DESC [--bucket-write BUCKET ...] [--bucket-read BUCKET ...] [--component-access ID ...] [--can-read-all-file-uploads] [--can-manage-buckets] [--can-manage-dev-branches] [--expires-in N]
kbagent token delete [--project NAME] --token-id ID [--yes]
kbagent token refresh [--project NAME] --token-id ID [--yes]
# `token list` (issue #599): GET /v2/storage/tokens -- the only way to see what already exists and to
#   get the id `delete`/`refresh` need, without the web UI. Secrets are STRIPPED from every row: a
#   project with the `force-decrypted-token` feature has the API embed live values in the listing, and
#   echoing those would break the group's "revealed once, at mint" contract for every token at once.
# `--with-last-used` (0.88.0+, issue #622): answers which tokens are still IN USE -- the Storage API
#   carries no `lastUsed` (only the Manage API's PAT response does), so it is DERIVED per token from
#   GET /v2/storage/tokens/{id}/events, fanned out over max_parallel_workers. Opt-in: ONE EXTRA CALL
#   PER TOKEN. Adds lastUsed / lastUsedEvent / lastUsedStatus + a top-level `errors`; the default
#   shape is unchanged. Sorts dormant-first (reading order = cleanup order).
#   The feed is narrowed SERVER-SIDE to `q=token.id:{id}` -- events the token PERFORMED. The raw feed
#   also carries events performed ON the token, so a fresh token's newest raw event is its own
#   storage.tokenCreated: `events[0]` reports never-used as "used today", exactly backwards. Filtering
#   client-side instead breaks differently -- right after a rotation the one event a limit=1 fetch
#   returns is that rotation, so the filter is left with nothing and calls an active token unused.
#   lastUsedStatus separates `never` (minted INSIDE the ~6-month retention window, no activity =>
#   proven) from `unknown` (older than retention => the API cannot say) from `error` (per-token lookup
#   failed; row degrades, audit completes). Do not collapse never/unknown -- they lead to opposite
#   decisions. DEV-BRANCH ACTIVITY IS INVISIBLE (the endpoint always resolves to the default branch:
#   `idBranch == <production> OR NOT EXISTS idBranch`), so a branch-only token reads as dormant.
# `--column` (0.88.0+ as --columns, renamed in 1.0.0; repeatable): selects/orders the human table;
#   `Refreshed` is now a default column (--json always returned it). --json is deliberately NOT
#   affected by --column.
#   `last_used` / `last_used_event` REQUIRE --with-last-used (exit 2 otherwise): nothing was
#   derived, so any rendered value would assert something never checked.
# SDK (importable Client(url,token)) now exposes create_scoped_token / list_tokens / delete_token /
# refresh_token / create_stream_source / get_stream_source / list_stream_sources /
# delete_stream_source: dicts on .raw, typed ScopedTokenResult / TokenListEntryResult /
# StreamSourceResult on the facade. See docs/sdk.md.

# permissions: session write/destructive firewall. The top-level --deny-writes / --deny-destructive
# flags are the one-shot form; `permissions set` persists a policy (mode allow|deny + allow/deny patterns
# like cli:read, cli:write, cli:destructive). `tool:*` patterns are INERT since 0.85.0 (the MCP
# passthrough is gone): they load but match nothing, so a mode=deny policy whose only allowance was
# tool:read now denies everything. The agent guards rails against mistakes; not a sandbox.
# `permissions set` (since 0.91.0, issue #688) validates every --allow/--deny pattern BEFORE the
#   interactive confirmation: each must be a cli:* category, an exact operation name (incl. a
#   flag-escalated string like "auth.logout --remove-projects"), or a glob matching >=1 known
#   operation -- an unknown pattern (typo, fabricated category) is rejected with VALIDATION_ERROR,
#   exit 2, listing every offending pattern (--json: error.details.invalid_patterns), and nothing
#   is persisted. `permissions show` / `kbagent doctor` also generalized: they now flag ANY
#   persisted pattern matching zero known operations, not only the retired tool:* namespace.
#   PermissionEngine itself stays lenient at evaluation time -- only `permissions set` is strict.
# (since 0.99.0, #655) The policy also firewalls the WHOLE `kbagent serve` REST surface: every
#   route is classified in server/route_permissions.py and checked by one app-level dependency
#   against the SERVED config dir's policy -> HTTP 403 error_code PERMISSION_DENIED, the same
#   code the CLI exits on. On 0.98.0 and older only /auth/* (0.90.1+) and /merge-requests/*
#   (0.94.0+) were checked and every other route executed unchecked. Routes that declare their
#   own `require_permission(...)` (those two routers) are skipped by the table. An unclassified
#   route is REFUSED, not exempted (a test keeps the table
#   and the live app in sync both ways); bootstrap paths (/health/ping, /health/auth-info,
#   /ui-config, /docs, /redoc, /openapi.json, SPA shell) are never checked. A path param
#   that collapses CLI leaves is checked like the CLI: POST/PUT/DELETE
#   /semantic-layer/items/{kind}[/{name}] check the parent key (`semantic-layer.add`) AND
#   the leaf `semantic-layer.add.<kind>` (route_permissions.LEAF_PATH_PARAMS).
#   A `--scope organization` semantic-layer write is destructive-class over REST too:
#   the handlers of scope PUT, models, items/{kind} (per-kind leaf key), import, promote
#   and build check `<key> --scope organization` (FLAG_ESCALATIONS) for a typed OR an
#   inherited organization scope, like the CLI.
#   `config variables-set --replace` is destructive-class (FLAG_ESCALATIONS); the CLI and
#   PUT /configs/.../variables with `replace: true` both check it. `token refresh` and
#   `workspace password` are destructive-class (the old secret stops working).
#   `http get/post/patch/delete` (group callback, key `http.<verb>`) and `search` (top-level
#   guarded set in cli.py) check the caller's own policy and --deny-* flags before any
#   request. Version gate lives in gotchas.md (no `(since vNEXT)` on `# ` lines).
#   `GET /permissions/show` (serve, since 0.99.0) reports the EFFECTIVE policy (persisted block
#   merged with the daemon's --deny-* flags); read-only by design -- no REST route can widen
#   the policy that constrains it, so `permissions set|reset` stay terminal actions on the host.
kbagent permissions list [--category read|write|destructive|admin]
kbagent permissions show
kbagent permissions set --mode allow|deny [--allow PATTERN ...] [--deny PATTERN ...]
kbagent permissions reset
kbagent permissions check OPERATION

# The `tool` group is GONE (removed in 0.85.0, epic #390 phase 3) -- so are `agent --type
#   mcp_tool` and the `/mcp/*` serve routes. Every catalog tool has a native command; the
#   historical tool-to-command map is docs/mcp-migration.md. Persisted `mcp_tool` agent tasks
#   are kept as inert tombstones (never run, flagged by `agent list`, FAIL in `doctor`) --
#   recreate them as `--type cli_command`.

kbagent branch list [--project NAME | --all-projects]
kbagent branch create [--project ALIAS] --name "..." [--description "..."]
kbagent branch use [--project ALIAS] --branch ID
# branch use: every command that then picks a branch names it -- `Target:` on stderr, `targets` in
#   --json (branch_source explicit|active_branch|git_mapping|manifest|merge_request|data_app|production|none, plus
#   project_source since CLI-45). Version gate in gotchas.md (#766).
kbagent branch reset [--project ALIAS]
kbagent branch delete [--project ALIAS] --branch ID [--dry-run] [--yes]
kbagent branch metadata-list [--project NAME] [--branch ID|default]
kbagent branch metadata-get [--project NAME] --key KEY [--branch ID|default]
kbagent branch metadata-set [--project NAME] --key KEY (--value STR | --value-file PATH) [--branch ID|default]
kbagent branch metadata-delete [--project NAME] --metadata-id ID [--branch ID|default]
# branch merge was removed in 1.0.0 (deprecated since 0.94.0; it only built a UI URL and reset the
#   active branch), with its REST route GET /branches/{project}/merge-url. Merge with the merge-request
#   group below, or in the Keboola UI. The usage error names `kbagent merge-request`.

# merge-request (since 0.94.0, DMD-1900): the non-SOX Branches 2.0 lifecycle. Hidden alias `mr`. Every
#   command except list/create takes `[--merge-request-id N] [--branch B]` (1.0.0 removed `--id`): omitted, the target is
#   the merge request OF the active branch (`branch use`) -- a branch has at most one MR, ever. Both flags at
#   once -> exit 2. `--project` is single-project (never fans out). Status is the DERIVED state the web UI
#   shows (in_development|in_review|approved|in_merge|merged|closed|rejected, or `unknown` for a state kbagent does not know), never the raw one.
kbagent merge-request list [--project A] [--state STATE]   # derived (in_development|in_review|approved|in_merge|merged|closed|rejected) or raw (development|published|canceled) states; `--help` lists them
kbagent merge-request detail [--project A] [--merge-request-id N | --branch B] [--activity-log]
kbagent merge-request create --title T [--project A] [--branch B] [--description D] [--reviewer-id ID ...] [--external-id X]
kbagent merge-request update [--project A] [--merge-request-id N | --branch B] [--title T] [--description D] [--reviewer-id ID ...] [--external-id X]
kbagent merge-request request-review [--project A] [--merge-request-id N | --branch B]
kbagent merge-request approve [--project A] [--merge-request-id N | --branch B]
kbagent merge-request request-changes [--project A] [--merge-request-id N | --branch B] [--reason TEXT]
kbagent merge-request auto-merge --strategy immediately|scheduled|none [--at TS] [--project A] [--merge-request-id N | --branch B] [--yes]
kbagent merge-request merge [--project A] [--merge-request-id N | --branch B] [--yes]
kbagent merge-request conflicts [--project A] [--merge-request-id N | --branch B]
kbagent merge-request diff --component-id C --config-id I [--project A] [--merge-request-id N | --branch B] [--format short|full] [--output PATH]
kbagent merge-request resolve --component-id C --config-id I (--take ours|theirs|delete | --resolved JSON | --resolved-file PATH) [--project A] [--merge-request-id N | --branch B] [--change-description TEXT]
# WHAT IS DESTRUCTIVE -- a property of the COMMAND, never of a flag or of the MR's state, so a policy is
#   evaluated from the command name alone, before any network call. Destructive = anything that moves a
#   merge request toward or into production: `merge` (deletes the source branch, rewrites production),
#   `request-review` (on the non-SOX default of 0 approvals it lands the MR directly in `approved`),
#   `approve` (the last approval is what a merge waits for), `resolve` (removes the blocker a merge waits
#   on) and `auto-merge` (arms a backend scheduler that runs every `approved` MR whose strategy is
#   immediately/scheduled through the same MergeProcessor, on its own, retrying every tick -- a DELAYED
#   PRODUCTION MERGE with `merge` never called; `--strategy none` disarms and rides the same command, same
#   class). Write = shapes the MR without moving it: `create`, `update` (title/description/reviewers/
#   external id -- auto-merge is NOT a field here), `request-changes` (moves it AWAY from approved).
#   So `--deny-destructive` yields an agent that can observe and shape merge requests but never move one.
#   Under --json every destructive command REQUIRES an explicit target (--merge-request-id or --branch),
#   checked before anything is resolved: every destructive kbagent command either prompts or is told its
#   target, and --json has no prompt. In human mode the active-branch fallback stays; `merge` and arming
#   `auto-merge` prompt (--yes skips), the other destructive commands do not. After request-review/
#   approve/resolve on an MR that IS armed, human mode warns that the backend will now merge (read off the
#   write's own result, no extra GET).
#   On a non-SOX project with the default 0 required approvals: `merge` works straight from `development`;
#   `request-review` lands directly in `approved` (in_review is unreachable); `approve` answers 422 in every
#   state. There is NO `close`: `request-changes` by the creator is the UI's cancel and leaves the MR in
#   `development` (the `closed`/`rejected` derivations depend on reviewer status a 0-approval project never
#   populates -- same blind spot as the web UI, DMD-1988). Requesting review with no reviewers selected
#   emails EVERY project member.
#   Conflicts: `conflicts` lists what changed on both sides (isDeleted = the DEV side's flag); `diff`
#   classifies per path (both / only you / only production) and, when a side deleted the config wholesale,
#   recommends the --take; `diff --output FILE` writes `resolution_candidate` (your branch's content, all
#   five keys: name/description/isDisabled/configuration/rows -- rebase REPLACES, a missing key wipes data,
#   the service refuses a partial body) to edit and hand back via `resolve --resolved-file FILE`. No `--all`.
#   Errors: a project without the feature answers FEATURE_NOT_ENABLED (exit 5) from every command whose
#   target was resolved implicitly, reads included -- two wordings, missing feature vs SOX project. A
#   scoped Storage token 403s (ACCESS_DENIED) on everything but `list`. `MR_MERGE_CONFLICT` /
#   `MR_NOT_READY_TO_MERGE` (exit 1; the latter retryable, but not when the MR still needs approvals: re-read
#   state `in_review`, a server `approvals` blocker or the text "required approvals") come from the merge 409. After
#   MR_NOT_READY_TO_MERGE, `merge` reads the MR: state `published` (an earlier call merged it) answers
#   status "already_merged", exit 0; state `in_merge` (a merge job still runs) answers
#   MR_MERGE_RUNNING (exit 4, conflict, retryable false, `details.state`; was MR_NOT_READY_TO_MERGE,
#   exit 1): no second merge started, no local cleanup -- poll `detail`, do not merge again.
#   A merge call with an unclear outcome (5xx, read/write timeout, lost connection) is read back the same way
#   (published -> already_merged; else the original error, retryable false, `details.outcome_unknown`). A 409
#   without a code and conflicts is decided by the live conflicts list. The four state-change PUTs are never repeated by the HTTP layer.
#   Version gate lives in gotchas.md. A truncated conflict
#   list in the error carries `details.api_error_params_truncated: true` -- run `conflicts` for the full set.
#   `merge` blocks for up to 10 minutes (no --wait/--timeout). Every result may carry `warnings[]`
#   (post-merge cleanup failures, a dropped --change-description on a delete resolution). A merge whose
#   source branch id could not be read carries `cleanup_skipped: true` + `branch_from_id_raw` (the local
#   active-branch reset / sync unlink did NOT run -- key on the flag, not on warning text). On a project
#   where the feature was later switched OFF, `list` rows' `allowed_actions` still recommend writes that
#   will fail FEATURE_NOT_ENABLED (state-derived, feature-blind); `detail` carries `feature_enabled` and
#   its hint-next respects it.
#   `detail` of an open MR adds `storage_changes` (DMD-3542): GET /v2/storage/branch/{id}/changes/tables
#   summarised as counts / tables (20 ids per type) keyed by the backend changeType, tables_tracked_since
#   and warnings[] (TABLE_REMOVED_IN_PRODUCTION, TABLE_DELETED_IN_BRANCH, BRANCH_NOT_TRACKED; wording shared
#   with the MCP server). Warning only: mergeable and merge ignore it. A failed read is available: false +
#   unavailable_reason, never an error; a terminal MR has storage_changes: null. In human mode a Next line
#   that recommends `merge-request merge` starts with the removed-in-production warnings (at most 3).
#   The same holds for `conflicts` with none left, `resolve` and the writes that list the merge (DMD-3594,
#   human mode only; their --json makes no extra call). New merge hints go through _hint_merge.
#   Version gate lives in gotchas.md.

kbagent workspace create [--project ALIAS] [--name NAME] [--backend TYPE] [--ui] [--read-only/--no-read-only] [--governed]
# workspace create --no-read-only (#835): sent as readOnlyStorageAccess false. --read-only (the default) sends
#   nothing: the project default applies (BigQuery read-only; Snowflake read-only only with
#   input-mapping-read-only-storage). The result's read_only is the stored value, never the requested one.
#   --no-read-only with --ui is INVALID_ARGUMENT, exit 2. Before, the flag was never sent. Version gate in gotchas.md.
#   On a stack that enforces the DMD-3171 workspace rules (log-only elsewhere), a limited token (no admin, no
#   canManageBuckets) gets read_only false: Storage refuses readOnlyStorageAccess true with 403, kbagent never
#   sends true. There its `workspace delete` of another token's workspace is ACCESS_DENIED;
#   services/_workspace_delete.py names the creator token. A custom-role identity (session or PAT of a member
#   without a built-in role, or its minted token; project feature custom-roles) gets the same on EVERY stack,
#   whatever the per-stack switch says, and its workspace list (so `workspace gc` too) hides foreign workspaces.
#   Version gate in gotchas.md.
# workspace create --governed (AJDA-3460): requests loginType `governed` -- a Snowflake or BigQuery workspace with no login
#   and no credentials (no private_key, empty password) that only Query Service reads, with the
#   project's row- and column-level policies applied. Snowflake or BigQuery and headless only (`--governed` with `--ui`
#   and on another backend are INVALID_ARGUMENT, exit 2; nothing is created in
#   either case). Needs a stack whose Connection accepts the type; no project feature is needed. The result
#   carries `governed` and `login_type`; `POST /workspaces/{project}` takes `governed: true`. Version gate
#   for this entry lives in gotchas.md.
# workspace create (#755): a failed create -- headless or --ui -- moves the keboola.sandboxes
#   config it created to the trash and says so (--json error.details: sandbox_config_id,
#   sandbox_config_rolled_back, branch_id, job_id for --ui) -- except when the outcome is
#   unknown, where the config is kept (sandbox_config_kept_reason: outcome_unknown): a 5xx, a
#   read/write TIMEOUT or RETRY_EXHAUSTED on the create POST, or any error after the --ui job was
#   queued other than QUEUE_JOB_FAILED / WORKSPACE_NOT_FOUND; the --ui job is queued on the branch
#   the config lives in (was: default branch -> Queue 400 on a pinned dev branch). --ui itself
#   still ends in WORKSPACE_NOT_FOUND on current SaaS stacks: the keboola.sandboxes `create` task
#   dropped Snowflake/BigQuery provisioning in 2026-03 (the UI uses SQL Editor sessions), so the
#   green job attaches no Storage workspace. Not a race -- do not retry; use headless. Version
#   gate for this entry lives in gotchas.md (these `# ` lines parse as ATX headings).
kbagent workspace list [--project NAME ... | --all-projects] [--orphaned] [--branch ID] [--qs-compatible]
kbagent workspace detail [--project ALIAS] --workspace-id ID [--branch ID]
# workspace list / detail: each workspace also carries creator_token_id, creator_token_description, actor,
#   last_activity_at, state, warn_at, deactivate_at, delete_at -- passed through from the Storage API
#   (services/_workspace_fields.py), null when the stack omits them. Human mode: Token / Last activity
#   columns in list, three rows in detail. Version gate lives in gotchas.md.
kbagent workspace delete [--project ALIAS] --workspace-id ID [--dry-run] [--yes]
kbagent workspace password [--project ALIAS] --workspace-id ID
kbagent workspace load [--project ALIAS] --workspace-id ID --table-id TABLE_ID [--table-id ...] [--preserve] [--load-type clone|copy|view] [--force] [--timeout SECONDS]
# workspace load (since 0.91.0, #687): DEFAULT is now per-table AUTO-DECIDE, mirroring the
#   server's LoadTypeDecider -- zero-copy CLONE when eligible (same backend as the workspace,
#   backend snowflake/bigquery, full load -- kbagent never sends filters here, no
#   external-schema bucket, alias only when column-auto-sync is ON and unfiltered, and on
#   BigQuery not an Analytics-Hub-linked bucket), otherwise plain COPY with a per-table
#   `clone_ineligible_reason` in the JSON. Before this, kbagent always sent a bare COPY (the
#   API's own default when loadType is omitted) -- a 282 GB table load burned warehouse credits
#   for hours where CLONE is metadata-only and finishes in seconds.
#   --load-type clone|copy|view FORCES the type for every table; an ineligible explicit choice
#   fails loudly with the server's HTTP 400 message -- it never silently degrades to COPY (except
#   view on a read_only false workspace, below).
#   `view` is a zero-storage read-only view (BigQuery: any same-backend bucket; Snowflake: only
#   external-schema buckets + the project feature `input-mapping-read-only-storage`).
#   Exception: Storage turns an explicit view into CLONE or COPY for a read_only false workspace
#   (Connection DMD-3171); kbagent still reports load_type view and skips the 1 GiB guard. Gotchas.md.
#   Size guard: a table resolved/forced to COPY whose dataSizeBytes exceeds 1 GiB requires
#   interactive confirmation (TTY human mode) or --force (JSON/non-interactive) -- a huge copy
#   never starts silently. --timeout SECONDS (default 300 here; other storage-job commands keep
#   60): on timeout the error now says the job CONTINUES RUNNING server-side and keeps consuming
#   resources, names the job id, and how to poll it (GET /v2/storage/jobs/{id});
#   STORAGE_JOB_TIMEOUT now maps to exit code 4 (network/retryable) instead of 1. JSON result
#   gains per-table `load_type` / `data_size_bytes` / `clone_ineligible_reason` plus a top-level
#   `load_type_requested` (`auto` when the flag was omitted); existing keys are unchanged.
#   Cheap alternative for analytics-only access: with the read-only input-mapping feature, a
#   workspace with read_only true can query production data directly via the `KBC_<STACK>_<PROJECT>`
#   shared database (zero load, zero storage) -- `workspace query` works on it, no load needed.
#   A read_only false workspace (--no-read-only, a limited token where DMD-3171 is enforced, or a
#   custom-role identity on any stack) cannot.
kbagent workspace query [--project ALIAS] --workspace-id ID --sql "SELECT ..." [--transactional] [--full] [--limit N]
kbagent workspace query [--project ALIAS] --workspace-id ID --sql-file query.sql
# query: default reads results inline via Query Service `GET .../results` (fast, JSON columns+rows),
#   capped at --limit rows (default 500); pass --full for the complete CSV export (slower, uncapped).
#   Each statement carries structured columns+rows + a synthesized csv_data (back-compat) since 0.59.0.
kbagent workspace gc [--project NAME ... | --all-projects] [--dry-run] [--yes]
# gc (CLI-28, T17): --project, --all-projects, or neither for the active project (both = USAGE_ERROR,
#   exit 2). Over REST the same: without `project` and `all_projects=true`, the active project. A project whose sandbox
#   configs cannot be listed goes to errors[] and nothing is deleted there. A NOT_FOUND listing counts as
#   "no sandbox configs" only when the branch component listing confirms it. Version gate lives in gotchas.md.
kbagent workspace from-transformation [--project ALIAS] --component-id ID --config-id ID [--row-id ID]

kbagent data-app list [--project NAME ... | --all-projects] [--branch ID]
kbagent data-app detail [--project NAME] --app-id ID [--branch ID]
kbagent data-app create [--project ALIAS] --name NAME --slug SLUG (--git-repo URL | --use-managed-git-repo) [--description STR | --description-file PATH] [--git-branch main] [--git-public/--no-git-public] [--git-username USER] [--git-pat-env VAR | --git-pat-file PATH | --git-pat-encrypted KBC::Project...] [--git-auth organization] [--auth password|public] [--size tiny|small|medium|large] [--auto-suspend SECONDS] [--type python-js|streamlit] [--workspace/--no-workspace] [--writable-table TABLE_ID ...] [--branch ID] [--no-deploy] [--wait] [--timeout SECONDS] [--keep-on-failure] [--dry-run] [--copy] [--reveal]
# --git-auth organization: a private GitHub repo cloned through the Keboola organization's GitHub
#   App connection; the git block is {repository, branch, authType: organization, private: true}
#   with NO credential (sandboxes-service mints a read-only token at deploy). Needs an
#   https://HOST/OWNER/REPO URL (shape checked in services/_data_app_git_source.py; the host --
#   github.com or a GHE host -- is stack config, checked by the backend at deploy). Mutually
#   exclusive with --git-public / --git-username / --git-pat-* / --use-managed-git-repo
#   (VALIDATION_ERROR, exit 2). serve: `git_auth` on POST /data-apps/{project}. Version gate in
#   gotchas.md.
# --workspace / --no-workspace (0.87.0+): DEFAULT ON. Writes runtime.workspace.enabled=true --
#   the ONLY switch that makes the platform provision the ephemeral workspace and inject WORKSPACE_ID,
#   QUERY_SERVICE_URL and KBC_WORKSPACE_MANIFEST_PATH. Every app that reads Storage needs it. Before
#   0.87.0 kbagent never wrote it and offered no way to: such an app deploys, reports state=running and
#   passes its health probe while being unable to read a row, and the PLATFORM reports nothing -- verify
#   via `config detail` -> `configuration.runtime`, not by grepping `data-app logs` (a `Missing env vars:
#   WORKSPACE_ID` line is the app's own output, so its absence rules nothing out; an app that does not
#   check crash-loops behind the probe instead). It defaults ON because the opposite mistake -- an
#   unused workspace on an app that never reads Storage -- is the cheap one; pass --no-workspace there.
#   Omitting the flag writes NO `enabled: false` key: the body is byte-identical to pre-0.87.0.
#   Not gated on any project feature -- the config option is the sole control. Retrofit an existing app:
#   `config update --merge --set 'runtime.workspace.enabled=true'` then `data-app deploy` (pins latest).
# Exactly one git source is required: --git-repo URL (external) OR --use-managed-git-repo (0.65.0+).
# --use-managed-git-repo provisions an EMPTY Keboola-hosted repo (POST useManagedGitRepo:true), writes
#   NO parameters.dataApp.git block, and forces --no-deploy (nothing to run yet). Mutually exclusive with
#   --git-repo and all --git-*/PAT auth flags. Full flow to a RUNNING managed-repo app (0.65.0+):
#   (1) create --use-managed-git-repo -> (2) `git-credentials-create --type http_token --permissions
#   readWrite` + `git push` code to the managed repo URL (from `git-repo`) -> (3) `data-app deploy`.
#   The platform injects the clone credentials at deploy time, so no credential wiring is needed.
#   deploy pins the LATEST configVersion. For a PURE managed repo (no git block yet), it first
#   backfills parameters.dataApp.git from the managed repo's URL, then pins the resulting version
#   (CLI-15) -- omitting configVersion alone does NOT provision the app's workspace;
#   grant provisioning is gated on that block's presence, not on configVersion. The deploy result
#   reports it (`git_backfilled`, `git_branch`, `warnings[]`). The branch written is `--git-branch`;
#   without it, `main` for an app with no runs, and a VALIDATION_ERROR before any write for an app
#   with runs (branch unknown: pass `--git-branch` with the branch the code is on). It has no effect
#   on a deploy that does not backfill. Push the managed repo's code to that branch.
#   Version gate lives in gotchas.md (no `(since vNEXT)` on `# ` lines). Use `data-app runs`
#   to debug a failed deploy (setup-phase failures produce no container logs).
# data-app calls go to the Data Science /v2 App Deployments API: deploy = POST /v2/apps/{id}/deployments
#   (pinned configVersion, --wait until it serves production), start = /resume, stop = /suspend
#   (wakes on the next request). Output has no desired_state / last_start_timestamp.
kbagent data-app deploy [--project NAME] --app-id ID [--config-version N] [--wait] [--timeout SECONDS] [--branch ID] [--git-branch BRANCH] [--copy] [--reveal]
kbagent data-app start [--project NAME] --app-id ID [--wait] [--timeout SECONDS]
kbagent data-app stop [--project NAME] --app-id ID [--wait] [--timeout SECONDS]
kbagent data-app delete [--project NAME] --app-id ID [--yes]
kbagent data-app password [--project NAME] --app-id ID [--copy] [--reveal] [--open]
# data-app password: never prints the password unless --reveal, so it does not go into an AI
#   agent's context. Project token only (static or session) -- the Manage token and its prompt are
#   gone. In a terminal (human mode) it waits for `c` to copy (Enter/Esc/q finishes, 120 s timeout);
#   without a terminal or with --json only --copy copies. Nothing copied -> exit 0,
#   password_delivered_to null, ui_url = the Keboola UI page that shows it. --reveal + --copy =
#   INVALID_ARGUMENT. Refuses a non-password app (VALIDATION_ERROR) and a null password (NOT_FOUND).
#   serve: GET /data-apps/{p}/{app}/password takes no X-Manage-Token; ?reveal=true adds `password`.
#   create --wait / deploy --wait deliver the password the same way once the app runs (shared
#   CopyOption / RevealOption + deliver_password in commands/_data_app_password.py); there
#   --copy / --reveal need --wait and a deploy (else INVALID_ARGUMENT, exit 2, no API call;
#   --dry-run applies the same rules and adds a `password_delivery` plan). Without a flag and
#   without the terminal prompt nothing is read (output as before). With a flag, JSON adds only
#   ui_url / password_delivered_to / password (--reveal); any failed read after the deploy is a
#   warnings[] entry, exit 0. The serve create / deploy routes are unchanged. BREAKING: scripts
#   reading `.data.password` from `data-app password` must add --reveal.
#   Version gate + agent rules: gotchas.md / AGENT_CONTEXT.
kbagent data-app logs [--project NAME] --app-id ID [--lines N] [--since ISO8601]
kbagent data-app runs [--project NAME] --app-id ID [--limit N]
kbagent data-app secrets-set [--project ALIAS] --app-id ID --secret '#KEY=VALUE' [--secret ...] [--secret-file PATH] [--branch ID] [--allow-plaintext-on-encrypt-failure] [--dry-run] [--no-hint-next]
kbagent data-app secrets-list [--project ALIAS] --app-id ID [--branch ID] [--show-fingerprint]
kbagent data-app secrets-get [--project ALIAS] --app-id ID --key 'KEY' [--branch ID]   # '#' optional; plain values return their value, encrypted return metadata only
kbagent data-app secrets-remove [--project ALIAS] --app-id ID --key 'KEY' [--key ...] [--branch ID] [--yes] [--dry-run]   # '#' optional
kbagent data-app writable-tables-list [--project ALIAS] --app-id ID [--branch ID] [--limit N]
kbagent data-app writable-tables-add [--project ALIAS] --app-id ID --table TABLE_ID [--table ...] [--branch ID] [--dry-run]
kbagent data-app writable-tables-remove [--project ALIAS] --app-id ID --table TABLE_ID [--table ...] [--branch ID] [--dry-run] [--yes]
# writable tables (AJDA-3994): the app writes back to Storage. Each is a {destination, unload_strategy:
#   direct-grant} entry of storage.output.tables (full-config read-modify-write, one PUT, no PUT when
#   nothing changed; status updated|unchanged, per table added|unchanged|conflict|removed). The platform
#   grants the app's workspace write access at DEPLOY (never auto-deployed: deploy_required + next_step)
#   and never creates a table: add and `create --writable-table` refuse a bad ID, a missing table or
#   bucket, an alias table, and a read-only, linked (sourceBucket) or external-schema bucket (VALIDATION_ERROR, exit 2;
#   create checks before POST /apps, and with --no-workspace). remove checks only the ID format.
#   warnings[] WORKSPACE_NOT_ENABLED (with the fix command; its config update always has --branch, 0 =
#   production) and GOVERNED_APP_REFUSES_WRITES. add/remove PUT with If-Match on the version read; a
#   412 whose read-back differs from the sent body is CONFIG_CHANGED (exit 1, retryable, nothing written).
#   list/add/remove (and their REST routes) read the app record first and work only in the app's own
#   branch: --branch / branch_id omitted = that branch; another
#   branch (0 and the default branch ID both mean production) is VALIDATION_ERROR (exit 2) before any
#   config read, table probe or PUT, --dry-run too. `targets`, next_step and the hint name the app's
#   branch (next_step `--branch 0` for a production app). The active branch is never applied. A
#   dev-branch app gets the grant only from `data-app deploy --branch <app branch>`: without --branch,
#   deploy reads the latest config version from production.
#   remove is destructive-class. create --writable-table (REST: `writable_tables`) also checks the
#   data-app.writable-tables-add permission. REST: GET|POST /data-apps/{p}/{app}/writable-tables, POST
#   .../writable-tables/remove, `writable_tables` on POST /data-apps/{p}. Version gate in gotchas.md.
kbagent data-app validate-repo --git-repo URL [--git-branch BRANCH] [--git-public/--no-git-public] [--git-pat-env VAR | --git-pat-file PATH] [--type python-js] [--strict]
kbagent data-app git-repo [--project NAME] --app-id ID
kbagent data-app git-credentials [--project NAME] --app-id ID
kbagent data-app git-credentials-create [--project NAME] --app-id ID --type ssh_key|http_token --permissions readOnly|readWrite [--public-key KEY | --public-key-file PATH] [--name LABEL] [--yes]
kbagent data-app git-auth-set [--project NAME] --app-id ID --git-auth organization [--git-repo URL] [--git-branch BRANCH] [--branch ID] [--dry-run]
# git-auth-set: switches an EXTERNAL repo to organization auth through POST git-repo/change (since 1.4.5; before,
#   a Storage PUT): it reads the stored git block and sends the same repository (or --git-repo) with
#   auth organization, the service removes username / #password / #sshKey. Needs an admin Storage token.
#   The block is read from the app's own branch; a --branch / branch_id that is another branch is
#   VALIDATION_ERROR (0 or the default branch ID = production), and `targets` names the app's branch. status switched|unchanged (also HTTP 204)|dry_run (`request`, was
#   `put_storage_config_preview`); a 409 reason / 403 maps like git-change; never deploys; refuses a managed repo (its message names git-change). serve: PATCH /data-apps/{project}/{app_id}/git-auth.
kbagent data-app git-change [--project NAME] --app-id ID (--git-repo URL | --managed) [--git-branch BRANCH] [--entrypoint FILE] [--git-auth organization|none | --git-username U (--git-pat-file PATH | --git-pat-env VAR | --git-pat-stdin) | --git-ssh-key-file PATH | --git-ssh-key-stdin] [--deploy] [--dry-run] [--yes]
# git-change (since 1.4.5): the way to make ANY Git-related change of an existing app (repository,
#   branch, entrypoint, Git auth), never an edit of the config Git section. POST /v2/apps/{id}/git-repo/change -- switches an app between a
#   Keboola-managed and an external repository (managed->external, external->managed, external->external).
#   Never copies code, never deploys (--deploy then deploys the returned config_version). Omitted branch /
#   entrypoint / auth keep the stored value; auth may be omitted only when the URL is the stored one. status
#   changed | unchanged (HTTP 204: nothing changed, exit 0; --deploy then deploys the LATEST version) |
#   dry_run (secrets masked). The app is read first (GET /v2/apps/{id}, hasManagedGitRepo), also for a dry
#   run and before the prompt; a failed read stops before the change. When the app leaves a managed
#   repository, dry run and result have data.warnings[] MANAGED_REPOSITORY_WILL_BE_DELETED (the repository
#   is deleted, its credentials stop working at once) and the prompt says so; `warnings` is [] otherwise.
#   Read timeout 180 s. A 5xx or read/write timeout of the change: "The switch may be done", run the same
#   command again, details.outcome_unknown + warnings, retryable false, no automatic repeat. A URL with
#   credentials is INVALID_ARGUMENT before any call. --deploy also needs data-app.deploy. Each 409 reason
#   (openDrafts, targetUnreachable, branchNotFound, appBusy, configurationChanged, configurationNotFound,
#   managedRepositoryNotFound) and a 403 (admin token needed) exit 1 with their own message and
#   details.reason. The client repeats a 409 appBusy (and, for git-change, configurationChanged) up to 3
#   times (1 s, 2 s, 4 s); deploy and git-credentials-create repeat appBusy the same way. Secrets come from a
#   file, stdin or an environment variable, never argv, and are never in the output. Destructive-class
#   (the command, so --deny-destructive blocks it also for a dry run).
#   serve: POST /data-apps/{project}/{app_id}/git-repo/change (target, repository, branch, entrypoint,
#   auth_type, username, password, ssh_key, dry_run).
# git-repo introspects the deployed-from git repo (sandboxes-service /v2/apps/{id}/git-repo); it returns 409 "no Git repository configured" until the app has been DEPLOYED at least once (git config syncs Storage->DS record at deploy). git-credentials* manage credentials for a MANAGED repo only; apps from `data-app create --git-repo` are external => git-credentials-create returns 409. http_token mints a ONE-TIME secret (shown once); credentials endpoints need an admin storage token.

kbagent component list [--project NAME | --all-projects] [--type TYPE] [--query QUERY]
kbagent component detail --component-id ID [--project NAME]
# component detail (since 0.90.0): the AI Service indexes the PUBLIC catalog only, so a private/
#   deprecated component the project can run (keboola.mcp-server-tool, keboola.data-apps) 404'd
#   there while `component list` showed it -- over `serve` as an HTTP 502. A NOT_FOUND now falls
#   back to the project's Storage component catalog; `documentation_source` ("ai_service" vs
#   "storage_catalog") tells the two apart and is present on BOTH paths. The fallback has NO
#   configuration examples (examples_count/row_examples_count always 0, schema_summary counts 0
#   unless the catalog entry ships a configurationSchema) -- check documentation_source before
#   reading 0 as "this component has none". NOT_FOUND still raised when both sources miss; a
#   non-404 AI Service failure is never masked. Over `serve`, ErrorCode.NOT_FOUND now maps to
#   HTTP 404 (was 502) on EVERY route -- branch on error.code, not on the status alone.
kbagent component sync-action ACTION_NAME --component-id ID [--project ALIAS] (--config-id ID [--row-id ID] | --config-data JSON | --config-data-file PATH) [--branch ID] [--timeout N]
# sync-action (0.73.0+): POST sync-actions.{stack}/actions; ACTION_NAME freeform (component-defined,
#   e.g. testConnection/getTables); --row-id shallow-merges row over root at TOP level only (row
#   parameters/storage keys replace root wholesale, MCP parity -- NOT deep merge); --config-data
#   sends explicit configData verbatim (skips fetch); branchId omitted from body for production.
# sync-action (0.89.0+, #620): the ROOT configuration's `authorization` and `runtime` blocks are
#   forwarded into configData too (root only -- a --row-id never overrides them; only when
#   non-empty, so a component without them sends the pre-0.89.0 body). authorization.oauth_api.id
#   is the broker reference the sync-actions service resolves + decrypts, so before 0.89.0 every
#   sync action on an OAuth/Service-Account component (e.g. keboola.ex-linkedin-ads) failed with
#   an opaque empty-body 400. MCP run_sync_action parity.
kbagent config examples --component-id ID [--project NAME] [--row]
kbagent config new --component-id ID [--name NAME] [--project NAME] [--output-dir DIR] [--push --no-files --description D --configuration JSON | --configuration-file PATH --no-validate --branch ID --dry-run --allow-plaintext-on-encrypt-failure]
# config new --push --output-dir (0.89.0+, #644): the written scaffold now records the created
#   config's ID (_keboola.config_id, quoted so numeric IDs stay strings) and is placed in the
#   subtree of the branch the config was ACTUALLY created in (--branch or active branch;
#   unregistered branches are added to the manifest like `sync pull --branch` would). Before,
#   the scaffold had no ID and always landed in the default branch tree, so the next
#   `sync push` created a DUPLICATE (34-config incident). With --configuration, the local file
#   mirrors the pushed encrypted body -- placeholders would overwrite the remote on next push.
#   The scaffold also records _keboola.base_config_hash (#792 E), the created config as the API
#   returned it, so `sync diff` compares it 3-way and push never overwrites an edit made in the UI.
#   Version gate in gotchas.md.

# sync: GitOps -- configs as local files. init/pull/push/diff are filesystem-local (no serve REST surface).
kbagent sync init [--project ALIAS] [--directory DIR] [--git-branching] [--adopt-existing] [--with-workspaces | --no-with-workspaces] [--with-snapshots | --no-with-snapshots] [--pr-mode [--ci [--runs-on LABEL ...]] | --no-pr-mode]
# `sync init --pr-mode --ci` (#1065 W20): after init runs sync pull, sync ci-init (default options) and
#   sync doctor, each with its own permission key; a failed step stops and names the steps done
#   (commands/_sync_init_ci.py). --ci without --pr-mode is USAGE_ERROR (exit 2). Exit 1 when a doctor
#   check fails. Version gate in gotchas.md.
# `sync init --with-snapshots` (#1065) sets the manifest key `syncSnapshots`: every pull writes read-only snapshots snapshots/table-triggers.json (production only), snapshots/notifications.json, snapshots/tokens.json at the tree root (services/_sync_snapshots.py). Allowlisted fields only: no token value, a webhook URL becomes url_scheme + url_host + url_sha256 (12 hex), emails kept; lastRun / lastUsed* / isExpired left out, items and keys sorted, an unchanged file is not rewritten. Any failing or partial source (API error, ConfigError, transport error, a payload that is not a list = INVALID_FORMAT, a token without canManageTokens -- the API answers 200 with only itself, checked via tokens/verify and the listing = ACCESS_DENIED) keeps its old file and is a SNAPSHOT_SKIPPED warnings[] entry (file, reason, error_code; project under --all-projects), exit 0. `pull --no-snapshots` skips them for one run. Push never reads snapshots/; `sync status` / `sync diff` list the files under `not_via_pr` (diff: summary.not_via_pr) while syncSnapshots is on. With --adopt-existing, --with-snapshots / --no-with-snapshots (and --with-workspaces / --no-with-workspaces) turn the key on / off and an omitted flag keeps it (spec A7). not_via_pr[].status is `read_only_snapshot`. Named snapshots, not state: state is a config's runtime state. Version gate for this entry lives in gotchas.md.
# `sync init --with-workspaces` (CLI-25) sets the manifest key `syncWorkspaces`: pull/diff/push/clone then also sync shared SQL workspaces (keboola.sandboxes with no parameters.id and runtime.shared true; Python/R and legacy SQL sandboxes stay skipped), config only (services/_sync_workspace.py). A `push --force` delete removes the workspace's SQL editor sessions (Editor service, client/editor.py) before the config, `push --dry-run --force` lists them, and a plain push holds the delete back under skipped_deletions; clone warns about workspace input tables missing in the target. With --adopt-existing it turns the key on in an existing manifest. Version gate for this entry lives in gotchas.md.
kbagent sync pull [--project ALIAS] [--all-projects] [--force] [--theirs] [--dry-run] [--with-samples] [--no-storage] [--no-snapshots] [--no-jobs] [--job-limit N] [--branch ID]
# `sync pull` auto-inits: if the target directory has no `.keboola/manifest.json`, pull runs `init` first, so a separate `sync init` is NOT needed for a first checkout. `sync pull --project X -d ./dir` on an empty dir writes the manifest and fetches the configs in one step.
# `sync pull --force` is conflict-aware (since 0.53.0): locally-modified config whose remote is UNCHANGED is preserved (delta stays pushable, never silently re-stamped); a true merge conflict (local AND remote both changed since last pull) aborts (exit 1, SYNC_CONFLICT, --json lists details.conflicts); local-untouched + remote-changed takes remote.
# `sync pull --theirs` (0.72.0+) is the supported reconcile path for a drifted tree: remote wins everywhere -- overwrites locally-modified configs/rows, restores deleted/missing files, resolves conflicts by taking remote (no abort). Since 0.72.0 plain pull also re-materializes a tracked config whose local dir was deleted (manifest<->disk invariant), so delete-dir-then-pull refetches; config-level isDisabled round-trips as sparse `is_disabled: true` in _config.yml (pull/diff/push).
kbagent sync status [--directory DIR]
kbagent sync ci-init [--directory DIR] [--kbagent-version VERSION] [--environment NAME] [--runs-on LABEL ...] [--plan-comment | --no-plan-comment] [--force] [--dry-run] [--verify [--project ALIAS]]
# sync ci-init --runs-on (#1065 b4): runner labels of every job in every workflow (default
#   ubuntu-latest; sync init --ci takes it too). Omitted: the runner of the existing workflows is kept,
#   also with --force (result runs_on, runs_on_source option|workflows|default); mixed or unwritable
#   runners = INVALID_ARGUMENT, exit 2 (sync/ci_existing.py). Workflows of another sync directory of the
#   repository: ALREADY_EXISTS naming it, also with --force / --dry-run. sync doctor compares with that
#   runner and puts --runs-on into its repair commands. --environment and --plan-comment /
#   --no-plan-comment are kept, refused (details.options) and repeated the same way. A runner other than ubuntu-latest adds the
#   warning RUNNER_SHARED_WITH_PRODUCTION (also sync init --ci), exit 0. Version gate in gotchas.md.
kbagent sync doctor [--directory DIR] [--project ALIAS] [--environment NAME | --workflow NAME]
# sync doctor (#1065 W18, read, filesystem-local + gh, no serve route): PASS/WARN/FAIL/SKIP per check with
#   the exact fix command: pr_mode, git_repository (origin on GitHub), github (gh can read
#   the repo), secrets KBC_TOKEN (deployment Environment only) + KBC_TOKEN_READONLY (names only:
#   gh secret list + actions/organization-secrets; a user-owned repository has none, read from
#   .owner.type once), push_token KBAGENT_PUSH_TOKEN (deployment Environment only, WARN when missing), variable KBC_STORAGE_API_URL (matches apiHost), environment (exists,
#   required reviewers), actions_pull_requests (can_approve_pull_request_reviews or KBAGENT_DRIFT_TOKEN),
#   branch_protection (classic + rulesets; FAIL when github-actions[bot] cannot push the state commit
#   and no push token), workflows (present, equal to sync ci-init output for the pinned version and
#   environment, plan comment on or off), kbagent_version (WARN, never FAIL, below
#   PR_MODE_MIN_VERSION -- a guessed 1.5.0 the release PR sets; a pre-release of it counts), project (token project == manifest project), project_marker (branch
#   metadata KBC.kbagent.prMode names this repo + sync dir; missing = WARN), preview (KBC_TOKEN_PREVIEW
#   only in the kbagent-preview Environment, which has required reviewers, when KBAGENT_PREVIEW=1),
#   last_apply (the KBC.kbagent.applyReceipt record of this sync dir: recovery_need -> FAIL naming
#   sync recover; partial/failed -> WARN). change detail reads the receipt (included_prs) on
#   origin/<base> and, after the merge, that record (apply_record); change finish names
#   OVERLAPS_OPEN_DRIFT / REMOTE_CHANGED_SINCE_BASE in its refusal. sync receipt prs|finalize and
#   sync recover are hidden CI-only commands (CI_ONLY_COMMANDS). Without gh / a project the
#   checks are SKIP. Exit 1 when a check fails (finish_items). `sync ci-init --verify` runs it after
#   writing (result key `verify`). services/sync_doctor_service.py. Version gate in gotchas.md.
# sync ci-init (#1065, PR mode): writes the workflows below into the git repo holding the sync dir.
#   kbagent-check.yml (PR): sync validate --changed + sync plan --format markdown with the
#   READ-ONLY secret KBC_TOKEN_READONLY on those two steps only (no token at job level, no write token
#   anywhere); plan as ONE PR comment whose first line is <!-- kbagent-sync-plan --> (gh api), or the job
#   summary with --no-plan-comment (a comment shows configuration to every repo reader); a plan over 60 kB
#   is cut on a UTF-8 boundary and the full plan uploaded as artifact kbagent-plan. Fork PR: only
#   sync validate --changed --offline, no token, no plan, no comment.
#   kbagent-apply.yml (push to gitBranching.defaultBranch, default main): concurrency group per project,
#   never cancelled; GitHub Environment --environment (default keboola-production); sync push
#   --activate-schedules --change-description "PR #N <sha> by <login>: <title>", NEVER --force:
#   skipped deletions go to the job summary. kbagent-apply-deletions.yml (workflow_dispatch, same
#   environment + concurrency group): sync push --force on the branch tip, approved by the environment
#   reviewers. Both apply workflows ALWAYS commit back only what the push rewrote under the sync dir plus
#   its .keboola/ with [skip ci]; optional deployment Environment secret KBAGENT_PUSH_TOKEN when branch protection blocks
#   github-actions[bot]. kbagent-drift.yml is scheduled hourly. GitHub can delay runs by hours.
#   Run manually for an immediate check (workflow_dispatch, own concurrency group per
#   project): sync drift --open-pr with KBC_TOKEN_READONLY. kbagent-drift-reject.yml (pull_request
#   closed only; runs only for an EXPLICIT rejection, D6 = B: closed, not merged, labels
#   kbagent-drift AND kbagent-reject already set at the close, head ref kbagent-drift/..., not a
#   fork). A plain close changes nothing; a label added after the close does nothing (reopen + close;
#   the `labeled` trigger started a second run that failed SYNC_CONFLICT, v5 E2E N2). Job `preview` (read-only token, no
#   environment) posts `sync reconcile --pr N --dry-run` as a PR comment (first line
#   <!-- kbagent-reject-preview -->: config, version now, version the PR was built from, action); job
#   `apply` (needs preview, in the environment) runs sync reconcile --pr N --yes with KBC_TOKEN,
#   then commits back. A failed preview (a refused config) stops it. preview: job permissions
#   contents read + pull-requests write, checkout persist-credentials false (reconcile --dry-run
#   then reads the origin/<base> the checkout wrote, warning BASE_NOT_FETCHED, when it cannot
#   fetch; a real reconcile never does, CONFIG_ERROR); the log gets status, error code + message,
#   warnings and refused configs (control chars removed, <=300 chars, never a `::` line start),
#   the PR comment the error code only. No workflow-level concurrency (GitHub admits a run into a group before job if: filters, so
#   a group shared with apply let any PR event replace a waiting apply); the apply job has a
#   job-level group per PR, kbagent-reject-<project>-<PR>, and relies on If-Match / the version guard
#   beside a running apply. KBC_TOKEN belongs in the environment's secrets (required reviewers,
#   deployment branch policy = base branch only); sync ci-init says so.
#   kbagent-preview.yml / kbagent-preview-cleanup.yml (W24, opt-in: jobs run only with repository
#   variable KBAGENT_PREVIEW=1): sync preview / preview-delete, see `sync preview` below.
#   kbagent-digest.yml (W21; Monday 06:00 UTC + workflow_dispatch, concurrency group per project,
#   fetch-depth 0): sync report --days 7 --format markdown (KBC_TOKEN_READONLY) -> sync digest-publish;
#   optional Slack post (summary + issue link) when secret SLACK_WEBHOOK_URL is set; a partial report is
#   published, then the job fails. The digest goes to the job summary and the kbagent-digest artifact
#   (digest.md only, never the raw report JSON) only in a private/internal repo. kbagent-check.yml has
#   two jobs: `check` (workflow permissions contents: read; validate, `owners generate-codeowners
#   --check` when OWNERS.yml exists, one `--json sync plan --format markdown` run) and `publish` (same
#   repo; the only job with issues/pull-requests write and no Keboola token: artifact kbagent-plan-data
#   -> comment + `sync pr-labels --file`, continue-on-error).
#   Templates: sync/ci_templates.py (WORKFLOWS tuple; digest + label step in ci_templates_digest.py);
#   third-party actions pinned by commit SHA. Local files only, permission class read like sync init, no
#   serve route. Version pinned (default: running; a dev build must pass --kbagent-version, else
#   INVALID_ARGUMENT exit 2). A differing existing file (compared CRLF->LF) = ALREADY_EXISTS exit 1
#   (details.files, nothing written) unless --force; no git repo, or .github / .github/workflows / a
#   target that is a symlink = CONFIG_ERROR exit 5. Version gate in gotchas.md.
kbagent sync diff [--project ALIAS] [--all-projects] [--directory DIR] [--branch ID]
kbagent sync push [--project ALIAS] [--all-projects] [--dry-run] [--force] [--allow-plaintext-on-encrypt-failure] [--branch ID] [--no-name-drift-warnings] [--change-description TEXT | --change-description-file PATH] [--activate-schedules] [--included-pr N ...]
# sync push --change-description / --activate-schedules (#1065, PR mode): --change-description
#   (or -file, - = stdin) is the Storage changeDescription of every config/row create and update of that
#   push (services/_sync_change_note.py, a ContextVar scoped to SyncService.push; cut to 65535 bytes,
#   start kept); without it the fixed texts stay and creates send none. --activate-schedules: after the
#   writes the keboola.scheduler configs THIS push created or updated are activated (POST /schedules),
#   and those an earlier push wrote but did not activate (manifest entry mark
#   schedule_activation_pending, set before the update; also in the apply record as schedules_pending
#   for a lost commit-back; retried also when nothing changed). A schedule the push did not write is
#   never touched; one SCHEDULE_NOT_REGISTERED top-level warning names the tracked ones it left alone
#   that are not registered, or with another cron/timezone/state (dry run too; the apply's job summary
#   shows it). sync reconcile activates the schedules it writes back (needs flow.schedule allowed); a
#   failed one joins schedules_pending of the apply record. The token needs an admin
#   token with project role admin/share (sync/ci_token_rights.py). The service applies the config's own
#   schedule.state, so a disabled one stays registered but paused (the UI's pause). Only a --force
#   delete deregisters (before the delete; kept when that fails). A schedule whose target was created
#   in the same push and whose new id could not be linked (schedule_target_link error, link_pending)
#   is not activated (services/_sync_schedules.py). Every failure is an errors[] item, exit 1.
#   Result: schedules_activated (with state) / schedules_deregistered; --dry-run reads the local files.
#   Production only (the API's isDefault branch, not manifest branches[0]): on a dev branch the flag is
#   INVALID_ARGUMENT, exit 2, before any write. An ignored keboola.scheduler is never touched. A new
#   data app's first version (made by the Data Science API) carries no change description: warnings[]
#   change_description_first_version. Manifest
#   `prMode: true` (sync/manifest.py, written only while true) changes no push default (spec S8):
#   --activate-schedules is always explicit. Each activation reports registration new|existing|unknown
#   from one GET /schedules (no paging, 1000 max; a failed or full read = unknown + warnings[]
#   SCHEDULE_LIST_UNAVAILABLE); schedules_summary {new, already_registered, unknown, deregistered} and the
#   headline ("N new, M already registered (updated)") never call a registered schedule activated;
#   --dry-run reads the list too. POST /schedules
#   is not retried (spec R3). A policy denying flow.schedule blocks --activate-schedules (exit 6).
#   sync clone never activates. No serve route (filesystem-local).
#   Version gate lives in gotchas.md.
# sync push --force (#792): push deletes remote configs and rows ONLY with --force; a plain push lists them
#   under skipped_deletions (+ skipped_deletions_reason), also in --dry-run, whose summary.deleted counts only
#   what push would delete. A config/row deleted on the remote since the last pull diffs as remote_deleted and
#   is never re-created (it lands in skipped). Version gate in gotchas.md.
# sync diff/push strict local files: a _config.yml (config or row) that is not valid YAML, is
#   empty / not a mapping, or has a top-level key outside version/name/description/is_disabled/
#   parameters/input/output/processors/_configuration_extra/_keboola is an errors[] entry
#   (change_type invalid_local_file, SYNC_LOCAL_FILE_INVALID, path). Its config and rows are held
#   (never created, updated or deleted, also with --force) and diff/push exit 1; before, a broken
#   tracked file read as deleted and push --force deleted the remote config (#827 item 9). Pull
#   keeps such a file. A missing description: equals ''; _description.md plus a different inline
#   description adds a DESCRIPTION_SHADOWED warning. `config new` writes top-level input/output,
#   not storage:. Version gate in gotchas.md.
# sync diff/push/pull and adopted files (#792 E): an untracked _config.yml whose _keboola.config_id
#   exists on the target has no baseline unless it records _keboola.base_config_hash; without one a
#   difference is a conflict (push skips it), two files with one id are both conflicts, and pull keeps
#   such a file with local changes (skipped) -- only --theirs overwrites it. Version gate in gotchas.md.
# sync push encryption (#792 F): every #-secret is encrypted before the first write, so an
#   ENCRYPTION_FAILED stops push before anything reaches the remote (the message ends with "Nothing
#   was pushed.") and a retry creates nothing twice. Version gate in gotchas.md.
# sync push update (#827): a `modified` config's PUT carries If-Match with the version diff read
#   (`remote_version`, also on modified changes; promote path: the target branch's version; none when
#   the listing has no version). A 412 reads the config back: exactly the sent configuration/name/
#   description/enabled state = done (a transport retry after a lost answer), else an errors[]
#   SYNC_CONFLICT (exit 1) with the local files and manifest entry untouched, and no later phase of
#   that push writes the config or its rows (Phase B row writes get their own SYNC_CONFLICT entry;
#   promote rebind and Phase C/D link recovery skip it). Push reads a config's
#   files once: a change while it reads is SYNC_LOCAL_FILE_CHANGED (nothing sent). An edit during
#   the PUT skips the writeback (warnings[] LOCAL_EDIT_DURING_PUSH; manifest records what was sent).
#   Stamps are hashes of the bytes push wrote (_config.yml, pyproject.toml), never a re-read; the
#   promote final stamp reuses them. Row PUTs and link backfill PUTs stay unconditional.
#   Version gate lives in gotchas.md.
# sync pull stale removal (#827): pull records each stale config/row folder, saves the manifest
#   without it and with `pendingRemovals`, then deletes; the final save keeps only failed deletes.
#   Diff/push treat a pending path (and below) as absent; the next pull finishes it first, only while
#   unchanged (else kept AND still recorded, warnings[] PENDING_REMOVAL_KEPT / PENDING_REMOVAL_FAILED;
#   a folder tracked again drops its record). A folder inside another planned one goes with it.
#   A record with an unsafe path (absolute, drive, `..`, unknown tree, escapes its tree, row outside
#   its rows folder) is dropped and never acted on (PENDING_REMOVAL_INVALID); a folder reached through
#   a symlink is not deleted and keeps its record; a record whose delete fails again stays; dry-run
#   pull lists records it did not process; commit re-checks each folder, an outer one with every
#   recorded folder inside it. A pending folder never hides a tracked config/row folder inside it.
#   Version gate lives in gotchas.md.
# sync push workspace delete (CLI-25): in a `syncWorkspaces` tree, a `push --force` that deletes a shared SQL workspace also deletes its SQL editor sessions (every user's, push branch) and their backend workspaces, which `config restore` does not bring back; `push --dry-run --force` lists them (warnings[] workspace_sessions), a plain push lists the workspace under skipped_deletions and touches no session. `--force` is destructive-class (FLAG_ESCALATIONS `sync.push --force`), so `--deny-destructive` / a cli:destructive deny blocks it while a plain push stays write-class. Version gate for this entry lives in gotchas.md.
# Partial failures change the exit code (#745): commands that collect per-item failures
#   and keep going exit 1 (was 0) when at least one item failed:
#   `sync push`, `sync push/pull/diff --all-projects`, `sync clone` (also `bucket_errors`),
#   `org setup`, `project refresh`, `project invite --file`, `workspace gc`,
#   `semantic-layer import/promote/build/edit metric`, `storage describe-batch --json`,
#   `flow schedule-remove` (new `errors[]` key, always present, empty when nothing
#   failed; a partial failure fills it and exits 1; when every schedule delete
#   fails it still raises `SCHEDULE_DELETE_FAILED`). Each of these, and the bulk
#   `storage` deletes, `storage file-tag`, `job terminate`, `auth register-projects`,
#   `token list --with-last-used`, `config detail` with several --project (now exit 1 on a failed
#   project) and the fan-out reads, ends its human output with one headline on stdout (CLI-50,
#   spec HO2), one form for all: `Success: 2 table(s) deleted.` /
#   `Failed: 1 of 3 projects. 2 project(s) read.` Every failed item is one `Error: <item>: <message>`
#   line on stdout before it (OutputFormatter.item_error / output.format_item_error), never a stderr
#   warning; contract cases in tests/test_cli_contract.py refuse any other form.
#   `sync push --all-projects` counts a project
#   whose push returned `errors[]` in `summary.failed`. The --json payload is emitted
#   BEFORE the exit; the items that succeeded stay written. A `--dry-run` of these
#   exits 1 when it reports a failed item, like the real run. `sync diff --all-projects`
#   exits 1 when a project failed. The other fan-out reads (`billing credits`, `job list`,
#   `schedule list`, ...) exit 1 too (CLI-45). The helper is `finish_items()` in
#   commands/_helpers.py: it emits the envelope or the per-item lines plus the headline,
#   then exits 1 when an item failed. The contract case output.multi-item-headline
#   allows `item_failure_exit_code()` only there. Version gate for this
#   entry lives in gotchas.md -- the placeholder cannot be written on these `# ` comment
#   lines (check_version_gates.py parses them as ATX markdown headings).
# sync push (since 0.91.0, #686): the manifest baseline `pull_config_hash` is stamped from the API
#   response (or a read-back), never from disk -- push-deployed multi-statement SQL transformations
#   (and anything disabled in the UI whose local YAML lacks `is_disabled`) no longer show permanent
#   phantom `~ REMOTE MODIFIED` drift in `sync diff`. Unreadable-after-write leaves the baseline
#   UNTOUCHED + a `warnings[]` entry (never a disk-derived fallback). One canonical script[] shape now
#   (one element = one statement) and `transform.sql` gains `/* ===== STATEMENT ===== */` markers when
#   semicolons cannot recover the boundaries -- which also closes a SILENT pre-0.91.0 rewrite that
#   collapsed such scripts to one statement (MULTI_STATEMENT_COUNT=1) while diff said "in sync".
#   Migration: entries carry `metadata.config_hash_version`; unversioned ones match leniently (pre-0.91.0
#   hash of the SAME remote counts as in sync, nothing else), and ONE `sync pull` per project migrates.
#   A pre-markers tree whose only difference from the remote is the lost boundaries is REFUSED per-change
#   with SYNC_LEGACY_BOUNDARY telling you to pull first; genuine edits push normally.
# sync diff/push (0.89.0+, #649): local side read from exactly ONE tree (target branch subtree, else main/); entries tracked on another branch's tree are excluded from the changeset and reported under orphaned[] + summary.orphaned (reasons + reconcile hints); fix with sync pull. Adopt-by-id is branch-aware.
# Ignored components (since 0.91.0, #689): keboola.mcp-server-tool joins keboola.sandboxes on ALWAYS_IGNORED_COMPONENTS (the MCP server's auto-created empty mcp-workspace-<hex> configs); the manifest field ignoredComponents (.keboola/manifest.json) is now LIVE and unions with the hardcoded set, honored by pull/diff/push. pull drops manifest entries + local dirs for a newly-ignored component, reported with action "ignored" (distinct from "removed" = deleted on remote); diff filters the local side too, so a stale dir for an ignored component can never classify as DELETED -- closes the delete-dir-then-push trap that used to destroy production keboola.mcp-server-tool configs.
# sync pull/diff/push refuse a directory of another project (CLI-31): the manifest project.id and apiHost must
#   match the --project project (also --all-projects), else CONFIG_ERROR (exit 5) naming both project IDs, before
#   any API call. A project without a stored project_id costs one token verification call. Copy configs between
#   projects with `sync clone`. Version gate lives in gotchas.md (no `(since vNEXT)` on `# ` lines).
# sync directory lock (#827 follow-up): init/pull (its auto-init too)/push/diff/status/branch-*/clone
#   (source while copied, unlocked when this user cannot write it; target for the whole clone), config new --output-dir into a tree (before
#   --push creates the config) and config rename --directory (before the remote rename) hold
#   .keboola/lock/sync.lock (an OS lock via filelock's native class, file kept, lock/ ignores itself
#   in git; per-thread ownership, the owner thread nests). A second run fails at once with
#   SYNC_DIRECTORY_BUSY (exit 1, conflict, retryable, details.directory/lock_file), also per project
#   under --all-projects; a lock kbagent cannot create is CONFIG_ERROR (exit 5). sync/dir_lock.py.
#   A folder without .keboola/: status/diff/push/branch-* stop with the no-manifest error first
#   (REFUSE); config new/rename decide at their start: no .keboola/ then = a plain folder for the
#   whole command (no lock, no manifest read or written). CREATE: init/pull.
#   Row precheck: push Phase B (services/_sync_push_rows.py) reads each parent before its first
#   row write; a version other than the diff's parent_remote_version (or push's own PUT answer),
#   a 412-readback update, a missing version or a failed read blocks its rows (errors[]
#   SYNC_CONFLICT or the read's code). The window after the check is not bounded. Version gate
#   lives in gotchas.md.
kbagent sync clone --source DIR --target ALIAS --target-dir DIR [--bucket-map FILE] [--variable-values FILE] [--instance-rename FILE] [--no-create-buckets] [--dry-run] [--branch ID]
# `sync clone` (0.63.0+) copies a reference synced tree into a fresh target project + parameterizes it: applies bucket_map / variable_values / instance_rename overrides (JSON/YAML files), then pushes so every config CREATEs fresh -- keboola.flow and keboola.orchestrator task configIds (and configRowIds), schedule targets, and transformation variable and shared-code links are remapped reference->ULID by push Phase C/D (`link_remaps` counts each kind; a link it cannot set is an `errors[]` entry, and a failed PUT is sent again by the next push). Schedules are never activated and data apps never deployed: `warnings[]` (also on --dry-run, human mode prints them) lists those, copied `KBC::` values the target cannot decrypt, and tasks that run a config not in the tree. Only the run that creates the configs reports them; a re-run returns `warnings: []`. Idempotent: re-run with an existing --target-dir reports no_changes. Fails fast if the target already contains the reference's configs (clone needs a fresh target). Override files must be flat {id: scalar} mappings (0.89.0+): a nested mapping/list/null value is rejected with CONFIG_ERROR naming the key + actual type, instead of being silently stringified into a bogus ID. `--branch` is optional on a fresh clone. It defaults to the target's production branch, resolved from the API like `sync init`. An active branch set with `branch use` on the target wins over production. Pass `--branch` only to target a dev branch of the target. Clone recreates the reference tree's storage buckets in the target from the `storage/buckets.json` pull export BY DEFAULT -- `--no-create-buckets` skips it. Idempotent: an existing bucket is skipped, a per-bucket failure is collected in `bucket_errors`, a linked (shared) bucket is linked to the same source as in the reference (listed in `linked_buckets`; the source's sharing settings decide, a refused link lands in `bucket_errors`). Only the buckets are created, never their tables or data (the export carries no table data). Version gate in gotchas.md.
kbagent sync branch-link [--project ALIAS] (--branch-id ID | --branch-name NAME) [--directory DIR]
kbagent sync branch-unlink [--directory DIR]
kbagent sync branch-status [--directory DIR]
kbagent sync validate [--project ALIAS] [--directory DIR] [--branch ID] [--changed] [--strict] [--offline]
kbagent sync plan [--project ALIAS] [--directory DIR] [--branch ID] [--format text|markdown]
# sync validate / plan (#1065, PR-mode PR checks; read-class, write nothing, no serve route:
#   filesystem-local like sync init/pull/push). Logic in services/sync_check_service.py +
#   _sync_validate.py / _sync_risk.py / _sync_tree.py; commands in commands/_sync_check_cmd.py.
#   validate reuses the write-path checks: check_local_files (SYNC_LOCAL_FILE_INVALID; also a
#   non-mapping _configuration_extra, per file, never an abort), validate_conditional_flow /
#   check_flow_configuration (INVALID_FLOW_DEFINITION), the component schema of config new --push
#   (services/_component_schema.py: CONFIG_SCHEMA_INVALID, a WARNING unless --strict -- Storage does
#   not enforce schemas; `enum: []` (sync-action dropdowns) is skipped; rows against
#   configurationRowSchema when published; a component the AI Service has no detail for (404) is a
#   skipped_checks note, never an error; messages name keyword + constraint only, never a value,
#   and every '#' value is redacted -- config new --push gets the same messages; an unreadable or
#   malformed schema, or no keboola.flow schema, is SCHEMA_UNAVAILABLE, an error with --strict), the
#   Scheduler's own rules (services/_scheduler_rules.py, mirroring keboola/scheduler's validator:
#   5-field cron or an @macro, timezone checked case-insensitively against the bundled `tzdata`
#   package (a runtime dependency; never the host tz database), state, required target keys, no
#   unknown keys) plus the
#   target in the tree (a moved config keeps its id) or the project (INVALID_SCHEDULE), a '#' key with
#   a plaintext value (not KBC::, not exactly one {{ vault.KEY }}; SYNC_PLAINTEXT_SECRET, paths only), local_select_skips (warning).
#   A new keboola.scheduler config whose target the project already schedules is DUPLICATE_SCHEDULE
#   (one scheduler listing; a warning, an error with --strict; plan adds it to warnings[]).
#   An unknown component is a skipped_checks note. --changed: only configs whose files differ from the
#   manifest baseline, plus new ones (offline). The project and its active branch / git mapping pick
#   the tree in every mode; --offline (or no registered project, OWN_PROJECT_DEFAULT_COMMANDS) only
#   skips the network checks, listed in skipped_checks (a schedule target it could not look up too).
#   Without a project (and without --offline) a CHECKS_SKIPPED warning says so and the headline
#   counts the checks not run; `tree` names the branch tree read and what chose it. Every error
#   counts as a failed item; exit 1 on any error (finish_items).
#   plan = SyncService.diff + plan_push(force=False) + create_refusals + add_select_skips, the steps of
#   push --dry-run; a create push refuses (and its rows) moves from changes to refused_creates. Adds
#   action/risk (OPERATION_REGISTRY["sync.push"] = write, FLAG_ESCALATIONS["sync.push --force"] =
#   destructive), changes_what_runs (flow/scheduler) and impact (scope local_tree: flows running a
#   changed config -- a flow task with componentId + configId and type job or no type, transitively
#   through flows that run flows, new configs by their placeholder id
#   -- and schedules starting a changed/impacted flow); skipped_deletions, conflicts, remote_changes
#   and remote_only (new in Keboola) apart; the headline counts items (changes + held-back configs). --format markdown: stdout is only the document, starting with the line
#   `<!-- kbagent-sync-plan -->` (names escaped: no markup, HTML or @mention); the HO2 headline goes
#   to stderr there. Exit 1 when errors[] is non-empty. Version gate in gotchas.md.
kbagent sync report [--directory DIR] [--project ALIAS] [--days N] [--stale-days N] [--format text|markdown]
# sync report apply_evidence[].changes[] shows apply-time PR evidence, self-declared actor, history_status and output_verification. Unknown evidence stays unverified.
# sync report (#1065, PR mode): read-class, filesystem-local (no serve route), takes no
#   directory lock. "Who changes what, how often, what breaks": git history of the sync directory
#   in the window (--days, default 7): commits per author / top-level folder / config,
#   merged PRs (merge "Merge pull request #N" or squash "... (#N)"); Drift commits ("drift:")
#   and Drift PRs (branch kbagent-drift/...), plus `gh pr list --label kbagent-drift` counts when
#   gh works (else warnings[] GH_UNAVAILABLE); .keboola/direct-writes.log entries (JSON lines
#   time/command/reason/user/outcome; missing file = none); jobs in error joined to the
#   configuration version that ran (result.configVersion; new client get_config_version, one
#   GET .../versions/{version}) and to `PR #N` in its changeDescription
#   (else pr_reason); production keboola.flow configs with no commit for --stale-days (90) and no
#   description, and flows with no cron schedule and no table trigger (cross-project not checked).
#   --project follows the T1 chain; with no project the Keboola sections are skipped (NO_PROJECT
#   warning) -- OWN_PROJECT_DEFAULT_COMMANDS. A failed Keboola read goes to errors[] and exits 1
#   after the full report. --format markdown prints a weekly digest (under --json: data.markdown).
#   With OWNERS.yml: `ownership` per team/service and unowned.ownerless_flows (see sync owners below).
#   Counts are labelled activity, never productivity. Failures filter on endTime; versions are
#   read one by one (budget 50 reads/run, VERSION_READ_BUDGET_REACHED); a failed version read is an
#   errors[] entry, a 404 a pr_reason. A shallow clone (GIT_SHALLOW_CLONE) or failed git read
#   (STALE_FLOWS_UNKNOWN) reports no stale flows. Version gate lives in gotchas.md.

# change (#1065, PR mode): a sync tree whose manifest has `prMode: true` (set by
#   `sync init --pr-mode`, which implies --git-branching; `--adopt-existing --pr-mode` turns both on
#   in an existing manifest) takes changes only through git. A change is a git branch: `change
#   start TITLE` creates it from gitBranching.defaultBranch (default main), named after the title
#   (-2, -3 on a collision), and records the title and base commit in the branch's git config
#   (branch.<name>.kbagentChange / kbagentChangeBase / kbagentChangeCarried = sync files already
#   uncommitted at start). TITLE is required. --with-dev-branch checks sync.branch-link. create and
#   finish take --dry-run (finish prints the commit, push and PR plan). Verbs per spec N2.
#   `--with-dev-branch` also links a Keboola dev branch like `sync branch-link` (failure = warning).
#   `change finish` encrypts every plaintext # value in the changed _config.yml files (written
#   back), commits ONLY .keboola/ and the manifest branch folders with the title, pushes to origin
#   and opens the PR with gh (title, body = changed configs; --draft; --no-pr). Without gh: the
#   compare URL as a warning, exit 0. Idempotent: commit, pushed branch and open PR are reused.
#   Before the push, finish refuses (CHANGE_REFUSED, key paths, never values) when a commit in
#   base..HEAD holds a plaintext # value (squash: git reset --soft <base>), and a non-string value
#   under a # key. `change delete` (destructive; --dry-run, --yes) refuses while a carried file is
#   uncommitted, keeps .keboola/direct-writes.log, resets the tree, returns to the base branch and deletes
#   the change branch (a pushed branch stays). create/finish/delete refuse (CHANGE_REFUSED, exit 1)
#   on a detached HEAD, inside another change / without one, or with uncommitted files outside the
#   sync tree; a failed git/gh call is GIT_COMMAND_FAILED. All four are local git: no serve route.
#   PR-mode commands (the sink, services/_config_sink.py): `config row-create/row-update/
#   row-delete` (services/_config_rows.py, _config_sink_rows.py), `flow schedule`, `flow update`,
#   `config update`, `transformation edit` run inside such a tree of their project, on production,
#   read and write the local files (a new schedule = a folder without an id, schedule_id
#   local:<path>, nothing activated) and return sink "local", production_unchanged, change,
#   files_changed; on the base branch they are USAGE_ERROR naming `kbagent change create`.
#   `--direct --reason TEXT` writes to the API as before, appends a line to
#   .keboola/direct-writes.log (JSON Lines: time, command, reason, user, outcome; written after the
#   API call) and adds a DIRECT_WRITE warning (`<cmd> --direct` is destructive
#   in FLAG_ESCALATIONS). A dev-branch target writes to the API with NOT_VIA_PR. Results mask
#   plaintext # values (`***`); `transformation show` reads the local tree. Unsupported config, flow and transformation writes are refused.
#   Other non-staged writes go to the API and adds a top-level NOT_VIA_PR warning
#   (commands/_pr_mode.py, hooked in LeafCommand.invoke; http post/patch/delete included; not
#   for --dry-run, job run, flow run). A guard rail, not a lock (ADR 0002): outside the tree,
#   --direct and serve write production. Warning codes: NOT_VIA_PR, DIRECT_WRITE,
#   CHANGE_DESCRIPTION_IGNORED, GH_PR_NOT_OPENED, DEV_BRANCH_NOT_LINKED.
#   PR mode covers only CLI invocations (D1): `kbagent serve` routes never write the
#   tree's files, whatever the server's working directory (sync/pr_mode.cli_invocation).
#   Project marker (#1065 W17, D5 = B): `sync init --pr-mode` writes Storage branch metadata
#   KBC.kbagent.prMode on the default branch (JSON repo = origin normalized to host/owner/repo,
#   sync_dir, enabled_at, enabled_by = "kbagent"; parsed strictly as untrusted, else an invalid marker
#   that still counts but whose text is never shown), `--no-pr-mode` turns PR mode off in the manifest and deletes it (marker step
#   result `marker.status` written|unchanged|replaced|failed|removed|absent; failed = warning
#   PR_MODE_MARKER_NOT_WRITTEN, replaced = PR_MODE_MARKER_REPLACED, exit 0). FLAG_ESCALATIONS:
#   `sync.init --pr-mode` write, `sync.init --no-pr-mode` destructive. Outside the project's PR-mode
#   tree (another folder, a non-PR-mode tree, another machine) and on every `kbagent serve` request
#   (sync/pr_mode.mark_serve_request, set by ResponseMetaMiddleware) a PR-mode command to
#   production of a marked project is PR_MODE_PROJECT (exit 1, HTTP 409; details.marker), except CLI
#   `--direct --reason` (DIRECT_WRITE, no log file there); a dev-branch target writes with
#   NOT_VIA_PR (CLI only); a dry run never reads the marker. Every other write/destructive command
#   or route of a marked project adds NOT_VIA_PR (REST: Kbagent-Warnings header,
#   server/pr_mode_guard.py). The marker is read once per process (services/pr_mode_marker.py:
#   one GET, no retry, 5 s read timeout, single flight per project, cached 300 s, a failed read 30 s);
#   a failed read fails OPEN (PR-mode write: PR_MODE_MARKER_UNKNOWN, CLI warnings[] / REST header).
#   Checked projects: CLI --project (active project when omitted) + config clone --target-project;
#   REST {project}, every ?project=, body project / target_project, form project, else the active one. Reads never read it; SDK / direct service calls are not checked.
#   `prMode: true` changes no `sync push` default (spec S8): --activate-schedules stays explicit.
#   A production sync push in a PR-mode tree lists each change it holds back as a conflict in errors[]
#   (change_type conflict, SYNC_CONFLICT, exit 1), and every other local change it cannot apply
#   (edited and deleted in Keboola = remote_deleted, an encrypted value only that git did not provably
#   make = secret_edit, also in sync plan errors[]; a provable one is a modified change with
#   secret_only, services/_sync_secret_edits.py; files it
#   does not read = SYNC_LOCAL_FILE_INVALID; services/_sync_unapplied.py); the receipt is `partial`
#   exactly when errors[] is non-empty. sync push / pull (dry run too) on a `change create` branch are
#   CHANGE_REFUSED unless the target is a dev branch (_sync_branch_resolve.refuse_on_change_branch).
#   In a PR-mode tree the read sync commands resolve a `change create` branch with no dev-branch link to
#   production (sync/pr_mode.is_change_branch); other unlinked git branches stay refused, except
#   by sync plan / sync validate, which treat every unlinked branch of a PR-mode tree as production
#   and say so (plan warning UNLINKED_BRANCH_PRODUCTION, validate tree.chosen_by).
#   A PR-mode command target the tree does not track is NOT_FOUND (merge the Drift PR / sync pull);
#   `flow schedule` reads production once and refuses (CHANGE_REFUSED) an untracked schedule.
#   Version gate lives in gotchas.md.
kbagent change create TITLE [--directory DIR] [--with-dev-branch] [--project ALIAS] [--dry-run]
kbagent change detail [--directory DIR]
kbagent change finish [--summary TEXT | --summary-file PATH] [--directory DIR] [--draft] [--no-pr] [--project ALIAS] [--dry-run] [--skip-checks] [--return-to-base]
# (since vNEXT) A new PR requires `change finish --summary "what changes and why"` or `--summary-file PATH` (`-` reads stdin).
# Write the business result in the owner's language. Omit it for `--no-pr` or to keep an existing summary.
# Supplying it again replaces only that block. Attribution below it is self-declared. The title is the change title.
# Configuration names and deletions stay visible. The plan appears once, in CI's comment or in the description if comments are off.
# Drift PRs show who edited what in Keboola and when (UTC), field differences and line counts.
# Merge to keep the edit. To restore the approved version, add `kbagent-reject` before closing.
# change finish (W20): first sync validate --changed (offline without a project) on the PRODUCTION
#   tree/branch (commands/_change_checks.py); a validate error refuses (CHANGE_REFUSED, nothing
#   committed, --skip-checks skips the checks) except SYNC_PLAINTEXT_SECRET (finish encrypts it:
#   checks.validate.will_encrypt). sync plan runs after the encryption and commit, masked with the
#   tree's former plaintext values, and goes into a new PR body only when kbagent-check.yml does not post
#   plan comments (one switch: ci-init --no-plan-comment); a plan that cannot run is a
#   PLAN_NOT_AVAILABLE warning. sync plan --format markdown masks the same way. The result
#   is kept in git config branch.<b>.kbagentChangeChecks; the plan Markdown (without its marker line,
#   cut at 40000 chars outside tables, body at 60000, sent with --body-file) goes into the body of a NEW pull request without a CI comment. --return-to-base checks out the base
#   branch after the PR was opened or found (or with --no-pr); a failed checkout is a
#   RETURN_TO_BASE_FAILED warning. change detail adds last_checks, pull_request (number, url, state,
#   draft, checks passing|failing|pending|none), overlapping_drift_prs, receipt (after the merge: the
#   newest origin/<base> .keboola/receipts/*.json naming the PR, no fetch), next_step, warnings
#   (GH_STATUS_UNAVAILABLE; no gh = warning). services/_change_status.py. Version gate in gotchas.md.
# PR-mode project default (W20, commands/_pr_mode_project.py, hooked in LeafCommand._invoke before
#   use_active_project): inside a PR-mode tree (from --directory, else the cwd) a command with one
#   target --project uses the tree's registered project (project_source pr_mode_tree; after
#   KBAGENT_PROJECT, before the active project). A --project or KBAGENT_PROJECT naming another
#   project: a write/destructive/admin command is PROJECT_MISMATCH (exit 5) before it runs; a read
#   runs with a PROJECT_OUTSIDE_TREE warning (warnings[]; one stderr line in human mode). Same split
#   for an omitted one when no registered project is the tree's (unless one has no project_id, or
#   --offline). Not for project/
#   auth/org/permissions/agent/dev-portal commands, not for serve. Version gate in gotchas.md.
kbagent change delete [--directory DIR] [--dry-run] [--yes]
kbagent sync receipt prs [--directory DIR]
kbagent sync receipt finalize [--directory DIR] [--persisted | --not-persisted] [--receipt NAME] [--dry-run]
kbagent sync recover [--project ALIAS] [--directory DIR] [--dry-run]
# Apply receipts and recovery (#1065 W14; services/_sync_apply_receipt.py, sync_receipt_service.py,
#   sync/apply_receipt.py; filesystem-local, no serve route). A production `sync push` in a
#   PR-mode tree (prMode: true; not --dry-run, not a dev branch) first reads the apply record
#   (branch metadata KBC.kbagent.applyReceipt on the default branch). When the last apply did not
#   finish (status started: killed) or created configs/rows the tree does not track by id or by a
#   pending_creates record, it refuses with APPLY_RECOVERY_REQUIRED (exit 1, details.missing) before
#   any write. With --change-description it also writes .keboola/receipts/<UTC>-<sha>.json and the
#   record: `started` before the first write, then ok/partial/failed (also on an exception or
#   Ctrl-C) with configs (change type, version, schedule, error), created, included_prs
#   (--included-pr) and state_persisted. `sync receipt prs` = the PRs merged (first-parent merge and
#   squash subjects) since the newest ok receipt's source_sha (else HEAD only; RECEIPT_RANGE_UNKNOWN
#   when that commit is missing) and the change description: `PR #N <sha> by <login>: <title>`,
#   `PRs #41, #42 <sha> by a, b: <t1>; <t2>`, or `Commit <sha> by <author>: <subject>`. `receipt
#   finalize` sets state_persisted on a local receipt (read-class like ci-init). `sync recover`
#   (write) writes pending_creates for each listed create the tree lacks (killed run or unknown
#   outcome: matched by name among objects created since it started minus
#   APPLY_RECOVER_CLOCK_MARGIN_SECONDS; two matches or no creation time = error; data apps = manual)
#   and sets the record to `recovered`; push then adopts each id (#926). One record per sync
#   directory (key suffix = hash of the directory), with project_id, cut to APPLY_RECORD_MAX_CHARS.
# Live E2E fixes (#1065 v5): `receipt prs` takes the PR author only from GitHub's API (`gh pr view`,
#   RECEIPT_PR_VIEW_ATTEMPTS, no retry on 404/rate limit/signed out; then `gh api
#   .../commits/<sha>/pulls`); the merge commit gives the title only (services/_sync_receipt_prs.py;
#   PR_INFO_FALLBACK, prs[].source; titles/logins cleaned + capped). Its range starts at Keboola's
#   record when newer than the last ok receipt file (RECEIPT_RECORD_UNREAD). A no-op apply closes
#   the record (no_op: true) first, then removes its started receipt file (receipt.file_written
#   false: no state commit); receipt names carry 6 random hex. A pending_creates folder: diff marks
#   pending_create_id, and adopt (summary.adopt, leaves remote_only) only at remote version 1;
#   another version is a refused create (SYNC_CONFLICT, like push); push counts it in `adopted`. A change holds OWNERS.yml and the
#   CODEOWNERS file GitHub honours (OWNERSHIP_FILES_CHANGED warning, PR body and plan markdown
#   line); the check workflow's paths: filter lists the CODEOWNERS paths. With an OWNERS.yml,
#   change finish regenerates CODEOWNERS (generate_codeowners) and commits it (result `codeowners`;
#   --dry-run would_change; a render failure is CHANGE_REFUSED before any commit). sync init --pr-mode returns
#   next_step for the OWNERS.yml example. config new without --push gets no NOT_VIA_PR. The CLI
#   PR_MODE_PROJECT envelope fills error.project (KeboolaApiError.project). Version gate in
#   gotchas.md.
#   Creates gone from Keboola need no recovery. Reconcile pushes skip the guard (guard_apply=False).
#   sync drift trusts only the version ranges receipts record (description rule only without
#   receipts); a 412 in PR-mode push says the config changed in Keboola after review.
#   Version gate in gotchas.md.
# Overlap blocking (#1065 W15, services/_sync_overlap.py, PR-mode trees only): sync plan and
#   sync validate (online) add errors OVERLAPS_OPEN_DRIFT (a touched config is in an open Drift PR
#   of this project + sync dir, all pages via gh api --paginate; the PR of GITHUB_REF / the event
#   file is skipped by number, cross-repository PRs ignored; gh missing = skipped_checks note,
#   but an error when GITHUB_ACTIONS=true) and REMOTE_CHANGED_SINCE_BASE (a touched config is a
#   conflict / remote change / deleted in Keboola / has a row added there); --offline notes both. sync drift dismisses the approvals
#   of a Drift PR whose versions it changed (gh api; failure = DRIFT_APPROVAL_NOT_DISMISSED warning)
#   and says so in a comment.
kbagent sync owners generate-codeowners [--directory DIR] [--dry-run] [--check]
kbagent sync pr-labels --pr N [--file FILE | --project ALIAS] [--directory DIR] [--dry-run]
kbagent sync digest-publish --file FILE [--directory DIR] [--allow-public] [--dry-run]
# Review follow-ups (#1077): digest-publish --file (`-` = stdin, spec I1/I2) refuses a PUBLIC repo
#   (gh repo view; CONFIG_ERROR, nothing posted) unless --allow-public (never in the workflow); archive
#   markers count only in comments of github-actions[bot] or the token's own login. generate-codeowners:
#   component rules expand against the configs on disk (read_local_tree); a rule without handles = bare
#   line (clears earlier owners); block kept after every hand-written line (moved to the end if one
#   follows; other kbagent blocks do not count); CODEOWNERS_OVERRIDES_MANUAL per overridden hand line;
#   line endings kept per file; mode kept; a symlink at the file, the temp file (mkstemp) or any parent
#   dir, or a path outside the repo, is refused; --check exits 1 (status out_of_date); `meta_owners`
#   own OWNERS.yml, CODEOWNERS, .github/workflows/kbagent-*.yml; `version` must be the int 1; `rules` /
#   `teams` of the wrong type (also an empty mapping) are refused. sync plan: rows are owned by their
#   parent config dir; held-back deletions get owners and cross-team impact. pr-labels --file
#   (`-` = stdin) reuses the check job's plan (OWN_PROJECT_DEFAULT_COMMANDS); PR files via
#   `gh api --paginate .../pulls/N/files`. `sync plan --json --format markdown` adds data.markdown.
# Ownership + leadership visibility (#1065 W21/W25): read-class (they change GitHub or a local file,
#   never Keboola), filesystem-local, no serve route. OWNERS.yml at the sync dir root (sync/owners.py):
#   version 1, teams {name: {github: [...]}}, rules [{path GLOB | component ID-GLOB, team, service,
#   github?}]; path relative to the production tree, matches a config dir or a parent, `*` within a
#   segment, `**` across; LAST matching rule wins. `sync init --pr-mode` (also --adopt-existing) writes a
#   commented example, never over an existing file. sync plan: `owner` per change + `ownership`
#   {checked, teams, cross_team (flow of team A runs a changed config of team B), unowned}; sync report:
#   `ownership` {teams, services: config_commits + failures} and unowned.ownerless_flows /
#   owners_checked (Unowned production split: no owner / no trigger / stale). Invalid OWNERS.yml =
#   OWNERS_FILE_INVALID warning there, SYNC_LOCAL_FILE_INVALID in generate-codeowners (also a symlinked
#   or non-UTF-8 CODEOWNERS, unbalanced markers). generate-codeowners writes one block `# BEGIN kbagent
#   owners: DIR` .. `# END kbagent owners: DIR` into the CODEOWNERS GitHub reads (.github/, root, docs/;
#   default .github/CODEOWNERS), keeps every other line (CRLF kept), appends the block when absent;
#   component rules expand to config dirs; OWNERS_RULE_UNMATCHED / OWNERS_NO_GITHUB warnings.
#   pr-labels: computes sync plan, then gh: kbagent-change (not on kbagent-drift/... or a kbagent-drift
#   PR), risk:write|risk:destructive (any delete incl. skipped_deletions), area:<type> from the plan and
#   the PR's files; removes stale risk:*/area:*; creates missing labels ("already exists" = success,
#   existing colors kept); PR not OPEN = PR_NOT_OPEN warning. digest-publish: --file = the --json
#   output of `sync report --format markdown`; ONE issue per sync dir, label kbagent-digest, first body
#   line <!-- kbagent-digest -->, meta line {week, directory}; body replaced, a previous ISO week kept as
#   ONE comment (archive marker, so a retry never posts it twice), closed issue reopened, pinned
#   (DIGEST_NOT_PINNED warning), duplicates = DIGEST_DUPLICATE_ISSUES warning (oldest open used); body cut
#   at 60000 chars; returns `summary` for Slack. Both: no signed-in gh = GH_UNAVAILABLE warning, exit 0;
#   another failed gh call = GIT_COMMAND_FAILED. change finish adds kbagent-change + area:* to its PR
#   (failure = GH_LABELS_NOT_SET warning). Version gate in gotchas.md.
kbagent sync pr-mode-status [--project ALIAS] [--directory DIR]
# sync pr-mode-status (#1065 W17, read): the project marker read fresh (KBC.kbagent.prMode; a failed
#   read is an error here, unlike the write guard) plus the sync tree at --directory: pr_mode,
#   marker {repo, sync_dir, enabled_at, enabled_by} | null, marker_key, tree {directory, pr_mode,
#   same_project, matches_marker}. No serve route (compares with the caller's local tree).
#   Human: "PR mode on" / "PR mode off".
# PR mode naming (#1065): the 1.5.0 betas called the mode code-first / gitops. The old forms are
#   refused, not aliased (DEPRECATIONS, removed_in 1.5.0): `sync init --gitops` / `--no-gitops`,
#   `sync gitops-status`, `sync reconcile --from-pr`. A manifest with the beta key "gitops" is
#   LegacyPrModeManifestError (CONFIG_ERROR, exit 5; sync/manifest.py), refused by the root
#   command's PR-mode hook for every command but `sync init`; `sync init --adopt-existing
#   --pr-mode` / `--no-pr-mode` drop the key. The marker key is KBC.kbagent.prMode only; init
#   --pr-mode / --no-pr-mode delete a leftover KBC.kbagent.codeFirst (result
#   marker.legacy_marker), `sync doctor` project_marker WARNs while it exists. The log is
#   .keboola/direct-writes.log (JSON key direct_writes, warning DIRECT_WRITE); the beta file
#   break-glass.log is not read. NOT_GOVERNED is NOT_VIA_PR, not_governed is not_via_pr, the
#   coverage class "Governed" is "Via pull request". Version gate lives in gotchas.md.
kbagent sync drift [--project ALIAS] [--directory DIR] [--gap-minutes 60] [--open-pr] [--dry-run]
# sync reconcile and sync drift-merge are CI-only (W20): hidden from `kbagent sync --help` and the
#   manifest (CI_ONLY_COMMANDS in scripts/check_cli_spec.py), documented in `kbagent context sync`.
kbagent sync reconcile [--project ALIAS] [--directory DIR] (--component-id C --config-id ID | --pr N [--component-id C --config-id ID]) [--dry-run] [--yes]
kbagent sync drift-merge --pr N --pr M [--pr ...] [--directory DIR] [--dry-run]
# sync drift / reconcile / drift-merge (#1065, PR mode D2): filesystem-local, no serve route.
#   Production = the branch the Storage API marks isDefault (BaseService.production_branch_id), never
#   manifest.branches[0]. A Drift PR block `<!-- kbagent-drift {...} -->` (configs, base_versions,
#   last_change, changes, project_id, directory) is validated strictly; each command only uses blocks of
#   its own project + sync directory, and only PRs whose head is `kbagent-drift/...` in this repository
#   (not a fork) on the base branch (else a DRIFT_PR_SKIPPED warning, or INVALID_ARGUMENT).
#   Classes follow spec S1 (effect on Keboola): drift (also --open-pr) and drift-merge are read, they
#   change only git and GitHub; reconcile is destructive. The verbs are outside the N2 list (see PR).
#   drift (--dry-run needs --open-pr): `sync
#   diff` vs production; remote_modified / remote_deleted configs and rows and remote_only configs are
#   drift. A config that also differs locally (config or any row) is DRIFT_CONFLICT, never in a PR:
#   a conflicts[] item naming `sync reconcile --component-id C --config-id I`, exit 1 (b5 D3).
#   History (list_config_versions, shared with #1068): versions newer than the open PR's recorded
#   version, else than the last commit of the config dir; "PR #N " / "deletions started by " (formerly "deletions approved by ") versions
#   (#1069 / #1067 workflows) and reconcile's own "Drift rejected: PR #N (kbagent sync reconcile)" /
#   "kbagent sync reconcile" are not drift (a deleted config's author/time come from the trash), and a config whose newer versions all are is skipped
#   (summary.git_originated); a failed history read = one cascade (DRIFT_HISTORY_UNAVAILABLE).
#   Cascades: gap >= --gap-minutes starts one; a config in an open Drift PR joins it; the first new
#   cascade joins the NEWEST Drift PR within the gap only if it has no submitted review.
#   --open-pr: refuses off the base branch, with uncommitted changes, or when HEAD != a fresh
#   origin/<base>; needs gh (GH_UNAVAILABLE, exit 5). Pull --theirs on a scratch copy, then per
#   cascade a worktree from origin/<base> (or the PR's / an orphan branch's head), only the configs
#   actually written go into the commit and the block, plaintext `#` values are masked
#   (DRIFT_PLAINTEXT_SECRET; `sync diff`/`push` treat a file still holding the mask as invalid:
#   errors[] SYNC_LOCAL_FILE_INVALID naming the key, _sync_local_files.masked_secret_keys), commit "drift: N change(s) by A (HH:MM-HH:MM UTC)" + the block, push,
#   open (label kbagent-drift) or update. An unreviewed PR gets its generated section replaced (text
#   outside the markers kept); a reviewed one only its block, plus a comment listing the new
#   changes. A branch pushed whose PR could not be opened is reused next run (found by the block in
#   its last commit; never a branch with a merged or closed PR). An open Drift PR whose branch is
#   behind origin/<base> is rebuilt from origin/<base> (only `drift:` commits on it: force-with-lease,
#   action rebuilt; else a replacement PR, the old one unlabelled and closed; nothing left after the
#   rebuild: unlabelled and closed, action closed_empty). Report mode lists
#   configs already held by an open PR as summary.in_open_prs. git/gh failures: errors[]
#   GIT_COMMAND_FAILED (stderr URL credentials redacted, ssh BatchMode), exit 1.
#   reconcile (destructive): reads the configs from a fresh origin/<base> in a temporary worktree,
#   never the working tree (ConfigError when it cannot). --pr N: only a CLOSED, not merged Drift
#   PR labelled kbagent-reject (else INVALID_ARGUMENT: a plain close changes nothing, W16); `sync drift
#   --open-pr` creates the kbagent-reject label; a block config the PR's files do not touch is refused. A version other than the PR's (or
#   unknown) is errors[] SYNC_CONFLICT; configs added/deleted in Keboola and configs with a row deleted
#   in Keboola are refused (never deleted/restored/re-created); rows added in Keboola are deleted
#   (the prompt says so). `sync push --force` on a scratch copy holding only those configs, the
#   push's own listing re-checked (GuardedClient), If-Match. An encrypted-value-only difference is
#   written too (scratch entries carry reconcile_write). Afterwards the working tree's baseline of
#   what it wrote is refreshed where its files equal Keboola (result `baseline`, else warning
#   BASELINE_NOT_REFRESHED; services/_sync_in_sync.py, the same rule sync pull applies) (b5 D1).
#   drift-merge: copies the others' configs into the first PR's branch, unites
#   the blocks (refused on two base versions or two scopes: SYNC_CONFLICT), edits the first PR,
#   closes the others (a failed close is a DRIFT_PR_NOT_CLOSED warning; a re-run skips a closed PR
#   whose configs the target holds). New error codes: GH_UNAVAILABLE, GIT_COMMAND_FAILED. Version
#   gate lives in gotchas.md.
kbagent sync preview --pr N [--values] [--project ALIAS] [--directory DIR] [--repo OWNER/NAME] [--run-flows] [--timeout SECONDS] [--dry-run] [--format text|markdown]
kbagent sync preview-delete --pr N [--project ALIAS] [--repo OWNER/NAME] [--directory DIR] [--dry-run] [--yes]
# (since vNEXT) Preview compares production and dev-branch row counts. `new` means production returned 404 and `unknown` means unreadable.
# Without branched storage the outputs cannot be compared. Values are off by default. In a private GitHub repository
# `KBAGENT_PREVIEW_VALUES=1` passes `--values` and exposes small table contents to every repository reader.
# Both tables must fit 20 rows and 8 columns. Matching uses the primary key or a unique first column.
# Without a unique key the comment lists removals and additions. A successful run alone does not verify the result.
# sync preview (#1065 W24, PR mode): write-class (IMPLIED_OPERATIONS: sync.push, job.run,
#   branch.create, branch.delete), filesystem-local, no serve route. Changed configs = files that
#   differ from the manifest baseline (offline, as validate --changed). What runs comes from the
#   COMPONENT ID only, never the folder (services/_sync_preview_jobs.component_kind): *-transformation
#   (-vN) run, flows with --run-flows, ex-/wr-/other never (skipped[]); at most PREVIEW_MAX_JOBS (20),
#   the rest skipped + warnings[] PREVIEW_JOBS_CAPPED. None to run = no branch, no push (no_changes /
#   nothing_to_run). Branch kbagent-pr-<N> is stamped at creation: description
#   `kbagent-preview {"pr": N, "repo": R}` (R = --repo, else the origin remote of --directory, GitHub
#   -> owner/name; none = INVALID_ARGUMENT). Only branches with that exact stamp are deleted (never
#   reused: configs an earlier preview created have IDs only that run knew); an unstamped one of that
#   name = PREVIEW_BRANCH_FOREIGN (exit 1, never deleted). Busy check before a delete: every page
#   (500) of created/waiting/processing/terminating Queue jobs, matched on branchId (the search has no
#   branch filter); a job there or > 40 pages = PREVIEW_BRANCH_BUSY (exit 1, retryable). Then
#   SyncService.push of a temp COPY of the tree with branch_override (promote path, never --force);
#   the working tree and manifest are never written. Each config runs under its DEV-BRANCH entry
#   from the copy's manifest; none (push conflict, remote change, push error) = errors[] not_pushed,
#   never the production version. Jobs run sequentially via JobService.run_job(kill_on_timeout=False)
#   in one --timeout budget (default 1800; the first job always starts with >= 10 s); past it
#   `timeout` (keeps running), later `not_started`. Row counts read right after each job (table
#   detail in the dev branch of result.output.tables, else the output mapping). The markdown comment
#   never quotes a job/push error message (status, duration, link, generic text). preview-delete
#   (destructive, asks unless --yes; --dry-run): same stamp + busy rules; none = not_found, exit 0.
#   Workflows (sync/ci_templates_preview.py): kbagent-preview.yml (same repo, matching paths,
#   opened/synchronize/reopened without a label when KBAGENT_OUTPUT_CHECK is set, otherwise
#   label kbagent-preview required). Cleanup on close with label or contract, or workflow_dispatch.
#   Both opt in via KBAGENT_PREVIEW=1 and run in Environment
#   kbagent-preview with secret KBC_TOKEN_PREVIEW ONLY (no repo-level fallback; the environment MUST
#   have required reviewers: a PR can edit the workflow), one never-cancelling concurrency group per
#   PR. New error codes: PREVIEW_BRANCH_BUSY, PREVIEW_BRANCH_FOREIGN. Version gate lives in gotchas.md.

kbagent dev-portal identity add --alias A --username U [--password P | --password-stdin]
                                [--role-hint vendor|admin] [--vendor V] [--portal-url URL]
kbagent dev-portal identity list
kbagent dev-portal identity remove --alias A
kbagent dev-portal identity edit --alias A [--username U] [--password P|--password-stdin]
                                 [--role-hint H] [--vendor V] [--new-alias N]
kbagent dev-portal identity use ALIAS
kbagent dev-portal identity current
kbagent dev-portal identity verify [--identity A]

kbagent dev-portal list --vendor V [--identity A]
kbagent dev-portal get --app VENDOR.APP_ID [--identity A]

kbagent dev-portal create --vendor V (--data JSON | --data-file PATH) [--identity A] [--dry-run]
kbagent dev-portal patch --app VENDOR.APP_ID (--data JSON | --data-file PATH | --property KEY (--value V | --value-file F))
                         [--identity A] [--dry-run]
kbagent dev-portal upload-icon --app VENDOR.APP_ID --file PATH [--identity A] [--dry-run]
kbagent dev-portal publish --app VENDOR.APP_ID [--identity A] [--dry-run]
kbagent dev-portal deprecate --app VENDOR.APP_ID [--identity A] [--dry-run]
# All writes require an interactive random-code TTY confirm; no --yes / no env bypass.
# Since v0.51.1: --role-hint is validated (vendor/admin) and load-bearing -- admin identities route
# `patch` to PATCH /admin/apps/{app} (permissive schema). Vendor + admin-only field => fail-fast preflight.
# --password-stdin works on TTY (hidden prompt) AND on a pipe (reads to EOF).

kbagent encrypt values [--project ALIAS] --component-id ID (--values JSON | --values-file PATH) [--output-file PATH]

kbagent semantic-layer model list [--project P]
kbagent semantic-layer model create [--project P] --name N [--description D] [--sql-dialect Snowflake] [--scope project|organization|targeted] [--target-project ALIAS|ID ...]
kbagent semantic-layer model delete [--project P] --model M [--yes]
kbagent semantic-layer show [--project P] [--model M] [--type dataset|metric|relationship|constraint|glossary]
kbagent semantic-layer search-context [--project P] [--pattern G ...] [--type model|dataset|metric|relationship|constraint|glossary|all] [--limit N]
kbagent semantic-layer schema [--project P] (--type model|dataset|metric|relationship|constraint|glossary [--type ...] | --all)
kbagent semantic-layer get-context [--project P] --context-id ID
kbagent semantic-layer validate [--project P] [--model M] [--deep]
kbagent semantic-layer export [--project P] [--model M] [--output PATH]
kbagent semantic-layer diff (--project-a A | --file-a PATH) (--project-b B | --file-b PATH) [--model-a M] [--model-b M]
kbagent semantic-layer add metric [--project P] [--model M] --name N --sql SQL --dataset TABLE_ID [--description D] [--yes]
kbagent semantic-layer add dataset [--project P] [--model M] --name N --table-id TABLE_ID [--description D] [--grain G] [--primary-key COL ...] [--deep-fields] [--fqn FQN]
# dataset fqn (#761): `add dataset` and `build` read the fqn from the table's Storage location --
#   the owning bucket's backendPath, surfaced as `sql_path` / `backend_path` on `storage table-detail`.
#   They used to hardcode a "KEBOOLA" database that exists in no project, so every consumer pasting
#   the fqn into SQL failed. A LINKED bucket's path names the SOURCE project's database + schema;
#   swapping in the consuming project's database does not resolve either. `add dataset` now needs
#   the table to exist (one table-detail call) unless `--fqn` supplies the value verbatim; a table
#   whose location Storage does not report fails with VALIDATION_ERROR. `build --types-workspace`
#   queries INFORMATION_SCHEMA in that same database/schema. `validate --deep` warns FQN_MISMATCH
#   on stored fqns that differ (pre-fix models); repair via export -> fix fqn + metric sql -> import
#   --overwrite. Version gate lives in gotchas.md (no `(since vNEXT)` on `# ` lines).
kbagent semantic-layer add relationship [--project P] [--model M] --name N --from TABLE_ID --to TABLE_ID --on EXPR [--type left|inner]
kbagent semantic-layer add constraint [--project P] [--model M] --name N --constraint-type inequality|equality|range|composition|exclusion|temporal|conditional --rule "EXPR" --metric M [--metric ...] [--severity error|warning|info]
kbagent semantic-layer add glossary [--project P] [--model M] --term TERM --definition D
kbagent semantic-layer edit metric [--project P] [--model M] --name N [--new-name N2] [--new-sql SQL] [--new-dataset TABLE_ID] [--new-description D] [--yes]
kbagent semantic-layer edit dataset [--project P] [--model M] --name N [--new-name N2] [--new-description D] [--new-grain G]
kbagent semantic-layer edit constraint [--project P] [--model M] --name N [--new-name N2] [--new-rule "EXPR"] [--new-constraint-type T] [--new-severity error|warning|info] [--new-metric M ...]
kbagent semantic-layer edit relationship [--project P] [--model M] --name N [--new-name N2] [--new-from TABLE_ID] [--new-to TABLE_ID] [--new-on EXPR] [--new-type left|inner]
kbagent semantic-layer edit glossary [--project P] [--model M] --term TERM [--new-term TERM2] [--new-definition D] [--yes]
kbagent semantic-layer remove metric [--project P] [--model M] --name N [--yes]
kbagent semantic-layer remove dataset [--project P] [--model M] --name N [--yes]
kbagent semantic-layer remove constraint [--project P] [--model M] --name N [--yes]
kbagent semantic-layer remove relationship [--project P] [--model M] --name N [--yes]
kbagent semantic-layer remove glossary [--project P] [--model M] --term TERM [--yes]
kbagent semantic-layer import [--project P] --file PATH [--model M] [--type T ...] [--dry-run] [--overwrite] [--scope project|organization|targeted] [--target-project ALIAS|ID ...]
kbagent semantic-layer promote --from-project A --to-project B [--from-model M] [--to-model M] [--type T ...] [--dry-run] [--yes] [--scope project|organization|targeted] [--target-project ALIAS|ID ...]
kbagent semantic-layer build [--project P] [--model M] --table-id TABLE_ID [--table-id ...] [--name N] [--dry-run] [--keep-on-failure] [--output PATH]
kbagent semantic-layer token --encrypt [--project P] --component-id C
# scope (PSGO-140, new): visibility scope for a semantic-layer item -- "project"
#   (owner only), "organization" (every project in the org), or "targeted" (owner +
#   explicit --target-project grants). --scope/--target-project are also accepted by `model
#   create` and every `add <kind>` above. --scope omitted: `model create` makes a "project"
#   item, `add <kind>` INHERITS its model's scope (an org-level model gets org-level children;
#   a targeted model, its target projects); an inherited organization scope is permission-gated
#   like a typed one, and a non-org-admin gets a 403 on it (pass --scope project). `import`,
#   `promote` and `build --model` create their NEW items at the target model's scope the same way
#   (same gate: FLAG_ESCALATIONS `semantic-layer.import|promote|build --scope organization`);
#   `import` / `promote --scope` (+ --target-project) override it, e.g. `--scope project` for a
#   non-org-admin under an org-level model; items they overwrite keep their own scope. Item names are unique per object type across ALL
#   models of a project (ALREADY_EXISTS says "in this project"), so a model cannot be copied into
#   a second model of the same project under the same item names. An item stored at schema version
#   1.0.0 (created before 0.97.0) cannot be elevated: the error names the stored version and the
#   fix (export, delete, create again, import). --target-project takes a registered alias OR a
#   numeric project ID (repeated once per project; an alias must be on the owner's stack);
#   without --scope targeted it exits 2. With --scope targeted and no --target-project: a real
#   terminal launches an interactive picker over the other projects on the stack; --json fails
#   fast (exit 2). A bad alias/ID/--scope/--type is a usage error (exit 2), never a traceback.
#   Creating directly at --scope organization requires the organization-admin ROLE (403
#   otherwise) -- an ordinary token instead uses `scope request-create` + an org-admin's
#   `scope set --scope organization`. Elevation is ONE-WAY (no downgrade endpoint), which is why
#   every `--scope organization` (here and on `model create` / `add <kind>`) is destructive-class
#   (FLAG_ESCALATIONS). `edit` (a PATCH of only the keys passed, #833; `status` updated|unchanged, R6) and `import --overwrite` /
#   `promote` (a whole-record PUT) update in place: an item
#   keeps its id, scope, grants and pending elevation request. `scope add|remove` merge into the
#   grants client-side (not atomic; refused from a project that does not own the item, because
#   the server hides the grants from a non-owner -- use `scope set --target-project` there).
#   Verbs follow the CLI spec (#791): get / add / remove / set / request-create / request-cancel /
#   request-list; `scope set` takes exactly ONE of --scope organization, --target-project (replace
#   the whole list) or --clear. 1.0.0 renamed `request-delete` to `request-cancel` (spec S1: it
#   cancels a pending request, no Keboola object is deleted; permission key
#   semantic-layer.scope.request-cancel); the old name is a removed command (DEPRECATIONS).
kbagent semantic-layer scope get [--project P] --type model|dataset|metric|relationship|constraint|glossary --context-id ID
kbagent semantic-layer scope add [--project P] --type T --context-id ID --target-project ALIAS|ID [--target-project ...]
kbagent semantic-layer scope remove [--project P] --type T --context-id ID --target-project ALIAS|ID [--target-project ...]
kbagent semantic-layer scope set [--project P] --type T --context-id ID (--scope organization | --target-project ALIAS|ID [...] | --clear) [--dry-run] [--yes]
kbagent semantic-layer scope request-create [--project P] --type T --context-id ID
kbagent semantic-layer scope request-cancel [--project P] --type T --context-id ID
kbagent semantic-layer scope request-list [--project P] --type T [--limit N] [--offset N]
# scope over `kbagent serve`: GET/PUT /semantic-layer/scope/{context_id}, POST/DELETE
#   .../target-projects, PUT/DELETE .../elevation-request, GET /semantic-layer/scope/elevation-requests;
#   POST /semantic-layer/models and /items/{kind} take `scope` + `target_projects`.
kbagent semantic-layer reference-data list [--project P] [--model M]
kbagent semantic-layer reference-data get [--project P] (--reference-data-id ID | --dimension D)
kbagent semantic-layer reference-data set [--project P] [--model M] --dimension D (--members JSON | --members-file PATH) [--dataset-id T] [--description X]
kbagent semantic-layer reference-data delete [--project P] --reference-data-id ID [--yes]
# Alias: `kbagent sl ...` (hidden) is equivalent to `kbagent semantic-layer ...`.
# semantic-layer READS work with any valid, non-disabled, non-expired Storage token
#   (0.97.0, PSGO-282): the Metastore no longer requires a master token for GET/List. WRITES
#   (add/edit/remove/import/promote/build/scope add|remove|set) still need a project-admin token
#   (master token or any admin-role user token) -- a non-admin token 403s on the write. Before
#   PSGO-282 the Metastore's auth gate rejected EVERY valid non-master token, including reads,
#   with an opaque 401 "Failed to create project scope" (#711, MasterTokenRequiredError swallowed
#   server-side); kbagent still reclassifies exactly that 401 to MISSING_MASTER_TOKEN (exit 3) as
#   a safety net for a deployment that predates the fix. Other unexplained 401s anywhere map to
#   AUTH_REJECTED instead of the false "Invalid or expired token" (INVALID_TOKEN stays for 401s
#   that DO blame the credential). Version gate for this entry lives in gotchas.md -- `(since
#   0.97.0)` cannot be written on these `# ` comment lines (check_version_gates.py parses them as
#   ATX headings).

kbagent rls list --project P [--limit N]
kbagent rls detail --project P --policy-id ID
kbagent rls schema --project P
kbagent rls create --project P --table-id TABLE_ID --rules JSON|@file|- [--default JSON|@file|-] [--dialect snowflake|bigquery] [--scope targeted|organization] [--target-project ALIAS|ID ...] [--dry-run] [--yes]
kbagent rls update --project P --policy-id ID [--table-id TABLE_ID] [--dialect snowflake|bigquery] [--rules JSON|@file|-] [--default JSON|@file|-] [--target-project ALIAS|ID ... | --clear-target-projects] [--dry-run] [--yes]
kbagent rls delete --project P --policy-id ID [--dry-run] [--yes]
kbagent rls setup --project P [--dialect snowflake|bigquery] [--rules JSON|@file|-] [--scope targeted|organization] [--target-project ALIAS|ID ...] [--yes]
kbagent rls bind --project P --workspace-id ID [--rls-policy UUID ...] [--cls-policy UUID ...] [--stack-id STACK] [--dry-run]
kbagent rls unbind --project P --workspace-id ID [--stack-id STACK] [--dry-run] [--yes]
kbagent rls bindings --project P [--workspace-id ID]
kbagent rls bindings-sweep --project P [--older-than DAYS] [--dry-run | --yes]
kbagent rls subject --project P
# rls subject: your own RLS subject `keboola|<user id>` from the token verification (`admin` block) of the
#   project token -- no Manage token (project member-list stays the way to another member's id). Read-class.
#   An administrator's own token has one (a personal token or an `auth login` session).
#   JSON {alias, project_id, token_id, token_description, user_id, user_name, subject, message}; human mode
#   prints only the subject on stdout. A token without a user: subject null + message, exit 0 (human mode:
#   nothing on stdout, a warning on stderr, so scripts use --json and test `subject`).
#   REST: GET /rls/{project}/subject. Version gate lives in gotchas.md.
# rls bind/unbind/bindings/bindings-sweep: a `policy-binding` metastore object restricts ONE governed
#   workspace to some of the project's rls/cls policies; named by the workspace KID
#   `KID:<stack>:project-<id>:workspace-<id>`. No binding = the workspace gets EVERY policy of the
#   project; a binding is an allowlist: it never opens a table none of its policies covers, but a policy it
#   leaves out (an organization one too) stops applying, so it can loosen access (a cls-only binding drops
#   every rls-policy: all rows for the readers a cls-policy names); Query Service re-reads it on every governed query,
#   so a change applies to the next query. `bind` is an idempotent upsert (PUT replaces both lists),
#   validates first (>=1 policy, every UUID readable as an rls/cls policy of the project, the workspace
#   exists in production or a dev branch; a non-governed login type is only a warning) and prints the
#   KID. --stack-id (env KBAGENT_STACK_ID) is REQUIRED: no API exposes the stack segment (it is the
#   Helm `keboolaStack` of Query Service, not derivable from the stack URL), it must equal
#   Query Service's QUERY_RLS_STACK_ID (AWS dev: dev-keboola-aws-eu-west-1); a wrong one writes a
#   binding nothing reads, so the workspace silently keeps every policy. A Data App is NOT bound
#   here: its policies are the app configuration `runtime.workspace.rlsPolicies` and
#   `runtime.workspace.clsPolicies` (independent lists of 1-100 policy UUIDs each; an app with neither is not
#   governed; a changed list needs a redeploy), set with
#   `config update --merge` and `data-app deploy`; the deploy is refused unless the project has the
#   `row-level-security` feature and the app logs in every path with OAuth/OIDC (no `password` provider,
#   no public path). `bind` never writes an app KID. `unbind` is destructive-class
#   (looks the binding up, then confirms). `bindings-sweep` only reports unless --yes (destructive via
#   FLAG_ESCALATIONS): orphaned = a workspace KID of this project whose workspace 404s in production
#   and every dev branch AND last updated more than --older-than days (default 30) ago; any other
#   check error is a failed item (exit 1), never a delete; app KIDs are never swept. References to a
#   binding cannot be checked first (no reverse-reference API); the metastore refuses (409) a delete
#   a reference blocks. A bound policy cannot be deleted (onDelete restrict): `rls delete`/`cls delete`
#   then names `rls bindings`. REST: GET /rls/{project}/bindings, PUT|DELETE
#   /rls/{project}/bindings/{workspace_id} (stack_id required), POST /rls/{project}/bindings/sweep.
#   Version gate lives in gotchas.md.
# rls: row-level security policy authoring, metastore-backed (`rls-policy` object type,
#   one object per protected table, named by it). SCOPE: `targeted` by default (the schema's own
#   default: the owning project plus --target-project grants); `--scope organization` governs the
#   table in EVERY project of the org (the enforcement applies every listed policy; only a workspace
#   binding or a Data App's policy lists can leave it out) and is
#   destructive-class (FLAG_ESCALATIONS); there is no project scope. WHO: a project admin may
#   write `targeted` policies of its own project without grants; grants and organization scope
#   need the organization-admin role (403 otherwise). Enforced by the Query Service policy engine on a
#   governed workspace (`workspace create --governed`; Query Service always enforces a governed
#   workspace, in every project; the MCP server creates its own governed workspace). Policy schema 1.2.0 (the metastore default where deployed; AJDA-3680): a rule selects
#   readers by `subjects` (`<idp>|<sub>`; an administrator behind a Storage token is `keboola|<user id>`,
#   yours: `rls subject`) or IdP `groups`, never by email (`principal`/`principals` are refused with INVALID_ARGUMENT, exit 2; stored 1.0.0/1.1.0 policies still show them, flagged legacy); within a policy every rule matching one
#   identity applies and the conditions combine with OR; several policies on one table combine
#   with AND (a policy added to an already readable table narrows it; a binding that leaves one out loosens it again); a reader with no identity is always refused;
#   the wildcard `"*"` (sole entry of `subjects`/`groups`) matches every identified reader and is how a table is opened to everyone under default deny; in a governed workspace
#   a table with no rls-policy and no cls-policy is not readable (an ordinary reader gets an empty result, an
#   administrator behind a Storage token the 403 refusal; a cls-policy alone opens the table for the readers it
#   names: all rows, its columns);
#   `--default` is the condition for an identified reader no rule matches (absent = no rows for an ordinary reader, the 403 for an administrator;
#   {"false": true} = no rows for both; to remove a default, recreate the policy). `dialect` is left out of a
#   new policy unless --dialect is passed (optional from schema 1.1.0; the engine does not read it);
#   a --dialect other than the project backend is refused; a schema that requires it (1.0.0) or
#   could not be read gets the project backend. --rules is a JSON array of
#   {subjects|groups, condition}; condition is a declarative primitive tree
#   (column/op/value comparisons, in/not_in, is_null/is_not_null, and/or nesting, {"true": true}
#   or {"false": true}) -- never a free-text predicate; a null comparison is refused (use
#   is_null); `value: {"$identity": "email"}` / `values: {"$identity": "groups"}` are resolved
#   per reader by the enforcement. Typed ranges (policy schema 1.3.0+, services/_rls_typed_range.py):
#   gt/gte/lt/lte need `type` number|date|text (date: optional `format` YYYY-MM-DD default,
#   MM/DD/YYYY, DD.MM.YYYY, ISO8601) and a value written like the cells, checked locally exactly as
#   the engine does; an uncastable cell hides the row. The version is the policy's: create = the
#   default schema, update = the stored one; below 1.3.0 `type`/`format` are refused, unknown
#   (schema unreadable) = only the present keys are checked. `rls setup` asks the type for a range
#   on 1.3.0+. Version gate lives in gotchas.md. `update` reads the policy, validates the MERGED result, then PATCHes
#   only the changed keys (grants first; when the PATCH then fails the old grants are put back and
#   the error says whether that worked); the result is re-read. `delete` is destructive-class.
#   `--dry-run` previews with columns quoted like the enforcement (the Query Service policy
#   engine), but it is not the enforcement. `rls setup` is interactive-terminal-only
#   (under --json / no TTY: INVALID_ARGUMENT, exit 2) and has no REST route. REST: POST
#   /rls/{project}, PATCH /rls/{project}/{policy_id}, DELETE ...?dry_run=; body field
#   `target_projects` (alias or ID). A stack whose metastore predates the schemas answers
#   NOT_FOUND. New error code: INVALID_RLS_POLICY. Version gate for this whole entry lives in
#   gotchas.md -- a `(since vNEXT)` tag cannot be written on these `# ` comment lines
#   (check_version_gates.py parses them as ATX markdown headings).

kbagent cls list --project P [--limit N]
kbagent cls detail --project P --policy-id ID
kbagent cls schema --project P
kbagent cls create --project P --table-id TABLE_ID --rules JSON|@file|- [--dialect snowflake|bigquery] [--scope targeted|organization] [--target-project ALIAS|ID ...] [--dry-run] [--yes]
kbagent cls update --project P --policy-id ID [--table-id TABLE_ID] [--dialect snowflake|bigquery] [--rules JSON|@file|-] [--target-project ALIAS|ID ... | --clear-target-projects] [--dry-run] [--yes]
kbagent cls delete --project P --policy-id ID [--dry-run] [--yes]
# cls: column-level security policy authoring (`cls-policy` object type, one object per
#   protected table), sibling of `rls`: same scope default, write permissions, dialect check,
#   partial update and permission classes. --rules is a JSON array of
#   {subjects|groups, visible_columns: [col, ...]} objects -- an allowlist projection
#   (masking is not supported); within a policy an identity several rules match sees the union
#   of their columns, several policies intersect; no `--default`. `--dry-run` prints each selector's projection. No `setup`
#   wizard; the REST routes under /cls/{project} mirror /rls.
#   New error code: INVALID_CLS_POLICY. Version gate lives in gotchas.md.

kbagent http get PATH [--timeout SECONDS]
kbagent http post PATH [--body JSON | --body-file PATH] [--timeout SECONDS]
kbagent http patch PATH [--body JSON | --body-file PATH] [--timeout SECONDS]
kbagent http delete PATH [--timeout SECONDS]
# `http` talks to the running `kbagent serve`. Requires KBAGENT_SERVE_URL +
# KBAGENT_SERVE_TOKEN env vars (auto-injected into AI-agent / cli_command
# subprocesses by the scheduler). Use this from inside a scheduled agent
# task instead of forking another `kbagent` CLI process tree.

kbagent agent list
kbagent agent show --task-id ID
kbagent agent create --name NAME [--description D] [--cron CRON] [--manual] [--enabled/--disabled] (--type ai_agent --cli CLI --prompt P [--extra-arg ARG ...] [--timeout SECONDS] | --type cli_command --argv ARG [--argv ARG ...] [--timeout SECONDS] | --definition JSON | --definition-file PATH) [--trigger-task-id ID --trigger-on success|error|always]
kbagent agent update --task-id ID [--name N] [--description D] [--cron C] [--enabled/--disabled] [--manual/--auto] [--clear-trigger] [--trigger-task-id ID --trigger-on success|error|always]
kbagent agent delete --task-id ID [--yes]
kbagent agent run --task-id ID [--stream] [--runtime-prompt TEXT] [--runtime-input JSON | --runtime-input-file PATH]
kbagent agent runs --task-id ID [--limit N]
kbagent agent run-detail --task-id ID --run-id ID
kbagent agent run-events --task-id ID --run-id ID
kbagent agent test (--type ai_agent --cli CLI --prompt P | --type cli_command --argv ARG ... | --definition JSON | --definition-file PATH) [--name N] [--stream] [--timeout SECONDS]
kbagent agent cron-preview --cron "0 6 * * 1" [--count N]
kbagent agent prompt-improve --goal "..." [--draft "..."] [--cli claude|codex|gemini] [--project ALIAS] [--extra-arg X ...] [--stream/--no-stream]
# `agent` reads/writes <config_dir>/agents.json directly (offline-first, no
# serve required for CRUD + ad-hoc run). The cron loop that fires scheduled
# tasks still requires `kbagent serve` running. Two action flavours
# (ai_agent / cli_command) mirror the /agents REST surface
# byte-for-byte. A task is --task-id, a run --run-id (run-detail /
# run-events), like --job-id in the rest of the CLI (spec A3). 1.0.0
# removed --id and the positional TASK_ID / RUN_ID: the usage error names
# the option (`removed_argument()` entries in DEPRECATIONS).

kbagent kai ping [--project NAME]
kbagent kai preflight [--project NAME]
kbagent kai ask --message "question" [--project NAME]
kbagent kai chat --message "msg" [--chat-id ID] [--project NAME]
kbagent kai chat-detail --chat-id ID [--project NAME]
kbagent kai history [--project NAME] [--limit N]
# Default-project resolution (since 0.93.0, #684): the `kai` group, `docs query`, `component detail`,
#   `component list --query`, `config examples`, and `config new` (scaffold mode) resolve an omitted
#   --project through the shared cascade (--project > KBAGENT_PROJECT env > `project use` pin > sole
#   project). Before 0.93.0 these paths used the FIRST REGISTERED project and ignored the pin.
#   Several projects with no pin now exit 5 (CONFIG_ERROR) instead of silently picking the first.
#   Same fix over `kbagent serve`: /kai/*, POST /documentation/query, GET /components?query=...

kbagent transformation create [--project NAME] --name NAME (--sql 'SELECT ...' | --sql-file PATH) [--created-table NAME ...] [--component-id ID] [--description D] [--branch ID] [--dry-run]
kbagent transformation show [--project NAME] --config-id ID [--component-id ID] [--branch ID]
kbagent transformation edit [--project NAME] --config-id ID --change-description TEXT (--op JSON ... | --op-file ops.json) [--storage JSON | --storage-file PATH] [--component-id ID] [--branch ID] [--dry-run] [--direct (--reason TEXT | --reason-file PATH)]
# transformation (0.73.0+): native SQL-transformation editing (port of MCP create/update_sql_transformation, #396).
#   create: component derived from the project default_backend (snowflake|bigquery; other backends need
#   --component-id); SQL split one-statement-per-script[] element; single block "Blocks"/code "Code";
#   each --created-table T maps to out.c-<cleaned-name>.<T>. show: synthetic positional ids b{i}/b{i}.c{j};
#   when --component-id omitted, all known SQL transformation components are tried. edit: 9 ops
#   (add/remove/rename block+code, set_code, add_script, str_replace) applied sequentially against
#   batch-start ids -- ALWAYS `transformation show` first, ids renumber after structural ops;
#   --storage REPLACES configuration.storage wholesale; --dry-run previews without PUT.
#   SELECT skip: the Snowflake/BigQuery transformation runtime skips a script[] statement whose
#   comment-free text, leading whitespace ignored, starts with SELECT (Snowflake: whole word,
#   since keboola/snowflake-transformation#42; BigQuery: first 6 chars). The job succeeds
#   without running it.
#   create/edit (also --dry-run) and `sync push` (configs it creates/updates, also --dry-run) add a
#   warnings[] entry SQL_SELECT_SKIPPED_BY_RUNTIME per such statement ({code, message,
#   component_id, config_id?, path?, statement: {block, code, index, excerpt}}); the write still
#   happens. Rule in sync/sql_select_skip.py. config update/row-update do not check. Version gate
#   lives in gotchas.md.

kbagent docs query "QUESTION" [--project NAME]
# (0.73.0+) Documentation Q&A via the AI Service (server-side RAG). Unlike kai ask it does NOT
#   see project data; works with any token. --json emits {query, text, source_urls}.

kbagent flow list [--project NAME | --all-projects] [--branch ID] [--with-schedules]
kbagent flow detail [--project NAME] --flow-id ID [--branch ID]
kbagent flow schema [--full [--project NAME]]
kbagent flow examples [--component-id keboola.flow|keboola.orchestrator]
kbagent flow validate (--definition YAML | --definition-file PATH) [--project NAME]
kbagent flow new [--project NAME] --name NAME [--description D] [--definition YAML | --definition-file PATH] [--branch ID]
kbagent flow update [--project NAME] --flow-id ID [--name N] [--description D] [--definition YAML | --definition-file PATH] [--branch ID] [--direct (--reason TEXT | --reason-file PATH)]
kbagent flow delete [--project NAME] --flow-id ID [--branch ID] [--yes]
# flow delete: the same locate-first soft delete as `config delete` -- a flow already in the trash
#   answers status "already_in_trash", exit 0, and no second DELETE (it would purge). Version gate
#   lives in gotchas.md.
kbagent flow schedule [--project NAME] --flow-id ID --cron "0 6 * * *" [--timezone TZ] [--disabled] [--branch ID] [--direct (--reason TEXT | --reason-file PATH)]
kbagent flow schedule-remove [--project NAME] --flow-id ID [--branch ID] [--yes]
kbagent flow triggers [--project NAME] --flow-id ID [--branch ID]
kbagent flow run [--project NAME] --flow-id ID [--task-id T ...] [--from-phase-id P] [--variable-values-id ID | --no-variables] [--branch ID] [--wait] [--timeout N] [--dry-run]
# flow run (#725): a whole flow (no selector; same Queue body as `job run --component-id keboola.flow`)
#   or a PARTIAL run: --task-id (repeatable) and/or --from-phase-id, sent as onlyFlowTaskIds (the UI's
#   "Run selected tasks"). --from-phase-id follows DEFAULT transitions only (the next[] entry with no
#   `condition` key); two defaults is INVALID_ARGUMENT (a goto to an unknown phase: see below), a cycle stops
#   and sets selection.default_path_cycle. A partial run ignores conditions (warning
#   PARTIAL_RUN_IGNORES_CONDITIONS); phases with an enabled task that are not on the default path and
#   are reachable from it only through a conditional transition get CONDITIONAL_PHASES_SKIPPED.
#   Blank/empty/comma selectors, unknown ids, a disabled task given by id, a task in an undefined
#   phase, an empty selection, a selected phase the first phase cannot reach and needed phases that
#   form a loop are INVALID_ARGUMENT (exit 2) before any POST; a flow the job queue refuses for every
#   run (repeated phase/task id, goto to an undefined phase, not exactly one first phase) is
#   INVALID_FLOW_DEFINITION (exit 1), dry run too. The flow config is
#   read once (selection + variables); the branch is resolved once (0 = production). --wait on a
#   partial run adds task_results + failed_task_ids and exits 1 (payload first, SELECTED_TASK_FAILED)
#   when a selected task did not succeed or is missing from result.tasks; the flow status alone can
#   hide that. A flow job that ended in `error` keeps QUEUE_JOB_FAILED (exit 1); task_results and
#   failed_task_ids are then in error.details. The selection warnings stay on error envelopes too.
#   A --timeout never kills the job: QUEUE_JOB_TIMEOUT, exit 4, retryable false, names
#   `job detail`. Any other error after the job was created (a poll that fails with a connection
#   error, HTTP 5xx, exhausted retries; in `job run` also a timeout whose kill failed) keeps its
#   code and exit code, but is retryable false with details.job_id -- for job run --wait too.
#   Permission key flow.run (write) also needs job.run (permissions.IMPLIED_OPERATIONS): a policy
#   denying job.run blocks flow run, --dry-run and the REST route included.
#   REST: POST /flows/{project}/{flow_id}/run (body task_ids/from_phase_id/branch_id/
#   variable_values_id/no_variables/dry_run, query wait/timeout; unknown fields and query params 422;
#   task_ids [] is 400). Version gate in gotchas.md.
# flow triggers (#714): the honest answer to "what starts this flow automatically". A flow has at
#   least three trigger mechanisms and kbagent used to see ONE: `schedule list` / `search` only ever
#   read `keboola.scheduler` configs, so a flow driven by a TABLE TRIGGER came back "nothing found"
#   and got reported as having no trigger -- twice in one investigation, for a flow that was already
#   live. Table triggers are a SEPARATE Storage API resource (`GET /v2/storage/triggers`), not a
#   component config, which is why nothing in kbagent saw them. This command returns cron_schedules
#   AND table_triggers in one call.
#   CROSS-PROJECT triggers (a trigger-queue app config in ANOTHER project) are NOT covered: the
#   result carries `cross_project_triggers_checked: false`, deliberately NOT an empty list -- an
#   empty list reads as "checked, found none", which is the exact false negative this exists to
#   prevent. Read that flag before concluding a flow has no trigger.
#   PRODUCTION ONLY: the Storage triggers route is declared `isAvailableInBranch: false`, so it has
#   no branch-scoped variant. `--branch` narrows the CRON half only; `table_triggers_branch_scoped`
#   is always false.
#   `lastRun: null` means the trigger exists but has NEVER FIRED -- not that it is disabled.
#   `schedule list` / `schedule find` now say "No cron schedules found. Table triggers and
#   cross-project triggers were NOT checked -- see `kbagent flow triggers`" instead of the old
#   "No schedules found".
#   `job detail` on a keboola.flow / keboola.orchestrator job carries `trigger_hint` (same over
#   `serve`): a run with no matching cron schedule is NOT necessarily manual -- check
#   `flow triggers` first. Human mode adds "Created by token" (job provenance).
# Flows are conditional flows (keboola.flow). keboola.orchestrator is NOT supported (dropped 0.57.0).
# IDs are strings; phases use next[].goto + conditions; tasks are typed (job/notification/variable).
# flow new/update validate against the live CF schema fetched from the stack (AI Service
#   configurationSchema for keboola.flow; NOT bundled) -> INVALID_FLOW_DEFINITION on failure.
#   Schema-fetch failure (network/empty) does NOT block the write: structural check skipped,
#   semantic checks still run, a "structural schema validation skipped" warning is surfaced.
# flow validate: with --project fetches the live schema (full validation; fetch failure ->
#   semantic-only + note); without --project runs semantic-only + a note. flow schema --full:
#   with --project fetches the live schema (source=live); without --project serves the bundled
#   authoritative snapshot (source=bundled, 0.73.0+). Plain flow schema is the offline YAML template.
# flow examples (0.73.0+): bundled example flow configs (vendored from keboola-mcp-server), offline.
#   Default keboola.flow; keboola.orchestrator serves legacy examples informational-only (kbagent
#   cannot create/edit orchestrator flows). --json emits the bare list of configs.
# flow schedule (0.66.1+) also activates the config on the Scheduler Service so the cron fires;
#   activation failure keeps the config written, sets activated=false + warning, exit stays 0.
#   flow schedule-remove deregisters from the service before deleting each config.
# Execute a flow with: kbagent flow run --project NAME --flow-id ID (or job run --component-id keboola.flow)

kbagent schedule list [--project NAME ... | --all-projects] [--enabled-only] [--branch ID]
kbagent schedule detail [--project NAME] --schedule-id ID [--branch ID]
kbagent schedule find [--cron-window START-END] [--not-run-since DAYS] [--project NAME ... | --all-projects] [--branch ID]

kbagent notification list [--project NAME ... | --all-projects] [--event NAME] [--component-id ID] [--config-id ID]
kbagent notification detail [--project NAME] --subscription-id ID
kbagent notification create [--project ALIAS] --event NAME --channel email|webhook --address ADDR [--component-id ID] [--config-id ID] [--branch ID] [--expires-at TS] [--overtime-percent N] [--filter 'FIELD<OP>VALUE' ...]
kbagent notification delete [--project ALIAS] --subscription-id ID [--yes]
kbagent notification replace-recipient [--project ALIAS] --subscription-id ID --address NEW_ADDR [--channel email|webhook] [--yes]
kbagent notification clone [--project ALIAS] --subscription-id ID [--component-id ID] [--config-id ID] [--branch ID] [--overtime-percent N] [--filter 'FIELD<OP>VALUE' ...] [--address ADDR] [--channel email|webhook] [--expires-at TS | --clear-expires-at] [--dry-run]
# --filter / clone (#989): --filter (repeatable, OP ==,=,<=,>=,<,>; quote it) adds any filter the
#   service accepts for the event; VALUE is sent as a string; syntax-only check locally, the service
#   refuses an unknown field; a dedicated option + --filter on one field, or one field+operator twice,
#   is INVALID_ARGUMENT (exit 2). REST: `filters: [{field, operator?, value}]`. Row columns read
#   equality filters only. `clone` (write) creates a NEW subscription from an existing one: event and
#   project kept, each override replaces every source filter on its field (grouped), the rest copied
#   verbatim, source branch.id kept (active branch never applied), recipient/expiry inherited
#   unless overridden; returns filters_replaced/added/kept + warnings; --dry-run reads once and
#   returns `planned`. Every run creates one more subscription. REST:
#   POST /notifications/{project}/{subscription_id}/clone (body only, extra fields and any query
#   parameter 422). Version gate lives in gotchas.md.
# notification WRITE path (since 0.91.0, #690): the group is no longer read-only.
#   --address carries the email address (--channel email) OR the webhook URL (--channel webhook) --
#   channel-discriminated on the wire, same as the read path's single `address` column. An invalid
#   --channel is a structured INVALID_ARGUMENT, exit 2. `create` WITHOUT --branch and without a
#   branch.id --filter sends no branch.id filter; the Notification Service then stores the default
#   branch's id itself (production only, like the UI; verified live).
#   --overtime-percent N (#989): whole percent 1-10000, only for job-processing-long /
#   phase-job-processing-long (else INVALID_ARGUMENT, exit 2, before any API call); writes the UI's
#   "job runs longer than usual" filter {field: durationOvertimePercentage, value: N/100,
#   operator: ">="}. kbagent refuses 0 (a 0 threshold matches every overtime step the daemon reports, as
#   no threshold does). REST: `overtime_percent` (StrictInt) in the POST body.
#   Rows of list/detail/create/replace-recipient carry `overtime_percent` (null unless exactly one
#   `>=` overtime filter). Version gate lives in gotchas.md.
#   `replace-recipient` is delete+recreate -- the API has NO update primitive. It creates the NEW
#   subscription FIRST, then deletes the old one, so a NEW subscription_id is ALWAYS minted (scripts
#   must not cache the old one; the result carries old_subscription_id + new_subscription_id). A
#   failed delete leaves a recoverable DUPLICATE, surfaced as `old_deleted: false` + a warning --
#   never a lost subscription.
#   Permission classes: notification.create = write, notification.replace-recipient = write,
#   notification.delete = destructive. So --deny-writes blocks all three; --deny-destructive blocks
#   only `delete`. `delete` / `replace-recipient` prompt for confirmation unless --yes (or --json).
# notification READ path (0.86.0+, #600): read-only audit of Notification Service subscriptions -- the
#   recipients behind the Flow Builder's Notifications tab (bell icon). They live in a SEPARATE
#   platform service (notification.{stack}, plain Storage token, no elevated scope), NOT in the
#   flow's configuration JSON, so `flow detail` / `config detail` never showed them. The in-flow
#   `type: "notification"` TASK is a different mechanism and stays visible there.
#   Event names are kebab-case (job-failed, job-succeeded, job-succeeded-with-warning,
#   job-processing-long + phase-job-* variants); kbagent does NOT validate --event, the service
#   checks it against its event registry on create and refuses an unknown one; on list a misspelled
#   event just matches nothing. The service ACCEPTS ?event= and then IGNORES it (200 + the
#   full list, verified live), so kbagent sends it AND narrows client-side -- a direct API
#   caller must do the same or get a superset. Filter fields are dotted paths into the event
#   payload (job.component.id, job.configuration.id, branch.id, phase.id) -- --component-id /
#   --config-id likewise match CLIENT-SIDE. A subscription with
#   NO filters is project-wide and fires for EVERY job; those are dropped by --component-id/
#   --config-id and counted in `project_wide_excluded` (plus a warning) so "who gets paged for
#   this flow" is never silently under-reported. Webhook recipients carry `url`, email carries
#   `address` -- both render in the single `address` column. The Branch column is populated on
#   EVERY row, production included: the UI always writes a branch.id filter, and for production
#   that value is the DEFAULT branch's numeric id -- compare against `branch list` to tell a
#   production alert from a dev-branch one; presence alone means nothing.

kbagent context [GROUP]
# context (CLI-52, spec AG1): the command part of AGENT_CONTEXT is generated -- `make cli-manifest`
#   writes commands/_context_commands.py from docs/cli-manifest.json (one section per top-level group
#   or command: usage lines and the first help paragraph). Blocking rule help.context-from-manifest
#   compares it with the manifest. Hand-written notes per group go to GROUP_NOTES in
#   commands/context.py. GROUP prints one section (an alias such as mr works). An unknown GROUP is
#   INVALID_ARGUMENT, exit 2, listing the valid ones. --json adds data.group. Version gate in gotchas.md.
kbagent init [--from-global] [--project ALIAS ...]
# `--project ALIAS` (repeatable) copies only the named project(s) from the global config and implies --from-global.
kbagent doctor [--check skipped-selects ...]
# `doctor` includes an `mcp_tool_tasks` check: it FAILs on scheduled agent tasks still
# using the removed `--type mcp_tool` (they are inert tombstones that never run again).
# `agent list` marks those rows and adds a per-task `deprecation` key in --json. Recreate
# each as `--type cli_command` using the map in docs/mcp-migration.md.
# `doctor` has no `--fix` since 0.85.0 -- it only ever installed keboola-mcp-server.
# `doctor` optional checks: a plain doctor lists each one as a skip entry with optional: true and
#   `command` (the exact command to run it) and does not run it; `--check NAME` (repeatable; serve:
#   GET /doctor?check=NAME) runs it. `--check skipped-selects`: lists every Snowflake/BigQuery SQL transformation statement
#   that starts with SELECT (the runtime never runs it) in the production branch of each
#   connected project, one config listing per component and project; `ran_before_fix` marks
#   statements that ran until Snowflake transformation 1.7.1 (a comment or whitespace before
#   SELECT), e.g. data checks written as SELECT ... 1/0. Rewrite those as
#   SET ABORT_TRANSFORMATION. Version gate lives in gotchas.md.
kbagent version [--beta]
kbagent update [--beta] [--major]
# Major gate (CLI-40, #791 section 4.3): the updater (startup hook, `update`, `version`) reads
#   /releases/latest (the list /releases?per_page=100 only for --beta or when latest names a higher
#   major) plus /releases/tags/v<N+1>.0.0 at most once per 24 h, and stays on the running major. It installs the next major only at M
#   (published_at of the GitHub release v<N+1>.0.0 + 28 days, "now" = the GitHub Date header) or
#   with `update --major`; `--beta` alone never crosses. A crossing always goes through the deferred
#   helper (update_runner.py; /bin/sh + pgrep on POSIX, PowerShell on Windows): the command finishes
#   on the old major, no re-exec, a running `serve` holds it (helper gives up after 900 s). While
#   v<N+1>.0.0 exists the DEPRECATED_VERSION notice shows: stderr once per 24 h and every run in the
#   last 72 h before M; always in version/update/doctor/context; under --json a top-level warnings[]
#   entry on every run (update_notice.py keeps it at module level, output.py adds it to both
#   envelopes). Cache keys next_major_version/_release_id/_published_at, checked_at,
#   notice_shown_at; a cached latest_version of a higher major is ignored; `version --beta` no
#   longer writes the cache. Version gate lives in gotchas.md.
# 1.x updater and the crossing (CLI-51, #791 section 4.4): when /releases/latest names a LOWER
#   major (a 1.x client before M), the updater reads the first page of the release list and takes
#   the highest stable release of its own major (pre-releases only with --beta). The cache file is
#   per major: version_cache.json (0.x), version_cache_v<N>.json (N >= 1). An automatic update
#   to a higher major (KBAGENT_UPDATED_FROM, or the claimed marker of a finished deferred update
#   with major_flag not true) writes crossing_pending.json in the state dir. Until the first
#   write/destructive command (permissions.py class, not admin) every read gets a warnings[] entry
#   UPDATED_ACROSS_MAJOR. That command claims the file with os.replace and exits 6 with
#   UPDATED_ACROSS_MAJOR, from check_cli_permission() (update_crossing.py). Fail open on any I/O
#   error. Not for serve REST routes. The banner lists the BREAKING: notes of every crossed version. Under --json
#   the first command adds UPDATED_ACROSS_BREAKING. Version gate lives in gotchas.md.
# `--beta` (or env `KBAGENT_INCLUDE_PRERELEASE=1`) opts into pre-release versions
# (PEP 440 betas/rc, e.g. 0.43.0b1). Default (no flag) is stable-only -- auto-update
# startup hook never silently lands on a beta.
# Since 0.60.0 install + self-update prefer a prebuilt wheel Release asset (fast, no
# source build; falls back to git+ when absent). Env `KBAGENT_UPDATE_TIMEOUT` (integer
# seconds, default 300) raises the self-update subprocess timeout for the slow git+
# fallback on WSL. Bootstrap install: `curl -LsSf .../main/install.sh | sh`.
# Since 0.79.0 a STANDALONE (PyInstaller) binary (choco/winget/brew/apt/dnf/zip) refuses
# the kbagent self-update stage and reports that channel's own command instead -- a uv/pip
# reinstall would install a SECOND, unrelated kbagent that shadows it on PATH. `version
# --json` gains additive `install_channel` + `upgrade_hint`; `upgrade_command` is empty for
# a hand-unpacked archive. Since 0.88.0 `upgrade_command` is ALSO empty whenever `up_to_date`
# is not `false` (i.e. `true` or `null`) -- it used to be built unconditionally, so a caller on
# a pre-release got `up_to_date: true` beside a pinned `--force --reinstall` command for the
# older STABLE wheel (a silent downgrade), and an unreachable feed got an unpinned `git+`
# default-branch install. Gate on `up_to_date is False`, never on the string being present. Since 0.85.0 `update` handles kbagent ONLY -- keboola-mcp-server
# is no longer installed or refreshed by kbagent (see docs/mcp-migration.md for the manual
# `uv tool install --upgrade --prerelease=allow keboola-mcp-server` command). Self-update
# completes discovery first, then does the terminal exact-version reinstall and immediately
# re-executes; failures print a copy-paste recovery command.
kbagent changelog [--limit N] [--full]
# Default shows first sentences: every BREAKING note of a version, plus its first other notes until at least two show; --full expands every note.
kbagent serve [--host HOST] [--port PORT] [--ui] [--ui-dist PATH] [--reload] [--log-level LVL] [--cors-origin ORIGIN] [--config-dir DIR] [--no-banner]
# serve PR-mode team view (#1065 D9): GET /pr-mode/overview?days=N&refresh= and
#   GET /pr-mode/report (Markdown), read-class `sync.report`, serve-only (no CLI command; the
#   web UI's PR mode > Team page). Reads the PR-mode tree in serve's working directory or one
#   level below it; joins gh PRs/runs, git, apply receipts, sync report and sync doctor; 5-minute
#   cache (PR_MODE_TEAM_VIEW_CACHE_SECONDS). Unknown sources and controls are never OK.
# serve REST parity (CLI-49, spec V2/V3/V4/V8/V9): the 26 routes whose command applies the active branch
#   (storage writes + table-download, job run/terminate, transformation, config variables, component
#   sync action) call resolve_branch in the service, so an omitted branch_id is the active branch.
#   branch_id 0 is production. server/response_meta.py: one ASGI middleware opens a per-request target
#   record (effective_branch ContextVar) and adds the Kbagent-Targets / Kbagent-Warnings JSON headers. The
#   error body adds targets, warnings and error_type/project/retryable, and its HTTP status comes from
#   ERROR_CODE_TABLE (http_status_for). project use / branch use / branch reset add active_project_set /
#   active_branch_set / active_branch_cleared and an ACTIVE_CHOICE_SHARED warning. PATCH for semantic-layer
#   items, merge-request update, data-app secrets and the variables merge (extra fields -> 422). 1.0.0
#   removed the old PUT: it answers HTTP 405, and the message (a DEPRECATIONS entry with removed_in,
#   removed_route_message / removed_form_error in response_meta.py) names PATCH. PUT .../variables with
#   replace: true stays the full replace. `refresh_all` in POST /org/refresh answers 422 naming all_projects. List routes that read several projects take all_projects=true; without it and
#   without project they use services/base.resolve_fanout_aliases (the T1 chain, shared with the CLI
#   fanout_projects). A destructive or admin route (route class or flag escalation, response_meta.note_operation)
#   on the active branch adds TARGET_FROM_ACTIVE_CHOICE (hint branch_id=<id>). Version gate in gotchas.md.
# serve dry_run (CLI-33): a POST/PUT/PATCH/DELETE route answers HTTP 422 (HTTP_ERROR) when the
#   request sends `dry_run` in the query string or as a top-level JSON body key, and the route does
#   not declare it there. Before, the route ignored it and ran the real write.
#   A false value (false/0/no/off/f/n in any case, or JSON false/0) is ignored and the real write runs.
#   Any other value (true, null, an unknown string) is refused.
#   One app-level dependency does this: reject_undeclared_dry_run in server/dependencies.py.
#   Not checked: GET routes, nested keys, multipart upload bodies, and a body above 1 MiB (or without
#   Content-Length) on a route that has no body parameter. Version gate lives in gotchas.md.
# `--config-dir` on serve (since 0.91.0, #679): `serve` is the only subcommand with a --config-dir of
#   its own, and most specific wins -- `serve --config-dir X` beats a root `kbagent --config-dir Y`,
#   which in turn beats KBAGENT_CONFIG_DIR / the .kbagent walk-up / global. Passing both is NOT an
#   error. Up to 0.90.1 the ROOT flag was ignored by serve entirely, silently: `kbagent --config-dir A
#   serve` exposed a different project set than the caller named, and (since 0.90.1's /auth/*
#   enforcement) applied a different directory's `permissions` policy. On <=0.90.1 always pass
#   --config-dir to `serve` itself. Only an explicit root flag propagates -- an env-var/walk-up/global
#   resolution is left to the server, which reaches the identical directory on its own.
# `--no-banner` (since 0.90.0): suppress the web UI's "What's new" popup. The UI shows a curated
#   per-version highlights modal once per version (localStorage `kbagent.whatsnew.seen`); this flag
#   turns the UNSOLICITED popup off fleet-wide. Surfaced to the SPA via `GET /ui-config`
#   ({"banner": bool}) -- NOT injected into index.html: that injection point was removed in favour of
#   the session cookie, and an injected copy would miss the StaticFiles fallback that serves the shell
#   for deep links, silently re-enabling the popup the operator suppressed. The command palette's
#   "What's new" action still opens it on request -- the flag governs what appears uninvited.
```


### PR mode evidence

*(since vNEXT, #1065)*

Use `change create TITLE --actor autonomous:agent:owner` for delegated work or
`assisted:agent:owner` for collaboration. Only use a known owner. Missing attribution
is unknown. This label is self-declared. Keep the GitHub author separately.
For an isolated test output pass `--verify-output trusted.json` to `sync preview`
and `job run --wait`. Require `verification.status=passed` before reporting verified data.
