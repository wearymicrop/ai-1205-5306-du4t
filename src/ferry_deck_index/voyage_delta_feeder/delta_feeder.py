"""Incremental deck delta validator enforcing half-open boarding windows and seq monotonicity."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from .contracts import DeckSlotDelta, IngestBatchResult, RejectedDelta

VALID_OPS = frozenset({"UPSERT", "OCCUPY", "RELEASE", "HALT_SAILING"})


def parse_sailing_utc(text: str) -> datetime:
    """Parse sailing ISO timestamp into UTC aware datetime."""
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def is_in_half_open_sailing_window(instant_iso: str, board_start: str, depart_end: str) -> bool:
    """Verify instant falls inside half-open [board_start, depart_end) sailing window."""
    ts = parse_sailing_utc(instant_iso)
    start = parse_sailing_utc(board_start)
    end = parse_sailing_utc(depart_end)
    return start <= ts < end


def validate_and_dedup_deltas(
    raw_frames: list[Mapping[str, Any]],
    seq_watermarks: dict[tuple[str, str], int],
) -> IngestBatchResult:
    """Validate frame invariants, half-open windows, and monotonic seq_no watermarks."""
    accepted: list[DeckSlotDelta] = []
    rejected: list[RejectedDelta] = []

    for frame in raw_frames:
        sailing_id = str(frame.get("sailing_id", "")).strip()
        deck_id = str(frame.get("deck_id", "")).strip()
        seq_no = int(frame.get("seq_no", 0))
        op = str(frame.get("op", "")).upper().strip()

        if not sailing_id or not deck_id:
            rejected.append(RejectedDelta(sailing_id, deck_id, seq_no, "ERR_MISSING_KEY", "Missing sailing_id or deck_id"))
            continue
        if op not in VALID_OPS:
            rejected.append(RejectedDelta(sailing_id, deck_id, seq_no, "ERR_INVALID_OP", f"Unsupported op: {op}"))
            continue

        max_axle = float(frame.get("max_axle_t", 0.0))
        lane_height = float(frame.get("lane_height_m", 0.0))
        berth_total = int(frame.get("berth_total", 0))
        berth_free = int(frame.get("berth_free", 0))
        if max_axle <= 0.0 or lane_height <= 0.0:
            rejected.append(
                RejectedDelta(
                    sailing_id,
                    deck_id,
                    seq_no,
                    "ERR_NEGATIVE_DECK_SPEC",
                    f"Axle {max_axle}t and height {lane_height}m must be positive",
                )
            )
            continue
        if berth_total <= 0 or berth_free < 0 or berth_free > berth_total:
            rejected.append(
                RejectedDelta(
                    sailing_id,
                    deck_id,
                    seq_no,
                    "ERR_BERTH_BOUNDS",
                    f"berth_free={berth_free} outside [0, {berth_total}]",
                )
            )
            continue

        board_raw = str(frame.get("board_start", ""))
        depart_raw = str(frame.get("depart_end", ""))
        try:
            t_start = parse_sailing_utc(board_raw)
            t_end = parse_sailing_utc(depart_raw)
        except ValueError as exc:
            rejected.append(RejectedDelta(sailing_id, deck_id, seq_no, "ERR_BAD_TIMESTAMP", str(exc)))
            continue
        if t_end <= t_start:
            rejected.append(
                RejectedDelta(
                    sailing_id,
                    deck_id,
                    seq_no,
                    "ERR_INVERTED_WINDOW",
                    f"Half-open window [{board_raw}, {depart_raw}) is empty or reversed",
                )
            )
            continue

        key = (sailing_id, deck_id)
        last_seq = seq_watermarks.get(key, 0)
        if seq_no <= last_seq:
            rejected.append(
                RejectedDelta(
                    sailing_id,
                    deck_id,
                    seq_no,
                    "ERR_STALE_SEQUENCE",
                    f"Sequence {seq_no} <= watermark {last_seq}",
                )
            )
            continue

        seq_watermarks[key] = seq_no
        accepted.append(
            DeckSlotDelta(
                sailing_id=sailing_id,
                deck_id=deck_id,
                seq_no=seq_no,
                op=op,  # type: ignore[arg-type]
                route_code=str(frame.get("route_code", "")).upper().strip(),
                port_pair=str(frame.get("port_pair", "")).upper().strip(),
                deck_zone=str(frame.get("deck_zone", "MAIN_TRUCK")).upper().strip(),
                vehicle_class=str(frame.get("vehicle_class", "HEAVY_FREIGHT")).upper().strip(),
                max_axle_t=max_axle,
                lane_height_m=lane_height,
                berth_total=berth_total,
                berth_free=0 if op == "HALT_SAILING" else berth_free,
                reefer_power=bool(frame.get("reefer_power", False)),
                hazmat_allowed=bool(frame.get("hazmat_allowed", False)),
                board_start=t_start.isoformat(),
                depart_end=t_end.isoformat(),
                corridor_popularity=float(frame.get("corridor_popularity", 1.0)),
            )
        )

    free_sum = sum(item.berth_free for item in accepted)
    return IngestBatchResult(
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        total_free_berths_delta=free_sum,
    )
