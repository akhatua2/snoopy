"""Tests for the location collector, which reads one fix from LocationHelper.app."""

import json
import os

import pytest

from snoopy.buffer import EventBuffer
from snoopy.collectors import location as loc_mod
from snoopy.collectors import permissions
from snoopy.collectors.location import LocationCollector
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


def _helper_writes(monkeypatch, result):
    """Stand in for `open -a LocationHelper.app`: write ``result`` to the
    output file the collector asked for (or nothing, for None)."""
    import subprocess

    def fake(cmd, **_kw):
        if result is not None:
            with open(cmd[-1], "w") as f:
                json.dump(result, f)
            fake.n += 1
            os.utime(cmd[-1], (1e9 + fake.n, 1e9 + fake.n))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    fake.n = 0
    monkeypatch.setattr(loc_mod.subprocess, "run", fake)
    monkeypatch.setattr(loc_mod, "_WAIT_S", 0.2)


@pytest.fixture
def collector(buf, db, tmp_path):
    c = LocationCollector(buf, db)
    c.setup()
    c._out = str(tmp_path / "loc.json")
    return c


_FIX = {"status": "ok", "latitude": 37.4262, "longitude": -122.159, "altitude": 42.0,
        "accuracy": 35.0, "address": "737 Campus Dr, Stanford, CA, United States",
        "locality": "Stanford", "admin_area": "CA", "country": "United States"}


class TestLocationCollector:
    def test_a_fix_is_stored_with_its_address(self, collector, buf, db, monkeypatch):
        _helper_writes(monkeypatch, _FIX)
        collector.collect()
        buf.flush()
        row = db._ensure_conn().execute(
            "SELECT latitude, longitude, accuracy_m, altitude_m, address, locality, "
            "admin_area, country, source FROM location_events").fetchone()
        assert row[0] == pytest.approx(37.4262) and row[1] == pytest.approx(-122.159)
        assert (row[2], row[3]) == (35.0, 42.0)
        assert row[4:] == ("737 Campus Dr, Stanford, CA, United States", "Stanford", "CA",
                           "United States", "snoopy")

    def test_refused_permission_is_reported(self, collector, buf, db, monkeypatch):
        _helper_writes(monkeypatch, {"status": "denied"})
        permissions.take()
        collector.collect()
        buf.flush()
        assert db.count("location_events") == 0
        assert permissions.take() == {("Location Services", "Snoopy Location"): False}

    def test_no_fix_or_no_answer_stores_nothing(self, collector, buf, db, monkeypatch):
        for result in ({"status": "unavailable"}, {"status": "ok"}, None):
            _helper_writes(monkeypatch, result)
            collector.collect()
        buf.flush()
        assert db.count("location_events") == 0

    def test_wifi_stored_when_it_changes(self, collector, buf, db, monkeypatch):
        monkeypatch.setattr(loc_mod, "router", lambda: "172.20.10.1")
        answers = [{**_FIX, "wifi": w} for w in ("Home Net", "Home Net", "Phone", "")]
        answers.append(_FIX)                  # an older helper says nothing about Wi-Fi
        for n, fix in enumerate(answers):
            _helper_writes(monkeypatch, fix)
            loc_mod.subprocess.run.n = n * 10   # each answer a newer file
            collector.collect()
        buf.flush()
        rows = db._ensure_conn().execute(
            "SELECT ssid, hotspot FROM wifi_events ORDER BY id").fetchall()
        assert rows == [("Home Net", 1), ("Phone", 1), ("", 0)]


def test_wifi_lines(tmp_path):
    import sqlite3

    from snoopy.understand import slices
    with Database(tmp_path / "t.db") as d:
        d.batch_insert("wifi_events", ["timestamp", "ssid", "hotspot"],
                       [(10.0, "Cafe", 0), (20.0, "Phone", 1), (30.0, "", 0)])
    conn = sqlite3.connect(tmp_path / "t.db")
    assert [t for _, t in slices._wifi(conn, 0, 100)] == [
        "Wi-Fi joined: Cafe", "Wi-Fi joined: Phone (a phone's hotspot)", "Wi-Fi: no network"]
