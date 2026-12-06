"""Typhoon window intersection, halt threshold evaluation, and rollback planning."""

from __future__ import annotations

from datetime import datetime, timezone

from ..deck_dual_segments.contracts import DualSegmentSnapshot
from .contracts import RollbackPlan, TyphoonAlert


def _utc(iso_str: str) -> datetime:
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def half_open_windows_overlap(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
    """Return True iff half-open [a_start, a_end) and [b_start, b_end) share an instant."""
    s1, e1 = _utc(a_start), _utc(a_end)
    s2, e2 = _utc(b_start), _utc(b_end)
    if e1 <= s1 or e2 <= s2:
        raise ValueError("Half-open interval must satisfy start < end")
    return s1 < e2 and s2 < e1


def plan_typhoon_rollback(
    alert: TyphoonAlert,
    active_snapshot: DualSegmentSnapshot,
    fallback_epoch_id: str,
    wind_threshold: int = 8,
    wave_threshold_m: float = 3.5,
) -> RollbackPlan:
    """Identify sailings impacted by typhoon corridor and half-open alert window."""
    triggered = alert.wind_force >= wind_threshold or alert.wave_height_m >= wave_threshold_m
    if not triggered:
        return RollbackPlan(
            alert_id=alert.alert_id,
            triggered_halt=False,
            impacted_sailings=(),
            displaced_berths=0,
            fallback_epoch_id=fallback_epoch_id,
        )

    impacted: set[str] = set()
    displaced = 0
    corridor = alert.corridor.upper().strip()
    for posting in active_snapshot.postings_by_doc:
        if posting.sailing_id in active_snapshot.tombstoned_sailings:
            continue
        if posting.route_code != corridor:
            continue
        if half_open_windows_overlap(
            posting.board_start,
            posting.depart_end,
            alert.alert_start,
            alert.alert_end,
        ):
            impacted.add(posting.sailing_id)
            displaced += posting.berth_free

    return RollbackPlan(
        alert_id=alert.alert_id,
        triggered_halt=bool(impacted),
        impacted_sailings=tuple(sorted(impacted)),
        displaced_berths=displaced,
        fallback_epoch_id=fallback_epoch_id,
    )
