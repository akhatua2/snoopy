"""Camera collector — a small photo from the built-in camera every few minutes.

Whenever the screen is on and unlocked it takes one photo every
CAMERA_INTERVAL seconds, and one right after you unlock, so the timeline can
tell whether you were at the Mac and what you looked like doing it. Nothing
is taken while the screen is locked or asleep, while another app (a call)
is using the camera, or while the camera switch in the menu-bar panel is off.

macOS only grants the camera to an app bundle that says why, so the photo
comes from Snoopy's own CameraHelper.app (helpers/), launched with `open`
like LocationHelper. Photos go to DATA_DIR/camera/YYYY-MM-DD/HHMMSS.jpg
(640 px wide, about 40 KB) and one row per photo to camera_frames.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import time

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.base import BaseCollector
from snoopy.collectors.system import _is_screen_locked, display_asleep

log = logging.getLogger(__name__)

_WAIT_S = 70  # the helper gives up after 60 s (time for the first-run prompt)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def snap(helper: str, photo: str, out: str) -> dict | None:
    """Run the helper once; its JSON answer, or None if it didn't answer."""
    before = _mtime(out)
    try:
        r = subprocess.run(["open", "-g", "-a", helper, "--args", photo, out],
                           capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.debug("camera helper launch failed: %s", e)
        return None
    if r.returncode != 0:
        log.debug("camera helper launch failed: %s", r.stderr.strip())
        return None
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        if _mtime(out) > before:
            try:
                with open(out) as f:
                    return json.load(f)
            except (OSError, json.JSONDecodeError):
                return None
        time.sleep(0.25)
    return None


def due(now: float, last: float, screen_on: bool, was_on: bool, every: float) -> str | None:
    """Why a photo should be taken now ('unlock' or 'timer'), or None."""
    if not screen_on or every <= 0:
        return None
    if not was_on:
        return "unlock"
    if now - last >= every:
        return "timer"
    return None


def camera_on() -> bool:
    """Whether the panel's camera switch is on. Off until someone turns it on."""
    return config.CAMERA_ON.exists()


def camera_known() -> bool:
    """Whether the camera has ever been turned on here, so the panel keeps
    showing it after it's muted."""
    return config.CAMERA_KNOWN.exists() or camera_on()


def set_camera_on(on: bool) -> None:
    if on:
        config.CAMERA_ON.parent.mkdir(parents=True, exist_ok=True)
        config.CAMERA_ON.touch()
        config.CAMERA_KNOWN.touch()
    else:
        config.CAMERA_ON.unlink(missing_ok=True)


class CameraCollector(BaseCollector):
    name = "camera"
    interval = 15.0  # how often to check; photos come every CAMERA_INTERVAL

    def setup(self) -> None:
        self._last = 0.0
        self._was_on = False

    def collect(self) -> None:
        now = time.time()
        screen_on = not _is_screen_locked() and not display_asleep()
        every = config.CAMERA_INTERVAL if camera_on() else 0
        trigger = due(now, self._last, screen_on, self._was_on, every)
        self._was_on = screen_on
        if trigger is None or not config.CAMERA_HELPER.exists():
            return
        self._last = now
        stamp = dt.datetime.fromtimestamp(now)
        folder = config.CAMERA_DIR / stamp.strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        photo = folder / (stamp.strftime("%H%M%S") + ".jpg")
        answer = snap(str(config.CAMERA_HELPER), str(photo), str(config.CAMERA_OUT))
        if answer is None:
            return
        status = answer.get("status")
        permissions.note("Camera", "Snoopy Camera", status != "denied")
        if status != "ok" or not photo.exists():
            return
        self.buffer.push(Event(
            table="camera_frames",
            columns=["timestamp", "trigger", "path", "width", "height", "bytes"],
            values=(now, trigger, str(photo), answer.get("width"), answer.get("height"),
                    photo.stat().st_size),
        ))
