"""Containment check for files sync writes outside a config directory.

Shared by the ``storage/`` export (``services/_sync_storage.py``) and the
``snapshots/`` snapshots (``services/_sync_snapshots.py``, #1065).
"""

from __future__ import annotations

from pathlib import Path

from ..errors import ConfigError


def ensure_path_within(base_dir: Path, target: Path, what: str) -> None:
    """Reject a write whose path escapes *base_dir* (defense-in-depth).

    Mirrors ``_ensure_within_branch`` for non-config writes (storage metadata,
    samples, snapshots), whose path segments can derive from
    API-controlled bucket ids / table names (GHSA-833q-c5wv-26r7) or pass
    through a symlink in the tree. Raises ConfigError on escape so a malformed
    or compromised response cannot write outside the sync workspace.
    """
    try:
        base_resolved = base_dir.resolve()
        target_resolved = target.resolve()
    except OSError as exc:
        raise ConfigError(f"Cannot resolve sync path: {exc}") from exc
    if not target_resolved.is_relative_to(base_resolved):
        raise ConfigError(
            f"Storage path escapes sync workspace ({what}). Refusing to write "
            f"outside '{base_resolved}'. This indicates a malformed or compromised "
            f"API response or a path-sanitization regression."
        )
