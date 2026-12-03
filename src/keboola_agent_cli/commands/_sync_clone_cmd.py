"""``kbagent sync clone`` -- copy a reference tree into a fresh project.

Thin CLI layer over :meth:`services.sync_service.SyncService.clone_project`.

Lives in a private module because ``commands/sync.py`` is at the commands
hard ceiling (``make loc-check``). Mounted onto ``sync_app`` via
:func:`register` at the place the command used to be defined, so the
permission key stays ``sync.clone`` and ``kbagent sync --help`` keeps its
order.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ._helpers import (
    emit_api_error,
    finish_items,
    get_formatter,
    get_service,
    map_error_to_exit_code,
)
from ._sync_clone_render import clone_summary, clone_total, print_clone_result


def _load_override_file(path: Path) -> dict[str, str]:
    """Load a clone override map (JSON or YAML) as a flat ``{str: str}`` dict.

    Values must be scalars (bucket ids, variable values, and path prefixes are
    all strings); a nested mapping or list raises instead of being silently
    stringified into a bogus ID.
    """
    from ..yaml_input import load_flat_scalar_mapping

    return load_flat_scalar_mapping(path, label="override file")


def register(sync_app: typer.Typer) -> None:
    """Mount ``sync clone`` on ``sync_app``."""

    @sync_app.command("clone")
    def sync_clone(
        ctx: typer.Context,
        source: Path = typer.Option(
            ...,
            "--source",
            help="Reference synced project directory (must contain .keboola/manifest.json)",
        ),
        target: str = typer.Option(
            ...,
            "--target",
            help="Target project alias to clone INTO (a fresh/empty project on first clone)",
        ),
        target_dir: Path = typer.Option(
            ...,
            "--target-dir",
            help="Directory to materialise the clone into (must not exist on first clone)",
        ),
        bucket_map: Path | None = typer.Option(
            None,
            "--bucket-map",
            help="JSON/YAML file mapping {old_bucket_id: new_bucket_id} for input/output rewrites",
        ),
        variable_values: Path | None = typer.Option(
            None,
            "--variable-values",
            help="JSON/YAML file mapping {variable_name: value} to override keboola.variables rows",
        ),
        instance_rename: Path | None = typer.Option(
            None,
            "--instance-rename",
            help="JSON/YAML file mapping {old_path_prefix: new_path_prefix} to rename config dirs",
        ),
        dry_run: bool = typer.Option(
            False,
            "--dry-run",
            help="Apply overrides and show the would-be diff without pushing",
        ),
        branch: int | None = typer.Option(
            None,
            "--branch",
            help="Target dev branch id (default: the target's 'branch use' branch, else production)",
        ),
        create_buckets: bool = typer.Option(
            True,
            "--create-buckets/--no-create-buckets",
            help="Create the reference tree's storage buckets in the target -- on by "
            "default, --no-create-buckets skips it. Tables and their data are never copied.",
        ),
    ) -> None:
        """Clone a reference project into a fresh target, parameterised by overrides.

        Copies the reference tree, applies declarative overrides (bucket_map,
        variable_values, instance_rename), and pushes so every config is CREATEd
        fresh -- flow and orchestrator task configIds, schedule targets, and
        transformation variable and shared-code links are remapped reference->ULID
        automatically. Schedules are not activated and data apps are not deployed.
        The warnings list these, encrypted values the target cannot decrypt, and
        tasks that run a config not in the tree. Only the run that creates the
        configs reports the warnings, so keep them. Idempotent: re-running with an
        existing --target-dir just pushes and reports no_changes.
        """
        formatter = get_formatter(ctx)
        service = get_service(ctx, "sync_service")

        try:
            overrides: dict[str, Any] = {}
            if bucket_map is not None:
                overrides["bucket_map"] = _load_override_file(bucket_map)
            if variable_values is not None:
                overrides["variable_values"] = _load_override_file(variable_values)
            if instance_rename is not None:
                overrides["instance_rename"] = _load_override_file(instance_rename)
            overrides["create_buckets"] = create_buckets

            result = service.clone_project(
                source=source,
                target_alias=target,
                target_dir=target_dir,
                overrides=overrides,
                dry_run=dry_run,
                branch_override=branch,
            )
        except FileNotFoundError as exc:
            formatter.error(message=str(exc), error_code=ErrorCode.NOT_INITIALIZED)
            raise typer.Exit(code=1) from None
        except FileExistsError as exc:
            formatter.error(message=str(exc), error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None
        except ConfigError as exc:
            formatter.error(message=exc.message, error_code=ErrorCode.CONFIG_ERROR)
            raise typer.Exit(code=5) from None
        except KeboolaApiError as exc:
            emit_api_error(formatter, exc)
            raise typer.Exit(code=map_error_to_exit_code(exc)) from None

        # A clone where every config failed used to print "Success ... 0 created"
        # and exit 0 -- the failures were warnings under a green line (#745). A
        # bucket the clone could not create or link is a failed item too.
        failed = len(result.get("errors", [])) + len(result.get("bucket_errors", []))
        finish_items(
            formatter,
            result,
            failed=failed,
            total=clone_total(result, failed),
            noun="items",
            summary=clone_summary(result),
            render=lambda: print_clone_result(formatter, result),
        )
