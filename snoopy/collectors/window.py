"""Window collector — tracks active app, window title, input state, and display.

Logs one row per app/window switch. Each row includes:
- Which app and window title had focus
- How long you stayed there
- Whether you were typing or mousing when you left (keyboard_idle_s, mouse_idle_s)
- Which display/monitor the window was on
"""

import logging
import re
import subprocess
import time

import Quartz
from AppKit import NSScreen, NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.base import BaseCollector
from snoopy.collectors.system import display_asleep

log = logging.getLogger(__name__)

_CHROMIUM_BUNDLE_IDS = {
    "com.google.Chrome",
    "company.thebrowser.Browser",  # Arc
}

PRIVATE_WINDOW_TITLE = "(private window)"
# Title suffixes browsers add to private windows
_PRIVATE_TITLE_RE = re.compile(
    r"\((Incognito|Private Browsing)\)|— Private Browsing$|Private Browsing$"
)

_CHROMIUM_TAB_SCRIPTS = {
    "com.google.Chrome": (
        'tell application "Google Chrome"\n'
        f'if mode of front window is "incognito" then return "{PRIVATE_WINDOW_TITLE}"\n'
        'return title of active tab of front window\n'
        'end tell'
    ),
    "company.thebrowser.Browser": (
        'tell application "Arc" to get title of active tab of front window'
    ),
}


# osascript's error when macOS hasn't let this app control the browser
# (System Settings > Privacy & Security > Automation).
_NOT_AUTHORIZED = "-1743"


def _get_chromium_tab_title(bundle_id: str) -> tuple[str, bool]:
    """(active tab title, allowed) from a Chromium browser via AppleScript.
    ``allowed`` is False when macOS refused the Automation permission, so the
    caller can say so rather than log a blank title."""
    script = _CHROMIUM_TAB_SCRIPTS.get(bundle_id)
    if not script:
        return "", True
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=1,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "", True
    if result.returncode == 0:
        return result.stdout.strip(), True
    return "", _NOT_AUTHORIZED not in result.stderr

# CGEventSource event type constants
_kCGEventKeyDown = 10
_kCGEventMouseMoved = 5


def _get_keyboard_idle() -> float:
    """Seconds since last keyboard event."""
    return Quartz.CGEventSourceSecondsSinceLastEventType(
        Quartz.kCGEventSourceStateCombinedSessionState,
        _kCGEventKeyDown,
    )


def _get_mouse_idle() -> float:
    """Seconds since last mouse movement."""
    return Quartz.CGEventSourceSecondsSinceLastEventType(
        Quartz.kCGEventSourceStateCombinedSessionState,
        _kCGEventMouseMoved,
    )


def _get_display_for_window(bounds: dict) -> str:
    """Determine which display a window is on based on its position."""
    if not bounds:
        return ""
    win_x = bounds.get("X", 0)
    win_y = bounds.get("Y", 0)
    win_cx = win_x + bounds.get("Width", 0) / 2
    win_cy = win_y + bounds.get("Height", 0) / 2

    for screen in NSScreen.screens():
        frame = screen.frame()
        sx, sy = frame.origin.x, frame.origin.y
        sw, sh = frame.size.width, frame.size.height
        if sx <= win_cx <= sx + sw and sy <= win_cy <= sy + sh:
            name = screen.localizedName()
            return str(name) if name else "unknown"
    return ""


