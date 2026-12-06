"""Public service facade for whole-fleet batch stowage adjudication and halt reconciliation."""

from __future__ import annotations

from typing import Optional

from ..core.strait_sqlite import StraitWalRing, current_utc_iso
from ..deck_dual_segments.service import DeckDualSegmentsService
from ..strait_epoch_table.service import StraitEpochTableService
from .contracts import (
    FleetBatchRequest,
    FleetStowageResult,
    HaltReconcileReport,
    QuarantinedBatch,
    ReleasedOccupancy,
    SailingOccupancy,
    VehicleAllocation,
)
from .stowage_planner import plan_fleet_stowage_with_commitments


class FleetStowagePlannerService:
    """Adjudicates whole-fleet batches with idempotent ledger commits and halt rollback recovery."""

    def __init__(
        self,
        wal_ring: StraitWalRing,
        epoch_service: StraitEpochTableService,
        segment_service: DeckDualSegmentsService,
    ) -> None:
        self._wal = wal_ring
        self._epoch_service = epoch_service
        self._segment_service = segment_service
        # In-memory adjudicated results mirror the WAL ledger for fast idempotent replay.
        self._results: dict[tuple[str, Optional[str]], FleetStowageResult] = {}

    # ------------------------------------------------------------------ adjudication
    def adjudicate(self, request: FleetBatchRequest) -> FleetStowageResult:
        """Return the single bookable/not-bookable verdict for a whole fleet batch.

        Replaying the same (fleet_id, idempotency_key) returns the stored verdict and never
        deducts berths a second time. Malformed or oversubscribing batches are quarantined
        without mutating any occupancy.
        """
        idem_key = request.idempotency_key
        dedup_key = (request.fleet_id, idem_key)
        existing = self._results.get(dedup_key)
        if existing is not None:
            return self._clone_reused(existing)
        persisted = self._load_persisted_result(dedup_key)
        if persisted is not None:
            self._results[dedup_key] = persisted
            return self._clone_reused(persisted)

        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer for fleet stowage adjudication")
        snapshot = self._segment_service.active_snapshot()
        # Recompute sailing-deck remainders from committed ACTIVE occupancy so sequential
        # batches can never oversubscribe the same deck beyond its rated free berths.
        committed = self._committed_occupancy()

        allocations, occupancy, fail_code, fail_detail = plan_fleet_stowage_with_commitments(
            request, snapshot, committed
        )
        now_iso = current_utc_iso()

        if allocations is None:
            quarantine = QuarantinedBatch(
                fleet_id=request.fleet_id,
                idempotency_key=idem_key,
                reason_code=fail_code,  # type: ignore[arg-type]
                detail=fail_detail,
                requested_berths=len(request.vehicles),
                rejected_at=now_iso,
                epoch_id=ptr.epoch_id,
                config_hash=ptr.config_hash,
            )
            result = FleetStowageResult(
                fleet_id=request.fleet_id,
                idempotency_key=idem_key,
                verdict="NOT_BOOKABLE",
                state="QUARANTINED",
                epoch_id=ptr.epoch_id,
                config_hash=ptr.config_hash,
                requested_vehicle_count=len(request.vehicles),
                allocated_vehicle_count=0,
                allocations=(),
                occupancy_ledger=(),
                split_sailing_ids=(),
                quarantine=quarantine,
                reused=False,
                notes=("BATCH_ISOLATED_NO_LEDGER_MUTATION",),
            )
            self._persist_quarantine(quarantine)
            self._results[dedup_key] = result
            return result

        # Verify every occupancy stays within rated remainder before the WAL commit.
        self._assert_within_rated_totals(occupancy)
        split_sailings = tuple(sorted({a.sailing_id for a in allocations}))
        result = FleetStowageResult(
            fleet_id=request.fleet_id,
            idempotency_key=idem_key,
            verdict="BOOKABLE",
            state="ADJUDICATED",
            epoch_id=ptr.epoch_id,
            config_hash=ptr.config_hash,
            requested_vehicle_count=len(request.vehicles),
            allocated_vehicle_count=len(allocations),
            allocations=tuple(allocations),
            occupancy_ledger=tuple(occupancy),
            split_sailing_ids=split_sailings,
            quarantine=None,
            reused=False,
            notes=self._build_booking_notes(request, allocations),
        )
        self._persist_booking(result, now_iso)
        self._results[dedup_key] = result
        return result

    # ------------------------------------------------------------------ halt recovery
    def reconcile_halt(self, halted_sailings: frozenset[str]) -> HaltReconcileReport:
        """Invalidate occupancy on halted sailings and recompute remainders from the ledger.

        After a typhoon halt rollback the affected bookings are released; their berths return
        to the sailing-deck remainder and any replay of the fleet re-adjudicates against the
        new active epoch instead of double deducting.
        """
        ptr = self._epoch_service.active_epoch()
        if ptr is None:
            raise RuntimeError("No active epoch pointer for halt reconciliation")
        now_iso = current_utc_iso()
        releases: list[ReleasedOccupancy] = []
        affected_fleets: set[str] = set()

        with self._wal.wal_transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM fleet_berth_occupancy WHERE state = 'ACTIVE'"
            ).fetchall()
            for row in rows:
                sailing_id = str(row["sailing_id"])
                if sailing_id not in halted_sailings:
                    continue
                conn.execute(
                    "UPDATE fleet_berth_occupancy SET state = 'RELEASED', released_at = ? WHERE id = ?",
                    (now_iso, int(row["id"])),
                )
                releases.append(
                    ReleasedOccupancy(
                        fleet_id=str(row["fleet_id"]),
                        sailing_id=sailing_id,
                        deck_id=str(row["deck_id"]),
                        released_berths=int(row["occupied_berths"]),
                        released_at=now_iso,
                    )
                )
                affected_fleets.add(str(row["fleet_id"]))

        # Stored verdicts remain immutable audit evidence. Remainders are recomputed live from
        # the WAL occupancy on every adjudication, so released berths are honored without
        # allowing a same-key replay to double deduct or overwrite the original verdict.
        dangling = self.count_dangling_occupancy(halted_sailings)
        return HaltReconcileReport(
            halted_sailings=tuple(sorted(halted_sailings)),
            affected_fleet_ids=tuple(sorted(affected_fleets)),
            releases=tuple(releases),
            released_berth_total=sum(r.released_berths for r in releases),
            active_epoch_id=ptr.epoch_id,
            active_config_hash=ptr.config_hash,
            remainder_recomputed=True,
            dangling_occupancy=dangling,
        )

    def count_dangling_occupancy(self, halted_sailings: frozenset[str]) -> int:
        """Count still-ACTIVE occupancy rows that reference a halted sailing (must be zero)."""
        if not halted_sailings:
            return 0
        placeholders = ",".join("?" for _ in halted_sailings)
        with self._wal.wal_snapshot() as conn:
            row = conn.execute(
                f"SELECT COALESCE(SUM(occupied_berths), 0) AS total FROM fleet_berth_occupancy "
                f"WHERE state = 'ACTIVE' AND sailing_id IN ({placeholders})",
                tuple(sorted(halted_sailings)),
            ).fetchone()
            return int(row["total"])

    def effective_remainder(self, sailing_id: str, deck_id: str) -> int:
        """Recompute a sailing-deck remainder: snapshot free berths minus ACTIVE occupancy."""
        snapshot = self._segment_service.active_snapshot()
        free = 0
        for posting in snapshot.postings_by_doc:
            if posting.sailing_id == sailing_id and posting.deck_id == deck_id:
                if posting.sailing_id in snapshot.tombstoned_sailings:
                    return 0
                free += posting.berth_free
        with self._wal.wal_snapshot() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(occupied_berths), 0) AS used FROM fleet_berth_occupancy "
                "WHERE state = 'ACTIVE' AND sailing_id = ? AND deck_id = ?",
                (sailing_id, deck_id),
            ).fetchone()
        used = int(row["used"])
        if used > free:
            # Defensive guard: occupancy can never exceed the rated available remainder.
            raise OverflowError(
                f"Ledger occupancy {used} exceeds free remainder {free} on {(sailing_id, deck_id)}"
            )
        return free - used

    def history(self, limit: int = 30) -> list[FleetStowageResult]:
        with self._wal.wal_snapshot() as conn:
            rows = conn.execute(
                "SELECT result_json FROM fleet_stowage_ledger ORDER BY ledger_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        import json

        return [_result_from_dict(json.loads(str(r["result_json"]))) for r in rows]

    def quarantine_history(self, limit: int = 30) -> list[QuarantinedBatch]:
        with self._wal.wal_snapshot() as conn:
            rows = conn.execute(
                "SELECT * FROM fleet_quarantine_journal ORDER BY quarantine_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            QuarantinedBatch(
                fleet_id=str(r["fleet_id"]),
                idempotency_key=r["idempotency_key"],
                reason_code=str(r["reason_code"]),  # type: ignore[arg-type]
                detail=str(r["detail"]),
                requested_berths=int(r["requested_berths"]),
                rejected_at=str(r["recorded_at"]),
                epoch_id=str(r["epoch_id"]),
                config_hash=str(r["config_hash"]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------ internal helpers
    def _committed_occupancy(self) -> dict[tuple[str, str], int]:
        """Aggregate currently ACTIVE occupancy per (sailing, deck) from the WAL ledger."""
        with self._wal.wal_snapshot() as conn:
            rows = conn.execute(
                "SELECT sailing_id, deck_id, COALESCE(SUM(occupied_berths), 0) AS used "
                "FROM fleet_berth_occupancy WHERE state = 'ACTIVE' GROUP BY sailing_id, deck_id"
            ).fetchall()
        return {(str(r["sailing_id"]), str(r["deck_id"])): int(r["used"]) for r in rows}

    @staticmethod
    def _clone_reused(result: FleetStowageResult) -> FleetStowageResult:
        return FleetStowageResult(
            fleet_id=result.fleet_id,
            idempotency_key=result.idempotency_key,
            verdict=result.verdict,
            state=result.state,
            epoch_id=result.epoch_id,
            config_hash=result.config_hash,
            requested_vehicle_count=result.requested_vehicle_count,
            allocated_vehicle_count=result.allocated_vehicle_count,
            allocations=result.allocations,
            occupancy_ledger=result.occupancy_ledger,
            split_sailing_ids=result.split_sailing_ids,
            quarantine=result.quarantine,
            reused=True,
            notes=result.notes,
        )

    @staticmethod
    def _build_booking_notes(request: FleetBatchRequest, allocations: tuple[VehicleAllocation, ...]) -> tuple[str, ...]:
        notes = ["SINGLE_VERDICT_ATOMIC_BOOKING"]
        if request.keep_together:
            notes.append("KEEP_TOGETHER_SAME_SAILING")
        if any(a.is_early_crossing for a in allocations):
            notes.append("RECYCLE_EARLY_BOAT_SPLIT_ALLOWED")
        if len({a.sailing_id for a in allocations}) > 1:
            notes.append("FLEET_SPLIT_ACROSS_SAILINGS")
        return tuple(notes)

    @staticmethod
    def _assert_within_rated_totals(occupancy: tuple[SailingOccupancy, ...]) -> None:
        for entry in occupancy:
            if entry.occupied > entry.berth_remainder_before:
                raise OverflowError(
                    f"Oversubscription blocked: {entry.sailing_id}/{entry.deck_id} "
                    f"occupied {entry.occupied} > remainder {entry.berth_remainder_before}"
                )
            if entry.berth_remainder_after < 0:
                raise OverflowError("Negative remainder would overwrite rated total")

    def _persist_booking(self, result: FleetStowageResult, now_iso: str) -> None:
        import json

        with self._wal.wal_transaction() as conn:
            conn.execute(
                """
                INSERT INTO fleet_stowage_ledger (
                    fleet_id, idempotency_key, epoch_id, config_hash, state,
                    requested_vehicle_count, allocated_vehicle_count, result_json, recorded_at
                ) VALUES (?, ?, ?, ?, 'ADJUDICATED', ?, ?, ?, ?)
                """,
                (
                    result.fleet_id,
                    result.idempotency_key,
                    result.epoch_id,
                    result.config_hash,
                    result.requested_vehicle_count,
                    result.allocated_vehicle_count,
                    json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True),
                    now_iso,
                ),
            )
            for entry in result.occupancy_ledger:
                conn.execute(
                    """
                    INSERT INTO fleet_berth_occupancy (
                        fleet_id, idempotency_key, sailing_id, deck_id,
                        occupied_berths, epoch_id, state, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                    """,
                    (
                        result.fleet_id,
                        result.idempotency_key,
                        entry.sailing_id,
                        entry.deck_id,
                        entry.occupied,
                        result.epoch_id,
                        now_iso,
                    ),
                )

    def _persist_quarantine(self, quarantine: QuarantinedBatch) -> None:
        with self._wal.wal_transaction() as conn:
            conn.execute(
                """
                INSERT INTO fleet_quarantine_journal (
                    fleet_id, idempotency_key, reason_code, detail, requested_berths,
                    epoch_id, config_hash, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    quarantine.fleet_id,
                    quarantine.idempotency_key,
                    quarantine.reason_code,
                    quarantine.detail,
                    quarantine.requested_berths,
                    quarantine.epoch_id,
                    quarantine.config_hash,
                    quarantine.rejected_at,
                ),
            )

    def _load_persisted_result(self, dedup_key: tuple[str, Optional[str]]) -> Optional[FleetStowageResult]:
        import json

        fleet_id, idem_key = dedup_key
        with self._wal.wal_snapshot() as conn:
            if idem_key is not None:
                row = conn.execute(
                    "SELECT result_json FROM fleet_stowage_ledger WHERE fleet_id = ? AND idempotency_key = ?",
                    (fleet_id, idem_key),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT result_json FROM fleet_stowage_ledger WHERE fleet_id = ? AND idempotency_key IS NULL",
                    (fleet_id,),
                ).fetchone()
        if row is None:
            return None
        return _result_from_dict(json.loads(str(row["result_json"])))


def _result_from_dict(payload: dict[str, object]) -> FleetStowageResult:
    """Rehydrate a FleetStowageResult from its canonical JSON dictionary."""
    quarantine_payload = payload.get("quarantine")
    quarantine = (
        QuarantinedBatch(
            fleet_id=str(quarantine_payload["fleet_id"]),
            idempotency_key=quarantine_payload.get("idempotency_key"),
            reason_code=str(quarantine_payload["reason_code"]),  # type: ignore[arg-type]
            detail=str(quarantine_payload["detail"]),
            requested_berths=int(quarantine_payload["requested_berths"]),
            rejected_at=str(quarantine_payload["rejected_at"]),
            epoch_id=str(quarantine_payload["epoch_id"]),
            config_hash=str(quarantine_payload["config_hash"]),
        )
        if quarantine_payload
        else None
    )
    allocations = tuple(
        VehicleAllocation(
            vehicle_id=str(a["vehicle_id"]),
            sailing_id=str(a["sailing_id"]),
            deck_id=str(a["deck_id"]),
            allocated_at=str(a["allocated_at"]),
            depart_end=str(a["depart_end"]),
            is_early_crossing=bool(a["is_early_crossing"]),
            constraint_tags=tuple(str(t) for t in a.get("constraint_tags", [])),
        )
        for a in payload.get("allocations", [])
    )
    occupancy = tuple(
        SailingOccupancy(
            sailing_id=str(o["sailing_id"]),
            deck_id=str(o["deck_id"]),
            berth_total=int(o["berth_total"]),
            berth_remainder_before=int(o["berth_remainder_before"]),
            occupied=int(o["occupied"]),
            berth_remainder_after=int(o["berth_remainder_after"]),
        )
        for o in payload.get("occupancy_ledger", [])
    )
    return FleetStowageResult(
        fleet_id=str(payload["fleet_id"]),
        idempotency_key=payload.get("idempotency_key"),
        verdict=str(payload["verdict"]),  # type: ignore[arg-type]
        state=str(payload["state"]),  # type: ignore[arg-type]
        epoch_id=str(payload["epoch_id"]),
        config_hash=str(payload["config_hash"]),
        requested_vehicle_count=int(payload["requested_vehicle_count"]),
        allocated_vehicle_count=int(payload["allocated_vehicle_count"]),
        allocations=allocations,
        occupancy_ledger=occupancy,
        split_sailing_ids=tuple(str(s) for s in payload.get("split_sailing_ids", [])),
        quarantine=quarantine,
        reused=bool(payload.get("reused", False)),
        notes=tuple(str(n) for n in payload.get("notes", [])),
    )
