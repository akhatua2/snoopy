"""The 5-minute slices queue and the day story built from it."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest

from snoopy import config, journal
from snoopy.db import Database
from snoopy.understand import slices, story
from snoopy.understand.provider import ModelError, Usage

DAY = dt.date(2026, 12, 1)
T0 = dt.datetime(2026, 12, 1, 9, 0).timestamp()


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setattr(config, "USER_NAMES", {"Arpan"})


@pytest.fixture
def conn(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = sqlite3.connect(tmp_path / "t.db")
    journal.ensure_schema(c)
    story.ensure_schema(c)
    yield c
    c.close()


def frame(conn, ts, app="Code", title="w"):
    conn.execute("INSERT INTO screen_frames (timestamp, trigger, display_id, app_name, "
                 "window_title, path) VALUES (?, 'check', 1, ?, ?, ?)",
                 (ts, app, title, f"/f/{ts}.heic"))


def window(conn, ts, app, dur, title="w"):
    conn.execute("INSERT INTO window_events (timestamp, app_name, window_title, duration_s, "
                 "active_s) VALUES (?, ?, ?, ?, ?)", (ts, app, title, dur, dur))


def load(_path):
    return b"jpeg"


class Model:
    """Answers each slice with one item citing its first screenshot."""

    def __init__(self):
        self.calls: list[str] = []
        self.down = False        # nothing gets through
        self.bad_slices: set[str] = set()   # these spans fail while the rest work
        self.last_usage = Usage(100, 10, cost_usd=0.001)
        self.prompts: list[str] = []

    def json(self, prompt, schema, schema_name, images=(), **_kw):
        self.calls.append(schema_name)
        if self.down:
            raise ModelError("HTTP 401: invalid key")
        if schema_name == "probe":
            return {"ok": True}
        if schema_name == "slice_items":
            self.prompts.append(prompt)
            if any(f"THIS SLICE: {s}" in prompt for s in self.bad_slices):
                raise ModelError("HTTP 400: bad image")
            prev = "#1 " in prompt.split("== PREVIOUS SLICE'S ITEMS ==")[1][:200]
            return {"items": [
                {"continues": 1 if prev else None, "text": "Worked on Snoopy", "who": [],
                 "apps": ["Code"], "attention": "foreground", "minutes": 4,
                 "evidence": ["S1"]},
                {"continues": None, "text": "Made up from the context", "who": [],
                 "apps": ["Code"], "attention": "foreground", "minutes": 1,
                 "evidence": ["C1"]},
            ]}
        if schema_name == "day_story":
            n = prompt.count("\n") and len([ln for ln in prompt.splitlines()
                                            if ln[:1].isdigit() and ". " in ln[:5]])
            return {"lede": "Mostly Snoopy.",
                    "rows": [{"title": "Snoopy", "summary": "Built the queue.",
                              "items": list(range(1, n + 1)),
                              "stretches": [{"title": "Built the queue", "summary": "",
                                             "items": list(range(1, n + 1))}]}],
                    "alongside": []}
        raise AssertionError(schema_name)


def busy(conn, start, minutes):
    """A frame and a window event in every slice from `start` for `minutes`."""
    for m in range(0, minutes, 5):
        ts = start + m * 60 + 30
        frame(conn, ts)
        window(conn, ts, "Code", 200)
    conn.commit()


class TestQueue:
    def test_settled_slices_are_queued_once(self, conn):
        now = T0 + 20 * 60
        assert slices.enqueue(conn, now) > 0
        assert slices.enqueue(conn, now) == 0
        newest = conn.execute("SELECT MAX(start) FROM slices").fetchone()[0]
        assert newest + slices.SLICE_S + slices.SETTLE_S <= now

    def test_empty_minutes_need_no_call(self, conn):
        m = Model()
        slices.run(conn, m, T0 + 20 * 60, load)
        assert "slice_items" not in m.calls
        assert conn.execute("SELECT COUNT(*) FROM slices WHERE state = 'pending'"
                            ).fetchone()[0] == 0

    def test_items_without_own_evidence_are_dropped(self, conn):
        busy(conn, T0, 10)
        m = Model()
        slices.run(conn, m, T0 + 20 * 60, load)
        items = slices.day_items(conn, DAY)
        assert items and all(it.text == "Worked on Snoopy" for it in items)
        assert items[0].frames

    def test_a_slice_sees_the_one_before(self, conn):
        busy(conn, T0, 10)
        m = Model()
        slices.run(conn, m, T0 + 20 * 60, load)
        first, second = slices.day_items(conn, DAY)[:2]
        assert second.continues == first.id

    def test_nothing_is_lost_while_the_model_is_unreachable(self, conn):
        busy(conn, T0, 10)
        m = Model()
        m.down = True
        now = T0 + 20 * 60
        assert slices.run(conn, m, now, load) == 0
        assert slices.world(conn) is not None
        # It doesn't hammer the API while down.
        m.calls.clear()
        slices.run(conn, m, now + 60, load)
        assert m.calls == []
        # Days later it comes back and catches up.
        m.down = False
        later = now + 3 * 86400
        while slices.run(conn, m, later, load):
            pass
        assert slices.world(conn) is None
        assert len(slices.day_items(conn, DAY)) == 2

    def test_one_bad_slice_waits_and_the_rest_go_on(self, conn):
        busy(conn, T0, 15)
        m = Model()
        m.bad_slices = {"09:05–09:10"}
        slices.run(conn, m, T0 + 25 * 60, load)
        state = dict(conn.execute("SELECT start, state FROM slices WHERE start >= ?"
                                  " AND start < ?", (T0, T0 + 900)))
        assert state[T0] == "done" and state[T0 + 600] == "done"
        assert state[T0 + 300] == "pending"
        assert slices.world(conn) is None

    def test_waiting_message_only_after_a_while_and_plain(self, conn):
        busy(conn, T0, 5)
        m = Model()
        m.down = True
        slices.run(conn, m, T0 + 10 * 60, load)
        assert slices.waiting_message(conn, T0 + 11 * 60) is None
        line, detail = slices.waiting_message(conn, T0 + 60 * 60)
        assert line == "OpenAI key isn't working"
        assert ":" not in line + detail

    def test_unread_minutes_keep_their_screenshots(self, conn):
        busy(conn, T0, 10)
        slices.enqueue(conn, T0 + 20 * 60)
        assert slices.pending_frames_before(conn) is not None


class TestStory:
    def test_times_and_people_come_from_the_items(self, conn):
        busy(conn, T0, 15)
        m = Model()
        now = T0 + 25 * 60
        slices.run(conn, m, now, load)
        s = story.write(conn, m, DAY, now)
        assert s.lede == "Mostly Snoopy."
        row = s.rows[0]
        assert row.title == "Snoopy" and row.start == T0
        assert row.end == T0 + 15 * 60
        assert row.hours[9] == 12
        assert row.stretches[0].items == row.items
        assert json.loads(conn.execute("SELECT data FROM day_stories").fetchone()[0])

    def test_today_is_rebuilt_at_most_every_few_minutes(self, conn):
        busy(conn, T0, 10)
        m = Model()
        now = T0 + 20 * 60
        slices.run(conn, m, now, load)
        assert story.update(conn, m, now) == 1
        busy(conn, T0 + 10 * 60, 5)
        slices.run(conn, m, now + 5 * 60, load)
        assert story.update(conn, m, now + 5 * 60) == 0
        assert story.update(conn, m, now + story.TODAY_EVERY_S) == 1

    def test_unknown_or_repeated_numbers_are_ignored(self):
        its = [slices.Item(f"{T0}:0", T0, "a", ["Daniel"], ["Slack"], False, 3, [1], None),
               slices.Item(f"{T0 + 300}:0", T0 + 300, "b", ["Arpan"], ["Slack"], False, 2,
                           [], None)]
        raw = {"lede": "x", "alongside": [],
               "rows": [{"title": "Daniel", "summary": "", "items": [1, 2, 2, 99],
                         "stretches": []},
                        {"title": "Again", "summary": "", "items": [1], "stretches": []}]}
        s = story.build(its, raw, DAY.isoformat(), T0)
        assert [r.title for r in s.rows] == ["Daniel"]
        assert s.rows[0].people == ["Daniel"]


def chat(conn, seen, sent, text="ok", mine=1):
    conn.execute("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at,"
                 " from_me, key) VALUES (?, 'slack', 'Dan (DM) (LTI)', 'Arpan', ?, ?, ?, ?)",
                 (seen, text, sent, mine, f"k{seen}{sent}{text}"))


def test_late_message_rereads_done_slice(conn):
    now = T0 + 3600
    slices.enqueue(conn, now)                       # sets the mark
    conn.execute("UPDATE slices SET state = 'done'")
    chat(conn, seen=now, sent=T0 + 10 * 60 + 30)    # read an hour after it went
    chat(conn, seen=T0 + 20 * 60 + 5, sent=T0 + 20 * 60)   # read right away
    slices.enqueue(conn, now)
    pending = [a for (a,) in conn.execute("SELECT start FROM slices WHERE state = 'pending'")]
    assert pending == [T0 + 10 * 60]
    conn.execute("UPDATE slices SET state = 'done'")
    slices.enqueue(conn, now)                       # each message is looked at once
    assert conn.execute("SELECT COUNT(*) FROM slices WHERE state = 'pending'").fetchone()[0] == 0


def test_message_sent_while_mac_idle_is_from_another_device(conn):
    chat(conn, seen=T0 + 3600, sent=T0 + 60, text="on my way")
    lines = [t for _, t in slices.timeline(conn, T0, T0 + 300)]
    assert any("another device" in t and "on my way" in t for t in lines)
    window(conn, T0 + 300, "Slack", 200)
    chat(conn, seen=T0 + 3600, sent=T0 + 360, text="typed here")
    lines = [t for _, t in slices.timeline(conn, T0 + 300, T0 + 600)]
    assert not any("another device" in t for t in lines)


def test_new_copy_of_a_stored_message_doesnt_reread(conn):
    now = T0 + 3600
    slices.enqueue(conn, now)
    conn.execute("UPDATE slices SET state = 'done'")
    chat(conn, seen=T0 + 10 * 60 + 40, sent=T0 + 10 * 60 + 30, text="haha")   # caught live
    chat(conn, seen=now, sent=T0 + 10 * 60 + 30, text="haha\nLast reply 2 hours ago")
    slices.enqueue(conn, now)
    assert conn.execute("SELECT COUNT(*) FROM slices WHERE state = 'pending'").fetchone()[0] == 0


def test_message_caught_right_away_gets_no_device_note(conn):
    chat(conn, seen=T0 + 65, sent=T0 + 60, text="quick")
    assert not any("another device" in t for _, t in slices.timeline(conn, T0, T0 + 300))


def test_reread_keeps_item_ids(conn):
    def it(i, logs):
        return slices.Item(id=f"{int(T0)}:{i}", slice=T0, text=f"t{i}", who=[], apps=[],
                           background=False, minutes=1, frames=[], continues=None, logs=logs)
    old = [it(0, [[T0 + 1, "a"]]), it(1, [[T0 + 2, "b"]])]
    new = [it(0, [[T0 + 2, "b"]]), it(1, [[T0 + 9, "new"]])]
    got = slices._keep_ids(old, new, T0)
    assert [g.id for g in got] == [f"{int(T0)}:1", f"{int(T0)}:2"]


def test_whatsapp_reply_with_whatsapp_closed_is_from_another_device(conn):
    def wa(sent, text):
        conn.execute("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at,"
                     " from_me, key) VALUES (?, 'whatsapp', 'Mom', 'You', ?, ?, 1, ?)",
                     (sent + 1, text, sent, f"w{sent}"))
    wa(T0 + 60, "on my way")                        # found at once, WhatsApp not in front
    window(conn, T0 + 300, "‎WhatsApp", 200)
    wa(T0 + 360, "typed here")
    lines = [t for _, t in slices.timeline(conn, T0, T0 + 600)]
    assert any("another device" in t and "on my way" in t for t in lines)
    assert not any("another device" in t and "typed here" in t for t in lines)


def test_antigravity_chats_read_like_claude_code(conn):
    rows = [(T0 + 10, "user", "read the brief and audit snoopy")]
    rows += [(T0 + 20 + i, "agent", f"step {i} of the audit") for i in range(6)]
    conn.executemany("INSERT INTO agent_messages (timestamp, app, chat_id, chat, role, text, key)"
                     " VALUES (?, 'antigravity', 'c1', 'Read Neon High Brief', ?, ?, ?)",
                     [(ts, role, text, f"k{ts}") for ts, role, text in rows])
    lines = [t for _, t in slices.timeline(conn, T0, T0 + 300)]
    said = "Arpan typed to Antigravity [Read Neon High Brief]: read the brief and audit snoopy"
    assert said in lines
    replies = [t for t in lines if t.startswith("Antigravity replied [Read Neon High Brief]: ")]
    assert len(replies) == 4   # like Claude Code's: the gist, not the whole exchange
