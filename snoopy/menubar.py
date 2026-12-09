"""snoopy menu bar: the Peek cat icon plus a compact status panel.

Menu-bar icon: a template image of the cat (adapts to light/dark menu bars)
whose animation reflects state: recording, starting, thinking (Linus
training), paused, or needs attention (a collector is erroring or a helper
binary is missing).

Panel: recording toggle, any issue that needs fixing, the Today timeline,
journal, quit. The timeline is the day as a few rows (see
snoopy.understand.day): oldest at the top, the one you're in now at the
bottom, each with its apps, a screenshot when there is one, and a dash per
hour of today lit by how long you spent on it. It scrolls, with older rows
fading out under the top edge. The panel borrows the app icon's aurora
palette, muted.
"""

import functools
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import AppKit
import objc
from Foundation import NSNotificationCenter, NSObject, NSTimer
from PyObjCTools import AppHelper

from snoopy import audio, calls, cat_icon, rec_pill, switches
from snoopy.collectors import permissions
from snoopy.collectors.camera import camera_on, set_camera_on

# Layer colours go through NSColor.CGColor(), which PyObjC hands back as an
# opaque pointer; it works, but warns on every call.
warnings.filterwarnings("ignore", category=objc.ObjCPointerWarning)

_USER_NAME = os.environ.get("SNOOPY_USER_NAME") or os.environ.get("USER") or "you"

_PLIST_LABEL = "com.snoopy.daemon"
_PLIST_DST = Path.home() / "Library/LaunchAgents" / f"{_PLIST_LABEL}.plist"

_W = 340
_PAD = 14
_RADIUS = 14.0
_FPS = 12
_FOLLOW_S = 4.0  # the cat watches the mouse this long after it stops
_STATS_INTERVAL = 30.0  # refresh while the panel is open
_ALERT_INTERVAL = 300.0  # background check that drives the "needs attention" cat

# Timeline geometry (points).
_TIME_W = 38          # right-aligned time column
_TEXT_X = _TIME_W + 12
_THUMB = (52, 33)     # every screenshot the same size, two headline lines tall
_ICON = 18
_ICON_STEP = 12       # overlapping app icons
_ROW_GAP = 12
_BARLESS_GAP = 16      # space under a row without an hour bar
_BAR_MIN_TOTAL = 30    # minutes on a row before it gets an hour bar anyway
_MAX_LINES = 3        # a longer headline ends in "…"
_TIMELINE_MAX = 290   # taller than this, it scrolls (about three rows and a bit)
_FADE = 28            # older rows fade out under the top edge
_FULL_DASH_MIN = 45   # an hour's dash is fully lit at this many minutes
_FONT_DESIGN = "rounded"  # "" (SF Pro), "rounded" or "serif" for the headlines and "Today"


@functools.lru_cache(maxsize=64)
def _font(size, weight=0.0):
    font = AppKit.NSFont.systemFontOfSize_weight_(size, weight)
    design = {"rounded": AppKit.NSFontDescriptorSystemDesignRounded,
              "serif": AppKit.NSFontDescriptorSystemDesignSerif}.get(_FONT_DESIGN)
    if design:
        desc = font.fontDescriptor().fontDescriptorWithDesign_(design)
        if desc is not None:
            font = AppKit.NSFont.fontWithDescriptor_size_(desc, size) or font
    return font

# Tables with a `timestamp` column that are bookkeeping, not captured activity.
_NOT_EVENTS = {"collector_state", "daemon_health", "oura_daily", "calendar_events"}


# ── Data ─────────────────────────────────────────────────────────────────


@dataclass
class Stats:
    events_today: int | None = None
    collectors_ok: int | None = None
    collectors_total: int | None = None
    db_bytes: int | None = None
    problems: tuple[str, ...] = ()  # names of failing collectors / missing helpers
    issue: tuple[str, str, str] | None = None  # (title, detail, fix URL or "")
    rows: list["TimelineRow"] = field(default_factory=list)
    rows_ok: bool = False  # False when the rows couldn't be read (keep the old ones)
    earlier: list[int] = field(default_factory=list)  # days back that have rows, nearest first


@dataclass
class TimelineRow:
    time: str                 # "9:18", or "now"
    headline: str
    apps: list[str]
    minutes: list[float]      # minutes on it in each hour of today
    frame: str | None         # screenshot path
    thumb: object = None      # NSImage, made off the main thread
    back: object = None       # a second screenshot, shown as a card behind
    now: bool = False

    def key(self):
        return (self.time, self.headline, tuple(self.apps),
                tuple(round(m) for m in self.minutes), self.frame, self.back is not None,
                self.now)


_thumbs: dict[str, object] = {}


def _thumbnail(path: str | None):
    """A small NSImage of a screenshot, cached; None if it's gone."""
    if not path:
        return None
    if path in _thumbs:
        return _thumbs[path]
    from Quartz import (
        CGImageGetHeight,
        CGImageGetWidth,
        CGImageSourceCreateThumbnailAtIndex,
        CGImageSourceCreateWithURL,
        kCGImageSourceCreateThumbnailFromImageAlways,
        kCGImageSourceCreateThumbnailWithTransform,
        kCGImageSourceThumbnailMaxPixelSize,
    )

    img = None
    src = CGImageSourceCreateWithURL(AppKit.NSURL.fileURLWithPath_(path), None)
    if src is not None:
        cg = CGImageSourceCreateThumbnailAtIndex(src, 0, {
            kCGImageSourceCreateThumbnailFromImageAlways: True,
            kCGImageSourceCreateThumbnailWithTransform: True,
            kCGImageSourceThumbnailMaxPixelSize: 240,
        })
        if cg is not None:
            img = AppKit.NSImage.alloc().initWithCGImage_size_(
                cg, (CGImageGetWidth(cg), CGImageGetHeight(cg)))
    if len(_thumbs) > 64:
        _thumbs.clear()
    _thumbs[path] = img
    return img


def gather_rows(conn: sqlite3.Connection, now: float, day_offset: int = 0) -> list[TimelineRow]:
    """A day's timeline rows, by when you were last on each (the hour bar
    shows when it began); today's has the one you're in now last."""
    from snoopy.understand import day

    d = (datetime.fromtimestamp(now) - timedelta(days=day_offset)).date()
    high = story_rows(conn, d, now, day_offset == 0)
    if high:
        return high
    rows = day.rows_for(conn, d, now)
    cur = day.now_row(rows) if day_offset == 0 else None
    rows.sort(key=lambda r: (r is cur, r.last_on))
    return [TimelineRow("now" if r is cur else datetime.fromtimestamp(r.last_on).strftime("%-I:%M"),
                        r.headline, r.apps, r.minutes, r.frame, _thumbnail(r.frame),
                        _thumbnail(r.frame_back), r is cur)
            for r in rows]


_NOW_S = 15 * 60  # the row you were on this recently is the "now" row


def story_rows(conn: sqlite3.Connection, d, now: float, today: bool) -> list[TimelineRow]:
    """The day's High rows (snoopy.understand.story), by your last real stay
    on each; [] when the day has no story yet."""
    from snoopy.understand import story

    try:
        data = story.load(conn, d)
    except sqlite3.Error:
        return []
    if not data or not data.get("rows"):
        return []
    rows = sorted(data["rows"], key=lambda r: r.get("last") or r.get("end") or 0)
    cur = rows[-1] if today and now - (rows[-1].get("end") or 0) < _NOW_S else None

    def path(fid):
        row = conn.execute("SELECT path FROM screen_frames WHERE id = ?", (fid,)).fetchone()
        return row[0] if row else None

    out = []
    for r in rows:
        # Conversations show who and where, not a screenshot of the chat.
        newest = reversed(r.get("frames") or [])
        shots = [] if r.get("people") else [p for p in map(path, newest) if p][:2]
        front = shots[0] if shots else None
        back = shots[1] if len(shots) > 1 else None
        hours = list(r.get("hours") or [])
        t = r.get("last") or r.get("start") or 0
        out.append(TimelineRow("now" if r is cur else datetime.fromtimestamp(t).strftime("%-I:%M"),
                               r.get("summary") or r.get("title") or "", list(r.get("apps") or []),
                               hours, front, _thumbnail(front), _thumbnail(back), r is cur))
    return out


# Tables with a `timestamp` column

_FDA_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"


def _nice(name: str) -> str:
    return name.replace("_", " ").replace("pagecontent", "page content").capitalize()


def describe_issue(failing: list[tuple[str, str]], helpers: list[str]):
    """One plain-language line for the panel: (title, detail, fix URL).

    ``failing`` is (collector, error) for collectors that are not recording.
    Missing permissions come first because they are the ones the user can fix.
    """
    if not failing and not helpers:
        return None
    fda = [n for n, err in failing if "Full Disk Access" in (err or "")]
    if fda:
        return ("Needs Full Disk Access", ", ".join(_nice(n) for n in fda), _FDA_URL)
    refused = [p for _n, err in failing if (p := permissions.parse(err))]
    if refused:
        perm = min(p for p, _s in refused)
        who = sorted({s for p, subj in refused if p == perm for s in subj.split(", ")})
        return (f"Needs {perm} access", ", ".join(who), permissions.SETTINGS_URLS[perm])
    if failing:
        names = ", ".join(_nice(n) for n, _ in failing)
        verb = "isn't" if len(failing) == 1 else "aren't"
        return (f"{names} {verb} recording" if len(failing) <= 2
                else f"{len(failing)} collectors aren't recording", names, "")
    return ("Missing helper" + ("s" if len(helpers) > 1 else ""), ", ".join(helpers), "")


