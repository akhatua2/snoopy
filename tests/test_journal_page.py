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
