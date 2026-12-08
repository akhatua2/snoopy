"""Sort each email once: is it about your life, or just mail?

Deleting an email doesn't make it irrelevant: a ride receipt goes straight to
the trash but says exactly when you travelled. So relevance comes from what
an email says, not from what you did with it. Each email is sorted once into:

- personal: written to you by a person, or about something you're part of
  (a thread, an invite, a request);
- fact: automated, but it records something in your life: a receipt, a
  booking, a payment, a ride, a confirmation, a calendar change. It gets one
  plain line saying what happened and when;
- bulk: newsletters, promotions, job alerts, digests, notifications that only
  point somewhere else.

The slice reader then leaves bulk out unless you opened it, shows facts as
their line, and shows personal mail with a little of its text.
"""

from __future__ import annotations

import logging
import sqlite3
import time

log = logging.getLogger(__name__)

BATCH = 25
KEEP_DAYS = 8
_BODY_FOR_MODEL = 900

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["emails"],
    "properties": {"emails": {"type": "array", "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["id", "kind", "note"],
        "properties": {
            "id": {"type": "integer"},
            "kind": {"type": "string", "enum": ["personal", "fact", "bulk"]},
            "note": {"type": "string"},
        },
    }}},
}

PROMPT = """Sort these emails {owner} received. For each, give its kind:
- personal: written to {owner} by a person, or about something {owner} is \
part of (a conversation, an invite, a request, a shared document).
- fact: sent automatically, but it records something that happened in \
{owner}'s life or is booked: a receipt, a ride, a payment received or sent, \
an order, a booking, a registration, a confirmation, a calendar change.
- bulk: newsletters, promotions, sales, job alerts, digests, surveys, \
notifications that only point somewhere else. Mailing-list posts, event \
announcements, recruiter and expert-network requests (like Guidepoint) are \
bulk too, unless a person wrote to {owner} directly or {owner} is in the \
thread.

note: for a fact, one short plain line of what happened, with times and \
places when the email gives them, like "Waymo ride from Euro Grill at 9:21am \
to Work at 9:52am". For personal, one short line of what it's about. For \
bulk, an empty string.

{emails}"""


def _pending(conn: sqlite3.Connection, now: float) -> list[tuple]:
    return conn.execute(
        # Only emails you opened send their text to the model: an unopened
        # one may hold a sign-in code or a bank notice nobody looked at.
        "SELECT id, sender, subject, CASE WHEN EXISTS (SELECT 1 FROM mail_changes c"
        " WHERE c.global_message_id = mail_events.global_message_id"
        " AND c.change = 'opened') THEN body END"
        " FROM mail_events WHERE kind IS NULL"
        " AND is_from_me = 0 AND timestamp > ? AND body IS NOT NULL"
        " ORDER BY timestamp DESC LIMIT ?", (now - KEEP_DAYS * 86400, BATCH)).fetchall()


def sort(conn: sqlite3.Connection, provider, now: float | None = None,
         budget_s: float = 30.0) -> int:
    """Sort unsorted recent emails, a batch per call, until done or out of
    time. Returns how many were sorted."""
    from snoopy import journal

    now = now or time.time()
    t0, n = time.monotonic(), 0
    try:
        conn.execute("SELECT kind FROM mail_events LIMIT 1")
    except sqlite3.OperationalError:
        return 0
    while time.monotonic() - t0 < budget_s:
        rows = _pending(conn, now)
        if not rows:
            break
        listing = "\n\n".join(
            f"[{rid}] from {sender or '?'}\nsubject: {subject or ''}\n"
            f"{(body or '')[:_BODY_FOR_MODEL]}" for rid, sender, subject, body in rows)
        raw = provider.json(PROMPT.format(owner=journal._owner(), emails=listing),
                            SCHEMA, "mail_sort")
        got = {e["id"]: e for e in raw.get("emails", [])}
        for rid, *_ in rows:
            e = got.get(rid)
            # Anything the model skipped is left as bulk rather than asked forever.
            kind, note = (e["kind"], e["note"].strip()) if e else ("bulk", "")
            conn.execute("UPDATE mail_events SET kind = ?, note = ? WHERE id = ?",
                         (kind, note or None, rid))
            n += 1
        conn.commit()
    return n
