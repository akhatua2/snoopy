"""snoopy menu bar: the Peek cat icon plus a compact status panel.

Menu-bar icon: a template image of the cat (adapts to light/dark menu bars)
whose animation reflects state: recording, starting, thinking (Linus
training), paused, or needs attention (a collector is erroring or a helper
binary is missing).

Panel: recording toggle, today's stats, any issue that needs fixing, journal, quit.
It borrows the app icon's aurora palette, muted.
"""

import os
import signal
import sqlite3
import subprocess
import threading
import time
import warnings
from dataclasses import dataclass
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

_W = 260
_PAD = 14
_ISSUE_H = 44  # height the issue row adds to the panel
_PANEL_H = 188
_RADIUS = 14.0
_FPS = 12
_STATS_INTERVAL = 30.0  # refresh while the panel is open
_ALERT_INTERVAL = 300.0  # background check that drives the "needs attention" cat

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
        left = _label(title, 13)
        left.setFrame_(((8, (h - 17) / 2), (w - 70, 17)))
        self.addSubview_(left)
        if detail:
            right = _label(detail, 12, secondary=True)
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
        h = _PANEL_H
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

        # Today's stats: three tiles.
        gap, top, th = 6, 64, 46
        tw = (_W - 2 * _PAD - 2 * gap) / 3
        self._tiles = []
        for i, caption in enumerate(("events today", "healthy", "on disk")):
            tile = AppKit.NSView.alloc().initWithFrame_(((_PAD + i * (tw + gap), top), (tw, th)))
            tile.setWantsLayer_(True)
            tile.layer().setCornerRadius_(8.0)
            tile.layer().setBackgroundColor_(
                AppKit.NSColor.labelColor().colorWithAlphaComponent_(0.06).CGColor()
            )
            # Centred in both directions; the tile's own layer is not flipped.
            value = _label("–", 13, AppKit.NSFontWeightMedium)
            value.setAlignment_(AppKit.NSTextAlignmentCenter)
            value.setFrame_(((4, th / 2 + 1), (tw - 8, 17)))
            cap = _label(caption, 10, secondary=True)
            cap.setAlignment_(AppKit.NSTextAlignmentCenter)
            cap.setLineBreakMode_(AppKit.NSLineBreakByClipping)
            cap.setFrame_(((4, th / 2 - 15), (tw - 8, 14)))
            tile.addSubview_(value)
            tile.addSubview_(cap)
            v.addSubview_(tile)
            self._tiles.append(value)

        # Issue row (hidden unless something needs attention); views below
        # it slide down by _ISSUE_H when it shows.
        self._issue_row = _IssueRow.alloc().initWithFrame_(
            ((_PAD, 116), (_W - 2 * _PAD, _ISSUE_H - 6)))
        self._issue_row.setTarget_(self)
        self._issue_row.setAction_("onFixIssue:")
        self._issue_row.setHidden_(True)
        v.addSubview_(self._issue_row)

        v.addSubview_(_separator(120))


        rw = _W - 2 * _PAD
        journal = _RowButton.alloc().initWithFrame_title_detail_(
            ((_PAD, 128), (rw, 24)), "Open journal", ""
        )
        journal.setTarget_(self)
        journal.setAction_("onOpenJournal:")
        v.addSubview_(journal)
        quit_row = _RowButton.alloc().initWithFrame_title_detail_(
            ((_PAD, 154), (rw, 24)), "Quit Snoopy", "⌘Q"
        )
        quit_row.setTarget_(self)
        quit_row.setAction_("onQuit:")
        quit_row.setKeyEquivalent_("q")
        quit_row.setKeyEquivalentModifierMask_(AppKit.NSEventModifierFlagCommand)
        v.addSubview_(quit_row)

        self._content, self._panel_bg = v, bg
        self._base_frames = [(sub, sub.frame()) for sub in v.subviews()]
        self._issue_shown = False

    def _layout_issue(self, issue):
        """Show/hide the issue row, sliding the rest of the panel to fit."""
        show = issue is not None
        if show:
            self._issue_row.setIssue_(issue)
        if show == self._issue_shown:
            return
        self._issue_shown = show
        self._issue_row.setHidden_(not show)
        dy = _ISSUE_H if show else 0
        for sub, ((x, y), size) in self._base_frames:
            if sub is not self._issue_row and y >= 116:
                sub.setFrame_(((x, y + dy), size))
        self._panel_h = _PANEL_H + dy
        for view in (self._panel_bg, self._content):
            view.setFrameSize_((_W, self._panel_h))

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

        events, healthy, stored = self._tiles
        events.setStringValue_("–" if s.events_today is None else f"{s.events_today:,}")
        healthy.setStringValue_(
            "–" if s.collectors_total is None else f"{s.collectors_ok}/{s.collectors_total}"
        )
        stored.setStringValue_("–" if s.db_bytes is None else format_bytes(s.db_bytes))

    def _refresh_stats_async(self, counts=True):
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

    def _update_training_ui(self):
        # Training has no panel UI for now; the cat still thinks while it runs.
        from linus.sync import is_training

        self._training_active = is_training()

    # ── Show / hide ─────────────────────────────────────────────────────

    def _show(self):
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
