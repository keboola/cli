"""Local content equal to Keboola's is in sync, whatever a stale baseline says (#1065 b5, D1).

The manifest baseline (``pull_hash``, ``pull_config_hash``, the companion
snapshot) records the state of the last pull or push. Git and Keboola can come
together without either: ``sync reconcile`` writes git's version to Keboola
from a scratch copy, or the same edit is made in git and in Keboola. The files
then equal the remote but differ from the baseline, and the next remote edit
reads as a conflict: ``sync status`` shows ``M``, ``sync pull`` skips the config
as locally modified, and ``sync drift`` never puts it in a Drift PR.

The one rule: a config (or row) whose local content equals the remote's gets a
fresh baseline from the command that compares the two and writes the manifest.
``sync pull`` stamps it instead of skipping it (also in the ``--force``
conflict guard), and ``sync reconcile`` stamps the configs it wrote in the
working tree it runs in (:func:`refresh_baselines`). Equal means what ``sync
diff`` compares (the same hash), plus the raw encrypted values: the hash reads
every ciphertext as one placeholder, and an edit of only an encrypted value
must stay a local change (it is pushed, never stamped away).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..constants import CONFIG_FILENAME
from ..errors import KeboolaApiError
from ..sync.branch_scope import UNKNOWN_BASE_KEY, branch_tree_path, find_branch_entry
from ..sync.config_format import api_config_to_local, api_row_to_local
from ..sync.diff_engine import config_hash
from ..sync.manifest import ManifestConfiguration, load_manifest, save_manifest
from ..sync.secrets import is_encrypted_value
from ._sync_companions import (
    BASELINE_KEYS,
    PulledConfig,
    current_companions,
    merge_with_remote,
    pulled_baseline,
)
from ._sync_disabled import file_disables, record_disabled

if TYPE_CHECKING:
    from .sync_service import SyncService


def _secrets(data: Any, path: str = "") -> dict[str, str]:
    """Every encrypted value of *data* by its key path (``_keboola`` left out)."""
    found: dict[str, str] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if key != "_keboola":
                found.update(_secrets(value, f"{path}.{key}" if path else str(key)))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            found.update(_secrets(value, f"{path}[{index}]"))
    elif is_encrypted_value(data):
        found[path] = str(data)
    return found


def same_content(local: dict[str, Any] | None, remote_local: dict[str, Any]) -> bool:
    """True when *local* equals *remote_local* as ``sync diff`` compares them, ciphertexts included.

    A value the hash cannot serialize (an unquoted YAML date) is "not equal":
    the caller keeps its old path (skip, conflict), never aborts.
    """
    if local is None:
        return False
    try:
        same = config_hash(local) == config_hash(remote_local)
    except (TypeError, ValueError):
        return False
    return same and _secrets(local) == _secrets(remote_local)


# Set by ``sync reconcile`` on the entries of its scratch copy (``_drift_tree``):
# git's version is written even when only an encrypted value differs, which
# ``sync diff`` otherwise cannot see (every ciphertext hashes as one placeholder).
RECONCILE_WRITE_KEY = "reconcile_write"
# The local hash ``sync diff`` uses for such an entry: differs from every real hash.
SECRET_ONLY_HASH = "reconcile:encrypted-value-differs"


def reconcile_secret_hash(
    metadata: dict[str, Any] | None, local: dict[str, Any], remote: dict[str, Any] | None
) -> str | None:
    """:data:`SECRET_ONLY_HASH` for a reconcile entry whose only difference is an encrypted value.

    ``None`` otherwise: a real difference already diffs, and an equal config
    stays unchanged (no needless version).
    """
    if not (metadata or {}).get(RECONCILE_WRITE_KEY) or remote is None:
        return None
    if config_hash(local) != config_hash(remote) or _secrets(local) == _secrets(remote):
        return None
    return SECRET_ONLY_HASH


def force_write(
    overrides: dict[str, str],
    key: str,
    metadata: dict[str, Any] | None,
    local: dict[str, Any],
    remote: dict[str, dict[str, Any]],
) -> None:
    """Make ``sync diff`` see a reconcile entry's encrypted-value-only difference (``overrides[key]``)."""
    forced = reconcile_secret_hash(metadata, local, remote.get(key))
    if forced:
        overrides[key] = forced


def config_matches_remote(
    service: SyncService, config_dir: Path, component_id: str, remote_local: dict[str, Any]
) -> bool:
    """True when the config's files (``_config.yml`` and its code files) equal *remote_local*."""
    local = service._read_config_file(config_dir)
    if local is None:
        return False
    try:
        merge_with_remote(component_id, local, config_dir, remote_local)
    except (OSError, ValueError, KeboolaApiError):  # an unreadable code file: not proven equal
        return False
    return same_content(local, remote_local)


