"""What the pages you had open said, for the slice reader.

Page text is stored as the accessibility tree's items ({"type", "text"}). Most
of it is chrome: buttons, menus, links. Two things are worth passing on:

- who is on a call: Google Meet lists everyone in the call as plain text
  between "Meeting details" and the call controls;
- what a page says: the longer runs of text (a ChatGPT conversation, a doc,
  an article), clipped.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

_MEET_ROOM = re.compile(r"^/[a-z]{3}-[a-z]{4}-[a-z]{3}$")
_MEET_STOP = {"Turn off microphone", "Turn on microphone", "Turn off camera",
              "Turn on camera", "Share screen", "Leave call"}
EXCERPT_CHARS = 900
MIN_TEXT = 25            # shorter runs are labels and buttons


def items_of(content: str | None) -> list[dict]:
    try:
        got = json.loads(content or "[]")
    except ValueError:
        return []
    return got if isinstance(got, list) else []


def meet_people(url: str, items: list[dict], owner: set[str]) -> list[str] | None:
    """Everyone on a Google Meet call but you, or None if this isn't a call page."""
    u = urlparse(url or "")
    if u.netloc != "meet.google.com" or not _MEET_ROOM.match(u.path):
        return None
    people, inside = [], False
    for it in items:
        text = (it.get("text") or "").strip()
        if it.get("type") == "button" and text == "Meeting details":
            inside = True
            continue
        if not inside:
            continue
        if text in _MEET_STOP:
            break
        if text.startswith("No one else"):     # Meet's own "No one else is in this meeting"
            continue
        if it.get("type") == "text" and text and not re.match(r"^\d", text) \
                and text not in owner and text not in people and len(text) < 60:
            people.append(text)
    return people


def excerpt(items: list[dict], n: int = EXCERPT_CHARS) -> str:
    """The longer runs of text on a page, joined and clipped."""
    out, size = [], 0
    for it in items:
        if it.get("type") in ("button", "link", "input", "image"):
            continue
        text = re.sub(r"\s+", " ", it.get("text") or "").strip()
        if len(text) < MIN_TEXT or text in out:
            continue
        out.append(text)
        size += len(text)
        if size >= n:
            break
    joined = " / ".join(out)
    return joined[:n] + ("…" if len(joined) > n else "")
