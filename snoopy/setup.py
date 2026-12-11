"""First-run setup: which macOS permissions Snoopy has, and how to ask for each.

The menu bar panel shows these as a checklist until you start recording.
Each check is cheap and never shows a prompt; asking is a separate step the
user starts with "Allow". Snoopy.app (daemon and panel both) is one identity
to macOS, so what the panel sees here is what the collectors get.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

import snoopy.config as config
from snoopy.app_bundle import BUNDLE_ID
from snoopy.collectors import permissions

# Browsers whose tab Snoopy can ask for (see collectors/window.py).
_SCRIPTABLE_BROWSERS = {
    "com.google.Chrome": "Google Chrome",
    "company.thebrowser.Browser": "Arc",
    "com.brave.Browser": "Brave Browser",
    "com.microsoft.edgemac": "Microsoft Edge",
}
_CALENDAR_ID = "com.snoopy.calendar-helper"
_AUDIO_ID = "com.snoopy.audio-helper"
_CAMERA_ID = "com.snoopy.camera-helper"
_TCC_DB = Path("~/Library/Application Support/com.apple.TCC/TCC.db").expanduser()
_DONE = config.DATA_DIR / "setup_done"


@dataclass
class Permission:
    key: str
    title: str
    why: str
    symbol: str        # SF Symbol for its tile
    colour: str        # NSColor system colour name for the tile
    state: str         # ok | todo | reopen | later
    settings: str      # the Privacy & Security pane that grants it


def done() -> bool:
    return _DONE.exists()


def mark_done() -> None:
    _DONE.parent.mkdir(parents=True, exist_ok=True)
    _DONE.touch()


def default_browser() -> tuple[str, str]:
    """(bundle id, name) of the default web browser."""
    import AppKit

    url = AppKit.NSWorkspace.sharedWorkspace().URLForApplicationToOpenURL_(
        AppKit.NSURL.URLWithString_("https://example.com"))
    if url is None:
        return "", ""
    bundle = AppKit.NSBundle.bundleWithURL_(url)
    return (bundle.bundleIdentifier() if bundle else "") or "", \
        url.lastPathComponent().removesuffix(".app")


def _tcc(service: str, client: str, target: str | None = None) -> int | None:
    """auth_value macOS stored for ``client`` (2 allowed, 0 denied), or None
    if it was never asked or the database can't be read (no Full Disk Access)."""
    try:
        conn = sqlite3.connect(f"file:{_TCC_DB}?mode=ro", uri=True, timeout=1)
        try:
            sql = "SELECT auth_value FROM access WHERE service = ? AND client = ?"
            args: tuple = (service, client)
            if target:
                sql += " AND indirect_object_identifier = ?"
                args += (target,)
            row = conn.execute(sql, args).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return None if row is None else int(row[0])


