"""Deterministic whole-fleet stowage planner: eligibility filtering, capacity ledger, two-phase allocation."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..core.strait_sqlite import parse_utc_ts
from ..deck_dual_segments.contracts import DeckPostingEntry, DualSegmentSnapshot
from .contracts import (
    ConstraintCode,
    FleetBatchRequest,
    FleetVehicle,
    SailingOccupancy,
    VehicleAllocation,
)


def posting_order_key(posting: DeckPostingEntry) -> tuple:
    """Deterministic candidate order: earliest departure (early-boat priority), then identity."""
    return (posting.depart_end, posting.board_start, posting.sailing_id, posting.deck_id)


def vehicle_order_key(vehicle: FleetVehicle) -> tuple:
    """Most-constrained-first ordering for stable, deterministic greedy placement."""
    deadline = vehicle.latest_acceptable_arrival or "9999-12-31T23:59:59+00:00"
    return (
        0 if vehicle.kind == "RECYCLE" else 1,
        -vehicle.axle_t,
        -vehicle.height_m,
        deadline,
        vehicle.vehicle_id,
    )


@dataclass
class CapacityLedger:
    """Mutable per-(sailing, deck) remainder ledger scoped to one adjudication attempt.

    The rated total (``berth_total``) is captured once and is never overwritten. Every
    occupancy is clamped so a sailing deck can never be driven beyond its remainder.
    """

    totals: dict[tuple[str, str], int]
    base_remainder: dict[tuple[str, str], int]
    remainder: dict[tuple[str, str], int]
    occupied: dict[tuple[str, str], int] = field(default_factory=dict)
    committed: dict[tuple[str, str], int] = field(default_factory=dict)

    @classmethod
    def from_snapshot(cls, snapshot: DualSegmentSnapshot) -> "CapacityLedger":
        totals: dict[tuple[str, str], int] = {}
        remainder: dict[tuple[str, str], int] = {}
        for posting in snapshot.postings_by_doc:
            if posting.sailing_id in snapshot.tombstoned_sailings:
                continue
            key = posting.slot_key
            # Rated total is authoritative and must never be overwritten by a duplicate frame.
            totals.setdefault(key, posting.berth_total)
            remainder[key] = remainder.get(key, 0) + posting.berth_free
        return cls(totals=totals, base_remainder=dict(remainder), remainder=remainder)

    def available(self, key: tuple[str, str]) -> int:
        return max(0, self.remainder.get(key, 0))

    def take(self, key: tuple[str, str]) -> bool:
        """Reserve one berth; refuse without mutating when the sailing deck remainder is exhausted."""
        if self.remainder.get(key, 0) <= 0:
            return False
        self.remainder[key] -= 1
        self.occupied[key] = self.occupied.get(key, 0) + 1
        return True

    def to_occupancy_entries(self) -> list[SailingOccupancy]:
        """Report only berths taken by the current batch; remainder-after reflects all commitments."""
        entries: list[SailingOccupancy] = []
        for sailing_id, deck_id in sorted(self.occupied):
            key = (sailing_id, deck_id)
            batch_taken = self.occupied[key]
            entries.append(
                SailingOccupancy(
                    sailing_id=sailing_id,
                    deck_id=deck_id,
                    berth_total=self.totals[key],
                    berth_remainder_before=self.available(key) + batch_taken,
                    occupied=batch_taken,
                    berth_remainder_after=max(0, self.remainder.get(key, 0)),
                )
            )
        return entries


def vehicle_satisfies_posting(
    vehicle: FleetVehicle,
    posting: DeckPostingEntry,
) -> tuple[bool, tuple[str, ...]]:
    """Apply axle/height, cold-chain, hazmat, and acceptable-arrival window constraints."""
    tags: list[str] = []
    # Axle load & overhead clearance hard limits (inclusive boundary).
    if vehicle.axle_t > posting.max_axle_t or vehicle.height_m > posting.lane_height_m:
        return False, ()
    tags.append("AXLE_HEIGHT_OK")
    # Cold-chain reefer power and hazardous-cargo certification.
    if vehicle.require_reefer and not posting.reefer_power:
        return False, ()
    if vehicle.require_hazmat and not posting.hazmat_allowed:
        return False, ()
    if vehicle.require_reefer:
        tags.append("REEFER_OK")
    if vehicle.require_hazmat:
        tags.append("HAZMAT_OK")
    # Acceptable arrival: the sailing must depart at or before the vehicle's latest acceptable
    # arrival instant. A missing deadline means any feasible sailing window is accepted.
    if vehicle.latest_acceptable_arrival is not None:
        deadline = parse_utc_ts(vehicle.latest_acceptable_arrival)
        if parse_utc_ts(posting.depart_end) > deadline:
            return False, ()
        tags.append("ARRIVAL_WINDOW_OK")
    else:
        tags.append("NO_ARRIVAL_DEADLINE")
    return True, tuple(tags)


def eligible_postings(
    request: FleetBatchRequest,
    vehicle: FleetVehicle,
    snapshot: DualSegmentSnapshot,
    ledger: CapacityLedger,
) -> list[tuple[DeckPostingEntry, tuple[str, ...]]]:
    """Return feasible postings for one vehicle on the requested route, deterministically ordered."""
    feasible: list[tuple[DeckPostingEntry, tuple[str, ...]]] = []
    for posting in snapshot.postings_by_doc:
        if posting.sailing_id in snapshot.tombstoned_sailings:
            continue
        if posting.route_code != request.route_code.upper():
            continue
        if ledger.available(posting.slot_key) <= 0:
            continue
        ok, tags = vehicle_satisfies_posting(vehicle, posting)
        if ok:
            feasible.append((posting, tags))
    feasible.sort(key=lambda pair: posting_order_key(pair[0]))
    return feasible


def validate_batch(request: FleetBatchRequest) -> tuple[bool, ConstraintCode | None, str]:
    """Validate structural batch invariants before touching any capacity ledger."""
    if not request.vehicles:
        return False, "ERR_NO_FEASIBLE_DECK", "Fleet batch contains no vehicles"
    seen_ids: set[str] = set()
    for vehicle in request.vehicles:
        if not vehicle.vehicle_id or vehicle.vehicle_id in seen_ids:
            return (
                False,
                "ERR_DUPLICATE_VEHICLE_ID",
                f"Duplicate or empty vehicle_id: {vehicle.vehicle_id!r}",
            )
        seen_ids.add(vehicle.vehicle_id)
        if vehicle.axle_t <= 0.0 or vehicle.height_m <= 0.0:
            return (
                False,
                "ERR_BAD_NUMERIC_SPEC",
                f"Vehicle {vehicle.vehicle_id} has non-positive axle/height spec",
            )
        if vehicle.kind not in ("NORMAL", "RECYCLE"):
            return (
                False,
                "ERR_BAD_NUMERIC_SPEC",
                f"Vehicle {vehicle.vehicle_id} has unknown kind {vehicle.kind!r}",
            )
        if vehicle.latest_acceptable_arrival is not None:
            parse_utc_ts(vehicle.latest_acceptable_arrival)  # raises on malformed timestamp
    recycle_count = sum(1 for v in request.vehicles if v.kind == "RECYCLE")
    if request.recycle_cap is not None and recycle_count > request.recycle_cap:
        return (
            False,
            "ERR_RECYCLE_CAP_EXCEEDED",
            f"Recycle vehicles {recycle_count} exceed per-batch cap {request.recycle_cap}",
        )
    return True, None, ""


def mark_early_crossings(
    allocations: list[VehicleAllocation],
    request: FleetBatchRequest,
    depart_by_sailing: dict[str, str],
) -> list[VehicleAllocation]:
    """Flag allocations on sailings departing earlier than the lead vehicle's sailing."""
    lead_sailing = next(
        (a.sailing_id for a in allocations if a.vehicle_id == request.vehicles[0].vehicle_id),
        allocations[0].sailing_id,
    )
    reference_depart = depart_by_sailing[lead_sailing]
    marked: list[VehicleAllocation] = []
    for allocation in allocations:
        is_early = depart_by_sailing[allocation.sailing_id] < reference_depart
        marked.append(
            VehicleAllocation(
                vehicle_id=allocation.vehicle_id,
                sailing_id=allocation.sailing_id,
                deck_id=allocation.deck_id,
                allocated_at=allocation.allocated_at,
                depart_end=allocation.depart_end,
                is_early_crossing=is_early,
                constraint_tags=allocation.constraint_tags,
            )
        )
    return marked


