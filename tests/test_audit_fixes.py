"""Regression tests for the Dec 2026 collector audit.

Each test pins a bug that silently corrupted or dropped data for weeks.
"""

import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from snoopy import health
from snoopy.buffer import EventBuffer
from snoopy.collectors.base import BaseCollector
from snoopy.collectors.claude import ClaudeCollector, parse_transcript
from snoopy.collectors.mail import MailCollector
from snoopy.collectors.network import NetworkCollector
from snoopy.collectors.notifications import _event_ts
from snoopy.db import Database


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def buf(db):
    return EventBuffer(db)


def _jsonl(path, entries, trailing_newline=True):
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(e) for e in entries))
        if trailing_newline:
            f.write("\n")


# ── Claude transcripts ───────────────────────────────────────────────────

class TestClaudeTranscripts:
    def test_tool_results_inside_user_turns(self, tmp_path):
        """Current format: tool results are user-turn content blocks."""
        p = tmp_path / "s1.jsonl"
        _jsonl(p, [
            {"type": "assistant", "timestamp": "2026-12-07T10:00:00Z",
             "message": {"content": [{"type": "tool_use", "id": "tu1", "name": "Bash",
                                      "input": {"command": "ls"}}]}},
            {"type": "user", "timestamp": "2026-12-07T10:00:01Z",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1",
                                      "content": [{"type": "text", "text": "a.txt"}]}]}},
        ])
        events, _ = parse_transcript(p)
        types = [e["message_type"] for e in events]
        assert types == ["tool_use:Bash", "tool_result:Bash"]
        assert events[1]["content_preview"] == "a.txt"

    def test_subagent_attributed_to_parent_session(self, tmp_path):
        sub = tmp_path / "proj" / "parent-session" / "subagents"
        sub.mkdir(parents=True)
        p = sub / "agent-abc123.jsonl"
        _jsonl(p, [{"type": "user", "timestamp": "2026-12-07T10:00:00Z",
                    "sessionId": "parent-session", "agentId": "abc123",
                    "message": {"content": "do the thing"}}])
        ev = parse_transcript(p)[0][0]
        assert ev["session_id"] == "parent-session"
        assert ev["agent_id"] == "abc123"
        assert ev["project_path"] == str(tmp_path / "proj")

    def test_partial_last_line_is_not_consumed(self, tmp_path):
        p = tmp_path / "s.jsonl"
        full = {"type": "user", "timestamp": "2026-12-07T10:00:00Z",
                "message": {"content": "one"}}
        with open(p, "w") as f:
            f.write(json.dumps(full) + "\n" + '{"type": "user", "timest')
        events, off = parse_transcript(p)
        assert len(events) == 1
        assert off == len(json.dumps(full)) + 1
        with open(p, "a") as f:
            f.write('amp": "2026-12-07T10:00:01Z", "message": {"content": "two"}}\n')
        events, _ = parse_transcript(p, since_offset=off)
        assert [e["content_preview"] for e in events] == ["two"]

    def test_moved_transcript_not_reimported(self, buf, db, tmp_path, monkeypatch):
        projects = tmp_path / "projects"
        (projects / "old").mkdir(parents=True)
        monkeypatch.setattr("snoopy.config.CLAUDE_PROJECTS_DIR", projects)
        entries = [{"type": "user", "timestamp": f"2026-12-07T10:00:0{i}Z",
                    "sessionId": "sess", "message": {"content": f"m{i}"}} for i in range(3)]
        _jsonl(projects / "old" / "sess.jsonl", entries[:1])
        c = ClaudeCollector(buf, db)
        c.setup()
        c.collect()  # first run indexes only
        time.sleep(0.02)
        _jsonl(projects / "old" / "sess.jsonl", entries[:2])
        c.collect()
        buf.flush()
        assert db.count("claude_events") == 1  # m1

        # Session moves: Claude Code writes a full copy under a new folder
        (projects / "new").mkdir()
        _jsonl(projects / "new" / "sess.jsonl", entries)
        c.collect()
        buf.flush()
        rows = db._ensure_conn().execute(
            "SELECT content_preview FROM claude_events ORDER BY timestamp").fetchall()
        assert [r[0] for r in rows] == ["m1", "m2"]


# ── Mail ─────────────────────────────────────────────────────────────────

