from snoopy.collectors.camera import due


def test_photo_on_unlock_then_every_interval():
    assert due(100.0, 0.0, screen_on=True, was_on=False, every=300) == "unlock"
    assert due(200.0, 100.0, screen_on=True, was_on=True, every=300) is None
    assert due(400.0, 100.0, screen_on=True, was_on=True, every=300) == "timer"


def test_no_photo_with_the_screen_off_or_turned_off():
    assert due(1000.0, 0.0, screen_on=False, was_on=True, every=300) is None
    assert due(1000.0, 0.0, screen_on=True, was_on=True, every=0) is None
