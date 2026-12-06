"""Contracts for atomic ferry index epoch pointers, CAS errors, and window overlaps."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class EpochConflictError(RuntimeError):
    """Raised when expected_epoch mismatches active SQLite WAL ring pointer."""

    def __init__(self, expected_epoch: Optional[str], current_epoch: Optional[str]) -> None:
        self.expected_epoch = expected_epoch
        self.current_epoch = current_epoch
        super().__init__(f"Epoch conflict: expected {expected_epoch!r}, current active epoch is {current_epoch!r}")


@dataclass(frozen=True)
class EpochOverlapNote:
    """Overlap record for half-open [effective_from, effective_until) epoch windows."""

    other_epoch_id: str
    new_epoch_id: str
    overlap_start: str
    overlap_end: str

    def to_dict(self) -> dict[str, object]:
        return {
            "other_epoch_id": self.other_epoch_id,
            "new_epoch_id": self.new_epoch_id,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
        }


@dataclass(frozen=True)
class EpochPointer:
    """Persisted epoch generation pointer stored in SQLite WAL ring."""

    ring_seq: int
    epoch_id: str
    parent_epoch_id: Optional[str]
    state: str
    config_hash: str
    effective_from: str
    effective_until: str
    segment_digest: str
    halted_sailings: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "ring_seq": self.ring_seq,
            "epoch_id": self.epoch_id,
            "parent_epoch_id": self.parent_epoch_id,
            "state": self.state,
            "config_hash": self.config_hash,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "segment_digest": self.segment_digest,
            "halted_sailings": list(self.halted_sailings),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class EpochTransitionResult:
    """Outcome of advancing or rolling back the active ferry epoch pointer."""

    transition: str
    active_epoch: EpochPointer
    prior_epoch_id: Optional[str]
    overlaps: tuple[EpochOverlapNote, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "transition": self.transition,
            "active_epoch": self.active_epoch.to_dict(),
            "prior_epoch_id": self.prior_epoch_id,
            "overlaps": [ov.to_dict() for ov in self.overlaps],
        }
