"""Shell history collector — reads ~/.zsh_history incrementally.

Expects EXTENDED_HISTORY format: `: timestamp:elapsed;command`.

Watermark is JSON: byte offset + inode of the file, plus the newest command
timestamp seen and how many commands carried that timestamp. Appends are read
from the offset. When zsh rewrites the file (trimming to SAVEHIST, which
shrinks it and usually swaps the inode) the whole file is re-parsed and only
commands newer than the stored timestamp are emitted — previously the offset
reset to 0 and the whole history was re-ingested, duplicating ~1000 rows each
time.
"""

import json
import logging
import re

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_EXTENDED_RE = re.compile(r"^: (\d+):(\d+);(.*)$")


def parse_history(text: str) -> list[tuple[float, float, str]]:
    """Parse extended zsh history. Multi-line commands (stored with a trailing
    backslash on each continuation) are joined with newlines."""
    entries: list[list] = []
    for line in text.split("\n"):
        m = _EXTENDED_RE.match(line)
        if m:
            entries.append([float(m.group(1)), float(m.group(2)), m.group(3)])
        elif entries and entries[-1][2].endswith("\\"):
            entries[-1][2] = entries[-1][2][:-1] + "\n" + line
    return [(ts, el, cmd) for ts, el, cmd in entries]


class ShellCollector(BaseCollector):
    name = "shell"
    interval = config.SHELL_INTERVAL

    def setup(self) -> None:
        self._offset = 0
        self._inode = None
        self._last_ts = 0.0
        self._n_at_last_ts = 0
        hist = config.ZSH_HISTORY
        saved = self.get_watermark()

        if saved is not None:
            try:
                state = json.loads(saved)
            except ValueError:
                state = None
            if isinstance(state, dict):
                self._offset = int(state.get("offset", 0))
                self._inode = state.get("inode")
                self._last_ts = float(state.get("last_ts", 0))
                self._n_at_last_ts = int(state.get("n", 0))
                return
            # Legacy watermark: plain byte offset. Derive last_ts from the
            # history already consumed.
            self._offset = int(saved)
            if hist.exists():
                data = hist.read_bytes()[: self._offset]
                self._remember(parse_history(data.decode("utf-8", "replace")))
                self._inode = hist.stat().st_ino
        elif hist.exists():
            # First run: skip existing history, track new commands only
            st = hist.stat()
            data = hist.read_bytes()
            self._offset, self._inode = st.st_size, st.st_ino
            self._remember(parse_history(data.decode("utf-8", "replace")))
            log.info(
                "[%s] first run — skipping existing history, tracking new commands only",
                self.name,
            )

    def _remember(self, entries) -> None:
        for ts, _, _ in entries:
            if ts > self._last_ts:
                self._last_ts, self._n_at_last_ts = ts, 1
            elif ts == self._last_ts:
                self._n_at_last_ts += 1

    def collect(self) -> None:
        hist = config.ZSH_HISTORY
        if not hist.exists():
            return
        st = hist.stat()
        rewritten = st.st_size < self._offset or (
            self._inode is not None and st.st_ino != self._inode
        )
        if not rewritten and st.st_size == self._offset:
            return

        with open(hist, "rb") as f:
            if not rewritten:
                f.seek(self._offset)
            data = f.read()
        start = 0 if rewritten else self._offset
        # Only consume complete lines; a partially written command waits.
        cut = data.rfind(b"\n") + 1
        if cut == 0:
            return
        entries = parse_history(data[:cut].decode("utf-8", "replace"))

        if rewritten:
            new, seen_at_last = [], 0
            for e in entries:
                if e[0] > self._last_ts:
                    new.append(e)
                elif e[0] == self._last_ts:
                    seen_at_last += 1
                    if seen_at_last > self._n_at_last_ts:
                        new.append(e)
            log.info("[%s] history file rewritten; %d new of %d", self.name,
                     len(new), len(entries))
        else:
            new = entries

        self._offset = start + cut
        self._inode = st.st_ino
        self._remember(new)

        if new:
            self.buffer.push_many([
                Event(
                    table="shell_events",
                    columns=["timestamp", "command", "elapsed_seconds"],
                    values=(ts, cmd, el),
                )
                for ts, el, cmd in new
            ])
            log.info("[%s] collected %d commands", self.name, len(new))
        self.set_watermark(json.dumps({
            "offset": self._offset, "inode": self._inode,
            "last_ts": self._last_ts, "n": self._n_at_last_ts,
        }))
