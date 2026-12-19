"""Prove a previously merged file is already present in production."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any

from ..sync.branch_scope import find_branch_entry
from ..sync.manifest import Manifest, load_manifest, save_manifest
from ._sync_credentials import Assessment, Baseline, _reviewed_link, tracked


def _read(path: Path, base: Baseline | None) -> bytes | None:
    if path.is_symlink():
        return _reviewed_link(base.root, path, base) if base else None
    return path.read_bytes() if path.is_file() else None


def _files(folder: Path, base: Baseline | None = None) -> dict[str, bytes] | None:
    files = {}
    for path in folder.rglob("*"):
        if not tracked(path):
            continue
        raw = _read(path, base)
        if raw is None:
            return None
        files[path.relative_to(folder).as_posix()] = raw.replace(b"\r\n", b"\n")
    return files


def _matches_before(prior: Baseline, folder: Path, remote: dict[str, bytes]) -> bool:
    """Compare production to the pre-merge tree, including reviewed sibling edits."""
    prefix = folder.relative_to(prior.root).as_posix() + "/"
    names = {f[len(prefix) :] for f in prior.hashes if f.startswith(prefix) and tracked(Path(f))}
    return names == remote.keys() and all(
        prior.matches(prefix + name, raw) for name, raw in remote.items()
    )


def verify_unchanged(
    base: Baseline, branch: str, manifest: Manifest, checked: Assessment, pull: Any
) -> None:
    """Never use a pull hash from the incoming PR as proof. No local files seed the pull."""
    prior = Baseline(base.root, base.hashes, git=True)
    candidates = [
        item
        for item in checked.errors
        if item.get("secret_keys")
        and (raw := _read(base.root / item["file"], base)) is not None
        and prior.matches(item["file"], raw)
    ]
    if not candidates or not base.applied:
        return
    with tempfile.TemporaryDirectory(prefix="kbagent-verify-") as tmp:
        remote = Path(tmp)
        save_manifest(remote, manifest.model_copy(update={"configurations": []}))
        result = pull(remote, force=True, no_jobs=True, no_storage=True, no_snapshots=True)
        if result.get("errors"):
            return
        fresh = load_manifest(remote)
        for item in candidates:
            file = item["file"]
            owners = [c for c in manifest.configurations if file.startswith(f"{branch}/{c.path}/")]
            if not owners:
                continue
            owner = max(owners, key=lambda c: len(c.path))
            entry = find_branch_entry(fresh, owner.component_id, owner.id, None)
            if not entry:
                continue
            folder = base.root / branch / owner.path
            actual = remote / branch / entry.path
            if not folder.resolve().is_relative_to(
                base.root.resolve()
            ) or not actual.resolve().is_relative_to(remote.resolve()):
                continue
            local = _files(folder, base)
            name = (base.root / file).relative_to(folder).as_posix()
            production = _files(actual)
            if (
                local
                and production
                and name in local
                and name in production
                and local[name] == production[name]
                and prior.matches(file, local[name])
                and (local == production or _matches_before(prior, folder, production))
            ):
                base.applied.hashes[file] = (
                    base.hashes[file]
                    if base.applied.git
                    else hashlib.sha256(local[name]).hexdigest()
                )
                checked.errors.remove(item)
                checked.warnings.append(item)
