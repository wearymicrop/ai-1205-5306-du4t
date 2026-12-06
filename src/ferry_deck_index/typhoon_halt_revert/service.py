"""Public service facade executing typhoon halt rollbacks across epoch ring and segments."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from ..deck_dual_segments.service import DeckDualSegmentsService
from ..strait_epoch_table.service import StraitEpochTableService
from .contracts import HaltRevokeReceipt, RollbackPlan, TyphoonAlert
from .halt_rollback import plan_typhoon_rollback

if TYPE_CHECKING:
    from ..fleet_stowage_planner.service import FleetStowagePlannerService


class TyphoonHaltRevertService:
    """Coordinates typhoon halt evaluation, WAL epoch rollback, and segment tombstones."""

    def __init__(
        self,
        epoch_service: StraitEpochTableService,
        segment_service: DeckDualSegmentsService,
        fleet_planner: "Optional[FleetStowagePlannerService]" = None,
    ) -> None:
        self._epoch_service = epoch_service
        self._segment_service = segment_service
        self._fleet_planner = fleet_planner
        self._receipts: list[HaltRevokeReceipt] = []
        self._last_halt_report = None

    def preview_plan(self, alert: TyphoonAlert, fallback_epoch_id: Optional[str] = None) -> RollbackPlan:
        """Compute impacted sailings and displaced berths without mutating WAL state."""
        snap = self._segment_service.active_snapshot()
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch in WAL")
        target = fallback_epoch_id or ptr.parent_epoch_id or ptr.epoch_id
        policy = self._epoch_service.policy
        return plan_typhoon_rollback(
            alert=alert,
            active_snapshot=snap,
            fallback_epoch_id=target,
            wind_threshold=int(policy.get("typhoon_wind_halt_threshold", 8)),
            wave_threshold_m=float(policy.get("typhoon_wave_halt_m", 3.5)),
        )

    def execute_halt_revert(
        self,
        alert: TyphoonAlert,
        fallback_epoch_id: Optional[str] = None,
        expected_epoch: Optional[str] = None,
    ) -> HaltRevokeReceipt:
        """Atomically roll back WAL epoch pointer and tombstone halted sailings in dual segments."""
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer available")
        target = fallback_epoch_id or ptr.parent_epoch_id or ptr.epoch_id
        plan = self.preview_plan(alert, fallback_epoch_id=target)

        if not plan.triggered_halt:
            receipt = HaltRevokeReceipt(
                alert_id=alert.alert_id,
                corridor=alert.corridor,
                status="NO_HALT_NEEDED",
                revoked_sailings=(),
                displaced_berths=0,
                reverted_from_epoch=ptr.epoch_id,
                active_epoch_after=ptr.epoch_id,
                new_config_hash=ptr.config_hash,
            )
            self._receipts.append(receipt)
            return receipt

        transition = self._epoch_service.revert_epoch(
            target_epoch_id=target,
            halted_sailings=plan.impacted_sailings,
            expected_epoch=expected_epoch if expected_epoch is not None else ptr.epoch_id,
        )
        self._segment_service.apply_tombstones_on_rollback(
            target_epoch_id=target,
            halted_sailings=frozenset(plan.impacted_sailings),
        )
        # Halt rollback invalidates any fleet occupancy held on the revoked sailings and
        # recomputes sailing-deck remainders so replays never double deduct.
        halt_report = None
        if self._fleet_planner is not None:
            halt_report = self._fleet_planner.reconcile_halt(frozenset(plan.impacted_sailings))
        receipt = HaltRevokeReceipt(
            alert_id=alert.alert_id,
            corridor=alert.corridor,
            status="REVERTED",
            revoked_sailings=plan.impacted_sailings,
            displaced_berths=plan.displaced_berths,
            reverted_from_epoch=ptr.epoch_id,
            active_epoch_after=transition.active_epoch.epoch_id,
            new_config_hash=transition.active_epoch.config_hash,
            overlaps_detected=tuple(ov.other_epoch_id for ov in transition.overlaps),
        )
        self._receipts.append(receipt)
        self._last_halt_report = halt_report
        return receipt

    @property
    def last_halt_reconcile_report(self):
        """Return the most recent fleet occupancy reconciliation report, if a planner is wired."""
        return getattr(self, "_last_halt_report", None)

    def receipts(self) -> list[HaltRevokeReceipt]:
        return list(self._receipts)

    def total_revoked_berths(self) -> int:
        return sum(r.displaced_berths for r in self._receipts)
