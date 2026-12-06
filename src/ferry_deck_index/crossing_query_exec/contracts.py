"""Contracts for Ro-Ro ferry crossing queries, ranked slots, and empty-safe results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

SearchStatus = Literal["OK", "EMPTY_NO_HITS"]


@dataclass(frozen=True)
class CrossingQuery:
    """Structured vehicle deck search request with numeric axle/height & window bounds."""

    query_id: str
    route_code: str
    req_axle_t: float
    req_height_m: float
    window_start: str
    window_end: str
    deck_zone: Optional[str] = None
    require_reefer: bool = False
    require_hazmat: bool = False
    top_k: int = 10
    route_score_scale: float = 1.0

    def cache_signature(self) -> str:
        return (
            f"{self.route_code}|{self.deck_zone}|{self.req_axle_t:.3f}|{self.req_height_m:.3f}|"
            f"{self.require_reefer}|{self.require_hazmat}|{self.window_start}|{self.window_end}|"
            f"{self.top_k}|{self.route_score_scale:.3f}"
        )


@dataclass(frozen=True)
class DualRecallCandidate:
    """Ranked ferry deck slot with dual-lane RRF+IPS score and calibrated probability."""

    sailing_id: str
    deck_id: str
    route_code: str
    deck_zone: str
    max_axle_t: float
    lane_height_m: float
    berth_free: int
    route_lane_score: float
    capacity_lane_score: float
    rrf_ips_score: float
    calibrated_prob: float

    def to_dict(self) -> dict[str, object]:
        return {
            "sailing_id": self.sailing_id,
            "deck_id": self.deck_id,
            "route_code": self.route_code,
            "deck_zone": self.deck_zone,
            "max_axle_t": self.max_axle_t,
            "lane_height_m": self.lane_height_m,
            "berth_free": self.berth_free,
            "route_lane_score": round(self.route_lane_score, 6),
            "capacity_lane_score": round(self.capacity_lane_score, 6),
            "rrf_ips_score": round(self.rrf_ips_score, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
        }


@dataclass(frozen=True)
class CrossingSearchResult:
    """Active-epoch retrieval verdict with zero-hit safety and cache hit telemetry."""

    query_id: str
    epoch_id: str
    config_hash: str
    status: SearchStatus
    total_hits: int
    candidates: tuple[DualRecallCandidate, ...] = field(default_factory=tuple)
    mean_utilization_ratio: float = 0.0
    cache_hit: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "query_id": self.query_id,
            "epoch_id": self.epoch_id,
            "config_hash": self.config_hash,
            "status": self.status,
            "total_hits": self.total_hits,
            "candidates": [c.to_dict() for c in self.candidates],
            "mean_utilization_ratio": round(self.mean_utilization_ratio, 6),
            "cache_hit": self.cache_hit,
        }
