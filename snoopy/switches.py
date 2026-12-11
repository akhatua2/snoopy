"""The panel's switches.

Snoopy's switch sits on the Today line: a glass track holding what Snoopy can
see (the screen, and the camera once it's allowed) and a round knob that is
the cat itself. Tap a sense to mute it; tap the cat to turn Snoopy off, and it
falls asleep while the senses fold away. The knob springs across; the cat
wakes when switched back on. ChoiceToggle is the setup checklist's pill.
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
DROWSE_S = 0.7    # the cat shutting its eyes and sinking, when Snoopy turns off
POP_S = 0.6       # and peeking back up, when it turns on
ASLEEP_DY = 175.0  # how far it sinks: only its ear tips show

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
    """The knob cat, `t` seconds after Snoopy was turned on or off. Off, it
    shuts its eyes and sinks down to its ear tips; on, it peeks back up."""
    if on:
        if t >= POP_S:
            return cat_icon.pose(cat_icon.IDLE, t - POP_S)
        k = t / POP_S
        return cat_icon.Pose(head_dy=ASLEEP_DY * (1 - cat_icon._ease_out_back(k)),
                             blink=min(1.0, 0.1 + 1.5 * k), eyes_closed=k < 0.25)
    if t < DROWSE_S:
        k = smooth(t / DROWSE_S)
        return cat_icon.Pose(head_dy=ASLEEP_DY * k, eyes_closed=k > 0.3, blink=1 - k)
    # Asleep below the edge, breathing; its z's are too small to read here.
    p = cat_icon.pose(cat_icon.SLEEP, t - DROWSE_S)
    return replace(p, head_dy=ASLEEP_DY + p.head_dy, zs=())


def _rgb(c, a=1.0):
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(c[0] / 255, c[1] / 255, c[2] / 255, a)


def _fill_round(x, y, w, h, r, color):
    color.set()
    AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(((x, y), (w, h)), r, r).fill()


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


DUCK = 95.0       # head_dy of the menu-bar cat down to its ear tips: not looking
DUCK_S = 0.45     # ducking down, or popping back up
BUTTON_DUCK = 82.0  # the same in the cat's round button, where a bit more head reads
_MUTE = (0xE5, 0x67, 0x5A)  # a muted sense's red, like a call's muted mic


def duck_pose(base: cat_icon.Pose, ducked: bool, t: float, depth: float = DUCK) -> cat_icon.Pose:
    """`base` lowered to its ear tips while not looking, `t` seconds after it
    ducked or came back up; it pops up with the same overshoot as its peek."""
    k = min(1.0, max(0.0, t / DUCK_S))
    if ducked:
        dy = depth * ease(k)
    else:
        dy = depth * (1 - cat_icon._ease_out_back(k)) if k < 1 else 0.0
    return replace(base, head_dy=base.head_dy + dy)


def sense_glyph(kind: str, cx: float, cy: float, muted: float, alpha: float) -> None:
    """The screen or camera, drawn in cream lines on the glass track; `muted`
    from 0 to 1 draws the line through it."""
    cream = _rgb(_CREAM, alpha)
    xf = AppKit.NSAffineTransform.transform()
    xf.translateXBy_yBy_(cx, cy)
    xf.concat()
    cream.set()
    if kind == "screen":
        body = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((-5.6, -4.4), (11.2, 7.6)), 1.6, 1.6)
        body.setLineWidth_(1.4)
        body.stroke()
        _fill_round(-0.7, 3.2, 1.4, 2.0, 0.3, cream)
        _fill_round(-3.0, 4.9, 6.0, 1.3, 0.65, cream)
    else:
        body = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((-5.6, -2.8), (11.2, 7.2)), 1.8, 1.8)
        body.setLineWidth_(1.4)
        body.stroke()
        _fill_round(-2.2, -4.6, 4.4, 2.2, 0.9, cream)
        lens = AppKit.NSBezierPath.bezierPathWithOvalInRect_(((-2.1, -0.9), (4.2, 4.2)))
        lens.setLineWidth_(1.3)
        lens.stroke()
    if muted > 0.01:
        line = AppKit.NSBezierPath.bezierPath()
        line.moveToPoint_((-6.5, -6))
        line.lineToPoint_((-6.5 + 13 * muted, -6 + 12 * muted))
        line.setLineCapStyle_(AppKit.NSLineCapStyleRound)
        ctx = AppKit.NSGraphicsContext.currentContext()
        ctx.setCompositingOperation_(AppKit.NSCompositingOperationDestinationOut)
        line.setLineWidth_(3.6)  # a gap either side, cut from the icon alone
        line.stroke()
        ctx.setCompositingOperation_(AppKit.NSCompositingOperationSourceOver)
        cream.set()
        line.setLineWidth_(1.3)
        line.stroke()
    xf.invert()
    xf.concat()


def buttons_width(n: int) -> float:
    """How wide `n` of SenseButtons' round buttons are, side by side."""
    return n * 2 * SenseButtons.R_BTN + (n - 1) * SenseButtons.GAP


