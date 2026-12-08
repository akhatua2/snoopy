"""The playing collector: which browser pages make sound, and for how long."""
from snoopy.collectors.playing import Spans, clean_title, parse

K = ("Google Chrome", "com.google.Chrome", "Hulu | Watch", "https://www.hulu.com/watch/a")


def test_a_stretch_is_written_when_it_stops():
    s = Spans(checkpoint_s=120)
    assert s.update(0, {K}) == []
    assert s.update(5, {K}) == []
    assert s.update(10, set()) == [(0, *K, 5)]  # last heard at 5


def test_a_long_stretch_is_written_in_pieces():
    s = Spans(checkpoint_s=120)
    out = []
    for t in range(0, 300, 5):
        out += s.update(t, {K})
    assert [(p[0], p[-1]) for p in out] == [(0, 120), (120, 120)]
    assert s.close(300) == [(240, *K, 55)]  # still open: up to when it was last seen


def test_asleep_in_between_ends_it_at_the_last_poll():
    s = Spans(checkpoint_s=1000, sleep_gap_s=30)
    s.update(0, {K})
    s.update(5, {K})
    assert s.update(3600, {K}) == [(0, *K, 5)]  # then starts afresh
    assert s.open[K] == [3600, 3600]


def test_tab_titles_come_out_of_their_labels():
    assert clean_title("Hulu | Watch - Audio playing") == "Hulu | Watch"
    assert clean_title("humans& Jobs - Inactive tab - 77.3 MB freed up") == "humans& Jobs"
    assert clean_title("Lo-fi - YouTube - Audio muted") == "Lo-fi - YouTube"


def test_the_browser_lists_only_non_private_tabs():
    out = "Hulu | Watch\thttps://www.hulu.com/watch/a\nPull requests\thttps://github.com/p\n"
    assert parse(out) == {"Hulu | Watch": "https://www.hulu.com/watch/a",
                          "Pull requests": "https://github.com/p"}