def _full_disk() -> bool:
    try:
        with open(_TCC_DB, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def _accessibility() -> bool:
    from ApplicationServices import AXIsProcessTrusted

    return bool(AXIsProcessTrusted())


def _screen() -> bool:
    import Quartz

    return bool(Quartz.CGPreflightScreenCaptureAccess())


def _location() -> str | None:
    """The location helper's last answer: "ok", "denied", "unavailable", or
    None if it hasn't run."""
    try:
        with open(config.LOCATION_OUT) as f:
            return json.load(f).get("status")
    except (OSError, ValueError):
        return None


def check(asked: frozenset[str] | set[str] = frozenset()) -> list[Permission]:
    """The checklist, in order. ``asked`` holds the keys the user already
    clicked Allow on in this session (Screen Recording then needs a reopen)."""
    url = permissions.SETTINGS_URLS
    out = [
        Permission("disk", "Full Disk Access", "Your messages, mail and notifications",
                   "folder.fill", "systemBlueColor",
                   "ok" if _full_disk() else "todo", url["Full Disk Access"]),
        Permission("ax", "Accessibility", "Which chat or document is open",
                   "accessibility", "systemBlueColor",
                   "ok" if _accessibility() else "todo", url["Accessibility"]),
        Permission("screen", "Screen Recording", "A snapshot now and then",
                   "rectangle.dashed.badge.record", "systemPurpleColor",
                   "ok" if _screen() else ("reopen" if "screen" in asked else "todo"),
                   url["Screen Recording"]),
    ]
    bundle, name = default_browser()
    if bundle in _SCRIPTABLE_BROWSERS:
        value = _tcc("kTCCServiceAppleEvents", BUNDLE_ID, bundle)
        # macOS only asks the first time Snoopy reads a tab, so until then
        # there's nothing to grant yet.
        state = {2: "ok", 0: "todo"}.get(value, "later")
        out.append(Permission("browser", "Browser tabs",
                              f"{name} asks you next time" if state == "later"
                              else "The page you're on, even full screen",
                              "globe", "systemGrayColor", state, url["Automation"]))
    cal = _tcc("kTCCServiceCalendar", _CALENDAR_ID)
    out.append(Permission("calendar", "Calendar", "Your meetings", "calendar",
                          "systemRedColor", "ok" if cal == 2 else "todo",
                          url["Calendars"]))
    loc = _location()
    out.append(Permission("location", "Location", "Roughly where you were", "location.fill",
                          "systemBlueColor", "ok" if loc in ("ok", "unavailable") else "todo",
                          url["Location Services"]))
    # The helpers ask for these under their own names, so only the TCC
    # database knows (it needs Full Disk Access to read).
    for key, title, why, symbol, colour, service, client, pane in (
            ("mic", "Microphone", "Your side of a call", "mic.fill", "systemOrangeColor",
             "kTCCServiceMicrophone", _AUDIO_ID, "Microphone"),
            ("audio", "Call audio", "The other side of a call", "speaker.wave.2.fill",
             "systemPinkColor", "kTCCServiceAudioCapture", _AUDIO_ID, "Screen Recording"),
            ("camera", "Camera", "A small photo every five minutes", "camera.fill",
             "systemGreenColor", "kTCCServiceCamera", _CAMERA_ID, "Camera")):
        out.append(Permission(key, title, why, symbol, colour,
                              "ok" if _tcc(service, client) == 2 else "todo", url[pane]))
    return out


def camera_allowed() -> bool:
    """Whether the camera helper may use the camera (False if unknown)."""
    return _tcc("kTCCServiceCamera", _CAMERA_ID) == 2


def ask(p: Permission) -> None:
    """Start asking for ``p``: the system prompt where macOS has one (only the
    first time), and the settings pane where you switch it on."""
    import AppKit

    def open_pane():
        AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(p.settings))

    if p.key == "ax":
        from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt

        AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
    elif p.key == "screen":
        import Quartz

        Quartz.CGRequestScreenCaptureAccess()  # adds Snoopy to the list
        open_pane()
    elif p.key == "calendar" and _tcc("kTCCServiceCalendar", _CALENDAR_ID) is None:
        subprocess.Popen(["open", "-g", "-a", str(config.CALENDAR_HELPER), "--args", "auth"])
    elif p.key == "location" and _location() is None:
        subprocess.Popen(["open", "-g", "-a", str(config.LOCATION_HELPER),
                          "--args", str(config.LOCATION_OUT)])
    elif p.key in ("mic", "audio") and _tcc(
            "kTCCServiceMicrophone" if p.key == "mic" else "kTCCServiceAudioCapture",
            _AUDIO_ID) is None:
        subprocess.Popen(["open", "-g", "-n", "-a", str(config.AUDIO_HELPER), "--args", "auth",
                          "mic" if p.key == "mic" else "sys"])
    elif p.key == "camera" and _tcc("kTCCServiceCamera", _CAMERA_ID) is None:
        subprocess.Popen(["open", "-g", "-n", "-a", str(config.CAMERA_HELPER), "--args", "auth"])
    else:
        open_pane()


def reopen() -> None:
    """Restart the daemon and the panel, so a new Screen Recording grant takes."""
    uid = os.getuid()
    for label in ("com.snoopy.daemon", "com.snoopy.menubar"):
        subprocess.Popen(["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"])
