"""How many model calls one pass of the ledger and the mid level makes."""
import json
import sqlite3
from dataclasses import asdict

import pytest

from snoopy.understand import ledger, mid
from snoopy.understand.slices import SLICE_S, Item

T = 1_796_700_000.0   # a multiple of SLICE_S


class _Model:
    """Answers every call with nothing new, and remembers the prompts."""

    def __init__(self):
        self.prompts: list[tuple[str, str]] = []

    def json(self, prompt, schema, purpose, effort=None):
        self.prompts.append((purpose, prompt))
        if purpose == "ledger":
            return {"done": [], "todo": [], "ticked": []}
        return {"activities": [{"title": "Snoopy", "summary": "", "group": "", "kind": "doing",
                                "place": "", "people": [], "entries": ["I1"]}],
                "same_people": []}


def _db(busy_until: float, read_until: float) -> sqlite3.Connection:
    """Slices read from T to read_until, with something done in each one
    before busy_until and nothing after."""
    c = sqlite3.connect(":memory:")
    ledger.ensure_schema(c)
    for s in range(int(T), int(read_until), SLICE_S):
        it = Item(id=f"{s}:1", slice=s, text="worked on Snoopy", who=[], apps=["Code"],
                  background=False, minutes=4, frames=[], continues=None,
                  logs=[[s + 10, "window: Code"]])
        busy = s < busy_until
        c.execute("INSERT INTO slices (start, state, items) VALUES (?, ?, ?)",
                  (s, "done" if busy else "empty", json.dumps([asdict(it)] if busy else [])))
    c.commit()
    return c


@pytest.fixture(autouse=True)
def _fresh_passes(monkeypatch):
    monkeypatch.setattr(ledger, "_last", [0.0])
    monkeypatch.setattr(mid, "_last", [0.0])


def _ledger_read_to(c, t):
    c.execute("INSERT INTO ledger_state (k, v) VALUES ('read_to', ?)", (t,))


def test_a_caught_up_ledger_reads_the_newest_stretch_once_a_pass():
    c, model = _db(T + 2 * 3600, T + 2 * 3600), _Model()
    _ledger_read_to(c, T)
    assert ledger.update(c, model, T + 2 * 3600 + 60) == 1
    assert len(model.prompts) == 1


def test_a_ledger_behind_reads_each_stretch_once_then_stops():
    c, model = _db(T + 13 * 3600, T + 13 * 3600), _Model()
    _ledger_read_to(c, T)
    calls = ledger.update(c, model, T + 13 * 3600 + 60)
    prompts = [p for _, p in model.prompts]
    assert calls == len(prompts) == 3              # 6 h, 6 h, then the last hour
    assert len(set(prompts)) == len(prompts)


def test_the_mid_level_regroups_an_open_tail_once_a_pass():
    # busy for 45 minutes, then quiet: the activity is still open at the end
    c, model = _db(T + 45 * 60, T + 3600), _Model()
    assert mid.update(c, model, T + 3600 + 60) == 1
    assert len(model.prompts) == 1


def test_the_mid_level_reads_again_once_newer_slices_are_read():
    c, model = _db(T + 45 * 60, T + 3600), _Model()
    mid.update(c, model, T + 3600 + 60)
    c.execute("INSERT INTO slices (start, state, items) VALUES (?, 'empty', '[]')",
              (T + 3600,))
    mid._last[0] = 0.0
    assert mid.update(c, model, T + 3600 + SLICE_S + 60) == 1
    assert len(model.prompts) == 2
