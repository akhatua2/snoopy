"""Slack collector — captures visible messages when Slack is focused.

Uses a compiled Swift helper that sets AXEnhancedUserInterface on Slack's
Electron process and walks the accessibility tree to extract messages.

Only activates when Slack is the frontmost app. Deduplicates snapshots
by message content to avoid redundant storage.

Timing strategy:
- Base interval is 2s (cheap NSWorkspace frontmost check).
- On focus-in: immediate first scrape.
- While focused: re-scrape every 2s while you type or click (a message sent
  right before switching chats is still on screen for one read), else 10s.
- On focus-out: one final scrape to catch last-second sends/reactions.
"""

import json
import logging
import subprocess
import time

from AppKit import NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import chats, permissions
from snoopy.collectors.base import BaseCollector
from snoopy.redact import redact_values

log = logging.getLogger(__name__)

_SLACK_BUNDLE = "com.tinyspeck.slackmacgap"
# Seconds between reads while Slack stays focused: every 2s while you're
# typing or clicking (a message sent just before switching chats is still on
# screen for one read), every 10s while you only read.
_REFETCH_S = 10
_REFETCH_ACTIVE_S = 2
_ACTIVE_S = 10     # input this recent counts as typing or clicking


def _input_age() -> float:
    """Seconds since the last keystroke or click anywhere."""
    try:
        import Quartz
        return Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGAnyInputEventType)
    except Exception:
        return 0.0
_BACKFILL_KEY = "slack_chat_messages_v2"  # v2: without "APP" / "replied to a thread:" badges


def _slack_is_frontmost() -> bool:
    """Check if Slack is the active (focused) app via NSWorkspace."""
    active = NSWorkspace.sharedWorkspace().activeApplication()
    if not active:
        return False
    return active.get("NSApplicationBundleIdentifier", "") == _SLACK_BUNDLE


def _fetch_messages() -> dict | None:
    """Run the slack_helper Swift binary and parse its JSON output."""
    try:
        result = subprocess.run(
            [str(config.SLACK_HELPER), "messages"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None

    permissions.note("Accessibility", "Slack",
                     result.returncode != permissions.EXIT_NO_PERMISSION)
    if result.returncode != 0 or not result.stdout.strip():
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


_NOISE_KEY = "slack_last_reply_cleaned_v2"  # v2: a label with no text above it


class SlackCollector(BaseCollector):
    name = "slack"
    interval = config.SLACK_INTERVAL

    def setup(self) -> None:
        self._last_snapshot_key: str | None = None
        self._told = False
        self._was_frontmost: bool = False
        self._last_fetch_ts: float = 0
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_BACKFILL_KEY,)):
            self._backfill()
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_NOISE_KEY,)):
            self._clean_noise()

    def _clean_noise(self) -> None:
        """Once: messages stored with a "Last reply N ago" line under them
        were copies of ones already stored, or kept the line in their text.
        The Low slices they were in, from the last week, are read again."""
        import sqlite3
        rows = self.db.query("SELECT id, chat, sender, text, sent_at, key FROM chat_messages"
                             " WHERE app = 'slack' ORDER BY id")
        drop, fix = chats.slack_noise_fixes(rows)
        when = {r[0]: r[4] for r in rows}
        for text, key, rid in fix:
            try:
                self.db.executemany("UPDATE chat_messages SET text = ?, key = ? WHERE id = ?",
                                    [(text, key, rid)])
            except sqlite3.IntegrityError:   # the clean copy was there under another time
                drop.append(rid)
        self.db.executemany("DELETE FROM chat_messages WHERE id = ?", [(i,) for i in drop])
        week = time.time() - 7 * 86400
        starts = sorted({float(int(when[i] // 300 * 300)) for i in drop + [f[2] for f in fix]
                         if when.get(i) and when[i] >= week})
        self.db.executemany("UPDATE slices SET state = 'pending', next_try = 0"
                            " WHERE start = ? AND state = 'done'", [(a,) for a in starts])
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_NOISE_KEY, str(time.time()))])
        log.info("[slack] last-reply copies: %d removed, %d cleaned, %d slices to read again",
                 len(drop), len(fix), len(starts))

    def _backfill(self) -> None:
        """Store each message of the snapshots taken before chat_messages
        existed, once."""
        # Rebuilt from the snapshots: v1 kept badges in the text, so a reply
        # also sent to the channel was stored twice.
        self.db.executemany("DELETE FROM chat_messages WHERE app = ?", [("slack",)])
        rows = []
        for ts, ws, chat, msgs in self.db.query(
                "SELECT timestamp, workspace, channel_name, messages FROM slack_events"
                " ORDER BY timestamp"):
            try:
                data = {"workspace": ws, "channel_name": chat, "messages": json.loads(msgs)}
            except (TypeError, json.JSONDecodeError):
                continue
            rows += [redact_values(ev.values) for ev in chats.slack_messages(data, ts)]
        if rows:
            self.db.batch_insert("chat_messages", chats.COLUMNS, rows)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_BACKFILL_KEY, str(time.time()))])
        log.info("[slack] stored %d messages from earlier snapshots", len(rows))

    def _emit(self, data: dict) -> None:
        """Emit a slack_events row if the visible state changed."""
        messages = data.get("messages", [])
        if not messages:
            return

        unread = data.get("unread", [])

        key = json.dumps({"m": messages, "u": unread}, sort_keys=True)
        if key == self._last_snapshot_key:
            return
        self._last_snapshot_key = key

        seen = time.time()
        self.buffer.push_many(chats.slack_messages(data, seen))
        self.buffer.push(Event(
            table="slack_events",
            columns=[
                "timestamp", "workspace", "channel_name",
                "messages", "unread",
            ],
            values=(
                seen,
                data.get("workspace", ""),
                data.get("channel_name", ""),
                json.dumps(messages),
                json.dumps(unread) if unread else None,
            ),
        ))

    def collect(self) -> None:
        focused = _slack_is_frontmost()

        if not focused:
            self._told = False
            if self._was_frontmost:
                # Slack just lost focus — one final scrape to catch last-second activity
                self._was_frontmost = False
                data = _fetch_messages()
                if data and "error" not in data:
                    self._emit(data)
            return

        now = time.time()

        # If Slack was already focused, throttle fetches to every _REFETCH_S
        every = _REFETCH_ACTIVE_S if _input_age() < _ACTIVE_S else _REFETCH_S
        if self._was_frontmost and (now - self._last_fetch_ts) < every:
            return

        self._was_frontmost = True
        self._last_fetch_ts = now

        data = _fetch_messages()
        if not data or "error" in data:
            # Say why once per visit, so a Slack that stops recording says why.
            if not self._told:
                self._told = True
                log.warning("[slack] couldn't read Slack: %s",
                            data.get("error") if data else "no answer from slack_helper")
            return

        self._emit(data)
