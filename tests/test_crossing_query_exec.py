"""Unit tests for M4 crossing_query_exec covering , , , , ."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.crossing_query_exec import CrossingQuery, CrossingQueryExecService
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.strait_epoch_table import StraitEpochTableService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


class TestCrossingQueryExec(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "qexec.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-q1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )
        self.qexec = CrossingQueryExecService(self.epoch_svc, self.seg_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extreme_logit_softmax_stability(self) -> None:
        """Softmax probabilities remain finite and sum to 1.0 under +/-500 logits."""
        probs = self.qexec.softmax_probs([500.0, 499.0, -500.0], temperature=1.1)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)

    def test_zero_hit_query_returns_empty_status_without_zero_div(self) -> None:
        """Impossible numeric constraint returns EMPTY_NO_HITS cleanly with zero utilization."""
        res = self.qexec.search(
            CrossingQuery(
                query_id="Q-EMPTY",
                route_code="QH-HY",
                req_axle_t=99.0,
                req_height_m=9.5,
                window_start="2026-12-02T07:00:00+00:00",
                window_end="2026-12-02T10:00:00+00:00",
            )
        )
        self.assertEqual(res.status, "EMPTY_NO_HITS")
        self.assertEqual(res.total_hits, 0)
        self.assertEqual(res.mean_utilization_ratio, 0.0)

    def test_heterogeneous_score_scale_invariance_and_ips_debiasing(self) -> None:
        """Scaling route_score_scale by 1000x does not perturb RRF+IPS fused ranking."""
        q_normal = CrossingQuery(
            query_id="Q-IPS-1",
            route_code="QH-HY",
            req_axle_t=2.0,
            req_height_m=1.9,
            window_start="2026-12-02T07:00:00+00:00",
            window_end="2026-12-02T09:00:00+00:00",
            route_score_scale=1.0,
        )
        q_scaled = CrossingQuery(
            query_id="Q-IPS-2",
            route_code="QH-HY",
            req_axle_t=2.0,
            req_height_m=1.9,
            window_start="2026-12-02T07:00:00+00:00",
            window_end="2026-12-02T09:00:00+00:00",
            route_score_scale=1000.0,
        )
        r1 = self.qexec.search(q_normal)
        r2 = self.qexec.search(q_scaled)
        order1 = [(c.sailing_id, c.deck_id) for c in r1.candidates]
        order2 = [(c.sailing_id, c.deck_id) for c in r2.candidates]
        self.assertEqual(order1, order2)
        # IPS weight reduces score for high-popularity corridor_popularity=2.8 vs 1.4
        by_sailing = {c.sailing_id: c.route_lane_score for c in r1.candidates if c.deck_id == "MAIN-TRUCK-A"}
        self.assertLess(by_sailing["VOY-QH-0830"], by_sailing["VOY-QH-0800"] * 1.2)

    def test_batch_invariance_matches_single_query_execution(self) -> None:
        """Batched queries produce exact same scores/orders as individual batch=1 calls."""
        q1 = CrossingQuery(
            query_id="Q-B1",
            route_code="QH-HY",
            req_axle_t=2.0,
            req_height_m=1.9,
            window_start="2026-12-02T07:00:00+00:00",
            window_end="2026-12-02T09:00:00+00:00",
        )
        q2 = CrossingQuery(
            query_id="Q-B2",
            route_code="YT-DL",
            req_axle_t=10.0,
            req_height_m=4.0,
            window_start="2026-12-02T08:00:00+00:00",
            window_end="2026-12-02T10:00:00+00:00",
        )
        q3 = CrossingQuery(
            query_id="Q-B3",
            route_code="QH-HY",
            req_axle_t=80.0,
            req_height_m=8.0,
            window_start="2026-12-02T07:00:00+00:00",
            window_end="2026-12-02T09:00:00+00:00",
        )
        single_results = [self.qexec.search(q) for q in (q1, q2, q3)]
        # Fresh executor so cache state doesn't skip recomputation
        fresh_exec = CrossingQueryExecService(self.epoch_svc, self.seg_svc)
        batch_results = fresh_exec.search_batch([q1, q2, q3])
        for s, b in zip(single_results, batch_results):
            self.assertEqual(s.status, b.status)
            self.assertEqual(len(s.candidates), len(b.candidates))
            for sc, bc in zip(s.candidates, b.candidates):
                self.assertEqual(sc.sailing_id, bc.sailing_id)
                self.assertAlmostEqual(sc.rrf_ips_score, bc.rrf_ips_score, places=9)
                self.assertAlmostEqual(sc.calibrated_prob, bc.calibrated_prob, places=9)

    def test_query_cache_invalidated_when_epoch_advances(self) -> None:
        """Epoch change clears query cache so halted sailings disappear immediately."""
        q = CrossingQuery(
            query_id="Q-CACHE",
            route_code="QH-HY",
            req_axle_t=10.0,
            req_height_m=4.0,
            window_start="2026-12-02T07:00:00+00:00",
            window_end="2026-12-02T09:00:00+00:00",
        )
        r1 = self.qexec.search(q)
        r2 = self.qexec.search(q)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-q2",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            halted_sailings=frozenset({"VOY-QH-0800", "VOY-QH-0830"}),
            expected_epoch="ep-q1",
        )
        r3 = self.qexec.search(q)
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.status, "EMPTY_NO_HITS")
        self.assertEqual(self.qexec.invalidation_count, 1)

    def test_half_open_query_window_boundary_excludes_adjacent_sailing(self) -> None:
        # VOY-QH-0830 boards [08:00, 08:30); query ending at 08:00 must exclude it
        res = self.qexec.search(
            CrossingQuery(
                query_id="Q-WIN",
                route_code="QH-HY",
                deck_zone="MAIN_TRUCK",
                req_axle_t=10.0,
                req_height_m=4.0,
                window_start="2026-12-02T07:30:00+00:00",
                window_end="2026-12-02T08:00:00+00:00",
            )
        )
        ids = [c.sailing_id for c in res.candidates]
        self.assertEqual(ids, ["VOY-QH-0800"])


if __name__ == "__main__":
    unittest.main()
