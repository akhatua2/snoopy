"""Checks on the journal page (snoopy/app/web/index.html) that don't need a browser."""
import re
from pathlib import Path

PAGE = (Path(__file__).parent.parent / "snoopy" / "app" / "web" / "index.html").read_text()


def test_the_page_doesnt_refresh_while_its_window_is_closed():
    # Closing the window only hides it. A refresh pulls in today's screenshots
    # again, about 25 MB a minute of page memory behind a closed window.
    timers = [m.group(0) for m in re.finditer(r"setInterval\(.*", PAGE)
              if "snoopyRefresh" in m.group(0)]
    assert timers, "the page no longer refreshes on a timer; update this test"
    assert all("document.hidden" in t for t in timers)


def test_the_page_says_where_you_are_and_can_come_back_to_it():
    # The window lets go of the page while closed; these carry your place over.
    assert "window.snoopyPlace = " in PAGE
    assert "window.snoopyResume" in PAGE


def test_a_reopened_page_is_handed_only_a_real_place():
    import json

    from snoopy.app.window import resume_script

    place = json.dumps({"date": "2026-12-08", "zoom": "mid", "mode": "day", "person": None,
                        "scroll": 420})
    script = resume_script(place)
    assert script is not None and script.startswith("window.snoopyResume = ")
    handed = script.removeprefix("window.snoopyResume = ").rstrip(";")
    assert json.loads(handed) == json.loads(place)
    for junk in (None, "", "not json", "[1, 2]", '"a string"', "</script><script>alert(1)"):
        assert resume_script(junk) is None
