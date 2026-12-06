"""Contracts for dual-mode route inverted + axle/height numeric deck segments."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DeckPostingEntry:
    """Immutable indexed Ro-Ro deck posting record stored inside an epoch segment."""

    doc_id: int
    sailing_id: str
    deck_id: str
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
    corridor_popularity: float

    @property
    def slot_key(self) -> tuple[str, str]:
        return (self.sailing_id, self.deck_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "doc_id": self.doc_id,
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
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
class NumericIndexStats:
    """Numeric range bounds summary for axle-load and overhead clearance dimensions."""

    min_axle_t: float
    max_axle_t: float
    min_height_m: float
    max_height_m: float
    indexed_docs: int


@dataclass(frozen=True)
class DualSegmentSnapshot:
    """Immutable dual-mode segment snapshot bound to a single epoch_id."""

    epoch_id: str
    segment_digest: str
    postings_by_doc: tuple[DeckPostingEntry, ...]
    route_inverted: dict[str, tuple[int, ...]]
    zone_inverted: dict[str, tuple[int, ...]]
    reefer_docs: frozenset[int]
    hazmat_docs: frozenset[int]
    sorted_axle_pairs: tuple[tuple[float, int], ...]
    sorted_height_pairs: tuple[tuple[float, int], ...]
    tombstoned_sailings: frozenset[str] = field(default_factory=frozenset)
    stats: NumericIndexStats = field(
        default_factory=lambda: NumericIndexStats(0.0, 0.0, 0.0, 0.0, 0)
    )

    def active_berth_sum(self) -> int:
        return sum(
            p.berth_free for p in self.postings_by_doc if p.sailing_id not in self.tombstoned_sailings
        )

    def active_sailing_ids(self) -> frozenset[str]:
        return frozenset(
            p.sailing_id for p in self.postings_by_doc if p.sailing_id not in self.tombstoned_sailings
        )


@dataclass(frozen=True)
class SegmentBuildReport:
    """Telemetry emitted when publishing or reverting a dual-mode deck segment."""

    epoch_id: str
    segment_digest: str
    doc_count: int
    active_berths: int
    tombstoned_count: int
    cache_invalidations: int

    def to_dict(self) -> dict[str, object]:
        return {
            "epoch_id": self.epoch_id,
            "segment_digest": self.segment_digest,
            "doc_count": self.doc_count,
            "active_berths": self.active_berths,
            "tombstoned_count": self.tombstoned_count,
            "cache_invalidations": self.cache_invalidations,
        }
