"""iMessage collector — tracks sent and received messages via chat.db.

Reads from ~/Library/Messages/chat.db (requires Full Disk Access).
Opened read-only in place (WAL snapshot); no copy.
Tracks ROWID watermark for incremental reads.

macOS Messages date format: nanoseconds since 2001-01-01.
On modern macOS, message text is often in attributedBody (NSArchiver blob)
rather than the plain text column.
"""

import logging
import re
import sqlite3
import time
from pathlib import Path

import snoopy.config as config
from snoopy._native import extract_attributed_body_text as _extract_text_from_attributed_body
from snoopy.buffer import Event
from snoopy.collectors._sqlite_ro import connect_readonly
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_MESSAGES_DB = Path("~/Library/Messages/chat.db").expanduser()
_APPLE_EPOCH_OFFSET = 978307200  # seconds between 2001-01-01 and 1970-01-01
_CONTENT_PREVIEW_LEN = 100_000


_ADDRESSBOOK_DIR = Path("~/Library/Application Support/AddressBook").expanduser()
_CONTACTS_REFRESH_S = 3600


def _contact_key(handle: str) -> str:
    """Normalise a phone number or email so differently formatted handles
    match: the last 10 digits of a phone number, or the lowercased email."""
    handle = (handle or "").strip()
    if "@" in handle:
        return handle.lower()
    digits = "".join(c for c in handle if c.isdigit())
    return digits[-10:] if len(digits) >= 7 else ""


def _build_contact_map(root: Path = _ADDRESSBOOK_DIR) -> dict[str, str]:
    """Map phone numbers / emails to contact names from the AddressBook DBs.

    Read straight from the per-account SQLite stores (covered by the Full
    Disk Access the daemon already needs for chat.db): the Contacts
    framework needs its own permission prompt, which a background agent
    never gets, so it silently returned nothing.
    """
    mapping: dict[str, str] = {}
    for db_path in sorted(root.glob("**/AddressBook-v22.abcddb")):
        try:
            conn = connect_readonly(db_path)
        except sqlite3.DatabaseError:
            continue
        try:
            for table, col in (("ZABCDPHONENUMBER", "ZFULLNUMBER"),
                               ("ZABCDEMAILADDRESS", "ZADDRESS")):
                for handle, first, last, nick, org in conn.execute(
                    f"SELECT h.{col}, r.ZFIRSTNAME, r.ZLASTNAME, r.ZNICKNAME, r.ZORGANIZATION "
                    f"FROM {table} h JOIN ZABCDRECORD r ON h.ZOWNER = r.Z_PK"
                ):
                    name = (f"{first or ''} {last or ''}".strip() or nick or org or "").strip()
                    key = _contact_key(handle)
                    if name and key:
                        mapping.setdefault(key, name)
        except sqlite3.DatabaseError as e:
            log.debug("skipping %s: %s", db_path, e)
        finally:
            conn.close()
    if mapping:
        log.info("resolved %d contact handles from AddressBook", len(mapping))
    else:
        log.info("no AddressBook contacts readable; keeping raw handles")
    return mapping


# Messages files texts from businesses as transactional / promotional and
# tags their handle: "48073(smsft)" is the same sender as "48073".
_SMS_FILTER_RE = re.compile(r"\(sms[a-z]{1,3}\)$")
_FILTER_REPAIR_KEY = "messages_sms_filter_tag_v1"


def _resolve_phone(handle: str, contacts: dict[str, str]) -> str:
    """Contact name for a phone number / email handle, else the handle."""
    handle = _SMS_FILTER_RE.sub("", handle or "")
    if not contacts or not handle:
        return handle
    return contacts.get(_contact_key(handle)) or handle


