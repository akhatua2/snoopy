"""Thread-safe event buffer that flushes to SQLite in batches."""

import logging
import threading
from dataclasses import dataclass

import snoopy.config as config
from snoopy.db import Database, is_busy
from snoopy.redact import redact_values

log = logging.getLogger(__name__)


@dataclass
class Event:
    """A single collected event destined for a DB table."""
    table: str
    columns: list[str]
    values: tuple


class EventBuffer:
    """Accumulates events from collector threads and flushes them to the DB."""

    def __init__(self, db: Database):
        self._db = db
        self._lock = threading.Lock()
        self._events: list[Event] = []

    def push(self, event: Event):
        with self._lock:
            self._events.append(event)
            if len(self._events) >= config.BUFFER_MAX_SIZE:
                self._flush_locked()

    def push_many(self, events: list[Event]):
        with self._lock:
            self._events.extend(events)
            if len(self._events) >= config.BUFFER_MAX_SIZE:
                self._flush_locked()

    def flush(self):
        """Flush all pending events to the database."""
        with self._lock:
            self._flush_locked()

    def _flush_locked(self):
        """Must be called while holding self._lock."""
        if not self._events:
            return
        # Group by table for batch inserts
        by_table: dict[str, list[Event]] = {}
        for ev in self._events:
            by_table.setdefault(ev.table, []).append(ev)

        count = len(self._events)
        self._events.clear()

        for table, events in by_table.items():
            try:
                self._db.batch_insert(table, events[0].columns,
                                      [redact_values(ev.values) for ev in events])
            except Exception as e:
                if is_busy(e):
                    # Nothing is wrong with the rows: keep them for the next flush.
                    self._events.extend(events)
                    log.warning("database busy, keeping %d %s rows for the next flush",
                                len(events), table)
                else:
                    log.exception("flush failed for table %s (%d rows)", table, len(events))

        log.debug("flushed %d events across %d tables", count - len(self._events),
                  len(by_table))
