"""Focus modes, read from a fake of macOS's Focus files, and the line Low gets."""

import json
import sqlite3
import time

import pytest

from snoopy import config
from snoopy.buffer import EventBuffer
from snoopy.collectors.focus import APPLE_EPOCH, FocusCollector
from snoopy.db import Database
from snoopy.understand import slices

T = 1_796_803_200   # 2026-12-09 00:00:00 PST
PHONE = "ABE5E303-D257-4772-B3CC-995AC44C621E"
NAMES = {"com.apple.sleep.sleep-mode": "Sleep", "com.apple.donotdisturb.mode.driving": "Driving",
         "com.apple.focus.work": "Work", "com.apple.donotdisturb.mode.default": "Do Not Disturb"}


def assertion(uuid, mode, start, device=None, reason=None, client="com.apple.x.trigger"):
    source = {"assertionClientIdentifier": client}
    if device:
        source["assertionSourceDeviceIdentifier"] = device
    details = {"assertionDetailsIdentifier": client, "assertionDetailsModeIdentifier": mode}
    if reason:
        details["assertionDetailsReason"] = reason
    return {"assertionUUID": uuid, "assertionSource": source,
            "assertionStartDateTimestamp": start - APPLE_EPOCH, "assertionDetails": details}


def ended(a, at, why="client-ended"):
    return {"invalidationAssertion": a, "invalidationDateTimestamp": at - APPLE_EPOCH,
            "invalidationReason": why,
            "invalidationSource": {"assertionClientIdentifier": "com.apple.x.trigger"}}


def write(folder, on=(), off=(), names=NAMES):
    (folder / "Assertions.json").write_text(json.dumps({
        "data": [{"storeAssertionRecords": list(on), "storeInvalidationRecords": list(off),
                  "storeInvalidationRequestRecords": []}],
        "header": {"version": 8, "timestamp": 0}}))
    (folder / "ModeConfigurations.json").write_text(json.dumps({
        "data": [{"modeConfigurations": {m: {"mode": {"name": n, "modeIdentifier": m}}
                                         for m, n in names.items()}}],
        "header": {"version": 2}}))


@pytest.fixture(autouse=True)
def pacific(monkeypatch):
    """The expected clock times are Pacific; CI runs in UTC."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "snoopy.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    f = tmp_path / "DoNotDisturb"
    f.mkdir()
    monkeypatch.setattr(config, "FOCUS_DIR", f)
    return f


def collector(db):
    c = FocusCollector(EventBuffer(db), db)
    c.setup()
    c._cycle_error = None
    return c


def rows(db):
    return db.query("SELECT timestamp, ended, mode, device, reason, end_reason, key"
                    " FROM focus_events ORDER BY timestamp")


def test_reads_times_names_and_device(db, folder):
    sleep = assertion("S", "com.apple.sleep.sleep-mode", T, PHONE, "schedule")
    write(folder, on=[assertion("W", "com.apple.focus.work", T + 68342)],
          off=[ended(sleep, T + 27049)])
    collector(db).collect()
    assert [tuple(r) for r in rows(db)] == [
        (T, T + 27049, "Sleep", PHONE, "schedule", "client-ended", "S"),
        (T + 68342, None, "Work", None, None, None, "W"),
    ]


def test_a_focus_that_ends_gets_its_end(db, folder):
    drive = assertion("D", "com.apple.donotdisturb.mode.driving", T + 36998, PHONE, "system-state")
    c = collector(db)
    write(folder, on=[drive])
    c.collect()
    assert rows(db)[0][1] is None
    write(folder, off=[ended(drive, T + 37795)])
    c.collect()
    assert [tuple(r)[:2] for r in rows(db)] == [(T + 36998, T + 37795)]


def test_reading_again_or_restarting_stores_nothing_twice(db, folder):
    sleep = assertion("S", "com.apple.sleep.sleep-mode", T, PHONE)
    write(folder, on=[assertion("W", "com.apple.focus.work", T + 100)], off=[ended(sleep, T + 50)])
    collector(db).collect()
    collector(db).collect()   # a restart reads the whole file again
    assert len(rows(db)) == 2


def test_an_ended_focus_dropping_out_of_the_file_keeps_its_row(db, folder):
    # macOS keeps only the last few ended sessions
    sleep = assertion("S", "com.apple.sleep.sleep-mode", T, PHONE)
    c = collector(db)
    write(folder, off=[ended(sleep, T + 50)])
    c.collect()
    write(folder, on=[assertion("W", "com.apple.focus.work", T + 100)])
    c.collect()
    assert [r[6] for r in rows(db)] == ["S", "W"]
    assert rows(db)[0][1] == T + 50


def test_unknown_mode_uses_its_id(db, folder):
    write(folder, on=[assertion("R", "com.apple.focus.reading", T)])
    collector(db).collect()
    assert rows(db)[0][2] == "reading"


def test_no_focus_files_is_not_an_error(db, folder):
    c = collector(db)
    c.collect()
    assert c._take_cycle_error() is None and rows(db) == []


def test_a_changed_format_is_reported(db, folder):
    write(folder)
    (folder / "Assertions.json").write_text(json.dumps({"records": []}))
    c = collector(db)
    c.collect()
    assert "format may have changed" in c._take_cycle_error()
    assert rows(db) == []


def note(db, a, b=None):
    conn = sqlite3.connect(db.path)
    try:
        return slices.focus_note(conn, a, b or a + slices.SLICE_S)
    finally:
        conn.close()


def test_low_gets_focus_turned_on_and_off_in_its_slice(db, folder):
    drive = assertion("D", "com.apple.donotdisturb.mode.driving", T + 36998, PHONE, "system-state")
    write(folder, off=[ended(drive, T + 37795)])
    collector(db).collect()
    assert note(db, T + 36900) == ("10:16:38 Driving Focus turned on "
                                   "(set from another device, automatically)")
    assert note(db, T + 37500) == ("Driving Focus on since 10:16 (set from another device, "
                                   "automatically); 10:29:55 Driving Focus turned off")
    assert note(db, T + 38100) == ""


def test_a_focus_on_since_another_day_says_the_day(db, folder):
    old = assertion("O", "com.apple.donotdisturb.mode.default", T - 106 * 86400 + 34433, "WATCH")
    write(folder, on=[old])
    collector(db).collect()
    assert note(db, T + 600) == ("Do Not Disturb Focus on since Aug 25 10:33 "
                                 "(set from another device)")


def test_focus_alone_does_not_make_a_slice_active(db, folder):
    write(folder, on=[assertion("W", "com.apple.focus.work", T + 60)])
    collector(db).collect()
    conn = sqlite3.connect(db.path)
    try:
        assert slices.has_activity(conn, T, T + slices.SLICE_S) == (0, 0)
    finally:
        conn.close()


def test_no_focus_on_now_is_not_a_format_change(db, folder):
    """macOS leaves storeAssertionRecords out of the file while no Focus is
    on; that read as a changed format and the panel said Focus wasn't
    recording."""
    work = assertion("W", "com.apple.focus.work", T + 61479)
    write(folder, off=[ended(work, T + 72000)])
    store = json.loads((folder / "Assertions.json").read_text())
    del store["data"][0]["storeAssertionRecords"]
    (folder / "Assertions.json").write_text(json.dumps(store))
    c = collector(db)
    c.collect()
    assert c._take_cycle_error() is None
    assert [r[-1] for r in rows(db)] == ["W"]
