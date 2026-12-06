"""Dual-mode inverted route + bisect numeric axle/height segment compiler."""

from __future__ import annotations

import bisect
import hashlib
import json

from ..voyage_delta_feeder.contracts import DeckSlotDelta
from .contracts import DeckPostingEntry, DualSegmentSnapshot, NumericIndexStats


def compile_dual_segment(
    epoch_id: str,
    slots: list[DeckSlotDelta],
    halted_sailings: frozenset[str] = frozenset(),
) -> DualSegmentSnapshot:
    """Compile inverted posting lists and sorted numeric bisect indexes from slot deltas."""
    active_slots = sorted(
        (s for s in slots if s.op != "HALT_SAILING" and s.sailing_id not in halted_sailings and s.berth_free > 0),
        key=lambda s: (s.sailing_id, s.deck_id),
    )

    entries: list[DeckPostingEntry] = []
    route_inv: dict[str, list[int]] = {}
    zone_inv: dict[str, list[int]] = {}
    reefer_ids: set[int] = set()
    hazmat_ids: set[int] = set()
    axle_pairs: list[tuple[float, int]] = []
    height_pairs: list[tuple[float, int]] = []

    for doc_id, slot in enumerate(active_slots):
        entry = DeckPostingEntry(
            doc_id=doc_id,
            sailing_id=slot.sailing_id,
            deck_id=slot.deck_id,
            route_code=slot.route_code,
            port_pair=slot.port_pair,
            deck_zone=slot.deck_zone,
            vehicle_class=slot.vehicle_class,
            max_axle_t=slot.max_axle_t,
            lane_height_m=slot.lane_height_m,
            berth_total=slot.berth_total,
            berth_free=slot.berth_free,
            reefer_power=slot.reefer_power,
            hazmat_allowed=slot.hazmat_allowed,
            board_start=slot.board_start,
            depart_end=slot.depart_end,
            corridor_popularity=slot.corridor_popularity,
        )
        entries.append(entry)
        route_inv.setdefault(slot.route_code, []).append(doc_id)
        zone_inv.setdefault(slot.deck_zone, []).append(doc_id)
        if slot.reefer_power:
            reefer_ids.add(doc_id)
        if slot.hazmat_allowed:
            hazmat_ids.add(doc_id)
        axle_pairs.append((slot.max_axle_t, doc_id))
        height_pairs.append((slot.lane_height_m, doc_id))

    axle_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    height_pairs.sort(key=lambda pair: (pair[0], pair[1]))

    canonical = [e.to_dict() for e in entries]
    seg_digest = hashlib.sha256(
        json.dumps({"docs": canonical, "halted": sorted(halted_sailings)}, sort_keys=True).encode("utf-8")
    ).hexdigest()

    if entries:
        stats = NumericIndexStats(
            min_axle_t=axle_pairs[0][0],
            max_axle_t=axle_pairs[-1][0],
            min_height_m=height_pairs[0][0],
            max_height_m=height_pairs[-1][0],
            indexed_docs=len(entries),
        )
    else:
        stats = NumericIndexStats(0.0, 0.0, 0.0, 0.0, 0)

    return DualSegmentSnapshot(
        epoch_id=epoch_id,
        segment_digest=seg_digest,
        postings_by_doc=tuple(entries),
        route_inverted={k: tuple(v) for k, v in route_inv.items()},
        zone_inverted={k: tuple(v) for k, v in zone_inv.items()},
        reefer_docs=frozenset(reefer_ids),
        hazmat_docs=frozenset(hazmat_ids),
        sorted_axle_pairs=tuple(axle_pairs),
        sorted_height_pairs=tuple(height_pairs),
        tombstoned_sailings=halted_sailings,
        stats=stats,
    )


def filter_doc_ids_dual_mode(
    snapshot: DualSegmentSnapshot,
    route_code: str,
    deck_zone: str | None,
    req_axle_t: float,
    req_height_m: float,
    require_reefer: bool,
    require_hazmat: bool,
) -> list[int]:
    """Intersect route/zone inverted postings with bisect axle & height lower-bound sets."""
    route_docs = set(snapshot.route_inverted.get(route_code.upper(), ()))
    if not route_docs:
        return []
    if deck_zone:
        route_docs &= set(snapshot.zone_inverted.get(deck_zone.upper(), ()))
        if not route_docs:
            return []
    if require_reefer:
        route_docs &= snapshot.reefer_docs
    if require_hazmat:
        route_docs &= snapshot.hazmat_docs
    if not route_docs:
        return []

    axle_start = bisect.bisect_left(snapshot.sorted_axle_pairs, (req_axle_t, -1))
    axle_ok = {doc_id for _, doc_id in snapshot.sorted_axle_pairs[axle_start:]}

    height_start = bisect.bisect_left(snapshot.sorted_height_pairs, (req_height_m, -1))
    height_ok = {doc_id for _, doc_id in snapshot.sorted_height_pairs[height_start:]}

    candidates = route_docs & axle_ok & height_ok
    return sorted(
        doc_id
        for doc_id in candidates
        if snapshot.postings_by_doc[doc_id].sailing_id not in snapshot.tombstoned_sailings
    )
