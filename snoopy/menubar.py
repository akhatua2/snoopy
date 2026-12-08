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

import os
import signal
import sqlite3
import subprocess
import threading
import time
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import AppKit
import objc
from Foundation import NSNotificationCenter, NSObject, NSTimer
from PyObjCTools import AppHelper

from snoopy import cat_icon

# Layer colours go through NSColor.CGColor(), which PyObjC hands back as an
# opaque pointer; it works, but warns on every call.
warnings.filterwarnings("ignore", category=objc.ObjCPointerWarning)

_USER_NAME = os.environ.get("SNOOPY_USER_NAME") or os.environ.get("USER") or "you"

_PLIST_LABEL = "com.snoopy.daemon"
_PLIST_DST = Path.home() / "Library/LaunchAgents" / f"{_PLIST_LABEL}.plist"

_W = 340
_PAD = 14
_ISSUE_H = 44  # height the issue row adds to the panel
_RADIUS = 14.0
_FPS = 12
_STATS_INTERVAL = 30.0  # refresh while the panel is open
_ALERT_INTERVAL = 300.0  # background check that drives the "needs attention" cat

# Timeline geometry (points).
_TIME_W = 38          # right-aligned time column
_TEXT_X = _TIME_W + 12
_THUMB = (52, 33)     # every screenshot the same size, two headline lines tall
_ICON = 18
_ICON_STEP = 12       # overlapping app icons
_ROW_GAP = 12
_TIMELINE_MAX = 290   # taller than this, it scrolls (about three rows and a bit)
_FADE = 28            # older rows fade out under the top edge
_FULL_DASH_MIN = 45   # an hour's dash is fully lit at this many minutes
_FONT_DESIGN = "rounded"  # "" (SF Pro), "rounded" or "serif" for the headlines and "Today"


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


def gather_rows(conn: sqlite3.Connection, now: float) -> list[TimelineRow]:
    """Today's timeline rows, oldest first and the one you're in now last."""
    from snoopy.understand import day

    rows = day.today_rows(conn, now)
    cur = day.now_row(rows)
    rows.sort(key=lambda r: (r is cur, r.start))
    return [TimelineRow("now" if r is cur else datetime.fromtimestamp(r.start).strftime("%-I:%M"),
                        r.headline, r.apps, r.minutes, r.frame, _thumbnail(r.frame),
                        _thumbnail(r.frame_back), r is cur)
            for r in rows]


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


def gather_stats(db_path: Path, now: float | None = None, counts: bool = True) -> Stats:
    """Read the panel's numbers from the DB (read-only; safe while the daemon writes)."""
    from snoopy.collectors._sqlite_ro import connect_readonly
    from snoopy.health import missing_helpers, run_statuses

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
        problems = [s.name for s in statuses if s.status != "ok"]
        helpers = missing_helpers()
        problems += [f"helper:{h}" for h in helpers]
        stats.problems = tuple(problems)
        stats.issue = describe_issue(
            [(s.name, s.error) for s in statuses if s.status != "ok"], helpers,
        )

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
            stats.rows, stats.rows_ok = gather_rows(conn, now), True
        except Exception:  # noqa: BLE001 - a bad row must not break the panel
            import logging

            logging.getLogger(__name__).exception("timeline rows failed")
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return stats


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

    def mouseEntered_(self, _event):
        self.layer().setBackgroundColor_(
            AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.08).CGColor()
        )

    def mouseExited_(self, _event):
        self.layer().setBackgroundColor_(None)


