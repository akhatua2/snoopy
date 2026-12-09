"""Private copies of databases other apps keep locked."""
import ctypes
import errno
import sqlite3
import tempfile

import pytest

from snoopy.collectors import _sqlite_ro
from snoopy.collectors._sqlite_ro import remove_snapshot, snapshot


def _source(path):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY, url TEXT)")
    c.executemany("INSERT INTO visits (url) VALUES (?)", [("a",), ("b",)])
    c.commit()
    c.close()
    (path.parent / (path.name + "-journal")).write_bytes(b"")


class _FailingClone:
    """Stands in for libc when clonefile isn't possible."""

    def __init__(self, err):
        self.err = err

    def clonefile(self, *_):
        ctypes.set_errno(self.err)
        return -1


def test_snapshot_is_a_readable_copy_with_its_sidecars(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    src = tmp_path / "History"
    _source(src)
    tmp = snapshot(src)
    assert sqlite3.connect(tmp).execute("SELECT COUNT(*) FROM visits").fetchone() == (2,)
    assert (tmp_path / "tmp" / (tmp.rsplit("/", 1)[1] + "-journal")).exists()
    remove_snapshot(tmp)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_snapshot_copies_when_it_cant_clone(tmp_path, monkeypatch):
    monkeypatch.setattr(_sqlite_ro, "_libc", _FailingClone(errno.ENOTSUP))
    src = tmp_path / "History"
    _source(src)
    tmp = snapshot(src)
    assert sqlite3.connect(tmp).execute("SELECT COUNT(*) FROM visits").fetchone() == (2,)
    remove_snapshot(tmp)


def test_snapshot_without_access_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(_sqlite_ro, "_libc", _FailingClone(errno.EPERM))
    src = tmp_path / "History"
    _source(src)
    with pytest.raises(PermissionError):
        snapshot(src)
    assert list((tmp_path / "tmp").iterdir()) == []
