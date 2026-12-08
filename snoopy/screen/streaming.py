"""Streaming video (Netflix, Hulu): the show's artwork where the picture was.

Netflix and Hulu play copy-protected video. macOS draws it on a protected
path that screen capture can't read, so a screenshot shows a black box where
the video is. Snoopy doesn't try to get at those pixels. It finds the black
box and puts the show's public artwork there instead, labelled as artwork,
so the frame still says what you were watching.

Where things come from:
- The tab's address: asked of the browser over AppleScript (Chromium
  browsers and Arc), only when a non-private window's title names a
  service, so most captures cost nothing extra.
- The artwork: the service's public page for that show. A /watch/<id> link
  fetched without cookies redirects there, and the page's share-preview tags
  (og:title, og:image) name the show and its poster. Only the id already in
  the address is sent. Answers are cached per id, failures for a while.
- The black box: the largest near-black rectangle inside the window. With
  hardware acceleration off the real frame is visible, there is no black
  box, and nothing is painted.
"""

from __future__ import annotations

import html
import http.client
import logging
import re
import subprocess
import time
import urllib.request
from dataclasses import dataclass

from snoopy.screen.privacy import _ARC, _CHROMIUM, Rect, Win, intersect, visible_parts

log = logging.getLogger(__name__)

SERVICES = {"netflix": "Netflix", "hulu": "Hulu"}
_TITLE_RE = re.compile(r"netflix|hulu", re.I)
_WATCH_RE = re.compile(r"^https?://(?:www\.)?(netflix|hulu)\.com/watch/([A-Za-z0-9-]+)")
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_FETCH_TIMEOUT_S = 3.0
_RETRY_S = 600          # a failed lookup is tried again after this long
_MAX_PAGE = 2 * 1024**2
_MAX_IMAGE = 4 * 1024**2

# The protected area is one flat dark shade: pure black on Hulu, dark gray
# (~30) on Netflix. The shade is read from each shot: the most common gray
# value at or below _DARKEST, and pixels within _TOLERANCE of it count as
# the protected area.
_DARKEST = 40
_TOLERANCE = 8
# The grid the window is shrunk to before looking for the box.
_GRID_W = 120
# The box must cover at least this share of the window to count.
_MIN_SHARE = 0.15


# ── addresses ─────────────────────────────────────────────────────────

def watch_id(url: str) -> tuple[str, str] | None:
    """(service, id) for a Netflix or Hulu player address, else None."""
    m = _WATCH_RE.match(url or "")
    return (m.group(1), m.group(2)) if m else None


# A visible piece of a player window smaller than this (points) is ignored.
_MIN_PART = 120


@dataclass(frozen=True)
class Candidate:
    win: Win
    parts: tuple[Rect, ...]  # the window's visible parts on the display, global points


def candidates(windows: list[Win], private: set[int], display: Rect) -> list[Candidate]:
    """Non-private browser windows whose title names a service, with the
    parts of each you can actually see on `display`: macOS lists a window as
    on screen even when others cover it, and what covers it must never be
    painted over. `windows` is front to back. Cheap: no browser is asked."""
    out = []
    for i, w in enumerate(windows):
        if (w.layer != 0 or w.wid in private or not intersect(w.rect, display)
                or not (w.bundle in _CHROMIUM or w.bundle == _ARC)
                or not _TITLE_RE.search(w.title)):
            continue
        above = [o.rect for o in windows[:i] if o.layer == 0]
        parts = tuple(c for p in visible_parts(w.rect, above)
                      if (c := intersect(p, display)) and c[2] >= _MIN_PART and c[3] >= _MIN_PART)
        if parts:
            out.append(Candidate(w, parts))
    return out


# <url>\t<left>,<top>,<right>,<bottom>, one line per non-private window.
_SCRIPT = """set sep to character id 9
tell application id "{bundle}"
  set out to ""
  repeat with w in windows
    if not ({private_expr}) then
      set b to bounds of w
      set out to out & (URL of active tab of w) & sep & (item 1 of b) & "," & \
(item 2 of b) & "," & (item 3 of b) & "," & (item 4 of b) & linefeed
    end if
  end repeat
  return out
end tell"""


