"""Read-only access to other apps' live SQLite databases.

Opening the source DB with ``mode=ro`` reads a consistent WAL snapshot without
copying. The old approach copied the DB, then -wal, then -shm at different
moments while the owning app was writing. That produced intermittent
"database disk image is malformed" errors, and it copied hundreds of MB every
poll (Mail's Envelope Index is ~380 MB).

WAL readers never block the writer, so this is safe for Mail and Messages.
Chrome's History uses a rollback journal and holds an exclusive lock, so it
still needs a copy: ``snapshot`` makes one without writing the data again.
"""

import ctypes
import errno
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

_libc = ctypes.CDLL(None, use_errno=True)
_SIDECARS = ("-wal", "-shm", "-journal")


def connect_readonly(path: Path | str, timeout: float = 5.0) -> sqlite3.Connection:
    uri = f"file:{quote(str(path))}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def snapshot(src: Path | str) -> str:
    """A private copy of a database another app keeps locked, with its
    sidecar files, to read freely. Returns its path; the caller passes it to
    ``remove_snapshot``. Raises PermissionError without Full Disk Access."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        _clone(str(src), tmp)
        for suffix in _SIDECARS:
            if os.path.exists(str(src) + suffix):
                _clone(str(src) + suffix, tmp + suffix)
    except BaseException:
        remove_snapshot(tmp)
        raise
    return tmp


def remove_snapshot(tmp: str) -> None:
    for path in (tmp, *(tmp + s for s in _SIDECARS)):
        Path(path).unlink(missing_ok=True)


def _clone(src: str, dst: str) -> None:
    """Copy a file as an APFS clone. The clone shares the source's blocks, so
    it takes about a millisecond and writes nothing however big the file is.
    Chrome's History is ~60 MB and changes every few seconds while you
    browse; copying it for real wrote gigabytes an hour."""
    Path(dst).unlink(missing_ok=True)  # clonefile won't replace a file
    if _libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
        return
    err = ctypes.get_errno()
    if err in (errno.EPERM, errno.EACCES):
        raise PermissionError(err, os.strerror(err), src)
    shutil.copy2(src, dst)  # not APFS, or another volume: a real copy
