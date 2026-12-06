"""Unit tests for M1 voyage_delta_feeder covering  and ."""

from __future__ import annotations

import unittest

from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService


class TestVoyageDeltaFeeder(unittest.TestCase):
    def setUp(self) -> None:
        self.feeder = VoyageDeltaFeederService()

    def _base_frame(self, **overrides):
        frame = {
            "sailing_id": "VOY-QH-0800",
            "deck_id": "MAIN-TRUCK-A",
            "seq_no": 1,
            "op": "UPSERT",
            "route_code": "QH-HY",
            "port_pair": "HAIAN-XIUYING",
            "deck_zone": "MAIN_TRUCK",
            "vehicle_class": "HEAVY_FREIGHT",
            "max_axle_t": 14.0,
            "lane_height_m": 4.6,
            "berth_total": 40,
            "berth_free": 18,
            "reefer_power": True,
            "hazmat_allowed": False,
            "board_start": "2026-12-02T07:30:00+00:00",
            "depart_end": "2026-12-02T08:00:00+00:00",
        }
        frame.update(overrides)
        return frame

    def test_half_open_boarding_window_boundary(self) -> None:
        """[board_start, depart_end) includes start instant and excludes depart_end."""
        b_start = "2026-12-02T07:30:00+00:00"
        d_end = "2026-12-02T08:00:00+00:00"
        self.assertTrue(self.feeder.check_boarding_instant(b_start, b_start, d_end))
        self.assertFalse(self.feeder.check_boarding_instant(d_end, b_start, d_end))
        # Adjacent sailing [08:00, 08:30) includes 08:00 without double-counting
        self.assertTrue(self.feeder.check_boarding_instant(d_end, d_end, "2026-12-02T08:30:00+00:00"))

    def test_stale_seq_no_rejected_after_newer_commit(self) -> None:
        """Out-of-order stale seq_no <= watermark is quarantined instead of overwriting."""
        r1 = self.feeder.ingest_batch([self._base_frame(seq_no=5, berth_free=12)])
        self.assertEqual(len(r1.accepted), 1)
        r2 = self.feeder.ingest_batch([self._base_frame(seq_no=3, berth_free=39)])
        self.assertEqual(len(r2.accepted), 0)
        self.assertEqual(r2.rejected[0].reason_code, "ERR_STALE_SEQUENCE")
        self.assertEqual(self.feeder.current_slots()[0].berth_free, 12)

    def test_inverted_boarding_window_quarantined(self) -> None:
        res = self.feeder.ingest_batch(
            [self._base_frame(board_start="2026-12-02T09:00:00+00:00", depart_end="2026-12-02T08:30:00+00:00")]
        )
        self.assertEqual(res.rejected[0].reason_code, "ERR_INVERTED_WINDOW")

    def test_negative_axle_or_height_quarantined(self) -> None:
        res = self.feeder.ingest_batch([self._base_frame(max_axle_t=-4.0)])
        self.assertEqual(res.rejected[0].reason_code, "ERR_NEGATIVE_DECK_SPEC")

    def test_berth_free_exceeding_total_quarantined(self) -> None:
        res = self.feeder.ingest_batch([self._base_frame(berth_total=20, berth_free=25)])
        self.assertEqual(res.rejected[0].reason_code, "ERR_BERTH_BOUNDS")

    def test_halt_sailing_op_zeroes_free_berths(self) -> None:
        res = self.feeder.ingest_batch([self._base_frame(op="HALT_SAILING", berth_free=15)])
        self.assertEqual(len(res.accepted), 1)
        self.assertEqual(res.accepted[0].berth_free, 0)
        self.assertEqual(self.feeder.watermark_for("VOY-QH-0800", "MAIN-TRUCK-A"), 1)


if __name__ == "__main__":
    unittest.main()
