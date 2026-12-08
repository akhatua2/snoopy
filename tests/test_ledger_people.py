import sqlite3

from snoopy.app import faces
from snoopy.understand import ledger, people
from snoopy.understand.slices import Item

T = 1_796_700_000.0


def _conn():
    c = sqlite3.connect(":memory:")
    ledger.ensure_schema(c)
    return c


def _item(n, logs):
    return Item(id=f"{T}:{n}", slice=T, text="x", who=[], apps=[], background=False,
                minutes=3, frames=[], continues=None, logs=logs)


def test_a_reworded_entry_is_not_added_twice_and_todos_get_ticked():
    c = _conn()
    line = "mail sent by Arpan: Rec — Yeah I'll have it in before the deadline"
    its = [_item(0, [[T + 40, line]])]
    raw = {"done": [], "ticked": [], "todo": [{
        "text": "Submit Ethan's Stanford MSCS recommendation", "who": "Ethan", "due": "Dec 8",
        "source": "Ethan's email", "proof": "Yeah I'll have it in", "evidence": ["I1"]}]}
    assert ledger.merge(c, raw, its, T, {}) == 1
    raw["todo"][0]["text"] = "Submit Ethan's Stanford MSCS recommendation letter"
    assert ledger.merge(c, raw, its, T, {}) == 0
    todo = ledger.entries(c, "todo")[0]
    assert todo["ts"] == T + 40 and todo["items"] == [f"{T}:0"]
    ledger.merge(c, {"done": [], "todo": [], "ticked": [{"id": "T1", "proof": ""}]}, its, T + 99,
                 {"T1": todo["id"]})
    assert ledger.entries(c, "todo")[0]["status"] == "done"


def test_conversations_split_after_an_hour_quiet():
    ls = [(T, "Sourabh", "hi", "Messages"), (T + 600, "You", "yo", "Messages"),
          (T + 600 + 3 * 3600, "Sourabh", "later", "Messages")]
    ts = people.talks(ls)
    assert [len(t) for t in ts] == [2, 1]


COLS = "ZFIRSTNAME, ZLASTNAME, ZNICKNAME, ZIMAGEDATA, ZTHUMBNAILIMAGEDATA"
INS = f"INSERT INTO ZABCDRECORD ({COLS}) VALUES "


def test_contact_photo_inline_and_file(tmp_path):
    db = tmp_path / "AddressBook-v22.abcddb"
    ext = tmp_path / ".AddressBook-v22_SUPPORT" / "_EXTERNAL_DATA"
    ext.mkdir(parents=True)
    (ext / "ABC").write_bytes(b"\xff\xd8file")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE ZABCDRECORD (Z_PK INTEGER PRIMARY KEY, " + COLS + ")")
    c.execute(INS + "('Sourabh', 'Daroji', NULL, ?, NULL)",
              (b"\x01\xff\xd8inline",))
    c.execute(INS + "('Mango <3', NULL, NULL, NULL, ?)",
              (b"\x02ABC\x00",))
    c.commit()
    c.execute(INS + "('Daniel', 'Cudzich', NULL, ?, NULL)",
              (b"\x01\xff\xd8other",))
    c.execute(INS + "('Daniel', 'Fried', NULL, NULL, NULL)")
    c.commit()
    c.execute("CREATE TABLE ZABCDPHONENUMBER (ZOWNER, ZFULLNUMBER)")
    c.execute("INSERT INTO ZABCDPHONENUMBER VALUES (1, '+1 (650) 555-0101')")
    c.commit()
    ph = lambda names: faces.photo(set(names), tmp_path)  # noqa: E731
    assert ph({"Sourabh Daroji"}) == b"\xff\xd8inline"
    assert ph({"Sourabh"}) is None                        # first name alone: a guess
    assert ph({"Mango <3", "Mangs"}) == b"\xff\xd8file"
    assert ph({"Daniel"}) is None                         # two Daniels: no guessing
    assert ph({"Daniel", "Daniel Fried"}) is None         # Fried has no photo; not Cudzich's
    assert ph({"Daniel", "Daniel Cudzich"}) == b"\xff\xd8other"
    assert ph({"+16505550101"}) == b"\xff\xd8inline"     # by phone
    assert faces.name_for("+1 650 555 0101", tmp_path) == "Sourabh Daroji"


def test_leisure_kinds():
    from snoopy.understand import leisure
    show = {"kind": "alongside", "apps": ["Google Chrome", "Hulu"], "title": "Percy Jackson"}
    feed = {"kind": "doing", "apps": ["Google Chrome", "X"], "title": "X posts"}
    paper = {"kind": "doing", "apps": ["Google Chrome", "X"], "title": "Nemotron paper"}
    chat = {"kind": "doing", "apps": ["WhatsApp"], "title": "Mangs", "people": ["Mangs"]}
    work = {"kind": "doing", "apps": ["Slack", "WhatsApp"], "title": "Daniel", "people": ["Daniel"]}
    assert [leisure.kind_of(x) for x in (show, feed, paper, chat, work)] == \
        ["watching", "feeds", None, "chats", None]


def test_namesakes_not_merged():
    from snoopy.understand.mid import split_namesakes
    got = split_namesakes({"Daniel Fried": "Daniel", "Daniel Cudzich": "Daniel",
                           "Mangala Agarwal": "Mangs", "Mango <3": "Mangs"})
    assert got["Daniel Fried"] == "Daniel Fried"
    assert got["Daniel Cudzich"] == "Daniel Cudzich"
    assert got["Mangala Agarwal"] == "Mangs" and got["Mango <3"] == "Mangs"
