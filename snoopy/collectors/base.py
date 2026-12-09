"""Base collector ABC — all collectors inherit from this."""

from __future__ import annotations

import abc
import json
import logging
import threading
import time
from typing import Any

from snoopy.buffer import EventBuffer
from snoopy.collectors import permissions
from snoopy.db import Database

log = logging.getLogger(__name__)


class BaseCollector(abc.ABC):
    """Abstract base for all data collectors.

    Subclasses must implement:
        name        — unique string identifier
        interval    — seconds between collection cycles (0 = push-based / manual)
        collect()   — gather data and push Event(s) to self.buffer
    """

    name: str = ""
    interval: float = 5.0

    def __init__(self, buffer: EventBuffer, db: Database):
        self.buffer = buffer
        self.db = db
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # (permission, subject) pairs macOS refused and hasn't granted since.
        self._refused: set[tuple[str, str]] = set()

    # ── abstract ────────────────────────────────────────────────────────
    @abc.abstractmethod
    def collect(self) -> None:
        """Run one collection cycle. Push results via self.buffer.push()."""

    # ── lifecycle ───────────────────────────────────────────────────────
    def setup(self) -> None:
        """Optional one-time init (override in subclass)."""

    def teardown(self) -> None:
        """Optional cleanup (override in subclass)."""

    def start(self) -> None:
        """Start the collector in a background daemon thread."""
        self.setup()
        if self.interval <= 0:
            # Push-based collectors manage their own loop
            log.info("[%s] push-based collector started", self.name)
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name=f"collector-{self.name}", daemon=True
        )
        self._thread.start()
        log.info("[%s] started (interval=%.1fs)", self.name, self.interval)

    def stop(self) -> None:
        """Signal the collector to stop and wait for its thread."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.interval + 2)
        self.teardown()
        log.info("[%s] stopped", self.name)

    @property
    def running(self) -> bool:
        return not self._stop_event.is_set()

    # ── watermark helpers ───────────────────────────────────────────────
    def get_watermark(self) -> str | None:
        return self.db.get_watermark(self.name)

    def set_watermark(self, value: str) -> None:
        self.db.set_watermark(self.name, value, time.time())

    # ── run status (read by `snoopy health`) ────────────────────────────
    # Without this, a collector that throws every cycle looked identical to
    # one with nothing to collect; several broke silently for weeks.
    RUN_STATUS_PREFIX = "run:"
    _RUN_STATUS_PERSIST_S = 300

    def _record_run(self, ok: bool, error: str = "", cpu_s: float = 0.0) -> None:
        now = time.time()
        st: dict[str, Any] | None = getattr(self, "_run_status", None)
        if st is None:
            st = self._run_status = {
                "last_ok": None, "last_error": None, "error": "",
                "errors_since_ok": 0, "recent_errors": 0, "_saved": 0.0, "_saved_ok": None,
                "_recent": [], "cpu_s": 0.0, "runs": 0,
            }
        # This collector's own CPU time across its runs, so a change to it can
        # be measured on its own instead of only as the whole recorder's.
        st["cpu_s"] += cpu_s
        st["runs"] += 1
        if ok:
            st["last_ok"] = now
            st["errors_since_ok"] = 0
        else:
            st["last_error"] = now
            st["error"] = error[:300]
            st["errors_since_ok"] += 1
        # Failures among the last 10 runs, so one that keeps flapping between
        # failing and working still shows up.
        st["_recent"] = (st["_recent"] + [not ok])[-10:]
        st["recent_errors"] = sum(st["_recent"])
        # Persist on ok<->error transitions and on the second failure in a
        # row (when a failure stops being a blip), otherwise every 5 min.
        if st["_saved_ok"] is not ok or st["errors_since_ok"] == 2 \
                or now - st["_saved"] > self._RUN_STATUS_PERSIST_S:
            st["_saved"], st["_saved_ok"] = now, ok
            public = {k: v for k, v in st.items() if not k.startswith("_")}
            public["interval"] = self.interval
            # When it started, so the share of a core is over the time since then,
            # not just up to this save: a collector that runs every 30 min looked
            # busy for its whole first half hour.
            public["cpu_since"] = getattr(self, "_started", now)
            try:
                self.db.set_watermark(
                    self.RUN_STATUS_PREFIX + self.name, json.dumps(public), now
                )
            except Exception:
                log.debug("[%s] could not persist run status", self.name, exc_info=True)

    def soft_error(self, message: str) -> None:
        """Report a failure the collector handled itself (e.g. a source DB read
        that will be retried). Marks this cycle as failed in the run status
        instead of letting it disappear into a debug log."""
        self._cycle_error = message
        log.warning("[%s] %s", self.name, message)

    def _take_cycle_error(self) -> str | None:
        """This cycle's failure: its own error, else a refused permission
        (which stays a failure every cycle until it's granted)."""
        for key, granted in permissions.take().items():
            (self._refused.discard if granted else self._refused.add)(key)
        return self._cycle_error or permissions.message(self._refused) or None

    # ── internal ────────────────────────────────────────────────────────
    def _run_loop(self) -> None:
        self._started = time.time()
        while not self._stop_event.is_set():
            self._cycle_error: str | None = None
            permissions.take()
            cpu0 = time.thread_time()
            try:
                self.collect()
                # Read back via a method: collect() may have set it.
                error = self._take_cycle_error()
            except Exception as e:
                log.exception("[%s] collection error", self.name)
                error = f"{type(e).__name__}: {e}"
            self._record_run(not error, error or "", cpu_s=time.thread_time() - cpu0)
            # Wait by the wall clock in short steps: a plain wait doesn't count
            # time the Mac slept, so a 30-minute collector would sit idle for
            # up to half an hour after waking.
            due = time.time() + self.interval
            while not self._stop_event.is_set() and (left := due - time.time()) > 0:
                self._stop_event.wait(timeout=min(left, 60.0))
