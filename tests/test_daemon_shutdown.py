"""The recorder process must exit after SIGTERM, keep what was buffered, and
shut down once even when a second SIGTERM arrives meanwhile.

On 2026-12-09 a `launchctl kickstart -k` left the old process alive after it
logged "snoopy daemon stopped": interpreter exit waited on a thread that never
finished, and each further SIGTERM ran the whole shutdown again."""

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Runs the real Daemon with one stand-in collector. That collector buffers a
# row the flush loop won't reach before the SIGTERM, and starts a non-daemon
# thread that never ends, like whatever kept the recorder from exiting.
SCRIPT = textwrap.dedent("""
    import threading, time
    from snoopy import config, daemon
    from snoopy.buffer import Event
    from snoopy.collectors.base import BaseCollector

    config.BUFFER_MAX_SIZE = 10_000
    daemon.BUFFER_FLUSH_INTERVAL = 3600

    class Stuck(BaseCollector):
        name = "stuck"
        interval = 3600

        def setup(self):
            self.buffer.push(Event("daemon_health", ["timestamp", "event_type", "details"],
                                   (time.time(), "test", "buffered row")))
            threading.Thread(target=threading.Event().wait, name="never-ends").start()

        def collect(self):
            pass

    daemon.ALL_COLLECTORS = [Stuck]
    daemon.main()
""")


def _wait_for(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.skipif(sys.platform != "darwin", reason="the recorder runs on macOS")
def test_exits_after_sigterm_with_buffered_rows_kept(tmp_path):
    env = {**os.environ, "SNOOPY_DATA_DIR": str(tmp_path), "PYTHONPATH": str(REPO)}
    proc = subprocess.Popen([sys.executable, "-c", SCRIPT], env=env, cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log = tmp_path / "snoopy.log"
    try:
        started = _wait_for(lambda: log.exists() and "[stuck] started" in log.read_text(), 30)
        assert started, proc.stdout.read().decode() if proc.poll() is not None else "no start"
        time.sleep(0.2)   # the signal handlers go in right after the collectors start

        proc.send_signal(signal.SIGTERM)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode == 0
    text = log.read_text()
    assert text.count("snoopy daemon shutting down") == 1
    assert "snoopy daemon stopped" in text
    assert "leaving without waiting for threads: never-ends" in text
    assert not (tmp_path / "snoopy.pid").exists()
    conn = sqlite3.connect(tmp_path / "snoopy.db")
    rows = conn.execute("SELECT details FROM daemon_health WHERE event_type = 'test'").fetchall()
    assert rows == [("buffered row",)]