def _db_path() -> Path:
    import snoopy.config as config

    return config.DB_PATH


def _event_tables(conn: sqlite3.Connection) -> list[str]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    out = []
    for t in tables:
        if t in _NOT_EVENTS or t.startswith("sqlite_"):
            continue
        cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')}
        if "timestamp" in cols:
            out.append(t)
    return out


def day_title(day_offset: int, now: float | None = None) -> tuple[str, str]:
    """(title, grey date beside it) for the Today row's header."""
    d = datetime.fromtimestamp(now or time.time()) - timedelta(days=day_offset)
    if day_offset == 0:
        return "Today", f"{d:%A, %-d %B}"
    if day_offset == 1:
        return "Yesterday", f"{d:%A, %-d %B}"
    if day_offset < 7:
        return f"{d:%A}", f"{d:%-d %B}"
    return f"{d:%-d %B}", f"{d:%A}"


def gather_stats(db_path: Path, now: float | None = None, counts: bool = True) -> Stats:
    """Read the panel's numbers from the DB (read-only; safe while the daemon writes)."""
    from snoopy.collectors._sqlite_ro import connect_readonly
    from snoopy.health import missing_helpers, run_statuses, stale_names

    now = time.time() if now is None else now
    stats = Stats()
    if not db_path.exists():
        return stats
    stats.db_bytes = sum(
        p.stat().st_size for p in (db_path, Path(f"{db_path}-wal")) if p.exists()
    )
    try:
        conn = connect_readonly(db_path, timeout=2.0)
    except sqlite3.Error:
        return stats
    try:
        statuses = run_statuses(conn, now)
        if statuses:
            stats.collectors_total = len(statuses)
            stats.collectors_ok = sum(s.status == "ok" for s in statuses)
        failing = [(s.name, s.error) for s in statuses if s.status != "ok"]
        # Running without errors but recording nothing (the daemon's hourly
        # check) is not recording too.
        failing += [(n, "") for n in sorted(stale_names(conn))
                    if n.split(" ")[0] not in {f for f, _ in failing}]
        problems = [n for n, _ in failing]
        helpers = missing_helpers()
        problems += [f"helper:{h}" for h in helpers]
        stats.problems = tuple(problems)
        stats.issue = describe_issue(failing, helpers)
        if stats.issue is None:
            from snoopy.understand import slices

            waiting = slices.waiting_message(conn, now)
            if waiting:  # recording is fine; reading the day is stuck
                stats.issue = (waiting[0], waiting[1], "")
                stats.problems += ("understand",)

        if counts:
            midnight = datetime.fromtimestamp(now).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).timestamp()
            total = 0
            for t in _event_tables(conn):
                total += conn.execute(
                    f'SELECT COUNT(*) FROM "{t}" WHERE timestamp >= ? AND timestamp <= ?',
                    (midnight, now + 300),
                ).fetchone()[0]
            stats.events_today = total
        try:
            from snoopy.understand import day

            stats.rows, stats.rows_ok = gather_rows(conn, now), True
            today = datetime.fromtimestamp(now).date()
            stats.earlier = sorted(
                (today - date.fromisoformat(d)).days for d in day.days_with_rows(conn)
                if d < today.isoformat())
        except Exception:  # noqa: BLE001 - a bad row must not break the panel
            import logging

            logging.getLogger(__name__).exception("timeline rows failed")
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return stats


def gather_day(db_path: Path, day_offset: int,
               now: float | None = None) -> list[TimelineRow] | None:
    """An earlier day's rows, for scrolling back to it; None if unreadable."""
    from snoopy.collectors._sqlite_ro import connect_readonly

    try:
        conn = connect_readonly(db_path, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        return gather_rows(conn, time.time() if now is None else now, day_offset)
    except Exception:  # noqa: BLE001 - a bad row must not break the panel
        import logging

        logging.getLogger(__name__).exception("timeline rows failed")
        return None
    finally:
        conn.close()


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000  # decimal, like Finder
    return f"{n:.1f} TB"


def _is_running():
    try:
        out = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
        return _PLIST_LABEL in out
    except OSError:
        return False


def _reduce_motion() -> bool:
    ws = AppKit.NSWorkspace.sharedWorkspace()
    return bool(ws.accessibilityDisplayShouldReduceMotion())


# ── Views ────────────────────────────────────────────────────────────────


class _Panel(AppKit.NSPanel):
    def initWithRect_(self, rect):
        mask = AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel
        self = objc.super(_Panel, self).initWithContentRect_styleMask_backing_defer_(
            rect, mask, AppKit.NSBackingStoreBuffered, False
        )
        if self is None:
            return None
        self.setLevel_(AppKit.NSStatusWindowLevel)
        self.setHasShadow_(True)
        self.setOpaque_(False)
        self.setBackgroundColor_(AppKit.NSColor.clearColor())
        self.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorTransient
        )
        return self

    def canBecomeKeyWindow(self):
        return True


class _RoundedVisualView(AppKit.NSVisualEffectView):
    def initWithFrame_(self, frame):
        self = objc.super(_RoundedVisualView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.setMaterial_(AppKit.NSVisualEffectMaterialPopover)
        self.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        self.setState_(AppKit.NSVisualEffectStateActive)
        self.setWantsLayer_(True)
        self.layer().setCornerRadius_(_RADIUS)
        self.layer().setMasksToBounds_(True)
        return self


# The app icon's aurora palette, used at low opacity in the panel.
_AURORA_MINT = (0x9F, 0xF5, 0xD0)
_AURORA_SKY = (0x7C, 0xCB, 0xFF)
_AURORA_LILAC = (0xC4, 0xA8, 0xFF)
_AURORA_PINK = (0xFF, 0xB3, 0xDA)


@functools.lru_cache(maxsize=256)
def _cg(rgb, alpha):
    r, g, b = (c / 255 for c in rgb)
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, alpha).CGColor()


def _glow(frame, rgb, alpha):
    """A soft radial colour glow layer."""
    from Quartz import CAGradientLayer

    layer = CAGradientLayer.layer()
    layer.setType_("radial")
    layer.setColors_([_cg(rgb, alpha), _cg(rgb, 0.0)])
    layer.setStartPoint_((0.5, 0.5))
    layer.setEndPoint_((1.0, 1.0))
    layer.setFrame_(frame)
    return layer


class _AuroraGlow(AppKit.NSView):
    """Muted aurora wash behind the panel content (not flipped: y from bottom)."""

    def initWithFrame_(self, frame):
        self = objc.super(_AuroraGlow, self).initWithFrame_(frame)
        if self is None:
            return None
        self.setWantsLayer_(True)
        self.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewMinYMargin)
        w, h = frame[1]
        for (cx, cy, r, rgb, a) in ((0.05, 0.95, 150, _AURORA_MINT, 0.16),
                                    (0.95, 1.0, 140, _AURORA_LILAC, 0.16),
                                    (0.75, 0.55, 120, _AURORA_PINK, 0.08),
                                    (0.2, 0.45, 110, _AURORA_SKY, 0.07)):
            self.layer().addSublayer_(
                _glow(((cx * w - r, cy * h - r), (2 * r, 2 * r)), rgb, a))
        return self

    def hitTest_(self, _point):
        return None


class _LinkButton(AppKit.NSButton):
    """Invisible button over a line of text that shows the pointing hand."""

    def resetCursorRects(self):
        self.addCursorRect_cursor_(self.bounds(), AppKit.NSCursor.pointingHandCursor())


class _Flipped(AppKit.NSView):
    """Container laid out top-down."""

    def isFlipped(self):
        return True


class _RowButton(AppKit.NSButton):
    """Full-width menu-style row that highlights on hover."""

    def initWithFrame_title_detail_(self, frame, title, detail):
        self = objc.super(_RowButton, self).initWithFrame_(frame)
        if self is None:
            return None
        self.setBordered_(False)
        self.setTitle_("")
        self.setWantsLayer_(True)
        self.layer().setCornerRadius_(6.0)
        w, h = frame[1]
        # Same voice as the timeline: rounded, a size down, soft white.
        left = _label(title, 12.5)
        left.setFont_(_font(12.5))
        left.setTextColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.78))
        left.setFrame_(((8, (h - 17) / 2), (w - 70, 17)))
        self.addSubview_(left)
        self._left = left
        if detail:
            right = _label(detail, 11.5)
            right.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
            right.setAlignment_(AppKit.NSTextAlignmentRight)
            right.setFrame_(((w - 68, (h - 16) / 2), (60, 16)))
            self.addSubview_(right)
        area = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            ((0, 0), (w, h)),
            AppKit.NSTrackingMouseEnteredAndExited | AppKit.NSTrackingActiveAlways,
            self,
            None,
        )
        self.addTrackingArea_(area)
        return self

    def setLabel_(self, text):
        self._left.setStringValue_(text)

    def mouseEntered_(self, _event):
        self.layer().setBackgroundColor_(
            AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.08).CGColor()
        )

    def mouseExited_(self, _event):
        self.layer().setBackgroundColor_(None)


