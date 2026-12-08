import datetime as dt

from snoopy.collectors.chats import clean_slack_text, slack_messages, slack_sent_at

SEEN = dt.datetime(2026, 12, 7, 20, 0).timestamp()


def at(y, mo, d, h, mi, s=0):
    return dt.datetime(y, mo, d, h, mi, s).timestamp()


def test_slack_time_labels_are_read_relative_to_when_seen():
    assert slack_sent_at("Today at 1:20:56 PM", SEEN) == at(2026, 12, 7, 13, 20, 56)
    assert slack_sent_at("Yesterday at 5:51 PM", SEEN) == at(2026, 12, 6, 17, 51)
    assert slack_sent_at("Nov 30th at 1:05:11 PM", SEEN) == at(2026, 11, 30, 13, 5, 11)
    assert slack_sent_at("Today at 12:54:15 PM. Open in channel", SEEN) == \
        at(2026, 12, 7, 12, 54, 15)
    assert slack_sent_at("Today at 12:10 AM", SEEN) == at(2026, 12, 7, 0, 10)
    assert slack_sent_at("Dec 30th at 9:00 AM", at(2027, 1, 2, 9, 0)) == at(2026, 12, 30, 9, 0)
    assert slack_sent_at("", SEEN) is None


def test_reply_counts_and_stray_times_are_not_part_of_the_message():
    assert clean_slack_text("sounds good\nLast reply today at 11:29 AM") == "sounds good"
    assert clean_slack_text("ok\n3 replies\nView thread") == "ok"


def test_the_same_message_in_two_snapshots_has_one_key(monkeypatch):
    from snoopy import config
    monkeypatch.setattr(config, "USER_NAMES", {"Arpan"})  # not this Mac's account name
    snap = {"workspace": "LTI", "channel_name": "! Daniel Fried (DM)",
            "messages": [{"sender": "Arpan", "text": "hi", "timestamp": "Today at 1:18:42 PM"}]}
    later = dict(snap, channel_name="Daniel Fried (DM)")
    a, = slack_messages(snap, SEEN)
    b, = slack_messages(later, SEEN + 600)
    va, vb = dict(zip(a.columns, a.values)), dict(zip(b.columns, b.values))
    assert va["key"] == vb["key"]
    assert va["chat"] == "Daniel Fried (DM) (LTI)" and va["from_me"] == 1


def test_views_that_arent_a_chat_are_skipped():
    msgs = [{"sender": "x", "text": "y", "timestamp": "Today at 1:00 PM"}]
    assert slack_messages({"channel_name": "Threads", "messages": msgs}, SEEN) == []
    assert slack_messages({"channel_name": "", "messages": msgs}, SEEN) == []


from snoopy.collectors.chats import whatsapp_messages  # noqa: E402


def _rows(data, seen=SEEN):
    return [dict(zip(e.columns, e.values)) for e in whatsapp_messages(data, seen)]


def test_whatsapp_messages_say_who_what_and_when():
    rows = _rows({"chat_name": "‪~ Ayush, ~ Nirvan & ~ Shreyans", "messages": [
        {"text": "Use WhatsApp on your phone to see older messages.", "type": "system"},
        {"text": "Yesterday", "type": "date_separator"},
        {"text": "Message from Maybe Shreyans Sethi, Yoo, ok, 8:01 AM, Received in x"},
        {"text": "Today", "type": "date_separator"},
        {"text": "Replying to Maybe Shreyans.\nYour message, yeah, 4:44 PM, Sent to x, Delivered"
                 ".\nQuoted message.\nold"},
        {"text": "Photo from Dad, 1:13 AM, Received in x"},
        {"text": "message, Wbu?, November26,2025at7:46 PM, Received from + 9 7 1,5 6"},
    ]})
    assert rows[0]["chat"] == "Ayush, Nirvan & Shreyans"
    got = [(r["sender"], r["text"], r["sent_at"], r["from_me"]) for r in rows]
    assert got == [
        ("Shreyans Sethi", "Yoo, ok", at(2026, 12, 6, 8, 1), 0),
        ("You", "yeah", at(2026, 12, 7, 16, 44), 1),
        ("Dad", "[photo]", at(2026, 12, 7, 1, 13), 0),
        ("+97156", "Wbu?", at(2025, 11, 26, 19, 46), 0),
    ]


from snoopy.collectors.chats import instagram_messages  # noqa: E402


def test_instagram_dms_come_out_of_the_page_once_each():
    page = [{"type": "heading", "text": "me_handle"},
            {"type": "button", "text": "Conversation information"},
            {"type": "text", "text": "1:54 PM"},
            {"type": "text", "text": "Sid Sharma"},
            {"type": "link", "text": "Open the profile page of sid_19"},
            {"type": "text", "text": "drjacob Clip"},
            {"type": "link", "text": "drjacob"},
            {"type": "link", "text": "drjacob drjacob"},
            {"type": "text", "text": "Message actions"},
            {"type": "text", "text": "React to message from sid_19"},
            {"type": "text", "text": "See more options for message from sid_19"},
            {"type": "text", "text": "lol same"},
            {"type": "text", "text": "See more options for message from me_handle"}]
    url = "https://www.instagram.com/direct/t/123/"
    rows = [dict(zip(e.columns, e.values)) for e in instagram_messages(url, page, SEEN)]
    assert [(r["sender"], r["text"], r["from_me"]) for r in rows] == [
        ("sid_19", "[shared clip from drjacob]", 0), ("You", "lol same", 1)]
    assert rows[0]["sent_at"] == at(2026, 12, 7, 13, 54) and rows[0]["chat"] == "sid_19"
    no_header = page[:2] + page[11:]
    later = [dict(zip(e.columns, e.values))
             for e in instagram_messages(url, no_header, SEEN + 60)]
    assert later[0]["key"] == rows[1]["key"]  # same message, no time header in view


