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
    though less certain (e.g. calendar/mail need network).

This intentionally does not look at screen content or add any new capture;
it only reads timestamps already being recorded.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

import snoopy.config as config

_MESSAGES_DB = Path("~/Library/Messages/chat.db").expanduser()


@dataclass
class Check:
    name: str
    table: str
    # Real files that, when they change, mean there was new data to collect.
    # None means "no discrete source" — fall back to the daemon-alive check.
    sources: tuple[Path, ...] | None
    max_gap_hours: float
    note: str = ""


CHECKS: tuple[Check, ...] = (
    Check("browser (chrome)", "browser_events", (config.CHROME_HISTORY,), 24),
    Check("browser (arc)", "browser_events", (config.ARC_HISTORY,), 24),
    Check("browser (safari)", "browser_events", (config.SAFARI_HISTORY,), 24),
    Check("messages", "message_events", (_MESSAGES_DB,), 24),
    Check("mail", "mail_events", None, 48, "requires Full Disk Access + network"),
    Check("claude", "claude_events", (config.CLAUDE_PROJECTS_DIR,), 24,
          "hook or poller — see hook_claude_* watermarks if this fires"),
    Check("notifications", "notification_events", None, 72,
          "no fixed source path; macOS relocates this DB across versions"),
    Check("shell", "shell_events", (config.ZSH_HISTORY,), 24),
    Check("window", "window_events", None, 6),
    Check("slack", "slack_events", None, 48),
    Check("whatsapp", "whatsapp_events", None, 48),
    Check("page_content", "page_content_events", None, 24),
    Check("network", "network_events", None, 6),
    Check("calendar", "calendar_events", None, 48),
)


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


def _last_row_ts(conn: sqlite3.Connection, table: str) -> float | None:
    try:
        row = conn.execute(f"SELECT MAX(timestamp) FROM {table}").fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _daemon_alive_since(conn: sqlite3.Connection, since: float) -> bool:
    row = conn.execute(
        "SELECT 1 FROM daemon_health WHERE event_type = 'heartbeat' AND timestamp > ? LIMIT 1",
        (since,),
    ).fetchone()
    return row is not None


def run_checks(conn: sqlite3.Connection, now: float | None = None) -> list[Result]:
    now = time.time() if now is None else now
    results = []
    for c in CHECKS:
        last_row = _last_row_ts(conn, c.table)
        gap = c.max_gap_hours * 3600

        if c.sources is not None:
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
        if last_row is not None and now - last_row <= gap:
            results.append(Result(c.name, "ok", last_row, None, c.note))
        elif _daemon_alive_since(conn, now - gap):
            status = "no_data" if last_row is None else "stale"
            results.append(Result(c.name, status, last_row, None, c.note))
        else:
            results.append(Result(c.name, "unknown", last_row, None, c.note))
    return results