_INSTAGRAM_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs>
<linearGradient id="g" x1="0" y1="1" x2="1" y2="0"><stop offset="0" stop-color="#FEDA75"/>
<stop offset=".35" stop-color="#FA7E1E"/><stop offset=".6" stop-color="#D62976"/>
<stop offset="1" stop-color="#4F5BD5"/></linearGradient></defs>
<rect x="4" y="4" width="56" height="56" rx="15" fill="url(#g)"/>
<rect x="16" y="16" width="32" height="32" rx="9" fill="none" stroke="#fff" stroke-width="4"/>
<circle cx="32" cy="32" r="7.5" fill="none" stroke="#fff" stroke-width="4"/>
<circle cx="41.5" cy="22.5" r="2.4" fill="#fff"/></svg>"""

_icons: dict[str, object] = {}


# Names the logs and the reader use for apps installed under another name.
_APP_ALIAS = {"iMessage": "Messages", "SMS": "Messages", "Claude Code": "Claude",
              "Chrome": "Google Chrome", "Code": "Visual Studio Code", "iTerm2": "iTerm"}


def _app_icon(name: str):
    """The app's own icon (or a site's, for web apps with no Mac app)."""
    name = _APP_ALIAS.get(name, name)
    if name not in _icons:
        img = None
        if name == "Instagram":
            img = AppKit.NSImage.alloc().initWithData_(
                AppKit.NSData.dataWithBytes_length_(_INSTAGRAM_SVG, len(_INSTAGRAM_SVG)))
        else:
            ws = AppKit.NSWorkspace.sharedWorkspace()
            path = ws.fullPathForApplication_(name)
            if path:
                img = ws.iconForFile_(path)
        _icons[name] = img
    return _icons[name]


class _TimelineView(AppKit.NSView):
    """The rows, laid out top-down; rebuilt only when they change."""

    def isFlipped(self):
        return True


def _layer_view(frame, rgb=None, alpha=0.0, radius=0.0):
    view = AppKit.NSView.alloc().initWithFrame_(frame)
    view.setWantsLayer_(True)
    if rgb is not None:
        view.layer().setBackgroundColor_(_cg(rgb, alpha))
    view.layer().setCornerRadius_(radius)
    return view


_DASH_RGB = (0xD6, 0xD7, 0xDC)


def _dash(frame, minutes, live):
    """One hour of today, as a layer: dim when nothing happened, brighter
    the longer you spent on the row's things; the current hour of the "now"
    row glows. Layers, not views: a day has hundreds of these."""
    from Quartz import CABasicAnimation, CAGradientLayer, CALayer

    if live:
        g = CAGradientLayer.layer()
        g.setStartPoint_((0.0, 0.5))
        g.setEndPoint_((1.0, 0.5))
        g.setColors_([_cg(_AURORA_MINT, 0.95), _cg(_AURORA_SKY, 0.95)])
        if not _reduce_motion():
            pulse = CABasicAnimation.animationWithKeyPath_("opacity")
            pulse.setFromValue_(1.0)
            pulse.setToValue_(0.35)
            pulse.setDuration_(0.8)
            pulse.setAutoreverses_(True)
            pulse.setRepeatCount_(1e9)
            g.addAnimation_forKey_(pulse, "pulse")
        layer = g
    else:
        layer = CALayer.layer()
        alpha = 0.08 if minutes <= 0 else 0.18 + 0.57 * min(1.0, minutes / _FULL_DASH_MIN)
        layer.setBackgroundColor_(_cg(_DASH_RGB, alpha))
    layer.setFrame_(frame)
    layer.setCornerRadius_(1.5)
    return layer


def shows_hours(r: TimelineRow) -> bool:
    """The hour bar is for rows where when matters: the one you're in, one
    that went on a long time, or one you came back to after a break. A
    short burst within one hour already says all it needs with its time."""
    if r.now:
        return True
    if sum(r.minutes) >= _BAR_MIN_TOTAL:
        return True
    stretches, prev = 0, False
    for m in r.minutes:
        on = m >= 0.5
        stretches += on and not prev
        prev = on
    return stretches >= 2


def _tile(symbol, colour_name, size=22):
    """A System Settings style tile: a white symbol on a rounded colour square."""
    img = AppKit.NSImage.alloc().initWithSize_((size, size))
    img.lockFocus()
    getattr(AppKit.NSColor, colour_name)().set()
    AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        ((0, 0), (size, size)), 5.5, 5.5).fill()
    cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
        12, AppKit.NSFontWeightSemibold)
    sym = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(symbol, None)
    if sym is not None:
        sym = sym.imageWithSymbolConfiguration_(cfg)
        w, h = sym.size()
        white = AppKit.NSImage.alloc().initWithSize_((w, h))
        white.lockFocus()
        sym.drawInRect_(((0, 0), (w, h)))
        AppKit.NSColor.whiteColor().set()
        AppKit.NSRectFillUsingOperation(((0, 0), (w, h)), AppKit.NSCompositingOperationSourceAtop)
        white.unlockFocus()
        white.drawInRect_((((size - w) / 2, (size - h) / 2), (w, h)))
    img.unlockFocus()
    return img


def _symbol_view(name, colour, frame):
    cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(
        15, AppKit.NSFontWeightRegular)
    iv = AppKit.NSImageView.alloc().initWithFrame_(frame)
    iv.setImage_(AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
                 .imageWithSymbolConfiguration_(cfg))
    iv.setContentTintColor_(colour)
    return iv


_SETUP_ROW = 42


def build_checklist(perms, width: float, target):
    """The first-run permission checklist; returns (view, height). Allow and
    Reopen buttons send onAllow: to ``target`` with the row's index as tag."""
    v = _Flipped.alloc().initWithFrame_(((0, 0), (width, 10)))
    y = 2.0
    for i, p in enumerate(perms):
        iv = AppKit.NSImageView.alloc().initWithFrame_(((2, y + 3), (22, 22)))
        iv.setImage_(_tile(p.symbol, p.colour))
        v.addSubview_(iv)
        t = _label(p.title, 12)
        t.setFont_(_font(12, AppKit.NSFontWeightMedium))
        t.setTextColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.85))
        t.setFrame_(((34, y), (width - 34 - 70, 16)))
        v.addSubview_(t)
        why = "Reopen Snoopy to finish" if p.state == "reopen" else p.why
        d = _label(why, 11)
        d.setTextColor_(AppKit.NSColor.systemOrangeColor().colorWithAlphaComponent_(0.9)
                        if p.state == "reopen"
                        else AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.5))
        d.setFrame_(((34, y + 16), (width - 34 - 64, 15)))
        v.addSubview_(d)
        if p.state in ("todo", "reopen"):
            b = AppKit.NSButton.buttonWithTitle_target_action_(
                "Allow" if p.state == "todo" else "Reopen", target, "onAllow:")
            b.setControlSize_(AppKit.NSControlSizeSmall)
            b.setFont_(AppKit.NSFont.systemFontOfSize_(11))
            b.setBezelStyle_(AppKit.NSBezelStyleRounded)
            b.setTag_(i)
            b.sizeToFit()
            b.setFrameOrigin_((width - b.frame().size.width, y + 4))
            v.addSubview_(b)
        else:
            ok = p.state == "ok"
            v.addSubview_(_symbol_view(
                "checkmark.circle.fill" if ok else "clock",
                AppKit.NSColor.systemGreenColor() if ok else AppKit.NSColor.tertiaryLabelColor(),
                ((width - 22, y + 5), (18, 18))))
        y += _SETUP_ROW
    if any(p.state != "ok" for p in perms):  # nothing left to skip otherwise
        note = _label("Skip any of these. Snoopy records what it can.", 11)
        # Same tone as the rows' reasons: tertiary grey was too faint here.
        note.setTextColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.5))
        note.setFrame_(((2, y + 2), (width, 15)))
        v.addSubview_(note)
        y += 22
    v.setFrameSize_((width, y))
    return v, y


@functools.lru_cache(maxsize=8)
def _line_height(font) -> float:
    return AppKit.NSLayoutManager.alloc().init().defaultLineHeightForFont_(font)


