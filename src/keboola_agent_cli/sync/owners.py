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

``meta_owners`` (optional) names a team of ``teams`` -- or lists handles --
that owns the ownership files themselves: ``OWNERS.yml``, the CODEOWNERS
file and the ``kbagent-*.yml`` workflows. Without it they get no line.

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
import stat
import tempfile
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
_TOP_KEYS = ("version", "teams", "rules", "meta_owners")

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
# reviewers (@user, @org/team), else the team's `github` is used. A team with
# no handles writes a line with no owner (it clears earlier owners).
# meta_owners: the team that owns OWNERS.yml, CODEOWNERS and the kbagent-*.yml
# workflows (else they get no line in the generated block).
#
# Uncomment and adapt:
#
# version: 1
# teams:
#   data-eng:
#     github: ["@your-org/data-eng"]
#   analytics:
#     github: ["@your-org/analytics"]
# meta_owners: data-eng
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
    meta_owners: tuple[str, ...] = ()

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
    unknown = sorted(str(k) for k in data if k not in _TOP_KEYS)
    if unknown:
        raise owners_error(file, f"unknown top-level key(s): {', '.join(unknown)}.")
    version = data.get("version", OWNERS_VERSION)
    # `type is int`: YAML `true` is a bool, which Python compares equal to 1.
    if type(version) is not int or version != OWNERS_VERSION:
        raise owners_error(
            file, f"`version` must be the integer {OWNERS_VERSION}, got {version!r}."
        )
    # A key of the wrong type (`rules: {}`, `teams: []`) is refused, never read as
    # empty: that would silently drop every reviewer from CODEOWNERS.
    raw_teams = data.get("teams")
    raw_teams = {} if raw_teams is None else raw_teams
    if not isinstance(raw_teams, dict):
        raise owners_error(file, "`teams` must be a mapping of team name to {github: [...]}.")
    teams: dict[str, tuple[str, ...]] = {}
    for name, spec in raw_teams.items():
        if spec is not None and not isinstance(spec, dict):
            raise owners_error(file, f"team '{name}' must be a mapping with `github`.")
        teams[str(name)] = _handles((spec or {}).get("github"), file, f"team '{name}'")
    raw_rules = data.get("rules")
    raw_rules = [] if raw_rules is None else raw_rules
    if not isinstance(raw_rules, list):
        raise owners_error(file, "`rules` must be a list.")
    owners = Owners(file=file, teams=teams, meta_owners=_meta_owners(data, teams, file))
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


