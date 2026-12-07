"""Read-only access to other apps' live SQLite databases.

Opening the source DB with ``mode=ro`` reads a consistent WAL snapshot without
copying. The old approach copied the DB, then -wal, then -shm at different
moments while the owning app was writing. That produced intermittent
"database disk image is malformed" errors, and it copied hundreds of MB every
poll (Mail's Envelope Index is ~380 MB).

WAL readers never block the writer, so this is safe for Mail and Messages.
Chrome's History uses a rollback journal and holds an exclusive lock, so it
still needs a copy (see browser.py).
"""

import sqlite3
from pathlib import Path
from urllib.parse import quote


def connect_readonly(path: Path | str, timeout: float = 5.0) -> sqlite3.Connection:
    uri = f"file:{quote(str(path))}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)
