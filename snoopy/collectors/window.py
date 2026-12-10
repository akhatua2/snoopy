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
from ApplicationServices import (
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementSetAttributeValue,
)

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.base import BaseCollector
from snoopy.collectors.system import display_asleep
from snoopy.screen import privacy

log = logging.getLogger(__name__)

_CHROMIUM_BUNDLE_IDS = {
    "com.google.Chrome",
    "company.thebrowser.Browser",  # Arc
    "com.brave.Browser",
    "com.microsoft.edgemac",
}

PRIVATE_WINDOW_TITLE = "(private window)"
# Title suffixes browsers add to private windows
_PRIVATE_TITLE_RE = re.compile(
    r"\((Incognito|Private Browsing)\)|— Private Browsing$|Private Browsing$|InPrivate"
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
# Brave and Edge share Chrome's dictionary (Edge calls its private windows
# InPrivate, but its "mode" is still "incognito").
for _bundle, _app in (("com.brave.Browser", "Brave Browser"),
                      ("com.microsoft.edgemac", "Microsoft Edge")):
    _CHROMIUM_TAB_SCRIPTS[_bundle] = _CHROMIUM_TAB_SCRIPTS["com.google.Chrome"].replace(
        "Google Chrome", _app)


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

_AX_DEPTH = 14


def _ax(e, attr):
    err, v = AXUIElementCopyAttributeValue(e, attr, None)
    return v if err == 0 else None


def _page_title(pid: int) -> str:
    """The title of the page inside an app's focused window, for apps whose
    window is only named after the app (Claude: "Claude", where the page says
    which session is open). Electron apps build their accessibility tree only
    once asked to, which AXManualAccessibility does."""
    app = AXUIElementCreateApplication(pid)
    AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
    win = _ax(app, "AXFocusedWindow")
    # Depth-first: the window's own page comes before any it embeds (a
    # browser pane beside the chat), in tree order.
    stack = [(win, 0)] if win is not None else []
    while stack:
        e, depth = stack.pop()
        if _ax(e, "AXRole") == "AXWebArea":
            return str(_ax(e, "AXTitle") or "")
        if depth < _AX_DEPTH:
            stack += [(c, depth + 1) for c in reversed(list(_ax(e, "AXChildren") or []))]
    return ""


_MAIL_BUNDLE = "com.apple.mail"
_MAIL_REFRESH_S = 5.0  # reading the selected email costs ~0.2 s of AX calls
# Parts of the message list that hold no list of emails: not searched.
_MAIL_SKIP_ROLES = {"AXOutline", "AXRow", "AXWebArea", "AXToolbar"}
_MAIL_WHEN_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}\s?[AP]M|Yesterday|Monday|Tuesday|Wednesday|Thursday|Friday|"
    r"Saturday|Sunday|\d{1,2}/\d{1,2}/\d{2,4})$")


def _mail_open_email(pid: int) -> str:
    """The email selected in Mail's message list, as "subject — sender
    (mailbox)": Mail's window only names the mailbox ("All Inboxes")."""
    app = AXUIElementCreateApplication(pid)
    win = _ax(app, "AXFocusedWindow")
    stack = [(win, 0)] if win is not None else []
    table = None
    while stack and table is None:
        e, depth = stack.pop()
        role = _ax(e, "AXRole")
        if role == "AXTable":
            table = e
        elif role not in _MAIL_SKIP_ROLES and depth < 8:
            stack += [(c, depth + 1) for c in reversed(list(_ax(e, "AXChildren") or []))]
    rows = list(_ax(table, "AXSelectedRows") or []) if table is not None else []
    if not rows:
        return ""
    texts: list[str] = []
    stack = [(rows[0], 0)]
    while stack and len(texts) < 5:
        e, depth = stack.pop()
        if _ax(e, "AXRole") == "AXStaticText":
            v = _ax(e, "AXValue")
            if isinstance(v, str) and v.strip():
                texts.append(v.strip())
        elif depth < 4:
            stack += [(c, depth + 1) for c in reversed(list(_ax(e, "AXChildren") or []))]
    # The row reads: sender, [mailbox,] when, subject, preview.
    when = next((i for i, t in enumerate(texts) if _MAIL_WHEN_RE.match(t)), -1)
    if when < 1 or when + 1 >= len(texts):
        return ""
    sender, subject = texts[0], texts[when + 1]
    mailbox = f" ({texts[1]})" if when == 2 else ""
    return f"{subject} — {sender}{mailbox}"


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


def _screens() -> list[tuple[str, float, float, float, float]]:
    """Each screen's name and bounds, measured like window bounds are: from
    the top-left of the main screen, y growing downward. NSScreen frames
    grow upward from the bottom instead, so they matched only screens level
    with the main one; a screen above or below got no window rows at all."""
    out = []
    for screen in NSScreen.screens():
        did = screen.deviceDescription().get("NSScreenNumber")
        if did is None:
            continue
        b = Quartz.CGDisplayBounds(int(did))
        name = screen.localizedName()
        out.append((str(name) if name else "unknown",
                    b.origin.x, b.origin.y, b.size.width, b.size.height))
    return out


def display_of(bounds: dict, screens: list[tuple[str, float, float, float, float]]) -> str:
    """The screen holding the middle of a window, or "" when none does."""
    if not bounds:
        return ""
    cx = bounds.get("X", 0) + bounds.get("Width", 0) / 2
    cy = bounds.get("Y", 0) + bounds.get("Height", 0) / 2
    for name, x, y, w, h in screens:
        if x <= cx <= x + w and y <= cy <= y + h:
            return name
    return ""


def _get_display_for_window(bounds: dict) -> str:
    """Determine which display a window is on based on its position."""
    return display_of(bounds, _screens()) if bounds else ""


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
        self._private = privacy.PrivateWindows()
        self._mail_email: str = ""
        self._mail_read_ts: float = 0.0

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

        # A window named only after its app, or not at all, says nothing: read the page
        # inside it (which Claude session, which Slack channel).
        if title in (app_name, "") and pid and bundle_id not in _CHROMIUM_BUNDLE_IDS:
            title = _page_title(pid) or title

        # Mail's window names the mailbox; the open email is what's read.
        if bundle_id == _MAIL_BUNDLE and pid:
            if now - self._mail_read_ts >= _MAIL_REFRESH_S:
                self._mail_email = _mail_open_email(pid)
                self._mail_read_ts = now
            title = self._mail_email or title

        # Never record what is open in private / incognito windows. Chrome
        # doesn't say so in the window's name: ask the browser (cached per
        # window), as the screenshots do.
        if (title and _PRIVATE_TITLE_RE.search(title)) or (
                bundle_id in privacy.BROWSERS
                and self._private.is_private(privacy.front_window(pid, bundle_id))):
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
