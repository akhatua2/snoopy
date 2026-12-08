"""Coverage: what was recorded but never made it into Low.

Each Low item keeps the log lines it was built from. For every slice of a
day this rebuilds the slice's log and lists the lines that matter (a chat
message, a mail, a prompt to Claude Code, a search, a calendar change, a
call, a notification) that no item used. A chat counts as covered when any
of its messages in that slice was used, so one conversation isn't flagged
line by line.

    python -m snoopy.understand.coverage [YYYY-MM-DD]
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys

from snoopy.understand import slices

# What a log line is about, for the lines worth checking. Lead-up lines
# ("earlier in this chat") are context, not events of the slice.
KINDS = [
    ("chat", re.compile(r"^(?!\(earlier)(?:\S+ chat \[|iMessage \[)")),
    ("mail", re.compile(r"^mail (?:sent|arrived)")),
    ("prompt", re.compile(r" typed to Claude Code ")),
    ("search", re.compile(r"^searched: ")),
    ("git", re.compile(r"^git (?!switched)")),
    ("calendar", re.compile(r"^calendar event ")),
    ("call", re.compile(r"^on a Google Meet call")),
    ("notification", re.compile(r"^notification from ")),
]
_CHAT = re.compile(r"^(?:(\S+) chat|iMessage) \[([^\]]*)\]")


def kind(text: str) -> str | None:
    return next((k for k, rx in KINDS if rx.search(text)), None)


def _key(ts: float, text: str) -> tuple[int, str]:
    return int(ts), text[:60]


def _chat(text: str) -> tuple[str, str] | None:
    m = _CHAT.match(text)
    return (m.group(1) or "iMessage", m.group(2)) if m else None


def slice_misses(lines: list[tuple[float, str]], items: list) -> list[dict]:
    """The lines of one slice that matter and that no item used."""
    used = {_key(t, x) for it in items for t, x in it.logs}
    used_chats = {c for it in items for _, x in it.logs if (c := _chat(x))}
    out = []
    for ts, text in lines:
        k = kind(text)
        if not k or _key(ts, text) in used:
            continue
        if k == "chat" and _chat(text) in used_chats:
            continue
        out.append({"ts": ts, "kind": k, "line": text})
    return out


def misses(conn: sqlite3.Connection, d: dt.date) -> list[dict]:
    """Every line that matters, in the day's read slices, that Low left out."""
    a = slices._midnight(d)
    out = []
    for start, raw in conn.execute("SELECT start, items FROM slices WHERE state = 'done'"
                                   " AND start >= ? AND start < ? ORDER BY start",
                                   (a, a + 86400)):
        items = slices.items_of(raw)
        if items and not any(it.logs for it in items):
            continue   # read before items kept their log lines, so it can't be checked
        for m in slice_misses(slices.timeline(conn, start, start + slices.SLICE_S), items):
            out.append({**m, "slice": start, "empty": not items})
    return out


def report(ms: list[dict]) -> str:
    if not ms:
        return "Nothing recorded was left out of Low."
    by: dict[str, list[dict]] = {}
    for m in ms:
        by.setdefault(m["kind"], []).append(m)
    lines = []
    for k, rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"\n{k} ({len(rows)})")
        for m in rows:
            t = dt.datetime.fromtimestamp(m["ts"]).strftime("%H:%M")
            gap = "  [slice has no items]" if m["empty"] else ""
            lines.append(f"  {t}  {m['line'][:150]}{gap}")
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    from snoopy import config
    d = dt.date.fromisoformat(argv[0]) if argv else dt.date.today()
    conn = sqlite3.connect(config.DB_PATH)
    ms = misses(conn, d)
    if "--json" in argv:
        print(json.dumps(ms))
    else:
        print(report(ms))


if __name__ == "__main__":
    main(sys.argv[1:])
