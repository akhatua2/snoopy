"""Activity journal — turns raw collector events into a readable history.

Pipeline:
  1. Segments: window_events, trimmed to active time (lock screen and
     away-from-desk time removed).
  2. Sessions: consecutive segments merged until a gap > SESSION_GAP_S or
     the session reaches SESSION_MAX_S, so each one is a short, specific
     stretch of work.
  3. Context: every other table's events inside the session window (page
     text, searches, Claude prompts, shell commands, file edits, messages,
     mail, calendar) bundled into a compact text brief.
  4. Labels: a local model (Ollama) turns each brief into a title, a specific
     summary, a category and a project. Results are cached in
     activity_sessions keyed by a hash of the brief, so re-runs are cheap.
  5. Rollup: one Markdown file per day under DATA_DIR/journal/, with a
     narrative overview followed by the session timeline.

Everything stays on this machine: the model runs locally and the output is
plain Markdown you can read or edit.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import snoopy.config as config
from snoopy.db import connect
from snoopy.understand.recover import failed, worked

log = logging.getLogger(__name__)

SESSION_GAP_S = 5 * 60
SESSION_MAX_S = 45 * 60
SESSION_MIN_ACTIVE_S = 90
BRIEF_MAX_CHARS = 6000

CATEGORIES = (
    "research", "coding", "writing", "reviewing", "communication", "meeting",
    "admin", "shopping", "entertainment", "social-media", "personal", "other",
)

_SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS activity_sessions (
    id INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    active_s REAL,
    brief_hash TEXT NOT NULL UNIQUE,
    model TEXT,
    title TEXT,
    summary TEXT,
    category TEXT,
    project TEXT,
    apps TEXT,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_activity_sessions_start ON activity_sessions(start_ts);

"""

_LABEL_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "project": {"type": "string"},
        "outcome": {"type": "string"},
    },
    "required": ["title", "summary", "category", "project", "outcome"],
    "additionalProperties": False,
}

_LABEL_PROMPT = """You are labelling one stretch of {owner}'s computer use \
for their private timeline, from raw logs. {owner} is the reader. When \
{owner}'s own name appears in the logs (author lists, accounts), that is them.

The logs are split into WHAT YOU DID, SCREEN NOTES, ON YOUR SCREEN and \
BACKGROUND. Only WHAT YOU DID is their own action. SCREEN NOTES were read from \
screenshots; trust them for what was on screen and the logs for exact names. \
ON YOUR SCREEN is mostly other people's content: they read or looked at it. \
Ignore BACKGROUND unless it clearly connects.

Credit: when Claude Code or another agent was working, the agent made the file \
changes and ran the commands. Their part is what they asked for and decided, \
so write "had Claude Code add X", not "added X".

Keep it short. Name the one main thing; leave out side activity (unrelated \
searches, a quick look at messages or social media) entirely. Never invent \
details. Start with a verb, no "You".

Write:
- title: 2-6 words, sentence case, naming this stretch's main activity. Don't \
repeat the project name. Example: "Cost tracking for model calls".
- summary: one sentence, at most 16 words. Example: "Had Claude Code log every \
model call's tokens and price."
- category: one of {categories}.
- project: the project or topic it belongs to, a short name (Title as the \
project calls itself), or "" if none.
- outcome: the concrete result in at most 10 words ("PR #17 updated", \
"reply drafted, not sent"), or "" if nothing visibly changed.

Activity logs:
{brief}"""

_DAY_PROMPT = """Below is a timeline of labelled sessions from {owner}'s \
{day}. Write a short journal overview addressed to them as "you": one \
paragraph of 3-5 sentences on what the day was about, what moved forward and \
where time went. Only use facts stated in the sessions. No headings or lists.

Sessions:
{sessions}"""


def _owner() -> str:
    return next(iter(sorted(config.USER_NAMES, key=len, reverse=True)), "the owner")


def _strip_thinking(text: str) -> str:
    """Small Qwen3 models emit their reasoning even with thinking disabled."""
    return text.rsplit("</think>", 1)[-1].strip()


# ── data model ──────────────────────────────────────────────────────────

@dataclass
class Session:
    start: float
    end: float
    active_s: float = 0.0
    apps: Counter = field(default_factory=Counter)
    titles: Counter = field(default_factory=Counter)
    brief: str = ""
    title: str = ""
    summary: str = ""
    category: str = ""
    project: str = ""
    outcome: str = ""

    @property
    def top_apps(self) -> list[str]:
        return [a for a, s in self.apps.most_common(3) if s >= 30]


