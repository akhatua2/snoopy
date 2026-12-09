"""Bedtime: the cat tells you it's late, growing out of the notch.

Three steps, each a little harder to ignore:
  12:00  the notch widens into a line ("Getting late") for a few seconds
  12:30  it drops into a card over a blurred screen ("Time to wrap up")
   1:00  it takes the whole screen ("Time for bed")
Each shows the sleep you'd still get before your usual wake-up (from the
Oura ring, 8:00 without it). The card and the screen stay until you pick
"Sleep the screen" or "20 more minutes". Nothing shows while you're away
from the Mac, recording, or on a call (the mic is in use).

Plain Python so it can be tested; snoopy/bedtime_view.py draws it.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import statistics

LINE, CARD, SCREEN = 1, 2, 3
LINE_S = 10  # the line stays up this long
LINE_EVERY_S = 15 * 60  # then quiet this long
SNOOZE_S = 20 * 60
AFTER_SLEEP_S = 10 * 60  # after "Sleep the screen", leave you alone this long
ACTIVE_S = 60  # only while there was input this recently
WAKE_DEFAULT = (8, 0)


def level_at(now: dt.datetime) -> int:
    """Which step the clock says: 0 before midnight and from 6 am."""
    h, m = now.hour, now.minute
    if h == 0:
        return LINE if m < 30 else CARD
    if 1 <= h < 6:
        return SCREEN
    return 0


def usual_wake(db: str, today: dt.date) -> tuple[int, int]:
    """Your usual wake-up over the last two weeks of ring data, else 8:00."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            rows = conn.execute(
                "SELECT bedtime_end FROM oura_daily WHERE day > ? AND bedtime_end IS NOT NULL",
                ((today - dt.timedelta(days=14)).isoformat(),),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return WAKE_DEFAULT
    mins = []
    for (iso,) in rows:
        try:
            t = dt.datetime.fromisoformat(iso)  # the clock where you slept
        except ValueError:
            continue
        if 4 <= t.hour < 12:
            mins.append(t.hour * 60 + t.minute)
    if len(mins) < 3:
        return WAKE_DEFAULT
    m = round(statistics.median(mins))
    return m // 60, m % 60


def last_night_minutes(db: str, today: dt.date) -> int | None:
    """Minutes slept on the night you woke up into today, from the ring."""
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            r = conn.execute(
                "SELECT total_sleep_s FROM oura_daily WHERE day = ?", (today.isoformat(),)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return round(r[0] / 60) if r and r[0] else None


def minutes_left(now: dt.datetime, wake: tuple[int, int]) -> int:
    """Minutes from now until the next wake-up time."""
    w = now.replace(hour=wake[0], minute=wake[1], second=0, microsecond=0)
    if w <= now:
        w += dt.timedelta(days=1)
    return int((w - now).total_seconds() // 60)


def hours_text(m: int) -> str:
    """'7 hours 30 minutes', '8 hours', '45 minutes'."""
    h, n = divmod(max(0, m), 60)
    parts = []
    if h:
        parts.append(f"{h} hour{'s' if h != 1 else ''}")
    if n or not h:
        parts.append(f"{n} minute{'s' if n != 1 else ''}")
    return " ".join(parts)


class Bedtime:
    """What to show now. Call `tick` every few seconds."""

    def __init__(self):
        self.showing = 0  # the level on screen, 0 for none
        self._shown_at = -1e9
        self._quiet_until = -1e9  # snoozed or just put to sleep

    def tick(self, t: float, now: dt.datetime, idle_s: float, busy: bool) -> int:
        """`t` is a monotonic clock. Returns the level to show (0 hides)."""
        want = level_at(now)
        if not want:
            self.showing = 0
            return 0
        if self.showing == LINE and t - self._shown_at >= LINE_S:
            self.showing = 0
        if self.showing >= CARD:
            # the card and the screen wait for a button; they grow if the
            # clock moves on, and step aside for a call
            if busy:
                self.showing = 0
            else:
                self.showing = max(self.showing, want)
            return self.showing
        if self.showing:
            return self.showing
        if busy or idle_s > ACTIVE_S or t < self._quiet_until:
            return 0
        if want == LINE and t - self._shown_at < LINE_S + LINE_EVERY_S:
            return 0
        self.showing, self._shown_at = want, t
        return want

    def snooze(self, t: float) -> None:
        self.showing, self._quiet_until = 0, t + SNOOZE_S

    def slept(self, t: float) -> None:
        self.showing, self._quiet_until = 0, t + AFTER_SLEEP_S
