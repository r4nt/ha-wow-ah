"""Compact local SQLite state cache storing ONLY the previous hourly snapshot per scope.

Also carries forward each auction's `first_seen_at` Unix timestamp and `tracked_from_post` flag
so when a listing later vanishes (probable sale), we know its exact observed list duration!
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True, frozen=True)
class ActiveAuctionRow:
    auction_id: int
    item_id: int
    variant_key: str
    unit_price: int
    quantity: int
    time_left: str
    first_seen_at: int = 0
    tracked_from_post: bool = False


class ActiveAuctionStateStore:
    """Thread-safe per-scope snapshot state store backed by local SQLite."""

    def __init__(self, db_path: Path | str) -> None:
        self._path = str(db_path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA temp_store = MEMORY")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS active_auctions (
                scope_key TEXT NOT NULL,
                auction_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                variant_key TEXT NOT NULL,
                unit_price INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                time_left TEXT NOT NULL,
                first_seen_at INTEGER NOT NULL DEFAULT 0,
                tracked_from_post INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (scope_key, auction_id)
            );
            CREATE INDEX IF NOT EXISTS idx_active_scope ON active_auctions (scope_key);
            """
        )
        # Online upgrade for existing local SQLite caches created before first_seen_at
        cols = {
            str(r[1]) for r in self._conn.execute("PRAGMA table_info(active_auctions)").fetchall()
        }
        if "first_seen_at" not in cols:
            self._conn.execute(
                "ALTER TABLE active_auctions ADD COLUMN first_seen_at INTEGER NOT NULL DEFAULT 0"
            )
        if "tracked_from_post" not in cols:
            self._conn.execute(
                "ALTER TABLE active_auctions "
                "ADD COLUMN tracked_from_post INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.commit()

    def load_scope(self, scope_key: str) -> dict[int, ActiveAuctionRow]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT auction_id, item_id, variant_key, unit_price, quantity, time_left,
                       first_seen_at, tracked_from_post
                FROM active_auctions
                WHERE scope_key = ?
                """,
                (scope_key,),
            ).fetchall()
        return {
            int(r[0]): ActiveAuctionRow(
                auction_id=int(r[0]),
                item_id=int(r[1]),
                variant_key=str(r[2]),
                unit_price=int(r[3]),
                quantity=int(r[4]),
                time_left=str(r[5]),
                first_seen_at=int(r[6] or 0),
                tracked_from_post=bool(r[7]),
            )
            for r in rows
        }

    def replace_scope(self, scope_key: str, rows: Iterable[ActiveAuctionRow]) -> int:
        batch = [
            (
                scope_key,
                r.auction_id,
                r.item_id,
                r.variant_key,
                r.unit_price,
                r.quantity,
                r.time_left,
                r.first_seen_at,
                1 if r.tracked_from_post else 0,
            )
            for r in rows
        ]
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM active_auctions WHERE scope_key = ?", (scope_key,))
            if batch:
                self._conn.executemany(
                    """
                    INSERT OR REPLACE INTO active_auctions (
                        scope_key, auction_id, item_id, variant_key,
                        unit_price, quantity, time_left, first_seen_at, tracked_from_post
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
        return len(batch)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
