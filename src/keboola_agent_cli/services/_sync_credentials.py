"""Value-aware guard for unmarked credentials. Diagnostics contain paths only."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync import apply_receipt
from ..sync.manifest import Manifest
from ..sync.secrets import is_vault_reference

ALLOW = ".keboola/credential-allow.json"
_CODE = {".sql", ".py", ".r", ".js", ".sh", ".ipynb", ".jl", ".scala", ".ts"}
_BASIC = re.compile(r"(?i:\bbasic[ \t]+([a-z0-9+/]{2,}={0,2}))")
_SIGNATURE = re.compile(
    r"(?i:https://hooks[.]slack(?:-gov)?[.]com/(?:services|triggers|workflows)/[a-z0-9_-]+/[a-z0-9_-]+/[a-z0-9_-]+)"
    r"|(?<!\w)\d{1,15}-\d{1,15}-[A-Za-z0-9]{32,}"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|(?i:(?:[;?&]\s*+|\b(?:host|port|user|dbname|server)=\S++\s++)(?:password|pwd)\s*=\s*[^;&\s]+)"
    r"|(?i:^(?:password|pwd)=[^;\s]+;\w+=)"
    r"|://[^/:\s@]*:[^@\s/]+@"
    r"|\b(?:gh[pousr]_|github_pat_|kbc_(?:pat|at|rt)_|sk-)[A-Za-z0-9_-]{20,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\beyJ[\w-]{12,}\.eyJ[\w-]{10,}\.[\w-]{10,}"
    r"|(?i:\bbearer\s+(?!authentication\b(?![-_~]|\.[a-z0-9]))[a-z0-9_.~-]{12,})"
)
_KEY = re.compile(r"(?:password|passwd|pwd|token|secret|apikey|accesskey|privatekey)$")
_ASSIGN = re.compile(
    r"""(?ix)\b(?:\w{0,48}_)?(?:password|passwd|pwd|api_?key|token|access_?token|client_?secret|secret)"""
    r"""['"]?\s*[:=]\s*['"][^'"\r\n]+['"]"""
)


def _looks_sensitive(text: str, key: str = "") -> bool:
    if _SIGNATURE.search(text) or _ASSIGN.search(text):
        return True
    # RFC 7617 requires a colon. Avoid flagging ordinary "Basic authentication" prose.
    for match in _BASIC.finditer(text):
        encoded = match[1]
        try:
            decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
            if b":" not in decoded:
                continue
            # Accept arbitrary credential bytes, including legacy encodings.
            # Ordinary title-case words like "Overview" can decode to a
            # leading colon and binary junk. Narrow that prose exception to
            # unquoted words outside header contexts.
            prefix = text[max(0, match.start() - 32) : match.start()].rstrip()
            if (
                encoded.isalpha()
                and encoded.istitle()
                and decoded.startswith(b":")
                and not key.lower().endswith("authorization")
                and "authorization" not in prefix.lower()
                and not prefix.endswith(("=", ":", chr(34), chr(39)))
                and not decoded[1:].isascii()
            ):
                continue
            return True
        except binascii.Error:
            continue
    return False


def display_value(value: Any, key: str = "") -> str:
    """Mask before shortening so truncation cannot hide a credential signature."""
    if value is None:
        return "—"
    text = str(value)
    if _looks_sensitive(text, key) or _KEY.search(re.sub("[^a-z0-9]", "", key.lower())):
        return "[masked]"
    text = " ".join(text.split())
    text = "".join(c for c in text if c.isprintable())
    return text if len(text) <= 120 else text[:119] + "…"


class _GuardLoader(yaml.SafeLoader):
    """Reject duplicate keys before a later value hides an earlier literal."""

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        # Inspect explicit keys before PyYAML flattens merge defaults.
        explicit = [
            self.construct_object(k, deep=deep)
            for k, _ in node.value
            if k.tag != "tag:yaml.org,2002:merge"
        ]
        if len(explicit) != len(set(explicit)):
            raise ValueError("Duplicate key")
        return super().construct_mapping(node, deep=deep)


class _LiteralMergeLoader(_GuardLoader):
    """Preserve inline defaults as their own subtree before YAML overrides."""

    def flatten_mapping(self, node: Any) -> None:
        labels = set()
        for key, _ in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                key.tag = "tag:yaml.org,2002:str"
                key.value = "<<"
            if key.value in labels:
                raise ValueError("Duplicate merge source")
            labels.add(key.value)


