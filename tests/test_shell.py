"""Tests for shell collector — verifies incremental zsh_history parsing."""

import time

import pytest

from snoopy.buffer import EventBuffer
from snoopy.collectors.shell import ShellCollector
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


class TestShellCollector:
    def test_first_run_skips_then_collects_new(self, buf, db, tmp_path, monkeypatch):
        """First run skips existing history. New commands after that are collected."""
        hist = tmp_path / ".zsh_history"
        now = int(time.time())

        # Existing history (should be skipped on first run)
        with open(hist, "w") as f:
            f.write(f": {now - 60}:0;ls -la\n")
            f.write(f": {now - 30}:2;git status\n")

        monkeypatch.setattr("snoopy.config.ZSH_HISTORY", hist)

        c = ShellCollector(buf, db)
        c.setup()

        # First run: skips to end of file
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 0

        # Append a new command
        with open(hist, "a") as f:
            f.write(f": {now}:1;python main.py\n")

        # Second run: only the new command is collected
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 1


class TestShellRewrite:
    def _setup(self, buf, db, tmp_path, monkeypatch, lines):
        hist = tmp_path / ".zsh_history"
        hist.write_text("".join(lines))
        monkeypatch.setattr("snoopy.config.ZSH_HISTORY", hist)
        c = ShellCollector(buf, db)
        c.setup()
        return hist, c

    def test_trim_does_not_reingest(self, buf, db, tmp_path, monkeypatch):
        """zsh trimming the file (SAVEHIST) must not re-emit old commands."""
        lines = [f": {1000 + i}:0;cmd{i}\n" for i in range(50)]
        hist, c = self._setup(buf, db, tmp_path, monkeypatch, lines)
        with open(hist, "a") as f:
            f.write(": 2000:0;new1\n")
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 1

        # zsh rewrites: drops the oldest 40 lines, file shrinks, then appends one
        tmp = tmp_path / "h.new"
        tmp.write_text("".join(lines[40:]) + ": 2000:0;new1\n: 2001:0;new2\n")
        tmp.replace(hist)
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 2

    def test_rewrite_same_size_new_inode(self, buf, db, tmp_path, monkeypatch):
        hist, c = self._setup(buf, db, tmp_path, monkeypatch, [": 1000:0;aaaa\n"])
        tmp = tmp_path / "h.new"
        tmp.write_text(": 1000:0;aaaa\n: 1001:0;bbbb\n")
        tmp.replace(hist)
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 1

    def test_multiline_and_partial(self, buf, db, tmp_path, monkeypatch):
        hist, c = self._setup(buf, db, tmp_path, monkeypatch, [": 1000:0;ls\n"])
        with open(hist, "a") as f:
            f.write(": 1001:0;for x in 1 2\\\ndo echo $x\\\ndone\n: 1002:0;par")
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 1
        with open(hist, "a") as f:
            f.write("tial\n")
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 2

    def test_legacy_offset_watermark(self, buf, db, tmp_path, monkeypatch):
        hist = tmp_path / ".zsh_history"
        content = ": 1000:0;a\n: 1001:0;b\n"
        hist.write_text(content)
        monkeypatch.setattr("snoopy.config.ZSH_HISTORY", hist)
        db.set_watermark("shell", str(len(content)), 0)
        c = ShellCollector(buf, db)
        c.setup()
        tmp = tmp_path / "h.new"
        tmp.write_text(": 1001:0;b\n: 1002:0;c\n")
        tmp.replace(hist)
        c.collect()
        buf.flush()
        assert db.count("shell_events") == 1
