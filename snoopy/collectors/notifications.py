"""Notification collector — reads macOS notification history.

Reads from the notification database in ~/Library/Group Containers/.
This requires Full Disk Access. On macOS Sequoia+ the DB format may
have changed, so we handle errors gracefully.
"""

import json
import logging
import plistlib
import sqlite3
import time
from pathlib import Path

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors._sqlite_ro import connect_readonly
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# delivered_date is Core Data time: seconds since 2001-01-01
_MAC_EPOCH_OFFSET = 978307200


def _find_notification_db() -> Path | None:
    """Find the macOS notification center database."""
    base = Path("~/Library/Group Containers/group.com.apple.usernoted").expanduser()
    db_path = base / "db2" / "db"
    if db_path.exists():
        return db_path
    # Fallback for older macOS
    db_path = base / "db" / "db"
    if db_path.exists():
        return db_path
    return None


_SEEN_KEEP = 2000


def _content(data: bytes | None) -> str:
    if not data:
        return ""
    try:
        plist = plistlib.loads(data)
    except Exception:
        return ""
    req = plist.get("req", {}) if isinstance(plist, dict) else {}
    if not isinstance(req, dict):
        return ""
    title, body = str(req.get("titl") or ""), str(req.get("body") or "")
    return f"{title}: {body}" if title and body else (title or body)


def _event_ts(delivered, requested, now: float) -> float:
    """Calendar pre-schedules alerts, so delivered_date can be a future fire
    date (rows dated Dec 17/24/31 broke health and gap recovery)."""
    for t in (delivered, requested):
        if t:
            ts = t + _MAC_EPOCH_OFFSET
            if ts <= now + 300:
                return ts
    return now


class NotificationCollector(BaseCollector):
    """Tracks notifications by record uuid.

    usernoted keeps only ~20 rows and reuses rec_ids (no AUTOINCREMENT): when
    the newest notification is dismissed the max id drops. A rec_id watermark
    produced ~1300 false "DB was reset" warnings and silently skipped new rows
    that reused an id. Remembering recently seen uuids avoids both.
    """

    name = "notifications"
    interval = config.NOTIFICATION_INTERVAL

    def setup(self) -> None:
        # Rows stored before _event_ts kept future fire dates: drop them.
        self.db.executemany("DELETE FROM notification_events WHERE timestamp > ?",
                            [(time.time() + 300,)])
        saved = self.get_watermark()
        self._seen: list[str] | None = None
        self._legacy_last_id: int | None = None
        if saved:
            try:
                self._seen = list(json.loads(saved)["uuids"])
            except (ValueError, KeyError, TypeError):
                self._legacy_last_id = int(saved)
        self._permission_warned = False

    def collect(self) -> None:
        db_path = _find_notification_db()
        if db_path is None:
            log.debug("notification DB not found")
            return
        try:
            conn = connect_readonly(db_path)
            conn.execute("SELECT 1 FROM record LIMIT 1")
        except sqlite3.DatabaseError:
            if not self._permission_warned:
                log.warning("notification DB unreadable (needs Full Disk Access?) — skipping")
                self._permission_warned = True
            self._cycle_error = "source DB unreadable (Full Disk Access?)"
            return

        try:
            app_map = {}
            try:
                for app_id, ident in conn.execute("SELECT app_id, identifier FROM app"):
                    app_map[app_id] = ident
            except sqlite3.OperationalError:
                pass

            rows = conn.execute(
                """SELECT rec_id, uuid, app_id, delivered_date, request_date, data
                   FROM record ORDER BY rec_id"""
            ).fetchall()
        except sqlite3.DatabaseError as e:
            self.soft_error(f"notification DB read failed, will retry: {e}")
            return
        finally:
            conn.close()

        def key(rec_id, uuid) -> str:
            return uuid.hex() if isinstance(uuid, bytes) else str(uuid or rec_id)

        if self._seen is None:
            # First run, or migrating from the rec_id watermark: treat what is
            # already there as seen (except rows past the legacy watermark).
            legacy = self._legacy_last_id
            self._seen = [
                key(r[0], r[1]) for r in rows if legacy is None or r[0] <= legacy
            ]
            rows = [r for r in rows if legacy is not None and r[0] > legacy]
            if legacy is None:
                self._save()
                log.info("[%s] first run — tracking new notifications only", self.name)
                return

        seen = set(self._seen)
        now = time.time()
        events = []
        for rec_id, uuid, app_id, delivered, requested, data in rows:
            k = key(rec_id, uuid)
            if k in seen:
                continue
            seen.add(k)
            self._seen.append(k)
            events.append(Event(
                table="notification_events",
                columns=["timestamp", "app_name", "content_preview", "response_latency_s"],
                values=(_event_ts(delivered, requested, now),
                        app_map.get(app_id, str(app_id or "")), _content(data), 0),
            ))

        if events or self._legacy_last_id is not None:
            self._legacy_last_id = None
            self._seen = self._seen[-_SEEN_KEEP:]
            self._save()
        if events:
            self.buffer.push_many(events)
            log.info("[%s] collected %d notifications", self.name, len(events))

    def _save(self) -> None:
        self.set_watermark(json.dumps({"uuids": self._seen}))
