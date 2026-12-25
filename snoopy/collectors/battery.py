"""Battery collector — tracks charge level, charging state, and power source.

Polls `pmset -g batt` at a slow interval. Logs on state change (percent,
charging, or power source changed), and repeats the reading once an hour
otherwise, so a full battery on the charger still shows the collector is alive.
"""

import logging
import re
import subprocess
import time

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# Health flags battery after 6 hours without a row; a Mac left at 100% on the
# charger never changes, so restate the reading well inside that.
_REPEAT_AFTER_S = 3600

# "AC attached; not charging" is the optimized-charging hold (was unparsed).
_BATT_RE = re.compile(
    r"(\d+)%;\s*(charging|discharging|charged|finishing charge|AC attached; not charging)"
)


def _parse_pmset(output: str) -> tuple[int, bool, str] | None:
    """Parse pmset -g batt output into (percent, is_charging, power_source).

    Returns None if output can't be parsed (e.g. desktop Mac with no battery).
    """
    source = "unknown"
    if "'AC Power'" in output:
        source = "ac"
    elif "'Battery Power'" in output:
        source = "battery"

    match = _BATT_RE.search(output)
    if not match:
        return None

    percent = int(match.group(1))
    state = match.group(2)
    is_charging = state in ("charging", "finishing charge")

    return percent, is_charging, source


class BatteryCollector(BaseCollector):
    name = "battery"
    interval = config.BATTERY_INTERVAL

    def setup(self) -> None:
        self._last_percent: int | None = None
        self._last_charging: bool | None = None
        self._last_source: str | None = None
        self._last_logged = 0.0

    def collect(self) -> None:
        try:
            result = subprocess.run(
                ["pmset", "-g", "batt"],
                capture_output=True, text=True, timeout=5,
            )
        except subprocess.TimeoutExpired:
            log.debug("pmset timed out")  # usually a sleep/wake race
            return
        if result.returncode != 0:
            return

        parsed = _parse_pmset(result.stdout)
        if parsed is None:
            return

        percent, is_charging, source = parsed

        now = time.time()
        if (percent == self._last_percent
                and is_charging == self._last_charging
                and source == self._last_source
                and now - self._last_logged < _REPEAT_AFTER_S):
            return

        self._last_percent = percent
        self._last_charging = is_charging
        self._last_source = source
        self._last_logged = now

        self.buffer.push(Event(
            table="battery_events",
            columns=["timestamp", "percent", "is_charging", "power_source"],
            values=(now, percent, int(is_charging), source),
        ))