def build_timeline(rows: list[TimelineRow], width: float, hour_now: int):
    """A flipped view with one block per row; returns (view, height).
    `hour_now` is the last hour to draw a dash for (23 for a past day)."""
    view = _TimelineView.alloc().initWithFrame_(((0, 0), (width, 10)))
    y, gap = 2.0, 0.0
    hours = hour_now + 1
    for r in rows:
        icons = [i for i in (_app_icon(a) for a in r.apps) if i is not None]
        stack_w = _ICON + _ICON_STEP * (len(icons) - 1) if icons else 0
        right_w = _THUMB[0] + 6 if r.thumb is not None else stack_w
        text_w = width - _TEXT_X - (right_w + 10 if right_w else 0)

        t = _label(r.time, 10.5, secondary=True)
        t.setFont_(AppKit.NSFont.monospacedDigitSystemFontOfSize_weight_(10.5, 0.0))
        t.setTextColor_(AppKit.NSColor.tertiaryLabelColor() if r.time == "now"
                        else AppKit.NSColor.secondaryLabelColor())
        t.setAlignment_(AppKit.NSTextAlignmentRight)
        t.setFrame_(((0, y + 1), (_TIME_W, 14)))
        view.addSubview_(t)

        head = AppKit.NSTextField.wrappingLabelWithString_(r.headline)
        head.setFont_(_font(12))
        head.setTextColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.78))
        head.setMaximumNumberOfLines_(_MAX_LINES)
        head.cell().setTruncatesLastVisibleLine_(True)
        head.cell().setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
        head.setPreferredMaxLayoutWidth_(text_w)
        # Measure the wrapped height, but never more than _MAX_LINES lines:
        # past that the label truncates, so its frame must stop there too.
        line_h = _line_height(head.font())
        full_h = head.cell().cellSizeForBounds_(((0, 0), (text_w, 1000)))[1]
        text_h = min(full_h, _MAX_LINES * line_h + 1)
        head.setFrame_(((_TEXT_X, y), (text_w, text_h)))
        view.addSubview_(head)

        top_h = text_h
        right = width
        if r.thumb is not None:
            x = width - 6 - _THUMB[0]
            if r.back is not None:  # a card behind, peeking out up and left
                view.addSubview_(_shot(((x - 4, y - 2), (_THUMB[0] - 4, _THUMB[1] - 4)),
                                       r.back, 0.55))
            view.addSubview_(_shot(((x, y + 1), _THUMB), r.thumb, 1.0))
            top_h = max(top_h, _THUMB[1] + 1)
            icon_y = y + 1 + _THUMB[1] - _ICON + 6   # on the screenshot's corner
        else:
            icon_y = y + 1
            top_h = max(top_h, _ICON)
        # Most-used app rightmost and on top.
        for i in reversed(range(len(icons))):
            iv = AppKit.NSImageView.alloc().initWithFrame_(
                ((right - _ICON - i * _ICON_STEP, icon_y), (_ICON, _ICON)))
            iv.setImage_(icons[i])
            iv.setImageScaling_(AppKit.NSImageScaleProportionallyUpOrDown)
            iv.setWantsLayer_(True)
            iv.setShadow_(_icon_shadow())
            view.addSubview_(iv)
        top_h = max(top_h, icon_y - y + _ICON if icons else 0)

        if not shows_hours(r):
            y, gap = y + top_h + _BARLESS_GAP, _BARLESS_GAP
            continue
        dy = y + top_h + 7
        n = max(1, hours)
        dw = (width - _TEXT_X - 2 * (n - 1)) / n
        bar = _layer_view(((_TEXT_X, dy), (width - _TEXT_X, 3)))
        for h in range(n):
            live = r.now and h == hour_now
            m = r.minutes[h] if h < len(r.minutes) else 0.0
            bar.layer().addSublayer_(_dash(((h * (dw + 2), 0), (dw, 3)), m, live))
        view.addSubview_(bar)
        y, gap = dy + 3 + _ROW_GAP, _ROW_GAP
    height = max(y - gap + 4, 10)
    view.setFrameSize_((width, height))
    return view, height


_DAY_LABEL_H = 30  # a day's name in the scrolling timeline, above its rows
_HDR_H = 30        # the strip the big day title sits in


def _day_label(day_offset: int, width: float):
    title, when = day_title(day_offset)
    v = _Flipped.alloc().initWithFrame_(((0, 0), (width, _DAY_LABEL_H)))
    t = _label(title, 13, AppKit.NSFontWeightSemibold)
    t.setFont_(_font(13, AppKit.NSFontWeightSemibold))
    t.sizeToFit()
    t.setFrameOrigin_((2, 8))
    v.addSubview_(t)
    d = _label(when, 11)
    d.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
    d.setFrame_(((t.frame().size.width + 9, 10), (width - t.frame().size.width - 9, 15)))
    v.addSubview_(d)
    return v


def build_day(offset: int, rows: list[TimelineRow], width: float, hour_now: int,
              labelled: bool, pending: bool = False):
    """One day of the scrolling timeline, optionally under its name;
    `pending` is the day still loading above the rest.
    Returns (view, height); view.label is the name, or None."""
    view = _Flipped.alloc().initWithFrame_(((0, 0), (width, 10)))
    view.label, y = None, 0.0
    if labelled:
        view.label = _day_label(offset, width)
        view.addSubview_(view.label)
        y = _DAY_LABEL_H + 2
    if rows:
        part, h = build_timeline(rows, width, hour_now if offset == 0 else 23)
        part.setFrameOrigin_((0, y))
    else:
        part, h = _label("Loading…" if pending else "Nothing yet.", 12, secondary=True), 20.0
        if pending:
            part.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
        part.setFrame_(((_TEXT_X if pending else 2, y), (width - _TEXT_X, 16)))
    view.addSubview_(part)
    height = y + h
    view.setFrameSize_((width, height))
    return view, height


def stack_days(doc, sections, width: float, fill: float = 0.0):
    """Lay day views (oldest first) down `doc`; returns (height, starts):
    starts[i] is (day_offset, y where that day begins). Days shorter than
    `fill` together sit at its bottom, so the latest rows stay just above
    the footer and the timeline is always the same height."""
    total = sum(h for _o, _v, h in sections) + 4 * max(0, len(sections) - 1)
    y, starts = max(0.0, fill - total), []
    for offset, view, h in sections:
        if view.superview() is not doc:
            doc.addSubview_(view)
        view.setFrameOrigin_((0, y))
        starts.append((offset, y))
        y += h + 4
    height = max(y - 4, 10)
    doc.setFrameSize_((width, height))
    return height, starts


def build_days(days: list[tuple[int, list[TimelineRow]]], width: float, hour_now: int):
    """Days stacked oldest first, so scrolling up goes back in time. Once
    there's more than today, each day starts with its name. Returns
    (view, height, starts)."""
    doc = _Flipped.alloc().initWithFrame_(((0, 0), (width, 10)))
    sections = [(off, *build_day(off, rows, width, hour_now, len(days) > 1))
                for off, rows in days]
    height, starts = stack_days(doc, sections, width)
    return doc, height, starts


def day_at_top(starts: list[tuple[int, float]], view_top: float) -> int:
    """The day the header names: the one whose rows are at the top of the
    view. A day takes over once its label has risen into the header."""
    shown = [off for off, y in starts if y <= view_top]
    return shown[-1] if shown else (starts[0][0] if starts else 0)


def _shot(frame, image, alpha):
    shot = _layer_view(frame, radius=5.0)
    layer = shot.layer()
    layer.setContents_(image)
    layer.setContentsGravity_("resizeAspectFill")
    layer.setMasksToBounds_(True)
    layer.setBorderWidth_(0.5)
    layer.setBorderColor_(_cg((255, 255, 255), 0.15))
    layer.setOpacity_(alpha)
    return shot


def _icon_shadow():
    sh = AppKit.NSShadow.alloc().init()
    sh.setShadowColor_(AppKit.NSColor.blackColor().colorWithAlphaComponent_(0.45))
    sh.setShadowOffset_((0, -1))
    sh.setShadowBlurRadius_(2)
    return sh


class _FadingScroll(AppKit.NSScrollView):
    """Scrolls the timeline, up into earlier days; rows scrolled past the
    top fade into the panel instead of being cut off by a hard edge."""

    def initWithFrame_(self, frame):
        self = objc.super(_FadingScroll, self).initWithFrame_(frame)
        if self is None:
            return None
        from Quartz import CAGradientLayer

        self.setDrawsBackground_(False)
        self.contentView().setDrawsBackground_(False)
        # No scroll bar: the top fade is the only hint that there's more.
        self.setHasVerticalScroller_(False)
        self.setHasHorizontalScroller_(False)
        self.setWantsLayer_(True)
        self._mask = CAGradientLayer.layer()
        self.layer().setMask_(self._mask)
        self.contentView().setPostsBoundsChangedNotifications_(True)
        NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            self, "scrolled:", AppKit.NSViewBoundsDidChangeNotification, self.contentView())
        self._update_mask()
        return self

    def setFrame_(self, frame):
        objc.super(_FadingScroll, self).setFrame_(frame)
        self._update_mask()

    @objc.typedSelector(b"v@:@")
    def scrolled_(self, _note):
        self._update_mask()
        handler = getattr(self, "on_scroll", None)
        if handler:
            handler()

    def _update_mask(self):
        from Quartz import CATransaction

        mask = getattr(self, "_mask", None)
        if mask is None:
            return
        w, h = self.frame().size
        at_top = self.contentView().bounds().origin.y <= 1
        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        mask.setFrame_(((0, 0), (w, h)))
        # The scroll view is flipped, so the mask's start is its top edge.
        fade = 0.0 if at_top or h <= 0 else min(0.5, _FADE / h)
        mask.setColors_([_cg((0, 0, 0), 0.0), _cg((0, 0, 0), 1.0), _cg((0, 0, 0), 1.0)])
        mask.setLocations_([0.0, fade, 1.0])
        mask.setStartPoint_((0.5, 0.0))
        mask.setEndPoint_((0.5, 1.0))
        CATransaction.commit()

    @objc.python_method
    def scrollToBottom(self, animate=False):
        doc = self.documentView()
        if doc is None:
            return
        y = max(0.0, doc.frame().size.height - self.contentView().bounds().size.height)
        if animate and not _reduce_motion():
            AppKit.NSAnimationContext.beginGrouping()
            AppKit.NSAnimationContext.currentContext().setDuration_(0.35)
            self.contentView().animator().setBoundsOrigin_((0, y))
            AppKit.NSAnimationContext.endGrouping()
        else:
            self.contentView().scrollToPoint_((0, y))
        self.reflectScrolledClipView_(self.contentView())
        self._update_mask()

    @objc.python_method
    def scrollBy(self, dy):
        """Keep the same rows on screen after dy points were added above them."""
        o = self.contentView().bounds().origin
        self.contentView().scrollToPoint_((0, o.y + dy))
        self.reflectScrolledClipView_(self.contentView())


