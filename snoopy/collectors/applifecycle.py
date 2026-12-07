"""App lifecycle collector — tracks application launches and quits.

Uses `ps` to get running process info and diffs against previous snapshot.
New apps → launch event, missing apps → quit event.

We use subprocess instead of NSWorkspace.runningApplications() because
the latter returns stale data from daemon background threads.
"""

import logging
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
_APP_PATHS: dict[str, str] = {}   # app name -> path to the .app bundle
_BUNDLE_IDS: dict[str, str] = {}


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
        line = line.strip()
        # App extensions / XPC services / widgets run without the user opening
        # the host app (e.g. Books and Podcasts widgets "launched" for ~75s).
        if any(marker in line for marker in _BACKGROUND_MARKERS):
            continue
        for pattern in (_APP_RE, _SYSTEM_APP_RE, _CORE_SERVICES_RE):
            m = pattern.search(line)
            if m:
                apps.add(m.group(1))
                _APP_PATHS.setdefault(m.group(1), line[: m.end() - 1])
                break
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
