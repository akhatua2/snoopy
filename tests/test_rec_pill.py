"""The record pill's states and drawing."""

from snoopy import rec_pill
from snoopy.rec_pill import IDLE, NUDGE, RECORDING, STOPPING, RecPill


def test_click_starts_then_stops_then_settles_to_idle():
    p = RecPill()
    assert p.click(0.0) == "start" and p.state == RECORDING
    assert p.click(5.0) == "stop" and p.state == STOPPING
    p.tick(5.0 + rec_pill.STOPPING_S - 0.01)
    assert p.state == STOPPING
    p.tick(5.0 + rec_pill.STOPPING_S)
    assert p.state == IDLE


def test_nudge_only_when_idle_and_gives_up():
    p = RecPill()
    assert p.nudge(0.0) and p.state == NUDGE
    p.tick(rec_pill.NUDGE_S)
    assert p.state == IDLE
    p.click(20.0)
    assert not p.nudge(21.0) and p.state == RECORDING


def test_clicking_the_nudge_records():
    p = RecPill()
    p.nudge(0.0)
    assert p.click(1.0) == "start" and p.state == RECORDING


def test_nudge_dot_breathes_without_a_ring():
    p = RecPill()
    p.nudge(0.0)
    sizes = {p.look(t / 10).dot for t in range(12)}
    assert min(sizes) == rec_pill.DOT_D and max(sizes) > rec_pill.DOT_D
    assert max(sizes) <= rec_pill.DOT_NUDGE_D


def test_bars_follow_levels_and_start_flat():
    p = RecPill()
    p.click(0.0)
    assert set(p.look(0.0).bars) == {rec_pill.BAR_MIN}
    p.push_level(1.0)
    bars = p.look(0.1).bars
    assert len(bars) == rec_pill.BARS
    assert bars[2] == rec_pill.BAR_MAX            # the newest sound is the middle
    assert bars[0] == bars[4] == rec_pill.BAR_MIN  # nothing before it yet
    for _ in range(12):
        p.push_level(0.0)                          # quiet again: falls back, smoothly
    assert p.look(0.2).bars[2] < rec_pill.BAR_MIN + 0.5
    p.push_level(0.4)
    assert p.levels[-1] == 0.4                     # a new sound shows at once


def test_recorder_can_start_and_stop_the_pill():
    p = RecPill()
    p.recording_changed(True, 0.0)
    assert p.state == RECORDING
    p.recording_changed(False, 3.0)
    assert p.state == STOPPING


def test_pill_fits_beside_the_cat():
    assert rec_pill.PILL_H <= rec_pill.IMAGE_H <= 24.0  # fits the menu bar
    assert 35 < rec_pill.pill_width() < 60


def test_render_makes_an_image_for_every_state():
    p = RecPill()
    looks = [p.look(0.0)]
    p.nudge(0.0); looks.append(p.look(0.3))
    p.click(1.0); p.push_level(0.7); looks.append(p.look(1.1))
    p.click(2.0); looks.append(p.look(2.1))
    for look in looks:
        img = rec_pill.render(look)
        assert img.size().height == rec_pill.IMAGE_H
        assert img.TIFFRepresentation() is not None