def _label(text, size, weight=0.0, secondary=False):
    f = AppKit.NSTextField.labelWithString_(text)
    f.setFont_(AppKit.NSFont.systemFontOfSize_weight_(size, weight))
    f.setTextColor_(
        AppKit.NSColor.secondaryLabelColor() if secondary else AppKit.NSColor.labelColor()
    )
    f.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
    return f


def _separator(y):
    sep = AppKit.NSBox.alloc().initWithFrame_(((_PAD, y), (_W - 2 * _PAD, 1)))
    sep.setBoxType_(AppKit.NSBoxSeparator)
    return sep


# ── Controller ───────────────────────────────────────────────────────────


class StatusBarController(NSObject):
    def init(self):
        self = objc.super(StatusBarController, self).init()
        if self is None:
            return None

        self._running = _is_running()
        self._training_active = False
        self._stats = Stats()
        self._problems: tuple[str, ...] = ()
        self._state = None
        self._state_from = None
        self._state_t0 = time.monotonic()
        self._peek_until = time.monotonic() + cat_icon.PEEK_DURATION if self._running else 0.0
        self._wake_until = 0.0
        self._icon_key = None
        self._setup_asked: set[str] = set()   # Allow clicked this session
        self._setup_perms: list = []
        self._setup_key = None

        self._item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength
        )
        btn = self._item.button()
        btn.setTarget_(self)
        btn.setAction_("toggle:")
        self._init_pill()

        self._build_panel()

        NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            self, "panelLostFocus:", AppKit.NSWindowDidResignKeyNotification, self._panel
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0 / _FPS, self, "animate:", None, True
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            5.0, self, "checkDaemon:", None, True
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            _ALERT_INTERVAL, self, "checkProblems:", None, True
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            2.0, self, "startTrainingSchedule:", None, False
        )
        # Opening Snoopy.app (Dock, Finder, Spotlight) asks for the journal.
        AppKit.NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            self, "openJournalRequested:", "com.snoopy.openJournal", None
        )
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0, self, "openJournalRequested:", None, False
        )
        self._refresh_stats_async(counts=False)
        self._animate()
        return self

    # ── Layout ──────────────────────────────────────────────────────────

    def _build_panel(self):
        h = 200  # resized by _layout
        self._panel_h = h
        self._panel = _Panel.alloc().initWithRect_(((0, 0), (_W, h)))
        bg = _RoundedVisualView.alloc().initWithFrame_(((0, 0), (_W, h)))
        self._panel.setContentView_(bg)
        bg.addSubview_(_AuroraGlow.alloc().initWithFrame_(((0, 0), (_W, h))))
        v = _Flipped.alloc().initWithFrame_(((0, 0), (_W, h)))
        bg.addSubview_(v)

        # A problem shows as an orange strip across the top; clicking it fixes it.
        self._issue = _LinkButton.alloc().initWithFrame_(((_PAD - 4, 10), (_W - 2 * _PAD + 8, 28)))
        self._issue.setBordered_(False)
        self._issue.setTitle_("")
        self._issue.setWantsLayer_(True)
        self._issue.layer().setCornerRadius_(9)
        amber = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1, 159 / 255, 10 / 255, 0.12)
        self._issue.layer().setBackgroundColor_(amber.CGColor())
        self._issue.setTarget_(self)
        self._issue.setAction_("onFixIssue:")
        self._issue.setHidden_(True)
        orange = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1, 185 / 255, 80 / 255, 0.95)
        self._issue_text = _label("", 12)
        self._issue_text.setTextColor_(orange)
        self._issue_text.setFrame_(((10, 6), (_W - 2 * _PAD - 50, 16)))
        self._issue_fix = _label("Fix", 12, AppKit.NSFontWeightSemibold)
        self._issue_fix.setTextColor_(orange)
        self._issue_fix.setAlignment_(AppKit.NSTextAlignmentRight)
        self._issue_fix.setFrame_(((_W - 2 * _PAD - 50, 6), (44, 16)))
        for label in (self._issue_text, self._issue_fix):
            self._issue.addSubview_(label)
        v.addSubview_(self._issue)

        # "Today", with the date beside it, then the timeline.
        # The title sits in a strip that clips it, so it can slide up out of
        # sight when the next day's label rises into its place.
        self._hdr = _Flipped.alloc().initWithFrame_(((0, 0), (_W, _HDR_H)))
        self._hdr.setWantsLayer_(True)
        self._hdr.layer().setMasksToBounds_(True)
        v.addSubview_(self._hdr)
        self._today = _label("Today", 16, AppKit.NSFontWeightSemibold)
        self._today.setFont_(_font(16, AppKit.NSFontWeightSemibold))
        self._hdr.addSubview_(self._today)
        self._date = _label("", 11)
        self._date.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
        self._hdr.addSubview_(self._date)
        self._float_title = _label("", 13, AppKit.NSFontWeightSemibold)
        self._float_date = _label("", 11)
        self._float_date.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
        for f in (self._float_title, self._float_date):
            f.setHidden_(True)
            v.addSubview_(f)
        # Scrolling up goes back through the days; clicking the title comes
        # back down to now.
        self._title_btn = AppKit.NSButton.alloc().initWithFrame_(((0, 0), (10, 10)))
        self._title_btn.setBordered_(False)
        self._title_btn.setTitle_("")
        self._title_btn.setTransparent_(True)
        self._title_btn.setTarget_(self)
        self._title_btn.setAction_("onToday:")
        v.addSubview_(self._title_btn)
        # Snoopy and the camera, on the right of the Today line.
        self._snoopy_sw = switches.snoopy_switch((0, 0))
        self._snoopy_sw.on_click = self._toggle_daemon
        self._camera_sw = switches.camera_switch((0, 0))
        self._camera_sw.on_click = self._toggle_camera
        v.addSubview_(self._snoopy_sw)
        v.addSubview_(self._camera_sw)
        self._header_day: int | None = None  # set on the first update
        self._days: dict[int, list[TimelineRow]] = {}  # earlier days loaded so far
        self._day_starts: list[tuple[int, float]] = []
        self._sections: dict | None = None  # day_offset -> (view, height, key)
        self._days_date = None  # the date the offsets in _days count back from
        self._doc = None
        self._loading_day: int | None = None
        rw = _W - 2 * _PAD
        self._scroll = _FadingScroll.alloc().initWithFrame_(((_PAD, 0), (rw, 10)))
        self._scroll.on_scroll = self._scrolled
        v.addSubview_(self._scroll)
        self._empty = _label("Nothing here yet.", 12,
                             secondary=True)
        v.addSubview_(self._empty)
        self._sep = _separator(0)
        v.addSubview_(self._sep)

        journal = _RowButton.alloc().initWithFrame_title_detail_(
            ((_PAD, 0), (rw + 12, 24)), "Open journal", ""
        )
        journal.setTarget_(self)
        journal.setAction_("onOpenJournal:")
        v.addSubview_(journal)
        quit_row = _RowButton.alloc().initWithFrame_title_detail_(
            ((_PAD, 0), (rw + 12, 24)), "Quit Snoopy", "⌘Q"
        )
        quit_row.setTarget_(self)
        quit_row.setAction_("onQuit:")
        quit_row.setKeyEquivalent_("q")
        quit_row.setKeyEquivalentModifierMask_(AppKit.NSEventModifierFlagCommand)
        v.addSubview_(quit_row)

        self._journal_row, self._quit_row = journal, quit_row
        self._content, self._panel_bg, self._glow = v, bg, bg.subviews()[0]
        self._timeline_h = 0.0
        self._just_opened = False  # scroll to "now" when the panel opens
        self._layout()

    def _layout(self):
        """Stack the sections top-down and size the panel to fit."""
        y = 8
        if not self._issue.isHidden():
            y += 34
        self._today.sizeToFit()
        tw = self._today.frame().size.width
        cam_x = _W - 12 - switches.W
        snoopy_x = cam_x - 10 - switches.W
        self._hdr.setFrame_(((0, y), (_W, _HDR_H)))
        self._today.setFrameOrigin_((_PAD + 2, 4))
        self._date.setFrame_(((_PAD + tw + 8, 9), (snoopy_x - _PAD - tw - 14, 15)))
        self._title_btn.setFrame_(((_PAD, y + 2), (tw + 6, 26)))
        self._snoopy_sw.setFrameOrigin_((snoopy_x, y + 3))
        self._camera_sw.setFrameOrigin_((cam_x, y + 3))
        y += 34
        rw = _W - 2 * _PAD
        # Always the same height, whatever is loaded: short days sit at its
        # bottom and long ones scroll. If it followed its content, an earlier
        # day loading into an open panel would grow the contents past the
        # window and push the header out of the top.
        h = _TIMELINE_MAX
        self._scroll.setFrame_(((_PAD, y), (rw, h)))
        self._scroll.setHidden_(not self._timeline_h)
        self._empty.setHidden_(bool(self._timeline_h))
        self._empty.setFrame_(((_PAD + 2, y + h - 16), (rw, 16)))
        y += h + 8
        self._sep.setFrame_(((_PAD, y), (rw, 1)))
        # Their text (8 pt in) lines up with "Today"; the hover pill overhangs.
        self._journal_row.setFrameOrigin_((_PAD - 6, y + 8))
        self._quit_row.setFrameOrigin_((_PAD - 6, y + 34))
        self._panel_h = y + 34 + 24 + 8
        for view in (self._panel_bg, self._content, self._glow):
            view.setFrameSize_((_W, self._panel_h))

    def _update_timeline(self, rows, scroll_to_bottom=False):
        """Each day is built once; a new earlier day or today's latest rows
        only rebuild that day, so loading more never stalls scrolling."""
        hour, width = datetime.now().hour, _W - 2 * _PAD
        days = sorted(((off, r) for off, r in self._days.items() if r), reverse=True)
        days.append((0, rows))
        # The next earlier day shows its name at the top while it loads, so a
        # fast scroll lands on it rather than on a dead end.
        coming = next((d for d in self._stats.earlier if d not in self._days), None)
        # Every day is named in the list, except the first day there is: at
        # the very top the header names it, and a hidden label would leave a gap.
        first = max(self._stats.earlier, default=0)
        def named(off):
            return len(days) > 1 and off != first
        doc = self._scroll.documentView()
        if self._sections is None or doc is None or doc is not self._doc:
            doc = self._doc = _Flipped.alloc().initWithFrame_(((0, 0), (width, 10)))
            self._sections = {}
        clip = self._scroll.contentView().bounds()
        at_bottom = self._is_at_bottom()
        anchor = day_at_top(self._day_starts, clip.origin.y) if self._day_starts else None
        old_y = dict(self._day_starts).get(anchor, 0.0)
        changed = False
        if coming is not None:
            days.insert(0, (coming, None))
        for off, rs in days:
            pending = rs is None
            key = ("pending",) if pending else (
                named(off), hour if off == 0 else 23, tuple(r.key() for r in rs))
            old = self._sections.get(off)
            if old is None or old[2] != key:
                if old is not None:
                    old[0].removeFromSuperview()
                view, h = build_day(off, rs or [], width, hour, pending or named(off), pending)
                self._sections[off] = (view, h, key)
                changed = True
        for off in [o for o in self._sections if o not in dict(days)]:
            self._sections.pop(off)[0].removeFromSuperview()
            changed = True
        if changed or self._scroll.documentView() is not doc:
            sections = [(off, self._sections[off][0], self._sections[off][1]) for off, _ in days]
            h, self._day_starts = stack_days(doc, sections, width, _TIMELINE_MAX)
            if self._scroll.documentView() is not doc:
                self._scroll.setDocumentView_(doc)
            self._timeline_h = h if rows or len(days) > 1 else 0.0
            self._layout()
            if at_bottom or scroll_to_bottom:
                scroll_to_bottom = True
            elif anchor is not None:  # keep the same rows on screen
                self._scroll.scrollBy(dict(self._day_starts).get(anchor, old_y) - old_y)
        if scroll_to_bottom:
            self._scroll.scrollToBottom()
        self._scrolled()

    @objc.python_method
    def _scrolled(self):
        """Name the day at the top of the view, and load the one before the
        oldest when scrolling gets near the top."""
        if self._setup_key is not None or not self._day_starts:
            return
        clip = self._scroll.contentView().bounds()
        self._set_header_day(day_at_top(self._day_starts, max(0.0, clip.origin.y)))
        self._hand_off(clip.origin.y)
        if clip.origin.y < 3 * clip.size.height:  # load ahead, before you get there
            self._load_earlier()

    @objc.python_method
    def _hand_off(self, top):
        """As the next day's label nears the top, it lifts out of the list
        and grows into the big title while the old title slides up and
        away; scrolling back down plays it in reverse."""
        labels = {off: sec[0].label for off, sec in (self._sections or {}).items()
                  if sec[0].label is not None}
        rise = self._scroll.frame().origin.y - self._hdr.frame().origin.y  # list top to title
        top = max(0.0, top)  # pulling past the top bounces; nothing new is coming
        coming = next(((off, y - top) for off, y in self._day_starts
                       if 0 < y - top < rise and off in labels and off != self._header_day),
                      None)
        for off, label in labels.items():  # the header (or the copy rising to it) has it
            label.setAlphaValue_(0.0 if off == self._header_day or
                                 (coming and off == coming[0]) else 1.0)
        t = 0.0
        if coming:
            off, u = coming
            t = 1.0 - u / rise
            t = t * t * (3 - 2 * t)  # ease in and out
            title, when = day_title(off)
            size = 13 + 3 * t
            self._float_title.setStringValue_(title)
            self._float_title.setFont_(_font(size, AppKit.NSFontWeightSemibold))
            self._float_title.sizeToFit()
            fw = self._float_title.frame().size.width
            in_list = self._scroll.frame().origin.y + u + 8     # where the small label is
            in_hdr = self._hdr.frame().origin.y + 4             # where the big title goes
            ty = in_list + (in_hdr - in_list) * t
            self._float_title.setFrameOrigin_((_PAD + 2, ty))
            self._float_date.setStringValue_(when)
            self._float_date.setFrame_(((_PAD + 2 + fw + 8.5, ty + 2 + 3 * t),
                                        (_W - fw - 3 * _PAD, 15)))
        for f in (self._float_title, self._float_date):
            f.setHidden_(not coming)
        # The old title rides up out of its strip and fades as the new one arrives.
        tw = self._today.frame().size.width
        self._today.setFrameOrigin_((_PAD + 2, 4 - t * _HDR_H))
        self._date.setFrameOrigin_((_PAD + tw + 8, 9 - t * _HDR_H))
        for f in (self._today, self._date):
            f.setAlphaValue_(1.0 - t)

    @objc.python_method
    def _load_earlier(self):
        nxt = next((d for d in self._stats.earlier if d not in self._days), None)
        if nxt is None or self._loading_day is not None:
            return
        self._loading_day = nxt

        def work():
            rows = gather_day(_db_path(), nxt)
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                "dayReady:", (nxt, rows), False)

        threading.Thread(target=work, daemon=True).start()

    @objc.typedSelector(b"v@:@")
    def dayReady_(self, result):
        offset, rows = result
        self._loading_day = None
        if rows is None:
            return
        if not rows:  # listed but empty: skip it next time
            self._stats.earlier = [d for d in self._stats.earlier if d != offset]
        self._days[offset] = rows
        if self._panel.isVisible() and self._setup_key is None and self._stats.rows_ok:
            self._update_timeline(self._stats.rows)

    def _is_at_bottom(self):
        doc = self._scroll.documentView()
        if doc is None:
            return True
        clip = self._scroll.contentView().bounds()
        return clip.origin.y + clip.size.height >= doc.frame().size.height - 2

    # ── State and animation ─────────────────────────────────────────────

    def _current_state(self):
        if not self._running:
            return cat_icon.SLEEP
        if self._training_active:
            return cat_icon.THINK
        if self._problems:
            return cat_icon.ALERT
        if time.monotonic() < self._peek_until:
            return cat_icon.PEEK
        if time.monotonic() < self._wake_until:
            return cat_icon.WAKE
        return cat_icon.IDLE

    @objc.python_method
    def _gaze(self, now: float) -> tuple[float, float] | None:
        """Where the cat looks: at the mouse while it's moving (and for a
        few seconds after), else None for its own glances. Reading the mouse
        position needs no permission and costs next to nothing."""
        if self._pill.state == rec_pill.NUDGE:
            return self._look_at_pill()
        mouse = AppKit.NSEvent.mouseLocation()
        at = (round(mouse.x), round(mouse.y))
        if at != getattr(self, "_mouse_at", None):
            self._mouse_at, self._mouse_moved = at, now
        if now - getattr(self, "_mouse_moved", -99.0) > _FOLLOW_S:
            return None
        win = self._item.button().window()
        if win is None:
            return None
        f = win.frame()
        return cat_icon.look_at(mouse.x - (f.origin.x + f.size.width / 2),
                                mouse.y - (f.origin.y + f.size.height / 2))

    def _animate(self):
        state = self._current_state()
        now = time.monotonic()
        self._update_pill(now)
        if state != self._state:
            self._state_from = self._state
            # Settling from the pop-up or wake-up into idle continues the same motion.
            if not (self._state in (cat_icon.PEEK, cat_icon.WAKE) and state == cat_icon.IDLE):
                self._state_t0 = now
            self._state = state
        t = now - self._state_t0
        if state == cat_icon.IDLE and self._state_from == cat_icon.PEEK:
            t = max(0.0, t - 1.0)  # pose(PEEK) hands over to idle at t=1
        elif state == cat_icon.IDLE and self._state_from == cat_icon.WAKE:
            t = max(0.0, t - cat_icon.WAKE_DURATION)
        p = cat_icon.pose(state, t, reduce_motion=_reduce_motion(), gaze=self._gaze(now))

        key = p.key()
        if key != self._icon_key:
            self._icon_key = key
            self._item.button().setImage_(cat_icon.render(p, mono=True, height=18))
        if self._panel.isVisible():
            self._snoopy_sw.setNeedsDisplay_(True)  # the knob cat blinks and breathes

    # ── Record pill ─────────────────────────────────────────────────────

    def _init_pill(self):
        """The record pill sits left of the cat (macOS puts a newer item to
        the left) and is always there."""
        self._pill = rec_pill.RecPill()
        self._pill_key = None
        self._pill_item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength)
        self._pill_item.setAutosaveName_("SnoopyRecordPill")
        b = self._pill_item.button()
        b.setTarget_(self)
        b.setAction_("pillClicked:")
        b.setToolTip_("Record")
        # No gray press highlight: the pill answers a click itself.
        b.cell().setHighlightsBy_(AppKit.NSNoCellMask)
        self._floater = None
        self._stopped_at = -99.0
        dnc = AppKit.NSDistributedNotificationCenter.defaultCenter()
        dnc.addObserver_selector_name_object_(
            self, "meetingStarted:", "com.snoopy.meetingStarted", None)
        dnc.addObserver_selector_name_object_(self, "audioLevel:", audio.LEVEL, None)
        dnc.addObserver_selector_name_object_(self, "audioState:", audio.STATE, None)
        # The helper stops by itself without a heartbeat, so a crashed or
        # quit menu bar never leaves the microphone on.
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            15.0, self, "audioPing:", None, True)
        # Waiting in the background, mic off, so the first click is instant.
        audio.launch()
        audio.ping()
        # Calls record by themselves (see snoopy/calls.py).
        self._calls = calls.CallWatch()
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            2.0, self, "callCheck:", None, True)

    @objc.python_method
    def _update_pill(self, now: float):
        pill = self._pill
        pill.tick(now)
        look = pill.look(now)
        if look != self._pill_key:
            self._pill_key = look
            image = rec_pill.render(look)
            self._pill_item.button().setImage_(image)
            if self._floater is not None:
                self._floater.contentView().subviews()[0].setImage_(image)
            self._pill_item.button().setToolTip_(
                "Stop" if pill.state == rec_pill.RECORDING else "Record")
        # Starts and stops move faster than the 12 fps clock can show, so
        # they get their own 60 fps timer that stops when the change is done.
        if pill.moving(now) and getattr(self, "_pill_fast", None) is None:
            every = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_
            self._pill_fast = every(1.0 / 60, self, "pillFrame:", None, True)
        want_floater = pill.state == rec_pill.NUDGE and self._menu_bar_hidden()
        if want_floater and self._floater is None:
            self._show_floater(rec_pill.render(look))
        elif not want_floater and self._floater is not None:
            self._floater.orderOut_(None)
            self._floater = None

    def pillFrame_(self, timer):
        now = time.monotonic()
        moving = self._pill.moving(now)
        self._update_pill(now)
        if not moving:
            timer.invalidate()
            self._pill_fast = None

    @objc.python_method
    def _menu_bar_hidden(self) -> bool:
        """True while a full-screen app hides the menu bar: the cat's own
        status window is then covered."""
        win = self._item.button().window()
        if win is None:
            return False
        return not (win.occlusionState() & AppKit.NSWindowOcclusionStateVisible)

    @objc.python_method
    def _look_at_pill(self):
        cat, pill = self._item.button().window(), self._pill_item.button().window()
        if cat is None or pill is None:
            return None
        c, p = cat.frame(), pill.frame()
        dx = (p.origin.x + p.size.width / 2) - (c.origin.x + c.size.width / 2)
        return cat_icon.look_at(dx, 0)

    @objc.python_method
    def _show_floater(self, image):
        """The nudge, when the menu bar is hidden: the same pill on a small
        dark capsule at the top middle of the screen, over the meeting."""
        screen = AppKit.NSScreen.mainScreen().frame()
        w, h = rec_pill.pill_width() + 12, rec_pill.IMAGE_H + 12
        x = screen.origin.x + (screen.size.width - w) / 2
        y = screen.origin.y + screen.size.height - h - 10
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((x, y), (w, h)),
            AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False)
        panel.setLevel_(AppKit.NSStatusWindowLevel)
        panel.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
        bg = AppKit.NSVisualEffectView.alloc().initWithFrame_(((0, 0), (w, h)))
        bg.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
        bg.setState_(AppKit.NSVisualEffectStateActive)
        bg.setWantsLayer_(True)
        bg.layer().setCornerRadius_(h / 2)
        bg.layer().setMasksToBounds_(True)
        btn = AppKit.NSButton.alloc().initWithFrame_(((6, 6), (w - 12, h - 12)))
        btn.setBordered_(False)
        btn.setImage_(image)
        btn.setTarget_(self)
        btn.setAction_("pillClicked:")
        bg.addSubview_(btn)
        panel.setContentView_(bg)
        panel.orderFrontRegardless()
        self._floater = panel

    @objc.typedSelector(b"v@:@")
    def pillClicked_(self, _sender):
        now = time.monotonic()
        if self._pill.click(now) == "start":
            if audio.start() is None:
                self._pill.recording_changed(False, now)
        else:
            self._stopped_at = now
            self._calls.stopped_by_you()
            audio.stop()
        self._update_pill(now)

    def callCheck_(self, _timer):
        """Start recording when a call takes the mic, stop when it ends."""
        import Quartz

        from snoopy.collectors.audio import input_apps
        now = time.monotonic()
        try:
            apps = input_apps()
            windows = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID) or []
        except Exception:  # noqa: BLE001 - a Core Audio or window list hiccup, try again
            return
        recording = self._pill.state == rec_pill.RECORDING
        what = self._calls.see(now, apps, windows, recording)
        if what:
            logging.getLogger(__name__).info(
                "call %s: %s recording", self._calls.call or "ended", what)
        if what == "start":
            if audio.start() is not None:
                self._pill.recording_changed(True, now)
        elif what == "stop":
            self._stopped_at = now
            audio.stop()
            self._pill.recording_changed(False, now)
        if what:
            self._update_pill(now)

    @objc.typedSelector(b"v@:@")
    def audioLevel_(self, note):
        now = time.monotonic()
        try:
            level = float(note.object())
        except (TypeError, ValueError):
            return
        # Levels with the pill idle mean a recording outlived a menu bar
        # restart; pick it up. Stragglers right after a stop don't count.
        if self._pill.state in (rec_pill.IDLE, rec_pill.NUDGE) and now - self._stopped_at > 3:
            self._pill.recording_changed(True, now)
        if self._pill.state == rec_pill.RECORDING:
            self._pill.push_level(level)
            # Draw each level as it arrives, not on the slower animation clock.
            self._update_pill(now)

    @objc.typedSelector(b"v@:@")
    def audioState_(self, note):
        if str(note.object()) in ("stopped", "denied"):
            self._pill.recording_changed(False, time.monotonic())

    @objc.typedSelector(b"v@:@")
    def audioPing_(self, _timer):
        audio.ping()

    @objc.typedSelector(b"v@:@")
    def meetingStarted_(self, _note):
        self._pill.nudge(time.monotonic())

    # ── Panel content ───────────────────────────────────────────────────

    def _update_header(self):
        self._update_switches(animate=False)
        if self._update_setup():
            return
        issue = self._stats.issue if self._running and self._problems else None
        self._show_issue(issue)
        s = self._stats
        if self._header_day is None or self._today.stringValue() != day_title(self._header_day)[0]:
            self._set_header_day(self._header_day or 0, force=True)
        if s.rows_ok:
            self._update_timeline(s.rows, scroll_to_bottom=self._just_opened)

    @objc.python_method
    def _update_switches(self, animate: bool):
        """The camera can only be on while Snoopy is; it keeps its own setting
        for when Snoopy comes back."""
        self._snoopy_sw.set_on(self._running, animate)
        self._camera_sw.set_on(self._running and camera_on(), animate)
        self._camera_sw.set_enabled(self._running)
        self._camera_sw.setToolTip_(
            "Camera" if self._running else "Camera is off while Snoopy is off")

    @objc.python_method
    def _show_issue(self, issue):
        """The orange strip over Today, or none; the panel grows down to fit it."""
        if issue:
            self._issue_text.setStringValue_(issue[0])
            self._issue.setToolTip_(issue[1])
        if self._issue.isHidden() == (issue is None):
            return
        self._issue.setHidden_(issue is None)
        self._layout()
        if self._panel.isVisible():
            f = self._panel.frame()
            y = f.origin.y + f.size.height - self._panel_h  # keep the top edge
            self._panel.setFrame_display_(((f.origin.x, y), (_W, self._panel_h)), True)

    @objc.python_method
    def _update_setup(self) -> bool:
        """Show the permission checklist until setup is done; True if shown."""
        from snoopy import setup

        if setup.done():
            if self._setup_key is not None:  # just finished: back to the timeline
                self._setup_key = None
                self._sections = None
                self._header_day = None  # puts the date back
                self._journal_row.setLabel_("Open journal")
                self._journal_row.setAction_("onOpenJournal:")
            return False
        perms = self._setup_perms = setup.check(self._setup_asked)
        allowed = sum(p.state == "ok" for p in perms)
        self._show_issue(None)
        self._date.setStringValue_(f"{allowed} of {len(perms)} allowed" if allowed else "")
        title = ("All set" if allowed == len(perms) else
                 "Almost there" if allowed else "Get started")
        key = (title, tuple((p.key, p.state, p.why) for p in perms))
        if key != self._setup_key:
            self._setup_key = key
            self._today.setStringValue_(title)
            view, h = build_checklist(perms, _W - 2 * _PAD, self)
            self._scroll.setDocumentView_(view)
            self._timeline_h = h
            self._layout()
            self._journal_row.setAction_("onStartRecording:")
        self._journal_row.setLabel_("Done" if self._running else "Start recording")
        return True

    @objc.typedSelector(b"v@:@")
    def onAllow_(self, sender):
        from snoopy import setup

        p = self._setup_perms[sender.tag()]
        if p.state == "reopen":
            setup.reopen()
            return
        self._setup_asked.add(p.key)
        setup.ask(p)
        self._update_header()

    @objc.typedSelector(b"v@:@")
    def onStartRecording_(self, _sender):
        from snoopy import setup

        setup.mark_done()
        if not self._running:
            self._toggle_daemon(True)
        self._update_header()
        self._refresh_stats_async()

    @objc.python_method
    def _set_header_day(self, offset, force=False):
        if offset == self._header_day and not force:
            return
        self._header_day = offset
        title, when = day_title(offset)
        self._today.setStringValue_(title)
        self._date.setStringValue_(when)
        self._layout()

    def onToday_(self, _sender):
        self._scroll.scrollToBottom(animate=True)

    def _refresh_stats_async(self, counts=False):
        def work():
            stats = gather_stats(_db_path(), counts=counts)
            self.performSelectorOnMainThread_withObject_waitUntilDone_(
                "statsReady:", stats, False
            )

        threading.Thread(target=work, daemon=True).start()

    @objc.typedSelector(b"v@:@")
    def statsReady_(self, stats):
        if stats.events_today is None:
            stats.events_today = self._stats.events_today
        self._stats = stats
        self._problems = stats.problems if self._running else ()
        if self._panel.isVisible():
            self._update_header()
            self._place_panel()
            self._just_opened = False

    def _update_training_ui(self):
        # Training has no panel UI for now; the cat still thinks while it runs.
        from linus.sync import is_training

        self._training_active = is_training()

    # ── Show / hide ─────────────────────────────────────────────────────

    def _show(self):
        self._just_opened = True  # the panel always opens at now
        if self._days_date != date.today():  # offsets moved on: "yesterday" is new
            self._days_date = date.today()
            self._days.clear()
            self._sections = None
        self._running = _is_running()
        self._update_training_ui()
        self._update_header()
        self._refresh_stats_async()
        self._animate()
        self._place_panel()
        self._panel.makeKeyAndOrderFront_(None)
        self._last_stats = time.monotonic()

    def _place_panel(self):
        # Like the system menu bar panels (Bluetooth, Wi-Fi): the panel's
        # top-left corner sits under the icon's left edge, kept on screen.
        win = self._item.button().window()
        btn_rect = win.frame()
        x = btn_rect.origin.x
        screen = win.screen() or AppKit.NSScreen.mainScreen()
        if screen is not None:
            right = screen.visibleFrame().origin.x + screen.visibleFrame().size.width
            x = min(x, right - _W - 6)
        y = btn_rect.origin.y - self._panel_h - 4
        self._panel.setFrame_display_(((x, y), (_W, self._panel_h)), True)

    def _hide(self):
        self._panel.orderOut_(None)

    # ── Actions and timers ──────────────────────────────────────────────

    @objc.typedSelector(b"v@:@")
    def toggle_(self, _sender):
        if self._panel.isVisible():
            self._hide()
        else:
            self._show()

    @objc.typedSelector(b"v@:@")
    def panelLostFocus_(self, _note):
        self._hide()

    @objc.typedSelector(b"v@:@")
    def animate_(self, _timer):
        self._animate()

    @objc.typedSelector(b"v@:@")
    def checkDaemon_(self, _timer):
        was = self._running
        self._running = _is_running()
        if self._running and not was:
            # Waking from paused: the cat is already on screen, so it just
            # opens its eyes (no pop-up; that is only for app launch).
            self._wake_until = time.monotonic() + cat_icon.WAKE_DURATION
            self._refresh_stats_async(counts=False)
        if not self._running:
            self._problems = ()
        if self._panel.isVisible():
            self._update_training_ui()
            self._update_header()
            if time.monotonic() - getattr(self, "_last_stats", 0) >= _STATS_INTERVAL:
                self._last_stats = time.monotonic()
                self._refresh_stats_async()

    @objc.typedSelector(b"v@:@")
    def checkProblems_(self, _timer):
        if self._running:
            self._refresh_stats_async(counts=False)

    @objc.python_method
    def _toggle_camera(self, on: bool):
        set_camera_on(on)
        self._update_switches(animate=True)

    @objc.python_method
    def _toggle_daemon(self, on: bool):
        self._running = on
        self._update_switches(animate=True)
        if self._running:
            self._wake_until = time.monotonic() + cat_icon.WAKE_DURATION
        else:
            self._problems = ()
        self._update_header()
        self._animate()
        threading.Thread(target=self._toggle_daemon_bg, args=(self._running,), daemon=True).start()

    @staticmethod
    def _toggle_daemon_bg(start):
        if start:
            if _PLIST_DST.exists():
                subprocess.run(["launchctl", "load", "-w", str(_PLIST_DST)], capture_output=True)
        else:
            subprocess.run(["launchctl", "unload", str(_PLIST_DST)], capture_output=True)

    @objc.typedSelector(b"v@:@")
    def onFixIssue_(self, _sender):
        issue = self._stats.issue
        url = issue[2] if issue else ""
        if url:
            AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(url))
        else:
            # Nothing for the user to grant, so the fix is to start recording
            # afresh, never to show them a log file.
            threading.Thread(target=self._restart_daemon_bg, daemon=True).start()
        self._hide()

    @staticmethod
    def _restart_daemon_bg():
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{_PLIST_LABEL}"],
                       capture_output=True)

    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _visible):
        """Snoopy's Dock icon was clicked while it runs: show the journal."""
        self.onOpenJournal_(None)
        return False

    @objc.typedSelector(b"v@:@")
    def openJournalRequested_(self, _note):
        """Snoopy.app was opened: show the journal if it asked within the last minute."""
        import snoopy.config as config

        marker = config.DATA_DIR / ".open-journal"
        try:
            fresh = time.time() - marker.stat().st_mtime < 60
            marker.unlink()
        except OSError:
            return
        if fresh:
            self.onOpenJournal_(None)

    def onOpenJournal_(self, _sender):
        self._hide()
        try:
            from snoopy.app.window import open_window
        except ImportError as e:  # WebKit bindings missing: fall back to the files
            print(f"[menubar] can't open the window: {e}", file=sys.stderr)
            self._open_journal_folder()
            return
        open_window()

    @staticmethod
    def _open_journal_folder():
        import snoopy.config as config

        folder = config.DATA_DIR / "journal"
        entries = sorted(folder.glob("*.md")) if folder.exists() else []
        target = entries[-1] if entries else folder
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.fileURLWithPath_(str(target)))

    @objc.typedSelector(b"v@:@")
    def startTrainingSchedule_(self, _timer):
        threading.Thread(target=self._start_training_schedule_bg, daemon=True).start()

    @staticmethod
    def _start_training_schedule_bg():
        import snoopy.config as config

        if not config.LINUS_AUTO_TRAIN:
            return
        from linus.sync import start_schedule

        start_schedule()

    @objc.typedSelector(b"v@:@")
    def onQuit_(self, _sender):
        from linus.sync import stop_schedule

        stop_schedule()
        AppKit.NSApplication.sharedApplication().terminate_(None)


