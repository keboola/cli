"""Where a governed write lands: the API or the code-first tree (#1065).

Four commands are *governed* in a code-first sync tree (``gitops: true``):
``flow schedule``, ``flow update``, ``config update`` and ``transformation
edit``. Their services read and write configurations through a *sink*:

- the remote sink is the :class:`~..client.KeboolaClient` itself, exactly as
  before -- nothing changes for a project that is not code-first;
- :class:`LocalTreeSink` has the same four methods (``get_config_detail``,
  ``list_component_configs``, ``update_config``, ``create_config``) but reads
  and writes ``_config.yml`` (and its companion files) in the production tree
  of the sync directory, the way ``sync pull`` writes them. Production stays
  unchanged; the change reaches Keboola through ``kbagent change finish``, a
  reviewed pull request and ``sync push``.

:func:`choose_sink` makes the choice once per command. Only a CLI invocation
(:func:`..sync.code_first.cli_invocation`, set by the CLI's command class) is
governed: a ``kbagent serve`` route always gets the remote sink. Then the working directory
must be inside a code-first tree of the command's project and the target
branch must be production. Inside such a tree a write needs an open change
(``kbagent change create``); ``--direct --reason`` writes to the API instead
and appends a line to ``.keboola/break-glass.log``.
"""

from __future__ import annotations

import contextlib
import copy
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from ..constants import CONFIG_FILENAME
from ..errors import ErrorCode, KeboolaApiError
from ..sync import git_change
from ..sync.branch_scope import branch_tree_path, is_production, same_branch
from ..sync.code_extraction import (
    PYPROJECT_FILENAME,
    declared_dependencies,
    merge_code_files,
    owned_companions,
    render_code_files,
)
from ..sync.code_first import (
    CodeFirstTree,
    append_break_glass,
    break_glass_log,
    cached_code_first_tree,
    current_dir,
    is_cli_invocation,
    is_serve_request,
    tree_matches_project,
)
from ..sync.config_format import api_config_to_local, dump_config_yaml, local_config_to_api
from ..sync.dir_lock import REFUSE, sync_dir_lock
from ..sync.manifest import ManifestConfiguration
from ..sync.naming import config_path
from ..sync.pyproject_identity import refresh_pyproject
from ._config_sink_marker import outside_tree_choice
from ._config_sink_rows import LocalRowsMixin

if TYPE_CHECKING:
    from .base import BaseService

# The id of a config this change created in the tree: it has no Keboola id
# until `sync push` creates it, so it is named by its directory.
LOCAL_ID_PREFIX = "local:"
# What a write result shows for a plaintext `#` value (the API returns ciphertext).
MASK = "***"


