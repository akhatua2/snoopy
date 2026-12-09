"""Claude session log collector — dual-mode: hook-based (real-time) + polling fallback.

Transcript JSONL format (from Claude Code):
  - type=user:      user messages
  - type=assistant:  assistant responses with content blocks (text, tool_use, thinking)
  - type=progress:   tool results, agent progress, hook progress
  - type=file-history-snapshot: file backup snapshots
  - type=queue-operation: internal queue ops

Each assistant message's content is a list of blocks:
  - {type: "text", text: "..."}
  - {type: "tool_use", name: "Bash", input: {command: "..."}}
  - {type: "thinking", thinking: "..."}
"""

import json
import logging
import re
import time
from pathlib import Path

import snoopy.config as config
from snoopy._native import parse_transcript as _parse_transcript_rs
from snoopy.buffer import Event
from snoopy.collectors import _fswatch
from snoopy.collectors.base import BaseCollector
from snoopy.redact import redact

log = logging.getLogger(__name__)

_REPAIR_KEY = "claude_turns_repaired_v1"
_AGENT_REPAIR_KEY = "claude_agent_turns_repaired_v2"
_REMINDER_RE = re.compile(r"<system-reminder>.*?(?:</system-reminder>|$)", re.S)
_REPAIR_DAYS = 14


def parse_transcript(transcript_path: Path, since_offset: int = 0) -> tuple[list[dict], int]:
    """Parse a Claude Code JSONL transcript into structured events.

    Delegates to Rust for the heavy lifting (JSONL parsing, regex, etc.).
    """
    events, final_offset = _parse_transcript_rs(
        str(transcript_path),
        since_offset,
        config.CLAUDE_CONTENT_PREVIEW_LEN,
    )
    return events, final_offset


_EVENT_COLUMNS = [
    "timestamp", "session_id", "message_type",
    "content_preview", "project_path", "agent_id", "cwd",
]


def _prompt_line(text: str) -> str:
    """First line of a real user prompt, or "" for command/system wrappers."""
    text = (text or "").strip()
    if not text or text.startswith(("<", "[Request interrupted", "Caveat:")):
        return ""
    return text.splitlines()[0][:200]


def to_db(parsed: list[dict]) -> tuple[list[Event], list[tuple]]:
    """Split parsed transcript events into claude_events rows and
    claude_sessions upserts (title / cwd / first prompt per session)."""
    events: list[Event] = []
    # session_id -> [sid, project, cwd, title, first_prompt, first_ts, last_ts]
    sessions: dict[str, list] = {}
    for ev in parsed:
        sid = ev["session_id"]
        row = sessions.setdefault(sid, [sid, ev["project_path"], "", "", "", 0.0, 0.0])
        if ev.get("cwd") and not row[2]:
            row[2] = ev["cwd"]
        if ev["message_type"] == "session_title":
            row[3] = ev["content_preview"]
            continue
        if ev["message_type"] == "user" and not row[4] and not ev.get("agent_id"):
            row[4] = _prompt_line(ev["content_preview"])
        if ev["timestamp"]:
            row[5] = min(row[5] or ev["timestamp"], ev["timestamp"])
            row[6] = max(row[6], ev["timestamp"])
        events.append(Event(
            table="claude_events", columns=_EVENT_COLUMNS,
            values=(
                ev["timestamp"], sid, ev["message_type"], ev["content_preview"],
                ev["project_path"], ev.get("agent_id") or None, ev.get("cwd") or None,
            ),
        ))
    return events, [tuple(r) for r in sessions.values()]


