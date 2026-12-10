"""The record pill: a small menu-bar control left of the cat.

It is always there. Idle it shows flat bars and a solid button in the cat's
white with a dark dot; a click starts recording. Recording it shows red bars
that move with the sound and a red button with a white stop square; a click
stops. Red only ever means recording. When a meeting starts and nothing is
recording, the dot gently grows and shrinks for a few seconds (a nudge) and
the cat glances at it.

The changes move:
- your click starts it: the knob pops red and the dots turn red one by one,
  from the knob outward, then rise with your voice
- a call starts it: red rises inside the knob while a thin ring goes round
  once, then the bars come alive, so you can tell Snoopy started it
- while recording the knob swells a little and glows when it hears you
- stop: the bars sink back to dots, the knob turns mint and a check draws
  itself, then it fades back to idle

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
POP_S = 0.5           # your click: the knob pops and the dots wake
FILL_S = 0.9          # a call: red rises in the knob while the ring goes round
CHECK_S = 0.9         # stop: the check shows this long...
FADE_S = 0.35         # ...then the knob fades back to idle
STOPPING_S = CHECK_S + FADE_S
SWELL = 0.13          # how much bigger the knob gets at full voice

# Geometry in points. The pill fills most of the menu bar so it reads at a
# glance, and sits 1.5 pt low so its middle lines up with the cat's.
IMAGE_H = 24.0
PILL_Y = 0.5          # from the image bottom
PILL_H = 20.0
PAD_L, PAD_R, GAP = 6.0, 2.5, 4.5
BARS, BAR_W, BAR_PITCH = 5, 2.2, 4.0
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


def ease(t: float) -> float:
    """0 → 1, fast then gentle; clamped."""
    t = min(1.0, max(0.0, t))
    return 1 - (1 - t) ** 3


def spring(t: float) -> float:
    """0 → 1 with a small overshoot, like a press that bounces back."""
    if t <= 0:
        return 0.0
    if t >= 1:
        return 1.0
    return 1 - math.exp(-6 * t) * math.cos(9 * t)


def breath(t: float) -> float:
    """0 → 1 → 0 once per BREATH_S, smooth at both ends."""
    return (1 - math.cos(2 * math.pi * (t % BREATH_S) / BREATH_S)) / 2


@dataclass(frozen=True)
class Look:
    """Everything `render` needs, and the cache key for the menu-bar image."""
    state: str
    bars: tuple[float, ...]
    dot: float = 0.0           # dot diameter, 0 when the button shows stop or check
    red: tuple[float, ...] = ()  # per bar, 0 = the menu bar's gray, 1 = red
    knob_red: float = 0.0      # how red the knob is
    knob_mint: float = 0.0     # how mint (after a stop)
    scale: float = 1.0         # knob size
    mark: str = "dot"          # "dot", "stop" or "check"
    check: float = 1.0         # how much of the check is drawn
    fill: float = -1.0         # red risen inside the knob (call start), -1 none
    ring: float = -1.0         # how far round the ring has gone, -1 none
    halo: float = 0.0          # glow around the knob while it hears you


def _r(x: float) -> float:
    return round(x, 3)


class RecPill:
    """What the pill shows, driven by clicks, nudges and the clock."""

    def __init__(self):
        self.state = IDLE
        self.since = 0.0
        self.levels: deque[float] = deque(maxlen=BARS)
        self.auto = False          # this recording was started by a call
        self.listen = 0.0          # smoothed loudness for the knob's swell
        self._last = (BAR_MIN,) * BARS  # bars when it stopped, to sink from

    def _go(self, state: str, now: float) -> None:
        self.state, self.since = state, now

    def click(self, now: float) -> str:
        """Start or stop. Returns 'start' or 'stop' so the caller can tell
        the recorder."""
        if self.state in (IDLE, NUDGE, STOPPING):
            self._start(now, auto=False)
            return "start"
        self._stop(now)
        return "stop"

    def _start(self, now: float, auto: bool) -> None:
        self.levels.clear()
        self.listen, self.auto = 0.0, auto
        self._go(RECORDING, now)

    def _stop(self, now: float) -> None:
        self._last = tuple(bar_heights(self.levels))
        self._go(STOPPING, now)

    def nudge(self, now: float) -> bool:
        """A meeting started. Only an idle pill nudges."""
        if self.state != IDLE:
            return False
        self._go(NUDGE, now)
        return True

    def recording_changed(self, on: bool, now: float) -> None:
        """The recorder started or stopped by itself (a call began or ended)."""
        if on and self.state != RECORDING:
            self._start(now, auto=True)
        elif not on and self.state == RECORDING:
            self._stop(now)

    def push_level(self, level: float) -> None:
        """Rise at once with a sound, fall back gently after it."""
        last = self.levels[-1] if self.levels else 0.0
        self.levels.append(max(level, last * FALL))
        self.listen += (self.levels[-1] - self.listen) * 0.25

    def tick(self, now: float) -> None:
        t = now - self.since
        if self.state == NUDGE and t >= NUDGE_S:
            self._go(IDLE, now)
        elif self.state == STOPPING and t >= STOPPING_S:
            self._go(IDLE, now)

    def animating(self) -> bool:
        return self.state != IDLE

    def moving(self, now: float) -> bool:
        """In a start or stop change, which wants more than 12 frames a second."""
        t = now - self.since
        if self.state == RECORDING:
            return t < (FILL_S + 0.25 if self.auto else POP_S)
        return self.state == STOPPING

    def look(self, now: float) -> Look:
        flat = (BAR_MIN,) * BARS
        t = now - self.since
        if self.state == RECORDING:
            return self._recording(t)
        if self.state == STOPPING:
            return self._stopping(t)
        if self.state == NUDGE:
            b = breath(t)
            d = DOT_D + (DOT_NUDGE_D - DOT_D) * b
            return Look(NUDGE, flat, _r(d))
        return Look(IDLE, flat, DOT_D)

    def _recording(self, t: float) -> Look:
        live = bar_heights(self.levels)
        swell = 1 + SWELL * self.listen
        halo = _r(self.listen)
        if self.auto and t < FILL_S:
            f = ease(t / FILL_S)
            return Look(RECORDING, (BAR_MIN,) * BARS, _r(DOT_D * (1 - f)), (0.0,) * BARS,
                        mark="stop" if f > 0.55 else "dot", fill=_r(f), ring=_r(t / FILL_S))
        if self.auto:
            k = ease((t - FILL_S) / 0.2)
            bars = tuple(_r(BAR_MIN + (h - BAR_MIN) * k) for h in live)
            return Look(RECORDING, bars, 0.0, (1.0,) * BARS, knob_red=1.0,
                        scale=_r(swell), mark="stop", halo=halo)
        # your click: pop, and the dots wake from the knob outward
        def wake(i, lag=0.0):
            return ease((t - 0.06 * (BARS - 1 - i) - lag) / (0.18 if not lag else 0.25))
        bars = tuple(_r(BAR_MIN + (h - BAR_MIN) * wake(i, 0.12)) for i, h in enumerate(live))
        red = tuple(_r(wake(i)) for i in range(BARS))
        pop = 0.82 + 0.18 * spring(t / POP_S)
        return Look(RECORDING, bars, _r(DOT_D) if t < 0.08 else 0.0, red,
                    knob_red=_r(ease(t / 0.15)), scale=_r(pop * swell),
                    mark="dot" if t < 0.08 else "stop", halo=halo)

    def _stopping(self, s: float) -> Look:
        sink = ease(s / 0.3)
        bars = tuple(_r(h + (BAR_MIN - h) * sink) for h in self._last)
        red = tuple(_r(1 - ease((s - 0.04 * i) / 0.2)) for i in range(BARS))
        if s < CHECK_S:
            m = ease(s / 0.12)
            press = 1 - 0.08 * math.sin(min(1.0, s / 0.25) * math.pi)
            return Look(STOPPING, bars, 0.0, red, knob_red=_r(1 - m), knob_mint=_r(m),
                        scale=_r(press), mark="check", check=_r(ease((s - 0.08) / 0.3)))
        k = ease((s - CHECK_S) / FADE_S)
        return Look(STOPPING, bars, _r(DOT_D * k), red, knob_mint=_r(1 - k), mark="dot")

def render(look: Look):
    """NSImage of the pill. Colors resolve when the menu bar draws it, so the
    gray parts follow a light or dark menu bar."""
    import AppKit

    w = pill_width()
    y0 = PILL_Y
    mid = y0 + PILL_H / 2
    oval = AppKit.NSBezierPath.bezierPathWithOvalInRect_

    def handler(_rect):
        srgb = AppKit.NSColorSpace.sRGBColorSpace()
        label = AppKit.NSColor.labelColor().colorUsingColorSpace_(srgb)
        red = AppKit.NSColor.systemRedColor().colorUsingColorSpace_(srgb)
        white = AppKit.NSColor.whiteColor()
        mint = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(159 / 255, 245 / 255, 208 / 255, 1)
        ink = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(29 / 255, 29 / 255, 32 / 255, 1)

        def mix(a, b, k):
            return a if k <= 0 else b if k >= 1 else a.blendedColorWithFraction_ofColor_(k, b)

        AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.18).setFill()
        AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((0, y0), (w, PILL_H)), PILL_H / 2, PILL_H / 2).fill()

        reds = look.red or ((1.0,) * BARS if look.state == RECORDING else (0.0,) * BARS)
        for i, h in enumerate(look.bars):
            mix(label, red, reds[i]).setFill()
            x = PAD_L + i * BAR_PITCH
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((x, mid - h / 2), (BAR_W, h)), BAR_W / 2, BAR_W / 2).fill()

        # A solid button: the cat's white when idle, red while recording,
        # mint for the moment after a stop. The mark on it is cut in the
        # opposite tone so it reads on either menu bar.
        cx, cy = w - PAD_R - BTN_D / 2, mid
        r = BTN_D / 2 * look.scale
        if look.halo > 0.01:  # a glow inside the pill, so it never gets cut off
            AppKit.NSGraphicsContext.saveGraphicsState()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((0, y0), (w, PILL_H)), PILL_H / 2, PILL_H / 2).addClip()
            red.colorWithAlphaComponent_(0.35 * look.halo).setFill()
            g = r + 1 + 2.4 * look.halo
            oval(((cx - g, cy - g), (2 * g, 2 * g))).fill()
            AppKit.NSGraphicsContext.restoreGraphicsState()
        mix(mix(label, red, look.knob_red), mint, look.knob_mint).setFill()
        knob = oval(((cx - r, cy - r), (2 * r, 2 * r)))
        knob.fill()
        if look.fill >= 0:  # a call started it: red rises inside the knob
            AppKit.NSGraphicsContext.saveGraphicsState()
            knob.addClip()
            red.setFill()
            AppKit.NSBezierPath.fillRect_(((cx - r, cy - r), (2 * r, 2 * r * look.fill)))
            AppKit.NSGraphicsContext.restoreGraphicsState()
        if 0 <= look.ring < 1:
            red.setStroke()
            ring = AppKit.NSBezierPath.bezierPath()
            ring.setLineWidth_(1.1)
            ring.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            ring.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                (cx, cy), r + 1.6, 90, 90 - 360 * look.ring, True)
            ring.stroke()

        if look.mark == "stop":
            white.setFill()
            q = STOP_SIDE * look.scale
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((cx - q / 2, cy - q / 2), (q, q)), 1.0, 1.0).fill()
        elif look.mark == "check":
            ink.setStroke()
            pts = ((cx - 3.2, cy), (cx - 1.0, cy - 2.2), (cx + 3.4, cy + 2.4))
            l1 = math.dist(pts[0], pts[1])
            l2 = math.dist(pts[1], pts[2])
            k = look.check * (l1 + l2)
            p = AppKit.NSBezierPath.bezierPath()
            p.setLineWidth_(1.6)
            p.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            p.setLineJoinStyle_(AppKit.NSLineJoinStyleRound)
            p.moveToPoint_(pts[0])
            if k <= l1:
                f = k / l1
                p.lineToPoint_((pts[0][0] + (pts[1][0] - pts[0][0]) * f,
                                pts[0][1] + (pts[1][1] - pts[0][1]) * f))
            else:
                f = (k - l1) / l2
                p.lineToPoint_(pts[1])
                p.lineToPoint_((pts[1][0] + (pts[2][0] - pts[1][0]) * f,
                                pts[1][1] + (pts[2][1] - pts[1][1]) * f))
            if k > 0:
                p.stroke()
        elif look.dot > 0:
            AppKit.NSColor.textBackgroundColor().setFill()
            d = look.dot
            oval(((cx - d / 2, cy - d / 2), (d, d))).fill()
        return True

    return AppKit.NSImage.imageWithSize_flipped_drawingHandler_((w, IMAGE_H), False, handler)
