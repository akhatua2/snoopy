"""Network collector — tracks established TCP connections via lsof.

Runs `lsof -i -P -n` and filters for ESTABLISHED connections.
Deduplicates: logs a (process, remote, port) only if it wasn't seen in the last hour.
IPv4 and IPv6; loopback is skipped.
"""

import logging
import subprocess
import time

import snoopy.config as config
from snoopy._native import parse_lsof_output
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_RELOG_AFTER_S = 3600  # re-log a connection only if unseen for an hour
_LOOPBACK = frozenset({"127.0.0.1", "::1"})


class NetworkCollector(BaseCollector):
    name = "network"
    interval = config.NETWORK_INTERVAL

    def setup(self) -> None:
        # (process, addr, port) -> last time seen. The old set only remembered
        # the previous poll, so long-lived connections that briefly dropped
        # were re-logged all day (64% of rows were same-day repeats).
        self._seen: dict[tuple[str, str, int], float] = {}

    def collect(self) -> None:
        try:
            result = subprocess.run(
                # +c 0: full command names (default truncates to 9 chars)
                ["lsof", "+c", "0", "-i", "-P", "-n"],
                capture_output=True, text=True,
                timeout=config.NETWORK_LSOF_TIMEOUT,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            log.debug("lsof failed or timed out")
            return

        if result.returncode != 0:
            return

        now = time.time()
        # lsof escapes spaces in command names as a literal "\x20"
        current: set[tuple[str, str, int]] = {
            (name.replace("\\x20", " "), addr, port)
            for name, addr, port in parse_lsof_output(result.stdout)
        }

        current = {c for c in current if c[1] not in _LOOPBACK}
        new_connections = {
            c for c in current if now - self._seen.get(c, 0) > _RELOG_AFTER_S
        }
        for c in current:
            self._seen[c] = now
        events = []
        for process_name, remote_addr, remote_port in new_connections:
            events.append(Event(
                table="network_events",
                columns=["timestamp", "process_name", "protocol", "remote_address", "remote_port"],
                values=(now, process_name, "TCP", remote_addr, remote_port),
            ))

        cutoff = now - _RELOG_AFTER_S
        self._seen = {c: t for c, t in self._seen.items() if t > cutoff}

        if events:
            self.buffer.push_many(events)
            log.debug(
                "[%s] %d new connections (%d total active)",
                self.name, len(events), len(current),
            )
