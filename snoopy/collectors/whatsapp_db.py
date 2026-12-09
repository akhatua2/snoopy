"""WhatsApp's own message store, read directly.

The screen reader sees only the chat that's open, while WhatsApp is in
front. WhatsApp keeps every message, including those sent and received on
the phone, in a SQLite file in its group container. Reading it gives each
message once, with the exact time and who sent it.

Times there count seconds from 2001-01-01 (Core Data's epoch).
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from snoopy.buffer import Event
from snoopy.collectors import chats

STORE = (Path.home() / "Library" / "Group Containers"
         / "group.net.whatsapp.WhatsApp.shared" / "ChatStorage.sqlite")
EPOCH = 978307200

# What a message that isn't plain text is, as the screen reader shows it.
# Group notices (6, 10) and deleted messages (14) are left out.
KINDS = {1: "photo", 2: "video", 3: "voice message", 4: "contact", 5: "location",
         8: "document", 11: "gif", 15: "sticker", 59: "call", 63: "event", 66: "poll"}
SKIP = {6, 10, 14}

_MARKS_RE = re.compile(r"[‪-‮‎‏]")


def clean(name: str | None) -> str:
    """Phone numbers come wrapped in direction marks with no-break spaces."""
    return _MARKS_RE.sub("", name or "").replace("\xa0", " ").replace("‑", "-").strip()


def _number(jid: str | None) -> str:
    """A phone-number id reads as the number; other ids mean nothing."""
    user, _, host = (jid or "").partition("@")
    return f"+{user}" if host == "s.whatsapp.net" and user.isdigit() else ""


def group_name(members: list[str]) -> str:
    """A group with no name is shown by its members: "A, B & C"."""
    names = sorted(n for n in members if n and not chats.is_me(n))
    if len(names) < 2:
        return names[0] if names else ""
    return ", ".join(names[:-1]) + " & " + names[-1]


def open_store(path: Path | None = None) -> sqlite3.Connection:
    """Read-only, so WhatsApp's own writes are never in the way. Raises
    sqlite3.Error when the file can't be opened (no Full Disk Access)."""
    conn = sqlite3.connect(f"file:{path or STORE}?mode=ro", uri=True, timeout=5,
                           check_same_thread=False)
    conn.execute("SELECT 1 FROM ZWAMESSAGE LIMIT 1")
    return conn


def _people(conn: sqlite3.Connection) -> dict[str, str]:
    """Names by WhatsApp id: the address book's where WhatsApp has it
    (ContactsV2, next to the store), else the name each person set."""
    out = {clean(jid): clean(name) for jid, name in conn.execute(
        "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME") if jid and clean(name)}
    book = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent / "ContactsV2.sqlite"
    try:
        c = sqlite3.connect(f"file:{book}?mode=ro", uri=True, timeout=5)
        try:
            for wa, lid, name in c.execute("SELECT ZWHATSAPPID, ZLID, ZFULLNAME"
                                           " FROM ZWAADDRESSBOOKCONTACT"):
                for jid in (wa, lid):
                    if jid and clean(name):
                        out[jid] = clean(name)
        finally:
            c.close()
    except sqlite3.Error:
        pass
    return out


def _chat_names(conn: sqlite3.Connection, people: dict[str, str]) -> dict[int, str]:
    members: dict[int, list[str]] = {}
    for chat, name, jid in conn.execute("SELECT ZCHATSESSION, ZCONTACTNAME, ZMEMBERJID"
                                        " FROM ZWAGROUPMEMBER WHERE ZISACTIVE = 1"):
        members.setdefault(chat, []).append(clean(name) or people.get(jid, ""))
    out = {}
    for pk, name, jid in conn.execute("SELECT Z_PK, ZPARTNERNAME, ZCONTACTJID FROM ZWACHATSESSION"):
        out[pk] = clean(name) or group_name(members.get(pk, [])) or clean((jid or "").split("@")[0])
    return out


def messages(conn: sqlite3.Connection, after_pk: int, since: float,
             seen: float | None = None) -> tuple[list[Event], int]:
    """Messages stored after row ``after_pk`` and sent at or after ``since``,
    and the last row looked at. ``seen`` is when they were found; None for
    a backfill, where each counts as found when it was sent."""
    people = _people(conn)
    names = _chat_names(conn, people)
    members = {pk: clean(name) or people.get(jid) or _number(jid)
               for pk, name, jid in conn.execute(
                   "SELECT Z_PK, ZCONTACTNAME, ZMEMBERJID FROM ZWAGROUPMEMBER")}
    out, top = [], after_pk
    for pk, kind, mine, text, sent, chat, member, push, stanza, title in conn.execute(
            "SELECT m.Z_PK, m.ZMESSAGETYPE, m.ZISFROMME, m.ZTEXT, m.ZMESSAGEDATE, m.ZCHATSESSION,"
            " m.ZGROUPMEMBER, m.ZPUSHNAME, m.ZSTANZAID, i.ZTITLE FROM ZWAMESSAGE m"
            " LEFT JOIN ZWAMEDIAITEM i ON i.Z_PK = m.ZMEDIAITEM"
            " WHERE m.Z_PK > ? AND m.ZMESSAGEDATE >= ? ORDER BY m.Z_PK",
            (after_pk, since - EPOCH)):
        top = max(top, pk)
        if kind in SKIP or sent is None:
            continue
        words = (text or "").strip()
        if kind in KINDS:
            # a document's text is its file name, a photo's caption its title
            words = f"[{KINDS[kind]}] {words or (title or '').strip()}".strip()
        if not words:
            continue
        name = names.get(chat, "")
        if not name:
            continue
        if mine:
            sender = "You"
        elif member is not None:
            sender = members.get(member) or clean(push) or "someone"
        else:
            sender = name
        when = sent + EPOCH
        out.append(Event(table="chat_messages", columns=chats.COLUMNS,
                         values=(when if seen is None else seen, "whatsapp", name, sender or None,
                                 words, when, int(bool(mine)), f"whatsapp|{stanza or pk}")))
    return out, top


def last_pk(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT coalesce(MAX(Z_PK), 0) FROM ZWAMESSAGE").fetchone()[0]
