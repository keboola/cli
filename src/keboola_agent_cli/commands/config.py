"""Configuration commands - list, detail, search, update, delete, and scaffold.

Thin CLI layer: parses arguments, calls ConfigService, formats output.
No business logic belongs here.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.syntax import Syntax

from ..config_store import ConfigStore
from ..constants import KEBOOLA_DIR_NAME, MANIFEST_FILENAME, VALID_COMPONENT_TYPES
from ..effective_branch import resolve_branch
from ..errors import ConfigError, ErrorCode, FeatureNotEnabledError, KeboolaApiError
from ..output import format_config_detail, format_configs_table, format_search_results
from ..services._sync_project_guard import sync_tree_scope
from ..services.component_service import (
    materialize_pushed_config,
    pushed_config_base_hash,
    stamp_scaffold_config_id,
)
from ..services.config_service import validate_set_paths
from ..services.variables_service import variables_preview
from ..sync.branch_registry import ScaffoldPlacement, default_branch_prefix
from ._all_projects import (
    FANOUT_PROJECT_HELP,
    AllProjectsOption,
    fanout_projects,
    finish_fanout,
)
from ._code_first import (
    DIRECT_HELP,
    REASON_CALLBACK,
    REASON_FILE_HELP,
    REASON_HELP,
    direct_reason,
    report_code_first,
)
from ._config_variables_render import (
    format_variables_clear,
    format_variables_dry_run,
    format_variables_get,
    format_variables_set,
)
from ._helpers import (
    BRANCH_ONE_PROJECT_MESSAGE,
    _confirm_or_abort,
    check_cli_operation,
    check_cli_permission,
    emit_api_error,
    get_formatter,
    get_service,
    map_error_to_exit_code,
    resolve_project_alias,
    structured_input,
)
from ._project_ref import PROJECT_DEFAULT, PROJECT_HELP

logger = logging.getLogger(__name__)


def _detect_branch_prefix(output_dir: Path) -> str | None:
    """Detect the default-branch path prefix for a sync workspace.

    Delegates to :func:`..sync.branch_registry.default_branch_prefix` --
    single source of the "scaffold under main/ when inside a kbc project"
    convention. Returns None if not a kbc project or manifest is unreadable.
    """
    return default_branch_prefix(output_dir)


config_app = typer.Typer(help="Browse and inspect configurations")


@config_app.callback(invoke_without_command=True)
def _config_permission_check(ctx: typer.Context) -> None:
    check_cli_permission(ctx, "config")


@config_app.command("list", rich_help_panel="Browse")
def config_list(
    ctx: typer.Context,
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=FANOUT_PROJECT_HELP,
    ),
    all_projects: AllProjectsOption = False,
    component_type: str | None = typer.Option(
        None,
        "--component-type",
        help="Filter by component type: extractor, writer, transformation, application",
    ),
    component_id: str | None = typer.Option(
        None,
        "--component-id",
        help="Filter by specific component ID (e.g. keboola.ex-db-snowflake)",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="List configs from a specific dev branch ID (defaults to active branch)",
    ),
    include_rows: bool = typer.Option(
        False,
        "--include-rows",
        help=(
            "Include full configuration + rows body per config (noticeably larger "
            "payload). Without this flag the response is summary-level only "
            "(name/description/component/last_modified/folder)."
        ),
    ),
) -> None:
    """List configurations of the active project, the given projects, or all projects.

    If a dev branch is active (via 'branch use'), configs from that branch
    are listed. Use --branch to override.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    # T15: --branch needs one project (a branch ID belongs to one project).
    # For list with multiple projects, only validate if explicit --branch given
    if branch is not None and (all_projects or len(project or []) > 1):
        formatter.error(
            message=BRANCH_ONE_PROJECT_MESSAGE,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    # Validate component_type if provided
    if component_type and component_type not in VALID_COMPONENT_TYPES:
        formatter.error(
            message=f"Invalid component type '{component_type}'. "
            f"Valid types: {', '.join(VALID_COMPONENT_TYPES)}",
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    project = fanout_projects(ctx, formatter, project, all_projects)

    try:
        result = service.list_configs(
            aliases=project,
            component_type=component_type,
            component_id=component_id,
            branch_id=branch,
            include_rows=include_rows,
        )
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    # In JSON mode, include both configs and errors in the response
    def render() -> None:
        # In human mode, show per-project errors as warnings and configs as table
        format_configs_table(formatter.console, result)

    finish_fanout(formatter, result, result.get("errors", []), render)


@config_app.command("detail", rich_help_panel="Browse")
def config_detail(
    ctx: typer.Context,
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=(f"Project alias or ID, repeatable without --config-id ({PROJECT_DEFAULT})"),
    ),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str | None = typer.Option(
        None,
        "--config-id",
        help=(
            "Configuration ID. When omitted, the command switches to BULK mode "
            "and returns every configuration under --component-id as a JSON "
            "array ({'configs': [...], 'errors': [...]})."
        ),
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Get detail from a specific dev branch ID (defaults to active branch)",
    ),
    with_state: bool = typer.Option(
        False,
        "--with-state",
        help=(
            "Attach the runtime state dict to each config under 'state'. "
            "Single-config mode: state is read from the same detail response "
            "(no extra HTTP call). Bulk mode: state is fetched inline via "
            "include=state (no N+1). WARNING: --with-state output may contain "
            "OAuth tokens, refresh tokens, and other credential-bearing runtime "
            "data. Do not pipe into logs, scratch files, or shared workspaces "
            "without redaction."
        ),
    ),
) -> None:
    """Show detailed information about one or many configurations.

    \b
    Two modes, switched by --config-id:
      - Single-config mode (default when --config-id given): returns the
        full configuration detail dict, shape identical to historical output
        (callers depending on this shape are unaffected).
      - Bulk mode (--config-id omitted): returns every config under
        --component-id as {"configs": [...], "errors": [...]}. Works across
        multiple projects when --project is repeated (per-project errors
        surface in the errors list without aborting other projects).

    If a dev branch is active (via 'branch use') the detail is fetched
    from that branch. --branch overrides; bulk mode with multiple projects
    rejects --branch (branch IDs are per-project).

    \b
    Examples:
      # Single config (unchanged shape)
      kbagent config detail --project prod --component-id keboola.ex-db-snowflake --config-id 101
      # Bulk: every Snowflake writer in one project
      kbagent --json config detail --project prod --component-id keboola.wr-db-snowflake
      # Bulk: every Snowflake writer across many projects (with runtime state)
      kbagent --json config detail --project prod --project stage --component-id keboola.wr-db-snowflake --with-state
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    # Without --project, the T1 chain picks one project (spec T17).
    if not project:
        project = [resolve_project_alias(ctx, formatter, None)]

    # Typer ``...`` enforces presence but not non-emptiness; guard here so
    # ``--component-id ""`` fails fast with a clear message instead of
    # constructing a malformed /components//configs URL downstream.
    if not component_id.strip():
        formatter.error(
            message="--component-id must not be empty.",
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    # --config-id + multiple --project is ambiguous: a single config lives in
    # exactly one project. Reject with a clear message instead of picking one.
    if config_id is not None and len(project) > 1:
        formatter.error(
            message=(
                "--config-id is only valid with exactly one --project. "
                "Omit --config-id to fan out across multiple projects."
            ),
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    # T15: --branch needs one project (a branch ID belongs to one project).
    if branch is not None and len(project) != 1:
        formatter.error(
            message=BRANCH_ONE_PROJECT_MESSAGE,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    try:
        if config_id is not None:
            # Single-config mode: shape unchanged for backward compat,
            # plus the opt-in sandbox annotation (since v0.42.1, issue #312):
            # the service layer now owns the keboola.sandboxes
            # configurationId->workspace.id resolution so HTTP and REST
            # callers get the same enrichment, not only the CLI.
            result = service.get_config_detail(
                alias=project[0],
                component_id=component_id,
                config_id=config_id,
                branch_id=branch,
                with_state=with_state,
                include_sandbox_annotation=True,
            )
        else:
            # Bulk mode: one call per project, filtered by component_id.
            # Annotation flag stays off here -- bulk mode would N+1 the
            # workspace listing endpoint (one extra round-trip per config),
            # and the field that triggers the annotation in single-config
            # mode (parameters.id) is rarely consumed in bulk anyway.
            result = service.get_config_detail(
                alias=project[0],
                component_id=component_id,
                config_id=None,
                branch_id=branch,
                with_state=with_state,
                aliases=project,
            )
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        exit_code = map_error_to_exit_code(exc)
        emit_api_error(formatter, exc, project=project[0])
        raise typer.Exit(code=exit_code) from None

    if config_id is not None:
        # Single-config mode: emit unchanged shape
        formatter.output(result, format_config_detail)
    else:
        # Bulk mode: emit {configs: [...], errors: [...]}; a failed project exits 1 (E4).
        def render() -> None:
            _format_config_detail_bulk(formatter.console, result, component_id, with_state)

        finish_fanout(formatter, result, result.get("errors", []), render)


def _format_config_detail_bulk(
    console: Any,
    data: dict,
    component_id: str,
    with_state: bool,
) -> None:
    """Render bulk config detail results as a Rich table grouped by project.

    Args:
        console: Rich Console instance.
        data: ``{"configs": [...], "errors": [...]}`` from the service layer.
        component_id: The component ID the bulk query was scoped to.
        with_state: Whether ``state`` was requested (adds a State column).
    """
    from rich.table import Table

    # ``component_id`` is user-supplied and Rich interprets ``[tag]`` syntax.
    # Escape before embedding in Rich-rendered strings so an ID like
    # ``keboola.[red]evil[/red]`` cannot paint the terminal.
    safe_component_id = escape(component_id)

    configs = data.get("configs", [])
    if not configs:
        console.print(
            f"[dim]No configurations found for [bold]{safe_component_id}[/bold] "
            "in the selected project(s).[/dim]"
        )
        return

    # Group by project_alias for readability
    grouped: dict[str, list[dict]] = {}
    order: list[str] = []
    for cfg in configs:
        alias = cfg.get("project_alias", "unknown")
        if alias not in grouped:
            order.append(alias)
            grouped[alias] = []
        grouped[alias].append(cfg)

    for alias in order:
        table = Table(title=f"{safe_component_id} configs -- {alias} ({len(grouped[alias])})")
        table.add_column("Config ID", style="bold cyan", justify="right")
        table.add_column("Name")
        table.add_column("Rows", justify="right", style="dim")
        table.add_column("Version", justify="right", style="dim")
        table.add_column("Disabled", style="dim")
        if with_state:
            table.add_column("State Keys", style="dim")

        for cfg in grouped[alias]:
            row = [
                str(cfg.get("config_id", "")),
                str(cfg.get("name", "")),
                str(len(cfg.get("rows", []) or [])),
                str(cfg.get("version", "") or ""),
                "yes" if cfg.get("isDisabled") else "",
            ]
            if with_state:
                state = cfg.get("state") or {}
                row.append(str(len(state) if isinstance(state, dict) else 0))
            table.add_row(*row)

        console.print(table)
        console.print()


def _format_config_examples(console: Console, data: dict) -> None:
    """Render numbered JSON syntax blocks per example section.

    Sections absent from ``data`` (e.g. root examples filtered out by
    ``--row``) are skipped entirely.
    """
    component_id = data.get("component_id", "")
    console.print(
        f"\n[bold]Configuration examples for [cyan]{escape(component_id)}[/cyan][/bold]\n"
    )

    sections = (
        ("Root Configuration Examples", data.get("root_examples")),
        ("Row Configuration Examples", data.get("row_examples")),
    )
    for heading, examples in sections:
        if examples is None:
            continue
        console.print(f"[bold underline]{heading}[/bold underline]")
        if not examples:
            console.print("[dim](none)[/dim]\n")
            continue
        for index, example in enumerate(examples, start=1):
            console.print(f"[bold]Example {index}[/bold]")
            syntax = Syntax(
                json.dumps(example, indent=2, ensure_ascii=False),
                "json",
                theme="monokai",
            )
            console.print(syntax)
            console.print()


@config_app.command("examples", rich_help_panel="Browse")
def config_examples(
    ctx: typer.Context,
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.ex-google-drive)",
    ),
    project: str | None = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    row: bool = typer.Option(
        False,
        "--row",
        help="Show row configuration examples only",
    ),
) -> None:
    """Show sample configuration JSON examples for a component.

    Surfaces the root and row configuration examples published in the
    component documentation (the same bodies 'config new' seeds scaffolds
    from). Useful as a starting point before 'config update' or
    'config row-create'.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "component_service")

    try:
        result = service.get_config_examples(alias=project, component_id=component_id)
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        exit_code = map_error_to_exit_code(exc)
        emit_api_error(formatter, exc, project=project or "")
        raise typer.Exit(code=exit_code) from None

    if row:
        result = {
            "component_id": result["component_id"],
            "row_examples": result["row_examples"],
        }

    formatter.output(result, _format_config_examples)


