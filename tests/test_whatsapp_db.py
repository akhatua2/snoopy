"""WhatsApp's own message store, read directly."""
import sqlite3
import time

from snoopy.buffer import EventBuffer
from snoopy.collectors import whatsapp, whatsapp_db
from snoopy.collectors.whatsapp import WhatsAppCollector
from snoopy.db import Database
from snoopy.understand import slices

E = whatsapp_db.EPOCH


def _store(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZPARTNERNAME TEXT, ZCONTACTJID TEXT);
    CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INT, ZCONTACTNAME TEXT,
                                 ZMEMBERJID TEXT, ZISACTIVE INT);
    CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZTITLE TEXT);
    CREATE TABLE IF NOT EXISTS ZWAPROFILEPUSHNAME (ZJID TEXT, ZPUSHNAME TEXT);
    CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZMESSAGETYPE INT, ZISFROMME INT, ZTEXT TEXT,
                             ZMESSAGEDATE REAL, ZCHATSESSION INT, ZGROUPMEMBER INT, ZPUSHNAME TEXT,
                             ZSTANZAID TEXT, ZMEDIAITEM INT);
    INSERT INTO ZWACHATSESSION VALUES (1, 'Mom', '1@s'), (2, '', '2@g'),
                                      (3, '‪+1\xa0(415)\xa0555‑0100‬', '3@s');
    INSERT INTO ZWAGROUPMEMBER VALUES (10, 2, 'Zed', 'z@s', 1), (11, 2, 'Amy', 'a@s', 1),
                                      (12, 2, 'Bob', 'b@s', 1);
    INSERT INTO ZWAMEDIAITEM VALUES (20, 'beach');
    """)
    return c


def _add(c, pk, chat, text, t, mine=0, kind=0, member=None, media=None):
    c.execute("INSERT INTO ZWAMESSAGE VALUES (?,?,?,?,?,?,?,?,?,?)",
              (pk, kind, mine, text, t - E, chat, member, None, f"s{pk}", media))
    c.commit()


def _rows(events):
    return [dict(zip(e.columns, e.values)) for e in events]


def test_messages_name_chats_senders_and_kinds(tmp_path):
    c = _store(tmp_path / "s.sqlite")
    _add(c, 1, 1, "call me", 1000.0)
    _add(c, 2, 1, "ok", 1010.0, mine=1)
    _add(c, 3, 2, "hi all", 1020.0, member=11)
    _add(c, 4, 2, None, 1030.0, kind=1, member=12, media=20)
    _add(c, 5, 3, "who is this", 1040.0)
    _add(c, 6, 2, None, 1050.0, kind=6)          # "Bob joined": left out
    _add(c, 7, 1, None, 1060.0, kind=59)
    got, top = whatsapp_db.messages(whatsapp_db.open_store(tmp_path / "s.sqlite"), 0, 0)
    assert top == 7
    r = _rows(got)
    assert [(x["chat"], x["sender"], x["text"], x["from_me"]) for x in r] == [
        ("Mom", "Mom", "call me", 0),
        ("Mom", "You", "ok", 1),
        ("Amy, Bob & Zed", "Amy", "hi all", 0),
        ("Amy, Bob & Zed", "Bob", "[photo] beach", 0),
        ("+1 (415) 555-0100", "+1 (415) 555-0100", "who is this", 0),
        ("Mom", "Mom", "[call]", 0),
    ]
    assert r[0]["sent_at"] == 1000.0 and r[0]["timestamp"] == 1000.0   # backfill: seen when sent
    assert r[0]["key"] == "whatsapp|s1"


def test_messages_after_mark_and_since(tmp_path):
    c = _store(tmp_path / "s.sqlite")
    _add(c, 1, 1, "old", 1000.0)
    _add(c, 2, 1, "new", 5000.0)
    _add(c, 3, 1, "history", 100.0)
    got, top = whatsapp_db.messages(whatsapp_db.open_store(tmp_path / "s.sqlite"), 1, 900,
                                    seen=6000.0)
    assert [x["text"] for x in _rows(got)] == ["new"] and top == 2
    assert _rows(got)[0]["timestamp"] == 6000.0


def test_collector_replaces_screen_copies_and_syncs(tmp_path, monkeypatch):
    c = _store(tmp_path / "s.sqlite")
    now = time.time()
    _add(c, 1, 1, "call me", now - 600)
    _add(c, 2, 1, "on my way", now - 300, mine=1)
    monkeypatch.setattr(whatsapp_db, "STORE", tmp_path / "s.sqlite")
    db = Database(tmp_path / "snoopy.db")
    db.open()
    with sqlite3.connect(tmp_path / "snoopy.db") as raw:
        raw.executescript(slices.SCHEMA_SQL)
    db.batch_insert("whatsapp_events", ["timestamp", "chat_name", "messages"],
                    [(now - 3600, "Mom", "[]")])
    db.batch_insert("chat_messages", ["timestamp", "app", "chat", "sender", "text", "sent_at",
                                      "from_me", "key"],
                    [(now - 590, "whatsapp", "Mom", "Mom", "call me", now - 600, 0, "k1")])
    slot = float(int((now - 300) // 300 * 300))
    db.executemany("INSERT INTO slices (start, state) VALUES (?, 'done')", [(slot,)])
    buf = EventBuffer(db)
    col = WhatsAppCollector(buf, db)
    col.setup()
    got = db.query("SELECT text, key FROM chat_messages WHERE app = 'whatsapp' ORDER BY sent_at")
    assert got == [("call me", "whatsapp|s1"), ("on my way", "whatsapp|s2")]
    # the phone message wasn't on screen: its slice is read again
    assert db.query("SELECT state FROM slices WHERE start = ?", (slot,)) == [("pending",)]
    _add(c, 3, 1, "see you", now)
    col._sync(col._store, now + 1)
    buf.flush()
    assert db.query("SELECT text FROM chat_messages WHERE key = 'whatsapp|s3'") == [("see you",)]
    col._sync(col._store, now + 30)
    buf.flush()
    assert db.query("SELECT COUNT(*) FROM chat_messages")[0][0] == 3
    db.close()


def test_sync_reopens_a_store_it_cant_read(tmp_path, monkeypatch):
    _store(tmp_path / "s.sqlite")
    monkeypatch.setattr(whatsapp_db, "STORE", tmp_path / "s.sqlite")
    db = Database(tmp_path / "snoopy.db")
    db.open()
    with sqlite3.connect(tmp_path / "snoopy.db") as raw:
        raw.executescript(slices.SCHEMA_SQL)
    col = WhatsAppCollector(EventBuffer(db), db)
    col.setup()
    db.executemany("DELETE FROM schema_meta WHERE key = ?", [(whatsapp._MARK_KEY,)])
    broken = whatsapp_db.open_store()
    broken.close()
    col._sync(broken, time.time())   # finding the mark on a bad store used to raise
    assert col._store is not None and col._store is not broken
    db.close()


def test_senders_named_from_contacts_then_push_names(tmp_path):
    c = _store(tmp_path / "s.sqlite")
    c.executescript("""
    INSERT INTO ZWAPROFILEPUSHNAME VALUES ('9@lid', 'Kay'), ('a@s', 'amy!');
    INSERT INTO ZWAGROUPMEMBER VALUES (13, 2, '', '9@lid', 1),
                                      (14, 2, '', '15550001@s.whatsapp.net', 1),
                                      (15, 2, '', '7@lid', 1);
    UPDATE ZWAGROUPMEMBER SET ZCONTACTNAME = '' WHERE Z_PK = 11;
    """)
    book = sqlite3.connect(tmp_path / "ContactsV2.sqlite")
    book.executescript("""
        CREATE TABLE ZWAADDRESSBOOKCONTACT (ZWHATSAPPID TEXT, ZLID TEXT, ZFULLNAME TEXT);
        INSERT INTO ZWAADDRESSBOOKCONTACT VALUES ('a@s', NULL, 'Amy Ng');""")
    book.commit()
    for pk, member in ((1, 11), (2, 13), (3, 14), (4, 15)):
        _add(c, pk, 2, "hi", 1000.0 + pk, member=member)
    got, _ = whatsapp_db.messages(whatsapp_db.open_store(tmp_path / "s.sqlite"), 0, 0)
    assert [x["sender"] for x in _rows(got)] == ["Amy Ng", "Kay", "+15550001", "someone"]
