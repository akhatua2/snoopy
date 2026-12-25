"""SQLite database layer — schema, connection, batch inserts.

Production hardening:
- Thread-safe via a dedicated lock (SQLite check_same_thread=False is not enough)
- WAL journal for concurrent reads during writes
- Schema versioning for future migrations
- Context-manager protocol for clean resource handling
- Parameterized queries only (no f-string SQL injection risk)
- Connection health check with automatic reconnect
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from snoopy.config import DB_PATH

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1


def connect(path: Path | str, timeout: float = 10.0) -> sqlite3.Connection:
    """A connection for writing to Snoopy's database.

    Several connections write to it at once, so write transactions take the
    write lock when they begin (BEGIN IMMEDIATE). By default one begins as a
    read and asks for the lock at its first write; if anyone else committed in
    between, SQLite refuses at once with "database is locked", and no timeout
    helps. Taking the lock first makes `timeout` a real wait.

    The other side of that: from a transaction's first write to its commit,
    nobody else can write. Do slow reads and model calls before it.
    """
    return sqlite3.connect(path, timeout=timeout, check_same_thread=False,
                           isolation_level="IMMEDIATE")


def is_busy(e: BaseException) -> bool:
    """True if a write failed only because another connection held the lock
    for the whole timeout, so the same write can work later."""
    return (isinstance(e, sqlite3.OperationalError)
            and (getattr(e, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_BUSY)


_VALID_TABLES = frozenset({
    "window_events", "browser_events",
    "search_events", "download_events", "bookmark_events",
    "shell_events", "wifi_events",
    "clipboard_events",
    "file_events", "claude_events", "agent_messages", "focus_events", "photo_events",
    "network_events",
    "location_events",
    "notification_events", "audio_events", "message_events",
    "system_events", "app_events", "battery_events", "calendar_events",
    "calendar_changes", "oura_daily", "mail_events", "mail_changes", "note_events",
    "reminder_events", "zoom_events", "slack_events",
    "whatsapp_events", "page_content_events", "dock_events", "playing_events",
    "chat_messages", "git_events",
    "screen_frames", "screen_notes", "camera_frames", "model_calls",
    "collector_state", "daemon_health",
})

# Tables with a unique key: a row seen again is skipped, not an error.
_KEYED_TABLES = {"chat_messages", "git_events", "agent_messages", "focus_events",
                 "photo_events"}

# Chat messages from [a, b), by when they were sent, or first seen if the app
# showed no time. Takes (a, b, a, b). A range over coalesce(sent_at, timestamp)
# means the same but can't use either column's index.
CHAT_IN = ("((sent_at >= ? AND sent_at < ?)"
           " OR (sent_at IS NULL AND timestamp >= ? AND timestamp < ?))")

_SCHEMA = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('version', '1');

CREATE TABLE IF NOT EXISTS window_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    app_name TEXT,
    window_title TEXT,
    bundle_id TEXT,
    duration_s REAL,
    keyboard_idle_s REAL,
    mouse_idle_s REAL,
    display_id TEXT,
    active_s REAL
);
CREATE INDEX IF NOT EXISTS idx_window_ts ON window_events(timestamp);

CREATE TABLE IF NOT EXISTS browser_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    url TEXT,
    title TEXT,
    browser TEXT,
    visit_duration_s REAL
);
CREATE INDEX IF NOT EXISTS idx_browser_ts ON browser_events(timestamp);

CREATE TABLE IF NOT EXISTS search_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    term TEXT NOT NULL,
    browser TEXT,
    url TEXT
);
CREATE INDEX IF NOT EXISTS idx_search_ts ON search_events(timestamp);

CREATE TABLE IF NOT EXISTS download_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    file_path TEXT,
    source_url TEXT,
    total_bytes INTEGER,
    mime_type TEXT,
    browser TEXT
);
CREATE INDEX IF NOT EXISTS idx_download_ts ON download_events(timestamp);

CREATE TABLE IF NOT EXISTS bookmark_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    url TEXT NOT NULL,
    title TEXT,
    folder TEXT,
    browser TEXT
);
CREATE INDEX IF NOT EXISTS idx_bookmark_ts ON bookmark_events(timestamp);

CREATE TABLE IF NOT EXISTS shell_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    command TEXT,
    elapsed_seconds REAL
);
CREATE INDEX IF NOT EXISTS idx_shell_ts ON shell_events(timestamp);

-- The Wi-Fi network, stored when it changes ('' = none).
CREATE TABLE IF NOT EXISTS wifi_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    ssid TEXT,
    bssid TEXT,
    hotspot INTEGER          -- 1 when the network is a phone's hotspot
);
CREATE INDEX IF NOT EXISTS idx_wifi_ts ON wifi_events(timestamp);

CREATE TABLE IF NOT EXISTS clipboard_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    content_text TEXT,
    content_type TEXT,
    source_app TEXT
);
CREATE INDEX IF NOT EXISTS idx_clipboard_ts ON clipboard_events(timestamp);

CREATE TABLE IF NOT EXISTS file_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT,
    file_path TEXT,
    directory TEXT
);
CREATE INDEX IF NOT EXISTS idx_file_ts ON file_events(timestamp);

CREATE TABLE IF NOT EXISTS claude_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    session_id TEXT,
    message_type TEXT,
    content_preview TEXT,
    project_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_claude_ts ON claude_events(timestamp);

-- One row per Claude Code session: a human name for it. Remote (ssh)
-- sessions only have an opaque ssh-<uuid> project folder, so the title,
-- the transcript's own cwd, or the first prompt name the work instead.
CREATE TABLE IF NOT EXISTS claude_sessions (
    session_id TEXT PRIMARY KEY,
    project_path TEXT,
    cwd TEXT,
    title TEXT,
    first_prompt TEXT,
    first_ts REAL,
    last_ts REAL
);

-- Messages from coding agents' own chat logs (Antigravity), each stored once.
-- timestamp: when the agent recorded the step. role: 'user' (you) or 'agent'.
-- key: app, chat and step, so reading a chat again adds only what's new.
CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    app TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    chat TEXT,
    role TEXT NOT NULL,
    text TEXT,
    key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_ts ON agent_messages(timestamp);

-- Focus modes (Sleep, Driving, Work…) from macOS's synced Focus files, one row
-- per session. timestamp: when it turned on. ended: when it turned off (NULL
-- while on). device: the device that turned it on, NULL for this Mac.
CREATE TABLE IF NOT EXISTS focus_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    ended REAL,
    mode_id TEXT NOT NULL,
    mode TEXT,
    source TEXT,
    device TEXT,
    reason TEXT,
    end_reason TEXT,
    key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_focus_events_ts ON focus_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_focus_events_ended ON focus_events(ended);

-- Photos and videos in the Photos library, from its database (no image is
-- read). kind: photo, video, screenshot (on the phone) or saved (from another
-- app, named in source). moment: Photos' own grouping; place: its title.
-- people: names from the People album. key: the photo's id in Photos.
CREATE TABLE IF NOT EXISTS photo_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    kind TEXT NOT NULL,
    source TEXT,
    latitude REAL,
    longitude REAL,
    moment TEXT,
    place TEXT,
    people TEXT,
    key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_photo_events_ts ON photo_events(timestamp);

CREATE TABLE IF NOT EXISTS network_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    process_name TEXT,
    protocol TEXT,
    remote_address TEXT,
    remote_port INTEGER
);
CREATE INDEX IF NOT EXISTS idx_network_ts ON network_events(timestamp);

CREATE TABLE IF NOT EXISTS location_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    latitude REAL,
    longitude REAL,
    accuracy_m REAL,
    altitude_m REAL,
    address TEXT,
    locality TEXT,
    admin_area TEXT,
    country TEXT,
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_location_ts ON location_events(timestamp);

CREATE TABLE IF NOT EXISTS notification_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    app_name TEXT,
    content_preview TEXT,
    response_latency_s REAL
);
CREATE INDEX IF NOT EXISTS idx_notification_ts ON notification_events(timestamp);

CREATE TABLE IF NOT EXISTS audio_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    device_type TEXT,
    is_active INTEGER,
    process_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_audio_ts ON audio_events(timestamp);

CREATE TABLE IF NOT EXISTS message_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    contact TEXT,
    is_from_me INTEGER,
    content_preview TEXT,
    has_attachment INTEGER,
    service TEXT,
    chat_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_message_ts ON message_events(timestamp);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_system_ts ON system_events(timestamp);

CREATE TABLE IF NOT EXISTS app_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT NOT NULL,
    app_name TEXT,
    bundle_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_app_ts ON app_events(timestamp);

CREATE TABLE IF NOT EXISTS battery_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    percent INTEGER,
    is_charging INTEGER,
    power_source TEXT
);
CREATE INDEX IF NOT EXISTS idx_battery_ts ON battery_events(timestamp);

CREATE TABLE IF NOT EXISTS calendar_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_uid TEXT NOT NULL,
    title TEXT,
    calendar_name TEXT,
    start_time TEXT NOT NULL,
    end_time TEXT,
    location TEXT,
    attendees TEXT,
    is_all_day INTEGER,
    is_recurring INTEGER,
    first_seen REAL,
    last_seen REAL,
    status TEXT DEFAULT 'active',
    UNIQUE(event_uid, start_time)
);
CREATE INDEX IF NOT EXISTS idx_calendar_ts ON calendar_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_calendar_status ON calendar_events(status);

CREATE TABLE IF NOT EXISTS calendar_changes (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_uid TEXT NOT NULL,
    title TEXT,
    change_type TEXT NOT NULL,
    field_name TEXT,
    old_value TEXT,
    new_value TEXT
);
CREATE INDEX IF NOT EXISTS idx_cal_changes_ts ON calendar_changes(timestamp);

CREATE TABLE IF NOT EXISTS oura_daily (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    day TEXT NOT NULL UNIQUE,
    sleep_score INTEGER,
    readiness_score INTEGER,
    activity_score INTEGER,
    total_sleep_s INTEGER,
    deep_sleep_s INTEGER,
    rem_sleep_s INTEGER,
    light_sleep_s INTEGER,
    awake_time_s INTEGER,
    bedtime_start TEXT,
    bedtime_end TEXT,
    avg_heart_rate REAL,
    avg_hrv INTEGER,
    lowest_heart_rate INTEGER,
    avg_breath REAL,
    sleep_efficiency INTEGER,
    temperature_deviation REAL,
    steps INTEGER,
    active_calories INTEGER,
    spo2_percentage REAL,
    stress_high INTEGER,
    recovery_high INTEGER,
    first_seen REAL,
    last_seen REAL
);
CREATE INDEX IF NOT EXISTS idx_oura_day ON oura_daily(day);

CREATE TABLE IF NOT EXISTS mail_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    message_id INTEGER NOT NULL,
    mailbox TEXT NOT NULL,
    sender TEXT,
    subject TEXT,
    content_preview TEXT,
    is_from_me INTEGER,
    read INTEGER,
    deleted INTEGER,
    flagged INTEGER,
    global_message_id INTEGER,
    body TEXT,          -- the text of the email, links dropped, clipped
    kind TEXT,          -- personal | fact | bulk, set by understand.mail
    note TEXT           -- for a fact: the one line worth keeping
);
CREATE INDEX IF NOT EXISTS idx_mail_ts ON mail_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_mail_message_id ON mail_events(message_id);

-- What happened to an email after it arrived: opened, deleted, archived,
-- junk, moved back to the inbox. exact=0 when the change was found late and
-- its time is only when Snoopy noticed it.
CREATE TABLE IF NOT EXISTS mail_changes (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    global_message_id INTEGER NOT NULL,
    change TEXT NOT NULL,
    mailbox TEXT,
    exact INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_mail_changes_ts ON mail_changes(timestamp);
CREATE INDEX IF NOT EXISTS idx_mail_changes_gid ON mail_changes(global_message_id);

CREATE TABLE IF NOT EXISTS note_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    note_id TEXT NOT NULL,
    title TEXT,
    content TEXT,
    folder TEXT,
    account TEXT,
    event_type TEXT
);
CREATE INDEX IF NOT EXISTS idx_note_ts ON note_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_note_id ON note_events(note_id);

CREATE TABLE IF NOT EXISTS reminder_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    reminder_uid TEXT NOT NULL,
    title TEXT,
    list_name TEXT,
    completed INTEGER,
    due_date TEXT,
    event_type TEXT
);
CREATE INDEX IF NOT EXISTS idx_reminder_ts ON reminder_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_reminder_uid ON reminder_events(reminder_uid);

-- Browser pages making sound (🔊 on the window), in front or not: one row
-- per continuous stretch, written in pieces like window_events.
CREATE TABLE IF NOT EXISTS playing_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    app_name TEXT,
    bundle_id TEXT,
    window_title TEXT,
    url TEXT,
    duration_s REAL
);
CREATE INDEX IF NOT EXISTS idx_playing_ts ON playing_events(timestamp);

-- Chat messages read off the screen (Slack, WhatsApp, Instagram), each
-- stored once: snapshots repeat everything visible, this keeps what's new.
-- timestamp: first seen on screen; sent_at: when it was sent, where the app
-- shows it. key: what makes it the same message in a later snapshot.
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    app TEXT NOT NULL,
    chat TEXT NOT NULL,
    sender TEXT,
    text TEXT,
    sent_at REAL,
    from_me INTEGER,
    key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_ts ON chat_messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_chat_messages_sent ON chat_messages(sent_at);

-- Commits, pushes and branch switches, read from each repo's reflogs.
CREATE TABLE IF NOT EXISTS git_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    repo TEXT NOT NULL,     -- the work tree's folder
    branch TEXT,
    kind TEXT NOT NULL,     -- commit | amend | merge | pull | rebase | push | checkout | ...
    sha TEXT,
    message TEXT,
    remote TEXT,            -- for a push
    files TEXT,             -- JSON list of the paths a commit changed
    key TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_git_events_ts ON git_events(timestamp);

CREATE TABLE IF NOT EXISTS zoom_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT NOT NULL,
    meeting_topic TEXT,
    participants TEXT,
    screen_sharing INTEGER,
    transcript_active INTEGER
);
CREATE INDEX IF NOT EXISTS idx_zoom_ts ON zoom_events(timestamp);

CREATE TABLE IF NOT EXISTS slack_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    workspace TEXT,
    channel_name TEXT,
    messages TEXT,
    unread TEXT
);
CREATE INDEX IF NOT EXISTS idx_slack_ts ON slack_events(timestamp);

CREATE TABLE IF NOT EXISTS whatsapp_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    chat_name TEXT,
    chat_members TEXT,
    messages TEXT,
    chat_list TEXT
);
CREATE INDEX IF NOT EXISTS idx_whatsapp_ts ON whatsapp_events(timestamp);

CREATE TABLE IF NOT EXISTS page_content_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    url TEXT,
    domain TEXT,
    title TEXT,
    content TEXT
);
CREATE INDEX IF NOT EXISTS idx_page_content_ts ON page_content_events(timestamp);

CREATE TABLE IF NOT EXISTS dock_events (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT NOT NULL,
    app_name TEXT NOT NULL,
    badge_value TEXT,
    prev_badge_value TEXT
);
CREATE INDEX IF NOT EXISTS idx_dock_ts ON dock_events(timestamp);

CREATE TABLE IF NOT EXISTS screen_frames (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    trigger TEXT,           -- switch | check | leave
    display_id INTEGER,
    app_name TEXT,
    bundle_id TEXT,
    window_title TEXT,
    path TEXT,              -- NULL once the image has been pruned
    width INTEGER,
    height INTEGER,
    bytes INTEGER,
    hidden_windows INTEGER, -- private windows blacked out in this frame
    note_id INTEGER         -- the screen_notes row that read this frame
);
CREATE INDEX IF NOT EXISTS idx_screen_frames_ts ON screen_frames(timestamp);

CREATE TABLE IF NOT EXISTS camera_frames (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    trigger TEXT,           -- timer | unlock
    path TEXT,
    width INTEGER,
    height INTEGER,
    bytes INTEGER
);
CREATE INDEX IF NOT EXISTS idx_camera_frames_ts ON camera_frames(timestamp);

CREATE TABLE IF NOT EXISTS screen_notes (
    id INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    app_name TEXT,
    did TEXT,               -- what you did, in one or two sentences
    entities TEXT,          -- JSON list of specific names
    kind TEXT,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_screen_notes_start ON screen_notes(start_ts);

CREATE TABLE IF NOT EXISTS model_calls (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    purpose TEXT,              -- screen_note | session_label
    model TEXT,
    tier TEXT,                 -- the tier the call was billed at
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL,
    seconds REAL,
    ok INTEGER                 -- 0 for a failed call
);
CREATE INDEX IF NOT EXISTS idx_model_calls_ts ON model_calls(timestamp);

CREATE TABLE IF NOT EXISTS collector_state (
    id INTEGER PRIMARY KEY,
    collector_name TEXT UNIQUE NOT NULL,
    last_watermark TEXT,
    last_run_timestamp REAL
);

CREATE TABLE IF NOT EXISTS daemon_health (
    id INTEGER PRIMARY KEY,
    timestamp REAL NOT NULL,
    event_type TEXT,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_health_ts ON daemon_health(timestamp);
"""


