"""Apple Mail collector — tracks emails via Envelope Index.

Reads from ~/Library/Mail/V*/MailData/Envelope Index (requires Full Disk Access).
Opened read-only in place (WAL snapshot); no copy.

First run: seeds with the last N days of emails (configurable via MAIL_SEED_DAYS).
Subsequent runs: incremental via ROWID watermark, deduped on global_message_id.

Each pass also looks at the last few days of mail and logs what happened to
each email after it arrived (opened, deleted, archived, junk) to mail_changes,
so the journal can tell an email read from one deleted at a glance.
"""

import email
import html
import logging
import re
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
_BODY_LEN = 3000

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


_TRACK_DAYS = 3
_RANK = {"trash": 4, "junk": 3, "inbox": 2, "archive": 1}
_CHANGE = {"trash": "deleted", "junk": "junk", "archive": "archived", "inbox": "moved to inbox"}


def place_of(mailbox_name: str) -> str | None:
    """Which kind of mailbox this is, or None for sent mail, drafts and labels."""
    lower = mailbox_name.lower()
    if "trash" in lower or "deleted" in lower:
        return "trash"
    if "spam" in lower or "junk" in lower:
        return "junk"
    if lower == "inbox":
        return "inbox"
    if "archive" in lower or lower == "all mail":
        return "archive"
    return None


