"""Collector health checks.

The failure mode this guards against: a collector silently stops writing for
months (browser history stalled from Jul 27 to Sep 25; Claude sessions from
Mar 13; notifications from Feb) and nothing surfaces it until someone asks.

The check compares, for each collector, the data it has actually written
against the freshest evidence that there was something to write:
  - collectors with a real source file (Chrome's History DB, chat.db, the
    notification DB, zsh history, Claude's project directory): if that file
    changed recently but the collector's newest row is much older, the
    collector is stuck, independent of whether the interval "should" have
    fired.
  - collectors with no discrete source file (window, network, dock, …): if
    the daemon itself has been alive and recording heartbeats but the
    collector has produced nothing for a long time, that is suspicious too,
    though less certain (e.g. calendar/mail need network). The ones that only
    record while you use the Mac are judged by hours of use, not the clock.

This intentionally does not look at screen content or add any new capture;
it only reads timestamps already being recorded.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import snoopy.config as config
from snoopy.collectors.applifecycle import newest_launch

_MESSAGES_DB = Path("~/Library/Messages/chat.db").expanduser()


@dataclass
class Check:
    name: str
    table: str
    # Real files that, when they change, mean there was new data to collect.
    # None means "no discrete source" — fall back to evidence_sql or the
    # daemon-alive check.
    sources: tuple[Path, ...] | None
    max_gap_hours: float
    note: str = ""
    # SQL returning the collector's last activity, when MAX(timestamp) of its
    # table is the wrong signal (e.g. calendar only stamps new events).
    ts_sql: str | None = None
    # SQL returning the newest evidence (from other tables) that there was
    # something to collect, e.g. Slack being the frontmost app. Stale only if
    # that evidence is well past the collector's last row.
    evidence_sql: str | None = None
    # Like evidence_sql, but read from outside the DB: given the collector's
    # newest row (or when recording began), the newest time there was something to collect.
    evidence_fn: Callable[[float], float | None] | None = None


def _newest_watched_change(since: float) -> float | None:
    """When a file in the watched folders last changed, per Spotlight.

    Quiet folders are normal, so Files is judged against real changes the
    watcher should have seen, not against the clock. None when Spotlight
    can't say (indexing off, no changes since ``since``).
    """
    paths = [p for p in config.FS_WATCH_PATHS if p and os.path.isdir(p)]
    if not paths:
        return None
    query = "kMDItemFSContentChangeDate >= $time.now(-%d)" % max(
        60, int(time.time() - since))
    args = ["mdfind"]
    for p in paths:
        args += ["-onlyin", p]
    try:
        out = subprocess.run(args + [query], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    best = None
    for line in out.splitlines():
        if not line or any(pat in line for pat in config.FS_EXCLUDED_PATTERNS):
            continue
        try:
            m = os.stat(line).st_mtime
        except OSError:
            continue
        if best is None or m > best:
            best = m
    return best


def _app_focus_sql(*apps: str) -> str:
    names = ", ".join(f"'{a}'" for a in apps)
    return f"SELECT MAX(timestamp) FROM window_events WHERE app_name IN ({names})"


CHECKS: tuple[Check, ...] = (
    Check("browser (chrome)", "browser_events", (config.CHROME_HISTORY,), 24,
          ts_sql="SELECT MAX(timestamp) FROM browser_events WHERE browser = 'chrome'"),
    Check("browser (safari)", "browser_events", (config.SAFARI_HISTORY,), 24,
          ts_sql="SELECT MAX(timestamp) FROM browser_events WHERE browser = 'safari'"),
    Check("messages", "message_events", (_MESSAGES_DB,), 24),
    Check("mail", "mail_events", None, 48, "requires Full Disk Access + network"),
    Check("claude", "claude_events", (config.CLAUDE_PROJECTS_DIR,), 24,
          "hook or poller — see hook_claude_* watermarks if this fires"),
    Check("notifications", "notification_events", None, 72,
          "no fixed source path; macOS relocates this DB across versions"),
    # zsh rewrites the file (bumping mtime) without new commands, so use the
    # newest command timestamp in the file instead of its mtime.
    Check("shell", "shell_events", (config.ZSH_HISTORY,), 24),
    # Rows are written when the focused window changes and stamped with when
    # it gained focus, so judge by when the newest row ended.
    Check("window", "window_events", None, 12,
          ts_sql="SELECT timestamp + COALESCE(duration_s, 0) FROM window_events "
                 "ORDER BY timestamp DESC LIMIT 1"),
    Check("slack", "slack_events", None, 6, "only checked when Slack was frontmost",
          evidence_sql=_app_focus_sql("Slack")),
    Check("whatsapp", "whatsapp_events", None, 6, "only checked when WhatsApp was frontmost",
          evidence_sql=_app_focus_sql("WhatsApp", "\u200eWhatsApp")),
    Check("zoom", "zoom_events", None, 1, "only checked when a Zoom meeting window existed",
          evidence_sql="SELECT MAX(timestamp) FROM window_events "
                       "WHERE app_name IN ('zoom.us', 'Zoom') "
                       "AND window_title LIKE 'Zoom%Meeting%'"),
    Check("page_content", "page_content_events", None, 24,
          evidence_sql=_app_focus_sql("Google Chrome")),
    Check("network", "network_events", None, 6),
    Check("calendar", "calendar_events", None, 48,
          ts_sql="SELECT MAX(last_seen) FROM calendar_events"),
    # These record all day while the Mac is in use; a long silence with the
    # daemon running means the collector stopped.
    Check("battery", "battery_events", None, 6),
    Check("location", "location_events", None, 12, "needs Location Services"),
    Check("dock", "dock_events", None, 12, "needs Accessibility"),
    # Rows only when an app opens or quits, and most stay open for days, so
    # only flag a launch the collector missed.
    Check("apps", "app_events", None, 24, evidence_fn=newest_launch),
    # Push-based: quiet folders mean no rows, so only flag a change the
    # watcher missed.
    Check("files", "file_events", None, 24, evidence_fn=_newest_watched_change),
    Check("system", "system_events", None, 72),
)


# These have nothing to record while the Mac is locked or asleep, so their
# max_gap_hours counts hours of use: judged by the clock, a long time
# away looked like a stuck collector.
_ONLY_IN_USE = frozenset({"window", "network", "battery", "location", "dock"})


def stale_names(conn: sqlite3.Connection) -> set[str]:
    """Checks the daemon last logged as stale and not since recovered."""
    stale: set[str] = set()
    for kind, name in conn.execute(
            "SELECT event_type, details FROM daemon_health WHERE event_type IN"
            " ('collector_stale', 'collector_recovered') ORDER BY timestamp, id"):
        (stale.add if kind == "collector_stale" else stale.discard)(name)
    return stale


@dataclass
class Result:
    name: str
    status: str  # "ok" | "stale" | "no_data" | "unknown"
    last_row: float | None
    newest_source: float | None
    note: str = ""

    @property
    def stale(self) -> bool:
        return self.status in ("stale", "no_data")


def _newest_mtime(paths: tuple[Path, ...]) -> float | None:
    """Newest mtime among existing paths; directories are scanned one level deep
    for a fast recency signal (used for the Claude projects directory)."""
    best: float | None = None
    for p in paths:
        if not p.exists():
            continue
        try:
            if p.is_dir():
                for child in p.rglob("*.jsonl"):
                    m = child.stat().st_mtime
                    if best is None or m > best:
                        best = m
            else:
                m = p.stat().st_mtime
                if best is None or m > best:
                    best = m
        except OSError:
            continue
    return best


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> float | None:
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _last_row_ts(conn: sqlite3.Connection, table: str, now: float) -> float | None:
    # Ignore future-dated rows (calendar pre-scheduled notification alerts
    # showed up as "last row -575h ago" and masked real staleness).
    return _scalar(conn, f"SELECT MAX(timestamp) FROM {table} WHERE timestamp <= ?",
                   (now + 300,))


def _newest_history_ts(path: Path) -> float | None:
    """Newest `: <epoch>:` entry in the last 64 KB of an extended zsh history."""
    import re
    try:
        with open(path, "rb") as f:
            f.seek(max(0, path.stat().st_size - 65536))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    stamps = [int(m) for m in re.findall(r"^: (\d+):\d+;", tail, re.M)]
    return float(max(stamps)) if stamps else None


def _last_wake(conn: sqlite3.Connection) -> float:
    """When the Mac last woke from sleep, or 0."""
    try:
        row = conn.execute(
            "SELECT MAX(timestamp) FROM system_events WHERE event_type = 'wake'").fetchone()
    except sqlite3.OperationalError:
        return 0.0
    return float(row[0] or 0) if row else 0.0


def _in_use_s(conn: sqlite3.Connection, since: float, now: float) -> float:
    """Seconds between ``since`` and ``now`` with the Mac awake and unlocked.

    Time with no lock or sleep recorded counts as use, so if those stop being
    recorded while unlocked, a stuck collector is still reported.
    """
    def off_at_start(off: str, on: str) -> bool:
        row = conn.execute(
            "SELECT event_type FROM system_events WHERE event_type IN (?, ?)"
            " AND timestamp <= ? ORDER BY timestamp DESC, id DESC LIMIT 1",
            (off, on, since)).fetchone()
        return row is not None and row[0] == off

    locked, asleep = off_at_start("lock", "unlock"), off_at_start("sleep", "wake")
    used, at = 0.0, since
    for ts, kind in conn.execute(
            "SELECT timestamp, event_type FROM system_events"
            " WHERE event_type IN ('lock', 'unlock', 'sleep', 'wake')"
            " AND timestamp > ? AND timestamp <= ? ORDER BY timestamp, id", (since, now)):
        if not (locked or asleep):
            used += ts - at
        at = ts
        if kind in ("lock", "unlock"):
            locked = kind == "lock"
        else:
            asleep = kind == "sleep"
    return used if locked or asleep else used + now - at


def _daemon_alive_since(conn: sqlite3.Connection, since: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM daemon_health WHERE event_type = 'heartbeat' AND timestamp > ? LIMIT 1",
        (since,),
    ).fetchone()
    return row is not None


def _recording_since(conn: sqlite3.Connection) -> float | None:
    """When Snoopy first ran on this Mac, or None if it never has."""
    return _scalar(conn, "SELECT MIN(timestamp) FROM daemon_health")


def run_checks(conn: sqlite3.Connection, now: float | None = None) -> list[Result]:
    now = time.time() if now is None else now
    results = []
    for c in CHECKS:
        if c.ts_sql:
            last_row = _scalar(conn, c.ts_sql)
        else:
            last_row = _last_row_ts(conn, c.table, now)
        gap = c.max_gap_hours * 3600

        if c.evidence_fn:
            # With no rows yet, only what happened since Snoopy first ran counts.
            since = last_row if last_row is not None else _recording_since(conn)
            evidence = c.evidence_fn(since) if since is not None else None
            if since is None or evidence is None or evidence - since <= gap:
                status = "ok"
            else:
                status = "no_data" if last_row is None else "stale"
            results.append(Result(c.name, status, last_row, evidence, c.note))
            continue

        if c.evidence_sql:
            evidence = _scalar(conn, c.evidence_sql)
            if evidence is None or (last_row is not None and evidence - last_row <= gap):
                results.append(Result(c.name, "ok", last_row, evidence, c.note))
            else:
                status = "no_data" if last_row is None else "stale"
                results.append(Result(c.name, status, last_row, evidence, c.note))
            continue

        if c.sources is not None:
            if c.sources == (config.ZSH_HISTORY,) and c.sources[0].exists():
                newest_source = _newest_history_ts(c.sources[0])
            else:
                newest_source = _newest_mtime(c.sources)
            if newest_source is None:
                # Source doesn't exist on this machine (e.g. Arc not installed).
                results.append(Result(c.name, "unknown", last_row, None, c.note))
                continue
            if last_row is None or newest_source - last_row > gap:
                results.append(Result(c.name, "stale", last_row, newest_source, c.note))
            else:
                results.append(Result(c.name, "ok", last_row, newest_source, c.note))
            continue

        # No discrete source: only flag if the daemon was actually running
        # and recording other collectors during the gap.
        # A long enough silence by the clock is needed first, so the lock and
        # sleep times are only read when something might be wrong.
        if last_row is not None and (now - last_row <= gap or (
                c.name in _ONLY_IN_USE and _in_use_s(conn, last_row, now) <= gap)):
            results.append(Result(c.name, "ok", last_row, None, c.note))
        elif _daemon_alive_since(conn, now - gap):
            status = "no_data" if last_row is None else "stale"
            results.append(Result(c.name, status, last_row, None, c.note))
        else:
            results.append(Result(c.name, "unknown", last_row, None, c.note))
    return results


# ── Collector run status ─────────────────────────────────────────────────
# Written by BaseCollector._record_run as collector_state rows "run:<name>".

@dataclass
class RunStatus:
    name: str
    status: str  # "ok" | "erroring" | "not_running"
    last_ok: float | None
    error: str = ""
    errors_since_ok: int = 0
    cpu_s: float = 0.0       # its own CPU time over its runs, as of its last save...
    cpu_wall_s: float = 0.0  # ...and the time since the recorder started it
    runs: int = 0

    @property
    def cpu_share(self) -> float | None:
        """Share of one core this collector used, or None before it's known."""
        return self.cpu_s / self.cpu_wall_s if self.cpu_wall_s > 0 else None