def _effective_active(duration, kb_idle, mouse_idle, active_s) -> float:
    """Active seconds for a window_events row.

    Rows written before active_s existed only know the idle state at the
    moment the window lost focus; if the user had been idle, that idle time
    is subtracted, which removes the typical walked-away tail.
    """
    if not duration:
        return 0.0
    if active_s is not None:
        return active_s
    idle = min(kb_idle or 0, mouse_idle or 0)
    return max(0.0, duration - idle) if idle > 120 else duration


# ── 1+2: segments → sessions ────────────────────────────────────────────

def build_sessions(conn: sqlite3.Connection, start: float, end: float) -> list[Session]:
    rows = conn.execute(
        """SELECT timestamp, app_name, window_title, duration_s,
                  keyboard_idle_s, mouse_idle_s, active_s
           FROM window_events
           WHERE timestamp >= ? AND timestamp < ?
           ORDER BY timestamp""",
        (start, end),
    ).fetchall()

    sessions: list[Session] = []
    cur: Session | None = None
    for ts, app, title, dur, ki, mi, act in rows:
        if app in config.WINDOW_EXCLUDED_APPS:
            continue
        eff = _effective_active(dur, ki, mi, act)
        if eff < 3:
            continue
        seg_end = ts + eff
        if cur is None or ts - cur.end > SESSION_GAP_S or seg_end - cur.start > SESSION_MAX_S:
            if cur is not None:
                sessions.append(cur)
            cur = Session(start=ts, end=seg_end)
        cur.end = max(cur.end, seg_end)
        cur.active_s += eff
        cur.apps[app] += eff  # ty: ignore[invalid-assignment]
        if title:
            cur.titles[(app, re.sub(r"\s+", " ", title)[:120])] += eff  # ty: ignore[invalid-assignment]
    if cur is not None:
        sessions.append(cur)
    return [s for s in sessions if s.active_s >= SESSION_MIN_ACTIVE_S]


# ── 3: context brief ────────────────────────────────────────────────────

# Accessibility-tree UI chrome that says nothing about the content
_UI_NOISE_RE = re.compile(
    r"selected\.|\(⌘|⌘\+|Option\+|Search the menus|Show all comments|"
    r"Join a call|Google Account:|Styles list|Font (size )?list|"
    r"^(Sign in|Log in|Skip to|Loading)|Open (project|conversation) options for|"
    r"Important according to Google magic|^(Conversations|Promotions|Updates)\b",
    re.I,
)


def _page_parts(content: str) -> list[tuple[str, str]]:
    """(kind, text) pairs; kind is "input" for editable fields, else "text"."""
    try:
        items = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return []
    parts = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and it.get("type") in ("heading", "text", "input"):
            # zero-width / invisible preheader padding common in marketing email
            text = re.sub(r"[\u200b-\u200f\u034f\u00ad\ufeff]", "", str(it.get("text", "")))
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > 25 and not _UI_NOISE_RE.search(text):
                parts.append(("input" if it["type"] == "input" else "text", text))
    return parts


def _clean_prompt(text: str) -> str:
    # Claude transcripts embed harness blocks like <system-reminder>…</…>
    text = re.sub(r"<([a-z-]+)>.*?</\1>", "", text or "", flags=re.S)
    return re.sub(r"\s+", " ", text).strip()


