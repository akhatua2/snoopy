"""Antigravity's chats, read from its own files.

Antigravity (Google's coding-agent app) keeps every chat on this Mac in
~/.gemini/antigravity: a search index holding the text of each step, yours
and the agent's (conversation_summaries.db), and one database per chat whose
step records say when each step was made (conversations/<id>.db). Without
this, Snoopy saw those chats only in screenshots, one line per look.

Neither file format is documented, so anything that stops matching is
reported as this collector's error, never skipped quietly.

Each message is one agent_messages row keyed by chat and step, so a chat read
again adds only what's new. The agent's newest step waits until the chat is
idle, so a reply still being written is stored whole.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import time
from pathlib import Path

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors._sqlite_ro import connect_readonly
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

APP = "antigravity"
COLUMNS = ["timestamp", "app", "chat_id", "chat", "role", "text", "key"]
_IDLE = "CASCADE_RUN_STATUS_IDLE"
_YEAR_2020 = 1_577_836_800   # a step time before this isn't a time


def split_steps(body: str | None, offsets: str | None) -> list[tuple[int, str]]:
    """One indexed chunk's text cut into its steps. `offsets` is the index's
    JSON list of [step, byte offset into body]."""
    data = (body or "").encode()
    marks = json.loads(offsets) if offsets else []
    if not isinstance(marks, list) or not all(
            isinstance(m, list) and len(m) == 2 and all(isinstance(x, int) for x in m)
            for m in marks):
        raise ValueError(f"step offsets aren't [step, offset] pairs: {str(offsets)[:60]}")
    out = []
    for k, (step, start) in enumerate(marks):
        end = marks[k + 1][1] if k + 1 < len(marks) else len(data)
        out.append((step, data[start:end].decode("utf-8", "replace")))
    return out


def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        x = b[i]
        i += 1
        n |= (x & 0x7F) << shift
        if not x & 0x80:
            return n, i
        shift += 7


def step_time(metadata: bytes | None) -> float | None:
    """When a step was made: field 1 of its metadata record, a protobuf
    Timestamp (1: seconds, 2: nanos). None if the record isn't shaped so."""
    b, i = metadata or b"", 0
    try:
        while i < len(b):
            key, i = _varint(b, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                _, i = _varint(b, i)
            elif wire == 1:
                i += 8
            elif wire == 5:
                i += 4
            elif wire == 2:
                n, i = _varint(b, i)
                if field == 1:
                    return _timestamp(b[i:i + n])
                i += n
            else:
                return None
    except IndexError:
        return None
    return None


def _timestamp(b: bytes) -> float | None:
    sec = nanos = i = 0
    try:
        while i < len(b):
            key, i = _varint(b, i)
            if key & 7:
                return None
            v, i = _varint(b, i)
            if key >> 3 == 1:
                sec = v
            elif key >> 3 == 2:
                nanos = v
    except IndexError:
        return None
    return sec + nanos / 1e9 if sec > _YEAR_2020 else None


def _step_times(path: Path) -> dict[int, float]:
    """Each step's time from a chat's own database; {} if it has none."""
    if not path.exists():
        return {}
    conn = connect_readonly(path)
    try:
        rows = conn.execute("SELECT idx, metadata FROM steps").fetchall()
    finally:
        conn.close()
    soon = time.time() + 86400
    return {idx: t for idx, meta in rows if (t := step_time(meta)) and t < soon}


def _utc(text: str | None) -> float | None:
    """The index's times: '2026-12-09 22:28:03.721718+00:00'."""
    try:
        return dt.datetime.fromisoformat(text).timestamp() if text else None
    except ValueError:
        return None


def _stamp(path: Path) -> tuple | None:
    """What changes whenever Antigravity writes its index (it keeps a WAL)."""
    try:
        main = path.stat()
    except FileNotFoundError:
        return None
    wal = path.with_name(path.name + "-wal")
    w = wal.stat() if wal.exists() else None
    return (main.st_mtime_ns, main.st_size, w and w.st_mtime_ns, w and w.st_size)


class AntigravityCollector(BaseCollector):
    name = "antigravity"
    interval = config.ANTIGRAVITY_INTERVAL

    def setup(self) -> None:
        self._stamp: tuple | None = None
        try:   # chat id -> [last change, title] of the chats read whole
            self._seen: dict[str, list] = json.loads(self.get_watermark() or "{}")
        except ValueError:
            self._seen = {}

    def collect(self) -> None:
        index = config.ANTIGRAVITY_DIR / "conversation_summaries.db"
        stamp = _stamp(index)
        if stamp is None or stamp == self._stamp:
            return   # not installed, or nothing written since the last look
        try:
            events, retitled, seen, problems = self._read(index)
        except (sqlite3.Error, ValueError) as e:
            self.soft_error(f"couldn't read Antigravity's chats ({e}); "
                            "its files may have changed format")
            return
        if events:
            self.buffer.push_many(events)
            log.info("[%s] %d new messages", self.name, len(events))
        if retitled:
            self.db.executemany("UPDATE agent_messages SET chat = ? WHERE app = ? AND chat_id = ?",
                                retitled)
        self._stamp, self._seen = stamp, seen
        self.set_watermark(json.dumps(seen))
        if problems:
            self.soft_error("; ".join(problems))

    def _read(self, index: Path) -> tuple[list[Event], list[tuple], dict, list[str]]:
        conn = connect_readonly(index)
        try:
            chats = conn.execute(
                "SELECT conversation_id, title, last_modified_time, last_user_input_time,"
                " status, step_count, nesting_depth FROM conversation_summaries").fetchall()
            events, retitled, seen = [], [], {}
            unindexed = untimed = 0
            for cid, title, changed, asked, status, steps, depth in chats:
                before = self._seen.get(cid)
                idle = status == _IDLE
                if depth:   # an agent's own sub-chat: its "user" is the agent, not you
                    continue
                if before and before[0] == changed and idle:
                    seen[cid] = before
                    continue
                chunks = conn.execute(
                    "SELECT user_step_byte_offsets, agent_step_byte_offsets, user_body,"
                    " agent_body FROM conversations_fts"
                    " WHERE conversation_id = ? AND chunk_index >= 0", (cid,)).fetchall()
                if steps and not chunks:
                    unindexed += idle
                    continue   # not indexed yet; read again when the index changes
                said = [(s, "user", t) for uo, _, ub, _ in chunks for s, t in split_steps(ub, uo)]
                said += [(s, "agent", t) for _, ao, _, ab in chunks for s, t in split_steps(ab, ao)]
                said = [m for m in said if m[2].strip()]
                if not idle:   # the agent's newest step may still be growing
                    newest = max((s for s, role, _ in said if role == "agent"), default=None)
                    said = [m for m in said if not (m[1] == "agent" and m[0] == newest)]
                when = _step_times(config.ANTIGRAVITY_DIR / "conversations" / f"{cid}.db")
                for step, role, text in said:
                    ts = when.get(step)
                    if ts is None:
                        untimed += 1
                        ts = _utc(asked if role == "user" else changed) or time.time()
                    events.append(Event(table="agent_messages", columns=COLUMNS,
                                        values=(ts, APP, cid, title, role, text,
                                                f"{APP}:{cid}:{step}")))
                if before and before[1] != title:
                    retitled.append((title, APP, cid))
                if idle:
                    seen[cid] = [changed, title]
                elif before:
                    seen[cid] = [None, title]   # read again until it's idle
        finally:
            conn.close()
        problems = []
        if unindexed:
            problems.append(f"{unindexed} Antigravity chats have steps but no text in its "
                            "search index; their messages aren't recorded")
        if untimed:
            problems.append(f"couldn't read when {untimed} Antigravity messages were sent; "
                            "used their chat's last change instead")
        return events, retitled, seen, problems
