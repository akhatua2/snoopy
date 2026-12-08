"""Streaming artwork: player addresses, page tags, the black box, the fill."""

import Quartz

from snoopy.screen import streaming
from snoopy.screen.privacy import Win


def _win(wid=1, title="Watch 24 Online | Hulu", bundle="com.google.Chrome",
         rect=(0, 0, 400, 300), layer=0):
    return Win(wid, 10, "Google Chrome", bundle, title, rect, layer)


def _image(w, h, black=None):
    """A light-gray RGB image with an optional pure-black (x, y, w, h) box,
    top-left origin."""
    ctx = Quartz.CGBitmapContextCreate(
        None, w, h, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextSetRGBFillColor(ctx, 0.85, 0.85, 0.85, 1)
    Quartz.CGContextFillRect(ctx, ((0, 0), (w, h)))
    if black:
        x, y, bw, bh = black
        Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
        Quartz.CGContextFillRect(ctx, ((x, h - y - bh), (bw, bh)))
    return Quartz.CGBitmapContextCreateImage(ctx)


def _pixel(img, x, y):
    """(r, g, b) at (x, y), top-left origin."""
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    ctx = Quartz.CGBitmapContextCreate(
        None, w, h, 8, w * 4, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (w, h)), img)
    data = bytes(Quartz.CGDataProviderCopyData(
        Quartz.CGImageGetDataProvider(Quartz.CGBitmapContextCreateImage(ctx))))
    i = (y * w + x) * 4
    return data[i], data[i + 1], data[i + 2]


def test_watch_id():
    assert streaming.watch_id("https://www.netflix.com/watch/80077209?trackId=1") == \
        ("netflix", "80077209")
    assert streaming.watch_id("https://www.hulu.com/watch/0034d310-6fee-49ae-b5ce-edf32aa38543") \
        == ("hulu", "0034d310-6fee-49ae-b5ce-edf32aa38543")
    assert streaming.watch_id("https://www.netflix.com/browse") is None
    assert streaming.watch_id("https://evil.com/?u=https://www.netflix.com/watch/1") is None


def test_candidates_skip_private_other_apps_and_other_titles():
    wins = [_win(1), _win(2, title="Netflix"), _win(3, title="GitHub"),
            _win(4, bundle="com.apple.Terminal", title="hulu notes"), _win(5, layer=3)]
    got = streaming.candidates(wins, private={2}, display=(0, 0, 1000, 1000))
    assert [c.win.wid for c in got] == [1]


def test_players_match_windows_by_position():
    wins = [_win(1, rect=(0, 0, 400, 300)), _win(2, rect=(500, 0, 400, 300))]
    answer = [("https://www.netflix.com/title/1", (0, 0, 400, 300)),
              ("https://www.hulu.com/watch/abc-1", (500, 0, 400, 300))]
    got = streaming.players(wins, ask=lambda bundle: answer)
    assert [(w.wid, s, v) for w, s, v in got] == [(2, "hulu", "abc-1")]


def test_parse_meta_any_attribute_order_and_entities():
    page = ('<meta content="Watch Stranger Things | Netflix Official Site" property="og:title"/>'
            '<meta property="og:image" content="https://x.test/a.jpg?r=1&amp;s=2"/>')
    assert streaming.parse_meta(page) == ("Watch Stranger Things | Netflix Official Site",
                                          "https://x.test/a.jpg?r=1&s=2")


def test_clean_title():
    assert streaming.clean_title("Watch Stranger Things | Netflix Official Site", "netflix") == \
        "Stranger Things"
    assert streaming.clean_title("24", "hulu") == "24"
    assert streaming.clean_title("Watch The Bear Online | Hulu", "hulu") == "The Bear"


def test_fetch_art_gives_up_on_sign_in_redirect():
    def get(url, limit):
        return "https://www.hulu.com/welcome", b'<meta property="og:title" content="Hulu"/>'
    assert streaming.fetch_art("hulu", "x", get=get) is None


def test_artwork_caches_and_retries_failures_later():
    calls, now = [], [0.0]

    def fetch(service, vid):
        calls.append(vid)
        return None if vid == "bad" else streaming.Art("Show", None)

    art = streaming.Artwork(fetch=fetch, clock=lambda: now[0])
    assert art.get("hulu", "ok").title == "Show"
    art.get("hulu", "ok")
    assert art.get("hulu", "bad") is None
    art.get("hulu", "bad")
    now[0] += 601
    art.get("hulu", "bad")
    assert calls == ["ok", "bad", "bad"]


def test_largest_rect():
    m = [[c in range(2, 6) and r in range(1, 4) for c in range(8)] for r in range(5)]
    assert streaming.largest_rect(m) == (2, 1, 4, 3)