def _shorten(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def screen_notes(conn: sqlite3.Connection, start: float, end: float) -> list[str]:
    """Notes read from screenshots that overlap [start, end], as brief lines."""
    try:
        rows = conn.execute(
            "SELECT start_ts, app_name, did FROM screen_notes "
            "WHERE end_ts >= ? AND start_ts <= ? ORDER BY start_ts", (start, end)).fetchall()
    except sqlite3.OperationalError:  # no screen capture on this database
        return []
    return [f"{dt.datetime.fromtimestamp(max(ts, start)):%H:%M} {app}: {did}"
            for ts, app, did in rows]


def build_brief(conn: sqlite3.Connection, s: Session, notes: bool = True,
                lookback_s: float = 0) -> str:
    """Collect everything that happened in the session window as plain text.

    Items are grouped by provenance (what you did / what was on screen /
    what merely arrived), because the summarizer cannot otherwise tell your
    own actions from other people's content and tends to claim it all as yours.
    """
    w = (s.start - 30, s.end + 30)
    home = str(Path.home())
    did: list[str] = []
    seen: list[str] = []
    background: list[str] = []

    # ── what you did ──
    searches = [t for (t,) in conn.execute(
        "SELECT DISTINCT term FROM search_events WHERE timestamp BETWEEN ? AND ?", w)]
    if searches:
        did.append("Searched for: " + "; ".join(searches[:10]))

    prompts = []
    for text, project in conn.execute(
        "SELECT content_preview, project_path FROM claude_events "
        "WHERE message_type = 'user' AND timestamp BETWEEN ? AND ? ORDER BY timestamp",
        (w[0] - lookback_s, w[1]),
    ):
        text = _clean_prompt(text)
        if text:
            proj = (project or "").rsplit("-Desktop-", 1)[-1]
            prompts.append(f"  [{proj}] {_shorten(text, 220)}")
    if prompts:
        did.append("Asked Claude Code:")
        did.extend(prompts[-8:])
    agent_calls = conn.execute(
        "SELECT COUNT(*) FROM claude_events WHERE message_type LIKE 'tool_use:%' "
        "AND timestamp BETWEEN ? AND ?", w).fetchone()[0]

    cmds = [c for (c,) in conn.execute(
        "SELECT command FROM shell_events WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp", w)
        if c and not c.startswith(("ls", "cd ", "clear", "pwd"))]
    if cmds:
        did.append("Ran shell commands: " + " ; ".join(_shorten(c, 100) for c in cmds[:10]))

    files = Counter(
        (p or "").replace(home, "~") for (p,) in conn.execute(
            "SELECT file_path FROM file_events WHERE timestamp BETWEEN ? AND ?", w)
    )
    if files:
        who = ("Files changed (Claude Code was working, so mostly by it, at your request): "
               if agent_calls else "Saved/changed files: ")
        did.append(who + ", ".join(f for f, _ in files.most_common(8)))

    sent, received = [], []
    for contact, chat, me, text in conn.execute(
        "SELECT contact, chat_name, is_from_me, content_preview FROM message_events "
        "WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp", w,
    ):
        line = f"  [{chat or contact}] {'' if me else (contact or '?') + ': '}{_shorten(text, 140)}"
        (sent if me else received).append(line)
    if sent:
        did.append("iMessages you sent (casual chat, may be jokes):")
        did.extend(sent[-6:])

    mail_sent, mail_in = [], []
    for sender, subj, me in conn.execute(
        "SELECT sender, subject, is_from_me FROM mail_events WHERE timestamp BETWEEN ? AND ?", w):
        if subj:
            (mail_sent if me else mail_in).append(f"  from {sender or '?'}: {subj}")
    if mail_sent:
        did.append("Email you sent: " + "; ".join(m.split(": ", 1)[1] for m in mail_sent[:5]))

    # ── what was on screen ──
    seen.append("Focused windows (app | title | minutes):")
    for (app, title), secs in s.titles.most_common(10):
        if secs >= 20:
            seen.append(f"  {app} | {title} | {secs / 60:.0f}")

    # A page is usually scraped several times while open; merge snapshots by
    # title so new text (e.g. doc comments) accumulates without repeats.
    pages: dict[str, list[tuple[str, str]]] = {}
    for url, title, content in conn.execute(
        "SELECT url, title, content FROM page_content_events "
        "WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp", w,
    ):
        key = _shorten(title or (url or "").split("?")[0], 90)
        acc = pages.setdefault(key, [])
        for part in _page_parts(content):
            if part not in acc:
                acc.append(part)
    typed = []
    if pages:
        seen.append("Page text on screen (written by others unless stated):")
        ranked = sorted(pages.items(), key=lambda kv: -sum(len(t) for _, t in kv[1]))
        for title, parts in ranked[:6]:
            text = " / ".join(t for k, t in parts if k == "text")
            if text:
                seen.append(f"  {title}: {_shorten(text, 600)}")
            edits = " / ".join(t for k, t in parts if k == "input")
            if edits:
                typed.append(f"  {title}: {_shorten(edits, 300)}")
    if typed:
        did.append("Text in editable fields you had open (likely yours or being edited):")
        did.extend(typed)

    visits = Counter(
        (title or url)[:100] for url, title in conn.execute(
            "SELECT url, title FROM browser_events WHERE timestamp BETWEEN ? AND ?", w)
        if (url or "").startswith("http")
    )
    extra = [t for t, _ in visits.most_common(10) if _shorten(t, 90) not in pages]
    if extra:
        seen.append("Other pages visited: " + "; ".join(extra[:8]))

    if received:
        seen.append("iMessages you received:")
        seen.extend(received[-6:])

    # ── background ──
    if mail_in:
        background.append("Email that arrived (may be unread):")
        background.extend(mail_in[:6])
    chans = [c for (c,) in conn.execute(
        "SELECT DISTINCT channel_name FROM slack_events WHERE timestamp BETWEEN ? AND ?", w) if c]
    if chans:
        background.append("Slack channels open: " + ", ".join(chans[:8]))
    meetings = [t for (t,) in conn.execute(
        """SELECT DISTINCT title FROM calendar_events
           WHERE status = 'active' AND is_all_day = 0
             AND start_time < ? AND end_time > ?""",
        (dt.datetime.fromtimestamp(s.end).isoformat(),
         dt.datetime.fromtimestamp(s.start).isoformat()),
    ) if t]
    if meetings:
        background.append("On your calendar: " + ", ".join(meetings))

    lines = [
        f"Time: {dt.datetime.fromtimestamp(s.start):%a %b %d %H:%M}"
        f"-{dt.datetime.fromtimestamp(s.end):%H:%M}, {int(s.active_s / 60)} active minutes",
        "", "== WHAT YOU DID ==", *(did or ["(no direct actions logged)"]),
    ]
    note_lines = screen_notes(conn, s.start, s.end) if notes else []
    if note_lines:
        lines += ["", "== SCREEN NOTES (read from screenshots) ==", *note_lines]
    lines += ["", "== ON YOUR SCREEN ==", *seen]
    if background:
        lines += ["", "== BACKGROUND (not necessarily looked at) ==", *background]
    return "\n".join(lines)[:BRIEF_MAX_CHARS]


# ── 4: labelling ────────────────────────────────────────────────────────

def _ollama(prompt: str, schema: dict | None = None) -> str:
    body = {
        "model": config.JOURNAL_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        # Unload soon after a run so the model doesn't sit in RAM all day.
        "keep_alive": config.JOURNAL_KEEP_ALIVE,
        "options": {"temperature": 0.2, "num_ctx": 8192},
    }
    if schema:
        body["format"] = schema
    try:
        return _strip_thinking(_post_chat(body))
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        # Models without a thinking mode (e.g. Gemma) reject the "think" flag.
        body.pop("think")
        return _strip_thinking(_post_chat(body))


def _post_chat(body: dict) -> str:
    req = urllib.request.Request(
        f"{config.OLLAMA_URL}/api/chat",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.load(resp)["message"]["content"]


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SESSIONS_SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(activity_sessions)")}
    if "outcome" not in cols:
        conn.execute("ALTER TABLE activity_sessions ADD COLUMN outcome TEXT")


def label_sessions(conn: sqlite3.Connection, sessions: list[Session], progress=None,
                   provider=None) -> int:
    """Fill in title/summary/category/project/outcome, using the cache when
    possible. With a provider (see snoopy.understand.provider) it labels with
    that model, otherwise with the local Ollama one. A session labelled again
    as it grows replaces its earlier label. Returns how many model calls ran."""
    ensure_schema(conn)
    model = provider.name if provider else config.JOURNAL_MODEL
    calls = 0
    for i, s in enumerate(sessions):
        s.brief = build_brief(conn, s)
        h = hashlib.sha256(f"{model}\n{_LABEL_PROMPT}\n{s.brief}".encode()).hexdigest()
        row = conn.execute(
            "SELECT title, summary, category, project, outcome FROM activity_sessions "
            "WHERE brief_hash = ?", (h,),
        ).fetchone()
        if row:
            s.title, s.summary, s.category, s.project, s.outcome = (v or "" for v in row)
            continue
        prompt = _LABEL_PROMPT.format(
            owner=_owner(), categories=", ".join(CATEGORIES), brief=s.brief)
        calls += 1
        try:
            if provider:
                out = provider.json(prompt, _LABEL_SCHEMA, "session_label")
            else:
                out = json.loads(_ollama(prompt, _LABEL_SCHEMA))
        except (OSError, ValueError, KeyError) as e:
            failed(conn, "labels", e, f" for the session at {s.start:.0f}")
            continue
        worked(conn, "labels")
        s.title, s.summary = out["title"].strip(), out["summary"].strip()
        s.category, s.project = out["category"], out["project"].strip()
        s.outcome = out.get("outcome", "").strip()
        conn.execute("DELETE FROM activity_sessions WHERE start_ts = ?", (s.start,))
        conn.execute(
            """INSERT OR REPLACE INTO activity_sessions
               (start_ts, end_ts, active_s, brief_hash, model, title, summary,
                category, project, apps, outcome)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (s.start, s.end, s.active_s, h, model, s.title,
             s.summary, s.category, s.project, json.dumps(s.top_apps), s.outcome),
        )
        conn.commit()
        if progress:
            progress(i + 1, len(sessions), s)
    return calls


# ── 5: daily Markdown ───────────────────────────────────────────────────

@dataclass
class Block:
    """Consecutive labelled sessions on the same project."""
    project: str
    start: float
    end: float
    active_s: float
    sessions: list[Session]


def blocks(sessions: list[Session], absorb_s: float = 0) -> list[Block]:
    """Merge consecutive sessions with the same project (unlabelled or
    project-less sessions stand alone). With `absorb_s`, a project you left
    for less than that much activity and came back to stays one block; the
    detour keeps its own block."""
    out: list[Block] = []
    for s in sessions:
        key = s.project.lower()
        target = None
        if key:
            detour = 0.0
            for prev in reversed(out):
                if prev.project.lower() == key:
                    target = prev
                    break
                detour += prev.active_s
                if detour >= absorb_s:
                    break
        if target is None:
            out.append(Block(s.project, s.start, s.end, s.active_s, [s]))
        else:
            target.end, target.active_s = s.end, target.active_s + s.active_s
            target.sessions.append(s)
    return out


def _fmt_minutes(secs: float) -> str:
    m = int(round(secs / 60))
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


def render_day(day: dt.date, sessions: list[Session], overview: str) -> str:
    total = sum(s.active_s for s in sessions)
    by_cat, by_proj = Counter(), Counter()
    for s in sessions:
        by_cat[s.category or "other"] += s.active_s  # ty: ignore[invalid-assignment]
        if s.project:
            by_proj[s.project] += s.active_s  # ty: ignore[invalid-assignment]

    out = [f"# {day:%A, %B %d %Y}", "", f"**Active time:** {_fmt_minutes(total)}", ""]
    if overview:
        out += [overview, ""]
    if by_proj:
        out.append("**Projects:** " + " · ".join(
            f"{p} {_fmt_minutes(t)}" for p, t in by_proj.most_common(6)))
    out.append("**Time by category:** " + " · ".join(
        f"{c} {_fmt_minutes(t)}" for c, t in by_cat.most_common()))
    out += ["", "## Timeline", ""]
    for s in sessions:
        start = dt.datetime.fromtimestamp(s.start)
        end = dt.datetime.fromtimestamp(s.end)
        tag = f"{s.category}" + (f" · {s.project}" if s.project else "")
        out.append(f"### {start:%H:%M}–{end:%H:%M} · {s.title or '(unlabelled)'}")
        out.append(f"*{tag} · {_fmt_minutes(s.active_s)} active · {', '.join(s.top_apps)}*")
        out.append("")
        if s.summary:
            out += [s.summary, ""]
    return "\n".join(out).rstrip() + "\n"


def write_journal(start_day: dt.date, end_day: dt.date, progress=None) -> list[Path]:
    """Label every session between the two dates and write one file per day."""
    out_dir = config.DATA_DIR / "journal"
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(config.DB_PATH, timeout=30)
    written = []
    try:
        day = start_day
        while day <= end_day:
            t0 = dt.datetime.combine(day, dt.time()).timestamp()
            sessions = build_sessions(conn, t0, t0 + 86400)
            if sessions:
                label_sessions(conn, sessions, progress)
                listing = "\n".join(
                    f"- {dt.datetime.fromtimestamp(s.start):%H:%M} ({_fmt_minutes(s.active_s)}) "
                    f"{s.title}: {s.summary}" for s in sessions if s.title
                )
                overview = ""
                if listing:
                    try:
                        overview = _ollama(_DAY_PROMPT.format(
                            owner=_owner(), day=f"{day:%A %B %d}", sessions=listing))
                    except OSError as e:
                        log.warning("day overview failed for %s: %s", day, e)
                path = out_dir / f"{day:%Y-%m-%d}.md"
                path.write_text(render_day(day, sessions, overview))
                written.append(path)
            day += dt.timedelta(days=1)
    finally:
        conn.close()
    return written