def _meta_owners(
    data: dict[str, Any], teams: dict[str, tuple[str, ...]], file: Path
) -> tuple[str, ...]:
    """Handles of ``meta_owners``: a team of ``teams``, or a list of handles."""
    meta = data.get("meta_owners")
    if meta is None:
        return ()
    if isinstance(meta, str) and meta in teams:
        if not teams[meta]:
            raise owners_error(file, f"`meta_owners`: team '{meta}' has no `github` handles.")
        return teams[meta]
    if isinstance(meta, str) and "@" not in meta:
        raise owners_error(file, f"`meta_owners`: '{meta}' is not a team listed under `teams`.")
    handles = _handles(meta, file, "`meta_owners`")
    if not handles:
        raise owners_error(file, "`meta_owners` must name a team or list handles.")
    return handles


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
    owners: Owners,
    configs: list[TreeConfigRef],
    prefix: str,
    directory: str,
    meta_paths: tuple[str, ...] = (),
) -> CodeownersBlock:
    """The CODEOWNERS lines for ``owners``, in rule order (CODEOWNERS: last match wins).

    ``prefix`` is the production tree relative to the repository root
    (``kbc/main``, POSIX). A ``component`` rule has no CODEOWNERS form: it is
    expanded to the directory of every configuration of that component. A
    rule without handles is a bare pattern line: in CODEOWNERS that clears
    the owners of earlier lines, so "last matching rule wins" holds there too.
    ``meta_paths`` (repository-relative) are owned by ``meta_owners``, last.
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
                    "no `github` handles; its line has no owner, so nobody is requested to "
                    "review those paths.",
                }
            )
        suffix = f" {' '.join(handles)}" if handles else ""
        if rule.path is not None:
            # Kept even when nothing matches yet: it owns the configs added later.
            lines.append(f"{_escape(base + rule.path)}{suffix}")
            continue
        # Sorted, never in listing order: new folders come from a filesystem walk, whose
        # order differs between machines, and the CI check compares exact text. Lines
        # of one rule share its owners, so their order means nothing (rule order does).
        paths = sorted({c.path for c in matched})
        lines.extend(f"{_escape(base + path)}/{suffix}" for path in paths)
    if owners.meta_owners:
        lines.append("# The ownership files and the kbagent workflows (meta_owners).")
        meta = " ".join(owners.meta_owners)
        lines.extend(f"{_escape('/' + path)} {meta}" for path in meta_paths)
    lines.append(end)
    return CodeownersBlock(lines=lines, warnings=warnings)


_TOKEN = re.compile(r"^((?:\\ |\S)+)")


def _pattern_of(line: str) -> str | None:
    """The path pattern of a CODEOWNERS line (escapes undone, no slashes at the ends)."""
    text = line.rstrip("\r").strip()
    if not text or text.startswith("#"):
        return None
    match = _TOKEN.match(text)
    return match.group(1).replace("\\ ", " ").strip("/") if match else None


def _kbagent_lines(keys: list[str]) -> set[int]:
    """Indices of the lines inside any kbagent block (markers included)."""
    inside: set[int] = set()
    open_at: int | None = None
    for i, key in enumerate(keys):
        if key.startswith(f"{BLOCK_BEGIN}:"):
            open_at = i
        elif key.startswith(f"{BLOCK_END}:") and open_at is not None:
            inside.update(range(open_at, i + 1))
            open_at = None
    return inside


def manual_overrides(existing: str, block: list[str]) -> list[dict[str, str]]:
    """``CODEOWNERS_OVERRIDES_MANUAL`` for each hand-written line the block overrides.

    The block is the last word on the sync tree's paths: a hand-written line
    whose path is the same as, or inside, a generated pattern stops applying.
    """
    keys = [line.rstrip("\r").strip() for line in existing.split("\n")]
    inside = _kbagent_lines(keys)
    generated = [(p, glob_regex(p)) for p in (_pattern_of(line) for line in block) if p]
    warnings: list[dict[str, str]] = []
    for i, key in enumerate(keys):
        manual = None if i in inside else _pattern_of(key)
        if not manual:
            continue
        for pattern, regex in generated:
            if any(regex.fullmatch(c) for c in _ancestors(manual)):
                warnings.append(
                    {
                        "code": "CODEOWNERS_OVERRIDES_MANUAL",
                        "message": f"Line {i + 1} '{key}' is overridden by the generated "
                        f"'/{pattern}' (the kbagent block comes last). Move that ownership "
                        f"into {OWNERS_FILENAME}, or delete the line.",
                    }
                )
                break
    return warnings


def merge_block(existing: str, block: list[str], directory: str, file: Path) -> str:
    """``existing`` CODEOWNERS text with the block of ``directory`` replaced or appended.

    Every line outside the block is kept byte for byte (a hand-edited file
    stays hand-edited; a mixed CRLF/LF file stays mixed). The block's own
    lines get CRLF only when the whole file uses CRLF. The block must come
    after every hand-written line, so its rules win for the sync tree's
    paths: it is replaced in place while nothing hand-written follows it,
    else moved to the end. A file whose markers are unbalanced is refused.
    """
    begin, end = block_markers(directory)
    count = existing.count("\n")
    cr = "\r" if count and existing.count("\r\n") == count else ""
    lines = existing.split("\n") if existing else []
    if existing.endswith("\n"):
        lines = lines[:-1]
    keys = [line.rstrip("\r").strip() for line in lines]
    starts = [i for i, key in enumerate(keys) if key == begin]
    ends = [i for i, key in enumerate(keys) if key == end]
    new_block = [line + cr for line in block]
    if starts or ends:
        if not (len(starts) == 1 and len(ends) == 1 and starts[0] < ends[0]):
            raise owners_error(
                file,
                f"has an unbalanced kbagent block for '{directory}' (lines '{begin}' / "
                f"'{end}'). Fix or remove the markers by hand, then run the command again.",
            )
        first, last = starts[0], ends[0]
        inside = _kbagent_lines(keys)
        follows = [
            i
            for i in range(last + 1, len(keys))
            if i not in inside and keys[i] and not keys[i].startswith("#")
        ]
        if not follows:
            merged = [*lines[:first], *new_block, *lines[last + 1 :]]
            return "\n".join(merged) + "\n"
        lines = [*lines[:first], *lines[last + 1 :]]
    while lines and not lines[-1].rstrip("\r").strip():
        lines.pop()
    merged = [*lines, cr, *new_block] if lines else new_block
    return "\n".join(merged) + "\n"


def find_codeowners(repo_root: Path) -> Path:
    """The CODEOWNERS file GitHub reads (first of .github/, root, docs/), else the default."""
    for candidate in CODEOWNERS_CANDIDATES:
        path = repo_root / candidate
        if path.is_file():
            return path
    return repo_root / CODEOWNERS_DEFAULT


def check_inside_repo(repo: Path, target: Path) -> None:
    """Refuse a CODEOWNERS path that is, or goes through, a symbolic link or leaves ``repo``.

    Checked for the file and every directory between it and the repository
    root (``.github`` or ``docs`` as a link to elsewhere included).
    """
    root = repo.resolve()
    try:
        relative = target.relative_to(repo)
    except ValueError:
        raise owners_error(target, "is outside the repository.") from None
    current = repo
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise owners_error(
                current, "is a symbolic link; CODEOWNERS is written only to a regular path."
            )
    if not target.parent.resolve().is_relative_to(root) and target.parent.exists():
        raise owners_error(target, "resolves outside the repository.")


def write_text_safely(repo: Path, path: Path, text: str) -> None:
    """Write ``path`` inside ``repo`` via a temp file, never through a symbolic link.

    The temp file is created exclusively (``mkstemp``: a planted link at that
    name cannot redirect the write), the path is checked again right before
    the move, and the file keeps its mode.
    """
    check_inside_repo(repo, path)
    current = repo
    for part in path.relative_to(repo).parent.parts:
        current = current / part
        if not current.exists():
            current.mkdir()
        check_inside_repo(repo, current)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".kbagent-tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
        os.chmod(tmp, mode)
        check_inside_repo(repo, path)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