def session_label(project_path: str | None, cwd: str | None = None,
                  title: str | None = None, first_prompt: str | None = None) -> str:
    """A human name for a Claude Code session.

    Prefers the session's title, then the working directory (unless it is
    just a home folder), then the local project folder (unless it is an
    opaque ssh-<uuid> or scratch folder), then the first prompt.
    """
    if title:
        return title
    if cwd:
        parts = [p for p in cwd.rstrip("/").split("/") if p]
        if len(parts) > 2 or (parts and parts[0] not in ("home", "Users", "root")):
            return parts[-1]
    name = (project_path or "").rstrip("/").rsplit("/", 1)[-1]
    if name and not name.startswith("ssh-") and "-scratch-" not in name:
        return name.rsplit("-Desktop-", 1)[-1].lstrip("-")
    if first_prompt:
        return first_prompt[:60]
    return name or "Claude Code"


class ClaudeCollector(BaseCollector):
    """Polling-based fallback collector. The hook handles real-time capture.

    This collector incrementally reads JSONL transcripts from ~/.claude/projects/
    as a fallback for when the hook isn't installed or misses events.
    """
    name = "claude"
    interval = config.CLAUDE_INTERVAL

    def setup(self) -> None:
        self._file_state: dict[str, tuple[float, int]] = {}
        # Which transcripts changed, from FSEvents: walking the whole folder
        # (thousands of files) every cycle was most of this collector's cost.
        self._watch: _fswatch.Watcher | None = None
        self._said_cant_watch = False
        saved = self.get_watermark()
        if saved:
            try:
                self._file_state = json.loads(saved)
            except (json.JSONDecodeError, TypeError):
                pass
        if not self._file_state and self.db.count("claude_events"):
            # Existing install whose hook stopped firing: backfill the gap.
            self._file_state = self._seed_from_hook_watermarks()
        self._initialized = bool(self._file_state)
        if not self.db.scalar("SELECT 1 FROM claude_sessions LIMIT 1"):
            self._backfill_sessions()
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_REPAIR_KEY,)):
            self._repair_turns()
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_AGENT_REPAIR_KEY,)):
            self._repair_agent_turns()

    def _repair_agent_turns(self) -> None:
        """One-off: subagents' transcripts read by the old parser were stored
        under their own "agent-…" ids (and a workflow's agents, under
        "workflow-agent-…"), their briefs as the person's turns and the
        reminders glued to them as turns of their own. They're briefs."""
        rows = self.db.query("SELECT id, content_preview FROM claude_events"
                             " WHERE (session_id LIKE 'agent-%' OR session_id LIKE"
                             " 'workflow-agent-%') AND message_type = 'user'")
        relabel, drop = [], []
        for rid, text in rows:
            words = _REMINDER_RE.sub("", text or "").strip()
            if words:
                relabel.append((words, rid))
            else:
                drop.append((rid,))
        if relabel:
            self.db.executemany("UPDATE claude_events SET message_type = 'agent',"
                                " content_preview = ? WHERE id = ?", relabel)
        if drop:
            self.db.executemany("DELETE FROM claude_events WHERE id = ?", drop)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_AGENT_REPAIR_KEY, str(time.time()))])
        log.info("[claude] subagent briefs: %d relabelled, %d reminders dropped",
                 len(relabel), len(drop))

    def _repair_turns(self) -> None:
        """One-off: rows stored before the parser knew who wrote each turn.
        Re-read the recent transcripts and, for their sessions, mark scheduled
        runs and agents' briefs as such, drop text the app added (reminders,
        other sessions' messages), and drop copies from forked sessions."""
        since = time.time() - _REPAIR_DAYS * 86400
        turns: dict[float, tuple[str, str]] = {}
        sessions: set[str] = set()
        projects_dir = config.CLAUDE_PROJECTS_DIR
        for path in projects_dir.rglob("*.jsonl") if projects_dir.exists() else []:
            try:
                if path.stat().st_mtime < since:
                    continue
                parsed, _ = parse_transcript(path)
            except Exception:  # noqa: BLE001 - one bad file shouldn't stop the rest
                continue
            for ev in parsed:
                sessions.add(ev["session_id"])
                if ev["message_type"] in ("user", "scheduled", "agent"):
                    turns.setdefault(ev["timestamp"], (ev["message_type"],
                                                       redact(ev["content_preview"])))
        rows = self.db.query("SELECT id, timestamp, session_id FROM claude_events "
                             "WHERE message_type = 'user' AND timestamp >= ?", (since,))
        fix, drop = [], []
        for rid, ts, sid in rows:
            if sid not in sessions:
                continue  # its transcript is gone: leave it as it is
            if ts in turns:
                fix.append((*turns[ts], rid))
            else:
                drop.append((rid,))
        self.db.executemany("UPDATE claude_events SET message_type = ?, content_preview = ? "
                            "WHERE id = ?", fix)
        self.db.executemany("DELETE FROM claude_events WHERE id = ?", drop)
        copies = [(r[0],) for r in self.db.query(
            "SELECT id FROM claude_events e WHERE timestamp >= ? AND EXISTS (SELECT 1 FROM "
            "claude_events o WHERE o.timestamp = e.timestamp AND o.message_type = "
            "e.message_type AND o.content_preview = e.content_preview AND o.id < e.id)",
            (since,))]
        self.db.executemany("DELETE FROM claude_events WHERE id = ?", copies)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_REPAIR_KEY, str(time.time()))])
        log.info("[%s] repaired turns: %d relabelled, %d dropped, %d copies removed",
                 self.name, sum(1 for t, _c, _i in fix if t != "user"), len(drop), len(copies))

    def _backfill_sessions(self) -> None:
        """Name every session already on disk (one-off, a few seconds)."""
        projects_dir = config.CLAUDE_PROJECTS_DIR
        if not projects_dir.exists():
            return
        rows: list[tuple] = []
        for jsonl_path in projects_dir.rglob("*.jsonl"):
            try:
                parsed, _ = parse_transcript(jsonl_path, since_offset=0)
            except OSError:
                continue
            rows.extend(to_db(parsed)[1])
        self.db.upsert_claude_sessions(rows)
        log.info("[%s] named %d sessions from existing transcripts", self.name, len(rows))

    def _seed_from_hook_watermarks(self) -> dict[str, tuple[float, int]]:
        """Resume where the (possibly uninstalled) hook left off.

        The hook stores a byte offset per session as ``hook_claude_<stem>``.
        Start each transcript from that offset, or from 0 if the hook never
        saw it, so enabling this poller backfills the gap without duplicates.
        """
        projects_dir = config.CLAUDE_PROJECTS_DIR
        if not projects_dir.exists():
            return {}
        state = {}
        for jsonl_path in projects_dir.rglob("*.jsonl"):
            offset = self.db.get_watermark(f"hook_claude_{jsonl_path.stem}")
            state[str(jsonl_path)] = (0.0, int(offset or 0))
        if state:
            log.info("[%s] seeded %d transcripts for backfill", self.name, len(state))
        return state

    def teardown(self) -> None:
        if self._watch is not None:
            self._watch.stop()
            self._watch = None

    def _changed_transcripts(self, projects_dir: Path) -> tuple[list[Path], bool]:
        """The transcripts to look at this cycle, and whether that's all of them.

        The whole folder is walked once after starting (to catch what changed
        while Snoopy wasn't running) and whenever FSEvents loses track;
        otherwise only the files it reported."""
        if self._watch is None:
            # Batched at the collector's own pace: no point hearing sooner.
            watch = _fswatch.Watcher(projects_dir, ".jsonl", latency=self.interval)
            if watch.start():
                self._watch = watch
            elif not self._said_cant_watch:
                self._said_cant_watch = True
                log.warning("[%s] can't watch %s for changes; walking it every cycle",
                            self.name, projects_dir)
            return list(projects_dir.rglob("*.jsonl")), True
        changed, rescan = self._watch.take()
        if rescan:
            return list(projects_dir.rglob("*.jsonl")), True
        return [Path(p) for p in sorted(changed)], False

    def collect(self) -> None:
        projects_dir = config.CLAUDE_PROJECTS_DIR
        if not projects_dir.exists():
            return
        paths, walked = self._changed_transcripts(projects_dir)

        # First run: record current file positions without importing history
        if not self._initialized:
            for jsonl_path in projects_dir.rglob("*.jsonl"):
                str_path = str(jsonl_path)
                stat = jsonl_path.stat()
                self._file_state[str_path] = (stat.st_mtime, stat.st_size)
            self.set_watermark(json.dumps(self._file_state))
            self._initialized = True
            log.info(
                "[%s] first run — indexed %d transcript files, tracking new events only",
                self.name, len(self._file_state),
            )
            return

        all_events: list[Event] = []
        session_rows: list[tuple] = []
        batch: set[tuple] = set()
        forgotten = 0
        for jsonl_path in paths:
            str_path = str(jsonl_path)
            try:
                current_mtime = jsonl_path.stat().st_mtime
            except FileNotFoundError:  # reported because it was deleted or moved
                forgotten += self._file_state.pop(str_path, None) is not None
                continue
            prev_mtime, prev_offset = self._file_state.get(str_path, (0.0, 0))

            if current_mtime <= prev_mtime:
                continue

            is_new_file = str_path not in self._file_state
            parsed, new_offset = parse_transcript(jsonl_path, since_offset=prev_offset)
            self._file_state[str_path] = (current_mtime, new_offset)
            if is_new_file and parsed:
                parsed = self._drop_already_stored(parsed)
            parsed = self._drop_copies(parsed, batch)

            events, rows = to_db(parsed)
            all_events.extend(events)
            session_rows.extend(rows)

        self.db.upsert_claude_sessions(session_rows)

        # Forget transcripts that no longer exist (the watermark had grown to
        # ~155 KB of dead paths, rewritten every cycle). Between walks, FSEvents
        # reports each deletion, handled above.
        if walked:
            stale = [p for p in self._file_state if not Path(p).exists()]
            for p in stale:
                del self._file_state[p]
            forgotten += len(stale)

        if all_events or forgotten:
            self.set_watermark(json.dumps(self._file_state))
        if all_events:
            self.buffer.push_many(all_events)
            log.info("[%s] collected %d events", self.name, len(all_events))

    def _drop_already_stored(self, parsed: list[dict]) -> list[dict]:
        """Claude Code copies a session's transcript when the session moves to
        another folder, so a "new" file can repeat events already stored from
        the old path. Keep only events newer than what we have for that
        (session, agent)."""
        latest: dict[tuple[str, str], float] = {}
        out = []
        for ev in parsed:
            key = (ev["session_id"], ev.get("agent_id") or "")
            if key not in latest:
                latest[key] = self.db.scalar(
                    "SELECT MAX(timestamp) FROM claude_events "
                    "WHERE session_id = ? AND COALESCE(agent_id, '') = ?",
                    key,
                ) or 0.0
            if ev["message_type"] == "session_title" or ev["timestamp"] > latest[key]:
                out.append(ev)
        if len(out) < len(parsed):
            log.info("[%s] skipped %d events already stored from a moved transcript",
                     self.name, len(parsed) - len(out))
        return out

    def _drop_copies(self, parsed: list[dict], batch: set[tuple]) -> list[dict]:
        """Claude Code copies a transcript's history when a session is forked
        (under the new session's id) or moved to another folder, so the same
        event can arrive twice: same moment, same kind, same text. Keep the
        first. ``batch`` holds what this cycle already kept."""
        out = []
        for ev in parsed:
            key = (ev["timestamp"], ev["message_type"], redact(ev["content_preview"]))
            if ev["message_type"] != "session_title" and (key in batch or self.db.scalar(
                    "SELECT 1 FROM claude_events WHERE timestamp = ? AND message_type = ? "
                    "AND content_preview = ? LIMIT 1", key)):
                continue
            batch.add(key)
            out.append(ev)
        if len(out) < len(parsed):
            log.info("[%s] skipped %d events copied from another transcript",
                     self.name, len(parsed) - len(out))
        return out
