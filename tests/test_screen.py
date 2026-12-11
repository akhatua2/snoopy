"""Screen capture: trigger policy, private-window detection and masking math,
and pruning. No screen or permissions needed."""

import sys
import time

import pytest

from snoopy.screen.policy import Policy, changed_fraction
from snoopy.screen.privacy import (
    BrowserWindow,
    PrivateWindows,
    Win,
    hidden_rects,
    match_private,
    parse_script_output,
    subtract,
    visible_parts,
)

N = 64 * 40


def sig(value: int = 0, changed: float = 0.0, base: int = 0) -> bytes:
    """A signature where the first `changed` share of cells is `value` and the
    rest is `base`."""
    k = int(N * changed)
    return bytes([value] * k + [base] * (N - k))


A = sig()
EDIT_1 = sig(200, 0.05)      # a few lines typed
EDIT_2 = sig(200, 0.10)
PAGE = sig(200, 0.60)        # a new page


def run(policy: Policy, key, frames, start=0.0, step=15.0, trigger="check",
        input_age=float("inf")):
    """Feed one frame per check; return the times of kept frames. By default
    there's no input from you (passive changes)."""
    kept, t = [], start
    for f in frames:
        if policy.decide(key, f, t, trigger, input_age=input_age):
            kept.append(t)
        t += step
    return kept


class TestChangedFraction:
    def test_identical(self):
        assert changed_fraction(A, A) == 0.0

    def test_partial(self):
        assert changed_fraction(A, EDIT_1) == pytest.approx(0.05, abs=0.001)

    def test_missing_means_all_changed(self):
        assert changed_fraction(None, A) == 1.0

    def test_small_noise_ignored(self):
        assert changed_fraction(A, sig(10, 1.0)) == 0.0

    def test_ignored_cells_dont_count(self):
        banner = frozenset(range(int(N * 0.05)))
        assert changed_fraction(A, EDIT_1, banner) == 0.0


class TestSwitching:
    def test_dwell_before_switch_shot(self):
        p = Policy()
        p.focus("editor", 0)
        assert p.due(2) is None
        assert p.due(4) == "switch"
        assert p.decide("editor", A, 4, "switch")
        assert p.due(5) is None  # arrival handled; next check at +15s
        assert p.due(19) == "check"

    def test_quick_swipes_take_nothing(self):
        p = Policy()
        for t in range(0, 20, 2):
            p.focus("editor" if t % 4 else "video", t)
            assert p.due(t + 1) is None

    def test_returning_to_unchanged_window_keeps_nothing(self):
        p = Policy()
        p.focus("editor", 0)
        assert p.decide("editor", A, 4, "switch")
        p.focus("video", 10)
        assert p.decide("video", PAGE, 14, "switch")
        p.focus("editor", 100)
        assert not p.decide("editor", A, 104, "switch")

    def test_restless_window_capped_on_return(self):
        p = Policy()
        p.focus("video", 0)
        assert p.decide("video", sig(50, 1.0), 4, "switch")
        # Changes at every check: becomes restless.
        run(p, "video", [sig(100, 1.0), sig(150, 1.0), sig(200, 1.0)], start=19)
        p.focus("editor", 70)
        p.focus("video", 100)
        assert not p.decide("video", sig(250, 1.0), 104, "switch")