@config_app.command("search", rich_help_panel="Browse")
def config_search(
    ctx: typer.Context,
    query: str = typer.Option(..., "--query", "-q", help="Search string or regex pattern"),
    project: list[str] | None = typer.Option(
        None,
        "--project",
        "-p",
        help=FANOUT_PROJECT_HELP,
    ),
    all_projects: AllProjectsOption = False,
    component_type: str | None = typer.Option(
        None,
        "--component-type",
        help="Filter by component type: extractor, writer, transformation, application",
    ),
    component_id: str | None = typer.Option(
        None,
        "--component-id",
        help="Filter by specific component ID (e.g. keboola.ex-db-snowflake)",
    ),
    ignore_case: bool = typer.Option(
        False,
        "--ignore-case",
        "-i",
        help="Case-insensitive matching",
    ),
    use_regex: bool = typer.Option(
        False,
        "--regex",
        help="Interpret query as a regular expression",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Search configs in a specific dev branch ID (defaults to active branch)",
    ),
) -> None:
    """Search through configuration bodies for a string or pattern.

    Searches config names, descriptions, parameters, and row definitions.
    Reports which configurations match and where in the JSON tree.

    If a dev branch is active (via 'branch use'), configs from that branch
    are searched. Use --branch to override.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    # T15: --branch needs one project (a branch ID belongs to one project).
    if branch is not None and (all_projects or len(project or []) > 1):
        formatter.error(
            message=BRANCH_ONE_PROJECT_MESSAGE,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    # Validate component_type
    if component_type and component_type not in VALID_COMPONENT_TYPES:
        formatter.error(
            message=f"Invalid component type '{component_type}'. "
            f"Valid types: {', '.join(VALID_COMPONENT_TYPES)}",
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    # Validate regex if provided
    if use_regex:
        try:
            re.compile(query)
        except re.error as exc:
            formatter.error(
                message=f"Invalid regex pattern: {exc}",
                error_code=ErrorCode.INVALID_ARGUMENT,
            )
            raise typer.Exit(code=2) from None

    project = fanout_projects(ctx, formatter, project, all_projects)

    try:
        result = service.search_configs(
            query=query,
            aliases=project,
            component_type=component_type,
            component_id=component_id,
            ignore_case=ignore_case,
            use_regex=use_regex,
            branch_id=branch,
        )
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    def render() -> None:
        format_search_results(formatter.console, result)

    finish_fanout(formatter, result, result.get("errors", []), render)


def _parse_json_input(inline: str | None, file: Path | None, *, label: str) -> dict | None:
    """The JSON object of ``label`` (inline) or ``<label>-file`` (a path, ``-`` = stdin).

    Returns ``None`` when neither is given (spec rule I1).

    Raises:
        ValueError: When both are given, on bad input, or on a value that is
            not a JSON object; the message names the option.
    """
    parsed = structured_input(inline, file, label=label)
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object, got {type(parsed).__name__}")
    return parsed


def _parse_set_value(raw: str) -> object:
    """Try to parse *raw* as JSON; fall back to plain string."""
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return raw


def _handle_config_service_error(formatter: Any, exc: ConfigError | KeboolaApiError) -> NoReturn:
    """Shared ``ConfigError``/``KeboolaApiError`` -> exit-code mapping.

    Nearly every command in this group ends its try/except with this exact
    dispatch; factored out so each call site is 2 lines instead of ~10 (also
    used by ``commands/config_state.py``, issue #593).
    """
    if isinstance(exc, ConfigError):
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None
    emit_api_error(formatter, exc)
    raise typer.Exit(code=map_error_to_exit_code(exc)) from None


def _guard_set_paths(formatter: Any, parsed_sets: list[tuple[str, object]] | None) -> None:
    """Enforce the ``--set`` sibling-path guard, exiting 2 on violation.

    ``validate_set_paths`` is a no-op for ``None``/empty, so callers can
    invoke this unconditionally (issue #593 Part A).
    """
    try:
        validate_set_paths(parsed_sets)
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=2) from None


@config_app.command("update", rich_help_panel="Lifecycle")
def config_update(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.python-transformation-v2)",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID to update",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        "-n",
        help="New configuration name",
    ),
    description: str | None = typer.Option(
        None,
        "--description",
        help="New configuration description",
    ),
    configuration: str | None = typer.Option(
        None,
        "--configuration",
        help="Configuration JSON, inline",
    ),
    configuration_file: Path | None = typer.Option(
        None,
        "--configuration-file",
        help="Read the configuration JSON from a file (- for stdin)",
        allow_dash=True,
    ),
    set_values: list[str] | None = typer.Option(
        None,
        "--set",
        help="Set a nested value: PATH VALUE (e.g. --set 'parameters.db.host=new-host')",
    ),
    merge: bool = typer.Option(
        False,
        "--merge",
        help="Deep-merge into existing config instead of replacing",
    ),
    change_description: str | None = typer.Option(
        None,
        "--change-description",
        help="Version changeDescription for the audit trail (default: auto-generated)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would change without applying",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Update in a specific dev branch ID (defaults to active branch)",
    ),
    allow_plaintext: bool = typer.Option(
        False,
        "--allow-plaintext-on-encrypt-failure",
        help="Allow write even if secret encryption fails (DANGEROUS: secrets stored as plaintext)",
    ),
    direct: bool = typer.Option(False, "--direct", help=DIRECT_HELP),
    reason: str | None = typer.Option(None, "--reason", help=REASON_HELP, callback=REASON_CALLBACK),
    reason_file: Path | None = typer.Option(
        None, "--reason-file", help=REASON_FILE_HELP, allow_dash=True
    ),
) -> None:
    """Update a configuration's metadata and/or content.

    In a code-first sync tree (manifest `gitops: true`) the update goes to the
    config's local files in the open change (`kbagent change create`), not to
    Keboola; --direct --reason writes to Keboola instead.

    \b
    Metadata options (--name, --description) update display info.
    Content options modify the configuration JSON itself:
      --configuration / --configuration-file : provide a full JSON blob
      --set PATH=VALUE : set a single nested key (repeatable)
      --merge : deep-merge into existing config (preserves sibling keys)
      --dry-run : preview changes without applying

    \b
    Examples:
      # Update just the name
      kbagent config update --project P --component-id C --config-id ID --name "New name"

      # Replace entire configuration from a file
      kbagent config update --project P --component-id C --config-id ID --configuration-file config.json

      # Deep-merge a partial update (preserves sibling keys!)
      kbagent config update --project P --component-id C --config-id ID \\
        --configuration '{"parameters": {"tables": {"new": "data"}}}' --merge

      # Set a single nested value
      kbagent config update --project P --component-id C --config-id ID \\
        --set 'parameters.db.host=new-host.example.com'

      # Preview changes without applying
      kbagent config update --project P --component-id C --config-id ID \\
        --set 'parameters.db.host=new-host' --dry-run

      # Set a meaningful version changeDescription for the audit trail
      kbagent config update --project P --component-id C --config-id ID \\
        --set 'parameters.db.host=new-host' --change-description "AI-1234: point at new DB host"
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    # --- Parse configuration content ------------------------------------------
    try:
        config_dict = _parse_json_input(configuration, configuration_file, label="--configuration")
    except ValueError as exc:
        formatter.error(message=str(exc), error_code=ErrorCode.VALIDATION_ERROR)
        raise typer.Exit(code=2) from None

    # --- Parse --set values ---------------------------------------------------
    parsed_sets: list[tuple[str, object]] | None = None
    if set_values:
        parsed_sets = []
        for item in set_values:
            if "=" not in item:
                formatter.error(
                    message=f"Invalid --set format: '{item}'. Expected PATH=VALUE.",
                    error_code=ErrorCode.VALIDATION_ERROR,
                )
                raise typer.Exit(code=2) from None
            path, _, raw_value = item.partition("=")
            parsed_sets.append((path.strip(), _parse_set_value(raw_value.strip())))

    _guard_set_paths(formatter, parsed_sets)

    # --set implies merge
    effective_merge = merge or bool(parsed_sets)

    try:
        result = service.update_config(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            name=name,
            description=description,
            configuration=config_dict,
            set_paths=parsed_sets,
            merge=effective_merge,
            dry_run=dry_run,
            change_description=change_description,
            branch_id=branch,
            allow_plaintext_fallback=allow_plaintext,
            direct_reason=direct_reason(ctx, "config.update", direct, reason, reason_file),
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    # --- Output ---------------------------------------------------------------
    normalizations = result.get("normalizations") or []
    if report_code_first(
        formatter, result, change_description_given=change_description is not None
    ):
        if not formatter.json_mode:  # nothing may follow the JSON envelope
            _emit_normalizations_warning(formatter, normalizations)
        return
    # After report_code_first: it prints a local write's own warnings itself.
    for warning in result.get("warnings", []):
        formatter.warning(escape(warning))

    if result.get("dry_run"):
        changes = result.get("changes", [])
        if formatter.json_mode:
            formatter.output(result)
        else:
            if not changes:
                formatter.success("No changes detected.")
            else:
                formatter.console.print(f"\n[bold]Dry-run: {len(changes)} change(s)[/bold]\n")
                for change in changes:
                    formatter.console.print(f"  {change}")
                formatter.console.print()
            change_desc = result.get("change_description")
            if change_desc:
                formatter.console.print(f"[dim]changeDescription:[/dim] {change_desc}")
            _emit_normalizations_warning(formatter, normalizations)
        return

    if formatter.json_mode:
        formatter.output(result)
    else:
        updated_name = result.get("name", "")
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        formatter.success(
            f"Updated config '{updated_name}' "
            f"({result.get('component_id', component_id)}/{config_id})"
            f"{branch_info}"
        )
        _emit_normalizations_warning(formatter, normalizations)
        _emit_plaintext_written_warning(formatter, result)


def _emit_normalizations_warning(formatter: Any, normalizations: list[dict[str, Any]]) -> None:
    """Surface ``parameters.blocks[].codes[].script`` normalizations in human mode.

    Storage API silently accepts a string for ``script``; the runtime
    validator rejects it later. When kbagent auto-fixes the shape, the
    operator must see what was changed -- otherwise the fix is invisible
    and a downstream consumer might rely on the original (broken) input
    shape having been written verbatim. JSON mode already exposes the
    same data via the ``normalizations`` field on the envelope.
    """
    if not normalizations:
        return
    formatter.console.print(
        f"[yellow]Auto-normalized {len(normalizations)} script field(s) "
        f"to array (string -> list). See --json for details.[/yellow]"
    )
    for entry in normalizations:
        formatter.console.print(
            f"  [dim]{entry['path']}: {entry['action']} -> {entry['after_length']} element(s)[/dim]"
        )


def _emit_plaintext_written_warning(formatter: Any, result: dict[str, Any]) -> None:
    """Surface a plaintext-on-encrypt-failure fallback in human mode.

    When ``--allow-plaintext-on-encrypt-failure`` lets a write proceed despite a
    failed encryption, the service result carries ``plaintext_written`` -- the
    secret key-paths now stored in PLAINTEXT (key-paths only, never the values).
    Name them and the remediation so the leak is visible and actionable. JSON
    mode already exposes the same list on the envelope, so emit only here.
    """
    leaked = result.get("plaintext_written")
    if not leaked:
        return
    formatter.warning(
        f"{len(leaked)} secret(s) were written in PLAINTEXT (encryption failed and "
        f"--allow-plaintext-on-encrypt-failure was set): {', '.join(leaked)}. "
        f"Rotate these credentials and re-encrypt once the Encryption API is reachable "
        f"-- config version history retains the plaintext copy."
    )


@config_app.command("set-default-bucket", rich_help_panel="Storage")
def config_set_default_bucket(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.ex-db-snowflake)",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID",
    ),
    bucket: str | None = typer.Option(
        None,
        "--bucket",
        help="Bucket ID to set as default output (e.g. in.c-preferred-name)",
    ),
    clear: bool = typer.Option(
        False,
        "--clear",
        help="Remove the default_bucket key. Mutually exclusive with --bucket.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would change without applying",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Apply in a specific dev branch ID (defaults to active branch)",
    ),
) -> None:
    """Set or clear ``storage.output.default_bucket`` on a configuration.

    \b
    The Keboola Storage API honors ``configuration.storage.output.default_bucket``
    to override the auto-derived bucket name (``in.<component>-<config-id>``)
    for any output table that does not pin its own ``destination``.

    \b
    Examples:
      # Set
      kbagent config set-default-bucket --project P --component-id keboola.ex-db-snowflake \\
        --config-id 12345 --bucket in.c-preferred-name

      # Clear
      kbagent config set-default-bucket --project P --component-id keboola.ex-db-snowflake \\
        --config-id 12345 --clear

      # Preview
      kbagent config set-default-bucket --project P --component-id keboola.ex-db-snowflake \\
        --config-id 12345 --bucket in.c-preferred-name --dry-run
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    if bucket is not None and clear:
        formatter.error(
            message="Pass exactly one of --bucket or --clear, not both.",
            error_code=ErrorCode.VALIDATION_ERROR,
        )
        raise typer.Exit(code=2) from None
    if bucket is None and not clear:
        formatter.error(
            message="Pass --bucket BUCKET_ID or --clear.",
            error_code=ErrorCode.VALIDATION_ERROR,
        )
        raise typer.Exit(code=2) from None

    try:
        result = service.set_default_bucket(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            bucket=bucket,
            clear=clear,
            dry_run=dry_run,
            branch_id=branch,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if result.get("dry_run"):
        changes = result.get("changes", [])
        if formatter.json_mode:
            formatter.output(result)
        else:
            if not changes:
                formatter.success("No changes detected.")
            else:
                formatter.console.print(f"\n[bold]Dry-run: {len(changes)} change(s)[/bold]\n")
                for change in changes:
                    formatter.console.print(f"  {change}")
                formatter.console.print()
        return

    if formatter.json_mode:
        formatter.output(result)
        return

    target = f"{component_id}/{config_id}"
    if result.get("status") == "unchanged":
        existing = result.get("default_bucket")
        if clear:
            formatter.success(f"No change: default_bucket was already absent on {target}.")
        else:
            formatter.success(f"No change: default_bucket on {target} was already '{existing}'.")
        return

    if clear:
        formatter.success(f"Cleared default_bucket on {target}.")
    else:
        formatter.success(f"Set default_bucket on {target} to '{bucket}'.")


@config_app.command("rename", rich_help_panel="Lifecycle")
def config_rename(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.python-transformation-v2)",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID to rename",
    ),
    name: str = typer.Option(
        ...,
        "--name",
        "-n",
        help="New name for the configuration",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Rename in a specific dev branch ID (defaults to active branch)",
    ),
    directory: Path | None = typer.Option(
        None,
        "--directory",
        "-d",
        help="Sync working directory (auto-detects .keboola/manifest.json in CWD if omitted)",
    ),
) -> None:
    """Rename a configuration (update name via API + rename local sync directory).

    Updates the configuration name in the Keboola project. If a local sync
    directory is detected (either via --directory or the current working
    directory), the local folder is renamed and the manifest is updated
    to match.

    \b
    Examples:
      # Simple rename
      kbagent config rename --project prod --component-id kds-team.app-custom-python \\
        --config-id abc123 --name "Stripe Extractor"

      # Rename with explicit sync directory
      kbagent config rename --project prod --component-id kds-team.app-custom-python \\
        --config-id abc123 --name "Stripe Extractor" --directory ./my-project
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    # Auto-detect sync directory from CWD if not specified
    effective_directory = directory
    if effective_directory is None:
        cwd = Path.cwd()
        if (cwd / KEBOOLA_DIR_NAME / MANIFEST_FILENAME).exists():
            effective_directory = cwd

    try:
        result = service.rename_config(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            name=name,
            branch_id=branch,
            directory=effective_directory,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if formatter.json_mode:
        formatter.output(result)
    else:
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        formatter.success(
            f'Renamed "{result["old_name"]}" -> "{result["new_name"]}"'
            f" ({component_id}/{config_id}){branch_info}"
        )
        sync_info = result.get("sync")
        if sync_info:
            formatter.console.print(
                f"  Sync: {sync_info['old_path']}/ -> {sync_info['new_path']}/"
                f" ({sync_info['method']})"
            )


@config_app.command("delete", rich_help_panel="Lifecycle")
def config_delete(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.python-transformation-v2)",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID to delete",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Delete from a specific dev branch ID (defaults to active branch)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would happen (live / already in trash) without deleting",
    ),
) -> None:
    """Soft-delete a configuration into the trash (restorable).

    If a dev branch is active (via 'branch use'), the deletion targets
    that branch. Use --branch to override. Deleting in a branch marks
    the config as removed without affecting Main.

    A configuration already in the trash is NOT deleted again -- the API
    would purge it permanently -- the command reports 'already_in_trash'
    and exits 0. Undo with 'config restore'; browse with 'config trash-list'.
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    try:
        result = service.delete_config(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            branch_id=branch,
            dry_run=dry_run,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if formatter.json_mode:
        formatter.output(result)
    else:
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        status = result.get("status")
        if status == "already_in_trash":
            formatter.console.print(f"[yellow]{result['message']}[/yellow]")
        elif status == "would_delete":
            formatter.console.print(
                f"[bold yellow]DRY RUN[/bold yellow] -- would move config "
                f"{result['component_id']}/{result['config_id']} to the trash"
                f"{branch_info} (restorable via 'config restore')"
            )
        else:
            formatter.success(
                f"Moved config {result['component_id']}/{result['config_id']} "
                f"to the trash in project '{result['project_alias']}'{branch_info} "
                f"(undo: kbagent config restore)"
            )


# --- File extension to Rich Syntax lexer mapping ---
_EXT_TO_LEXER: dict[str, str] = {
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".sql": "sql",
    ".py": "python",
    ".toml": "toml",
    ".md": "markdown",
    ".txt": "text",
    ".sh": "bash",
    ".r": "r",
    ".js": "javascript",
    ".ts": "typescript",
}


@config_app.command("new", rich_help_panel="Lifecycle")
def config_new(
    ctx: typer.Context,
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.ex-http)",
    ),
    name: str = typer.Option(
        "",
        "--name",
        "-n",
        help="Configuration name (default: auto-generated from component; required with --push)",
    ),
    project: str | None = typer.Option(
        None,
        "--project",
        "-p",
        help=f"Project alias or ID, also for AI Service auth ({PROJECT_DEFAULT})",
    ),
    output_dir: str | None = typer.Option(
        None,
        "--output-dir",
        help="Write scaffold files to disk instead of printing",
    ),
    push: bool = typer.Option(
        False,
        "--push",
        help="Also create the configuration remotely via the Storage API (one-shot; requires --name)",
    ),
    no_files: bool = typer.Option(
        False,
        "--no-files",
        help="With --push: skip writing/printing scaffold; only POST to API (FIIA-style one-shot)",
    ),
    description: str = typer.Option(
        "",
        "--description",
        help="Configuration description (used with --push)",
    ),
    configuration: str | None = typer.Option(
        None,
        "--configuration",
        help="Override the configuration body to POST (used with --push): JSON, inline",
    ),
    configuration_file: Path | None = typer.Option(
        None,
        "--configuration-file",
        help="Override the configuration body from a JSON file, - for stdin (used with --push)",
        allow_dash=True,
    ),
    no_validate: bool = typer.Option(
        False,
        "--no-validate",
        help="Skip schema validation against the component's AI Service spec (used with --push)",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Create in a specific dev branch (used with --push; defaults to active branch)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="With --push: show planned POST + validation result without creating",
    ),
    allow_plaintext: bool = typer.Option(
        False,
        "--allow-plaintext-on-encrypt-failure",
        help="With --push: allow create even if secret encryption fails (DANGEROUS: secrets stored as plaintext)",
    ),
) -> None:
    """Generate boilerplate configuration files for a Keboola component, optionally creating the config remotely in one shot.

    \b
    Two modes:
      * Default (no --push): scaffold only -- generates ready-to-edit files
        (config YAML, code blocks, description). Writes to --output-dir or
        prints to stdout. No Storage write calls -- one AI Service read
        fetches the component schema (hence --project for auth).
      * With --push: scaffold step + POST to Storage API. Requires a
        non-empty --name. Use --no-files for FIIA-style one-shot create
        with no filesystem step.

    \b
    Examples:
      # Scaffold-only (today's behavior, unchanged)
      kbagent config new --component-id keboola.ex-http --output-dir ./scratch

      # Scaffold AND remote create:
      kbagent config new --component-id keboola.ex-http --name "API ingest" \\
        --project prod --output-dir ./scratch --push

      # FIIA-style: one-shot remote create with no filesystem step:
      kbagent config new --component-id keboola.ex-http --name "API ingest" \\
        --project prod --push --no-files

      # Override the POSTed body with a pre-made config:
      kbagent config new --component-id keboola.python-transformation-v2 \\
        --name "T1" --project prod --push --no-files \\
        --configuration-file ./body.json --branch 42

      # Preview the planned POST without creating:
      kbagent config new --component-id keboola.ex-http --name "smoke" \\
        --project prod --push --no-files --dry-run
    """
    formatter = get_formatter(ctx)

    # ── Flag-combination validation ──────────────────────────────────────────
    #
    # All --push-gated flags must be set only when --push is on; --push itself
    # requires a non-empty --name; --configuration vs
    # --configuration-file and --output-dir vs --no-files are mutually
    # exclusive.
    push_gated: list[tuple[str, bool]] = [
        ("--no-files", no_files),
        ("--description", bool(description)),
        ("--configuration", configuration is not None),
        ("--configuration-file", configuration_file is not None),
        ("--no-validate", no_validate),
        ("--branch", branch is not None),
        ("--dry-run", dry_run),
    ]
    if not push:
        for flag_name, flag_set in push_gated:
            if flag_set:
                formatter.error(
                    message=f"{flag_name} requires --push",
                    error_code=ErrorCode.VALIDATION_ERROR,
                )
                raise typer.Exit(code=2)
    else:
        if not name:
            formatter.error(
                message="--push requires a non-empty --name",
                error_code=ErrorCode.VALIDATION_ERROR,
            )
            raise typer.Exit(code=2)
        if configuration is not None and configuration_file is not None:
            formatter.error(
                message="--configuration and --configuration-file are mutually exclusive",
                error_code=ErrorCode.VALIDATION_ERROR,
            )
            raise typer.Exit(code=2)
        if no_files and output_dir:
            formatter.error(
                message="--no-files and --output-dir are mutually exclusive",
                error_code=ErrorCode.VALIDATION_ERROR,
            )
            raise typer.Exit(code=2)

    # ── Parse the optional body override (used only with --push) ─────────────
    config_body: dict[str, Any] | None = None
    if push:
        try:
            config_body = _parse_json_input(
                configuration, configuration_file, label="--configuration"
            )
        except ValueError as exc:
            formatter.error(message=str(exc), error_code=ErrorCode.VALIDATION_ERROR)
            raise typer.Exit(code=2) from None

    # ── Scaffold step (runs in scaffold-only mode and in push+files modes) ───
    scaffold: dict[str, Any] | None = None
    skip_scaffold = push and no_files
    if not skip_scaffold:
        component_service = get_service(ctx, "component_service")
        try:
            scaffold = component_service.generate_scaffold(
                alias=project,
                component_id=component_id,
                name=name or None,
            )
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None
        except KeboolaApiError as exc:
            exit_code = map_error_to_exit_code(exc)
            emit_api_error(formatter, exc, project=project or "")
            raise typer.Exit(code=exit_code) from None

    # A sync tree the files go into is locked before the remote create (L5):
    # a busy tree fails here, before anything exists in Keboola. Decided once:
    # a folder that is no sync tree now stays a plain folder for the whole
    # command (#827 round 2).
    sync_tree = False
    if output_dir and not (push and dry_run):
        sync_tree = _hold_output_dir(ctx, formatter, Path(output_dir), project)

    # ── Push path: also create remotely via Storage API ──────────────────────
    if push:
        config_service = get_service(ctx, "config_service")
        try:
            push_result = config_service.create_config(
                alias=project,
                component_id=component_id,
                name=name,
                description=description,
                configuration=config_body,
                branch_id=branch,
                dry_run=dry_run,
                validate=not no_validate,
                allow_plaintext_fallback=allow_plaintext,
            )
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None
        except KeboolaApiError as exc:
            exit_code = map_error_to_exit_code(exc)
            emit_api_error(formatter, exc, project=project or "")
            raise typer.Exit(code=exit_code) from None

        # When --push is set AND --output-dir is given AND we're not in
        # dry-run mode, ALSO write the scaffold to disk in addition to the
        # POST (the "scaffold + push" combo). Dry-run must NOT touch the
        # filesystem -- the user expects a preview, not a side effect.
        #
        # Issue #644: the config exists remotely at this point, so the file
        # must carry its identity (``_keboola.config_id``) and must land in
        # the subtree of the branch the config was actually created in --
        # otherwise the next ``sync push`` creates a duplicate (dev-branch
        # creates used to scaffold into ``main/``, invisible to the dev push
        # and a phantom "added" for the production push).
        #
        # ``silent=True``: the push-result envelope below is the authoritative
        # output for this path. In JSON mode emitting the scaffold envelope
        # too would produce two concatenated JSON documents on stdout (breaks
        # ``jq``); in human mode the dim banner adds noise above the "Created
        # config ..." line that already lists the same path. ``json_mode`` is
        # passed as a sentinel ``False`` because ``silent=True`` short-circuits
        # before it is read.
        if output_dir and scaffold is not None and not dry_run:
            created_id = str(push_result.get("id") or "")
            placement = (
                get_service(ctx, "sync_service").resolve_scaffold_placement(
                    alias=project or "",
                    project_root=Path(output_dir),
                    branch_id=push_result.get("branch_id"),
                )
                if sync_tree
                else ScaffoldPlacement(None)  # a plain folder: flat, no manifest touched
            )
            pushed_body = push_result.get("configuration")
            if created_id and config_body is not None and isinstance(pushed_body, dict):
                # An explicit body was pushed: mirror it exactly the way
                # ``sync pull`` would materialize it (real code extracted to
                # transform.sql/.py, not placeholder templates) -- writing the
                # placeholder scaffold here would make the next ``sync push``
                # overwrite the real remote config with TODOs.
                target_dir = _scaffold_target_dir(
                    output_dir, placement.branch_prefix, scaffold["directory"]
                )
                files_written = materialize_pushed_config(
                    component_id=component_id,
                    config_id=created_id,
                    name=str(push_result.get("name") or name),
                    description=str(push_result.get("description") or ""),
                    configuration=pushed_body,
                    config_dir=target_dir,
                )
                written_dir = target_dir
            else:
                if created_id:
                    scaffold = stamp_scaffold_config_id(
                        scaffold,
                        created_id,
                        pushed_config_base_hash(component_id, created_id, push_result),
                    )
                written_dir = _write_scaffold_to_disk(
                    formatter,
                    scaffold,
                    output_dir,
                    json_mode=False,
                    silent=True,
                    branch_prefix=placement.branch_prefix,
                )
                files_written = [f["path"] for f in scaffold["files"]]
            push_result["local_scaffold"] = {
                "directory": str(written_dir),
                "files": files_written,
                "config_id": created_id or None,
            }
            if placement.warning:
                push_result.setdefault("warnings", []).append(placement.warning)

        if formatter.json_mode:
            formatter.output(push_result)
        else:
            _render_push_result_human(formatter, push_result, component_id, name)
        return

    # ── Scaffold-only path: today's behavior, byte-for-byte unchanged ────────
    assert scaffold is not None  # narrowing for type-checker; skip_scaffold is False here.
    if output_dir:
        _write_scaffold_to_disk(
            formatter,
            scaffold,
            output_dir,
            json_mode=formatter.json_mode,
            branch_prefix=_detect_branch_prefix(Path(output_dir)) if sync_tree else None,
        )
    else:
        # Print scaffold content
        if formatter.json_mode:
            formatter.output(scaffold)
        else:
            formatter.console.print(f"\n[bold]Scaffold for [cyan]{component_id}[/cyan][/bold]")
            formatter.console.print(f"[dim]Directory: {scaffold['directory']}[/dim]\n")

            for file_entry in scaffold["files"]:
                file_name = file_entry["path"]
                content = file_entry["content"]

                # Determine lexer from file extension
                suffix = Path(file_name).suffix.lower()
                lexer = _EXT_TO_LEXER.get(suffix, "text")

                formatter.console.rule(f"[bold]{file_name}[/bold]")
                syntax = Syntax(
                    content,
                    lexer,
                    theme="monokai",
                    line_numbers=True,
                )
                formatter.console.print(syntax)
                formatter.console.print()


def _hold_output_dir(
    ctx: typer.Context, formatter: Any, output_dir: Path, project: str | None
) -> bool:
    """Hold :func:`sync_tree_scope` of *output_dir* until the command ends (L5).

    Returns whether *output_dir* is a sync tree (decided by the service); the
    command only keeps the scope open and reports its errors.
    """
    try:
        return ctx.with_resource(sync_tree_scope(output_dir))
    except ConfigError as exc:
        formatter.error(
            message=exc.message, error_code=getattr(exc, "error_code", ErrorCode.CONFIG_ERROR)
        )
        raise typer.Exit(code=5) from None
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc, project=project or "")
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None


def _scaffold_target_dir(output_dir: str, branch_prefix: str | None, scaffold_dir: str) -> Path:
    """Join the output dir, optional branch subtree, and scaffold directory."""
    if branch_prefix:
        return Path(output_dir) / branch_prefix / scaffold_dir
    return Path(output_dir) / scaffold_dir


def _write_scaffold_to_disk(
    formatter: Any,
    scaffold: dict[str, Any],
    output_dir: str,
    json_mode: bool,
    silent: bool = False,
    branch_prefix: str | None = None,
) -> Path:
    """Shared helper: write the generated scaffold files under ``output_dir``.

    ``branch_prefix`` selects the branch subtree (``None`` = flat layout).
    The scaffold-only path passes :func:`_detect_branch_prefix`'s result
    (historical behaviour -- default branch path or flat); the ``--push``
    path passes ``ScaffoldPlacement.branch_prefix``, because a dev-branch
    create must land in the dev branch's subtree (issue #644). Returns the
    directory the files were written into.

    Output rules:
    - ``silent=True``: write files only; emit no banner and no JSON envelope.
      Used by the ``--push --output-dir`` path, where the push-result envelope
      (single JSON in JSON mode; the "Created config ..." line in human mode)
      is the authoritative output and the scaffold-banner side-channel would
      either duplicate JSON (breaking ``jq`` pipes) or distract in human mode.
    - ``silent=False`` (default; scaffold-only mode): emit a JSON envelope
      ``{directory, files_written}`` when ``json_mode`` is set, otherwise a
      dim-formatted "Scaffold written to ..." banner.
    """
    base_path = _scaffold_target_dir(output_dir, branch_prefix, scaffold["directory"])
    base_path.mkdir(parents=True, exist_ok=True)

    for file_entry in scaffold["files"]:
        file_path = base_path / file_entry["path"]
        file_path.parent.mkdir(parents=True, exist_ok=True)
        # newline="" so Windows does not CRLF-translate scaffold files that
        # sit next to LF-only files written by sync pull (same convention as
        # SyncService._write_config_file).
        file_path.write_text(file_entry["content"], encoding="utf-8", newline="")

    if silent:
        return base_path

    if json_mode:
        formatter.output(
            {
                "directory": str(base_path),
                "files_written": [f["path"] for f in scaffold["files"]],
            }
        )
    else:
        formatter.console.print(
            f"[dim]Scaffold written to {base_path} ({len(scaffold['files'])} file(s))[/dim]"
        )
    return base_path


def _render_push_result_human(
    formatter: Any,
    result: dict[str, Any],
    component_id: str,
    name: str,
) -> None:
    """Render the human-mode banner for ``config new --push`` (dry-run + success)."""
    validation_status = result.get("validation_status", "skipped")
    validation_errors = result.get("validation_errors", []) or []
    branch_info = f" (branch {result['branch_id']})" if result.get("branch_id") else ""

    for warning in result.get("warnings", []) or []:
        formatter.console.print(f"[yellow]⚠ {escape(warning)}[/yellow]")
    if result.get("dry_run"):
        formatter.console.print(
            f"\n[bold]Dry-run -- would POST {escape(component_id)} '{escape(name)}'{branch_info}[/bold]\n"
        )
        formatter.console.print("[dim]Planned configuration body:[/dim]")
        formatter.console.print(json.dumps(result.get("configuration", {}), indent=2))
        if validation_status == "ok":
            formatter.console.print("\n[green]✓ Schema validation passed[/green]")
        elif validation_status == "skipped":
            formatter.console.print(
                "\n[yellow]⚠ Schema validation skipped[/yellow] "
                "[dim](empty shell, no schema available, or --no-validate)[/dim]"
            )
        else:  # failed
            formatter.console.print("\n[red]✗ Schema validation failed:[/red]")
            for err in validation_errors:
                formatter.console.print(f"  [red]• {escape(err)}[/red]")
        return

    config_id = result.get("id", "")
    formatter.success(
        f"Created config '{escape(name)}' [{config_id}] in {escape(component_id)}{branch_info}"
    )
    local_scaffold = result.get("local_scaffold")
    if local_scaffold:
        id_note = ", config_id recorded" if local_scaffold.get("config_id") else ""
        formatter.console.print(
            f"[dim]Files written to {escape(local_scaffold['directory'])} "
            f"({len(local_scaffold['files'])} file(s){id_note})[/dim]"
        )
    if validation_status == "skipped":
        formatter.console.print(
            "[dim]Note: schema validation was skipped "
            "(empty shell, no schema available, or --no-validate).[/dim]"
        )
    _emit_plaintext_written_warning(formatter, result)


# ── Config metadata commands ───────────────────────────────────────────


@config_app.command("metadata-list", rich_help_panel="Metadata")
def config_metadata_list(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    branch: int | None = typer.Option(
        None, "--branch", help="Dev branch ID (defaults to active branch)"
    ),
) -> None:
    """List all metadata entries on a configuration."""
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)
    service = get_service(ctx, "config_service")
    try:
        result = service.list_config_metadata(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            branch_id=effective_branch,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if formatter.json_mode:
        formatter.output(result)
    else:
        entries = result.get("metadata", [])
        if not entries:
            formatter.console.print("[dim]No metadata entries.[/dim]")
        else:
            for e in entries:
                formatter.console.print(
                    f"  [dim]{escape(str(e.get('id', '')))}[/dim]  [green]{escape(e.get('key', ''))}[/green] = {escape(str(e.get('value', '')))}  [dim]{escape(e.get('provider', 'user'))}[/dim]"
                )


@config_app.command("get-metadata", rich_help_panel="Metadata")
def config_get_metadata(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    key: str = typer.Option(..., "--key", help="Metadata key to read"),
    branch: int | None = typer.Option(
        None, "--branch", help="Dev branch ID (defaults to active branch)"
    ),
) -> None:
    """Read a single metadata value by key.

    Exits with code 1 (NOT_FOUND) if the key is not present.
    """
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)
    service = get_service(ctx, "config_service")
    try:
        result = service.get_config_metadata_value(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            key=key,
            branch_id=effective_branch,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)
    formatter.output(result, lambda c, d: c.print(d["value"]))


@config_app.command("set-metadata", rich_help_panel="Metadata")
def config_set_metadata(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    key: str = typer.Option(..., "--key", help="Metadata key to set"),
    value: str = typer.Option(..., "--value", help="Metadata value (string)"),
    branch: int | None = typer.Option(
        None, "--branch", help="Dev branch ID (defaults to active branch)"
    ),
) -> None:
    """Set a metadata key/value on a configuration (upsert)."""
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)
    service = get_service(ctx, "config_service")
    try:
        result = service.set_config_metadata(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            key=key,
            value=value,
            branch_id=effective_branch,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)
    formatter.output(
        result, lambda c, d: c.print(f"[bold green]Success:[/bold green] {d['message']}")
    )


@config_app.command("delete-metadata", rich_help_panel="Metadata")
def config_delete_metadata(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    metadata_id: int = typer.Option(..., "--metadata-id", help="Numeric ID from metadata-list"),
    branch: int | None = typer.Option(
        None, "--branch", help="Dev branch ID (defaults to active branch)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Delete a configuration metadata entry by its numeric ID."""
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)

    _confirm_or_abort(
        formatter, yes, f"Delete metadata ID {metadata_id} from {component_id}/{config_id}?"
    )

    service = get_service(ctx, "config_service")
    try:
        result = service.delete_config_metadata(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            metadata_id=metadata_id,
            branch_id=effective_branch,
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)
    formatter.output(
        result, lambda c, d: c.print(f"[bold green]Success:[/bold green] {d['message']}")
    )


