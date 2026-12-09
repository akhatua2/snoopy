"""Zoom collector — tracks meeting sessions, participants, and meeting state.

Uses two data sources:
- NSWorkspace to check if Zoom is the active/focused app (free, no subprocess)
- osascript to scrape participant names + audio status from Accessibility
  (only runs when Zoom is focused AND in a meeting)
- Quartz CGWindowList for background-safe meeting detection and state
  (screen sharing, transcript, breakout rooms — works without focus)

Emits events on:
- Meeting start/end
- Participant list changes (joins/leaves/audio status changes)
"""

import ctypes
import ctypes.util
import json
import logging
import subprocess
import time

import Quartz
from AppKit import NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_ZOOM_BUNDLE = "us.zoom.xos"


def is_meeting_window(title: str, layer: int, width: float, height: float) -> bool:
    """A Zoom window that means a meeting is on: "Zoom Meeting", or a big
    normal window named after the meeting's topic."""
    return title == "Zoom Meeting" or (
        bool(title) and title not in (
            "Zoom Workplace", "Login", "Settings", "Zoom Client Healthcheck",
            "Menu Window", "Reactions",
            "Select a window or an application that you want to share",
        )
        and "zoom share" not in title
        and "zoom floating" not in title
        and layer == 0 and width > 400 and height > 300
    )


_SCRAPE_INTERVAL_S = 300

_PARTICIPANT_SCRIPT = '''
tell application "System Events"
    tell (first process whose bundle identifier is "us.zoom.xos")
        set winCount to count of windows
        set results to {}
        repeat with i from 1 to winCount
            set uiElements to every UI element of window i
            repeat with elem in uiElements
                try
                    set elemRole to role of elem
                    if elemRole is "AXTabGroup" then
                        set elemDesc to description of elem
                        set end of results to elemDesc
                    end if
                end try
            end repeat
        end repeat
        return results
    end tell
end tell
'''


def _zoom_is_frontmost() -> bool:
    """Check if Zoom is the active (focused) app via NSWorkspace."""
    active = NSWorkspace.sharedWorkspace().activeApplication()
    if not active:
        return False
    return active.get("NSApplicationBundleIdentifier", "") == _ZOOM_BUNDLE


def _zoom_pids() -> set[int]:
    return {
        app.processIdentifier()
        for app in NSWorkspace.sharedWorkspace().runningApplications()
        if app.bundleIdentifier() == _ZOOM_BUNDLE
    }


_libproc = ctypes.CDLL(ctypes.util.find_library("proc"))
_PATH_MAX = 4 * 1024  # PROC_PIDPATHINFO_MAXSIZE in <libproc.h>


def _app_running(bundle_dir: bytes) -> bool:
    """Whether any process runs from inside this app, from the kernel's process
    table (about 1.5 ms). NSWorkspace's list of running apps doesn't update on a
    thread without a run loop (see applifecycle)."""
    count = _libproc.proc_listallpids(None, 0)
    while True:
        pids = (ctypes.c_int * count)()
        filled = _libproc.proc_listallpids(pids, ctypes.sizeof(pids))
        if filled < count:
            break
        count *= 2  # more processes started meanwhile; ask again with room
    path = ctypes.create_string_buffer(_PATH_MAX)
    return any(_libproc.proc_pidpath(pid, path, _PATH_MAX) > 0 and bundle_dir in path.value
               for pid in pids[:filled])


def _get_zoom_windows() -> dict:
    """Get Zoom meeting state from Quartz window list (works in background)."""
    # The list holds every window on the Mac, menus and shadows included
    # (1,345 on one Mac), and reading it cost 20-80 ms every 15 s. No Zoom,
    # no meeting: skip it.
    if not _app_running(b"/zoom.us.app/"):
        return {}
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionAll,
        Quartz.kCGNullWindowID,
    )
    if not windows:
        return {}

    state = {
        "in_meeting": False,
        "meeting_topic": "",
        "screen_sharing": False,
        "transcript": False,
        "breakout_rooms": "",
    }

    # Match by bundle id via PID: Zoom renamed its process from "zoom.us" to
    # "Zoom" on Nov 9, 2026, and the name match silently stopped working.
    zoom_pids = _zoom_pids()

    for w in windows:
        if w.get("kCGWindowOwnerPID") not in zoom_pids and \
                w.get("kCGWindowOwnerName", "") not in ("zoom.us", "Zoom"):
            continue
        title = w.get("kCGWindowName", "") or ""
        bounds = w.get("kCGWindowBounds", {})
        width = bounds.get("Width", 0) if bounds else 0
        height = bounds.get("Height", 0) if bounds else 0
        if width == 0 or height == 0:
            continue

        if is_meeting_window(title, w.get("kCGWindowLayer", -1), width, height):
            state["in_meeting"] = True
            if title != "Zoom Meeting":
                state["meeting_topic"] = title
        if "zoom share toolbar" in title:
            state["screen_sharing"] = True
        if title == "Transcript":
            state["transcript"] = True
        if title.startswith("Breakout rooms"):
            state["breakout_rooms"] = title

    return state