def test_instagram_sender_names_stay_out_of_the_text():
    """A name sits next to the profile link only on a run's first message;
    later messages (and later pages) show it bare."""
    end = {"type": "text", "text": "See more options for message from ano_de"}
    first = [{"type": "heading", "text": "me_handle"},
             {"type": "button", "text": "Conversation information"},
             {"type": "text", "text": "Kai Ito"},
             {"type": "link", "text": "Open the profile page of kai_77"},
             {"type": "text", "text": "Agreed"},
             {"type": "text", "text": "See more options for message from kai_77"}]
    later = [first[0], first[1],
             {"type": "text", "text": "GIF"}, {"type": "text", "text": "Kai Ito"},
             {"type": "text", "text": "See more options for message from kai_77"},
             {"type": "text", "text": "Ano De"},  # spells the handle: a name too
             {"type": "text", "text": "His last name is fried"}, end]
    url = "https://www.instagram.com/direct/t/456/"
    assert [e.values[4] for e in instagram_messages(url, first, SEEN)] == ["Agreed"]
    assert [e.values[4] for e in instagram_messages(url, later, SEEN)] == [
        "GIF", "His last name is fried"]


def test_slack_badges_dont_make_a_second_copy():
    """A reply also sent to the channel reads "replied to a thread:" above
    the text in the channel, and without it in the thread."""
    from snoopy.collectors.chats import clean_slack_text
    body = "I have to somehow prove it"
    assert clean_slack_text("replied to a thread:\n" + body) == body
    assert clean_slack_text("Pinned by\nreplied to a thread:\n" + body) == body
    assert clean_slack_text("APP\nEmail from\nStatus") == "Email from\nStatus"
    assert clean_slack_text("APP is down") == "APP is down"
    assert clean_slack_text("Pinned by") == ""


def test_stale_today_label_after_midnight_is_yesterday():
    # Slack left open since the evening still says "Today" at 12:20 AM
    seen = at(2026, 12, 8, 0, 20)
    assert slack_sent_at("Today at 11:25 AM", seen) == at(2026, 12, 7, 11, 25)
    assert slack_sent_at("Today at 12:10 AM", seen) == at(2026, 12, 8, 0, 10)


def test_instagram_weekday_is_never_today():
    from snoopy.collectors.chats import _ig_time
    seen = at(2026, 12, 7, 15, 0)  # a Monday
    assert _ig_time("Mon 9:00 AM", seen) == at(2026, 11, 30, 9, 0)
    assert _ig_time("4:00 PM", seen) == at(2026, 12, 6, 16, 0)


def test_slack_threads_view_uses_each_messages_own_chat():
    seen = dt.datetime(2026, 12, 8, 8, 40).timestamp()
    data = {"workspace": "LTI", "channel_name": "Threads", "messages": [
        {"sender": "Arpan", "text": "I would like to join.", "chat": "dfried-projects (Channel)",
         "timestamp": "Today at 8:19:27 AM. Open in channel"},
        {"sender": "Arpan", "text": "sounds great", "chat": "Daniel Fried (DM)",
         "timestamp": "Yesterday at 1:24:16 PM. Open in channel"},
        {"sender": "Arpan", "text": "no chat named", "timestamp": "Today at 8:20 AM"}]}
    rows = [e.values for e in slack_messages(data, seen)]
    assert [r[2] for r in rows] == ["dfried-projects (Channel) (LTI)", "Daniel Fried (DM) (LTI)"]


def test_last_reply_copies_are_removed_or_cleaned():
    from snoopy.collectors.chats import slack_noise_fixes
    day = 86400
    rows = [
        (1, "proj", "Ana", "paper accepted", 10 * day, "slack|proj|Ana|1|paper accepted"),
        (2, "proj", "Ana", "paper accepted\nLast reply 1 day ago", 10 * day + 60, "k2"),
        (3, "proj", "Ana", "ok\nLast reply 3 days ago", 20 * day, "slack|proj|Ana|3|ok\nLast"),
        (4, "proj", "Ana", "ok", 2 * day, "slack|proj|Ana|4|ok"),
    ]
    drop, fix = slack_noise_fixes(rows)
    assert drop == [2]                       # a copy of row 1
    assert fix == [("ok", "slack|proj|Ana|3|ok", 3)]   # an "ok" weeks after another is its own


def test_a_last_reply_label_alone_is_no_message():
    from snoopy.collectors.chats import clean_slack_text
    assert clean_slack_text("Last reply 2 days ago") == ""
    assert clean_slack_text("see you\nLast reply just now") == "see you"


def test_discord_messages_say_who_what_and_when():
    from snoopy.collectors.chats import discord_messages
    data = {"window": "@Zed - Discord", "owner": "Kugel", "messages": [
        {"title": "Zed , hi , there , 7:18 PM", "when": "Saturday, November 2, 2024 at 7:18 PM"},
        {"title": "Kugel , hey , 7:19 PM", "when": "Saturday, November 2, 2024 at 7:19 PM"},
        {"title": "broken", "when": ""}]}
    rows = [dict(zip(e.columns, e.values)) for e in discord_messages(data, 1.8e9)]
    assert [(r["chat"], r["sender"], r["text"], r["from_me"]) for r in rows] == [
        ("@Zed", "Zed", "hi , there", 0), ("@Zed", "Kugel", "hey", 1)]
    import datetime as dt
    assert dt.datetime.fromtimestamp(rows[0]["sent_at"]) == dt.datetime(2024, 11, 2, 19, 18)
