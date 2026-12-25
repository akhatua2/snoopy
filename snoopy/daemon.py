"""Snoopy daemon — main orchestrator.

Initialises the database, starts all collector threads,
and runs the periodic buffer flush loop.

Supports SIGHUP for hot reload — stops old collectors, starts new ones,
keeping the DB and buffer intact so no data is lost.
"""

import logging
import os
import select
import signal
import sqlite3
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

from snoopy.buffer import EventBuffer
from snoopy.collectors.antigravity import AntigravityCollector
from snoopy.collectors.applifecycle import AppLifecycleCollector
from snoopy.collectors.audio import AudioCollector
from snoopy.collectors.battery import BatteryCollector
from snoopy.collectors.browser import BrowserCollector
from snoopy.collectors.calendar import CalendarCollector
from snoopy.collectors.camera import CameraCollector
from snoopy.collectors.claude import ClaudeCollector
from snoopy.collectors.clipboard import ClipboardCollector
from snoopy.collectors.discord import DiscordCollector
from snoopy.collectors.dock import DockCollector
from snoopy.collectors.filesystem import FilesystemCollector
from snoopy.collectors.focus import FocusCollector
from snoopy.collectors.git import GitCollector
from snoopy.collectors.location import LocationCollector
from snoopy.collectors.mail import MailCollector
from snoopy.collectors.messages import MessagesCollector
from snoopy.collectors.network import NetworkCollector
from snoopy.collectors.notes import NotesCollector
from snoopy.collectors.notifications import NotificationCollector
from snoopy.collectors.oura import OuraCollector
from snoopy.collectors.pagecontent import PageContentCollector
from snoopy.collectors.photos import PhotosCollector
from snoopy.collectors.playing import PlayingCollector
from snoopy.collectors.reminders import RemindersCollector
from snoopy.collectors.screen import ScreenCollector
from snoopy.collectors.shell import ShellCollector
from snoopy.collectors.slack import SlackCollector
from snoopy.collectors.system import SystemCollector
from snoopy.collectors.whatsapp import WhatsAppCollector
from snoopy.collectors.window import WindowCollector
from snoopy.collectors.zoom import ZoomCollector
from snoopy.config import (
    BUFFER_FLUSH_INTERVAL,
    DATA_DIR,
    HEALTH_CHECK_INTERVAL,
    HEALTH_HEARTBEAT_INTERVAL,
    LOG_PATH,
    PID_PATH,
    SCREEN_ENABLED,
)
from snoopy.db import Database, is_busy
from snoopy.health import run_checks
from snoopy.transcribe import TranscribeCollector
from snoopy.understand.worker import UnderstandCollector

log = logging.getLogger("snoopy")

ALL_COLLECTORS = [
    WindowCollector,
    LocationCollector,
    BrowserCollector,
    ShellCollector,
    ClaudeCollector,
    AntigravityCollector,
    FocusCollector,
    PhotosCollector,
    ClipboardCollector,
    NetworkCollector,
    FilesystemCollector,
    GitCollector,
    NotificationCollector,
    AudioCollector,
    MessagesCollector,
    SystemCollector,
    AppLifecycleCollector,
    BatteryCollector,
    CalendarCollector,
    OuraCollector,
    TranscribeCollector,
    MailCollector,
    NotesCollector,
    RemindersCollector,
    ZoomCollector,
    SlackCollector,
    WhatsAppCollector,
    DiscordCollector,
    PageContentCollector,
    PlayingCollector,
    DockCollector,
    ScreenCollector,
    CameraCollector,
    UnderstandCollector,
]


def _setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(str(LOG_PATH), maxBytes=20_000_000, backupCount=3),
    ]
    # Under launchd, stderr is an unrotated file that would duplicate every
    # line of LOG_PATH; only echo to it when attached to a terminal.
    if sys.stderr.isatty():
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def _write_pid() -> None:
    PID_PATH.write_text(str(os.getpid()))


def _remove_pid() -> None:
    PID_PATH.unlink(missing_ok=True)


_LAUNCHD_LOG_MAX = 5 * 1024 * 1024
_LAUNCHD_LOG_KEEP = 256 * 1024