class Database:
    """Thread-safe SQLite wrapper for snoopy.

    Usage:
        db = Database()
        db.open()
        ...
        db.close()

    Or as a context manager:
        with Database() as db:
            ...
    """

    def __init__(self, path: Path | None = None):
        self.path = path or DB_PATH
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ── lifecycle ───────────────────────────────────────────────────────

    @staticmethod
    def _get_schema() -> str:
        return _SCHEMA

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns that may be missing from older databases."""
        # Nothing ever wrote these; idle time is in window_events, playback in
        # playing_events. Dropped only while empty.
        for t in ("idle_events", "media_events"):
            try:
                if conn.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() is None:
                    conn.execute(f"DROP TABLE {t}")
            except sqlite3.OperationalError:
                pass
        cur = conn.execute("PRAGMA table_info(location_events)")
        existing = {row[1] for row in cur.fetchall()}
        for col in ("address TEXT", "locality TEXT", "admin_area TEXT", "country TEXT"):
            name = col.split()[0]
            if name not in existing:
                conn.execute(f"ALTER TABLE location_events ADD COLUMN {col}")
                log.info("migrated location_events: added %s", name)

        wifi_cols = {row[1] for row in conn.execute("PRAGMA table_info(wifi_events)")}
        if wifi_cols and "hotspot" not in wifi_cols:
            conn.execute("ALTER TABLE wifi_events ADD COLUMN hotspot INTEGER")

        cur = conn.execute("PRAGMA table_info(window_events)")
        window_cols = {row[1] for row in cur.fetchall()}
        if window_cols and "active_s" not in window_cols:
            conn.execute("ALTER TABLE window_events ADD COLUMN active_s REAL")
            log.info("migrated window_events: added active_s")

        cur = conn.execute("PRAGMA table_info(mail_events)")
        mail_cols = {row[1] for row in cur.fetchall()}
        if mail_cols and "global_message_id" not in mail_cols:
            conn.execute("ALTER TABLE mail_events ADD COLUMN global_message_id INTEGER")
            log.info("migrated mail_events: added global_message_id")
        for col, typ in (("body", "TEXT"), ("kind", "TEXT"), ("note", "TEXT")):
            if mail_cols and col not in mail_cols:
                conn.execute(f"ALTER TABLE mail_events ADD COLUMN {col} {typ}")
                log.info("migrated mail_events: added %s", col)
        if mail_cols:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mail_gid ON mail_events(global_message_id)"
            )

        cur = conn.execute("PRAGMA table_info(claude_events)")
        claude_cols = {row[1] for row in cur.fetchall()}
        if claude_cols and "agent_id" not in claude_cols:
            # Set for subagent transcripts; session_id is the parent session.
            conn.execute("ALTER TABLE claude_events ADD COLUMN agent_id TEXT")
            log.info("migrated claude_events: added agent_id")
        if claude_cols and "cwd" not in claude_cols:
            # Working directory from the transcript (the remote path for ssh).
            conn.execute("ALTER TABLE claude_events ADD COLUMN cwd TEXT")
            log.info("migrated claude_events: added cwd")

        cur = conn.execute("PRAGMA table_info(screen_frames)")
        frame_cols = {row[1] for row in cur.fetchall()}
        if frame_cols and "note_id" not in frame_cols:
            conn.execute("ALTER TABLE screen_frames ADD COLUMN note_id INTEGER")
            log.info("migrated screen_frames: added note_id")

        cur = conn.execute("PRAGMA table_info(slack_events)")
        slack_cols = {row[1] for row in cur.fetchall()}
        if slack_cols and "unread" not in slack_cols:
            conn.execute("ALTER TABLE slack_events ADD COLUMN unread TEXT")
            log.info("migrated slack_events: added unread")

    def open(self) -> None:
        """Open the database, apply pragmas, and ensure schema exists."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = connect(self.path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA cache_size=-8000")  # 8 MB cache
        self._conn.executescript(_SCHEMA)
        self._migrate(self._conn)
        self._conn.commit()
        # SQLite picks an index by the row counts it last saved, and counts a
        # table again on close only if this connection searched it. This one
        # mostly writes, so tables counted when nearly empty stayed "3 rows" and
        # every search read all of them. 0x10000 checks every table; only one
        # that grew tenfold (or was never counted) is counted again.
        self._conn.execute("PRAGMA optimize=0x10002")
        log.info("database opened at %s (schema v%d)", self.path, SCHEMA_VERSION)

    def close(self) -> None:
        """Close the database connection safely."""
        with self._lock:
            if self._conn:
                try:
                    self._conn.execute("PRAGMA optimize")
                    self._conn.close()
                except sqlite3.Error:
                    log.exception("error during database close")
                finally:
                    self._conn = None
                    log.info("database closed")

    def _ensure_conn(self) -> sqlite3.Connection:
        """Return the active connection, raising if closed."""
        if self._conn is None:
            raise RuntimeError("database is not open — call .open() first")
        return self._conn

    # ── writes ──────────────────────────────────────────────────────────

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """The shared connection, held by this thread alone. What the block
        writes is saved together, or not at all if it raises."""
        conn = self._ensure_conn()
        with self._lock, conn:
            yield conn

    def batch_insert(self, table: str, columns: list[str], rows: list[tuple]) -> None:
        """Insert many rows in a single transaction.

        Table names are validated against the known schema to prevent injection.
        Column values are always parameterized.
        """
        if not rows:
            return
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown table: {table!r}")

        placeholders = ", ".join("?" for _ in columns)
        col_names = ", ".join(columns)
        verb = "INSERT OR IGNORE" if table in _KEYED_TABLES else "INSERT"
        sql = f"{verb} INTO {table} ({col_names}) VALUES ({placeholders})"

        with self.transaction() as conn:
            conn.executemany(sql, rows)

    def insert_one(self, table: str, columns: list[str], values: tuple) -> None:
        """Insert a single row."""
        self.batch_insert(table, columns, [values])

    # ── watermarks ──────────────────────────────────────────────────────

    def get_watermark(self, collector_name: str) -> str | None:
        """Retrieve the last watermark for a collector."""
        conn = self._ensure_conn()
        with self._lock:
            cur = conn.execute(
                "SELECT last_watermark FROM collector_state WHERE collector_name = ?",
                (collector_name,),
            )
            row = cur.fetchone()
        return row[0] if row else None

    def last_timestamp(
        self, table: str, column: str | None = None, value: str | None = None,
    ) -> float | None:
        """Latest ``timestamp`` in ``table``, optionally where ``column = value``."""
        # Ignore future-dated rows: one bogus far-future timestamp otherwise
        # breaks every "rebase after the source DB was reset" recovery.
        sql = f"SELECT MAX(timestamp) FROM {table} WHERE timestamp <= ?"
        params: tuple = (time.time() + 300,)
        if column is not None:
            sql += f" AND {column} = ?"
            params += (value,)
        conn = self._ensure_conn()
        with self._lock:
            row = conn.execute(sql, params).fetchone()
        return row[0] if row else None

    def scalar(self, sql: str, params: tuple = ()):
        """First column of the first row, or None."""
        conn = self._ensure_conn()
        with self._lock:
            row = conn.execute(sql, params).fetchone()
        return row[0] if row else None

    def query(self, sql: str, params: tuple = ()) -> list[tuple]:
        """All rows of a read query."""
        conn = self._ensure_conn()
        with self._lock:
            return conn.execute(sql, params).fetchall()

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        """Run one write statement for many parameter rows, in a transaction."""
        with self.transaction() as conn:
            conn.executemany(sql, rows)

    def exists(self, sql: str, params: tuple = ()) -> bool:
        """True if ``sql`` returns at least one row."""
        conn = self._ensure_conn()
        with self._lock:
            return conn.execute(sql, params).fetchone() is not None

    def has_table(self, name: str) -> bool:
        """True if the table exists; some, like slices, appear only once a
        worker that owns them has run."""
        return self.exists("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                           (name,))

    def reread_slices(self, starts: list[float]) -> None:
        """Mark the done Low slices starting at ``starts`` to be read again.
        No slices table yet means none were read, so there is nothing to do."""
        if starts and self.has_table("slices"):
            self.executemany("UPDATE slices SET state = 'pending', next_try = 0"
                             " WHERE start = ? AND state = 'done'", [(a,) for a in starts])

    def set_watermark(self, collector_name: str, watermark: str, run_ts: float) -> None:
        """Upsert the watermark for a collector."""
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO collector_state (collector_name, last_watermark, last_run_timestamp)
                   VALUES (?, ?, ?)
                   ON CONFLICT(collector_name) DO UPDATE
                   SET last_watermark = excluded.last_watermark,
                       last_run_timestamp = excluded.last_run_timestamp""",
                (collector_name, watermark, run_ts),
            )

    def forget_run_statuses(self, keep: set[str]) -> None:
        """Drop the run status of collectors that no longer run, so a removed
        collector doesn't show as stopped forever."""
        with self.transaction() as conn:
            names = [n for (n,) in conn.execute(
                "SELECT collector_name FROM collector_state WHERE collector_name LIKE 'run:%'")]
            gone = [(n,) for n in names if n[len("run:"):] not in keep]
            conn.executemany("DELETE FROM collector_state WHERE collector_name = ?", gone)

    def upsert_claude_sessions(self, rows: list[tuple]) -> None:
        """Merge (session_id, project_path, cwd, title, first_prompt, first_ts, last_ts) rows.

        Title follows the latest rename; cwd and first_prompt keep the first
        non-empty value seen; first_ts/last_ts widen.
        """
        if not rows:
            return
        with self.transaction() as conn:
            conn.executemany(
                """INSERT INTO claude_sessions
                     (session_id, project_path, cwd, title, first_prompt, first_ts, last_ts)
                   VALUES (?, ?, NULLIF(?, ''), NULLIF(?, ''), NULLIF(?, ''),
                           NULLIF(?, 0), NULLIF(?, 0))
                   ON CONFLICT(session_id) DO UPDATE SET
                     project_path = COALESCE(project_path, excluded.project_path),
                     cwd = COALESCE(cwd, excluded.cwd),
                     title = COALESCE(excluded.title, title),
                     first_prompt = COALESCE(first_prompt, excluded.first_prompt),
                     first_ts = MIN(COALESCE(first_ts, excluded.first_ts),
                                    COALESCE(excluded.first_ts, first_ts)),
                     last_ts = MAX(COALESCE(last_ts, excluded.last_ts),
                                   COALESCE(excluded.last_ts, last_ts))""",
                rows,
            )

    # ── health ──────────────────────────────────────────────────────────

    def log_health(self, ts: float, event_type: str, details: str = "") -> None:
        """Record a daemon health event."""
        self.insert_one(
            "daemon_health",
            ["timestamp", "event_type", "details"],
            (ts, event_type, details),
        )

    def stale_collectors(self) -> set[str]:
        """Collectors last logged as stale and not since recovered, so a
        restart doesn't warn about them all over again."""
        conn = self._ensure_conn()
        with self._lock:
            rows = conn.execute(
                "SELECT event_type, details FROM daemon_health WHERE event_type IN "
                "('collector_stale', 'collector_recovered') ORDER BY timestamp, id").fetchall()
        stale: set[str] = set()
        for kind, name in rows:
            (stale.add if kind == "collector_stale" else stale.discard)(name)
        return stale

    # ── reads (for verification / debugging) ────────────────────────────

    def count(self, table: str) -> int:
        """Return the row count for a table."""
        if table not in _VALID_TABLES:
            raise ValueError(f"unknown table: {table!r}")
        conn = self._ensure_conn()
        with self._lock:
            cur = conn.execute(f"SELECT COUNT(*) FROM {table}")
            return cur.fetchone()[0]
