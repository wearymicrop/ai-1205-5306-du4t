"""Contracts for Ro-Ro ferry deck slot change frames and ingestion quarantine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DeltaOp = Literal["UPSERT", "OCCUPY", "RELEASE", "HALT_SAILING"]


@dataclass(frozen=True)
class DeckSlotDelta:
    """Validated incremental berth state for one (sailing_id, deck_id) pair."""

    sailing_id: str
    deck_id: str
    seq_no: int
    op: DeltaOp
    route_code: str
    port_pair: str
    deck_zone: str
    vehicle_class: str
    max_axle_t: float
    lane_height_m: float
    berth_total: int
    berth_free: int
    reefer_power: bool
    hazmat_allowed: bool
    board_start: str
    depart_end: str
    corridor_popularity: float = 1.0

    @property
    def slot_key(self) -> tuple[str, str]:
        return (self.sailing_id, self.deck_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "seq_no": self.seq_no,
            "op": self.op,
            "route_code": self.route_code,
            "port_pair": self.port_pair,
            "deck_zone": self.deck_zone,
            "vehicle_class": self.vehicle_class,
            "max_axle_t": self.max_axle_t,
            "lane_height_m": self.lane_height_m,
            "berth_total": self.berth_total,
            "berth_free": self.berth_free,
            "reefer_power": self.reefer_power,
            "hazmat_allowed": self.hazmat_allowed,
            "board_start": self.board_start,
            "depart_end": self.depart_end,
            "corridor_popularity": self.corridor_popularity,
        }


@dataclass(frozen=True)
class RejectedDelta:
    """Quarantined delta frame rejected for invalid bounds, window, or stale sequence."""

    sailing_id: str
    deck_id: str
    seq_no: int
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "seq_no": self.seq_no,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class IngestBatchResult:
    """Result summary of validating and accepting an incremental ferry deck delta stream."""

    accepted: tuple[DeckSlotDelta, ...]
    rejected: tuple[RejectedDelta, ...]
    total_free_berths_delta: int

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted_count": len(self.accepted),
            "rejected_count": len(self.rejected),
            "accepted": [item.to_dict() for item in self.accepted],
            "rejected": [item.to_dict() for item in self.rejected],
            "total_free_berths_delta": self.total_free_berths_delta,
        }
