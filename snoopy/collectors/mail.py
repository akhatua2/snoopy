"""Apple Mail collector — tracks emails via Envelope Index.

Reads from ~/Library/Mail/V*/MailData/Envelope Index (requires Full Disk Access).
Opened read-only in place (WAL snapshot); no copy.

First run: seeds with the last N days of emails (configurable via MAIL_SEED_DAYS).
Subsequent runs: incremental via ROWID watermark, deduped on global_message_id.
"""

import logging
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors._sqlite_ro import connect_readonly
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_MAIL_BASE = Path("~/Library/Mail").expanduser()
_CONTENT_PREVIEW_LEN = 100_000

_QUERY_COLUMNS = """
    m.ROWID, m.date_received, m.read, m.deleted, m.flagged,
    m.mailbox, sub.subject, a.address
"""

_QUERY_JOINS = """
    FROM messages m
    LEFT JOIN subjects sub ON m.subject = sub.ROWID
    LEFT JOIN addresses a ON m.sender = a.ROWID
"""


def _find_envelope_index() -> Path | None:
    """Locate the Envelope Index DB under ~/Library/Mail."""
    if not _MAIL_BASE.exists():
        return None
    try:
        versions = [p for p in _MAIL_BASE.iterdir() if p.is_dir() and p.name.startswith("V")]
    except OSError:
        return None
    for v in sorted(versions, key=lambda p: p.name, reverse=True):
        maildata = v / "MailData"
        if not maildata.exists():
            continue
        for name in ("Envelope Index", "Envelope Index.db"):
            p = maildata / name
            if p.exists():
                return p
    return None


def _mailbox_name_from_url(url: str | None) -> str:
    """Extract human-readable mailbox name from the mailbox url column.

    e.g. 'imap://user@imap.gmail.com/Sent%20Items' -> 'Sent Items'
    """
    if not url:
        return ""
    parts = url.rstrip("/").split("/")
    return unquote(parts[-1]) if parts else ""


def _is_sent(mailbox_name: str) -> int:
    """Heuristic: is this a sent-mail folder?"""
    lower = mailbox_name.lower()
    return 1 if ("sent" in lower) else 0


class MailCollector(BaseCollector):
    name = "mail"
    interval = config.MAIL_INTERVAL

    def setup(self) -> None:
        self._last_id: int | None = None
        saved = self.get_watermark()
        if saved is not None:
            self._last_id = int(saved)
        self._permission_warned = False

    def collect(self) -> None:
        idx_path = _find_envelope_index()
        if idx_path is None:
            log.debug("Envelope Index not found — Mail may not be set up")
            return

        try:
            conn = connect_readonly(idx_path)
            conn.execute("SELECT 1 FROM messages LIMIT 1")
        except sqlite3.DatabaseError:
            if not self._permission_warned:
                log.warning("Mail Envelope Index unreadable (needs Full Disk Access?) — skipping")
                self._permission_warned = True
            self._cycle_error = "source DB unreadable (Full Disk Access?)"
            return

        try:
            mailbox_map = {}
            try:
                for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
                    mailbox_map[rowid] = _mailbox_name_from_url(url)
            except sqlite3.OperationalError:
                pass

            cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
            gid_col = "m.global_message_id" if "global_message_id" in cols else "NULL"
            max_id = conn.execute("SELECT MAX(ROWID) FROM messages").fetchone()[0] or 0

            if self._last_id is None:
                cutoff = time.time() - (config.MAIL_SEED_DAYS * 86400)
                where, params = "m.date_received >= ?", (cutoff,)
            else:
                where, params = "m.ROWID > ?", (self._last_id,)
            cur = conn.execute(
                f"SELECT {_QUERY_COLUMNS}, {gid_col} {_QUERY_JOINS} "
                f"WHERE {where} ORDER BY m.ROWID",
                params,
            )
            events, skipped = self._rows_to_events(cur, mailbox_map)

            first_run = self._last_id is None
            if events:
                self.buffer.push_many(events)
            if events or first_run or max_id > (self._last_id or 0):
                self._last_id = max(max_id, self._last_id or 0)
                self.set_watermark(str(self._last_id))
            if first_run:
                log.info("[%s] first run — seeded %d messages from last %d day(s)",
                         self.name, len(events), config.MAIL_SEED_DAYS)
            elif events or skipped:
                log.info("[%s] collected %d new messages (%d re-indexed duplicates skipped)",
                         self.name, len(events), skipped)
        except sqlite3.DatabaseError as e:
            # Watermark only advances after a full pass, so nothing is lost.
            self.soft_error(f"Mail DB read failed, will retry: {e}")
        finally:
            conn.close()

    def _already_stored(self, gid, ts, sender, subject) -> bool:
        """Mail re-indexes mailboxes and moves assign new ROWIDs, so the same
        email shows up again with a higher ROWID. Dedupe on Mail's stable
        global_message_id, falling back to (timestamp, sender, subject) for
        rows stored before that column existed."""
        if gid is not None and self.db.exists(
            "SELECT 1 FROM mail_events WHERE global_message_id = ?", (gid,)
        ):
            return True
        return self.db.exists(
            "SELECT 1 FROM mail_events WHERE timestamp = ? AND sender = ? AND subject = ?",
            (ts, sender, subject),
        )

    def _rows_to_events(
        self, cur: sqlite3.Cursor, mailbox_map: dict[int, str],
    ) -> tuple[list[Event], int]:
        events: list[Event] = []
        seen: set = set()
        skipped = 0
        for (rowid, date_received, read, deleted, flagged, mailbox_id,
             subject, sender, gid) in cur:
            ts = date_received if date_received else time.time()
            sender, subject = sender or "", subject or ""
            key = gid if gid is not None else (ts, sender, subject)
            if key in seen or self._already_stored(gid, ts, sender, subject):
                skipped += 1
                continue
            seen.add(key)
            mailbox_name = mailbox_map.get(mailbox_id, "")
            events.append(Event(
                table="mail_events",
                columns=["timestamp", "message_id", "mailbox", "sender", "subject",
                         "content_preview", "is_from_me", "read", "deleted", "flagged",
                         "global_message_id"],
                values=(ts, rowid, mailbox_name, sender, subject,
                        subject[:_CONTENT_PREVIEW_LEN], _is_sent(mailbox_name),
                        read or 0, deleted or 0, flagged or 0, gid),
            ))
        return events, skipped
