"""Unit tests for M6 stale_sailing_gc covering , , and dangling-slot verification."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.stale_sailing_gc import StaleSailingGcService
from ferry_deck_index.strait_epoch_table import StraitEpochTableService
from ferry_deck_index.typhoon_halt_revert import TyphoonAlert, TyphoonHaltRevertService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


class TestStaleSailingGc(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "gc.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-gc-1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )
        self.gc = StaleSailingGcService(self.epoch_svc, self.seg_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sweep_at_exact_depart_end_expires_sailing(self) -> None:
        """At watermark == 08:00, [07:30, 08:00) sailing is expired while [08:00, 08:30) stays active."""
        rep = self.gc.sweep("2026-12-02T08:00:00+00:00")
        self.assertIn("VOY-QH-0800", self.gc.expired_sailings)
        self.assertNotIn("VOY-QH-0830", self.gc.expired_sailings)
        self.assertTrue(rep.dangling_check.zero_dangling)

    def test_empty_segment_sweep_returns_zero_ratio_without_crash(self) -> None:
        """Sweeping an empty segment pool returns sweep_ratio=0.0 with note instead of ZeroDivisionError."""
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-gc-empty",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=[],
            expected_epoch="ep-gc-1",
        )
        # Keep only empty snapshot in a separate isolated service
        wal2 = StraitWalRing(Path(self._tmp.name) / "gc_empty.db")
        ep2 = StraitEpochTableService(wal2, self.policy)
        seg2 = DeckDualSegmentsService(ep2)
        seg2.stage_and_publish_epoch("ep-0", "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00", [])
        gc2 = StaleSailingGcService(ep2, seg2)
        rep = gc2.sweep("2026-12-02T12:00:00+00:00")
        self.assertEqual(rep.sweep_ratio, 0.0)
        self.assertIn("EMPTY_SEGMENT_POOL_ZERO_RATIO", rep.notes)
        self.assertTrue(rep.dangling_check.zero_dangling)

    def test_dangling_check_after_typhoon_revert_is_zero(self) -> None:
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-gc-2",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            expected_epoch="ep-gc-1",
        )
        typhoon = TyphoonHaltRevertService(self.epoch_svc, self.seg_svc)
        typhoon.execute_halt_revert(
            TyphoonAlert("A-GC", "QH-HY", 10, 4.5, "2026-12-02T07:45:00+00:00", "2026-12-02T09:00:00+00:00", "Typhoon")
        )
        dangling = self.gc.check_dangling()
        self.assertTrue(dangling.zero_dangling)
        self.assertEqual(dangling.dangling_berths, 0)

    def test_retired_epoch_count_reflects_historical_snapshots(self) -> None:
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-gc-2",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            expected_epoch="ep-gc-1",
        )
        rep = self.gc.sweep("2026-12-02T07:00:00+00:00")
        self.assertEqual(rep.retired_epoch_count, 1)

    def test_sweeping_all_sailings_leaves_zero_active_berths(self) -> None:
        rep = self.gc.sweep("2026-12-02T12:00:00+00:00")
        self.assertEqual(rep.swept_sailing_count, 4)
        self.assertEqual(self.seg_svc.active_snapshot().active_berth_sum(), 0)
        self.assertAlmostEqual(rep.sweep_ratio, 1.0, places=6)

    def test_early_watermark_sweeps_nothing(self) -> None:
        rep = self.gc.sweep("2026-12-02T06:00:00+00:00")
        self.assertEqual(rep.swept_sailing_count, 0)
        self.assertEqual(rep.swept_berth_count, 0)
        self.assertTrue(rep.dangling_check.zero_dangling)


if __name__ == "__main__":
    unittest.main()
