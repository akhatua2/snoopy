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


def test_a_row_splits_at_a_long_gap_and_links_back():
    pid = {"P1": part(1, at(7, 16, 40), at(7, 16, 45)),
           "P2": part(2, at(8, 0, 7), at(8, 0, 9))}
    raw = {"rows": [{"id": "R1", "title": "Pittsburgh move", "headline": "h", "kind": "doing",
                     "parts": ["P1", "P2"]}], "links": []}
    rows = high.place(raw, pid)
    assert len(rows) == 2
    assert rows[0]["data"]["links"][0]["to"] == rows[1]["uid"]


def test_every_part_lands_in_a_row():
    pid = {"P1": part(1, at(7, 10), at(7, 11)), "P2": part(2, at(7, 10, 30), at(7, 10, 35))}
    raw = {"rows": [{"id": "R1", "title": "Snoopy", "headline": "", "kind": "doing",
                     "parts": ["P1"]}], "links": []}
    rows = high.place(raw, pid)
    assert sum(len(r["parts"]) for r in rows) == 2


def test_beats_take_consecutive_parts_in_order():
    pid = {f"P{n}": part(n, at(7, 8 + n), at(7, 8 + n, 30), f"p{n}") for n in range(1, 7)}
    raw = {"beats": [
        {"first": "P4", "title": "Snoopy", "headline": "", "kind": "doing", "from": "Daniel",
         "because": "his thread", "seen": True},
        {"first": "P1", "title": "Daniel", "headline": "", "kind": "doing", "from": "",
         "because": "", "seen": False}],
        "alongside": [{"title": "Percy", "headline": "", "parts": ["P2"]}]}
    rows = high.place_story(raw, pid)
    beats = [r for r in rows if r["data"]["kind"] == "doing"]
    assert [b["data"]["title"] for b in beats] == ["Daniel", "Snoopy"]
    assert [p["title"] for p in beats[0]["parts"]] == ["p1", "p3"]
    assert beats[0]["data"]["links"][0]["to"] == beats[1]["uid"]
    assert sum(len(r["parts"]) for r in rows) == 6