class SenseButtons(AppKit.NSView):
    """Snoopy's controls on the Today line, like a call's mute buttons: the
    cat (Snoopy itself), the screen, and the camera once it's allowed. A
    muted sense turns red with a line through it. Off, the cat sleeps and
    the other two dim; any tap wakes it. The cat is alive while the panel is
    open: it follows the mouse, glances at the button you tap, flicks an ear
    when something is muted, and sinks to its ear tips while screenshots are."""

    R_BTN, GAP, BH = 13.0, 8.0, 26.0
    GLANCE_S = 1.4   # how long the cat looks at the button you tapped
    FLICK_S = 0.5    # its ear flick when a sense is muted

    def initWithOrigin_(self, origin):
        self = objc.super(SenseButtons, self).initWithFrame_((origin, (buttons_width(3), self.BH)))
        if self is None:
            return None
        self.on = True
        self.senses = {"screen": True, "camera": True}
        self.camera_allowed = True
        self.changed = -99.0
        self.muted_at = {"screen": -99.0, "camera": -99.0}
        self.glance: tuple[float, float] = (0.0, -99.0)   # (dx to the button, when)
        self.flick_at = -99.0
        self.on_master = None
        self.on_sense = None
        self._fast = None
        self.setFrameSize_((self.width(), self.BH))
        self._tips()
        return self

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, _event):
        return True

    @objc.python_method
    def kinds(self) -> tuple[str, ...]:
        return ("screen", "camera") if self.camera_allowed else ("screen",)

    @objc.python_method
    def width(self) -> float:
        return buttons_width(1 + len(self.kinds()))

    @objc.python_method
    def centre(self, i: int) -> float:
        """The x of button `i`: 0 is the cat, then the senses."""
        return self.R_BTN + i * (2 * self.R_BTN + self.GAP)

    @objc.python_method
    def set_state(self, on: bool, screen: bool, camera: bool, camera_allowed: bool,
                  animate: bool = True):
        now = time.monotonic() if animate else -99.0
        moved = False
        if on != self.on:
            self.on, self.changed, moved = on, now, True
        for i, (k, v) in enumerate((("screen", screen), ("camera", camera))):
            if v != self.senses[k]:
                self.senses[k], self.muted_at[k], moved = v, now, True
                if animate and on:
                    self.glance = (self.centre(i + 1) - self.centre(0), now)
                    if not v:
                        self.flick_at = now
        if camera_allowed != self.camera_allowed:
            self.camera_allowed = camera_allowed
            self.setFrameSize_((self.width(), self.BH))
            self._tips()
        self.setNeedsDisplay_(True)
        if moved and animate and self._fast is None:
            every = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_
            self._fast = every(1.0 / 60, self, "frame:", None, True)

    def frame_(self, timer):
        self.setNeedsDisplay_(True)
        last = max(self.changed, *self.muted_at.values())
        if time.monotonic() - last > SLIDE_S:
            timer.invalidate()
            self._fast = None

    @objc.python_method
    def zone(self, x: float) -> str:
        """What a tap at `x` lands on; while Snoopy is off, any tap is the cat."""
        if not self.on:
            return "snoopy"
        i = min(range(1 + len(self.kinds())), key=lambda j: abs(self.centre(j) - x))
        return "snoopy" if i == 0 else self.kinds()[i - 1]

    @objc.python_method
    def _tips(self):
        self.removeAllToolTips()
        for i in range(1 + len(self.kinds())):
            x = self.centre(i) - self.R_BTN - self.GAP / 2
            self.addToolTipRect_owner_userData_(((x, 0), (2 * self.R_BTN + self.GAP, self.BH)),
                                                self, i)

    def view_stringForToolTip_point_userData_(self, _view, _tag, point, _data):
        z = self.zone(point.x)
        return {"snoopy": "Snoopy", "screen": "Screenshots", "camera": "Camera"}[z]

    def resetCursorRects(self):
        self.addCursorRect_cursor_(self.bounds(), AppKit.NSCursor.pointingHandCursor())

    def mouseDown_(self, event):
        z = self.zone(self.convertPoint_fromView_(event.locationInWindow(), None).x)
        if z == "snoopy":
            if self.on_master:
                self.on_master(not self.on)
        elif self.on_sense:
            self.on_sense(z, not self.senses[z])

    @objc.python_method
    def _cat_pose(self, now: float) -> cat_icon.Pose:
        """Asleep when off; awake, it looks at the button you just tapped,
        else at the mouse, flicks an ear when something is muted, and sinks
        to its ear tips while screenshots are muted."""
        t = now - self.changed
        if not self.on or t < POP_S:
            return cat_pose(self.on, t)
        dx, at = self.glance
        if now - at < self.GLANCE_S:
            gaze = cat_icon.look_at(dx * 8, 0)   # a short hop reads as a full glance
        else:
            win = self.window()
            gaze = None
            if win is not None:
                mouse = AppKit.NSEvent.mouseLocation()
                c = win.convertRectToScreen_(self.convertRect_toView_(
                    ((self.centre(0), self.BH / 2), (0, 0)), None)).origin
                gaze = cat_icon.look_at(mouse.x - c.x, mouse.y - c.y)
        p = cat_icon.pose(cat_icon.IDLE, t, gaze=gaze)
        f = (now - self.flick_at) / self.FLICK_S
        if 0 <= f < 1:
            p = replace(p, ear_l_rot=-28 * math.sin(math.pi * f))
        # No screenshots: down to its ear tips, like the cat in the menu bar.
        ducked = not self.senses["screen"]
        since = now - self.muted_at["screen"]
        if ducked or since < DUCK_S:
            p = duck_pose(p, ducked, since, BUTTON_DUCK)
        return p

    def drawRect_(self, _rect):
        now = time.monotonic()
        lit = ease((now - self.changed) / FADE_S)
        lit = lit if self.on else 1 - lit
        cy, r = self.BH / 2, self.R_BTN
        # The cat.
        cx = self.centre(0)
        _fill_round(cx - r, cy - r, 2 * r, 2 * r, r, _rgb((255, 255, 255), 0.07 + 0.07 * lit))
        image = cat_icon.render_knob(self._cat_pose(now), 2 * (r - 3))
        image.drawInRect_fromRect_operation_fraction_respectFlipped_hints_(
            ((cx - r + 3, cy - r + 3), (2 * r - 6, 2 * r - 6)), AppKit.NSZeroRect,
            AppKit.NSCompositingOperationSourceOver, 0.55 + 0.45 * lit, True, None)
        # The senses: glass when on, red with a line when muted, dim while off.
        for i, k in enumerate(self.kinds()):
            cx = self.centre(i + 1)
            m = ease((now - self.muted_at[k]) / FADE_S)
            muted = (m if not self.senses[k] else 1 - m) * lit
            glass = _rgb((255, 255, 255), 0.05 + 0.09 * lit)
            _fill_round(cx - r, cy - r, 2 * r, 2 * r, r, glass)
            if muted > 0.01:
                _fill_round(cx - r, cy - r, 2 * r, 2 * r, r, _rgb(_MUTE, 0.95 * muted))
            line = 0.0 if self.senses[k] else 1.0
            if self.on and self.senses[k] != (m >= 1):
                line = muted
            sense_glyph(k, cx, cy, line, 0.25 + 0.7 * lit + 0.05 * muted)
