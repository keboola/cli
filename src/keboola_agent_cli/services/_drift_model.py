"""Drift PRs of the PR mode (#1065, D2): changes, cascades and the PR block.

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
``sync reconcile --pr`` requires before it overwrites production), the
time of the last change and the change rows the body table is rendered from.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..constants import (
    DRIFT_BRANCH_PREFIX,
    DRIFT_COMMIT_PREFIX,
    DRIFT_DEFAULT_GAP_MINUTES,
    DRIFT_LABEL,
    DRIFT_MAX_CHANGE_ROWS,
    DRIFT_MAX_DESCRIPTION_CHARS,
    DRIFT_MAX_TITLE_AUTHORS,
    DRIFT_REJECT_LABEL,
)
from ..sync.pr_mode import markdown_cell
from ._sync_credentials import _looks_sensitive, display_value

__all__ = ["DRIFT_BRANCH_PREFIX", "DRIFT_COMMIT_PREFIX", "DRIFT_LABEL", "DRIFT_REJECT_LABEL"]

DEFAULT_GAP_MINUTES = DRIFT_DEFAULT_GAP_MINUTES
MAX_CHANGE_ROWS = DRIFT_MAX_CHANGE_ROWS
MAX_DESCRIPTION_CHARS = DRIFT_MAX_DESCRIPTION_CHARS
MAX_TITLE_AUTHORS = DRIFT_MAX_TITLE_AUTHORS
DRIFT_KINDS = ("remote_modified", "remote_added", "remote_deleted")
# The generated part of a Drift PR body; text outside the markers is kept on update.
SECTION_START = "<!-- kbagent-drift:start -->"
SECTION_END = "<!-- kbagent-drift:end -->"
_BLOCK_KEYS = frozenset(
    {"configs", "base_versions", "last_change", "changes", "project_id", "directory"}
)
_ROW_TEXT_KEYS = ("config", "component_id", "config_id", "config_name", "kind", "author", "time")

_BLOCK_RE = re.compile(r"<!--\s*kbagent-drift\s+(\{.*?\})\s*-->", re.DOTALL)
_SECTION_RE = re.compile(re.escape(SECTION_START) + ".*?" + re.escape(SECTION_END), re.DOTALL)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_ZWSP = "\u200b"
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


@dataclass(frozen=True)
class DriftScope:
    """The project and sync directory a Drift PR belongs to.

    A repository may hold several sync directories (several projects): each
    command only acts on Drift PRs of its own scope.
    """

    project_id: int
    directory: str


@dataclass(frozen=True)
class ConfigRef:
    """The two parts of a ``component_id/config_id`` key."""

    component_id: str
    config_id: str


def split_key(key: str) -> ConfigRef:
    """``component_id/config_id`` -> its two parts; ValueError when it is not one."""
    component_id, sep, config_id = key.partition("/")
    if not sep or not component_id or not config_id or "/" in config_id:
        raise ValueError(f"'{key}' is not COMPONENT_ID/CONFIG_ID")
    return ConfigRef(component_id, config_id)


def clean_text(value: Any) -> str:
    """Text from Keboola made safe for a commit message, a PR title or body.

    Control characters and newlines become spaces (no forged commit trailers or
    extra lines), and ``@name`` / ``#123`` get a zero-width space after the
    sign so GitHub neither mentions a user nor links an issue. Idempotent.
    """
    text = " ".join(_CONTROL_RE.sub(" ", str(value if value is not None else "")).split())
    text = re.sub(f"@(?!{_ZWSP})", f"@{_ZWSP}", text)
    return re.sub(r"#(?=\d)", f"#{_ZWSP}", text)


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
            # Detect before truncation, including when a signature spans the cutoff.
            "change_description": (
                "[masked]"
                if _looks_sensitive(self.change_description)
                else self.change_description[:MAX_DESCRIPTION_CHARS]
            ),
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
        project_id: Keboola project the configs belong to.
        directory: The sync directory, relative to the repository root (``.`` for the root).
    """

    configs: list[str] = field(default_factory=list)
    base_versions: dict[str, int | None] = field(default_factory=dict)
    last_change: str | None = None
    changes: list[dict[str, Any]] = field(default_factory=list)
    project_id: int = 0
    directory: str = "."

    @property
    def scope(self) -> DriftScope:
        """The project and sync directory the block belongs to."""
        return DriftScope(self.project_id, self.directory)

    def render(self) -> str:
        """The HTML comment with the block's JSON (values raw, see the escapes)."""
        payload = json.dumps(
            {
                "configs": self.configs,
                "base_versions": self.base_versions,
                "last_change": self.last_change,
                "changes": [
                    {
                        k: "[masked]"
                        if k in {"author", "config_name", "change_description"}
                        and _looks_sensitive(str(v))
                        else v
                        for k, v in row.items()
                    }
                    for row in self.changes
                ],
                "project_id": self.project_id,
                "directory": self.directory,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        # Escapes that keep the JSON values raw: `--`/`>` cannot end the comment,
        # `@`/`#` cannot mention a user or link an issue in a commit message.
        for char, escape in (
            ("--", "-\\u002d"),
            (">", "\\u003e"),
            ("@", "\\u0040"),
            ("#", "\\u0023"),
        ):
            payload = payload.replace(char, escape)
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
        return cls.from_data(data)

    @classmethod
    def from_data(cls, data: Any) -> DriftBlock:
        """A block from its JSON data, validated strictly (ValueError on any deviation)."""
        if not isinstance(data, dict):
            raise ValueError("the kbagent-drift block is not a JSON object")
        unknown = set(data) - _BLOCK_KEYS
        if unknown:
            raise ValueError(f"the kbagent-drift block has unknown keys: {sorted(unknown)}")
        project_id = data.get("project_id")
        directory = data.get("directory")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id <= 0:
            raise ValueError("the kbagent-drift block has no 'project_id'")
        if not isinstance(directory, str) or not directory or directory.startswith(("/", "..")):
            raise ValueError("the kbagent-drift block has no relative 'directory'")
        configs = data.get("configs")
        versions = data.get("base_versions")
        if not isinstance(configs, list) or not all(isinstance(k, str) for k in configs):
            raise ValueError("the kbagent-drift block has no 'configs' list of strings")
        for key in configs:
            split_key(key)
        if not isinstance(versions, dict) or set(versions) != set(configs):
            raise ValueError("'base_versions' must name exactly the configs of the block")
        if not all(
            v is None or (isinstance(v, int) and not isinstance(v, bool) and v > 0)
            for v in versions.values()
        ):
            raise ValueError("'base_versions' of the kbagent-drift block is not {config: int}")
        last = data.get("last_change")
        if last is not None and (not isinstance(last, str) or parse_time(last) is None):
            raise ValueError("'last_change' of the kbagent-drift block is not an ISO time")
        changes = data.get("changes", [])
        if not isinstance(changes, list) or len(changes) > MAX_CHANGE_ROWS:
            raise ValueError("'changes' of the kbagent-drift block is not a list of rows")
        for row in changes:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str | None) for k in (*_ROW_TEXT_KEYS, "change_description")
            ):
                raise ValueError("a 'changes' row of the kbagent-drift block is malformed")
            if row.get("version") is not None and not isinstance(row.get("version"), int):
                raise ValueError("a 'changes' row of the kbagent-drift block has a bad version")
        return cls(
            configs=[str(k) for k in dict.fromkeys(configs)],
            base_versions=dict(versions),
            last_change=last,
            changes=[dict(row) for row in changes if isinstance(row, dict)],
            project_id=project_id,
            directory=directory,
        )


