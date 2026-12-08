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
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import snoopy.config as config
from snoopy import journal
from snoopy.understand import watching

EPISODE_GAP_S = 5 * 60      # a pause longer than this ends an episode
DETOUR_MAX_S = 5 * 60       # a side trip shorter than this can join a thread
DETOUR_WINDOW_S = 10 * 60   # ...if that thread is on both sides within this
CONTEXT_S = 5 * 60          # how far to look for the chat behind a window
MIN_THREAD_S = 45           # threads shorter than this (and silent) are noise
GLANCE_S = 20               # a stretch shorter than this is flipping past
MEETING_MIN_S = 5 * 60      # less than this on a call page isn't a meeting
ERRAND_ASK_S = 3 * 60       # an errand starts this soon after their message
SITTING_GAP_S = 60 * 60     # a chat quiet this long starts a new sitting
APP_SITTING_GAP_S = 15 * 60  # ...and an app with no subject (Mail), this long
GROUP_DM_GAP_S = 15 * 60    # a DM this close to a group chat is the same talk
THIN_CHAT_S = 3 * 60        # a sitting under this, with few lines, is just
THIN_CHAT_LINES = 6         # ...catching up
ROWS_SOFT_MAX = 25          # past this many rows, the model groups harder
NOW_WINDOW_S = 10 * 60      # the "now" row is the one you spent this window on
STAY_S = 60                 # on screen this long counts as being on a row, not a glance
BACKFILL_DAYS = 7           # past days given rows when they have none
THUMB_PX = 360              # long side of the kept copy of a shown screenshot
ROWS_RELABEL_S = config.SESSION_RELABEL_S

_CODE_APPS = {"Claude", "Code", "Cursor", "iTerm2", "Terminal", "Ghostty", "Warp"}
_CLAUDE_TITLE_RE = re.compile(r" - Claude(?: Code)?$")  # "<session> - Claude Code"
_SITTING_RE = re.compile(r"@\d\d:\d\d$")   # the "@15:47" of a later sitting's key
_BROWSER_APPS = {"chrome": "Google Chrome", "safari": "Safari", "arc": "Arc",
                 "firefox": "Firefox", "brave": "Brave Browser", "edge": "Microsoft Edge"}
_BROWSERS = {"Google Chrome", "Safari", "Arc", "Firefox", "Brave Browser", "Microsoft Edge"}
# Streaming sites: time there is watching, which needs no keyboard or mouse.
_VIDEO_SITES = {"play.hbomax.com", "www.hbomax.com", "play.max.com", "www.netflix.com",
                "www.primevideo.com", "www.disneyplus.com", "www.hulu.com", "tv.apple.com",
                "www.tele.party", "www.hotstar.com", "www.crunchyroll.com"}
_VIDEO_TITLE_RE = re.compile(r"\s*(?:•|\||-)\s*(?:HBO Max|Netflix|Prime Video|Disney\+|Hulu)$")
_FEEDS = {"x.com", "twitter.com", "www.reddit.com", "www.youtube.com", "news.ycombinator.com",
          "www.instagram.com", "www.linkedin.com", "www.facebook.com"}
