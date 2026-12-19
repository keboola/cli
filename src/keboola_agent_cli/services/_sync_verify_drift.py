"""Prove a previously merged file is already present in production."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any

from ..sync.branch_scope import find_branch_entry
from ..sync.manifest import Manifest, load_manifest, save_manifest
from ._sync_credentials import Assessment, Baseline, tracked


def _files(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes().replace(b"\r\n", b"\n")
        for p in folder.rglob("*")
        if tracked(p) and p.is_file() and not p.is_symlink()
    }


def verify_unchanged(
    base: Baseline, branch: str, manifest: Manifest, checked: Assessment, pull: Any
) -> None:
    """Never use a pull hash from the incoming PR as proof. No local files seed the pull."""
    prior = Baseline(base.root, base.hashes, git=True)
    candidates = [
        item
        for item in checked.errors
        if item.get("secret_keys")
        and prior.matches(item["file"], (base.root / item["file"]).read_bytes())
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
            local = _files(folder)
            name = (base.root / file).relative_to(folder).as_posix()
            if name in local and local == _files(actual) and prior.matches(file, local[name]):
                base.applied.hashes[file] = (
                    base.hashes[file]
                    if base.applied.git
                    else hashlib.sha256(local[name]).hexdigest()
                )
                checked.errors.remove(item)
                checked.warnings.append(item)
