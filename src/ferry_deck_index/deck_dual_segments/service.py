"""Public service facade managing epoch-bound dual-mode Ro-Ro deck segments."""

from __future__ import annotations

from dataclasses import replace

from ..strait_epoch_table.service import StraitEpochTableService
from ..voyage_delta_feeder.contracts import DeckSlotDelta
from .contracts import DualSegmentSnapshot, SegmentBuildReport
from .dual_index import compile_dual_segment, filter_doc_ids_dual_mode


class DeckDualSegmentsService:
    """Maintains generational dual-mode index snapshots synced with StraitEpochTableService."""

    def __init__(self, epoch_service: StraitEpochTableService) -> None:
        self._epoch_service = epoch_service
        self._snapshots: dict[str, DualSegmentSnapshot] = {}
        self._active_cache_key: tuple[str, str] = ("", "")
        self._invalidations = 0

    def stage_and_publish_epoch(
        self,
        epoch_id: str,
        effective_from: str,
        effective_until: str,
        slots: list[DeckSlotDelta],
        halted_sailings: frozenset[str] = frozenset(),
        expected_epoch: str | None = None,
    ) -> SegmentBuildReport:
        """Compile dual segment, switch WAL epoch atomically, and register active snapshot."""
        snapshot = compile_dual_segment(epoch_id=epoch_id, slots=slots, halted_sailings=halted_sailings)
        transition = self._epoch_service.advance_epoch(
            epoch_id=epoch_id,
            effective_from=effective_from,
            effective_until=effective_until,
            segment_digest=snapshot.segment_digest,
            halted_sailings=tuple(sorted(halted_sailings)),
            expected_epoch=expected_epoch,
        )
        self._snapshots[epoch_id] = snapshot
        new_key = (transition.active_epoch.epoch_id, transition.active_epoch.config_hash)
        if self._active_cache_key != ("", "") and new_key != self._active_cache_key:
            self._invalidations += 1
        self._active_cache_key = new_key
        return SegmentBuildReport(
            epoch_id=epoch_id,
            segment_digest=snapshot.segment_digest,
            doc_count=len(snapshot.postings_by_doc),
            active_berths=snapshot.active_berth_sum(),
            tombstoned_count=len(snapshot.tombstoned_sailings),
            cache_invalidations=self._invalidations,
        )

    def apply_tombstones_on_rollback(self, target_epoch_id: str, halted_sailings: frozenset[str]) -> DualSegmentSnapshot:
        """Apply typhoon halt tombstones onto a rolled-back epoch snapshot."""
        snap = self._snapshots.get(target_epoch_id)
        if snap is None:
            raise KeyError(f"Snapshot missing for rollback target epoch: {target_epoch_id}")
        merged_halts = snap.tombstoned_sailings | halted_sailings
        updated = replace(snap, tombstoned_sailings=merged_halts)
        self._snapshots[target_epoch_id] = updated
        self._invalidations += 1
        self._active_cache_key = self._epoch_service.active_key()
        return updated

    def active_snapshot(self) -> DualSegmentSnapshot:
        """Return active DualSegmentSnapshot matching current WAL epoch pointer."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer in WAL ring")
        key = (ptr.epoch_id, ptr.config_hash)
        if key != self._active_cache_key:
            if self._active_cache_key != ("", ""):
                self._invalidations += 1
            self._active_cache_key = key
        snap = self._snapshots.get(ptr.epoch_id)
        if snap is None:
            raise RuntimeError(f"Segment snapshot not materialized for epoch {ptr.epoch_id}")
        merged_tombstones = snap.tombstoned_sailings | frozenset(ptr.halted_sailings)
        if merged_tombstones != snap.tombstoned_sailings:
            snap = replace(snap, tombstoned_sailings=merged_tombstones)
            self._snapshots[ptr.epoch_id] = snap
        return snap

    def snapshot_for_epoch(self, epoch_id: str) -> DualSegmentSnapshot | None:
        return self._snapshots.get(epoch_id)

    def ensure_snapshot_for_epoch(
        self,
        epoch_id: str,
        slots: list[DeckSlotDelta],
        halted_sailings: frozenset[str] = frozenset(),
    ) -> DualSegmentSnapshot:
        """Materialize snapshot in memory for an already-persisted WAL epoch."""
        existing = self._snapshots.get(epoch_id)
        if existing is not None:
            return existing
        snap = compile_dual_segment(epoch_id=epoch_id, slots=slots, halted_sailings=halted_sailings)
        self._snapshots[epoch_id] = snap
        return snap

    def all_snapshots(self) -> dict[str, DualSegmentSnapshot]:
        return dict(self._snapshots)

    def query_doc_ids(
        self,
        route_code: str,
        deck_zone: str | None,
        req_axle_t: float,
        req_height_m: float,
        require_reefer: bool,
        require_hazmat: bool,
    ) -> tuple[DualSegmentSnapshot, list[int]]:
        """Execute dual-mode inverted + numeric filter on currently active epoch snapshot."""
        snap = self.active_snapshot()
        doc_ids = filter_doc_ids_dual_mode(
            snap,
            route_code=route_code,
            deck_zone=deck_zone,
            req_axle_t=req_axle_t,
            req_height_m=req_height_m,
            require_reefer=require_reefer,
            require_hazmat=require_hazmat,
        )
        return snap, doc_ids

    @property
    def invalidation_count(self) -> int:
        return self._invalidations
