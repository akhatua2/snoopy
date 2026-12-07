"""Tests for the activity journal — sessionizing, briefs, and label caching."""

import json
import sqlite3

import pytest

from snoopy import journal
from snoopy.db import Database


@pytest.fixture
def conn(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    d.close()
    c = sqlite3.connect(str(tmp_path / "test.db"))
    yield c
    c.close()


def _window(conn, ts, app, title, dur, active=None, kb=0.0, mouse=0.0):
    conn.execute(
        """INSERT INTO window_events (timestamp, app_name, window_title, duration_s,
               keyboard_idle_s, mouse_idle_s, active_s)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (ts, app, title, dur, kb, mouse, active),
    )


class TestEffectiveActive:
    def test_prefers_active_s(self):
        assert journal._effective_active(600, 0, 0, 120) == 120

    def test_legacy_row_subtracts_idle_tail(self):
        # 3h in Mail, keyboard idle for 2h50m but mouse just moved: min idle is 0
        assert journal._effective_active(10800, 10200, 0, None) == 10800
        # both idle for 50 minutes at departure: that tail is removed
        assert journal._effective_active(3600, 3000, 3000, None) == 600

    def test_short_idle_kept(self):
        assert journal._effective_active(300, 60, 60, None) == 300


class TestBuildSessions:
    def test_gap_splits_sessions(self, conn):
        _window(conn, 1000, "Code", "a.py", 300, active=300)
        _window(conn, 1300, "Google Chrome", "docs", 200, active=200)
        _window(conn, 1500 + journal.SESSION_GAP_S + 1, "Code", "b.py", 200, active=200)
        sessions = journal.build_sessions(conn, 0, 10**6)
        assert [round(s.active_s) for s in sessions] == [500, 200]

    def test_long_stretch_capped(self, conn):
        for i in range(12):  # 12 contiguous 5-minute windows = 60 min
            _window(conn, 1000 + i * 300, "Code", f"f{i}.py", 300, active=300)
        sessions = journal.build_sessions(conn, 0, 10**6)
        assert len(sessions) == 2
        assert all(s.end - s.start <= journal.SESSION_MAX_S for s in sessions)

    def test_lock_screen_and_tiny_sessions_dropped(self, conn):
        _window(conn, 1000, "loginwindow", "", 5000, active=5000)
        _window(conn, 9000, "Code", "x.py", 30, active=30)  # below minimum
        assert journal.build_sessions(conn, 0, 10**6) == []


class TestBrief:
    def test_page_snapshots_merged_and_ui_noise_dropped(self, conn):
        _window(conn, 1000, "Google Chrome", "Paper feedback - Google Docs", 300, active=300)
        def snap(comment):
            return json.dumps([
                {"type": "text", "text": "Font size list. 16 selected. (irrelevant chrome)"},
                {"type": "text", "text": comment},
            ])

        for ts, comment in ((1010, "Reviewer one says the intro is too long overall"),
                            (1100, "Reviewer two asks which performance metric matters")):
            conn.execute(
                "INSERT INTO page_content_events (timestamp, url, domain, title, content) "
                "VALUES (?, ?, ?, ?, ?)",
                (ts, f"https://docs.google.com/d/1?t={ts}", "docs.google.com",
                 "Paper feedback - Google Docs", snap(comment)),
            )
        s = journal.build_sessions(conn, 0, 10**6)[0]
        brief = journal.build_brief(conn, s)
        assert brief.count("Paper feedback - Google Docs:") == 1
        assert "intro is too long" in brief and "which performance metric" in brief
        assert "Font size list" not in brief

    def test_brief_separates_your_actions_from_others_content(self, conn):
        _window(conn, 1000, "Google Chrome", "r/MachineLearning", 300, active=300)
        conn.execute(
            "INSERT INTO page_content_events (timestamp, url, domain, title, content) "
            "VALUES (?, ?, ?, ?, ?)",
            (1010, "https://reddit.com/r/ml/1", "reddit.com", "r/MachineLearning",
             json.dumps([{"type": "text", "text": "My submission got 5/4/4/4 after rebuttal!"}])),
        )
        conn.execute(
            "INSERT INTO message_events (timestamp, contact, is_from_me, content_preview, "
            "has_attachment, service, chat_name) VALUES (?, ?, ?, ?, 0, 'iMessage', ?)",
            (1020, "+1555", 1, "heading out now", "Sid"),
        )
        s = journal.build_sessions(conn, 0, 10**6)[0]
        brief = journal.build_brief(conn, s)
        did, _, rest = brief.partition("== ON YOUR SCREEN ==")
        assert "heading out now" in did
        assert "5/4/4/4" in rest and "5/4/4/4" not in did

    def test_claude_prompt_strips_harness_blocks(self):
        text = "fix the tests<system-reminder>internal stuff</system-reminder> please"
        assert journal._clean_prompt(text) == "fix the tests please"


class TestLabelCache:
    def test_second_run_uses_cache(self, conn, monkeypatch):
        _window(conn, 1000, "Code", "a.py", 300, active=300)
        calls = []

        def fake_ollama(prompt, schema=None):
            calls.append(prompt)
            return json.dumps({"title": "Editing a.py", "summary": "Edited a.py.",
                               "category": "coding", "project": "demo"})

        monkeypatch.setattr(journal, "_ollama", fake_ollama)
        for _ in range(2):
            sessions = journal.build_sessions(conn, 0, 10**6)
            journal.label_sessions(conn, sessions)
        assert len(calls) == 1
        assert sessions[0].title == "Editing a.py"
