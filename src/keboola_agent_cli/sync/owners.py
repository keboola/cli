"""Ownership as code for a sync tree: ``OWNERS.yml`` (#1065, code-first mode, W25).

``OWNERS.yml`` sits at the root of the sync directory, next to ``.keboola/``,
and maps configurations to a team, a business service and GitHub handles::

    version: 1
    teams:
      data-eng:
        github: ["@acme/data-eng"]
    rules:
      - path: "extractor/**"           # glob, relative to the production tree
        team: data-eng
        service: CRM sync
      - component: keboola.flow        # component ID, globs allowed
        team: platform
        service: Orchestration
        github: ["@alice"]             # optional; else the team's handles

Rules are read in order and the LAST matching rule wins, like GitHub's
CODEOWNERS. A ``path`` rule matches a configuration when the glob matches its
directory or one of its parent directories (``extractor`` owns everything
under ``extractor/``); ``*`` stops at ``/``, ``**`` does not, ``?`` is one
character. A ``component`` rule matches the component ID (``fnmatch``).

Pure: parsing, matching and rendering; the only I/O is :func:`load_owners`
(one read) and :func:`write_example_owners` (one write, never over an
existing file). Ownership is a convention for review routing and reporting,
never an access control.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..errors import ErrorCode, KeboolaApiError

OWNERS_FILENAME = "OWNERS.yml"
OWNERS_VERSION = 1
CODEOWNERS_CANDIDATES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
CODEOWNERS_DEFAULT = ".github/CODEOWNERS"
BLOCK_BEGIN = "# BEGIN kbagent owners"
BLOCK_END = "# END kbagent owners"

# A GitHub user (@login), a team (@org/team) or an e-mail address.
_HANDLE = re.compile(
    r"^(@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[A-Za-z0-9._-]+)?|[^@\s]+@[^@\s]+\.[^@\s]+)$"
)
# Characters CODEOWNERS does not support in a pattern (negation, classes) or
# that would escape the sync directory.
_PATTERN_FORBIDDEN = ("!", "[", "]", "\\", "\n", "\r", "\t")
_RULE_KEYS = frozenset({"path", "component", "team", "service", "github"})

EXAMPLE_OWNERS = """\
# Ownership of this sync tree (kbagent, code-first mode). Read by `kbagent sync
# plan` (owners per change, cross-team impact), `kbagent sync report` (activity
# and failures per team) and `kbagent sync owners generate-codeowners` (writes
# the GitHub CODEOWNERS block, so the owning team is asked to review).
#
# Rules are read in order; the LAST matching rule wins (like CODEOWNERS).
#   path:      glob relative to the production tree (e.g. main/), matched
#              against a configuration directory or any of its parents.
#              `*` stops at `/`, `**` does not.
#   component: a component ID, globs allowed (keboola.ex-*).
# Every rule names a team; `service` is the business service; `github` lists
# reviewers (@user, @org/team), else the team's `github` is used.
#
# Uncomment and adapt:
#
# version: 1
# teams:
#   data-eng:
#     github: ["@your-org/data-eng"]
#   analytics:
#     github: ["@your-org/analytics"]
# rules:
#   - path: "extractor/**"
#     team: data-eng
#     service: Data ingestion
#   - component: keboola.snowflake-transformation
#     team: analytics
#     service: Reporting
#   - component: keboola.flow
#     team: data-eng
#     service: Orchestration
"""


def owners_error(path: Path, message: str) -> KeboolaApiError:
    """``SYNC_LOCAL_FILE_INVALID`` naming the owners (or CODEOWNERS) file."""
    return KeboolaApiError(
        message=f"{path}: {message}",
        status_code=0,
        error_code=ErrorCode.SYNC_LOCAL_FILE_INVALID,
        retryable=False,
        details={"path": str(path)},
    )


@dataclass(frozen=True)
class OwnerRule:
    """One rule of ``OWNERS.yml`` (exactly one of ``path`` / ``component``)."""

    index: int
    team: str
    service: str
    github: tuple[str, ...]
    path: str | None = None
    component: str | None = None

    def describe(self) -> str:
        """``path 'x'`` or ``component 'y'``: how a message names the rule."""
        return f"path '{self.path}'" if self.path is not None else f"component '{self.component}'"


@dataclass(frozen=True)
class Owner:
    """Who owns one configuration: the last rule that matched it."""

    team: str
    service: str
    github: tuple[str, ...]
    rule: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "team": self.team,
            "service": self.service,
            "github": list(self.github),
            "rule": self.rule,
        }


@dataclass
class Owners:
    """A parsed ``OWNERS.yml``."""

    file: Path
    rules: list[OwnerRule] = field(default_factory=list)
    teams: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def owner_of(self, component_id: str, path: str) -> Owner | None:
        """The owner of a configuration (``path`` relative to the branch tree), or None."""
        found: OwnerRule | None = None
        for rule in self.rules:
            if rule_matches(rule, component_id, path):
                found = rule
        if found is None:
            return None
        return Owner(found.team, found.service, self.handles(found), found.index)

    def handles(self, rule: OwnerRule) -> tuple[str, ...]:
        """The rule's GitHub handles, else its team's."""
        return rule.github or self.teams.get(rule.team, ())


def glob_regex(pattern: str) -> re.Pattern[str]:
    """A glob as a regex over a POSIX path: ``**`` any, ``*`` / ``?`` within one segment."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _ancestors(path: str) -> list[str]:
    """``a/b/c`` -> ``["a", "a/b", "a/b/c"]``."""
    parts = [p for p in path.split("/") if p]
    return ["/".join(parts[: n + 1]) for n in range(len(parts))]