class TestMailDedup:
    def test_reindexed_message_not_stored_twice(self, buf, db):
        c = MailCollector(buf, db)
        c.setup()
        row = lambda rowid, gid: (rowid, 1_796_000_000.0, 0, 0, 0, 1, "Hi", "a@b.c", gid)  # noqa: E731
        events, skipped = c._rows_to_events(iter([row(10, 555)]), {1: "INBOX"})
        buf.push_many(events)
        buf.flush()
        # Mail moves/re-indexes the message: new ROWID, same global id
        events, skipped = c._rows_to_events(iter([row(99, 555)]), {1: "Archive"})
        assert events == [] and skipped == 1

    def test_legacy_rows_without_global_id_still_dedupe(self, buf, db):
        db.insert_one("mail_events",
                      ["timestamp", "message_id", "mailbox", "sender", "subject"],
                      (1_796_000_000.0, 10, "INBOX", "a@b.c", "Hi"))
        c = MailCollector(buf, db)
        c.setup()
        row = (99, 1_796_000_000.0, 0, 0, 0, 1, "Hi", "a@b.c", 777)
        events, skipped = c._rows_to_events(iter([row]), {1: "INBOX"})
        assert events == [] and skipped == 1


# ── Notifications ────────────────────────────────────────────────────────

class TestNotificationTimestamps:
    def test_future_delivery_date_is_clamped(self):
        now = 1_796_000_000.0
        future_cocoa = now + 10 * 86400 - 978307200
        requested = now - 60 - 978307200
        assert _event_ts(future_cocoa, requested, now) == pytest.approx(now - 60)
        assert _event_ts(future_cocoa, None, now) == now

    def test_last_timestamp_ignores_future_rows(self, db):
        db.insert_one("notification_events", ["timestamp", "app_name"], (time.time() - 10, "a"))
        db.insert_one("notification_events", ["timestamp", "app_name"], (time.time() + 9e6, "b"))
        assert db.last_timestamp("notification_events") < time.time()


# ── Network ──────────────────────────────────────────────────────────────

class TestNetworkDedup:
    def test_reconnect_within_an_hour_not_relogged(self, buf, db, monkeypatch):
        outputs = iter(["A", "", "A"])
        monkeypatch.setattr(
            "snoopy.collectors.network.subprocess.run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout=next(outputs)),
        )
        monkeypatch.setattr(
            "snoopy.collectors.network.parse_lsof_output",
            lambda out: {("Slack", "2607:f8b0::1", 443), ("x", "::1", 80)} if out else set(),
        )
        c = NetworkCollector(buf, db)
        c.setup()
        for _ in range(3):
            c.collect()
        buf.flush()
        assert db.count("network_events") == 1  # loopback skipped, reconnect not re-logged


# ── Run status + health ──────────────────────────────────────────────────

class _Flaky(BaseCollector):
    name = "flaky"
    interval = 0.01

    def __init__(self, buffer, db, mode):
        super().__init__(buffer, db)
        self.mode = mode

    def collect(self):
        if self.mode == "raise":
            raise RuntimeError("boom")
        if self.mode == "soft":
            self.soft_error("source DB unreadable")


class TestRunStatus:
    def _run_once(self, collector):
        collector._stop_event.clear()
        collector._cycle_error = None
        # one iteration of _run_loop
        orig_wait = collector._stop_event.wait
        collector._stop_event.wait = lambda timeout: collector._stop_event.set()
        collector._run_loop()
        collector._stop_event.wait = orig_wait

    @pytest.mark.parametrize("mode", ["raise", "soft"])
    def test_errors_reported_as_erroring(self, buf, db, mode):
        db.log_health(time.time(), "heartbeat")
        self._run_once(_Flaky(buf, db, mode))
        st = {s.name: s for s in health.run_statuses(db._ensure_conn())}
        assert st["flaky"].status == "erroring"

    def test_ok_after_recovery(self, buf, db):
        c = _Flaky(buf, db, "raise")
        self._run_once(c)
        c.mode = "ok"
        self._run_once(c)
        st = {s.name: s for s in health.run_statuses(db._ensure_conn())}
        assert st["flaky"].status == "ok"


class TestDataQuality:
    def test_flags_duplicates_empty_columns_and_future_rows(self, db):
        conn = db._ensure_conn()
        now = time.time()
        for i in range(30):
            conn.execute("INSERT INTO shell_events (timestamp, command) VALUES (?, 'ls')",
                         (now - 100,))  # 30 identical rows
            conn.execute("INSERT INTO audio_events (timestamp, device_type, is_active,"
                         " process_name) VALUES (?, 'speaker', 1, '')", (now - i,))
        conn.execute("INSERT INTO notification_events (timestamp, app_name) VALUES (?, 'x')",
                     (now + 86400,))
        conn.commit()
        problems = {(i.table, i.problem.split()[0]) for i in health.data_quality(conn, now)}
        assert ("shell_events", "29") in problems
        assert ("audio_events", "process_name") in problems
        assert ("notification_events", "1") in problems

    def test_clean_db_has_no_issues(self, db):
        assert health.data_quality(db._ensure_conn()) == []


