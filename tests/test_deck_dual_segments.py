"""Unit tests for M2 deck_dual_segments covering dual-mode filtering and  invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.strait_epoch_table import StraitEpochTableService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


class TestDeckDualSegments(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "seg.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-001",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_epoch_switch_triggers_segment_invalidation(self) -> None:
        """Publishing a new epoch advances active_cache_key and increments invalidations."""
        rep2 = self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-002",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            halted_sailings=frozenset({"VOY-QH-0800"}),
            expected_epoch="ep-001",
        )
        self.assertEqual(rep2.cache_invalidations, 1)
        snap = self.seg_svc.active_snapshot()
        self.assertNotIn("VOY-QH-0800", snap.active_sailing_ids())

    def test_inverted_route_and_numeric_axle_height_filter(self) -> None:
        snap, docs = self.seg_svc.query_doc_ids(
            route_code="QH-HY",
            deck_zone="MAIN_TRUCK",
            req_axle_t=15.0,
            req_height_m=4.7,
            require_reefer=True,
            require_hazmat=True,
        )
        self.assertEqual(len(docs), 1)
        self.assertEqual(snap.postings_by_doc[docs[0]].sailing_id, "VOY-QH-0830")

    def test_tombstone_on_rollback_hides_halted_sailings(self) -> None:
        before = self.seg_svc.active_snapshot().active_berth_sum()
        self.seg_svc.apply_tombstones_on_rollback("ep-001", frozenset({"VOY-QH-0830"}))
        after = self.seg_svc.active_snapshot().active_berth_sum()
        self.assertEqual(before - after, 26)

    def test_hazmat_and_reefer_inverted_sets_restrict_matches(self) -> None:
        _, docs = self.seg_svc.query_doc_ids(
            route_code="YT-DL",
            deck_zone="LOWER_HOLD",
            req_axle_t=8.0,
            req_height_m=3.5,
            require_reefer=True,
            require_hazmat=True,
        )
        self.assertEqual(docs, [])

    def test_numeric_bounds_stats_recorded(self) -> None:
        snap = self.seg_svc.active_snapshot()
        self.assertEqual(snap.stats.min_axle_t, 2.5)
        self.assertEqual(snap.stats.max_axle_t, 16.0)
        self.assertEqual(snap.stats.indexed_docs, 5)

    def test_empty_slot_build_produces_zero_docs_without_error(self) -> None:
        rep = self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-empty",
            effective_from="2026-12-03T00:00:00+00:00",
            effective_until="2026-12-10T00:00:00+00:00",
            slots=[],
            expected_epoch="ep-001",
        )
        self.assertEqual(rep.doc_count, 0)
        self.assertEqual(rep.active_berths, 0)


if __name__ == "__main__":
    unittest.main()
