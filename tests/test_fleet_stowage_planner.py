"""Unit tests for M8 fleet_stowage_planner: single verdict, capacity guards, idempotency, halt recovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.deck_dual_segments import DeckDualSegmentsService
from ferry_deck_index.fleet_stowage_planner import (
    FleetBatchRequest,
    FleetStowagePlannerService,
    FleetVehicle,
)
from ferry_deck_index.strait_epoch_table import StraitEpochTableService
from ferry_deck_index.typhoon_halt_revert import TyphoonAlert, TyphoonHaltRevertService
from ferry_deck_index.voyage_delta_feeder import VoyageDeltaFeederService

ROOT = Path(__file__).resolve().parents[1]


def _vehicle(
    vehicle_id: str,
    axle_t: float = 10.0,
    height_m: float = 4.0,
    kind: str = "NORMAL",
    require_reefer: bool = False,
    require_hazmat: bool = False,
    latest_acceptable_arrival: str | None = "2026-12-02T09:30:00+00:00",
) -> FleetVehicle:
    return FleetVehicle(
        vehicle_id=vehicle_id,
        axle_t=axle_t,
        height_m=height_m,
        kind=kind,  # type: ignore[arg-type]
        require_reefer=require_reefer,
        require_hazmat=require_hazmat,
        latest_acceptable_arrival=latest_acceptable_arrival,
    )


class TestFleetStowagePlanner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.seed = json.loads((ROOT / "sample_data" / "voyage_seed_deltas.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "fleet.db")
        self.epoch_svc = StraitEpochTableService(self.wal, self.policy)
        self.seg_svc = DeckDualSegmentsService(self.epoch_svc)
        self.feeder = VoyageDeltaFeederService()
        self.slots = list(self.feeder.ingest_batch(self.seed["deltas"]).accepted)
        self.seg_svc.stage_and_publish_epoch(
            epoch_id="ep-fleet-1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            slots=self.slots,
        )
        self.planner = FleetStowagePlannerService(self.wal, self.epoch_svc, self.seg_svc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---------------------------------------------------- single verdict & constraints
    def test_bookable_fleet_returns_single_verdict_and_occupancy(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F1",
            route_code="QH-HY",
            idempotency_key="k1",
            vehicles=(
                _vehicle("A", axle_t=12.0, height_m=4.3, require_reefer=True),
                _vehicle("B", axle_t=2.0, height_m=1.9, latest_acceptable_arrival=None),
            ),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        self.assertEqual(res.state, "ADJUDICATED")
        self.assertEqual(res.allocated_vehicle_count, 2)
        self.assertEqual(len(res.allocations), 2)
        # Every occupied deck stays within its rated remainder.
        for occ in res.occupancy_ledger:
            self.assertLessEqual(occ.occupied, occ.berth_remainder_before)
            self.assertGreaterEqual(occ.berth_remainder_after, 0)
            self.assertEqual(
                occ.berth_remainder_before - occ.occupied,
                occ.berth_remainder_after,
            )

    def test_axle_height_coldchain_hazmat_constraints_filter_decks(self) -> None:
        # Reefer truck cannot use UPPER-CAR-B (no reefer, axle cap 2.5t, height 2.1m).
        req = FleetBatchRequest(
            fleet_id="F2",
            route_code="QH-HY",
            idempotency_key="k2",
            vehicles=(_vehicle("R1", axle_t=11.0, height_m=4.2, require_reefer=True),),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        self.assertEqual(res.allocations[0].deck_id, "MAIN-TRUCK-A")
        self.assertIn("REEFER_OK", res.allocations[0].constraint_tags)

        # Impossible axle load yields a NOT_BOOKABLE quarantine with zero ledger mutation.
        req_bad = FleetBatchRequest(
            fleet_id="F2B",
            route_code="QH-HY",
            idempotency_key="k2b",
            vehicles=(_vehicle("H1", axle_t=99.0, height_m=9.9),),
        )
        bad = self.planner.adjudicate(req_bad)
        self.assertEqual(bad.verdict, "NOT_BOOKABLE")
        self.assertEqual(bad.state, "QUARANTINED")
        self.assertEqual(bad.quarantine.reason_code, "ERR_NO_FEASIBLE_DECK")
        self.assertEqual(bad.occupancy_ledger, ())

    def test_half_open_arrival_window_deadline_is_enforced(self) -> None:
        # Deadline at exactly 08:00 excludes VOY-QH-0830 (departs 08:30); only 0800 fits.
        req = FleetBatchRequest(
            fleet_id="F3",
            route_code="QH-HY",
            idempotency_key="k3",
            vehicles=(_vehicle("W1", latest_acceptable_arrival="2026-12-02T08:00:00+00:00"),),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        self.assertEqual(res.allocations[0].sailing_id, "VOY-QH-0800")

        # A deadline before the earliest feasible departure makes the whole batch not bookable.
        req_early = FleetBatchRequest(
            fleet_id="F3B",
            route_code="QH-HY",
            idempotency_key="k3b",
            vehicles=(_vehicle("W2", latest_acceptable_arrival="2026-12-02T07:00:00+00:00"),),
        )
        early = self.planner.adjudicate(req_early)
        self.assertEqual(early.verdict, "NOT_BOOKABLE")

    # ---------------------------------------------------- recycle cap & keep-together
    def test_recycle_subbatch_cap_breach_is_quarantined(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F4",
            route_code="QH-HY",
            idempotency_key="k4",
            recycle_cap=1,
            vehicles=(
                _vehicle("RC1", kind="RECYCLE"),
                _vehicle("RC2", kind="RECYCLE"),
            ),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "NOT_BOOKABLE")
        self.assertEqual(res.quarantine.reason_code, "ERR_RECYCLE_CAP_EXCEEDED")

    def test_keep_together_forces_single_sailing(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F5",
            route_code="QH-HY",
            idempotency_key="k5",
            keep_together=True,
            vehicles=(_vehicle("T1"), _vehicle("T2"), _vehicle("T3")),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        self.assertEqual(len(res.split_sailing_ids), 1)
        self.assertIn("KEEP_TOGETHER_SAME_SAILING", res.notes)

    def test_split_mode_allows_early_boat_crossing_flag(self) -> None:
        # Lead vehicle forced onto the 0830 boat; a second light vehicle takes the earlier 0800.
        req = FleetBatchRequest(
            fleet_id="F6",
            route_code="QH-HY",
            idempotency_key="k6",
            vehicles=(
                _vehicle("LEAD", require_hazmat=True),  # only VOY-QH-0830 is hazmat-capable
                _vehicle("EARLY", axle_t=2.0, height_m=1.9),
            ),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        early = next(a for a in res.allocations if a.vehicle_id == "EARLY")
        lead = next(a for a in res.allocations if a.vehicle_id == "LEAD")
        self.assertTrue(early.is_early_crossing)
        self.assertFalse(lead.is_early_crossing)
        self.assertEqual(early.sailing_id, "VOY-QH-0800")
        self.assertEqual(lead.sailing_id, "VOY-QH-0830")

    # ---------------------------------------------------- capacity & rated total guards
    def test_sailing_deck_total_never_exceeds_remainder_under_oversubscription(self) -> None:
        # VOY-QH-0830 MAIN-TRUCK-A has only 26 free hazmat berths; 27 trucks must be rejected.
        vehicles = tuple(_vehicle(f"OV{i}", require_hazmat=True) for i in range(27))
        req = FleetBatchRequest(
            fleet_id="F7",
            route_code="QH-HY",
            idempotency_key="k7",
            vehicles=vehicles,
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "NOT_BOOKABLE")
        self.assertIn(res.quarantine.reason_code, ("ERR_OVERSUBSCRIBE_DECK", "ERR_NO_FEASIBLE_DECK"))
        # No partial occupancy survives a failed batch.
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 26)

    def test_sequential_batches_cannot_oversubscribe_same_deck(self) -> None:
        # First batch consumes 25 of the 26 hazmat berths.
        first = FleetBatchRequest(
            fleet_id="F8A",
            route_code="QH-HY",
            idempotency_key="k8a",
            vehicles=tuple(_vehicle(f"A{i}", require_hazmat=True) for i in range(25)),
        )
        r1 = self.planner.adjudicate(first)
        self.assertEqual(r1.verdict, "BOOKABLE")
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 1)

        # Second batch wants 2 hazmat trucks but only 1 remains -> isolated, no deduction.
        second = FleetBatchRequest(
            fleet_id="F8B",
            route_code="QH-HY",
            idempotency_key="k8b",
            vehicles=(_vehicle("B1", require_hazmat=True), _vehicle("B2", require_hazmat=True)),
        )
        r2 = self.planner.adjudicate(second)
        self.assertEqual(r2.verdict, "NOT_BOOKABLE")
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 1)

    def test_rated_total_is_never_overwritten_by_occupancy(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F9",
            route_code="QH-HY",
            idempotency_key="k9",
            vehicles=(_vehicle("C1"),),
        )
        res = self.planner.adjudicate(req)
        occ = res.occupancy_ledger[0]
        # berth_total is the rated deck capacity and remains immutable across bookings.
        self.assertEqual(occ.berth_total, 40)
        self.assertLessEqual(occ.berth_remainder_after, occ.berth_total)

    # ---------------------------------------------------- idempotency & duplicate input
    def test_rerun_same_fleet_does_not_double_deduct(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F10",
            route_code="QH-HY",
            idempotency_key="k10",
            vehicles=(_vehicle("D1", require_hazmat=True),),
        )
        first = self.planner.adjudicate(req)
        remainder_after_first = self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A")
        second = self.planner.adjudicate(req)
        self.assertTrue(second.reused)
        self.assertEqual(second.allocated_vehicle_count, first.allocated_vehicle_count)
        self.assertEqual(
            self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"),
            remainder_after_first,
        )
        # Only one ACTIVE occupancy row exists for the idempotent batch.
        history = self.planner.history()
        self.assertEqual(len([h for h in history if h.fleet_id == "F10"]), 1)

    def test_duplicate_vehicle_id_is_quarantined(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F11",
            route_code="QH-HY",
            idempotency_key="k11",
            vehicles=(_vehicle("DUP"), _vehicle("DUP")),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "NOT_BOOKABLE")
        self.assertEqual(res.quarantine.reason_code, "ERR_DUPLICATE_VEHICLE_ID")

    # ---------------------------------------------------- halt rollback recovery
    def test_halt_rollback_invalidates_occupancy_and_recomputes_remainder(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F12",
            route_code="QH-HY",
            idempotency_key="k12",
            vehicles=tuple(_vehicle(f"E{i}", require_hazmat=True) for i in range(4)),
        )
        res = self.planner.adjudicate(req)
        self.assertEqual(res.verdict, "BOOKABLE")
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 22)

        typhoon = TyphoonHaltRevertService(self.epoch_svc, self.seg_svc, fleet_planner=self.planner)
        alert = TyphoonAlert(
            alert_id="TYPH-FLEET",
            corridor="QH-HY",
            wind_force=11,
            wave_height_m=5.0,
            alert_start="2026-12-02T07:45:00+00:00",
            alert_end="2026-12-02T10:00:00+00:00",
            reason="Fleet occupancy invalidation",
        )
        receipt = typhoon.execute_halt_revert(alert)
        self.assertEqual(receipt.status, "REVERTED")
        report = typhoon.last_halt_reconcile_report
        self.assertIsNotNone(report)
        self.assertIn("F12", report.affected_fleet_ids)
        self.assertEqual(report.released_berth_total, 4)
        self.assertEqual(report.dangling_occupancy, 0)
        self.assertTrue(report.remainder_recomputed)

        # The halted sailing is tombstoned, so its effective remainder is now zero and the
        # released occupancy can never be double deducted. A fresh fleet on the same corridor
        # can no longer book the halted sailing, and its remainder stays at zero.
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 0)
        follow_up = FleetBatchRequest(
            fleet_id="F12-FOLLOWUP",
            route_code="QH-HY",
            idempotency_key="k12-follow",
            vehicles=(_vehicle("E-NEW", require_hazmat=True),),
        )
        follow_res = self.planner.adjudicate(follow_up)
        self.assertFalse(follow_res.reused)
        self.assertEqual(follow_res.verdict, "NOT_BOOKABLE")
        # Replaying the original idempotent key still returns the stored verdict without a
        # second deduction (remainder remains zero, no new ACTIVE occupancy rows).
        replay = self.planner.adjudicate(req)
        self.assertTrue(replay.reused)
        self.assertEqual(self.planner.effective_remainder("VOY-QH-0830", "MAIN-TRUCK-A"), 0)

    def test_dangling_occupancy_is_zero_after_reconcile_on_unrelated_halt(self) -> None:
        req = FleetBatchRequest(
            fleet_id="F13",
            route_code="YT-DL",
            idempotency_key="k13",
            vehicles=(_vehicle("Y1", axle_t=11.0, height_m=4.1, require_reefer=True),),
        )
        self.planner.adjudicate(req)
        report = self.planner.reconcile_halt(frozenset({"VOY-QH-0830"}))
        # YT-DL booking is untouched by a QH-HY halt and remains active with zero dangling.
        self.assertEqual(report.dangling_occupancy, 0)
        self.assertEqual(report.released_berth_total, 0)
        self.assertEqual(self.planner.effective_remainder("VOY-YT-0900", "LOWER-HOLD-C"), 13)


if __name__ == "__main__":
    unittest.main()
