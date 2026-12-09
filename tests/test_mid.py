from snoopy.understand import mid
from snoopy.understand.presence import Stretch
from snoopy.understand.slices import Item

T = 1_796_700_000.0


def item(n, at, apps=("Claude",), who=()):
    return Item(id=f"{at}:{n}", slice=at, text=f"thing {n}", who=list(who), apps=list(apps),
                background=False, minutes=4, frames=[], continues=None)


def test_every_item_lands_somewhere_and_glances_fold_in():
    its = [item(1, T), item(2, T + 300), item(3, T + 600, ("Google Chrome",)), item(4, T + 900)]
    raw = {"activities": [
        {"title": "Snoopy", "summary": "", "kind": "doing", "place": "", "people": [],
         "entries": ["I1", "I4"]},
        {"title": "A page 10:05 to 10:10", "summary": "", "kind": "doing", "place": "",
         "people": [], "entries": ["I3"]}]}
    acts = mid.build(raw, its, [], [], {})
    assert len(acts) == 1
    a = acts[0]
    assert sorted(a.items) == sorted(i.id for i in its)   # I2 placed by time
    assert a.asides[0]["title"] == "A page"               # times cut, folded in


def test_away_stretch_and_people_aliases():
    st = Stretch(start=T, end=T + 6 * 3600, kind="asleep", place="Santa Clara", to=None)
    raw = {"activities": [
        {"title": "Asleep", "summary": "", "kind": "away", "place": "Santa Clara",
         "people": [], "entries": ["A1"]},
        {"title": "Call", "summary": "", "kind": "doing", "place": "",
         "people": ["Mango <3"], "entries": ["I1", "I2"]}]}
    its = [item(1, T + 6 * 3600, who=["Mango <3"]), item(2, T + 6 * 3600 + 300)]
    acts = mid.build(raw, its, [st], [], {"Mango <3": "Mangs"})
    assert [a.title for a in acts] == ["Asleep", "Call"]
    assert acts[0].end - acts[0].start == 6 * 3600
    assert acts[1].people == ["Mangs"]


def test_continuing_a_closed_activity_is_noted():
    raw = {"activities": [{"title": "Percy", "summary": "", "kind": "alongside", "place": "",
                           "people": [], "entries": ["C2", "I1"]}]}
    acts = mid.build(raw, [item(1, T, ("Hulu",))], [], [], {}, {"C2": 41})
    assert acts[0].continues == [41]


def test_activity_load_keeps_high_links_and_skips_unknown():
    import json

    from snoopy.understand.mid import Activity
    a = Activity.load(json.dumps({"title": "t", "summary": "s", "kind": "doing", "row": "r1",
                                  "led": [{"at": 1, "title": "x"}], "came": [], "later": 1}))
    assert a.led == [{"at": 1, "title": "x"}] and a.row == "r1"
