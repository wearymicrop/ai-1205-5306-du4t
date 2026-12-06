"""Public service facade executing active-epoch Ro-Ro crossing queries."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from ..deck_dual_segments.service import DeckDualSegmentsService
from ..strait_epoch_table.service import StraitEpochTableService
from .contracts import CrossingQuery, CrossingSearchResult
from .query_executor import execute_single_query, stable_softmax_scores


class CrossingQueryExecService:
    """Executes single and batched ferry crossing queries bound to active WAL epoch."""

    def __init__(
        self,
        epoch_service: StraitEpochTableService,
        segment_service: DeckDualSegmentsService,
    ) -> None:
        self._epoch_service = epoch_service
        self._segment_service = segment_service
        self._cache: dict[tuple[str, str, str], CrossingSearchResult] = {}
        self._active_key: tuple[str, str] = ("", "")
        self._invalidations = 0

    def _sync_cache(self) -> tuple[str, str]:
        key = self._epoch_service.active_key()
        if key != self._active_key:
            if self._active_key != ("", ""):
                self._invalidations += 1
            self._cache.clear()
            self._active_key = key
        return key

    def search(self, query: CrossingQuery) -> CrossingSearchResult:
        """Execute a single Ro-Ro crossing query with epoch-bound cache invalidation."""
        epoch_id, cfg_hash = self._sync_cache()
        ck = (epoch_id, cfg_hash, query.cache_signature())
        cached = self._cache.get(ck)
        if cached is not None:
            return replace(cached, cache_hit=True)

        snap, doc_ids = self._segment_service.query_doc_ids(
            route_code=query.route_code,
            deck_zone=query.deck_zone,
            req_axle_t=query.req_axle_t,
            req_height_m=query.req_height_m,
            require_reefer=query.require_reefer,
            require_hazmat=query.require_hazmat,
        )
        res = execute_single_query(
            query=query,
            snapshot=snap,
            matched_doc_ids=doc_ids,
            config_hash=cfg_hash,
            policy=self._epoch_service.policy,
        )
        self._cache[ck] = res
        return res

    def search_batch(self, queries: Sequence[CrossingQuery]) -> list[CrossingSearchResult]:
        """Execute batched queries with strict per-query isolation (Batch Invariance)."""
        # Each query computes normalization/ranking strictly over its own candidate pool
        return [self.search(q) for q in queries]

    def softmax_probs(self, logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        """Expose numerically stable softmax helper."""
        return stable_softmax_scores(logits, temperature=temperature)

    @property
    def invalidation_count(self) -> int:
        return self._invalidations
