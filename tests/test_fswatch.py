"""The FSEvents watcher reports changed files under a folder, by the path the
caller gave even when that path goes through a symlink."""

import time

from snoopy.collectors._fswatch import Watcher


def _wait_for(watch, want, timeout=10.0):
    seen: set[str] = set()
    deadline = time.time() + timeout
    while not want <= seen and time.time() < deadline:
        changed, _ = watch.take()
        seen |= changed
        time.sleep(0.05)
    return seen


def test_reports_changed_files_by_the_path_it_was_given(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    watch = Watcher(link, ".jsonl", latency=0.05)
    assert watch.start()
    try:
        time.sleep(0.2)  # the stream starts reporting from now
        (real / "a.jsonl").write_text("{}\n")
        (real / "notes.txt").write_text("x\n")
        seen = _wait_for(watch, {str(link / "a.jsonl")})
    finally:
        watch.stop()
    assert seen == {str(link / "a.jsonl")}


def test_stops_its_thread():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        watch = Watcher(Path(d), ".jsonl", latency=0.05)
        assert watch.start()
        watch.stop()
        assert watch._thread is not None and not watch._thread.is_alive()
