"""Tests for the Peek cat animation and the menu-bar panel's data."""

import sqlite3
import time
from datetime import datetime

import pytest

from snoopy import cat_icon
from snoopy.cat_icon import pose

# ── Cat poses ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", cat_icon.STATES)
def test_every_state_has_a_pose_at_any_time(state):
    for t in (0.0, 0.37, 1.0, 2.9, 31.0, 1000.0):
        p = pose(state, t)
        assert 0.0 <= p.blink <= 1.2
        assert p.key() == pose(state, t).key()  # deterministic


def test_idle_blinks_briefly():
    closed = [t / 100 for t in range(450) if pose(cat_icon.IDLE, t / 100).blink < 0.5]
    assert closed, "idle should blink once per 4.5 s cycle"
    assert max(closed) - min(closed) < 0.2  # a quick blink, not a long one


def test_screenshot_blink_is_longer_and_deeper_than_idle():
    def closed_time(state):
        return sum(pose(state, t / 100).blink < 0.5 for t in range(300)) / 100

    assert closed_time(cat_icon.SHOT) > 2 * closed_time(cat_icon.IDLE)
    assert min(pose(cat_icon.SHOT, t / 100).blink for t in range(300)) <= 0.05
    assert max(pose(cat_icon.SHOT, t / 100).head_dy for t in range(300)) > 5  # nods


def test_peek_rises_then_settles():
    assert pose(cat_icon.PEEK, 0.0).head_dy == pytest.approx(240)
    assert pose(cat_icon.PEEK, 1.0).head_dy == pytest.approx(0, abs=1e-6)
    assert pose(cat_icon.PEEK, 2.0).head_dy == 0


def test_wake_opens_eyes_gradually_without_popping_up():
    assert pose(cat_icon.WAKE, 0.0).eyes_closed
    opening = [pose(cat_icon.WAKE, t / 100).blink for t in range(15, 60, 5)]
    assert opening == sorted(opening) and opening[0] < 0.3
    assert all(pose(cat_icon.WAKE, t / 100).head_dy == 0 for t in range(100))


def test_sleep_has_closed_eyes_and_zs():
    p = pose(cat_icon.SLEEP, 2.0)
    assert p.eyes_closed and len(p.zs) == 2
    assert any(o > 0 for o, _, _ in p.zs)


def test_alert_hops_up_then_rests():
    lifts = [pose(cat_icon.ALERT, t / 100).head_dy for t in range(200)]
    assert min(lifts) < -30  # jumps (negative = up)
    assert all(d <= 0 for d in lifts)  # never sinks below its resting place
    assert lifts[-10:] == [0.0] * 10  # rests at the end of each cycle


def test_think_shows_dots_and_alert_shows_badge():
    assert len(pose(cat_icon.THINK, 0.3).dots) == 3
    assert pose(cat_icon.ALERT, 0.7).badge > 0
    assert pose(cat_icon.IDLE, 0.7).badge == 0


def test_reduce_motion_gives_static_frames():
    for state in cat_icon.STATES:
        assert pose(state, 0.1, reduce_motion=True).key() == pose(
            state, 9.9, reduce_motion=True
        ).key()


def test_idle_frames_mostly_unchanged_so_redraws_are_rare():
    keys = [pose(cat_icon.IDLE, t / 12).key() for t in range(10 * 12, 30 * 12)]
    changes = sum(a != b for a, b in zip(keys, keys[1:]))
    assert changes < len(keys) * 0.25


def _frames(start, end, fps, step):
    """(tick, key) each time the idle cat's frame changes, with the clock
    advancing by step(tick), and how many times the clock woke."""
    out, k, key, woke = [], start, None, 0
    while k < end:
        woke += 1
        now = pose(cat_icon.IDLE, k / fps).key()
        if now != key:
            out.append((k, now))
            key = now
        k += step(k)
    return out, woke


