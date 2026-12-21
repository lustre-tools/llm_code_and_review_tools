"""The timeline history: what the dashboard has seen happen on changes.

One SQLite file per instance (``<data dir>/timeline.sqlite``), shared by
its boards: a change's events are the same whoever looks at them, and a
change two boards share is fetched once.  Each board keeps only its own
small state next to them (when it last synced, what it has read, which
changes it follows).

It only grows: events are never deleted, so a board can page back to
any day since the history started.  Rows are derived from Gerrit data
deterministically, so writing one again (a change re-ingested) replaces
it with the same or a more complete version.

This is the dashboard's own record, built from the ordinary REST API.
It does not use, and does not need, Gerrit's event stream.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

DB_FILE = "timeline.sqlite"
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
    number      INTEGER PRIMARY KEY,
    meta_rev_id TEXT,
    updated     TEXT,
    comments    INTEGER,          -- total_comment_count when last ingested
    info        TEXT NOT NULL     -- JSON: project, branch, subject, owner, ...
);
CREATE TABLE IF NOT EXISTS events (
    id      TEXT PRIMARY KEY,
    change  INTEGER NOT NULL,
    ts      TEXT NOT NULL,        -- UTC, 'YYYY-MM-DD HH:MM:SS'
    actor   INTEGER,
    kind    TEXT NOT NULL,
    data    TEXT NOT NULL         -- JSON
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_change ON events (change, ts);
CREATE TABLE IF NOT EXISTS comments (   -- every comment of a change, for whole threads
    change  INTEGER NOT NULL,
    id      TEXT NOT NULL,
    ts      TEXT NOT NULL,
    data    TEXT NOT NULL,        -- JSON: in_reply_to, who, path, line, ps, text, unresolved
    PRIMARY KEY (change, id)
);
CREATE TABLE IF NOT EXISTS board (
    user        TEXT PRIMARY KEY,
    account_id  INTEGER,
    last_sync   REAL,             -- epoch of the start of the last full sync
    read_upto   TEXT              -- everything at or before this ts is read
);
CREATE TABLE IF NOT EXISTS board_changes (
    user    TEXT NOT NULL,
    change  INTEGER NOT NULL,
    PRIMARY KEY (user, change)
);
CREATE TABLE IF NOT EXISTS board_reads (
    user    TEXT NOT NULL,
    change  INTEGER NOT NULL,
    upto    TEXT NOT NULL,
    PRIMARY KEY (user, change)
);
"""


