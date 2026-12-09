"""WhatsApp collector — captures visible chats when WhatsApp is focused.

Uses a compiled Swift helper that walks WhatsApp's accessibility tree
to extract chat list, messages, and header info.

Only activates when WhatsApp is the frontmost app. Deduplicates snapshots
by content hash to avoid redundant storage.

Timing strategy:
- Base interval is 2s (cheap NSWorkspace frontmost check).
- On focus-in: immediate first scrape.
- While focused: read just the open chat's name every poll (cheap), and
  re-scrape at once when it changes, so the log knows which chat was open
  when; otherwise re-scrape every 10s (the full AX walk is heavier).
- On focus-out: one final scrape to catch last-second activity.

Messages themselves come from WhatsApp's own store (whatsapp_db) whenever
it can be read, phone messages included; the screen's copies are then
used only for what was on screen when.
"""

import json
import logging
import sqlite3
import subprocess
import time

from AppKit import NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import chats, permissions, whatsapp_db
from snoopy.collectors.base import BaseCollector
from snoopy.redact import redact_values

log = logging.getLogger(__name__)

_WHATSAPP_BUNDLE = "net.whatsapp.WhatsApp"
_REFETCH_S = 10
_BACKFILL_KEY = "whatsapp_chat_messages_v1"
_STORE_KEY = "whatsapp_store_v1"        # screen copies replaced by the store's
_MARK_KEY = "whatsapp_store_pk"         # last store row read
_SYNC_S = 20
_RECENT_S = 2 * 86400   # older messages arriving later are history syncs


def _whatsapp_is_frontmost() -> bool:
    active = NSWorkspace.sharedWorkspace().activeApplication()
    if not active:
        return False
    return active.get("NSApplicationBundleIdentifier", "") == _WHATSAPP_BUNDLE


