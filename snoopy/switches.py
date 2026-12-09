"""The two switches on the panel's Today line: Snoopy and the camera.

Each is a 40 x 24 track with a round knob that springs across. Snoopy's knob
is the cat itself: it falls asleep when switched off and wakes when switched
on. The camera's knob shows a camera that gets a line drawn through it when
off. On is a white track; off is a faint one with the knob dimmed.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace

import AppKit
import objc

from snoopy import cat_icon

W, H = 40.0, 24.0
R = 10.0          # knob radius
SLIDE_S = 0.55    # the knob's spring across
FADE_S = 0.3      # the track's colour change
DROWSE_S = 1.1    # the cat's eyes closing, before it sleeps

_OFF = (235, 235, 245, 0.13)
_ON = (242, 238, 227, 0.92)   # the cat's cream
_INK = (0x1E, 0x1D, 0x1B)
_CREAM = (0xF2, 0xEE, 0xE3)


def spring(x: float) -> float:
    """0 to 1 with a small overshoot, the knob's slide."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    return 1 - math.exp(-7 * x) * math.cos(10 * x)


def ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return 1 - (1 - x) ** 3


def smooth(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def cat_pose(on: bool, t: float) -> cat_icon.Pose:
    """The knob cat, `t` seconds after the switch was turned on or off."""
    if on:
        return cat_icon.pose(cat_icon.WAKE, t)
    if t < DROWSE_S:
        k = smooth(t / DROWSE_S)
        return cat_icon.Pose(blink=1 - 0.9 * k) if k < 0.9 else cat_icon.Pose(eyes_closed=True)
    # Asleep and breathing; its z's are too small to read in a knob.
    return replace(cat_icon.pose(cat_icon.SLEEP, t - DROWSE_S), zs=())


def _rgb(c, a=1.0):
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(c[0] / 255, c[1] / 255, c[2] / 255, a)


def _fill_round(x, y, w, h, r, color):
    color.set()
    AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(((x, y), (w, h)), r, r).fill()


def camera_knob(off: float):
    """NSImage of the camera knob; `off` from 0 to 1 draws the line through it."""
    d = 2 * R

    def handler(_rect):
        xf = AppKit.NSAffineTransform.transform()
        xf.translateXBy_yBy_(R, R)
        xf.concat()
        _rgb(_INK).set()
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(((-R, -R), (d, d))).fill()
        cream, ink = _rgb(_CREAM), _rgb(_INK)
        _fill_round(-5.6, -3.2, 11.2, 7.6, 1.8, cream)    # body
        _fill_round(-2.2, -4.8, 4.4, 2.4, 0.9, cream)     # the bump on top
        _fill_round(-2.3, -1.7, 4.6, 4.6, 2.3, ink)       # lens
        _fill_round(-1.2, -0.6, 2.4, 2.4, 1.2, cream)
        if off > 0.01:
            line = AppKit.NSBezierPath.bezierPath()
            line.moveToPoint_((-6, -5.5))
            line.lineToPoint_((-6 + 12 * off, -5.5 + 11.5 * off))
            line.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            for color, width in ((ink, 3.0), (cream, 1.3)):
                color.set()
                line.setLineWidth_(width)
                line.stroke()
        return True

    return AppKit.NSImage.imageWithSize_flipped_drawingHandler_((d, d), True, handler)


class KnobSwitch(AppKit.NSView):
    """An on/off switch whose knob is drawn by `knob(on, t, off)`: `t` is the
    seconds since it last changed and `off` how far it has faded to off."""

    def initWithOrigin_knob_tip_(self, origin, knob, tip):
        self = objc.super(KnobSwitch, self).initWithFrame_((origin, (W, H)))
        if self is None:
            return None
        self.knob = knob
        self.on = True
        self.enabled = True
        self.changed = -99.0
        self.on_click = None
        self._fast = None
        self.setToolTip_(tip)
        return self

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, _event):
        return True

    @objc.python_method
    def set_on(self, on: bool, animate: bool = True):
        if on == self.on:
            return
        self.on = on
        self.changed = time.monotonic() if animate else -99.0
        self.setNeedsDisplay_(True)
        if animate and self._fast is None:
            # The slide is faster than the panel's 12 fps clock, so it gets
            # its own 60 fps timer until it settles.
            every = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_
            self._fast = every(1.0 / 60, self, "frame:", None, True)

    @objc.python_method
    def set_enabled(self, enabled: bool):
        if enabled != self.enabled:
            self.enabled = enabled
            self.window() and self.window().invalidateCursorRectsForView_(self)

    def frame_(self, timer):
        self.setNeedsDisplay_(True)
        if time.monotonic() - self.changed > SLIDE_S:
            timer.invalidate()
            self._fast = None

    def resetCursorRects(self):
        if self.enabled:
            self.addCursorRect_cursor_(self.bounds(), AppKit.NSCursor.pointingHandCursor())

    def mouseDown_(self, _event):
        if self.enabled and self.on_click:
            self.on_click(not self.on)

    def drawRect_(self, _rect):
        t = time.monotonic() - self.changed
        slide, fade = spring(t / SLIDE_S), ease(t / FADE_S)
        pos = slide if self.on else 1 - slide
        lit = fade if self.on else 1 - fade
        # Track: faint grey off, cream-white on.
        c = [a + (b - a) * lit for a, b in zip(_OFF, _ON)]
        _fill_round(0, 0, W, H, H / 2, _rgb(c[:3], c[3]))
        # Knob, with its shadow, dimmed as a whole when off.
        cx = 2 + R + (W - 4 - 2 * R) * pos
        image = self.knob(self.on, t, 1 - lit)
        AppKit.NSGraphicsContext.saveGraphicsState()
        shadow = AppKit.NSShadow.alloc().init()
        shadow.setShadowColor_(AppKit.NSColor.colorWithWhite_alpha_(0, 0.35))
        shadow.setShadowBlurRadius_(3)
        shadow.setShadowOffset_((0, -1))
        shadow.set()
        image.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
            ((cx - R, H / 2 - R), (2 * R, 2 * R)), AppKit.NSZeroRect,
            AppKit.NSCompositingOperationSourceOver, 0.5 + 0.5 * lit, True, None)
        AppKit.NSGraphicsContext.restoreGraphicsState()