@dataclass(frozen=True)
class OpenDriftPr:
    """An open GitHub PR labelled ``kbagent-drift``.

    Attributes:
        number: PR number.
        branch: Head branch (``kbagent-drift/...``).
        url: PR URL.
        reviewed: True once any review was submitted.
        block: Its parsed block; None when the body has none or a malformed one.
        base: Base branch of the PR.
        cross_repository: True when the head branch lives in a fork.
        body: The PR body as it is now.
        block_error: Why the block could not be read ('' when it could).
    """

    number: int
    branch: str
    url: str = ""
    reviewed: bool = False
    block: DriftBlock | None = None
    base: str = ""
    cross_repository: bool = False
    body: str = ""
    block_error: str = ""

    def refusal(self, base: str) -> str:
        """Why kbagent must not fetch or push this PR's head ('' when it may)."""
        return pr_refusal(self.branch, self.base, self.cross_repository, base)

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


def pr_refusal(head: str, pr_base: str, cross_repository: bool, base: str) -> str:
    """Why a Drift PR's head must not be fetched or pushed ('' when it may be).

    Only a branch of THIS repository named ``kbagent-drift/...`` and based on the
    base branch is ever touched: a fork's branch or another base is not ours.
    """
    if not head.startswith(DRIFT_BRANCH_PREFIX):
        return f"its head branch '{head}' does not start with {DRIFT_BRANCH_PREFIX}"
    if cross_repository:
        return "its head branch is in another repository (a fork)"
    if pr_base != base:
        return f"its base branch is '{pr_base}', not '{base}'"
    return ""


def _author_list(authors: list[str]) -> str:
    authors = [clean_text(display_value(a)) for a in authors]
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
    return markdown_cell(clean_text(display_value(value or "")).replace("@\u200b", "@"))