_PHONE_RE = re.compile(r"^\+?[\d\s().-]{7,}$")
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
A row is one thing {owner} would name if asked "what did you do then?": a \
project, a conversation, an errand, a stretch of downtime. Group threads \
the way they'd tell it, not the way the apps split them. The cases below \
are how that question usually comes out:
- Same people, same stretch of time: one row, even across apps and chats \
(a group chat and a DM with one of its members, a call and the texts \
around it). Name what it was mostly about.
- Talk about the thing being built at the time (feedback, design, what \
to build next) is part of that work's row. Talk that just happened \
alongside work is its own row.
- A show or video that played mostly with another window in front (its \
evidence says so) was on in the background: it joins the row of what was \
in front at the time, said as "... while watching <the show>". Watching \
with nothing else going on is its own row.
- An errand done for someone (pages opened between their ask and \
{owner}'s reply, the emails that followed) is one row saying what was \
done and for whom.
- The same work hours apart or in different apps is one row. Unrelated \
work never shares a row.
- Casual chats with nothing specific to say fold together into one row \
that names who (and the topic, where any shows). A chat with a real topic \
gets its own.
- A later sitting with someone is judged on its own; it never joins a row \
from hours earlier just because it's the same person.
- Every conversation {owner} took part in and all work Claude Code did \
appear somewhere. Leave out what says nothing about the day: \
notifications, automated messages, a few minutes of feeds, a page opened \
and closed.
- If a row's threads can't be said in one short sentence, it is two rows. \
Don't merge unrelated things to keep the list short: a busy day can have \
up to about 25 rows.

Headline:
- Each headline must tell {owner} something they could not guess from the \
app alone: what it was about, what came of it, or who it was with and why. \
A bare activity ("Texted X", "Worked on Y", "Browsed Z") is never enough; add \
the topic or the specific part.
- Keep the specific detail even if the line gets longer; cut filler words \
instead. At most 11 words, past tense, starting with a verb, no "You".
- One thought per headline: no semicolons, no stringing unrelated things \
together.
- Conversation headlines say who (first names, or the group's name), and \
the topic when the messages show it. Never "you" or "your": write as if \
{owner} is the unstated subject.
- Match the verb to the evidence. Screen time under 2 minutes is opening or \
glancing at something, a few minutes is skimming, only long stretches are \
reading or studying. Never claim more effort than the minutes show.
- When a coding agent (Claude Code) did the work, credit it: "had Claude \
Code ..." or "... with Claude Code".
- Never write "it", "that" or "this" for something the headline doesn't \
name; if the logs don't say what it was, leave it out.
- Name things the way {owner} would: first names for people (but when two \
people in the threads share a first name, keep what tells them apart, e.g. \
"Rahul C"; someone listed as an unsaved contact is "an unsaved contact"), \
the short name \
of a project, a paper's or document's own title, never a category \
("cascaded RL", "messaging").
- Only use facts in the threads. If a thread's topic is unknown, say less \
rather than guess, and never mention what's missing ("no text shown", \
"unknown topic"): that reads like an error. Just say who, or what was \
shared ("Sent Rahul a couple of photos").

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
    apps: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    hours: defaultdict[int, float] = field(default_factory=lambda: defaultdict(float))  # hour -> s
    sent: list[float] = field(default_factory=list)
    detours: list[tuple[str, float]] = field(default_factory=list)
    detours_into: str = ""   # set on a side trip: the key of the thread it joined
    windows: set[str] = field(default_factory=set)    # app names as the window log has them
    domain: str = ""                                    # site, for browser pages
    pages: list[str] = field(default_factory=list)      # page titles, for a site's visits
    behind_s: float = 0.0    # watching: seconds it played with another window in front


@dataclass
class Thread:
    key: str
    kind: str
    name: str
    episodes: list[Episode]
    apps: defaultdict[str, float] = field(default_factory=lambda: defaultdict(float))
    minutes: list[float] = field(default_factory=lambda: [0.0] * 24)
    sent: int = 0
    evidence: list[str] = field(default_factory=list)
    also: list[str] = field(default_factory=list)   # people whose DMs joined this group chat
    also_keys: list[str] = field(default_factory=list)  # their old keys, still found here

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
        self.visits = q("""SELECT timestamp, url, title, visit_duration_s, browser
                           FROM browser_events
                           WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        self.mail = q("""SELECT timestamp, sender, subject, is_from_me FROM mail_events
                         WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp""")
        try:  # a database from before the playing collector has no table
            self.playing = q("""SELECT timestamp, app_name, window_title, url, duration_s
                                FROM playing_events WHERE timestamp >= ? AND timestamp < ?
                                ORDER BY timestamp""")
        except sqlite3.OperationalError:
            self.playing = []
        # Claude sessions by title, most recent last (so it wins): the
        # window says which one is open by its title.
        self.sessions = {t: (cwd, pp) for t, cwd, pp in conn.execute(
            "SELECT title, cwd, project_path FROM claude_sessions "
            "WHERE title IS NOT NULL ORDER BY last_ts")}
        self.title_domain: dict[str, str] = {}
        for _ts, url, title, _d, _b in self.visits:
            if title and url:
                self.title_domain[_clean_title(title)] = _domain(url)
        for _ts, _url, domain, title, _c in self.pages:
            if title:
                self.title_domain[_clean_title(title)] = domain or ""
        # Also by the title as _watch_name reads it, without direction marks.
        for title, domain in list(self.title_domain.items()):
            self.title_domain.setdefault(_plain(title), domain)

    def person(self, raw: str) -> str:
        raw = (raw or "").strip()
        if raw in self.people:
            return self.people[raw]
        if _PHONE_RE.match(raw):  # not in your contacts: never show the number
            digits = re.sub(r"\D", "", raw)
            return f"unsaved contact …{digits[-4:]}"
        return raw

    def is_person(self, sender: str, who: str) -> bool:
        """Whether an email sender ("Name <a@b>" or a bare address) is `who`:
        by name, or by a full name of theirs spelled out in the address."""
        name = re.sub(r"\s*<.*>$", "", sender).strip().strip('"')
        if name and "@" not in name and self.person(name) == who:
            return True
        local = re.sub(r"[^a-z]", "", sender.lower().split("@")[0].split("<")[-1])
        names = [raw for raw, alias in self.people.items() if alias == who] + [who]
        return any(len(n.split()) > 1 and re.sub(r"[^a-z]", "", n.lower()) in local
                   for n in names)

    def nearest(self, rows, ts: float, within: float = CONTEXT_S):
        best, gap = None, within
        for r in rows:
            d = abs(r[0] - ts)
            if d <= gap:
                best, gap = r, d
            elif r[0] > ts + within:
                break
        return best


def _domain(url: str) -> str:
    m = re.match(r"^[a-z]+://([^/?#]+)", url or "")
    return m.group(1).removeprefix("www.") if m else ""


_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}


def _site_name(domain: str) -> str:
    """The name a site goes by, so its emails can be told apart: "luma" for
    luma.com and for calendar.luma-mail.com, "bbc" for bbc.co.uk. Empty
    when there's no real name (localhost, an IP address)."""
    host = (domain or "").lower().split(":")[0].strip(".>")
    labels = [x for x in host.split(".") if x]
    if len(labels) < 2 or labels[-1].isdigit():
        return ""
    i = -3 if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2 else -2
    name = labels[i].split("-")[0]
    return name if len(name) >= 3 else ""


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
        # The chat open at `ts`: the latest snapshot up to then (the collector
        # takes one on every switch), else the first one after.
        before = [r for r in logs.whatsapp if ts - CONTEXT_S <= r[0] <= ts + 1]
        snap = before[-1] if before else logs.nearest(logs.whatsapp, ts)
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
        session = _CLAUDE_TITLE_RE.sub("", title or "")
        if session != (title or "") and session in logs.sessions:
            cwd, ppath = logs.sessions[session]
            proj = _project(cwd, session, ppath)
            return f"work:{proj}", "work", proj, "Claude"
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
        if _show(logs, t):
            return f"web:{t[:80]}", "watching", _watch_name(logs, t, "", ts), app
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


def _show(logs: _Logs, title: str) -> str:
    """What's being watched, if ``title`` is a streaming site's page."""
    t = re.sub(r"[\u2068\u2069]", "", title).replace("\xa0", " ").strip()
    show = _VIDEO_TITLE_RE.sub("", t)
    if show != t or logs.title_domain.get(title, "") in _VIDEO_SITES:
        return show[:80]
    if _address_site(t) in _VIDEO_SITES:  # a player page with no title (HBO Max)
        return t[:80]
    return ""


_PLAYER_NEAR_S = 30 * 60  # a player page this close in time shows the same thing
_SITE_NAMES = {"hbomax.com": "HBO Max", "max.com": "HBO Max", "netflix.com": "Netflix",
               "hulu.com": "Hulu", "primevideo.com": "Prime Video", "disneyplus.com": "Disney+",
               "peacocktv.com": "Peacock"}


def _stream_site(domain: str) -> str:
    """The streaming service a domain belongs to ("HBO Max" for
    play.hbomax.com), or ""."""
    d = (domain or "").lower()
    return next((n for k, n in _SITE_NAMES.items() if d == k or d.endswith("." + k)), "")
_BROWSE_PAGES = {"Home", "Browse", "Search", "My List", "My Stuff", "TV Shows", "Movies"}


def _plain(title: str) -> str:
    """A title without direction marks and no-break spaces ("⁨Home⁩ • HBO Max")."""
    return re.sub(r"[\u2068\u2069]", "", title).replace("\xa0", " ").strip()


# Chrome shows a page's address when the page has no title of its own:
# "hbomax.com/video/watch/699a…9-".
_ADDRESS_TITLE_RE = re.compile(r"^((?:[\w-]+\.)+[a-z]{2,})/\S*$")


def _address_site(title: str) -> str:
    """The site, as "www.hbomax.com", when a title is only an address."""
    m = _ADDRESS_TITLE_RE.match(title or "")
    if not m:
        return ""
    host = m[1].lower()
    return host if host.count(".") > 1 else f"www.{host}"


_SEASON_EP_RE = re.compile(r"^S\d+\s?E\d+$", re.I)
_TITLE_SPLIT_RE = re.compile(r"\s+(?:\||-|–|—|•|·)\s+")


def _watch_name(logs: _Logs, title: str, url: str, ts: float) -> str:
    """What was playing, on any site. The player page names it best (show,
    season, episode; see watching.py); else the tab title when it says
    ("Show | Netflix"), else the page's first real line."""
    t = _clean_title(title)
    if t.endswith(" - YouTube"):
        return t[:-10][:80]
    t = _plain(t)
    site = _address_site(t)
    address = t.split("…")[0] if site else ""

    def same(r) -> bool:  # the page by its address, or by its title from the window log
        if url:
            return bool(r[1]) and r[1].split("?")[0] == url.split("?")[0]
        if address:  # the title is the page's (shortened) address
            return address in (r[1] or "")
        return _plain(_clean_title(r[3] or "")) == t
    pages = sorted((r for r in logs.pages if same(r)), key=lambda r: abs(r[0] - ts))
    # The nearest snapshot that names what plays: some catch only an ad or
    # the controls.
    for r in pages:
        if abs(r[0] - ts) > _PLAYER_NEAR_S:
            break
        if named := watching.playing(r[1], _json_list(r[4])):
            return named[:80]
    if named := watching.from_title(t):  # "Game of Thrones, Season 5 Episode 4, …"
        return named[:80]
    page = pages[0] if pages else None
    stream = next((n for d in (site, page[2] if page is not None else "",
                               logs.title_domain.get(t, "")) if (n := _stream_site(d))), "")
    show = _VIDEO_TITLE_RE.sub("", t)
    if show != t and show not in _BROWSE_PAGES:
        return show[:80]  # "The Iron Throne • HBO Max"
    if stream:
        # A streaming site whose page doesn't say what plays (an ad, the
        # home page): the site, not a stray line off the page.
        return stream
    if site:
        return site
    if any(len(part.split()) >= 2 for part in _TITLE_SPLIT_RE.split(t)):
        return t[:80]
    words = {w.lower() for w in re.findall(r"\w+", t)}
    if page is not None:
        items = [x.get("text", "").strip() for x in _json_list(page[4])
                 if x.get("type") == "text"]
        for i, text in enumerate(items):
            own = {w.lower() for w in re.findall(r"\w+", text)}
            if len(text) < 4 or text.isupper() or own <= words:
                continue  # a button, a heading, or just the site's name again
            season = next((x for x in items[i + 1:i + 4] if _SEASON_EP_RE.match(x)), "")
            return f"{text} {season}".strip()[:80]
    return t[:80] or _domain(url) or "something"


def _add_playing(eps: list[Episode], logs: _Logs) -> None:
    """Pages that played sound become watching episodes, whether in front or
    behind other windows. While the page was also in front, the window log
    made its own episode for it; that time is the same, so it gives way."""
    spans = []
    for ts, app, title, url, dur in logs.playing:
        page = _clean_title(title or "")
        spans.append((ts, ts + (dur or 0.0), app or "Google Chrome", page[:80],
                       _watch_name(logs, page, url or "", ts)))

    def same_page(e: Episode, page: str, name: str) -> bool:
        return e.kind in ("watching", "reading") and (e.name in (page, name)
                                                     or page in e.pages)

    for e in list(eps):
        if any(same_page(e, page, name) and e.start < end and start < e.end
               for start, end, _a, page, name in spans):
            eps.remove(e)
    playing: list[Episode] = []
    by_key: dict[str, Episode] = {}
    for start, end, app, page, name in spans:
        # The window log's key for the same page, so time in front and time
        # behind are one thread, and rows already showing it keep it.
        key = f"web:{page}"
        ep = by_key.get(key)
        if ep is None or start - ep.end > EPISODE_GAP_S:
            ep = by_key[key] = Episode(key, "watching", name, start, start)
            playing.append(ep)
        dur = end - start
        ep.end = max(ep.end, end)
        ep.active_s += dur
        ep.apps[app] += dur
        ep.windows.add(app)
        ep.hours[dt.datetime.fromtimestamp(start).hour] += dur
        # Behind: the window log has something else in front then.
        front = sum(max(0.0, min(e.end, end) - max(e.start, start)) for e in eps)
        ep.behind_s += min(dur, front)
    eps.extend(playing)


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
        total = journal._effective_active(dur, ki, mi, act)
        watching = app in _BROWSERS and bool(_show(logs, _clean_title(title or "")))
        if total < 3 and not watching:
            continue
        for seg_ts, eff in _segments(logs, app, ts, dur or total, total):
            key, kind, name, icon = _subject(logs, app, title or "", seg_ts)
            if kind == "watching":
                # Watching leaves the keyboard alone: count the time in front.
                eff = max(eff, dur or 0)
            if last is not None and last.key == key and seg_ts - last.end <= EPISODE_GAP_S:
                ep = last
            else:
                ep = Episode(key, kind, name, seg_ts, seg_ts)
                eps.append(ep)
            ep.end = max(ep.end, seg_ts + eff)
            ep.active_s += eff
            ep.apps[icon] += eff
            ep.windows.add(raw_app)
            if kind == "reading":
                ep.domain = logs.title_domain.get(_clean_title(title or ""), "")
            ep.hours[dt.datetime.fromtimestamp(seg_ts).hour] += eff
            open_by_key[key] = ep
            last = ep

    _fill_from_visits(eps, logs)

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
    # Opening a chat app shows whichever chat was open last: a few seconds
    # there, with nothing sent, is passing through the app, not that chat.
    for e in eps:
        if e.kind == "chat" and e.active_s < GLANCE_S and not e.sent and e.windows:
            app = next(iter(e.apps), "") or next(iter(e.windows)).replace("\u200e", "")
            e.key, e.kind, e.name = f"app:{app}", "other", app
    eps.sort(key=lambda e: e.start)
    _bundle_sites(eps)
    asks = [(ts, f"chat:{logs.person(chat if chat and chat != contact else contact)}")
            for ts, contact, chat, mine, _p in logs.messages if not mine]
    _absorb_detours(eps, asks)
    # After side trips: a movie behind your work overlaps everything, and must
    # neither swallow the work's short detours nor be swallowed into them.
    _add_playing(eps, logs)
    eps.sort(key=lambda e: e.start)
    return eps


def _segments(logs: _Logs, app: str, ts: float, dur: float,
              active: float) -> list[tuple[float, float]]:
    """(start, active seconds) pieces of one window row. A WhatsApp window
    doesn't say which chat is open, but the collector notes each switch of
    chat, so the row is cut at those switches; anything else is one piece."""
    if app != "WhatsApp" or dur <= 0:
        return [(ts, active)]
    cuts = [s[0] for s in logs.whatsapp if ts + 1 < s[0] < ts + dur]
    bounds = [ts, *cuts, ts + dur]
    return [(a, active * (b - a) / dur) for a, b in zip(bounds, bounds[1:]) if b > a]


def _fill_from_visits(eps: list[Episode], logs: _Logs) -> None:
    """Pages the browser log has where the window log has nothing (the window
    log can miss tabs opened from another app). Each visit lasts until the
    next one, at most a minute."""
    spans = [(e.start, e.end + 2) for e in eps]
    starts = sorted(a for a, _b in spans)
    visits = logs.visits
    for i, (ts, url, title, _dur, browser) in enumerate(visits):
        if any(a <= ts <= b for a, b in spans):
            continue
        nxt = min(([visits[i + 1][0]] if i + 1 < len(visits) else [ts + 5])
                  + [a for a in starts if a > ts][:1])
        secs = max(1.0, min(nxt - ts, 60.0))
        t = _clean_title(title or "")
        d = _domain(url)
        if not t or d in _FEEDS or f"www.{d}" in _FEEDS:
            continue
        key = f"web:{t[:80]}"
        last = eps[-1] if eps and eps[-1].key == key and ts - eps[-1].end <= 60 else None
        ep = last or Episode(key, "reading", t[:80], ts, ts, domain=_domain(url))
        if last is None:
            eps.append(ep)
        ep.end = max(ep.end, ts + secs)
        ep.active_s += secs
        ep.apps[_BROWSER_APPS.get((browser or "").lower(), "Google Chrome")] += secs
        ep.hours[dt.datetime.fromtimestamp(ts).hour] += secs


def _bundle_sites(eps: list[Episode]) -> None:
    """Pages each too brief to be a thread, on one site and close together,
    add up to one: five event pages opened in a row are "luma.com", not five
    glances. Only pages that could never be a thread alone are bundled, so a
    key already on the timeline is never taken over. A later burst on the
    same site is its own bundle ("web:luma.com@15:10")."""
    total: defaultdict[str, float] = defaultdict(float)
    for e in eps:
        total[e.key] += e.active_s
    last_end: dict[str, float] = {}
    current: dict[str, str] = {}
    for e in eps:
        if not (e.kind == "reading" and e.domain and total[e.key] < MIN_THREAD_S):
            continue
        site = e.domain.removeprefix("www.")
        if site in last_end and e.start - last_end[site] > DETOUR_WINDOW_S:
            current[site] = f"web:{site}@{dt.datetime.fromtimestamp(e.start):%H:%M}"
        current.setdefault(site, f"web:{site}")
        last_end[site] = max(last_end.get(site, 0.0), e.end)
        e.pages.append(e.name)
        e.key, e.name = current[site], site


def _absorb_detours(eps: list[Episode], asks: list[tuple[float, str]] | None = None) -> None:
    """A short side trip with the same thread on both sides joins that thread
    (searching something mid-chat, then going back to the chat). Chats you
    wrote in, channels, meetings and work never join another thread, nor does
    anything you spent DETOUR_MAX_S on over the day: those are their own."""
    asks = asks or []
    total: defaultdict[str, float] = defaultdict(float)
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
        # An errand: done inside a chat, between their message and your reply
        # ("can you try these" ... "Done"). The tightest such chat wins.
        around = [p for p in eps if p is not e and p.kind == "chat" and p.sent
                  and p.start <= e.start <= p.end and not p.detours_into
                  and any(k == p.key and e.start - ERRAND_ASK_S <= ts <= e.start
                          for ts, k in asks)
                  and any(e.start <= ts <= e.end + ERRAND_ASK_S for ts in p.sent)]
        host = min(around, key=lambda p: p.end - p.start, default=None)
        if host is None:
            host = next((p for p in reversed(before) if p.key in after_keys), None)
        if host is None:
            continue
        name = e.name + (f" ({'; '.join(dict.fromkeys(e.pages))})" if e.pages else "")
        host.detours.append((name, e.active_s))
        e.detours_into = host.key


def build_threads(conn: sqlite3.Connection, start: float, end: float) -> list[Thread]:
    """Today's threads, oldest first, each with what the logs show about it."""
    logs = _Logs(conn, start, end)
    eps = build_episodes(conn, start, end, logs)
    sitting = _sittings(eps)
    threads: dict[str, Thread] = {}
    for e in eps:
        key = sitting.get(id(e)) or e.detours_into or e.key
        t = threads.get(key)
        if t is None:
            host = next((x for x in eps if x.key == key), e)
            t = threads[key] = Thread(key, host.kind, host.name, [])
        t.episodes.append(e)
        if e.detours_into:
            continue  # its time counts, its apps don't change the thread's icon
        _add(t.apps, e.apps)
    _merge_group_dms(threads, logs)
    _merge_thin_sittings(threads, logs)
    for t in threads.values():
        for e in t.episodes:
            for h, s in e.hours.items():
                t.minutes[h] += s / 60
            for ts in e.sent:
                h = dt.datetime.fromtimestamp(ts).hour
                t.minutes[h] = max(t.minutes[h], 1.0)
            t.sent += len(e.sent)
        # Listening on a call leaves keyboard and mouse idle, so judge a
        # meeting by how long its page was in front, not by input.
        if t.kind == "meeting" and sum(e.end - e.start for e in t.episodes) < MEETING_MIN_S:
            # A call page open for a few minutes in all, often a tab you kept
            # passing: say so, rather than let it read as a meeting.
            t.kind = "other"
        t.evidence = _evidence(conn, logs, t)
        behind = sum(e.behind_s for e in t.episodes)
        if t.kind == "watching" and behind >= 60:
            t.evidence.append(f"played for {round(behind / 60)} of {round(t.active_s / 60)} min "
                              "with another window in front (on in the background)")
        if t.key.startswith("meet:") and t.kind == "other":
            span = sum(e.end - e.start for e in t.episodes)
            t.evidence.append(f"call page in front {round(span / 60)} min in all, "
                              f"over {len(t.episodes)} visits: not enough to have been in a call")
    out = [t for t in threads.values() if t.active_s >= MIN_THREAD_S or t.sent]
    return sorted(out, key=lambda t: t.start)


def _members(logs: _Logs, group: str) -> list[str]:
    """Who else wrote in a group chat today (empty for a one-to-one chat)."""
    return sorted({logs.person(contact) for _ts, contact, chat, mine, _p in logs.messages
                   if chat and logs.person(chat) == group and not mine
                   and contact and contact != chat})


def _add(into: dict, other: dict) -> None:
    """Add ``other``'s seconds into ``into``, key by key."""
    for k, v in other.items():
        into[k] = into.get(k, 0.0) + v


def _top(seconds: dict[str, float], n: int) -> list[str]:
    """The ``n`` keys with the most seconds (ties keep their first-seen order)."""
    return sorted(seconds, key=lambda k: seconds[k], reverse=True)[:n]


def _absorb(into: Thread, t: Thread) -> None:
    into.episodes = sorted(into.episodes + t.episodes, key=lambda e: e.start)
    _add(into.apps, t.apps)


def _merge_group_dms(threads: dict[str, Thread], logs: _Logs) -> None:
    """A DM with someone in a group chat, within GROUP_DM_GAP_S of that group
    chat, is the same conversation carried on in two places: one thread, the
    group's."""
    for g in [t for t in threads.values() if t.kind == "chat"]:
        members = set(_members(logs, g.name))
        if not members or g.key not in threads:
            continue
        for d in [t for t in threads.values() if t.kind == "chat" and t is not g]:
            close = any(abs(a.start - b.start) <= GROUP_DM_GAP_S
                        or abs(a.end - b.start) <= GROUP_DM_GAP_S
                        or abs(b.end - a.start) <= GROUP_DM_GAP_S
                        for a in g.episodes for b in d.episodes)
            if d.name in members and close and not d.also:
                _absorb(g, d)
                g.also.append(d.name)
                g.also_keys += [d.key, *d.also_keys]
                del threads[d.key]


def _merge_thin_sittings(threads: dict[str, Thread], logs: _Logs) -> None:
    """Sittings exist so a real talk can go with what it was about. Short
    sittings with the same person (each just a few lines) stay together as
    one thread: "caught up with Mangs", not the same person three times."""
    def thin(t: Thread) -> bool:
        lines = sum(1 for ts, *_r in logs.messages if _within(t, ts, pad=CONTEXT_S))
        return t.active_s < THIN_CHAT_S and t.sent + lines <= THIN_CHAT_LINES
    by_person: dict[str, list[Thread]] = {}
    for t in sorted(threads.values(), key=lambda t: t.start):
        if t.key.startswith("chat:") and not t.also:
            by_person.setdefault(_SITTING_RE.sub("", t.key), []).append(t)
    for sittings in by_person.values():
        keep: Thread | None = None
        for t in sittings:
            if not thin(t):
                keep = None
                continue
            if keep is None:
                keep = t
                continue
            _absorb(keep, t)
            keep.also_keys += [t.key, *t.also_keys]
            del threads[t.key]


def _sittings(eps: list[Episode]) -> dict[int, str]:
    """Chats (and apps with no subject of their own, like Mail) split into
    sittings: after SITTING_GAP_S of quiet, the same person is a new thread
    ("chat:Sourabh@15:47"), so the afternoon's talk can go with what it was
    about. An app is new after APP_SITTING_GAP_S: checking Mail every hour
    is many short visits, not one all-day thread. The first sitting keeps the plain key, so
    keys already on the timeline don't change. Side trips follow their host."""
    out: dict[int, str] = {}
    current: dict[str, str] = {}
    last_end: dict[str, float] = {}
    for e in eps:
        key = e.detours_into or e.key
        if not key.startswith(("chat:", "app:")):
            continue
        if e.detours_into:
            out[id(e)] = current.get(key, key)
            continue
        gap = SITTING_GAP_S if key.startswith("chat:") else APP_SITTING_GAP_S
        if key in last_end and e.start - last_end[key] > gap:
            current[key] = f"{key}@{dt.datetime.fromtimestamp(e.start):%H:%M}"
        current.setdefault(key, key)
        last_end[key] = max(last_end.get(key, 0.0), e.end)
        out[id(e)] = current[key]
    return out


def _canonical(threads: list[Thread]) -> dict[str, Thread]:
    """Every key a thread is known by, including keys of threads merged into
    it, so rows stored under an old key still find it."""
    out = {}
    for t in threads:
        for k in (*t.also_keys, t.key):
            out[k] = t
    return out


def _canon_keys(keys: list[str], by_key: dict[str, Thread]) -> list[str]:
    return list(dict.fromkeys(by_key[k].key if k in by_key else k for k in keys))


def _within(t: Thread, ts: float, pad: float = 60, min_s: float = 0) -> bool:
    """Whether ts falls in (or near) one of the thread's stretches; with min_s,
    only stretches at least that long count, so a tab you flipped past doesn't
    pick up what you did around it."""
    return any(e.active_s >= min_s and e.start - pad <= ts <= e.end + pad
               for e in t.episodes)


def _readable(text: str) -> str:
    """A message preview as words: the object-replacement character iMessage
    puts where a photo or file was becomes "[photo]"."""
    n = text.count("\ufffc")
    rest = text.replace("\ufffc", "").strip()
    if not n:
        return text
    tag = "[photo]" if n == 1 else f"[{n} photos]"
    return f"{tag} {rest}".strip()


def _short(text: str, n: int = 90) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _evidence(conn: sqlite3.Connection, logs: _Logs, t: Thread) -> list[str]:
    ev: list[str] = []
    if t.kind == "chat":
        who = t.name
        names = {who, *t.also}
        members = _members(logs, who)
        if members:
            ev.append(f"group chat; members: {', '.join(members)}")
        for other in t.also:
            ev.append(f"also a direct chat with {other} (a member) at the same time")
        msgs = []
        for ts, contact, chat, mine, p in logs.messages:
            where = logs.person(chat if chat and chat != contact else contact)
            if where in names and p and _within(t, ts, pad=CONTEXT_S):
                speaker = "you" if mine else (logs.person(contact) if where == who and members
                                              else where)
                msgs.append((ts, f"{speaker}{' (DM)' if where != who else ''}: "
                                 f"{_short(_readable(p), 70)}"))
        # The opening says what a chat was about, the end how it went.
        if len(msgs) > 14:
            msgs = msgs[:5] + [(0, "…")] + msgs[-8:]
        ev += [line for _ts, line in msgs]
        for ts, chat, raw in logs.whatsapp:
            if logs.person(chat or "") not in names or not _within(t, ts, pad=CONTEXT_S):
                continue
            for m in _json_list(raw)[-8:]:
                hit = _WA_RE.match(m.get("text", ""))
                if hit:
                    ev.append(f"{'you' if hit.group(1) == 'Your message' else who}: "
                              f"{_short(hit.group(2), 70)}")
        for ts, chan, raw in logs.slack:
            m = re.match(r"^[*!]?\s*(.+?) \(DM\)", chan or "")
            if m and logs.person(m.group(1)) in names and _within(t, ts, pad=CONTEXT_S):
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
            if _within(t, ts, min_s=GLANCE_S):
                ev.append(f"searched: {term}")
    trips: dict[str, float] = {}
    for e in t.episodes:
        for name, secs in e.detours:
            trips[name] = trips.get(name, 0.0) + secs
    sites: dict[str, list] = {}   # one line per site, its pages listed once
    for name, secs in trips.items():
        m = re.fullmatch(r"(\S+\.\w+) \((.*)\)", name)
        base, page = (m.group(1), m.group(2)) if m else (name, "")
        entry = sites.setdefault(base, [0.0, []])
        entry[0] += secs
        if page and page not in entry[1]:
            entry[1].append(page)
    for base, (secs, pages) in sorted(sites.items(), key=lambda x: -x[1][0])[:4]:
        what = f"{base} ({'; '.join(pages)})" if pages else base
        ev.append(f"side trip: {_short(what, 220)} ({max(1, round(secs / 60))} min)")
    errands = [e for e in t.episodes if e.detours_into]
    for ts, sender, subject, mine in logs.mail:
        sender_name = re.sub(r"\s*<.*>$", "", sender or "").strip().strip('"')
        from_them = t.kind == "chat" and _within(t, ts, pad=CONTEXT_S) \
            and logs.is_person(sender or "", t.name)
        sender_site = _site_name(re.sub(r".*@", "", sender or "")) if "@" in (sender or "") \
            else ""
        during = bool(sender_site) and any(
            e.start - 60 <= ts <= e.end + 120 and _site_name(e.domain) == sender_site
            for e in errands)
        if subject and (from_them or during):
            who = "you" if mine else (t.name if from_them else _short(sender_name, 30))
            ev.append(f"email {'from' if not mine else 'by'} {who}: {_short(subject, 90)}")
    for (did,) in conn.execute(
            "SELECT did FROM screen_notes WHERE end_ts > ? AND start_ts < ?", (t.start, t.end)):
        if did and t.name.lower() in did.lower():
            ev.append(f"screen: {_short(did, 100)}")
    seen, out = set(), []
    for line in ev:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out[-16:]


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
_LOOKED = -2   # marker row: backfill has been through this day


@dataclass
class Row:
    headline: str
    threads: list[str]
    apps: list[str]
    start: float
    last: float = 0.0
    on_screen: float = 0.0   # end of its latest stay on screen (not glances)
    off_screen: float = 0.0  # its latest message from another device (phone)
    recent_s: float = 0.0    # seconds on screen in the last NOW_WINDOW_S
    minutes: list[float] = field(default_factory=lambda: [0.0] * 24)
    frame: str | None = None        # image to show: the frame, or its kept thumbnail
    frame_back: str | None = None   # newest screenshot of another of its threads
    frame_ids: tuple[int, ...] = ()

    @property
    def last_on(self) -> float:
        """When you were last on it: where the timeline puts it, so a thread
        you kept going all day sits near now, not at the hour it began."""
        return max(self.on_screen, self.off_screen) or self.start


def ensure_schema(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(day_rows)")}
    if cols and "marks" not in cols:  # an early draft of the table; rows are rebuilt
        conn.execute("DROP TABLE day_rows")
    conn.executescript(_ROWS_SCHEMA_SQL)


def _listing(threads: list[Thread]) -> str:
    lines = []
    for i, t in enumerate(threads, 1):
        mins = round(t.active_s / 60)
        later = " (a later sitting)" if _SITTING_RE.search(t.key) else ""
        what = {"chat": f"conversation with {t.name}{later}",
                "channel": f"Slack channel {t.name}",
                "work": f"work on {t.name}", "reading": f"page: {t.name}",
                "feed": f"feed: {t.name}", "watching": f"watched: {t.name}",
                "meeting": f"meeting: {t.name}"}.get(t.kind, t.name)
        apps = ", ".join(_top(t.apps, 3))
        head = (f"{i}. {dt.datetime.fromtimestamp(t.start):%H:%M}-"
                f"{dt.datetime.fromtimestamp(t.end):%H:%M}, {mins} min on screen"
                f"{f', {t.sent} messages sent' if t.sent else ''}, via {apps}: {what}")
        if _must_appear(t):
            head += " [must appear in a row]"
        lines.append(head + "".join(f"\n   - {x}" for x in t.evidence))
    return "\n".join(lines)


def _must_appear(t: Thread) -> bool:
    """Threads the timeline can't leave out: work, and conversations you
    wrote in or spent a couple of minutes in."""
    return t.kind == "work" or t.kind == "chat" and (t.sent > 0 or t.active_s >= 120)


def _icons(threads: list[Thread]) -> list[str]:
    c: defaultdict[str, float] = defaultdict(float)
    for t in threads:
        _add(c, t.apps)
    return _top(c, 3)


def _mark(t: Thread) -> str:
    """Changes when the thread has new activity, or (for a show) when what
    it was became known: the row is then reworded with the real name."""
    mark = f"{round(t.end)}:{t.sent}:{round(t.active_s // 60)}"
    return f"{mark}:{t.name}" if t.kind == "watching" else mark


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
    known = _canonical(threads)
    stored = [(p, h, json.dumps(_canon_keys(json.loads(k or "[]"), known)), m, c)
              for p, h, k, m, c in stored]
    marks: dict[str, str] = {}
    for _p, _h, _k, m, _c in stored:
        for k, v in json.loads(m or "{}").items():
            marks[known[k].key if k in known else k] = v
    left_out = {k for p, _h, k, _m, _c in stored if p == _HIDDEN for k in json.loads(k or "[]")}
    # A thread that must appear but was left out is offered again (at the
    # usual pace below) until it has a row.
    changed = [t for t in threads if marks.get(t.key) != _mark(t)
               or (t.key in left_out and _must_appear(t))]
    if not changed:
        return 0
    last_call = max((c or 0 for *_x, c in stored), default=0)
    if all(t.key in marks for t in changed) and now - last_call < ROWS_RELABEL_S:
        return 0

    by_key = {t.key: t for t in threads}
    changed_keys = {t.key for t in changed}
    rows = [[h, json.loads(k or "[]")] for p, h, k, _m, _c in stored if p >= 0]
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
    if len(rows) > ROWS_SOFT_MAX:
        # A day shouldn't read like a log: past this, fold harder.
        listing += (f"\n\nThe timeline already has {len(rows)} rows, more than a day "
                    "should. Group more aggressively now: add new threads to the existing "
                    "row they come closest to, and merge rows about related things or the "
                    "same people (\"merge\"). Only start a new row for something clearly "
                    "unlike every row above.")
    out = provider.json(ROWS_PROMPT.format(owner=journal._owner(), rows=listing,
                                           threads=_listing(offered)), ROWS_SCHEMA, "day_rows",
                        effort="high")

    placed = {k for _h, ks in rows for k in ks}
    for r in out["rows"]:
        head = re.sub(r"\s*;\s*", ", ", r["headline"].strip())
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


def _midnight(d: dt.date) -> float:
    return dt.datetime.combine(d, dt.time()).timestamp()


def today_rows(conn: sqlite3.Connection, now: float | None = None) -> list[Row]:
    now = now or time.time()
    return rows_for(conn, dt.date.fromtimestamp(now), now)


def rows_for(conn: sqlite3.Connection, day: dt.date, now: float | None = None) -> list[Row]:
    """A day's rows, with live minutes and the latest screenshot of each,
    oldest first. Cheap: no model calls."""
    now = now or time.time()
    day_start = _midnight(day)
    end = min(now, _midnight(day + dt.timedelta(days=1)))  # 23 or 25 h on DST days
    try:  # read-only callers (the menu bar) can't create the table
        stored = conn.execute("SELECT headline, threads, apps, start_ts FROM day_rows "
                              "WHERE day = ? AND position >= 0 ORDER BY position",
                              (day.isoformat(),)).fetchall()
    except sqlite3.OperationalError:
        return []
    if not stored:
        return []
    by_key = _canonical(build_threads(conn, day_start, end))
    rows = []
    for head, keys, apps, start in stored:
        members = list({id(by_key[k]): by_key[k]
                        for k in json.loads(keys or "[]") if k in by_key}.values())
        row = Row(head, json.loads(keys or "[]"), json.loads(apps or "[]"), start)
        if members:
            row.start = min(m.start for m in members)
            row.last = max(m.end for m in members)
            eps = [e for m in members for e in m.episodes]
            row.on_screen = max((e.end for e in eps if e.active_s >= STAY_S), default=0.0)
            row.off_screen = max((e.end for e in eps if not e.active_s), default=0.0)
            row.recent_s = sum(min(e.active_s - e.behind_s,
                                   max(0.0, e.end - max(e.start, now - NOW_WINDOW_S)))
                               for m in members for e in m.episodes)
            for m in members:
                row.minutes = [a + b for a, b in zip(row.minutes, m.minutes)]
            shots = sorted((f for m in members if (f := _frame(conn, [m]))), reverse=True)
            row.frame = shots[0][1] if shots else None
            row.frame_back = shots[1][1] if len(shots) > 1 else None
            row.frame_ids = tuple(f[2] for f in shots[:2])
        rows.append(row)
    return sorted(rows, key=lambda r: r.start)


def days_with_rows(conn: sqlite3.Connection) -> list[str]:
    """ISO dates that have rows, oldest first."""
    try:
        return [d for (d,) in conn.execute(
            "SELECT DISTINCT day FROM day_rows WHERE position >= 0 ORDER BY day")]
    except sqlite3.OperationalError:
        return []


# ── screenshots kept for good ───────────────────────────────────────────

def thumb_path(frame_id: int) -> Path:
    return config.DATA_DIR / "thumbs" / f"{frame_id}.jpg"


def _save_thumb(src: str, dst: Path) -> bool:
    """A small JPEG copy of a frame, so the timeline keeps its screenshot
    after the full frame is pruned (SCREEN_KEEP_DAYS)."""
    import Quartz
    from Foundation import NSURL

    source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(src), None)
    if source is None:
        return False
    img = Quartz.CGImageSourceCreateThumbnailAtIndex(source, 0, {
        Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
        Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
        Quartz.kCGImageSourceThumbnailMaxPixelSize: THUMB_PX,
    })
    if img is None:
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    dest = Quartz.CGImageDestinationCreateWithURL(
        NSURL.fileURLWithPath_(str(tmp)), "public.jpeg", 1, None)
    if dest is None:
        return False
    Quartz.CGImageDestinationAddImage(
        dest, img, {Quartz.kCGImageDestinationLossyCompressionQuality: 0.7})
    if not Quartz.CGImageDestinationFinalize(dest):
        return False
    tmp.replace(dst)
    return True


def keep_thumbs(conn: sqlite3.Connection, rows: list[Row]) -> int:
    """Save a small copy of every screenshot the rows show. Returns how many
    were written."""
    n = 0
    for r in rows:
        for fid in r.frame_ids:
            dst = thumb_path(fid)
            if dst.exists():
                continue
            src = conn.execute("SELECT path FROM screen_frames WHERE id = ?", (fid,)).fetchone()
            if src and src[0] and _save_thumb(src[0], dst):
                n += 1
    return n


def backfill(conn: sqlite3.Connection, provider, now: float) -> int:
    """Rows for recent days that have none yet (logs from before the
    timeline existed, or a day the Mac was off at midnight), one day per
    call, newest first; yesterday also gets one last update for its final
    minutes after midnight. A day is looked at once: rows or not, it's
    marked done. Returns model calls."""
    ensure_schema(conn)
    today = dt.date.fromtimestamp(now)
    done = {d for (d,) in conn.execute("SELECT DISTINCT day FROM day_rows "
                                       "WHERE created_at >= ?", (_midnight(today),))}
    have = set(days_with_rows(conn)) | _looked_at(conn)
    for back in range(1, BACKFILL_DAYS + 1):
        d = today - dt.timedelta(days=back)
        if d.isoformat() in (done if back == 1 else have):
            continue
        start = _midnight(d)
        calls = label_rows(conn, provider, start, _midnight(d + dt.timedelta(days=1)))
        keep_thumbs(conn, rows_for(conn, d, now))
        _mark_looked_at(conn, d, now)
        if calls:
            return calls
    return 0


def _looked_at(conn: sqlite3.Connection) -> set[str]:
    return {d for (d,) in conn.execute("SELECT day FROM day_rows WHERE position = ?",
                                       (_LOOKED,))}


def _mark_looked_at(conn: sqlite3.Connection, d: dt.date, now: float) -> None:
    """Remember a past day was backfilled, even one with nothing to show."""
    conn.execute("INSERT OR REPLACE INTO day_rows (day, position, headline, threads, "
                 "created_at) VALUES (?, ?, NULL, '[]', ?)", (d.isoformat(), _LOOKED, now))
    conn.commit()


def now_row(rows: list[Row]) -> Row | None:
    """The row you're in now: most time on screen in the last NOW_WINDOW_S
    (a glance at a chat doesn't take it), if any."""
    best = max(rows, key=lambda r: r.recent_s, default=None)
    return best if best and best.recent_s >= 30 else None


def _frame(conn: sqlite3.Connection,
           members: list[Thread]) -> tuple[float, str, int] | None:
    """(time, image path, frame id) of the newest screenshot taken during one
    of the threads' own episodes (not their side trips) and showing that
    episode's app, so a frame from the moment you switched away never lands
    on it. A pruned frame is used through its kept thumbnail, if any."""
    best = None
    people = load_people()
    for t in members:
        for e in (e for e in t.episodes if not e.detours_into and e.windows):
            apps = sorted(e.windows)
            for fid, ts, path, title, app in conn.execute(
                    "SELECT id, timestamp, path, window_title, app_name FROM screen_frames "
                    "WHERE timestamp BETWEEN ? AND ? "
                    f"AND app_name IN ({','.join('?' * len(apps))}) "
                    "ORDER BY timestamp DESC LIMIT 30", (e.start, e.end + 5, *apps)):
                if t.kind == "chat" and not _shows_chat(conn, people, t, ts, title, app):
                    continue
                image = path if path else (str(thumb_path(fid)) if thumb_path(fid).exists()
                                           else None)
                if image:
                    if best is None or ts > best[0]:
                        best = (ts, image, fid)
                    break
    return best


def _shows_chat(conn: sqlite3.Connection, people: dict, t: Thread, ts: float,
                title: str | None, app: str | None) -> bool:
    """Whether a screenshot of a chat app shows this thread's chat. Messages
    names the chat in the window title. WhatsApp doesn't, so the chat
    snapshots just before and after must both be this chat: a frame taken
    while you switched chats in between could show either."""
    names = {t.name, *t.also}
    person = lambda raw: people.get(raw, raw)  # noqa: E731
    title = (title or "").replace("\u200e", "").strip()
    if "WhatsApp" not in (app or ""):
        # Messages, Slack, ...: the window title names the chat, when there is one.
        return (not title or title == "Messages" or person(title) in names
                or any(n.lower() in title.lower() for n in names))
    around = [conn.execute(
        f"SELECT chat_name FROM whatsapp_events WHERE timestamp {op} ? "
        f"ORDER BY timestamp {order} LIMIT 1", (ts,)).fetchone()
        for op, order in (("<=", "DESC"), (">=", "ASC"))]
    seen = [person(r[0]) for r in around if r and r[0]]
    return bool(seen) and all(x in names for x in seen)
