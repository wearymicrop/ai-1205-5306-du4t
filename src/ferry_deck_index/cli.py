"""Command-line interface for Ro-Ro ferry deck indexing and typhoon halt rollback."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .core.strait_sqlite import StraitWalRing
from .crossing_query_exec.contracts import CrossingQuery
from .crossing_query_exec.service import CrossingQueryExecService
from .deck_dual_segments.service import DeckDualSegmentsService
from .ferry_parity_log.service import FerryParityLogService
from .fleet_stowage_planner import FleetBatchRequest, FleetStowagePlannerService, FleetVehicle
from .stale_sailing_gc.service import StaleSailingGcService
from .strait_epoch_table.service import StraitEpochTableService
from .typhoon_halt_revert.contracts import TyphoonAlert
from .typhoon_halt_revert.service import TyphoonHaltRevertService
from .voyage_delta_feeder.service import VoyageDeltaFeederService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class FerryEngineBundle:
    """Wired 8-module runtime sharing a single StraitWalRing."""

    def __init__(self, db_path: str | Path, policy_path: str | Path, seed_path: str | Path) -> None:
        policy = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        seed = json.loads(Path(seed_path).read_text(encoding="utf-8"))
        self.wal = StraitWalRing(db_path, ring_capacity=int(policy.get("epoch_ring_capacity", 16)))
        self.feeder = VoyageDeltaFeederService()
        self.epoch_table = StraitEpochTableService(self.wal, policy)
        self.segments = DeckDualSegmentsService(self.epoch_table)
        self.query_exec = CrossingQueryExecService(self.epoch_table, self.segments)
        self.fleet_planner = FleetStowagePlannerService(self.wal, self.epoch_table, self.segments)
        self.typhoon = TyphoonHaltRevertService(
            self.epoch_table, self.segments, fleet_planner=self.fleet_planner
        )
        self.gc = StaleSailingGcService(self.epoch_table, self.segments)
        self.parity = FerryParityLogService(self.wal, self.epoch_table, self.segments)

        # Bootstrap initial seed epoch if WAL pointer is empty
        ingest_res = self.feeder.ingest_batch(seed["deltas"])
        if self.epoch_table.active_epoch() is None:
            self.segments.stage_and_publish_epoch(
                epoch_id=str(seed["epoch_id"]),
                effective_from=str(seed["effective_from"]),
                effective_until=str(seed["effective_until"]),
                slots=list(ingest_res.accepted),
                expected_epoch=None,
            )
        else:
            ptr = self.epoch_table.active_epoch()
            if ptr is not None:
                self.segments.ensure_snapshot_for_epoch(
                    ptr.epoch_id,
                    self.feeder.current_slots(),
                    halted_sailings=frozenset(ptr.halted_sailings),
                )


def _cmd_demo(bundle: FerryEngineBundle, root: Path) -> dict[str, Any]:
    queries_raw = json.loads((root / "sample_data" / "crossing_queries_normal.json").read_text(encoding="utf-8"))
    queries = [
        CrossingQuery(
            query_id=str(q["query_id"]),
            route_code=str(q["route_code"]),
            deck_zone=q.get("deck_zone"),
            req_axle_t=float(q["req_axle_t"]),
            req_height_m=float(q["req_height_m"]),
            require_reefer=bool(q.get("require_reefer", False)),
            require_hazmat=bool(q.get("require_hazmat", False)),
            window_start=str(q["window_start"]),
            window_end=str(q["window_end"]),
        )
        for q in queries_raw
    ]
    results = [res.to_dict() for res in bundle.query_exec.search_batch(queries)]
    audit = bundle.parity.audit_and_record(bundle.feeder.current_slots(), expired_sailings=bundle.gc.expired_sailings)
    return {
        "mode": "demo",
        "active_epoch": bundle.epoch_table.active_epoch().to_dict(),  # type: ignore[union-attr]
        "search_results": results,
        "parity_audit": audit.to_dict(),
    }


def _cmd_degraded(bundle: FerryEngineBundle, root: Path) -> dict[str, Any]:
    deg = json.loads((root / "sample_data" / "typhoon_degraded_events.json").read_text(encoding="utf-8"))
    bad_ingest = bundle.feeder.ingest_batch(deg["bad_deltas"])

    # Stage an incremental epoch before typhoon strikes, then revert back to seed epoch
    cur_ptr = bundle.epoch_table.active_epoch()
    assert cur_ptr is not None
    extra_res = bundle.feeder.ingest_batch(
        [
            {
                "sailing_id": "VOY-QH-0800",
                "deck_id": "MAIN-TRUCK-A",
                "seq_no": 2,
                "op": "UPSERT",
                "route_code": "QH-HY",
                "port_pair": "HAIAN-XIUYING",
                "deck_zone": "MAIN_TRUCK",
                "vehicle_class": "HEAVY_FREIGHT",
                "max_axle_t": 14.0,
                "lane_height_m": 4.6,
                "berth_total": 40,
                "berth_free": 22,
                "reefer_power": True,
                "hazmat_allowed": False,
                "board_start": "2026-12-02T07:30:00+00:00",
                "depart_end": "2026-12-02T08:00:00+00:00",
                "corridor_popularity": 1.4,
            }
        ]
    )
    if extra_res.accepted:
        existing_ids = {ep.epoch_id for ep in bundle.epoch_table.ring_history()}
        deg_idx = 2
        deg_epoch_id = f"ep-strait-deg-{deg_idx:03d}"
        while deg_epoch_id in existing_ids:
            deg_idx += 1
            deg_epoch_id = f"ep-strait-deg-{deg_idx:03d}"
        bundle.segments.stage_and_publish_epoch(
            epoch_id=deg_epoch_id,
            effective_from="2026-12-02T00:00:00+00:00",
            effective_until="2026-12-09T00:00:00+00:00",
            slots=bundle.feeder.current_slots(),
            expected_epoch=cur_ptr.epoch_id,
        )

    alert_raw = deg["typhoon_alert"]
    alert = TyphoonAlert(
        alert_id=str(alert_raw["alert_id"]),
        corridor=str(alert_raw["corridor"]),
        wind_force=int(alert_raw["wind_force"]),
        wave_height_m=float(alert_raw["wave_height_m"]),
        alert_start=str(alert_raw["alert_start"]),
        alert_end=str(alert_raw["alert_end"]),
        reason=str(alert_raw["reason"]),
    )
    revert_receipt = bundle.typhoon.execute_halt_revert(alert)
    dangling = bundle.gc.check_dangling()

    eq = deg["empty_query"]
    empty_res = bundle.query_exec.search(
        CrossingQuery(
            query_id=str(eq["query_id"]),
            route_code=str(eq["route_code"]),
            deck_zone=eq.get("deck_zone"),
            req_axle_t=float(eq["req_axle_t"]),
            req_height_m=float(eq["req_height_m"]),
            require_reefer=bool(eq["require_reefer"]),
            require_hazmat=bool(eq["require_hazmat"]),
            window_start=str(eq["window_start"]),
            window_end=str(eq["window_end"]),
        )
    )
    audit = bundle.parity.audit_and_record(bundle.feeder.current_slots(), expired_sailings=bundle.gc.expired_sailings)
    return {
        "mode": "degraded",
        "bad_deltas_quarantined": bad_ingest.to_dict()["rejected"],
        "typhoon_revert_receipt": revert_receipt.to_dict(),
        "dangling_check": dangling.to_dict(),
        "empty_query_result": empty_res.to_dict(),
        "parity_audit": audit.to_dict(),
    }


def _build_fleet_request(raw: dict[str, Any]) -> FleetBatchRequest:
    vehicles = tuple(
        FleetVehicle(
            vehicle_id=str(v["vehicle_id"]),
            axle_t=float(v["axle_t"]),
            height_m=float(v["height_m"]),
            kind=str(v.get("kind", "NORMAL")).upper(),  # type: ignore[arg-type]
            require_reefer=bool(v.get("require_reefer", False)),
            require_hazmat=bool(v.get("require_hazmat", False)),
            latest_acceptable_arrival=v.get("latest_acceptable_arrival"),
        )
        for v in raw["vehicles"]
    )
    return FleetBatchRequest(
        fleet_id=str(raw["fleet_id"]),
        route_code=str(raw["route_code"]).upper(),
        vehicles=vehicles,
        keep_together=bool(raw.get("keep_together", False)),
        recycle_cap=raw.get("recycle_cap"),
        idempotency_key=raw.get("idempotency_key"),
    )


def _cmd_fleet(bundle: FerryEngineBundle, args: argparse.Namespace, root: Path) -> dict[str, Any]:
    if args.request_file:
        raw = json.loads(Path(args.request_file).read_text(encoding="utf-8"))
    else:
        raw = json.loads((root / "sample_data" / "fleet_stowage_requests.json").read_text(encoding="utf-8"))
        if args.fleet_id:
            raw = next(item for item in raw["requests"] if item["fleet_id"] == args.fleet_id)
    request = _build_fleet_request(raw)
    return bundle.fleet_planner.adjudicate(request).to_dict()


def _cmd_search(args: argparse.Namespace, bundle: FerryEngineBundle) -> dict[str, Any]:
    q = CrossingQuery(
        query_id=args.query_id,
        route_code=args.route,
        deck_zone=args.zone,
        req_axle_t=args.axle_t,
        req_height_m=args.height_m,
        require_reefer=args.reefer,
        require_hazmat=args.hazmat,
        window_start=args.window_start,
        window_end=args.window_end,
    )
    return bundle.query_exec.search(q).to_dict()


def _cmd_typhoon_revert(args: argparse.Namespace, bundle: FerryEngineBundle) -> dict[str, Any]:
    alert = TyphoonAlert(
        alert_id=args.alert_id,
        corridor=args.corridor,
        wind_force=args.wind_force,
        wave_height_m=args.wave_height_m,
        alert_start=args.alert_start,
        alert_end=args.alert_end,
        reason="CLI typhoon halt revert",
    )
    receipt = bundle.typhoon.execute_halt_revert(alert)
    dangling = bundle.gc.check_dangling()
    audit = bundle.parity.audit_and_record(bundle.feeder.current_slots(), expired_sailings=bundle.gc.expired_sailings)
    return {
        "receipt": receipt.to_dict(),
        "dangling_check": dangling.to_dict(),
        "parity_audit": audit.to_dict(),
    }


def build_cli_parser() -> argparse.ArgumentParser:
    root = _project_root()
    parser = argparse.ArgumentParser(prog="ferry-deck-index", description="Cross-strait Ro-Ro ferry deck index CLI")
    parser.add_argument("--db-path", default=os.environ.get("FERRY_DECK_DB_PATH", ""))
    parser.add_argument(
        "--policy-path",
        default=os.environ.get("FERRY_DECK_POLICY_PATH", str(root / "configs" / "strait_index_policy.json")),
    )
    parser.add_argument(
        "--seed-path",
        default=os.environ.get("FERRY_DECK_SEED_PATH", str(root / "sample_data" / "voyage_seed_deltas.json")),
    )
    sub = parser.add_subparsers(dest="subcmd", required=True)
    sub.add_parser("demo", help="Run normal Ro-Ro crossing search and berth parity audit")
    sub.add_parser("degraded", help="Run malformed delta quarantine, typhoon halt revert, and empty query test")

    p_search = sub.add_parser("search", help="Search active Ro-Ro ferry berths")
    p_search.add_argument("--query-id", default="CLI-FQ1")
    p_search.add_argument("--route", required=True)
    p_search.add_argument("--zone", default=None)
    p_search.add_argument("--axle-t", type=float, default=10.0)
    p_search.add_argument("--height-m", type=float, default=4.0)
    p_search.add_argument("--reefer", action="store_true")
    p_search.add_argument("--hazmat", action="store_true")
    p_search.add_argument("--window-start", default="2026-12-02T07:00:00+00:00")
    p_search.add_argument("--window-end", default="2026-12-02T11:00:00+00:00")

    p_rev = sub.add_parser("typhoon-revert", help="Trigger typhoon halt and rollback affected sailings")
    p_rev.add_argument("--alert-id", default="TYPH-CLI-01")
    p_rev.add_argument("--corridor", required=True)
    p_rev.add_argument("--wind-force", type=int, default=10)
    p_rev.add_argument("--wave-height-m", type=float, default=4.5)
    p_rev.add_argument("--alert-start", default="2026-12-02T07:45:00+00:00")
    p_rev.add_argument("--alert-end", default="2026-12-02T11:00:00+00:00")

    p_fleet = sub.add_parser("fleet", help="Adjudicate a whole-fleet batch stowage request")
    p_fleet.add_argument("--request-file", default=None)
    p_fleet.add_argument("--fleet-id", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    root = _project_root()
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        db_path = args.db_path
        if not db_path:
            tmp_dir = tempfile.TemporaryDirectory()
            db_path = str(Path(tmp_dir.name) / "ferry_cli.db")
        bundle = FerryEngineBundle(db_path, args.policy_path, args.seed_path)
        if args.subcmd == "demo":
            out = _cmd_demo(bundle, root)
        elif args.subcmd == "degraded":
            out = _cmd_degraded(bundle, root)
        elif args.subcmd == "search":
            out = _cmd_search(args, bundle)
        elif args.subcmd == "fleet":
            out = _cmd_fleet(bundle, args, root)
        else:
            out = _cmd_typhoon_revert(args, bundle)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
