"""Call recordings on disk (snoopy.audio): listing, deleting, starting without the helper."""

import json
from datetime import datetime

import pytest

from snoopy import audio, config


@pytest.fixture
def audio_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    return tmp_path / "audio"


def _save(folder, stem, mic=True, sys=True, start=100.0, end=160.0):
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"start": start, "end": end, "status": "ok",
            "mic": f"{stem}-mic.m4a" if mic else None,
            "sys": f"{stem}-sys.m4a" if sys else None}
    for k in ("mic", "sys"):
        if meta[k]:
            (folder / meta[k]).write_bytes(b"x")
    (folder / f"{stem}.json").write_text(json.dumps(meta))


def test_lists_recordings_by_day_with_their_files(audio_dir):
    _save(audio_dir / "2026-12-08", "091500")
    _save(audio_dir / "2026-12-08", "140000", sys=False)
    _save(audio_dir / "2026-12-09", "080000")
    day = audio.recordings("2026-12-08")
    assert [r.stem.name for r in day] == ["091500", "140000"]
    assert len(day[0].files) == 2 and len(day[1].files) == 1
    assert day[0].seconds == 60
    assert len(audio.recordings()) == 3


def test_a_recording_still_in_progress_is_not_listed(audio_dir):
    folder = audio_dir / "2026-12-08"
    folder.mkdir(parents=True)
    (folder / "100000-mic.m4a").write_bytes(b"x")   # no .json until it stops
    assert audio.recordings("2026-12-08") == []


def test_broken_notes_are_skipped(audio_dir):
    folder = audio_dir / "2026-12-08"
    folder.mkdir(parents=True)
    (folder / "100000.json").write_text("{not json")
    _save(folder, "110000")
    assert [r.stem.name for r in audio.recordings("2026-12-08")] == ["110000"]


def test_delete_removes_audio_and_notes(audio_dir):
    _save(audio_dir / "2026-12-08", "091500")
    rec, = audio.recordings("2026-12-08")
    audio.delete(rec)
    assert audio.recordings("2026-12-08") == []
    assert list((audio_dir / "2026-12-08").iterdir()) == []


def test_start_without_the_helper_says_so(audio_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AUDIO_HELPER", tmp_path / "missing.app")
    assert audio.start(datetime(2026, 12, 8, 9, 15)) is None


def test_start_names_the_recording_by_time(audio_dir, monkeypatch, tmp_path):
    helper = tmp_path / "AudioHelper.app"
    helper.mkdir()
    monkeypatch.setattr(config, "AUDIO_HELPER", helper)
    calls = []
    posted = []
    monkeypatch.setattr(audio.subprocess, "Popen", lambda args, **kw: calls.append(args))
    monkeypatch.setattr(audio, "_post", lambda name, obj=None: posted.append((name, obj)))
    stem = audio.start(datetime(2026, 12, 8, 9, 15, 30))
    assert stem == audio_dir / "2026-12-08" / "091530"
    assert calls[0][:4] == ["open", "-g", "-a", str(helper)]
    assert calls[0][-3:] == ["serve", str(audio_dir), "2026-12-08/091530"]
    assert posted == [(audio.START, "2026-12-08/091530")]