def _allocate_split(
    request: FleetBatchRequest,
    snapshot: DualSegmentSnapshot,
) -> tuple[list[VehicleAllocation] | None, CapacityLedger | None, ConstraintCode | None, str]:
    """Split mode: each vehicle takes the earliest feasible posting; early boats may cross first."""
    ledger = CapacityLedger.from_snapshot(snapshot)
    allocations: list[VehicleAllocation] = []
    for vehicle in sorted(request.vehicles, key=vehicle_order_key):
        feasible = eligible_postings(request, vehicle, snapshot, ledger)
        if not feasible:
            return None, None, "ERR_NO_FEASIBLE_DECK", f"No feasible deck for vehicle {vehicle.vehicle_id}"
        posting, tags = feasible[0]
        if not ledger.take(posting.slot_key):
            return (
                None,
                None,
                "ERR_OVERSUBSCRIBE_DECK",
                f"Sailing deck {posting.slot_key} remainder exhausted for {vehicle.vehicle_id}",
            )
        allocations.append(
            VehicleAllocation(
                vehicle_id=vehicle.vehicle_id,
                sailing_id=posting.sailing_id,
                deck_id=posting.deck_id,
                allocated_at=posting.board_start,
                depart_end=posting.depart_end,
                is_early_crossing=False,
                constraint_tags=tags,
            )
        )
    return allocations, ledger, None, ""


