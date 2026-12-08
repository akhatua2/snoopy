"""Email text, mailbox kinds, sorting, and how mail reaches the slice reader."""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from snoopy import config
from snoopy.collectors import mail as mailc
from snoopy.db import Database
from snoopy.understand import mail, slices

T = dt.datetime(2026, 12, 7, 9, 50).timestamp()

EMLX = (b"512\n"
        b"From: Waymo <noreply@waymo.com>\nSubject: Thanks for riding\n"
        b"Content-Type: text/html; charset=utf-8\n\n"
        b"<html><style>p{color:red}</style><p>Ride complete!</p>"
        b"<a href='https://x.y/z'>https://x.y/z</a> Pickup 9:21 AM &amp; Drop-off 9:52 AM</html>")


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setattr(config, "USER_NAMES", {"Arpan"})


@pytest.fixture
def conn(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = sqlite3.connect(tmp_path / "t.db")
    slices.ensure_schema(c)
    yield c
    c.close()


def test_body_text_strips_html_and_links(tmp_path):
    p = tmp_path / "1.emlx"
    p.write_bytes(EMLX)
    assert mailc.body_text(p) == "Ride complete! Pickup 9:21 AM & Drop-off 9:52 AM"


def test_emlx_path_follows_mails_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(mailc, "_MAIL_BASE", tmp_path)
    d = tmp_path / "V10/ACC/[Gmail].mbox/Trash.mbox/UUID/Data/5/9/3/Messages"
    d.mkdir(parents=True)
    (d / "395939.partial.emlx").write_bytes(EMLX)
    got = mailc._emlx_path(395939, "imap://ACC/%5BGmail%5D/Trash")
    assert got is not None and got.name == "395939.partial.emlx"


@pytest.mark.parametrize("name,place", [
    ("Deleted Messages", "trash"), ("Trash", "trash"), ("Junk Email", "junk"),
    ("INBOX", "inbox"), ("All Mail", "archive"), ("Archive", "archive"),
    ("Sent Mail", None), ("Stanford", None)])
def test_place_of(name, place):
    assert mailc.place_of(name) == place


def add(c, ts, subject, body, gid):
    c.execute("INSERT INTO mail_events (timestamp, message_id, mailbox, sender, subject,"
              " is_from_me, global_message_id, body) VALUES (?, ?, 'INBOX', 's', ?, 0, ?, ?)",
              (ts, gid, subject, gid, body))


class Sorter:
    def json(self, prompt, schema, name, images=(), **kw):
        assert name == "mail_sort"
        return {"emails": [
            {"id": 1, "kind": "fact", "note": "Waymo ride 9:21am to 9:52am"},
            {"id": 2, "kind": "bulk", "note": ""}]}   # id 3 left out


def test_sort_and_what_the_reader_sees(conn):
    add(conn, T, "Thanks for riding", "Pickup 9:21", 1)
    add(conn, T + 10, "15% off", "sale", 2)
    add(conn, T + 20, "Opened promo", "big sale", 3)
    conn.execute("INSERT INTO mail_changes (timestamp, global_message_id, change, exact)"
                 " VALUES (?, 3, 'opened', 1)", (T + 60,))
    assert mail.sort(conn, Sorter(), T + 100) == 3
    kinds = dict(conn.execute("SELECT global_message_id, kind FROM mail_events"))
    assert kinds == {1: "fact", 2: "bulk", 3: "bulk"}   # skipped ones become bulk
    lines = [t for _, t in slices.timeline(conn, T - 60, T + 240)]
    assert any("a record: Waymo ride 9:21am to 9:52am" in t for t in lines)
    assert not any("15% off" in t for t in lines)        # unopened bulk is dropped
    assert any("Opened promo" in t for t in lines)       # opened bulk stays


def test_only_opened_mail_sends_its_text(conn):
    add(conn, T, "Your sign-in code", "code 123456", 1)
    add(conn, T + 10, "Lunch?", "noon at Coupa", 2)
    conn.execute("INSERT INTO mail_changes (timestamp, global_message_id, change, exact)"
                 " VALUES (?, 2, 'opened', 1)", (T + 60,))
    seen = []

    class Spy:
        def json(self, prompt, schema, name, images=(), **kw):
            seen.append(prompt)
            return {"emails": []}

    mail.sort(conn, Spy(), T + 100)
    assert "123456" not in seen[0] and "Your sign-in code" in seen[0]
    assert "noon at Coupa" in seen[0]