def _paths(
    data: Any,
    path: str = "",
    key: str = "",
    *,
    drift: bool = False,
    list_item: bool = False,
    depth: int = 0,
    seen: set[int] | None = None,
    budget: list[int] | None = None,
) -> list[str]:
    if budget is None:
        budget = [1000000]
    budget[0] -= 1
    if depth > 80 or budget[0] < 0:
        raise ValueError("Nested too deeply")
    if seen is None:
        seen = set()
    if isinstance(data, (dict, list)):
        if id(data) in seen:
            raise ValueError("Repeated YAML container")
        seen.add(id(data))
    found = []
    if isinstance(data, dict):
        for name, value in data.items():
            label = str(name)
            field = str(data.get("name", label)) if label == "value" else label
            if label.startswith("#") or (list_item and field.startswith("#")):
                if drift:
                    from ._encryption import holds_no_plaintext

                    if not holds_no_plaintext(value):
                        found.append(path + "/" + label.replace("~", "~0").replace("/", "~1"))
                    continue
                if isinstance(value, str):
                    continue
            pointer = label.replace("~", "~0").replace("/", "~1")
            found.extend(
                _paths(
                    value,
                    f"{path}/{pointer}",
                    field,
                    drift=drift or label == "<<",
                    depth=depth + 1,
                    seen=seen,
                    budget=budget,
                )
            )
    elif isinstance(data, list):
        for i, value in enumerate(data):
            found.extend(
                _paths(
                    value,
                    f"{path}/{i}",
                    key,
                    list_item=True,
                    drift=drift,
                    depth=depth + 1,
                    seen=seen,
                    budget=budget,
                )
            )
    elif (
        isinstance(data, str)
        and data.strip()
        and not is_vault_reference(data)
        and not re.fullmatch(r"KBC::[A-Za-z0-9]+::[A-Za-z0-9+\/=_-]+", data)
        and (_looks_sensitive(data, key) or _KEY.search(re.sub("[^a-z0-9]", "", key.lower())))
    ):
        found.append(path or "/")
    if isinstance(data, (dict, list)):
        seen.remove(id(data))
    return found


def _basename(file: str) -> str:
    return file.replace("\\", "/").rsplit("/", 1)[-1]


def tracked(path: Path) -> bool:
    return (
        _basename(path.name) in {CONFIG_FILENAME, "pyproject.toml", "_description.md"}
        or path.suffix.lower() in _CODE
    )


def allowances(raw: bytes) -> set[tuple[str, str, str]]:
    try:
        entries = json.loads(raw)
        if isinstance(entries, list):
            return {
                (e["file"], e["key"], e["sha256"])
                for e in entries
                if isinstance(e, dict) and isinstance(e.get("reason"), str) and e["reason"].strip()
            }
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    return set()


def paths_for(
    file: str, raw: bytes, allowed: set[tuple[str, str, str]], *, drift: bool = False
) -> list[str]:
    # A Git path may be supplied by a Windows client on a Linux runner.
    # Preserve the exact path for approvals: a literal backslash on POSIX
    # must not alias another file in the allowlist.
    is_config = _basename(file) == CONFIG_FILENAME
    try:
        text = raw.decode("utf-8-sig")
        if is_config:
            data = yaml.load(text, Loader=_GuardLoader)
            paths = _paths(data, drift=drift)
            if "<<" in text or "!!merge" in text or "tag:yaml.org,2002:merge" in text:
                literal = yaml.load(text, Loader=_LiteralMergeLoader)
                paths = list(dict.fromkeys(paths + _paths(literal, drift=drift)))
        else:
            paths = ["/code"] if _looks_sensitive(text) else []
    except (yaml.YAMLError, UnicodeDecodeError):
        # The strict reader owns invalid YAML, including deletion safety.
        return [] if not drift and is_config else ["(unreadable)"]
    except (ValueError, TypeError, RecursionError):
        return ["(unreadable)"]
    if paths and allowed:
        digest = hashlib.sha256(raw).hexdigest()
        # Also accept the canonical LF digest for CRLF checkouts. Never
        # normalize bare CR, whitespace, encodings or any other content.
        normalized = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
        paths = [
            key
            for key in paths
            if "/<</" in key
            or ((file, key, digest) not in allowed and (file, key, normalized) not in allowed)
        ]
    return paths


