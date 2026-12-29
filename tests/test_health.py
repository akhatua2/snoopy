"""Tests for the collector health/staleness checks."""

import time
from dataclasses import replace

import pytest

from snoopy import health
from snoopy.db import Database


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def conn(db):
    return db._ensure_conn()


def _insert_row(conn, table, ts):
    conn.execute(f"INSERT INTO {table} (timestamp) VALUES (?)", (ts,))
    conn.commit()


class TestSourceBackedChecks:
    def test_stale_when_source_far_ahead_of_last_row(self, conn, tmp_path, monkeypatch):
        src = tmp_path / "History"
        src.write_text("x")
        now = time.time()
        old_time = now - 10 * 3600
        import os
        os.utime(src, (now, now))
        _insert_row(conn, "browser_events", old_time)

        checks = (health.Check("browser (chrome)", "browser_events", (src,), 1),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn, now=now)
        assert results[0].status == "stale"

    def test_ok_when_last_row_matches_source(self, conn, tmp_path, monkeypatch):
        src = tmp_path / "History"
        src.write_text("x")
        now = time.time()
        import os
        os.utime(src, (now, now))
        _insert_row(conn, "browser_events", now - 60)

        checks = (health.Check("browser (chrome)", "browser_events", (src,), 1),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn, now=now)
        assert results[0].status == "ok"

    def test_unknown_when_source_does_not_exist(self, conn, tmp_path, monkeypatch):
        checks = (health.Check("browser (arc)", "browser_events", (tmp_path / "nope",), 1),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn)
        assert results[0].status == "unknown"


class TestEvidenceFnChecks:
    """Files: quiet folders are fine; a change the watcher missed is not."""

    def _run(self, conn, monkeypatch, evidence, last_row, now):
        _insert_row(conn, "file_events", last_row)
        checks = (health.Check("files", "file_events", None, 24,
                               evidence_fn=lambda since: evidence),)
        monkeypatch.setattr(health, "CHECKS", checks)
        return health.run_checks(conn, now=now)[0].status

    def test_ok_when_folders_were_quiet(self, conn, monkeypatch):
        now = time.time()
        assert self._run(conn, monkeypatch, None, now - 48 * 3600, now) == "ok"

    def test_stale_when_a_change_was_missed(self, conn, monkeypatch):
        now = time.time()
        assert self._run(conn, monkeypatch, now - 60, now - 48 * 3600, now) == "stale"


def test_apps_are_judged_by_launches_not_the_clock(conn, monkeypatch):
    now = time.time()
    conn.execute("INSERT INTO app_events (timestamp, event_type) VALUES (?, 'quit')",
                 (now - 48 * 3600,))
    conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'heartbeat')",
                 (now - 60,))
    apps = next(c for c in health.CHECKS if c.name == "apps")
    assert apps.evidence_fn is not None
    for opened, status in ((None, "ok"), (now - 60, "stale")):
        monkeypatch.setattr(health, "CHECKS",
                            (replace(apps, evidence_fn=lambda since, t=opened: t),))
        assert health.run_checks(conn, now=now)[0].status == status


def test_files_before_snoopy_ran_are_not_missed(conn, monkeypatch):
    """A new install has no file rows yet: ask only about changes since it
    first ran, not every file already there."""
    now, asked = time.time(), []
    checks = (health.Check("files", "file_events", None, 24,
                           evidence_fn=lambda since: asked.append(since)),)
    monkeypatch.setattr(health, "CHECKS", checks)
    assert health.run_checks(conn, now=now)[0].status == "ok"
    assert asked == []                       # never ran: nothing to ask
    _insert_row(conn, "daemon_health", now - 600)
    assert health.run_checks(conn, now=now)[0].status == "ok"
    assert asked == [now - 600]


def test_newest_watched_change_skips_excluded_paths(tmp_path, monkeypatch):
    keep, skip = tmp_path / "notes.md", tmp_path / "__pycache__" / "x.pyc"
    skip.parent.mkdir()
    keep.write_text("a")
    skip.write_text("b")
    import os
    os.utime(keep, (1000, 1000))
    os.utime(skip, (2000, 2000))
    monkeypatch.setattr(health.config, "FS_WATCH_PATHS", [str(tmp_path)])

    class Done:
        stdout = f"{skip}\n{keep}\n"
    monkeypatch.setattr(health.subprocess, "run", lambda *a, **k: Done)
    assert health._newest_watched_change(500) == 1000


class TestNoSourceChecks:
    def test_stale_when_daemon_alive_but_collector_silent(self, conn, monkeypatch):
        now = time.time()
        conn.execute(
            "INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'heartbeat')",
            (now - 60,),
        )
        _insert_row(conn, "window_events", now - 20 * 3600)
        conn.commit()

        checks = (health.Check("window", "window_events", None, 6),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn, now=now)
        assert results[0].status == "stale"

    def test_unknown_when_daemon_was_not_running(self, conn, monkeypatch):
        now = time.time()
        _insert_row(conn, "window_events", now - 20 * 3600)

        checks = (health.Check("window", "window_events", None, 6),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn, now=now)
        # No heartbeats at all recorded: can't distinguish "daemon down" from
        # "collector broken", so this must not be reported as a confirmed failure.
        assert results[0].status == "unknown"

    def test_ok_when_recent_data(self, conn, monkeypatch):
        now = time.time()
        _insert_row(conn, "window_events", now - 60)

        checks = (health.Check("window", "window_events", None, 6),)
        monkeypatch.setattr(health, "CHECKS", checks)
        results = health.run_checks(conn, now=now)
        assert results[0].status == "ok"


