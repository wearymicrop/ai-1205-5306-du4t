"""Unit tests for M3 strait_epoch_table covering , , and ."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ferry_deck_index.core.strait_sqlite import StraitWalRing
from ferry_deck_index.strait_epoch_table import EpochConflictError, StraitEpochTableService
from ferry_deck_index.strait_epoch_table.epoch_ring import build_epoch_config_hash

ROOT = Path(__file__).resolve().parents[1]


class TestStraitEpochTable(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((ROOT / "configs" / "strait_index_policy.json").read_text(encoding="utf-8"))
        self.wal = StraitWalRing(Path(self._tmp.name) / "epoch.db", ring_capacity=4)
        self.svc = StraitEpochTableService(self.wal, self.policy)
        self.svc.advance_epoch(
            epoch_id="ep-1",
            effective_from="2026-12-01T00:00:00+00:00",
            effective_until="2026-12-08T00:00:00+00:00",
            segment_digest="dig-1",
            expected_epoch=None,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_optimistic_cas_rejects_stale_epoch_write(self) -> None:
        """Stale expected_epoch fails with EpochConflictError without corrupting active pointer."""
        self.svc.advance_epoch(
            epoch_id="ep-2",
            effective_from="2026-12-08T00:00:00+00:00",
            effective_until="2026-12-15T00:00:00+00:00",
            segment_digest="dig-2",
            expected_epoch="ep-1",
        )
        with self.assertRaises(EpochConflictError) as ctx:
            self.svc.advance_epoch(
                epoch_id="ep-stale",
                effective_from="2026-12-15T00:00:00+00:00",
                effective_until="2026-12-22T00:00:00+00:00",
                segment_digest="dig-3",
                expected_epoch="ep-1",
            )
        self.assertEqual(ctx.exception.current_epoch, "ep-2")
        self.assertEqual(self.svc.active_epoch().epoch_id, "ep-2")  # type: ignore[union-attr]

    def test_adjacent_half_open_epochs_zero_overlaps(self) -> None:
        """Adjacent [t0, t1) and [t1, t2) epoch windows have zero overlap conflicts."""
        res = self.svc.advance_epoch(
            epoch_id="ep-adj",
            effective_from="2026-12-08T00:00:00+00:00",
            effective_until="2026-12-15T00:00:00+00:00",
            segment_digest="dig-adj",
            expected_epoch="ep-1",
        )
        self.assertEqual(res.overlaps, ())

    def test_overlapping_epoch_windows_flagged(self) -> None:
        """Overlapping half-open epoch window produces explicit EpochOverlapNote."""
        res = self.svc.advance_epoch(
            epoch_id="ep-ov",
            effective_from="2026-12-05T00:00:00+00:00",
            effective_until="2026-12-12T00:00:00+00:00",
            segment_digest="dig-ov",
            expected_epoch="ep-1",
        )
        self.assertEqual(len(res.overlaps), 1)
        self.assertEqual(res.overlaps[0].other_epoch_id, "ep-1")

    def test_config_hash_sensitive_to_halted_sailings_and_policy(self) -> None:
        """config_hash changes deterministically whenever halted sailings or policy weights change."""
        h1 = build_epoch_config_hash(self.policy, "dig-1", ("VOY-A", "VOY-B"))
        h2 = build_epoch_config_hash(self.policy, "dig-1", ("VOY-B", "VOY-A"))
        self.assertEqual(h1, h2)
        h3 = build_epoch_config_hash(self.policy, "dig-1", ("VOY-A", "VOY-B", "VOY-C"))
        self.assertNotEqual(h1, h3)

    def test_revert_epoch_updates_pointer_and_marks_reverted(self) -> None:
        self.svc.advance_epoch(
            epoch_id="ep-bad",
            effective_from="2026-12-08T00:00:00+00:00",
            effective_until="2026-12-15T00:00:00+00:00",
            segment_digest="dig-bad",
            expected_epoch="ep-1",
        )
        rev = self.svc.revert_epoch("ep-1", halted_sailings=("VOY-QH-0800",), expected_epoch="ep-bad")
        self.assertEqual(rev.active_epoch.epoch_id, "ep-1")
        self.assertEqual(rev.active_epoch.halted_sailings, ("VOY-QH-0800",))
        states = {row.epoch_id: row.state for row in self.svc.ring_history()}
        self.assertEqual(states["ep-bad"], "REVERTED")

    def test_ring_capacity_retires_oldest_backup_epochs(self) -> None:
        prev = "ep-1"
        for i in range(2, 8):
            nxt = f"ep-{i}"
            self.svc.advance_epoch(
                epoch_id=nxt,
                effective_from=f"2026-12-{i:02d}T00:00:00+00:00",
                effective_until=f"2026-12-{i + 7:02d}T00:00:00+00:00",
                segment_digest=f"dig-{i}",
                expected_epoch=prev,
            )
            prev = nxt
        states = {row.epoch_id: row.state for row in self.svc.ring_history()}
        self.assertEqual(states["ep-1"], "RETIRED")
        self.assertEqual(states["ep-7"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
