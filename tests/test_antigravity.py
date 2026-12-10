"""Antigravity's chats, read from a fake of its two files: the search index
(conversation_summaries.db) and each chat's step records."""

import json
import sqlite3

import pytest

from snoopy import config
from snoopy.buffer import EventBuffer
from snoopy.collectors.antigravity import AntigravityCollector, split_steps, step_time
from snoopy.db import Database

T = 1_796_859_124   # 2026-12-09 15:32:04 PST


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "snoopy.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def ag(tmp_path, monkeypatch):
    root = tmp_path / "antigravity"
    (root / "conversations").mkdir(parents=True)
    monkeypatch.setattr(config, "ANTIGRAVITY_DIR", root)
    c = sqlite3.connect(root / "conversation_summaries.db")
    c.executescript("""
        CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT,
            last_modified_time TEXT, last_user_input_time TEXT, status TEXT,
            step_count INTEGER, nesting_depth INTEGER);
        CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED,
            chunk_index UNINDEXED, user_step_byte_offsets UNINDEXED,
            agent_step_byte_offsets UNINDEXED, title, user_body, agent_body);""")
    c.commit()
    c.close()
    return root


def _meta(sec: int, nanos: int = 0) -> bytes:
    """A step record: a Timestamp in field 1, then other fields."""
    def v(n):
        out = b""
        while True:
            b, n = n & 0x7F, n >> 7
            out += bytes([b | (0x80 if n else 0)])
            if not n:
                return out
    ts = b"\x08" + v(sec) + b"\x10" + v(nanos)
    return b"\x0a" + v(len(ts)) + ts + b"\x18\x02" + b"\x32\x03abc"


def write_chat(root, cid, title, messages, idle=True, depth=0, changed="2026-12-09 23:49:27+00:00"):
    """messages: (step, role, text, seconds after T). One indexed chunk."""
    def body(role):
        data, offs = b"", []
        for step, r, text, _ in messages:
            if r == role:
                offs.append([step, len(data)])
                data += text.encode()
        return data.decode(), json.dumps(offs)
    c = sqlite3.connect(root / "conversation_summaries.db")
    with c:
        c.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
        c.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
        c.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (cid, title, changed, "2026-12-09 23:32:04+00:00",
                   "CASCADE_RUN_STATUS_IDLE" if idle else "CASCADE_RUN_STATUS_RUNNING",
                   len(messages), depth))
        (ub, uo), (ab, ao) = body("user"), body("agent")
        c.execute("INSERT INTO conversations_fts VALUES (?, -1, '', '', ?, '', '')", (cid, title))
        c.execute("INSERT INTO conversations_fts VALUES (?, 0, ?, ?, '', ?, ?)",
                  (cid, uo, ao, ub, ab))
    c.close()
    s = sqlite3.connect(root / "conversations" / f"{cid}.db")
    with s:
        s.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        s.executemany("INSERT OR REPLACE INTO steps VALUES (?, ?)",
                      [(step, _meta(T + dt, 500_000_000)) for step, _, _, dt in messages])
    s.close()


def run(db, collector=None):
    c = collector or AntigravityCollector(EventBuffer(db), db)
    if collector is None:
        c.setup()
    c.collect()
    c.buffer.flush()
    rows = db._conn.execute("SELECT timestamp, chat, role, text, key FROM agent_messages"
                            " ORDER BY timestamp").fetchall()
    return c, rows