class MessagesCollector(BaseCollector):
    name = "messages"
    interval = config.MESSAGES_INTERVAL

    def setup(self) -> None:
        self._last_id: int | None = None
        saved = self.get_watermark()
        if saved is not None:
            self._last_id = int(saved)
        self._permission_warned = False
        self._contacts: dict[str, str] = _build_contact_map()
        self._contacts_at = time.time()
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_FILTER_REPAIR_KEY,)):
            self._drop_filter_tags()

    def _drop_filter_tags(self) -> None:
        """Once: take the "(smsft)" tag off senders stored before it was
        dropped, so one business isn't two chats."""
        rows = [(_resolve_phone(contact, self._contacts), _resolve_phone(chat, self._contacts), i)
                for i, contact, chat in self.db.query(
                    "SELECT id, contact, chat_name FROM message_events"
                    " WHERE contact LIKE '%(sms%)' OR chat_name LIKE '%(sms%)'")]
        if rows:
            self.db.executemany(
                "UPDATE message_events SET contact = ?, chat_name = ? WHERE id = ?", rows)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_FILTER_REPAIR_KEY, str(time.time()))])
        log.info("[messages] took the SMS filter tag off %d stored messages", len(rows))

    def collect(self) -> None:
        if not _MESSAGES_DB.exists():
            return

        try:
            conn = connect_readonly(_MESSAGES_DB)
            conn.execute("SELECT 1 FROM message LIMIT 1")
        except sqlite3.DatabaseError:
            if not self._permission_warned:
                log.warning("Messages chat.db unreadable (needs Full Disk Access?) — skipping")
                self._permission_warned = True
            self._cycle_error = "source DB unreadable (Full Disk Access?)"
            return

        if time.time() - self._contacts_at > _CONTACTS_REFRESH_S:
            self._contacts = _build_contact_map() or self._contacts
            self._contacts_at = time.time()

        try:
            # First run: skip historical messages
            if self._last_id is None:
                row = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()
                self._last_id = row[0] or 0
                self.set_watermark(str(self._last_id))
                log.info(
                    "[%s] first run — skipping existing messages, tracking new only",
                    self.name,
                )
                return

            cur = conn.execute(
                """SELECT m.ROWID, m.text, m.is_from_me, m.date, m.service,
                          m.cache_has_attachments, h.id,
                          COALESCE(NULLIF(c.display_name, ''), c.chat_identifier, h.id, ''),
                          m.attributedBody, m.destination_caller_id
                   FROM message m
                   LEFT JOIN handle h ON m.handle_id = h.ROWID
                   LEFT JOIN chat_message_join cmj ON m.ROWID = cmj.message_id
                   LEFT JOIN chat c ON cmj.chat_id = c.ROWID
                   WHERE m.ROWID > ?
                   ORDER BY m.ROWID""",
                (self._last_id,),
            )

            events = []
            max_id = self._last_id
            for row in cur:
                rowid, text, is_from_me, date, service, has_attach, \
                    handle_id, chat_name, attr_body, dest_caller = row

                # Convert Apple nanosecond timestamp to Unix epoch
                ts = date / 1_000_000_000 + _APPLE_EPOCH_OFFSET if date else time.time()

                content = (text or "")[:_CONTENT_PREVIEW_LEN]
                if not content and attr_body is not None:
                    # attributedBody is an NSArchiver blob; the native extractor
                    # requires bytes. Some rows have empty text AND a NULL blob —
                    # guard both the input and a possible None return so one bad
                    # row can't stall the watermark forever.
                    extracted = _extract_text_from_attributed_body(attr_body)
                    content = (extracted or "")[:_CONTENT_PREVIEW_LEN]
                # The object-replacement mark (U+FFFC) stands where an image or
                # file sits in the text; U+FFFD is what's left of a sticker or
                # link preview the extractor couldn't read.
                content = content.replace("\ufffc", " [attachment] ").replace("\ufffd", "")
                content = re.sub(r"\s{2,}", " ", content).strip()
                if not content and has_attach:
                    content = "[attachment]"

                contact = handle_id or dest_caller or ""
                contact = _resolve_phone(contact, self._contacts)
                # 1:1 chats fall back to chat_identifier, i.e. the number again
                chat_name = _resolve_phone(chat_name or "", self._contacts)
                events.append(Event(
                    table="message_events",
                    columns=["timestamp", "contact", "is_from_me", "content_preview",
                             "has_attachment", "service", "chat_name"],
                    values=(ts, contact, is_from_me or 0, content,
                            has_attach or 0, service or "", chat_name or ""),
                ))
                max_id = max(max_id, rowid)

            if events:
                self.buffer.push_many(events)
                self._last_id = max_id
                self.set_watermark(str(max_id))
                log.info("[%s] collected %d messages", self.name, len(events))
        except sqlite3.DatabaseError as e:
            # Watermark only advances after a full pass, so nothing is lost.
            self.soft_error(f"Messages DB read failed, will retry: {e}")
        finally:
            conn.close()
