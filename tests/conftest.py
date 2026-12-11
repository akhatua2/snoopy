import pytest

from snoopy import config


@pytest.fixture(autouse=True)
def _sft_in_tmp(tmp_path, monkeypatch):
    """Model calls in tests must never land in the real training data."""
    monkeypatch.setattr(config, "SFT_DIR", tmp_path / "sft")
    # Nor read the real panel's switches: screenshots muted on this Mac
    # mustn't stop a test's screenshots.
    monkeypatch.setattr(config, "SCREEN_OFF", tmp_path / ".screen-off")
    monkeypatch.setattr(config, "CAMERA_KNOWN", tmp_path / ".camera-known")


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