def parse_tabs(text: str) -> list[tuple[str, Rect]]:
    out = []
    for line in text.splitlines():
        url, sep, bounds = line.partition("\t")
        if not sep:
            continue
        try:
            left, top, right, bottom = (float(v) for v in bounds.split(","))
        except ValueError:
            continue
        out.append((url.strip(), (left, top, right - left, bottom - top)))
    return out


def _ask_browser(bundle: str) -> list[tuple[str, Rect]]:
    expr = "incognito of w" if bundle == _ARC else '(mode of w) is "incognito"'
    try:
        res = subprocess.run(["osascript", "-e", _SCRIPT.format(bundle=bundle, private_expr=expr)],
                             capture_output=True, text=True, timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        return []
    if res.returncode != 0:
        log.debug("[streaming] tab query failed for %s: %s", bundle, res.stderr.strip())
        return []
    return parse_tabs(res.stdout)


def players(wins: list[Win], ask=_ask_browser) -> list[tuple[Win, str, str]]:
    """(window, service, id) for each window whose active tab is a player.
    Windows are matched to the browser's answer by position."""
    out = []
    by_bundle: dict[str, list[tuple[str, Rect]]] = {}
    for w in wins:
        if w.bundle not in by_bundle:
            by_bundle[w.bundle] = ask(w.bundle)
        for url, rect in by_bundle[w.bundle]:
            if all(abs(p - q) <= 2.0 for p, q in zip(rect, w.rect)) and (hit := watch_id(url)):
                out.append((w, *hit))
                break
    return out


# ── artwork ───────────────────────────────────────────────────────────

_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'(\w[\w:-]*)\s*=\s*"([^"]*)"')


def parse_meta(page: str) -> tuple[str, str]:
    """(og:title, og:image) from a page, either empty when missing."""
    found: dict[str, str] = {}
    for tag in _META_RE.findall(page):
        attrs = dict((k.lower(), v) for k, v in _ATTR_RE.findall(tag))
        key = attrs.get("property") or attrs.get("name") or ""
        if key in ("og:title", "og:image") and key not in found and attrs.get("content"):
            found[key] = html.unescape(attrs["content"])
    return found.get("og:title", ""), found.get("og:image", "")


def clean_title(title: str, service: str) -> str:
    """'Watch Stranger Things | Netflix Official Site' -> 'Stranger Things'."""
    name = SERVICES[service]
    title = re.sub(rf"\s*[|\-–]\s*{name}\b.*$", "", title.strip(), flags=re.I)
    title = re.sub(r"^Watch\s+", "", title)
    title = re.sub(r"\s+Online$", "", title, flags=re.I)
    return title.strip()


@dataclass
class Art:
    title: str
    image: object  # CGImage, or None when only the title was found


def _get(url: str, limit: int) -> tuple[str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "en-US"})
    chunks: list[bytes] = []
    size = 0
    with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT_S) as r:  # noqa: S310 (fixed hosts)
        final = r.geturl()
        while size < limit:
            try:
                chunk = r.read(min(65536, limit - size))
            except http.client.IncompleteRead as e:
                chunks.append(e.partial)  # keep what came: the tags are near the top
                break
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    return final, b"".join(chunks)


def _decode(data: bytes):
    import Quartz
    from Foundation import NSData

    src = Quartz.CGImageSourceCreateWithData(NSData.dataWithBytes_length_(data, len(data)), None)
    return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None) if src else None


def fetch_art(service: str, vid: str, get=_get) -> Art | None:
    """The show's title and poster from its public page, or None."""
    final, body = get(f"https://www.{service}.com/watch/{vid}", _MAX_PAGE)
    if "/welcome" in final or "/login" in final:
        return None  # no public page for this id: the service sent us to sign in
    title, image_url = parse_meta(body.decode("utf-8", "replace"))
    if not title:
        return None
    image = None
    if image_url.startswith("https://"):
        try:
            image = _decode(get(image_url, _MAX_IMAGE)[1])
        except (OSError, http.client.HTTPException) as e:
            log.debug("[streaming] artwork image failed: %s", e)
    return Art(clean_title(title, service), image)


