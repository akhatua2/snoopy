import threading
import time
from types import SimpleNamespace

from snoopy import menubar


def _fake(want):
    return SimpleNamespace(_toggle_lock=threading.Lock(), _want_running=want,
                           _toggling=True, _toggled_at=-99.0)


def test_quick_taps_end_in_the_last_choice(monkeypatch, tmp_path):
    plist = tmp_path / "daemon.plist"
    plist.write_text("x")
    monkeypatch.setattr(menubar, "_PLIST_DST", plist)
    me = _fake(False)
    taps = iter([True, False, True])  # tapped again while each launchctl ran
    calls = []

    def run(cmd, **_kw):
        calls.append(cmd[1])
        nxt = next(taps, None)
        if nxt is not None:
            me._want_running = nxt
    monkeypatch.setattr(menubar.subprocess, "run", run)
    menubar.StatusBarController._toggle_daemon_bg(me)
    assert calls[-1] == "load" and me._want_running is True  # on, as last tapped
    assert me._toggling is False


def test_the_periodic_check_waits_while_it_settles():
    me = _fake(True)
    assert menubar.StatusBarController._settling(me)  # still applying
    me._toggling, me._toggled_at = False, time.monotonic()
    assert menubar.StatusBarController._settling(me)  # just applied
    me._toggled_at = time.monotonic() - menubar._TOGGLE_SETTLE_S - 1
    assert not menubar.StatusBarController._settling(me)
