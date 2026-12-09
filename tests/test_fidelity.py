"""Fidelity: Low's lines against the records behind them."""
import sqlite3

import pytest

from snoopy.db import Database
from snoopy.understand import fidelity, slices
from snoopy.understand.slices import Item


def _item(logs, who=(), apps=()):
    return Item(id="0:0", slice=0.0, text="t", who=list(who), apps=list(apps),
                background=False, minutes=1, frames=[], continues=None, logs=logs)


LINES = [(10.0, "window: Slack | Dan (DM) — 60s in front, 50s with your input"),
         (20.0, "slack chat [Dan (DM) (LTI)] Dan Fried: lunch at noon?"),
         (30.0, "Arpan typed to Claude Code [snoopy]: fix the reader")]


def test_cited_lines_must_be_in_the_log():
    ok = _item([[10.0, "window: Slack | Dan (DM) — 75s in front, 60s with your input"],
                [30.0, "Arpan typed to Claude Code [?]: fix the reader"]])
    assert fidelity.item_problems(LINES, [], ok) == []          # times grew, label fixed
    bad = _item([[40.0, "Arpan typed to Claude Code [?]: [Workflow harness] do the task"]])
    assert [p["kind"] for p in fidelity.item_problems(LINES, [], bad)] == ["citation"]


def test_capped_out_page_still_counts():
    it = _item([[5.0, "page text of https://example.com/a: some words"]])
    assert fidelity.item_problems(LINES, [], it, frozenset({"https://example.com/a"})) == []
    assert fidelity.item_problems(LINES, [], it)[0]["kind"] == "citation"


def test_people_and_apps_need_a_record():
    it = _item([], who=["Dan", "Zora Wang", "me"], apps=["Slack", "Figma"])
    got = [(p["kind"], p["detail"])
           for p in fidelity.item_problems(LINES, ["Chrome Zora's doc"], it)]
    assert got == [("app", "Figma")]
    it = _item([], who=["Priya"])
    assert fidelity.item_problems(LINES, [], it)[0]["detail"] == "Priya"


@pytest.fixture
def conn(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = sqlite3.connect(tmp_path / "t.db")
    slices.ensure_schema(c)
    yield c
    c.close()


def _chat(conn, sent, text, key):
    conn.execute("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at,"
                 " from_me, key) VALUES (?, 'slack', 'Dan (DM)', 'Dan', ?, ?, 0, ?)",
                 (sent + 5, text, sent, key))


def test_chat_time_against_its_notification(conn):
    conn.execute("INSERT INTO notification_events (timestamp, app_name, content_preview)"
                 " VALUES (1000.0, 'com.tinyspeck.slackmacgap',"
                 " 'LTI: Dan: are we still on for lunch')")
    _chat(conn, 1000.0 - 30, "are we still on for lunch today", "slack|a|b|970|x")
    assert fidelity.chat_time_problems(conn, 0, 100000) == []
    conn.execute("DELETE FROM chat_messages")
    _chat(conn, 1000.0 + 12 * 3600, "are we still on for lunch today", "slack|a|b|44200|x")
    got = fidelity.chat_time_problems(conn, 0, 100000)
    assert len(got) == 1 and got[0]["kind"] == "chat time"
    conn.execute("UPDATE chat_messages SET key = 'whatsapp|ABC'")   # exact store time
    assert fidelity.chat_time_problems(conn, 0, 100000) == []
