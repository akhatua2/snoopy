"""Playing collector: which browser tabs are making sound, in front or not.

When the speakers are in use, each Chromium browser's tab strip is read
through Accessibility: Chrome labels a tab that plays sound "… - Audio
playing", including tabs in windows behind others. (The 🔊 Chrome sometimes
adds to window titles is not reliable: it was missing while a tab played
beside a focused editor.) The browser is then asked for that tab's address,
skipping private windows, which are never recorded.

Logs one row per continuous stretch of playing, like the window log: a long
stretch is written in pieces so the timeline knows about it as it goes.
"""

import logging
import re
import subprocess
import time
from dataclasses import dataclass, field

from AppKit import NSRunningApplication
from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
)

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.audio import _get_default_device, _is_device_running
from snoopy.collectors.base import BaseCollector
from snoopy.screen.privacy import _ARC, _CHROMIUM

log = logging.getLogger(__name__)

_PLAYING = " - Audio playing"
_STATE_RE = re.compile(r" - (Audio playing|Audio muted|Inactive tab.*|Memory usage.*)$")
_NOT_AUTHORIZED = "-1743"

# Every tab of every non-private window: <title>\t<url>. The separator is
# set outside the tell block: inside it, `tab` means a browser tab.
_SCRIPT = """set sep to character id 9
tell application id "{bundle}"
  set out to ""
  repeat with w in windows
    if not ({private_expr}) then
      repeat with t in tabs of w
        set out to out & (title of t) & sep & (URL of t) & linefeed
      end repeat
    end if
  end repeat
  return out
end tell"""


def clean_title(label: str) -> str:
    """A tab's own title from its accessibility label."""
    while (m := _STATE_RE.search(label)):
        label = label[:m.start()]
    return label.strip()


def _attr(element, name):
    err, value = AXUIElementCopyAttributeValue(element, name, None)
    return value if err == 0 else None


def playing_tabs(pid: int) -> list[str]:
    """Titles of the tabs labelled as playing sound, in every window."""
    out: list[str] = []

    def walk(e, depth: int) -> None:
        role = _attr(e, "AXRole") or ""
        if role == "AXWebArea" or depth > 12:
            return  # the page itself: tabs are never in there
        if role in ("AXRadioButton", "AXTab"):
            label = _attr(e, "AXTitle") or ""
            if _PLAYING in label:
                out.append(clean_title(label))
            return
        for child in _attr(e, "AXChildren") or []:
            walk(child, depth + 1)

    for window in _attr(AXUIElementCreateApplication(pid), "AXWindows") or []:
        walk(window, 0)
    return out


def parse(text: str) -> dict[str, str]:
    """title -> url of the tabs in the browser's answer (non-private only)."""
    out = {}
    for line in text.splitlines():
        title, sep, url = line.partition("\t")
        if sep:
            out.setdefault(title.strip(), url.strip())
    return out


def _tabs(bundle: str) -> tuple[dict[str, str], bool]:
    """(title -> url of non-private tabs, allowed) from the browser itself."""
    expr = "incognito of w" if bundle == _ARC else '(mode of w) is "incognito"'
    try:
        res = subprocess.run(["osascript", "-e", _SCRIPT.format(bundle=bundle, private_expr=expr)],
                             capture_output=True, text=True, timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        return {}, True
    if res.returncode != 0:
        return {}, _NOT_AUTHORIZED not in res.stderr
    return parse(res.stdout), True


def _speakers_in_use() -> bool:
    device = _get_default_device(is_input=False)
    return bool(device) and _is_device_running(device)


@dataclass
class Spans:
    """Continuous stretches of each (app, bundle, title, url) playing.
    Fed what is playing at each poll; hands back finished pieces as
    (start, app, bundle, title, url, seconds)."""
    checkpoint_s: float = config.WINDOW_CHECKPOINT_S
    sleep_gap_s: float = config.WINDOW_SLEEP_GAP_S
    open: dict[tuple, list[float]] = field(default_factory=dict)  # key -> [start, last seen]
    last_poll: float = 0.0

    def update(self, now: float, playing: set[tuple]) -> list[tuple]:
        out = []
        if self.last_poll and now - self.last_poll > self.sleep_gap_s:
            out += self.close(self.last_poll)  # asleep in between: it stopped then
        for key, (start, seen) in list(self.open.items()):
            if key not in playing:
                out.append((start, *key, seen - start))
                del self.open[key]
            elif now - start >= self.checkpoint_s:
                out.append((start, *key, now - start))
                self.open[key] = [now, now]
        for key in playing:
            if key in self.open:
                self.open[key][1] = now
            else:
                self.open[key] = [now, now]
        self.last_poll = now
        return [p for p in out if p[-1] > 0]

    def close(self, end: float) -> list[tuple]:
        out = [(start, *key, max(0.0, min(end, seen) - start))
               for key, (start, seen) in self.open.items()]
        self.open.clear()
        return [p for p in out if p[-1] > 0]


class PlayingCollector(BaseCollector):
    name = "playing"
    interval = config.PLAYING_INTERVAL

    def setup(self) -> None:
        self._spans = Spans()

    def teardown(self) -> None:
        self._emit(self._spans.close(time.time()))

    def collect(self) -> None:
        now = time.time()
        playing: set[tuple] = set()
        if _speakers_in_use():  # nothing to look for in silence, and it's cheap
            for bundle in (*_CHROMIUM, _ARC):
                for app in NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle):
                    playing |= self._playing_in(app, bundle)
        self._emit(self._spans.update(now, playing))

    def _playing_in(self, app, bundle: str) -> set[tuple]:
        name = app.localizedName() or bundle
        trusted = bool(AXIsProcessTrusted())
        permissions.note("Accessibility", name, trusted)
        titles = playing_tabs(app.processIdentifier()) if trusted else []
        if not titles:
            return set()
        tabs, allowed = _tabs(bundle)
        permissions.note("Automation", name, allowed)
        # A playing tab not in the browser's list of non-private tabs is in
        # a private window (or closed since): never recorded.
        return {(name, bundle, t, tabs[t]) for t in titles if t in tabs}

    def _emit(self, pieces: list[tuple]) -> None:
        for start, app, bundle, title, url, seconds in pieces:
            self.buffer.push(Event(
                table="playing_events",
                columns=["timestamp", "app_name", "bundle_id", "window_title", "url",
                         "duration_s"],
                values=(start, app, bundle, title, url, seconds),
            ))
