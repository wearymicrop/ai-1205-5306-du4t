"""SQLite WAL generational ring store for Ro-Ro ferry deck indexing and parity receipts."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def parse_utc_ts(raw_ts: str) -> datetime:
    """Normalize ISO-8601 timestamp text into timezone-aware UTC datetime."""
    val = raw_ts.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    dt = datetime.fromisoformat(val)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def current_utc_iso() -> str:
    """Return current UTC instant formatted as ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def hash_manifest(obj: Any) -> str:
    """Produce deterministic SHA-256 hex digest for canonical JSON objects."""
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def persist_json_atomically(dest_file: str | Path, data: Any) -> Path:
    """Atomically write JSON document using same-directory temp file, fsync, and os.replace."""
    target = Path(dest_file).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix=".wal_export_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return target


class StraitWalRing:
    """SQLite WAL ring manager supporting BEGIN IMMEDIATE transactions and epoch retention."""

    def __init__(self, sqlite_path: str | Path, ring_capacity: int = 16) -> None:
        self.sqlite_path = Path(sqlite_path)
        self.ring_capacity = max(2, ring_capacity)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._bootstrap_tables()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.sqlite_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def wal_transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire exclusive BEGIN IMMEDIATE write transaction on SQLite WAL."""
        conn = self._open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def wal_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Open a consistent read snapshot connection."""
        conn = self._open_conn()
        try:
            yield conn
        finally:
            conn.close()

    def _bootstrap_tables(self) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS strait_epoch_ring (
                ring_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                epoch_id TEXT NOT NULL UNIQUE,
                parent_epoch_id TEXT,
                state TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                effective_until TEXT NOT NULL,
                segment_digest TEXT NOT NULL,
                halted_sailings_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS strait_active_pointer (
                slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
                epoch_id TEXT NOT NULL,
                ring_seq INTEGER NOT NULL,
                config_hash TEXT NOT NULL,
                switched_at TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS ferry_parity_journal (
                journal_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_id TEXT NOT NULL UNIQUE,
                epoch_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                ingested_berths INTEGER NOT NULL,
                halted_berths INTEGER NOT NULL,
                expired_berths INTEGER NOT NULL,
                active_berths INTEGER NOT NULL,
                dangling_count INTEGER NOT NULL,
                conserved INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS fleet_stowage_ledger (
                ledger_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                fleet_id TEXT NOT NULL,
                idempotency_key TEXT,
                epoch_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                requested_vehicle_count INTEGER NOT NULL,
                allocated_vehicle_count INTEGER NOT NULL,
                result_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                UNIQUE(fleet_id, idempotency_key)
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS fleet_berth_occupancy (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fleet_id TEXT NOT NULL,
                idempotency_key TEXT,
                sailing_id TEXT NOT NULL,
                deck_id TEXT NOT NULL,
                occupied_berths INTEGER NOT NULL CHECK (occupied_berths >= 0),
                epoch_id TEXT NOT NULL,
                state TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                released_at TEXT
            );
            """,
            """
            CREATE TABLE IF NOT EXISTS fleet_quarantine_journal (
                quarantine_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                fleet_id TEXT NOT NULL,
                idempotency_key TEXT,
                reason_code TEXT NOT NULL,
                detail TEXT NOT NULL,
                requested_berths INTEGER NOT NULL,
                epoch_id TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            """,
        )
        with self.wal_transaction() as conn:
            for ddl in statements:
                conn.execute(ddl)
