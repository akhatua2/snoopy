"""Private browser windows: which on-screen windows to leave out of a shot, and
the block painted where they were.

Private windows are excluded from the capture itself, so their pixels never
reach Snoopy. Excluding a window reveals whatever was behind it, so the part
of it you could actually see (its frame minus the windows above it) is then
painted as a dark block labelled "Private window".

Detection, per browser:
- Chromium browsers (Chrome, Brave, Edge, Vivaldi) report each window's mode
  over AppleScript. Their window ids differ from macOS's, so windows are
  matched by position and title. A window's mode never changes, so the answer
  is cached per window and the browser is asked once per new window.
- Arc reports `incognito` per window the same way.
- Firefox puts "Private Browsing" in the window title.
- Safari has no reliable signal, so every Safari window counts as private.
- Anything that can't be answered (script error, no match) counts as private
  and is asked again next time.
"""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass

log = logging.getLogger(__name__)

Rect = tuple[float, float, float, float]  # x, y, width, height; top-left origin, points


@dataclass(frozen=True)
class Win:
    """One on-screen window, from CGWindowListCopyWindowInfo."""
    wid: int
    pid: int
    owner: str
    bundle: str
    title: str
    rect: Rect
    layer: int


# ── rectangles ────────────────────────────────────────────────────────

def intersect(a: Rect, b: Rect) -> Rect | None:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2 - x1, y2 - y1)


def subtract(a: Rect, b: Rect) -> list[Rect]:
    """`a` minus `b`, as up to four non-overlapping rectangles."""
    i = intersect(a, b)
    if i is None:
        return [a]
    ax, ay, aw, ah = a
    ix, iy, iw, ih = i
    parts = [
        (ax, ay, aw, iy - ay),                       # above the overlap
        (ax, iy + ih, aw, ay + ah - (iy + ih)),      # below
        (ax, iy, ix - ax, ih),                       # left
        (ix + iw, iy, ax + aw - (ix + iw), ih),      # right
    ]
    return [p for p in parts if p[2] > 0 and p[3] > 0]


def visible_parts(target: Rect, above: list[Rect]) -> list[Rect]:
    """The parts of `target` not covered by any rectangle in `above`."""
    parts = [target]
    for cover in above:
        parts = [p for part in parts for p in subtract(part, cover)]
        if not parts:
            break
    return parts


def hidden_rects(windows: list[Win], private: set[int], display: Rect) -> list[Rect]:
    """Display-local rectangles to paint over. `windows` is front to back.

    Only normal app windows (layer 0) count as covering a private window:
    system layers include invisible full-screen windows (the Dock owns one),
    which would otherwise cancel the whole block."""
    out: list[Rect] = []
    for i, w in enumerate(windows):
        if w.wid not in private:
            continue
        above = [o.rect for o in windows[:i] if o.wid not in private and o.layer == 0]
        for part in visible_parts(w.rect, above):
            clipped = intersect(part, display)
            if clipped:
                out.append((clipped[0] - display[0], clipped[1] - display[1],
                            clipped[2], clipped[3]))
    return out


# ── detection ─────────────────────────────────────────────────────────

_CHROMIUM = frozenset({
    "com.google.Chrome", "com.google.Chrome.beta", "com.google.Chrome.dev",
    "com.google.Chrome.canary", "com.brave.Browser", "com.microsoft.edgemac",
    "com.vivaldi.Vivaldi",
})
_ARC = "company.thebrowser.Browser"
_FIREFOX = frozenset({"org.mozilla.firefox", "org.mozilla.firefoxdeveloperedition",
                      "org.mozilla.nightly"})
_SAFARI = frozenset({"com.apple.Safari", "com.apple.SafariTechnologyPreview"})
_FIREFOX_PRIVATE_RE = re.compile(r"Private Browsing\s*$")
BROWSERS = _CHROMIUM | _FIREFOX | _SAFARI | {_ARC}


# A full-screen browser keeps its toolbar in separate windows in front of
# the page: one parked above the screen, one a toolbar's height tall. They
# match none of the browser's own windows, so taken as "the front window"
# they made every full-screen page count as private.
# They are told apart by height alone. Being above y = 0 says nothing: a
# screen placed above the laptop's has all its windows there, and counting
# them as strips made every browser window on it private.
_STRIP_MAX_H = 150


def _is_strip(rect: Rect) -> bool:
    return rect[3] < _STRIP_MAX_H


def pick_front(infos, pid: int, bundle: str) -> Win | None:
    """The first real window of `pid` in a front-to-back window list."""
    for info in infos:
        if int(info.get("kCGWindowOwnerPID", 0)) != pid or info.get("kCGWindowLayer", 0) != 0 \
                or info.get("kCGWindowAlpha", 1) == 0:
            continue
        b = info.get("kCGWindowBounds") or {}
        rect = (b.get("X", 0), b.get("Y", 0), b.get("Width", 0), b.get("Height", 0))
        if _is_strip(rect):
            continue
        return Win(int(info.get("kCGWindowNumber", 0)), pid,
                   str(info.get("kCGWindowOwnerName") or ""), bundle,
                   str(info.get("kCGWindowName") or ""), rect, 0)
    return None


def front_window(pid: int, bundle: str) -> Win | None:
    """The app's frontmost normal window on screen, from macOS's window list
    (front to back), whether or not the app is the active one."""
    import Quartz

    infos = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID) or []
    return pick_front(infos, pid, bundle)

