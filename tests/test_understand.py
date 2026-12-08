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

    def json(self, prompt, schema, schema_name, images=()):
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
        u.step(T0 + 1000)                                # session closed, run not ready
        assert [c[0] for c in model.calls] == ["day_rows"]   # rows don't wait for notes
        u.step(T0 + 1100)                                # run waited 600 s: note, then label
        assert [c[0] for c in model.calls] == ["day_rows", "screen_note", "session_label"]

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


def keys(conn, end):
    return [(t.key, round(t.active_s)) for t in day.build_threads(conn, T0 - 3600, end)]


class TestDay:
    def test_same_person_hours_apart_is_one_thread_two_people_are_two(self, conn):
        window(conn, T0, "Messages", 120, title="Sourabh Daroji")
        window(conn, T0 + 120, "Messages", 120, title="Rahul Vasanth")
        window(conn, T0 + 4 * 3600, "Messages", 120, title="Sourabh Daroji")
        assert keys(conn, T0 + 5 * 3600) == [("chat:Sourabh", 240), ("chat:Rahul Vasanth", 120)]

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
            def json(self, prompt, schema, schema_name, images=()):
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
        frame(conn, T0 + 302, "Messages")       # taken as you switched away
        by_key = {t.key: t for t in day.build_threads(conn, T0 - 60, T0 + 400)}
        assert day._frame(conn, [by_key["work:snoopy"]])[0] == T0 + 100
        assert day._frame(conn, [by_key["chat:Sourabh"]])[0] == T0 + 302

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
        p = OpenAIProvider(api_key="k", model="gpt-6-luna")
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