def run_statuses(conn: sqlite3.Connection, now: float | None = None) -> list[RunStatus]:
    import json

    now = time.time() if now is None else now
    try:
        rows = conn.execute(
            "SELECT collector_name, last_watermark FROM collector_state "
            "WHERE collector_name LIKE 'run:%' ORDER BY collector_name"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    alive = _daemon_alive_since(conn, now - 600)
    woke = _last_wake(conn)
    out = []
    for key, raw in rows:
        name = key[len("run:"):]
        try:
            st = json.loads(raw)
        except (TypeError, ValueError):
            continue
        last_ok, last_err = st.get("last_ok"), st.get("last_error")
        interval = float(st.get("interval") or 60)
        # Status is persisted at most every 5 min, plus the loop interval.
        allowed = max(3 * interval, 1800)
        errs = int(st.get("errors_since_ok") or 0)
        flapping = int(st.get("recent_errors") or 0) >= 5   # half of the last 10 runs
        if last_err and (last_ok is None or last_err > last_ok) \
                and (errs >= 2 or last_ok is None or now - last_ok > allowed) or flapping:
            status = "erroring"  # one failed run between good ones is a blip
        elif alive and (last_ok is None or now - max(last_ok, woke) > allowed):
            # time asleep doesn't count: nothing runs while the Mac sleeps
            status = "not_running"
        else:
            status = "ok"
        out.append(RunStatus(name, status, last_ok, st.get("error", ""),
                             int(st.get("errors_since_ok") or 0),
                             float(st.get("cpu_s") or 0),
                             now - st["cpu_since"] if st.get("cpu_since") else 0.0,
                             int(st.get("runs") or 0)))
    return out


# ── Reading your day ─────────────────────────────────────────────────────
# Written by snoopy.understand.recover as collector_state rows "step:<name>".

@dataclass
class StepTrouble:
    name: str
    failed: int   # of its last `tries`
    tries: int
    last: float
    error: str


def step_troubles(conn: sqlite3.Connection) -> list[StepTrouble]:
    """Steps of reading your day that keep failing: the last two tries, or
    three of the last ten. One failed try between good ones is a blip."""
    import json

    from snoopy.understand.recover import STEP_PREFIX

    out = []
    try:
        rows = conn.execute("SELECT collector_name, last_watermark FROM collector_state"
                            " WHERE collector_name LIKE ? ORDER BY collector_name",
                            (STEP_PREFIX + "%",)).fetchall()
    except sqlite3.OperationalError:
        return []
    for key, raw in rows:
        try:
            st = json.loads(raw)
            tries = st["failed"]
        except (TypeError, ValueError, KeyError):
            continue
        if tries[-2:] == [True, True] or sum(tries) >= 3:
            out.append(StepTrouble(key[len(STEP_PREFIX):], sum(tries), len(tries),
                                   st.get("at") or 0.0, st.get("error") or ""))
    return out


# ── Helper binaries ──────────────────────────────────────────────────────

def missing_helpers() -> list[str]:
    """Collectors that shell out to helpers silently produce nothing when the
    helper is missing or not executable."""
    import os

    helpers = {
        "chrome_helper (pagecontent)": config.CHROME_HELPER,
        "slack_helper": config.SLACK_HELPER,
        "whatsapp_helper": config.WHATSAPP_HELPER,
        "dock_helper": config.DOCK_HELPER,
        "CalendarHelper.app": config.CALENDAR_HELPER,
        "LocationHelper.app": config.LOCATION_HELPER,
        "AudioHelper.app": config.AUDIO_HELPER,
        "CameraHelper.app": config.CAMERA_HELPER,
    }
    return [name for name, path in helpers.items()
            if not (path.exists() and (path.is_dir() or os.access(path, os.X_OK)))]


# ── Data quality ─────────────────────────────────────────────────────────
# Each of these was a real bug that went unnoticed for weeks or months.

# Rows that are byte-identical on these columns are duplicates.
_DUP_KEYS = {
    "shell_events": "timestamp, command",
    "mail_events": "timestamp, sender, subject",
    "message_events": "timestamp, contact, content_preview",
    "browser_events": "timestamp, url",
    "notification_events": "timestamp, app_name, content_preview",
    "claude_events": "timestamp, session_id, message_type, content_preview",
}

# Columns that should normally be filled in (optional row filter).
_FILLED_COLUMNS = (
    ("audio_events", "process_name", "is_active = 1"),
    ("app_events", "bundle_id", None),
    ("window_events", "window_title", None),
    ("network_events", "remote_address", None),
    ("mail_events", "sender", None),
    ("message_events", "contact", None),
)


@dataclass
class QualityIssue:
    table: str
    problem: str


def data_quality(conn: sqlite3.Connection, now: float | None = None,
                 days: float = 1.0) -> list[QualityIssue]:
    now = time.time() if now is None else now
    since = now - days * 86400
    issues: list[QualityIssue] = []

    def scalar(sql: str, params: tuple = ()):
        try:
            return conn.execute(sql, params).fetchone()[0]
        except sqlite3.OperationalError:
            return None

    for table, key in _DUP_KEYS.items():
        total = scalar(f"SELECT COUNT(*) FROM {table} WHERE timestamp > ?", (since,))
        if not total or total < 20:
            continue
        distinct = scalar(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} WHERE timestamp > ? GROUP BY {key})",
            (since,),
        )
        if distinct is not None and (total - distinct) / total > 0.05:
            issues.append(QualityIssue(
                table, f"{total - distinct} of {total} rows in the last {days:g}d are duplicates"))

    week = now - 7 * 86400
    for table, col, cond in _FILLED_COLUMNS:
        where = f"timestamp > ?{' AND ' + cond if cond else ''}"
        total = scalar(f"SELECT COUNT(*) FROM {table} WHERE {where}", (week,))
        if not total or total < 20:
            continue
        empty = scalar(
            f"SELECT COUNT(*) FROM {table} WHERE {where} AND COALESCE({col}, '') = ''",
            (week,),
        )
        if empty is not None and empty / total >= 0.95:
            issues.append(QualityIssue(
                table, f"{col} is empty in {empty} of {total} rows (last 7d)"))

    for table in sorted(set(_DUP_KEYS) | {t for t, _, _ in _FILLED_COLUMNS}
                        | {"calendar_events", "zoom_events", "page_content_events"}):
        future = scalar(f"SELECT COUNT(*) FROM {table} WHERE timestamp > ?", (now + 3600,))
        if future:
            issues.append(QualityIssue(table, f"{future} rows dated in the future"))
    return issues
