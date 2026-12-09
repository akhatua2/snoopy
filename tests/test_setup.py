"""First-run setup: the permission checklist's states and the done flag."""

import json

import pytest

from snoopy import setup


@pytest.fixture
def probes(monkeypatch, tmp_path):
    """Every check answers from this dict instead of asking macOS."""
    state = {"disk": True, "ax": True, "screen": True, "browser": ("com.google.Chrome",
             "Google Chrome"), "tcc": {}, "location": {"status": "ok"}}
    monkeypatch.setattr(setup, "_full_disk", lambda: state["disk"])
    monkeypatch.setattr(setup, "_accessibility", lambda: state["ax"])
    monkeypatch.setattr(setup, "_screen", lambda: state["screen"])
    monkeypatch.setattr(setup, "default_browser", lambda: state["browser"])
    monkeypatch.setattr(setup, "_tcc", lambda service, client, target=None:
                        state["tcc"].get(service))
    out = tmp_path / "loc.json"
    monkeypatch.setattr(setup.config, "LOCATION_OUT", out)

    def write_location():
        if state["location"] is None:
            out.unlink(missing_ok=True)
        else:
            out.write_text(json.dumps(state["location"]))
    state["write_location"] = write_location
    return state


def states(perms):
    return {p.key: p.state for p in perms}


class TestChecklist:
    def test_a_fresh_mac(self, probes):
        probes.update(disk=False, ax=False, screen=False, location=None)
        probes["write_location"]()
        assert states(setup.check()) == {"disk": "todo", "ax": "todo", "screen": "todo",
                                         "browser": "later", "calendar": "todo",
                                         "location": "todo", "mic": "todo", "audio": "todo",
                                         "camera": "todo"}

    def test_the_helpers_rows_follow_their_own_grants(self, probes):
        probes["write_location"]()
        probes["tcc"].update(kTCCServiceMicrophone=2, kTCCServiceCamera=0)
        s = states(setup.check())
        assert (s["mic"], s["audio"], s["camera"]) == ("ok", "todo", "todo")

    def test_the_browser_row_names_the_browser_until_it_has_asked(self, probes):
        probes["write_location"]()
        (row,) = [p for p in setup.check() if p.key == "browser"]
        assert (row.state, row.why) == ("later", "Google Chrome asks you next time")
        probes["tcc"]["kTCCServiceAppleEvents"] = 2
        (row,) = [p for p in setup.check() if p.key == "browser"]
        assert row.state == "ok"

    def test_no_browser_row_for_a_browser_snoopy_cant_ask(self, probes):
        probes["browser"] = ("org.mozilla.firefox", "Firefox")
        probes["write_location"]()
        assert "browser" not in states(setup.check())

    def test_screen_recording_needs_a_reopen_once_asked(self, probes):
        probes["screen"] = False
        probes["write_location"]()
        assert states(setup.check({"screen"}))["screen"] == "reopen"

    def test_everything_granted(self, probes):
        probes["tcc"].update(kTCCServiceAppleEvents=2, kTCCServiceCalendar=2,
                             kTCCServiceMicrophone=2, kTCCServiceAudioCapture=2,
                             kTCCServiceCamera=2)
        probes["write_location"]()
        assert set(states(setup.check()).values()) == {"ok"}

    def test_location_denied_is_todo(self, probes):
        probes["location"] = {"status": "denied"}
        probes["write_location"]()
        assert states(setup.check())["location"] == "todo"


def test_done_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(setup, "_DONE", tmp_path / "d" / "setup_done")
    assert not setup.done()
    setup.mark_done()
    assert setup.done()
