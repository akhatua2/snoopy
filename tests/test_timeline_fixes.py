"""Collector fixes that keep the activity timeline honest.

- window rows no longer stretch across sleep or a dark display
- DarkWake maintenance cycles no longer log sleep/wake pairs
- remote (ssh) Claude sessions get a readable name
- message handles resolve to contact names without the Contacts prompt
"""

import json
import sqlite3
import time

import pytest

pytest.importorskip("Quartz")

from snoopy.buffer import EventBuffer
from snoopy.collectors import messages, system, window
from snoopy.collectors.claude import ClaudeCollector, parse_transcript, session_label, to_db
from snoopy.db import Database


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def buf(db):
    return EventBuffer(db)


def _rows(db, sql):
    return db._ensure_conn().execute(sql).fetchall()


# ── window durations ─────────────────────────────────────────────────────

class TestWindowDurations:
    @pytest.fixture
    def win(self, buf, db, monkeypatch):
        state = {"asleep": False}
        monkeypatch.setattr(window, "display_asleep", lambda: state["asleep"])
        monkeypatch.setattr(window, "_get_keyboard_idle", lambda: 1.0)
        monkeypatch.setattr(window, "_get_mouse_idle", lambda: 1.0)
        monkeypatch.setattr(window, "_get_display_for_window", lambda b: "")
        monkeypatch.setattr(window.WindowCollector, "_get_frontmost_window_info",
                            staticmethod(lambda pid=0: ("main.tex", {})))

        class WS:
            def activeApplication(self):
                return {"NSApplicationName": "Overleaf", "NSApplicationBundleIdentifier": "x",
                        "NSApplicationProcessIdentifier": 1}
        monkeypatch.setattr(window, "NSWorkspace",
                            type("NSW", (), {"sharedWorkspace": staticmethod(lambda: WS())}))
        clock = {"t": 1_000_000.0}
        monkeypatch.setattr(window.time, "time", lambda: clock["t"])
        c = window.WindowCollector(buf, db)
        c.setup()
        return c, clock, state

    def test_a_refused_tab_lookup_is_reported_until_allowed(self, win, monkeypatch):
        c, clock, _ = win
        monkeypatch.setattr(window.WindowCollector, "_get_frontmost_window_info",
                            staticmethod(lambda pid=0: ("", {})))
        monkeypatch.setattr(window, "_CHROMIUM_BUNDLE_IDS", {"x"})
        answer = {"v": ("", False)}
        monkeypatch.setattr(window, "_get_chromium_tab_title", lambda b: answer["v"])
        c._cycle_error = None
        c.collect()
        assert c._take_cycle_error() == "Needs Automation access: Overleaf"
        monkeypatch.setattr(window.WindowCollector, "_get_frontmost_window_info",
                            staticmethod(lambda pid=0: ("main.tex", {})))
        clock["t"] += 2
        c.collect()                                   # titled: nothing asked
        assert c._take_cycle_error() == "Needs Automation access: Overleaf"
        monkeypatch.setattr(window.WindowCollector, "_get_frontmost_window_info",
                            staticmethod(lambda pid=0: ("", {})))
        answer["v"] = ("Some tab", True)
        clock["t"] += 2
        c.collect()
        assert c._take_cycle_error() is None

    def test_sleep_gap_ends_the_row_at_the_last_poll(self, win, buf, db):
        c, clock, _ = win
        c.collect()
        for _ in range(5):
            clock["t"] += 2
            c.collect()
        clock["t"] += 6 * 3600  # lid closed overnight, same window on wake
        c.collect()
        clock["t"] += 2
        c._close_current(clock["t"])
        buf.flush()
        durations = [r[0] for r in _rows(db, "SELECT duration_s FROM window_events ORDER BY id")]
        assert durations == [10.0, 2.0]

    def test_dark_display_ends_the_row(self, win, buf, db):
        c, clock, state = win
        c.collect()
        clock["t"] += 20
        state["asleep"] = True
        c.collect()
        for _ in range(100):  # DarkWakes / idle with the display off
            clock["t"] += 2
            c.collect()
        buf.flush()
        assert [r[0] for r in _rows(db, "SELECT duration_s FROM window_events")] == [20.0]

    def test_a_long_stretch_in_one_window_is_written_as_it_goes(self, win, buf, db):
        c, clock, _ = win
        c.collect()
        for _ in range(150):  # five minutes in main.tex, no switch
            clock["t"] += 2
            c.collect()
        buf.flush()
        rows = _rows(db, "SELECT timestamp, duration_s, active_s FROM window_events ORDER BY id")
        assert [r[1] for r in rows] == [120.0, 120.0]          # the open part follows
        assert rows[1][0] == rows[0][0] + 120                  # back to back
        assert all(r[2] == r[1] for r in rows)                 # active the whole time



