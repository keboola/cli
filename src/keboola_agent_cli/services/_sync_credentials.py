"""Value-aware guard for unmarked credentials. Diagnostics contain paths only."""

from __future__ import annotations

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
_SIGNATURE = re.compile(
    r"(?<!\w)\d{1,15}-\d{1,15}-[A-Za-z0-9_-]{16,}"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|(?i:(?:[;?&]\s*+|\b(?:host|port|user|dbname|server)=\S++\s++)(?:password|pwd)\s*=\s*[^;&\s]+)"
    r"|(?i:^(?:password|pwd)=[^;\s]+;\w+=)"
    r"|://[^/:\s@]*:[^@\s/]+@"
    r"|\b(?:gh[pousr]_|github_pat_|kbc_(?:pat|at|rt)_|sk-)[A-Za-z0-9_-]{20,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\beyJ[\w-]{12,}\.eyJ[\w-]{10,}\.[\w-]{10,}"
    r"|(?i:\bbearer\s+[a-z0-9_.~-]{12,})"
)
_KEY = re.compile(r"(?:password|passwd|pwd|token|secret|apikey|accesskey|privatekey)$")
_ASSIGN = re.compile(
    r"""(?ix)\b(?:\w{0,48}_)?(?:password|passwd|pwd|api_?key|token|access_?token|client_?secret|secret)"""
    r"""['"]?\s*[:=]\s*['"][^'"\r\n]+['"]"""
)


class _GuardLoader(yaml.SafeLoader):
    """Reject duplicate keys before a later value hides an earlier literal."""

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(node.value) != len(mapping):
            raise ValueError("Duplicate key")
        return mapping


def _paths(
    data: Any,
    path: str = "",
    key: str = "",
    *,
    list_item: bool = False,
    depth: int = 0,
    seen: set[int] | None = None,
) -> list[str]:
    if depth > 80:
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
            if isinstance(value, str) and (
                label.startswith("#") or (list_item and field.startswith("#"))
            ):
                continue
            pointer = label.replace("~", "~0").replace("/", "~1")
            found.extend(_paths(value, f"{path}/{pointer}", field, depth=depth + 1, seen=seen))
    elif isinstance(data, list):
        for i, value in enumerate(data):
            found.extend(
                _paths(value, f"{path}/{i}", key, list_item=True, depth=depth + 1, seen=seen)
            )
    elif (
        isinstance(data, str)
        and data.strip()
        and not is_vault_reference(data)
        and not re.fullmatch(r"KBC::[A-Za-z0-9]+::[A-Za-z0-9+\/=_-]+", data)
        and (
            _SIGNATURE.search(data)
            or _ASSIGN.search(data)
            or _KEY.search(re.sub("[^a-z0-9]", "", key.lower()))
        )
    ):
        found.append(path or "/")
    return found


def tracked(path: Path) -> bool:
    return (
        path.name in {CONFIG_FILENAME, "pyproject.toml", "_description.md"}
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


def paths_for(file: str, raw: bytes, allowed: set[tuple[str, str, str]]) -> list[str]:
    try:
        text = raw.decode("utf-8-sig")
        if Path(file).name == CONFIG_FILENAME:
            data = yaml.load(text, Loader=_GuardLoader)
            paths = _paths(data)
        else:
            paths = ["/code"] if _SIGNATURE.search(text) or _ASSIGN.search(text) else []
    except (yaml.YAMLError, UnicodeDecodeError):
        # The strict reader owns invalid YAML, including deletion safety.
        return [] if Path(file).name == CONFIG_FILENAME else ["(unreadable)"]
    except (ValueError, RecursionError):
        return ["(unreadable)"]
    if paths and allowed:
        digest = hashlib.sha256(raw).hexdigest()
        # Also accept the canonical LF digest for CRLF checkouts. Never
        # normalize bare CR, whitespace, encodings or any other content.
        normalized = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
        paths = [
            key
            for key in paths
            if (file, key, digest) not in allowed and (file, key, normalized) not in allowed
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

    def matches(self, file: str, raw: bytes) -> bool:
        expected = self.hashes.get(file)
        if not expected or (self.applied is not None and not self.applied.matches(file, raw)):
            return False
        return self._digest(expected, raw) == expected or (
            b"\r\n" in raw and self._digest(expected, raw.replace(b"\r\n", b"\n")) == expected
        )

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
            if meta.startswith(b"100"):
                base.hashes[os.fsdecode(path)] = meta.split()[-1].decode()
    return base


def _applied(base: Baseline, project_id: int) -> Baseline:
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
            return _git_tree(base.root, receipt["source_sha"])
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
            return _git_tree(root, checkpoint)
        base = _git_tree(root, event["before"])
        if pushing:
            base.applied = _applied(base, manifest.project.id)
        return base
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        subprocess.SubprocessError,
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
        if not tracked(path) or not path.is_file():
            continue
        file = path.relative_to(root).as_posix()
        unchanged = False
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            keys = ["(symlink)"]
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
    root: Path, branch: str, manifest: Manifest, *, checkpoint: str | None = None
) -> Iterator[list[dict[str, Any]]]:
    base = (
        baseline_for(root, manifest, pushing=True, checkpoint=checkpoint)
        if manifest.pr_mode
        else None
    )
    checked = assess(root, branch, base)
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
