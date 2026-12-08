"""Discord collector: the open chat's messages, while Discord is in front.

A compiled helper (helpers/discord_helper) reads Discord's accessibility
tree. Checked every 2s for focus; the chat is read when Discord comes to
the front, every 10s while it stays there, and once more when it leaves.
Each message is stored once in chat_messages.
"""

import json
import logging
import subprocess
import time

from AppKit import NSWorkspace

import snoopy.config as config
from snoopy.collectors import chats, permissions
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_BUNDLE = "com.hnc.Discord"
_REFETCH_S = 10


def _frontmost() -> bool:
    active = NSWorkspace.sharedWorkspace().activeApplication()
    return bool(active) and active.get("NSApplicationBundleIdentifier", "") == _BUNDLE


def fetch() -> dict | None:
    try:
        r = subprocess.run([str(config.DISCORD_HELPER)], capture_output=True, text=True,
                           timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    permissions.note("Accessibility", "Discord", r.returncode != permissions.EXIT_NO_PERMISSION)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    return None if "error" in data else data


class DiscordCollector(BaseCollector):
    name = "discord"
    interval = 2

    def setup(self) -> None:
        self._was_front = False
        self._last = 0.0
        self._last_key: str | None = None

    def _read(self) -> None:
        data = fetch()
        if not data or not data.get("messages"):
            return
        key = json.dumps([data.get("window"), data["messages"]], sort_keys=True)
        if key == self._last_key:
            return
        self._last_key = key
        self.buffer.push_many(chats.discord_messages(data, time.time()))

    def collect(self) -> None:
        if not _frontmost():
            if self._was_front:
                self._was_front = False
                self._read()
            return
        now = time.time()
        if self._was_front and now - self._last < _REFETCH_S:
            return
        self._was_front, self._last = True, now
        self._read()