@config_app.command("set-folder", rich_help_panel="Metadata")
def config_set_folder(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    name: str = typer.Option(..., "--name", "-n", help="Folder name (empty string to clear)"),
    branch: int | None = typer.Option(
        None, "--branch", help="Dev branch ID (defaults to active branch)"
    ),
) -> None:
    """Set the UI folder of a configuration (its `folder` field).

    Organises configs into named groups in the Keboola UI. The name is
    trimmed; pass an empty string to remove the folder assignment.
    Setting the folder creates no configuration version.
    """
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)
    service = get_service(ctx, "config_service")
    try:
        result = service.set_config_folder(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            folder_name=name,
            branch_id=effective_branch,
        )
    except FeatureNotEnabledError as exc:
        # The stack ignored the folder field: never print a success.
        formatter.error(message=exc.message, error_code=ErrorCode.FEATURE_NOT_ENABLED)
        raise typer.Exit(code=5) from None
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)
    formatter.output(
        result, lambda c, d: c.print(f"[bold green]Success:[/bold green] {d['message']}")
    )


def _parse_kv_var(raw: str) -> tuple[str, str]:
    """Split a ``KEY=VALUE`` token into ``(key, value)``; ``#``-prefix preserved."""
    if "=" not in raw:
        raise typer.BadParameter(
            f"Invalid --var: '{raw}'. Expected KEY=VALUE (use # prefix for secrets)."
        )
    key, _, value = raw.partition("=")
    key = key.strip()
    if not key:
        raise typer.BadParameter(f"Invalid --var: '{raw}'. Empty key.")
    return key, value


