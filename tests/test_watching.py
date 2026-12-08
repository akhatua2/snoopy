from snoopy.understand.watching import from_title, playing


def _page(*lines):
    return [{"type": k, "text": t} for k, t in lines]


def test_netflix_names_the_show_and_episode():
    page = _page(("button", "Back to Browse"), ("heading", "Arrested Development"),
                 ("text", 'S1:E22 "Let \'Em Eat Cake"'))
    assert playing("https://www.netflix.com/watch/70133704?trackId=1", page) == \
        "Arrested Development S1 E22 · Let 'Em Eat Cake"


def test_hbo_episode_or_movie():
    ep = _page(("heading", "Winterfell"),
               ("text", "Game of Thrones, Season 8 Episode 1, Winterfell"))
    assert playing("https://www.hbomax.com/video/watch/9592", ep) == \
        "Game of Thrones S8 E1 · Winterfell"
    movie = _page(("button", "Exit Playback"), ("heading", "Dune: Part Two"))
    assert playing("https://www.hbomax.com/video/watch/1", movie) == "Dune: Part Two"
    assert from_title("The Big Bang Theory, Season 3 Episode 19, The Wheaton Recurrence") == \
        "The Big Bang Theory S3 E19 · The Wheaton Recurrence"


def test_hulu_takes_what_plays_not_whats_up_next():
    page = _page(("text", "Percy Jackson and the Olympians"), ("text", "S3 E3"), ("text", "-"),
                 ("text", "I Learn How to Grow Zombies"), ("text", "UP NEXT"),
                 ("text", "Percy Jackson and the Olympians"), ("text", "S3 E4"))
    assert playing("https://www.hulu.com/watch/aa89", page) == \
        "Percy Jackson and the Olympians S3 E3 · I Learn How to Grow Zombies"


def test_pages_that_arent_players_say_nothing():
    assert playing("https://www.netflix.com/browse", _page(("heading", "Home"))) == ""
    assert playing("https://example.com/watch", _page(("heading", "x"))) == ""


def test_hulu_up_next_card_alone_is_not_what_plays():
    up_next_first = _page(("text", "UP NEXT"), ("text", "Percy Jackson and the Olympians"),
                          ("text", "S3 E4"), ("text", "-"), ("text", "We Visit the Junkyard"))
    assert playing("https://www.hulu.com/watch/a", up_next_first) == ""
    no_title = _page(("text", "Percy Jackson and the Olympians"), ("text", "S3 E3"),
                     ("text", "-"), ("text", "UP NEXT"))
    assert playing("https://www.hulu.com/watch/a", no_title) == \
        "Percy Jackson and the Olympians S3 E3"