# One line per window: <private?>\t<left>,<top>,<right>,<bottom>\t<title>
# The separator is set outside the tell block: inside it, `tab` means a
# browser tab, which came out as the word "tab" and made every Chrome window
# unmatchable, so every one was treated as private.
_SCRIPT = """set sep to character id 9
tell application id "{bundle}"
  set out to ""
  repeat with w in windows
    set b to bounds of w
    set out to out & ({private_expr}) & sep & (item 1 of b) & "," & (item 2 of b) & "," & \
(item 3 of b) & "," & (item 4 of b) & sep & (title of w) & linefeed
  end repeat
  return out
end tell"""
_CHROMIUM_EXPR = '(mode of w) is "incognito"'
_ARC_EXPR = "incognito of w"

_BOUNDS_TOL = 2.0


@dataclass(frozen=True)
class BrowserWindow:
    private: bool
    rect: Rect
    title: str


def parse_script_output(text: str) -> list[BrowserWindow]:
    out = []
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 2:
            continue
        try:
            left, top, right, bottom = (float(v) for v in parts[1].split(","))
        except ValueError:
            continue
        out.append(BrowserWindow(parts[0].strip() == "true",
                                 (left, top, right - left, bottom - top),
                                 parts[2] if len(parts) > 2 else ""))
    return out


def match_private(win: Win, candidates: list[BrowserWindow]) -> bool | None:
    """Is `win` private, judging by the browser's own window list? None when
    no browser window matches. Same position and title are required; if
    several still match and any is private, it counts as private."""
    near = [c for c in candidates
            if all(abs(p - q) <= _BOUNDS_TOL for p, q in zip(c.rect, win.rect))]
    titled = [c for c in near if c.title == win.title] or near
    if not titled:
        return None
    return any(c.private for c in titled)


def _ask_browser(bundle: str) -> list[BrowserWindow] | None:
    expr = _ARC_EXPR if bundle == _ARC else _CHROMIUM_EXPR
    try:
        res = subprocess.run(["osascript", "-e", _SCRIPT.format(bundle=bundle, private_expr=expr)],
                             capture_output=True, text=True, timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0:
        log.debug("private-window query failed for %s: %s", bundle, res.stderr.strip())
        return None
    return parse_script_output(res.stdout)


class PrivateWindows:
    """Decides which on-screen windows are private. Answers are cached per
    window id; uncertain answers are not cached and count as private."""

    def __init__(self, ask=_ask_browser, max_cache: int = 500):
        self._ask = ask
        self._cache: dict[int, bool] = {}
        self._max_cache = max_cache

    def private_ids(self, windows: list[Win]) -> set[int]:
        out: set[int] = set()
        asked: dict[str, list[BrowserWindow] | None] = {}
        for w in windows:
            if w.layer != 0:
                continue
            if w.bundle in _SAFARI:
                out.add(w.wid)
            elif w.bundle in _FIREFOX:
                if _FIREFOX_PRIVATE_RE.search(w.title):
                    out.add(w.wid)
            elif w.bundle in _CHROMIUM or w.bundle == _ARC:
                cached = self._cache.get(w.wid)
                if cached is None:
                    if w.bundle not in asked:
                        asked[w.bundle] = self._ask(w.bundle)
                    listing = asked[w.bundle]
                    answer = match_private(w, listing) if listing is not None else None
                    if answer is not None:
                        self._remember(w.wid, answer)
                    cached = True if answer is None else answer
                if cached:
                    out.add(w.wid)
        return out

    def is_private(self, win: Win | None) -> bool:
        """Whether one window is private. No window to judge counts as
        private: nothing is read from a browser window we can't place."""
        return win is None or bool(self.private_ids([win]))

    def _remember(self, wid: int, private: bool) -> None:
        if len(self._cache) >= self._max_cache:
            self._cache.clear()
        self._cache[wid] = private


# ── painting ──────────────────────────────────────────────────────────

LABEL = "Private window"


def paint(img, rects: list[Rect], scale: float = 1.0):
    """Return a copy of `img` with each rect filled dark and the largest one
    labelled. Rects are display-local points; `scale` is pixels per point."""
    import CoreText
    import Quartz
    from Foundation import NSAttributedString

    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    rects = [(x * scale, y * scale, rw * scale, rh * scale) for x, y, rw, rh in rects]
    ctx = Quartz.CGBitmapContextCreate(
        None, w, h, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (w, h)), img)
    Quartz.CGContextSetRGBFillColor(ctx, 0.118, 0.114, 0.106, 1.0)
    for x, y, rw, rh in rects:
        Quartz.CGContextFillRect(ctx, ((x, h - y - rh), (rw, rh)))  # flip to bottom-left

    x, y, rw, rh = max(rects, key=lambda r: r[2] * r[3])
    font = CoreText.CTFontCreateWithName(".AppleSystemUIFont", 13.0 * scale, None)
    attrs = {CoreText.kCTFontAttributeName: font,
             CoreText.kCTForegroundColorAttributeName:
                 Quartz.CGColorCreateGenericGray(0.72, 1.0)}
    line = CoreText.CTLineCreateWithAttributedString(
        NSAttributedString.alloc().initWithString_attributes_(LABEL, attrs))
    bounds = CoreText.CTLineGetImageBounds(line, ctx)
    if bounds.size.width < rw - 8 and bounds.size.height < rh - 8:
        Quartz.CGContextSetTextPosition(
            ctx, x + (rw - bounds.size.width) / 2, h - y - rh / 2 - bounds.size.height / 2)
        CoreText.CTLineDraw(line, ctx)
    return Quartz.CGBitmapContextCreateImage(ctx)
