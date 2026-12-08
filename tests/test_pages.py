"""Call participants and page text for the slice reader."""

from snoopy.understand import pages

MEET = [{"type": "text", "text": "1:14"}, {"type": "heading", "text": "pnu-qzea-jeq"},
        {"type": "button", "text": "Meeting details"},
        {"type": "text", "text": "Mangala Agarwal"}, {"type": "text", "text": "Arpandeep Khatua"},
        {"type": "button", "text": "Turn off microphone"}, {"type": "text", "text": "Someone Else"}]


def test_meet_people_skips_you_and_controls():
    got = pages.meet_people("https://meet.google.com/pnu-qzea-jeq", MEET, {"Arpandeep Khatua"})
    assert got == ["Mangala Agarwal"]


def test_meet_home_is_not_a_call():
    assert pages.meet_people("https://meet.google.com/home", MEET, set()) is None
    assert pages.meet_people("https://example.com/abc-defg-hij", MEET, set()) is None


def test_excerpt_keeps_long_text_only():
    items = [{"type": "button", "text": "Share this conversation with everyone"},
             {"type": "text", "text": "ChatGPT"},
             {"type": "text", "text": "lol would it be ok to say I'm out that day (Dunesday)"},
             {"type": "text", "text": "Haha, yes. Even for a PI, some personality is fine."}]
    got = pages.excerpt(items)
    assert got.startswith("lol would it be ok") and "PI" in got and "Share" not in got
    assert len(pages.excerpt(items, 30)) == 31   # clipped, with an ellipsis
