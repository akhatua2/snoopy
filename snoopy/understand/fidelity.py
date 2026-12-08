"""Fidelity: does what Low says agree with the records behind it?

Coverage asks what Low left out; this asks whether what it put in is right.
Three checks, none of them using a model:

- each log line an item cites is still in its slice's log, near enough
  (window times grow and labels get fixed after a slice is read; a line
  with no close match was made up, or its record has since been removed);
- each person and app an item names turns up in its slice's log, its
  screenshots' window titles, or the notes made from those screenshots;
- each incoming chat message that also came as a notification has a send
  time that agrees with when the notification arrived (a time read wrong
  from a "Yesterday at 5:51 PM" label lands hours or a day away).

    python -m snoopy.understand.fidelity [YYYY-MM-DD] [--json]
"""

from __future__ import annotations

import datetime as dt
import difflib
import json
import re
import sqlite3
import sys

from snoopy import config
from snoopy.understand import slices

# Notification senders whose messages a chat reader also stores.
NOTIFYING = {"net.whatsapp.whatsapp": "whatsapp", "com.tinyspeck.slackmacgap": "slack",
             "com.hnc.discord": "discord", "instagram": "instagram"}
SAME = 0.6        # how close a cited line must be to one in the log
EARLY_S = 90      # a message can't be sent after it was notified (minute labels: a little slack)
LATE_S = 3600     # nor notified an hour after it went (a Mac asleep delays some)

_WORD = re.compile(r"\w{3,}")
_SELF = {"me", "you", "self", "owner", "user"}


def _words(s: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(s or "")}


def _named(name: str, words: set[str]) -> bool:
    """A name is in the log when any of its words is (first names, handles)."""
    mine = _words(name)
    return not mine or bool(mine & words)


_LABEL = re.compile(r" \[[^\]]*\]")


def _bare(line: str) -> str:
    """A log line without its bracketed labels ([project], [chat]), which
    get corrected after the fact."""
    return _LABEL.sub("", line, count=1)


def _found(line: str, texts: list[str]) -> bool:
    """Whether the log has this line, or one saying nearly the same: the
    same kind of line ("window", "… typed to Claude Code") with close
    enough words after it."""
    if line in texts:
        return True
    head, _, body = line.partition(": ")
    bodies = [t.partition(": ")[2] for t in texts if t.partition(": ")[0] == head]
    return bool(difflib.get_close_matches(body, bodies, n=1, cutoff=SAME))


_PAGE = re.compile(r"^page text of (\S+): ")


def item_problems(lines: list[tuple[float, str]], titles: list[str], item,
                  pages: frozenset[str] = frozenset()) -> list[dict]:
    """What one item says that its slice's records don't back. ``pages``
    are the slice's looked-at pages: the log keeps only the last few, and
    one read later can push a cited one out."""
    texts = [_bare(x) for _, x in lines]
    words = _words(" ".join(x for _, x in lines) + " " + " ".join(titles))
    out = []
    for t, x in item.logs:
        page = _PAGE.match(x)
        if page and page.group(1) in pages:
            continue
        if not _found(_bare(x), texts):
            out.append({"kind": "citation", "detail": x})
    for p in item.who:
        if p.strip().lower() not in _SELF and not config.USER_NAMES & {p.strip()} \
                and not _named(p, words):
            out.append({"kind": "person", "detail": p})
    for a in item.apps:
        if not _named(a, words):
            out.append({"kind": "app", "detail": a})
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def chat_time_problems(conn: sqlite3.Connection, a: float, b: float) -> list[dict]:
    """Incoming chat messages in [a, b) whose send time disagrees with the
    notification that announced them."""
    notes = conn.execute("SELECT timestamp, lower(app_name), content_preview FROM"
                         " notification_events WHERE timestamp >= ? AND timestamp < ?",
                         (a - 86400 * 2, b + 86400 * 2)).fetchall()
    by_app: dict[str, list[tuple[float, str]]] = {}
    for ts, bundle, preview in notes:
        if bundle in NOTIFYING:
            by_app.setdefault(NOTIFYING[bundle], []).append((ts, _norm(preview)))
    out = []
    for app, chat, who, text, sent, key in conn.execute(
            "SELECT app, chat, sender, text, sent_at, key FROM chat_messages WHERE from_me = 0"
            " AND sent_at >= ? AND sent_at < ?", (a, b)):
        if key.count("|") == 1:
            continue   # read from the app's own store ("app|id"): its times are exact
        if slices._day_shifted(conn, app, chat, who, text, sent):
            continue   # a copy a day late, which the log already leaves out
        probe = _norm(text)[:25]   # previews are cut short
        if len(probe) < 12 or app not in by_app:
            continue   # too short to tell one message from another
        hits = [ts for ts, p in by_app[app] if probe in p]
        if not hits:
            continue
        near = min(hits, key=lambda ts: abs(ts - sent))
        if sent - near > EARLY_S or near - sent > LATE_S:
            out.append({"kind": "chat time", "app": app, "chat": chat, "who": who,
                        "sent": sent, "notified": near,
                        "detail": f"{app} [{chat}] {who}: {text[:80]}"})
    return out


def problems(conn: sqlite3.Connection, d: dt.date) -> list[dict]:
    a = slices._midnight(d)
    out = []
    for start, raw in conn.execute("SELECT start, items FROM slices WHERE state = 'done'"
                                   " AND start >= ? AND start < ? ORDER BY start",
                                   (a, a + 86400)):
        items = [it for it in slices.items_of(raw) if it.logs]
        if not items:
            continue   # nothing said, or read before items kept their log lines
        b = start + slices.SLICE_S
        lines = slices.timeline(conn, start, b)
        titles = [f"{app} {title}" for _, _, app, title, _ in slices.frames(conn, start, b)]
        titles += [f"{did} {ents}" for did, ents in conn.execute(
            "SELECT did, entities FROM screen_notes WHERE start_ts < ? AND end_ts >= ?",
            (b, start))]
        pages = frozenset(slices._clip((u or "").split("#")[0], 80) for (u,) in conn.execute(
            "SELECT url FROM page_content_events WHERE timestamp >= ? AND timestamp < ?",
            (start, b)))
        for it in items:
            for p in item_problems(lines, titles, it, pages):
                out.append({**p, "slice": start, "item": it.text})
    for p in chat_time_problems(conn, a, a + 86400):
        out.append({**p, "slice": slices.floor(p["sent"]), "item": ""})
    return out


def report(ps: list[dict]) -> str:
    if not ps:
        return "Everything Low said agrees with its records."
    by: dict[str, list[dict]] = {}
    for p in ps:
        by.setdefault(p["kind"], []).append(p)
    lines = []
    for k, rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"\n{k} ({len(rows)})")
        for p in rows:
            t = dt.datetime.fromtimestamp(p["slice"]).strftime("%H:%M")
            if k == "chat time":
                off = round((p["notified"] - p["sent"]) / 60)
                lines.append(f"  {t}  notified {off:+d} min from its send time  {p['detail']}")
            else:
                lines.append(f"  {t}  {p['detail'][:110]}  ← {p['item'][:60]}")
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    days = [a for a in argv if not a.startswith("--")]
    d = dt.date.fromisoformat(days[0]) if days else dt.date.today()
    conn = sqlite3.connect(config.DB_PATH)
    ps = problems(conn, d)
    print(json.dumps(ps) if "--json" in argv else report(ps))


if __name__ == "__main__":
    main(sys.argv[1:])