class _IssueRow(_RowButton):
    """Shown under the tiles only while something needs attention: a soft
    aurora-tinted card rather than an alarm."""

    def initWithFrame_(self, frame):
        self = objc.super(_IssueRow, self).initWithFrame_title_detail_(frame, "", "")
        if self is None:
            return None
        from Quartz import CAGradientLayer

        w, h = frame[1]
        for sub in list(self.subviews()):
            sub.removeFromSuperview()
        self.layer().setCornerRadius_(10.0)
        tint = CAGradientLayer.layer()
        tint.setFrame_(((0, 0), (w, h)))
        tint.setCornerRadius_(10.0)
        tint.setStartPoint_((0.0, 0.5))
        tint.setEndPoint_((1.0, 0.5))
        tint.setColors_([_cg(_AURORA_PINK, 0.22), _cg(_AURORA_LILAC, 0.16)])
        tint.setBorderWidth_(0.5)
        tint.setBorderColor_(_cg(_AURORA_PINK, 0.35))
        self.layer().addSublayer_(tint)

        self._title = _label("", 12, AppKit.NSFontWeightMedium)
        self._title.setFrame_(((12, h / 2 - 17), (w - 70, 16)))  # button is flipped
        self._detail = _label("", 11)
        self._detail.setTextColor_(AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.65))
        self._detail.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
        self._detail.setFrame_(((12, h / 2 + 1), (w - 70, 14)))
        self._fix = _label("", 11, AppKit.NSFontWeightSemibold)
        self._fix.setAlignment_(AppKit.NSTextAlignmentCenter)
        self._fix.setFrame_(((w - 52, (h - 14) / 2 - 1), (40, 14)))
        pill = AppKit.NSView.alloc().initWithFrame_(((w - 54, (h - 20) / 2), (44, 20)))
        pill.setWantsLayer_(True)
        pill.layer().setCornerRadius_(10.0)
        pill.layer().setBackgroundColor_(
            AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.10).CGColor())
        self.addSubview_(pill)
        for v in (self._title, self._detail, self._fix):
            self.addSubview_(v)
        return self

    def mouseEntered_(self, _event):
        self.setAlphaValue_(0.85)

    def mouseExited_(self, _event):
        self.setAlphaValue_(1.0)

    def setIssue_(self, issue):
        title, detail, url = issue
        self._title.setStringValue_(title)
        self._detail.setStringValue_(detail)
        self._fix.setStringValue_("Fix" if url else "Log")


_INSTAGRAM_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs>
<linearGradient id="g" x1="0" y1="1" x2="1" y2="0"><stop offset="0" stop-color="#FEDA75"/>
<stop offset=".35" stop-color="#FA7E1E"/><stop offset=".6" stop-color="#D62976"/>
<stop offset="1" stop-color="#4F5BD5"/></linearGradient></defs>
<rect x="4" y="4" width="56" height="56" rx="15" fill="url(#g)"/>
<rect x="16" y="16" width="32" height="32" rx="9" fill="none" stroke="#fff" stroke-width="4"/>
<circle cx="32" cy="32" r="7.5" fill="none" stroke="#fff" stroke-width="4"/>
<circle cx="41.5" cy="22.5" r="2.4" fill="#fff"/></svg>"""

_icons: dict[str, object] = {}


def _app_icon(name: str):
    """The app's own icon (or a site's, for web apps with no Mac app)."""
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
    """One hour of today: dim when nothing happened, brighter the longer you
    spent on the row's things; the current hour of the "now" row glows."""
    if live:
        from Quartz import CABasicAnimation, CAGradientLayer

        view = _layer_view(frame, radius=1.5)
        g = CAGradientLayer.layer()
        g.setFrame_(((0, 0), frame[1]))
        g.setCornerRadius_(1.5)
        g.setStartPoint_((0.0, 0.5))
        g.setEndPoint_((1.0, 0.5))
        g.setColors_([_cg(_AURORA_MINT, 0.95), _cg(_AURORA_SKY, 0.95)])
        view.layer().addSublayer_(g)
        if not _reduce_motion():
            pulse = CABasicAnimation.animationWithKeyPath_("opacity")
            pulse.setFromValue_(1.0)
            pulse.setToValue_(0.35)
            pulse.setDuration_(0.8)
            pulse.setAutoreverses_(True)
            pulse.setRepeatCount_(1e9)
            g.addAnimation_forKey_(pulse, "pulse")
        return view
    alpha = 0.08 if minutes <= 0 else 0.18 + 0.57 * min(1.0, minutes / _FULL_DASH_MIN)
    return _layer_view(frame, _DASH_RGB, alpha, 1.5)


