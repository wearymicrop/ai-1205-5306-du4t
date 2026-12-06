"""SQLite WAL generational ring operations for atomic epoch switching and rollback."""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from ..core.strait_sqlite import StraitWalRing, current_utc_iso, hash_manifest, parse_utc_ts
from .contracts import EpochConflictError, EpochOverlapNote, EpochPointer, EpochTransitionResult


def build_epoch_config_hash(
    policy: Mapping[str, Any],
    segment_digest: str,
    halted_sailings: tuple[str, ...],
) -> str:
    """Compute canonical SHA-256 config_hash binding policy, segment content, and halts."""
    return hash_manifest(
        {
            "policy": dict(policy),
            "segment_digest": segment_digest,
            "halted_sailings": sorted(set(halted_sailings)),
        }
    )


def detect_window_overlaps(
    new_epoch_id: str,
    eff_from: str,
    eff_until: str,
    rows: list[Mapping[str, Any]],
) -> list[EpochOverlapNote]:
    """Detect half-open [effective_from, effective_until) overlaps against active/staged epochs."""
    start_new = parse_utc_ts(eff_from)
    end_new = parse_utc_ts(eff_until)
    if end_new <= start_new:
        raise ValueError(f"Empty or inverted epoch window [{eff_from}, {eff_until})")

    notes: list[EpochOverlapNote] = []
    for row in rows:
        if row["epoch_id"] == new_epoch_id or row["state"] in {"REVERTED", "RETIRED"}:
            continue
        start_old = parse_utc_ts(str(row["effective_from"]))
        end_old = parse_utc_ts(str(row["effective_until"]))
        if start_new < end_old and start_old < end_new:
            notes.append(
                EpochOverlapNote(
                    other_epoch_id=str(row["epoch_id"]),
                    new_epoch_id=new_epoch_id,
                    overlap_start=max(start_new, start_old).isoformat(),
                    overlap_end=min(end_new, end_old).isoformat(),
                )
            )
    return notes


