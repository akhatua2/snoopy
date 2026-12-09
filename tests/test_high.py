import datetime as dt

from snoopy.understand import high


def at(d, h, m=0):
    return dt.datetime(2026, 12, d, h, m).timestamp()


def part(i, a, b, title="x", kind="doing"):
    return {"_id": i, "start": a, "end": b, "title": title, "kind": kind, "summary": ""}


def test_a_day_runs_from_waking_up():
    ps = [part(1, at(7, 0, 30), at(7, 1, 0), "late Snoopy"),
          part(2, at(7, 1, 50), at(7, 8, 25), "Asleep", "away"),
          part(3, at(7, 9), at(7, 10), "mail")]
    days = high.days(ps)
    assert [p["title"] for p in days["2026-12-06"]] == ["late Snoopy"]
    assert [p["title"] for p in days["2026-12-07"]] == ["Asleep", "mail"]


def test_one_story_holds_a_project_across_breaks():
    pid = {"P1": part(1, at(8, 8, 23), at(8, 8, 55), "Slack fix"),
           "P2": part(2, at(8, 9, 25), at(8, 10), "Group meeting"),
           "P3": part(3, at(8, 10), at(8, 10, 10), "Branch review")}
    raw = {"stories": [{"title": "Snoopy", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P1", "P3"]},
                       {"title": "Fried lab", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P2"]}], "links": [], "steps": []}
    rows = high.place_stories(raw, pid)
    assert [[p["title"] for p in r["parts"]] for r in rows] == [["Slack fix", "Branch review"],
                                                               ["Group meeting"]]


def test_every_part_lands_in_exactly_one_story():
    pid = {"P1": part(1, at(7, 10), at(7, 11)), "P2": part(2, at(7, 10, 30), at(7, 10, 35)),
           "P3": part(3, at(7, 20), at(7, 21))}
    raw = {"stories": [{"title": "Snoopy", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P1", "P1"]},
                       {"title": "Again", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P1"]}], "links": [], "steps": []}
    rows = high.place_stories(raw, pid)
    assert [len(r["parts"]) for r in rows] == [2, 1]   # P2 joins the story it fell in, P3 alone


def test_a_story_names_only_people_its_parts_have():
    p1 = {**part(1, at(7, 10), at(7, 11)), "people": ["Rahul", "Ayandeep Hazra"]}
    raw = {"stories": [{"title": "Snoopy", "headline": "", "kind": "doing",
                        "people": ["Rahul", "Daniel"], "parts": ["P1"]}], "links": [], "steps": []}
    rows = high.place_stories(raw, {"P1": p1})
    assert rows[0]["data"]["people"] == ["Rahul"]


def test_links_between_stories_and_between_parts():
    pid = {"P1": part(1, at(8, 8, 11), at(8, 8, 23), "Daniel on Slack"),
           "P2": part(2, at(8, 8, 30), at(8, 8, 50), "Slack reply fix")}
    raw = {"stories": [{"title": "Fried lab", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P1"]},
                       {"title": "Snoopy", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P2"]}],
           "links": [{"from": "fried lab", "to": "Snoopy", "why": "reply missing", "seen": True},
                     {"from": "Snoopy", "to": "Nowhere", "why": "", "seen": False}],
           "steps": [{"from": "P2", "to": "P1", "why": "reply missing", "seen": True}]}
    rows = high.place_stories(raw, pid)
    assert rows[0]["data"]["links"] == [
        {"to": rows[1]["uid"], "why": "reply missing", "seen": True}]
    assert rows[1]["data"]["links"] == []
    # put in time order, whichever way round the model gave it
    assert pid["P1"]["led"][0]["title"] == "Slack reply fix"
    assert pid["P2"]["came"][0]["title"] == "Daniel on Slack"


def test_a_small_story_joins_the_one_it_sat_in():
    pid = {"P1": {**part(1, at(8, 8, 23), at(8, 10, 20), "Snoopy fixes"), "minutes": 40},
           "P2": {**part(2, at(8, 10, 10), at(8, 10, 14), "Data loss"), "minutes": 4}}
    raw = {"stories": [{"title": "Snoopy", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P1"]},
                       {"title": "Data loss", "headline": "", "kind": "doing", "people": [],
                        "parts": ["P2"]}], "links": [], "steps": []}
    rows = high.place_stories(raw, pid)
    assert len(rows) == 1 and len(rows[0]["parts"]) == 2


def test_body_line_from_oura(tmp_path):
    import sqlite3

    from snoopy.understand import high
    c = sqlite3.connect(tmp_path / "x.db")
    assert high._body(c, "2026-12-08") == ""          # no oura table
    c.execute("CREATE TABLE oura_daily (day TEXT, total_sleep_s INT, bedtime_start TEXT, "
              "bedtime_end TEXT, sleep_score INT, readiness_score INT, "
              "lowest_heart_rate INT, avg_hrv REAL, steps INT)")
    c.execute("INSERT INTO oura_daily VALUES "
              "('2026-12-08', 17280, NULL, NULL, 68, 70, 51, 89.4, 9250)")
    line = high._body(c, "2026-12-08")
    assert "slept 4 hours 48 minutes" in line and "sleep score 68" in line
    assert "HRV 89" in line and "9,250 steps" in line
    assert high._body(c, "2026-12-09") == ""
