"""What the Snoopy window shows, as plain dicts ready for the page.

Everything here reads the database; nothing is sent anywhere. The page asks
for one thing at a time through the window's bridge (see window.py).
"""

from __future__ import annotations

import base64
import datetime as dt
import sqlite3

import snoopy.config as config
from snoopy.understand import slices, story

MAX_STRIP = 4          # screenshots shown for one slice


def _day(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def _midnight(d: dt.date) -> float:
    return dt.datetime.combine(d, dt.time()).timestamp()


def day_name(d: dt.date, today: dt.date) -> str:
    back = (today - d).days
    if back == 0:
        return "Today"
    if back == 1:
        return "Yesterday"
    if back < 7:
        return d.strftime("%A")
    return d.strftime("%A %-d %B")


def days(conn: sqlite3.Connection, now: float, n: int = 7) -> list[dict]:
    """The sidebar's days, newest first: those with anything recorded."""
    slices.ensure_schema(conn)
    today = dt.date.fromtimestamp(now)
    out = []
    for back in range(n):
        d = today - dt.timedelta(days=back)
        a, b = _midnight(d), _midnight(d + dt.timedelta(days=1))
        any_ = back == 0 or conn.execute(
            "SELECT 1 FROM window_events WHERE timestamp >= ? AND timestamp < ? LIMIT 1",
            (a, b)).fetchone()
        if any_:
            out.append({"date": d.isoformat(), "name": day_name(d, today),
                        "short": d.strftime("%a %-d")})
    return out


def day(conn: sqlite3.Connection, date: str, now: float) -> dict:
    """A day's story with each stretch's slices filled in for the Low view."""
    d = _day(date)
    today = dt.date.fromtimestamp(now)
    s = story.load(conn, d)
    read, waiting = slices.progress(conn, d)
    out = {
        "date": date, "name": day_name(d, today), "long": d.strftime("%A, %-d %B"),
        "isToday": d == today, "read": read, "waiting": waiting,
        "lede": "", "rows": [], "alongside": [], "notice": None,
    }
    msg = slices.waiting_message(conn, now)
    if msg:
        out["notice"] = {"line": msg[0], "detail": msg[1]}
    out["low"] = low(conn, d)
    if not s:
        return out
    items = s["items"]
    out["lede"] = s["lede"]
    out["alongside"] = s["alongside"]
    for row in s["rows"]:
        for st in row["stretches"]:
            st["slices"] = _slices(conn, [items[i] for i in st["items"] if i in items])
        out["rows"].append(row)
    # By your last real stay on each, like the menu-bar panel: what you're on
    # now ends the day, and a morning glance doesn't pull a row to the top.
    out["rows"].sort(key=lambda r: r.get("last") or r.get("end") or 0)
    out["builtAt"] = s["built_at"]
    return out


def low(conn: sqlite3.Connection, d: dt.date) -> list[dict]:
    """Every slice of the day in time order, with the stretches away from the
    Mac and the emails that were records, for the Low view. Low shows all of
    it, not just what Mid put in a row."""
    import json

    from snoopy.understand import presence
    a, b = _midnight(d), _midnight(d + dt.timedelta(days=1))
    out, off = [], []
    for start, state, items, pres in conn.execute(
            "SELECT start, state, items, presence FROM slices WHERE start >= ? AND start < ?"
            " ORDER BY start", (a, b)):
        p = presence.of_json(pres)
        if p and p.off_mac:
            off.append(start)
        its = json.loads(items or "[]") if state == "done" else []
        if not its:
            continue
        fs = slices.pick(slices.frames(conn, start, start + slices.SLICE_S), MAX_STRIP)
        out.append({"kind": "slice", "start": start, "items": its,
                    "frames": [{"id": f[0], "ts": f[1], "app": f[2]} for f in fs]})
    for st in presence.stretches(conn, off):
        out.append({"kind": "away", "start": st.start, "end": st.end, "text": st.text})
    try:
        for ts, note in conn.execute(
                "SELECT timestamp, note FROM mail_events WHERE kind = 'fact' AND note IS NOT NULL"
                " AND timestamp >= ? AND timestamp < ?", (a, b)):
            out.append({"kind": "mail", "start": ts, "text": note})
    except sqlite3.OperationalError:
        pass
    out.sort(key=lambda e: (e["start"], e["kind"] != "away"))
    return out


def _slices(conn: sqlite3.Connection, its: list[dict]) -> list[dict]:
    by: dict[float, list[dict]] = {}
    for it in its:
        by.setdefault(it["slice"], []).append(it)
    out = []
    for a in sorted(by):
        fs = slices.pick(slices.frames(conn, a, a + slices.SLICE_S), MAX_STRIP)
        out.append({"start": a, "items": by[a],
                    "frames": [{"id": f[0], "ts": f[1], "app": f[2]} for f in fs]})
    return out


def frame(conn: sqlite3.Connection, fid: int, px: int = 480) -> dict | None:
    """A screenshot as a data URL, `px` on its long side."""
    from snoopy.understand import day as day_mod
    row = conn.execute("SELECT path, timestamp, app_name, window_title FROM screen_frames"
                       " WHERE id = ?", (fid,)).fetchone()
    if not row:
        return None
    path, ts, app, title = row
    cached = _cache_path(fid, px)
    if cached.exists():
        data = cached.read_bytes()
    else:
        src = path or (str(day_mod.thumb_path(fid)) if day_mod.thumb_path(fid).exists() else None)
        if not src:
            return None
        data = _jpeg(src, px)
        if data is None:
            return None
        if px <= 480:  # small copies are kept, so a day opens at once next time
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(data)
    return {"id": fid, "ts": ts, "app": app, "title": title or "",
            "url": "data:image/jpeg;base64," + base64.b64encode(data).decode()}


def _cache_path(fid: int, px: int):
    return config.DATA_DIR / "thumbs" / "app" / f"{fid}_{px}.jpg"


def frame_urls(conn: sqlite3.Connection, shots: dict[int, int]) -> dict[int, str]:
    """Data URLs for many screenshots at once, made in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    rows = {fid: conn.execute("SELECT path FROM screen_frames WHERE id = ?", (fid,)).fetchone()
            for fid in shots}

    def one(item):
        fid, px = item
        cached = _cache_path(fid, px)
        if not cached.exists():
            row = rows.get(fid)
            if not row or not row[0]:
                return fid, None
            data = _jpeg(row[0], px)
            if data is None:
                return fid, None
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(data)
        return fid, "data:image/jpeg;base64," + base64.b64encode(cached.read_bytes()).decode()

    _load_quartz()  # PyObjC loads these lazily, which races across threads
    with ThreadPoolExecutor(8) as pool:
        return {fid: u for fid, u in pool.map(one, shots.items()) if u}


def warm(conn: sqlite3.Connection, date: str, now: float) -> int:
    """Make the small copies a day's page needs ahead of time."""
    shots, _ = media(day(conn, date, now))
    todo = {f: px for f, px in shots.items() if not _cache_path(f, px).exists()}
    return len(frame_urls(conn, todo)) if todo else 0


def _load_quartz() -> None:
    import Quartz
    for name in ("CGImageSourceCreateWithURL", "CGImageSourceCreateThumbnailAtIndex",
                 "kCGImageSourceCreateThumbnailFromImageAlways",
                 "kCGImageSourceCreateThumbnailWithTransform",
                 "kCGImageSourceThumbnailMaxPixelSize", "CGImageDestinationCreateWithData",
                 "CGImageDestinationAddImage", "CGImageDestinationFinalize",
                 "kCGImageDestinationLossyCompressionQuality"):
        getattr(Quartz, name)


def _jpeg(path: str, px: int) -> bytes | None:
    import Quartz
    from Foundation import NSURL, NSMutableData

    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
    if src is None:
        return None
    img = Quartz.CGImageSourceCreateThumbnailAtIndex(src, 0, {
        Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
        Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
        Quartz.kCGImageSourceThumbnailMaxPixelSize: px,
    })
    if img is None:
        return None
    data = NSMutableData.data()
    dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
    Quartz.CGImageDestinationAddImage(dest, img,
                                      {Quartz.kCGImageDestinationLossyCompressionQuality: 0.8})
    return bytes(data) if Quartz.CGImageDestinationFinalize(dest) else None


def media(d: dict) -> tuple[dict[int, int], set[str]]:
    """Every screenshot (id -> size) and app icon a day's page shows, so they
    can arrive with it instead of popping in after."""
    shots: dict[int, int] = {}
    apps: set[str] = set()
    for r in d["rows"]:
        apps |= set(r["apps"])
        shots.update({f: 240 for f in r["frames"]})
        for st in r["stretches"]:
            apps |= set(st["apps"])
            shots.update({f: 240 for f in st["frames"]})
            for sl in st.get("slices", []):
                shots.update({f["id"]: 200 for f in sl["frames"] if f["id"] not in shots})
                apps |= {a for it in sl["items"] for a in it["apps"][:1]}
    for a in d["alongside"]:
        apps |= set(a["apps"])
    return shots, apps


CHAT_APPS = ("Slack", "WhatsApp", "Messages", "Instagram", "Discord", "Telegram", "Mail")


def _chat_apps(parts: list[dict], people: set[str], aliases: dict[str, str]) -> dict[str, str]:
    """The app each person was talked to on, from the Low items that name
    them. Each person gets their own, so a WhatsApp chat in a row that also
    has Slack doesn't show up as Slack."""
    from collections import Counter

    from snoopy.understand import mid
    seen: dict[str, Counter] = {}
    for p in parts:
        for it in p.get("low", []):
            chats = [a for a in it.get("apps", []) if a in CHAT_APPS]
            if not chats:
                continue
            for w in it.get("who", []):
                n = mid._person(w, aliases)
                if n in people:
                    seen.setdefault(n, Counter())[chats[0]] += 1
    return {n: c.most_common(1)[0][0] for n, c in seen.items()}


def thread(conn: sqlite3.Connection, now: float, n_days: int = 3) -> dict:
    """High and Mid as one tree across days: rows (stories) with their parts
    inside, each part with what happened during it and its Low items.
    Shows go in the alongside column. Days only mark places in it."""
    import json

    from snoopy.understand import high, mid
    high.ensure_schema(conn)
    a = _midnight(dt.date.fromtimestamp(now) - dt.timedelta(days=n_days - 1))
    parts = mid.thread(conn, a, now + 3600)
    items: dict[str, dict] = {}
    if parts:
        lo = min(x["start"] for x in parts)
        for (raw,) in conn.execute("SELECT items FROM slices WHERE state = 'done'"
                                   " AND start >= ? AND start < ?", (lo - 300, now)):
            for it in json.loads(raw or "[]"):
                items[it["id"]] = it
    rows_meta = {u: json.loads(d) for u, d in conn.execute("SELECT uid, data FROM high_rows")}
    aliases = mid.people_map(conn)
    groups: dict[str, list[dict]] = {}
    for p in parts:
        p["low"] = sorted((items[i] for i in p["items"] if i in items), key=lambda it: it["slice"])
        groups.setdefault(p.get("row") or f"solo{p['start']}{p['title']}", []).append(p)
    shots: dict[int, int] = {}
    apps: set[str] = set()
    rows, along = [], []
    for u, ps in groups.items():
        meta = rows_meta.get(u) or {"title": ps[0]["title"], "headline": ps[0]["summary"],
                                    "kind": ps[0]["kind"], "links": []}
        ps.sort(key=lambda p: p["start"])
        stretches = _nest_during(ps)
        for st in stretches:   # a link on something small shows on the step it happened in
            st["led"] = [*st.get("led", []), *(x for d in st["during"] for x in d.get("led", []))]
            st["came"] = [*st.get("came", []),
                          *(x for d in st["during"] for x in d.get("came", []))]
        fg = [p for p in ps if p["minutes"] >= 2] or ps
        day = meta.get("day") or (dt.datetime.fromtimestamp(ps[0]["start"])
                                  - dt.timedelta(hours=4)).date().isoformat()
        row = {"uid": u, "day": day, "title": meta["title"],
               "summary": meta.get("headline", ""),
               "kind": meta.get("kind", "doing"), "start": ps[0]["start"],
               "end": min(max(p["end"] for p in ps), meta.get("end") or 1e12),
               "last": max(p["start"] for p in fg),
               "minutes": round(sum((p["end"] - p["start"]) / 60 if p["kind"] == "away"
                                    else p["minutes"] for p in ps)),   # time away is its span
               "place": ps[0].get("place", ""),
               # a story names its own people; older rows had everyone in their parts
               "people": meta["people"] if "people" in meta else
               list(dict.fromkeys(x for p in ps for x in p.get("people", [])))[:6],
               "apps": list(dict.fromkeys(x for p in ps for x in p["apps"]))[:4],
               "frames": next((p["frames"] for p in sorted(ps, key=lambda p: -p["minutes"])
                               if p["frames"]), []),
               "stretches": stretches, "links": meta.get("links", [])}
        row["via"] = _chat_apps(ps, set(row["people"]), aliases)
        apps |= set(row["apps"]) | {x for p in ps for it in p["low"] for x in it["apps"][:1]}
        shots.update({f: 240 for f in row["frames"]})
        rows.append(row)
    by_uid = {r["uid"]: r for r in rows}
    for r in rows:
        for ln in r["links"]:
            t = by_uid.get(ln["to"])
            ln["title"], ln["at"] = (t["title"], t["start"]) if t else ("", 0)
        r["links"] = [ln for ln in r["links"] if ln["title"]]
    for r in rows:
        r["from"] = [{"title": r2["title"], "at": r2["start"], "why": ln["why"], "seen": ln["seen"]}
                     for r2 in rows for ln in r2["links"] if ln.get("to") == r["uid"]]
    rows.sort(key=lambda r: (r["day"], r["start"]))   # by day, then in the order things happened
    along.sort(key=lambda r: r["start"])
    read, waiting = slices.progress(conn, dt.date.fromtimestamp(now))
    return {"rows": rows, "alongside": along, "shots": shots, "apps": sorted(apps),
            "waiting": waiting, "isToday": True, "lede": "", "notice": None}


def _nest_during(ps: list[dict]) -> list[dict]:
    """A row's steps are the parts on its own subject (its main group). Other
    parts in it (a friend's chat, a page, a short call) nest under the step
    they happened during, or the nearest one."""
    from collections import Counter
    for p in ps:
        p["during"] = []
    weight = Counter()
    for p in ps:
        weight[(p.get("group") or p["title"]).strip().lower()] += p["minutes"]
    main_key = weight.most_common(1)[0][0] if weight else ""
    main = [p for p in ps if (p.get("group") or p["title"]).strip().lower() == main_key
            or p["end"] - p["start"] > 45 * 60]
    if not main:
        return ps
    for p in ps:
        if p in main:
            continue
        host = min(main, key=lambda h: 0 if h["start"] <= p["start"] <= h["end"]
                   else min(abs(p["start"] - h["start"]), abs(p["start"] - h["end"])))
        host["during"].append(p)
    return main


def faces(conn: sqlite3.Connection, people: list[str]) -> dict[str, str]:
    """Contacts photos for the people a page names, by the name it shows."""
    from snoopy.app import faces as f
    from snoopy.understand import people as pp
    out = {}
    for p in people:
        u = f.url(pp._names(conn, p))
        if u:
            out[p] = u
    return out


def people_list(conn: sqlite3.Connection, now: float) -> list[str]:
    from snoopy.understand import people
    return people.top(conn, now)


def person(conn: sqlite3.Connection, name: str, now: float) -> dict:
    """One person's conversations of the last few days, oldest first."""
    from snoopy.understand import people
    return {"name": name, "talks": people.thread(conn, name, now)}


def ledger(conn: sqlite3.Connection, now: float) -> dict:
    """To do (open first, by when they're due, then the ones done) and Done."""
    from snoopy.understand import ledger as lg
    floor = now - lg.KEEP_DAYS * 86400
    todo = [e for e in lg.entries(conn, "todo") if (e["ts"] or e["added"]) >= floor
            or e["status"] == "open"]
    done = [e for e in lg.entries(conn, "done") if (e["ts"] or e["added"]) >= floor]
    return {"todo": [e for e in todo if e["status"] == "open"],
            "ticked": [e for e in todo if e["status"] == "done"], "done": done}


def leisure(conn: sqlite3.Connection, now: float) -> dict:
    from snoopy.understand import leisure as ls
    days = ls.days(conn, now)
    return {"days": days, "apps": sorted({a for d in days for r in d["rows"] for a in r["apps"]})}


def open_conn() -> sqlite3.Connection:
    """A read connection for the window (the daemon does all the writing,
    except Ask's own history)."""
    c = sqlite3.connect(config.DB_PATH, timeout=10, check_same_thread=False)
    story.ensure_schema(c)
    from snoopy.understand import high
    high.ensure_schema(c)
    return c