@dataclass
class LocalTreeSink(LocalRowsMixin):
    """Reads and writes configurations in the production tree of a code-first sync dir.

    A config is found through its manifest entry (production) or, for a
    config this change created, its ``local:<path>`` id -- never by a file
    that happens to carry the id. The caller holds the sync directory lock
    for the whole command (:func:`choose_sink`), so a read-modify-write
    cannot interleave with another kbagent run in the tree.
    """

    tree: CodeFirstTree
    repo: Path
    change: git_change.OpenChange | None
    files_changed: list[str] = field(default_factory=list)

    @property
    def tree_dir(self) -> Path:
        return self.tree.root / branch_tree_path(self.tree.manifest, None)

    # ---- the client interface the governed services use -------------

    def get_config_detail(
        self, component_id: str, config_id: str, branch_id: int | None = None
    ) -> dict[str, Any]:
        config_dir = self._config_dir(component_id, config_id)
        return self._detail(component_id, config_dir, self._read(config_dir))

    def list_component_configs(
        self, component_id: str, branch_id: int | None = None
    ) -> list[dict[str, Any]]:
        return [
            self._detail(component_id, config_dir, self._read(config_dir))
            for config_dir in self._config_dirs(component_id)
        ]

    def update_config(
        self,
        component_id: str,
        config_id: str,
        name: str | None = None,
        configuration: dict[str, Any] | None = None,
        description: str | None = None,
        change_description: str = "",
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Write the config's local files; the result masks plaintext secrets."""
        config_dir = self._config_dir(component_id, config_id)
        existing = self._read(config_dir)
        current = self._detail(component_id, config_dir, existing)
        body = {
            "name": current["name"] if name is None else name,
            "description": current["description"] if description is None else description,
            "configuration": current["configuration"] if configuration is None else configuration,
            "isDisabled": current["isDisabled"],
        }
        local = api_config_to_local(component_id, body, str(current["id"]))
        # Keep the footer as it is: the config id (none for a config this
        # change created) and the adopt baseline (#792 E).
        local["_keboola"] = existing.get("_keboola") or local["_keboola"]
        self._write(component_id, config_dir, local, config_id=str(current["id"]))
        return _masked(self._detail(component_id, config_dir, self._read(config_dir)))

    def create_config(
        self,
        component_id: str,
        name: str,
        configuration: dict[str, Any],
        description: str = "",
        branch_id: int | None = None,
    ) -> dict[str, Any]:
        """Scaffold a new config directory with no id; ``sync push`` creates it.

        The directory is named like ``sync pull`` names it, under the
        ``other`` component type (schedules); a taken name gets ``-2``, ``-3``.
        """
        base = config_path(self.tree.manifest.naming.config, "other", component_id, name)
        rel = base
        suffix = 2
        while (self.tree_dir / rel).exists():
            rel = f"{base}-{suffix}"
            suffix += 1
        config_dir = self.tree_dir / rel
        body = {"name": name, "description": description, "configuration": configuration}
        local = api_config_to_local(component_id, body, "")
        local["_keboola"] = {"component_id": component_id}
        self._write(component_id, config_dir, local, config_id="")
        return _masked(self._detail(component_id, config_dir, self._read(config_dir)))

    # ---- helpers -------------------------------------------------------

    def _rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.tree_dir).as_posix()
        except ValueError:
            return path.as_posix()

    def _read(self, config_dir: Path) -> dict[str, Any]:
        path = config_dir / CONFIG_FILENAME
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise KeboolaApiError(
                message=f"Cannot read {path}: {exc}",
                status_code=0,
                error_code=ErrorCode.SYNC_LOCAL_FILE_INVALID,
                details={"path": str(path)},
            ) from exc
        if not isinstance(data, dict):
            raise KeboolaApiError(
                message=f"{path} is not a mapping.",
                status_code=0,
                error_code=ErrorCode.SYNC_LOCAL_FILE_INVALID,
                details={"path": str(path)},
            )
        return data

    def _read_or_none(self, config_dir: Path) -> dict[str, Any] | None:
        try:
            return self._read(config_dir)
        except KeboolaApiError:
            return None  # `sync diff` reports a broken file; discovery skips it

    def _detail(self, component_id: str, config_dir: Path, data: dict[str, Any]) -> dict[str, Any]:
        """The API-shaped config (``id``, ``name``, ``description``, ``configuration``)."""
        merged = merge_code_files(component_id, copy.deepcopy(data), config_dir)
        name, description, configuration = local_config_to_api(merged)
        config_id = str((data.get("_keboola") or {}).get("config_id") or "")
        return {
            "id": config_id or f"{LOCAL_ID_PREFIX}{self._rel(config_dir)}",
            "name": name,
            "description": description,
            "configuration": configuration,
            "isDisabled": bool(merged.get("is_disabled")),
            "path": self._rel(config_dir),
        }

    def _tracked(self) -> list[ManifestConfiguration]:
        """The manifest entries of the production tree."""
        manifest = self.tree.manifest
        return [c for c in manifest.configurations if same_branch(manifest, c.branch_id, None)]

    def _config_dirs(self, component_id: str) -> list[Path]:
        """Every config of *component_id*: tracked ones, then the ones this change created.

        A config this change created is a ``_config.yml`` with the component
        and no config id that sits under no other config directory (a file
        under one is a row). The tree is walked once; the manifest's branch is
        resolved once (``sync pull`` of a git-branching tree writes
        ``branchId: 0``, which a per-entry lookup warns about every time).
        """
        tracked = {self.tree_dir / c.path for c in self._tracked()}
        dirs = [self.tree_dir / c.path for c in self._tracked() if c.component_id == component_id]
        if self.tree_dir.is_dir():
            for config_file in sorted(self.tree_dir.rglob(CONFIG_FILENAME)):
                config_dir = config_file.parent
                if config_dir == self.tree_dir or config_dir in tracked:
                    continue
                if self._inside_another_config(config_dir):
                    continue
                data = self._read_or_none(config_dir)
                footer = (data or {}).get("_keboola") or {}
                if footer.get("component_id") == component_id and not footer.get("config_id"):
                    dirs.append(config_dir)
        return [d for d in dirs if (d / CONFIG_FILENAME).is_file()]

    def _inside_another_config(self, config_dir: Path) -> bool:
        parent = config_dir.parent
        while parent != self.tree_dir and self.tree_dir in parent.parents:
            if (parent / CONFIG_FILENAME).is_file():
                return True
            parent = parent.parent
        return False

    def _config_dir(self, component_id: str, config_id: str) -> Path:
        candidate: Path | None = None
        if config_id.startswith(LOCAL_ID_PREFIX):
            rel = config_id[len(LOCAL_ID_PREFIX) :]
            resolved = (self.tree_dir / rel).resolve()
            if resolved.is_relative_to(self.tree_dir.resolve()):
                candidate = self.tree_dir / rel
        else:
            entry = next(
                (
                    c
                    for c in self._tracked()
                    if c.component_id == component_id and str(c.id) == str(config_id)
                ),
                None,
            )
            candidate = self.tree_dir / entry.path if entry is not None else None
        if candidate is not None and (candidate / CONFIG_FILENAME).is_file():
            return candidate
        raise KeboolaApiError(
            message=(
                f"Configuration '{config_id}' of {component_id} is not tracked in the "
                f"code-first tree {self.tree_dir}, so this change cannot edit it. If an open "
                "Drift PR brings it, merge that PR first; else run 'kbagent sync pull' on the "
                "base branch. Or check the id."
            ),
            status_code=404,
            error_code=ErrorCode.NOT_FOUND,
        )

    def _write(
        self, component_id: str, config_dir: Path, local: dict[str, Any], *, config_id: str
    ) -> None:
        """Write ``_config.yml`` and its companions; record every file whose bytes changed.

        An existing ``pyproject.toml`` whose dependencies did not change keeps
        every other setting (``requires-python``, ``[tool.*]``): only its name
        and id are pointed at the config, as `sync pull` does.
        """
        name = str(local.get("name") or "")
        companions = render_code_files(component_id, local)  # strips them from `local`
        desired = {CONFIG_FILENAME: dump_config_yaml(local), **companions}
        config_dir.mkdir(parents=True, exist_ok=True)
        pyproject = config_dir / PYPROJECT_FILENAME
        if PYPROJECT_FILENAME in desired and pyproject.is_file():
            current = pyproject.read_text(encoding="utf-8")
            if declared_dependencies(current) == declared_dependencies(desired[PYPROJECT_FILENAME]):
                del desired[PYPROJECT_FILENAME]
                refresh_pyproject(component_id, config_dir, name=name, config_id=config_id)
                if pyproject.read_text(encoding="utf-8") != current:
                    self._record(pyproject)
        for filename in owned_companions(component_id):
            stale = config_dir / filename
            if filename not in desired and filename != PYPROJECT_FILENAME and stale.is_file():
                stale.unlink()
                self._record(stale)
        for filename, content in desired.items():
            path = config_dir / filename
            if path.is_file() and path.read_bytes() == content.encode("utf-8"):
                continue
            path.write_text(content, encoding="utf-8", newline="")
            self._record(path)

    def _record(self, path: Path) -> None:
        try:
            rel = path.resolve().relative_to(self.repo).as_posix()
        except ValueError:
            rel = path.as_posix()
        if rel not in self.files_changed:
            self.files_changed.append(rel)


