"""Chat messages read off the screen, stored once each.

The Slack, WhatsApp and Instagram readers see whatever is on screen: every
snapshot repeats the visible history. Here each message becomes one
``chat_messages`` row, keyed so a later snapshot of the same message is
skipped, with the time it was sent wherever the app shows one.
"""
from __future__ import annotations

import datetime as dt
import re

import snoopy.config as config
from snoopy.buffer import Event

COLUMNS = ["timestamp", "app", "chat", "sender", "text", "sent_at", "from_me", "key"]

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_SLACK_WHEN_RE = re.compile(
    r"^(?P<day>today|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"(?P<mon>[a-z]{3})[a-z]*\.? (?P<dom>\d{1,2})(?:st|nd|rd|th)?(?:, (?P<year>\d{4}))?)"
    r" at (?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))? ?(?P<ampm>[ap]m)$", re.I)
_SLACK_CHAT_RE = re.compile(r"\((?:DM|Channel|Group DM|Private channel)\)$")
# Lines Slack's reader picks up around a message that aren't part of it.
_SLACK_NOISE_RE = re.compile(
    r"(?:^|\n)(?:last reply (?:today|yesterday|\w+ \d+\w*)? ?at [\d:]+ ?[ap]m|"
    r"last reply (?:\d+ \w+ ago|just now)|"
    r"(?:today|yesterday) at [\d:]+ ?[ap]m|\d+ repl(?:y|ies)|view thread)\s*$", re.I)


def _not_ahead(when: float, seen: float) -> float:
    """A message can't be sent after it was seen. A window left open past
    midnight still says "Today at 11:25 AM" for yesterday's messages, so a
    time ahead of the sighting is moved back a day at a time."""
    while when > seen + 120:
        when -= 86400
    return when


def slack_sent_at(label: str, seen: float) -> float | None:
    """When a Slack message was sent, from its label ("Today at 1:20:56 PM",
    "Yesterday at 5:51 PM", "Nov 30th at 1:05:11 PM", "Monday at 9:02 AM"),
    read relative to when it was seen."""
    label = re.sub(r"\.\s*open in channel$", "", (label or "").strip(), flags=re.I)
    m = _SLACK_WHEN_RE.match(label)
    if not m:
        return None
    today = dt.date.fromtimestamp(seen)
    day = m["day"].lower()
    if day == "today":
        d = today
    elif day == "yesterday":
        d = today - dt.timedelta(days=1)
    elif day in _WEEKDAYS:
        d = today - dt.timedelta(days=(today.weekday() - _WEEKDAYS.index(day)) % 7 or 7)
    else:
        mon = _MONTHS.get(m["mon"].lower())
        if not mon:
            return None
        year = int(m["year"]) if m["year"] else today.year
        try:
            d = dt.date(year, mon, int(m["dom"]))
        except ValueError:
            return None
        if not m["year"] and d > today:  # "Dec 30th" seen in January
            d = d.replace(year=year - 1)
    hour = int(m["h"]) % 12 + (12 if m["ampm"].lower() == "pm" else 0)
    when = dt.datetime.combine(d, dt.time(hour, int(m["m"]), int(m["s"] or 0)))
    return _not_ahead(when.timestamp(), seen)


# Badges above a message's text: a bot's "APP", "Pinned by", and the
# "replied to a thread:" a reply also sent to the channel carries (the
# thread shows the same reply without it).
_SLACK_BADGE_RE = re.compile(r"^(?:APP|Pinned by|replied to a thread:)\s*(?:\n|$)")


def clean_slack_text(text: str) -> str:
    text = (text or "").strip()
    while (cut := _SLACK_BADGE_RE.sub("", text, count=1)) != text:
        text = cut.lstrip()
    while True:
        cut = _SLACK_NOISE_RE.sub("", text).rstrip()
        if cut == text:
            return text
        text = cut


