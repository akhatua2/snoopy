from snoopy.understand import coverage
from snoopy.understand.slices import Item, _project


def item(*logs):
    return Item(id="1:0", slice=1.0, text="t", who=[], apps=[], background=False,
                minutes=1, frames=[], continues=None, logs=[list(x) for x in logs])


def test_lines_no_item_used_are_misses():
    lines = [(100.0, "mail sent by Me: Lunch"),
             (110.0, "window: Mail | Inbox — 30s in front, 20s with your input"),
             (120.0, "searched: ollama structured outputs")]
    ms = coverage.slice_misses(lines, [item((100.0, "mail sent by Me: Lunch"))])
    assert [m["kind"] for m in ms] == ["search"]   # windows aren't checked


def test_one_message_used_covers_the_whole_chat():
    lines = [(100.0, "slack chat [design] Ana: first"),
             (101.0, "slack chat [design] Me: second"),
             (102.0, "whatsapp chat [Mom] Mom: call me"),
             (90.0, "(earlier in this slack chat, 9:00) [design] Ana: old")]
    ms = coverage.slice_misses(lines, [item((100.0, "slack chat [design] Ana: first"))])
    assert [m["line"] for m in ms] == ["whatsapp chat [Mom] Mom: call me"]


def test_project_name_without_a_cwd():
    assert _project("/Users/x/Desktop/snoopy/", None) == "snoopy"
    assert _project(None, "/p/ssh-3b41fc6c") == "remote"
