"""Scale-invariant RRF+IPS dual-mode ranker, stable softmax, and batch-invariant executor."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from ..core.strait_sqlite import parse_utc_ts
from ..deck_dual_segments.contracts import DeckPostingEntry, DualSegmentSnapshot
from .contracts import CrossingQuery, CrossingSearchResult, DualRecallCandidate


def stable_softmax_scores(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Overflow-safe max-shifted softmax over extreme logit magnitudes."""
    if not logits:
        return []
    temp = max(float(temperature), 1e-4)
    scaled = [float(v) / temp for v in logits]
    peak = max(scaled)
    exps = [math.exp(v - peak) for v in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        return [1.0 / len(logits)] * len(logits)
    return [e / denom for e in exps]


def _sailing_overlaps_query_window(entry: DeckPostingEntry, query: CrossingQuery) -> bool:
    b_start = parse_utc_ts(entry.board_start)
    d_end = parse_utc_ts(entry.depart_end)
    q_start = parse_utc_ts(query.window_start)
    q_end = parse_utc_ts(query.window_end)
    if q_end <= q_start:
        return False
    return b_start < q_end and q_start < d_end


def execute_single_query(
    query: CrossingQuery,
    snapshot: DualSegmentSnapshot,
    matched_doc_ids: list[int],
    config_hash: str,
    policy: Mapping[str, object],
) -> CrossingSearchResult:
    """Rank dual-mode filtered postings with scale-invariant RRF + IPS position debiasing."""
    entries = [
        snapshot.postings_by_doc[doc_id]
        for doc_id in matched_doc_ids
        if _sailing_overlaps_query_window(snapshot.postings_by_doc[doc_id], query)
    ]
    if not entries:
        return CrossingSearchResult(
            query_id=query.query_id,
            epoch_id=snapshot.epoch_id,
            config_hash=config_hash,
            status="EMPTY_NO_HITS",
            total_hits=0,
            candidates=(),
            mean_utilization_ratio=0.0,
            cache_hit=False,
        )

    rrf_k = int(policy.get("rrf_k", 60))
    ips_power = float(policy.get("ips_position_power", 0.65))
    w_route = float(policy.get("route_lane_weight", 0.55))
    w_cap = float(policy.get("capacity_lane_weight", 0.45))
    temp = float(policy.get("softmax_temperature", 1.10))

    # Lane 1: route affinity + IPS inverse propensity debiasing (note route_score_scale preserves rank order)
    route_scores: dict[int, float] = {}
    cap_scores: dict[int, float] = {}
    for e in entries:
        zone_bonus = 1.4 if (query.deck_zone and e.deck_zone == query.deck_zone.upper()) else 1.0
        propensity = max(e.corridor_popularity, 0.25) ** ips_power
        ips_weight = 1.0 / propensity
        raw_route = (zone_bonus * (1.0 + 0.15 * e.berth_free / max(e.berth_total, 1))) * ips_weight
        route_scores[e.doc_id] = raw_route * query.route_score_scale

        axle_margin = max(0.0, e.max_axle_t - query.req_axle_t)
        height_margin = max(0.0, e.lane_height_m - query.req_height_m)
        free_ratio = e.berth_free / max(e.berth_total, 1)
        cap_scores[e.doc_id] = 0.4 * math.log1p(axle_margin) + 0.35 * math.log1p(height_margin) + 0.8 * free_ratio

    # Scale-invariant RRF rank fusion over each independent lane
    rank_route = {
        doc_id: rank
        for rank, (doc_id, _) in enumerate(
            sorted(route_scores.items(), key=lambda kv: (-kv[1], kv[0])),
            start=1,
        )
    }
    rank_cap = {
        doc_id: rank
        for rank, (doc_id, _) in enumerate(
            sorted(cap_scores.items(), key=lambda kv: (-kv[1], kv[0])),
            start=1,
        )
    }

    fused_scores: list[tuple[DeckPostingEntry, float]] = []
    for e in entries:
        rrf = w_route / (rrf_k + rank_route[e.doc_id]) + w_cap / (rrf_k + rank_cap[e.doc_id])
        fused_scores.append((e, rrf))

    fused_scores.sort(key=lambda pair: (-pair[1], pair[0].sailing_id, pair[0].deck_id))
    top_slice = fused_scores[: max(1, query.top_k)]
    probs = stable_softmax_scores([score * 100.0 for _, score in top_slice], temperature=temp)

    candidates = tuple(
        DualRecallCandidate(
            sailing_id=e.sailing_id,
            deck_id=e.deck_id,
            route_code=e.route_code,
            deck_zone=e.deck_zone,
            max_axle_t=e.max_axle_t,
            lane_height_m=e.lane_height_m,
            berth_free=e.berth_free,
            route_lane_score=route_scores[e.doc_id],
            capacity_lane_score=cap_scores[e.doc_id],
            rrf_ips_score=score,
            calibrated_prob=prob,
        )
        for (e, score), prob in zip(top_slice, probs)
    )
    mean_util = sum((e.berth_total - e.berth_free) / max(e.berth_total, 1) for e, _ in top_slice) / len(top_slice)
    return CrossingSearchResult(
        query_id=query.query_id,
        epoch_id=snapshot.epoch_id,
        config_hash=config_hash,
        status="OK",
        total_hits=len(entries),
        candidates=candidates,
        mean_utilization_ratio=mean_util,
        cache_hit=False,
    )