def _cap_launchd_logs() -> None:
    """launchd's StandardErrorPath files are never rotated (snoopy.stderr.log
    reached 22 MB, menubar.stderr.log 15 MB). Keep only the tail when large.
    Truncating in place keeps launchd's open file descriptors valid."""
    for name in ("snoopy.stderr.log", "menubar.stderr.log", "snoopy.stdout.log"):
        path = DATA_DIR / name
        try:
            size = path.stat().st_size
            if size <= _LAUNCHD_LOG_MAX:
                continue
            with open(path, "rb+") as f:
                f.seek(size - _LAUNCHD_LOG_KEEP)
                tail = f.read()
                f.seek(0)
                f.write(b"[snoopy: older output truncated]\n" + tail)
                f.truncate()
            log.info("truncated %s (%d MB)", name, size // (1024 * 1024))
        except OSError:
            continue


class Daemon:
    """Main daemon process that owns the DB, buffer, and all collectors."""

    def __init__(self):
        self.db = Database()
        self.buffer: EventBuffer | None = None
        self.collectors = []
        self._running = False
        # SIGTERM/SIGINT only set this flag and write a byte to the pipe that
        # wakes the main loop; the loop does the shutdown. Shutting down from
        # inside the handler could deadlock on the buffer lock if the signal
        # landed mid-flush, and re-ran on every further signal. The handler
        # takes no lock (an Event's set() does), so it can't block either.
        self._stop_requested = False
        self._wake_r, self._wake_w = os.pipe()
        self._stopped = False

    def start(self) -> None:
        _setup_logging()
        _cap_launchd_logs()
        _write_pid()
        log.info("snoopy daemon starting (pid=%d)", os.getpid())

        self.db.open()
        self.buffer = EventBuffer(self.db)
        self.db.log_health(time.time(), "startup", f"pid={os.getpid()}")

        self._start_collectors()

        self._running = True
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGHUP, self._handle_reload)

        self._run_flush_loop()
        self.stop()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        log.info("snoopy daemon shutting down")
        self._running = False
        self._stop_collectors()
        if self.buffer:
            self.buffer.flush()
        self.db.log_health(time.time(), "shutdown", "clean")
        self.db.close()
        _remove_pid()
        log.info("snoopy daemon stopped")

    def reload(self) -> None:
        """Hot reload: stop all collectors, re-apply schema, start fresh collectors.
        DB connection and buffer stay alive — no data lost.

        Safe for: adding new tables, adding new collectors, changing intervals.
        NOT safe for: dropping/renaming columns or tables, changing column types.
        For breaking schema changes, do a full restart with a migration instead.

        Trigger with: kill -HUP $(cat data/snoopy.pid)
        """
        log.info("snoopy daemon reloading")
        self._stop_collectors()
        if self.buffer:
            self.buffer.flush()
        # Re-apply schema in case new tables were added
        self.db._ensure_conn().executescript(Database._get_schema())
        Database._migrate(self.db._ensure_conn())
        self.db._ensure_conn().commit()
        self._start_collectors()
        self.db.log_health(time.time(), "reload")
        log.info("snoopy daemon reloaded — %d collectors running", len(self.collectors))

    def _start_collectors(self) -> None:
        assert self.buffer is not None
        for cls in ALL_COLLECTORS:
            if cls in (ScreenCollector, UnderstandCollector) and not SCREEN_ENABLED:
                continue
            collector = cls(self.buffer, self.db)
            self.collectors.append(collector)
            collector.start()
            log.info("collector %s started", collector.name)
        self.db.forget_run_statuses({c.name for c in self.collectors})

    def _stop_collectors(self) -> None:
        # Signal every collector first, then join briefly. Stopping them one
        # by one waited up to interval+2s each (1802s for calendar), so
        # launchd SIGKILLed the daemon on shutdown/reboot before the final
        # buffer flush.
        for c in self.collectors:
            c._stop_event.set()
        for c in self.collectors:
            if c._thread and c._thread.is_alive():
                c._thread.join(timeout=2)
            try:
                c.teardown()
            except Exception:
                log.exception("[%s] teardown failed", c.name)
            log.info("[%s] stopped", c.name)
        self.collectors.clear()

    def _run_flush_loop(self) -> None:
        last_heartbeat = time.time()
        last_health_check = 0.0
        stale_last_seen = self.db.stale_collectors()  # already warned about
        while not self._stop_requested:
            select.select([self._wake_r], [], [], BUFFER_FLUSH_INTERVAL)
            if self._stop_requested:
                break
            if self.buffer:
                self.buffer.flush()

            now = time.time()
            try:
                if now - last_heartbeat >= HEALTH_HEARTBEAT_INTERVAL:
                    self.db.log_health(now, "heartbeat")
                    last_heartbeat = now

                if now - last_health_check >= HEALTH_CHECK_INTERVAL:
                    last_health_check = now
                    self._check_collector_health(now, stale_last_seen)
            except sqlite3.OperationalError as e:
                # Someone else writing is no reason to stop recording; the
                # heartbeat is still due, so the next turn tries again.
                if not is_busy(e):
                    raise
                log.warning("database busy, health not saved this time")

    def _check_collector_health(self, now: float, stale_last_seen: set[str]) -> None:
        """Flag collectors that have gone quiet despite fresh source data.

        Logged to daemon_health every run (visible via `snoopy health`); a
        macOS notification fires only when a collector newly becomes stale,
        not on every hourly recheck, so this doesn't nag.
        """
        try:
            conn = self.db._ensure_conn()
            results = run_checks(conn, now=now)
        except Exception:
            log.exception("collector health check failed")
            return

        stale_now = {r.name for r in results if r.stale}
        newly_stale = stale_now - stale_last_seen
        recovered = stale_last_seen - stale_now
        stale_last_seen.clear()
        stale_last_seen.update(stale_now)

        # Log transitions only; logging every hourly recheck wrote ~1,600
        # collector_stale rows in 90 days.
        for name in sorted(newly_stale):
            self.db.log_health(now, "collector_stale", details=name)
        for name in sorted(recovered):
            self.db.log_health(now, "collector_recovered", details=name)

        if newly_stale:
            names = ", ".join(sorted(newly_stale))
            log.warning("collectors newly stale: %s", names)
            self._notify(
                "Snoopy: collector stuck",
                f"{names} — run `snoopy health` for details",
            )

    @staticmethod
    def _notify(title: str, message: str) -> None:
        try:
            import subprocess
            # Pass text as argv: the old f-string used Python repr()
            # (single quotes), which AppleScript rejects — no health
            # notification was ever shown.
            script = (
                "on run argv\n"
                "display notification (item 1 of argv) with title (item 2 of argv)\n"
                "end run"
            )
            proc = subprocess.run(["osascript", "-e", script, message, title],
                                  timeout=15, capture_output=True, text=True)
            if proc.returncode != 0:
                log.warning("health notification failed: %s", proc.stderr.strip())
        except Exception:
            log.warning("failed to show health notification", exc_info=True)

    def _handle_signal(self, signum, frame) -> None:
        if self._stop_requested:
            log.info("received signal %d, already shutting down", signum)
            return
        log.info("received signal %d", signum)
        self._stop_requested = True
        os.write(self._wake_w, b"x")

    def _handle_reload(self, signum, frame) -> None:
        log.info("received SIGHUP — reloading")
        self.reload()


def _exit_now(code: int = 0) -> None:
    """Leave without waiting on other threads. By now the buffer is flushed
    and the DB closed; a normal exit joins every non-daemon thread first, and
    on 2026-12-09 one of them never finished, so the recorder stayed up after
    "stopped" and ignored further SIGTERMs until it was force-killed."""
    left = [t.name for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive() and not t.daemon]
    if left:
        log.warning("leaving without waiting for threads: %s", ", ".join(left))
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def main() -> None:
    daemon = Daemon()
    try:
        daemon.start()
    except Exception:
        log.exception("snoopy daemon crashed")
        try:
            daemon.stop()
        except Exception:
            log.exception("shutdown after crash failed")
        _exit_now(1)
    _exit_now(0)


if __name__ == "__main__":
    main()
