"""Presence: were you at the Mac, and the stretches when you weren't."""

from __future__ import annotations

import datetime as dt
import sqlite3

import pytest

from snoopy.db import Database
from snoopy.understand import presence, slices

NIGHT = dt.datetime(2026, 12, 7, 0, 0).timestamp()
HOME, WORK = (37.3553, -121.9329), (37.4200, -122.0800)


@pytest.fixture
def conn(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = sqlite3.connect(tmp_path / "t.db")
    slices.ensure_schema(c)
    yield c
    c.close()


def win(c, ts, dur, active):
    c.execute("INSERT INTO window_events (timestamp, app_name, window_title, duration_s,"
              " active_s) VALUES (?, 'Chrome', 'w', ?, ?)", (ts, dur, active))


def fix(c, ts, where, town):
    c.execute("INSERT INTO location_events (timestamp, latitude, longitude, accuracy_m,"
              " source, locality) VALUES (?, ?, ?, 35, 't', ?)", (ts, *where, town))


def at(h, m=0):
    return NIGHT + h * 3600 + m * 60


def test_input_and_messages_count_as_there(conn):
    win(conn, at(9), 300, 120)
    assert not presence.measure(conn, at(9)).absent
    conn.execute("INSERT INTO message_events (timestamp, contact, is_from_me, content_preview)"
                 " VALUES (?, 'Mango', 1, 'hi')", (at(10, 1),))
    p = presence.measure(conn, at(10))
    assert p.off_mac and not p.absent   # texting from the phone


def test_a_notification_on_an_idle_screen_is_absent(conn):
    win(conn, at(3, 40), 3600, 0)   # screen on, nobody touching it
    p = presence.measure(conn, at(3, 45))
    assert p.input_s == 0 and p.absent
    assert presence.skip(conn, at(3, 45), p)


def test_a_quiet_slice_in_the_middle_of_work_is_still_read(conn):
    win(conn, at(13, 20), 600, 400)      # busy until 13:30
    win(conn, at(13, 30), 300, 0)        # reading a long reply
    p = presence.measure(conn, at(13, 30))
    assert p.absent and not presence.skip(conn, at(13, 30), p)


def test_prompts_count_even_without_keys(conn):
    conn.execute("INSERT INTO claude_events (timestamp, session_id, message_type)"
                 " VALUES (?, 's', 'user')", (at(17, 11),))
    assert not presence.measure(conn, at(17, 10)).off_mac   # dictated


def test_a_prompt_to_antigravity_counts_like_one_to_claude_code(conn):
    conn.execute("INSERT INTO agent_messages (timestamp, app, chat_id, role, text, key)"
                 " VALUES (?, 'antigravity', 'c', 'user', 'hi', 'k')", (at(17, 11),))
    p = presence.measure(conn, at(17, 10))
    assert p.prompts == 1 and not p.off_mac


def test_stretches_asleep_travelling_away(conn):
    fix(conn, at(1, 45), HOME, "Santa Clara")
    fix(conn, at(8, 28), HOME, "Santa Clara")
    fix(conn, at(9, 56), WORK, "Mountain View")
    fix(conn, at(12, 7), WORK, "Mountain View")
    off = ([at(1, 50) + i * 300 for i in range(int((at(8, 25) - at(1, 50)) / 300))]
           + [at(8, 30) + i * 300 for i in range(18)]          # 8:30–9:59
           + [at(10, 55) + i * 300 for i in range(14)]         # lunch
           + [at(14, 0)])                                     # a pause, dropped
    got = [(s.kind, s.place, s.to) for s in presence.stretches(conn, off)]
    assert got == [("asleep", "Santa Clara", None),
                   ("travelling", "Santa Clara", "Mountain View"),
                   ("away", "Mountain View", None)]


def test_skipped_slices_are_marked_away_without_a_model_call(conn):
    win(conn, at(3, 0), 3 * 3600, 0)
    conn.execute("INSERT INTO notification_events (timestamp, app_name, content_preview)"
                 " VALUES (?, 'Slack', 'snitch: usage report')", (at(5, 1),))
    conn.execute("INSERT INTO slices (start, state) VALUES (?, 'pending')", (at(5),))

    class NoModel:
        def json(self, *a, **k):
            raise AssertionError("no call expected")
    assert slices.read_slice(conn, NoModel(), at(5), at(6), lambda p: b"") == "away"
    state, pres = conn.execute("SELECT state, presence FROM slices").fetchone()
    assert state == "away" and presence.of_json(pres).input_s == 0


def test_a_reply_comes_with_what_it_answers(conn):
    conn.execute("INSERT INTO message_events (timestamp, contact, is_from_me, content_preview,"
                 " chat_name) VALUES (?, '48073', 0, 'Premise Health: visit Dec 8, reply 12', '')",
                 (at(8, 41),))
    conn.execute("INSERT INTO message_events (timestamp, contact, is_from_me, content_preview,"
                 " chat_name) VALUES (?, '48073', 1, '12', '')", (at(8, 57),))
    lines = [t for _, t in slices.timeline(conn, at(8, 55), at(9))]
    assert lines[0].startswith("(earlier in this iMessage chat, 08:41)")
    assert "Premise Health" in lines[0] and lines[1].endswith(": 12")


def test_time_an_email_was_on_screen(conn):
    for ts, dur in ((at(22, 57), 8.0), (at(22, 57) + 8, 4.0), (at(23, 30), 30.0)):
        conn.execute("INSERT INTO window_events (timestamp, app_name, window_title, duration_s,"
                     " active_s) VALUES (?, 'Mail', 'New Time - Raffle — Elise (Inbox)', ?, ?)",
                     (ts, dur, dur))
    assert slices.mail_on_screen(conn, "New Time - Raffle", at(23)) == (12.0, 1)
    assert slices.mail_on_screen(conn, "New Time - Raffle", at(23, 40)) == (42.0, 2)
    assert slices.mail_on_screen(conn, "Never shown", at(23)) is None


def test_items_keep_the_log_lines_they_cite(conn):
    from snoopy.collectors.mail import _is_sent
    assert _is_sent("Outbox") and _is_sent("Sent Items") and not _is_sent("INBOX")
    conn.execute("INSERT INTO message_events (timestamp, contact, is_from_me, content_preview,"
                 " chat_name) VALUES (?, 'Rahul', 1, 'That''s crazy wtf', '')", (at(13, 6),))
    req = slices.build(conn, at(13, 5), [], lambda p: b"")
    raw = {"items": [{"text": "Replied to Rahul", "who": ["Rahul"], "apps": ["Messages"],
                      "attention": "foreground", "minutes": 1, "evidence": ["L1"],
                      "continues": None}]}
    (it,) = slices.parse(at(13, 5), raw, req, [])
    assert it.logs == [[at(13, 6), "iMessage [Rahul] Arpan: That's crazy wtf"]] or \
        it.logs[0][1].endswith("That's crazy wtf")


def test_every_line_lands_under_an_item(monkeypatch):
    from snoopy import journal
    monkeypatch.setattr(journal, "_owner", lambda: "Me")
    lines = {"L1": (1.0, "iMessage [Group] Me: first"),
             "L2": (2.0, "iMessage [Group] Me: second"),
             "L3": (3.0, "iMessage [Group] Bo: reply"),
             "L4": (50.0, "searched: dunesday"),
             "L5": (60.0, "slack chat [Dan (DM)] Dan: free 12/18?"),
             "L6": (0.5, "(earlier in this iMessage chat, 09:00) [Group] Me: old")}
    req = slices.Request("", [], {}, set(lines), lines, 0, len(lines))
    raw = {"items": [{"text": "Chatted with the group", "evidence": ["L1"], "minutes": 2},
                     {"text": "Talked to Dan", "evidence": ["L5"], "minutes": 1}]}
    group, dan = slices.parse(0.0, raw, req, [])
    assert [lg[1] for lg in group.logs] == ["iMessage [Group] Me: first",
                                            "iMessage [Group] Me: second",
                                            "iMessage [Group] Bo: reply"]
    assert [lg[1] for lg in dan.logs] == ["searched: dunesday",
                                          "slack chat [Dan (DM)] Dan: free 12/18?"]


def test_mail_badge_drop_names_the_emails_cleared(conn):
    t = at(8, 25)
    conn.executemany("INSERT INTO dock_events (timestamp, event_type, app_name, badge_value,"
                     " prev_badge_value) VALUES (?, 'badge_change', 'Mail', ?, ?)",
                     [(t - 7200, "", "1"), (t + 10, "3", "4"), (t + 20, "", "3")])
    conn.executemany("INSERT INTO mail_events (timestamp, message_id, sender, subject, mailbox,"
                     " is_from_me, global_message_id) VALUES (?, ?, ?, ?, 'INBOX', 0, ?)",
                     [(t - 3600, 1, "news@x.com", "Weekly news", 1),
                      (t - 1800, 2, "pal@y.com", "Lunch?", 2)])
    conn.executemany("INSERT INTO mail_changes (timestamp, global_message_id, change, mailbox,"
                     " exact) VALUES (?, ?, ?, 'Trash', ?)",
                     [(t + 9000, 1, "deleted", 0), (t + 9000, 2, "deleted", 1)])
    conn.commit()
    lines = [x for _, x in slices._mail_badge(conn, t, t + 300)]
    assert lines[0].startswith("Mail's unread count on the Dock fell from 4 to 0")
    assert "(1): Weekly news" in lines[1] and "Lunch" not in lines[1]


def _chat(c, seen, sent, chat, who, text, mine=0):
    c.execute("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at, from_me,"
              " key) VALUES (?, 'slack', ?, ?, ?, ?, ?, ?)",
              (seen, chat, who, text, sent, mine, f"{chat}|{who}|{sent}|{text}|{seen}"))


def test_day_shifted_copy_and_old_messages(conn):
    t = at(17, 50)
    _chat(conn, t - 20000, t - 86400 + 60, "Dan (DM)", "Me", "pitch", 1)
    _chat(conn, t + 60, t + 60, "Dan (DM)", "Me", "pitch", 1)       # read after midnight
    _chat(conn, t + 30, None, "Group", "Bo", "old one")             # first look at the chat
    conn.commit()
    lines = [x for _, x in slices.timeline(conn, t, t + 300) if " chat [" in x]
    assert lines == ["slack chat [Group] on screen, sent earlier at a time not shown: "
                     "Bo: old one"]


def test_chat_window_without_messages_says_so():
    from snoopy.understand.slices import _quiet_chats
    w = (0.0, "window: Messages | Rahul & Aditya — 63s in front, 62s with your input")
    assert "isn't known" in _quiet_chats([w])[0][1]
    assert _quiet_chats([w, (1.0, "iMessage [Rahul & Aditya] Rahul: hi")])[0] == w
