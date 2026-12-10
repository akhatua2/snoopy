"""Focus modes (Sleep, Driving, Work, Do Not Disturb…), read from macOS's own files.

macOS keeps Focus state in ~/Library/DoNotDisturb/DB, synced across your
devices, so it also says when your iPhone went into Sleep or Driving while
the Mac was shut:

- Assertions.json: the Focus on now (storeAssertionRecords) and the last few
  that ended (storeInvalidationRecords), each with when it started, what
  turned it on, and on which device;
- ModeConfigurations.json: each mode's name.

Only the last few ended Focus sessions are kept there, so the file is read
whenever it changes. Each session is one focus_events row keyed by its id:
stored when first seen, given its end when it ends.

Neither file is documented, so anything that stops matching is reported as
this collector's error, never skipped quietly.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import snoopy.config as config
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

APPLE_EPOCH = 978_307_200   # macOS stores these times as seconds since 2001

_UPSERT = (
    "INSERT INTO focus_events (timestamp, ended, mode_id, mode, source, device, reason,"
    " end_reason, key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    " ON CONFLICT(key) DO UPDATE SET ended = excluded.ended, end_reason = excluded.end_reason,"
    " mode = excluded.mode"
    " WHERE excluded.ended IS NOT NULL OR focus_events.mode IS NOT excluded.mode"
)


def _stamp(*paths: Path) -> tuple | None:
    try:
        return tuple((s.st_mtime_ns, s.st_size) for s in (p.stat() for p in paths))
    except FileNotFoundError:
        return None


def mode_names(configs: dict) -> dict[str, str]:
    """Mode id -> its name, e.g. com.apple.sleep.sleep-mode -> Sleep."""
    modes = configs["data"][0]["modeConfigurations"]
    return {mid: (m.get("mode") or {}).get("name") or mid for mid, m in modes.items()}


def _session(a: dict, names: dict[str, str], ended: dict | None) -> tuple:
    details, source = a["assertionDetails"], a["assertionSource"]
    mode_id = details["assertionDetailsModeIdentifier"]
    return (
        a["assertionStartDateTimestamp"] + APPLE_EPOCH,
        ended["invalidationDateTimestamp"] + APPLE_EPOCH if ended else None,
        mode_id,
        names.get(mode_id) or mode_id.rsplit(".", 1)[-1],
        source.get("assertionClientIdentifier"),
        source.get("assertionSourceDeviceIdentifier"),   # none: this Mac
        details.get("assertionDetailsReason"),
        ended.get("invalidationReason") if ended else None,
        a["assertionUUID"],
    )


def sessions(assertions: dict, names: dict[str, str]) -> list[tuple]:
    """focus_events rows for every Focus in the file, on now or ended."""
    store = assertions["data"][0]
    # macOS leaves a list out when it's empty: no Focus on now, or none ended yet.
    rows = [_session(a, names, None) for a in store.get("storeAssertionRecords", [])]
    rows += [_session(r["invalidationAssertion"], names, r)
             for r in store.get("storeInvalidationRecords", [])]
    return rows


class FocusCollector(BaseCollector):
    name = "focus"
    interval = config.FOCUS_INTERVAL

    def setup(self) -> None:
        self._stamp: tuple | None = None

    def collect(self) -> None:
        folder = config.FOCUS_DIR
        files = (folder / "Assertions.json", folder / "ModeConfigurations.json")
        stamp = _stamp(*files)
        if stamp is None or stamp == self._stamp:
            return   # no Focus files on this Mac, or nothing changed
        try:
            rows = sessions(json.loads(files[0].read_bytes()),
                            mode_names(json.loads(files[1].read_bytes())))
        except PermissionError as e:
            self.soft_error(f"can't read macOS's Focus files ({e})")
            return
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            self.soft_error(f"couldn't read macOS's Focus files ({type(e).__name__}: {e}); "
                            "their format may have changed")
            return
        self.db.executemany(_UPSERT, rows)
        self._stamp = stamp
        log.debug("[%s] %d Focus sessions in the file", self.name, len(rows))
