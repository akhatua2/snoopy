"""Chrome page content collector — captures visible text from any website.

Uses a compiled Swift helper that sets AXEnhancedUserInterface on Chrome
and walks the accessibility tree to extract all visible page content.

Captures Instagram DMs, ChatGPT conversations, W&B dashboards, email,
docs — anything visible in Chrome gets a full text snapshot.

Only activates when Chrome is the frontmost app. Deduplicates snapshots
by content hash to avoid redundant storage.

Timing strategy:
- Base interval is 2s (cheap NSWorkspace frontmost check).
- On focus-in: immediate first scrape.
- While focused: re-scrape every 10s (AX walk is heavier).
- On focus-out: one final scrape to catch last-second activity.
"""

import hashlib
import json
import logging
import subprocess
import time
from collections import OrderedDict
from urllib.parse import urlparse

from AppKit import NSRunningApplication, NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import chats, permissions
from snoopy.collectors.base import BaseCollector
from snoopy.redact import redact_values
from snoopy.screen import privacy

log = logging.getLogger(__name__)

_CHROME_BUNDLE = "com.google.Chrome"
_REFETCH_S = 10
_MIN_EMIT_GAP_S = 60       # same URL, small change: store at most once a minute
_MIN_NEW_FRACTION = 0.2    # ...unless >=20% of lines are new
_RECENT_KEEP = 500         # snapshot hashes remembered across URLs
_BACKFILL_KEY = "instagram_chat_messages_v3"  # v3: without senders' names in the text
_MAX_CONTENT_BYTES = 256 * 1024


def _chrome_is_frontmost() -> bool:
    active = NSWorkspace.sharedWorkspace().activeApplication()
    if not active:
        return False
    return active.get("NSApplicationBundleIdentifier", "") == _CHROME_BUNDLE


def _fetch_page_content() -> dict | None:
    cmd = [str(config.CHROME_HELPER), "content"]
    if config.PAGECONTENT_DEEP_DOMAINS:
        cmd.append("--deep=" + ",".join(sorted(config.PAGECONTENT_DEEP_DOMAINS)))
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None

    permissions.note("Accessibility", "Google Chrome",
                     result.returncode != permissions.EXIT_NO_PERMISSION)
    if result.returncode != 0 or not result.stdout.strip():
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _extract_domain(url: str) -> str:
    try:
        parsed = urlparse(url)
        return parsed.netloc or ""
    except Exception:
        return ""