def build_timeline(rows: list[TimelineRow], width: float, hour_now: int):
    """A flipped view with one block per row; returns (view, height)."""
    view = _TimelineView.alloc().initWithFrame_(((0, 0), (width, 10)))
    y = 2.0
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
        head.setMaximumNumberOfLines_(3)
        head.cell().setTruncatesLastVisibleLine_(True)
        text_h = head.cell().cellSizeForBounds_(((0, 0), (text_w, 1000)))[1]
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

        dy = y + top_h + 7
        n = max(1, hours)
        dw = (width - _TEXT_X - 2 * (n - 1)) / n
        for h in range(n):
            live = r.now and h == hour_now
            m = r.minutes[h] if h < len(r.minutes) else 0.0
            view.addSubview_(_dash(((_TEXT_X + h * (dw + 2), dy), (dw, 3)), m, live))
        y = dy + 3 + _ROW_GAP
    height = max(y - _ROW_GAP + 4, 10)
    view.setFrameSize_((width, height))
    return view, height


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
    """Scrolls the timeline; rows scrolled up past the top fade into the
    panel instead of being cut off by a hard edge."""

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

    def scrollToBottom(self):
        doc = self.documentView()
        if doc is None:
            return
        y = max(0.0, doc.frame().size.height - self.contentView().bounds().size.height)
        self.contentView().scrollToPoint_((0, y))
        self.reflectScrolledClipView_(self.contentView())
        self._update_mask()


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
        self._panel_key = None

        self._item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
            AppKit.NSVariableStatusItemLength
        )
        btn = self._item.button()
        btn.setTarget_(self)
        btn.setAction_("toggle:")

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

        # Header: cat, name + status, recording switch.
        self._cat_view = AppKit.NSImageView.alloc().initWithFrame_(((_PAD, 12), (40, 40)))
        v.addSubview_(self._cat_view)
        title = _label("Snoopy", 13, AppKit.NSFontWeightSemibold)
        title.setFrame_(((64, 14), (130, 17)))
        v.addSubview_(title)
        self._status = _label("", 11, secondary=True)
        self._status.setFrame_(((64, 32), (130, 15)))
        v.addSubview_(self._status)
        self._switch = AppKit.NSSwitch.alloc().initWithFrame_(((_W - _PAD - 40, 21), (40, 22)))
        self._switch.setTarget_(self)
        self._switch.setAction_("onToggleDaemon:")
        v.addSubview_(self._switch)

        # Issue row (hidden unless something needs attention).
        self._issue_row = _IssueRow.alloc().initWithFrame_(
            ((_PAD, 64), (_W - 2 * _PAD, _ISSUE_H - 6)))
        self._issue_row.setTarget_(self)
        self._issue_row.setAction_("onFixIssue:")
        self._issue_row.setHidden_(True)
        v.addSubview_(self._issue_row)

        # "Today", with the date beside it, then the timeline.
        self._today = _label("Today", 16, AppKit.NSFontWeightSemibold)
        self._today.setFont_(_font(16, AppKit.NSFontWeightSemibold))
        v.addSubview_(self._today)
        self._date = _label("", 11)
        self._date.setTextColor_(AppKit.NSColor.tertiaryLabelColor())
        v.addSubview_(self._date)
        rw = _W - 2 * _PAD
        self._scroll = _FadingScroll.alloc().initWithFrame_(((_PAD, 0), (rw, 10)))
        v.addSubview_(self._scroll)
        self._empty = _label("Nothing yet today. Rows appear as Snoopy reads your day.", 12,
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
        self._issue_shown = False
        self._rows_key = None
        self._timeline_h = 0.0
        self._just_opened = False  # scroll to "now" when the panel opens
        self._layout()

    def _layout(self):
        """Stack the sections top-down and size the panel to fit."""
        y = 64 + (_ISSUE_H if self._issue_shown else 0)
        self._today.sizeToFit()
        tw = self._today.frame().size.width
        self._today.setFrameOrigin_((_PAD + 2, y + 4))
        self._date.setFrame_(((_PAD + tw + 8, y + 9), (_W - tw - 3 * _PAD, 15)))
        y += 34
        rw = _W - 2 * _PAD
        if self._timeline_h:
            h = min(self._timeline_h, _TIMELINE_MAX)
            self._scroll.setFrame_(((_PAD, y), (rw, h)))
            self._scroll.setHidden_(False)
            self._empty.setHidden_(True)
        else:
            h = 20
            self._scroll.setHidden_(True)
            self._empty.setHidden_(False)
            self._empty.setFrame_(((_PAD + 2, y), (rw, 16)))
        y += h + 8
        self._sep.setFrame_(((_PAD, y), (rw, 1)))
        # Their text (8 pt in) lines up with "Today"; the hover pill overhangs.
        self._journal_row.setFrameOrigin_((_PAD - 6, y + 8))
        self._quit_row.setFrameOrigin_((_PAD - 6, y + 34))
        self._panel_h = y + 34 + 24 + 8
        for view in (self._panel_bg, self._content, self._glow):
            view.setFrameSize_((_W, self._panel_h))

    def _layout_issue(self, issue):
        """Show/hide the issue row; the rest of the panel moves to fit."""
        show = issue is not None
        if show:
            self._issue_row.setIssue_(issue)
        if show == self._issue_shown:
            return
        self._issue_shown = show
        self._issue_row.setHidden_(not show)
        self._layout()

    def _update_timeline(self, rows, scroll_to_bottom=False):
        key = (datetime.now().hour, tuple(r.key() for r in rows))
        if key != self._rows_key:
            self._rows_key = key
            view, h = build_timeline(rows, _W - 2 * _PAD, datetime.now().hour)
            at_bottom = self._is_at_bottom()
            self._scroll.setDocumentView_(view)
            self._timeline_h = h if rows else 0.0
            self._layout()
            scroll_to_bottom = scroll_to_bottom or at_bottom
        if scroll_to_bottom:
            self._scroll.scrollToBottom()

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

    def _animate(self):
        state = self._current_state()
        now = time.monotonic()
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
        p = cat_icon.pose(state, t, reduce_motion=_reduce_motion())

        key = p.key()
        if key != self._icon_key:
            self._icon_key = key
            self._item.button().setImage_(cat_icon.render(p, mono=True, height=18))
        if self._panel.isVisible() and key != self._panel_key:
            self._panel_key = key
            self._cat_view.setImage_(cat_icon.render(p, mono=False, height=40))

    # ── Panel content ───────────────────────────────────────────────────

    def _update_header(self):
        self._switch.setState_(
            AppKit.NSControlStateValueOn if self._running else AppKit.NSControlStateValueOff
        )
        s = self._stats
        if not self._running:
            text = "Paused"
        elif self._problems:
            n = len(self._problems)
            text = f"Recording · {n} issue{'s' if n > 1 else ''}"
        else:
            text = "Recording"
        self._status.setStringValue_(text)
        self._layout_issue(s.issue if self._running and self._problems else None)

        self._date.setStringValue_(f"{datetime.now():%A, %-d %B}")
        if s.rows_ok:
            self._update_timeline(s.rows, scroll_to_bottom=self._just_opened)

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
        self._just_opened = True
        self._running = _is_running()
        self._update_training_ui()
        self._update_header()
        self._refresh_stats_async()
        self._panel_key = None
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

    @objc.typedSelector(b"v@:@")
    def onToggleDaemon_(self, sender):
        self._running = sender.state() == AppKit.NSControlStateValueOn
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
            import snoopy.config as config
            AppKit.NSWorkspace.sharedWorkspace().openURL_(
                AppKit.NSURL.fileURLWithPath_(str(config.LOG_PATH)))
        self._hide()

    def onOpenJournal_(self, _sender):
        import snoopy.config as config

        folder = config.DATA_DIR / "journal"
        entries = sorted(folder.glob("*.md")) if folder.exists() else []
        target = entries[-1] if entries else folder
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
        AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.fileURLWithPath_(str(target)))
        self._hide()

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
    signal.signal(signal.SIGINT, lambda *_: AppHelper.stopEventLoop())
    AppHelper.runEventLoop()


if __name__ == "__main__":
    main()
