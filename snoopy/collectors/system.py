"""System state collector — sleep/wake and lock/unlock detection.

Polling-based approach:
- Lock/unlock: checks CGSessionCopyCurrentDictionary() for screen lock state
- Sleep/wake: detects large time gaps between polls (system was asleep).
  A wake is only logged once the display is on and there has been input
  since the sleep began; DarkWake / Power Nap maintenance wakes (about one
  a minute, display off, no input) used to log ~90 sleep/wake pairs a day.

Logs only on state transitions.
"""

import logging
import time

import Quartz

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# If elapsed time between polls exceeds interval * this factor, system was sleeping
_SLEEP_GAP_FACTOR = 6


_kCGAnyInputEventType = 0xFFFFFFFF


def display_asleep() -> bool:
    """True when the main display is off (idle/system sleep or DarkWake)."""
    try:
        return bool(Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()))
    except Exception:
        return False


def _input_idle_s() -> float:
    """Seconds since the last keyboard/mouse/trackpad event."""
    return Quartz.CGEventSourceSecondsSinceLastEventType(
        Quartz.kCGEventSourceStateCombinedSessionState, _kCGAnyInputEventType,
    )


def _is_screen_locked() -> bool:
    """Check if the screen is currently locked via CGSession."""
    session = Quartz.CGSessionCopyCurrentDictionary()
    if session is None:
        return False
    return bool(session.get("CGSSessionScreenIsLocked", False))


class SystemCollector(BaseCollector):
    name = "system"
    interval = config.SYSTEM_INTERVAL

    def setup(self) -> None:
        self._last_locked: bool | None = None
        self._last_poll_ts: float = time.time()
        self._asleep_since: float | None = None

    def collect(self) -> None:
        now = time.time()
        if now - self._last_poll_ts > self.interval * _SLEEP_GAP_FACTOR \
                and self._asleep_since is None:
            self._asleep_since = self._last_poll_ts
        self._last_poll_ts = now

        if self._asleep_since is not None:
            idle = _input_idle_s()
            # Woken by the user: display on and input since the sleep began.
            if not display_asleep() and idle < now - self._asleep_since:
                woke = max(self._asleep_since, now - idle)
                gap_minutes = (woke - self._asleep_since) / 60
                self._log_event("sleep", "", ts=self._asleep_since)
                self._log_event("wake", f"gap={gap_minutes:.1f}min", ts=woke)
                log.info("[%s] slept %.1f min", self.name, gap_minutes)
                self._asleep_since = None

        # Check lock state
        locked = _is_screen_locked()
        if self._last_locked is None:
            # First poll — record initial state only if locked (interesting event)
            self._last_locked = locked
            if locked:
                self._log_event("lock")
            return

        if locked != self._last_locked:
            event_type = "lock" if locked else "unlock"
            self._log_event(event_type)
            self._last_locked = locked

    def _log_event(self, event_type: str, details: str = "", ts: float | None = None) -> None:
        self.buffer.push(Event(
            table="system_events",
            columns=["timestamp", "event_type", "details"],
            values=(time.time() if ts is None else ts, event_type, details),
        ))
        log.info("[%s] %s", self.name, event_type)
