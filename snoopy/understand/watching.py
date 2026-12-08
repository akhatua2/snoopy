"""What's playing on a streaming site, read from its player page.

Tab titles often say only the site ("Netflix", "Hulu | Watch") or nothing
at all (HBO Max, where Chrome shows the address). The player page itself
names the show and episode, each service in its own layout:

- Netflix: the show is the page's heading; the episode reads
  'S1:E22 "Let 'Em Eat Cake"'.
- HBO Max: 'The Big Bang Theory, Season 3 Episode 19, The Wheaton
  Recurrence'; a movie has only its heading.
- Hulu: the show, "S3 E3", "-", the episode's title. The first one is what
  plays; later ones are "Up Next".
- YouTube: the video's title, '… - YouTube'.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

_NETFLIX_EP_RE = re.compile(r'^S(\d+):E(\d+) "(.+)"$')
_HBO_EP_RE = re.compile(r"^(.+), Season (\d+) Episode (\d+), (.+)$")
_HULU_EP_RE = re.compile(r"^S(\d+) E(\d+)$")
_HULU_NEXT = {"UP NEXT", "PLAY NEXT", "Up Next"}


def _lines(items: list) -> list[tuple[str, str]]:
    return [(x.get("type", ""), (x.get("text") or "").strip())
            for x in items if isinstance(x, dict)]


def _netflix(lines: list[tuple[str, str]]) -> str:
    show = next((t for k, t in lines if k == "heading" and t), "")
    for _k, t in lines:
        if m := _NETFLIX_EP_RE.match(t):
            ep = f"S{m[1]} E{m[2]} · {m[3]}"
            return f"{show} {ep}" if show else ep
    return show


def _hbo(lines: list[tuple[str, str]]) -> str:
    for _k, t in lines:
        if m := _HBO_EP_RE.match(t):
            return f"{m[1]} S{m[2]} E{m[3]} · {m[4]}"
    return next((t for k, t in lines if k == "heading" and t), "")  # a movie


def _hulu(lines: list[tuple[str, str]]) -> str:
    texts = [t for k, t in lines if k == "text"]
    for i, t in enumerate(texts):
        if not (m := _HULU_EP_RE.match(t)) or i == 0:
            continue
        if any(x in _HULU_NEXT for x in texts[max(0, i - 3):i]):
            continue  # the "Up Next" card, not what plays
        # The title follows, unless the page skipped it ("S3 E3", "-", "UP NEXT").
        title = next((x for x in texts[i + 1:i + 3] if x not in ("-", "•")), "")
        title = "" if title.isupper() else title
        ep = f"S{m[1]} E{m[2]}" + (f" · {title}" if title else "")
        return f"{texts[i - 1]} {ep}"
    return ""


def _youtube(lines: list[tuple[str, str]]) -> str:
    return next((t[:-10] for _k, t in lines if t.endswith(" - YouTube")), "")


_PARSERS = {
    "www.netflix.com": _netflix,
    "www.hbomax.com": _hbo, "play.hbomax.com": _hbo, "play.max.com": _hbo,
    "www.hulu.com": _hulu,
    "www.youtube.com": _youtube,
}


def playing(url: str, items: list) -> str:
    """'Show S3 E3 · Episode title' (or a movie's or video's name) for a
    player page, or "" when the page doesn't say or isn't a player."""
    parse = _PARSERS.get(urlparse(url or "").netloc)
    if not parse or "watch" not in (url or ""):
        return ""
    return parse(_lines(items))[:100]


def from_title(title: str) -> str:
    """The same name from a tab title that spells it out the HBO way."""
    m = _HBO_EP_RE.match(title or "")
    return f"{m[1]} S{m[2]} E{m[3]} · {m[4]}" if m else ""