class EpochRingManager:
    """Manages atomic WAL ring transitions and ring-capacity retirement."""

    def __init__(self, wal_ring: StraitWalRing, base_policy: Mapping[str, Any]) -> None:
        self._wal = wal_ring
        self._policy = dict(base_policy)

    def current_pointer(self) -> Optional[EpochPointer]:
        """Return active EpochPointer from SQLite WAL."""
        with self._wal.wal_snapshot() as conn:
            ptr = conn.execute("SELECT epoch_id FROM strait_active_pointer WHERE slot_id = 1").fetchone()
            if ptr is None:
                return None
            row = conn.execute(
                "SELECT * FROM strait_epoch_ring WHERE epoch_id = ?",
                (ptr["epoch_id"],),
            ).fetchone()
            return self._row_to_pointer(row) if row is not None else None

    def list_ring(self) -> list[EpochPointer]:
        """List ring entries in newest-first ring_seq order."""
        with self._wal.wal_snapshot() as conn:
            rows = conn.execute("SELECT * FROM strait_epoch_ring ORDER BY ring_seq DESC").fetchall()
            return [self._row_to_pointer(r) for r in rows]

    def switch_epoch(
        self,
        epoch_id: str,
        effective_from: str,
        effective_until: str,
        segment_digest: str,
        halted_sailings: tuple[str, ...] = (),
        policy_overrides: Mapping[str, Any] | None = None,
        expected_epoch: Optional[str] = None,
    ) -> EpochTransitionResult:
        """Atomically advance active WAL epoch pointer guarded by optimistic CAS."""
        merged_policy = dict(self._policy)
        if policy_overrides:
            merged_policy.update(policy_overrides)
        clean_halts = tuple(sorted(set(halted_sailings)))
        cfg_hash = build_epoch_config_hash(merged_policy, segment_digest, clean_halts)
        now_iso = current_utc_iso()
        eff_from_utc = parse_utc_ts(effective_from).isoformat()
        eff_until_utc = parse_utc_ts(effective_until).isoformat()

        with self._wal.wal_transaction() as conn:
            ptr = conn.execute("SELECT epoch_id FROM strait_active_pointer WHERE slot_id = 1").fetchone()
            prior_id = str(ptr["epoch_id"]) if ptr is not None else None
            if expected_epoch != prior_id:
                raise EpochConflictError(expected_epoch, prior_id)

            existing = conn.execute(
                "SELECT epoch_id, state, effective_from, effective_until FROM strait_epoch_ring"
            ).fetchall()
            overlaps = detect_window_overlaps(
                epoch_id,
                eff_from_utc,
                eff_until_utc,
                [dict(r) for r in existing],
            )
            if prior_id is not None:
                conn.execute(
                    "UPDATE strait_epoch_ring SET state = 'STAGED_BACKUP' WHERE epoch_id = ? AND state = 'ACTIVE'",
                    (prior_id,),
                )

            cur = conn.execute(
                """
                INSERT INTO strait_epoch_ring (
                    epoch_id, parent_epoch_id, state, config_hash, effective_from,
                    effective_until, segment_digest, halted_sailings_json, created_at
                ) VALUES (?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?)
                """,
                (
                    epoch_id,
                    prior_id,
                    cfg_hash,
                    eff_from_utc,
                    eff_until_utc,
                    segment_digest,
                    json.dumps(list(clean_halts), ensure_ascii=False),
                    now_iso,
                ),
            )
            seq = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO strait_active_pointer (slot_id, epoch_id, ring_seq, config_hash, switched_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(slot_id) DO UPDATE SET
                    epoch_id = excluded.epoch_id,
                    ring_seq = excluded.ring_seq,
                    config_hash = excluded.config_hash,
                    switched_at = excluded.switched_at
                """,
                (epoch_id, seq, cfg_hash, now_iso),
            )
            # Enforce ring retention by retiring oldest backup rows beyond capacity
            conn.execute(
                """
                UPDATE strait_epoch_ring
                SET state = 'RETIRED'
                WHERE state = 'STAGED_BACKUP'
                  AND ring_seq <= (
                      SELECT COALESCE(MAX(ring_seq), 0) - ? FROM strait_epoch_ring
                  )
                """,
                (self._wal.ring_capacity,),
            )
            row = conn.execute("SELECT * FROM strait_epoch_ring WHERE epoch_id = ?", (epoch_id,)).fetchone()
            active = self._row_to_pointer(row)

        return EpochTransitionResult(
            transition="SWITCH",
            active_epoch=active,
            prior_epoch_id=prior_id,
            overlaps=tuple(overlaps),
        )

    def revert_to_epoch(
        self,
        target_epoch_id: str,
        halted_sailings: tuple[str, ...] = (),
        expected_epoch: Optional[str] = None,
    ) -> EpochTransitionResult:
        """Atomically revert active pointer to a clean fallback epoch and mark current REVERTED."""
        now_iso = current_utc_iso()
        with self._wal.wal_transaction() as conn:
            ptr = conn.execute("SELECT epoch_id FROM strait_active_pointer WHERE slot_id = 1").fetchone()
            prior_id = str(ptr["epoch_id"]) if ptr is not None else None
            if expected_epoch is not None and expected_epoch != prior_id:
                raise EpochConflictError(expected_epoch, prior_id)

            target_row = conn.execute(
                "SELECT * FROM strait_epoch_ring WHERE epoch_id = ?",
                (target_epoch_id,),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"Unknown fallback epoch: {target_epoch_id}")

            if prior_id and prior_id != target_epoch_id:
                conn.execute(
                    "UPDATE strait_epoch_ring SET state = 'REVERTED' WHERE epoch_id = ?",
                    (prior_id,),
                )
            existing_halts = set(json.loads(str(target_row["halted_sailings_json"])))
            merged_halts = sorted(existing_halts | set(halted_sailings))
            new_cfg = build_epoch_config_hash(
                self._policy,
                str(target_row["segment_digest"]),
                tuple(merged_halts),
            )
            conn.execute(
                "UPDATE strait_epoch_ring SET state = 'ACTIVE', config_hash = ?, halted_sailings_json = ? WHERE epoch_id = ?",
                (new_cfg, json.dumps(merged_halts, ensure_ascii=False), target_epoch_id),
            )
            conn.execute(
                """
                UPDATE strait_active_pointer
                SET epoch_id = ?, ring_seq = ?, config_hash = ?, switched_at = ?
                WHERE slot_id = 1
                """,
                (target_epoch_id, int(target_row["ring_seq"]), new_cfg, now_iso),
            )
            updated = conn.execute("SELECT * FROM strait_epoch_ring WHERE epoch_id = ?", (target_epoch_id,)).fetchone()
            active = self._row_to_pointer(updated)

        return EpochTransitionResult(
            transition="REVERT",
            active_epoch=active,
            prior_epoch_id=prior_id,
            overlaps=(),
        )

    @staticmethod
    def _row_to_pointer(row: Any) -> EpochPointer:
        return EpochPointer(
            ring_seq=int(row["ring_seq"]),
            epoch_id=str(row["epoch_id"]),
            parent_epoch_id=row["parent_epoch_id"],
            state=str(row["state"]),
            config_hash=str(row["config_hash"]),
            effective_from=str(row["effective_from"]),
            effective_until=str(row["effective_until"]),
            segment_digest=str(row["segment_digest"]),
            halted_sailings=tuple(json.loads(str(row["halted_sailings_json"]))),
            created_at=str(row["created_at"]),
        )
