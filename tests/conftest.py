import pytest

from snoopy import config


@pytest.fixture(autouse=True)
def _sft_in_tmp(tmp_path, monkeypatch):
    """Model calls in tests must never land in the real training data."""
    monkeypatch.setattr(config, "SFT_DIR", tmp_path / "sft")
