"""The understanding worker: reads the screen and labels your day as you go.

Every pass (`UNDERSTAND_INTERVAL`, 90 s) it does two things, cheapest first:

1. Notes. Runs of frames that are ready (you moved on, the run is full, or
   it has waited `NOTE_OPEN_WAIT_S`) are read by the model, one call each.
2. Sessions. Today's sessions are rebuilt from the window log. A finished
   session (no activity for `SESSION_GAP_S`) is labelled once, after its
   frames are noted; the session you're in now gets a provisional label at
   most every `SESSION_RELABEL_S`, which the final one replaces.

3. Rows. Today's threads (one per person, channel, project or page; see
   snoopy.understand.day) are grouped by one call into the few rows of the
   Today timeline, at once when a new thread appears, otherwise at most every
   `SESSION_RELABEL_S`. A small copy of each screenshot a row shows is
   kept for good, and past days without rows get them, one day per pass.
   Without an API key
the worker does nothing. After a failed call it waits `_BACKOFF_S` before
trying again, so a bad key or an outage costs one request, not one per pass.
"""

from __future__ import annotations

import datetime as dt
import logging
import sqlite3
import time

import snoopy.config as config
from snoopy import journal
from snoopy.collectors.base import BaseCollector
from snoopy.db import connect
from snoopy.understand import day, high, ledger, mail, mid, notes, people, slices, story
from snoopy.understand.provider import get_provider
from snoopy.understand.recover import failed, worked

log = logging.getLogger(__name__)

_BACKOFF_S = 600
_SLICE_BUDGET_S = 60.0  # seconds of slice reading per pass


