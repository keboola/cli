"""Value-aware guard for unmarked credentials. Diagnostics contain paths only."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import yaml

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync.secrets import is_vault_reference

ALLOW = ".keboola/credential-allow.json"
_CODE = {".sql", ".py", ".r", ".js", ".sh", ".ipynb", ".jl", ".scala", ".ts"}
_SIGNATURE = re.compile(
    r"(?<!\w)\d{1,15}-\d{1,15}-[A-Za-z0-9_-]{16,}"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|(?i:(?:[;?&]|\b(?:host|port|user|dbname|server)=\S+\s+)\s*(?:password|pwd)\s*=\s*[^;&\s]+)"
    r"|(?i:^(?:password|pwd)=[^;\s]+;\w+=)"
    r"|://[^/:\s@]*:[^@\s/]+@"
    r"|\b(?:gh[pousr]_|github_pat_|kbc_pat_|sk-)[A-Za-z0-9_-]{20,}"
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
    data: Any, path: str = "", key: str = "", *, depth: int = 0, seen: set[int] | None = None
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
            if isinstance(value, str) and (field.startswith("#") or label.startswith("#")):
                continue
            pointer = label.replace("~", "~0").replace("/", "~1")
            found.extend(_paths(value, f"{path}/{pointer}", field, depth=depth + 1, seen=seen))
    elif isinstance(data, list):
        for i, value in enumerate(data):
            found.extend(_paths(value, f"{path}/{i}", key, depth=depth + 1, seen=seen))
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
        paths = [key for key in paths if (file, key, digest) not in allowed]
    return paths


def scan(root: Path, files: Iterable[Path]) -> list[dict[str, Any]]:
    try:
        return _scan(root, files)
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


def _scan(root: Path, files: Iterable[Path]) -> list[dict[str, Any]]:
    policy = root / ALLOW
    allowed = (
        allowances(policy.read_bytes()) if policy.is_file() and not policy.is_symlink() else set()
    )
    errors = []
    for path in files:
        if not tracked(path) or not path.is_file():
            continue
        file = path.relative_to(root).as_posix()
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            keys = ["(symlink)"]
        else:
            keys = paths_for(file, path.read_bytes(), allowed)
        if keys:
            errors.append(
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


_ACTIVE: ContextVar[Path | None] = ContextVar("credential_root", default=None)


@contextmanager
def guard_push(root: Path, branch: str) -> Iterator[None]:
    errors = scan(root, (root / branch).rglob("*"))
    if errors:
        raise KeboolaApiError(
            message=errors[0]["message"],
            status_code=0,
            error_code=ErrorCode(errors[0]["code"]),
            details={"errors": errors},
        )

    state = _ACTIVE.set(root)
    try:
        yield
    finally:
        _ACTIVE.reset(state)


def check_snapshot(directory: Path, contents: dict[str, bytes]) -> None:
    """An editor can change a file between the initial scan and the write."""
    root = _ACTIVE.get()
    if root is None:
        return
    for name, raw in contents.items():
        file = (directory / name).relative_to(root).as_posix()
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
