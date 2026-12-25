"""Edits of only an encrypted value in a PR-mode tree (#1065).

Diff compares every encrypted value as one placeholder (a value encrypted
twice never has the same ciphertext), so a change of only an encrypted value
is in no change. Which side made it is proven from the baseline the tree
already records, ``pull_hash``: the SHA-256 of the ``_config.yml`` bytes the
last pull or push wrote. Pull and push write Keboola's ciphertexts verbatim,
so the local file with each differing local ciphertext put back to Keboola's
current one hashes to ``pull_hash`` exactly when

- nothing else in the file changed since the baseline, and
- Keboola still holds the ciphertext the baseline had.

Then the edit is git's: :func:`git_secret_updates` makes it a ``modified``
change, so push sends it and ``sync plan`` lists it ("update, encrypted
value"). Otherwise (Keboola changed it too, for example a secret rotated in
the UI, or the file changed in other ways that diff does not see) it stays a
``secret_edits`` item that push holds back as a conflict. Nothing new is
stored and no secret value is printed or kept: only the existing hash is
compared.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..constants import CONFIG_FILENAME
from ..sync.diff_engine import ConfigChange
from ..sync.manifest import Manifest, ManifestConfiguration
from ._encryption import is_already_encrypted
from ._sync_diff_report import DiffSides

SECRET_ONLY_KEY = "secret_only"


class SecretOnlyChange(ConfigChange):
    """A ``modified`` change that differs from Keboola in encrypted values only."""

    def to_dict(self) -> dict[str, Any]:
        return super().to_dict() | {SECRET_ONLY_KEY: True}


def secret_pairs(local: Any, remote: Any, path: str = "") -> list[tuple[str, str, str]]:
    """``(key path, local ciphertext, remote ciphertext)`` of each encrypted value that differs."""
    if isinstance(local, dict) and isinstance(remote, dict):
        return [
            found
            for key in local
            if key in remote and key != "_keboola"
            for found in secret_pairs(
                local[key], remote[key], f"{path}.{key}" if path else str(key)
            )
        ]
    if isinstance(local, list) and isinstance(remote, list) and len(local) == len(remote):
        return [
            found
            for index, (a, b) in enumerate(zip(local, remote, strict=True))
            for found in secret_pairs(a, b, f"{path}[{index}]")
        ]
    both = is_already_encrypted(local) and is_already_encrypted(remote)
    return [(path, local, remote)] if both and local != remote else []


def made_in_git(config_file: Path, baseline: Any, pairs: list[tuple[str, str, str]]) -> bool:
    """True when the file with Keboola's ciphertexts put back is the baseline file, byte for byte.

    Each local ciphertext must occur once in the file, and no two of them may
    overlap, or which occurrence belongs to which key is not known: then
    nothing is proven. All values are swapped at once, in the original bytes:
    swapping one after another could turn one key's new value, equal to
    another key's old value, into a false proof.
    """
    if not baseline or not pairs or not config_file.is_file():
        return False
    content = config_file.read_bytes()
    swaps = {local.encode(): remote.encode() for _path, local, remote in pairs}
    if any(content.count(local) != 1 for local in swaps):
        return False
    spans = sorted((content.index(local), local) for local in swaps)
    parts: list[bytes] = []
    at = 0
    for start, local in spans:
        if start < at:
            return False  # two ciphertexts overlap in the file
        parts += [content[at:start], swaps[local]]
        at = start + len(local)
    parts.append(content[at:])
    return hashlib.sha256(b"".join(parts)).hexdigest() == baseline


def git_secret_updates(
    manifest: Manifest,
    tree_dir: Path,
    entries: list[ManifestConfiguration],
    changes: list[ConfigChange],
    sides: DiffSides,
) -> list[ConfigChange]:
    """The edits of only encrypted values that are provably git's, as ``modified`` changes."""
    if not manifest.pr_mode:
        return []
    listed = {
        (c.is_row, c.component_id, c.parent_config_id if c.is_row else "", c.config_id)
        for c in changes
    }
    by_key = {(e.component_id, e.id): e for e in entries}
    found: list[ConfigChange] = []
    for item in sides.local_configs:
        component_id, config_id = item["component_id"], item["config_id"]
        entry = by_key.get((component_id, config_id))
        remote = sides.remote_configs.get(f"{component_id}/{config_id}")
        if entry is None or remote is None or (False, component_id, "", config_id) in listed:
            continue
        pairs = secret_pairs(item["data"], remote)
        config_file = tree_dir / entry.path / CONFIG_FILENAME
        if made_in_git(config_file, entry.metadata.get("pull_hash"), pairs):
            found.append(
                SecretOnlyChange(
                    "modified",
                    component_id,
                    config_id,
                    item.get("config_name", ""),
                    item.get("path", entry.path),
                    local_data=item["data"],
                    remote_data=remote,
                    details=_details(pairs),
                )
            )
    for item in sides.local_rows:
        component_id, parent = item["component_id"], item.get("parent_config_id", "")
        row_id = item.get("row_id", "")
        entry = by_key.get((component_id, parent))
        remote = sides.remote_rows.get(f"{component_id}/{parent}/rows/{row_id}")
        if entry is None or remote is None or (True, component_id, parent, row_id) in listed:
            continue
        row = next((r for r in entry.rows if r.id == row_id), None)
        if row is None:
            continue
        pairs = secret_pairs(item["data"], remote)
        config_file = tree_dir / entry.path / row.path / CONFIG_FILENAME
        if made_in_git(config_file, row.metadata.get("pull_hash"), pairs):
            found.append(
                SecretOnlyChange(
                    "modified",
                    component_id,
                    row_id,
                    item.get("row_name", ""),
                    item.get("path", row.path),
                    local_data=item["data"],
                    remote_data=remote,
                    details=_details(pairs),
                    is_row=True,
                    parent_config_id=parent,
                )
            )
    return found


def _details(pairs: list[tuple[str, str, str]]) -> list[str]:
    """One line per key path; never a value."""
    return [f"{path}: encrypted value changed" for path, _local, _remote in pairs]