# ── sleep / wake ─────────────────────────────────────────────────────────

class TestSleepWake:
    @pytest.fixture
    def sysc(self, buf, db, monkeypatch):
        st = {"asleep": True, "idle": 9999.0}
        monkeypatch.setattr(system, "_is_screen_locked", lambda: True)
        monkeypatch.setattr(system, "display_asleep", lambda: st["asleep"])
        monkeypatch.setattr(system, "_input_idle_s", lambda: st["idle"])
        c = system.SystemCollector(buf, db)
        c.setup()
        c.collect()
        return c, st

    def test_darkwakes_collapse_into_one_sleep(self, sysc, buf, db):
        c, st = sysc
        start = c._last_poll_ts
        for i in range(40):  # one maintenance wake a minute, display off
            c._last_poll_ts = time.time() - 50
            c.collect()
        assert _rows(db, "SELECT COUNT(*) FROM system_events WHERE event_type='sleep'") == [(0,)]
        c._last_poll_ts = time.time() - 600
        st.update(asleep=False, idle=3.0)
        c.collect()
        buf.flush()
        rows = _rows(db, "SELECT event_type, timestamp FROM system_events "
                         "WHERE event_type IN ('sleep','wake') ORDER BY timestamp")
        assert [r[0] for r in rows] == ["sleep", "wake"]
        assert rows[0][1] <= start + 1
        assert rows[1][1] == pytest.approx(time.time() - 3, abs=2)

    def test_display_on_without_input_is_not_a_wake(self, sysc, buf, db):
        c, st = sysc
        c._last_poll_ts = time.time() - 600
        st.update(asleep=False, idle=9999.0)
        c.collect()
        buf.flush()
        assert _rows(db, "SELECT COUNT(*) FROM system_events WHERE event_type='wake'") == [(0,)]


# ── Claude session names ─────────────────────────────────────────────────

def _jsonl(path, entries):
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))


class TestClaudeSessions:
    ENTRIES = [
        {"type": "custom-title", "customTitle": "WSDM tracker", "sessionId": "s1"},
        {"type": "user", "timestamp": "2026-12-07T10:00:00Z", "sessionId": "s1",
         "cwd": "/home/me/wsdmcup/ledger", "message": {"content": "<command-name>/clear"}},
        {"type": "user", "timestamp": "2026-12-07T10:00:05Z", "sessionId": "s1",
         "cwd": "/home/me/wsdmcup/ledger", "message": {"content": "fix the score parser\nmore"}},
    ]

    def test_parser_emits_title_and_cwd(self, tmp_path):
        p = tmp_path / "s1.jsonl"
        _jsonl(p, self.ENTRIES)
        events, _ = parse_transcript(p)
        assert events[0]["message_type"] == "session_title"
        assert {e["cwd"] for e in events[1:]} == {"/home/me/wsdmcup/ledger"}
        rows, sessions = to_db(events)
        assert len(rows) == 2  # the title is not an event
        (sid, _, cwd, title, prompt, first, last), = sessions
        assert (title, cwd, prompt) == ("WSDM tracker", "/home/me/wsdmcup/ledger",
                                        "fix the score parser")
        assert last - first == 5

    def test_collector_fills_sessions_incrementally(self, buf, db, tmp_path, monkeypatch):
        projects = tmp_path / "projects" / "ssh-abc"
        projects.mkdir(parents=True)
        monkeypatch.setattr("snoopy.config.CLAUDE_PROJECTS_DIR", projects.parent)
        _jsonl(projects / "s1.jsonl", self.ENTRIES[:1])
        c = ClaudeCollector(buf, db)
        c.setup()  # backfill sees the title
        assert _rows(db, "SELECT title FROM claude_sessions") == [("WSDM tracker",)]
        c.collect()
        time.sleep(0.02)
        _jsonl(projects / "s1.jsonl", self.ENTRIES)
        c.collect()
        buf.flush()
        assert _rows(db, "SELECT cwd, first_prompt FROM claude_sessions") == [
            ("/home/me/wsdmcup/ledger", "fix the score parser")]
        assert _rows(db, "SELECT DISTINCT cwd FROM claude_events") == [
            ("/home/me/wsdmcup/ledger",)]

    @pytest.mark.parametrize("args,expected", [
        (("/p/ssh-abc", "/home/me", "WSDM tracker", "x"), "WSDM tracker"),
        (("/p/ssh-abc", "/home/me/wsdmcup/ledger", None, "x"), "ledger"),
        (("/p/ssh-abc", "/home/me", None, "fix the parser"), "fix the parser"),
        (("/p/-Users-me-Desktop-snoopy", "/Users/me", None, None), "snoopy"),
        (("/p/ssh-abc", None, None, None), "ssh-abc"),
    ])
    def test_session_label(self, args, expected):
        assert session_label(*args) == expected


