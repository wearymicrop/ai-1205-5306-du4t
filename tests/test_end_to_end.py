"""End-to-end integration tests for ferry_deck_index CLI, REST route server, and WAL rollback."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ferry_deck_index.server import start_ferry_server

ROOT = Path(__file__).resolve().parents[1]


class TestEndToEndFerryDeckIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e_ferry.db"
        self.policy_path = ROOT / "configs" / "strait_index_policy.json"
        self.seed_path = ROOT / "sample_data" / "voyage_seed_deltas.json"
        self.srv = start_ferry_server("127.0.0.1", 0, self.db_path, self.policy_path, self.seed_path)
        self.port = self.srv.server_address[1]
        self._th = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._th.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._th.join(timeout=2)
        self._tmp.cleanup()

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(url, data=raw, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_and_routes_table(self) -> None:
        code, health = self._call("GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(health["active_epoch"], "ep-strait-001")

        rc, routes = self._call("GET", "/routes")
        self.assertEqual(rc, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/search", paths)
        self.assertIn("/api/typhoon/revert", paths)

    def test_http_ingest_publish_search_and_typhoon_revert_flow(self) -> None:
        c_ing, ing = self._call(
            "POST",
            "/api/delta/ingest",
            {
                "deltas": [
                    {
                        "sailing_id": "VOY-QH-0830",
                        "deck_id": "MAIN-TRUCK-A",
                        "seq_no": 2,
                        "op": "UPSERT",
                        "route_code": "QH-HY",
                        "port_pair": "HAIAN-XIUYING",
                        "deck_zone": "MAIN_TRUCK",
                        "vehicle_class": "HEAVY_FREIGHT",
                        "max_axle_t": 16.0,
                        "lane_height_m": 4.8,
                        "berth_total": 36,
                        "berth_free": 30,
                        "reefer_power": True,
                        "hazmat_allowed": True,
                        "board_start": "2026-12-02T08:00:00+00:00",
                        "depart_end": "2026-12-02T08:30:00+00:00",
                    }
                ]
            },
        )
        self.assertEqual(c_ing, 200)
        self.assertEqual(ing["accepted_count"], 1)

        c_pub, pub = self._call(
            "POST",
            "/api/epoch/publish",
            {
                "epoch_id": "ep-strait-002",
                "effective_from": "2026-12-08T00:00:00+00:00",
                "effective_until": "2026-12-15T00:00:00+00:00",
                "expected_epoch": "ep-strait-001",
            },
        )
        self.assertEqual(c_pub, 200)
        self.assertEqual(pub["active_epoch"]["epoch_id"], "ep-strait-002")

        # Typhoon halts QH-HY sailings and rolls back to ep-strait-001
        c_rev, rev = self._call(
            "POST",
            "/api/typhoon/revert",
            {
                "alert_id": "TYPH-HTTP-1",
                "corridor": "QH-HY",
                "wind_force": 11,
                "wave_height_m": 5.2,
                "alert_start": "2026-12-02T07:45:00+00:00",
                "alert_end": "2026-12-02T09:00:00+00:00",
            },
        )
        self.assertEqual(c_rev, 200)
        self.assertEqual(rev["receipt"]["active_epoch_after"], "ep-strait-001")
        self.assertTrue(rev["dangling_check"]["zero_dangling"])

        # Search QH-HY now returns EMPTY_NO_HITS; YT-DL stays active
        c_s1, s1 = self._call(
            "POST",
            "/api/search",
            {
                "route_code": "QH-HY",
                "req_axle_t": 10.0,
                "req_height_m": 4.0,
                "window_start": "2026-12-02T07:00:00+00:00",
                "window_end": "2026-12-02T09:00:00+00:00",
            },
        )
        self.assertEqual(c_s1, 200)
        self.assertEqual(s1["status"], "EMPTY_NO_HITS")

        c_par, par = self._call("GET", "/api/parity/report")
        self.assertEqual(c_par, 200)
        self.assertTrue(par["latest_audit"]["conservation"]["conserved"])

    def test_http_optimistic_epoch_conflict_returns_409(self) -> None:
        code, err = self._call(
            "POST",
            "/api/epoch/publish",
            {
                "epoch_id": "ep-stale-conflict",
                "effective_from": "2026-12-08T00:00:00+00:00",
                "effective_until": "2026-12-15T00:00:00+00:00",
                "expected_epoch": "ep-wrong-id",
            },
        )
        self.assertEqual(code, 409)
        self.assertEqual(err["current_epoch"], "ep-strait-001")

    def test_http_gc_sweep_endpoint(self) -> None:
        code, rep = self._call(
            "POST",
            "/api/gc/sweep",
            {"watermark_utc": "2026-12-02T08:00:00+00:00"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(rep["dangling_check"]["zero_dangling"])

    def test_http_fleet_adjudicate_idempotency_and_history(self) -> None:
        body = {
            "fleet_id": "FLEET-E2E-1",
            "route_code": "QH-HY",
            "idempotency_key": "idem-e2e-1",
            "keep_together": False,
            "vehicles": [
                {
                    "vehicle_id": "EV-1",
                    "axle_t": 12.0,
                    "height_m": 4.3,
                    "kind": "NORMAL",
                    "require_reefer": True,
                    "latest_acceptable_arrival": "2026-12-02T08:30:00+00:00",
                },
                {
                    "vehicle_id": "EV-2",
                    "axle_t": 2.0,
                    "height_m": 1.9,
                    "kind": "NORMAL",
                    "latest_acceptable_arrival": "2026-12-02T09:30:00+00:00",
                },
            ],
        }
        c1, r1 = self._call("POST", "/api/fleet/adjudicate", body)
        self.assertEqual(c1, 200)
        self.assertEqual(r1["verdict"], "BOOKABLE")
        self.assertEqual(r1["allocated_vehicle_count"], 2)
        self.assertFalse(r1["reused"])
        occupied_first = sum(o["occupied"] for o in r1["occupancy_ledger"])

        # Replaying the same (fleet_id, idempotency_key) returns the stored verdict, no double deduct.
        c2, r2 = self._call("POST", "/api/fleet/adjudicate", body)
        self.assertEqual(c2, 200)
        self.assertTrue(r2["reused"])
        self.assertEqual(
            sum(o["occupied"] for o in r2["occupancy_ledger"]),
            occupied_first,
        )

        c_hist, hist = self._call("GET", "/api/fleet/history")
        self.assertEqual(c_hist, 200)
        self.assertEqual(len([h for h in hist["results"] if h["fleet_id"] == "FLEET-E2E-1"]), 1)

    def test_http_fleet_quarantine_oversubscription_is_isolated(self) -> None:
        body = {
            "fleet_id": "FLEET-E2E-BAD",
            "route_code": "QH-HY",
            "idempotency_key": "idem-e2e-bad",
            "recycle_cap": 1,
            "vehicles": [
                {"vehicle_id": "BV-1", "axle_t": 12.0, "height_m": 4.3, "kind": "RECYCLE"},
                {"vehicle_id": "BV-2", "axle_t": 12.0, "height_m": 4.3, "kind": "RECYCLE"},
            ],
        }
        code, res = self._call("POST", "/api/fleet/adjudicate", body)
        self.assertEqual(code, 200)
        self.assertEqual(res["verdict"], "NOT_BOOKABLE")
        self.assertEqual(res["state"], "QUARANTINED")
        self.assertEqual(res["quarantine"]["reason_code"], "ERR_RECYCLE_CAP_EXCEEDED")
        self.assertEqual(res["occupancy_ledger"], [])

        c_hist, hist = self._call("GET", "/api/fleet/history")
        self.assertEqual(c_hist, 200)
        self.assertEqual(len(hist["quarantine"]), 1)
        self.assertEqual(hist["quarantine"][0]["fleet_id"], "FLEET-E2E-BAD")

    def test_http_fleet_occupancy_released_on_typhoon_halt(self) -> None:
        body = {
            "fleet_id": "FLEET-E2E-HALT",
            "route_code": "QH-HY",
            "idempotency_key": "idem-e2e-halt",
            "vehicles": [
                {
                    "vehicle_id": "HV-1",
                    "axle_t": 13.0,
                    "height_m": 4.5,
                    "require_hazmat": True,
                    "latest_acceptable_arrival": "2026-12-02T09:30:00+00:00",
                }
            ],
        }
        c_book, booked = self._call("POST", "/api/fleet/adjudicate", body)
        self.assertEqual(c_book, 200)
        self.assertEqual(booked["verdict"], "BOOKABLE")

        c_rev, rev = self._call(
            "POST",
            "/api/typhoon/revert",
            {
                "alert_id": "TYPH-E2E-FLEET",
                "corridor": "QH-HY",
                "wind_force": 11,
                "wave_height_m": 5.2,
                "alert_start": "2026-12-02T07:45:00+00:00",
                "alert_end": "2026-12-02T09:00:00+00:00",
            },
        )
        self.assertEqual(c_rev, 200)
        self.assertEqual(rev["receipt"]["status"], "REVERTED")
        self.assertTrue(rev["dangling_check"]["zero_dangling"])

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        env = {"PYTHONPATH": str(ROOT / "src")}
        p1 = subprocess.run(
            [sys.executable, "-m", "ferry_deck_index.cli", "--db-path", str(Path(self._tmp.name) / "c1.db"), "demo"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["mode"], "demo")
        self.assertEqual(len(d1["search_results"]), 3)
        self.assertTrue(d1["parity_audit"]["conservation"]["conserved"])

        p2 = subprocess.run(
            [sys.executable, "-m", "ferry_deck_index.cli", "--db-path", str(Path(self._tmp.name) / "c2.db"), "degraded"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        d2 = json.loads(p2.stdout)
        self.assertEqual(d2["mode"], "degraded")
        self.assertEqual(len(d2["bad_deltas_quarantined"]), 2)
        self.assertTrue(d2["dangling_check"]["zero_dangling"])
        self.assertEqual(d2["empty_query_result"]["status"], "EMPTY_NO_HITS")
        self.assertTrue(d2["parity_audit"]["conservation"]["conserved"])

    def test_cli_search_and_typhoon_revert_subcommands(self) -> None:
        cli_db = Path(self._tmp.name) / "c3.db"
        env = {"PYTHONPATH": str(ROOT / "src")}
        r1 = subprocess.run(
            [
                sys.executable,
                "-m",
                "ferry_deck_index.cli",
                "--db-path",
                str(cli_db),
                "search",
                "--route",
                "YT-DL",
                "--axle-t",
                "11.0",
                "--height-m",
                "4.1",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        s_json = json.loads(r1.stdout)
        self.assertEqual(s_json["status"], "OK")
        self.assertEqual(s_json["candidates"][0]["sailing_id"], "VOY-YT-0900")

        r2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "ferry_deck_index.cli",
                "--db-path",
                str(cli_db),
                "typhoon-revert",
                "--corridor",
                "YT-DL",
                "--wind-force",
                "10",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        rev_json = json.loads(r2.stdout)
        self.assertEqual(rev_json["receipt"]["status"], "REVERTED")
        self.assertTrue(rev_json["dangling_check"]["zero_dangling"])

    def test_cli_fleet_subcommand_bookable_and_quarantine(self) -> None:
        env = {"PYTHONPATH": str(ROOT / "src")}
        r1 = subprocess.run(
            [
                sys.executable,
                "-m",
                "ferry_deck_index.cli",
                "--db-path",
                str(Path(self._tmp.name) / "fleet1.db"),
                "fleet",
                "--fleet-id",
                "FLEET-QH-SPLIT-01",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        bookable = json.loads(r1.stdout)
        self.assertEqual(bookable["verdict"], "BOOKABLE")
        self.assertEqual(bookable["allocated_vehicle_count"], 4)
        self.assertGreaterEqual(len(bookable["occupancy_ledger"]), 1)

        r2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "ferry_deck_index.cli",
                "--db-path",
                str(Path(self._tmp.name) / "fleet2.db"),
                "fleet",
                "--fleet-id",
                "FLEET-QH-QUARANTINE-03",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        quarantined = json.loads(r2.stdout)
        self.assertEqual(quarantined["verdict"], "NOT_BOOKABLE")
        self.assertEqual(quarantined["state"], "QUARANTINED")
        self.assertEqual(quarantined["quarantine"]["reason_code"], "ERR_RECYCLE_CAP_EXCEEDED")


if __name__ == "__main__":
    unittest.main()