class PageContentCollector(BaseCollector):
    name = "pagecontent"
    interval = config.PAGECONTENT_INTERVAL

    def setup(self) -> None:
        self._was_frontmost: bool = False
        self._last_fetch_ts: float = 0
        self._last_was_deep: bool = False
        # Recently stored snapshot hashes (any URL), so A -> B -> A doesn't
        # store A twice. The old check only compared with the previous one.
        self._recent: OrderedDict[str, None] = OrderedDict()
        # Last stored snapshot for the current URL, and the newest scrape we
        # held back because it only changed a little (flushed on URL change,
        # focus-out, or once _MIN_EMIT_GAP_S has passed).
        self._last_url: str | None = None
        self._last_lines: set[str] = set()
        self._last_emit_ts: float = 0
        self._pending: dict | None = None
        self._private = privacy.PrivateWindows()
        if not self.db.exists("SELECT 1 FROM schema_meta WHERE key = ?", (_BACKFILL_KEY,)):
            self._backfill()

    def _backfill(self) -> None:
        """Store each DM of the Instagram pages kept before chat_messages
        existed, once."""
        # Rebuilt from the pages: v1 read the pinned banner as message text,
        # v2 kept senders' names inside the text.
        self.db.executemany("DELETE FROM chat_messages WHERE app = ?", [("instagram",)])
        pages = []
        for ts, url, content in self.db.query(
                "SELECT timestamp, url, content FROM page_content_events"
                " WHERE url LIKE '%instagram.com/direct/t/%' ORDER BY timestamp"):
            try:
                pages.append((ts, url, json.loads(content)))
            except (TypeError, json.JSONDecodeError):
                continue
        # Senders' names from every page first: an early page may show a
        # name that only a later one marks as a name.
        for _, url, lines in pages:
            chats.learn_instagram_names(url, lines)
        rows = [redact_values(ev.values) for ts, url, lines in pages
                for ev in chats.instagram_messages(url, lines, ts)]
        if rows:
            self.db.batch_insert("chat_messages", chats.COLUMNS, rows)
        self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                            [(_BACKFILL_KEY, str(time.time()))])
        log.info("[pagecontent] stored %d Instagram messages from earlier pages", len(rows))

    def _emit(self, data: dict, force: bool = False) -> None:
        content = data.get("content", [])
        url = data.get("url", "")

        if not content and not url:
            return
        # Browser chrome (new tab, omnibox popup, settings, password manager)
        # is not user content.
        if url.startswith("chrome://"):
            return
        # DMs are kept one row per message, from every scrape (repeats are
        # skipped by key), so none is lost to the page throttling below.
        self.buffer.push_many(chats.instagram_messages(url, content, time.time()))

        if url != self._last_url:
            self._flush_pending()
        elif not force:
            # Same page: chats and feeds grow a few lines per scrape, and each
            # scrape re-stored the whole page (~91% of stored text in the last
            # 30 days was redundant). Store small deltas at most once a minute.
            lines = [str(x) for x in content]
            new = sum(1 for x in lines if x not in self._last_lines)
            if new < max(3, _MIN_NEW_FRACTION * len(lines)) and \
                    time.time() - self._last_emit_ts < _MIN_EMIT_GAP_S:
                self._pending = data
                return
        self._store(data)

    def _flush_pending(self) -> None:
        if self._pending is not None:
            pending, self._pending = self._pending, None
            self._store(pending)

    def _store(self, data: dict) -> None:
        self._pending = None
        content = data.get("content", [])
        url = data.get("url", "")
        title = data.get("title", "")

        key = hashlib.sha1(
            json.dumps({"u": url, "c": content}, sort_keys=True).encode()
        ).hexdigest()
        if key in self._recent:
            self._recent.move_to_end(key)
            return
        self._recent[key] = None
        if len(self._recent) > _RECENT_KEEP:
            self._recent.popitem(last=False)

        self._last_url = url
        self._last_lines = {str(x) for x in content}
        self._last_emit_ts = time.time()

        # Cap pathological pages (one row was 137 MB); keep the first lines.
        encoded = json.dumps(content)
        if len(encoded) > _MAX_CONTENT_BYTES:
            kept, size = [], 2
            for line in content:
                size += len(json.dumps(line)) + 2
                if size > _MAX_CONTENT_BYTES:
                    break
                kept.append(line)
            kept.append(f"[truncated: {len(content) - len(kept)} more lines]")
            encoded = json.dumps(kept)

        self.buffer.push(Event(
            table="page_content_events",
            columns=[
                "timestamp", "url", "domain", "title", "content",
            ],
            values=(
                time.time(),
                url,
                _extract_domain(url),
                title,
                encoded,
            ),
        ))

    def _fetch(self) -> dict | None:
        """The front Chrome window's page, unless that window is incognito
        (or can't be told apart): nothing is read from private windows.
        Chrome's window name doesn't say, so the browser is asked."""
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(_CHROME_BUNDLE)
        if not apps or self._private.is_private(
                privacy.front_window(int(apps[0].processIdentifier()), _CHROME_BUNDLE)):
            return None
        return _fetch_page_content()

    def collect(self) -> None:
        focused = _chrome_is_frontmost()

        if not focused:
            if self._was_frontmost:
                self._was_frontmost = False
                data = self._fetch()
                if data and "error" not in data:
                    self._emit(data, force=True)
                self._flush_pending()
            return

        now = time.time()

        refetch_s = config.PAGECONTENT_DEEP_REFETCH_S if self._last_was_deep else _REFETCH_S
        if self._was_frontmost and (now - self._last_fetch_ts) < refetch_s:
            return

        self._was_frontmost = True
        self._last_fetch_ts = now

        data = self._fetch()
        if not data or "error" in data:
            return

        self._last_was_deep = bool(data.get("deep"))
        self._emit(data)