class TestRealChecks:
    def test_default_checks_run_without_error(self, conn):
        results = health.run_checks(conn)
        names = {r.name for r in results}
        assert "browser (chrome)" in names
        assert all(r.status in ("ok", "stale", "no_data", "unknown") for r in results)


def test_time_asleep_is_not_counted_as_not_running():
    import json
    import sqlite3

    from snoopy.health import run_statuses

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE collector_state (collector_name TEXT, last_watermark TEXT)")
    cols = "(id INTEGER, timestamp REAL, event_type TEXT, details TEXT)"
    c.execute(f"CREATE TABLE daemon_health {cols}")
    c.execute(f"CREATE TABLE system_events {cols}")
    now = 100_000.0
    st = {"last_ok": now - 6 * 3600, "interval": 90}
    c.execute("INSERT INTO collector_state VALUES ('run:understand', ?)", (json.dumps(st),))
    c.execute("INSERT INTO daemon_health VALUES (1, ?, 'heartbeat', '')", (now - 60,))
    assert run_statuses(c, now)[0].status == "not_running"
    c.execute("INSERT INTO system_events VALUES (1, ?, 'wake', '')", (now - 120,))
    assert run_statuses(c, now)[0].status == "ok"


def test_a_collectors_cpu_share_comes_from_its_run_status():
    import json
    import sqlite3

    from snoopy.health import run_statuses

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE collector_state (collector_name TEXT, last_watermark TEXT)")
    cols = "(id INTEGER, timestamp REAL, event_type TEXT, details TEXT)"
    c.execute(f"CREATE TABLE daemon_health {cols}")
    c.execute(f"CREATE TABLE system_events {cols}")
    now = 100_000.0
    st = {"last_ok": now - 1, "interval": 15, "cpu_s": 9.0, "cpu_since": now - 1000, "runs": 60}
    c.execute("INSERT INTO collector_state VALUES ('run:claude', ?)", (json.dumps(st),))
    c.execute("INSERT INTO collector_state VALUES ('run:old', ?)",
              (json.dumps({"last_ok": now - 1, "interval": 15}),))
    shares = {s.name: s.cpu_share for s in run_statuses(c, now)}
    assert shares == {"claude": 0.009, "old": None}


def test_a_rarely_run_collectors_share_counts_the_time_since_it_started():
    """Saved right after its one run, a collector that runs every 30 min must
    not look as busy as that run over the time it took."""
    import json
    import sqlite3

    from snoopy.health import run_statuses

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE collector_state (collector_name TEXT, last_watermark TEXT)")
    cols = "(id INTEGER, timestamp REAL, event_type TEXT, details TEXT)"
    c.execute(f"CREATE TABLE daemon_health {cols}")
    c.execute(f"CREATE TABLE system_events {cols}")
    now = 100_000.0
    st = {"last_ok": now - 590, "interval": 1800, "cpu_s": 0.6, "cpu_since": now - 600, "runs": 1}
    c.execute("INSERT INTO collector_state VALUES ('run:calendar', ?)", (json.dumps(st),))
    assert run_statuses(c, now)[0].cpu_share == 0.001


class TestTimeAwayIsNotSilence:
    """A locked or sleeping Mac gives the window, battery and network
    collectors nothing to record; only silence while it's used counts."""

    NOW = 1_800_000_000.0

    def _status(self, conn, name, events, last_row_h):
        """Status of one real check; times are hours before now."""
        table = next(c.table for c in health.CHECKS if c.name == name)
        # Fill whichever other columns this table insists on.
        needed = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                  if row[3] and row[4] is None and row[1] not in ("id", "timestamp")]
        conn.execute(
            f"INSERT INTO {table} ({', '.join(['timestamp', *needed])})"
            f" VALUES ({', '.join('?' * (1 + len(needed)))})",
            (self.NOW - last_row_h * 3600, *["x"] * len(needed)))
        conn.executemany(
            "INSERT INTO system_events (timestamp, event_type) VALUES (?, ?)",
            [(self.NOW - h * 3600, kind) for h, kind in events])
        conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'heartbeat')",
                     (self.NOW - 60,))
        return next(r for r in health.run_checks(conn, now=self.NOW) if r.name == name).status

    @pytest.mark.parametrize("name", ["window", "network", "battery", "location", "dock"])
    def test_ok_after_a_day_away(self, conn, name):
        assert self._status(conn, name, [(20, "lock"), (19.9, "sleep")], 20.1) == "ok"

    def test_ok_just_after_coming_back(self, conn):
        events = [(18, "lock"), (17.9, "sleep"), (0.1, "wake"), (0.09, "unlock")]
        assert self._status(conn, "window", events, 18) == "ok"

    def test_ok_when_woken_but_never_unlocked(self, conn):
        events = [(30, "lock"), (29, "sleep"), (20, "wake")]
        assert self._status(conn, "window", events, 29.5) == "ok"

    def test_stale_when_silent_while_in_use(self, conn):
        assert self._status(conn, "window", [(30, "lock"), (20, "unlock")], 19) == "stale"

    def test_use_adds_up_across_breaks(self, conn):
        events = [(30, "lock"), (22, "unlock"), (14, "lock"), (6, "unlock")]
        assert self._status(conn, "window", events, 24) == "stale"

    def test_stale_when_locks_were_never_recorded(self, conn):
        assert self._status(conn, "window", [], 13) == "stale"

    def test_apps_that_record_while_locked_still_go_by_the_clock(self, conn):
        assert self._status(conn, "mail", [(60, "lock")], 60) == "stale"