class Artwork:
    """Artwork per (service, id), fetched once. Failures are retried later."""

    def __init__(self, fetch=fetch_art, clock=time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._cache: dict[tuple[str, str], Art] = {}
        self._failed: dict[tuple[str, str], float] = {}

    def get(self, service: str, vid: str) -> Art | None:
        key = (service, vid)
        if key in self._cache:
            return self._cache[key]
        if self._clock() - self._failed.get(key, -_RETRY_S) < _RETRY_S:
            return None
        try:
            art = self._fetch(service, vid)
        except (OSError, ValueError, http.client.HTTPException) as e:
            log.debug("[streaming] lookup failed for %s %s: %s", service, vid, e)
            art = None
        if art is None:
            self._failed[key] = self._clock()
            return None
        if len(self._cache) > 200:
            self._cache.clear()
        self._cache[key] = art
        return art


# ── the black box ─────────────────────────────────────────────────────

def largest_rect(mask: list[list[bool]]) -> tuple[int, int, int, int]:
    """Largest all-True rectangle (col, row, width, height) in a grid."""
    if not mask:
        return (0, 0, 0, 0)
    cols = len(mask[0])
    heights = [0] * cols
    best = (0, 0, 0, 0)
    for row, line in enumerate(mask):
        for c in range(cols):
            heights[c] = heights[c] + 1 if line[c] else 0
        stack: list[int] = []
        for c in range(cols + 1):
            h = heights[c] if c < cols else 0
            while stack and heights[stack[-1]] >= h:
                top = heights[stack.pop()]
                left = stack[-1] + 1 if stack else 0
                if top * (c - left) > best[2] * best[3]:
                    best = (left, row - top + 1, c - left, top)
            stack.append(c)
    return best


def _black_grid(img, region: Rect):
    """`region` (image pixels, top-left origin) shrunk to a grid of cells in
    the protected shade: (mask, (x, y, w, h) of the region, cell w, cell h,
    shade), or None when the region is off the image, too small, or has no
    dark shade at all."""
    import Quartz

    iw, ih = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    clipped = intersect(region, (0, 0, iw, ih))
    if clipped is None:
        return None
    x, y, w, h = (int(round(v)) for v in clipped)
    if w < 40 or h < 40:
        return None
    crop = Quartz.CGImageCreateWithImageInRect(img, ((x, y), (w, h)))
    gw = min(_GRID_W, w)
    gh = max(1, round(h * gw / w))
    ctx = Quartz.CGBitmapContextCreate(None, gw, gh, 8, gw, Quartz.CGColorSpaceCreateDeviceGray(),
                                       Quartz.kCGImageAlphaNone)
    # Average, don't sample: a thin control (an icon's 2px stroke) must still
    # lift its cell above black.
    Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationHigh)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (gw, gh)), crop)
    data = bytes(Quartz.CGDataProviderCopyData(
        Quartz.CGImageGetDataProvider(Quartz.CGBitmapContextCreateImage(ctx))))
    shade = protected_shade(data)
    if shade is None:
        return None
    mask = [[abs(data[r * gw + c] - shade) <= _TOLERANCE for c in range(gw)]
            for r in range(gh)]  # top row first
    return mask, (x, y, w, h), w / gw, h / gh, shade


def protected_shade(gray: bytes) -> int | None:
    """The most common gray value at or below _DARKEST, or None."""
    counts = [0] * (_DARKEST + 1)
    for v in gray:
        if v <= _DARKEST:
            counts[v] += 1
    best = max(range(_DARKEST + 1), key=counts.__getitem__)
    return best if counts[best] else None


