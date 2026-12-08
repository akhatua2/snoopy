

def test_eyes_follow_a_point():
    from snoopy import cat_icon
    assert cat_icon.look_at(0, 0) == (0.0, 0.0)
    gx, gy = cat_icon.look_at(-500, -500)          # far down-left: full tilt
    assert gx < 0 and gy > 0 and abs(gx) <= 18 and abs(gy) <= 14
    assert cat_icon.look_at(30, 0)[0] < cat_icon.look_at(400, 0)[0]   # near pulls less
    assert all(v % 3 == 0 for v in cat_icon.look_at(123, -77))       # few steps
    p = cat_icon.pose(cat_icon.IDLE, 2.0, gaze=(9.0, -6.0))
    assert (p.gaze_dx, p.gaze_dy) == (9.0, -6.0)
    assert cat_icon.pose(cat_icon.SLEEP, 2.0, gaze=(9.0, -6.0)).eyes_closed
