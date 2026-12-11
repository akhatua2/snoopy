from snoopy import config, switches
from snoopy.collectors import camera


def test_the_knob_cat_sinks_asleep_and_peeks_back_up():
    assert switches.cat_pose(True, 99).eyes_closed is False
    assert switches.cat_pose(True, 99).head_dy == 0
    sinking = switches.cat_pose(False, switches.DROWSE_S / 2)
    assert 0 < sinking.head_dy < switches.ASLEEP_DY
    asleep = switches.cat_pose(False, 5)
    assert asleep.eyes_closed and asleep.zs == ()
    assert asleep.head_dy >= switches.ASLEEP_DY - 10  # down to its ear tips
    woken = switches.cat_pose(True, 0.05)
    assert woken.eyes_closed and woken.head_dy > 100  # still low, eyes shut
    assert switches.cat_pose(True, switches.POP_S * 0.8).head_dy < 0  # overshoots up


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


def test_muting_screenshots_is_remembered(tmp_path, monkeypatch):
    from snoopy import senses
    monkeypatch.setattr(config, "SCREEN_OFF", tmp_path / ".screen-off")
    assert senses.screen_on()  # on by default
    senses.set_screen_on(False)
    assert not senses.screen_on()
    senses.set_screen_on(True)
    assert senses.screen_on()


def test_a_muted_camera_keeps_its_place(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CAMERA_ON", tmp_path / ".camera-on")
    monkeypatch.setattr(config, "CAMERA_KNOWN", tmp_path / ".camera-known")
    assert not camera.camera_known()  # never turned on: not shown
    camera.set_camera_on(True)
    camera.set_camera_on(False)
    assert camera.camera_known()  # muted, still shown to turn back on


def test_each_tap_goes_to_the_button_it_landed_on():
    b = switches.SenseButtons.alloc().initWithOrigin_((0, 0))
    b.set_state(True, True, True, True, animate=False)
    assert [b.zone(b.centre(i)) for i in range(3)] == ["snoopy", "screen", "camera"]
    b.set_state(True, True, True, False, animate=False)  # camera never allowed
    assert b.width() < switches.buttons_width(3) and b.zone(b.centre(1)) == "screen"
    b.set_state(False, True, True, True, animate=False)
    assert b.zone(b.centre(1)) == "snoopy"  # while off, any tap wakes Snoopy


def test_the_button_cat_glances_at_what_you_mute_and_sinks():
    b = switches.SenseButtons.alloc().initWithOrigin_((0, 0))
    b.set_state(True, True, True, True, animate=False)
    b.set_state(True, False, True, True, animate=True)
    dx, _at = b.glance
    assert dx > 0  # toward the screen button, right of the cat
    import time
    later = b._cat_pose(time.monotonic() + 5)
    assert later.head_dy == switches.BUTTON_DUCK  # down to its ear tips
    b.set_state(True, True, True, True, animate=False)
    assert b._cat_pose(time.monotonic() + 5).head_dy == 0


def test_the_menu_bar_cat_sinks_to_its_ear_tips_and_pops_back():
    from snoopy.cat_icon import Pose
    assert switches.duck_pose(Pose(), True, 99).head_dy == switches.DUCK
    assert switches.duck_pose(Pose(), False, 99).head_dy == 0
    halfway = switches.duck_pose(Pose(), True, switches.DUCK_S / 2).head_dy
    assert 0 < halfway < switches.DUCK