def _allocate_keep_together(
    request: FleetBatchRequest,
    snapshot: DualSegmentSnapshot,
) -> tuple[list[VehicleAllocation] | None, CapacityLedger | None, ConstraintCode | None, str]:
    """Keep-together mode: the whole fleet shares one sailing; first fitting sailing wins."""
    probe = CapacityLedger.from_snapshot(snapshot)
    candidate_sailings: list[str] = []
    seen: set[str] = set()
    for vehicle in request.vehicles:
        for posting, _ in eligible_postings(request, vehicle, snapshot, probe):
            if posting.sailing_id not in seen:
                seen.add(posting.sailing_id)
                candidate_sailings.append(posting.sailing_id)
    # Deterministic sailing order by earliest departure.
    depart_by_sailing = {
        p.sailing_id: p.depart_end
        for p in snapshot.postings_by_doc
        if p.sailing_id in seen
    }
    candidate_sailings.sort(key=lambda sid: (depart_by_sailing[sid], sid))

    last_reason = ("ERR_OVERSUBSCRIBE_DECK", "No single sailing can host the whole keep-together fleet")
    for anchor in candidate_sailings:
        ledger = CapacityLedger.from_snapshot(snapshot)
        allocations: list[VehicleAllocation] = []
        ok_all = True
        for vehicle in sorted(request.vehicles, key=vehicle_order_key):
            feasible = eligible_postings(request, vehicle, snapshot, ledger)
            match = next(((p, t) for p, t in feasible if p.sailing_id == anchor), None)
            if match is None or not ledger.take(match[0].slot_key):
                ok_all = False
                last_reason = (
                    "ERR_OVERSUBSCRIBE_DECK",
                    f"Anchor sailing {anchor} cannot fit vehicle {vehicle.vehicle_id}",
                )
                break
            posting, tags = match
            allocations.append(
                VehicleAllocation(
                    vehicle_id=vehicle.vehicle_id,
                    sailing_id=posting.sailing_id,
                    deck_id=posting.deck_id,
                    allocated_at=posting.board_start,
                    depart_end=posting.depart_end,
                    is_early_crossing=False,
                    constraint_tags=tags,
                )
            )
        if ok_all:
            return allocations, ledger, None, ""
    return None, None, last_reason[0], last_reason[1]


def plan_fleet_stowage(
    request: FleetBatchRequest,
    snapshot: DualSegmentSnapshot,
) -> tuple[
    list[VehicleAllocation] | None,
    list[SailingOccupancy],
    ConstraintCode | None,
    str,
]:
    """Validate then adjudicate a fleet batch against an immutable epoch snapshot.

    On failure the local ledger is discarded, so a NOT_BOOKABLE verdict never consumes any
    remainder and never partially mutates sailing capacity.
    """
    valid, code, detail = validate_batch(request)
    if not valid:
        return None, [], code, detail

    if request.keep_together:
        allocations, ledger, fail_code, fail_detail = _allocate_keep_together(request, snapshot)
    else:
        allocations, ledger, fail_code, fail_detail = _allocate_split(request, snapshot)
    if allocations is None or ledger is None:
        return None, [], fail_code, fail_detail

    depart_by_sailing = {a.sailing_id: a.depart_end for a in allocations}
    allocations = mark_early_crossings(allocations, request, depart_by_sailing)
    allocations.sort(key=lambda a: a.vehicle_id)
    return allocations, ledger.to_occupancy_entries(), None, ""