def _scrape_participants() -> list[dict]:
    """Scrape participant names and audio status via osascript."""
    try:
        result = subprocess.run(
            ["osascript", "-e", _PARTICIPANT_SCRIPT],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []

    if result.returncode != 0 or not result.stdout.strip():
        return []

    raw = result.stdout.strip()
    parts = [p.strip() for p in raw.split(", ")]

    participants = []
    i = 0
    while i < len(parts):
        name = parts[i]
        if i + 1 < len(parts) and "audio" in parts[i + 1].lower():
            participants.append({
                "name": name,
                "audio_status": parts[i + 1],
            })
            i += 2
        else:
            participants.append({"name": name, "audio_status": ""})
            i += 1

    return participants


class ZoomCollector(BaseCollector):
    name = "zoom"
    interval = config.ZOOM_INTERVAL

    def setup(self) -> None:
        self._last_collect = 0.0
        self._last_scrape = 0.0
        self._in_meeting = False
        self._last_participants_key: str | None = None
        self._meeting_start: float = 0.0
        self._meeting_topic: str = ""

    def collect(self) -> None:
        now = time.time()
        # A gap much longer than the interval means the Mac slept: close the
        # meeting at the last time we saw it (durations used to include sleep,
        # e.g. one 27-hour "meeting").
        if self._in_meeting and self._last_collect and \
                now - self._last_collect > max(4 * self.interval, 300):
            self._end_meeting(at=self._last_collect)
        self._last_collect = now

        state = _get_zoom_windows()
        if not state:
            if self._in_meeting:
                self._end_meeting()
            return

        in_meeting = state.get("in_meeting", False)

        if not in_meeting:
            if self._in_meeting:
                self._end_meeting()
            return

        now = time.time()
        topic = state.get("meeting_topic", "") or "Zoom Meeting"

        # Meeting just started
        if not self._in_meeting:
            self._in_meeting = True
            self._meeting_start = now
            self._meeting_topic = topic
            self._last_participants_key = None
            self._last_scrape = 0.0
            self.buffer.push(Event(
                table="zoom_events",
                columns=[
                    "timestamp", "event_type", "meeting_topic",
                    "participants", "screen_sharing", "transcript_active",
                ],
                values=(
                    now, "meeting_start", topic,
                    "", state.get("screen_sharing", False),
                    state.get("transcript", False),
                ),
            ))

        # The AppleScript scrape is the expensive part; window polling is cheap.
        if now - self._last_scrape < _SCRAPE_INTERVAL_S:
            return
        self._last_scrape = now
        participants = _scrape_participants()
        if not participants:
            return

        # Deduplicate: only emit when participant list changes
        key = json.dumps(participants, sort_keys=True)
        if key == self._last_participants_key:
            return
        self._last_participants_key = key

        self.buffer.push(Event(
            table="zoom_events",
            columns=[
                "timestamp", "event_type", "meeting_topic",
                "participants", "screen_sharing", "transcript_active",
            ],
            values=(
                now, "participants", topic,
                json.dumps(participants),
                state.get("screen_sharing", False),
                state.get("transcript", False),
            ),
        ))

    def _end_meeting(self, at: float | None = None) -> None:
        now = time.time() if at is None else at
        duration = now - self._meeting_start if self._meeting_start else 0.0
        self.buffer.push(Event(
            table="zoom_events",
            columns=[
                "timestamp", "event_type", "meeting_topic",
                "participants", "screen_sharing", "transcript_active",
            ],
            values=(
                now, "meeting_end", self._meeting_topic,
                json.dumps({"duration_s": round(duration, 1)}),
                False, False,
            ),
        ))
        self._in_meeting = False
        self._last_participants_key = None
        self._meeting_start = 0.0
        self._meeting_topic = ""
