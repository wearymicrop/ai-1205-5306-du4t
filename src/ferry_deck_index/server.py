"""Declarative REST route-table ThreadingHTTPServer for Ro-Ro ferry deck indexing."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .cli import FerryEngineBundle, _build_fleet_request
from .crossing_query_exec.contracts import CrossingQuery
from .strait_epoch_table.contracts import EpochConflictError
from .typhoon_halt_revert.contracts import TyphoonAlert

RouteHandler = Callable[[FerryEngineBundle, dict[str, Any]], tuple[int, dict[str, Any]]]


def _handle_healthz(bundle: FerryEngineBundle, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    ptr = bundle.epoch_table.active_epoch()
    return HTTPStatus.OK, {
        "status": "ok",
        "service": "ferry_deck_index",
        "active_epoch": ptr.epoch_id if ptr else None,
        "config_hash": ptr.config_hash if ptr else None,
        "halted_sailings": list(ptr.halted_sailings) if ptr else [],
    }


def _handle_routes(_bundle: FerryEngineBundle, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    manifest = [
        {"method": m, "path": p}
        for m, p in sorted(ROUTE_DISPATCH_TABLE.keys())
    ]
    return HTTPStatus.OK, {"routes": manifest}


def _handle_delta_ingest(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    frames = body.get("deltas", [])
    res = bundle.feeder.ingest_batch(list(frames))
    return HTTPStatus.OK, res.to_dict()


def _handle_epoch_publish(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    report = bundle.segments.stage_and_publish_epoch(
        epoch_id=str(body["epoch_id"]),
        effective_from=str(body["effective_from"]),
        effective_until=str(body["effective_until"]),
        slots=bundle.feeder.current_slots(),
        expected_epoch=body.get("expected_epoch"),
    )
    ptr = bundle.epoch_table.active_epoch()
    return HTTPStatus.OK, {
        "segment_report": report.to_dict(),
        "active_epoch": ptr.to_dict() if ptr else None,
    }


def _handle_search(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    q = CrossingQuery(
        query_id=str(body.get("query_id", "HTTP-FQ1")),
        route_code=str(body["route_code"]),
        deck_zone=body.get("deck_zone"),
        req_axle_t=float(body.get("req_axle_t", 10.0)),
        req_height_m=float(body.get("req_height_m", 4.0)),
        require_reefer=bool(body.get("require_reefer", False)),
        require_hazmat=bool(body.get("require_hazmat", False)),
        window_start=str(body["window_start"]),
        window_end=str(body["window_end"]),
        top_k=int(body.get("top_k", 10)),
        route_score_scale=float(body.get("route_score_scale", 1.0)),
    )
    return HTTPStatus.OK, bundle.query_exec.search(q).to_dict()


def _handle_typhoon_revert(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    alert = TyphoonAlert(
        alert_id=str(body["alert_id"]),
        corridor=str(body["corridor"]),
        wind_force=int(body["wind_force"]),
        wave_height_m=float(body["wave_height_m"]),
        alert_start=str(body["alert_start"]),
        alert_end=str(body["alert_end"]),
        reason=str(body.get("reason", "Typhoon halt alert")),
    )
    receipt = bundle.typhoon.execute_halt_revert(
        alert=alert,
        fallback_epoch_id=body.get("fallback_epoch_id"),
        expected_epoch=body.get("expected_epoch"),
    )
    dangling = bundle.gc.check_dangling()
    return HTTPStatus.OK, {
        "receipt": receipt.to_dict(),
        "dangling_check": dangling.to_dict(),
    }


def _handle_gc_sweep(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    watermark = str(body["watermark_utc"])
    rep = bundle.gc.sweep(watermark)
    return HTTPStatus.OK, rep.to_dict()


def _handle_fleet_adjudicate(bundle: FerryEngineBundle, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = _build_fleet_request(body)
    result = bundle.fleet_planner.adjudicate(request)
    return HTTPStatus.OK, result.to_dict()


def _handle_fleet_history(bundle: FerryEngineBundle, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {
        "results": [r.to_dict() for r in bundle.fleet_planner.history(limit=20)],
        "quarantine": [q.to_dict() for q in bundle.fleet_planner.quarantine_history(limit=20)],
    }


def _handle_parity_report(bundle: FerryEngineBundle, _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    audit = bundle.parity.audit_and_record(
        all_slots=bundle.feeder.current_slots(),
        expired_sailings=bundle.gc.expired_sailings,
    )
    return HTTPStatus.OK, {
        "latest_audit": audit.to_dict(),
        "history_count": len(bundle.parity.history(limit=20)),
    }


ROUTE_DISPATCH_TABLE: dict[tuple[str, str], RouteHandler] = {
    ("GET", "/healthz"): _handle_healthz,
    ("GET", "/routes"): _handle_routes,
    ("GET", "/api/parity/report"): _handle_parity_report,
    ("GET", "/api/fleet/history"): _handle_fleet_history,
    ("POST", "/api/delta/ingest"): _handle_delta_ingest,
    ("POST", "/api/epoch/publish"): _handle_epoch_publish,
    ("POST", "/api/search"): _handle_search,
    ("POST", "/api/typhoon/revert"): _handle_typhoon_revert,
    ("POST", "/api/gc/sweep"): _handle_gc_sweep,
    ("POST", "/api/fleet/adjudicate"): _handle_fleet_adjudicate,
}


class FerryDeckHttpHandler(BaseHTTPRequestHandler):
    """REST JSON HTTP handler dispatching against ROUTE_DISPATCH_TABLE."""

    bundle: FerryEngineBundle
    server_version = "FerryDeckIndex/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def _write_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path
        handler = ROUTE_DISPATCH_TABLE.get((method, path))
        if handler is None:
            self._write_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {method} {path}"})
            return
        body: dict[str, Any] = {}
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    parsed = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(parsed, dict):
                        raise ValueError("Request JSON must be an object")
                    body = parsed
            except Exception as exc:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": f"Malformed JSON: {exc}"})
                return
        try:
            status_code, resp_payload = handler(self.bundle, body)
            self._write_json(status_code, resp_payload)
        except EpochConflictError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "expected_epoch": exc.expected_epoch,
                    "current_epoch": exc.current_epoch,
                },
            )
        except (KeyError, ValueError) as exc:
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")


def start_ferry_server(
    host: str,
    port: int,
    db_path: str | Path,
    policy_path: str | Path,
    seed_path: str | Path,
) -> ThreadingHTTPServer:
    """Instantiate FerryEngineBundle and bind ThreadingHTTPServer."""
    bundle = FerryEngineBundle(db_path, policy_path, seed_path)
    cls = type("BoundFerryHandler", (FerryDeckHttpHandler,), {"bundle": bundle})
    return ThreadingHTTPServer((host, port), cls)


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Ferry Deck Index HTTP API")
    parser.add_argument("--host", default=os.environ.get("FERRY_DECK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FERRY_DECK_PORT", "18406")))
    parser.add_argument("--db-path", default=os.environ.get("FERRY_DECK_DB_PATH", ""))
    parser.add_argument(
        "--policy-path",
        default=os.environ.get("FERRY_DECK_POLICY_PATH", str(root / "configs" / "strait_index_policy.json")),
    )
    parser.add_argument(
        "--seed-path",
        default=os.environ.get("FERRY_DECK_SEED_PATH", str(root / "sample_data" / "voyage_seed_deltas.json")),
    )
    args = parser.parse_args(argv)
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    db_path = args.db_path
    if not db_path:
        tmp_dir = tempfile.TemporaryDirectory()
        db_path = str(Path(tmp_dir.name) / "ferry_server.db")
    srv = start_ferry_server(args.host, args.port, db_path, args.policy_path, args.seed_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
        if tmp_dir is not None:
            tmp_dir.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
