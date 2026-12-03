"""The local checks ``change finish`` runs before it commits (#1065, W20).

``sync validate --changed`` (offline when no project resolves) and ``sync
plan`` on the change's tree, so a pull request does not fail its CI check for
something the author could see first. The plan, rendered as the same Markdown
the CI comment uses, goes into the body of the new pull request.

- A validate error refuses the finish (``CHANGE_REFUSED`` from the service);
  ``--skip-checks`` skips both checks.
- A plan that cannot be computed (no project, an API error) is a
  ``PLAN_NOT_AVAILABLE`` warning: the plan informs, it does not gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from ..errors import ConfigError, KeboolaApiError
from ..sync.code_first import find_sync_root
from ._helpers import get_service, resolve_project_alias_or_none
from ._sync_check_render import plan_markdown, plan_summary, validate_summary
from ._sync_errors import sync_errors

PLAN_NOT_AVAILABLE_CODE = "PLAN_NOT_AVAILABLE"
# Validate errors a refusal names in its details; the rest are counted.
MAX_ERRORS_KEPT = 20


def _compact(error: dict[str, Any]) -> dict[str, Any]:
    return {k: error.get(k) for k in ("code", "path", "file", "message") if error.get(k)}


def run_change_checks(
    ctx: typer.Context, formatter: Any, directory: Path, project: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """``(checks, plan_markdown)``; ``(None, None)`` when *directory* is in no sync tree.

    The service then reports the missing tree itself.
    """
    root = find_sync_root(directory)
    if root is None:
        return None, None
    alias = resolve_project_alias_or_none(ctx, formatter, project)
    service = get_service(ctx, "sync_check_service")
    with sync_errors(formatter):
        validated = service.validate(root, alias=alias, changed_only=True)
    summary = validated["summary"]
    checks: dict[str, Any] = {
        "validate": {
            "configs": summary["configs"],
            "failed": summary["failed"],
            "warnings": summary["warnings"],
            "offline": alias is None,
            "summary": validate_summary(validated),
            "errors": [_compact(e) for e in validated.get("errors", [])[:MAX_ERRORS_KEPT]],
        },
        "plan": None,
        "warnings": [],
    }
    if summary["failed"]:
        return checks, None
    if alias is None:
        checks["warnings"].append(
            {
                "code": PLAN_NOT_AVAILABLE_CODE,
                "message": "No project resolves, so sync plan did not run: the pull request "
                "gets its plan from CI.",
            }
        )
        return checks, None
    try:
        planned = service.plan(alias, root)
    except (ConfigError, KeboolaApiError) as exc:
        checks["warnings"].append(
            {
                "code": PLAN_NOT_AVAILABLE_CODE,
                "message": f"sync plan failed ({exc.message}); the pull request gets its plan "
                "from CI.",
            }
        )
        return checks, None
    checks["plan"] = {
        "summary": plan_summary(planned),
        "changes": len(planned["changes"]),
        "errors": len(planned["errors"]),
    }
    return checks, plan_markdown(planned)