def changes_table(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown table lines of change rows (every value sanitised)."""
    lines = [
        "| Config | Version | Author | Time (UTC) | Change description |",
        "| --- | ---: | --- | --- | --- |",
    ]
    for row in rows:
        name = row.get("config_name") or ""
        config = f"{row.get('config', '')}" + (f" ({name})" if name else "")
        version = row.get("version")
        version_text = "deleted" if row.get("kind") == "remote_deleted" else (version or "")
        lines.append(
            f"| {_cell(config)} | {_cell(version_text)} | {_cell(row.get('author'))} | "
            f"{_cell((row.get('time') or '')[:16].replace('T', ' '))} | "
            f"{_cell(row.get('change_description'))} |"
        )
    return lines


def update_body(old_body: str, block: DriftBlock, comparison: list[str] | None = None) -> str:
    """``old_body`` with the generated section and the block replaced; text outside kept."""
    if SECTION_START not in old_body or SECTION_END not in old_body:
        return render_body(block, comparison)
    section = render_body(block, comparison).split(SECTION_END)[0] + SECTION_END
    new = _SECTION_RE.sub(lambda _: section, old_body, count=1)
    return replace_block(new, block)


def replace_block(old_body: str, block: DriftBlock) -> str:
    """``old_body`` with only the machine-readable block replaced (a reviewed PR)."""
    if _BLOCK_RE.search(old_body):
        return _BLOCK_RE.sub(lambda _: block.render(), old_body, count=1)
    return f"{old_body.rstrip()}\n\n{block.render()}\n"


def changes_comment(rows: list[dict[str, Any]]) -> str:
    """The comment kbagent adds to a reviewed Drift PR instead of rewriting its body."""
    lines = [
        f"kbagent sync drift added {len(rows)} change(s) made in Keboola after the review:",
        "",
        *changes_table(rows),
    ]
    return "\n".join(lines) + "\n"


def render_body(block: DriftBlock, comparison: list[str] | None = None) -> str:
    """Keep the generated section replaceable and the machine block last."""
    rows = block.changes[-MAX_CHANGE_ROWS:]
    lines = [SECTION_START]
    for row in rows:
        time = parse_time(row.get("time"))
        when = time.strftime("on %Y-%m-%d at %H:%M:%S UTC") if time else "at an unknown time"
        who = _cell(row.get("author") or "Someone")
        name = _cell(row.get("config_name") or row.get("config") or "a configuration")
        verb = {"remote_added": "created", "remote_deleted": "deleted"}.get(
            row.get("kind"), "changed"
        )
        lines += [f"{who} {verb} {name} in Keboola {when}.", ""]
    if not rows:
        lines += ["Keboola changed outside Git. The author and time are unknown.", ""]
    lines += comparison or ["See **Files changed** for the differences.", ""]
    lines += [
        "**Merge** to keep the change.",
        "",
        f"**Add `{DRIFT_REJECT_LABEL}`, then close** to restore the approved version.",
        "",
        "<details><summary>Version history and restore procedure</summary>",
        "",
        "Closing alone leaves Keboola unchanged. The reject workflow must be installed and approved to restore production.",
        "",
        *changes_table(rows),
        "",
        "</details>",
        SECTION_END,
        "",
        block.render(),
        "",
    ]
    return "\n".join(lines)


def block_for(
    cascade: Cascade,
    current_versions: dict[str, int | None],
    scope: DriftScope,
    previous: DriftBlock | None = None,
    written: list[str] | None = None,
) -> DriftBlock:
    """The block of ``cascade``'s PR: its old block plus the new changes.

    The old block is the joined PR's, or ``previous`` (the block a reused
    branch's last commit carries, when its PR was never opened). ``written``
    limits the new configs to those actually written into the branch.
    """
    old = previous or (cascade.pr.block if cascade.pr and cascade.pr.block else DriftBlock())
    new_keys = [k for k in cascade.configs if written is None or k in written]
    configs = list(dict.fromkeys([*old.configs, *new_keys]))
    versions = dict(old.base_versions)
    for key in new_keys:
        versions[key] = current_versions.get(key)
    seen = {(r.get("config"), r.get("version"), r.get("kind")) for r in old.changes}
    rows = list(old.changes)
    for change in (c for c in cascade.changes if c.key in new_keys):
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
        project_id=scope.project_id,
        directory=scope.directory,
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
    if len({b.scope for b in blocks}) > 1:
        raise ValueError("the PRs belong to different projects or sync directories")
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
        project_id=blocks[0].project_id if blocks else 0,
        directory=blocks[0].directory if blocks else ".",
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
        # The newest Drift PR with a usable block decides; a reviewed one takes no
        # new configs, so the cascade opens a new PR instead of joining an older one.
        candidates = [pr for pr in open_prs if pr.last_change and pr.block]
        start = first.times[0] if first.times else None
        if candidates and start is not None:
            latest = max(
                candidates, key=lambda p: p.last_change or datetime.min.replace(tzinfo=UTC)
            )
            last = latest.last_change
            if not latest.reviewed and last is not None and start - last < gap:
                target = joined.setdefault(latest.number, Cascade(pr=latest))
                target.changes.extend(first.changes)
                cascades = cascades[1:]
    for cascade in joined.values():
        cascade.changes.sort(key=lambda c: c.time or datetime.max.replace(tzinfo=UTC))
    return [*joined.values(), *cascades]