def _masked(detail: dict[str, Any]) -> dict[str, Any]:
    """*detail* with every plaintext ``#`` value replaced, as the API never returns one."""

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                key: MASK
                if isinstance(key, str)
                and key.startswith("#")
                and not (isinstance(value, str) and value.startswith("KBC::"))
                and not isinstance(value, dict | list)
                else walk(value)
                for key, value in node.items()
            }
        if isinstance(node, list):
            return [walk(item) for item in node]
        return node

    return walk(detail)


@dataclass
class SinkChoice:
    """The sink of one governed command and what the result must say about it.

    :meth:`close` releases the sync directory lock a local sink holds.
    """

    sink: Any
    local: LocalTreeSink | None = None
    break_glass: dict[str, Any] | None = None
    not_governed: dict[str, Any] | None = None
    # The project marker could not be read (#1065 W17): the write went on.
    marker_unknown: str | None = None
    _hold: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)

    def close(self) -> None:
        """Release the lock; for a ``--direct`` write, log it with its outcome.

        Called from the service's ``finally``: an exception on its way out is
        the failed write (``outcome`` = its error code), none means ``ok``.
        The log line is written AFTER the API call, so a refused or failed
        write is recorded as such, never as done.
        """
        self._hold.close()
        glass = self.break_glass
        if glass is None or glass.get("logged") or not glass.get("root"):
            return  # no tree outside it (#1065 W17): the write comes back as drift
        failure = sys.exc_info()[1]
        outcome = "ok"
        if failure is not None:
            outcome = str(getattr(failure, "error_code", "") or type(failure).__name__)
        append_break_glass(
            Path(glass["root"]),
            command=glass["command"],
            reason=glass["reason"],
            user=glass["user"],
            outcome=outcome,
        )
        glass["logged"] = True
        glass["outcome"] = outcome

    def annotate(self, result: dict[str, Any]) -> dict[str, Any]:
        """Add the code-first keys to *result*; a remote write outside a tree gets none."""
        if self.local is not None:
            change = self.local.change
            count = len(self.local.files_changed)
            title = change.title if change else ""
            result["sink"] = "local"
            result["production_unchanged"] = True
            result["change"] = {"title": title, "branch": change.branch} if change else None
            result["files_changed"] = list(self.local.files_changed)
            result["message"] = (
                f"production unchanged; {count} file(s) changed in change '{title}'"
                if change
                else "production unchanged; dry run read the code-first tree"
            )
        elif self.break_glass is not None:
            result["break_glass"] = {
                key: value
                for key, value in self.break_glass.items()
                if key in ("reason", "log", "user", "command", "outcome", "repo")
            }
        elif self.not_governed is not None:
            result["not_governed"] = self.not_governed
        if self.marker_unknown is not None:
            result["code_first_marker_unknown"] = self.marker_unknown
        return result


