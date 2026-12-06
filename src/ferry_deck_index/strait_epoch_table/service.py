"""Public service facade for SQLite WAL ferry epoch ring transitions."""

from __future__ import annotations

from typing import Any, Mapping, Optional

from ..core.strait_sqlite import StraitWalRing
from .contracts import EpochPointer, EpochTransitionResult
from .epoch_ring import EpochRingManager


class StraitEpochTableService:
    """Service coordinating atomic epoch switching, revert, and WAL state queries."""

    def __init__(self, wal_ring: StraitWalRing, base_policy: Mapping[str, Any]) -> None:
        self._base_policy = dict(base_policy)
        self._mgr = EpochRingManager(wal_ring, base_policy)

    @property
    def policy(self) -> dict[str, Any]:
        return dict(self._base_policy)

    def active_epoch(self) -> Optional[EpochPointer]:
        """Return currently active EpochPointer or None if ring is empty."""
        return self._mgr.current_pointer()

    def active_key(self) -> tuple[str, str]:
        """Return (epoch_id, config_hash) tuple for downstream cache invalidation."""
        ptr = self._mgr.current_pointer()
        if ptr is None:
            return ("none", "none")
        return (ptr.epoch_id, ptr.config_hash)

    def advance_epoch(
        self,
        epoch_id: str,
        effective_from: str,
        effective_until: str,
        segment_digest: str,
        halted_sailings: tuple[str, ...] = (),
        policy_overrides: Mapping[str, Any] | None = None,
        expected_epoch: Optional[str] = None,
    ) -> EpochTransitionResult:
        """Atomically switch active epoch pointer inside WAL transaction."""
        return self._mgr.switch_epoch(
            epoch_id=epoch_id,
            effective_from=effective_from,
            effective_until=effective_until,
            segment_digest=segment_digest,
            halted_sailings=halted_sailings,
            policy_overrides=policy_overrides,
            expected_epoch=expected_epoch,
        )

    def revert_epoch(
        self,
        target_epoch_id: str,
        halted_sailings: tuple[str, ...] = (),
        expected_epoch: Optional[str] = None,
    ) -> EpochTransitionResult:
        """Atomically roll back active epoch pointer to target clean epoch."""
        return self._mgr.revert_to_epoch(
            target_epoch_id=target_epoch_id,
            halted_sailings=halted_sailings,
            expected_epoch=expected_epoch,
        )

    def ring_history(self) -> list[EpochPointer]:
        """Return all persisted ring entries ordered newest-first."""
        return self._mgr.list_ring()