class History:
    """Thread-safe access to the timeline history file.

    One connection, serialised by a lock: the app's request threads and a
    board's sync thread all go through here, and every operation is a few
    milliseconds, so a lock is simpler than per-thread connections.
    """

    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / DB_FILE
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            self._db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema', ?)",
                (str(SCHEMA_VERSION),))
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- instance-wide -----------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
            self._db.commit()

    # -- changes and events ------------------------------------------------

    def change_states(self, numbers: Iterable[int]) -> dict[int, dict]:
        """{number: {meta_rev_id, comments, v}} for the changes already known.

        v is the extractor version that derived the stored events."""
        nums = list(numbers)
        out: dict[int, dict] = {}
        with self._lock:
            for i in range(0, len(nums), 500):
                chunk = nums[i:i + 500]
                q = ",".join("?" * len(chunk))
                for row in self._db.execute(
                        f"SELECT number, meta_rev_id, comments, info FROM changes"
                        f" WHERE number IN ({q})", chunk):
                    out[row["number"]] = {"meta_rev_id": row["meta_rev_id"],
                                          "comments": row["comments"],
                                          "v": json.loads(row["info"]).get("v")}
        return out

    def ingest(self, number: int, meta_rev_id: str | None, updated: str | None,
               comments: int | None, info: dict, events: list[dict],
               replace: bool = True, all_comments: list[dict] | None = None) -> None:
        """Store one change and its events in one transaction.

        replace=False keeps events already stored: used when the comments
        were not fetched again, so the stored events keep their comment
        text and only new events are added."""
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO changes (number, meta_rev_id, updated, comments, info)"
                " VALUES (?, ?, ?, ?, ?)",
                (number, meta_rev_id, updated, comments, json.dumps(info)))
            verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
            self._db.executemany(
                f"{verb} INTO events (id, change, ts, actor, kind, data)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [(e["id"], number, e["ts"], e.get("actor"), e["kind"], json.dumps(e["data"]))
                 for e in events])
            if all_comments is not None:
                self._db.execute("DELETE FROM comments WHERE change = ?", (number,))
                self._db.executemany(
                    "INSERT OR REPLACE INTO comments (change, id, ts, data) VALUES (?, ?, ?, ?)",
                    [(number, c["id"], c["ts"], json.dumps(c)) for c in all_comments])
            self._db.commit()

    def change_comments(self, number: int) -> list[dict]:
        """Every stored comment of a change, oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT data FROM comments WHERE change = ? ORDER BY ts, id", (number,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def changes_info(self, numbers: Iterable[int]) -> dict[int, dict]:
        nums = list(numbers)
        out: dict[int, dict] = {}
        with self._lock:
            for i in range(0, len(nums), 500):
                chunk = nums[i:i + 500]
                q = ",".join("?" * len(chunk))
                for row in self._db.execute(
                        f"SELECT number, info FROM changes WHERE number IN ({q})", chunk):
                    out[row["number"]] = json.loads(row["info"])
        return out

    def board_events(self, user: str, since: str | None = None,
                     until: str | None = None) -> list[dict]:
        """Events on the board's changes with since < ts <= until, oldest first."""
        sql = ("SELECT e.id, e.change, e.ts, e.actor, e.kind, e.data FROM events e"
               " JOIN board_changes b ON b.change = e.change AND b.user = ?")
        args: list[Any] = [user]
        cond = []
        if since:
            cond.append("e.ts > ?")
            args.append(since)
        if until:
            cond.append("e.ts <= ?")
            args.append(until)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY e.ts, e.id"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{"id": r["id"], "change": r["change"], "ts": r["ts"], "actor": r["actor"],
                 "kind": r["kind"], "data": json.loads(r["data"])} for r in rows]

    def change_events(self, numbers: Iterable[int], until: str | None = None) -> list[dict]:
        """Every stored event of these changes (for thread context), oldest first."""
        nums = list(numbers)
        out: list[dict] = []
        with self._lock:
            for i in range(0, len(nums), 500):
                chunk = nums[i:i + 500]
                q = ",".join("?" * len(chunk))
                sql = f"SELECT id, change, ts, actor, kind, data FROM events WHERE change IN ({q})"
                args: list[Any] = list(chunk)
                if until:
                    sql += " AND ts <= ?"
                    args.append(until)
                for r in self._db.execute(sql, args):
                    out.append({"id": r["id"], "change": r["change"], "ts": r["ts"],
                                "actor": r["actor"], "kind": r["kind"],
                                "data": json.loads(r["data"])})
        out.sort(key=lambda e: (e["ts"], e["id"]))
        return out

    def oldest_event_ts(self, user: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT MIN(e.ts) AS m FROM events e JOIN board_changes b"
                " ON b.change = e.change AND b.user = ?", (user,)).fetchone()
        return row["m"] if row else None

    # -- per board ---------------------------------------------------------

    def board(self, user: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM board WHERE user = ?", (user,)).fetchone()
        if not row:
            return {"user": user, "account_id": None, "last_sync": None, "read_upto": None}
        return dict(row)

    def update_board(self, user: str, **values) -> None:
        current = self.board(user)
        current.update(values)
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO board (user, account_id, last_sync, read_upto)"
                " VALUES (?, ?, ?, ?)",
                (user, current["account_id"], current["last_sync"], current["read_upto"]))
            self._db.commit()

    def add_board_changes(self, user: str, numbers: Iterable[int]) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT OR IGNORE INTO board_changes (user, change) VALUES (?, ?)",
                [(user, n) for n in numbers])
            self._db.commit()

    def board_change_numbers(self, user: str) -> set[int]:
        with self._lock:
            rows = self._db.execute(
                "SELECT change FROM board_changes WHERE user = ?", (user,)).fetchall()
        return {r["change"] for r in rows}

    def board_reads(self, user: str) -> dict[int, str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT change, upto FROM board_reads WHERE user = ?", (user,)).fetchall()
        return {r["change"]: r["upto"] for r in rows}

    def read_mark(self, user: str, change: int) -> str:
        """Everything on this change at or before the mark is read: its own
        mark if it has one (read, or marked unread again), else the board's."""
        with self._lock:
            row = self._db.execute("SELECT upto FROM board_reads WHERE user = ? AND change = ?",
                                   (user, change)).fetchone()
        return row["upto"] if row else (self.board(user).get("read_upto") or "")

    def _set_mark(self, user: str, change: int, upto: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO board_reads (user, change, upto) VALUES (?, ?, ?)"
                " ON CONFLICT (user, change) DO UPDATE SET upto = excluded.upto",
                (user, change, upto))
            self._db.commit()

    def mark_read(self, user: str, change: int, upto: str) -> None:
        self._set_mark(user, change, max(self.read_mark(user, change), upto))

    def mark_unread(self, user: str, change: int, since: str) -> None:
        """Make what happened on the change after `since` unread again."""
        self._set_mark(user, change, since)

    def mark_all_read(self, user: str, upto: str) -> None:
        current = self.board(user).get("read_upto") or ""
        if upto > current:
            self.update_board(user, read_upto=upto)
        with self._lock:
            # Per-change marks at or below the new watermark say nothing more.
            self._db.execute("DELETE FROM board_reads WHERE user = ? AND upto <= ?", (user, upto))
            self._db.commit()
