"""Contracts for whole-fleet batch stowage adjudication, allocation plans, and quarantine records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

FleetVerdict = Literal["BOOKABLE", "NOT_BOOKABLE"]
BatchState = Literal["ADJUDICATED", "QUARANTINED"]
VehicleKind = Literal["NORMAL", "RECYCLE"]
ConstraintCode = Literal[
    "ERR_DUPLICATE_VEHICLE_ID",
    "ERR_BAD_NUMERIC_SPEC",
    "ERR_RECYCLE_CAP_EXCEEDED",
    "ERR_NO_BOARDING_WINDOW",
    "ERR_NO_FEASIBLE_DECK",
    "ERR_OVERSUBSCRIBE_DECK",
    "ERR_NEGATIVE_DELTA",
    "ERR_RATED_TOTAL_OVERWRITE",
]


@dataclass(frozen=True)
class FleetVehicle:
    """One vehicle inside a submitted fleet batch with hard stowage constraints."""

    vehicle_id: str
    axle_t: float
    height_m: float
    kind: VehicleKind = "NORMAL"
    require_reefer: bool = False
    require_hazmat: bool = False
    latest_acceptable_arrival: Optional[str] = None

    def to_dict(self) -> dict[str, object]:
        return {
            "vehicle_id": self.vehicle_id,
            "axle_t": self.axle_t,
            "height_m": self.height_m,
            "kind": self.kind,
            "require_reefer": self.require_reefer,
            "require_hazmat": self.require_hazmat,
            "latest_acceptable_arrival": self.latest_acceptable_arrival,
        }


@dataclass(frozen=True)
class FleetBatchRequest:
    """Whole-fleet batch submitted through the existing vehicle retrieval entry point.

    A batch yields exactly one verdict: either every vehicle is allocated or none is.
    """

    fleet_id: str
    route_code: str
    vehicles: tuple[FleetVehicle, ...]
    keep_together: bool = False
    recycle_cap: Optional[int] = None
    idempotency_key: Optional[str] = None

    def to_dict(self) -> dict[str, object]:
        return {
            "fleet_id": self.fleet_id,
            "route_code": self.route_code,
            "vehicles": [v.to_dict() for v in self.vehicles],
            "keep_together": self.keep_together,
            "recycle_cap": self.recycle_cap,
            "idempotency_key": self.idempotency_key,
        }


@dataclass(frozen=True)
class VehicleAllocation:
    """Single vehicle placement decision on a concrete (sailing, deck) posting."""

    vehicle_id: str
    sailing_id: str
    deck_id: str
    allocated_at: str
    depart_end: str
    is_early_crossing: bool
    constraint_tags: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "vehicle_id": self.vehicle_id,
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "allocated_at": self.allocated_at,
            "depart_end": self.depart_end,
            "is_early_crossing": self.is_early_crossing,
            "constraint_tags": list(self.constraint_tags),
        }


@dataclass(frozen=True)
class SailingOccupancy:
    """Per-sailing capacity ledger entry after adjudication; occupancy never exceeds remainder."""

    sailing_id: str
    deck_id: str
    berth_total: int
    berth_remainder_before: int
    occupied: int
    berth_remainder_after: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "berth_total": self.berth_total,
            "berth_remainder_before": self.berth_remainder_before,
            "occupied": self.occupied,
            "berth_remainder_after": self.berth_remainder_after,
        }


@dataclass(frozen=True)
class QuarantinedBatch:
    """Isolated malformed/oversubscribing batch that never mutates the occupancy ledger."""

    fleet_id: str
    idempotency_key: Optional[str]
    reason_code: ConstraintCode
    detail: str
    requested_berths: int
    rejected_at: str
    epoch_id: str
    config_hash: str

    def to_dict(self) -> dict[str, object]:
        return {
            "fleet_id": self.fleet_id,
            "idempotency_key": self.idempotency_key,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "requested_berths": self.requested_berths,
            "rejected_at": self.rejected_at,
            "epoch_id": self.epoch_id,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class FleetStowageResult:
    """Single bookable/not-bookable verdict returned for an entire fleet batch."""

    fleet_id: str
    idempotency_key: Optional[str]
    verdict: FleetVerdict
    state: BatchState
    epoch_id: str
    config_hash: str
    requested_vehicle_count: int
    allocated_vehicle_count: int
    allocations: tuple[VehicleAllocation, ...] = field(default_factory=tuple)
    occupancy_ledger: tuple[SailingOccupancy, ...] = field(default_factory=tuple)
    split_sailing_ids: tuple[str, ...] = field(default_factory=tuple)
    quarantine: Optional[QuarantinedBatch] = None
    reused: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "fleet_id": self.fleet_id,
            "idempotency_key": self.idempotency_key,
            "verdict": self.verdict,
            "state": self.state,
            "epoch_id": self.epoch_id,
            "config_hash": self.config_hash,
            "requested_vehicle_count": self.requested_vehicle_count,
            "allocated_vehicle_count": self.allocated_vehicle_count,
            "allocations": [a.to_dict() for a in self.allocations],
            "occupancy_ledger": [o.to_dict() for o in self.occupancy_ledger],
            "split_sailing_ids": list(self.split_sailing_ids),
            "quarantine": self.quarantine.to_dict() if self.quarantine else None,
            "reused": self.reused,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class ReleasedOccupancy:
    """Ledger release record emitted when a halted sailing invalidates prior occupancy."""

    fleet_id: str
    sailing_id: str
    deck_id: str
    released_berths: int
    released_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "fleet_id": self.fleet_id,
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "released_berths": self.released_berths,
            "released_at": self.released_at,
        }


@dataclass(frozen=True)
class HaltReconcileReport:
    """Report of occupancy invalidation and remainder recomputation after a halt rollback."""

    halted_sailings: tuple[str, ...]
    affected_fleet_ids: tuple[str, ...]
    releases: tuple[ReleasedOccupancy, ...]
    released_berth_total: int
    active_epoch_id: str
    active_config_hash: str
    remainder_recomputed: bool
    dangling_occupancy: int

    def to_dict(self) -> dict[str, object]:
        return {
            "halted_sailings": list(self.halted_sailings),
            "affected_fleet_ids": list(self.affected_fleet_ids),
            "releases": [r.to_dict() for r in self.releases],
            "released_berth_total": self.released_berth_total,
            "active_epoch_id": self.active_epoch_id,
            "active_config_hash": self.active_config_hash,
            "remainder_recomputed": self.remainder_recomputed,
            "dangling_occupancy": self.dangling_occupancy,
        }
