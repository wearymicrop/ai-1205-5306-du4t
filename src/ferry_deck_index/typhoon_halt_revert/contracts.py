"""Contracts for typhoon halt alerts, rollback plans, and revocation receipts."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TyphoonAlert:
    """Maritime meteorological alert specifying corridor, severity, and half-open window."""

    alert_id: str
    corridor: str
    wind_force: int
    wave_height_m: float
    alert_start: str
    alert_end: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "alert_id": self.alert_id,
            "corridor": self.corridor,
            "wind_force": self.wind_force,
            "wave_height_m": self.wave_height_m,
            "alert_start": self.alert_start,
            "alert_end": self.alert_end,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RollbackPlan:
    """Pre-execution rollback plan identifying impacted sailings and fallback epoch."""

    alert_id: str
    triggered_halt: bool
    impacted_sailings: tuple[str, ...]
    displaced_berths: int
    fallback_epoch_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "alert_id": self.alert_id,
            "triggered_halt": self.triggered_halt,
            "impacted_sailings": list(self.impacted_sailings),
            "displaced_berths": self.displaced_berths,
            "fallback_epoch_id": self.fallback_epoch_id,
        }


@dataclass(frozen=True)
class HaltRevokeReceipt:
    """Auditable receipt emitted after rolling back typhoon-halted sailings across WAL & segments."""

    alert_id: str
    corridor: str
    status: str
    revoked_sailings: tuple[str, ...]
    displaced_berths: int
    reverted_from_epoch: str
    active_epoch_after: str
    new_config_hash: str
    overlaps_detected: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "alert_id": self.alert_id,
            "corridor": self.corridor,
            "status": self.status,
            "revoked_sailings": list(self.revoked_sailings),
            "displaced_berths": self.displaced_berths,
            "reverted_from_epoch": self.reverted_from_epoch,
            "active_epoch_after": self.active_epoch_after,
            "new_config_hash": self.new_config_hash,
            "overlaps_detected": list(self.overlaps_detected),
        }
