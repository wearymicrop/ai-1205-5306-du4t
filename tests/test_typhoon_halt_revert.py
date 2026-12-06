"""Unit tests for M5 typhoon_halt_revert covering , , , and rollback receipts."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.strait_epoch_table import EpochConflictError, StraitEpochTableService
from ferry_deck_index.typhoon_halt_revert import TyphoonAlert, TyphoonHaltRevertService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


class TestTyphoonHaltRevert(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "typhoon.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-clean-1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-live-2",
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=self.slots,
            expected_epoch="ep-clean-1",
        )
        self.typhoon = TyphoonHaltRevertService(self.epoch_svc, self.seg_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_alert_window_excludes_boundary_sailing(self) -> None:
        """Alert [08:00, 09:00) does not touch VOY-QH-0800 ending at 08:00."""
        alert = TyphoonAlert(
            alert_id="TYPH-EDGE",
            corridor="QH-HY",
            wind_force=10,
            wave_height_m=4.2,
            alert_start="2026-12-02T08:00:00+00:00",
            alert_end="2026-12-02T09:00:00+00:00",
            reason="Edge window check",
        )
        plan = self.typhoon.preview_plan(alert)
        self.assertEqual(plan.impacted_sailings, ("VOY-QH-0830",))
        self.assertEqual(plan.displaced_berths, 26)

    def test_execute_halt_revert_updates_wal_pointer_and_tombstones(self) -> None:
        alert = TyphoonAlert(
            alert_id="TYPH-KOINU",
            corridor="QH-HY",
            wind_force=11,
            wave_height_m=5.0,
            alert_start="2026-12-02T07:45:00+00:00",
            alert_end="2026-12-02T10:00:00+00:00",
            reason="Severe gale",
        )
        receipt = self.typhoon.execute_halt_revert(alert)
        self.assertEqual(receipt.status, "REVERTED")
        self.assertEqual(receipt.active_epoch_after, "ep-clean-1")
        self.assertEqual(receipt.revoked_sailings, ("VOY-QH-0800", "VOY-QH-0830"))
        self.assertEqual(receipt.displaced_berths, 18 + 42 + 26)
        snap = self.seg_svc.active_snapshot()
        self.assertNotIn("VOY-QH-0800", snap.active_sailing_ids())
        self.assertNotIn("VOY-QH-0830", snap.active_sailing_ids())

    def test_revert_rejects_stale_expected_epoch(self) -> None:
        """Typhoon revert guarded by expected_epoch rejects stale concurrent caller."""
        alert = TyphoonAlert(
            alert_id="TYPH-LOCK",
            corridor="QH-HY",
            wind_force=9,
            wave_height_m=4.0,
            alert_start="2026-12-02T07:45:00+00:00",
            alert_end="2026-12-02T10:00:00+00:00",
            reason="Lock check",
        )
        with self.assertRaises(EpochConflictError):
            self.typhoon.execute_halt_revert(alert, expected_epoch="ep-clean-1")

    def test_mild_weather_below_threshold_emits_no_halt(self) -> None:
        alert = TyphoonAlert(
            alert_id="TYPH-MILD",
            corridor="QH-HY",
            wind_force=5,
            wave_height_m=1.8,
            alert_start="2026-12-02T07:45:00+00:00",
            alert_end="2026-12-02T10:00:00+00:00",
            reason="Moderate breeze",
        )
        receipt = self.typhoon.execute_halt_revert(alert)
        self.assertEqual(receipt.status, "NO_HALT_NEEDED")
        self.assertEqual(receipt.active_epoch_after, "ep-live-2")

    def test_other_corridor_sailings_remain_intact_after_revert(self) -> None:
        alert = TyphoonAlert(
            alert_id="TYPH-QH",
            corridor="QH-HY",
            wind_force=10,
            wave_height_m=4.5,
            alert_start="2026-12-02T07:45:00+00:00",
            alert_end="2026-12-02T10:00:00+00:00",
            reason="QH corridor only",
        )
        self.typhoon.execute_halt_revert(alert)
        active_ids = self.seg_svc.active_snapshot().active_sailing_ids()
        self.assertIn("VOY-YT-0900", active_ids)
        self.assertIn("VOY-ZJ-1000", active_ids)

    def test_receipts_and_total_revoked_berths_accumulate(self) -> None:
        a1 = TyphoonAlert("A1", "QH-HY", 10, 4.5, "2026-12-02T07:45:00+00:00", "2026-12-02T10:00:00+00:00", "R1")
        self.typhoon.execute_halt_revert(a1)
        self.assertEqual(len(self.typhoon.receipts()), 1)
        self.assertEqual(self.typhoon.total_revoked_berths(), 86)


if __name__ == "__main__":
    unittest.main()