class WindowCollector(BaseCollector):
    name = "window"
    interval = config.WINDOW_INTERVAL

    def setup(self) -> None:
        self._last_app: str | None = None
        self._last_title: str | None = None
        self._last_bundle: str | None = None
        self._last_display: str = ""
        self._last_ts: float = 0.0
        self._last_tick: float = 0.0
        self._active_s: float = 0.0

    def teardown(self) -> None:
        """On shutdown or restart, write out the window that's still open:
        otherwise everything since its last piece is lost."""
        self._close_current(time.time())

    def _tick_active(self, now: float) -> None:
        """Credit the time since the last poll to the current window if the
        user touched keyboard or mouse recently; duration_s alone counts
        hours spent away from the desk with the window still focused."""
        if self._last_tick:
            idle = min(_get_keyboard_idle(), _get_mouse_idle())
            if idle < config.WINDOW_ACTIVE_IDLE_S:
                self._active_s += min(now - self._last_tick, config.WINDOW_ACTIVE_IDLE_S)
        self._last_tick = now

    def _close_current(self, end: float) -> None:
        """End the open window row at ``end`` and forget it."""
        if self._last_app:
            self._emit_previous(end, _get_keyboard_idle(), _get_mouse_idle())
        self._last_app = self._last_title = None
        self._last_ts = 0.0

    def collect(self) -> None:
        now = time.time()
        # Asleep between polls (lid closed, or DarkWake maintenance cycles):
        # the focused window did not keep running for those hours. End its
        # row at the last poll we saw; a fresh row starts below.
        if self._last_tick and now - self._last_tick > config.WINDOW_SLEEP_GAP_S:
            self._close_current(self._last_tick)
            self._last_tick = now
        # Display off (idle sleep, a DarkWake with the lid shut, or a call
        # left open by the bed overnight): nobody is using the window.
        # Background work (Claude Code, shells) is logged by its own collectors.
        if display_asleep():
            self._close_current(now)
            self._last_tick = now
            return

        workspace = NSWorkspace.sharedWorkspace()
        active = workspace.activeApplication()
        if not active:
            return

        app_name = active.get("NSApplicationName", "")
        bundle_id = active.get("NSApplicationBundleIdentifier", "")
        pid = active.get("NSApplicationProcessIdentifier", 0)
        title, bounds = self._get_frontmost_window_info(pid)

        # Full-screen browser windows (a video, say) have no window name:
        # ask the browser for the tab (needs the Automation permission).
        if not title and bundle_id in _CHROMIUM_BUNDLE_IDS:
            title, allowed = _get_chromium_tab_title(bundle_id)
            permissions.note("Automation", app_name, allowed)

        # Never record what is open in private / incognito windows
        if title and _PRIVATE_TITLE_RE.search(title):
            title = PRIVATE_WINDOW_TITLE

        # Strip browser audio indicator (🔊) from titles
        if title and "🔊" in title:
            title = title.replace("🔊", "").strip()

        now = time.time()
        self._tick_active(now)

        # Lock screen / screensaver: close out the previous window without
        # crediting it (or the lock screen itself) with the time away.
        if app_name in config.WINDOW_EXCLUDED_APPS:
            self._close_current(now)
            return

        same = app_name == self._last_app and (
            title == self._last_title
            or (not title and self._last_title))  # title flicker: keep the real title
        if same:
            # A long stretch in one window is written in pieces, so the log
            # (and the timeline built from it) knows where you are now
            # rather than only once you switch away.
            if self._last_ts and now - self._last_ts >= config.WINDOW_CHECKPOINT_S:
                self._emit_previous(now, _get_keyboard_idle(), _get_mouse_idle())
                self._last_ts = now
            return

        # Snapshot input state at the moment of switch
        kb_idle = _get_keyboard_idle()
        mouse_idle = _get_mouse_idle()
        display = _get_display_for_window(bounds)

        self._emit_previous(now, kb_idle, mouse_idle)

        self._last_app = app_name
        self._last_title = title
        self._last_bundle = bundle_id
        self._last_display = display
        self._last_ts = now
        self._active_s = 0.0

    def _emit_previous(self, now: float, kb_idle: float, mouse_idle: float) -> None:
        """Emit the *previous* window's event with duration and input state at departure."""
        duration = now - self._last_ts if self._last_ts else 0.0
        if self._last_app and self._last_ts:
            self.buffer.push(Event(
                table="window_events",
                columns=[
                    "timestamp", "app_name", "window_title", "bundle_id",
                    "duration_s", "keyboard_idle_s", "mouse_idle_s", "display_id",
                    "active_s",
                ],
                values=(
                    self._last_ts, self._last_app, self._last_title, self._last_bundle,
                    duration, kb_idle, mouse_idle, self._last_display,
                    min(self._active_s, duration),
                ),
            ))
        self._active_s = 0.0

    @staticmethod
    def _get_frontmost_window_info(app_pid: int = 0) -> tuple[str, dict]:
        """Get the title and bounds of the frontmost window.

        If app_pid is given, only consider windows owned by that process.
        This prevents reading a stale title from the previously-focused app
        right after Cmd+Tab.
        """
        windows = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        )
        if not windows:
            return ("", {})
        for win in windows:
            if win.get(Quartz.kCGWindowLayer, -1) == 0:
                if app_pid and win.get(Quartz.kCGWindowOwnerPID, 0) != app_pid:
                    continue
                title = win.get(Quartz.kCGWindowName, "") or ""
                bounds = win.get(Quartz.kCGWindowBounds, {})
                return (title, dict(bounds) if bounds else {})
        return ("", {})
