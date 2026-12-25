"""Several connections write to Snoopy's database at once: the recorder, and
the worker that reads your day. Neither may fail, lose rows or stop because the
other is writing.

In December 2026 queueing slices opened a transaction, looked through recent
minutes for up to 5 seconds, then wrote. Its own write failed with "database is
locked" whenever the recorder had saved something meanwhile, and the recorder,
waiting 5 seconds for its turn, dropped rows and crashed."""

import datetime as dt
import sqlite3
import time

import pytest

from snoopy import daemon as daemon_mod
from snoopy.buffer import Event, EventBuffer
from snoopy.db import Database
from snoopy.understand import high, mid, slices


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def other(db):
    """Another connection, which never waits for the lock."""
    c = sqlite3.connect(db.path, timeout=0)
    yield c
    c.close()


def _event(text="x"):
    return Event("system_events", ["timestamp", "event_type", "details"],
                 (time.time(), "test", text))


def test_a_write_after_someone_elses_works(db, other):
    from snoopy.db import connect
    c = connect(db.path)
    try:
        c.executemany("INSERT INTO system_events (timestamp, event_type) VALUES (?, 'test')", [])
        c.commit()
        c.execute("SELECT COUNT(*) FROM system_events").fetchone()
        other.execute("INSERT INTO system_events (timestamp, event_type) VALUES (1, 'test')")
        other.commit()
        with c:
            c.execute("UPDATE system_events SET timestamp = 2")
    finally:
        c.close()
    assert db.scalar("SELECT timestamp FROM system_events") == 2


def test_a_write_waits_for_its_turn(db):
    import threading

    from snoopy.db import connect
    holder = connect(db.path)
    holder.execute("INSERT INTO system_events (timestamp, event_type) VALUES (1, 'test')")
    t = threading.Timer(0.3, holder.commit)
    t.start()
    db.log_health(time.time(), "heartbeat")
    t.join()
    holder.close()
    assert db.count("daemon_health") == 1


def test_queueing_slices_never_blocks_the_recorder(db, other, monkeypatch):
    """Something is saved while recent minutes are looked at again: both the
    save and the queueing work."""
    worker = sqlite3.connect(db.path, timeout=0)
    now = dt.datetime(2026, 12, 9, 14, 0).timestamp()
    slices.enqueue(worker, now - 3600)
    worker.execute("UPDATE slices SET state = 'empty'")
    worker.commit()
    saved = []

    def slow_look(conn, a, b):
        other.execute("INSERT INTO chat_messages (timestamp, app, chat, text, key)"
                      " VALUES (?, 'slack', 'Dan', 'hi', ?)", (now, f"k{a}"))
        other.commit()
        saved.append(a)
        return 1, 0

    monkeypatch.setattr(slices, "has_activity", slow_look)
    assert slices.enqueue(worker, now) > len(saved) > 0   # new slices and reopened ones
    worker.close()
    assert db.count("chat_messages") == len(saved)
    assert db.scalar("SELECT COUNT(*) FROM slices WHERE state = 'pending'") >= len(saved)


def test_rows_wait_out_a_busy_database(db, other):
    db._ensure_conn().execute("PRAGMA busy_timeout=50")
    buf = EventBuffer(db)
    buf.push(_event("first"))
    other.execute("INSERT INTO daemon_health (timestamp) VALUES (1)")   # holds the lock
    buf.flush()
    buf.push(_event("second"))
    other.commit()
    buf.flush()
    buf.flush()                                                          # not saved twice
    assert [r[0] for r in db.query("SELECT details FROM system_events ORDER BY id")] \
        == ["first", "second"]


def test_a_bad_row_is_not_kept_forever(db):
    buf = EventBuffer(db)
    buf.push(Event("no_such_table", ["x"], (1,)))
    buf.flush()
    assert not buf._events


def test_the_recorder_survives_a_busy_database(db, other, monkeypatch):
    db._ensure_conn().execute("PRAGMA busy_timeout=20")
    monkeypatch.setattr(daemon_mod, "BUFFER_FLUSH_INTERVAL", 0.01)
    monkeypatch.setattr(daemon_mod, "HEALTH_HEARTBEAT_INTERVAL", 0)
    monkeypatch.setattr(daemon_mod, "HEALTH_CHECK_INTERVAL", 1e12)
    d = daemon_mod.Daemon()
    d.db, d.buffer = db, EventBuffer(db)
    tried = []
    real = db.log_health

    def log_health(ts, kind, details=""):
        tried.append(kind)
        if len(tried) == 3:
            other.commit()            # the other writer is done
        if len(tried) == 4:
            d._stop_requested = True
        real(ts, kind, details)

    monkeypatch.setattr(db, "log_health", log_health)
    other.execute("INSERT INTO system_events (timestamp, event_type) VALUES (1, 'test')")
    d._run_flush_loop()               # raised "database is locked" before
    assert db.count("daemon_health") == 2


def test_a_failed_transaction_saves_nothing(db):
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute("INSERT INTO system_events (timestamp, event_type) VALUES (1, 'test')")
        raise RuntimeError
    db.log_health(time.time(), "heartbeat")
    assert db.count("system_events") == 0


@pytest.mark.parametrize("mod", [mid, high])
def test_a_failed_pass_lets_go_of_the_lock(db, other, monkeypatch, mod):
    worker = sqlite3.connect(db.path)

    def step(conn, provider, now):
        conn.execute("INSERT INTO system_events (timestamp, event_type) VALUES (1, 'test')")
        raise ValueError("bad reply")

    monkeypatch.setattr(mod, "step", step)
    if mod is mid:
        monkeypatch.setattr(mid, "_last", [0.0])
    assert mod.update(worker, None, time.time()) == 0
    other.execute("INSERT INTO system_events (timestamp, event_type) VALUES (2, 'test')")
    other.commit()
    worker.close()
    assert db.count("system_events") == 1
