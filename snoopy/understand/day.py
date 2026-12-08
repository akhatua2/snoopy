"""The Today timeline: what you did today, as a few plain rows.

Three tiers, built mostly by code so they are stable and cheap:

- Episodes (Low): a stretch on one subject, cut from the window log. The
  subject is a *key*: a person or group chat (``chat:Sourabh Daroji``), a
  Slack channel, a project you worked on with Claude Code, a web page, or an
  app. Messages you sent from your phone become episodes too, so texting
  without the Mac still counts.
- Threads (Mid): all episodes with the same key, whenever they happened, so
  chatting with Sourabh at 1 pm and again at 5 pm is one thread, while two
  different people are two threads. A short detour (a quick search, a glance
  at a page) sandwiched inside another thread joins that thread instead of
  standing alone.
- Rows (High): the model groups threads into the few rows of the dropdown
  and writes each headline. Casual chats can share a row, unrelated work
  never does, trivia is left out.

People are named through ``people.json`` in the data folder, an alias map
(handle or contact name -> what you call them), e.g. ``{"anomitra_de":
"Ano"}``.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import snoopy.config as config
from snoopy import journal

EPISODE_GAP_S = 5 * 60      # a pause longer than this ends an episode
DETOUR_MAX_S = 5 * 60       # a side trip shorter than this can join a thread
DETOUR_WINDOW_S = 10 * 60   # ...if that thread is on both sides within this
CONTEXT_S = 5 * 60          # how far to look for the chat behind a window
MIN_THREAD_S = 45           # threads shorter than this (and silent) are noise
NOW_WINDOW_S = 10 * 60      # the "now" row is the one you spent this window on
ROWS_RELABEL_S = config.SESSION_RELABEL_S

_CODE_APPS = {"Claude", "Code", "Cursor", "iTerm2", "Terminal", "Ghostty", "Warp"}
_BROWSERS = {"Google Chrome", "Safari", "Arc", "Firefox", "Brave Browser", "Microsoft Edge"}
_FEEDS = {"x.com", "twitter.com", "www.reddit.com", "www.youtube.com", "news.ycombinator.com",
          "www.instagram.com", "www.linkedin.com", "www.facebook.com"}
_BOT_RE = re.compile(r"@rbm\.goog$|\(smsft\)$|^\d{3,6}$")
_SLACK_RE = re.compile(r"^[*!]?\s*(.+?) \((DM|Channel)\) - (.+?) - Slack$")
_WA_RE = re.compile(r"^(Your message|message), (.*), (\d{1,2}:\d{2}) ?([AP]M)(?:, |$)")

ROWS_SCHEMA = {
    "type": "object",
    "properties": {"rows": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "row": {"type": "string"},
            "headline": {"type": "string"},
            "threads": {"type": "array", "items": {"type": "integer"}},
            "merge": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["row", "headline", "threads", "merge"],
        "additionalProperties": False,
    }}},
    "required": ["rows"],
    "additionalProperties": False,
}

ROWS_PROMPT = """Below are the threads of {owner}'s day so far: each is one \
subject (a person, a channel, a project, a page) with when it happened, how \
long it was on their screen, and what the logs show about it. Turn them into \
the rows of their "Today" timeline, a short list they glance at to remember \
their day.