def rule_matches(rule: OwnerRule, component_id: str, path: str) -> bool:
    """True when ``rule`` covers the configuration ``component_id`` at ``path``."""
    if rule.component is not None:
        return fnmatch.fnmatchcase(component_id, rule.component)
    regex = glob_regex(rule.path or "")
    return any(regex.fullmatch(candidate) for candidate in _ancestors(path))


def _handles(value: Any, file: Path, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise owners_error(file, f"{where}: `github` must be a list of handles.")
    for handle in value:
        if not _HANDLE.match(handle.strip()):
            raise owners_error(
                file,
                f"{where}: '{handle}' is not a GitHub handle (@user, @org/team) or an e-mail.",
            )
    return tuple(v.strip() for v in value)


def _pattern(value: Any, file: Path, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise owners_error(file, f"{where}: `path` must be a non-empty string.")
    pattern = value.strip().strip("/")
    if not pattern or any(c in pattern for c in _PATTERN_FORBIDDEN) or " " in pattern:
        raise owners_error(
            file,
            f"{where}: path '{value}' uses a character CODEOWNERS cannot express "
            "(!, [ ], backslash, whitespace).",
        )
    if value.strip().startswith("/") or ".." in pattern.split("/") or "." in pattern.split("/"):
        raise owners_error(
            file, f"{where}: path '{value}' must be relative to the tree, without '.' or '..'."
        )
    return pattern


def parse_owners(data: Any, file: Path) -> Owners:
    """Validate a loaded ``OWNERS.yml``; ``SYNC_LOCAL_FILE_INVALID`` names the first problem."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise owners_error(file, "must be a mapping with `version`, `teams` and `rules`.")
    unknown = sorted(str(k) for k in data if k not in ("version", "teams", "rules"))
    if unknown:
        raise owners_error(file, f"unknown top-level key(s): {', '.join(unknown)}.")
    version = data.get("version", OWNERS_VERSION)
    if version != OWNERS_VERSION:
        raise owners_error(file, f"`version` must be {OWNERS_VERSION}, got {version!r}.")
    raw_teams = data.get("teams") or {}
    if not isinstance(raw_teams, dict):
        raise owners_error(file, "`teams` must be a mapping of team name to {github: [...]}.")
    teams: dict[str, tuple[str, ...]] = {}
    for name, spec in raw_teams.items():
        if spec is not None and not isinstance(spec, dict):
            raise owners_error(file, f"team '{name}' must be a mapping with `github`.")
        teams[str(name)] = _handles((spec or {}).get("github"), file, f"team '{name}'")
    raw_rules = data.get("rules") or []
    if not isinstance(raw_rules, list):
        raise owners_error(file, "`rules` must be a list.")
    owners = Owners(file=file, teams=teams)
    for index, raw in enumerate(raw_rules, start=1):
        where = f"rule {index}"
        if not isinstance(raw, dict):
            raise owners_error(file, f"{where} must be a mapping.")
        extra = sorted(str(k) for k in raw if k not in _RULE_KEYS)
        if extra:
            raise owners_error(file, f"{where}: unknown key(s) {', '.join(extra)}.")
        has_path, has_component = raw.get("path") is not None, raw.get("component") is not None
        if has_path == has_component:
            raise owners_error(file, f"{where} needs exactly one of `path` or `component`.")
        team = raw.get("team")
        if not isinstance(team, str) or not team.strip():
            raise owners_error(file, f"{where} needs a `team`.")
        if teams and team not in teams:
            raise owners_error(file, f"{where}: team '{team}' is not listed under `teams`.")
        component = raw.get("component")
        if has_component and (not isinstance(component, str) or not component.strip()):
            raise owners_error(file, f"{where}: `component` must be a non-empty string.")
        service = raw.get("service")
        if service is not None and not isinstance(service, str):
            raise owners_error(file, f"{where}: `service` must be a string.")
        owners.rules.append(
            OwnerRule(
                index=index,
                team=team.strip(),
                service=(service or "").strip(),
                github=_handles(raw.get("github"), file, where),
                path=_pattern(raw["path"], file, where) if has_path else None,
                component=component.strip() if has_component else None,
            )
        )
    return owners


def load_owners(root: Path) -> Owners | None:
    """The ``OWNERS.yml`` of the sync directory ``root``; None when there is none."""
    file = root / OWNERS_FILENAME
    if not file.is_file():
        return None
    try:
        text = file.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except (OSError, UnicodeDecodeError) as exc:
        raise owners_error(file, f"cannot be read ({exc}).") from exc
    except yaml.YAMLError as exc:
        raise owners_error(file, f"is not valid YAML ({exc}).") from exc
    return parse_owners(data, file)


def write_example_owners(root: Path) -> Path | None:
    """Write the commented example ``OWNERS.yml``; None when the file already exists."""
    file = root / OWNERS_FILENAME
    if file.exists() or file.is_symlink():
        return None
    file.write_text(EXAMPLE_OWNERS, encoding="utf-8")
    return file


# --------------------------------------------------------------------------- #
# CODEOWNERS
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TreeConfigRef:
    """A configuration of the production tree: component and directory (tree-relative)."""

    component_id: str
    path: str


@dataclass
class CodeownersBlock:
    """The generated block: its lines and the warnings found while building it."""

    lines: list[str]
    warnings: list[dict[str, str]]


def _escape(path: str) -> str:
    """A CODEOWNERS path with spaces escaped (the format splits on whitespace)."""
    return path.replace(" ", "\\ ")


def block_markers(directory: str) -> tuple[str, str]:
    """BEGIN / END lines of the block of one sync directory (one repo may hold several)."""
    return f"{BLOCK_BEGIN}: {directory}", f"{BLOCK_END}: {directory}"


def render_block(
    owners: Owners, configs: list[TreeConfigRef], prefix: str, directory: str
) -> CodeownersBlock:
    """The CODEOWNERS lines for ``owners``, in rule order (CODEOWNERS: last match wins).

    ``prefix`` is the production tree relative to the repository root
    (``kbc/main``, POSIX). A ``component`` rule has no CODEOWNERS form: it is
    expanded to the directory of every configuration of that component.
    """
    begin, end = block_markers(directory)
    lines = [
        begin,
        f"# Generated by `kbagent sync owners generate-codeowners` from {directory}/{OWNERS_FILENAME}.",
        "# Edit that file and run the command again; edits inside this block are overwritten.",
    ]
    warnings: list[dict[str, str]] = []
    base = f"/{prefix}/" if prefix not in ("", ".") else "/"
    for rule in owners.rules:
        handles = owners.handles(rule)
        matched = [c for c in configs if rule_matches(rule, c.component_id, c.path)]
        if not matched:
            warnings.append(
                {
                    "code": "OWNERS_RULE_UNMATCHED",
                    "message": f"Rule {rule.index} ({rule.describe()}) matches no configuration "
                    "of the production tree; check the pattern.",
                }
            )
        if not handles:
            warnings.append(
                {
                    "code": "OWNERS_NO_GITHUB",
                    "message": f"Rule {rule.index} ({rule.describe()}): team '{rule.team}' has "
                    "no `github` handles, so it is not written to CODEOWNERS.",
                }
            )
            continue
        owners_text = " ".join(handles)
        if rule.path is not None:
            # Kept even when nothing matches yet: it owns the configs added later.
            lines.append(f"{_escape(base + rule.path)} {owners_text}")
            continue
        lines.extend(f"{_escape(base + c.path)}/ {owners_text}" for c in matched)
    lines.append(end)
    return CodeownersBlock(lines=lines, warnings=warnings)


def merge_block(existing: str, block: list[str], directory: str, file: Path) -> str:
    """``existing`` CODEOWNERS text with the block of ``directory`` replaced or appended.

    Every line outside the block is kept as it is (a hand-edited file stays
    hand-edited). The block goes at the end of a file that has none, so its
    rules win over earlier hand-written ones for the sync tree's paths. A
    file whose markers are unbalanced is refused instead of guessed at.
    """
    begin, end = block_markers(directory)
    newline = "\r\n" if "\r\n" in existing else "\n"
    lines = existing.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == begin]
    ends = [i for i, line in enumerate(lines) if line.strip() == end]
    if not starts and not ends:
        while lines and not lines[-1].strip():
            lines.pop()
        merged = [*lines, ""] if lines else []
        merged += block
    elif len(starts) == 1 and len(ends) == 1 and starts[0] < ends[0]:
        merged = [*lines[: starts[0]], *block, *lines[ends[0] + 1 :]]
    else:
        raise owners_error(
            file,
            f"has an unbalanced kbagent block for '{directory}' (lines '{begin}' / '{end}'). "
            "Fix or remove the markers by hand, then run the command again.",
        )
    return newline.join(merged) + newline


def find_codeowners(repo_root: Path) -> Path:
    """The CODEOWNERS file GitHub reads (first of .github/, root, docs/), else the default."""
    for candidate in CODEOWNERS_CANDIDATES:
        path = repo_root / candidate
        if path.is_file():
            return path
    return repo_root / CODEOWNERS_DEFAULT


def write_text_atomic(path: Path, text: str) -> None:
    """Write via a temp file in the same directory and move it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.kbagent-tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, path)