def _fetch_whatsapp(mode: str = "messages") -> dict | None:
    """Run the helper: "messages" for the full scrape, "header" for only the
    open chat's name."""
    try:
        result = subprocess.run(
            [str(config.WHATSAPP_HELPER), mode],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None

    permissions.note("Accessibility", "WhatsApp",
                     result.returncode != permissions.EXIT_NO_PERMISSION)
    if result.returncode != 0 or not result.stdout.strip():
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


class WhatsAppCollector(BaseCollector):
    name = "whatsapp"
    interval = config.WHATSAPP_INTERVAL

    def setup(self) -> None:
        self._last_snapshot_key: str | None = None
        self._was_frontmost: bool = False
        self._last_fetch_ts: float = 0
        self._last_chat: str = ""
        self._store: sqlite3.Connection | None = None
        self._next_sync: float = 0
        self._open_store()
        if self._store is None and not self.db.exists(
                "SELECT 1 FROM schema_meta WHERE key = ?", (_BACKFILL_KEY,)):
            self._backfill()
        if self._store is not None and not self.db.exists(
                "SELECT 1 FROM schema_meta WHERE key = ?", (_STORE_KEY,)):
            self._switch_to_store(self._store)

    def _open_store(self) -> None:
        if not whatsapp_db.STORE.exists():
            return  # WhatsApp isn't installed, or never signed in
        try:
            self._store = whatsapp_db.open_store()
        except sqlite3.Error as e:
            log.debug("[whatsapp] store unreadable: %s", e)
            self._store = None
        permissions.note("Full Disk Access", "WhatsApp", self._store is not None)

    def _set_meta(self, key: str, value) -> None:
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(key, str(value))])

    def _switch_to_store(self, store: sqlite3.Connection) -> None:
        """Once: the messages read off the screen give way to the store's,
        from when Snoopy first watched WhatsApp. Low slices of the last week
        that gain a message (one sent on the phone) are read again."""
        top = whatsapp_db.last_pk(store)
        first = self.db.query("SELECT MIN(timestamp) FROM whatsapp_events")[0][0] or time.time()
        events, _ = whatsapp_db.messages(store, 0, first)
        had = set(self.db.query("SELECT chat, text FROM chat_messages WHERE app = 'whatsapp'"))
        self.db.executemany("DELETE FROM chat_messages WHERE app = ?", [("whatsapp",)])
        self.db.batch_insert("chat_messages", chats.COLUMNS,
                             [redact_values(ev.values) for ev in events])
        week = time.time() - 7 * 86400
        starts = sorted({float(int(v[5] // 300 * 300)) for v in (ev.values for ev in events)
                         if v[5] >= week and (v[2], v[4]) not in had})
        self.db.executemany("UPDATE slices SET state = 'pending', next_try = 0"
                            " WHERE start = ? AND state = 'done'", [(a,) for a in starts])
        self._set_meta(_MARK_KEY, top)
        self._set_meta(_STORE_KEY, time.time())
        log.info("[whatsapp] %d messages from the store replace %d read off the screen;"
                 " %d slices to read again", len(events), len(had), len(starts))

    def _sync(self, store: sqlite3.Connection, now: float) -> None:
        """New rows in the store since the last look."""
        self._next_sync = now + _SYNC_S
        row = self.db.query("SELECT value FROM schema_meta WHERE key = ?", (_MARK_KEY,))
        try:
            mark = int(row[0][0]) if row else whatsapp_db.last_pk(store)
            events, top = whatsapp_db.messages(store, mark, now - _RECENT_S, seen=now)
        except sqlite3.Error as e:
            log.debug("[whatsapp] store read failed: %s", e)
            self._open_store()
            return
        self.buffer.push_many(events)
        if top != mark or not row:
            self._set_meta(_MARK_KEY, top)

    def _backfill(self) -> None:
        """Store each message of the snapshots taken before chat_messages
        existed, once."""
        rows = []
        for ts, chat, msgs in self.db.query(
                "SELECT timestamp, chat_name, messages FROM whatsapp_events ORDER BY timestamp"):
            try:
                data = {"chat_name": chat, "messages": json.loads(msgs)}
            except (TypeError, json.JSONDecodeError):
                continue
            rows += [redact_values(ev.values) for ev in chats.whatsapp_messages(data, ts)]
        if rows:
            self.db.batch_insert("chat_messages", chats.COLUMNS, rows)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_BACKFILL_KEY, str(time.time()))])
        log.info("[whatsapp] stored %d messages from earlier snapshots", len(rows))

    def _emit(self, data: dict) -> None:
        messages = data.get("messages", [])
        chat_list = data.get("chat_list", [])

        if not messages and not chat_list:
            return

        key = json.dumps({"m": messages, "cl": chat_list}, sort_keys=True)
        if key == self._last_snapshot_key:
            return
        self._last_snapshot_key = key

        seen = time.time()
        if self._store is None:
            self.buffer.push_many(chats.whatsapp_messages(data, seen))
        self.buffer.push(Event(
            table="whatsapp_events",
            columns=[
                "timestamp", "chat_name", "chat_members",
                "messages", "chat_list",
            ],
            values=(
                seen,
                data.get("chat_name", ""),
                data.get("chat_members", ""),
                json.dumps(messages),
                json.dumps(chat_list),
            ),
        ))

    def collect(self) -> None:
        if self._store is not None and time.time() >= self._next_sync:
            self._sync(self._store, time.time())
        focused = _whatsapp_is_frontmost()

        if not focused:
            if self._was_frontmost:
                self._was_frontmost = False
                data = _fetch_whatsapp()
                if data and "error" not in data:
                    self._emit(data)
            return

        now = time.time()

        if self._was_frontmost and (now - self._last_fetch_ts) < _REFETCH_S:
            header = _fetch_whatsapp("header")
            chat = (header or {}).get("chat_name", "")
            if not chat or chat == self._last_chat:
                return  # same chat: the full scrape can wait

        self._was_frontmost = True
        self._last_fetch_ts = now

        data = _fetch_whatsapp()
        if not data or "error" in data:
            return

        self._last_chat = data.get("chat_name", "") or self._last_chat
        self._emit(data)
