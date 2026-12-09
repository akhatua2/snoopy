"""The Snoopy window's data and Ask."""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

import pytest

from snoopy import config, journal
from snoopy.app import data
from snoopy.db import Database
from snoopy.understand import ask, slices, story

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


def item(a, text, who=(), apps=("Slack",), bg=False, n=0):
    return slices.Item(f"{int(a)}:{n}", a, text, list(who), list(apps), bg, 3, [], None)


def put_slice(conn, a, items):
    conn.execute("INSERT INTO slices (start, state, items) VALUES (?, 'done', ?)",
                 (a, json.dumps([i.__dict__ for i in items])))


def chat(conn, ts, chat_name, sender, text, mine=0, app="slack"):
    conn.execute("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at,"
                 " from_me, key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (ts, app, chat_name, sender, text, ts, mine, f"{ts}{text}"))


class Model:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def json(self, prompt, schema, name, images=(), **_kw):
        self.prompts.append(prompt)
        return self.reply


class TestAsk:
    def test_terms_keep_the_words_that_matter(self):
        assert ask.terms("What did Daniel and I decide about probing?") == [
            "daniel", "decide", "probing"]

    def test_only_matching_snippets_are_sent(self, conn):
        put_slice(conn, T0, [item(T0, "Talked with Daniel about probing", ["Daniel"])])
        put_slice(conn, T0 + 300, [item(T0 + 300, "Watched Percy Jackson", apps=["Chrome"])])
        chat(conn, T0 + 60, "Daniel Fried", "Daniel", "what behaviors interest you?")
        chat(conn, T0 + 90, "Mom", "Mom", "dinner at 8")
        m = Model({"answer": "You talked about probing [1][2].", "follow_ups": ["a", "b", "c"]})
        r = ask.answer(conn, m, "What did Daniel say about probing?", T0 + 3600)
        assert "Percy" not in m.prompts[0] and "dinner" not in m.prompts[0]
        assert [s["n"] for s in r["sources"]] == [1, 2]
        assert r["follow_ups"] == ["a", "b"]

    def test_a_chat_source_brings_the_lines_around_it(self, conn):
        chat(conn, T0, "Daniel Fried", "Daniel", "probing is interesting")
        chat(conn, T0 + 60, "Daniel Fried", "You", "beyond style I think", mine=1)
        m = Model({"answer": "He liked it [1].", "follow_ups": []})
        r = ask.answer(conn, m, "probing", T0 + 600)
        lines = r["sources"][0]["context"]
        assert [x["who"] for x in lines] == ["Daniel", "You"]

    def test_nothing_found_means_no_call(self, conn):
        m = Model({})
        r = ask.answer(conn, m, "zebra migration", T0)
        assert m.prompts == [] and r["sources"] == []


class TestData:
    def test_a_day_opens_down_to_its_slices(self, conn):
        its = [item(T0, "Asked Daniel about probing", ["Daniel"]),
               item(T0 + 300, "Daniel answered", ["Daniel"])]
        put_slice(conn, T0, its[:1])
        put_slice(conn, T0 + 300, its[1:])
        chat(conn, T0 + 30, "Daniel Fried", "Daniel", "probing?")
        chat(conn, T0 + 40, "Mom", "Mom", "call me")
        raw = {"lede": "A day with Daniel.", "alongside": [],
               "rows": [{"title": "Daniel", "summary": "Probing.", "items": [1, 2],
                         "stretches": [{"title": "Asked about probing", "summary": "",
                                        "items": [1, 2]}]}]}
        s = story.build(its, raw, DAY.isoformat(), T0 + 900)
        conn.execute("INSERT INTO day_stories VALUES (?, ?, ?, ?)",
                     (DAY.isoformat(), json.dumps(story.asdict(s)), 2, T0 + 900))
        d = data.day(conn, DAY.isoformat(), T0 + 900)
        assert d["name"] == "Today" and d["lede"] == "A day with Daniel."
        sl = d["rows"][0]["stretches"][0]["slices"]
        assert [x["start"] for x in sl] == [T0, T0 + 300]
        assert [i["text"] for i in sl[0]["items"]] == ["Asked Daniel about probing"]

    def test_a_day_not_read_yet_says_so(self, conn):
        conn.execute("INSERT INTO slices (start, state) VALUES (?, 'pending')", (T0,))
        d = data.day(conn, DAY.isoformat(), T0 + 900)
        assert d["rows"] == [] and d["waiting"] == 1

    def test_day_names(self):
        today = dt.date(2026, 12, 7)
        assert data.day_name(today, today) == "Today"
        assert data.day_name(dt.date(2026, 12, 6), today) == "Yesterday"
        assert data.day_name(dt.date(2026, 12, 3), today) == "Thursday"


def test_each_person_gets_their_own_chat_app():
    from snoopy.app.data import _chat_apps
    parts = [{"low": [
        {"who": ["Daniel Fried"], "apps": ["Claude", "Slack"]},
        {"who": ["Mangs"], "apps": ["WhatsApp"]},
        {"who": ["Mangs"], "apps": ["Google Chrome"]},
        {"who": ["Daniel Fried"], "apps": ["Slack"]},
    ]}]
    via = _chat_apps(parts, {"Daniel", "Mangs", "Rahul"}, {"Daniel Fried": "Daniel"})
    assert via == {"Daniel": "Slack", "Mangs": "WhatsApp"}   # Rahul has none, so no badge


def test_window_replies_are_handed_over_as_nsstrings():
    import objc

    from snoopy.app.window import reply_js
    js = reply_js({"id": 1, "ok": True, "result": {"shots": {"1": "data:image/jpeg;base64,AA"}}})
    # A plain str would cross to AppKit as a proxy that is never freed.
    assert isinstance(js, objc.pyobjc_unicode)
    assert js.startswith("window.__snoopyReply(") and '"ok": true' in js
