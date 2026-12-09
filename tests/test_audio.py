"""Tests for audio collector — verifies mic/speaker transition detection."""


import pytest

from snoopy.buffer import EventBuffer
from snoopy.collectors.audio import AudioCollector, _get_default_device, _is_device_running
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


class TestCoreAudioAPI:
    def test_can_find_default_devices(self):
        """Verify CoreAudio API works and can find the default input/output devices.
        Should return integer device IDs (or None if no audio hardware)."""
        input_dev = _get_default_device(is_input=True)
        output_dev = _get_default_device(is_input=False)
        # On any Mac with audio hardware, these should be valid IDs
        assert input_dev is None or isinstance(input_dev, int)
        assert output_dev is None or isinstance(output_dev, int)

    def test_can_query_device_running_state(self):
        """Query whether the default output device is currently running.
        Should return a bool without crashing."""
        output_dev = _get_default_device(is_input=False)
        if output_dev:
            result = _is_device_running(output_dev)
            assert isinstance(result, bool)


class TestAudioCollector:
    def test_only_logs_on_state_transitions(self, buf, db, monkeypatch):
        """Simulate mic going active → still active → inactive.
        Should produce exactly 2 events (active transition + inactive transition),
        not 3 (the middle 'still active' poll should be skipped)."""

        # Mock CoreAudio to simulate: inactive → active → active → inactive
        states = iter([True, True, False])

        monkeypatch.setattr(
            "snoopy.collectors.audio._is_device_running",
            lambda dev_id: next(states),
        )
        monkeypatch.setattr(
            "snoopy.collectors.audio._find_audio_process",
            lambda is_input: "zoom.us",
        )

        # collect() re-reads default devices each poll: mic only, fake id 42
        monkeypatch.setattr(
            "snoopy.collectors.audio._get_default_device",
            lambda is_input: 42 if is_input else None,
        )
        c = AudioCollector(buf, db)
        c._input_device = 42  # fake device ID
        c._output_device = None  # only test mic
        c._last_mic_active = False
        c._last_speaker_active = False
        c._last_mic_process = ""
        c._last_speaker_process = ""

        c.collect()  # inactive → active (logs)
        c.collect()  # active → active (skipped)
        c.collect()  # active → inactive (logs)
        buf.flush()

        assert db.count("audio_events") == 2

    def test_captures_process_name_on_activation(self, buf, db, monkeypatch):
        """When mic becomes active, the process using it (e.g. zoom.us) should
        be recorded in the event."""

        monkeypatch.setattr("snoopy.collectors.audio._is_device_running", lambda dev_id: True)
        monkeypatch.setattr(
            "snoopy.collectors.audio._find_audio_process", lambda is_input: "zoom.us"
        )

        c = AudioCollector(buf, db)
        c._input_device = 42
        c._output_device = None
        c._last_mic_active = False
        c._last_speaker_active = False
        c._last_mic_process = ""
        c._last_speaker_process = ""

        c.collect()
        buf.flush()

        # Verify the event has the process name
        cur = db._ensure_conn().execute(
            "SELECT device_type, is_active, process_name FROM audio_events"
        )
        row = cur.fetchone()
        assert row == ("microphone", 1, "zoom.us")


class _FakeCoreAudio:
    """Core Audio with a few devices: id -> (has input streams, running)."""

    def __init__(self, devices):
        self.devices = devices

    def AudioObjectGetPropertyDataSize(self, obj, addr, _qs, _q, size):
        from snoopy.collectors import audio as a
        sel = addr._obj.mSelector
        if sel == a.kAudioHardwarePropertyDevices:
            size._obj.value = 4 * len(self.devices)
            return 0
        if sel == a.kAudioDevicePropertyStreams:
            size._obj.value = 4 if self.devices[obj.value][0] else 0
            return 0
        return 1

    def AudioObjectGetPropertyData(self, obj, addr, _qs, _q, _size, out):
        from snoopy.collectors import audio as a
        sel = addr._obj.mSelector
        if sel == a.kAudioHardwarePropertyDevices:
            for i, dev in enumerate(self.devices):
                out[i] = dev
            return 0
        if sel == a.kAudioDevicePropertyDeviceIsRunningSomewhere:
            out._obj.value = int(self.devices[obj.value][1])
            return 0
        return 1


def test_a_mic_is_in_use_only_when_an_input_device_runs(monkeypatch):
    from snoopy.collectors import audio as a
    speakers, mic, headset = 50, 60, 70
    cases = [
        ({speakers: (False, True), mic: (True, False)}, False),  # music playing, mic idle
        ({speakers: (False, False), mic: (True, False), headset: (True, True)}, True),
        ({}, False),
    ]
    for devices, want in cases:
        monkeypatch.setattr(a, "_ca", _FakeCoreAudio(devices))
        assert a.any_input_running() is want
