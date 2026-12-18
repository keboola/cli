"""Shared dataclasses + component-id constants for the sync service.

Extracted from ``sync_service.py`` (which had grown to ~4000 lines, far past the
1500-LOC ceiling) so the binding helpers in ``_sync_bindings.py`` can import them
without a circular import. ``sync_service`` re-exports the names that external
callers/tests rely on (e.g. ``CreatedConfig``), so the public surface is
unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ErrorCode
from ..sync.manifest import ManifestConfiguration

# Sibling component that backs a transformation's variable links. A
# transformation references it via ``configuration.variables_id`` (the config)
# and ``configuration.variables_values_id`` (a row id).
VARIABLES_COMPONENT_ID = "keboola.variables"

# Conditional-flow component. A flow runs other configs via
# ``configuration.tasks[].task.configId`` (job-type tasks); the Phase-D backfill
# remaps those ids placeholder/source -> ULID after a fresh create (e.g. clone).
FLOW_COMPONENT_ID = "keboola.flow"

# Legacy flow component. Its tasks carry ``task.componentId`` + ``task.configId``
# like a flow's, but no ``task.type``.
ORCHESTRATOR_COMPONENT_ID = "keboola.orchestrator"

# A schedule runs ``configuration.target.componentId`` /
# ``configuration.target.configurationId``.
SCHEDULER_COMPONENT_ID = "keboola.scheduler"

# The configs whose job is to run another config (Phase D).
RUN_TARGET_COMPONENTS = frozenset(
    {FLOW_COMPONENT_ID, ORCHESTRATOR_COMPONENT_ID, SCHEDULER_COMPONENT_ID}
)

# Sibling component that backs a transformation's shared-code links. A
# transformation references it via ``configuration.shared_code_id`` (the
# config) and ``configuration.shared_code_row_ids`` (row ids), and its scripts
# use each row as a ``{{<row id>}}`` placeholder.
SHARED_CODE_COMPONENT_ID = "keboola.shared-code"

# Manifest metadata of a promote write (``push --branch DEV`` reading main/)
# whose references may still name source ids on the target: the list of those
# source references, cleared once every one maps to a target id (D24, D30).
REBIND_PENDING_KEY = "rebind_pending"
# Row metadata: the source row a promote push created this row from (D24).
PROMOTED_ROW_KEY = "promoted_from_id"
# Config metadata: the source config a promoted entry stands for, kept when a
# pull of its branch moves the entry's files into that branch's own tree (its
# ``promoted_from`` then no longer applies) -- what a pending rebind needs.
PROMOTED_SOURCE_KEY = "promoted_source"
# Row metadata: a row a promote push created from a row file with no source id
# (authored in the source tree). Linked by path, once, when the source tree's
# own branch creates that row (risk 83).
AUTHORED_ROW_KEY = "promoted_authored"
# Config and row metadata outside the promote path: the placeholder id (a
# ``sync clone`` reference id, a scaffold's id) a push created this config or
# row from. Lets a later push map a reference still naming that id (D9).
CREATED_FROM_KEY = "created_from_id"
# A duplicated source ID is never a mapping. Remember it after create
# replaces the placeholder in the file, so retries still require a real ID.
AMBIGUOUS_CONFIG_PLACEHOLDER_KEY = "ambiguous_config_placeholder"
# Config metadata of a flow, orchestration or schedule a push created outside
# the promote path whose references may still name placeholder ids: set in its
# create checkpoint, cleared once every reference resolves (D9).
LINK_PENDING_KEY = "link_pending"
# Config metadata of a keboola.scheduler config `sync push --activate-schedules`
# wrote but has not activated yet (its activation failed, or the push stopped
# before it): the next push with the option activates it (#1065).
SCHEDULE_PENDING_KEY = "schedule_activation_pending"
# Config metadata of a config registered by its id (adopted): every row id its
# local row dirs carried then, an ambiguous one included. A row dir that later
# carries one of them alone is that row, never a new one (round 6).
ADOPTED_ROW_IDS_KEY = "adopted_row_ids"
# Config metadata: the row placeholders two or more of its new row dirs carried
# in one push. Never mapped automatically again -- a partial push must not let
# the dir that happened to fail become the row by default -- until no row file
# of the config carries the id any more (Astra).
AMBIGUOUS_ROW_PLACEHOLDERS_KEY = "ambiguous_row_placeholders"
# Config metadata: row id -> the row's last ``pull_config_hash``, for every row
# a pull removed because the remote deleted it (D7). A promote push (``push
# --branch DEV`` reading main/) then knows the source tree deleted that row: a
# target-branch row with that id is a deletion candidate -- held back without
# --force, three-way with it -- not a row nothing locally ever represented.
DELETED_ROWS_KEY = "deleted_rows"
# Branch metadata (``manifest.branches[].metadata``): the bookkeeping of the
# rows of that branch's tree whose config entries a re-targeting pull dropped
# (``sync pull --branch DEV`` drops production's entries; their files stay in
# main/). ``"{component}/{config}/{row}"`` -> ``path``, ``pull_hash``,
# ``pull_config_hash``, ``unknown_base``. The next pull of that tree judges
# such a row by it (D6): a row the remote deleted meanwhile is removed (or
# kept and reported when edited), never left behind for push to create again.
RETIRED_ROWS_KEY = "retired_rows"
# The ids of the creates a push sent and has not recorded yet (#926). In a
# branch's metadata: ``"{component}/{config dir path}"`` -> the config id. In a
# config entry's metadata: ``"{row dir path}"`` -> the row id. A record is
# written and saved BEFORE the POST, and removed with the checkpoint that
# records the created object. A push that finds one reads that id on the
# target: the object exists (the answer of the earlier POST was lost) or not.
PENDING_CREATES_KEY = "pending_creates"
# A ``retired_rows`` record that carries a ``deleted_rows`` entry (D7) of the
# dropped config, not a row file: the next pull of the tree only puts it back
# into the rebuilt entry's ``deleted_rows`` (never a detail, never a delete).
RETIRED_DELETION_KEY = "deleted"
# Config metadata of a transformation whose variables link the singleton
# fallback bound to a new config while its values row could not be resolved
# yet: ``{"<component>/<id it names>": "<config the fallback chose>"}``, so the
# push that creates the row finishes the link (Astra).
FALLBACK_LINKS_KEY = "fallback_links"


@dataclass
class WritebackResult:
    """Outcome of recording a freshly-created config in the manifest.

    ``previous_id`` is the manifest entry's id **before** the placeholder ->
    ULID overwrite (empty string when a brand-new entry was appended). The
    create pass uses it to key ``created_id_map`` so row parents and
    transformation variable links can be remapped placeholder -> ULID.
    """

    entry: ManifestConfiguration
    previous_id: str


@dataclass
class CreateOutcome:
    """A config ``push_create`` POSTed, before any local bookkeeping (D25).

    The caller records the new id in the manifest and saves it FIRST, then
    writes the local file back (``pristine_data`` + the encrypted
    ``configuration``) and stamps the baselines. ``file_config_id`` is the id
    the local file may carry: empty on the promote path (D19, D23).
    """

    result: dict[str, Any]
    pristine_data: dict[str, Any]
    configuration: dict[str, Any]
    config_dir: Path
    file_config_id: str
    # Promote path: the source references this push still creates (D30).
    pending_refs: list[list[str]] = field(default_factory=list)
    # True when an earlier push created the config (its answer was lost) and
    # this push only found it again (#926): not "created here" for the row
    # precheck (review round 1, item 2).
    recovered: bool = False


@dataclass
class CreatedConfig:
    """A config created during a single ``push`` create pass.

    Carries just enough to drive the Phase-C variable-link backfill: the
    component id, the API-assigned ULID, and the on-disk directory holding
    the (post-writeback) ``_config.yml``.
    """

    component_id: str
    config_id: str
    config_dir: Path


@dataclass
class TargetRead:
    """One linked target config as a push read it: its live row ids, or why it could not be read."""

    rows: set[str] | None
    error_code: ErrorCode | None = None
    message: str = ""
    # The target answered 404: it is known NOT to exist (a failed read proves nothing).
    gone: bool = False


@dataclass
class TargetCache:
    """The target reads of one push, shared by Phase C and Phase D (each target read once)."""

    reads: dict[tuple[str, str], TargetRead] = field(default_factory=dict)
    reported: set[tuple[str, str]] = field(default_factory=set)
    # ``(component_id, placeholder)`` this push planned for a new dir and did
    # not create (its create failed): known not to exist YET, so a link to it
    # stays pending until a later push creates it.
    uncreated_claims: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class VariableBindingResult:
    """Outcome of the Phase-C transformation-link backfill (variables + shared code).

    ``configs_rewritten`` counts the rewrites (one per variables or shared-code
    PUT) whose remote configuration + local ``_configuration_extra`` were
    rebound to ULIDs (drives the manifest-dirty flag). ``shared_code_links``
    counts the transformations whose shared-code link was re-pointed.
    ``errors`` accumulates unresolved links and failed PUTs so the push
    envelope surfaces them instead of leaving a broken link silently.
    ``warnings`` carries non-fatal baseline-stamping notices (issue #686).
    """

    # The ``link_pending`` flag of a transformation changed (Devin 4400588270).
    pending_changed: bool = False
    # The push's target reads, handed on to Phase D (#929 D32).
    targets: TargetCache = field(default_factory=TargetCache)
    errors: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    configs_rewritten: int = 0
    shared_code_links: int = 0


@dataclass
class FlowBindingResult:
    """Outcome of the Phase-D backfill (#426, CLI-24).

    Phase D remaps the configs that flows, legacy orchestrations and schedules
    run. ``configs_rewritten`` counts the configs whose task / target ids were
    remapped to ULIDs (drives the manifest-dirty flag). The other counters are
    the references rewritten per kind: flow task ``configId``s, orchestrator
    task ``configId``s, schedule targets, and task ``configRowIds`` entries.
    ``errors`` accumulates unmappable row ids and failed PUTs so the push
    envelope surfaces them. ``warnings`` carries non-fatal baseline-stamping
    notices (issue #686).
    """

    errors: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    configs_rewritten: int = 0
    flow_tasks: int = 0
    orchestrator_tasks: int = 0
    schedule_targets: int = 0
    config_row_ids: int = 0
    # ``link_pending`` was set or cleared on an entry (D9): the manifest changed.
    pending_changed: bool = False

    def push_fields(self, shared_code_links: int) -> dict[str, Any]:
        """Return the push-result keys for the link remaps of Phase C and D.

        ``flow_task_remaps`` keeps its meaning from before CLI-24 (flow task
        ``configId``s only). ``link_remaps`` has one count per kind. Both are
        left out when nothing was remapped.
        """
        link_remaps = {
            "flow_tasks": self.flow_tasks,
            "orchestrator_tasks": self.orchestrator_tasks,
            "schedule_targets": self.schedule_targets,
            "shared_code": shared_code_links,
            "config_row_ids": self.config_row_ids,
        }
        fields: dict[str, Any] = {}
        if self.flow_tasks:
            fields["flow_task_remaps"] = self.flow_tasks
        if any(link_remaps.values()):
            fields["link_remaps"] = link_remaps
        return fields


@dataclass
class LocalConfigHashes:
    """Hashes describing a config dir's on-disk state after a push.

    ``file_hash`` is the ``_config.yml`` content hash, ``cfg_hash`` the
    normalized config hash (see :func:`config_hash`), and ``extra_hashes``
    maps each extracted code/companion file to its hash. Stored on the
    manifest entry so the next ``sync diff`` recognises local == remote.
    ``disabled`` says the ``_config.yml`` explicitly disables the config (the
    ``pulled_disabled`` record, see ``_sync_disabled``).
    """

    file_hash: str
    cfg_hash: str
    extra_hashes: dict[str, str] = field(default_factory=dict)
    disabled: bool = False
