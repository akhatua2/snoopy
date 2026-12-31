"""Looking at five minutes reads those five minutes, not everything ever saved."""

from __future__ import annotations

import pytest

from snoopy.db import Database, connect
from snoopy.understand import people, presence, slices

T0 = 1_796_140_800.0   # a slice start
CHAT = ("INSERT INTO chat_messages (timestamp, app, chat, sender, text, sent_at, from_me, key)"
        " VALUES (?, 'slack', 'Lunch', 'Robin', ?, ?, ?, ?)")
MIC = ("INSERT INTO audio_events (timestamp, device_type, is_active, process_name)"
       " VALUES (?, 'microphone', 0, 'zoom.us')")
COPY = ("INSERT INTO clipboard_events (timestamp, content_text, content_type)"
        " VALUES (?, 'soup', 'text/plain')")


@pytest.fixture
def grown(tmp_path):
    """A database counted when it was new, that has grown a lot since."""
    path = tmp_path / "t.db"
    with Database(path):
        pass
    c = connect(path)

    def add(lo, hi):
        ts = [T0 - n * 600 for n in range(lo, hi)]
        c.executemany(CHAT, [(t, "hi", t, 1, str(t)) for t in ts])
        c.executemany(MIC, [(t,) for t in ts])
        c.executemany(COPY, [(t,) for t in ts])
        c.commit()

    add(1, 3)
    c.execute("ANALYZE")
    add(3, 3000)
    c.close()
    return path


def test_a_slice_never_reads_whole_tables(grown):
    with Database(grown):   # the recorder starts
        pass
    c = connect(grown)
    ran: list[str] = []
    c.set_trace_callback(ran.append)
    slices.has_activity(c, T0, T0 + slices.SLICE_S)
    presence.measure(c, T0)
    c.set_trace_callback(None)
    scans = _whole_table_reads(c, ran)
    c.close()
    assert not scans


def _whole_table_reads(c, ran):
    big = ("chat_messages", "audio_events", "clipboard_events")
    looked = [q for q in ran if q.startswith("SELECT") and any(t in q for t in big)]
    assert looked
    return [(row[3], q) for q in looked for row in c.execute("EXPLAIN QUERY PLAN " + q)
            if row[3].startswith("SCAN") and any(t in row[3] for t in big)]


def test_earlier_messages_and_people_never_read_every_message(grown):
    with Database(grown):
        pass
    c = connect(grown)
    slices.ensure_schema(c)
    c.execute(CHAT, (T0 + 5, "on my way", T0 + 5, 1, "new"))
    c.commit()
    ran: list[str] = []
    c.set_trace_callback(ran.append)
    got = [t for _, t in slices.timeline(c, T0, T0 + slices.SLICE_S)]
    talked = people.lines(c, "Lunch", T0 - 3600)
    c.set_trace_callback(None)
    scans = _whole_table_reads(c, ran)
    c.close()
    assert sum("(earlier in this slack chat" in t for t in got) == slices.LEADUP_N
    assert len(talked) == 7
    assert not scans


def test_earlier_messages_are_the_last_few_from_that_chat(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = connect(tmp_path / "t.db")
    for text, seen, sent in (
            ("too old", T0 - 60, T0 - slices.LEADUP_S - 60), ("fourth back", T0 - 60, T0 - 400),
            ("third back", T0 - 60, T0 - 300), ("no time shown", T0 - 200, None),
            ("just before", T0 - 60, T0 - 100), ("my reply", T0 + 5, T0 + 5)):
        c.execute(CHAT, (seen, text, sent, 1, text))
    c.execute(CHAT.replace("Lunch", "Work"), (T0 - 50, "other chat", T0 - 50, 0, "w"))
    c.commit()
    got = [t for _, t in slices.timeline(c, T0, T0 + slices.SLICE_S)
           if t.startswith("(earlier")]
    c.close()
    assert [t.rsplit(": ", 1)[1] for t in got] == ["third back", "no time shown", "just before"]


def test_messages_go_by_when_they_were_sent_or_else_first_seen(tmp_path):
    with Database(tmp_path / "t.db"):
        pass
    c = connect(tmp_path / "t.db")
    b = T0 + slices.SLICE_S
    for text, seen, sent in (
            ("sent at the start", b + 900, T0), ("sent at the end", b + 900, b),
            ("sent before, seen now", T0 + 5, T0 - 5), ("seen now, no time", T0 + 9, None),
            ("seen at the end, no time", b, None)):
        c.execute(CHAT, (seen, text, sent, 1, text))
    c.commit()
    assert presence.measure(c, T0).sent == 2
    got = [t for _, t in slices.timeline(c, T0, b) if not t.startswith("(earlier")]
    c.close()
    assert len(got) == 2
    assert any("sent at the start" in t for t in got)
    assert any("seen now, no time" in t for t in got)
