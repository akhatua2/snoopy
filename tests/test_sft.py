import json

import pytest

from snoopy import config
from snoopy.understand import sft
from snoopy.understand.provider import OpenAIProvider, Usage


@pytest.fixture(autouse=True)
def _recording_on(monkeypatch):
    """These tests are about what gets recorded, so recording is on whatever
    SNOOPY_SFT says: it's off by default, and CI has no .env turning it on."""
    monkeypatch.setattr(config, "SFT_RECORD", True)


def _rows(root, purpose):
    return [json.loads(line) for f in sorted((root / purpose).glob("*.jsonl"))
            for line in f.read_text().splitlines()]


def test_record_keeps_prompt_images_and_reply():
    sft.record("slice_items", "gpt-6-luna", "what happened", [b"jpeg-a", b"jpeg-b"],
               {"type": "object"}, {"items": []}, Usage(10, 2, "flex", 0.001), now=1_800_000_000)
    root = config.SFT_DIR
    [row] = _rows(root, "slice_items")
    user, assistant = row["messages"]
    assert user["content"][0] == {"type": "text", "text": "what happened"}
    paths = [c["image"] for c in user["content"][1:]]
    assert [(root / p).read_bytes() for p in paths] == [b"jpeg-a", b"jpeg-b"]
    assert json.loads(assistant["content"][0]["text"]) == {"items": []}
    assert row["usage"]["tier"] == "flex" and row["model"] == "gpt-6-luna"


def test_same_image_stored_once():
    for _ in range(2):
        sft.record("screen_note", "m", "p", [b"same"], {}, {}, now=1_800_000_000)
    assert len(list((config.SFT_DIR / "images").rglob("*.jpg"))) == 1
    assert len(_rows(config.SFT_DIR, "screen_note")) == 2


def test_switched_off(monkeypatch):
    monkeypatch.setattr(config, "SFT_RECORD", False)
    sft.record("x", "m", "p", [], {}, {})
    assert not config.SFT_DIR.exists()


def test_a_broken_disk_never_breaks_the_call(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(config, "SFT_DIR", blocker / "sft")  # can't make a dir under a file
    sft.record("x", "m", "p", [b"i"], {}, {})  # no exception


def test_provider_keeps_each_successful_call(monkeypatch):
    p = OpenAIProvider(api_key="k", model="gpt-6-luna")
    monkeypatch.setattr(p, "_post", lambda body: {
        "output": [{"type": "message",
                    "content": [{"type": "output_text", "text": '{"ok": true}'}]}],
        "usage": {"input_tokens": 5, "output_tokens": 1}})
    assert p.json("hi", {"type": "object"}, "probe", [b"img"]) == {"ok": True}
    [row] = _rows(config.SFT_DIR, "probe")
    assert row["messages"][0]["content"][0]["text"] == "hi"
