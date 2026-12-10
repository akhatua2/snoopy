"""Getting Low's connection working again after a pass fails."""

from __future__ import annotations

import logging
import os
import sqlite3
import traceback

log = logging.getLogger(__name__)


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