def test_db_schema_has_migrated_columns(tmp_path):
    d = Database(path=tmp_path / "x.db")
    d.open()
    conn = d._ensure_conn()
    cols = lambda t: {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}  # noqa: E731
    assert "global_message_id" in cols("mail_events")
    assert "agent_id" in cols("claude_events")
    d.close()
    assert isinstance(sqlite3.connect(str(tmp_path / "x.db")), sqlite3.Connection)
    assert os.path.exists(tmp_path / "x.db")


class TestWhoWroteIt:
    def _parse(self, tmp_path, entries):
        from snoopy.collectors.claude import parse_transcript
        path = tmp_path / "s.jsonl"
        _jsonl(path, entries)
        return [(e["message_type"], e["content_preview"]) for e in parse_transcript(path)[0]
                if e["message_type"] in ("user", "scheduled", "agent")]

    def test_only_what_the_person_typed_is_theirs(self, tmp_path):
        base = {"type": "user", "timestamp": "2026-12-07T10:00:00Z", "sessionId": "s"}
        entries = [
            {**base, "message": {"content": "fix the panel"}, "turnOrigin": "human"},
            {**base, "message": {"content": "Refresh the tracker"}, "turnOrigin": "scheduled",
             "isMeta": True, "promptSource": "system"},
            {**base, "message": {"content": "Another session sent a message"}, "isMeta": True},
            {**base, "message": {"content": "summary of earlier"}, "isCompactSummary": True},
            {**base, "message": {"content": "You are auditing x"}, "isSidechain": True},
            {**base, "message": {"content": "<system-reminder>\nno folder\n</system-reminder>\n"
                                            "make it faster"}, "turnOrigin": "human"},
        ]
        assert self._parse(tmp_path, entries) == [
            ("user", "fix the panel"), ("scheduled", "Refresh the tracker"),
            ("agent", "You are auditing x"), ("user", "make it faster")]


def test_a_forked_session_doesnt_store_its_history_twice(buf, db, tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    (projects / "p").mkdir(parents=True)
    monkeypatch.setattr("snoopy.config.CLAUDE_PROJECTS_DIR", projects)
    first = {"type": "user", "timestamp": "2026-12-07T10:00:00Z", "sessionId": "a",
             "message": {"content": "start"}}
    said = {"type": "user", "timestamp": "2026-12-07T10:00:05Z", "sessionId": "a",
            "message": {"content": "go with the cat"}}
    c = ClaudeCollector(buf, db)
    c.setup()
    c.collect()  # first run indexes only
    time.sleep(0.02)
    _jsonl(projects / "p" / "a.jsonl", [first, said])
    c.collect()
    buf.flush()
    # Forked: the new session's file repeats the history under its own id.
    fork = {**said, "sessionId": "b"}
    later = {"type": "user", "timestamp": "2026-12-07T10:01:00Z", "sessionId": "b",
             "message": {"content": "now the fork"}}
    _jsonl(projects / "p" / "b.jsonl", [{**first, "sessionId": "b"}, fork, later])
    c.collect()
    buf.flush()
    rows = db._ensure_conn().execute(
        "SELECT content_preview FROM claude_events ORDER BY timestamp").fetchall()
    assert [r[0] for r in rows] == ["start", "go with the cat", "now the fork"]


def test_old_subagent_briefs_are_not_the_persons_turns(tmp_path):
    from snoopy.collectors.claude import ClaudeCollector
    from snoopy.db import Database

    db = Database(path=tmp_path / "t.db")
    db.open()
    db.executemany("INSERT INTO claude_events (timestamp, session_id, message_type,"
                   " content_preview) VALUES (?, ?, ?, ?)",
                   [(1.0, "agent-a1", "user", "You are auditing snoopy"),
                    (1.0, "agent-a1", "user", "<system-reminder>\nX\n</system-reminder>"),
                    (2.0, "sess-1", "user", "what I typed")])
    c = object.__new__(ClaudeCollector)
    c.db = db
    c._repair_agent_turns()
    rows = db.query("SELECT session_id, message_type, content_preview FROM claude_events"
                    " ORDER BY id")
    assert rows == [("agent-a1", "agent", "You are auditing snoopy"),
                    ("sess-1", "user", "what I typed")]
    db.close()


def test_a_business_text_tag_isnt_part_of_the_sender():
    """Messages tags filtered business texts ("48073(smsft)"); it's still 48073."""
    from snoopy.collectors.messages import _resolve_phone
    assert _resolve_phone("48073(smsft)", {}) == "48073"
    assert _resolve_phone("+18337072732(smsfp)", {}) == "+18337072732"
    assert _resolve_phone("Rahul (sms)", {}) == "Rahul (sms)"  # not a tag: a name