def slack_noise_fixes(rows: list[tuple]) -> tuple[list[int], list[tuple]]:
    """Rows stored before the "Last reply N ago" fix, put right. Each row is
    (id, chat, sender, text, sent_at, key). A row whose cleaned text already
    has a row of its own (same chat and sender, sent within a day and a half)
    goes; else its text and key are cleaned. Returns (ids to delete,
    (text, key, id) to update)."""
    clean_of: dict[tuple, list[float | None]] = {}
    for _id, chat, sender, text, sent, _key in rows:
        if clean_slack_text(text) == text:
            clean_of.setdefault((chat, sender, text), []).append(sent)
    drop, fix = [], []
    for rid, chat, sender, text, sent, key in rows:
        clean = clean_slack_text(text)
        if clean == text:
            continue
        others = clean_of.get((chat, sender, clean), [])
        if not clean or any(o is None or sent is None or abs(o - sent) < 36 * 3600
                            for o in others):
            drop.append(rid)
            continue
        parts = key.split("|")
        fix.append((clean, "|".join(parts[:4] + [clean[:300]]), rid))
        clean_of.setdefault((chat, sender, clean), []).append(sent)
    return drop, fix


def is_me(sender: str | None) -> bool:
    return bool(sender) and sender.strip() in config.USER_NAMES


def message(app: str, chat: str, sender: str | None, text: str, seen: float,
            sent_at: float | None = None, label: str = "") -> Event:
    """One chat_messages row. The key holds what stays the same in every
    snapshot of the message: where, who, when it was sent (or its label when
    the app shows no time), and the text."""
    when = str(round(sent_at)) if sent_at else label
    key = "|".join([app, chat, sender or "", when, text[:300]])
    return Event(table="chat_messages", columns=COLUMNS,
                 values=(seen, app, chat, sender, text, sent_at,
                         int(is_me(sender)) if sender else None, key))


def slack_messages(data: dict, seen: float) -> list[Event]:
    """The messages of one Slack snapshot (a channel or DM that's open)."""
    # The title marks unread ("* ") and mentions ("! ") ahead of the name.
    open_chat = re.sub(r"^[!*]\s+", "", data.get("channel_name") or "")
    out = []
    for m in data.get("messages", []):
        # The Threads view mixes chats; the reader names each message's own.
        chat = m.get("chat") or open_chat
        if not _SLACK_CHAT_RE.search(chat):
            continue  # search, activity: can't say which chat they're from
        chat = f"{chat} ({data['workspace']})" if data.get("workspace") else chat
        text = clean_slack_text(m.get("text", ""))
        if not text:
            continue
        label = m.get("timestamp") or ""
        out.append(message("slack", chat, m.get("sender"), text, seen,
                           slack_sent_at(label, seen), label))
    return out


# ── WhatsApp ─────────────────────────────────────────────────────────
# Each message reads like "message, Office ?, 9:18 AM, Received from Mango"
# or "Your message, Han, December 3, at 9:19 PM, Sent to Mango, Delivered",
# sometimes with "Replying to X.\n" ahead and "\nQuoted message.\n…" after.

_INVISIBLE_RE = re.compile(r"[‪-‮⁦-⁩‎‏]")
_WA_TAIL_RE = re.compile(
    r", (?:(?P<mon>[A-Z][a-z]+) ?(?P<dom>\d{1,2}),? ?(?P<year>\d{4})? ?,? ?at ?)?"
    r"(?P<h>\d{1,2}):(?P<m>\d{2})\s?(?P<ampm>[AP]M), "
    r"(?P<dir>Sent to|Received from|Received in) (?P<who>.*)$", re.S)
# What comes before the text: who, and what kind of message.
_WA_HEAD_RE = re.compile(
    r"^(?:(?P<mine>Your)\s+(?P<mkind>[^,]+?)|(?P<kind>[A-Z][^,]*?) from (?P<from>[^,]+)|"
    r"(?P<plain>[A-Za-z][^,]*?))(?:, |$)", re.S)


def _clean_name(name: str) -> str:
    name = _INVISIBLE_RE.sub("", name or "").replace(" ", " ").replace("\xa0", " ")
    name = re.sub(r"(?:^|(?<=, )|(?<=& ))~ ?", "", name).strip()
    if re.fullmatch(r"[+\d ,]+", name):  # "+ 9 7 1,5 6,…": a phone number
        name = "+" + re.sub(r"\D", "", name)
    return name


