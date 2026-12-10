"""Photos and videos in your Photos library, from its database only.

The library's database (Photos.sqlite) has a row for every photo and video
your iPhone and Mac add, with when it was taken, where, which app saved it,
the "moment" Photos files it under ("Los Angeles", "Home") and the people
you've named in the People album. That is the one record Snoopy has of time
away from the Mac: a trip, a dinner, who you were with.

No image or video is ever opened, and the database is only read after it
changes. When the recorder starts it reads the days Low still reads
(slices.BACKFILL_DAYS); after that only what changed: photos added since the
last read (in the order Photos added them, so one that syncs days late is
still caught) and photos moved to Recently Deleted since then, which are
deleted here too. A name given in People after a photo was read isn't picked
up: in one month of a real library that was 2 faces of 534.

The format isn't documented, so anything that stops matching is reported as
this collector's error, never skipped quietly.
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
import time
from pathlib import Path

import snoopy.config as config
from snoopy.collectors._sqlite_ro import connect_readonly
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

APPLE_EPOCH = 978_307_200   # Photos counts seconds from 2001-01-01 UTC
_NO_PLACE = -180.0          # what Photos stores for "no location"

# kind: photo | video | screenshot (taken on the phone) | saved (from another app)
_CAMERA_APPS = {"Camera", "SpringBoard", None, ""}

_SELECT = """
SELECT a.ZUUID, a.ZDATECREATED, a.ZKIND, a.ZISDETECTEDSCREENSHOT, a.ZLATITUDE,
       a.ZLONGITUDE, x.ZIMPORTEDBYDISPLAYNAME, a.ZMOMENT, m.ZTITLE,
       (SELECT group_concat(DISTINCT coalesce(nullif(p.ZDISPLAYNAME, ''), p.ZFULLNAME))
          FROM ZDETECTEDFACE f JOIN ZPERSON p ON p.Z_PK = f.ZPERSONFORFACE
         WHERE f.ZASSETFORFACE = a.Z_PK AND coalesce(p.ZISMECONFIDENCE, 0) < 1
           AND coalesce(nullif(p.ZDISPLAYNAME, ''), p.ZFULLNAME, '') != '')
  FROM ZASSET a
  LEFT JOIN ZADDITIONALASSETATTRIBUTES x ON x.ZASSET = a.Z_PK
  LEFT JOIN ZMOMENT m ON m.Z_PK = a.ZMOMENT
 WHERE a.ZTRASHEDSTATE = 0 AND """
_SINCE = _SELECT + "a.ZDATECREATED >= ?"          # when the recorder starts
_ADDED = _SELECT + "a.Z_PK > ? AND a.Z_PK <= ?"   # added since the last read
_MARKS = "SELECT coalesce(max(Z_PK), 0), coalesce(max(ZTRASHEDDATE), 0) FROM ZASSET"
_TRASHED = ("SELECT ZUUID FROM ZASSET WHERE ZTRASHEDSTATE = 1"
            " AND ZTRASHEDDATE > ? AND ZTRASHEDDATE <= ?")

_UPSERT = """
INSERT INTO photo_events (timestamp, kind, source, latitude, longitude, moment, place,
                          people, key)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(key) DO UPDATE SET
    timestamp = excluded.timestamp, kind = excluded.kind, source = excluded.source,
    latitude = excluded.latitude, longitude = excluded.longitude,
    moment = excluded.moment, place = excluded.place, people = excluded.people
"""


def _kind(video, screenshot, source) -> str:
    if source not in _CAMERA_APPS:
        return "saved"
    if screenshot:
        return "screenshot"
    return "video" if video == 1 else "photo"


def rows_of(raw: list[tuple]) -> list[tuple]:
    """photo_events rows from the library's rows."""
    out = []
    for uuid, created, kind, shot, lat, lon, source, moment, place, people in raw:
        # App names can carry invisible direction marks ("\u200eWhatsApp").
        source = (source or "").strip("\u200e\u200f\u202a\u202b\u202c") or None
        if not uuid or created is None:
            raise ValueError("a photo without an id or a date")
        located = lat is not None and lon is not None and lat != _NO_PLACE and lon != _NO_PLACE
        out.append((created + APPLE_EPOCH, _kind(kind, shot, source), source or None,
                    lat if located else None, lon if located else None,
                    str(moment) if moment is not None else None, place or None,
                    ", ".join(sorted(set(people.split(",")))) if people else None, uuid))
    return out


def window_start(now: float) -> float:
    """The first moment Low still reads: midnight, BACKFILL_DAYS days ago."""
    from snoopy.understand.slices import BACKFILL_DAYS
    day = dt.date.fromtimestamp(now) - dt.timedelta(days=BACKFILL_DAYS)
    return dt.datetime.combine(day, dt.time()).timestamp()


def _stamp(path: Path) -> tuple | None:
    """What changes whenever Photos writes its database (it keeps a WAL)."""
    try:
        main = path.stat()
    except FileNotFoundError:
        return None
    wal = path.with_name(path.name + "-wal")
    w = wal.stat() if wal.exists() else None
    return (main.st_mtime_ns, main.st_size, w and w.st_mtime_ns, w and w.st_size)


class PhotosCollector(BaseCollector):
    name = "photos"
    interval = config.PHOTOS_INTERVAL

    def setup(self) -> None:
        self._stamp: tuple | None = None
        self._marks: tuple | None = None   # (newest row, newest deletion) read so far

    def collect(self) -> None:
        path = config.PHOTOS_DB
        stamp = _stamp(path)
        if stamp is None:
            return   # no Photos library on this Mac
        if stamp == self._stamp:
            return   # nothing written since the last look
        try:
            conn = connect_readonly(path)
            try:
                marks = conn.execute(_MARKS).fetchone()
                if self._marks is None:
                    since = window_start(time.time())
                    raw = conn.execute(_SINCE, (since - APPLE_EPOCH,)).fetchall()
                    gone: list[str] = []
                else:
                    since = None
                    raw = conn.execute(_ADDED, (self._marks[0], marks[0])).fetchall()
                    gone = [k for (k,) in conn.execute(_TRASHED, (self._marks[1], marks[1]))]
            finally:
                conn.close()
            rows = rows_of(raw)
        except PermissionError as e:
            self.soft_error(f"can't read the Photos library; Snoopy needs Full Disk Access ({e})")
            return
        except sqlite3.OperationalError as e:
            if "unable to open" in str(e) or "authorization" in str(e):
                self.soft_error("can't read the Photos library; Snoopy needs Full Disk Access")
            else:
                self.soft_error(f"couldn't read the Photos library ({e}); "
                                "its format may have changed")
            return
        except (sqlite3.Error, ValueError, TypeError) as e:
            self.soft_error(f"couldn't read the Photos library ({type(e).__name__}: {e}); "
                            "its format may have changed")
            return
        if rows:
            self.db.executemany(_UPSERT, rows)
        if since is not None:
            # Starting up: whatever was deleted while the recorder was off.
            keys = [r[-1] for r in rows]
            marks_in = ",".join("?" * len(keys))
            self.db.executemany("DELETE FROM photo_events WHERE timestamp >= ?"
                                + (f" AND key NOT IN ({marks_in})" if keys else ""),
                                [(since, *keys)])
        elif gone:
            self.db.executemany("DELETE FROM photo_events WHERE key = ?", [(k,) for k in gone])
        self._stamp, self._marks = stamp, tuple(marks)
        log.debug("[%s] %d photos and videos added, %d deleted", self.name, len(rows), len(gone))
