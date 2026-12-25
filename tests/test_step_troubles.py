"""`snoopy health` says when a step of reading your day keeps failing, even
though every step catches its own failures and the worker itself runs fine."""

import sys
import time

import pytest

from snoopy import cli, health
from snoopy.db import Database, connect
from snoopy.understand import ledger, mid, slices, worker
from snoopy.understand.recover import failed, worked


@pytest.fixture
def path(tmp_path):
    db = Database(path=tmp_path / "s.db")
    db.open()
    db.close()
    return tmp_path / "s.db"


@pytest.fixture
def conn(path):
    c = connect(path)
    yield c
    c.close()


def _run(conn, *oks):
    for ok in oks:
        if ok:
            worked(conn, "mid")
        else:
            failed(conn, "mid", ValueError("bad reply"))
    return [(t.name, t.failed, t.tries) for t in health.step_troubles(conn)]


def test_one_failure_is_a_blip(conn):
    assert _run(conn, True, False, True) == []


def test_two_in_a_row_show_until_it_works(conn):
    assert _run(conn, False, False) == [("mid", 2, 2)]
    assert _run(conn, True) == []


def test_failing_on_and_off_shows(conn):
    """How the lock looked: some passes failed, the ones between worked."""
    assert _run(conn, False, True, False, True, True, False, True) == [("mid", 3, 7)]
    assert _run(conn, *[True] * 10) == []


def test_a_working_step_writes_nothing(conn):
    before = conn.total_changes
    worked(conn, "mid")
    assert conn.total_changes == before


def test_a_failure_keeps_nothing_half_done(conn):
    conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (1, 'half')")
    failed(conn, "mid", ValueError("x"))
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM daemon_health").fetchone()[0] == 0


def test_the_workers_failed_slices_are_counted(conn, monkeypatch):
    def locked(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(slices, "run", locked)
    monkeypatch.setattr(ledger, "_last", [0.0])
    monkeypatch.setattr(ledger, "step", locked)
    u = worker.Understander(conn, None)
    now = time.time()
    u.step(now)
    u.step(now + ledger.EVERY_S + 1)
    got = {t.name: t.error for t in health.step_troubles(conn)}
    assert got["slices"] == got["ledger"] == "RuntimeError: database is locked"


def test_health_prints_it_and_exits_1(conn, path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DB_PATH", path)
    monkeypatch.setattr(health, "CHECKS", ())
    monkeypatch.setattr(health, "missing_helpers", lambda: [])
    monkeypatch.setattr(sys, "argv", ["snoopy", "health"])
    cli.main()
    assert "no step keeps failing" in capsys.readouterr().out
    _run(conn, False, False)
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    assert "2 of the last 2 tries failed" in capsys.readouterr().out


def test_health_says_the_model_cant_be_reached(conn, path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "DB_PATH", path)
    monkeypatch.setattr(health, "CHECKS", ())
    monkeypatch.setattr(health, "missing_helpers", lambda: [])
    monkeypatch.setattr(sys, "argv", ["snoopy", "health"])
    slices._set_world(conn, time.time(), "HTTP 401", first=time.time())
    with pytest.raises(SystemExit):
        cli.main()
    assert "can't reach the model" in capsys.readouterr().out


def test_mid_still_counts_its_calls(conn, monkeypatch):
    left = [2, 1, 0]
    monkeypatch.setattr(mid, "_last", [0.0])
    monkeypatch.setattr(mid, "step", lambda *a: left.pop(0))
    assert mid.update(conn, None, time.time()) == 2
