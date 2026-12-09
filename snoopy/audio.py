"""Call and conversation recordings.

Recording itself happens in helpers/AudioHelper.app, a separate app so macOS
asks for the microphone under its own name and never on Snoopy's behalf.
This module starts and stops it, and lists and deletes what it saved.

Each recording is up to three files in AUDIO_DIR/<YYYY-MM-DD>/:
  <HHMMSS>-mic.m4a   the microphone (you, and the room)
  <HHMMSS>-sys.m4a   what the Mac played (the other side of a call)
  <HHMMSS>.json      start, end, which files exist, status
  <HHMMSS>-transcript.json / .txt   the conversation, made by snoopy.transcribe

The helper waits in the background with the mic off (the menu bar launches
it and keeps it alive with pings), so a click starts recording at once. The
two talk only through distributed notifications (names below), so neither
needs the other's process id.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from snoopy import config

LEVEL = "com.snoopy.audio.level"   # helper → menu bar, object "0.42"
STATE = "com.snoopy.audio.state"   # helper → menu bar, "recording" | "stopped" | "denied"
START = "com.snoopy.audio.start"   # menu bar → helper, object "<day>/<HHMMSS>"
STOP = "com.snoopy.audio.stop"     # menu bar → helper
PING = "com.snoopy.audio.ping"     # menu bar → helper, at least once a minute


def _post(name: str, obj: str | None = None) -> None:
    import AppKit

    AppKit.NSDistributedNotificationCenter.defaultCenter() \
        .postNotificationName_object_userInfo_deliverImmediately_(name, obj, None, True)


def _open(*extra: str) -> bool:
    """Launch the helper if it isn't running. `open` leaves a running copy
    alone (and ignores the arguments), so this is safe to repeat."""
    helper = config.AUDIO_HELPER
    if not helper.exists():
        return False
    subprocess.Popen(["open", "-g", "-a", str(helper), "--args", "serve",
                      str(config.AUDIO_DIR), *extra],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def launch() -> bool:
    """Have the helper waiting, mic off, before the first click."""
    return _open()


def start(now: datetime | None = None) -> Path | None:
    """Start a recording. Returns the stem it will be saved under, or None
    when the helper is missing."""
    now = now or datetime.now()
    day, stem = now.strftime("%Y-%m-%d"), now.strftime("%H%M%S")
    (config.AUDIO_DIR / day).mkdir(parents=True, exist_ok=True)
    # A waiting helper hears the notification; if it isn't running, the
    # launch carries the same request as an argument.
    if not _open(f"{day}/{stem}"):
        return None
    _post(START, f"{day}/{stem}")
    return config.AUDIO_DIR / day / stem


def stop() -> None:
    _post(STOP)


def ping() -> None:
    _post(PING)


@dataclass(frozen=True)
class Recording:
    stem: Path            # folder / "HHMMSS"
    start: float
    end: float
    files: tuple[Path, ...]

    @property
    def seconds(self) -> float:
        return max(0.0, self.end - self.start)


def recordings(day: str | None = None) -> list[Recording]:
    """Finished recordings, oldest first; one day ("YYYY-MM-DD") or all."""
    root = config.AUDIO_DIR
    folders = [root / day] if day else sorted(p for p in root.glob("*") if p.is_dir())
    out = []
    for folder in folders:
        for meta in sorted(folder.glob("*.json")):
            try:
                m = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            files = tuple(folder / m[k] for k in ("mic", "sys")
                          if m.get(k) and (folder / m[k]).exists())
            out.append(Recording(meta.with_suffix(""), float(m.get("start", 0)),
                                 float(m.get("end", 0)), files))
    return out


def delete(rec: Recording) -> None:
    """Remove a recording's audio and its notes."""
    t = rec.stem.with_name(rec.stem.name + "-transcript")
    extra = (rec.stem.with_suffix(".json"), t.with_suffix(".json"), t.with_suffix(".txt"))
    for f in (*rec.files, *extra):
        f.unlink(missing_ok=True)
