"""The Photos reader: rows from the library's database, never its images."""

import sqlite3
import time

import pytest

from snoopy import config
from snoopy.buffer import EventBuffer
from snoopy.collectors import photos
from snoopy.collectors.photos import APPLE_EPOCH, PhotosCollector
from snoopy.db import Database
from snoopy.understand import mid

NOW = time.time()
_SCHEMA = """
CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT, ZDATECREATED REAL, ZKIND INTEGER,
    ZISDETECTEDSCREENSHOT INTEGER, ZLATITUDE REAL, ZLONGITUDE REAL, ZMOMENT INTEGER,
    ZTRASHEDSTATE INTEGER, ZTRASHEDDATE REAL);
CREATE TABLE ZADDITIONALASSETATTRIBUTES (Z_PK INTEGER PRIMARY KEY, ZASSET INTEGER,
    ZIMPORTEDBYDISPLAYNAME TEXT);
CREATE TABLE ZMOMENT (Z_PK INTEGER PRIMARY KEY, ZTITLE TEXT);
CREATE TABLE ZPERSON (Z_PK INTEGER PRIMARY KEY, ZDISPLAYNAME TEXT, ZFULLNAME TEXT,
    ZISMECONFIDENCE REAL);
CREATE TABLE ZDETECTEDFACE (Z_PK INTEGER PRIMARY KEY, ZASSETFORFACE INTEGER,
    ZPERSONFORFACE INTEGER);
"""


