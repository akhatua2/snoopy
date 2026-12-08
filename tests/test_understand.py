"""Screen understanding: notes from frame runs, session labels, the Today timeline, cost."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3

import pytest

from snoopy import journal
from snoopy.db import Database
from snoopy.understand import day, notes, worker
from snoopy.understand.provider import ModelError, OpenAIProvider, Usage, cost

T0 = dt.datetime(2026, 12, 1, 9, 0).timestamp()


class FakeModel:
    name = "fake"

    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, int]] = []
        self.fail = fail
        self.last_usage = Usage(100, 10)

    def json(self, prompt, schema, schema_name, images=(), **_kw):
        self.calls.append((schema_name, len(images)))
        if self.fail:
            raise ModelError("HTTP 401: bad key")
        if schema_name == "day_rows":
            listing = prompt[prompt.index("Threads:\n"):]
            n = len(re.findall(r"^\d+\. ", listing, re.M))
            if "R1." in prompt:  # add everything new to the first row
                return {"rows": [{"row": "R1", "headline": "Worked on more",
                                  "threads": list(range(1, n + 1)), "merge": []}]}
            return {"rows": [{"row": "new", "headline": "Worked on it",
                              "threads": list(range(1, n + 1)), "merge": []}]}
        if schema_name == "screen_note":
            return {"did": f"note {len(self.calls)}", "entities": ["snoopy"], "kind": "coding"}
        return {"title": f"label {len(self.calls)}", "summary": "s", "category": "coding",
                "project": "Snoopy", "outcome": "fixed it"}


@pytest.fixture(autouse=True)
def people(tmp_path, monkeypatch):
    """Never read the real people.json."""
    path = tmp_path / "people.json"
    path.write_text('{"Sourabh Daroji": "Sourabh", "sid_x": "Sid", "ano_y": "Ano"}')
    monkeypatch.setattr(day, "_people_path", lambda: path)


@pytest.fixture
def conn(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = sqlite3.connect(tmp_path / "t.db")
    journal.ensure_schema(c)
    yield c
    c.close()


def frame(conn, ts, app, display=1, title="w"):
    conn.execute("INSERT INTO screen_frames (timestamp, trigger, display_id, app_name, "
                 "window_title, path) VALUES (?, 'check', ?, ?, ?, ?)",
                 (ts, display, app, title, f"/f/{ts}.heic"))


def window(conn, ts, app, dur, title="w"):
    conn.execute("INSERT INTO window_events (timestamp, app_name, window_title, duration_s, "
                 "active_s) VALUES (?, ?, ?, ?, ?)", (ts, app, title, dur, dur))


def load(path):
    return b"jpeg"


# ── runs ────────────────────────────────────────────────────────────────

class TestRuns:
    def test_app_change_closes_the_run(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 30, "Code")
        frame(conn, T0 + 60, "Slack")
        runs = notes.pending_runs(conn, T0 + 61)
        assert [(r.app, len(r.frames), r.ready) for r in runs] == [
            ("Code", 2, True), ("Slack", 1, False)]

    def test_a_long_window_written_in_pieces_is_not_a_switch(self, conn):
        window(conn, T0 - 10, "Code", 120, title="main.py")
        frame(conn, T0, "Code")
        frame(conn, T0 + 60, "Code")
        window(conn, T0 + 110, "Code", 120, title="main.py")   # same window, next piece
        assert not notes.pending_runs(conn, T0 + 120, open_wait_s=600)[0].ready
        window(conn, T0 + 230, "Slack", 30, title="general")   # a real switch
        assert notes.pending_runs(conn, T0 + 240, open_wait_s=600)[0].ready

    def test_open_run_waits_then_is_ready(self, conn):
        frame(conn, T0, "Code")
        assert not notes.pending_runs(conn, T0 + 60, open_wait_s=600)[0].ready
        assert notes.pending_runs(conn, T0 + 600, open_wait_s=600)[0].ready

    def test_switching_away_makes_it_ready(self, conn):
        frame(conn, T0, "Code")
        window(conn, T0 + 20, "Finder", 5)
        assert notes.pending_runs(conn, T0 + 30)[0].ready

    def test_full_runs_split(self, conn):
        for i in range(10):
            frame(conn, T0 + i * 15, "Code")
        runs = notes.pending_runs(conn, T0 + 150, max_frames=8)
        assert [(len(r.frames), r.ready) for r in runs] == [(8, True), (2, False)]

    def test_long_gap_is_a_new_visit(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + journal.SESSION_GAP_S + 1, "Code")
        assert len(notes.pending_runs(conn, T0 + 400)) == 2

    def test_displays_are_separate(self, conn):
        frame(conn, T0, "Code", display=1)
        frame(conn, T0 + 5, "Code", display=2)
        assert len(notes.pending_runs(conn, T0 + 10)) == 2

    def test_span_starts_after_the_previous_run(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 20, "Slack")
        slack = notes.pending_runs(conn, T0 + 30)[1]
        assert slack.start == T0


# ── notes ───────────────────────────────────────────────────────────────

class TestNotes:
    def test_note_marks_frames(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 30, "Code")
        frame(conn, T0 + 60, "Slack")
        model = FakeModel()
        run = notes.pending_runs(conn, T0 + 61)[0]
        nid = notes.note_run(conn, model, run, load_image=load)
        assert model.calls == [("screen_note", 2)]
        assert conn.execute("SELECT app_name, did, kind FROM screen_notes").fetchall() == [
            ("Code", "note 1", "coding")]
        assert conn.execute("SELECT COUNT(*) FROM screen_frames WHERE note_id = ?",
                            (nid,)).fetchone()[0] == 2
        # Read once: only the Slack frame is left.
        assert [r.app for r in notes.pending_runs(conn, T0 + 61)] == ["Slack"]

    def test_write_notes_skips_open_runs(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 60, "Slack")
        model = FakeModel()
        notes.write_notes(conn, model, T0 + 61, load_image=load)
        assert len(model.calls) == 1

    def test_failed_call_leaves_frames(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 60, "Slack")
        run = notes.pending_runs(conn, T0 + 61)[0]
        with pytest.raises(ModelError):
            notes.note_run(conn, FakeModel(fail=True), run, load_image=load)
        assert len(notes.pending_runs(conn, T0 + 61)) == 2

    def test_unreadable_frames_are_skipped(self, conn):
        frame(conn, T0, "Code")

        def missing(path):
            raise OSError("gone")

        run = notes.pending_runs(conn, T0 + 700)[0]
        model = FakeModel()
        assert notes.note_run(conn, model, run, load_image=missing) is None
        assert model.calls == []
        assert notes.pending_runs(conn, T0 + 700) == []

    def test_notes_reach_the_session_brief(self, conn):
        frame(conn, T0, "Code")
        frame(conn, T0 + 60, "Slack")
        notes.note_run(conn, FakeModel(), notes.pending_runs(conn, T0 + 61)[0], load_image=load)
        brief = journal.build_brief(conn, journal.Session(T0, T0 + 600, 600))
        assert "SCREEN NOTES" in brief and "Code: note 1" in brief

    def test_a_browser_note_isnt_told_about_older_claude_prompts(self, conn):
        """A prompt typed ten minutes before belongs to another window: a
        coding app's note may use it, a Hulu tab's note may not."""
        conn.execute("INSERT INTO claude_events (timestamp, session_id, message_type,"
                     " content_preview) VALUES (?, 's', 'user', 'refactor the parser')",
                     (T0 - 600,))
        frame(conn, T0, "Google Chrome")
        frame(conn, T0 + 120, "Code")
        chrome, code = notes.pending_runs(conn, T0 + 700)
        assert "refactor the parser" not in notes.run_brief(conn, chrome)
        assert "refactor the parser" in notes.run_brief(conn, code)


# ── sessions ────────────────────────────────────────────────────────────

class TestSessions:
    def test_closed_labelled_once_open_relabelled_on_schedule(self, conn):
        window(conn, T0, "Code", 600)                    # closed session
        window(conn, T0 + 1800, "Code", 300)             # the one you're in
        model = FakeModel()
        u = worker.Understander(conn, model)
        now = T0 + 2100
        assert u.step(now)["labels"] == 3                # 2 sessions + the day's rows
        assert u.step(now + 90)["labels"] == 0           # cached / too soon
        window(conn, now, "Code", 120, title="more")     # the open one grows
        assert u.step(now + 300)["labels"] == 0          # under SESSION_RELABEL_S
        assert u.step(now + 600)["labels"] == 2          # its label, then the rows
        rows = conn.execute("SELECT start_ts, outcome FROM activity_sessions "
                            "ORDER BY start_ts").fetchall()
        assert rows == [(T0, "fixed it"), (T0 + 1800, "fixed it")]  # replaced, not added

    def test_waits_for_frames_to_be_read(self, conn):
        window(conn, T0, "Code", 600)
        frame(conn, T0 + 500, "Code")                    # a run still open
        model = FakeModel()
        u = worker.Understander(conn, model, load_image=load)
        older = ("slice_items", "probe", "day_story")    # the 5-minute slices, tested apart
        u.step(T0 + 1000)                                # session closed, run not ready
        assert [c[0] for c in model.calls if c[0] not in older] == ["day_rows"]
        u.step(T0 + 1100)                                # run waited 600 s: note, then label
        assert [c[0] for c in model.calls if c[0] not in older] == [
            "day_rows", "screen_note", "session_label"]

    def test_failure_backs_off(self, conn):
        window(conn, T0, "Code", 600)
        model = FakeModel(fail=True)
        u = worker.Understander(conn, model)
        u.step(T0 + 3600)
        n = len(model.calls)
        u.step(T0 + 3690)
        assert len(model.calls) == n                     # paused
        u.step(T0 + 3600 + worker._BACKOFF_S)
        assert len(model.calls) > n

    def test_blocks_merge_same_project(self):
        def s(start, project):
            x = journal.Session(start, start + 600, 600)
            x.project = project
            return x
        b = journal.blocks([s(0, "Snoopy"), s(700, "snoopy"), s(1400, "HumanLM"), s(2100, "")])
        assert [(x.project, len(x.sessions), x.active_s) for x in b] == [
            ("Snoopy", 2, 1200), ("HumanLM", 1, 600), ("", 1, 600)]


# ── the Today timeline ──────────────────────────────────────────────────

def sent(conn, ts, contact, text="hi"):
    conn.execute("INSERT INTO message_events (timestamp, contact, is_from_me, content_preview, "
                 "service, chat_name) VALUES (?, ?, 1, ?, 'iMessage', ?)",
                 (ts, contact, text, contact))


def mail(conn, ts, sender, subject):
    conn.execute("INSERT INTO mail_events (timestamp, mailbox, message_id, sender, subject, "
                 "is_from_me) VALUES (?, 'INBOX', ?, ?, ?, 0)", (ts, int(ts), sender, subject))


def keys(conn, end):
    return [(t.key, round(t.active_s)) for t in day.build_threads(conn, T0 - 3600, end)]


class TestDay:
    def test_same_person_later_is_a_new_sitting_two_people_are_two(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 120, "Messages", 120, title="Rahul Vasanth")
        window(conn, T0 + 600, "Messages", 120, title="Sourabh Daroji")   # same sitting
        window(conn, T0 + 4 * 3600, "Messages", 120, title="Sourabh Daroji")
        assert keys(conn, T0 + 5 * 3600) == [
            ("chat:Sourabh", 240), ("chat:Rahul Vasanth", 120), ("chat:Sourabh@13:00", 120)]

    def test_a_dm_with_a_group_member_right_after_the_group_is_one_thread(self, conn):
        for i, who in enumerate(["Sourabh Daroji", "+16282907316"]):
            conn.execute("INSERT INTO message_events (timestamp, contact, chat_name, "
                         "is_from_me, content_preview) VALUES (?, ?, 'Big Models', 0, 'hm')",
                         (T0 + i, who))
        window(conn, T0, "Messages", 300, title="Big Models")
        window(conn, T0 + 400, "Messages", 300, title="Sourabh Daroji")
        window(conn, T0 + 3 * 3600, "Messages", 300, title="Sourabh Daroji")  # hours later
        threads = day.build_threads(conn, T0 - 60, T0 + 4 * 3600)
        assert [(t.key, t.also) for t in threads] == [
            ("chat:Big Models", ["Sourabh"]), ("chat:Sourabh@12:00", [])]

    def test_a_dm_merged_into_its_group_keeps_its_stored_row(self, conn):
        conn.execute("INSERT INTO message_events (timestamp, contact, chat_name, is_from_me, "
                     "content_preview) VALUES (?, 'Sourabh Daroji', 'Big Models', 0, 'hm')",
                     (T0,))
        window(conn, T0 + 400, "Messages", 300, title="Sourabh Daroji")
        day.ensure_schema(conn)
        conn.execute("INSERT INTO day_rows (day, position, headline, threads, apps, start_ts) "
                     "VALUES (?, 0, 'Texted Sourabh', '[\"chat:Sourabh\"]', '[]', ?)",
                     (dt.date.fromtimestamp(T0).isoformat(), T0))
        window(conn, T0, "Messages", 300, title="Big Models")   # the group shows up later
        (row,) = day.rows_for(conn, dt.date.fromtimestamp(T0), T0 + 900)
        assert round(sum(row.minutes)) == 10          # still found, under the group

    def test_brief_pages_on_one_site_bundle_but_a_real_page_keeps_its_key(self, conn):
        window(conn, T0, "Google Chrome", 120, title="PR 1")
        for i in range(3):
            conn.execute("INSERT INTO browser_events (timestamp, url, title, browser, "
                         "visit_duration_s) VALUES (?, ?, ?, 'chrome', 5)",
                         (T0 + 3 * 3600 + 10 * i, f"https://github.com/p{i}", f"P{i}"))
        conn.execute("INSERT INTO browser_events (timestamp, url, title, browser, "
                     "visit_duration_s) VALUES (?, 'https://github.com/pr1', 'PR 1', "
                     "'chrome', 1)", (T0 - 5,))
        assert [k for k, _s in keys(conn, T0 + 4 * 3600)] == ["web:PR 1"]  # bundle too brief

    def test_a_localhost_side_trip_with_mail_doesnt_crash(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        conn.execute("INSERT INTO browser_events (timestamp, url, title, browser, "
                     "visit_duration_s) VALUES (?, 'http://localhost:3000/', 'App', 'chrome', 5)",
                     (T0 + 130,))
        mail(conn, T0 + 135, "noreply@example.com", "Your receipt")
        window(conn, T0 + 150, "Messages", 120, title="Sourabh Daroji")
        assert keys(conn, T0 + 400)[0][0] == "chat:Sourabh"

    def test_an_email_handle_isnt_mistaken_for_a_sitting(self, conn):
        window(conn, T0, "Messages", 60, title="foo@icloud.com")
        window(conn, T0 + 4 * 3600, "Messages", 60, title="foo@icloud.com")
        assert [k for k, _s in keys(conn, T0 + 5 * 3600)] == ["chat:foo@icloud.com"]

    def test_a_whatsapp_window_is_cut_where_the_chat_changed(self, conn):
        for ts, chat in ((T0, "Mango"), (T0 + 90, "Ayush, Nirvan & Shreyans")):
            conn.execute("INSERT INTO whatsapp_events (timestamp, chat_name, messages) "
                         "VALUES (?, ?, '[]')", (ts, chat))
        window(conn, T0, "WhatsApp", 120)
        assert keys(conn, T0 + 200) == [("chat:Mango", 90)]   # the 30 s after is too brief

    def test_watching_counts_time_in_front_not_keystrokes(self, conn):
        conn.execute("INSERT INTO window_events (timestamp, app_name, window_title, duration_s, "
                     "active_s) VALUES (?, 'Google Chrome', ?, 3000, 0)",
                     (T0, "\u2068The Iron Throne\u2069 \u2022 HBO\xa0Max"))
        (t,) = day.build_threads(conn, T0 - 60, T0 + 4000)
        assert (t.kind, t.name, round(t.active_s)) == ("watching", "The Iron Throne", 3000)

    def test_passing_through_a_chat_app_isnt_chatting(self, conn):
        window(conn, T0, "Messages", 120, title="Mangs")
        window(conn, T0 + 4 * 3600, "Messages", 6, title="Mangs")    # opened, moved on
        (t,) = day.build_threads(conn, T0 - 60, T0 + 5 * 3600)
        assert (t.key, round(t.active_s)) == ("chat:Mangs", 120)
        assert sum(t.minutes[12:]) == 0

    def test_two_short_catch_ups_with_one_person_stay_one_thread(self, conn):
        window(conn, T0, "Messages", 60, title="Mangs")
        window(conn, T0 + 4 * 3600, "Messages", 60, title="Mangs")
        assert keys(conn, T0 + 5 * 3600) == [("chat:Mangs", 120)]

    def test_an_errand_between_their_message_and_your_reply_joins_the_chat(self, conn):
        # "can you try these" by email, five event pages the window log
        # missed, then "Done": one thread with Rahul, the pages and the mail.
        conn.execute("INSERT INTO message_events (timestamp, contact, chat_name, is_from_me, "
                     "content_preview) VALUES (?, ?, ?, 0, 'sent you 5 more')",
                     (T0, "Rahul Vasanth", "Rahul Vasanth"))
        window(conn, T0, "Messages", 5, title="Rahul Vasanth")
        mail(conn, T0 + 2, "Rahul Vasanth <r@x.com>", "can you try these")
        for i, page in enumerate(["Yacht Party · Luma", "Agent Gala · Luma", "Dinner · Luma"]):
            conn.execute("INSERT INTO browser_events (timestamp, url, title, browser, "
                         "visit_duration_s) VALUES (?, ?, ?, 'chrome', 5)",
                         (T0 + 30 + 10 * i, f"https://luma.com/e{i}", page))
        mail(conn, T0 + 50, "x@calendar.luma-mail.com", "Registration pending approval")
        sent(conn, T0 + 120, "Rahul Vasanth", "Done")
        (t,) = day.build_threads(conn, T0 - 60, T0 + 300)
        assert t.key == "chat:Rahul Vasanth"
        assert any(x.startswith("side trip: luma.com (Yacht Party") for x in t.evidence)
        assert "email from Rahul Vasanth: can you try these" in t.evidence
        assert any("Registration pending approval" in x for x in t.evidence)

    def test_a_short_search_mid_chat_joins_the_chat_an_interruption_does_not(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 120, "Google Chrome", 60, title="dunesday - Google Search")
        window(conn, T0 + 180, "Slack", 60, title="Daniel Fried (DM) - LTI - Slack")
        window(conn, T0 + 240, "Messages", 120, title="Sourabh Daroji")
        threads = day.build_threads(conn, T0 - 60, T0 + 400)
        assert [t.key for t in threads] == ["chat:Sourabh", "chat:Daniel Fried"]
        assert "side trip: dunesday - Google Search (1 min)" in threads[0].evidence

    def test_a_long_side_trip_is_its_own_thread(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 120, "Google Chrome", 400, title="A paper")
        window(conn, T0 + 520, "Messages", 120, title="Sourabh Daroji")
        assert keys(conn, T0 + 700) == [("chat:Sourabh", 240), ("web:A paper", 400)]

    def test_texting_from_the_phone_counts(self, conn):
        sent(conn, T0 + 3600, "Sourabh Daroji")
        sent(conn, T0 + 3660, "Sourabh Daroji")
        sent(conn, T0 + 3700, "48073(smsft)")                 # automated: ignored
        (t,) = day.build_threads(conn, T0, T0 + 7200)
        assert (t.key, t.sent) == ("chat:Sourabh", 2)
        assert t.minutes[10] == 1.0                           # a faint dash for 10 am

    def test_instagram_chat_is_named_by_everyone_in_it(self, conn):
        page = json.dumps([{"text": "Conversation information"},
                           {"text": "Open the profile page of ano_y"},
                           {"text": "Open the profile page of sid_x"}, {"text": "lol same"}])
        conn.execute("INSERT INTO page_content_events (timestamp, url, domain, title, content) "
                     "VALUES (?, 'https://www.instagram.com/direct/t/123/', 'www.instagram.com', "
                     "'Instagram • Messages', ?)", (T0 + 10, page))
        window(conn, T0, "Google Chrome", 120, title="Instagram • Messages")
        (t,) = day.build_threads(conn, T0 - 60, T0 + 200)
        assert (t.key, dict(t.apps).keys()) == ("chat:Ano and Sid", {"Instagram"})
        assert "in the chat: lol same" in t.evidence

    def test_rows_are_written_once_and_read_live(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        model = FakeModel()
        assert day.label_rows(conn, model, T0 - 3600, T0 + 200) == 1
        assert day.label_rows(conn, model, T0 - 3600, T0 + 200) == 0       # unchanged
        window(conn, T0 + 300, "Messages", 60, title="Sourabh Daroji")
        assert day.label_rows(conn, model, T0 - 3600, T0 + 400) == 0       # too soon, no new thread
        window(conn, T0 + 400, "Slack", 60, title="Daniel Fried (DM) - LTI - Slack")
        assert day.label_rows(conn, model, T0 - 3600, T0 + 500) == 1       # a new thread
        (row,) = day.today_rows(conn, T0 + 500)
        assert row.headline == "Worked on more" and row.apps == ["Messages", "Slack"]
        assert row.minutes[9] == pytest.approx(4.0)

    def test_settled_rows_are_frozen_and_left_out_threads_stay_out(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 120, "Mail", 60, title="Inbox")

        class Picky(FakeModel):
            def json(self, prompt, schema, schema_name, images=(), **_kw):
                self.calls.append(prompt)
                if "R1." not in prompt:      # first pass: Sourabh only, Mail left out
                    return {"rows": [{"row": "new", "headline": "Texted Sourabh about x",
                                      "threads": [1], "merge": []}]}
                return {"rows": [{"row": "R1", "headline": "Reworded!", "threads": [], "merge": []},
                                 {"row": "new", "headline": "Read the doc", "threads": [1],
                                  "merge": []}]}

        model = Picky()
        day.label_rows(conn, model, T0 - 3600, T0 + 200)
        window(conn, T0 + 4000, "Google Chrome", 400, title="The doc")
        assert day.label_rows(conn, model, T0 - 3600, T0 + 4500) == 1   # a new thread
        prompt = model.calls[-1]
        assert "R1. Texted Sourabh about x  (settled)" in prompt
        assert "Inbox" not in prompt.split("Threads:")[-1]              # left out, unchanged
        heads = [r.headline for r in day.today_rows(conn, T0 + 4500)]
        assert heads == ["Texted Sourabh about x", "Read the doc"]   # rewording refused

    def test_a_row_only_shows_screenshots_of_its_own_app(self, conn):
        window(conn, T0, "Claude", 300, title="Claude")
        window(conn, T0 + 300, "Messages", 60, title="Sourabh Daroji")
        conn.execute("INSERT INTO claude_events (timestamp, session_id, message_type, cwd) "
                     "VALUES (?, 's', 'user', '/x/snoopy')", (T0 + 10,))
        frame(conn, T0 + 100, "Claude")
        frame(conn, T0 + 302, "Messages", title="Sourabh Daroji")  # as you switched away
        by_key = {t.key: t for t in day.build_threads(conn, T0 - 60, T0 + 400)}
        assert day._frame(conn, [by_key["work:snoopy"]])[0] == T0 + 100
        assert day._frame(conn, [by_key["chat:Sourabh"]])[0] == T0 + 302

    def test_past_days_are_backfilled_once_newest_first(self, conn):
        window(conn, T0 - 2 * 86400, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 - 3 * 86400, "Messages", 120, title="Rahul Vasanth")
        model = FakeModel()
        assert day.backfill(conn, model, T0) == 1
        two_ago = (dt.date.fromtimestamp(T0) - dt.timedelta(2)).isoformat()
        assert day.days_with_rows(conn) == [two_ago]
        assert day.backfill(conn, model, T0) == 1           # then the day before
        assert day.backfill(conn, model, T0) == 0           # nothing left
        (row,) = day.rows_for(conn, dt.date.fromtimestamp(T0 - 3 * 86400), T0)
        assert row.threads == ["chat:Rahul Vasanth"]

    def test_a_shown_screenshot_outlives_pruning(self, conn, tmp_path, monkeypatch):
        import AppKit
        monkeypatch.setattr(day.config, "DATA_DIR", tmp_path)
        img = AppKit.NSImage.alloc().initWithSize_((64, 40))
        img.lockFocus()
        AppKit.NSColor.redColor().set()
        AppKit.NSRectFill(((0, 0), (64, 40)))
        img.unlockFocus()
        png = tmp_path / "f.png"
        AppKit.NSBitmapImageRep.imageRepWithData_(img.TIFFRepresentation()) \
            .representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, None) \
            .writeToFile_atomically_(str(png), True)
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        conn.execute("INSERT INTO screen_frames (id, timestamp, trigger, display_id, app_name, "
                     "path) VALUES (7, ?, 'check', 1, 'Messages', ?)", (T0 + 10, str(png)))
        day.ensure_schema(conn)
        conn.execute("INSERT INTO day_rows (day, position, headline, threads, apps, start_ts) "
                     "VALUES (?, 0, 'Texted', '[\"chat:Sourabh\"]', '[]', ?)",
                     (dt.date.fromtimestamp(T0).isoformat(), T0))
        rows = day.today_rows(conn, T0 + 200)
        assert rows[0].frame == str(png)
        assert day.keep_thumbs(conn, rows) == 1 and day.thumb_path(7).exists()
        conn.execute("UPDATE screen_frames SET path = NULL WHERE id = 7")   # pruned
        assert day.today_rows(conn, T0 + 200)[0].frame == str(day.thumb_path(7))

    def test_unsaved_numbers_are_never_shown(self, conn):
        window(conn, T0, "Messages", 120, title="+971 56 534 6211")
        (t,) = day.build_threads(conn, T0 - 60, T0 + 200)
        assert t.name == "unsaved contact …6211" and "534" not in t.key

    def test_rows_can_be_merged(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 3000, "Messages", 120, title="Rahul Vasanth")
        model = FakeModel()
        model.json = lambda *a, **k: {"rows": [
            {"row": "new", "headline": "A", "threads": [1], "merge": []},
            {"row": "new", "headline": "B", "threads": [2], "merge": []}]}
        day.label_rows(conn, model, T0 - 3600, T0 + 3200)
        window(conn, T0 + 3300, "Messages", 60, title="Rahul Vasanth")
        model.json = lambda *a, **k: {"rows": [
            {"row": "R2", "headline": "Texted Sourabh and Rahul", "threads": [], "merge": ["R1"]}]}
        day.label_rows(conn, model, T0 - 3600, T0 + 3300 + day.ROWS_RELABEL_S)
        (row,) = day.today_rows(conn, T0 + 3300 + day.ROWS_RELABEL_S)
        assert (row.headline, sorted(row.threads)) == ("Texted Sourabh and Rahul",
                                                       ["chat:Rahul Vasanth", "chat:Sourabh"])


# ── cost ────────────────────────────────────────────────────────────────

class TestCost:
    def test_prices(self):
        assert cost("gpt-6-luna", "default", 1_000_000, 1_000_000) == pytest.approx(0.60)
        assert cost("gpt-6-luna", "flex", 1_000_000, 1_000_000) == pytest.approx(0.30)
        assert cost("unknown", "default", 10, 10) == 0

    def test_provider_records_calls(self, conn, monkeypatch):
        p = OpenAIProvider(api_key="k", model="gpt-6-luna", tier="flex")
        p.on_call = worker.recorder(conn, p.model)
        replies = [ModelError("HTTP 429: flex busy"),
                   {"service_tier": "default", "usage": {"input_tokens": 1000,
                                                         "output_tokens": 100},
                    "output": [{"type": "message", "content": [
                        {"type": "output_text", "text": '{"a": 1}'}]}]}]

        def post(body):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        monkeypatch.setattr(p, "_post", post)
        assert p.json("hi", {}, "screen_note") == {"a": 1}
        p.on_call = worker.recorder(conn, p.model)
        monkeypatch.setattr(p, "_post", lambda body: (_ for _ in ()).throw(
            ModelError("HTTP 401: no")))
        with pytest.raises(ModelError):
            p.json("hi", {}, "session_label")
        rows = worker.spend(conn, 0)
        assert [(r[0], r[1], r[2]) for r in rows] == [("screen_note", 1, 0),
                                                      ("session_label", 1, 1)]
        assert rows[0][5] == pytest.approx((1000 * 0.10 + 100 * 0.50) / 1e6)


# ── playing in the background ───────────────────────────────────────────

def playing(conn, ts, dur, title, url="https://www.hulu.com/watch/abc"):
    conn.execute("INSERT INTO playing_events (timestamp, app_name, bundle_id, window_title, "
                 "url, duration_s) VALUES (?, 'Google Chrome', 'com.google.Chrome', ?, ?, ?)",
                 (ts, title, url, dur))


def page(conn, ts, url, title, texts):
    conn.execute("INSERT INTO page_content_events (timestamp, url, domain, title, content) "
                 "VALUES (?, ?, 'www.hulu.com', ?, ?)",
                 (ts, url, title, json.dumps([{"text": t, "type": "text"} for t in texts])))


def test_a_movie_behind_your_work_is_its_own_watching_thread(conn):
    conn.execute("INSERT INTO claude_events (timestamp, session_id, message_type, cwd, "
                 "content_preview) VALUES (?, 's1', 'user', '/Users/x/snoopy', 'fix it')",
                 (T0 + 10,))
    window(conn, T0, "Claude", 3600, title="Claude")
    page(conn, T0 + 60, "https://www.hulu.com/watch/abc", "Hulu | Watch",
         ["Hulu", "Percy Jackson and the Olympians", "S3 E2", "-", "An Old Dead Friend"])
    for i in range(20):  # 40 minutes, written in 2-minute pieces
        playing(conn, T0 + 600 + 120 * i, 120, "Hulu | Watch")
    threads = {t.key: t for t in day.build_threads(conn, T0 - 60, T0 + 4000)}
    watch = threads["web:Hulu | Watch"]
    assert (watch.kind, round(watch.active_s)) == ("watching", 2400)
    assert any("40 of 40 min with another window in front" in x for x in watch.evidence)
    assert round(threads["work:snoopy"].active_s) == 3600  # the work keeps its time


def test_a_movie_in_front_counts_once(conn):
    window(conn, T0, "Google Chrome", 1200, title="Hulu | Watch")
    page(conn, T0 + 5, "https://www.hulu.com/watch/abc", "Hulu | Watch",
         ["Percy Jackson and the Olympians", "S3 E2"])
    for i in range(10):
        playing(conn, T0 + 120 * i, 120, "Hulu | Watch")
    (t,) = day.build_threads(conn, T0 - 60, T0 + 1300)
    assert (t.key, t.name, round(t.active_s)) == \
        ("web:Hulu | Watch", "Percy Jackson and the Olympians S3 E2", 1200)
    assert not any("in front" in x for x in t.evidence)


def test_watch_names_come_from_the_title_when_it_says():
    logs = type("L", (), {"pages": [], "title_domain": {}})()
    assert day._watch_name(logs, "Lo-fi beats to study to - YouTube", "", 0) == \
        "Lo-fi beats to study to"
    assert day._watch_name(logs, "Watch Drishyam 2 (Hindi) | Prime Video", "", 0) == \
        "Watch Drishyam 2 (Hindi)"
    assert day._watch_name(logs, "Hulu | Watch", "https://www.hulu.com/watch/x", 0) == \
        "Hulu | Watch"  # nothing better to go on


def test_background_playing_doesnt_take_now(conn):
    window(conn, T0, "Claude", 1800, title="Claude")
    for i in range(15):
        playing(conn, T0 + 120 * i, 120, "Hulu | Watch")
    eps = day.build_episodes(conn, T0 - 60, T0 + 1900)
    (w,) = [e for e in eps if e.kind == "watching"]
    assert w.behind_s == pytest.approx(w.active_s)


def test_a_show_in_front_is_named_from_its_page(conn):
    window(conn, T0, "Google Chrome", 600, title="Hulu | Watch")
    page(conn, T0 + 5, "https://www.hulu.com/watch/abc", "Hulu | Watch",
         ["Percy Jackson and the Olympians", "S3 E2"])
    (t,) = day.build_threads(conn, T0 - 60, T0 + 700)
    assert (t.kind, t.name) == ("watching", "Percy Jackson and the Olympians S3 E2")


def test_glances_dont_move_a_row_to_later(conn):
    day.ensure_schema(conn)
    window(conn, T0, "Mail", 300, title="Inbox")              # a real stay
    for h in (2, 4, 6):
        window(conn, T0 + h * 3600, "Mail", 6, title="Inbox")  # quick checks
    conn.execute("INSERT INTO day_rows (day, position, headline, threads, apps, start_ts) "
                 "VALUES (?, 0, 'Mail', ?, '[]', ?)",
                 (dt.date.fromtimestamp(T0).isoformat(),
                  json.dumps([k for k, _s in keys(conn, T0 + 7 * 3600)]), T0))
    (row,) = day.rows_for(conn, dt.date.fromtimestamp(T0), T0 + 7 * 3600)
    assert row.last_on == pytest.approx(T0 + 300, abs=5)


def test_checking_mail_every_hour_isnt_one_all_day_thread(conn):
    window(conn, T0, "Mail", 300, title="Inbox")              # a real visit
    for i in range(1, 6):
        window(conn, T0 + i * 45 * 60, "Mail", 6, title="Inbox")  # quick checks
    assert [(k, round(s)) for k, s in keys(conn, T0 + 5 * 3600)] == [("app:Mail", 300)]


def test_the_claude_window_says_which_session_is_open(conn):
    for sid, title, cwd, ts in [("a", "Fix the parser", "/Users/x/ledger", T0 - 50),
                                ("b", "Plan the panel", "/Users/x/snoopy", T0 - 40)]:
        conn.execute("INSERT INTO claude_sessions (session_id, title, cwd, last_ts) "
                     "VALUES (?, ?, ?, ?)", (sid, title, cwd, ts))
    # The latest prompt was in the ledger session, but the panel one is in front.
    conn.execute("INSERT INTO claude_events (timestamp, session_id, message_type, cwd, "
                 "content_preview) VALUES (?, 'a', 'user', '/Users/x/ledger', 'go')", (T0 - 30,))
    window(conn, T0, "Claude", 600, title="Plan the panel - Claude Code")
    assert [k for k, _s in keys(conn, T0 + 700)] == ["work:snoopy"]
