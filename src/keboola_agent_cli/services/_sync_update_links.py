"""Resolve same-tree links before the conditional PUT of an existing config."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..errors import ErrorCode, KeboolaApiError
from ._sync_bindings import _repoint_shared_code, remap_run_targets_in_place
from ._sync_link_pending import (
    LinkMaps,
    build_link_maps,
    planned_row_refs,
    read_target,
    target_entries,
)
from ._sync_link_recovery import resolve_links
from ._sync_local_snapshot import CapturedInput
from ._sync_models import (
    AMBIGUOUS_CONFIG_PLACEHOLDER_KEY,
    RUN_TARGET_COMPONENTS,
    VARIABLES_COMPONENT_ID,
    TargetCache,
)
from ._sync_promote_remap import _references

if TYPE_CHECKING:
    from ._sync_push_rows import RowPhase


@dataclass
class RowBatches:
    """Keep each parent's rows together behind its own version check."""

    before_updates: list[dict[str, Any]] = field(default_factory=list)
    after_updates: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def split(cls, configs: list[dict[str, Any]], rows: list[dict[str, Any]]) -> RowBatches:
        # Only bring forward groups with creates. A modified parent must
        # first pass its conditional PUT, even if another config needs a row.
        modified = {
            (c["component_id"], c["config_id"]) for c in configs if c["change_type"] == "modified"
        }
        early = {
            (r["component_id"], r.get("parent_config_id") or r.get("parent_path"))
            for r in rows
            if r["change_type"] == "added"
        } - modified
        batches = cls()
        for row in rows:
            key = (row["component_id"], row.get("parent_config_id") or row.get("parent_path"))
            if key in early:
                batches.before_updates.append(row)
            else:
                batches.after_updates.append(row)
        return batches


@dataclass
class UpdateLinks:
    """One push's claims, including durable created_from_id mappings for retries."""

    maps: LinkMaps
    ambiguous: set[tuple[str, str]] = field(default_factory=set)
    cache: TargetCache = field(default_factory=TargetCache)

    @classmethod
    def from_phase(cls, phase: RowPhase, row_changes: list[dict[str, Any]]) -> UpdateLinks:
        ledger = phase.ledger
        ambiguous = {
            (entry.component_id, placeholder)
            for entry in target_entries(phase.manifest, phase.branch_id)
            if (placeholder := entry.metadata.get(AMBIGUOUS_CONFIG_PLACEHOLDER_KEY))
        }
        ambiguous.update(
            (component, warning["placeholder"])
            for (component, _), warning in ledger.ambiguous.items()
        )
        return cls(
            build_link_maps(
                phase.manifest,
                phase.branch_id,
                created_id_map=ledger.created_id_map,
                created_row_id_map=phase.created_row_id_map,
                source_dir=phase.target.project_root / phase.target.branch_path,
                uncreated_claims=ledger.uncreated_claims(),
                planned_rows=planned_row_refs(row_changes),
            ),
            ambiguous=ambiguous,
        )

    def _selected(
        self, client: Any, branch_id: int | None, component: str, extra: dict[str, Any]
    ) -> LinkMaps:
        """Limit recovery to claimed references. A live id wins over a placeholder."""
        selected = LinkMaps(planned_rows=self.maps.planned_rows)
        for key, rows in _references(component, extra):
            target = self.maps.configs.get(key)
            if target or key in self.maps.uncreated or key in self.ambiguous:
                read = read_target(client, self.cache, *key, branch_id)
                if read.rows is not None:
                    continue
                if key in self.ambiguous:
                    raise KeboolaApiError(
                        message=f"Multiple configurations claimed {key[0]}/{key[1]}. Set the link to the intended configuration's real ID.",
                        error_code=ErrorCode.LINK_UNRESOLVED,
                    )
                if not read.gone or not target or key in self.maps.uncreated:
                    raise KeboolaApiError(
                        message=f"Cannot resolve {key[0]}/{key[1]} yet. Retry sync push after the target is created.",
                        error_code=ErrorCode.LINK_UNRESOLVED,
                    )
                selected.configs[key] = target
            elif not any(
                (key[1], row) in self.maps.rows or (key[1], row) in self.maps.planned_rows
                for row in rows
            ):
                continue
            parent = (key[0], target or key[1])
            if parent[1] in self.maps.created_ids:
                selected.target_rows[parent] = self.maps.target_rows.get(parent, set())
            else:
                live = read_target(client, self.cache, *parent, branch_id)
                if live.rows is None:
                    raise KeboolaApiError(
                        message=f"Linked config {parent[0]}/{parent[1]} {live.message}",
                        error_code=ErrorCode.LINK_UNRESOLVED,
                    )
                selected.target_rows[parent] = live.rows
                for row in rows:
                    mapped = self.maps.rows.get((parent[1], row))
                    if row not in live.rows and mapped and mapped not in live.rows:
                        raise KeboolaApiError(
                            message=f"Linked row {row} is missing under {parent[0]}/{parent[1]}.",
                            error_code=ErrorCode.LINK_UNRESOLVED,
                        )
            for row in rows:
                mapping = (parent[1], row)
                if mapping in self.maps.rows:
                    selected.rows[mapping] = self.maps.rows[mapping]
        return selected

    def resolve(
        self, client: Any, branch_id: int | None, component: str, captured: CapturedInput
    ) -> dict[str, str]:
        """Rewrite both snapshots in memory. Only settle files after a successful PUT."""
        extra = captured.data.get("_configuration_extra")
        if not isinstance(extra, dict):
            return {}
        maps = self._selected(client, branch_id, component, extra)
        if not maps.target_rows:
            return {}
        if component in RUN_TARGET_COMPONENTS:
            result = remap_run_targets_in_place(
                component,
                extra,
                maps.configs,
                maps.rows,
                target_rows=maps.target_rows,
                planned_rows=maps.planned_rows,
            )
            if result.pending:
                raise KeboolaApiError(
                    message=" ".join(result.unmapped_rows), error_code=ErrorCode.LINK_UNRESOLVED
                )
            captured.merged["_configuration_extra"] = copy.deepcopy(extra)
            return {}

        links = resolve_links(extra, maps)
        if links.pending:
            raise KeboolaApiError(
                message=" ".join(links.unresolved), error_code=ErrorCode.LINK_UNRESOLVED
            )
        if links.variables_id and not extra.get("variables_values_id"):
            rows = maps.target_rows[(VARIABLES_COMPONENT_ID, links.variables_id)]
            if len(rows) == 1:
                links.variables_values_id = next(iter(rows))
        for data in (captured.data, captured.merged):
            local = data["_configuration_extra"]
            if links.variables_id:
                local["variables_id"] = links.variables_id
            if links.variables_values_id:
                local["variables_values_id"] = links.variables_values_id
            if links.shared_code:
                _repoint_shared_code(data, links.shared_code)
        return links.shared_code.row_id_map if links.shared_code else {}
