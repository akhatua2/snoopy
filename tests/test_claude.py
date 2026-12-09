"""Tests for Claude collector — verifies JSONL transcript parsing + hook flow."""

import json
import time

import pytest

from snoopy.buffer import EventBuffer
from snoopy.collectors.claude import ClaudeCollector, parse_transcript
from snoopy.db import Database


@pytest.fixture
def db(tmp_path):
    d = Database(path=tmp_path / "test.db")
    d.open()
    yield d
    d.close()


@pytest.fixture
def buf(db):
    return EventBuffer(db)


class _FakeWatch:
    """Stands in for FSEvents: reports exactly the changes a test names."""
    last: "_FakeWatch | None" = None

    def __init__(self, root, suffix, latency):
        self.changed: set[str] = set()
        self.rescan = False
        _FakeWatch.last = self

    def start(self):
        return True

    def take(self):
        out = (self.changed, self.rescan)
        self.changed, self.rescan = set(), False
        return out

    def stop(self):
        pass


@pytest.fixture(autouse=True)
def fake_watch(monkeypatch):
    monkeypatch.setattr("snoopy.collectors._fswatch.Watcher", _FakeWatch)


def _report(*paths):
    assert _FakeWatch.last is not None
    _FakeWatch.last.changed |= {str(p) for p in paths}


def _write_transcript(path, entries):
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


class TestParseTranscript:
    def test_a_workflow_agents_turns_are_briefs_not_prompts(self, tmp_path):
        transcript = tmp_path / "workflow-agent-a00114ead4e.jsonl"
        _write_transcript(transcript, [{
            "type": "user", "timestamp": "2026-12-05T10:00:00.000Z",
            "message": {"role": "user", "content": "[Workflow harness] do the task"}}])
        events, _ = parse_transcript(transcript)
        assert [e["message_type"] for e in events] == ["agent"]
        assert events[0]["agent_id"] == "a00114ead4e"

    def test_parses_user_and_assistant_messages(self, tmp_path):
        """Parse a transcript with a user message and an assistant response
        containing text + tool_use blocks. Should produce 3 events:
        1 user, 1 assistant_text, 1 tool_use."""

        transcript = tmp_path / "session-abc.jsonl"
        _write_transcript(transcript, [
            {
                "type": "user",
                "timestamp": "2026-02-25T10:00:00.000Z",
                "message": {"role": "user", "content": "list files in /tmp"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-02-25T10:00:01.000Z",
                "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "Let me list the files."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "ls /tmp"}},
                ]},
            },
        ])

        events, offset = parse_transcript(transcript)

        assert len(events) == 3
        assert events[0]["message_type"] == "user"
        assert events[1]["message_type"] == "assistant_text"
        assert events[2]["message_type"] == "tool_use:Bash"
        assert events[2]["content_preview"] == "ls /tmp"
        assert offset > 0

    def test_incremental_parsing_with_offset(self, tmp_path):
        """Write 2 entries, parse to get offset. Append 1 more, parse from offset.
        Should only return the new entry."""

        transcript = tmp_path / "session-inc.jsonl"
        _write_transcript(transcript, [
            {"type": "user", "timestamp": "2026-02-25T10:00:00Z", "message": {"content": "hello"}},
            {"type": "user", "timestamp": "2026-02-25T10:00:01Z", "message": {"content": "world"}},
        ])

        events1, offset1 = parse_transcript(transcript)
        assert len(events1) == 2

        with open(transcript, "a") as f:
            entry = {"type": "user", "timestamp": "2026-02-25T10:00:02Z",
                     "message": {"content": "new"}}
            f.write(json.dumps(entry) + "\n")

        events2, offset2 = parse_transcript(transcript, since_offset=offset1)
        assert len(events2) == 1
        assert events2[0]["content_preview"] == "new"


class TestClaudeCollector:
    def test_first_run_skips_then_collects_new(self, buf, db, tmp_path, monkeypatch):
        """First run indexes existing transcripts without importing.
        Appending a new entry after that should be collected on the next run."""

        projects_dir = tmp_path / "projects" / "my-project"
        projects_dir.mkdir(parents=True)
        monkeypatch.setattr("snoopy.config.CLAUDE_PROJECTS_DIR", tmp_path / "projects")

        transcript = projects_dir / "session-abc.jsonl"
        _write_transcript(transcript, [
            {"type": "user", "timestamp": "2026-02-25T10:00:00Z", "message": {"content": "first"}},
        ])

        c = ClaudeCollector(buf, db)
        c.setup()

        # First run: indexes files but doesn't import
        c.collect()
        buf.flush()
        assert db.count("claude_events") == 0

        # Append a new entry and collect again
        time.sleep(0.05)
        with open(transcript, "a") as f:
            entry = {"type": "user", "timestamp": "2026-02-25T10:00:01Z",
                     "message": {"content": "second"}}
            f.write(json.dumps(entry) + "\n")
        _report(transcript)

        c.collect()
        buf.flush()
        assert db.count("claude_events") == 1


def _append(path, ts, text):
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "timestamp": ts, "message": {"content": text}}) + "\n")


class TestClaudeCollectorWatching:
    def _indexed(self, buf, db, tmp_path, monkeypatch, names):
        root = tmp_path / "projects" / "p"
        root.mkdir(parents=True)
        monkeypatch.setattr("snoopy.config.CLAUDE_PROJECTS_DIR", tmp_path / "projects")
        paths = [root / n for n in names]
        for p in paths:
            _append(p, "2026-02-25T10:00:00Z", "old")
        c = ClaudeCollector(buf, db)
        c.setup()
        c.collect()  # first run: indexes, imports nothing
        time.sleep(0.05)  # so appends get a newer mtime
        return c, paths

    def test_reads_only_the_transcripts_fsevents_reported(self, buf, db, tmp_path, monkeypatch):
        c, (a, b) = self._indexed(buf, db, tmp_path, monkeypatch, ["a.jsonl", "b.jsonl"])
        _append(a, "2026-02-25T10:00:01Z", "in a")
        _append(b, "2026-02-25T10:00:02Z", "in b")
        _report(a)
        c.collect()
        buf.flush()
        assert [r[0] for r in db.query("SELECT content_preview FROM claude_events")] == ["in a"]

    def test_walks_the_folder_when_fsevents_lost_track(self, buf, db, tmp_path, monkeypatch):
        c, (a, b) = self._indexed(buf, db, tmp_path, monkeypatch, ["a.jsonl", "b.jsonl"])
        _append(b, "2026-02-25T10:00:02Z", "in b")
        assert _FakeWatch.last is not None
        _FakeWatch.last.rescan = True
        c.collect()
        buf.flush()
        assert [r[0] for r in db.query("SELECT content_preview FROM claude_events")] == ["in b"]

    def test_forgets_a_transcript_reported_deleted(self, buf, db, tmp_path, monkeypatch):
        c, (a,) = self._indexed(buf, db, tmp_path, monkeypatch, ["a.jsonl"])
        a.unlink()
        _report(a)
        c.collect()
        assert str(a) not in json.loads(c.get_watermark())