@dataclass
class Assessment:
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Baseline:
    root: Path
    hashes: dict[str, str] = field(default_factory=dict)
    git: bool = False
    applied: Baseline | None = None
    links: dict[str, str] = field(default_factory=dict)

    def matches(self, file: str, raw: bytes) -> bool:
        expected = self.hashes.get(file)
        if not expected or (self.applied is not None and not self.applied.matches(file, raw)):
            return False
        if self._digest(expected, raw) == expected:
            return True
        if not self.git and b"\r" not in raw and b"\n" in raw:
            return self._digest(expected, raw.replace(b"\n", b"\r\n")) == expected
        return b"\r\n" in raw and self._digest(expected, raw.replace(b"\r\n", b"\n")) == expected

    def _digest(self, expected: str, raw: bytes) -> str:
        if self.git:
            blob = b"blob " + str(len(raw)).encode() + b"\0" + raw
            digest = (
                hashlib.sha1(blob, usedforsecurity=False)
                if len(expected) == 40
                else hashlib.sha256(blob)
            )
            return digest.hexdigest()
        return hashlib.sha256(raw).hexdigest()


_SOURCE_CHECKOUT: ContextVar[Path | None] = ContextVar("credential_checkout", default=None)


@contextmanager
def source_checkout(source: Path) -> Iterator[None]:
    """A scratch copy has no .git. Resolve only the event base in its original checkout."""
    state = _SOURCE_CHECKOUT.set(source)
    try:
        yield
    finally:
        _SOURCE_CHECKOUT.reset(state)


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=_SOURCE_CHECKOUT.get() or root,
        capture_output=True,
        timeout=30,
        check=True,
    ).stdout


def _git_tree(root: Path, sha: str) -> Baseline:
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
        raise ValueError("Invalid commit")
    base = Baseline(root, git=True)
    for record in _git(root, "ls-tree", "-rz", sha, "--", ".").split(b"\0"):
        if record:
            meta, path = record.split(b"\t", 1)
            if meta.startswith(b"120000"):
                base.links[os.fsdecode(path)] = meta.split()[-1].decode()
            if meta.startswith(b"100"):
                base.hashes[os.fsdecode(path)] = meta.split()[-1].decode()
    return base


def _deployed(root: Path, source: str, tip: str, project_id: int) -> Baseline:
    """Advance only files proved by replay of the source's immediate state commit."""
    from ._sync_report_evidence import Revision, _writeback_paths

    base = _git_tree(root, source)
    if source == tip or ALLOW not in base.hashes:
        return base
    children = _git(
        root, "rev-list", "--first-parent", "--reverse", f"{source}..{tip}"
    ).splitlines()
    if not children:
        return base
    child = children[0].decode()
    if _git(root, "show", "-s", "--format=%P", child).strip().decode() != source:
        return base
    state = _git_tree(root, child)
    changed = [p for p, h in state.hashes.items() if h != base.hashes.get(p)]
    folder = apply_receipt.receipts_dir(Path("."))
    for path in changed:
        name = Path(path).name
        if Path(path).parent != folder or not apply_receipt.is_receipt_name(name):
            continue
        receipt = json.loads(_git(root, "cat-file", "blob", state.hashes[path]))
        if (
            receipt.get("source_sha") != source
            or receipt.get("project_id") != project_id
            or receipt.get("status") != apply_receipt.STATUS_OK
            or receipt.get("state_persisted") is not True
            or receipt.get("receipt") != name
        ):
            continue
        revision = Revision(child, [source], None, "", changed)
        proven = _writeback_paths(_SOURCE_CHECKOUT.get() or root, subprocess.run, revision, receipt)
        allowed = allowances(_git(root, "cat-file", "blob", base.hashes[ALLOW]))
        for file in proven:
            original = _git(root, "cat-file", "blob", base.hashes[file])
            if not paths_for(file, original, allowed):
                base.hashes[file] = state.hashes[file]
    return base


def _applied(base: Baseline, project_id: int, before: str) -> Baseline:
    """A rejected push can be the next event's before. Require applied evidence too.

    Read only objects committed before this push. Never use a receipt or
    pull hash introduced by the incoming change to exempt its own files.
    """
    folder = apply_receipt.receipts_dir(Path("."))
    candidates = sorted(
        (
            name
            for name in base.hashes
            if Path(name).parent == folder and apply_receipt.is_receipt_name(Path(name).name)
        ),
        reverse=True,
    )
    for name in candidates[:20]:
        receipt = json.loads(_git(base.root, "cat-file", "blob", base.hashes[name]))
        if (
            receipt.get("status") == apply_receipt.STATUS_OK
            and receipt.get("project_id") == project_id
        ):
            return _deployed(base.root, receipt["source_sha"], before, project_id)
    # Bootstrap or a long series of unsuccessful attempts. Only bytes
    # already recorded by the prior pull can qualify as unchanged.
    blob = base.hashes.get(".keboola/manifest.json")
    if blob:
        previous = Manifest.model_validate_json(_git(base.root, "cat-file", "blob", blob))
        if previous.project.id == project_id:
            return _local(base.root, previous)
    return Baseline(base.root)