@config_app.command("variables-set", rich_help_panel="Variables")
def config_variables_set(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ..., "--component-id", help="Component ID of the config to attach variables to"
    ),
    config_id: str = typer.Option(
        ..., "--config-id", help="Configuration ID to attach variables to"
    ),
    variable: list[str] | None = typer.Option(
        None,
        "--var",
        help="Variable as KEY=VALUE (repeatable). Prefix key with # to mark as a secret (auto-encrypted).",
    ),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Replace ALL variable values instead of merging (drops any keys not in --var).",
    ),
    variables_id: str | None = typer.Option(
        None,
        "--variables-id",
        help="Attach parent to an existing keboola.variables config (skips auto-create).",
    ),
    values_id: str | None = typer.Option(
        None,
        "--values-id",
        help="Attach to a specific values row (defaults to the first row).",
    ),
    branch: int | None = typer.Option(None, "--branch", help="Development branch ID (per-project)"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview the change without writing to Keboola."
    ),
    allow_plaintext: bool = typer.Option(
        False,
        "--allow-plaintext-on-encrypt-failure",
        help="Fall back to plaintext if encryption fails (NOT recommended).",
    ),
) -> None:
    """Assign variables to a config (auto-creates backing keboola.variables on first call).

    Variables are presented as a flat KEY=VALUE dict. The implementation detail
    that Keboola stores them as a separate keboola.variables configuration with
    rows is hidden: first call creates the sibling config named
    <parent-name>-vars + default row; subsequent calls update the same row.

    --replace needs the destructive permission class: it drops the values
    of all keys that are not in --var.
    """
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    if replace:
        check_cli_operation(ctx, "config.variables-set --replace")

    raw_vars = variable or []
    if not raw_vars:
        formatter.error(
            message="At least one --var KEY=VALUE is required.",
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
        raise typer.Exit(code=2)

    variables_dict: dict[str, str] = {}
    for raw in raw_vars:
        try:
            key, value = _parse_kv_var(raw)
        except typer.BadParameter as exc:
            formatter.error(message=str(exc), error_code=ErrorCode.INVALID_ARGUMENT)
            raise typer.Exit(code=2) from None
        variables_dict[key] = value

    effective_branch = resolve_branch(config_store, project, branch)

    service = get_service(ctx, "variables_service")

    if dry_run:
        try:
            current = service.get_variables(
                alias=project,
                component_id=component_id,
                config_id=config_id,
                branch_id=effective_branch,
            )
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None

        result = variables_preview(current, variables_dict, replace=replace)
        if formatter.json_mode:
            formatter.output(result)
        else:
            format_variables_dry_run(formatter, result)
        return

    try:
        result = service.set_variables(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            variables=variables_dict,
            replace=replace,
            variables_id=variables_id,
            values_id=values_id,
            branch_id=effective_branch,
            allow_plaintext_fallback=allow_plaintext,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        format_variables_set(formatter, result)
        _emit_plaintext_written_warning(formatter, result)


@config_app.command("variables-get", rich_help_panel="Variables")
def config_variables_get(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ..., "--component-id", help="Component ID of the config whose variables to read"
    ),
    config_id: str = typer.Option(
        ..., "--config-id", help="Configuration ID whose variables to read"
    ),
    branch: int | None = typer.Option(None, "--branch", help="Development branch ID (per-project)"),
) -> None:
    """Read the current variable values attached to a config."""
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)

    service = get_service(ctx, "variables_service")
    try:
        result = service.get_variables(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            branch_id=effective_branch,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        format_variables_get(formatter, result)


@config_app.command("variables-clear", rich_help_panel="Variables")
def config_variables_clear(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ..., "--component-id", help="Component ID of the config to unlink"
    ),
    config_id: str = typer.Option(
        ..., "--config-id", help="Configuration ID to unlink variables from"
    ),
    branch: int | None = typer.Option(None, "--branch", help="Development branch ID (per-project)"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Skip confirmation prompt.",
    ),
) -> None:
    """Unlink variables from a config (does NOT delete the underlying keboola.variables)."""
    formatter = get_formatter(ctx)
    config_store: ConfigStore = ctx.obj["config_store"]
    effective_branch = resolve_branch(config_store, project, branch)

    _confirm_or_abort(
        formatter,
        yes,
        f"Unlink variables from {component_id}/{config_id}? "
        "(The underlying variables config will NOT be deleted.)",
    )

    service = get_service(ctx, "variables_service")
    try:
        result = service.clear_variables(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            branch_id=effective_branch,
        )
    except KeboolaApiError as exc:
        emit_api_error(formatter, exc)
        raise typer.Exit(code=map_error_to_exit_code(exc)) from None
    except ConfigError as exc:
        formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
        raise typer.Exit(code=5) from None

    if formatter.json_mode:
        formatter.output(result)
    else:
        format_variables_clear(formatter, result)


