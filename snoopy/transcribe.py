"""Transcripts of recordings: one conversation, you and the call, in time order.

How a recording becomes a transcript:
1. Your mic and the Mac's sound are mixed into one file.
2. ElevenLabs writes down the words and tells the voices apart.
3. Each line is credited by which side was loud while it was said: your mic
   means "You", the Mac's sound means the call. Several people on the call
   become "Call A", "Call B"; one person gets their name.

ElevenLabs' free plan covers 4.5 hours a month. Snoopy counts the hours it
sends and stops at config.ELEVENLABS_MONTHLY_HOURS, so it never goes over.

Saved next to the audio as <HHMMSS>-transcript.json (lines with start, end,
who, text) and <HHMMSS>-transcript.txt (for reading).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from snoopy import audio, config
from snoopy.collectors.base import BaseCollector
from snoopy.understand import pages

log = logging.getLogger(__name__)

FINISH = Path(__file__).resolve().parent.parent / "helpers" / "audio_finish"
URL = "https://api.elevenlabs.io/v1/speech-to-text"
MODEL = "scribe_v2"

BLOCK_S = 0.1  # `audio_finish levels` gives one value per 100 ms
QUIET_DB = -52  # a side quieter than this wasn't talking
CLEAR_DB = 8  # one side this much louder decides a line on its own
MIN_LINES = 3  # a call voice needs this many lines to get its own letter
PAUSE_S = 1.0  # a pause this long starts a new line


# ── The steps ────────────────────────────────────────────────────────────


def transcribe(rec: audio.Recording, key: str) -> list[dict]:
    """Transcribe one recording and save its transcript files."""
    mic = rec.stem.with_name(rec.stem.name + "-mic.m4a")
    sys = rec.stem.with_name(rec.stem.name + "-sys.m4a")
    if not sys.exists():
        sys = None  # recorded in person: only the mic

    mic_levels = levels(mic)
    sys_levels = levels(sys) if sys else [-120.0] * len(mic_levels)
    seconds = len(mic_levels) * BLOCK_S
    if not hours_left(seconds):
        raise RuntimeError("this month's free ElevenLabs hours are used")

    with tempfile.TemporaryDirectory() as tmp:
        mixed = Path(tmp) / "mixed.m4a"
        subprocess.run(
            [str(FINISH), "mix", str(mic), str(sys or "-"), str(mixed), "0", str(seconds + 1)],
            check=True, timeout=600, capture_output=True,
        )
        words = ask_elevenlabs(mixed, key)
    count_hours(seconds)

    lines = credit(word_lines(words), mic_levels, sys_levels)
    people = people_on_call_during(rec)
    lines = merge(name_lines(lines, people))

    out = transcript_path(rec.stem)
    out.write_text(json.dumps(
        {"model": MODEL, "made": time.time(), "people": people, "lines": lines}, indent=1
    ))
    out.with_suffix(".txt").write_text(as_text(lines, people))
    return lines


def levels(path: Path) -> list[float]:
    """Loudness of every 100 ms of a file, in dBFS."""
    r = subprocess.run(
        [str(FINISH), "levels", str(path)], capture_output=True, text=True, timeout=600, check=True
    )
    return [float(v) for v in r.stdout.split()]


def ask_elevenlabs(path: Path, key: str) -> list[dict]:
    """The words in a file, with timings and voices. The language is left to
    ElevenLabs: it handles a line of Hindi in English talk. Server trouble
    is retried twice."""
    fields = {
        "model_id": MODEL,
        "diarize": "true",
        "tag_audio_events": "true",
        "timestamps_granularity": "word",
    }
    bnd = uuid.uuid4().hex
    body = b"".join(
        f'--{bnd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items()
    )
    body += (
        f'--{bnd}\r\nContent-Disposition: form-data; name="file"; filename="a.m4a"\r\n'
        "Content-Type: audio/mp4\r\n\r\n"
    ).encode() + path.read_bytes() + f"\r\n--{bnd}--\r\n".encode()
    req = urllib.request.Request(URL, data=body, headers={
        "xi-api-key": key, "Content-Type": f"multipart/form-data; boundary={bnd}",
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                return json.load(r).get("words", [])
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise RuntimeError(f"ElevenLabs refused: {e.code} {e.read()[:200]!r}") from e
            err: Exception = e
        except (urllib.error.URLError, TimeoutError) as e:
            err = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"ElevenLabs failed: {err}")


def word_lines(words: list[dict]) -> list[dict]:
    """Words into lines: a new line at a pause or a new voice. Lines that
    are only sounds, like [laughs], are left out."""
    groups: list[list[dict]] = []
    for w in words:
        if w.get("type") == "spacing":
            continue
        last = groups[-1][-1] if groups else None
        if (last is None or w["start"] - last["end"] > PAUSE_S
                or w.get("speaker_id") != last.get("speaker_id")):
            groups.append([])
        groups[-1].append(w)
    return [
        {
            "start": g[0]["start"],
            "end": g[-1]["end"],
            "speaker": g[0].get("speaker_id") or "",
            "text": " ".join(w["text"].strip() for w in g if w["text"].strip()),
        }
        for g in groups
        if any(w.get("type") == "word" for w in g)
    ]


def credit(segments: list[dict], mic: list[float], sys: list[float]) -> list[dict]:
    """Say who said each line, "You" or "Call", from which side was loud.

    A line with one side clearly louder is decided by that. Every other line
    goes the way most of its voice's clear lines went, and failing that, to
    whichever side was louder."""
    def clear(s):
        m, c = _loudest(mic, s["start"], s["end"]), _loudest(sys, s["start"], s["end"])
        if m > QUIET_DB and m - c >= CLEAR_DB:
            return True
        if c > QUIET_DB and c - m >= CLEAR_DB:
            return False
        return None

    decided = [clear(s) for s in segments]
    votes: dict[str, int] = {}
    for s, mine in zip(segments, decided):
        if mine is not None:
            votes[s["speaker"]] = votes.get(s["speaker"], 0) + (1 if mine else -1)

    lines = []
    for s, mine in zip(segments, decided):
        if mine is None:
            vote = votes.get(s["speaker"], 0)
            louder = _loudest(mic, s["start"], s["end"]) > _loudest(sys, s["start"], s["end"])
            mine = vote > 0 if vote else louder
        lines.append({
            "start": round(s["start"], 2),
            "end": round(s["end"], 2),
            "who": "You" if mine else "Call",
            "voice": s["speaker"],
            "text": s["text"].strip(),
        })
    return [x for x in letter_call_voices(lines) if x["text"]]


def _loudest(lv: list[float], a: float, b: float) -> float:
    """The loudest 100 ms between a and b seconds (a short word counts)."""
    part = lv[int(a / BLOCK_S) : max(int(a / BLOCK_S) + 1, int(b / BLOCK_S))]
    return max(part) if part else -120.0


def letter_call_voices(lines: list[dict]) -> list[dict]:
    """"Call A", "Call B" only when at least two call voices each said a few
    lines: a model can split one person into two."""
    count: dict[str, int] = {}
    for x in lines:
        if x["who"] == "Call":
            count[x["voice"]] = count.get(x["voice"], 0) + 1
    real = sorted(v for v, n in count.items() if n >= MIN_LINES)
    if len(real) > 1:
        for x in lines:
            if x["who"] == "Call" and x["voice"] in real:
                x["who"] = f"Call {chr(65 + real.index(x['voice']))}"
    return lines


def name_lines(lines: list[dict], people: list[str]) -> list[dict]:
    """With one other person on the call, their lines carry their name.
    With several, the voices can't be matched to names, so they stay
    "Call A", "Call B" and the names go at the top."""
    if len(people) == 1:
        for x in lines:
            if x["who"].startswith("Call"):
                x["who"] = people[0]
    return lines


def merge(lines: list[dict]) -> list[dict]:
    """One line per turn: back-to-back lines by the same person join."""
    out: list[dict] = []
    for x in lines:
        if out and out[-1]["who"] == x["who"] and x["start"] - out[-1]["end"] < 3:
            out[-1]["text"] += " " + x["text"]
            out[-1]["end"] = x["end"]
        else:
            out.append(dict(x))
    return out


def as_text(lines: list[dict], people: list[str] | None = None) -> str:
    def clock(t):
        t = int(t)
        if t >= 3600:
            return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"
        return f"{t // 60}:{t % 60:02d}"

    head = f"With {', '.join(people)}\n\n" if people and len(people) > 1 else ""
    return head + "\n".join(f"{clock(x['start'])}  {x['who']}  {x['text']}" for x in lines) + "\n"


def transcript_path(stem: Path) -> Path:
    return stem.with_name(stem.name + "-transcript.json")


# ── Free hours ───────────────────────────────────────────────────────────


def usage_path() -> Path:
    return config.DATA_DIR / "audio" / "elevenlabs-usage.json"


def _hours_used() -> dict[str, float]:
    """Seconds sent to ElevenLabs, by month ("2026-12")."""
    try:
        return json.loads(usage_path().read_text())
    except (OSError, ValueError):
        return {}


def hours_left(seconds: float, now: float | None = None) -> bool:
    """Whether this much more audio stays inside this month's hours."""
    month = time.strftime("%Y-%m", time.localtime(now))
    return _hours_used().get(month, 0.0) + seconds <= config.ELEVENLABS_MONTHLY_HOURS * 3600


