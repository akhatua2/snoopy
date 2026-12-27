"""The menu-bar cat's clock runs only while someone can see the cat."""

import time
from types import SimpleNamespace

import AppKit
import pytest

from snoopy import cat_icon, menubar, rec_pill


@pytest.fixture
def cat(monkeypatch):
    """A controller with just what the cat's clock uses, and no real menu bar."""
    monkeypatch.setattr(menubar, "_reduce_motion", lambda: False)
    monkeypatch.setattr(cat_icon, "render", lambda *_a, **_k: None)
    me = menubar.StatusBarController.alloc()
    window = SimpleNamespace(
        visible=True,
        occlusionState=lambda: AppKit.NSWindowOcclusionStateVisible if window.visible else 0,
        frame=lambda: SimpleNamespace(origin=SimpleNamespace(x=0, y=0),
                                      size=SimpleNamespace(width=24, height=24)))
    button = SimpleNamespace(window=lambda: window, setImage_=lambda _i: None,
                             setToolTip_=lambda _t: None)
    me.window = window
    me._item = me._pill_item = SimpleNamespace(button=lambda: button)
    me._panel = SimpleNamespace(isVisible=lambda: False)
    me._pill = rec_pill.RecPill()
    me._pill_key = me._pill.look(time.monotonic())
    me._floater = None
    me._running, me._training_active, me._problems = True, False, ()
    me._state = me._state_from = me._icon_key = None
    me._state_t0 = time.monotonic()
    me._peek_until = me._wake_until = 0.0
    me._ducked, me._duck_at = False, -99.0
    me._tick = me._nap = None
    me._mouse_watch = []
    yield me
    me._next_tick(None)
    me._watch_mouse(False)


def _clock_runs(me) -> bool:
    return me._tick is not None or me._nap is not None


@pytest.mark.parametrize("setup", [
    {"_problems": ("apps",)},   # hopping, to say something needs a look
    {"_running": False},        # asleep, breathing out z's
    {},                         # idle
])
def test_the_clock_stops_while_the_cat_is_hidden(cat, setup):
    for name, value in setup.items():
        setattr(cat, name, value)
    cat._animate()
    assert _clock_runs(cat)

    cat.window.visible = False  # the screen locks
    cat._animate()
    assert not _clock_runs(cat)
    assert not cat._mouse_watch

    cat.window.visible = True  # and unlocks
    cat.visibilityChanged_(None)
    assert _clock_runs(cat)


def test_a_recording_keeps_the_clock_running_while_the_cat_is_hidden(cat):
    cat.window.visible = False
    cat._animate()
    assert not _clock_runs(cat)
    cat._pill.recording_changed(True, time.monotonic())
    cat._pill_fast = object()  # the pill's own timer isn't under test
    cat._wake()
    assert _clock_runs(cat)