class TestStaying:
    def test_typing_kept_once_it_settles(self):
        p = Policy()
        p.decide("chat", A, 0, "switch")
        # typing (changes each check), then a pause (same frame twice)
        frames = [EDIT_1, EDIT_2, sig(200, 0.15), sig(200, 0.20), sig(200, 0.20)]
        assert run(p, "chat", frames, start=15) == [75]

    def test_stream_finishing_kept_once(self):
        p = Policy()
        p.decide("chat", A, 0, "switch")
        stream = [sig(200, f) for f in (0.05, 0.10, 0.15, 0.20, 0.25)]
        kept = run(p, "chat", stream + [stream[-1]] * 4, start=15)
        assert kept == [90]

    def test_same_window_at_most_once_a_minute(self):
        p = Policy()
        p.decide("doc", A, 0, "switch")
        # Settle after small changes every 30 s: second one is too soon.
        assert p.decide("doc", EDIT_1, 15, "check") is False
        assert p.decide("doc", EDIT_1, 30, "check") is False  # 30s < 60s gap
        assert p.decide("doc", EDIT_1, 45, "check") is False
        assert p.decide("doc", EDIT_1, 60, "check") is True

    def test_new_page_allowed_sooner(self):
        p = Policy()
        p.decide("browser", A, 0, "switch")
        assert not p.decide("browser", PAGE, 15, "check")  # still loading
        assert p.decide("browser", PAGE, 30, "check")      # settled, 30s < 60s is fine

    def test_video_one_frame_per_restless_period(self):
        p = Policy()
        p.decide("video", sig(1, 1.0), 0, "switch")
        frames = [sig(30 + (i * 40) % 220, 1.0) for i in range(60)]  # 15 min
        kept = run(p, "video", frames, start=15)
        assert len(kept) == 3
        assert all(b - a >= 300 for a, b in zip([0] + kept, kept))

    def test_still_screen_never_kept_again(self):
        p = Policy()
        p.decide("doc", A, 0, "switch")
        assert run(p, "doc", [A] * 100, start=15) == []

    def test_notification_alone_never_triggers(self):
        p = Policy()
        p.decide("doc", A, 0, "switch")
        banner_cells = frozenset(range(int(N * 0.05)))
        with_banner = sig(200, 0.05)
        assert not p.decide("doc", with_banner, 15, "check", banner_cells)
        assert not p.decide("doc", with_banner, 30, "check", banner_cells)


class TestYourInput:
    """From a real trace: typing in a chat was marked restless (like video), so
    closing two windows waited 35 s and a 3-minute conversation got no frame."""

    def test_typing_is_never_restless(self):
        p = Policy()
        p.decide("chat", A, 0, "switch")
        typing = [sig(200, 0.02 * (i + 1)) for i in range(24)]  # 6 min, never settles
        kept = run(p, "chat", typing, start=15, input_age=3)
        assert "restless" not in p.last_reason
        assert len(kept) == 3  # a progress frame every ~2 min
        assert all(b - a >= 120 for a, b in zip([0] + kept, kept))

    def test_closing_windows_kept_once_settled(self):
        p = Policy()
        p.decide("chat", A, 0, "switch")
        run(p, "chat", [EDIT_1, EDIT_2], start=15, input_age=3)      # typing
        assert p.decide("chat", PAGE, 45, "check", input_age=3) is False  # just closed
        assert p.decide("chat", PAGE, 60, "check", input_age=3) is True   # settled

    def test_same_changes_without_input_are_restless(self):
        p = Policy()
        p.decide("video", A, 0, "switch")
        run(p, "video", [sig(200, 0.02 * (i + 1)) for i in range(5)], start=15)
        assert "restless" in p.last_reason