def _emlx_path(rowid: int, url: str | None) -> Path | None:
    """Where Mail keeps one email's file. Mail splits files into folders by the
    digits of rowid // 1000, reversed (395846 -> Data/5/9/3/Messages)."""
    if not url or "://" not in url:
        return None
    rest = url.split("://", 1)[1]
    account, _, mbox = rest.partition("/")
    parts = [unquote(p) + ".mbox" for p in mbox.split("/") if p]
    if not parts:
        return None
    digits = "/".join(reversed(str(rowid // 1000))) if rowid >= 1000 else ""
    sub = f"Data/{digits}/Messages" if digits else "Data/Messages"
    for base in _MAIL_BASE.glob(f"V*/{account}"):
        for name in (f"{rowid}.emlx", f"{rowid}.partial.emlx"):
            for p in base.joinpath(*parts).glob(f"*/{sub}/{name}"):
                return p
    return None


def body_text(path: Path) -> str:
    """The readable text of an .emlx file: plain text if there is some, else
    the HTML with tags, styles and links taken out."""
    try:
        raw = path.read_bytes()
        i = raw.index(b"\n")              # first line is the message's byte count,
        raw = raw[i + 1:i + 1 + int(raw[:i])]   # and Mail's own plist follows it
        msg = email.message_from_bytes(raw)
    except (OSError, ValueError):
        return ""
    plain = html_part = ""
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except LookupError:   # a charset Python doesn't know
            continue
        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not html_part:
            html_part = text
    text = plain or html.unescape(re.sub(r"<[^>]+>", " ", re.sub(
        r"(?is)<(style|script)\b.*?</\1>", " ", html_part)))
    text = re.sub(r"<?https?://\S+>?", "", text)
    return re.sub(r"\s+", " ", text).strip()[:_BODY_LEN]


def _is_sent(mailbox_name: str) -> int:
    """Heuristic: is this a sent-mail folder? The Outbox holds what you just
    sent until the server takes it."""
    lower = mailbox_name.lower()
    return 1 if ("sent" in lower or "outbox" in lower) else 0


class MailCollector(BaseCollector):
    name = "mail"
    interval = config.MAIL_INTERVAL

    def setup(self) -> None:
        self._last_id: int | None = None
        saved = self.get_watermark()
        if saved is not None:
            self._last_id = int(saved)
        self._permission_warned = False
        # global_message_id -> (place, last viewed) as of the previous pass
        self._state: dict[int, tuple[str | None, float]] = {}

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
            self._urls: dict[int, str] = {}
            try:
                for rowid, url in conn.execute("SELECT ROWID, url FROM mailboxes"):
                    mailbox_map[rowid] = _mailbox_name_from_url(url)
                    self._urls[rowid] = url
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
            events += self._changes(conn, mailbox_map, gid_col)
            if gid_col != "NULL":
                self._fill_ids(conn)
                self._fill_bodies(conn)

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

    def _changes(self, conn, mailbox_map: dict[int, str], gid_col: str) -> list[Event]:
        """Compare every recent email's mailbox and last-viewed time with the
        previous pass and log what changed. An email can sit in several
        mailboxes at once (Gmail labels); trash wins, then junk, inbox, archive."""
        if gid_col == "NULL":
            return []
        now = time.time()
        cur: dict[int, tuple[str | None, float, str]] = {}
        for gid, mbox, viewed in conn.execute(
                "SELECT m.global_message_id, m.mailbox, m.date_last_viewed FROM messages m"
                " WHERE m.date_received >= ? AND m.global_message_id IS NOT NULL",
                (now - _TRACK_DAYS * 86400,)):
            name = mailbox_map.get(mbox, "")
            place = place_of(name)
            p0, v0, n0 = cur.get(gid, (None, 0.0, ""))
            if _RANK.get(place or "", 0) > _RANK.get(p0 or "", 0):
                p0, n0 = place, name
            cur[gid] = (p0, max(v0, viewed or 0.0), n0)

        events: list[Event] = []
        cols = ["timestamp", "global_message_id", "change", "mailbox", "exact"]
        for gid, (place, viewed, name) in cur.items():
            known = self._state.get(gid)
            exact = known is not None
            if known is None:
                known = self._stored_state(gid)
            if known is None:
                # Stored before Mail's ids were kept, or not stored yet: take
                # it as it is now and log what changes from here on.
                self._state[gid] = (place, viewed)
                continue
            place0, viewed0 = known
            if viewed and viewed > viewed0 + 60:
                events.append(Event(table="mail_changes", columns=cols,
                                    values=(viewed, gid, "opened", name, 1)))
            if place and place != place0:
                events.append(Event(table="mail_changes", columns=cols,
                                    values=(now, gid, _CHANGE[place], name, int(exact))))
            self._state[gid] = (place or place0, max(viewed, viewed0))
        return events

    def _stored_state(self, gid: int) -> tuple[str | None, float] | None:
        """An email's place and last view as the database last recorded them."""
        rows = self.db.query(
            "SELECT mailbox FROM mail_events WHERE global_message_id = ? LIMIT 1", (gid,))
        if not rows:
            return None
        place = place_of(rows[0][0] or "")
        viewed = 0.0
        for change, name, ts in self.db.query(
                "SELECT change, mailbox, timestamp FROM mail_changes"
                " WHERE global_message_id = ? ORDER BY timestamp", (gid,)):
            if change == "opened":
                viewed = max(viewed, ts)
            else:
                place = place_of(name or "") or place
        return place, viewed

    def _fill_ids(self, conn) -> None:
        """Emails stored before Mail's ids were kept can't be followed: find
        their id by arrival time and subject. The next pass then logs the
        last time each was opened, which Mail still remembers."""
        todo = self.db.query(
            "SELECT id, timestamp, subject FROM mail_events WHERE global_message_id IS NULL"
            " AND timestamp > ?", (time.time() - _TRACK_DAYS * 86400,))
        rows = []
        for rid, ts, subject in todo:
            got = conn.execute(
                "SELECT m.global_message_id FROM messages m"
                " LEFT JOIN subjects s ON m.subject = s.ROWID WHERE m.date_received = ?"
                " AND coalesce(s.subject, '') = ? AND m.global_message_id IS NOT NULL LIMIT 1",
                (ts, subject or "")).fetchone()
            if got and not self.db.exists(
                    "SELECT 1 FROM mail_events WHERE global_message_id = ?", (got[0],)):
                rows.append((got[0], rid))
                self._state.pop(got[0], None)   # let the next pass log its last view
        if rows:
            self.db.executemany(
                "UPDATE mail_events SET global_message_id = ? WHERE id = ?", rows)

    def _fill_bodies(self, conn, limit: int = 40) -> None:
        """Emails stored before bodies were kept, or whose file wasn't
        downloaded yet at arrival: find them where they are now and fill in
        their text. A few each pass, newest first."""
        todo = self.db.query(
            "SELECT id, global_message_id, timestamp, subject FROM mail_events"
            " WHERE body IS NULL AND timestamp > ?"
            " ORDER BY timestamp DESC LIMIT ?", (time.time() - 7 * 86400, limit))
        rows = []
        for rid, gid, ts, subject in todo:
            if gid is not None:
                found = conn.execute("SELECT ROWID, mailbox FROM messages"
                                     " WHERE global_message_id = ?", (gid,)).fetchall()
            else:   # stored before Mail's ids were kept: match arrival time and subject
                found = conn.execute(
                    "SELECT m.ROWID, m.mailbox FROM messages m"
                    " LEFT JOIN subjects s ON m.subject = s.ROWID"
                    " WHERE m.date_received = ? AND coalesce(s.subject, '') = ?",
                    (ts, subject or "")).fetchall()
            text = ""
            for rowid, mbox in found:
                text = self._body(rowid, mbox) or ""
                if text:
                    break
            rows.append((text, rid))   # "" marks looked-for and not there
        if rows:
            self.db.executemany("UPDATE mail_events SET body = ? WHERE id = ?", rows)

    def _body(self, rowid: int, mailbox_id: int) -> str | None:
        path = _emlx_path(rowid, getattr(self, "_urls", {}).get(mailbox_id))
        return (body_text(path) or None) if path else None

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
                         "global_message_id", "body"],
                values=(ts, rowid, mailbox_name, sender, subject,
                        subject[:_CONTENT_PREVIEW_LEN], _is_sent(mailbox_name),
                        read or 0, deleted or 0, flagged or 0, gid,
                        self._body(rowid, mailbox_id)),
            ))
        return events, skipped
