"""After a step of reading your day fails: getting its connection working
again, and keeping count so `snoopy health` can say so.

Every step catches its own failures and tries again on the next pass, so the
rest of the day still gets read. That also hid them: in December 2026 slices
failed for days while health showed nothing wrong."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import traceback
from typing import Any

log = logging.getLogger(__name__)

STEP_PREFIX = "step:"   # rows in collector_state, one per step that has failed
KEEP_TRIES = 10


def where(e: BaseException) -> str:
    """The last line of Snoopy's own code the error passed through."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ours = [f for f in traceback.extract_tb(e.__traceback__) if f.filename.startswith(root)]
    if not ours:
        return "?"
    f = ours[-1]
    return f"{os.path.relpath(f.filename, os.path.dirname(root))}:{f.lineno} in {f.name}"


def recover(conn: sqlite3.Connection) -> None:
    """Undo a failed pass's unsaved writes. A connection left inside a failed
    transaction keeps its old view of the database, and every later write on it
    fails with "database is locked" until it is rolled back."""
    try:
        conn.rollback()
    except sqlite3.Error as e:
        log.warning("[understand] could not roll back: %s", e)


def failed(conn: sqlite3.Connection, step: str, e: BaseException, note: str = "") -> None:
    """A step failed: undo what it hadn't saved, log it and count it."""
    recover(conn)
    log.warning("[%s] failed at %s%s: %s", step, where(e), note, e)
    _count(conn, step, ok=False, error=f"{type(e).__name__}: {e}")


def worked(conn: sqlite3.Connection, step: str) -> None:
    """A step ran. Writes nothing unless it failed lately."""
    _count(conn, step, ok=True)


def _count(conn: sqlite3.Connection, step: str, ok: bool, error: str = "") -> None:
    key, now = STEP_PREFIX + step, time.time()
    try:
        row = conn.execute("SELECT last_watermark FROM collector_state WHERE collector_name = ?",
                           (key,)).fetchone()
        st: dict[str, Any] = (json.loads(row[0]) if row
                              else {"failed": [], "error": "", "at": 0.0})
        if ok and not any(st["failed"]):
            return
        st["failed"] = (st["failed"] + [not ok])[-KEEP_TRIES:]
        if not ok:
            st["error"], st["at"] = error[:300], now
        with conn:
            conn.execute("INSERT OR REPLACE INTO collector_state"
                         " (collector_name, last_watermark, last_run_timestamp)"
                         " VALUES (?, ?, ?)", (key, json.dumps(st), now))
    except sqlite3.Error as e:
        log.debug("[%s] could not save how it went: %s", step, e)
