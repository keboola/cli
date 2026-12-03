"""What code-first mode covers (#1065, W19): the coverage matrix in one place.

Code-first mode is a guard rail, not a lock (D1): it makes changes
auditable by convention, it does not enforce them. The same three classes
are stated by ``sync report`` (its header line), ``sync doctor``, ``kbagent
context`` and ``code-first-workflow.md``, so they cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CoverageClass:
    """One row of the coverage matrix: what falls in the class and how it is handled."""

    name: str
    label: str
    what: str
    how: str


COVERAGE: tuple[CoverageClass, ...] = (
    CoverageClass(
        name="governed",
        label="Governed (reviewed before production, by convention)",
        what=(
            "component configurations and their rows (flows, schedules, transformations, "
            "extractors, writers) changed through a kbagent change in the code-first tree"
        ),
        how="a pull request, reviewed when the repository requires review (branch "
        "protection), then the apply workflow (sync push) after the Environment approval",
    ),
    CoverageClass(
        name="detected",
        label="Detected after the fact",
        what=(
            "configurations changed in Keboola outside git: the UI, the API, another token, "
            "kbagent serve, a write outside the tree, a break-glass --direct write"
        ),
        how="sync drift opens a Drift PR at the next hourly drift run, typically within an "
        "hour; scheduled workflows can run late and GitHub disables them after 60 days without "
        "repository activity; snapshots show trigger, notification and token changes as a diff",
    ),
    CoverageClass(
        name="not_covered",
        label="Not covered",
        what=(
            "table data, jobs and their runs, Storage buckets and tables, tokens, table "
            "triggers and notification subscriptions (read-only snapshots only), and any "
            "write through kbagent serve or another token before the next drift run"
        ),
        how="their own commands and the Keboola audit log; code-first mode does not see them",
    ),
)

# One line for report headers: auditable by convention, never "enforced".
COVERAGE_LINE = (
    "Coverage (auditable by convention, not enforced): governed (reviewed before production, "
    "by convention) = configurations changed through a kbagent change; detected after the "
    "fact = configurations changed outside git (a Drift PR, typically within an hour; "
    "scheduled workflows can run late and GitHub disables them after 60 days without "
    "repository activity); not covered = table data, jobs, tokens, "
    "triggers and notifications (snapshots only), writes through kbagent serve or other "
    "tokens until the next drift run."
)


def coverage_dict() -> list[dict[str, str]]:
    """The matrix as ``--json`` data."""
    return [{"class": c.name, "label": c.label, "what": c.what, "how": c.how} for c in COVERAGE]