def recorder(conn: sqlite3.Connection, model: str):
    """An `on_call` hook that writes each call to model_calls."""
    def record(purpose, usage, ok):
        conn.execute(
            """INSERT INTO model_calls (timestamp, purpose, model, tier, input_tokens,
                                         output_tokens, cost_usd, seconds, ok)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), purpose, model, usage.tier, usage.input_tokens,
             usage.output_tokens, usage.cost_usd, usage.seconds, int(ok)))
        conn.commit()
    return record


def spend(conn: sqlite3.Connection, since: float) -> list[tuple]:
    """(purpose, calls, failed, input tokens, output tokens, dollars) since `since`."""
    return conn.execute(
        """SELECT purpose, COUNT(*), SUM(ok = 0), SUM(input_tokens), SUM(output_tokens),
                  SUM(cost_usd)
           FROM model_calls WHERE timestamp >= ? GROUP BY purpose ORDER BY purpose""",
        (since,)).fetchall()


def _midnight(now: float) -> float:
    d = dt.datetime.fromtimestamp(now).date()
    return dt.datetime.combine(d, dt.time()).timestamp()


class Understander:
    """One pass of the work, separate from the collector so it can be tested."""

    def __init__(self, conn: sqlite3.Connection, provider, load_image=None):
        self.conn = conn
        self.provider = provider
        self.load_image = load_image
        self.relabelled_at = 0.0
        self.open_start: float | None = None
        self.failed_at = 0.0
        self.mail_failed_at = 0.0

    def _image(self, path: str) -> bytes:
        if self.load_image is not None:
            return self.load_image(path)
        from snoopy.screen.sck import jpeg_bytes
        return jpeg_bytes(path, config.NOTE_IMAGE_QUALITY,
                          getattr(self.provider, "image_px", None))

    def step(self, now: float) -> dict:
        done = {"notes": 0, "labels": 0, "slices": 0, "stories": 0}
        # Sort new mail first, so slices know which emails are bulk. It calls the
        # model too, and a failure here mustn't stop the slices.
        if now - self.mail_failed_at >= _BACKOFF_S:
            try:
                done["mail"] = mail.sort(self.conn, self.provider, now)
                worked(self.conn, "mail")
            except Exception as e:  # noqa: BLE001
                self.mail_failed_at = now
                failed(self.conn, "mail", e)
        # The 5-minute slices keep their own queue and never give up (see
        # snoopy.understand.slices), so they run apart from the backoff below.
        try:
            done["slices"] = slices.run(self.conn, self.provider, now, self._image,
                                        budget_s=_SLICE_BUDGET_S)
            done["stories"] = story.update(self.conn, self.provider, now)
            done["mid"] = mid.update(self.conn, self.provider, now)
            if done["mid"]:
                done["high"] = high.update(self.conn, self.provider, now)
            if done["stories"]:  # have its screenshots ready before the window asks
                from snoopy.app import data
                data.warm(self.conn, dt.date.fromtimestamp(now).isoformat(), now)
            worked(self.conn, "slices")
        except Exception as e:  # noqa: BLE001 - keep the daemon alive
            failed(self.conn, "slices", e)
        # To do, Done and people's threads read the same items; each keeps its own
        # pace and never blocks the rest.
        done["ledger"] = ledger.update(self.conn, self.provider, now)
        done["people"] = people.update(self.conn, self.provider, now)
        if now - self.failed_at < _BACKOFF_S:
            return done
        try:
            done["notes"] = notes.write_notes(self.conn, self.provider, now,
                                             load_image=self.load_image)
            done["labels"] = self._label(now)
            done["labels"] += day.label_rows(self.conn, self.provider, _midnight(now), now)
            day.keep_thumbs(self.conn, day.today_rows(self.conn, now))
            done["labels"] += day.backfill(self.conn, self.provider, now)
            worked(self.conn, "notes")
        except Exception as e:  # noqa: BLE001 - keep the daemon alive
            self.failed_at = now
            failed(self.conn, "notes", e, f", pausing {_BACKOFF_S // 60} min")
        return done

    def _label(self, now: float) -> int:
        sessions = journal.build_sessions(self.conn, _midnight(now), now)
        if not sessions:
            return 0
        unread = self.conn.execute(
            "SELECT MAX(timestamp) FROM screen_frames WHERE note_id IS NULL AND path IS NOT NULL"
        ).fetchone()[0]
        # Wait for a session's frames to be read before labelling it.
        oldest_unread = self.conn.execute(
            "SELECT MIN(timestamp) FROM screen_frames WHERE note_id IS NULL AND path IS NOT NULL"
        ).fetchone()[0] if unread else None

        last = sessions[-1]
        is_open = now - last.end < journal.SESSION_GAP_S
        closed = sessions[:-1] if is_open else sessions
        closed = [s for s in closed if oldest_unread is None or s.end < oldest_unread]
        calls = journal.label_sessions(self.conn, closed, provider=self.provider)

        if is_open:
            if self.open_start != last.start:  # a new session: label it soon
                self.open_start, self.relabelled_at = last.start, 0.0
            if now - self.relabelled_at >= config.SESSION_RELABEL_S:
                calls += journal.label_sessions(self.conn, [last], provider=self.provider)
                self.relabelled_at = now
        return calls


class UnderstandCollector(BaseCollector):
    name = "understand"
    interval = config.UNDERSTAND_INTERVAL

    def setup(self) -> None:
        self._worker: Understander | None = None
        provider = get_provider()
        if provider is None:
            log.info("[understand] no summaries picked, just logging")
            return
        # Opened in setup (main thread), used and closed only by the collector thread.
        conn = connect(self.db.path, timeout=30)
        journal.ensure_schema(conn)
        provider.on_call = recorder(conn, provider.model)
        self._worker = Understander(conn, provider)

    def collect(self) -> None:
        if self._worker is None:
            return
        done = self._worker.step(time.time())
        # A model on this Mac holds gigabytes; give them back between passes.
        unload = getattr(self._worker.provider, "unload", None)
        if unload is not None:
            unload()
        if any(done.values()):
            log.info("[understand] %d notes, %d session labels, %d slices, %d day stories",
                     done["notes"], done["labels"], done["slices"], done["stories"])

    def _run_loop(self) -> None:
        """The thread that uses the connection closes it, once it's done. A
        pass can outlast the 2 seconds the recorder waits when it stops, and
        closing the connection under a running query crashes the process
        before the last events are saved."""
        try:
            super()._run_loop()
        finally:
            if self._worker is not None:
                self._worker.conn.close()
