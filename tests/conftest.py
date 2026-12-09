import pytest

from snoopy import config


@pytest.fixture(autouse=True)
def _sft_in_tmp(tmp_path, monkeypatch):
    """Model calls in tests must never land in the real training data."""
    monkeypatch.setattr(config, "SFT_DIR", tmp_path / "sft")


class _WalkEveryTime:
    """Stands in for the FSEvents watcher: every run walks the whole folder,
    the collector's own fallback when FSEvents loses track. Tests that are
    about the watching itself replace this with their own fake."""

    def __init__(self, root, suffix, latency):
        pass

    def start(self):
        return True

    def take(self):
        return set(), True

    def stop(self):
        pass


@pytest.fixture(autouse=True)
def _no_real_fsevents(monkeypatch):
    monkeypatch.setattr("snoopy.collectors._fswatch.Watcher", _WalkEveryTime)