class TestIdleBackoff:
    def test_intervals_double_up_to_cap(self):
        p = Policy()
        p.focus("movie", 0)
        p.decide("movie", A, 0, "switch")
        t, gaps, last = 0.0, [], 0.0
        while t < 4 * 3600:
            t += 1
            if p.due(t, idle_s=300 + t) == "idle":
                gaps.append(t - last)
                last = t
                p.decide("movie", sig(int(t) % 250, 1.0), t, "idle")
        assert gaps[:7] == [15, 30, 60, 120, 240, 480, 960]
        assert set(gaps[8:]) == {1200}

    def test_movie_overnight_progresses(self):
        p = Policy()
        p.focus("movie", 0)
        p.decide("movie", A, 4, "switch")
        kept = 0
        for t in range(5, 8 * 3600):
            if p.due(t, idle_s=t) == "idle" and p.decide(
                    "movie", sig((t // 7) % 250, 1.0), t, "idle"):
                kept += 1
        assert 20 <= kept <= 35

    def test_still_screen_idle_keeps_nothing(self):
        p = Policy()
        p.focus("doc", 0)
        p.decide("doc", A, 4, "switch")
        kept = sum(1 for t in range(5, 8 * 3600)
                   if p.due(t, idle_s=t) == "idle" and p.decide("doc", A, t, "idle"))
        assert kept == 0

    def test_input_resets_backoff(self):
        p = Policy()
        p.focus("doc", 0)
        p.decide("doc", A, 4, "switch")
        p._idle_checks = 6
        assert p.check_interval(idle_s=500) == 960
        assert p.due(100, idle_s=1) == "check"
        assert p.check_interval(idle_s=500) == 15


class TestLeaveAndLimits:
    def test_leave_frame_kept_when_changed(self):
        p = Policy()
        p.focus("editor", 0)
        p.decide("editor", A, 4, "switch")
        p.decide("editor", EDIT_1, 19, "check")  # changing, not kept yet
        assert p.leave("editor", 25)

    def test_leave_skipped_when_unchanged(self):
        p = Policy()
        p.decide("editor", A, 4, "switch")
        p.decide("editor", A, 19, "check")
        assert not p.leave("editor", 25)

    def test_hourly_cap(self):
        p = Policy(hourly_cap=3, min_gap_s=0, big_gap_s=0, window_gap_s=0)
        kept = sum(p.decide(f"w{i}", A, i, "switch") for i in range(10))
        assert kept == 3

    def test_min_gap_between_any_frames(self):
        p = Policy()
        assert p.decide("a", A, 0, "switch")
        assert not p.decide("b", A, 2, "switch")


# ── privacy ────────────────────────────────────────────────────────────

def area(rects):
    return sum(r[2] * r[3] for r in rects)


class TestRects:
    def test_subtract_disjoint(self):
        assert subtract((0, 0, 10, 10), (20, 20, 5, 5)) == [(0, 0, 10, 10)]

    def test_subtract_middle(self):
        parts = subtract((0, 0, 10, 10), (3, 3, 4, 4))
        assert area(parts) == 100 - 16

    def test_fully_covered(self):
        assert visible_parts((0, 0, 10, 10), [(0, 0, 20, 20)]) == []

    def test_hidden_rects_respect_windows_above(self):
        display = (0, 0, 1512, 982)
        wins = [
            Win(1, 1, "Notes", "com.apple.Notes", "n", (100, 100, 200, 200), 0),
            Win(2, 2, "Chrome", "com.google.Chrome", "x", (0, 0, 800, 600), 0),
        ]
        rects = hidden_rects(wins, {2}, display)
        assert area(rects) == 800 * 600 - 200 * 200

    def test_system_layers_dont_cancel_the_block(self):
        display = (0, 0, 1512, 982)
        wins = [
            Win(5, 5, "Dock", "com.apple.dock", "", display, 20),  # invisible overlay
            Win(1, 1, "Claude", "com.anthropic.claudefordesktop", "", (0, 34, 600, 872), 0),
            Win(3, 3, "Slack", "com.tinyspeck.slackmacgap", "", (491, 419, 1021, 487), 0),
            Win(2, 2, "Chrome", "com.google.Chrome", "x", (662, 34, 850, 872), 0),
        ]
        rects = hidden_rects(wins, {2}, display)
        assert area(rects) == 850 * 872 - 850 * 487  # minus the Slack overlap

    def test_hidden_rects_display_local(self):
        second = (1512, 0, 1920, 1080)
        wins = [Win(2, 2, "Chrome", "com.google.Chrome", "x", (1600, 50, 400, 300), 0)]
        assert hidden_rects(wins, {2}, second) == [(88, 50, 400, 300)]


class TestBrowserMatching:
    OUT = ("false\t0,34,1512,906\tExcalidraw Whiteboard\n"
           "false\t0,34,1512,906\takhatua2/snoopy\n"
           "true\t0,34,1512,906\tNew Incognito Tab\n")

    def test_parse(self):
        ws = parse_script_output(self.OUT)
        assert [w.private for w in ws] == [False, False, True]
        assert ws[2].rect == (0, 34, 1512, 872)

    def test_title_disambiguates_same_bounds(self):
        ws = parse_script_output(self.OUT)
        win = Win(9, 1, "Google Chrome", "com.google.Chrome", "akhatua2/snoopy",
                  (0, 34, 1512, 872), 0)
        assert match_private(win, ws) is False
        assert match_private(Win(9, 1, "", "", "New Incognito Tab", (0, 34, 1512, 872), 0),
                             ws) is True

    def test_ambiguous_counts_as_private(self):
        ws = [BrowserWindow(False, (0, 0, 10, 10), "t"), BrowserWindow(True, (0, 0, 10, 10), "t")]
        assert match_private(Win(1, 1, "", "", "t", (0, 0, 10, 10), 0), ws) is True

    def test_no_match(self):
        assert match_private(Win(1, 1, "", "", "t", (500, 0, 10, 10), 0), []) is None


def chrome(wid, title, rect=(0, 34, 1512, 872)):
    return Win(wid, 1, "Google Chrome", "com.google.Chrome", title, rect, 0)


class TestPrivateWindows:
    def test_asks_once_per_window(self):
        calls = []

        def ask(bundle):
            calls.append(bundle)
            return parse_script_output(TestBrowserMatching.OUT)

        pw = PrivateWindows(ask=ask)
        wins = [chrome(1, "akhatua2/snoopy"), chrome(2, "New Incognito Tab")]
        assert pw.private_ids(wins) == {2}
        assert pw.private_ids(wins) == {2}
        assert calls == ["com.google.Chrome"]

    def test_failure_counts_as_private_and_retries(self):
        calls = []

        def ask(bundle):
            calls.append(bundle)
            return None

        pw = PrivateWindows(ask=ask)
        assert pw.private_ids([chrome(1, "a")]) == {1}
        assert pw.private_ids([chrome(1, "a")]) == {1}
        assert len(calls) == 2

    def test_firefox_title(self):
        pw = PrivateWindows(ask=lambda b: [])
        ff = [Win(1, 1, "Firefox", "org.mozilla.firefox", title, (0, 0, 9, 9), 0)
              for title in ("Docs — Private Browsing", "Docs — Mozilla Firefox")]
        assert pw.private_ids(ff) == {1}

    def test_safari_always_private(self):
        pw = PrivateWindows(ask=lambda b: [])
        safari = Win(1, 1, "Safari", "com.apple.Safari", "x", (0, 0, 9, 9), 0)
        assert pw.private_ids([safari]) == {1}

    def test_other_apps_and_layers_ignored(self):
        def ask(bundle):
            raise AssertionError("should not ask")

        pw = PrivateWindows(ask=ask)
        wins = [Win(1, 1, "Code", "com.microsoft.VSCode", "x", (0, 0, 9, 9), 0),
                Win(2, 1, "Chrome", "com.google.Chrome", "", (0, 0, 9, 9), 25)]
        assert pw.private_ids(wins) == set()


# ── collector helpers ─────────────────────────────────────────────────

class TestCollectorHelpers:
    def test_cells_under_banner(self):
        from snoopy.collectors.screen import _cells_under

        display = (0, 0, 1512, 982)
        banner = (1162, 40, 340, 70)  # top-right corner
        cells = _cells_under([banner], display)
        assert cells
        assert all(i // 64 <= 4 for i in cells)          # top rows
        assert all(i % 64 >= 48 for i in cells)          # right side
        assert len(cells) < 64 * 40 * 0.05

    def test_prune_by_age_and_size(self, tmp_path, monkeypatch):
        import snoopy.config as config
        from snoopy.collectors.screen import ScreenCollector
        from snoopy.db import Database

        monkeypatch.setattr(config, "SCREEN_DIR", tmp_path / "screens")
        monkeypatch.setattr(config, "SCREEN_KEEP_DAYS", 14)
        monkeypatch.setattr(config, "SCREEN_MAX_BYTES", 250)
        db = Database(tmp_path / "t.db")
        db.open()
        day = tmp_path / "screens" / "2026-01-01"
        day.mkdir(parents=True)
        now = time.time()
        rows = []
        for i, age_days in enumerate([30, 3, 2, 1]):
            f = day / f"{i}.heic"
            f.write_bytes(b"x" * 100)
            rows.append((now - age_days * 86400, "check", 1, "", "", "", str(f), 1, 1, 100, 0))
        db.batch_insert("screen_frames", ["timestamp", "trigger", "display_id", "app_name",
                                          "bundle_id", "window_title", "path", "width",
                                          "height", "bytes", "hidden_windows"], rows)
        c = ScreenCollector(None, db)  # type: ignore[arg-type]
        c._prune(now)
        left = [r[0] for r in db.query("SELECT path FROM screen_frames")]
        assert left[:2] == [None, None]          # too old, then over the size cap
        assert all(left[2:])
        assert sorted(p.name for p in day.iterdir()) == ["2.heic", "3.heic"]
        db.close()

    def test_default_keeps_every_screenshot(self, tmp_path, monkeypatch):
        """They are the inputs of the training examples, so none are deleted."""
        import snoopy.config as config
        from snoopy.collectors.screen import ScreenCollector
        from snoopy.db import Database

        monkeypatch.setattr(config, "SCREEN_KEEP_DAYS", 0)
        monkeypatch.setattr(config, "SCREEN_MAX_BYTES", 0)
        db = Database(tmp_path / "t.db")
        db.open()
        f = tmp_path / "old.heic"
        f.write_bytes(b"x" * 100)
        db.batch_insert("screen_frames", ["timestamp", "trigger", "display_id", "app_name",
                                          "bundle_id", "window_title", "path", "width",
                                          "height", "bytes", "hidden_windows"],
                        [(time.time() - 400 * 86400, "check", 1, "", "", "", str(f), 1, 1,
                          100, 0)])
        ScreenCollector(None, db)._prune(time.time())  # type: ignore[arg-type]
        assert f.exists()
        assert db.query("SELECT path FROM screen_frames")[0][0] == str(f)
        db.close()


def test_window_query_separates_fields_with_a_real_tab():
    """Inside `tell application "Google Chrome"`, `tab` is a browser tab, not
    the character: the query printed the word "tab", no window matched, and
    every Chrome window counted as private."""
    import re

    from snoopy.screen import privacy

    inside = privacy._SCRIPT.split("tell application", 1)[1]
    assert not re.search(r"&\s*tab\s*&", inside)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs osascript")
def test_window_query_parses_from_a_real_browser():
    import subprocess

    from snoopy.screen import privacy

    running = subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True)
    if running.returncode != 0:
        pytest.skip("Chrome isn't running")
    listing = privacy._ask_browser("com.google.Chrome")
    if listing is None:
        pytest.skip("no Automation access to Chrome here")
    raw = subprocess.run(["osascript", "-e", 'tell application id "com.google.Chrome" '
                          "to count windows"], capture_output=True, text=True)
    assert len(listing) == int(raw.stdout.strip() or 0)


def test_an_app_that_comes_up_without_your_input_isnt_shot(monkeypatch):
    """An agent (or a focus-stealing window) bringing an app forward while
    you're hands-off isn't you looking at it; your video in front still is."""
    from unittest.mock import MagicMock

    from snoopy.collectors import screen
    from snoopy.screen.privacy import Win

    c = screen.ScreenCollector.__new__(screen.ScreenCollector)
    c.buffer = MagicMock()
    c.setup()
    c._next_prune = float("inf")
    monkeypatch.setattr(c._policy, "due", lambda now, idle: "check")  # every poll
    monkeypatch.setattr(screen, "_is_screen_locked", lambda: False)
    monkeypatch.setattr(screen, "display_asleep", lambda: False)
    shots: list[str] = []
    monkeypatch.setattr(c, "_shoot", lambda front, *a: shots.append(front.owner))
    chrome = Win(1, 10, "Google Chrome", "com.google.Chrome", "Hulu", (0, 0, 800, 600), 0)
    mail = Win(2, 20, "Mail", "com.apple.mail", "Inbox", (0, 0, 800, 600), 0)
    clock = {"t": 1000.0, "idle": 0.5, "front": chrome}
    monkeypatch.setattr(screen.time, "time", lambda: clock["t"])
    monkeypatch.setattr(screen, "_input_idle_s", lambda: clock["idle"])
    monkeypatch.setattr(c, "_windows", lambda: [clock["front"]])
    monkeypatch.setattr(c, "_front", lambda windows: windows[0])

    def poll(n=1):
        for _ in range(n):
            clock["t"] += 2
            clock["idle"] += 0 if clock["idle"] < 1 else 2
            c._collect()

    poll(3)                                   # you start the video
    assert set(shots) == {"Google Chrome"}
    clock["idle"] = 30.0                      # hands off; video plays on
    clock["front"] = mail                     # Mail jumps to the front by itself
    poll(5)
    assert "Mail" not in shots
    clock["front"] = chrome                   # and goes away again
    poll(2)
    assert shots[-1] == "Google Chrome"       # the video is still yours
    clock["front"], clock["idle"] = mail, 0.5  # you click into Mail yourself
    poll(2)
    assert shots[-1] == "Mail"


def _cg(wid, layer, rect, name="", pid=7, alpha=1.0):
    x, y, w, h = rect
    return {"kCGWindowOwnerPID": pid, "kCGWindowNumber": wid, "kCGWindowLayer": layer,
            "kCGWindowAlpha": alpha, "kCGWindowName": name, "kCGWindowOwnerName": "Chrome",
            "kCGWindowBounds": {"X": x, "Y": y, "Width": w, "Height": h}}


def test_full_screen_toolbar_strips_are_not_the_front_window():
    """Full-screen Chrome, as macOS listed it while Hulu played: the toolbar
    strips in front matched none of Chrome's windows, so the page counted as
    private."""
    from snoopy.screen.privacy import BrowserWindow, pick_front

    infos = [_cg(1, 26, (0, 0, 1512, 33)),
             _cg(2, 0, (0, -73, 1512, 41)),        # parked above the screen
             _cg(3, 0, (0, -79, 1512, 47)),
             _cg(4, 0, (0, 33, 1512, 115)),        # the toolbar that slides down
             _cg(5, 0, (0, 33, 1512, 949), "Hulu | Watch")]
    win = pick_front(infos, 7, "com.google.Chrome")
    assert win.wid == 5
    chrome = [BrowserWindow(False, (0, 33, 1512, 949), "Hulu | Watch")]
    assert match_private(win, chrome) is False
    # and a full-screen incognito window is still private
    assert match_private(win, [BrowserWindow(True, (0, 33, 1512, 949), "Hulu | Watch")]) is True


def test_front_window_skips_other_apps_and_hidden_windows():
    from snoopy.screen.privacy import pick_front

    infos = [_cg(1, 0, (0, 30, 800, 600), pid=9),
             _cg(2, 0, (0, 30, 800, 600), alpha=0.0),
             _cg(3, 0, (10, 40, 800, 600), "Docs")]
    assert pick_front(infos, 7, "com.google.Chrome").wid == 3
    assert pick_front(infos[:2], 7, "com.google.Chrome") is None


def test_window_on_a_screen_above_the_laptop_gets_that_screens_name():
    # Window bounds and screen bounds both measured from the main screen's
    # top-left, y downward: a screen above the laptop has negative y.
    from snoopy.collectors.window import display_of
    screens = [("Built-in Retina Display", 0, 0, 1512, 982),
               ("DELL P3225QE", -789, -1890, 3360, 1890)]
    above = {"X": 100, "Y": -1500, "Width": 1200, "Height": 900}
    laptop = {"X": 100, "Y": 100, "Width": 800, "Height": 600}
    assert display_of(above, screens) == "DELL P3225QE"
    assert display_of(laptop, screens) == "Built-in Retina Display"
    assert display_of({"X": 5000, "Y": 100, "Width": 10, "Height": 10}, screens) == ""
    assert display_of({}, screens) == ""


def test_browser_window_on_a_screen_above_the_laptop_is_its_front_window():
    """A screen placed above the laptop's has negative y for all its windows;
    those used to be skipped as toolbar strips, so its browser counted as
    private."""
    from snoopy.screen.privacy import BrowserWindow, pick_front

    infos = [_cg(1, 0, (-600, -1855, 1600, 33)),             # a full-screen strip there
             _cg(2, 0, (-600, -1800, 1600, 1200), "Docs")]   # the page
    win = pick_front(infos, 7, "com.google.Chrome")
    assert win.wid == 2
    assert match_private(win, [BrowserWindow(False, (-600, -1800, 1600, 1200), "Docs")]) is False


def test_muted_screenshots_take_none_and_come_back(monkeypatch):
    """Muting screenshots in the panel stops every kind of shot, and a shot
    waiting for you to leave the window is dropped, not kept for later."""
    from unittest.mock import MagicMock

    from snoopy import senses
    from snoopy.collectors import screen
    from snoopy.screen.privacy import Win

    c = screen.ScreenCollector.__new__(screen.ScreenCollector)
    c.buffer = MagicMock()
    c.setup()
    c._next_prune = float("inf")
    monkeypatch.setattr(c._policy, "due", lambda now, idle: "check")
    monkeypatch.setattr(screen, "_is_screen_locked", lambda: False)
    monkeypatch.setattr(screen, "display_asleep", lambda: False)
    monkeypatch.setattr(screen, "_input_idle_s", lambda: 0.5)
    shots: list[str] = []
    monkeypatch.setattr(c, "_shoot", lambda front, *a: shots.append(front.owner))
    mail = Win(2, 20, "Mail", "com.apple.mail", "Inbox", (0, 0, 800, 600), 0)
    monkeypatch.setattr(c, "_windows", lambda: [mail])
    monkeypatch.setattr(c, "_front", lambda windows: windows[0])

    assert senses.screen_on()  # on by default
    c._collect()
    assert shots == ["Mail"]
    senses.set_screen_on(False)
    c._leave = object()  # a shot waiting for you to leave
    for _ in range(3):
        c._collect()
    assert shots == ["Mail"] and c._leave is None
    senses.set_screen_on(True)
    c._collect()
    assert shots == ["Mail", "Mail"]