def test_black_box_found_inside_window():
    img = _image(800, 600, black=(100, 80, 480, 270))
    box = streaming.black_box(img, (50, 50, 600, 400))
    assert box is not None
    x, y, w, h = box
    assert 100 <= x <= 110 and 80 <= y <= 90
    assert 460 <= w <= 480 and 250 <= h <= 270


def test_no_black_box_when_the_picture_is_visible():
    assert streaming.black_box(_image(800, 600), (0, 0, 800, 600)) is None
    # a small black area (a button, a logo) is not a video
    assert streaming.black_box(_image(800, 600, black=(10, 10, 60, 40)), (0, 0, 800, 600)) is None


def test_cover_paints_artwork_under_the_controls():
    """The poster covers the whole black area, but a white control drawn on
    the black (a play button, a caption) stays white on top of it."""
    w, h = 800, 600
    ctx = Quartz.CGBitmapContextCreate(
        None, w, h, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextSetRGBFillColor(ctx, 0.85, 0.85, 0.85, 1)
    Quartz.CGContextFillRect(ctx, ((0, 0), (w, h)))
    Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
    Quartz.CGContextFillRect(ctx, ((100, h - 80 - 400), (600, 400)))    # player: (100, 80) 600x400
    Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
    Quartz.CGContextFillRect(ctx, ((150, h - 430 - 20), (500, 20)))     # progress bar at y=430
    img = Quartz.CGBitmapContextCreateImage(ctx)

    poster = _image(64, 36)  # light gray
    art = streaming.Artwork(fetch=lambda s, v: streaming.Art("24", poster))
    win = _win(1, rect=(50, 50, 700, 500))
    cands = streaming.candidates([win], set(), (0, 0, w, h))
    out, n = streaming.cover(img, (0, 0, w, h), 1.0, cands, art,
                             ask=lambda b: [("https://www.hulu.com/watch/e1", win.rect)])
    assert n == 1
    assert _pixel(out, 400, 250)[0] > 100      # player middle: the (dimmed) poster
    assert _pixel(out, 400, 470)[0] > 100      # below the bar, same black area: poster too
    assert _pixel(out, 400, 440) == (255, 255, 255)  # the bar itself: untouched
    assert _pixel(out, 20, 20)[0] > 200        # outside the player: untouched


def test_cover_does_nothing_without_a_black_box():
    img = _image(800, 600)
    art = streaming.Artwork(fetch=lambda s, v: streaming.Art("24", None))
    win = _win(1, rect=(0, 0, 800, 600))
    cands = streaming.candidates([win], set(), (0, 0, 800, 600))
    out, n = streaming.cover(img, (0, 0, 800, 600), 1.0, cands, art,
                             ask=lambda b: [("https://www.hulu.com/watch/e1", win.rect)])
    assert n == 0 and out is img


def test_black_box_stops_at_thin_controls():
    """A 2px white stroke (a player's icon) inside the black area is kept out."""
    ctx = Quartz.CGBitmapContextCreate(
        None, 1600, 900, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
    Quartz.CGContextFillRect(ctx, ((0, 0), (1600, 900)))
    Quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
    Quartz.CGContextFillRect(ctx, ((1200, 0), (2, 900)))  # a full-height 2px line at x=1200
    box = streaming.black_box(Quartz.CGBitmapContextCreateImage(ctx), (0, 0, 1600, 900))
    assert box is not None and box[0] + box[2] <= 1200


def test_never_paints_over_a_window_covering_the_player():
    """A dark app in front of the player window looks just like the
    protected area: it must be left alone."""
    img = _image(800, 600, black=(0, 0, 800, 600))   # all black: covered player + dark app
    art = streaming.Artwork(fetch=lambda s, v: streaming.Art("24", _image(64, 36)))
    player = _win(1, rect=(0, 0, 800, 600))
    dark_app = Win(2, 20, "Claude", "com.anthropic.claude", "Claude", (0, 0, 800, 600), 0)
    cands = streaming.candidates([dark_app, player], set(), (0, 0, 800, 600))
    assert cands == []
    # half covered: only the visible half may be painted
    dark_app = Win(2, 20, "Claude", "com.anthropic.claude", "Claude", (400, 0, 400, 600), 0)
    cands = streaming.candidates([dark_app, player], set(), (0, 0, 800, 600))
    out, n = streaming.cover(img, (0, 0, 800, 600), 1.0, cands, art,
                             ask=lambda b: [("https://www.hulu.com/watch/e1", player.rect)])
    assert n == 1
    assert _pixel(out, 200, 300)[0] > 50       # visible half: poster
    assert _pixel(out, 600, 300) == (0, 0, 0)  # the app in front: untouched
