"""Unit tests for M7 ferry_parity_log covering berth conservation,  metrics, and atomic export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.ferry_parity_log import FerryParityLogService
from ferry_deck_index.stale_sailing_gc import StaleSailingGcService
from ferry_deck_index.strait_epoch_table import StraitEpochTableService
from ferry_deck_index.typhoon_halt_revert import TyphoonAlert, TyphoonHaltRevertService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


class TestFerryParityLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "parity.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-par-1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )
        self.parity = FerryParityLogService(self.wal, self.epoch_svc, self.seg_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conservation_holds_on_initial_epoch(self) -> None:
        rec = self.parity.audit_and_record(self.feeder.current_slots())
        self.assertTrue(rec.conservation.conserved)
        self.assertEqual(rec.conservation.dangling_count, 0)
        self.assertEqual(rec.conservation.ingested_berths, 18 + 42 + 26 + 14 + 12)
        self.assertEqual(rec.conservation.active_berths, 112)

    def test_conservation_holds_after_typhoon_halt_and_gc_sweep(self) -> None:
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-par-2",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            expected_epoch="ep-par-1",
        )
        typhoon = TyphoonHaltRevertService(self.epoch_svc, self.seg_svc)
        typhoon.execute_halt_revert(
            TyphoonAlert("A-P", "QH-HY", 10, 4.5, "2026-12-02T07:45:00+00:00", "2026-12-02T09:00:00+00:00", "Gale")
        )
        gc = StaleSailingGcService(self.epoch_svc, self.seg_svc)
        gc.sweep("2026-12-02T09:00:00+00:00")
        rec = self.parity.audit_and_record(self.feeder.current_slots(), expired_sailings=gc.expired_sailings)
        self.assertTrue(rec.conservation.conserved)
        self.assertEqual(rec.conservation.halted_berths, 86)
        self.assertEqual(rec.conservation.expired_berths, 14)
        self.assertEqual(rec.conservation.active_berths, 12)

    def test_empty_relevance_pool_ir_metrics_safe(self) -> None:
        """Empty relevant set returns 0.0 NDCG/Precision/Recall with EMPTY_RELEVANCE_POOL status."""
        rep = self.parity.evaluate_ir(["VOY-QH-0800", "VOY-YT-0900"], frozenset(), k=5)
        self.assertEqual(rep.status, "EMPTY_RELEVANCE_POOL")
        self.assertEqual(rep.ndcg_at_k, 0.0)
        self.assertEqual(rep.precision_at_k, 0.0)
        self.assertEqual(rep.empty_query_count, 1)

    def test_empty_ranked_results_ir_metrics_safe(self) -> None:
        """Empty ranked results with non-empty relevance returns 0.0 metrics cleanly."""
        rep = self.parity.evaluate_ir([], frozenset({"VOY-QH-0800"}), k=5)
        self.assertEqual(rep.status, "EMPTY_RETRIEVAL_RESULTS")
        self.assertEqual(rep.recall_at_k, 0.0)

    def test_non_empty_ir_metrics_exact_ndcg(self) -> None:
        rep = self.parity.evaluate_ir(
            ["VOY-QH-0800", "VOY-YT-0900", "VOY-QH-0830"],
            frozenset({"VOY-QH-0800", "VOY-QH-0830"}),
            k=3,
        )
        self.assertEqual(rep.status, "OK")
        self.assertGreater(rep.ndcg_at_k, 0.85)
        self.assertEqual(rep.recall_at_k, 1.0)

    def test_history_and_atomic_json_proof_export(self) -> None:
        self.parity.audit_and_record(self.feeder.current_slots())
        out_path = Path(self._tmp.name) / "proofs" / "parity.json"
        written = self.parity.export_proof(out_path)
        payload = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(payload["count"], 1)
        self.assertTrue(payload["records"][0]["conservation"]["conserved"])
        self.assertEqual(len(self.parity.history()), 1)


if __name__ == "__main__":
    unittest.main()
