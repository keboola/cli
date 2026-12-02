"""Drift PRs of the code-first mode (#1065, D2): changes, cascades and the PR block.

Pure logic, no I/O: what ``sync drift`` groups, how a Drift PR is titled,
and the machine-readable block every Drift PR body carries.

- A *change* is one configuration version made outside git (Keboola UI, API)
  that the base branch tree does not hold yet.
- A *cascade* is a run of changes with no gap of ``--gap-minutes`` or more
  between two neighbours. A cascade becomes one Drift PR.
- A config already in an OPEN Drift PR joins that PR, whatever the gap: two
  PRs writing one config would conflict with each other.
- A new cascade that starts less than the gap after an open Drift PR's last
  change joins that PR, but only while nobody has reviewed it. After a review
  the PR is frozen for new configs, so the cascade opens a new PR.
- Without version history (a failed read), every new change of the run goes
  into one cascade.

The block (``<!-- kbagent-drift {...} -->``) is the source of truth of a Drift
PR: its configs, the remote version of each the PR was built from (what
``sync reconcile --from-pr`` requires before it overwrites production), the
time of the last change and the change rows the body table is rendered from.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

DRIFT_LABEL = "kbagent-drift"
DRIFT_BRANCH_PREFIX = "kbagent-drift/"
DRIFT_COMMIT_PREFIX = "drift:"
DRIFT_KINDS = ("remote_modified", "remote_added", "remote_deleted")
DEFAULT_GAP_MINUTES = 60
# Rows kept in the block and shown in the body; GitHub caps a PR body at
# 65536 characters, and a PR with hundreds of changes is unreviewable anyway.
MAX_CHANGE_ROWS = 200
MAX_DESCRIPTION_CHARS = 200
MAX_TITLE_AUTHORS = 3

_BLOCK_RE = re.compile(r"<!--\s*kbagent-drift\s+(\{.*?\})\s*-->", re.DOTALL)
_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def parse_time(value: Any) -> datetime | None:
    """A Storage API timestamp (``2026-01-02T10:00:00+0100``) as an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    text = _OFFSET_RE.sub(r"\1:\2", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if value else None


def config_key(component_id: str, config_id: str) -> str:
    """The key a Drift PR block lists a configuration under."""
    return f"{component_id}/{config_id}"


def split_key(key: str) -> tuple[str, str]:
    """``component_id/config_id`` -> its two parts; ValueError when it is not one."""
    component_id, sep, config_id = key.partition("/")
    if not sep or not component_id or not config_id or "/" in config_id:
        raise ValueError(f"'{key}' is not COMPONENT_ID/CONFIG_ID")
    return component_id, config_id


@dataclass(frozen=True)
class DriftChange:
    """One configuration version the base branch tree does not hold.

    Attributes:
        component_id: Component of the configuration.
        config_id: Configuration ID.
        kind: ``remote_modified``, ``remote_added`` or ``remote_deleted``.
        config_name: Name of the configuration (remote, else local).
        version: The configuration version; None when unknown (a deleted config).
        author: ``creatorToken.description`` of the version.
        time: ``created`` of the version; None when unknown.
        change_description: ``changeDescription`` of the version.
    """

    component_id: str
    config_id: str
    kind: str
    config_name: str = ""
    version: int | None = None
    author: str = ""
    time: datetime | None = None
    change_description: str = ""

    @property
    def key(self) -> str:
        """``component_id/config_id``."""
        return config_key(self.component_id, self.config_id)

    def to_dict(self) -> dict[str, Any]:
        """The change as a ``--json`` item and a block row."""
        return {
            "config": self.key,
            "component_id": self.component_id,
            "config_id": self.config_id,
            "config_name": self.config_name,
            "kind": self.kind,
            "version": self.version,
            "author": self.author,
            "time": _iso(self.time),
            "change_description": self.change_description[:MAX_DESCRIPTION_CHARS],
        }


@dataclass
class DriftBlock:
    """The machine-readable part of a Drift PR body.

    Attributes:
        configs: ``component_id/config_id`` keys the PR writes.
        base_versions: Remote version of each config the PR was built from
            (None for a config deleted in Keboola).
        last_change: Time of the newest change in the PR (ISO, UTC).
        changes: Change rows (``DriftChange.to_dict`` minus the split ids).
    """

    configs: list[str] = field(default_factory=list)
    base_versions: dict[str, int | None] = field(default_factory=dict)
    last_change: str | None = None
    changes: list[dict[str, Any]] = field(default_factory=list)

    def render(self) -> str:
        """The HTML comment; ``--`` and ``>`` are escaped so a value cannot end it."""
        payload = json.dumps(
            {
                "configs": self.configs,
                "base_versions": self.base_versions,
                "last_change": self.last_change,
                "changes": self.changes,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        payload = payload.replace("--", "-\\u002d").replace(">", "\\u003e")
        return f"<!-- kbagent-drift {payload} -->"

    @classmethod
    def parse(cls, body: str | None) -> DriftBlock | None:
        """The block of a PR body; None without one, ValueError when it is malformed."""
        match = _BLOCK_RE.search(body or "")
        if not match:
            return None
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise ValueError(f"the kbagent-drift block is not valid JSON: {exc}") from None
        if not isinstance(data, dict):
            raise ValueError("the kbagent-drift block is not a JSON object")
        configs = data.get("configs")
        versions = data.get("base_versions") or {}
        if not isinstance(configs, list) or not all(isinstance(k, str) for k in configs):
            raise ValueError("the kbagent-drift block has no 'configs' list of strings")
        for key in configs:
            split_key(key)
        if not isinstance(versions, dict) or not all(
            v is None or (isinstance(v, int) and not isinstance(v, bool)) for v in versions.values()
        ):
            raise ValueError("'base_versions' of the kbagent-drift block is not {config: int}")
        changes = data.get("changes") or []
        if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
            raise ValueError("'changes' of the kbagent-drift block is not a list of objects")
        last = data.get("last_change")
        return cls(
            configs=[str(k) for k in dict.fromkeys(configs)],
            base_versions={str(k): v for k, v in versions.items()},
            last_change=last if isinstance(last, str) else None,
            changes=changes,
        )


@dataclass(frozen=True)
class OpenDriftPr:
    """An open GitHub PR labelled ``kbagent-drift``.

    Attributes:
        number: PR number.
        branch: Head branch (``kbagent-drift/...``).
        url: PR URL.
        reviewed: True once any review was submitted.
        block: Its parsed block; None when the body has none.
    """

    number: int
    branch: str
    url: str = ""
    reviewed: bool = False
    block: DriftBlock | None = None

    @property
    def last_change(self) -> datetime | None:
        """Time of the newest change the PR holds."""
        return parse_time(self.block.last_change) if self.block else None


@dataclass
class Cascade:
    """Changes that go into one Drift PR (a new one, or ``pr`` when it joins one)."""

    changes: list[DriftChange] = field(default_factory=list)
    pr: OpenDriftPr | None = None

    @property
    def configs(self) -> list[str]:
        """Keys of the configs this cascade writes, in order of first change."""
        return list(dict.fromkeys(c.key for c in self.changes))

    @property
    def times(self) -> list[datetime]:
        """Known change times, oldest first."""
        return sorted(c.time for c in self.changes if c.time)

    @property
    def authors(self) -> list[str]:
        """Authors in order of their first change; ``unknown`` for an empty one."""
        ordered = sorted(self.changes, key=lambda c: c.time or datetime.max.replace(tzinfo=UTC))
        return list(dict.fromkeys(c.author or "unknown" for c in ordered))

    def to_dict(self) -> dict[str, Any]:
        """The cascade as a ``--json`` item."""
        times = self.times
        return {
            "configs": self.configs,
            "authors": self.authors,
            "start": _iso(times[0]) if times else None,
            "end": _iso(times[-1]) if times else None,
            "time_range": time_range(times),
            "title": pr_title(self.changes),
            "pr": self.pr.number if self.pr else None,
            "changes": [c.to_dict() for c in self.changes],
        }


def time_range(times: list[datetime]) -> str:
    """``HH:MM-HH:MM UTC`` (dates added when the range spans days)."""
    if not times:
        return "time unknown"
    first, last = times[0], times[-1]
    if first.date() == last.date():
        return f"{first:%H:%M}-{last:%H:%M} UTC"
    return f"{first:%Y-%m-%d %H:%M}-{last:%Y-%m-%d %H:%M} UTC"


def _author_list(authors: list[str]) -> str:
    shown = authors[:MAX_TITLE_AUTHORS]
    rest = len(authors) - len(shown)
    return ", ".join(shown) + (f" +{rest} more" if rest > 0 else "")


def _rows_times(rows: list[dict[str, Any]]) -> list[datetime]:
    return sorted(t for t in (parse_time(r.get("time")) for r in rows) if t)


def _rows_authors(rows: list[dict[str, Any]]) -> list[str]:
    ordered = sorted(rows, key=lambda r: r.get("time") or "9999")
    return list(dict.fromkeys(str(r.get("author") or "unknown") for r in ordered))


def pr_title(changes: list[DriftChange] | list[dict[str, Any]]) -> str:
    """``Drift: N changes by A, B (HH:MM-HH:MM UTC)``."""
    rows = [c.to_dict() if isinstance(c, DriftChange) else c for c in changes]
    count = len(rows)
    noun = "change" if count == 1 else "changes"
    return (
        f"Drift: {count} {noun} by {_author_list(_rows_authors(rows))} "
        f"({time_range(_rows_times(rows))})"
    )


def commit_message(changes: list[DriftChange]) -> str:
    """``drift: N change(s) by A, B (time range)``: ``sync report`` counts it by the prefix."""
    rows = [c.to_dict() for c in changes]
    return (
        f"{DRIFT_COMMIT_PREFIX} {len(rows)} change(s) by {_author_list(_rows_authors(rows))} "
        f"({time_range(_rows_times(rows))})"
    )


def _cell(value: Any) -> str:
    text = " ".join(str(value if value is not None else "").split())
    for char in ("\\", "|", "`", "<", ">"):
        text = text.replace(char, f"\\{char}")
    return text


def render_body(block: DriftBlock) -> str:
    """The Drift PR body: what happened, a table of the changes and the block."""
    rows = block.changes[-MAX_CHANGE_ROWS:]
    lines = [
        (
            "Configurations were changed in Keboola outside git. Merging this PR takes the "
            "changes into the base branch. Closing it without a merge runs `kbagent sync "
            "reconcile --from-pr` (when the reject workflow is installed), which writes the "
            "base branch version back over production."
        ),
        "",
        "| Config | Version | Author | Time (UTC) | Change description |",
        "| --- | ---: | --- | --- | --- |",
    ]
    for row in rows:
        name = row.get("config_name") or ""
        config = f"{row.get('config', '')}" + (f" ({name})" if name else "")
        kind = row.get("kind")
        version = row.get("version")
        version_text = "deleted" if kind == "remote_deleted" else (version or "")
        lines.append(
            f"| {_cell(config)} | {_cell(version_text)} | {_cell(row.get('author'))} | "
            f"{_cell((row.get('time') or '')[:16].replace('T', ' '))} | "
            f"{_cell(row.get('change_description'))} |"
        )
    if len(block.changes) > len(rows):
        lines.append(f"\n{len(block.changes) - len(rows)} older change(s) not shown.")
    lines += ["", block.render(), ""]
    return "\n".join(lines)


def block_for(
    cascade: Cascade,
    current_versions: dict[str, int | None],
    previous: DriftBlock | None = None,
) -> DriftBlock:
    """The block of ``cascade``'s PR: its old block plus the new changes.

    The old block is the joined PR's, or ``previous`` (the block a reused
    branch's last commit carries, when its PR was never opened).
    """
    old = previous or (cascade.pr.block if cascade.pr and cascade.pr.block else DriftBlock())
    configs = list(dict.fromkeys([*old.configs, *cascade.configs]))
    versions = dict(old.base_versions)
    for key in cascade.configs:
        versions[key] = current_versions.get(key)
    seen = {(r.get("config"), r.get("version"), r.get("kind")) for r in old.changes}
    rows = list(old.changes)
    for change in cascade.changes:
        row = change.to_dict()
        if (row["config"], row["version"], row["kind"]) not in seen:
            rows.append(row)
    rows.sort(key=lambda r: r.get("time") or "")
    times = _rows_times(rows)
    return DriftBlock(
        configs=configs,
        base_versions={k: versions.get(k) for k in configs},
        last_change=_iso(times[-1]) if times else old.last_change,
        changes=rows[-MAX_CHANGE_ROWS:],
    )


def merge_blocks(blocks: list[DriftBlock]) -> DriftBlock:
    """The union of several blocks (``sync drift-merge``).

    Raises:
        ValueError: A config carries two different base versions; the PRs
            were built from different remote states of it.
    """
    configs: list[str] = []
    versions: dict[str, int | None] = {}
    rows: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, Any]] = set()
    clashes: list[str] = []
    for block in blocks:
        for key in block.configs:
            version = block.base_versions.get(key)
            if key in versions and versions[key] != version:
                clashes.append(f"{key} ({versions[key]} vs {version})")
            versions.setdefault(key, version)
            if key not in configs:
                configs.append(key)
        for row in block.changes:
            ident = (row.get("config"), row.get("version"), row.get("kind"))
            if ident not in seen:
                seen.add(ident)
                rows.append(row)
    if clashes:
        raise ValueError(
            "these configs carry different base versions in the PRs: " + ", ".join(clashes)
        )
    rows.sort(key=lambda r: r.get("time") or "")
    lasts = [t for t in (parse_time(b.last_change) for b in blocks) if t]
    return DriftBlock(
        configs=configs,
        base_versions=versions,
        last_change=_iso(max(lasts)) if lasts else None,
        changes=rows[-MAX_CHANGE_ROWS:],
    )


def _split_by_gap(changes: list[DriftChange], gap: timedelta) -> list[list[DriftChange]]:
    """Timed changes, oldest first, cut where the gap to the previous one is >= ``gap``."""
    groups: list[list[DriftChange]] = []
    previous: datetime | None = None
    for change in sorted(changes, key=lambda c: c.time or datetime.min.replace(tzinfo=UTC)):
        if previous is None or change.time is None or change.time - previous >= gap:
            groups.append([])
        groups[-1].append(change)
        previous = change.time or previous
    return groups


def _merge_sharing(groups: list[list[DriftChange]]) -> list[list[DriftChange]]:
    """Merge groups that write the same config: one config's state fits one PR."""
    merged: list[list[DriftChange]] = []
    for group in groups:
        keys = {c.key for c in group}
        target = next((m for m in merged if keys & {c.key for c in m}), None)
        if target is None:
            merged.append(list(group))
            continue
        target.extend(group)
        # The merge may now share a config with a later merged group.
        for other in [m for m in merged if m is not target and {c.key for c in m} & keys]:
            target.extend(other)
            merged.remove(other)
    return merged


def group_cascades(
    changes: list[DriftChange],
    *,
    gap_minutes: int,
    open_prs: list[OpenDriftPr],
    history_available: bool,
) -> list[Cascade]:
    """Group ``changes`` into Drift PRs (D2); see the module docstring for the rules."""
    gap = timedelta(minutes=gap_minutes)
    owner: dict[str, OpenDriftPr] = {}
    for pr in open_prs:
        for key in pr.block.configs if pr.block else []:
            owner.setdefault(key, pr)
    joined: dict[int, Cascade] = {}
    rest: list[DriftChange] = []
    for change in changes:
        pr = owner.get(change.key)
        if pr is None:
            rest.append(change)
        else:
            joined.setdefault(pr.number, Cascade(pr=pr)).changes.append(change)

    if not history_available:
        groups = [rest] if rest else []
    else:
        timed = [c for c in rest if c.time is not None]
        untimed = [c for c in rest if c.time is None]
        groups = _split_by_gap(timed, gap)
        if untimed:
            # A change with no time (a deleted config) joins the newest cascade.
            if groups:
                groups[-1].extend(untimed)
            else:
                groups.append(untimed)
        groups = _merge_sharing(groups)
        groups.sort(
            key=lambda g: (
                min((c.time for c in g if c.time), default=None) or datetime.max.replace(tzinfo=UTC)
            )
        )

    cascades = [Cascade(changes=g) for g in groups]
    if history_available and cascades:
        first = cascades[0]
        candidates = [pr for pr in open_prs if not pr.reviewed and pr.last_change and pr.block]
        start = first.times[0] if first.times else None
        if candidates and start is not None:
            latest = max(
                candidates, key=lambda p: p.last_change or datetime.min.replace(tzinfo=UTC)
            )
            last = latest.last_change
            if last is not None and start - last < gap:
                target = joined.setdefault(latest.number, Cascade(pr=latest))
                target.changes.extend(first.changes)
                cascades = cascades[1:]
    for cascade in joined.values():
        cascade.changes.sort(key=lambda c: c.time or datetime.max.replace(tzinfo=UTC))
    return [*joined.values(), *cascades]
