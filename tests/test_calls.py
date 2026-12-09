from snoopy.calls import END_S, START_S, CallWatch, on_mic, still_on, window_open


def win(owner, title, w=1200, h=800, layer=0):
    return {
        "kCGWindowOwnerName": owner,
        "kCGWindowName": title,
        "kCGWindowLayer": layer,
        "kCGWindowBounds": {"Width": w, "Height": h},
    }


CHROME = [("Google Chrome Helper (Aperitif)", "com.google.Chrome.helper")]
WA = [("‎WhatsApp", "net.whatsapp.WhatsApp")]
ZOOM = [("zoom.us", "us.zoom.xos")]
FT = [("avconferenced", "")]
MEET_TAB = [win("Google Chrome", "Meet - pnu-qzea-jeq")]
OTHER_TAB = [win("Google Chrome", "Inbox")]
WA_CALL = [win("‎WhatsApp", "‎Mango <3 - WhatsApp video call")]


def run(w, steps):
    """steps: (t, apps, windows, recording) -> answers"""
    return [w.see(*s) for s in steps]


def test_signals():
    assert on_mic("Meet", CHROME) and not on_mic("Meet", WA)
    assert not on_mic("Zoom", [("AudioHelper", "com.snoopy.audio-helper")])
    assert window_open("Meet", MEET_TAB) and not window_open("Meet", OTHER_TAB)
    assert window_open("WhatsApp", WA_CALL)
    assert not window_open("WhatsApp", [win("‎WhatsApp", "‎WhatsApp")])
    assert window_open("Zoom", [win("zoom.us", "zoom share toolbar window", 300, 60, 3)])
    assert not window_open("Zoom", [win("zoom.us", "Settings")])
    # a Meet tab left open after the call doesn't keep it going
    assert not still_on("Meet", [], MEET_TAB)
    assert still_on("Meet", CHROME, OTHER_TAB)
    assert still_on("WhatsApp", [], WA_CALL)


def test_meet_start_and_stop():
    w = CallWatch()
    assert run(w, [(0, CHROME, MEET_TAB, False), (START_S, CHROME, OTHER_TAB, False)]) == [
        None,
        "start",
    ]
    assert w.see(60, CHROME, OTHER_TAB, True) is None  # switched tabs, sharing
    assert w.see(62, [], MEET_TAB, True) is None  # left; tab still says Meet
    assert w.see(62 + END_S, [], MEET_TAB, True) == "stop"


def test_mic_without_the_call_window_is_not_a_call():
    w = CallWatch()
    assert (
        run(w, [(t, WA, [win("‎WhatsApp", "‎WhatsApp")], False) for t in range(0, 30, 2)])
        == [None] * 15
    )
    assert run(w, [(t, CHROME, OTHER_TAB, False) for t in range(40, 80, 2)]) == [None] * 20


def test_facetime_and_a_dropped_connection():
    w = CallWatch()
    assert run(w, [(0, FT, [], False), (START_S, FT, [], False)]) == [None, "start"]
    assert w.see(45, FT, [], True) is None
    assert w.see(50, [], [], True) is None  # drop
    assert w.see(60, FT, [], True) is None  # back
    assert w.see(60 + END_S - 1, [], [], True) is None
    assert w.see(60 + END_S, [], [], True) == "stop"


def test_a_recording_you_started_stops_when_the_call_ends():
    w = CallWatch()
    assert run(
        w,
        [
            (0, ZOOM, [win("zoom.us", "Zoom Meeting")], True),
            (30, ZOOM, [], True),
            (40, [], [], True),
            (40 + END_S, [], [], True),
        ],
    ) == [None, None, None, "stop"]
    w = CallWatch()  # no call: left alone
    assert run(w, [(0, [], [], True), (100, [], [], True)]) == [None, None]


def test_you_stop_it_and_it_waits_for_the_next_call():
    w = CallWatch()
    assert run(w, [(0, CHROME, MEET_TAB, False), (START_S, CHROME, MEET_TAB, False)]) == [
        None,
        "start",
    ]
    w.stopped_by_you()
    assert w.see(60, CHROME, MEET_TAB, False) is None
    assert w.see(62, [], MEET_TAB, False) is None
    assert w.see(62 + END_S, [], MEET_TAB, False) is None  # over
    assert run(w, [(200, CHROME, MEET_TAB, False), (200 + START_S, CHROME, MEET_TAB, False)]) == [
        None,
        "start",
    ]
