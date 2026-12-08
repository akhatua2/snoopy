"""Location collector — one fix and its address every few minutes.

macOS only grants location to an app bundle that says why it wants it, so
the fix comes from Snoopy's own LocationHelper.app (helpers/), launched with
`open` the way CalendarHelper is. It writes one JSON object to a file and
quits. A refused permission is reported so the panel can say so.
"""

import json
import logging
import os
import subprocess
import time

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_WAIT_S = 70  # the helper gives up after 60 s (time for the first-run prompt)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _fetch(helper_app: str, out_path: str) -> dict | None:
    """Run the helper once; its JSON result, or None if it didn't answer.
    The last answer stays in place (the setup checklist reads it), so wait
    for a newer one rather than for the file to appear."""
    before = _mtime(out_path)
    try:
        result = subprocess.run(["open", "-g", "-a", helper_app, "--args", out_path],
                                capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.debug("location helper launch failed: %s", e)
        return None
    if result.returncode != 0:
        log.debug("location helper launch failed: %s", result.stderr.strip())
        return None
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        if _mtime(out_path) > before:  # written whole, then renamed into place
            try:
                with open(out_path) as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError):
                return None
        time.sleep(0.5)
    return None


class LocationCollector(BaseCollector):
    name = "location"
    interval = config.LOCATION_INTERVAL

    def setup(self) -> None:
        self._helper = str(config.LOCATION_HELPER)
        self._out = str(config.LOCATION_OUT)

    def collect(self) -> None:
        fix = _fetch(self._helper, self._out)
        if fix is None:
            return
        status = fix.get("status")
        permissions.note("Location Services", "Snoopy Location", status != "denied")
        if status != "ok":
            return
        try:
            lat, lng = float(fix["latitude"]), float(fix["longitude"])
            alt, acc = float(fix.get("altitude", 0)), float(fix.get("accuracy", 0))
        except (KeyError, TypeError, ValueError):
            return

        self.buffer.push(Event(
            table="location_events",
            columns=["timestamp", "latitude", "longitude", "accuracy_m",
                     "altitude_m", "address", "locality", "admin_area",
                     "country", "source"],
            values=(time.time(), lat, lng, acc, alt,
                    fix.get("address") or None, fix.get("locality") or None,
                    fix.get("admin_area") or None, fix.get("country") or None,
                    "snoopy"),
        ))
