"""Public service facade for incremental Ro-Ro ferry deck delta ingestion."""

from __future__ import annotations

from typing import Any, Mapping

from .contracts import DeckSlotDelta, IngestBatchResult
from .delta_feeder import is_in_half_open_sailing_window, validate_and_dedup_deltas


class VoyageDeltaFeederService:
    """Stateful feeder tracking per-(sailing, deck) sequence watermarks and slot history."""

    def __init__(self) -> None:
        self._seq_watermarks: dict[tuple[str, str], int] = {}
        self._latest_slots: dict[tuple[str, str], DeckSlotDelta] = {}
        self._quarantine_count: int = 0

    def ingest_batch(self, raw_frames: list[Mapping[str, Any]]) -> IngestBatchResult:
        """Validate and ingest a batch of Ro-Ro ferry deck slot deltas."""
        res = validate_and_dedup_deltas(raw_frames, self._seq_watermarks)
        for delta in res.accepted:
            self._latest_slots[delta.slot_key] = delta
        self._quarantine_count += len(res.rejected)
        return res

    def check_boarding_instant(self, instant_iso: str, board_start: str, depart_end: str) -> bool:
        """Evaluate half-open [board_start, depart_end) sailing window membership."""
        return is_in_half_open_sailing_window(instant_iso, board_start, depart_end)

    def current_slots(self) -> list[DeckSlotDelta]:
        """Return latest validated slot deltas across all active/halted decks."""
        return sorted(self._latest_slots.values(), key=lambda d: (d.sailing_id, d.deck_id))

    def watermark_for(self, sailing_id: str, deck_id: str) -> int:
        """Return highest accepted seq_no for a given sailing deck."""
        return self._seq_watermarks.get((sailing_id, deck_id), 0)

    @property
    def quarantine_count(self) -> int:
        return self._quarantine_count
