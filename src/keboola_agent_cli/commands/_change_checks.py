"""The local checks ``change finish`` runs (#1065, W20).

``sync validate --changed`` before the commit and ``sync plan`` after the
encryption, both on the PRODUCTION tree and branch -- the target of the
governed writes, also on a change linked to a dev branch -- so a pull request
does not fail its CI check for something the author could see first.

- A validate error refuses the finish (``CHANGE_REFUSED`` from the service),
  except a plaintext ``#`` value (``SYNC_PLAINTEXT_SECRET``): ``change finish``
  encrypts those before it commits, so they are listed as ``will_encrypt``.
  ``--skip-checks`` skips both checks.
- The plan is built AFTER the encryption (the service calls
  :meth:`ChangeChecks.plan` once the commit is made), so the tree it reads
  holds ciphertext only; it is masked once more with the plaintext values the
  tree held before (defense in depth: the renderers print key paths, never
  values).
- The plan goes into the PR body only when the repository's check workflow
  posts plan comments: ``sync ci-init --no-plan-comment`` turns both off.
- A plan that cannot be computed (no project, an API error) is a
  ``PLAN_NOT_AVAILABLE`` warning: the plan informs, it does not gate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import typer

from ..errors import ConfigError, ErrorCode, KeboolaApiError
from ..sync.ci_templates import plan_comments_enabled
from ..sync.code_first import find_sync_root
from ..sync.git_utils import get_git_root
from ..sync.secrets import mask_secret_values, plaintext_secret_values
from ._helpers import get_service, resolve_project_alias_or_none
from ._sync_check_render import plan_markdown, plan_summary, validate_summary
from ._sync_errors import sync_errors

PLAN_NOT_AVAILABLE_CODE = "PLAN_NOT_AVAILABLE"
# Validate errors a refusal names in its details; the rest are counted.
MAX_ERRORS_KEPT = 20
# `--branch 0`: production, whatever branch mapping the change branch has.
PRODUCTION = 0
_WILL_ENCRYPT = ErrorCode.SYNC_PLAINTEXT_SECRET.value


@dataclass
class ChangeChecks:
    """What the local checks found, and how to build the plan for the PR body.

    ``record`` is None when the checks did not run (``--skip-checks``, or no
    sync tree: the service then reports the missing tree).
    """

    record: dict[str, Any] | None = None
    service: Any = None
    alias: str | None = None
    root: Path | None = None
    secrets: frozenset[str] = field(default_factory=frozenset)
    in_body: bool = False

    def plan(self) -> str | None:
        """The plan Markdown for the PR body, read after the encryption; None when not wanted."""
        if self.record is None or self.root is None:
            return None
        warnings = self.record["warnings"]
        if not self.in_body:
            self.record["plan_in_body"] = False
            return None
        if self.alias is None:
            warnings.append(_plan_missing("no project resolves, so sync plan did not run"))
            return None
        try:
            planned = self.service.plan(self.alias, self.root, branch_override=PRODUCTION)
        except (ConfigError, KeboolaApiError) as exc:
            warnings.append(_plan_missing(f"sync plan failed ({exc.message})"))
            return None
        self.record["plan"] = {
            "summary": plan_summary(planned),
            "changes": len(planned["changes"]),
            "errors": len(planned["errors"]),
        }
        self.record["plan_in_body"] = True
        return mask_secret_values(plan_markdown(planned), self.secrets)


def _plan_missing(why: str) -> dict[str, str]:
    return {
        "code": PLAN_NOT_AVAILABLE_CODE,
        "message": f"No plan in the pull request body: {why}. CI posts it.",
    }


def _compact(error: dict[str, Any]) -> dict[str, Any]:
    return {k: error.get(k) for k in ("code", "path", "file", "message") if error.get(k)}


def run_change_checks(
    ctx: typer.Context, formatter: Any, directory: Path, project: str | None
) -> ChangeChecks:
    """Validate the change's tree; an empty :class:`ChangeChecks` when there is no sync tree."""
    root = find_sync_root(directory)
    if root is None:
        return ChangeChecks()
    alias = resolve_project_alias_or_none(ctx, formatter, project)
    service = get_service(ctx, "sync_check_service")
    with sync_errors(formatter):
        validated = service.validate(
            root, alias=alias, branch_override=PRODUCTION, changed_only=True
        )
    errors = validated.get("errors", [])
    blocking = [e for e in errors if e.get("code") != _WILL_ENCRYPT]
    failed_paths = {e.get("path") for e in blocking}
    git_root = get_git_root(root)
    checks: dict[str, Any] = {
        "validate": {
            "configs": validated["summary"]["configs"],
            "failed": len(failed_paths),
            "warnings": validated["summary"]["warnings"],
            "offline": alias is None,
            "summary": validate_summary(validated),
            "errors": [_compact(e) for e in blocking[:MAX_ERRORS_KEPT]],
            # OVERLAPS_OPEN_DRIFT / REMOTE_CHANGED_SINCE_BASE (W15) are named in the refusal.
            "codes": sorted({str(e.get("code")) for e in blocking if e.get("code")}),
            # Plaintext `#` values: change finish encrypts them before it commits.
            "will_encrypt": sorted({str(e.get("path")) for e in errors if e not in blocking}),
        },
        "plan": None,
        "warnings": [],
    }
    return ChangeChecks(
        record=checks,
        service=service,
        alias=alias,
        root=root,
        secrets=plaintext_secret_values(root),
        in_body=git_root is not None and plan_comments_enabled(git_root),
    )
