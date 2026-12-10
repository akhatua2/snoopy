"""Low's connection keeps working after a pass fails on a stale read."""

import sqlite3

import pytest

from snoopy.understand.recover import recover, where


@pytest.fixture
def two(tmp_path):
    p = tmp_path / "s.db"
    a = sqlite3.connect(p, timeout=30)
    a.execute("PRAGMA journal_mode=WAL")
    a.execute("CREATE TABLE t (x)")
    a.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
    a.commit()
    b = sqlite3.connect(p, timeout=30)
    yield a, b
    a.close()
    b.close()


def _fail_on_stale_read(a, b):
    cur = a.execute("SELECT x FROM t")
    cur.fetchone()                                 # a read left unfinished
    b.execute("INSERT INTO t VALUES (-1)")         # the recorder writes meanwhile
    b.commit()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        a.execute("INSERT INTO t VALUES (-2)")
    return cur


def test_without_a_rollback_every_later_write_fails(two):
    a, b = two
    _fail_on_stale_read(a, b)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        a.execute("INSERT INTO t VALUES (-3)")    # e.g. recording the call's cost


def test_after_recover_the_connection_writes_again(two):
    a, b = two
    _fail_on_stale_read(a, b)
    recover(a)
    a.execute("INSERT INTO t VALUES (-3)")
    a.commit()
    assert b.execute("SELECT count(*) FROM t WHERE x = -3").fetchone()[0] == 1


def test_where_names_snoopys_own_line():
    from snoopy.understand import recover as mod

    def boom():
        mod.recover(None)  # type: ignore[arg-type]   # AttributeError inside recover()

    try:
        boom()
    except AttributeError as e:
        assert where(e).startswith("snoopy/understand/recover.py:")
        assert where(e).endswith("in recover")