# ── config row-create ──────────────────────────────────────────────────────────


@config_app.command("row-create", rich_help_panel="Rows")
def config_row_create(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID (e.g. keboola.python-transformation-v2)",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID to add the row to",
    ),
    name: str = typer.Option(
        ...,
        "--name",
        "-n",
        help="Row name",
    ),
    description: str = typer.Option(
        "",
        "--description",
        help="Row description",
    ),
    configuration: str | None = typer.Option(
        None,
        "--configuration",
        help="Row configuration JSON, inline",
    ),
    configuration_file: Path | None = typer.Option(
        None,
        "--configuration-file",
        help="Read the row configuration JSON from a file (- for stdin)",
        allow_dash=True,
    ),
    is_disabled: bool = typer.Option(
        False,
        "--is-disabled",
        help="Create the row in disabled state (excluded from job runs)",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Create in a specific dev branch ID (defaults to active branch)",
    ),
    allow_plaintext: bool = typer.Option(
        False,
        "--allow-plaintext-on-encrypt-failure",
        help="Allow write even if secret encryption fails (DANGEROUS: secrets stored as plaintext)",
    ),
    direct: bool = typer.Option(False, "--direct", help=DIRECT_HELP),
    reason: str | None = typer.Option(None, "--reason", help=REASON_HELP, callback=REASON_CALLBACK),
    reason_file: Path | None = typer.Option(
        None, "--reason-file", help=REASON_FILE_HELP, allow_dash=True
    ),
) -> None:
    """Create a new configuration row.

    In a code-first sync tree (manifest `gitops: true`) the row goes to the
    local files of the open change (`kbagent change create`), not to Keboola;
    --direct --reason writes to Keboola instead.

    \b
    Examples:
      # Create a row with a name only (empty configuration)
      kbagent config row-create --project P --component-id C --config-id ID --name "Row 1"

      # Create a row with configuration content
      kbagent config row-create --project P --component-id C --config-id ID \\
        --name "Row 1" --configuration '{"parameters": {"table": "orders"}}'

      # Create from a JSON file
      kbagent config row-create --project P --component-id C --config-id ID \\
        --name "Row 1" --configuration-file row.json

      # Create a disabled row
      kbagent config row-create --project P --component-id C --config-id ID \\
        --name "Row 1" --is-disabled
    """
    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    try:
        config_dict = _parse_json_input(
            configuration or None, configuration_file, label="--configuration"
        )
    except ValueError as exc:
        formatter.error(message=str(exc), error_code=ErrorCode.VALIDATION_ERROR)
        raise typer.Exit(code=2) from None

    try:
        result = service.create_config_row(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            name=name,
            description=description,
            configuration=config_dict,
            is_disabled=is_disabled,
            branch_id=branch,
            allow_plaintext_fallback=allow_plaintext,
            direct_reason=direct_reason(ctx, "config.row-create", direct, reason, reason_file),
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if report_code_first(formatter, result):
        return
    if formatter.json_mode:
        formatter.output(result)
    else:
        row_name = result.get("name", name)
        row_id = result.get("id", "")
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        formatter.success(
            f"Created row '{escape(row_name)}' [{row_id}] "
            f"in {escape(component_id)}/{escape(config_id)}{branch_info}"
        )
        _emit_plaintext_written_warning(formatter, result)


# ── config row-update ──────────────────────────────────────────────────────────


@config_app.command("row-update", rich_help_panel="Rows")
def config_row_update(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(
        ...,
        "--component-id",
        help="Component ID",
    ),
    config_id: str = typer.Option(
        ...,
        "--config-id",
        help="Configuration ID",
    ),
    row_id: str = typer.Option(
        ...,
        "--row-id",
        help="Row ID to update",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        "-n",
        help="New row name",
    ),
    description: str | None = typer.Option(
        None,
        "--description",
        help="New row description",
    ),
    configuration: str | None = typer.Option(
        None,
        "--configuration",
        help="Row configuration JSON, inline",
    ),
    configuration_file: Path | None = typer.Option(
        None,
        "--configuration-file",
        help="Read the row configuration JSON from a file (- for stdin)",
        allow_dash=True,
    ),
    set_values: list[str] | None = typer.Option(
        None,
        "--set",
        help="Set a nested value: PATH=VALUE (e.g. --set 'parameters.table=orders')",
    ),
    merge: bool = typer.Option(
        False,
        "--merge",
        help="Deep-merge into existing row config instead of replacing",
    ),
    change_description: str | None = typer.Option(
        None,
        "--change-description",
        help="Version changeDescription for the audit trail (default: auto-generated)",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would change without applying",
    ),
    is_disabled: bool = typer.Option(
        False,
        "--is-disabled",
        help="Disable the row (mutually exclusive with --is-enabled)",
    ),
    is_enabled: bool = typer.Option(
        False,
        "--is-enabled",
        help="Enable the row (mutually exclusive with --is-disabled)",
    ),
    branch: int | None = typer.Option(
        None,
        "--branch",
        help="Update in a specific dev branch ID (defaults to active branch)",
    ),
    allow_plaintext: bool = typer.Option(
        False,
        "--allow-plaintext-on-encrypt-failure",
        help="Allow write even if secret encryption fails (DANGEROUS: secrets stored as plaintext)",
    ),
    direct: bool = typer.Option(False, "--direct", help=DIRECT_HELP),
    reason: str | None = typer.Option(None, "--reason", help=REASON_HELP, callback=REASON_CALLBACK),
    reason_file: Path | None = typer.Option(
        None, "--reason-file", help=REASON_FILE_HELP, allow_dash=True
    ),
) -> None:
    """Update an existing configuration row.

    In a code-first sync tree (manifest `gitops: true`) the row goes to the
    local files of the open change (`kbagent change create`), not to Keboola;
    --direct --reason writes to Keboola instead.

    \b
    Content options modify the row configuration JSON:
      --configuration / --configuration-file : a full JSON blob (inline, or a file; - for stdin)
      --set PATH=VALUE : set a single nested key (repeatable)
      --merge : deep-merge into existing row config (preserves sibling keys)
      --dry-run : preview changes without applying

    \b
    Examples:
      # Update just the name
      kbagent config row-update --project P --component-id C --config-id ID --row-id R --name "New name"

      # Replace row configuration from a file
      kbagent config row-update --project P --component-id C --config-id ID --row-id R \\
        --configuration-file row.json

      # Set a single nested value (merge implied)
      kbagent config row-update --project P --component-id C --config-id ID --row-id R \\
        --set 'parameters.table=new_table'

      # Preview changes without applying
      kbagent config row-update --project P --component-id C --config-id ID --row-id R \\
        --set 'parameters.table=new_table' --dry-run

      # Disable a row (excludes it from job runs)
      kbagent config row-update --project P --component-id C --config-id ID --row-id R --is-disabled

      # Set a meaningful version changeDescription for the audit trail
      kbagent config row-update --project P --component-id C --config-id ID --row-id R \\
        --set 'parameters.table=new_table' --change-description "AI-1234: repoint row"
    """
    if is_disabled and is_enabled:
        formatter = get_formatter(ctx)
        formatter.error(
            message="--is-disabled and --is-enabled are mutually exclusive.",
            error_code=ErrorCode.VALIDATION_ERROR,
        )
        raise typer.Exit(code=2) from None

    is_disabled_value: bool | None = None
    if is_disabled:
        is_disabled_value = True
    elif is_enabled:
        is_disabled_value = False

    formatter = get_formatter(ctx)
    service = get_service(ctx, "config_service")

    try:
        config_dict = _parse_json_input(
            configuration or None, configuration_file, label="--configuration"
        )
    except ValueError as exc:
        formatter.error(message=str(exc), error_code=ErrorCode.VALIDATION_ERROR)
        raise typer.Exit(code=2) from None

    parsed_sets: list[tuple[str, object]] | None = None
    if set_values:
        parsed_sets = []
        for item in set_values:
            if "=" not in item:
                formatter.error(
                    message=f"Invalid --set format: '{item}'. Expected PATH=VALUE.",
                    error_code=ErrorCode.VALIDATION_ERROR,
                )
                raise typer.Exit(code=2) from None
            path, _, raw_value = item.partition("=")
            parsed_sets.append((path.strip(), _parse_set_value(raw_value.strip())))

    _guard_set_paths(formatter, parsed_sets)

    effective_merge = merge or bool(parsed_sets)

    try:
        result = service.update_config_row(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            row_id=row_id,
            name=name,
            description=description,
            configuration=config_dict,
            set_paths=parsed_sets,
            merge=effective_merge,
            dry_run=dry_run,
            change_description=change_description,
            is_disabled=is_disabled_value,
            branch_id=branch,
            allow_plaintext_fallback=allow_plaintext,
            direct_reason=direct_reason(ctx, "config.row-update", direct, reason, reason_file),
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if report_code_first(
        formatter, result, change_description_given=change_description is not None
    ):
        return

    if result.get("dry_run"):
        changes = result.get("changes", [])
        if formatter.json_mode:
            formatter.output(result)
        else:
            if not changes:
                formatter.success("No changes detected.")
            else:
                formatter.console.print(f"\n[bold]Dry-run: {len(changes)} change(s)[/bold]\n")
                for change in changes:
                    formatter.console.print(f"  {change}")
                formatter.console.print()
            change_desc = result.get("change_description")
            if change_desc:
                formatter.console.print(f"[dim]changeDescription:[/dim] {change_desc}")
        return

    if formatter.json_mode:
        formatter.output(result)
    else:
        updated_name = result.get("name", row_id)
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        formatter.success(
            f"Updated row '{escape(updated_name)}' [{row_id}] "
            f"in {escape(component_id)}/{escape(config_id)}{branch_info}"
        )
        _emit_plaintext_written_warning(formatter, result)


# ── config row-delete ──────────────────────────────────────────────────────────


@config_app.command("row-delete", rich_help_panel="Rows")
def config_row_delete(
    ctx: typer.Context,
    project: str = typer.Option(None, "--project", "-p", help=PROJECT_HELP),
    component_id: str = typer.Option(..., "--component-id", help="Component ID"),
    config_id: str = typer.Option(..., "--config-id", help="Configuration ID"),
    row_id: str = typer.Option(..., "--row-id", help="Row ID to delete"),
    branch: int | None = typer.Option(
        None, "--branch", help="Delete from a specific dev branch ID (defaults to active branch)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    direct: bool = typer.Option(False, "--direct", help=DIRECT_HELP),
    reason: str | None = typer.Option(None, "--reason", help=REASON_HELP, callback=REASON_CALLBACK),
    reason_file: Path | None = typer.Option(
        None, "--reason-file", help=REASON_FILE_HELP, allow_dash=True
    ),
) -> None:
    """Delete a configuration row.

    In a code-first sync tree (manifest `gitops: true`) the row's local
    directory is removed in the open change (`sync push --force` deletes the
    row in Keboola); --direct --reason deletes it in Keboola instead.

    \b
    Examples:
      kbagent config row-delete --project P --component-id C --config-id ID --row-id ROW
      kbagent config row-delete --project P --component-id C --config-id ID --row-id ROW --yes
    """
    formatter = get_formatter(ctx)
    config_store = ctx.obj["config_store"]
    branch = resolve_branch(config_store, project, branch)

    _confirm_or_abort(formatter, yes, f"Delete row [{row_id}] from {component_id}/{config_id}?")

    service = get_service(ctx, "config_service")

    try:
        result = service.delete_config_row(
            alias=project,
            component_id=component_id,
            config_id=config_id,
            row_id=row_id,
            branch_id=branch,
            direct_reason=direct_reason(ctx, "config.row-delete", direct, reason, reason_file),
        )
    except (ConfigError, KeboolaApiError) as exc:
        _handle_config_service_error(formatter, exc)

    if report_code_first(formatter, result):
        return
    if formatter.json_mode:
        formatter.output(result)
    else:
        branch_info = ""
        if result.get("branch_id"):
            branch_info = f" (branch {result['branch_id']})"
        formatter.success(
            f"Deleted row [{row_id}] from {escape(component_id)}/{escape(config_id)}{branch_info}"
        )


# ── config oauth-url ───────────────────────────────────────────────────────────

# `config state-get` / `config state-set` live in config_state.py (file-size-budget
# split, see that module's docstring) but register on THIS module's `config_app`.
# Import for the side effect only -- nothing here references the module by name.
from . import config_state as _config_state  # noqa: E402,F401

# The clone command (issue #587) lives in a private module -- config.py is
# past its grandfathered commands-file size ceiling. Mounted here so it shares
# the `config.*` permission namespace and appears in `kbagent config --help`.
from ._config_clone_cmd import register as _register_clone_command  # noqa: E402
from ._config_oauth import register as _register_oauth_command  # noqa: E402
from ._config_trash_cmd import register as _register_trash_commands  # noqa: E402

_register_clone_command(config_app)
_register_oauth_command(config_app)
_register_trash_commands(config_app)
