"""Public service facade for generational sailing garbage collection and dangling checks."""

from __future__ import annotations

from ..deck_dual_segments.service import DeckDualSegmentsService
from ..strait_epoch_table.service import StraitEpochTableService
from .contracts import DanglingSlotCheck, GcSweepReport
from .sailing_gc import build_gc_sweep_plan, execute_gc_sweep, verify_zero_dangling_slots


class StaleSailingGcService:
    """Sweeps halted and expired sailings while guaranteeing zero dangling active slots."""

    def __init__(
        self,
        epoch_service: StraitEpochTableService,
        segment_service: DeckDualSegmentsService,
    ) -> None:
        self._epoch_service = epoch_service
        self._segment_service = segment_service
        self._expired_sailings: set[str] = set()

    def sweep(self, watermark_utc: str) -> GcSweepReport:
        """Sweep expired sailings at watermark_utc and tombstone them on active snapshot if needed."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer")
        active_snap = self._segment_service.active_snapshot()
        all_snaps = self._segment_service.all_snapshots()
        halted = frozenset(ptr.halted_sailings)
        plan = build_gc_sweep_plan(watermark_utc, active_snap, all_snaps, halted)
        if plan.expired_sailings:
            self._expired_sailings.update(plan.expired_sailings)
            active_snap = self._segment_service.apply_tombstones_on_rollback(
                active_snap.epoch_id,
                frozenset(plan.expired_sailings),
            )
            all_snaps = self._segment_service.all_snapshots()
        return execute_gc_sweep(plan, active_snap, all_snaps)

    def preview_sweep(self, watermark_utc: str) -> dict[str, object]:
        """Return non-destructive preview of expired sailings and retired epochs."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer")
        active_snap = self._segment_service.active_snapshot()
        all_snaps = self._segment_service.all_snapshots()
        plan = build_gc_sweep_plan(watermark_utc, active_snap, all_snaps, frozenset(ptr.halted_sailings))
        return {
            "watermark_utc": plan.watermark_utc,
            "active_epoch_id": plan.active_epoch_id,
            "expired_sailings": list(plan.expired_sailings),
            "halted_sailings": list(plan.halted_sailings),
            "retired_epochs": list(plan.retired_epochs),
        }

    def check_dangling(self) -> DanglingSlotCheck:
        """Check current active snapshot against known halted and expired sailings."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer")
        active_snap = self._segment_service.active_snapshot()
        return verify_zero_dangling_slots(
            active_snapshot=active_snap,
            halted_sailings=frozenset(ptr.halted_sailings),
            expired_sailings=frozenset(self._expired_sailings),
        )

    @property
    def expired_sailings(self) -> frozenset[str]:
        return frozenset(self._expired_sailings)