def stamp_as_is(service: SyncService, config_dir: Path, component_id: str) -> PulledConfig:
    """The hashes of a config's files as they are: a fresh baseline that writes nothing.

    For files already equal to the remote (pull, reconcile): the layout the user
    chose (an inline description, comments) stays exactly as it is.
    """
    return PulledConfig(
        file_hash=service._file_hash(config_dir / CONFIG_FILENAME),
        written=False,
        extra_hashes=current_companions(service, config_dir, component_id),
        disabled=file_disables(service._read_config_file(config_dir)),
    )


def row_matches_remote(service: SyncService, row_dir: Path, row_local: dict[str, Any]) -> bool:
    """True when the row's ``_config.yml`` equals *row_local*."""
    return same_content(service._read_config_file(row_dir), row_local)


@dataclass
class RefreshedBaselines:
    """What :func:`refresh_baselines` did: configs stamped, and configs left as they were."""

    refreshed: list[str] = field(default_factory=list)
    not_refreshed: list[str] = field(default_factory=list)


def refresh_baselines(
    service: SyncService,
    project_root: Path,
    keys: list[str],
    components: list[dict[str, Any]],
    known: dict[str, set[int]] | None = None,
) -> RefreshedBaselines:
    """Stamp a fresh production baseline for each of *keys* whose files equal Keboola's.

    *components* is a production listing read after the write. A config is
    stamped only as a whole: its files, its code files and every row equal the
    remote, and the rows are the same set. Anything else keeps its baseline
    (``not_refreshed``); a later ``sync pull`` applies the same rule.
    """
    result = RefreshedBaselines()
    manifest = load_manifest(project_root)
    tree = project_root / branch_tree_path(manifest, None)
    remote = {
        f"{component.get('id')}/{cfg.get('id')}": cfg
        for component in components
        for cfg in component.get("configurations") or []
    }
    for key in keys:
        component_id, _, config_id = key.partition("/")
        entry = find_branch_entry(manifest, component_id, config_id, None)
        cfg = remote.get(key)
        if entry is not None and cfg is not None and _refresh(service, entry, tree, cfg):
            previous = entry.metadata.get("observed_version")
            current = cfg.get("version")
            if (
                manifest.pr_mode
                and type(previous) is int
                and type(current) is int
                and current > previous
            ):
                # Count distinct versions in the interval without iterating a
                # potentially unbounded range from the PR body.
                covered = sum(previous < v <= current for v in (known or {}).get(key, ()))
                if covered == current - previous:
                    entry.metadata["observed_version"] = current
            result.refreshed.append(key)
        else:
            result.not_refreshed.append(key)
    if result.refreshed:
        save_manifest(project_root, manifest)
    return result


def _refresh(
    service: SyncService, entry: ManifestConfiguration, tree: Path, cfg: dict[str, Any]
) -> bool:
    config_dir = tree / entry.path
    remote_local = api_config_to_local(entry.component_id, cfg, entry.id)
    if not config_matches_remote(service, config_dir, entry.component_id, remote_local):
        return False
    remote_rows = {str(row.get("id", "")): row for row in cfg.get("rows") or []}
    if set(remote_rows) != {row.id for row in entry.rows}:
        return False
    row_stamps: list[tuple[Any, str, bool]] = []
    for row in entry.rows:
        row_dir = config_dir / row.path
        row_local = api_row_to_local(remote_rows[row.id], entry.component_id)
        if not row_matches_remote(service, row_dir, row_local):
            return False
        local = service._read_config_file(row_dir)
        row_stamps.append((row, config_hash(row_local), file_disables(local)))
    # Stamped as the files are: never rewritten, whatever their layout.
    pulled = stamp_as_is(service, config_dir, entry.component_id)
    metadata = {k: v for k, v in entry.metadata.items() if k not in BASELINE_KEYS}
    metadata.update(pulled_baseline(pulled.file_hash, config_hash(remote_local), pulled))
    entry.metadata = metadata
    for row, row_hash, disabled in row_stamps:
        row.metadata["pull_hash"] = service._file_hash(config_dir / row.path / CONFIG_FILENAME)
        row.metadata["pull_config_hash"] = row_hash
        row.metadata.pop(UNKNOWN_BASE_KEY, None)
        record_disabled(row.metadata, disabled=disabled)
    return True
