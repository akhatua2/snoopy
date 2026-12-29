"""App lifecycle collector — tracks application launches and quits.

Uses `ps` to get running process info and diffs against previous snapshot.
New apps → launch event, missing apps → quit event.

We use subprocess instead of NSWorkspace.runningApplications() because
the latter returns stale data from daemon background threads.
"""

import logging
import os
import plistlib
import re
import subprocess
import time

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# Match lines from: ps -eo pid,comm
# Example: "  1234 /Applications/Safari.app/Contents/MacOS/Safari"
_APP_RE = re.compile(r"/Applications/(.+?)\.app/")
_SYSTEM_APP_RE = re.compile(r"/System/Applications/(.+?)\.app/")
_CORE_SERVICES_RE = re.compile(r"/CoreServices/(.+?)\.app/")
_BACKGROUND_MARKERS = ("/Contents/PlugIns/", "/XPCServices/", ".appex/", "/Library/LoginItems/")
# The outermost bundle, for apps kept somewhere else: Discord's updater runs it
# from ~/Library/Application Support/discord/app-<version>/Discord.app.
_BUNDLE_RE = re.compile(r"^(/.*?([^/]+)\.app)/")
# Bundles here that the patterns above don't match are parts of macOS or services.
_SYSTEM_ROOTS = ("/System/", "/Library/", "/usr/")
_APP_PATHS: dict[str, str] = {}   # app name -> path to the .app bundle
_BUNDLE_IDS: dict[str, str] = {}
_IN_DOCK: dict[str, bool] = {}    # .app path -> whether it's an ordinary app


def _in_dock(app_path: str) -> bool:
    """Whether a bundle is an ordinary app, not a menu-bar or background helper."""
    if app_path not in _IN_DOCK:
        try:
            with open(f"{app_path}/Contents/Info.plist", "rb") as f:
                info = plistlib.load(f)
        except (OSError, plistlib.InvalidFileException, ValueError):
            return False   # may be mid-update, so ask again next time
        _IN_DOCK[app_path] = not any(
            str(info.get(k, "")).lower() in ("1", "true", "yes")
            for k in ("LSUIElement", "LSBackgroundOnly"))
    return _IN_DOCK[app_path]


def _app_of(comm: str) -> tuple[str, str] | None:
    """(app name, .app path) a process belongs to, or None if it isn't an app's."""
    # App extensions / XPC services / widgets run without the user opening
    # the host app (e.g. Books and Podcasts widgets "launched" for ~75s).
    if any(marker in comm for marker in _BACKGROUND_MARKERS):
        return None
    for pattern in (_APP_RE, _SYSTEM_APP_RE, _CORE_SERVICES_RE):
        if m := pattern.search(comm):
            return m.group(1), comm[: m.end() - 1]
    m = _BUNDLE_RE.match(comm)
    if m and not comm.startswith(_SYSTEM_ROOTS) and ".framework/" not in m.group(1) \
            and _in_dock(m.group(1)):
        return m.group(2), m.group(1)
    return None


def newest_launch(since: float) -> float | None:
    """When the newest ordinary app still running was opened, if after ``since``.

    Lets `snoopy health` tell a day with no apps opened from missed launches.
    """
    try:
        out = subprocess.run(["ps", "-eo", "lstart=,comm="], capture_output=True,
                             text=True, timeout=5, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    first: dict[str, float] = {}   # helpers start later; the app is as old as its oldest process
    for line in out.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6 or not (app := _app_of(parts[5].strip())):
            continue
        name, path = app
        if name in config.APP_EXCLUDED or not _in_dock(path):
            continue
        try:
            started = time.mktime(time.strptime(" ".join(parts[:5]), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        first[name] = min(started, first.get(name, started))
    return max((t for t in first.values() if t > since), default=None)


def _get_running_apps() -> set[str] | None:
    """Return set of running app names extracted from process paths.

    Uses `ps` which always returns fresh data regardless of thread context.
    Returns None if `ps` fails or times out (common across sleep/wake);
    an empty set would be diffed as every app quitting.
    """
    try:
        result = subprocess.run(
            ["ps", "-eo", "comm"],
            capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        log.debug("ps timed out")
        return None
    if result.returncode != 0:
        return None

    apps = set()
    for line in result.stdout.splitlines():
        if app := _app_of(line.strip()):
            apps.add(app[0])
            _APP_PATHS.setdefault(*app)
    return apps


def _bundle_id(app_name: str) -> str:
    """CFBundleIdentifier from the app's Info.plist (was hardcoded "")."""
    if app_name in _BUNDLE_IDS:
        return _BUNDLE_IDS[app_name]
    bundle_id = ""
    app_path = _APP_PATHS.get(app_name)
    if app_path:
        try:
            with open(f"{app_path}/Contents/Info.plist", "rb") as f:
                bundle_id = str(plistlib.load(f).get("CFBundleIdentifier", ""))
        except (OSError, plistlib.InvalidFileException, ValueError):
            pass
    _BUNDLE_IDS[app_name] = bundle_id
    return bundle_id


class AppLifecycleCollector(BaseCollector):
    name = "applifecycle"
    interval = config.APPLIFECYCLE_INTERVAL

    def setup(self) -> None:
        self._previous_apps: set[str] | None = None

    def collect(self) -> None:
        current = _get_running_apps()
        if current is None:
            return

        if self._previous_apps is None:
            self._previous_apps = current
            log.info("[%s] first run — %d apps detected", self.name, len(current))
            return

        # Detect launches (in current but not in previous)
        for app_name in current - self._previous_apps:
            self._log_app_event("launch", app_name)

        # Detect quits (in previous but not in current)
        for app_name in self._previous_apps - current:
            self._log_app_event("quit", app_name)

        self._previous_apps = current

    def _log_app_event(self, event_type: str, app_name: str) -> None:
        if app_name in config.APP_EXCLUDED:
            return
        self.buffer.push(Event(
            table="app_events",
            columns=["timestamp", "event_type", "app_name", "bundle_id"],
            values=(time.time(), event_type, app_name, _bundle_id(app_name)),
        ))
        log.info("[%s] %s %s", self.name, event_type, app_name)
