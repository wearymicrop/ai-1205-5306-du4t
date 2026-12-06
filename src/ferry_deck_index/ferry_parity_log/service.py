"""Public service facade for ferry berth conservation parity and WAL journal audits."""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from ..core.strait_sqlite import StraitWalRing
from ..deck_dual_segments.service import DeckDualSegmentsService
from ..strait_epoch_table.service import StraitEpochTableService
from ..voyage_delta_feeder.contracts import DeckSlotDelta
from .contracts import BerthConservationCheck, EvalMetricsReport, ParityAuditRecord
from .parity_ledger import ParityJournalStore, check_berth_conservation, evaluate_empty_safe_ir_metrics


class FerryParityLogService:
    """Audits active vs halted vs expired berth conservation and records WAL proofs."""

    def __init__(
        self,
        wal_ring: StraitWalRing,
        epoch_service: StraitEpochTableService,
        segment_service: DeckDualSegmentsService,
    ) -> None:
        self._store = ParityJournalStore(wal_ring)
        self._epoch_service = epoch_service
        self._segment_service = segment_service

    def audit_and_record(
        self,
        all_slots: Sequence[DeckSlotDelta],
        expired_sailings: frozenset[str] = frozenset(),
    ) -> ParityAuditRecord:
        """Verify conservation on active WAL epoch and append audit record."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer for parity audit")
        snap = self._segment_service.active_snapshot()
        conservation = check_berth_conservation(
            epoch_id=ptr.epoch_id,
            config_hash=ptr.config_hash,
            all_slots=all_slots,
            active_snapshot=snap,
            halted_sailings=frozenset(ptr.halted_sailings),
            expired_sailings=expired_sailings,
        )
        return self._store.append_audit(conservation)

    def evaluate_ir(
        self,
        ranked_ids: Sequence[str],
        relevant_ids: frozenset[str],
        k: int = 5,
    ) -> EvalMetricsReport:
        """Compute empty-safe Precision/Recall/NDCG metrics."""
        return evaluate_empty_safe_ir_metrics(ranked_ids=ranked_ids, relevant_ids=relevant_ids, k=k)

    def history(self, limit: int = 30) -> list[ParityAuditRecord]:
        return self._store.list_audits(limit=limit)

    def export_proof(self, output_path: str | Path) -> Path:
        return self._store.export_audits(output_path)