def _wa_day(label: str, seen: float) -> dt.date | None:
    """The day a WhatsApp date separator stands for ("Today", "Yesterday",
    "Thursday", "Thu, Nov 26")."""
    today = dt.date.fromtimestamp(seen)
    low = label.strip().lower()
    if low == "today":
        return today
    if low == "yesterday":
        return today - dt.timedelta(days=1)
    if low in _WEEKDAYS:
        return today - dt.timedelta(days=(today.weekday() - _WEEKDAYS.index(low)) % 7 or 7)
    m = re.fullmatch(r"(?:\w{3}, )?([a-z]{3})[a-z]* (\d{1,2})(?:, (\d{4}))?", low)
    if m and m[1] in _MONTHS:
        return _dated(today, _MONTHS[m[1]], int(m[2]), int(m[3]) if m[3] else None)
    return None


def _dated(today: dt.date, mon: int, dom: int, year: int | None) -> dt.date | None:
    try:
        d = dt.date(year or today.year, mon, dom)
    except ValueError:
        return None
    return d.replace(year=d.year - 1) if not year and d > today else d


def parse_whatsapp(text: str, day: dt.date | None, seen: float, chat: str):
    """(sender, text, sent_at, kind) for one WhatsApp message, or None when
    it isn't one (separators, "1 unread message", system notes)."""
    body = re.sub(r"^Replying to [^\n]*\n", "", text or "").split("\nQuoted message")[0]
    body = re.sub(r"^Forwarded\.\n", "", body)
    tail = _WA_TAIL_RE.search(body)
    if not tail:
        return None
    head = body[:tail.start()]
    h = _WA_HEAD_RE.match(head)
    if not h:
        return None
    if h["mine"]:
        sender, kind = "You", h["mkind"]
    elif h["from"]:
        sender, kind = _clean_name(re.sub(r"^Maybe\s", "", h["from"])), h["kind"]
    else:  # a 1:1 chat says who it's from only at the end
        who = tail["who"] if tail["dir"] == "Received from" else chat
        sender, kind = _clean_name(who), h["plain"]
    words = _INVISIBLE_RE.sub("", head[h.end():]).strip()
    kind = kind.strip().lower()
    if kind not in ("message", ""):
        words = f"[{kind}] {words}".strip()
    if not words:
        return None
    today = dt.date.fromtimestamp(seen)
    if tail["mon"] and tail["mon"].lower()[:3] in _MONTHS:
        day = _dated(today, _MONTHS[tail["mon"].lower()[:3]], int(tail["dom"]),
                     int(tail["year"]) if tail["year"] else None)
    day = day or today
    hour = int(tail["h"]) % 12 + (12 if tail["ampm"] == "PM" else 0)
    sent = dt.datetime.combine(day, dt.time(hour, int(tail["m"]))).timestamp()
    return sender, words, sent


def whatsapp_messages(data: dict, seen: float) -> list[Event]:
    """The messages of one WhatsApp snapshot (the chat that's open)."""
    chat = _clean_name(data.get("chat_name", ""))
    if not chat:
        return []
    out, day = [], None
    for m in data.get("messages", []):
        text = m.get("text", "")
        if m.get("type") == "date_separator" or "\n" not in text and _wa_day(text, seen):
            day = _wa_day(text, seen)
            continue
        got = parse_whatsapp(text, day, seen, chat)
        if got:
            sender, words, sent = got
            ev = message("whatsapp", chat, sender, words, seen, sent)
            if sender == "You":  # WhatsApp says "Your message": always the owner
                ev = Event(ev.table, ev.columns, ev.values[:6] + (1,) + ev.values[7:])
            out.append(ev)
    return out


# ── Discord (from its accessibility tree) ──────────────────────────────
# Each message is titled "<sender> , <text> , <time>" and carries its full
# date ("Wednesday, December 2, 2026 at 8:11 PM").


