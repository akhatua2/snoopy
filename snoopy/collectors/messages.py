"""iMessage collector — tracks sent and received messages via chat.db.

Reads from ~/Library/Messages/chat.db (requires Full Disk Access).
Copy-before-read to avoid locking issues with Messages.app.
Tracks ROWID watermark for incremental reads.

macOS Messages date format: nanoseconds since 2001-01-01.
On modern macOS, message text is often in attributedBody (NSArchiver blob)
rather than the plain text column.
"""

import logging
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

import snoopy.config as config
from snoopy._native import extract_attributed_body_text as _extract_text_from_attributed_body
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_MESSAGES_DB = Path("~/Library/Messages/chat.db").expanduser()
_APPLE_EPOCH_OFFSET = 978307200  # seconds between 2001-01-01 and 1970-01-01
_CONTENT_PREVIEW_LEN = 100_000


def _build_contact_map() -> dict[str, str]:
    """Resolve phone numbers → contact names via macOS Contacts framework.

    Returns {"+16505551234": "John Doe", ...} or empty dict if unavailable.
    """
    try:
        import objc

        objc.loadBundle(
            "Contacts", {},
            bundle_path="/System/Library/Frameworks/Contacts.framework",
        )
        CNContactStore = objc.lookUpClass("CNContactStore")
        CNContact = objc.lookUpClass("CNContact")

        store = CNContactStore.alloc().init()
        keys = ["givenName", "familyName", "phoneNumbers"]
        container_id = store.defaultContainerIdentifier()
        if not container_id:
            return {}
        pred = CNContact.predicateForContactsInContainerWithIdentifier_(container_id)
        contacts = store.unifiedContactsMatchingPredicate_keysToFetch_error_(
            pred, keys, None,
        )
        if not contacts or not isinstance(contacts, (list, tuple)):
            return {}

        mapping: dict[str, str] = {}
        for contact in contacts:
            given = contact.givenName() or ""
            family = contact.familyName() or ""
            name = f"{given} {family}".strip()
            if not name:
                continue
            for labeled in contact.phoneNumbers():
                number = labeled.value().stringValue()
                digits = "".join(c for c in number if c.isdigit() or c == "+")
                if digits:
                    mapping[digits] = name
        log.info("resolved %d phone→name mappings from Contacts", len(mapping))
        return mapping
    except Exception:
        log.debug("Contacts framework unavailable — using raw phone numbers")
        return {}


def _resolve_phone(phone: str, contacts: dict[str, str]) -> str:
    """Look up a phone number in the contact map, trying common variants."""
    if not contacts or not phone or not phone.startswith("+"):
        return phone
    name = contacts.get(phone)
    if not name and phone.startswith("+1"):
        name = contacts.get(phone[2:])  # try without +1
    if not name and phone.startswith("+"):
        name = contacts.get(phone[1:])  # try without +
    return name or phone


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

    def collect(self) -> None:
        if not _MESSAGES_DB.exists():
            return

        try:
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            shutil.copy2(str(_MESSAGES_DB), tmp)
            # Also copy WAL/SHM so we see recent uncheckpointed writes
            for suffix in ("-wal", "-shm"):
                src = str(_MESSAGES_DB) + suffix
                if os.path.exists(src):
                    shutil.copy2(src, tmp + suffix)
        except PermissionError:
            if not self._permission_warned:
                log.warning("Messages chat.db needs Full Disk Access — skipping until granted")
                self._permission_warned = True
            return
        except (OSError, shutil.Error):
            log.exception("failed to copy Messages chat.db")
            return

        try:
            conn = sqlite3.connect(tmp)

            # First run: skip historical messages
            if self._last_id is None:
                row = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()
                self._last_id = row[0] or 0
                conn.close()
                self.set_watermark(str(self._last_id))
                log.info(
                    "[%s] first run — skipping existing messages, tracking new only",
                    self.name,
                )
                return

            cur = conn.execute(
                """SELECT m.ROWID, m.text, m.is_from_me, m.date, m.service,
                          m.cache_has_attachments, h.id,
                          COALESCE(c.display_name, c.chat_identifier, h.id, ''),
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
                if not content and has_attach:
                    content = "[attachment]"

                contact = handle_id or dest_caller or ""
                contact = _resolve_phone(contact, self._contacts)
                events.append(Event(
                    table="message_events",
                    columns=["timestamp", "contact", "is_from_me", "content_preview",
                             "has_attachment", "service", "chat_name"],
                    values=(ts, contact, is_from_me or 0, content,
                            has_attach or 0, service or "", chat_name or ""),
                ))
                max_id = max(max_id, rowid)

            conn.close()

            if events:
                self.buffer.push_many(events)
                self._last_id = max_id
                self.set_watermark(str(max_id))
                log.info("[%s] collected %d messages", self.name, len(events))
        except sqlite3.OperationalError:
            log.warning("Messages DB query failed (schema may differ on this macOS version)")
        finally:
            Path(tmp).unlink(missing_ok=True)
