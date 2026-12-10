"""Were you there? Facts about each 5-minute slice that the logs alone don't say.

A screen keeps showing notifications and messages while nobody is looking.
Without these facts the slice reader writes "Read Daniel's message" at 3:45am.
Presence records, per slice:

- how many seconds of keyboard or mouse input the Mac saw;
- whether the lid was shut or the screen locked;
- whether you sent anything from any device (a phone's messages sync here);
- whether a call (microphone) or a show (playback) was on;
- where the Mac was, and whether it moved.

A slice with none of these is absent: nobody was at the Mac and nothing was
sent. Absent slices aren't read by the model. Runs of them become stretches
(asleep, travelling, away), worked out from their length, time of day and
where the Mac was before and after.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from dataclasses import asdict, dataclass

SLICE_S = 300
MIN_INPUT_S = 5          # less than this is a nudge, not someone at the Mac
LONGEST_ROW_S = 12 * 3600   # no window or playback row runs longer than this
MIC_CARRY_S = 3 * 3600   # a mic "on" with nothing after it this long is stale
MOVE_KM = 0.5            # farther apart than this is a different place
SLEEP_MIN_S = 3 * 3600   # an absent run this long that covers the small hours
AWAY_MIN_S = 15 * 60     # shorter absent runs are just pauses


@dataclass
class Presence:
    input_s: float
    sent: int            # messages you sent, from any device
    prompts: int         # prompts you gave Claude Code or Antigravity, typed or dictated
    call: bool           # a microphone was on
    playing: bool        # a show or video was playing
    shut: bool           # the Mac slept or locked during the slice
    place: str | None    # locality of the nearest location fix
    moved_km: float      # how far the Mac moved across the slice
    came_from: str | None = None   # locality at the start, when it moved

    @property
    def off_mac(self) -> bool:
        """Nobody at the Mac. You may still be texting from your phone."""
        return (self.input_s < MIN_INPUT_S and not self.prompts and not self.call
                and not self.playing)

    @property
    def absent(self) -> bool:
        """Off the Mac and nothing sent from anywhere: nothing to read."""
        return self.off_mac and not self.sent and self.moved_km < MOVE_KM

    def line(self) -> str:
        """One plain line for the slice reader's prompt."""
        bits = [f"{round(self.input_s)}s of keyboard or mouse input on the Mac"]
        if self.shut:
            bits.append("the Mac slept or locked")
        if self.prompts:
            bits.append(f"{self.prompts} prompt(s) given to Claude Code or Antigravity, "
                        "maybe by voice")
        if self.sent:
            bits.append(f"{self.sent} message(s) sent, possibly from the phone")
        if self.call:
            bits.append("a microphone was on")
        if self.playing:
            bits.append("something was playing")
        if self.moved_km >= MOVE_KM:
            way = f", from {self.came_from} toward {self.place}" if self.came_from else ""
            bits.append(f"the Mac moved {self.moved_km:.1f} km{way}")
        if self.place:
            bits.append(f"near {self.place}")
        return "; ".join(bits)

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def of_json(raw: str | None) -> Presence | None:
    try:
        return Presence(**json.loads(raw)) if raw else None
    except (TypeError, ValueError):
        return None


def _one(conn, sql, args, default=0):
    try:
        row = conn.execute(sql, args).fetchone()
    except sqlite3.OperationalError:   # a collector that never ran
        return default
    return row[0] if row and row[0] is not None else default


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    dy = (a[0] - b[0]) * 111.0
    dx = (a[1] - b[1]) * 111.0 * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


def _fixes(conn, a: float, b: float) -> list[tuple]:
    try:
        return conn.execute(
            "SELECT timestamp, latitude, longitude, locality FROM location_events"
            " WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp", (a, b)).fetchall()
    except sqlite3.OperationalError:
        return []


def _mic_on(conn, a: float, b: float) -> bool:
    try:
        before = conn.execute(
            "SELECT is_active FROM audio_events WHERE device_type = 'microphone'"
            " AND timestamp < ? AND timestamp > ? ORDER BY timestamp DESC LIMIT 1",
            (a, a - MIC_CARRY_S)).fetchone()
        during = conn.execute(
            "SELECT 1 FROM audio_events WHERE device_type = 'microphone' AND is_active = 1"
            " AND timestamp >= ? AND timestamp < ? LIMIT 1", (a, b)).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(during) or bool(before and before[0])