def discord_messages(data: dict, seen: float) -> list[Event]:
    """The messages of one Discord snapshot (the chat that's open)."""
    chat = re.sub(r"\s+-\s+Discord$", "", (data.get("window") or "").strip())
    chat = chat or data.get("chat", "")
    owner = (data.get("owner") or "").strip()
    out = []
    for m in data.get("messages", []):
        parts = (m.get("title") or "").split(" , ")
        if len(parts) < 3 or not chat:
            continue
        sender, words = parts[0].strip(), " , ".join(parts[1:-1]).strip()
        try:
            sent = dt.datetime.strptime(m.get("when", ""), "%A, %B %d, %Y at %I:%M %p").timestamp()
        except ValueError:
            continue
        if not sender or not words:
            continue
        ev = message("discord", chat, sender, words, seen, _not_ahead(sent, seen))
        if owner and sender == owner:
            ev = Event(ev.table, ev.columns, ev.values[:6] + (1,) + ev.values[7:])
        out.append(ev)
    return out


# ── Instagram DMs (from the page Chrome shows) ───────────────────────
# After "Conversation information" the thread reads as time headers
# ("1:54 PM", "Mon 3:10 PM", "Oct 31, 2026, 3:56 PM"), each message's
# lines, then "React to / Reply to / See more options for message from
# <handle>". The owner's handle is the page's first heading.

_IG_THREAD_RE = re.compile(r"instagram\.com/direct/t/(\d+)")
_IG_TIME_RE = re.compile(
    r"^(?:(?P<wd>Mon|Tue|Wed|Thu|Fri|Sat|Sun) |"
    r"(?P<mon>[A-Z][a-z]{2}) (?P<dom>\d{1,2}), (?P<y>\d{4}), |"
    r"(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<yy>\d{2,4}), |(?P<yest>Yesterday) (?:at )?)?"
    r"(?P<h>\d{1,2}):(?P<mi>\d{2})\s?(?P<ampm>[AP]M)$")
_IG_END_RE = re.compile(r"^See more options for message from (\S+)$")
_IG_SKIP_RE = re.compile(
    r"^(?:Message actions|React to message from .*|Reply to message from .*|"
    r"Open the profile page of .*|Choose an emoji|Seen(?: by .*)?|Verified|Clip|Edited|"
    r"Double tap to like|Liked by .*|Sent|Delivered|Active .* ago|Typing\.*|New messages|"
    # the pinned-message banner above the thread: "Pinned message icon …", "1", "/", "3"
    r"Pinned message icon .*|Previous pinned message|Next pinned message|\d{1,3}|/|"
    r".* User avatar)$")
_IG_SHARED_RE = re.compile(r"^(\S+)(?: Verified)? (Clip|Reel|Post|Photo|Video)$")
_IG_PROFILE_RE = re.compile(r"^Open the profile page of ")


def _ig_time(label: str, seen: float) -> float | None:
    m = _IG_TIME_RE.match(label.replace(" ", " ").strip())
    if not m:
        return None
    today = dt.date.fromtimestamp(seen)
    if m["wd"]:
        i = [w[:3] for w in _WEEKDAYS].index(m["wd"].lower())
        # today's messages show only the time, so a weekday is an earlier day
        day = today - dt.timedelta(days=(today.weekday() - i) % 7 or 7)
    elif m["mon"]:
        day = _dated(today, _MONTHS.get(m["mon"].lower(), 0), int(m["dom"]), int(m["y"]))
    elif m["m"]:
        yy = int(m["yy"])
        try:
            day = dt.date(yy + 2000 if yy < 100 else yy, int(m["m"]), int(m["d"]))
        except ValueError:
            day = None
    elif m["yest"]:
        day = today - dt.timedelta(days=1)
    else:
        day = today
    if not day:
        return None
    hour = int(m["h"]) % 12 + (12 if m["ampm"] == "PM" else 0)
    return _not_ahead(dt.datetime.combine(day, dt.time(hour, int(m["mi"]))).timestamp(), seen)