# ── contacts ─────────────────────────────────────────────────────────────

class TestContacts:
    def _addressbook(self, root):
        src = root / "Sources" / "A"
        src.mkdir(parents=True)
        conn = sqlite3.connect(src / "AddressBook-v22.abcddb")
        conn.executescript("""
            CREATE TABLE ZABCDRECORD
                (Z_PK INTEGER, ZFIRSTNAME, ZLASTNAME, ZNICKNAME, ZORGANIZATION);
            CREATE TABLE ZABCDPHONENUMBER (ZOWNER INTEGER, ZFULLNUMBER);
            CREATE TABLE ZABCDEMAILADDRESS (ZOWNER INTEGER, ZADDRESS);
            INSERT INTO ZABCDRECORD VALUES
                (1, 'Ana', 'Lee', NULL, NULL), (2, NULL, NULL, NULL, 'Dentist');
            INSERT INTO ZABCDPHONENUMBER VALUES (1, '(650) 555-0134'), (2, '+1 412 555 0199');
            INSERT INTO ZABCDEMAILADDRESS VALUES (1, 'Ana@Example.com');
        """)
        conn.commit()
        conn.close()

    def test_handles_resolve_across_formats(self, tmp_path):
        self._addressbook(tmp_path)
        m = messages._build_contact_map(tmp_path)
        assert messages._resolve_phone("+16505550134", m) == "Ana Lee"
        assert messages._resolve_phone("ana@example.com", m) == "Ana Lee"
        assert messages._resolve_phone("4125550199", m) == "Dentist"
        assert messages._resolve_phone("+19995550000", m) == "+19995550000"

    def test_missing_addressbook_is_empty(self, tmp_path):
        assert messages._build_contact_map(tmp_path / "nope") == {}


# ── refused permissions ──────────────────────────────────────────────────

class TestRefusedPermissions:
    def test_a_helper_refused_accessibility_is_reported(self, monkeypatch):
        import subprocess

        from snoopy.collectors import permissions, whatsapp
        refused = subprocess.CompletedProcess([], 77, "", "no accessibility permission")
        monkeypatch.setattr(whatsapp.subprocess, "run", lambda *a, **k: refused)
        permissions.take()
        assert whatsapp._fetch_whatsapp() is None
        assert permissions.take() == {("Accessibility", "WhatsApp"): False}

    def test_message_names_one_permission_at_a_time(self):
        from snoopy.collectors import permissions
        msg = permissions.message({("Automation", "Google Chrome"),
                                   ("Accessibility", "WhatsApp")})
        assert msg == "Needs Accessibility access: WhatsApp"
        assert permissions.parse(msg) == ("Accessibility", "WhatsApp")
        assert permissions.parse("boom") is None