def test_a_napping_clock_draws_the_same_frames_at_the_same_ticks_as_a_ticking_one():
    fps = 12
    ticking, ticks = _frames(0, 95 * fps, fps, lambda k: 1)
    napping, wakes = _frames(0, 95 * fps, fps,
                             lambda k: round(cat_icon.idle_still_for(k / fps, fps) * fps))
    assert napping == ticking
    assert wakes < ticks / 3   # and it wakes far less often


def test_the_idle_cat_holds_its_frame_exactly_as_long_as_it_says():
    fps = 12
    for k in range(0, 30 * fps, 7):
        still = round(cat_icon.idle_still_for(k / fps, fps) * fps)
        key = pose(cat_icon.IDLE, k / fps).key()
        assert all(pose(cat_icon.IDLE, (k + j) / fps).key() == key for j in range(still))
        assert pose(cat_icon.IDLE, (k + still) / fps).key() != key


def test_a_cat_that_doesnt_move_sleeps_a_whole_idle_cycle():
    assert cat_icon.idle_still_for(3.0, 12, reduce_motion=True) == cat_icon.IDLE_CYCLE_S


def test_render_draws_without_error():
    AppKit = pytest.importorskip("AppKit")
    for state in cat_icon.STATES:
        for mono, h in ((True, 18), (False, 64)):
            img = cat_icon.render(pose(state, 0.5), mono=mono, height=h)
            assert img.isTemplate() == mono
            # Force the lazy drawing handler to run.
            rep = AppKit.NSBitmapImageRep.alloc().initWithData_(img.TIFFRepresentation())
            assert rep.pixelsHigh() > 0


# ── Panel stats ──────────────────────────────────────────────────────────


