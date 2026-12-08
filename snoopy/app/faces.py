"""People's photos from Contacts, small enough for a pill.

Contacts keeps a photo either inline (a marker byte, then the JPEG) or as a
file under the source's external-data folder, named by the UUID after the
marker. Read-only; a person with no photo just gets their initial.
"""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from pathlib import Path

import snoopy.config as config

_ROOT = Path("~/Library/Application Support/AddressBook").expanduser()


def _blob(src: Path, raw: bytes | None) -> bytes | None:
    if not raw:
        return None
    if raw[:1] == b"\x01":
        return raw[1:]
    if raw[:1] == b"\x02":
        ref = raw[1:].split(b"\x00")[0].decode(errors="ignore")
        f = src.parent / ".AddressBook-v22_SUPPORT" / "_EXTERNAL_DATA" / ref
        return f.read_bytes() if f.exists() else None
    return None


def _digits(handle: str) -> str:
    d = "".join(ch for ch in handle or "" if ch.isdigit())
    return d[-10:] if len(d) >= 7 else ""


def _surnamed(name: str) -> bool:
    """A real first-and-last name ("Daniel Fried"), not "Mango <3" or a group."""
    w = name.split()
    return len(w) >= 2 and all(x.replace("-", "").replace("'", "").isalpha() for x in w)


def records(root: Path = _ROOT) -> list[dict]:
    """Every contact: first, last, nick, full, phones (last ten digits), photo."""
    out = []
    for db in sorted(root.glob("**/AddressBook-v22.abcddb")):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = c.execute("SELECT Z_PK, ZFIRSTNAME, ZLASTNAME, ZNICKNAME, ZIMAGEDATA,"
                             " ZTHUMBNAILIMAGEDATA FROM ZABCDRECORD").fetchall()
            phones: dict[int, set[str]] = {}
            try:
                for owner, num in c.execute("SELECT ZOWNER, ZFULLNUMBER FROM ZABCDPHONENUMBER"):
                    if _digits(num):
                        phones.setdefault(owner, set()).add(_digits(num))
            except sqlite3.Error:
                pass
            c.close()
        except sqlite3.Error:
            continue
        for pk, first, last, nick, img, thumb in rows:
            if not (first or last or nick):
                continue
            out.append({"first": (first or "").strip(), "last": (last or "").strip(),
                        "nick": (nick or "").strip(),
                        "full": " ".join(x.strip() for x in (first, last) if x),
                        "phones": phones.get(pk, set()),
                        "photo": _blob(db, img) or _blob(db, thumb)})
    return out


def find(names: set[str], recs: list[dict]) -> dict | None:
    """The one contact these spellings of a person mean, or None if unsure.

    A full name, nickname or phone number picks a contact outright. A single
    name counts only when one contact is saved under exactly that name and no
    spelling carries a surname (then we know who they are, and a namesake in
    Contacts is someone else). Unsure means no photo, never a guess.
    """
    low = {n.strip().lower() for n in names if n and n.strip()}
    nums = {_digits(n) for n in names if n and _digits(n)}
    for r in recs:
        nick = r["nick"] and r["nick"].lower() in low
        if nick or (" " in r["full"] and r["full"].lower() in low):
            return r
    for r in recs:
        if nums & r["phones"]:
            return r
    # a bare first name ("Sid") is a guess unless a contact is saved as just
    # that; Sid Rajaram may not be the Sid you chat with
    if any(_surnamed(n) for n in names if n):
        return None
    for n in low:
        same = [r for r in recs if r["full"].lower() == n]
        if len(same) == 1:
            return same[0]
    return None


def name_for(handle: str, root: Path = _ROOT) -> str | None:
    """The contact's name for a phone number, if Contacts has it."""
    r = find({handle}, _recs(root)) if _digits(handle) else None
    return r["full"] or r["nick"] if r else None


_recs_cache: list[dict] | None = None


def _recs(root: Path = _ROOT) -> list[dict]:
    global _recs_cache
    if _recs_cache is None or root != _ROOT:
        got = records(root)
        if root != _ROOT:
            return got
        _recs_cache = got
    return _recs_cache


def photo(names: set[str], root: Path = _ROOT) -> bytes | None:
    r = find(names, _recs(root))
    return r["photo"] if r else None


def url(names: set[str], px: int = 64) -> str | None:
    """A small data URL of the photo of the contact `names` mean, if sure."""
    data = photo(names)
    if not data:
        return None
    key = hashlib.sha1(data).hexdigest()[:16]
    small = config.DATA_DIR / "thumbs" / "faces" / f"{key}_{px}.jpg"
    if not small.exists():
        from snoopy.app.data import _jpeg
        raw = small.with_suffix(".src")
        small.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(data)
        out = _jpeg(str(raw), px)
        raw.unlink(missing_ok=True)
        if not out:
            return None
        small.write_bytes(out)
    return "data:image/jpeg;base64," + base64.b64encode(small.read_bytes()).decode()