def test_each_message_is_stored_once_with_its_own_time(db, ag):
    write_chat(ag, "c1", "Read Neon High Brief",
               [(0, "user", "read the brief", 0), (1, "agent", "", 1), (4, "agent", "On it.", 5),
                (200, "agent", "Here is the audit.", 1000)])
    c, rows = run(db)
    assert [(r[2], r[3]) for r in rows] == [("user", "read the brief"), ("agent", "On it."),
                                            ("agent", "Here is the audit.")]
    assert [r[0] for r in rows] == [T + 0.5, T + 5.5, T + 1000.5]   # each step's own time
    assert {r[1] for r in rows} == {"Read Neon High Brief"}
    assert rows[0][4] == "antigravity:c1:0"
    assert getattr(c, "_cycle_error", None) is None
    write_chat(ag, "c1", "Read Neon High Brief",   # Antigravity rewrites the index
               [(0, "user", "read the brief", 0), (4, "agent", "On it.", 5),
                (200, "agent", "Here is the audit.", 1000), (201, "user", "thanks", 1100)],
               changed="2026-12-09 23:55:00+00:00")
    _, rows = run(db, c)
    assert [r[3] for r in rows] == ["read the brief", "On it.", "Here is the audit.", "thanks"]


def test_offsets_count_bytes_not_characters(db, ag):
    assert split_steps("café ok", json.dumps([[0, 0], [2, 6]])) == [(0, "café "), (2, "ok")]
    with pytest.raises(ValueError):
        split_steps("x", '{"0": 0}')


def test_a_reply_still_being_written_waits_until_the_chat_is_idle(db, ag):
    write_chat(ag, "c1", "Pricing", [(0, "user", "why AED?", 0), (1, "agent", "Google One se", 2)],
               idle=False)
    c, rows = run(db)
    assert [r[3] for r in rows] == ["why AED?"]
    write_chat(ag, "c1", "Pricing",
               [(0, "user", "why AED?", 0), (1, "agent", "Google One sets it by region.", 2)])
    _, rows = run(db, c)
    assert [r[3] for r in rows] == ["why AED?", "Google One sets it by region."]


def test_a_renamed_chat_renames_what_was_stored(db, ag):
    write_chat(ag, "c1", "hi", [(0, "user", "hi", 0)])
    c, _ = run(db)
    write_chat(ag, "c1", "General Greeting", [(0, "user", "hi", 0), (1, "agent", "Hello!", 1)],
               changed="2026-12-09 23:59:00+00:00")
    _, rows = run(db, c)
    assert {r[1] for r in rows} == {"General Greeting"}


def test_a_restarted_reader_doesnt_store_anything_twice(db, ag):
    write_chat(ag, "c1", "t", [(0, "user", "a", 0), (1, "agent", "b", 1)])
    run(db)
    _, rows = run(db)                # a new collector, as after a restart
    assert len(rows) == 2


def test_an_agents_own_sub_chat_isnt_yours(db, ag):
    write_chat(ag, "sub", "subagent", [(0, "user", "search the repo", 0)], depth=1)
    _, rows = run(db)
    assert rows == []


def test_a_changed_format_is_reported_not_skipped(db, ag):
    c = sqlite3.connect(ag / "conversation_summaries.db")
    c.execute("DROP TABLE conversations_fts")
    c.commit()
    c.close()
    write_db = sqlite3.connect(ag / "conversation_summaries.db")
    write_db.execute("INSERT INTO conversation_summaries VALUES ('c1', 't', 'x', 'x', "
                     "'CASCADE_RUN_STATUS_IDLE', 3, 0)")
    write_db.commit()
    write_db.close()
    collector, rows = run(db)
    assert rows == []
    assert "Antigravity" in (getattr(collector, "_cycle_error", None) or "")


def test_steps_without_a_readable_time_are_reported(db, ag):
    write_chat(ag, "c1", "t", [(0, "user", "a", 0)])
    (ag / "conversations" / "c1.db").unlink()
    c, rows = run(db)
    assert len(rows) == 1
    assert "couldn't read when 1" in (getattr(c, "_cycle_error", None) or "")


def test_without_antigravity_nothing_happens(db, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ANTIGRAVITY_DIR", tmp_path / "nope")
    c, rows = run(db)
    assert rows == [] and getattr(c, "_cycle_error", None) is None


def test_step_time_reads_field_one_and_nothing_else():
    assert step_time(_meta(T, 952_558_000)) == pytest.approx(T + 0.952558)
    assert step_time(b"") is None
    assert step_time(b"\x0a\x05\x08\x01") is None        # cut short
    assert step_time(_meta(12345)) is None               # not a time
