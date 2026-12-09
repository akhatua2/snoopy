import datetime as dt
import sqlite3

from snoopy import bedtime
from snoopy.bedtime import CARD, LINE, SCREEN, Bedtime, hours_text, level_at, minutes_left


def at(h, m=0):
    return dt.datetime(2026, 12, 9, h, m)


def test_levels_by_clock():
    assert level_at(at(23, 59)) == 0
    assert level_at(at(0, 0)) == LINE and level_at(at(0, 29)) == LINE
    assert level_at(at(0, 30)) == CARD
    assert level_at(at(1, 0)) == SCREEN and level_at(at(5, 59)) == SCREEN
    assert level_at(at(6, 0)) == 0 and level_at(at(14)) == 0


def test_minutes_left_and_text():
    assert minutes_left(at(0, 30), (8, 0)) == 450
    assert minutes_left(at(9, 0), (8, 0)) == 23 * 60
    assert hours_text(450) == "7 hours 30 minutes"
    assert hours_text(480) == "8 hours"
    assert hours_text(61) == "1 hour 1 minute"
    assert hours_text(45) == "45 minutes"


def test_line_shows_then_rests():
    b = Bedtime()
    assert b.tick(0, at(0, 1), 300, False) == 0        # away from the Mac
    assert b.tick(1, at(0, 1), 2, True) == 0           # on a call
    assert b.tick(2, at(0, 1), 2, False) == LINE
    assert b.tick(2 + bedtime.LINE_S, at(0, 2), 2, False) == 0
    assert b.tick(100, at(0, 3), 2, False) == 0        # resting
    t = 2 + bedtime.LINE_S + bedtime.LINE_EVERY_S
    assert b.tick(t, at(0, 17), 2, False) == LINE


def test_card_waits_for_a_button_and_grows():
    b = Bedtime()
    assert b.tick(0, at(0, 31), 2, False) == CARD
    assert b.tick(500, at(0, 40), 999, False) == CARD   # stays while you're away
    assert b.tick(600, at(1, 0), 2, False) == SCREEN    # the clock moves on
    b.snooze(600)
    assert b.tick(601, at(1, 1), 2, False) == 0
    assert b.tick(600 + bedtime.SNOOZE_S, at(1, 21), 2, False) == SCREEN
    assert b.tick(1, at(1, 22), 2, True) == 0           # a call starts


def test_wake_and_last_night_from_ring(tmp_path):
    db = tmp_path / "x.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE oura_daily (day TEXT, bedtime_end TEXT, total_sleep_s INT)")
    for d, end in (("2026-12-06", "2026-12-06T08:35:00-08:00"),
                   ("2026-12-07", "2026-12-07T08:29:00-08:00"),
                   ("2026-12-08", "2026-12-08T08:26:00-08:00")):
        c.execute("INSERT INTO oura_daily VALUES (?, ?, 17280)", (d, end))
    c.commit()
    today = dt.date(2026, 12, 8)
    wake = bedtime.usual_wake(str(db), today)
    assert wake == dt.datetime.fromisoformat("2026-12-07T08:29:00-08:00").astimezone().timetuple()[3:5]
    assert bedtime.last_night_minutes(str(db), today) == 288
    assert bedtime.usual_wake(str(tmp_path / "none.db"), today) == (8, 0)
