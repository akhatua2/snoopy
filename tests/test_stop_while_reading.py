"""Stopping the recorder while it's reading your day must not crash it.

On 2026-12-25 a restart closed the reading worker's database connection while
one of its queries was running. The process died with a segfault, before it
saved its last few seconds of events."""

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from snoopy.buffer import EventBuffer
from snoopy.db import Database, connect
from snoopy.understand.worker import UnderstandCollector

REPO = Path(__file__).resolve().parent.parent

# The real recorder with only the reading worker, whose pass never ends and
# always has a query running.
SCRIPT = textwrap.dedent("""
    import time
    from types import SimpleNamespace
    from snoopy import config, daemon
    from snoopy.buffer import Event
    from snoopy.db import connect
    from snoopy.understand.worker import UnderstandCollector

    config.BUFFER_MAX_SIZE = 10_000
    daemon.BUFFER_FLUSH_INTERVAL = 3600

    class Busy(UnderstandCollector):
        def setup(self):
            self.buffer.push(Event("daemon_health", ["timestamp", "event_type", "details"],
                                   (time.time(), "test", "buffered row")))
            conn = connect(self.db.path)

            def step(now):
                print("reading", flush=True)
                while True:
                    conn.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1"
                                 " FROM n WHERE x < 20000) SELECT SUM(x) FROM n").fetchone()

            self._worker = SimpleNamespace(conn=conn, step=step, provider=None)

    daemon.ALL_COLLECTORS = [Busy]
    daemon.SCREEN_ENABLED = True
    daemon.main()
""")


@pytest.mark.skipif(sys.platform != "darwin", reason="the recorder runs on macOS")
def test_stopping_mid_query_exits_cleanly_and_keeps_rows(tmp_path):
    env = {**os.environ, "SNOOPY_DATA_DIR": str(tmp_path), "PYTHONPATH": str(REPO)}
    proc = subprocess.Popen([sys.executable, "-c", SCRIPT], env=env, cwd=REPO,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "reading\n"
        time.sleep(0.5)   # the signal handlers go in right after the collectors start
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode == 0
    assert "snoopy daemon stopped" in (tmp_path / "snoopy.log").read_text()
    conn = sqlite3.connect(tmp_path / "snoopy.db")
    rows = conn.execute("SELECT details FROM daemon_health WHERE event_type = 'test'").fetchall()
    conn.close()
    assert rows == [("buffered row",)]


def test_the_connection_is_closed_once_the_worker_ends(tmp_path, monkeypatch):
    db = Database(path=tmp_path / "s.db")
    db.open()
    conn = connect(db.path)
    c = UnderstandCollector(EventBuffer(db), db)
    monkeypatch.setattr(c, "setup", lambda: setattr(c, "_worker", SimpleNamespace(
        conn=conn, step=lambda now: {}, provider=None)))
    c.start()
    c.stop()
    assert not c._thread.is_alive()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    db.close()