_keep_alive = []


_PIDFILE = Path(__file__).resolve().parent.parent / "data" / "menubar.pid"


def main():
    # Days load on a background thread; hand the main thread the GIL back
    # sooner so scrolling doesn't wait on it.
    sys.setswitchinterval(0.001)
    # Single-instance guard
    _PIDFILE.parent.mkdir(parents=True, exist_ok=True)
    if _PIDFILE.exists():
        try:
            old_pid = int(_PIDFILE.read_text().strip())
            os.kill(old_pid, 0)  # check if alive
            os.kill(old_pid, 9)  # kill it
            time.sleep(0.5)
        except (ProcessLookupError, ValueError, PermissionError):
            pass
    _PIDFILE.write_text(str(os.getpid()))

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    ctrl = StatusBarController.alloc().init()
    _keep_alive.append(ctrl)
    app.setDelegate_(ctrl)   # clicks on the Dock icon arrive as "reopen"
    signal.signal(signal.SIGINT, lambda *_: AppHelper.stopEventLoop())
    AppHelper.runEventLoop()


if __name__ == "__main__":
    # Run as `-m snoopy.menubar`, this file is __main__. The window imports
    # snoopy.menubar for app icons, and a second copy would define _Panel
    # again, which PyObjC refuses: make that import find this one.
    import sys
    sys.modules.setdefault("snoopy.menubar", sys.modules[__name__])
    main()