def close_sink(choice: SinkChoice | None) -> None:
    """Release *choice* when a service got one (a ``finally`` helper)."""
    if choice is not None:
        choice.close()


def _is_production(tree: CodeFirstTree, branch_id: int | None) -> bool:
    return branch_id in (None, 0) or is_production(tree.manifest, branch_id)


def _same_project(service: BaseService, alias: str, tree: CodeFirstTree) -> bool:
    project = service.resolve_projects([alias])[alias]
    matches = tree_matches_project(tree, project)
    if matches is None:  # no stored project id: ask the token
        with service._client_factory(project.stack_url, project.token) as client:
            matches = client.verify_token().project_id == tree.manifest.project.id
    return matches


def choose_sink(
    service: BaseService,
    alias: str,
    client: Any,
    branch_id: int | None,
    *,
    command: str,
    direct_reason: str | None = None,
    dry_run: bool = False,
    start: Path | None = None,
) -> SinkChoice:
    """Pick the sink of a governed command (see the module docstring).

    The caller must :func:`close_sink` the result (it holds the sync
    directory lock while a local sink reads and writes).

    Raises:
        KeboolaApiError: ``USAGE_ERROR`` when the tree is code-first but no
            change is open (base branch, detached HEAD, a plain branch), or
            ``--direct`` came without a reason.
    """
    if direct_reason is not None and not direct_reason.strip():
        raise KeboolaApiError(
            message="--direct needs --reason TEXT: say why this write skips review.",
            status_code=400,
            error_code=ErrorCode.USAGE_ERROR,
        )
    cli = is_cli_invocation()
    if not cli and not is_serve_request():
        # An SDK caller (or a service called directly) is not governed: the API.
        return SinkChoice(sink=client)
    where = (start or current_dir()) if cli else None
    tree = cached_code_first_tree(where) if where is not None else None
    if tree is None or not _same_project(service, alias, tree):
        # Outside the project's code-first tree (or a `kbagent serve` route):
        # the project marker decides (#1065 W17).
        return outside_tree_choice(
            service,
            alias,
            client,
            branch_id,
            command=command,
            direct_reason=direct_reason,
            dry_run=dry_run,
            cli=cli,
        )
    if not _is_production(tree, branch_id):
        # A dev-branch write is not reviewed either: say so (NOT_GOVERNED).
        return SinkChoice(
            sink=client,
            not_governed={"directory": str(tree.root), "branch_id": branch_id},
        )
    repo = git_change.toplevel(tree.root)
    if direct_reason is not None:
        if dry_run:  # a preview writes nothing, so nothing is logged
            return SinkChoice(sink=client)
        # Logged by SinkChoice.close, after the write, with its outcome.
        return SinkChoice(
            sink=client,
            break_glass={
                "reason": direct_reason.strip(),
                "log": str(break_glass_log(tree.root)),
                "root": str(tree.root),
                "user": git_change.user_name(repo),
                "command": command,
            },
        )
    change = git_change.open_change(repo)
    if change is None and not dry_run:
        raise KeboolaApiError(
            message=(
                f"{tree.root} is a code-first tree: '{command}' writes the files of an "
                "open change, and none is open here. Create one with "
                "'kbagent change create \"<title>\"', or pass --direct --reason TEXT to "
                "write to production without review."
            ),
            status_code=400,
            error_code=ErrorCode.USAGE_ERROR,
            details={"directory": str(tree.root)},
        )
    local = LocalTreeSink(tree=tree, repo=repo, change=change)
    choice = SinkChoice(sink=local, local=local)
    if not dry_run:  # a read (dry run, `transformation show`) needs no lock
        choice._hold.enter_context(sync_dir_lock(tree.root, outside=REFUSE))
    return choice
