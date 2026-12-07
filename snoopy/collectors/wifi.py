"""WiFi collector — tracks current SSID via CoreWLAN framework.

Only logs when the network changes (deduplication).
Requires Location Services permission to read SSID on modern macOS.
"""

import logging
import time

import objc

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

objc.loadBundle("CoreWLAN", globals(), bundle_path="/System/Library/Frameworks/CoreWLAN.framework")


class WifiCollector(BaseCollector):
    name = "wifi"
    interval = config.WIFI_INTERVAL

    def setup(self) -> None:
        self._last_ssid: str | None = None
        self._client = CWWiFiClient.sharedWiFiClient()  # noqa: F821  # ty: ignore[unresolved-reference]

    def collect(self) -> None:
        iface = self._client.interface()
        if iface is None:
            return

        ssid = iface.ssid() or ""
        bssid = iface.bssid() or ""
        if not ssid and iface.rssiValue() != 0:
            # Connected, but macOS redacts the SSID without Location Services
            # authorization. Every row ever written was blank; write nothing
            # rather than junk until a location-authorized helper exists.
            if not getattr(self, "_redacted_warned", False):
                log.warning("[%s] SSID redacted (no Location permission) — not recording",
                            self.name)
                self._redacted_warned = True
            return

        if ssid == self._last_ssid:
            return
        self._last_ssid = ssid

        self.buffer.push(Event(
            table="wifi_events",
            columns=["timestamp", "ssid", "bssid"],
            values=(time.time(), ssid, bssid),
        ))