Grouping:
- A full day should come to roughly 4-7 rows. Fold small things into a \
bigger row or leave them out.
- Every conversation {owner} took part in appears somewhere, but casual \
conversations with friends and family may share one row ("Texted A about x, \
B about y"). Work conversations (colleagues, advisors, collaborators) get \
their own row.
- A conversation stays a conversation row even when it touched on some work; \
it joins a work row only when the conversation itself was that work.
- Conversation headlines always say who (first names, or the group's name). \
A topic is added only when the messages show it; a row of several people \
may just list who.
- Threads about the same piece of work belong in one row even when they \
happened hours apart or in different apps.
- Never put unrelated work in one row.
- Leave out what says nothing about the day: notifications, automated \
messages, scrolling feeds for a few minutes, a page opened and closed.

Headline:
- Each headline must tell {owner} something they could not guess from the \
app alone: what it was about, what came of it, or who it was with and why. \
A bare activity ("Texted X", "Worked on Y", "Browsed Z") is never enough; add \
the topic or the specific part.
- Keep the specific detail even if the line gets longer; cut filler words \
instead. At most 12 words, past tense, starting with a verb, no "You".
- Match the verb to the evidence. Screen time under 2 minutes is opening or \
glancing at something, a few minutes is skimming, only long stretches are \
reading or studying. Never claim more effort than the minutes show.
- When a coding agent (Claude Code) did the work, credit it: "had Claude \
Code ..." or "... with Claude Code".
- Name things the way {owner} would: first names for people, the short name \
of a project, a paper's or document's own title, never a category \
("cascaded RL", "messaging").
- Only use facts in the threads. If a thread's topic is unknown, say less \
rather than guess.

Updating the timeline:
The timeline already shows the rows below (R1, R2, ...). {owner} has seen \
them, so change as little as possible. Below them are the threads with new \
activity since, and the threads of rows that are still open.
- Output only rows you change or create. A row you don't output stays exactly \
as it is.
- To add threads to an existing row, output it with its id ("row": "R2"), \
its full new headline, and the thread numbers to add. Its current threads \
stay in it. Prefer this whenever a thread continues what a row is about \
(another friend texted, more work on the same project).
- A thread that is a separate subject gets a new row ("row": "new").
- Reword an existing row only when its threads now say something its \
headline should; otherwise keep its headline word for word.
- Two rows that turn out to be the same people or the same subject (a group \
chat and a one-on-one with the same friend about the same thing) can be \
merged: output the row that stays with the new headline and list the ids of \
the rows folded into it in "merge". Otherwise "merge" is []. Merge only when \
it is clearly one thing.
- Threads you leave out are not shown.

Rows on the timeline:
{rows}

Threads:
{threads}"""


# ── people ──────────────────────────────────────────────────────────────

def _people_path() -> Path:
    return config.DATA_DIR / "people.json"


def load_people() -> dict[str, str]:
    try:
        return {k: v for k, v in json.loads(_people_path().read_text()).items()
                if isinstance(v, str)}
    except (OSError, ValueError):
        return {}


# ── tiers ───────────────────────────────────────────────────────────────

@dataclass
class Episode:
    key: str
    kind: str          # chat | channel | work | reading | watching | feed | meeting | other
    name: str
    start: float
    end: float
    active_s: float = 0.0
    apps: Counter = field(default_factory=Counter)
    hours: Counter = field(default_factory=Counter)   # hour -> seconds on screen
    sent: list[float] = field(default_factory=list)
    detours: list[tuple[str, float]] = field(default_factory=list)
    detours_into: str = ""   # set on a side trip: the key of the thread it joined
    windows: set[str] = field(default_factory=set)    # app names as the window log has them


@dataclass
class Thread:
    key: str
    kind: str
    name: str
    episodes: list[Episode]
    apps: Counter = field(default_factory=Counter)
    minutes: list[float] = field(default_factory=lambda: [0.0] * 24)
    sent: int = 0
    evidence: list[str] = field(default_factory=list)

    @property
    def start(self) -> float:
        return min(e.start for e in self.episodes)

    @property
    def end(self) -> float:
        return max(e.end for e in self.episodes)

    @property
    def active_s(self) -> float:
        return sum(e.active_s for e in self.episodes)


class _Logs:
    """Today's side logs, used to find the subject behind a window."""

    def __init__(self, conn: sqlite3.Connection, start: float, end: float):
        self.conn, self.start, self.end = conn, start, end
        self.people = load_people()
        q = lambda sql: conn.execute(sql, (start - CONTEXT_S, end)).fetchall()  # noqa: E731
        self.messages = q("""SELECT timestamp, contact, chat_name, is_from_me, content_preview
                             FROM message_events WHERE timestamp >= ? AND timestamp < ?
                             ORDER BY timestamp""")
        self.whatsapp = q("""SELECT timestamp, chat_name, messages FROM whatsapp_events
                             WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        self.slack = q("""SELECT timestamp, channel_name, messages FROM slack_events
                          WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        self.pages = q("""SELECT timestamp, url, domain, title, content FROM page_content_events
                          WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        self.searches = q("""SELECT timestamp, term FROM search_events
                             WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        self.prompts = q("""SELECT e.timestamp, e.session_id, coalesce(e.cwd, s.cwd), s.title,
                                   e.content_preview, e.message_type, s.project_path
                            FROM claude_events e LEFT JOIN claude_sessions s USING (session_id)
                            WHERE e.timestamp >= ? AND e.timestamp < ?
                              AND (e.message_type = 'user' OR e.message_type LIKE 'tool_use:%')
                            ORDER BY e.timestamp""")
        self.title_domain = {}
        for _ts, _url, domain, title, _c in self.pages:
            if title:
                self.title_domain[_clean_title(title)] = domain or ""

    def person(self, raw: str) -> str:
        raw = (raw or "").strip()
        return self.people.get(raw, raw)

    def nearest(self, rows, ts: float, within: float = CONTEXT_S):
        best, gap = None, within
        for r in rows:
            d = abs(r[0] - ts)
            if d <= gap:
                best, gap = r, d
            elif r[0] > ts + within:
                break
        return best


def _clean_title(title: str) -> str:
    title = re.sub(r"^\(\d+\)\s*", "", title or "")
    return re.sub(r"\s+-\s+(Google Chrome|Safari|Arc)$", "", title).strip()


def _project(cwd: str | None, title: str | None, project_path: str | None = None) -> str:
    """The project behind a Claude Code session: the repo folder, or the
    session's title for scratch chats that have no repo."""
    if cwd and "scratch-workspaces" not in cwd:
        return Path(cwd).name or cwd
    if project_path:  # Claude's folder for the session names the repo it belongs to
        guess = Path("/" + Path(project_path).name.strip("-").replace("-", "/"))
        if guess.is_dir() and guess != Path.home():
            return guess.name
    return (title or "a Claude chat").strip()


def _ig_handles(page) -> list[str]:
    try:
        texts = [p.get("text", "") for p in json.loads(page[4] or "[]")]
    except (ValueError, AttributeError):
        return []
    hits = (re.match(r"Open the profile page of (\S+)", t) for t in texts)
    return [m.group(1) for m in hits if m]


_IG_UI = re.compile(r"^(React to|Reply to|See more|Message actions|Open the profile|Seen|"
                    r"Audio call|Video call|Conversation information|Loading|Enter|Like|"
                    r"Add Photo|Voice Clip|Choose an emoji|Message\b)|"
                    r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun|Today|Yesterday)?\s*\d{1,2}:\d{2}")


def _ig_messages(page) -> list[str]:
    """Message texts of an open Instagram DM (the part after its header)."""
    try:
        texts = [p.get("text", "") for p in json.loads(page[4] or "[]")]
    except (ValueError, AttributeError):
        return []
    if "Conversation information" not in texts:
        return []
    body = texts[texts.index("Conversation information") + 1:]
    return [t for t in body if len(t) > 2 and not _IG_UI.search(t)][-6:]


def _instagram_chat(logs: _Logs, ts: float) -> str | None:
    """Who an open Instagram DM is with: everyone whose profile link shows up
    in that conversation (its id is in the URL) at any time today."""
    page = logs.nearest([p for p in logs.pages if "/direct/t/" in (p[1] or "")], ts, 180)
    if not page:
        return None
    chat_id = page[1].rstrip("/").rsplit("/", 1)[-1]
    names: list[str] = []
    for p in logs.pages:
        if chat_id in (p[1] or ""):
            for h in _ig_handles(p):
                if logs.person(h) not in names:
                    names.append(logs.person(h))
    if not names:
        return None
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _subject(logs: _Logs, app: str, title: str, ts: float) -> tuple[str, str, str, str]:
    """(key, kind, name, icon app) of what one window was about."""
    if app == "Messages":
        if title and title != "Messages" and not _BOT_RE.search(title):
            who = logs.person(title)
            return f"chat:{who}", "chat", who, "Messages"
        return "app:Messages", "other", "Messages", "Messages"
    if app == "WhatsApp":
        snap = logs.nearest(logs.whatsapp, ts)
        if snap and snap[1]:
            who = logs.person(snap[1])
            return f"chat:{who}", "chat", who, "WhatsApp"
        return "app:WhatsApp", "other", "WhatsApp", "WhatsApp"
    if app == "Slack":
        m = _SLACK_RE.match(title or "")
        if m:
            name, typ, ws = m.groups()
            if typ == "DM":
                who = logs.person(name)
                return f"chat:{who}", "chat", who, "Slack"
            return f"slack:{ws}/{name}", "channel", f"#{name} ({ws})", "Slack"
        return "app:Slack", "other", "Slack", "Slack"
    if app in _CODE_APPS:
        recent = [p for p in logs.prompts if ts - 15 * 60 <= p[0] <= ts + 60]
        if recent:
            _t, _sid, cwd, stitle, _c, _m, ppath = recent[-1]
            proj = _project(cwd, stitle, ppath)
            return f"work:{proj}", "work", proj, "Claude"
        return f"app:{app}", "other", app, app
    if app in _BROWSERS:
        t = _clean_title(title)
        if "Instagram" in t:
            who = _instagram_chat(logs, ts)
            if who:
                return f"chat:{who}", "chat", who, "Instagram"
            return "web:www.instagram.com", "feed", "Instagram", "Instagram"
        if t.endswith(" - YouTube"):
            return f"web:{t[:80]}", "watching", t[:-10][:80], app
        if t.endswith(" / X") or t == "X":
            return "web:x.com", "feed", "x.com", app
        domain = logs.title_domain.get(t, "")
        if domain in _FEEDS:
            return f"web:{domain}", "feed", domain.removeprefix("www."), app
        if domain == "meet.google.com" or t.startswith("Meet -"):
            return f"meet:{t}", "meeting", t, app
        if t:
            return f"web:{t[:80]}", "reading", t[:80], app
    return f"app:{app}", "other", app, app


def _phone_messages(logs: _Logs) -> list[tuple[float, str, str, str]]:
    """Messages you sent, as (ts, key, name, icon app), wherever they were
    typed. iMessage from the log; WhatsApp parsed from chat snapshots."""
    out = []
    for ts, contact, chat, mine, _p in logs.messages:
        if not mine or _BOT_RE.search(contact or ""):
            continue
        who = logs.person(chat if chat and chat != contact else contact)
        if who:
            out.append((ts, f"chat:{who}", who, "Messages"))
    day = dt.date.fromtimestamp(logs.start)
    seen = set()
    for _ts, chat, msgs in logs.whatsapp:
        who = logs.person(chat or "")
        for m in _json_list(msgs):
            hit = _WA_RE.match(m.get("text", ""))
            if not who or not hit or hit.group(1) != "Your message":
                continue
            t = dt.datetime.strptime(f"{hit.group(3)} {hit.group(4)}", "%I:%M %p").time()
            ts = dt.datetime.combine(day, t).timestamp()
            if (who, ts, hit.group(2)) not in seen and logs.start <= ts < logs.end:
                seen.add((who, ts, hit.group(2)))
                out.append((ts, f"chat:{who}", who, "WhatsApp"))
    return sorted(out)


def _json_list(text) -> list[dict]:
    try:
        v = json.loads(text or "[]")
    except ValueError:
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def build_episodes(conn: sqlite3.Connection, start: float, end: float,
                   logs: _Logs | None = None) -> list[Episode]:
    logs = logs or _Logs(conn, start, end)
    rows = conn.execute(
        """SELECT timestamp, app_name, window_title, duration_s, keyboard_idle_s,
                  mouse_idle_s, active_s FROM window_events
           WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""", (start, end)).fetchall()
    eps: list[Episode] = []
    open_by_key: dict[str, Episode] = {}
    last: Episode | None = None
    for ts, raw_app, title, dur, ki, mi, act in rows:
        app = (raw_app or "").replace("\u200e", "").strip()
        if not app or app in config.WINDOW_EXCLUDED_APPS:
            continue
        eff = journal._effective_active(dur, ki, mi, act)
        if eff < 3:
            continue
        key, kind, name, icon = _subject(logs, app, title or "", ts)
        if last is not None and last.key == key and ts - last.end <= EPISODE_GAP_S:
            ep = last
        else:
            ep = Episode(key, kind, name, ts, ts)
            eps.append(ep)
        ep.end = max(ep.end, ts + eff)
        ep.active_s += eff
        ep.apps[icon] += eff
        ep.windows.add(raw_app)
        h = dt.datetime.fromtimestamp(ts).hour
        ep.hours[h] += eff
        open_by_key[key] = ep
        last = ep

    # Messages sent with no matching screen time (typed on the phone).
    for ts, key, name, icon in _phone_messages(logs):
        ep = next((e for e in eps if e.key == key
                   and e.start - EPISODE_GAP_S <= ts <= e.end + EPISODE_GAP_S), None)
        if ep is None:
            ep = Episode(key, "chat", name, ts, ts)
            eps.append(ep)
        ep.start, ep.end = min(ep.start, ts), max(ep.end, ts)
        ep.sent.append(ts)
        ep.apps[icon] += 1
    eps.sort(key=lambda e: e.start)
    _absorb_detours(eps)
    return eps


def _absorb_detours(eps: list[Episode]) -> None:
    """A short side trip with the same thread on both sides joins that thread
    (searching something mid-chat, then going back to the chat). Chats you
    wrote in, channels, meetings and work never join another thread, nor does
    anything you spent DETOUR_MAX_S on over the day: those are their own."""
    total: Counter = Counter()
    for e in eps:
        total[e.key] += e.active_s
    for i, e in enumerate(eps):
        if e.sent or e.kind in ("chat", "channel", "meeting", "work") \
                or total[e.key] >= DETOUR_MAX_S:
            continue  # a thread of its own, not a side trip
        before = [p for p in eps[:i] if p.key != e.key and not p.detours_into
                  and e.start - DETOUR_WINDOW_S <= p.end <= e.start + 1]
        after_keys = {n.key for n in eps[i + 1:]
                      if e.end - 1 <= n.start <= e.end + DETOUR_WINDOW_S}
        host = next((p for p in reversed(before) if p.key in after_keys), None)
        if host is None:
            continue
        host.detours.append((e.name, e.active_s))
        e.detours_into = host.key


def build_threads(conn: sqlite3.Connection, start: float, end: float) -> list[Thread]:
    """Today's threads, oldest first, each with what the logs show about it."""
    logs = _Logs(conn, start, end)
    eps = build_episodes(conn, start, end, logs)
    threads: dict[str, Thread] = {}
    for e in eps:
        key = e.detours_into or e.key
        t = threads.get(key)
        if t is None:
            host = next((x for x in eps if x.key == key), e)
            t = threads[key] = Thread(key, host.kind, host.name, [])
        t.episodes.append(e)
        if e.detours_into:
            continue  # its time counts, its apps don't change the thread's icon
        t.apps.update(e.apps)
    for t in threads.values():
        for e in t.episodes:
            for h, s in e.hours.items():
                t.minutes[h] += s / 60
            for ts in e.sent:
                h = dt.datetime.fromtimestamp(ts).hour
                t.minutes[h] = max(t.minutes[h], 1.0)
            t.sent += len(e.sent)
        t.evidence = _evidence(conn, logs, t)
    out = [t for t in threads.values() if t.active_s >= MIN_THREAD_S or t.sent]
    return sorted(out, key=lambda t: t.start)


def _within(t: Thread, ts: float, pad: float = 60) -> bool:
    return any(e.start - pad <= ts <= e.end + pad for e in t.episodes)


def _short(text: str, n: int = 90) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _evidence(conn: sqlite3.Connection, logs: _Logs, t: Thread) -> list[str]:
    ev: list[str] = []
    if t.kind == "chat":
        who = t.name
        members = sorted({logs.person(contact) for _ts, contact, chat, mine, _p in logs.messages
                          if chat and logs.person(chat) == who and not mine
                          and contact and contact != chat})
        if members:
            ev.append(f"group chat; members: {', '.join(members)}")
        msgs = [(ts, mine, p) for ts, contact, chat, mine, p in logs.messages
                if logs.person(chat if chat and chat != contact else contact) == who and p]
        for _ts, mine, p in msgs[-10:]:
            ev.append(f"{'you' if mine else who}: {_short(p, 70)}")
        for _ts, chat, raw in logs.whatsapp:
            if logs.person(chat or "") != who:
                continue
            for m in _json_list(raw)[-8:]:
                hit = _WA_RE.match(m.get("text", ""))
                if hit:
                    ev.append(f"{'you' if hit.group(1) == 'Your message' else who}: "
                              f"{_short(hit.group(2), 70)}")
        for _ts, chan, raw in logs.slack:
            m = re.match(r"^[*!]?\s*(.+?) \(DM\)", chan or "")
            if m and logs.person(m.group(1)) == who:
                for x in _json_list(raw)[-6:]:
                    sender = x.get("sender", "")
                    mine = sender in config.USER_NAMES
                    ev.append(f"{'you' if mine else who}: {_short(x.get('text', ''), 90)}")
        if t.apps.get("Instagram"):
            for p in logs.pages:
                if "/direct/t/" in (p[1] or "") and _within(t, p[0]):
                    ev += [f"in the chat: {_short(x, 70)}" for x in _ig_messages(p)]
            ev = list(dict.fromkeys(ev))[-8:]
    elif t.kind == "channel":
        chan = t.key.split("/", 1)[-1]
        for ts, name, raw in logs.slack:
            if chan in (name or "") and _within(t, ts):
                for x in _json_list(raw)[-3:]:
                    ev.append(f"{x.get('sender', '')}: {_short(x.get('text', ''), 70)}")
    elif t.kind == "work":
        for ts, _sid, cwd, stitle, preview, mtype, ppath in logs.prompts:
            if mtype == "user" and _project(cwd, stitle, ppath) == t.name and preview:
                ev.append(f"asked Claude Code: {_short(preview, 80)}")
        ev = ev[-6:]
        for (title, summary) in conn.execute(
                "SELECT title, summary FROM activity_sessions WHERE end_ts > ? AND start_ts < ?",
                (t.start, t.end)):
            if title and t.name.lower() in f"{title} {summary}".lower():
                ev.append(f"session: {title}: {_short(summary, 80)}")
    else:
        ev.append(f"page or app: {t.name}")
        for ts, term in logs.searches:
            if _within(t, ts):
                ev.append(f"searched: {term}")
    for e in t.episodes:
        for name, secs in e.detours:
            ev.append(f"side trip: {_short(name, 60)} ({max(1, round(secs / 60))} min)")
    for (did,) in conn.execute(
            "SELECT did FROM screen_notes WHERE end_ts > ? AND start_ts < ?", (t.start, t.end)):
        if did and t.name.lower() in did.lower():
            ev.append(f"screen: {_short(did, 100)}")
    seen, out = set(), []
    for line in ev:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out[-12:]


# ── rows ────────────────────────────────────────────────────────────────

_ROWS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS day_rows (
    day TEXT NOT NULL,
    position INTEGER NOT NULL,
    headline TEXT,
    threads TEXT,       -- JSON list of thread keys
    apps TEXT,          -- JSON list of icon apps, most used first
    start_ts REAL,
    marks TEXT,         -- JSON {thread key: activity mark} as of the last write
    model TEXT,
    created_at REAL,    -- when the model last wrote the day's rows
    PRIMARY KEY (day, position)
);
DROP TABLE IF EXISTS activity_threads;
"""
# Threads the model left out live in a hidden row at this position, so they
# are not offered again until they have new activity.
_HIDDEN = -1


@dataclass
class Row:
    headline: str
    threads: list[str]
    apps: list[str]
    start: float
    last: float = 0.0
    on_screen: float = 0.0   # end of its latest stretch on screen (not phone messages)
    recent_s: float = 0.0    # seconds on screen in the last NOW_WINDOW_S
    minutes: list[float] = field(default_factory=lambda: [0.0] * 24)
    frame: str | None = None
    frame_back: str | None = None   # newest screenshot of another of its threads


def ensure_schema(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(day_rows)")}
    if cols and "marks" not in cols:  # an early draft of the table; rows are rebuilt
        conn.execute("DROP TABLE day_rows")
    conn.executescript(_ROWS_SCHEMA_SQL)


def _listing(threads: list[Thread]) -> str:
    lines = []
    for i, t in enumerate(threads, 1):
        mins = round(t.active_s / 60)
        what = {"chat": f"conversation with {t.name}", "channel": f"Slack channel {t.name}",
                "work": f"work on {t.name}", "reading": f"page: {t.name}",
                "feed": f"feed: {t.name}", "watching": f"watched: {t.name}",
                "meeting": f"meeting: {t.name}"}.get(t.kind, t.name)
        apps = ", ".join(a for a, _ in t.apps.most_common(3))
        head = (f"{i}. {dt.datetime.fromtimestamp(t.start):%H:%M}-"
                f"{dt.datetime.fromtimestamp(t.end):%H:%M}, {mins} min on screen"
                f"{f', {t.sent} messages sent' if t.sent else ''}, via {apps}: {what}")
        lines.append(head + "".join(f"\n   - {x}" for x in t.evidence))
    return "\n".join(lines)


def _icons(threads: list[Thread]) -> list[str]:
    c: Counter = Counter()
    for t in threads:
        for a, s in t.apps.items():
            c[a] += s
    return [a for a, _ in c.most_common(3)]


def _mark(t: Thread) -> str:
    """Changes when the thread has new activity."""
    return f"{round(t.end)}:{t.sent}:{round(t.active_s // 60)}"


def label_rows(conn: sqlite3.Connection, provider, day_start: float, now: float) -> int:
    """Bring today's rows up to date, changing as little as possible.

    A row whose threads had no new activity since the last write is settled:
    it is shown to the model only by its headline and is never reworded. New
    or changed threads are placed by the model, either into an existing row
    (which is then reworded, e.g. one more friend in the texting row) or into
    a new row. A row only ever gains threads. The model is asked at once when
    a thread appears, otherwise at most every ROWS_RELABEL_S. Returns calls."""
    ensure_schema(conn)
    threads = build_threads(conn, day_start, now)
    if not threads:
        return 0
    day = dt.date.fromtimestamp(day_start).isoformat()
    stored = conn.execute("SELECT position, headline, threads, marks, created_at FROM day_rows "
                          "WHERE day = ? ORDER BY position", (day,)).fetchall()
    marks: dict[str, str] = {}
    for _p, _h, _k, m, _c in stored:
        marks.update(json.loads(m or "{}"))
    changed = [t for t in threads if marks.get(t.key) != _mark(t)]
    if not changed:
        return 0
    last_call = max((c or 0 for *_x, c in stored), default=0)
    if all(t.key in marks for t in changed) and now - last_call < ROWS_RELABEL_S:
        return 0

    by_key = {t.key: t for t in threads}
    changed_keys = {t.key for t in changed}
    rows = [[h, json.loads(k or "[]")] for p, h, k, _m, _c in stored if p != _HIDDEN]
    hidden = next((json.loads(k or "[]") for p, _h, k, _m, _c in stored if p == _HIDDEN), [])
    open_rows = [i for i, (_h, ks) in enumerate(rows) if changed_keys & set(ks)]
    # Offer the changed threads plus the other threads of open rows, for context.
    offered = [t for t in threads if t.key in changed_keys
               or any(t.key in rows[i][1] for i in open_rows)]
    num = {t.key: n for n, t in enumerate(offered, 1)}
    listing = "\n".join(
        f"R{i + 1}. {h}" + (f"  (open: threads {', '.join(str(num[k]) for k in ks if k in num)})"
                           if i in open_rows else "  (settled)")
        for i, (h, ks) in enumerate(rows)) or "(none yet)"
    out = provider.json(ROWS_PROMPT.format(owner=journal._owner(), rows=listing,
                                           threads=_listing(offered)), ROWS_SCHEMA, "day_rows")

    placed = {k for _h, ks in rows for k in ks}
    for r in out["rows"]:
        head = r["headline"].strip()
        add = [offered[n - 1].key for n in r["threads"] if 1 <= n <= len(offered)]
        add = [k for k in add if k not in placed]
        m = re.fullmatch(r"R(\d+)", r["row"].strip())
        target = int(m.group(1)) - 1 if m else -1
        if 0 <= target < len(rows):
            gone = [int(x[1:]) - 1 for x in r.get("merge", []) if re.fullmatch(r"R\d+", x)]
            gone = [g for g in gone if 0 <= g < len(rows) and g != target and rows[g][1]]
            for g in gone:
                add += rows[g][1]
                rows[g][1] = []  # emptied rows are dropped below
            if head and (add or target in open_rows):  # a settled row changes only by growing
                rows[target][0] = head
            rows[target][1] += add
        elif add and head:
            rows.append([head, add])
        placed.update(add)
    hidden = [k for k in dict.fromkeys(hidden + [t.key for t in offered]) if k not in placed]
    rows = [r for r in rows if r[1]]

    def row_tuple(pos, head, keys):
        members = [by_key[k] for k in keys if k in by_key]
        start = min((m.start for m in members), default=now)
        return (day, pos, head, json.dumps(keys), json.dumps(_icons(members)), start,
                json.dumps({k: _mark(by_key[k]) for k in keys if k in by_key}),
                provider.name, now)

    conn.execute("DELETE FROM day_rows WHERE day = ?", (day,))
    conn.executemany("INSERT INTO day_rows VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     [row_tuple(i, h, ks) for i, (h, ks) in enumerate(rows)]
                     + [row_tuple(_HIDDEN, "", hidden)])
    conn.commit()
    return 1


def today_rows(conn: sqlite3.Connection, now: float | None = None) -> list[Row]:
    """The rows to show, with live minutes and the latest screenshot of each,
    oldest first. Cheap: no model calls."""
    now = now or time.time()
    day_start = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()
    try:  # read-only callers (the menu bar) can't create the table
        stored = conn.execute("SELECT headline, threads, apps, start_ts FROM day_rows "
                              "WHERE day = ? AND position >= 0 ORDER BY position",
                              (dt.date.fromtimestamp(day_start).isoformat(),)).fetchall()
    except sqlite3.OperationalError:
        return []
    if not stored:
        return []
    by_key = {t.key: t for t in build_threads(conn, day_start, now)}
    rows = []
    for head, keys, apps, start in stored:
        members = [by_key[k] for k in json.loads(keys or "[]") if k in by_key]
        row = Row(head, json.loads(keys or "[]"), json.loads(apps or "[]"), start)
        if members:
            row.start = min(m.start for m in members)
            row.last = max(m.end for m in members)
            row.on_screen = max((e.end for m in members for e in m.episodes if e.active_s),
                                default=0.0)
            row.recent_s = sum(min(e.active_s, max(0.0, e.end - max(e.start, now - NOW_WINDOW_S)))
                               for m in members for e in m.episodes)
            for m in members:
                row.minutes = [a + b for a, b in zip(row.minutes, m.minutes)]
            shots = sorted(((ts, p) for m in members if (f := _frame(conn, [m]))
                            for ts, p in [f]), reverse=True)
            row.frame = shots[0][1] if shots else None
            row.frame_back = shots[1][1] if len(shots) > 1 else None
        rows.append(row)
    return sorted(rows, key=lambda r: r.start)


def now_row(rows: list[Row]) -> Row | None:
    """The row you're in now: most time on screen in the last NOW_WINDOW_S
    (a glance at a chat doesn't take it), if any."""
    best = max(rows, key=lambda r: r.recent_s, default=None)
    return best if best and best.recent_s >= 30 else None


def _frame(conn: sqlite3.Connection, members: list[Thread]) -> tuple[float, str] | None:
    """(time, path) of the newest kept screenshot taken during one of the
    threads' own episodes (not their side trips) and showing that episode's
    app, so a frame from the moment you switched away never lands on it."""
    best = None
    for e in (e for t in members for e in t.episodes if not e.detours_into and e.windows):
        apps = sorted(e.windows)
        r = conn.execute(
            "SELECT timestamp, path FROM screen_frames WHERE timestamp BETWEEN ? AND ? "
            f"AND path IS NOT NULL AND app_name IN ({','.join('?' * len(apps))}) "
            "ORDER BY timestamp DESC LIMIT 1", (e.start, e.end + 5, *apps)).fetchone()
        if r and (best is None or r[0] > best[0]):
            best = r
    return (best[0], best[1]) if best else None