def snoopy_switch(origin) -> KnobSwitch:
    return KnobSwitch.alloc().initWithOrigin_knob_tip_(
        origin, lambda on, t, _off: cat_icon.render_knob(cat_pose(on, t), 2 * R), "Snoopy")


def camera_switch(origin) -> KnobSwitch:
    return KnobSwitch.alloc().initWithOrigin_knob_tip_(
        origin, lambda _on, _t, off: camera_knob(off), "Camera")


class ChoiceToggle(AppKit.NSView):
    """A pill of labels with a cream knob that springs to the one picked.
    Nothing is picked at first; the knob fades in on the first pick."""

    SEG_W, H = 76.0, 22.0

    def initWithOrigin_labels_(self, origin, labels):
        size = (2 + self.SEG_W * len(labels) + 2, self.H)
        self = objc.super(ChoiceToggle, self).initWithFrame_((origin, size))
        if self is None:
            return None
        self.labels = list(labels)
        self.pick: int | None = None
        self.came_from = 0.0
        self.changed = -99.0
        self.on_pick = None
        self._fast = None
        return self

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, _event):
        return True

    @objc.python_method
    def _at(self) -> float:
        """Where the knob is now, in segments."""
        if self.pick is None:
            return 0.0
        k = spring((time.monotonic() - self.changed) / SLIDE_S)
        return self.came_from + (self.pick - self.came_from) * k

    @objc.python_method
    def set_pick(self, i: int | None, animate: bool = True):
        if i == self.pick:
            return
        self.came_from = self._at() if self.pick is not None else (i or 0)
        self.pick = i
        self.changed = time.monotonic() if animate else -99.0
        self.setNeedsDisplay_(True)
        if animate and self._fast is None:
            every = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_
            self._fast = every(1.0 / 60, self, "frame:", None, True)

    def frame_(self, timer):
        self.setNeedsDisplay_(True)
        if time.monotonic() - self.changed > SLIDE_S:
            timer.invalidate()
            self._fast = None

    def resetCursorRects(self):
        self.addCursorRect_cursor_(self.bounds(), AppKit.NSCursor.pointingHandCursor())

    def mouseDown_(self, event):
        x = self.convertPoint_fromView_(event.locationInWindow(), None).x
        i = int(min(len(self.labels) - 1, max(0, (x - 2) // self.SEG_W)))
        self.set_pick(i)
        if self.on_pick:
            self.on_pick(i)

    def drawRect_(self, _rect):
        w, h = self.bounds().size
        _fill_round(0, 0, w, h, h / 2, AppKit.NSColor.colorWithWhite_alpha_(1, 0.08))
        if self.pick is not None:
            appear = ease((time.monotonic() - self.changed) / FADE_S) \
                if self.came_from == self.pick else 1.0
            x = 2 + self._at() * self.SEG_W
            AppKit.NSGraphicsContext.saveGraphicsState()
            shadow = AppKit.NSShadow.alloc().init()
            shadow.setShadowColor_(AppKit.NSColor.colorWithWhite_alpha_(0, 0.35 * appear))
            shadow.setShadowBlurRadius_(2)
            shadow.setShadowOffset_((0, -1))
            shadow.set()
            _fill_round(x, 2, self.SEG_W, h - 4, (h - 4) / 2, _rgb(_CREAM, appear))
            AppKit.NSGraphicsContext.restoreGraphicsState()
        for i, label in enumerate(self.labels):
            on = i == self.pick
            font = AppKit.NSFont.systemFontOfSize_weight_(
                11, AppKit.NSFontWeightMedium if on else AppKit.NSFontWeightRegular)
            colour = _rgb(_INK) if on else AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                235 / 255, 235 / 255, 245 / 255, 0.62)
            text = AppKit.NSAttributedString.alloc().initWithString_attributes_(
                label, {AppKit.NSFontAttributeName: font,
                        AppKit.NSForegroundColorAttributeName: colour})
            tw, th = text.size()
            text.drawAtPoint_((2 + i * self.SEG_W + (self.SEG_W - tw) / 2, (h - th) / 2))
