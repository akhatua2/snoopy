"""Transcripts of recordings: one conversation, you and the call, in time order.

After a recording is finished, both sides are mixed and sent to OpenAI's
speaker-labelling transcription model, ten minutes at a time. The model's
own speaker labels are unreliable (it can split one person in two), so each
line is credited by which side was loud while it was said: your mic means
"You", the Mac's sound means the call. When several people talk on the
call within one stretch, they keep the model's letters ("Call A", "Call B").

Saved next to the audio as <HHMMSS>-transcript.json (lines with start, end,
who, text) and <HHMMSS>-transcript.txt (for reading).
"""

from __future__ import annotations

import json
import logging
import os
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
URL = "https://api.openai.com/v1/audio/transcriptions"
MODEL = "gpt-4o-transcribe-diarize"
CHUNK_S = 600  # the model takes up to about 25 minutes; stay well under
BLOCK_S = 0.1  # `audio_finish levels` gives one value per 100 ms
QUIET_DB = -52  # a side quieter than this wasn't talking
CLEAR_DB = 8  # one side this much louder decides a line on its own
MIN_LINES = 3  # a call voice needs this many lines to get its own letter
LANGUAGE = os.environ.get("SNOOPY_TRANSCRIBE_LANGUAGE", "en")  # "" lets the model guess


def transcript_path(stem: Path) -> Path:
    return stem.with_name(stem.name + "-transcript.json")


def levels(path: Path) -> list[float]:
    """Loudness of every 100 ms of a file, in dBFS."""
    r = subprocess.run(
        [str(FINISH), "levels", str(path)], capture_output=True, text=True, timeout=600, check=True
    )
    return [float(v) for v in r.stdout.split()]


def _loud(lv: list[float], a: float, b: float) -> float:
    """The loudest 100 ms between a and b seconds (a short word counts)."""
    seg = lv[int(a / BLOCK_S) : max(int(a / BLOCK_S) + 1, int(b / BLOCK_S))]
    return max(seg) if seg else -120.0


def credit(segments: list[dict], mic: list[float], sys: list[float]) -> list[dict]:
    """Say who said each line: "You" or "Call", from which side was loud.

    A line with one side clearly louder is decided by that. The rest follow
    how the model's own label for that voice was decided elsewhere, and
    failing that, whichever side was louder."""
    votes: dict[str, list[int]] = {}
    calls = []
    for s in segments:
        m, y = _loud(mic, s["start"], s["end"]), _loud(sys, s["start"], s["end"])
        d = m - y
        mine = None
        if m > QUIET_DB and d >= CLEAR_DB:
            mine = True
        elif y > QUIET_DB and -d >= CLEAR_DB:
            mine = False
        v = votes.setdefault(s.get("speaker", "?"), [0, 0])
        if mine is not None:
            v[0 if mine else 1] += 1
        calls.append((s, mine, d))
    out = []
    for s, mine, d in calls:
        if mine is None:
            yes, no = votes[s.get("speaker", "?")]
            mine = yes > no if yes != no else d > 0
        out.append(
            {
                "start": round(s["start"], 2),
                "end": round(s["end"], 2),
                "who": "You" if mine else "Call",
                "voice": s.get("speaker", ""),
                "text": s["text"].strip(),
            }
        )
    # letters only when at least two voices each said a few lines on the
    # call side: the model often splits one person into two
    count: dict[str, int] = {}
    for x in out:
        if x["who"] == "Call":
            count[x["voice"]] = count.get(x["voice"], 0) + 1
    big = sorted(v for v, n in count.items() if n >= MIN_LINES)
    if len(big) > 1:
        names = {v: f"Call {chr(65 + i)}" for i, v in enumerate(big)}
        for x in out:
            if x["who"] == "Call" and x["voice"] in names:
                x["who"] = names[x["voice"]]
    return [x for x in out if x["text"]]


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
        return (
            f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"
            if t >= 3600
            else f"{t // 60}:{t % 60:02d}"
        )

    head = f"With {', '.join(people)}\n\n" if people and len(people) > 1 else ""
    return head + "\n".join(f"{clock(x['start'])}  {x['who']}  {x['text']}" for x in lines) + "\n"


def _ask(path: Path, key: str) -> list[dict]:
    bnd = uuid.uuid4().hex
    fields = [("model", MODEL), ("response_format", "diarized_json"), ("chunking_strategy", "auto")]
    if LANGUAGE:  # left to itself the model sometimes drifts into another language
        fields.append(("language", LANGUAGE))
    body = b"".join(
        f'--{bnd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields
    )
    body += (
        (
            f'--{bnd}\r\nContent-Disposition: form-data; name="file"; filename="a.m4a"\r\n'
            f"Content-Type: audio/mp4\r\n\r\n"
        ).encode()
        + path.read_bytes()
        + f"\r\n--{bnd}--\r\n".encode()
    )
    req = urllib.request.Request(
        URL,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={bnd}",
        },
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r).get("segments", [])
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                raise RuntimeError(f"transcription refused: {e.code} {e.read()[:200]!r}") from e
            err = e
        except (urllib.error.URLError, TimeoutError) as e:
            err = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"transcription failed: {err}")


def transcribe(rec: audio.Recording, key: str) -> list[dict]:
    """Transcribe one recording and save its transcript files."""
    folder, stem = rec.stem.parent, rec.stem.name
    mic, sys = folder / f"{stem}-mic.m4a", folder / f"{stem}-sys.m4a"
    if not mic.exists():
        raise FileNotFoundError(mic)
    has_sys = sys.exists()
    mic_lv = levels(mic)
    sys_lv = levels(sys) if has_sys else [-120.0] * len(mic_lv)
    total = len(mic_lv) * BLOCK_S
    lines: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        piece = Path(tmp) / "piece.m4a"
        at = 0.0
        while at < total:
            subprocess.run(
                [
                    str(FINISH),
                    "mix",
                    str(mic),
                    str(sys) if has_sys else "-",
                    str(piece),
                    str(at),
                    str(CHUNK_S),
                ],
                check=True,
                timeout=600,
                capture_output=True,
            )
            segs = _ask(piece, key)
            for s in segs:
                s["start"] += at
                s["end"] += at
                s["speaker"] = f"{int(at)}:{s.get('speaker', '?')}"  # letters are per piece
            lines += credit(segs, mic_lv, sys_lv)
            at += CHUNK_S
    try:
        with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=10) as conn:
            people = people_on_call(conn, rec.start, rec.end)
    except sqlite3.Error as e:
        log.warning("[transcribe] couldn't look up who was on the call: %s", e)
        people = []
    lines = merge(name_lines(lines, people))
    out = transcript_path(rec.stem)
    out.write_text(
        json.dumps(
            {"model": MODEL, "made": time.time(), "people": people, "lines": lines}, indent=1
        )
    )
    out.with_suffix(".txt").write_text(as_text(lines, people))
    return lines


def pending() -> list[audio.Recording]:
    """Finished recordings without a transcript, oldest first."""
    out = []
    for rec in audio.recordings():
        meta = rec.stem.with_suffix(".json")
        try:
            status = json.loads(meta.read_text()).get("status")
        except (OSError, ValueError):
            continue
        if status == "ok" and rec.files and not transcript_path(rec.stem).exists():
            out.append(rec)
    return out


class TranscribeCollector(BaseCollector):
    """Not a data collector: every minute, transcribes one finished
    recording that has no transcript yet."""

    name = "transcribe"
    interval = 60.0

    def setup(self) -> None:
        self._failed: dict[str, int] = {}

    def collect(self) -> None:
        key = config.OPENAI_API_KEY
        if not key or not FINISH.exists():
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
