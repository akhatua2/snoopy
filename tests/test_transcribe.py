import time

from snoopy import transcribe
from snoopy.transcribe import as_text, credit, merge


def lv(spans, n=200):
    """Levels at -70 dB with loud spans [(a, b, db)] in seconds."""
    out = [-70.0] * n
    for a, b, db in spans:
        for i in range(int(a * 10), int(b * 10)):
            out[i] = db
    return out


def seg(a, b, spk, text):
    return {"start": a, "end": b, "speaker": spk, "text": text}


def test_credit_by_which_side_was_loud():
    mic = lv([(0, 2, -25), (5, 6, -30)])
    sys = lv([(2, 4, -20)])
    out = credit([seg(0, 2, "A", "hi"), seg(2, 4, "A", "hello"), seg(5, 6, "B", "ok")], mic, sys)
    assert [x["who"] for x in out] == ["You", "Call", "You"]


def test_unclear_line_follows_its_voice():
    mic = lv([(0, 2, -25), (3, 4, -25)])
    sys = lv([(3, 4, -24)])  # both loud: unclear
    out = credit([seg(0, 2, "A", "one"), seg(3, 4, "A", "two")], mic, sys)
    assert out[1]["who"] == "You"


def test_letters_only_for_real_second_voice():
    sys = lv([(0, 20, -20)])
    mic = lv([])
    one_split = [seg(i, i + 1, "A", "x") for i in range(4)] + [seg(5, 6, "B", "y")]
    assert {x["who"] for x in credit(one_split, mic, sys)} == {"Call"}
    two = [seg(i, i + 1, "A", "x") for i in range(3)] + [
        seg(i, i + 1, "B", "y") for i in range(4, 7)
    ]
    assert {x["who"] for x in credit(two, mic, sys)} == {"Call A", "Call B"}


def test_merge_and_text():
    lines = [
        {"start": 0, "end": 1, "who": "You", "text": "a"},
        {"start": 2, "end": 3, "who": "You", "text": "b"},
        {"start": 4, "end": 5, "who": "Call", "text": "c"},
        {"start": 3700, "end": 3701, "who": "You", "text": "d"},
    ]
    m = merge(lines)
    assert [x["text"] for x in m] == ["a b", "c", "d"]
    assert as_text(m).splitlines() == ["0:00  You  a b", "0:04  Call  c", "1:01:40  You  d"]


def test_pending_skips_done_and_unfinished(tmp_path, monkeypatch):
    import json

    from snoopy import config

    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path)
    d = tmp_path / "2026-12-09"
    d.mkdir()
    for stem, status in (("010000", "ok"), ("020000", "recording"), ("030000", "ok")):
        (d / f"{stem}-mic.m4a").write_bytes(b"x")
        (d / f"{stem}.json").write_text(json.dumps({"status": status, "mic": f"{stem}-mic.m4a"}))
    (d / "030000-transcript.json").write_text("{}")
    assert [r.stem.name for r in transcribe.pending()] == ["010000"]


def test_people_on_call(monkeypatch):
    import json
    import sqlite3

    from snoopy import config

    monkeypatch.setattr(config, "USER_NAMES", frozenset({"Arpan"}))
    c = sqlite3.connect(":memory:")
    c.execute("create table page_content_events (timestamp, url, content)")
    c.execute("create table zoom_events (timestamp, participants)")
    c.execute("create table window_events (timestamp, window_title)")
    c.execute(
        "insert into zoom_events values (100, ?)",
        (json.dumps([{"name": "Animesh Jha"}, {"name": "Video on"}, {"name": "Arpan (Me)"}]),),
    )
    c.execute("insert into window_events values (110, ?)", ("‎Mango <3 - WhatsApp video call",))
    c.execute("insert into window_events values (9999, 'Someone - WhatsApp voice call')")
    assert transcribe.people_on_call(c, 90, 200) == ["Animesh Jha", "Mango <3"]


def test_one_person_gets_their_name():
    from snoopy.transcribe import name_lines

    lines = [{"who": "You", "text": "a"}, {"who": "Call", "text": "b"}]
    assert [x["who"] for x in name_lines(lines, ["Mango <3"])] == ["You", "Mango <3"]
    lines = [{"start": 0, "who": "Call A", "text": "a"}, {"start": 5, "who": "Call B", "text": "b"}]
    assert [x["who"] for x in name_lines(lines, ["X", "Y"])] == ["Call A", "Call B"]
    assert as_text(lines, ["X", "Y"]).startswith("With X, Y\n\n")



def _w(text, start, end, kind="word", voice=""):
    return {"text": text, "start": start, "end": end, "type": kind, "speaker_id": voice}


def test_words_become_lines_at_pauses_and_new_voices():
    words = [_w("Hi.", 0, 0.4, voice="a"), _w(" ", 0.4, 0.5, "spacing"),
             _w("Yes.", 0.5, 0.8, voice="a"), _w("No.", 0.9, 1.2, voice="b"),
             _w("[laughs]", 3, 4, "audio_event", "b"), _w("Okay.", 6, 6.5, voice="b")]
    lines = transcribe.word_lines(words)
    assert [(x["speaker"], x["text"]) for x in lines] == [("a", "Hi. Yes."), ("b", "No."),
                                                          ("b", "Okay.")]


def test_free_hours_stop_transcribing_until_next_month(tmp_path, monkeypatch):
    monkeypatch.setattr(transcribe, "usage_path", lambda: tmp_path / "u.json")
    monkeypatch.setattr(transcribe.config, "ELEVENLABS_MONTHLY_HOURS", 1.0)
    assert transcribe.hours_left(3000)
    transcribe.count_hours(3000)
    assert transcribe.hours_left(600) and not transcribe.hours_left(601)
    assert transcribe.hours_left(3600, time.time() + 40 * 86400)


def test_transcribe_refuses_past_the_free_hours(tmp_path, monkeypatch):
    rec = type("R", (), {"stem": tmp_path / "080000", "start": 0.0, "end": 1.0})()
    monkeypatch.setattr(transcribe, "levels", lambda p: [-20.0] * 36000)  # an hour
    monkeypatch.setattr(transcribe, "hours_left", lambda s: False)
    try:
        transcribe.transcribe(rec, "key")
        raise AssertionError("should have stopped")
    except RuntimeError as e:
        assert "free" in str(e)
