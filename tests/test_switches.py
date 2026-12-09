from snoopy import config, switches
from snoopy.collectors import camera


def test_the_knob_cat_falls_asleep_and_wakes():
    assert switches.cat_pose(True, 99).eyes_closed is False
    drowsy = switches.cat_pose(False, 0.5)
    assert not drowsy.eyes_closed and drowsy.blink < 1
    asleep = switches.cat_pose(False, 5)
    assert asleep.eyes_closed and asleep.zs == ()
    assert switches.cat_pose(True, 0.05).eyes_closed  # just woken: still shut


def test_the_knob_springs_across_and_settles():
    assert switches.spring(0) == 0 and switches.spring(1) == 1
    assert max(switches.spring(i / 100) for i in range(100)) > 1  # a small overshoot


def test_the_camera_switch_stops_photos(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CAMERA_ON", tmp_path / ".camera-on")
    assert not camera.camera_on()  # off by default
    camera.set_camera_on(True)
    assert camera.camera_on()
    camera.set_camera_on(False)
    assert not camera.camera_on()
    camera.set_camera_on(True)
    assert camera.camera_on()
