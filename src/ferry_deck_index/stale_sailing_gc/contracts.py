"""Contracts for expired sailing sweeps and dangling-slot verification."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GcSweepPlan:
    """Plan identifying expired or halted sailings eligible for sweep."""

    watermark_utc: str
    active_epoch_id: str
    expired_sailings: tuple[str, ...]
    halted_sailings: tuple[str, ...]
    retired_epochs: tuple[str, ...]


@dataclass(frozen=True)
class DanglingSlotCheck:
    """Verification report checking whether any halted or expired slot leaks into active search."""

    active_epoch_id: str
    dangling_sailings: tuple[str, ...]
    dangling_berths: int
    zero_dangling: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "active_epoch_id": self.active_epoch_id,
            "dangling_sailings": list(self.dangling_sailings),
            "dangling_berths": self.dangling_berths,
            "zero_dangling": self.zero_dangling,
        }


@dataclass(frozen=True)
class GcSweepReport:
    """Summary of swept sailings, retired epochs, and empty-safe sweep ratio."""

    watermark_utc: str
    swept_sailing_count: int
    swept_berth_count: int
    retired_epoch_count: int
    sweep_ratio: float
    dangling_check: DanglingSlotCheck
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, object]:
        return {
            "watermark_utc": self.watermark_utc,
            "swept_sailing_count": self.swept_sailing_count,
            "swept_berth_count": self.swept_berth_count,
            "retired_epoch_count": self.retired_epoch_count,
            "sweep_ratio": round(self.sweep_ratio, 6),
            "dangling_check": self.dangling_check.to_dict(),
            "notes": list(self.notes),
        }