def black_box(img, region: Rect) -> Rect | None:
    """The largest near-black rectangle inside `region` (image pixels, top-left
    origin), or None when there's none big enough to be a video."""
    grid = _black_grid(img, region)
    if grid is None:
        return None
    mask, (x, y, _, _), sx, sy, _ = grid
    col, row, cw, ch = largest_rect(mask)
    if cw * ch < _MIN_SHARE * len(mask) * len(mask[0]):
        return None
    # Pull each edge in by one cell: a cell on the border may be half black.
    return (x + (col + 1) * sx, y + (row + 1) * sy, max(cw - 2, 1) * sx, max(ch - 2, 1) * sy)


def component_bounds(mask: list[list[bool]], seed: tuple[int, int]) -> tuple[int, int, int, int]:
    """Bounds (col, row, width, height) of the True cells connected to
    `seed` (col, row), stepping up, down, left and right."""
    rows, cols = len(mask), len(mask[0])
    c0, r0 = seed
    seen = {(c0, r0)}
    todo = [(c0, r0)]
    x1 = x2 = c0
    y1 = y2 = r0
    while todo:
        c, r = todo.pop()
        x1, x2, y1, y2 = min(x1, c), max(x2, c), min(y1, r), max(y2, r)
        for nc, nr in ((c + 1, r), (c - 1, r), (c, r + 1), (c, r - 1)):
            if 0 <= nc < cols and 0 <= nr < rows and (nc, nr) not in seen and mask[nr][nc]:
                seen.add((nc, nr))
                todo.append((nc, nr))
    return (x1, y1, x2 - x1 + 1, y2 - y1 + 1)


def video_area(img, region: Rect) -> tuple[Rect, int] | None:
    """(area, shade): the whole protected player area inside `region` (image
    pixels, top-left origin), i.e. every cell of the protected shade
    connected to the largest flat rectangle of it, including the parts
    between and around the player's controls. None when there's no flat
    dark area big enough to be a video."""
    grid = _black_grid(img, region)
    if grid is None:
        return None
    mask, (x, y, w, h), sx, sy, shade = grid
    col, row, cw, ch = largest_rect(mask)
    if cw * ch < _MIN_SHARE * len(mask) * len(mask[0]):
        return None
    c, r, bw, bh = component_bounds(mask, (col, row))
    # Reach one cell further out: edge cells may be part black. Only black
    # pixels are painted, so overshooting is harmless.
    left, top = max(x, x + (c - 1) * sx), max(y, y + (r - 1) * sy)
    right, bottom = min(x + w, x + (c + bw + 1) * sx), min(y + h, y + (r + bh + 1) * sy)
    return (left, top, right - left, bottom - top), shade


# ── painting ──────────────────────────────────────────────────────────

NOTE = "artwork · the video is copy-protected"
_DIM = 0.35  # darken the artwork this much so the player's white controls stay readable

def _paint_table(shade: int) -> bytes:
    """Each gray value -> 255 (paint here) when it's the protected shade,
    else 0 (keep the screen)."""
    return bytes(255 if abs(v - shade) <= _TOLERANCE else 0 for v in range(256))


def _shade_mask(img, area: Rect, shade: int):
    """A gray image the size of `area`: white where the screen is the
    protected shade."""
    import Quartz

    x, y, w, h = (int(round(v)) for v in area)
    crop = Quartz.CGImageCreateWithImageInRect(img, ((x, y), (w, h)))
    ctx = Quartz.CGBitmapContextCreate(None, w, h, 8, w, Quartz.CGColorSpaceCreateDeviceGray(),
                                       Quartz.kCGImageAlphaNone)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (w, h)), crop)
    gray = bytes(Quartz.CGDataProviderCopyData(
        Quartz.CGImageGetDataProvider(Quartz.CGBitmapContextCreateImage(ctx))))
    paint = gray.translate(_paint_table(shade))
    provider = Quartz.CGDataProviderCreateWithData(None, paint, w * h, None)
    return Quartz.CGImageCreate(w, h, 8, 8, w, Quartz.CGColorSpaceCreateDeviceGray(),
                                Quartz.kCGImageAlphaNone, provider, None, False,
                                Quartz.kCGRenderingIntentDefault)


