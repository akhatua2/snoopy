"""Leisure: time on shows, feeds, casual chats and games, day by day.

Measured from Mid's parts, no model call. A part counts as:
- watching: it played alongside (a show, a video) or a streaming app led it;
- feeds: X, Instagram, Reddit and the like led it;
- chats: messages or calls with people, with no work app in it;
- games: a game app led it.

Parts of the same show on the same day are one row ("Percy Jackson", with
its episodes), named by the High story they sit in. A show that played
alongside says what it played alongside.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from collections import defaultdict

STREAMING = {"Hulu", "Netflix", "Prime Video", "YouTube", "Disney+", "Max", "TV",
             "Apple TV", "Twitch", "Crunchyroll", "Spotify", "Music"}
FEEDS = {"X", "Twitter", "Instagram", "Reddit", "TikTok", "Facebook", "Threads"}
CHAT = {"Messages", "iMessage", "WhatsApp", "Instagram", "FaceTime", "Discord", "Telegram",
        "Signal", "Google Meet"}
WORK = {"Slack", "Mail", "Gmail", "Claude", "Claude Code", "Terminal", "iTerm2", "Code",
        "Visual Studio Code", "GitHub", "Google Calendar", "Calendar", "Notion", "Linear"}
GAMES = {"Steam", "Chess", "Lichess", "Minecraft", "Wordle", "NYT Games", "Epic Games Launcher"}
BROWSERS = {"Google Chrome", "Chrome", "Safari", "Arc", "Firefox", "browser", "Brave"}
KEEP_DAYS = 3
_READING = re.compile(r"\b(paper|arxiv|thesis|docs?)\b", re.I)   # reading for work, not a feed

LABEL = {"watching": "Watching", "feeds": "Scrolling", "chats": "Chatting", "games": "Playing"}


def kind_of(part: dict, row_title: str = "") -> str | None:
    apps = [a for a in part.get("apps", []) if a not in BROWSERS]
    lead = set(apps[:2])
    allapps = set(apps)
    if part.get("kind") == "away":
        return None
    if part.get("kind") == "alongside" or lead & STREAMING:
        return "watching"
    if lead & GAMES:
        return "games"
    if part.get("people") and allapps and allapps <= CHAT:
        return "chats"
    if row_title.lower() == "friends" and not allapps & WORK:
        return "chats"
    if lead & FEEDS and not allapps & WORK and not _READING.search(part.get("title", "")):
        return "feeds"
    return None


def _hours(start: float, end: float, minutes: float) -> dict[int, float]:
    """Spread a part's minutes over the hours of its span."""
    out: dict[int, float] = defaultdict(float)
    span = max(end - start, 60)
    t = start
    while t < end:
        nxt = min(end, (t // 3600 + 1) * 3600)
        h = dt.datetime.fromtimestamp(t).hour
        out[h] += minutes * (nxt - t) / span
        t = nxt
    return out


def days(conn: sqlite3.Connection, now: float) -> list[dict]:
    """Newest day last: {date, rows: [{kind, label, title, detail, start, end,
    minutes, hours, apps, parts}]}."""
    floor = dt.datetime.combine(dt.date.fromtimestamp(now) - dt.timedelta(days=KEEP_DAYS - 1),
                                dt.time()).timestamp()
    try:
        rows = {u: json.loads(d) for u, d in conn.execute("SELECT uid, data FROM high_rows")}
        parts = [json.loads(d) for (d,) in conn.execute(
            "SELECT data FROM mid_activities WHERE end > ? ORDER BY start", (floor,))]
    except sqlite3.OperationalError:
        return []
    doing = [p for p in parts if p.get("kind") == "doing"]
    groups: dict[tuple, dict] = {}
    for p in parts:
        rt = rows.get(p.get("row") or "", {}).get("title", "")
        k = kind_of(p, rt)
        if not k:
            continue
        day = dt.date.fromtimestamp(max(p["start"], floor)).isoformat()
        title = rt if k == "watching" and rt else p["title"]
        if k == "chats":
            title = ", ".join(p.get("people", [])[:3]) or p["title"]
        g = groups.setdefault((day, k, title), {
            "kind": k, "label": LABEL[k], "title": title, "start": p["start"], "end": p["end"],
            "minutes": 0.0, "hours": defaultdict(float), "apps": [], "parts": [],
            "alongside": defaultdict(float)})
        g["start"], g["end"] = min(g["start"], p["start"]), max(g["end"], p["end"])
        g["minutes"] += p["minutes"]
        for h, m in _hours(p["start"], p["end"], p["minutes"]).items():
            g["hours"][h] += m
        g["apps"] += [a for a in p["apps"] if a not in g["apps"] and a not in BROWSERS]
        g["parts"].append(p["title"])
        if p.get("kind") == "alongside":
            for q in doing:
                ov = min(p["end"], q["end"]) - max(p["start"], q["start"])
                if ov > 0:
                    # weigh by how much of its span it was really being done
                    busy = q["minutes"] * 60 / max(q["end"] - q["start"], 60)
                    name = rows.get(q.get("row") or "", {}).get("title") or q["title"]
                    g["alongside"][name] += ov * min(busy, 1)
    out: dict[str, list] = defaultdict(list)
    for (day, _k, _t), g in groups.items():
        if g["minutes"] < 1:
            continue
        best = max(g["alongside"].items(), key=lambda x: x[1], default=("", 0))
        side = best[0] if best[1] >= 5 * 60 else ""   # a passing overlap isn't "alongside"
        parts = [x for x in dict.fromkeys(g["parts"]) if x != g["title"]]
        g["detail"] = (f"Alongside {side}" if side else "") or ", ".join(parts[:3])
        g["minutes"] = round(g["minutes"])
        g["hours"] = [round(g["hours"].get(h, 0), 1) for h in range(24)]
        g["apps"] = g["apps"][:3]
        del g["alongside"]
        out[day].append(g)
    return [{"date": d, "rows": sorted(rs, key=lambda r: -r["minutes"])}
            for d, rs in sorted(out.items())]
