"""Contracts for ferry berth conservation parity audits and empty-safe IR metrics."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BerthConservationCheck:
    """Conservation invariant verifying zero dangling or unaccounted ferry berths."""

    epoch_id: str
    config_hash: str
    ingested_berths: int
    halted_berths: int
    expired_berths: int
    active_berths: int
    dangling_count: int
    conserved: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "epoch_id": self.epoch_id,
            "config_hash": self.config_hash,
            "ingested_berths": self.ingested_berths,
            "halted_berths": self.halted_berths,
            "expired_berths": self.expired_berths,
            "active_berths": self.active_berths,
            "dangling_count": self.dangling_count,
            "conserved": self.conserved,
        }


@dataclass(frozen=True)
class EvalMetricsReport:
    """Empty-safe retrieval evaluation metrics across ferry queries."""

    status: str
    precision_at_k: float
    recall_at_k: float
    ndcg_at_k: float
    empty_query_count: int
    evaluated_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "precision_at_k": round(self.precision_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "empty_query_count": self.empty_query_count,
            "evaluated_count": self.evaluated_count,
        }


@dataclass(frozen=True)
class ParityAuditRecord:
    """Persisted WAL parity journal record for an epoch and conservation snapshot."""

    journal_seq: int
    audit_id: str
    conservation: BerthConservationCheck
    recorded_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "journal_seq": self.journal_seq,
            "audit_id": self.audit_id,
            "conservation": self.conservation.to_dict(),
            "recorded_at": self.recorded_at,
        }