@pytest.fixture
def stats_db(tmp_path):
    path = tmp_path / "snoopy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE window_events (id INTEGER PRIMARY KEY, timestamp REAL NOT NULL);
        CREATE TABLE shell_events (id INTEGER PRIMARY KEY, timestamp REAL NOT NULL);
        CREATE TABLE daemon_health (id INTEGER PRIMARY KEY, timestamp REAL NOT NULL,
                                    event_type TEXT, details TEXT);
        CREATE TABLE collector_state (collector_name TEXT PRIMARY KEY, last_watermark TEXT,
                                      updated_at REAL);
        """
    )
    conn.commit()
    yield path, conn
    conn.close()


def test_gather_stats_counts_only_today(stats_db, monkeypatch):
    from snoopy import menubar

    monkeypatch.setattr("snoopy.health.missing_helpers", lambda: [])
    path, conn = stats_db
    now = datetime(2026, 12, 7, 15, 0).timestamp()
    midnight = datetime(2026, 12, 7).timestamp()
    conn.executemany("INSERT INTO window_events (timestamp) VALUES (?)",
                     [(midnight + 10,), (now - 5,), (midnight - 10,)])
    conn.execute("INSERT INTO shell_events (timestamp) VALUES (?)", (now - 60,))
    conn.execute("INSERT INTO shell_events (timestamp) VALUES (?)", (now + 86400,))  # bogus future
    conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'startup')",
                 (now - 3600,))
    conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'heartbeat')",
                 (now - 10,))
    conn.commit()

    stats = menubar.gather_stats(path, now=now)
    assert stats.events_today == 3  # daemon_health is bookkeeping, not events
    assert stats.db_bytes and stats.db_bytes > 0
    assert stats.problems == ()


def test_gather_stats_reports_failing_collectors(stats_db, monkeypatch):
    import json

    from snoopy import menubar

    monkeypatch.setattr("snoopy.health.missing_helpers", lambda: ["ax_reader"])
    path, conn = stats_db
    now = time.time()
    conn.execute("INSERT INTO daemon_health (timestamp, event_type) VALUES (?, 'heartbeat')",
                 (now - 10,))
    conn.executemany(
        "INSERT INTO collector_state VALUES (?, ?, ?)",
        [
            ("run:window", json.dumps({"last_ok": now - 5, "interval": 5}), now),
            ("run:mail", json.dumps({"last_ok": now - 900, "last_error": now - 5,
                                     "error": "locked", "interval": 60,
                                     "errors_since_ok": 3}), now),
            # One failed run right after a good one is a blip, not an issue.
            ("run:screen", json.dumps({"last_ok": now - 30, "last_error": now - 5,
                                       "error": "no screen content", "interval": 5,
                                       "errors_since_ok": 1}), now),
        ],
    )
    conn.commit()

    stats = menubar.gather_stats(path, now=now, counts=False)
    assert (stats.collectors_ok, stats.collectors_total) == (2, 3)
    assert stats.problems == ("mail", "helper:ax_reader")
    assert stats.events_today is None


def test_gather_stats_missing_db(tmp_path):
    from snoopy import menubar

    assert menubar.gather_stats(tmp_path / "nope.db").db_bytes is None


def test_format_bytes():
    from snoopy.menubar import format_bytes

    assert format_bytes(3_808_256_000) == "3.8 GB"  # decimal, matches Finder
    assert format_bytes(512) == "512 B"


class TestDescribeIssue:
    def test_none_when_healthy(self):
        from snoopy.menubar import describe_issue
        assert describe_issue([], []) is None

    def test_full_disk_access_named_with_fix_link(self):
        from snoopy.menubar import _FDA_URL, describe_issue
        title, detail, url = describe_issue(
            [("messages", "source DB unreadable (Full Disk Access?)"),
             ("notifications", "source DB unreadable (Full Disk Access?)"),
             ("zoom", "boom")], [])
        assert title == "Needs Full Disk Access"
        assert (detail, url) == ("Messages, Notifications", _FDA_URL)

    def test_refused_permission_named_with_fix_link(self):
        from snoopy.collectors import permissions
        from snoopy.menubar import describe_issue
        failing = [("window", "Needs Automation access: Google Chrome"),
                   ("whatsapp", "Needs Accessibility access: WhatsApp"),
                   ("slack", "Needs Accessibility access: Slack")]
        assert describe_issue(failing, []) == (
            "Needs Accessibility access", "Slack, WhatsApp",
            permissions.SETTINGS_URLS["Accessibility"])

    def test_other_failures_and_helpers(self):
        from snoopy.menubar import describe_issue
        assert describe_issue([("zoom", "")], [])[0] == "Zoom isn't recording"
        assert describe_issue([(n, "") for n in "abc"], [])[0] == "3 collectors aren't recording"
        assert describe_issue([], ["slack_helper"])[:2] == ("Missing helper", "slack_helper")


def test_day_titles():
    from datetime import datetime

    from snoopy import menubar

    now = datetime(2026, 12, 7, 15, 0).timestamp()  # a Monday
    assert menubar.day_title(0, now) == ("Today", "Monday, 7 December")
    assert menubar.day_title(1, now) == ("Yesterday", "Sunday, 6 December")
    assert menubar.day_title(3, now) == ("Friday", "4 December")
    assert menubar.day_title(8, now) == ("29 November", "Sunday")


def test_hour_bar_only_where_it_says_something():
    from snoopy.menubar import TimelineRow, shows_hours

    def row(minutes, now=False):
        m = [0.0] * 24
        for h, v in minutes.items():
            m[h] = v
        return TimelineRow("9:00", "x", [], m, None, now=now)

    assert not shows_hours(row({9: 4}))                 # a short burst
    assert not shows_hours(row({9: 10, 10: 8}))         # one stretch, not long
    assert shows_hours(row({9: 20, 10: 15}))            # went on a long time
    assert shows_hours(row({9: 3, 15: 2}))              # came back to it later
    assert shows_hours(row({9: 1}, now=True))           # the one you're in


def test_a_flapping_collector_is_flagged():
    import json
    import sqlite3

    from snoopy.health import run_statuses

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE collector_state (collector_name TEXT, last_watermark TEXT, "
                 "updated_at REAL)")
    conn.execute("CREATE TABLE daemon_health (timestamp REAL, event_type TEXT, details TEXT)")
    now = time.time()
    conn.execute("INSERT INTO collector_state VALUES ('run:mail', ?, ?)", (json.dumps(
        {"last_ok": now - 5, "last_error": now - 10, "errors_since_ok": 0,
         "recent_errors": 5, "interval": 60}), now))
    (st,) = run_statuses(conn, now)
    assert st.status == "erroring"


def test_gather_stats_lists_earlier_days_nearest_first(stats_db, monkeypatch):
    from snoopy import menubar
    from snoopy.understand import day

    monkeypatch.setattr("snoopy.health.missing_helpers", lambda: [])
    monkeypatch.setattr(day, "days_with_rows",
                        lambda _c: ["2026-11-29", "2026-12-04", "2026-12-06", "2026-12-07"])
    path, _conn = stats_db
    stats = menubar.gather_stats(path, now=datetime(2026, 12, 7, 15, 0).timestamp())
    assert stats.earlier == [1, 3, 8]  # today isn't "earlier"


def test_header_names_the_day_at_the_top():
    from snoopy.menubar import day_at_top

    starts = [(3, 0.0), (1, 200.0), (0, 500.0)]  # oldest first, y where each begins
    assert day_at_top(starts, 0) == 3
    assert day_at_top(starts, 450) == 1      # yesterday's rows at the top, Today below
    assert day_at_top(starts, 499) == 1
    assert day_at_top(starts, 500) == 0      # Today's label has risen into the header
    assert day_at_top(starts, 900) == 0
    assert day_at_top([], 100) == 0


def test_build_days_stacks_oldest_first():
    from snoopy import menubar

    rows = [menubar.TimelineRow("9:00", "Wrote notes", [], [0.0] * 24, None)]
    view, h, starts = menubar.build_days([(2, rows), (1, rows), (0, [])], 300, 10)
    assert [off for off, _ in starts] == [2, 1, 0]
    ys = [y for _, y in starts]
    assert ys == sorted(ys) and ys[0] == 0
    assert view.frame().size.height == h > ys[-1]
    _v, _h, only = menubar.build_days([(0, rows)], 300, 10)
    assert only == [(0, 0.0)]


def test_short_days_sit_at_the_bottom_of_a_fixed_height():
    import AppKit

    from snoopy.menubar import _Flipped, stack_days

    def day(h):
        return AppKit.NSView.alloc().initWithFrame_(((0, 0), (300, h)))

    doc = _Flipped.alloc().initWithFrame_(((0, 0), (300, 10)))
    h, starts = stack_days(doc, [(1, day(50), 50), (0, day(100), 100)], 300, fill=290)
    assert h == 290
    assert starts == [(1, 136.0), (0, 190.0)]   # 290 - (50 + 4 + 100) = 136 of space above
    h, starts = stack_days(doc, [(1, day(200), 200), (0, day(150), 150)], 300, fill=290)
    assert h == 354 and starts[0] == (1, 0.0)   # too tall: scrolls, nothing added


def test_the_recorder_counts_as_running_only_while_its_pid_is_alive(tmp_path, monkeypatch):
    import os
    import subprocess

    from snoopy import menubar

    pid_file = tmp_path / "snoopy.pid"
    monkeypatch.setattr(menubar, "PID_PATH", pid_file)
    assert not menubar._is_running()            # stopped or paused: no pid file
    pid_file.write_text(str(os.getpid()))
    assert menubar._is_running()
    gone = subprocess.Popen(["true"])
    gone.wait()
    pid_file.write_text(str(gone.pid))
    assert not menubar._is_running()            # it crashed and left its pid behind
    pid_file.write_text("")
    assert not menubar._is_running()