class Library:
    """A Photos.sqlite with just the tables and columns the reader uses."""

    def __init__(self, path):
        self.path = path
        self.n = 0
        with self._conn() as c:
            c.executescript(_SCHEMA)
            c.executemany("INSERT INTO ZMOMENT VALUES (?, ?)",
                          [(1, "Los Angeles"), (2, "Home"), (3, None)])
            c.executemany("INSERT INTO ZPERSON VALUES (?, ?, ?, ?)",
                          [(1, "Anika", "Anika R", 0), (2, "", "Raj Mehta", 0),
                           (3, "Me", "Me Myself", 1), (4, "", "", 0)])

    def _conn(self):
        return sqlite3.connect(self.path)

    def add(self, uuid, ts, kind=0, shot=0, lat=34.05, lon=-118.24, moment=1, app="Camera",
            people=(), trashed=0):
        self.n += 1
        with self._conn() as c:
            c.execute("INSERT INTO ZASSET VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                      (self.n, uuid, ts - APPLE_EPOCH, kind, shot, lat, lon, moment, trashed))
            c.execute("INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (?, ?, ?)",
                      (self.n, self.n, app))
            c.executemany("INSERT INTO ZDETECTEDFACE (ZASSETFORFACE, ZPERSONFORFACE) VALUES (?, ?)",
                          [(self.n, p) for p in people])
        return self.n

    def sql(self, q, args=()):
        with self._conn() as c:
            c.execute(q, args)


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "snoopy.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def lib(tmp_path, monkeypatch):
    path = tmp_path / "Photos.sqlite"
    monkeypatch.setattr(config, "PHOTOS_DB", path)
    return Library(path)


def run(db):
    c = PhotosCollector(EventBuffer(db), db)
    c.setup()
    c._cycle_error = None
    c.collect()
    return c


def rows(db):
    return [tuple(r) for r in db.query(
        "SELECT key, kind, source, latitude, place, people FROM photo_events ORDER BY timestamp")]


def test_reads_kinds_places_and_people_without_you(db, lib):
    t = NOW - 3600
    lib.add("P", t, people=(1, 2, 3, 4))                     # you (3) and an unnamed face (4)
    lib.add("V", t + 60, kind=1)
    lib.add("S", t + 120, shot=1, app="SpringBoard", lat=-180.0, lon=-180.0, moment=3)
    lib.add("W", t + 180, app="\u200eWhatsApp", lat=-180.0, lon=-180.0, moment=2)
    c = run(db)
    assert c._take_cycle_error() is None
    assert rows(db) == [
        ("P", "photo", "Camera", 34.05, "Los Angeles", "Anika, Raj Mehta"),
        ("V", "video", "Camera", 34.05, "Los Angeles", None),
        ("S", "screenshot", "SpringBoard", None, None, None),
        ("W", "saved", "WhatsApp", None, "Home", None),
    ]


def test_after_starting_reads_only_what_was_added_or_deleted(db, lib):
    lib.add("A", NOW - 600)
    lib.add("B", NOW - 500)
    c = run(db)
    # Moved to Recently Deleted, and a photo from last month that synced only now.
    lib.sql("UPDATE ZASSET SET ZTRASHEDSTATE = 1, ZTRASHEDDATE = ? WHERE ZUUID = 'A'",
            (NOW - APPLE_EPOCH,))
    lib.add("LATE", NOW - 30 * 86400)
    c.collect()
    assert [r[0] for r in rows(db)] == ["LATE", "B"]


def test_starting_again_drops_what_was_deleted_meanwhile(db, lib):
    lib.add("A", NOW - 600)
    lib.add("B", NOW - 500)
    run(db)
    lib.sql("UPDATE ZASSET SET ZTRASHEDSTATE = 1, ZTRASHEDDATE = ? WHERE ZUUID = 'A'",
            (NOW - APPLE_EPOCH,))
    run(db)   # a new recorder
    assert [r[0] for r in rows(db)] == ["B"]


def test_reads_only_the_days_low_still_reads(db, lib):
    lib.add("OLD", photos.window_start(NOW) - 60)
    lib.add("NEW", NOW - 60)
    run(db)
    assert [r[0] for r in rows(db)] == ["NEW"]


def test_no_library_is_not_an_error(db, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PHOTOS_DB", tmp_path / "none" / "Photos.sqlite")
    assert run(db)._take_cycle_error() is None
    assert rows(db) == []


def test_a_changed_format_is_reported(db, lib):
    lib.sql("DROP TABLE ZMOMENT")
    err = run(db)._take_cycle_error()
    assert "format may have changed" in err
    assert rows(db) == []


def test_reads_again_only_after_the_library_changes(db, lib, monkeypatch):
    lib.add("A", NOW - 60)
    c = run(db)
    calls = []
    real = photos.connect_readonly
    monkeypatch.setattr(photos, "connect_readonly", lambda p: calls.append(p) or real(p))
    c.collect()
    assert calls == []
    lib.add("B", NOW - 30)
    c.collect()
    assert len(calls) == 1 and len(rows(db)) == 2


def test_mid_gets_one_record_per_moment_and_kind(db, lib):
    t = NOW - 7200
    for i in range(3):
        lib.add(f"P{i}", t + i * 600, people=(1,))
    lib.add("V", t + 1200, kind=1, people=(2,))
    lib.add("S1", t + 1500, shot=1, app="SpringBoard", lat=-180.0, lon=-180.0, moment=3)
    lib.add("S2", t + 1530, shot=1, app="SpringBoard", lat=-180.0, lon=-180.0, moment=3)
    lib.add("W", t + 1800, app="Messages", moment=2)
    lib.add("W2", t + 1810, app="Messages", moment=2)
    run(db)
    conn = sqlite3.connect(db.path)
    try:
        got = [note for _, note in mid.photo_records(conn, t - 1, NOW)]
    finally:
        conn.close()
    hm = lambda ts: time.strftime("%H:%M", time.localtime(ts))  # noqa: E731
    assert got == [
        f"took 3 photos and 1 video {hm(t)}-{hm(t + 1200)} at Los Angeles, with Anika, Raj Mehta",
        f"took 2 screenshots on the phone {hm(t + 1500)}",
        f"saved 2 photos or videos from Messages {hm(t + 1800)} at Home",
    ]