def build_committed_ledger(
    snapshot: DualSegmentSnapshot,
    committed_occupancy: dict[tuple[str, str], int],
) -> CapacityLedger:
    """Seed a capacity ledger with berths already held by previously adjudicated batches.

    Raises OverflowError if committed occupancy ever exceeds the rated free remainder,
    which isolates over-deduction/over-return corruption instead of silently overwriting totals.
    """
    ledger = CapacityLedger.from_snapshot(snapshot)
    ledger.committed = dict(committed_occupancy)
    for key, used in committed_occupancy.items():
        if used < 0:
            raise OverflowError(f"Negative committed occupancy on {key}: {used}")
        available = ledger.remainder.get(key, 0)
        if used > available:
            raise OverflowError(
                f"Committed occupancy {used} exceeds rated remainder {available} on {key}"
            )
        ledger.remainder[key] = available - used
    return ledger


def plan_fleet_stowage_with_commitments(
    request: FleetBatchRequest,
    snapshot: DualSegmentSnapshot,
    committed_occupancy: dict[tuple[str, str], int],
) -> tuple[
    list[VehicleAllocation] | None,
    list[SailingOccupancy],
    ConstraintCode | None,
    str,
]:
    """Adjudicate against remainders already reduced by committed ACTIVE fleet occupancy."""
    valid, code, detail = validate_batch(request)
    if not valid:
        return None, [], code, detail
    ledger = build_committed_ledger(snapshot, committed_occupancy)

    def run(keep_together: bool) -> tuple[list[VehicleAllocation] | None, ConstraintCode | None, str]:
        allocations: list[VehicleAllocation] = []
        anchor_candidates: list[str] = []
        if keep_together:
            seen: set[str] = set()
            for vehicle in request.vehicles:
                for posting, _ in eligible_postings(request, vehicle, snapshot, ledger):
                    if posting.sailing_id not in seen:
                        seen.add(posting.sailing_id)
                        anchor_candidates.append(posting.sailing_id)
            depart_map = {p.sailing_id: p.depart_end for p in snapshot.postings_by_doc if p.sailing_id in seen}
            anchor_candidates.sort(key=lambda sid: (depart_map[sid], sid))

            last = ("ERR_OVERSUBSCRIBE_DECK", "No single sailing can host the whole keep-together fleet")
            for anchor in anchor_candidates:
                trial = build_committed_ledger(snapshot, committed_occupancy)
                trial_alloc: list[VehicleAllocation] = []
                ok_all = True
                for vehicle in sorted(request.vehicles, key=vehicle_order_key):
                    feasible = eligible_postings(request, vehicle, snapshot, trial)
                    match = next(((p, t) for p, t in feasible if p.sailing_id == anchor), None)
                    if match is None or not trial.take(match[0].slot_key):
                        ok_all = False
                        last = (
                            "ERR_OVERSUBSCRIBE_DECK",
                            f"Anchor sailing {anchor} cannot fit vehicle {vehicle.vehicle_id}",
                        )
                        break
                    posting, tags = match
                    trial_alloc.append(
                        VehicleAllocation(
                            vehicle_id=vehicle.vehicle_id,
                            sailing_id=posting.sailing_id,
                            deck_id=posting.deck_id,
                            allocated_at=posting.board_start,
                            depart_end=posting.depart_end,
                            is_early_crossing=False,
                            constraint_tags=tags,
                        )
                    )
                if ok_all:
                    return trial_alloc, None, ""
            return None, last[0], last[1]

        for vehicle in sorted(request.vehicles, key=vehicle_order_key):
            feasible = eligible_postings(request, vehicle, snapshot, ledger)
            if not feasible:
                return None, "ERR_NO_FEASIBLE_DECK", f"No feasible deck for vehicle {vehicle.vehicle_id}"
            posting, tags = feasible[0]
            if not ledger.take(posting.slot_key):
                return (
                    None,
                    "ERR_OVERSUBSCRIBE_DECK",
                    f"Sailing deck {posting.slot_key} remainder exhausted for {vehicle.vehicle_id}",
                )
            allocations.append(
                VehicleAllocation(
                    vehicle_id=vehicle.vehicle_id,
                    sailing_id=posting.sailing_id,
                    deck_id=posting.deck_id,
                    allocated_at=posting.board_start,
                    depart_end=posting.depart_end,
                    is_early_crossing=False,
                    constraint_tags=tags,
                )
            )
        return allocations, None, ""

    allocations, fail_code, fail_detail = run(request.keep_together)
    if allocations is None:
        return None, [], fail_code, fail_detail
    depart_by_sailing = {a.sailing_id: a.depart_end for a in allocations}
    allocations = mark_early_crossings(allocations, request, depart_by_sailing)
    allocations.sort(key=lambda a: a.vehicle_id)
    return allocations, ledger.to_occupancy_entries(), None, ""
