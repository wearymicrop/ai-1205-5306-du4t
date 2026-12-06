"""Berth conservation parity calculator, empty-safe NDCG/PR evaluator, and WAL ledger."""

from __future__ import annotations

import json
import math
import uuid
from pathlib import Path
from typing import Any, Sequence

from ..core.strait_sqlite import StraitWalRing, current_utc_iso, persist_json_atomically
from ..deck_dual_segments.contracts import DualSegmentSnapshot
from ..voyage_delta_feeder.contracts import DeckSlotDelta
from .contracts import BerthConservationCheck, EvalMetricsReport, ParityAuditRecord


def evaluate_empty_safe_ir_metrics(
    ranked_ids: Sequence[str],
    relevant_ids: frozenset[str],
    k: int = 5,
) -> EvalMetricsReport:
    """Compute Precision@K, Recall@K, and NDCG@K safely under empty or all-negative pools."""
    top_k = list(ranked_ids[: max(1, k)])
    if not relevant_ids:
        return EvalMetricsReport(
            status="EMPTY_RELEVANCE_POOL",
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            empty_query_count=1,
            evaluated_count=len(top_k),
        )
    if not top_k:
        return EvalMetricsReport(
            status="EMPTY_RETRIEVAL_RESULTS",
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            empty_query_count=1,
            evaluated_count=0,
        )

    hits = sum(1 for item in top_k if item in relevant_ids)
    prec = hits / len(top_k)
    rec = hits / len(relevant_ids)

    dcg = sum((1.0 / math.log2(idx + 2)) for idx, item in enumerate(top_k) if item in relevant_ids)
    ideal_hits = min(len(relevant_ids), len(top_k))
    idcg = sum((1.0 / math.log2(idx + 2)) for idx in range(ideal_hits))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

    return EvalMetricsReport(
        status="OK",
        precision_at_k=prec,
        recall_at_k=rec,
        ndcg_at_k=ndcg,
        empty_query_count=0,
        evaluated_count=len(top_k),
    )


def check_berth_conservation(
    epoch_id: str,
    config_hash: str,
    all_slots: Sequence[DeckSlotDelta],
    active_snapshot: DualSegmentSnapshot,
    halted_sailings: frozenset[str],
    expired_sailings: frozenset[str],
) -> BerthConservationCheck:
    """Verify ingested - halted - expired == active_berths and zero dangling slots."""
    ingested_berths = 0
    halted_berths = 0
    expired_berths = 0
    for slot in all_slots:
        if slot.op == "HALT_SAILING":
            continue
        ingested_berths += slot.berth_free
        if slot.sailing_id in halted_sailings:
            halted_berths += slot.berth_free
        elif slot.sailing_id in expired_sailings:
            expired_berths += slot.berth_free

    active_berths = 0
    dangling_count = 0
    forbidden = halted_sailings | expired_sailings
    for p in active_snapshot.postings_by_doc:
        if p.sailing_id in active_snapshot.tombstoned_sailings:
            continue
        active_berths += p.berth_free
        if p.sailing_id in forbidden:
            dangling_count += 1

    expected_active = ingested_berths - halted_berths - expired_berths
    conserved = (expected_active == active_berths) and (dangling_count == 0)
    return BerthConservationCheck(
        epoch_id=epoch_id,
        config_hash=config_hash,
        ingested_berths=ingested_berths,
        halted_berths=halted_berths,
        expired_berths=expired_berths,
        active_berths=active_berths,
        dangling_count=dangling_count,
        conserved=conserved,
    )


class ParityJournalStore:
    """Persists conservation checks in SQLite WAL and writes atomic JSON audit bundles."""

    def __init__(self, wal_ring: StraitWalRing) -> None:
        self._wal = wal_ring

    def append_audit(self, conservation: BerthConservationCheck) -> ParityAuditRecord:
        audit_id = f"par-{uuid.uuid4().hex[:12]}"
        now_iso = current_utc_iso()
        payload = {"conservation": conservation.to_dict(), "recorded_at": now_iso}
        with self._wal.wal_transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO ferry_parity_journal (
                    audit_id, epoch_id, config_hash, ingested_berths,
                    halted_berths, expired_berths, active_berths,
                    dangling_count, conserved, payload_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    conservation.epoch_id,
                    conservation.config_hash,
                    conservation.ingested_berths,
                    conservation.halted_berths,
                    conservation.expired_berths,
                    conservation.active_berths,
                    conservation.dangling_count,
                    1 if conservation.conserved else 0,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now_iso,
                ),
            )
            seq = int(cur.lastrowid)
        return ParityAuditRecord(
            journal_seq=seq,
            audit_id=audit_id,
            conservation=conservation,
            recorded_at=now_iso,
        )

    def list_audits(self, limit: int = 30) -> list[ParityAuditRecord]:
        with self._wal.wal_snapshot() as conn:
            rows = conn.execute(
                "SELECT * FROM ferry_parity_journal ORDER BY journal_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        records: list[ParityAuditRecord] = []
        for r in rows:
            records.append(
                ParityAuditRecord(
                    journal_seq=int(r["journal_seq"]),
                    audit_id=str(r["audit_id"]),
                    conservation=BerthConservationCheck(
                        epoch_id=str(r["epoch_id"]),
                        config_hash=str(r["config_hash"]),
                        ingested_berths=int(r["ingested_berths"]),
                        halted_berths=int(r["halted_berths"]),
                        expired_berths=int(r["expired_berths"]),
                        active_berths=int(r["active_berths"]),
                        dangling_count=int(r["dangling_count"]),
                        conserved=bool(r["conserved"]),
                    ),
                    recorded_at=str(r["recorded_at"]),
                )
            )
        return records

    def export_audits(self, dest_path: str | Path) -> Path:
        rows = [item.to_dict() for item in self.list_audits(limit=200)]
        bundle: dict[str, Any] = {
            "count": len(rows),
            "records": rows,
        }
        return persist_json_atomically(dest_path, bundle)