def count_hours(seconds: float, now: float | None = None) -> None:
    month = time.strftime("%Y-%m", time.localtime(now))
    used = _hours_used()
    used[month] = round(used.get(month, 0.0) + seconds, 1)
    usage_path().parent.mkdir(parents=True, exist_ok=True)
    usage_path().write_text(json.dumps(used, indent=1))


# ── Who was on the call ──────────────────────────────────────────────────


def people_on_call_during(rec: audio.Recording) -> list[str]:
    try:
        with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=10) as conn:
            return people_on_call(conn, rec.start, rec.end)
    except sqlite3.Error as e:
        log.warning("[transcribe] couldn't look up who was on the call: %s", e)
        return []


_WA_CALL = re.compile(r"^(.+?) - WhatsApp (?:voice|video) call$")
_ZOOM_JUNK = {"Video on", "Video off", "Participants", ""}


def _is_you(name: str) -> bool:
    n = name.lower().replace(" (me)", "").replace(" (host)", "").strip()
    for me in config.USER_NAMES:
        m = me.lower().strip()
        if n == m or n.split(" ")[0] == m.split(" ")[0]:
            return True
    return False


def people_on_call(conn: sqlite3.Connection, start: float, end: float) -> list[str]:
    """Who else was on the call during a recording, from what Snoopy saw:
    the people list on the Meet page, Zoom's participants, and the name
    on WhatsApp's call window. FaceTime shows no names."""
    a, b = start - 120, end + 30
    out: list[str] = []

    def add(n: str) -> None:
        n = n.replace("\u200e", "").strip()
        if n and n not in out and not _is_you(n):
            out.append(n)

    for url, content in conn.execute(
        "SELECT url, content FROM page_content_events WHERE timestamp BETWEEN ? AND ?"
        " AND url LIKE '%meet.google.com/%'",
        (a, b),
    ):
        for n in pages.meet_people(url, pages.items_of(content), set(config.USER_NAMES)) or []:
            add(n)
    for (raw,) in conn.execute(
        "SELECT participants FROM zoom_events WHERE timestamp BETWEEN ? AND ?"
        " AND participants LIKE '[%'",
        (a, b),
    ):
        try:
            for p in json.loads(raw):
                if isinstance(p, dict) and p.get("name") not in _ZOOM_JUNK:
                    add(p["name"])
        except (ValueError, TypeError, KeyError):
            pass
    for (title,) in conn.execute(
        "SELECT DISTINCT window_title FROM window_events WHERE timestamp BETWEEN ? AND ?"
        " AND window_title LIKE '%WhatsApp % call'",
        (a, b),
    ):
        m = _WA_CALL.match((title or "").replace("\u200e", ""))
        if m:
            add(m.group(1))
    return out