def deletion_dispatch() -> bool:
    """Manual deletion events carry a branch ref but no push or PR base."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return False
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        return (
            isinstance(event, dict)
            and "inputs" in event
            and str(event.get("ref", "")).startswith("refs/heads/")
            and "before" not in event
            and "pull_request" not in event
        )
    except (OSError, ValueError, KeyError, RecursionError):
        return False


def baseline_for(
    root: Path, manifest: Manifest, *, pushing: bool = False, checkpoint: str | None = None
) -> Baseline:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return _local(root, manifest)
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
        if "pull_request" in event:
            return _git_tree(root, event["pull_request"]["base"]["sha"])
        if pushing and checkpoint and deletion_dispatch():
            tip = _git(root, "rev-parse", "HEAD").decode().strip()
            base = _git_tree(root, tip)
            base.applied = _deployed(root, checkpoint, tip, manifest.project.id)
            return base
        base = _git_tree(root, event["before"])
        if pushing:
            base.applied = _applied(base, manifest.project.id, event["before"])
        return base
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        subprocess.SubprocessError,
        yaml.YAMLError,
    ):
        # Manual dispatch, bad event or unavailable evidence: fail closed
        # only for files with findings. Never fall back to checkout hashes.
        return Baseline(root)


def _local(root: Path, manifest: Manifest) -> Baseline:
    base = Baseline(root)
    branches = {b.id: b.path for b in manifest.branches}
    if manifest.branches:
        # git-branching pulls spell production as 0. Unknown dev IDs must not alias it.
        branches[0] = manifest.branches[0].path
    for cfg in manifest.configurations:
        if cfg.branch_id not in branches:
            continue
        folder = Path(branches[cfg.branch_id]) / cfg.path
        base.hashes[(folder / CONFIG_FILENAME).as_posix()] = cfg.metadata.get("pull_hash", "")
        extras = cfg.metadata.get("pull_extra_hashes")
        if isinstance(extras, dict):
            for name, digest in extras.items():
                base.hashes[(folder / name).as_posix()] = digest
        for row in cfg.rows:
            base.hashes[(folder / row.path / CONFIG_FILENAME).as_posix()] = row.metadata.get(
                "pull_hash", ""
            )
    return base


def assess(root: Path, branch: str, baseline: Baseline | None) -> Assessment:
    warnings: list[dict[str, Any]] = []
    errors = scan(root, (root / branch).rglob("*"), baseline=baseline, warnings=warnings)
    if baseline is None:
        return Assessment(warnings=warnings + errors)
    return Assessment(errors, warnings)


def existing(root: Path, manifest: Manifest) -> list[str]:
    if not manifest.pr_mode:
        return []
    # Scheduled and manually dispatched inventories have no PR/push base.
    # Pull hashes are evidence for reporting only, never permission to write.
    base = baseline_for(root, manifest)
    if not base.git and not base.hashes:
        base = _local(root, manifest)
    paths = []
    for b in manifest.branches:
        if not (root / b.path).resolve().is_relative_to(root.resolve()):
            continue
        for item in assess(root, b.path, base).warnings:
            paths.extend(f"{item['file']}: {key}" for key in item["secret_keys"])
    return sorted(paths)


def scan(
    root: Path,
    files: Iterable[Path],
    *,
    baseline: Baseline | None = None,
    warnings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    try:
        return _scan(root, files, baseline, warnings)
    except OSError:
        return [
            {
                "check": "local_file",
                "path": ".",
                "file": ".",
                "code": ErrorCode.SYNC_LOCAL_FILE_INVALID.value,
                "message": "Cannot inspect sync files or credential exceptions. Check file permissions.",
            }
        ]


def _reviewed_link(root: Path, path: Path, base: Baseline | None) -> bytes | None:
    """Only an unchanged relative link to unchanged tracked bytes can pass."""
    if base is None:
        return None
    try:
        if not base.git:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                return None
            base = _git_tree(root, _git(root, "rev-parse", "HEAD").decode().strip())
        expected = base.links.get(path.relative_to(root).as_posix())
        target = os.readlink(path)
        # Git for Windows stores slashes while readlink can return backslashes.
        # Only Windows treats them as equivalent. Verify the target blob below.
        spellings = {target}
        if os.name == "nt":
            spellings.add(target.replace("\\", "/"))
        if (
            not expected
            or os.path.isabs(target)
            or not any(
                base._digest(expected, os.fsencode(value)) == expected for value in spellings
            )
        ):
            return None
        actual = (path.parent / target).resolve(strict=True)
        name = actual.relative_to(root.resolve()).as_posix()
        if name not in base.hashes or not actual.is_file():
            return None
        raw = actual.read_bytes()
        if not Baseline(root, base.hashes, git=True).matches(name, raw):
            return None
        # The comparison snapshot must see the exact blob under its logical
        # path. Never substitute a digest derived from uncommitted content.
        base.hashes[path.relative_to(root).as_posix()] = base.hashes[name]
        return raw
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _scan(
    root: Path,
    files: Iterable[Path],
    baseline: Baseline | None,
    warnings: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    policy = root / ALLOW
    allowed = (
        allowances(policy.read_bytes()) if policy.is_file() and not policy.is_symlink() else set()
    )
    errors = []
    for path in files:
        if not tracked(path) or (not path.is_symlink() and not path.is_file()):
            continue
        file = path.relative_to(root).as_posix()
        unchanged = False
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raw = _reviewed_link(root, path, baseline)
            if raw is None:
                errors.append(
                    {
                        "check": "local_file",
                        "path": file,
                        "file": file,
                        "code": ErrorCode.SYNC_LOCAL_FILE_INVALID.value,
                        "message": f"{file}: unverified symbolic link. Replace it with a regular file.",
                    }
                )
                continue
            keys = paths_for(file, raw, allowed)
            unchanged = bool(baseline and not baseline.applied)
        else:
            raw = path.read_bytes()
            keys = paths_for(file, raw, allowed)
            unchanged = bool(keys and baseline and baseline.matches(file, raw))
        if keys:
            bucket = (
                warnings if warnings is not None and (unchanged or baseline is None) else errors
            )
            bucket.append(
                {
                    "check": "plaintext_secrets",
                    "path": file,
                    "file": file,
                    "code": ErrorCode.SYNC_PLAINTEXT_SECRET.value,
                    "secret_keys": keys,
                    "message": f"{file}: suspected credential or unreadable input at {', '.join(keys)}. Use Vault or remove the value.",
                }
            )
    return errors


_ACTIVE: ContextVar[Baseline | None] = ContextVar("credential_root", default=None)


@contextmanager
def guard_push(
    root: Path,
    branch: str,
    manifest: Manifest,
    *,
    checkpoint: str | None = None,
    verify: Any = None,
) -> Iterator[list[dict[str, Any]]]:
    base = (
        baseline_for(root, manifest, pushing=True, checkpoint=checkpoint)
        if manifest.pr_mode
        else None
    )
    # Git receipts and manifest hashes can be supplied by an earlier refused PR.
    # A production apply must corroborate them with an independent read.
    if verify and base and base.applied and not checkpoint:
        base.applied = Baseline(root, git=True)
    checked = assess(root, branch, base)
    if checked.errors and base and base.applied and verify:
        from ._sync_verify_drift import verify_unchanged

        verify_unchanged(base, branch, manifest, checked, verify)
    errors = checked.errors
    if errors:
        raise KeboolaApiError(
            message=errors[0]["message"],
            status_code=0,
            error_code=ErrorCode(errors[0]["code"]),
            details={"errors": errors},
        )

    state = _ACTIVE.set(base)
    try:
        yield checked.warnings
    finally:
        _ACTIVE.reset(state)


def check_snapshot(directory: Path, contents: dict[str, bytes]) -> None:
    """An editor can change a file between the initial scan and the write."""
    base = _ACTIVE.get()
    if base is None:
        return
    root = base.root
    for name, raw in contents.items():
        file = (directory / name).relative_to(root).as_posix()
        if base.matches(file, raw):
            continue
        keys = paths_for(file, raw, set())
        if not keys:
            continue
        policy = root / ALLOW
        if policy.is_file() and not policy.is_symlink():
            keys = paths_for(file, raw, allowances(policy.read_bytes()))
        if keys:
            raise KeboolaApiError(
                message=f"{file}: suspected credential at {', '.join(keys)}.",
                status_code=0,
                error_code=ErrorCode.SYNC_PLAINTEXT_SECRET,
            )