def instagram_messages(url: str, content: list, seen: float) -> list[Event]:
    """The DMs of one Instagram thread page."""
    thread = _IG_THREAD_RE.search(url or "")
    if not thread:
        return []
    items = [x for x in content if isinstance(x, dict)]
    owner = next((x["text"] for x in items if x.get("type") == "heading"), "")
    try:
        start = next(i for i, x in enumerate(items) if x["text"] == "Conversation information")
    except StopIteration:
        return []
    names = learn_instagram_names(url, items)
    found, lines, sent = [], [], None
    for x in items[start + 1:]:
        text = (x.get("text") or "").strip()
        if (t := _ig_time(text, seen)) is not None:
            sent, lines = t, []
            continue
        if end := _IG_END_RE.match(text):
            words = _ig_words(lines)
            if words:
                found.append((end[1], words, sent))
            lines = []
            continue
        if _IG_PROFILE_RE.match(text) or text in names:
            continue  # the sender's name, shown above their messages
        if shared := _IG_SHARED_RE.match(text):
            lines.append(f"[shared {shared[2].lower()} from {shared[1]}]")
            continue
        if text and not _IG_SKIP_RE.match(text) and x.get("type") != "image":
            lines.append(text)
    others = sorted({who for who, _, _ in found if who != owner})
    chat = ", ".join(others) or "Instagram DM"
    out = []
    for who, words, when in found:
        me = who == owner
        ev = message("instagram", chat, "You" if me else who, words, seen, when)
        # The thread's id, not its (changing) participant list, says where.
        key = "|".join(["instagram", thread[1], who, words[:300]])
        out.append(Event(ev.table, ev.columns, ev.values[:6] + (int(me), key)))
    return out


# Display names seen per thread: a later page may show a name without the
# profile link that tells it apart from a message.
_IG_NAMES: dict[str, set[str]] = {}
# "Sid Sharma", "Ayandeep Hazra": a message right above a profile link
# ("Agreed", "GIF", "No way") isn't a name.
_IG_NAME_RE = re.compile(r"^[A-Z][a-z]+(?: [A-Z][a-z]*){1,3}$")


def learn_instagram_names(url: str, content: list) -> set[str]:
    """Add the display names on an Instagram thread page to what's known
    for that thread; returns all known names for it."""
    thread = _IG_THREAD_RE.search(url or "")
    if not thread:
        return set()
    names = _IG_NAMES.setdefault(thread[1], set())
    names |= _ig_names([x for x in content if isinstance(x, dict)])
    return names


def _ig_names(items: list[dict]) -> set[str]:
    """The senders' display names on the page. A name is shown above a run
    of messages, next to the profile link only on the first one, so learn
    them from there, and from names that spell a handle ("Anomitra De" for
    anomitra_de)."""
    handles, names = set(), set()
    for prev, x in zip([{}, *items], items):
        text = x.get("text") or ""
        if m := _IG_END_RE.match(text):
            handles.add(m[1])
        elif _IG_PROFILE_RE.match(text):
            handles.add(_IG_PROFILE_RE.sub("", text).strip())
            name = (prev.get("text") or "").strip()
            if prev.get("type") == "text" and _IG_NAME_RE.match(name):
                names.add(name)
    spelled = {_squash(h) for h in handles}
    names |= {t for x in items if (t := (x.get("text") or "").strip())
              and " " in t and len(t) <= 40 and _squash(t) in spelled}
    return names - {""}


def _squash(s: str) -> str:
    return re.sub(r"[\W_\d]+", "", s).lower()


def _ig_words(lines: list[str]) -> str:
    """A message's text from its lines. Instagram repeats a line inside
    longer ones ("otaku_gains", "otaku_gains otaku_gains", "otaku_gains
    Anime…"); keep the longest lines that the others are part of."""
    shared = {s.split(" from ")[-1].rstrip("]") for s in lines if s.startswith("[shared ")}
    lines = [s for s in lines if s not in shared and s.replace(" ", "") not in
             {h * 2 for h in shared}]
    keep = [s for s in dict.fromkeys(lines)
            if s.startswith("[") or not any(s != o and s in o for o in lines)]
    return "\n".join(keep).strip()