# ── Running in the background ────────────────────────────────────────────


def pending() -> list[audio.Recording]:
    """Finished recordings without a transcript, oldest first."""
    out = []
    for rec in audio.recordings():
        try:
            status = json.loads(rec.stem.with_suffix(".json").read_text()).get("status")
        except (OSError, ValueError):
            continue
        if status == "ok" and rec.files and not transcript_path(rec.stem).exists():
            out.append(rec)
    return out


class TranscribeCollector(BaseCollector):
    """Not a data collector: every minute, transcribes one finished
    recording that has no transcript yet. Off when config.TRANSCRIBE is."""

    name = "transcribe"
    interval = 60.0

    def setup(self) -> None:
        self._failed: dict[str, int] = {}

    def collect(self) -> None:
        key = config.ELEVENLABS_API_KEY
        if not config.TRANSCRIBE or not key or not FINISH.exists():
            return
        for rec in pending():
            if self._failed.get(str(rec.stem), 0) >= 3:
                continue
            try:
                lines = transcribe(rec, key)
                log.info("[transcribe] %s: %d lines", rec.stem.name, len(lines))
            except Exception as e:  # noqa: BLE001 - try again next minute, three times
                self._failed[str(rec.stem)] = self._failed.get(str(rec.stem), 0) + 1
                log.warning("[transcribe] %s failed: %s", rec.stem.name, e)
            return  # one per pass