def measure(conn: sqlite3.Connection, a: float, b: float | None = None) -> Presence:
    b = b if b is not None else a + SLICE_S
    input_s = 0.0
    try:
        for ts, dur, act, kb, ms in conn.execute(
                "SELECT timestamp, duration_s, active_s, keyboard_idle_s, mouse_idle_s"
                " FROM window_events WHERE timestamp < ? AND timestamp > ?"
                " AND timestamp + duration_s > ?", (b, a - LONGEST_ROW_S, a)):
            if not (dur and act):
                continue
            # The idle timers at the end say when the last input came: a long window
            # whose input all came in its first minute shouldn't count as input later.
            idle = min((x for x in (kb, ms) if x is not None), default=0.0)
            end = ts + max(dur - idle, act)
            if end > a and ts < b:
                input_s += act * (min(end, b) - max(ts, a)) / (end - ts)
    except sqlite3.OperationalError:
        pass
    sent = (_one(conn, "SELECT COUNT(*) FROM message_events WHERE is_from_me = 1"
                       " AND timestamp >= ? AND timestamp < ?", (a, b))
            + _one(conn, "SELECT COUNT(*) FROM chat_messages WHERE from_me = 1"
                         " AND coalesce(sent_at, timestamp) >= ?"
                         " AND coalesce(sent_at, timestamp) < ?", (a, b)))
    prompts = (_one(conn, "SELECT COUNT(*) FROM claude_events WHERE message_type = 'user'"
                          " AND timestamp >= ? AND timestamp < ?", (a, b))
               + _one(conn, "SELECT COUNT(*) FROM agent_messages WHERE role = 'user'"
                            " AND timestamp >= ? AND timestamp < ?", (a, b)))
    playing = _one(conn, "SELECT COUNT(*) FROM playing_events WHERE timestamp < ?"
                         " AND timestamp > ? AND timestamp + coalesce(duration_s, 0) > ?",
                   (b, a - LONGEST_ROW_S, a)) > 0
    shut = _one(conn, "SELECT COUNT(*) FROM system_events WHERE event_type IN"
                      " ('sleep', 'lock') AND timestamp >= ? AND timestamp < ?", (a, b)) > 0
    # Fixes come every few minutes while the Mac is awake: look a slice either side.
    fx = _fixes(conn, a - SLICE_S, b + SLICE_S)
    inside = [f for f in fx if a <= f[0] < b] or fx
    place = inside[len(inside) // 2][3] if inside else None
    # How far it moved: from the last fix at or before the start to the first
    # at or after the end, so a trip in the next slice doesn't count here.
    t0 = max((f[0] for f in fx if f[0] <= a), default=a)
    t1 = min((f[0] for f in fx if f[0] >= b), default=b)
    span = [f for f in fx if t0 <= f[0] <= t1]
    moved = max((_km(span[0][1:3], f[1:3]) for f in span), default=0.0)
    came = span[0][3] if span and moved >= MOVE_KM and span[0][3] != place else None
    return Presence(round(input_s, 1), int(sent), int(prompts), _mic_on(conn, a, b), playing, shut,
                    place, round(moved, 2), came)


# ── stretches of absence ──────────────────────────────────────────────────

@dataclass
class Stretch:
    start: float
    end: float
    kind: str            # asleep | travelling | away: a hint for Mid, which names it
    place: str | None    # where it started
    to: str | None       # where it ended, when that's somewhere else

    @property
    def text(self) -> str:
        """What the logs show, nothing more. Calling it sleep or a trip is Mid's job."""
        if self.kind == "travelling":
            return f"Away from the Mac, went from {self.place} to {self.to}" \
                if self.place and self.to else "Away from the Mac, somewhere else after"
        return f"Away from the Mac, still in {self.place}" if self.place else "Away from the Mac"


def _place_near(conn, ts: float, before: bool) -> tuple | None:
    """The nearest location fix before (or after) a moment, within 3 hours."""
    try:
        if before:
            return conn.execute(
                "SELECT timestamp, latitude, longitude, locality FROM location_events"
                " WHERE timestamp <= ? AND timestamp > ? ORDER BY timestamp DESC LIMIT 1",
                (ts, ts - 3 * 3600)).fetchone()
        return conn.execute(
            "SELECT timestamp, latitude, longitude, locality FROM location_events"
            " WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp LIMIT 1",
            (ts, ts + 3 * 3600)).fetchone()
    except sqlite3.OperationalError:
        return None


def _small_hours(a: float, b: float) -> bool:
    """Does [a, b) cover 3am–6am on some night?"""
    d = dt.datetime.fromtimestamp(a).date()
    for day in (d, d + dt.timedelta(days=1)):
        lo = dt.datetime.combine(day, dt.time(3)).timestamp()
        if a <= lo + 3 * 3600 and b >= lo:
            return True
    return False


def skip(conn: sqlite3.Connection, a: float, p: Presence | None = None) -> bool:
    """Should this slice go unread? Only when nothing happened in it and the
    Mac had no input for the ten minutes before either: a quiet slice in the
    middle of work is someone reading or waiting, and still gets read."""
    p = p or measure(conn, a)
    return p.absent and measure(conn, a - 2 * SLICE_S, a).input_s < MIN_INPUT_S


def stretches(conn: sqlite3.Connection, off_starts: list[float]) -> list[Stretch]:
    """Turn the starts of slices off the Mac into labelled stretches. Runs
    shorter than `AWAY_MIN_S` are pauses and left out."""
    runs: list[list[float]] = []
    for a in sorted(off_starts):
        if runs and a - runs[-1][-1] <= SLICE_S:
            runs[-1].append(a)
        else:
            runs.append([a])
    out = []
    for run in runs:
        a, b = run[0], run[-1] + SLICE_S
        if b - a < AWAY_MIN_S:
            continue
        p0, p1 = _place_near(conn, a, True), _place_near(conn, b, False)
        far = bool(p0 and p1 and _km(p0[1:3], p1[1:3]) >= MOVE_KM)
        if far:
            kind = "travelling"
        elif b - a >= SLEEP_MIN_S and _small_hours(a, b):
            kind = "asleep"
        else:
            kind = "away"
        out.append(Stretch(a, b, kind, p0[3] if p0 else None,
                           p1[3] if far and p1 else None))
    return out
