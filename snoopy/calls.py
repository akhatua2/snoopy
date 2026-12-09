"""Record calls by themselves: start when a call starts, stop when it ends.

Two signals, both from macOS: Core Audio says which processes hold the
microphone (the orange dot), and the window list says what's open, including
windows in the background, minimized or on another desktop.

Start: a call app has held the mic for START_S, and while it did, its call
window showed up at least once ("Meet - abc-defg-hij", "… - WhatsApp video
call", Zoom's meeting window). FaceTime needs no window: macOS only runs its
call service (avconferenced) during calls. The window only has to appear
once, so switching tabs or sharing your screen right after joining is fine.

Stop: END_S after the call is over, by a signal that ends with the call.
  Meet       the browser lets go of the mic. Not the tab title: it stays
             "Meet - …" after you leave (once for 17 hours).
  Zoom       the mic is free and every meeting window has closed (sharing
             your screen hides the main one; the share toolbar counts)
  WhatsApp   the mic is free and the call window has closed
  FaceTime   the call service lets go of the mic
Calls keep the mic while you're muted (that's how they warn you that you're
talking on mute), so muting doesn't end a call.

Any recording going when a call ends is stopped, even one you started by
hand. If you stop a recording yourself during a call, it waits for the next
call. You tell the people on the call.
"""

from __future__ import annotations

import re

from snoopy.collectors.zoom import is_meeting_window

START_S = 5.0
END_S = 30.0

_BROWSERS = ("com.google.Chrome", "com.apple.Safari", "com.apple.WebKit", "company.thebrowser.",
             "com.microsoft.edgemac", "org.mozilla.firefox", "com.brave.Browser")
_BROWSER_NAMES = ("Google Chrome", "Safari", "Arc", "Microsoft Edge", "Firefox", "Brave Browser")
_MEET = re.compile(r"^Meet [-–] \S")
_WHATSAPP_CALL = re.compile(r" - WhatsApp (voice|video) call$")


def _clean(name: str) -> str:
    """WhatsApp's name starts with an invisible left-to-right mark."""
    return name.replace("‎", "").strip()


KINDS = ("Zoom", "FaceTime", "WhatsApp", "Meet")


def on_mic(kind: str, apps: list[tuple[str, str]]) -> bool:
    """Whether the app for this kind of call holds the mic. `apps` is
    (name, bundle id) per process on the mic (audio.input_apps)."""
    names = {_clean(n) for n, _ in apps}
    bundles = {b for _, b in apps if b}

    def has(prefixes) -> bool:
        return any(b.startswith(prefixes) for b in bundles)

    if kind == "Zoom":
        return has(("us.zoom.",)) or bool(names & {"zoom.us", "Zoom"})
    if kind == "FaceTime":
        return "avconferenced" in names or has(("com.apple.FaceTime",))
    if kind == "WhatsApp":
        return has(("net.whatsapp.",)) or "WhatsApp" in names
    if kind == "Meet":
        return has(_BROWSERS) or any(n.startswith(_BROWSER_NAMES) for n in names)
    return False


def window_open(kind: str, windows: list[dict]) -> bool:
    """Whether this kind of call shows its call window (CGWindowList info,
    which includes windows in the background or minimized)."""
    def owned(owners):
        return [w for w in windows if _clean(w.get("kCGWindowOwnerName", "")) in owners]

    if kind == "Zoom":
        for w in owned({"zoom.us", "Zoom"}):
            title = w.get("kCGWindowName", "") or ""
            b = w.get("kCGWindowBounds") or {}
            if "zoom share toolbar" in title or is_meeting_window(
                    title, w.get("kCGWindowLayer", -1), b.get("Width", 0), b.get("Height", 0)):
                return True
        return False
    if kind == "WhatsApp":
        return any(_WHATSAPP_CALL.search(_clean(w.get("kCGWindowName", "") or ""))
                   for w in owned({"WhatsApp"}))
    if kind == "Meet":
        return any(_MEET.match(w.get("kCGWindowName", "") or "")
                   for w in owned(set(_BROWSER_NAMES)))
    return False


def still_on(kind: str, apps: list[tuple[str, str]], windows: list[dict]) -> bool:
    """A call that has started is still on (see the stop rules above)."""
    if on_mic(kind, apps):
        return True
    return kind in ("Zoom", "WhatsApp") and window_open(kind, windows)


class CallWatch:
    """Call `see` every few seconds with the processes on the mic, the
    window list and whether a recording is going. It answers "start",
    "stop" or None."""

    def __init__(self):
        self.call: str | None = None  # the kind of call on the mic
        self._real = False            # its call window has shown up (or FaceTime)
        self._since = 0.0             # when it took the mic
        self._last = -1e9             # last time it was on
        self._tied = False            # the recording going now spans this call
        self._skip = False            # you stopped it during this call

    def see(self, t: float, apps: list[tuple[str, str]], windows: list[dict],
            recording: bool) -> str | None:
        if self.call is None:
            self.call = next((k for k in KINDS if on_mic(k, apps)), None)
            self._since, self._real = t, False
        if self.call is None:
            return None
        kind = self.call
        if self._real:
            alive = still_on(kind, apps, windows)
        else:
            alive = on_mic(kind, apps)
            if alive and (kind == "FaceTime" or window_open(kind, windows)):
                self._real = True
        if alive:
            self._last = t
        if not recording:
            self._tied = False
        if not alive:
            if t - self._last < END_S and self._real:
                return None           # a dropped connection may come back
            stop = self._real and recording and self._tied
            self.__init__()
            return "stop" if stop else None
        if self._real and recording:
            self._tied = True
        if (self._real and not recording and not self._skip
                and t - self._since >= START_S):
            self._tied = True
            return "start"
        return None

    def stopped_by_you(self) -> None:
        """A click on stop: leave this call alone."""
        if self.call is not None:
            self._skip = True
        self._tied = False