def fill(img, area: Rect, service: str, art: Art | None, scale: float = 1.0,
         shade: int = 0):
    """Return a copy of `img` with the show's artwork covering `area` (image
    pixels, top-left origin), like a paused frame. Only pixels of the
    protected `shade` are painted, so the player's controls, captions and title stay on top. A small
    label in the corner says it's artwork."""
    import CoreText
    import Quartz
    from Foundation import NSAttributedString

    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    ctx = Quartz.CGBitmapContextCreate(
        None, w, h, 8, 0, Quartz.CGColorSpaceCreateDeviceRGB(),
        Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (w, h)), img)

    ax, ay, aw, ah = (int(round(v)) for v in area)
    rect = ((ax, h - ay - ah), (aw, ah))  # bottom-left origin
    Quartz.CGContextSaveGState(ctx)
    Quartz.CGContextClipToMask(ctx, rect, _shade_mask(img, (ax, ay, aw, ah), shade))

    image = art.image if art else None
    if image is not None:
        iw, ih = Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image)
        if iw and ih:
            s = max(aw / iw, ah / ih)  # cover the whole area, cropping what spills over
            dw, dh = iw * s, ih * s
            Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationHigh)
            Quartz.CGContextDrawImage(
                ctx, ((ax + (aw - dw) / 2, h - ay - ah + (ah - dh) / 2), (dw, dh)), image)
            Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, _DIM)
            Quartz.CGContextFillRect(ctx, rect)

    name = SERVICES[service]
    title = art.title if art and art.title else f"{name} video"
    font = CoreText.CTFontCreateWithName(".AppleSystemUIFont", 12.0 * scale, None)
    attrs = {CoreText.kCTFontAttributeName: font,
             CoreText.kCTForegroundColorAttributeName: Quartz.CGColorCreateGenericGray(0.9, 1.0)}
    pad = 10 * scale
    for text in (f"{title} — {name} {NOTE}", f"{title} — {name} artwork"):
        line = CoreText.CTLineCreateWithAttributedString(
            NSAttributedString.alloc().initWithString_attributes_(text, attrs))
        tb = CoreText.CTLineGetImageBounds(line, ctx)
        if tb.size.width + 4 * pad <= aw:
            break
    else:
        line = None
    if line is not None and ah > 6 * pad:
        # A dark pill in the top-left corner, then the text on it.
        px, ptop = ax + pad, ay + pad
        pw, ph = tb.size.width + 2 * pad, 12.0 * scale + pad
        Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 0.6)
        Quartz.CGContextAddPath(ctx, Quartz.CGPathCreateWithRoundedRect(
            ((px, h - ptop - ph), (pw, ph)), ph / 2, ph / 2, None))
        Quartz.CGContextFillPath(ctx)
        Quartz.CGContextSetTextPosition(
            ctx, px + pad, h - ptop - ph / 2 - tb.size.height / 2 - tb.origin.y)
        CoreText.CTLineDraw(line, ctx)

    Quartz.CGContextRestoreGState(ctx)
    return Quartz.CGBitmapContextCreateImage(ctx)


def cover(img, display: Rect, scale: float, cands: list[Candidate], artwork: Artwork,
          ask=_ask_browser) -> tuple[object, int]:
    """Cover the protected player area in each visible part of each player
    window with the show's artwork. Returns (image, areas covered)."""
    filled = 0
    parts = {c.win.wid: c.parts for c in cands}
    for win, service, vid in players([c.win for c in cands], ask):
        for part in parts[win.wid]:
            px = ((part[0] - display[0]) * scale, (part[1] - display[1]) * scale,
                  part[2] * scale, part[3] * scale)
            found = video_area(img, px)
            if found is None:
                continue  # the picture is visible here, or this part isn't the player
            area, shade = found
            img = fill(img, area, service, artwork.get(service, vid), scale, shade)
            filled += 1
    return img, filled
