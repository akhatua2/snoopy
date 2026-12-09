"""Browser history collector — Chrome, Arc, Safari, Firefox.

Each browser stores history in a SQLite DB with different timestamp epochs:
- Chrome/Arc: microseconds since 1601-01-01
- Firefox: microseconds since Unix epoch
- Safari: seconds since 2001-01-01

We copy the DB before reading because Chrome/Arc hold a write lock; the copy
is shared across visits/searches/downloads and skipped when the source is
unchanged since the last successful pass.
A per-browser watermark (last_visit_id) avoids re-importing old visits.
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_SEARCH_SAME_S = 10 * 60  # the same term again this soon is the same search
_SEARCH_DEDUP_KEY = "search_repeats_dropped_v1"

# Strip leading notification count prefix from browser titles: "(1) " → ""
_NOTIF_COUNT_RE = re.compile(r"^\(\d+\)\s+")

# Chrome epoch offset: microseconds between 1601-01-01 and 1970-01-01
_CHROME_EPOCH_OFFSET = 11644473600 * 1_000_000
# Safari epoch offset: seconds between 2001-01-01 and 1970-01-01
_SAFARI_EPOCH_OFFSET = 978307200


class BrowserCollector(BaseCollector):
    name = "browser"
    interval = config.BROWSER_INTERVAL

    def setup(self) -> None:
        self._permission_warned: set[str] = set()
        # (mtime, size) of each source DB + sidecars at the last fully
        # successful pass; unchanged sources are skipped instead of re-copied
        # (Chrome History is ~57 MB and was copied 3x every 30s).
        self._sigs: dict[str, tuple] = {}
        self._cycle_copies: dict[str, str] | None = None
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_SEARCH_DEDUP_KEY,)):
            self._drop_repeat_searches()

    def _drop_repeat_searches(self) -> None:
        """Remove searches stored before repeats were skipped: a row whose
        term was already searched in that browser in the minutes before."""
        rows = self.db.query("SELECT id, timestamp, browser, lower(trim(term))"
                             " FROM search_events ORDER BY timestamp, id")
        last: dict[tuple, float] = {}
        drop = []
        for rid, ts, browser, term in rows:
            prev = last.get((browser, term))
            if prev is not None and ts - prev < _SEARCH_SAME_S:
                drop.append((rid,))
                continue
            last[(browser, term)] = ts
        if drop:
            self.db.executemany("DELETE FROM search_events WHERE id = ?", drop)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_SEARCH_DEDUP_KEY, str(time.time()))])
        log.info("[browser] removed %d repeated searches", len(drop))

    @staticmethod
    def _signature(path: Path) -> tuple:
        sig = []
        for suffix in ("", "-wal", "-journal"):
            try:
                st = os.stat(str(path) + suffix)
                sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append(None)
        return tuple(sig)

    @staticmethod
    def chromium_sources() -> list[tuple[str, str, Path, Path]]:
        """(key, browser, History, Bookmarks) for every profile of every
        Chromium browser: Default plus each "Profile N" folder with a
        History file. Default keeps the browser's name as its key, so its
        watermarks carry over from before profiles were read."""
        out = []
        for browser, default, marks in (
                ("chrome", config.CHROME_HISTORY, config.CHROME_BOOKMARKS),
                ("arc", config.ARC_HISTORY, config.ARC_BOOKMARKS),
                ("brave", config.BRAVE_HISTORY, config.BRAVE_HISTORY.parent / "Bookmarks"),
                ("edge", config.EDGE_HISTORY, config.EDGE_HISTORY.parent / "Bookmarks")):
            out.append((browser, browser, default, marks))
            root = default.parent.parent
            try:
                extra = sorted(root.glob("Profile *")) if root.is_dir() else []
            except OSError:
                extra = []
            for d in extra:
                if (d / "History").exists():
                    out.append((f"{browser}:{d.name}", browser, d / "History", d / "Bookmarks"))
        return out

    def collect(self) -> None:
        # Each source is isolated: a failure in one browser/table (e.g. a
        # transient Chrome WAL snapshot raising "no such table: visits") must
        # not skip the others, which is what happened when these ran inline.
        chromium = self.chromium_sources()
        tasks = []
        for key, browser, hist, bm in chromium:
            tasks += [
                (key, "", lambda b=browser, h=hist, k=key: self._collect_chromium(b, h, k)),
                (key, " searches",
                 lambda b=browser, h=hist, k=key: self._collect_chromium_searches(b, h, k)),
                (key, " downloads",
                 lambda b=browser, h=hist, k=key: self._collect_chromium_downloads(b, h, k)),
                (key, " bookmarks",
                 lambda b=browser, m=bm, k=key: self._collect_bookmarks(b, m, k)),
            ]
        tasks += [("safari", "", self._collect_safari), ("firefox", "", self._collect_firefox)]
        sources = {key: hist for key, _b, hist, _m in chromium}
        sources["safari"] = config.SAFARI_HISTORY
        current = {k: self._signature(p) for k, p in sources.items()}
        failed: set[str] = set()
        self._cycle_copies = {}
        try:
            for src, what, fn in tasks:
                if src in current and what != " bookmarks" and \
                        self._sigs.get(src) == current[src]:
                    continue  # source DB unchanged since last good pass
                try:
                    fn()
                except Exception:
                    failed.add(src)
                    log.exception("[%s] %s%s sub-collection failed", self.name, src, what)
                    self.soft_error(f"{src}{what} sub-collection failed")
        finally:
            for tmp in self._cycle_copies.values():
                self._remove_copy(tmp)
            self._cycle_copies = None
        for src, sig in current.items():
            if src not in failed:
                self._sigs[src] = sig

    def _collect_chromium(self, browser: str, db_path: Path, key: str = "") -> None:
        """Collect from Chrome or Arc (same Chromium schema)."""
        if not db_path.exists():
            return

        watermark_key = f"{self.name}_{key or browser}"
        last_id = self.db.get_watermark(watermark_key)

        tmp = self._copy_db(db_path)
        if tmp is None:
            return

        try:
            conn = sqlite3.connect(tmp)

            # First run: skip historical data, just set watermark to current max
            if last_id is None:
                row = conn.execute("SELECT MAX(id) FROM visits").fetchone()
                max_id = row[0] or 0
                conn.close()
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info(
                    "[%s] first run — skipping %s history, tracking new visits only",
                    self.name, browser,
                )
                return

            last_id = self._rebase_if_reset(
                conn, watermark_key, int(last_id), browser, "browser_events",
                "SELECT MAX(id) FROM visits",
                "SELECT MIN(id) - 1 FROM visits WHERE visit_time > ?",
            )

            cur = conn.execute(
                """SELECT v.id, u.url, u.title, v.visit_time, v.visit_duration
                   FROM visits v JOIN urls u ON v.url = u.id
                   WHERE v.id > ?
                   ORDER BY v.id""",
                (int(last_id),),
            )
            events = []
            max_id = int(last_id)
            for row in cur:
                visit_id, url, title, visit_time, duration = row
                ts = (visit_time - _CHROME_EPOCH_OFFSET) / 1_000_000
                dur_s = duration / 1_000_000 if duration else 0
                # Strip notification count prefix: "(3) Gmail" → "Gmail"
                if title:
                    title = _NOTIF_COUNT_RE.sub("", title)
                events.append(Event(
                    table="browser_events",
                    columns=["timestamp", "url", "title", "browser", "visit_duration_s"],
                    values=(ts, url, title, browser, dur_s),
                ))
                max_id = max(max_id, visit_id)
            conn.close()

            if events:
                self.buffer.push_many(events)
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info("[%s] collected %d visits from %s", self.name, len(events), browser)
        finally:
            self._cleanup_db(tmp)


    def _searched_lately(self, browser: str, term: str, ts: float, pending: list) -> bool:
        """Whether this search was already logged. Chrome keeps a row per
        results page, and one search makes several (redirects, reloads,
        switching to Images): the same term within _SEARCH_SAME_S is one."""
        low = term.strip().lower()
        for ev in pending:
            if ev.values[2] == browser and ev.values[1].strip().lower() == low \
                    and abs(ts - ev.values[0]) < _SEARCH_SAME_S:
                return True
        return self.db.exists(
            "SELECT 1 FROM search_events WHERE browser = ? AND lower(trim(term)) = ?"
            " AND timestamp BETWEEN ? AND ?",
            (browser, low, ts - _SEARCH_SAME_S, ts + _SEARCH_SAME_S))
    def _collect_chromium_searches(self, browser: str, db_path: Path, key: str = "") -> None:
        """Collect search terms from Chrome/Arc keyword_search_terms table."""
        if not db_path.exists():
            return

        watermark_key = f"{self.name}_{key or browser}_search"
        last_url_id = self.db.get_watermark(watermark_key)

        tmp = self._copy_db(db_path)
        if tmp is None:
            return

        try:
            conn = sqlite3.connect(tmp)

            # Table may not exist in fresh profiles
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='keyword_search_terms'"
            ).fetchone()
            if not has_table:
                conn.close()
                return

            if last_url_id is None:
                row = conn.execute("SELECT MAX(url_id) FROM keyword_search_terms").fetchone()
                max_id = row[0] or 0
                conn.close()
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info(
                    "[%s] first run — skipping %s search terms, tracking new only",
                    self.name, browser,
                )
                return

            last_url_id = self._rebase_if_reset(
                conn, watermark_key, int(last_url_id), browser, "search_events",
                "SELECT MAX(url_id) FROM keyword_search_terms",
                """SELECT MIN(k.url_id) - 1 FROM keyword_search_terms k
                   JOIN visits v ON v.url = k.url_id WHERE v.visit_time > ?""",
            )

            cur = conn.execute(
                """SELECT k.url_id, k.term, u.url, v.visit_time
                   FROM keyword_search_terms k
                   JOIN urls u ON k.url_id = u.id
                   LEFT JOIN visits v ON v.url = u.id
                   WHERE k.url_id > ?
                   GROUP BY k.url_id
                   ORDER BY k.url_id""",
                (int(last_url_id),),
            )
            events = []
            max_id = int(last_url_id)
            for url_id, term, url, visit_time in cur:
                max_id = max(max_id, url_id)
                if visit_time:
                    ts = (visit_time - _CHROME_EPOCH_OFFSET) / 1_000_000
                else:
                    ts = time.time()
                if self._searched_lately(browser, term, ts, events):
                    continue
                events.append(Event(
                    table="search_events",
                    columns=["timestamp", "term", "browser", "url"],
                    values=(ts, term, browser, url),
                ))
            conn.close()

            if events:
                self.buffer.push_many(events)
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info("[%s] collected %d search terms from %s", self.name, len(events), browser)
        finally:
            self._cleanup_db(tmp)

    def _collect_chromium_downloads(self, browser: str, db_path: Path, key: str = "") -> None:
        """Collect file downloads from Chrome/Arc downloads table."""
        if not db_path.exists():
            return

        watermark_key = f"{self.name}_{key or browser}_downloads"
        last_id = self.db.get_watermark(watermark_key)

        tmp = self._copy_db(db_path)
        if tmp is None:
            return

        try:
            conn = sqlite3.connect(tmp)

            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='downloads'"
            ).fetchone()
            if not has_table:
                conn.close()
                return

            if last_id is None:
                row = conn.execute("SELECT MAX(id) FROM downloads").fetchone()
                max_id = row[0] or 0
                conn.close()
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info(
                    "[%s] first run — skipping %s downloads, tracking new only",
                    self.name, browser,
                )
                return

            # Chrome rebuilt History on Nov 22 (ids restarted at 1); without
            # this the watermark (3387) matched nothing ever again.
            last_id = self._rebase_if_reset(
                conn, watermark_key, int(last_id), browser, "download_events",
                "SELECT MAX(id) FROM downloads",
                "SELECT MIN(id) - 1 FROM downloads WHERE start_time > ?",
            )
            cur = conn.execute(
                """SELECT id, target_path, tab_url, total_bytes,
                          start_time, mime_type
                   FROM downloads
                   WHERE id > ?
                   ORDER BY id""",
                (int(last_id),),
            )
            events = []
            max_id = int(last_id)
            for row in cur:
                dl_id, target_path, tab_url, total_bytes, start_time, mime_type = row
                ts = (start_time - _CHROME_EPOCH_OFFSET) / 1_000_000
                events.append(Event(
                    table="download_events",
                    columns=["timestamp", "file_path", "source_url",
                             "total_bytes", "mime_type", "browser"],
                    values=(ts, target_path, tab_url, total_bytes,
                            mime_type, browser),
                ))
                max_id = max(max_id, dl_id)
            conn.close()

            if events:
                self.buffer.push_many(events)
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info("[%s] collected %d downloads from %s", self.name, len(events), browser)
        finally:
            self._cleanup_db(tmp)

    def _collect_bookmarks(self, browser: str, bookmarks_path: Path, key: str = "") -> None:
        """Collect new bookmarks from Chrome/Arc Bookmarks JSON."""
        if not bookmarks_path.exists():
            return

        watermark_key = f"{self.name}_{key or browser}_bookmarks"
        last_date_added = self.db.get_watermark(watermark_key)

        try:
            data = json.loads(bookmarks_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        # Walk the tree and collect all URL bookmarks
        bookmarks: list[tuple[str, str, str, str]] = []  # (date_added, url, name, folder)

        def walk(node: dict, folder: str = "") -> None:
            if node.get("type") == "url":
                bookmarks.append((
                    node.get("date_added", "0"),
                    node.get("url", ""),
                    node.get("name", ""),
                    folder,
                ))
            for child in node.get("children", []):
                child_folder = node.get("name", folder) if node.get("type") == "folder" else folder
                walk(child, child_folder)

        for root in data.get("roots", {}).values():
            if isinstance(root, dict):
                walk(root)

        if last_date_added is None:
            # First run: set watermark to max date_added
            max_date = max((b[0] for b in bookmarks), default="0")
            self.db.set_watermark(watermark_key, max_date, time.time())
            log.info(
                "[%s] first run — indexed %d %s bookmarks, tracking new only",
                self.name, len(bookmarks), browser,
            )
            return

        events = []
        max_date = last_date_added
        for date_added, url, name, folder in bookmarks:
            if date_added <= last_date_added:
                continue
            ts = (int(date_added) - _CHROME_EPOCH_OFFSET) / 1_000_000
            events.append(Event(
                table="bookmark_events",
                columns=["timestamp", "url", "title", "folder", "browser"],
                values=(ts, url, name, folder, browser),
            ))
            if date_added > max_date:
                max_date = date_added

        if events:
            self.buffer.push_many(events)
            self.db.set_watermark(watermark_key, max_date, time.time())
            log.info("[%s] collected %d new bookmarks from %s", self.name, len(events), browser)

    def _collect_safari(self) -> None:
        if not config.SAFARI_HISTORY.exists():
            return

        watermark_key = f"{self.name}_safari"
        last_ts_str = self.db.get_watermark(watermark_key)

        tmp = self._copy_db(config.SAFARI_HISTORY)
        if tmp is None:
            return

        try:
            conn = sqlite3.connect(tmp)

            # First run: skip historical data
            if last_ts_str is None:
                row = conn.execute("SELECT MAX(visit_time) FROM history_visits").fetchone()
                max_ts = row[0] or 0
                conn.close()
                self.db.set_watermark(watermark_key, str(max_ts), time.time())
                log.info(
                    "[%s] first run — skipping safari history, tracking new visits only",
                    self.name,
                )
                return

            last_ts = float(last_ts_str)
            cur = conn.execute(
                """SELECT hi.url, hv.title, hv.visit_time
                   FROM history_visits hv
                   JOIN history_items hi ON hv.history_item = hi.id
                   WHERE hv.visit_time > ?
                   ORDER BY hv.visit_time""",
                (last_ts,),
            )
            events = []
            max_ts = last_ts
            for url, title, visit_time in cur:
                ts = visit_time + _SAFARI_EPOCH_OFFSET
                events.append(Event(
                    table="browser_events",
                    columns=["timestamp", "url", "title", "browser", "visit_duration_s"],
                    values=(ts, url, title or "", "safari", 0),
                ))
                max_ts = max(max_ts, visit_time)
            conn.close()

            if events:
                self.buffer.push_many(events)
                self.db.set_watermark(watermark_key, str(max_ts), time.time())
                log.info("[%s] collected %d visits from safari", self.name, len(events))
        finally:
            self._cleanup_db(tmp)

    def _collect_firefox(self) -> None:
        if not config.FIREFOX_PROFILES.exists():
            return

        profiles = sorted(config.FIREFOX_PROFILES.glob("*.default*"))
        if not profiles:
            return
        places_db = profiles[0] / "places.sqlite"
        if not places_db.exists():
            return

        watermark_key = f"{self.name}_firefox"
        last_id = self.db.get_watermark(watermark_key)

        tmp = self._copy_db(places_db)
        if tmp is None:
            return

        try:
            conn = sqlite3.connect(tmp)

            # First run: skip historical data
            if last_id is None:
                row = conn.execute("SELECT MAX(id) FROM moz_historyvisits").fetchone()
                max_id = row[0] or 0
                conn.close()
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info(
                    "[%s] first run — skipping firefox history, tracking new visits only",
                    self.name,
                )
                return

            cur = conn.execute(
                """SELECT v.id, p.url, p.title, v.visit_date
                   FROM moz_historyvisits v
                   JOIN moz_places p ON v.place_id = p.id
                   WHERE v.id > ?
                   ORDER BY v.id""",
                (int(last_id),),
            )
            events = []
            max_id = int(last_id)
            for visit_id, url, title, visit_date in cur:
                ts = visit_date / 1_000_000
                events.append(Event(
                    table="browser_events",
                    columns=["timestamp", "url", "title", "browser", "visit_duration_s"],
                    values=(ts, url, title or "", "firefox", 0),
                ))
                max_id = max(max_id, visit_id)
            conn.close()

            if events:
                self.buffer.push_many(events)
                self.db.set_watermark(watermark_key, str(max_id), time.time())
                log.info("[%s] collected %d visits from firefox", self.name, len(events))
        finally:
            self._cleanup_db(tmp)

    def _rebase_if_reset(
        self, conn: sqlite3.Connection, watermark_key: str, last_id: int,
        browser: str, table: str, max_sql: str, since_sql: str,
    ) -> int:
        """Detect a rebuilt Chromium History DB and return a usable watermark.

        Chrome recreates History after corruption (or a profile reset), which
        restarts row ids far below our saved watermark; ``id > watermark`` then
        matches nothing forever. When the source's max id is below the
        watermark, restart just before the first row newer than the last event
        we stored for this browser, so the gap is backfilled without dupes.
        """
        max_id = conn.execute(max_sql).fetchone()[0] or 0
        if max_id >= last_id:
            return last_id
        last_ts = self.db.last_timestamp(table, "browser", browser) or 0
        chrome_ts = int(last_ts * 1_000_000) + _CHROME_EPOCH_OFFSET
        new_id = conn.execute(since_sql, (chrome_ts,)).fetchone()[0]
        new_id = max_id if new_id is None else new_id
        log.warning(
            "[%s] %s history was reset (max id %d < watermark %d); rebasing to %d",
            self.name, watermark_key, max_id, last_id, new_id,
        )
        self.db.set_watermark(watermark_key, str(new_id), time.time())
        return new_id

    def _copy_db(self, src: Path) -> str | None:
        """Copy a locked SQLite DB to a temp file for safe reading.

        Chrome/Arc run in WAL mode; copying only the main file can catch it
        mid-checkpoint and yield an empty/inconsistent snapshot where tables
        appear missing ("no such table: visits"). Copy the -wal/-shm sidecars
        alongside so SQLite can reconstruct a consistent view.
        """
        cache = getattr(self, "_cycle_copies", None)
        if cache is not None and str(src) in cache:
            return cache[str(src)]
        try:
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            shutil.copy2(str(src), tmp)
            # -journal: Chrome History uses a rollback journal, not WAL
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = str(src) + suffix
                if os.path.exists(sidecar):
                    shutil.copy2(sidecar, tmp + suffix)
            if cache is not None:
                cache[str(src)] = tmp
            return tmp
        except PermissionError:
            key = str(src)
            if key not in self._permission_warned:
                log.warning("%s needs Full Disk Access — skipping until granted", src)
                self._permission_warned.add(key)
            return None
        except (OSError, shutil.Error):
            log.exception("failed to copy db %s", src)
            return None

    def _cleanup_db(self, tmp: str) -> None:
        """Remove a temp DB copy unless it is shared for the rest of this cycle."""
        cache = getattr(self, "_cycle_copies", None)
        if cache is not None and tmp in cache.values():
            return
        self._remove_copy(tmp)

    @staticmethod
    def _remove_copy(tmp: str) -> None:
        for path in (tmp, tmp + "-wal", tmp + "-shm", tmp + "-journal"):
            Path(path).unlink(missing_ok=True)
