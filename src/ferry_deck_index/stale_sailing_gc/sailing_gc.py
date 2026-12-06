"""Half-open departure watermark GC and zero-dangling berth verifier."""

from __future__ import annotations

from ..core.strait_sqlite import parse_utc_ts
from ..deck_dual_segments.contracts import DualSegmentSnapshot
from .contracts import DanglingSlotCheck, GcSweepPlan, GcSweepReport


def verify_zero_dangling_slots(
    active_snapshot: DualSegmentSnapshot,
    halted_sailings: frozenset[str],
    expired_sailings: frozenset[str] = frozenset(),
) -> DanglingSlotCheck:
    """Assert no halted or expired sailing remains exposed as active searchable berths."""
    active_docs = [
        p for p in active_snapshot.postings_by_doc if p.sailing_id not in active_snapshot.tombstoned_sailings
    ]
    forbidden = halted_sailings | expired_sailings
    leaked = [p for p in active_docs if p.sailing_id in forbidden]
    dangling_ids = tuple(sorted({p.sailing_id for p in leaked}))
    dangling_berths = sum(p.berth_free for p in leaked)
    return DanglingSlotCheck(
        active_epoch_id=active_snapshot.epoch_id,
        dangling_sailings=dangling_ids,
        dangling_berths=dangling_berths,
        zero_dangling=(len(dangling_ids) == 0 and dangling_berths == 0),
    )


def build_gc_sweep_plan(
    watermark_utc: str,
    active_snapshot: DualSegmentSnapshot,
    all_snapshots: dict[str, DualSegmentSnapshot],
    halted_sailings: frozenset[str],
) -> GcSweepPlan:
    """Identify sailings expired under half-open [board_start, depart_end) and retired epochs."""
    wm = parse_utc_ts(watermark_utc)
    expired: set[str] = set()
    for snap in all_snapshots.values():
        for posting in snap.postings_by_doc:
            if parse_utc_ts(posting.depart_end) <= wm:
                expired.add(posting.sailing_id)

    retired = tuple(sorted(eid for eid in all_snapshots if eid != active_snapshot.epoch_id))
    return GcSweepPlan(
        watermark_utc=wm.isoformat(),
        active_epoch_id=active_snapshot.epoch_id,
        expired_sailings=tuple(sorted(expired)),
        halted_sailings=tuple(sorted(halted_sailings)),
        retired_epochs=retired,
    )


def execute_gc_sweep(
    plan: GcSweepPlan,
    active_snapshot: DualSegmentSnapshot,
    all_snapshots: dict[str, DualSegmentSnapshot],
) -> GcSweepReport:
    """Compute swept sailing/berth counts with zero-division safe ratio and dangling audit."""
    swept_target = set(plan.expired_sailings) | set(plan.halted_sailings)
    seen_slots: set[tuple[str, str]] = set()
    swept_berths = 0
    total_berths = 0
    for snap in all_snapshots.values():
        for p in snap.postings_by_doc:
            if p.slot_key in seen_slots:
                continue
            seen_slots.add(p.slot_key)
            total_berths += p.berth_free
            if p.sailing_id in swept_target:
                swept_berths += p.berth_free

    # Empty-safe ratio computation
    sweep_ratio = (swept_berths / total_berths) if total_berths > 0 else 0.0
    dangling = verify_zero_dangling_slots(
        active_snapshot=active_snapshot,
        halted_sailings=frozenset(plan.halted_sailings),
        expired_sailings=frozenset(plan.expired_sailings),
    )
    notes: list[str] = []
    if total_berths == 0:
        notes.append("EMPTY_SEGMENT_POOL_ZERO_RATIO")
    return GcSweepReport(
        watermark_utc=plan.watermark_utc,
        swept_sailing_count=len(swept_target),
        swept_berth_count=swept_berths,
        retired_epoch_count=len(plan.retired_epochs),
        sweep_ratio=sweep_ratio,
        dangling_check=dangling,
        notes=tuple(notes),
    )
