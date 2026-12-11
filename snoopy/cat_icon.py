"""Peek cat: snoopy's vector icon, drawn for the menu bar and the panel.

The geometry is the 512x512 "Peek" design (see assets/snoopy-icon.svg): a
cream cat head peeking over a flat edge on a dark rounded tile. Animation is
split in two so it can be tested without AppKit:

  pose(state, t)        -> Pose   pure math: where the eyes/ears/head are
  render(pose, ...)     -> NSImage   draws a Pose with AppKit

States:
  idle   recording: blinks, ear twitch, an occasional glance
  peek   app launch: pops up from below the edge
  wake   resumed from paused: sleepy eyes slowly open
  shot   taking a screenshot: a big blink and a nod
  think  busy (Linus training or labelling screenshots): looks up, dots
  sleep  paused: eyes closed, breathing, z's between the ears
  alert  a collector is failing: hops, with a dot between the ears
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

IDLE, PEEK, WAKE, SHOT, THINK, SLEEP, ALERT = (
    "idle", "peek", "wake", "shot", "think", "sleep", "alert"
)
STATES = (IDLE, PEEK, WAKE, SHOT, THINK, SLEEP, ALERT)

PEEK_DURATION = 1.2  # seconds the pop-up takes before settling into idle
WAKE_DURATION = 0.6  # seconds to open the eyes after being paused

# Geometry, in the 512-unit design space (y grows downward, like the SVG).
_CLIP_BOTTOM = 408  # the edge the cat peeks over
_HEAD = (256, 470, 196)  # circle cx, cy, r
_EAR_L = ((104, 352), (130, 196), (222, 290))
_EAR_R = ((408, 352), (382, 196), (290, 290))
_EAR_STROKE = 18  # rounds the ear corners
_EYE_X = (220, 292)
_EYE_Y, _EYE_W, _EYE_H = 352, 32, 64

# Menu-bar crop of the design space (x, y, w, h): just the head, no tile.
MONO_VIEWBOX = (66, 110, 380, 316)

_INK = (0x1E / 255, 0x1D / 255, 0x1B / 255)
_CREAM = (0xF2 / 255, 0xEE / 255, 0xE3 / 255)
_BADGE = (0xE5 / 255, 0x67 / 255, 0x5A / 255)


@dataclass(frozen=True)
class Pose:
    head_dy: float = 0.0  # head offset below its resting place
    blink: float = 1.0  # eye height factor, 1 = open
    gaze_dx: float = 0.0
    gaze_dy: float = 0.0
    ear_l_rot: float = 0.0  # degrees, positive = clockwise on screen
    ear_scale: float = 1.0  # vertical ear stretch (perk)
    eyes_closed: bool = False  # sleeping: eyes drawn as arcs
    zs: tuple[tuple[float, float, float], ...] = ()  # (opacity, dx, dy) per "z"
    dots: tuple[float, ...] = ()  # vertical offset per thinking dot
    badge: float = 0.0  # badge scale, 0 = hidden

    def key(self) -> tuple:
        """Rounded identity, so callers can skip redrawing unchanged frames."""
        r = lambda v: round(v, 1)  # noqa: E731
        return (
            r(self.head_dy), round(self.blink, 2), r(self.gaze_dx), r(self.gaze_dy),
            r(self.ear_l_rot), round(self.ear_scale, 2), self.eyes_closed,
            tuple((round(o, 2), r(x), r(y)) for o, x, y in self.zs),
            tuple(r(d) for d in self.dots), round(self.badge, 2),
        )


# ── Pose math ────────────────────────────────────────────────────────────


def _smooth(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def _ease_out_back(x: float, s: float = 1.70158) -> float:
    x = min(max(x, 0.0), 1.0) - 1
    return x * x * ((s + 1) * x + s) + 1


def _pulse(p: float, start: float, peak: float, end: float) -> float:
    """0 outside [start, end], rising linearly to 1 at peak."""
    if p <= start or p >= end:
        return 0.0
    return (p - start) / (peak - start) if p < peak else (end - p) / (end - peak)


def _blink(t: float, period: float = 4.5) -> float:
    return 1.0 - 0.9 * _pulse((t % period) / period, 0.44, 0.46, 0.48)


def _ear_twitch(t: float, period: float = 6.0) -> float:
    return -12.0 * _pulse((t % period) / period, 0.80, 0.84, 0.88)


def _look(t: float, period: float = 5.0) -> float:
    """Glance left, then right, then back to centre."""
    p = (t % period) / period
    stops = ((0.0, 0), (0.2, 0), (0.3, -18), (0.5, -18), (0.6, 18), (0.8, 18), (0.9, 0), (1.0, 0))
    for (p0, v0), (p1, v1) in zip(stops, stops[1:]):
        if p <= p1:
            return v0 + (v1 - v0) * _smooth((p - p0) / (p1 - p0))
    return 0.0


IDLE_CYCLE_S = 30.0  # the idle cat's glances come round this often


def _idle(t: float) -> Pose:
    # Every 30 s, spend the first 5 glancing around; otherwise sit still.
    cycle = t % IDLE_CYCLE_S
    gaze = _look(cycle) if cycle < 5.0 else 0.0
    return Pose(blink=_blink(t), gaze_dx=gaze, ear_l_rot=_ear_twitch(t))


_GAZE_MAX = (18.0, 14.0)  # how far the pupils move, as in the scripted glance
_GAZE_STEP = 3.0          # gaze is rounded to this, so a moving mouse redraws rarely


def look_at(dx: float, dy: float) -> tuple[float, float]:
    """Gaze toward a point (dx, dy) screen points from the cat (y up), in
    design units, rounded to a few steps. Full tilt once the point is about
    two hundred points away; nearer points pull the eyes less."""
    dist = math.hypot(dx, dy)
    if dist < 1:
        return 0.0, 0.0
    reach = min(dist / 200.0, 1.0)
    gx = _GAZE_MAX[0] * reach * dx / dist
    gy = -_GAZE_MAX[1] * reach * dy / dist   # design space grows downward
    q = lambda v: round(v / _GAZE_STEP) * _GAZE_STEP  # noqa: E731
    return q(gx), q(gy)


def pose(state: str, t: float, reduce_motion: bool = False,
         gaze: tuple[float, float] | None = None) -> Pose:
    """Pose for `state`, `t` seconds after the state began. ``gaze`` (from
    look_at) makes an idle cat look there instead of its scripted glances."""
    if state == IDLE and gaze is not None and not reduce_motion:
        idle = _idle(t)
        return Pose(blink=idle.blink, gaze_dx=gaze[0], gaze_dy=gaze[1],
                    ear_l_rot=idle.ear_l_rot)
    if reduce_motion:
        return {
            SLEEP: Pose(eyes_closed=True),
            THINK: Pose(gaze_dy=-14, dots=(0.0, 0.0, 0.0)),
            ALERT: Pose(badge=1.0),
            SHOT: Pose(blink=1.15),
        }.get(state, Pose())

    if state == PEEK:
        if t < 1.0:
            return Pose(head_dy=240 * (1 - _ease_out_back(t)))
        return _idle(t - 1.0)

    if state == WAKE:
        # Resuming from paused: sleepy arcs, then the eyes slowly open.
        if t < 0.15:
            return Pose(eyes_closed=True)
        if t < WAKE_DURATION:
            return Pose(blink=0.1 + 0.9 * _smooth((t - 0.15) / (WAKE_DURATION - 0.15)))
        return _idle(t - WAKE_DURATION)

    if state == SLEEP:
        zs = []
        for i in range(2):
            local = t - i * 1.5
            if local < 0:
                zs.append((0.0, 0.0, 0.0))
                continue
            p = (local % 3.0) / 3.0
            opacity = p / 0.3 if p < 0.3 else (1 - p) / 0.7
            zs.append((opacity, 24 * p, -70 * p))
        breathe = 4 - 4 * math.cos(2 * math.pi * t / 3.0)
        return Pose(head_dy=breathe, eyes_closed=True, zs=tuple(zs))

    if state == THINK:
        dots = []
        for i in range(3):
            p = ((t - i * 0.15) % 1.2) / 1.2
            up = _smooth(p / 0.4) if p < 0.4 else 1 - _smooth((p - 0.4) / 0.6)
            dots.append(-16 * up)
        return Pose(blink=_blink(t), gaze_dy=-14, dots=tuple(dots))

    if state == SHOT:
        # A deliberate "shutter" blink every 3 s: squeeze shut with a small
        # nod, pop open a little wider, settle. Much bigger than idle blinks.
        p = (t % 3.0) / 3.0
        if p < 0.30:
            eyes = 1.0
        elif p < 0.34:
            eyes = 1 - 0.95 * _smooth((p - 0.30) / 0.04)
        elif p < 0.40:
            eyes = 0.05
        elif p < 0.46:
            eyes = 0.05 + 1.10 * _smooth((p - 0.40) / 0.06)
        elif p < 0.60:
            eyes = 1.15 - 0.15 * _smooth((p - 0.46) / 0.14)
        else:
            eyes = 1.0
        return Pose(blink=eyes, head_dy=10 * _pulse(p, 0.30, 0.37, 0.50))

    if state == ALERT:
        # Two quick hops, a squash on each landing, then a short rest.
        p = (t % 2.0) / 2.0
        hop, squash = 0.0, 1.0
        for start in (0.0, 0.28):
            x = (p - start) / 0.24
            if 0 <= x <= 1:
                hop = -44 * 4 * x * (1 - x)  # parabola, peaks mid-hop
            land = _pulse(p, start + 0.22, start + 0.26, start + 0.32)
            squash = min(squash, 1 - 0.12 * land)
        return Pose(blink=_blink(t), head_dy=hop, ear_scale=squash, badge=1.0)

    return _idle(t)


def is_animating(state: str, reduce_motion: bool = False) -> bool:
    """Whether frames change over time (so a redraw timer is worth running)."""
    return not reduce_motion


def idle_still_for(t: float, fps: float, reduce_motion: bool = False) -> float:
    """How long the idle cat, drawn at `fps`, keeps the frame it has at `t`:
    the seconds until the first frame that looks different. A clock can sleep
    that long and still draw exactly the frames it would have drawn.

    Blinks, ear twitches and glances all come round within one idle cycle,
    so it looks no further. A cat that doesn't move at all (reduce motion)
    gets one whole cycle."""
    key = pose(IDLE, t, reduce_motion).key()
    ticks = round(IDLE_CYCLE_S * fps)
    for k in range(1, ticks + 1):
        if pose(IDLE, t + k / fps, reduce_motion).key() != key:
            return k / fps
    return ticks / fps


# ── Rendering (AppKit) ───────────────────────────────────────────────────


def _color(rgb, alpha=1.0):
    import AppKit

    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, alpha)


def _ear_path(points, origin, rot, scale):
    import AppKit

    path = AppKit.NSBezierPath.bezierPath()
    path.moveToPoint_(points[0])
    for p in points[1:]:
        path.lineToPoint_(p)
    path.closePath()
    if rot or scale != 1.0:
        xf = AppKit.NSAffineTransform.transform()
        xf.translateXBy_yBy_(*origin)
        # The image context is flipped (y down), so a positive angle turns
        # clockwise on screen, matching CSS.
        xf.rotateByDegrees_(rot)
        xf.scaleXBy_yBy_(1.0, scale)
        xf.translateXBy_yBy_(-origin[0], -origin[1])
        path.transformUsingAffineTransform_(xf)
    return path


def _draw(p: Pose, mono: bool, tile: bool = True) -> None:
    import AppKit

    ctx = AppKit.NSGraphicsContext.currentContext()
    fg = _color((0, 0, 0)) if mono else _color(_CREAM)

    if not mono and tile:
        _color(_INK).set()
        AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ((16, 16), (480, 480)), 108, 108
        ).fill()

    ctx.saveGraphicsState()
    shift = AppKit.NSAffineTransform.transform()
    shift.translateXBy_yBy_(0, p.head_dy)
    if p.head_dy < 0:
        # Jumping up: the flat bottom edge leaves the ground with the head.
        shift.concat()
    AppKit.NSBezierPath.bezierPathWithRect_(((0, 0), (512, _CLIP_BOTTOM))).addClip()
    if p.head_dy >= 0:
        # Sinking (peek, breathing, nod): the head slides behind a fixed edge.
        shift.concat()

    fg.set()
    for pts, rot in ((_EAR_L, p.ear_l_rot), (_EAR_R, 0.0)):
        xs = [x for x, _ in pts]
        origin = ((min(xs) + max(xs)) / 2, max(y for _, y in pts))
        ear = _ear_path(pts, origin, rot, p.ear_scale)
        ear.setLineWidth_(_EAR_STROKE)
        ear.setLineJoinStyle_(AppKit.NSLineJoinStyleRound)
        ear.fill()
        ear.stroke()
    cx, cy, r = _HEAD
    AppKit.NSBezierPath.bezierPathWithOvalInRect_(((cx - r, cy - r), (2 * r, 2 * r))).fill()

    # Eyes: ink on the cream head, or punched out of the template silhouette.
    if mono:
        ctx.setCompositingOperation_(AppKit.NSCompositingOperationClear)
    _color(_INK).set()
    for ex in _EYE_X:
        x, y = ex + p.gaze_dx, _EYE_Y + p.gaze_dy
        if p.eyes_closed:
            arc = AppKit.NSBezierPath.bezierPath()
            arc.moveToPoint_((x - 22, y - 4))
            arc.curveToPoint_controlPoint1_controlPoint2_(
                (x + 22, y - 4), (x - 7.3, y + 8), (x + 7.3, y + 8)
            )
            arc.setLineWidth_(18 if mono else 10)
            arc.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            arc.stroke()
        else:
            h = max(_EYE_H * p.blink, 6.0)
            rad = min(_EYE_W, h) / 2
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                ((x - _EYE_W / 2, y - h / 2), (_EYE_W, h)), rad, rad
            ).fill()
    ctx.setCompositingOperation_(AppKit.NSCompositingOperationSourceOver)
    ctx.restoreGraphicsState()

    # Extras drawn over the tile, outside the clip.
    if p.zs:
        # z's rise from the dip between the ears, straight up with a slight sway.
        font = AppKit.NSFont.systemFontOfSize_weight_(
            72 if mono else 58, AppKit.NSFontWeightSemibold
        )
        for opacity, dx, dy in p.zs:
            if opacity <= 0.01:
                continue
            color = _color((0, 0, 0) if mono else _CREAM, opacity)
            attrs = {AppKit.NSFontAttributeName: font, AppKit.NSForegroundColorAttributeName: color}
            z = AppKit.NSString.stringWithString_("z")
            w = z.sizeWithAttributes_(attrs).width
            # drawAtPoint takes the top-left; the design gives the baseline.
            z.drawAtPoint_withAttributes_(
                (256 - w / 2 + 0.3 * dx, (250 if mono else 262) + dy - font.ascender()), attrs
            )
    if p.dots:
        fg.set()
        dot_y, dot_r = (150, 16) if mono else (132, 11)
        for x, dy in zip((216, 256, 296), p.dots):
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(
                ((x - dot_r, dot_y + dy - dot_r), (2 * dot_r, 2 * dot_r))
            ).fill()
    if p.badge > 0:
        (fg if mono else _color(_BADGE)).set()
        bx, by, br = (256, 200, 26) if mono else (256, 226, 26)  # between the ears
        by += p.head_dy  # rides along when the head hops
        br *= p.badge
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(((bx - br, by - br), (2 * br, 2 * br))).fill()


def render(p: Pose, *, mono: bool, height: float, tile: bool = True):
    """NSImage of the cat. mono=True gives a menu-bar template image;
    tile=False gives the cream cat alone, cropped like the menu-bar one."""
    import AppKit

    vx, vy, vw, vh = MONO_VIEWBOX if mono or not tile else (0, 0, 512, 512)
    scale = height / vh
    size = (vw * scale, height)

    def handler(_rect):
        xf = AppKit.NSAffineTransform.transform()
        xf.scaleBy_(scale)
        xf.translateXBy_yBy_(-vx, -vy)
        xf.concat()
        _draw(p, mono, tile)
        return True

    img = AppKit.NSImage.imageWithSize_flipped_drawingHandler_(size, True, handler)
    img.setTemplate_(mono)
    return img


def render_knob(p: Pose, diameter: float):
    """NSImage of the cat filling a round switch knob: the cream head on ink,
    cropped close, with cream below the edge it peeks over so the face runs
    to the bottom of the circle."""
    import AppKit

    span = 400  # design units across the knob, centred under the head
    scale = diameter / span

    def handler(_rect):
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(((0, 0), (diameter, diameter))).addClip()
        xf = AppKit.NSAffineTransform.transform()
        xf.scaleBy_(scale)
        xf.translateXBy_yBy_(span / 2 - 256, span / 2 - 286)
        xf.concat()
        _color(_INK).set()
        AppKit.NSRectFill(((0, 0), (512, 512)))
        # The whole cat moves, cream below included, so sinking slides it out
        # through the bottom of the circle and jumping lifts it in one piece.
        xf2 = AppKit.NSAffineTransform.transform()
        xf2.translateXBy_yBy_(0, p.head_dy)
        xf2.concat()
        # Cream under the head and again over its cut edge, so no ink shows
        # through where the two soft edges share a pixel.
        base = ((0, _CLIP_BOTTOM - 2), (512, 512))
        _color(_CREAM).set()
        AppKit.NSRectFill(((0, _CLIP_BOTTOM - 24), (512, 512)))  # hidden by the head
        _draw(replace(p, head_dy=0.0), mono=False, tile=False)
        _color(_CREAM).set()
        AppKit.NSRectFill(base)
        return True

    return AppKit.NSImage.imageWithSize_flipped_drawingHandler_(
        (diameter, diameter), True, handler)
