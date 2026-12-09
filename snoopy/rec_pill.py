"""The record pill: a small menu-bar control left of the cat.

It is always there. Idle it shows flat bars and a solid button in the cat's
white with a dark dot; a click starts recording. Recording it shows red bars
that move with the sound and a red button with a white stop square; a click
stops. Red only ever means recording. When a
meeting starts and nothing is recording, the dot gently grows and shrinks
for a few seconds (a nudge) and the cat glances at it. After
a stop the button turns mint with a check for a moment, then the pill is idle
again.

State and geometry are plain Python so they can be tested; only `render`
touches AppKit.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

IDLE, NUDGE, RECORDING, STOPPING = "idle", "nudge", "recording", "stopping"

NUDGE_S = 10.0        # how long the nudge lasts before giving up
BREATH_S = 1.1        # one breath of the nudge
STOPPING_S = 0.9      # how long the check shows after a stop

# Geometry in points. The pill fills most of the menu bar so it reads at a
# glance, and sits 1.5 pt low so its middle lines up with the cat's.
IMAGE_H = 24.0
PILL_Y = 0.5          # from the image bottom
PILL_H = 20.0
PAD_L, PAD_R, GAP = 8.0, 2.5, 6.0
BARS, BAR_W, BAR_PITCH = 5, 2.2, 4.2
BAR_MIN, BAR_MAX = 2.2, 12.0
BTN_D = PILL_H - 5.0
DOT_D, DOT_NUDGE_D = 6.5, 8.5
STOP_SIDE = 5.5


def pill_width() -> float:
    bars = (BARS - 1) * BAR_PITCH + BAR_W
    return PAD_L + bars + GAP + BTN_D + PAD_R


# How much of the loudness each bar shows, middle bar fullest, so the pill
# reads as one meter that swells with your voice.
SHAPE = (0.55, 0.8, 1.0, 0.8, 0.55)
FALL = 0.72        # per update: a sound fades over a few frames, never snaps off


def bar_heights(levels) -> list[float]:
    """Heights for the bars from recent loudness values in 0..1, newest last.
    The middle bar is the newest sound and the outer bars the moments just
    before it, so speech ripples outward from the middle. Missing values are
    silence, so a fresh recording starts flat."""
    recent = list(levels)[-3:]
    recent = [0.0] * (3 - len(recent)) + recent
    now, before, older = recent[2], recent[1], recent[0]
    values = (older, before, now, before, older)
    return [BAR_MIN + (BAR_MAX - BAR_MIN) * min(1.0, max(0.0, v)) * k
            for v, k in zip(values, SHAPE)]


def breath(t: float) -> float:
    """0 → 1 → 0 once per BREATH_S, smooth at both ends."""
    return (1 - math.cos(2 * math.pi * (t % BREATH_S) / BREATH_S)) / 2


@dataclass(frozen=True)
class Look:
    """Everything `render` needs, and the cache key for the menu-bar image."""
    state: str
    bars: tuple[float, ...]
    dot: float = 0.0       # dot diameter, 0 when the button shows stop or check


class RecPill:
    """What the pill shows, driven by clicks, nudges and the clock."""

    def __init__(self):
        self.state = IDLE
        self.since = 0.0
        self.levels: deque[float] = deque(maxlen=BARS)

    def _go(self, state: str, now: float) -> None:
        self.state, self.since = state, now

    def click(self, now: float) -> str:
        """Start or stop. Returns 'start' or 'stop' so the caller can tell
        the recorder."""
        if self.state in (IDLE, NUDGE, STOPPING):
            self.levels.clear()
            self._go(RECORDING, now)
            return "start"
        self._go(STOPPING, now)
        return "stop"

    def nudge(self, now: float) -> bool:
        """A meeting started. Only an idle pill nudges."""
        if self.state != IDLE:
            return False
        self._go(NUDGE, now)
        return True

    def recording_changed(self, on: bool, now: float) -> None:
        """The recorder started or stopped by itself (a call began or ended)."""
        if on and self.state != RECORDING:
            self.levels.clear()
            self._go(RECORDING, now)
        elif not on and self.state == RECORDING:
            self._go(STOPPING, now)

    def push_level(self, level: float) -> None:
        """Rise at once with a sound, fall back gently after it."""
        last = self.levels[-1] if self.levels else 0.0
        self.levels.append(max(level, last * FALL))

    def tick(self, now: float) -> None:
        t = now - self.since
        if self.state == NUDGE and t >= NUDGE_S:
            self._go(IDLE, now)
        elif self.state == STOPPING and t >= STOPPING_S:
            self._go(IDLE, now)

    def animating(self) -> bool:
        return self.state != IDLE

    def look(self, now: float) -> Look:
        flat = (BAR_MIN,) * BARS
        if self.state == RECORDING:
            return Look(RECORDING, tuple(round(h, 1) for h in bar_heights(self.levels)))
        if self.state == STOPPING:
            return Look(STOPPING, flat)
        if self.state == NUDGE:
            b = breath(now - self.since)
            d = DOT_D + (DOT_NUDGE_D - DOT_D) * b
            return Look(NUDGE, flat, round(d, 1))
        return Look(IDLE, flat, DOT_D)


def render(look: Look):
    """NSImage of the pill. Colors resolve when the menu bar draws it, so the
    gray parts follow a light or dark menu bar."""
    import AppKit

    w = pill_width()
    y0 = PILL_Y
    mid = y0 + PILL_H / 2

    def handler(_rect):
        label = AppKit.NSColor.labelColor()
        red = AppKit.NSColor.systemRedColor()
        label.colorWithAlphaComponent_(0.18).setFill()
        AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((0, y0), (w, PILL_H)), PILL_H / 2, PILL_H / 2).fill()

        (red if look.state == RECORDING else label).setFill()
        for i, h in enumerate(look.bars):
            x = PAD_L + i * BAR_PITCH
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((x, mid - h / 2), (BAR_W, h)), BAR_W / 2, BAR_W / 2).fill()

        # A solid button: the cat's white when idle, red while recording,
        # mint for the moment after a stop. The mark on it is cut in the
        # opposite tone so it reads on either menu bar.
        bx = w - PAD_R - BTN_D
        white = AppKit.NSColor.whiteColor()
        mint = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(159 / 255, 245 / 255, 208 / 255, 1)
        ink = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(29 / 255, 29 / 255, 32 / 255, 1)
        {RECORDING: red, STOPPING: mint}.get(look.state, label).setFill()
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(((bx, mid - BTN_D / 2), (BTN_D, BTN_D))).fill()
        cx, cy = bx + BTN_D / 2, mid
        if look.state == RECORDING:
            white.setFill()
            s = STOP_SIDE
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((cx - s / 2, cy - s / 2), (s, s)), 1.0, 1.0).fill()
        elif look.state == STOPPING:
            ink.setStroke()
            p = AppKit.NSBezierPath.bezierPath()
            p.setLineWidth_(1.6)
            p.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            p.setLineJoinStyle_(AppKit.NSLineJoinStyleRound)
            p.moveToPoint_((cx - 3.2, cy))
            p.lineToPoint_((cx - 1.0, cy - 2.2))
            p.lineToPoint_((cx + 3.4, cy + 2.4))
            p.stroke()
        else:
            AppKit.NSColor.textBackgroundColor().setFill()
            d = look.dot
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(((cx - d / 2, cy - d / 2), (d, d))).fill()
        return True

    return AppKit.NSImage.imageWithSize_flipped_drawingHandler_((w, IMAGE_H), False, handler)
