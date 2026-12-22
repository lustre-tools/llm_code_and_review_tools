"""Full changes as Gerrit last returned them, keyed by meta_rev_id.

NoteDb gives a change a new meta_rev_id on every update, so a change whose
meta_rev_id has not moved is the same change: the board refresh and the
Timeline sync list their changes with a query that asks for nothing extra
(a few KB) and fetch in full only what moved.  Both fetch with the same
options (DETAIL_OPTIONS), so what one fetched the other reuses.

One SQLite file per instance (``<data dir>/changes.sqlite``), shared by its
boards; the JSON is stored zlib-compressed.  Entries nobody asked for in
CACHE_DAYS are dropped.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import zlib
from pathlib import Path

CACHE_FILE = "changes.sqlite"
CACHE_DAYS = 30

# Everything the board and the Timeline need of a change, in one request.
DETAIL_OPTIONS = (
    "DETAILED_LABELS",
    "MESSAGES",
    "DETAILED_ACCOUNTS",
    "CURRENT_REVISION",
    "CURRENT_COMMIT",
    "SUBMITTABLE",
    "REVIEWER_UPDATES",
)
# Bump when DETAIL_OPTIONS change: older entries lack what is now asked for.
CACHE_VERSION = 1

# What the list queries (no options) return alongside meta_rev_id, and a
# cached change takes over from them: whether a change can be submitted
# can in principle change without the change moving (a project rule).
# Votes and submitting do move it, so an entry is never fetched again
# just for being old.
FROM_LIST = ("submit_records", "requirements", "submittable", "mergeable")


class ChangeCache:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(data_dir / CACHE_FILE, check_same_thread=False)
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS changes ("
                " number INTEGER PRIMARY KEY, meta_rev_id TEXT, version INTEGER,"
                " fetched REAL, used REAL, data BLOB)")
            # A change's comments, for its History on the board: fetched when
            # first asked for, kept while the change does not move.
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS comments ("
                " number INTEGER PRIMARY KEY, meta_rev_id TEXT, used REAL, data BLOB)")
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def get(self, number: int, meta_rev_id: str | None, now: float | None = None) -> dict | None:
        """The cached change, if it is the one with this meta_rev_id and fresh enough."""
        if not meta_rev_id:
            return None
        now = now or time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT meta_rev_id, version, fetched, data FROM changes WHERE number = ?",
                (number,)).fetchone()
            if not row or row[0] != meta_rev_id or row[1] != CACHE_VERSION:
                return None
            self._db.execute("UPDATE changes SET used = ? WHERE number = ?", (now, number))
            self._db.commit()
        return json.loads(zlib.decompress(row[3]))

    def put(self, change: dict, now: float | None = None) -> None:
        number = change.get("_number")
        if number is None:
            return
        now = now or time.time()
        blob = zlib.compress(json.dumps(change).encode(), 6)
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO changes (number, meta_rev_id, version, fetched, used, data)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (number, change.get("meta_rev_id"), CACHE_VERSION, now, now, blob))
            self._db.commit()

    def latest(self, number: int) -> dict | None:
        """Whatever version of the change was fetched last (for History:
        the board's refresh keeps it current)."""
        with self._lock:
            row = self._db.execute("SELECT version, data FROM changes WHERE number = ?",
                                   (number,)).fetchone()
        if not row or row[0] != CACHE_VERSION:
            return None
        return json.loads(zlib.decompress(row[1]))

    def get_comments(self, number: int, meta_rev_id: str | None) -> dict | None:
        if not meta_rev_id:
            return None
        with self._lock:
            row = self._db.execute("SELECT meta_rev_id, data FROM comments WHERE number = ?",
                                   (number,)).fetchone()
        if not row or row[0] != meta_rev_id:
            return None
        return json.loads(zlib.decompress(row[1]))

    def put_comments(self, number: int, meta_rev_id: str | None, comments: dict,
                     now: float | None = None) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO comments (number, meta_rev_id, used, data) VALUES (?, ?, ?, ?)",
                (number, meta_rev_id, now or time.time(), zlib.compress(json.dumps(comments).encode(), 6)))
            self._db.commit()

    def prune(self, now: float | None = None) -> int:
        now = now or time.time()
        with self._lock:
            cur = self._db.execute("DELETE FROM changes WHERE used < ?", (now - CACHE_DAYS * 86400,))
            self._db.execute("DELETE FROM comments WHERE used < ?", (now - CACHE_DAYS * 86400,))
            self._db.commit()
            return cur.rowcount


_shared: dict[Path, ChangeCache] = {}
_shared_lock = threading.Lock()


def shared_cache(data_dir: Path) -> ChangeCache:
    """One cache per data directory per process (boards share it)."""
    key = Path(data_dir).resolve()
    with _shared_lock:
        if key not in _shared:
            _shared[key] = ChangeCache(key)
        return _shared[key]
