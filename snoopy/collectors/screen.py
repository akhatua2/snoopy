"""Screen collector — keeps screenshots of what you're looking at.

Every few seconds (cheap: one window-list call) it decides with
`snoopy.screen.policy` whether a capture is due. A capture leaves private
browser windows out, is compared against earlier frames of the same window,
and is written as HEIC only if the policy keeps it. Nothing is captured while
the screen is locked or the display is asleep; while you're idle, checks back
off exponentially.

Frames go to DATA_DIR/screens/YYYY-MM-DD/ and one row per frame to
screen_frames. Old frames are deleted by age and by total size; their rows
stay, with path set to NULL.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import time
from dataclasses import dataclass

import Quartz
from AppKit import NSRunningApplication, NSWorkspace

import snoopy.config as config
from snoopy.buffer import Event
from snoopy.collectors import permissions
from snoopy.collectors.base import BaseCollector
from snoopy.collectors.system import _input_idle_s, _is_screen_locked, display_asleep
from snoopy.screen import sck, streaming
from snoopy.screen.policy import Policy
from snoopy.screen.privacy import PrivateWindows, Rect, Win, hidden_rects, intersect, paint

log = logging.getLogger(__name__)

_NOTIFICATION_BUNDLE = "com.apple.notificationcenterui"
_COLUMNS = ["timestamp", "trigger", "display_id", "app_name", "bundle_id", "window_title",
            "path", "width", "height", "bytes", "hidden_windows"]


def _cells_under(rects: list[Rect], display: Rect) -> frozenset[int]:
    """Signature cells covered by `rects` (global points) on `display`."""
    cw, ch = display[2] / sck.SIG_W, display[3] / sck.SIG_H
    cells: set[int] = set()
    for r in rects:
        i = intersect(r, display)
        if i is None:
            continue
        # The signature bitmap is stored top row first.
        c0, c1 = int((i[0] - display[0]) // cw), int((i[0] - display[0] + i[2]) // cw)
        r0, r1 = int((i[1] - display[1]) // ch), int((i[1] - display[1] + i[3]) // ch)
        for row in range(max(r0, 0), min(r1 + 1, sck.SIG_H)):
            for col in range(max(c0, 0), min(c1 + 1, sck.SIG_W)):
                cells.add(row * sck.SIG_W + col)
    return frozenset(cells)


@dataclass
class _Shot:
    """A captured frame, not yet written."""
    ts: float
    trigger: str
    display_id: int
    display_rect: Rect
    image: object
    hidden: list[Rect]
    app: str
    bundle: str
    title: str
    players: list[streaming.Candidate]  # visible windows that may be playing Netflix or Hulu


class ScreenCollector(BaseCollector):
    name = "screen"
    interval = config.SCREEN_INTERVAL

    def setup(self) -> None:
        self._policy = Policy(
            dwell_s=config.SCREEN_DWELL_S, check_s=config.SCREEN_CHECK_S,
            window_gap_s=config.SCREEN_WINDOW_GAP_S, restless_s=config.SCREEN_RESTLESS_S,
            progress_s=config.SCREEN_PROGRESS_S,
            hourly_cap=config.SCREEN_HOURLY_CAP, present_s=config.SCREEN_PRESENT_S,
            idle_max_s=config.SCREEN_IDLE_MAX_S)
        self._private = PrivateWindows()
        self._artwork = streaming.Artwork()
        self._bundles: dict[int, str] = {}
        self._leave: _Shot | None = None
        self._next_prune = 0.0
        self._yours = ""      # the app you last gave input to
        self._last_poll = 0.0
        self._cpu_s = 0.0
        self._cycles = 0

    # ── main loop ──────────────────────────────────────────────────────
    def collect(self) -> None:
        cpu0 = time.thread_time()
        try:
            self._collect()
        finally:
            self._cpu_s += time.thread_time() - cpu0
            self._cycles += 1
            if config.SCREEN_TRACE and self._cycles % 300 == 0:  # every ~10 min
                log.info("[screen] own CPU: %.2f s over %d cycles", self._cpu_s, self._cycles)

    def _collect(self) -> None:
        now = time.time()
        if now >= self._next_prune:
            self._next_prune = now + 3600
            self._prune(now)

        if _is_screen_locked() or display_asleep():
            self._policy.away()
            self._leave = None
            return
        idle = _input_idle_s()

        windows = self._windows()
        front = self._front(windows)
        if front is None or front.owner in config.WINDOW_EXCLUDED_APPS:
            return  # nothing in front, or the screen saver / login window
        # Input since the last poll: whatever is in front is what you're on.
        # An app that comes to the front with no input at all wasn't brought
        # there by you (an agent driving the screen, a window stealing
        # focus): it isn't what you looked at, so it isn't kept.
        if not self._yours or idle <= now - self._last_poll:
            self._yours = front.owner
        self._last_poll = now
        if front.owner != self._yours:
            if front.wid != self._policy.focus_key:
                self._trace(f"{front.owner}: skipped, came to the front without your input")
                self._flush_leave(now)
                self._policy.focus(front.wid, now)
                self._policy.skip(now)
            return

        if front.wid != self._policy.focus_key:
            self._flush_leave(now)
            self._policy.focus(front.wid, now)

        trigger = self._policy.due(now, idle)
        if trigger:
            self._shoot(front, windows, trigger, now, idle)

    def _shoot(self, front: Win, windows: list[Win], trigger: str, now: float,
               idle: float) -> None:
        content = sck.shareable_content()
        allowed = content is not None or bool(Quartz.CGPreflightScreenCaptureAccess())
        permissions.note("Screen Recording", "Snoopy", allowed)
        if content is None:
            if allowed:
                self.soft_error(f"no screen content ({sck.last_error or 'no answer'})")
            return
        private = self._private.private_ids(windows)
        if front.wid in private:
            self._trace(f"{trigger} {front.owner}: skipped, front window is private")
            self._policy.skip(now)
            self._leave = None
            return

        sc_windows = {w.windowID(): w for w in content.windows()}
        exclude = [sc_windows[wid] for wid in private if wid in sc_windows]
        banners = [w.rect for w in windows if w.bundle == _NOTIFICATION_BUNDLE]
        cx, cy = front.rect[0] + front.rect[2] / 2, front.rect[1] + front.rect[3] / 2

        displays = []
        for d in content.displays():
            f = d.frame()
            rect = (f.origin.x, f.origin.y, f.size.width, f.size.height)
            focused = rect[0] <= cx < rect[0] + rect[2] and rect[1] <= cy < rect[1] + rect[3]
            displays.append((not focused, d, rect))
        displays.sort(key=lambda t: t[0])  # focused display first

        for not_focused, display, rect in displays:
            if not_focused and trigger == "switch":
                continue
            img = sck.capture(display, exclude,
                              int(display.width() * config.SCREEN_SCALE),
                              int(display.height() * config.SCREEN_SCALE))
            if img is None:
                self.soft_error("screen capture failed")
                return
            key = ("display", display.displayID()) if not_focused else front.wid
            top = front if not not_focused else self._top_window(windows, rect)
            # A private window may have opened during the capture: it wasn't
            # excluded, so paint over it before anything is stored.
            after = self._windows()
            late = self._private.private_ids(after) - private
            hidden = hidden_rects(windows, private, rect)
            if late:
                hidden += hidden_rects(after, late, rect)
            shot = _Shot(now, trigger, display.displayID(), rect, img, hidden,
                         top.owner if top else "", top.bundle if top else "",
                         top.title if top else "",
                         streaming.candidates(windows, private, rect))
            sig = sck.signature(img)
            keep = self._policy.decide(key, sig, now, trigger, _cells_under(banners, rect),
                                       input_age=float("inf") if not_focused else idle)
            self._trace(f"{trigger} {shot.app or '?'} d{shot.display_id}: "
                        f"{self._policy.last_reason}")
            if keep:
                self._store(shot)
            elif not not_focused:
                self._leave = shot

    @staticmethod
    def _trace(msg: str) -> None:
        if config.SCREEN_TRACE:
            log.info("[screen] %s", msg)

    def _flush_leave(self, now: float) -> None:
        shot, self._leave = self._leave, None
        if shot is not None and self._policy.leave(self._policy.focus_key, now):
            shot.trigger = "leave"
            self._store(shot)

    # ── windows ────────────────────────────────────────────────────────
    def _windows(self) -> list[Win]:
        """On-screen windows, front to back, skipping invisible ones."""
        infos = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []
        out = []
        for info in infos:
            if info.get("kCGWindowAlpha", 1) == 0:
                continue
            b = info.get("kCGWindowBounds") or {}
            rect = (b.get("X", 0), b.get("Y", 0), b.get("Width", 0), b.get("Height", 0))
            if rect[2] < 2 or rect[3] < 2:
                continue
            pid = int(info.get("kCGWindowOwnerPID", 0))
            out.append(Win(int(info.get("kCGWindowNumber", 0)), pid,
                           str(info.get("kCGWindowOwnerName") or ""), self._bundle(pid),
                           str(info.get("kCGWindowName") or ""), rect,
                           int(info.get("kCGWindowLayer", 0))))
        return out

    def _bundle(self, pid: int) -> str:
        if pid not in self._bundles:
            if len(self._bundles) > 1000:
                self._bundles.clear()
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            self._bundles[pid] = str(app.bundleIdentifier() or "") if app else ""
        return self._bundles[pid]

    @staticmethod
    def _front(windows: list[Win]) -> Win | None:
        # activeApplication() asks the window server each time.
        # frontmostApplication() only updates when the main run loop spins,
        # which the daemon's collector threads never do: it went stale, so a
        # switch to another app was missed and its frames carried the old name.
        app = NSWorkspace.sharedWorkspace().activeApplication()
        if not app:
            return None
        pid = int(app.get("NSApplicationProcessIdentifier", 0))
        return next((w for w in windows if w.pid == pid and w.layer == 0), None)

    @staticmethod
    def _top_window(windows: list[Win], display: Rect) -> Win | None:
        for w in windows:
            if w.layer == 0 and intersect(w.rect, display):
                return w
        return None

    # ── storage ────────────────────────────────────────────────────────
    def _store(self, shot: _Shot) -> None:
        img = shot.image
        if shot.players:
            # Copy-protected video captures as a black box: put the show's
            # artwork there. Never lose the frame over it.
            try:
                t0 = time.perf_counter()
                img, n = streaming.cover(img, shot.display_rect,
                                         sck.size(img)[0] / shot.display_rect[2],
                                         shot.players, self._artwork)
                self._trace(f"artwork: {n} video area(s) filled in "
                            f"{(time.perf_counter() - t0) * 1000:.0f} ms")
            except Exception:
                log.exception("[screen] artwork fill failed")
        if shot.hidden:
            img = paint(img, shot.hidden, sck.size(img)[0] / shot.display_rect[2])
        day = dt.datetime.fromtimestamp(shot.ts)
        folder = config.SCREEN_DIR / day.strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{day.strftime('%H%M%S')}-{int(shot.ts * 1000) % 1000:03d}" \
                        f"-{shot.display_id}.heic"
        nbytes = sck.write_heic(img, str(path), config.SCREEN_QUALITY)
        width, height = sck.size(img)
        self.buffer.push(Event(table="screen_frames", columns=_COLUMNS, values=(
            shot.ts, shot.trigger, shot.display_id, shot.app, shot.bundle, shot.title,
            str(path), width, height, nbytes, len(shot.hidden))))
        log.debug("[screen] kept %s frame of %s (%d KB)", shot.trigger, shot.app, nbytes // 1024)

    def _has_slices(self) -> bool:
        return bool(self.db.query(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'slices'"))

    def _prune(self, now: float) -> None:
        """Delete frames older than SCREEN_KEEP_DAYS, then oldest first until
        the total is under SCREEN_MAX_BYTES, but never one from minutes not
        read yet (see snoopy.understand.slices). Rows stay, with path NULL."""
        rows = self.db.query(
            "SELECT id, timestamp, path, bytes FROM screen_frames "
            "WHERE path IS NOT NULL ORDER BY timestamp")
        if not config.SCREEN_KEEP_DAYS and not config.SCREEN_MAX_BYTES:
            return  # keeping everything
        cutoff = now - config.SCREEN_KEEP_DAYS * 86400 if config.SCREEN_KEEP_DAYS else 0
        cap = config.SCREEN_MAX_BYTES or float("inf")
        total = sum(r[3] or 0 for r in rows)
        # Never delete a screenshot whose 5 minutes haven't been read yet.
        unread = self.db.query("SELECT MIN(start) FROM slices WHERE state = 'pending'"
                               ) if self._has_slices() else [(None,)]
        keep_from = unread[0][0] if unread and unread[0][0] is not None else float("inf")
        gone = []
        for rid, ts, path, nbytes in rows:
            if ts >= cutoff and total <= cap:
                break
            if ts >= keep_from:
                break
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError:
                log.warning("[screen] could not delete %s", path)
                continue
            total -= nbytes or 0
            gone.append((rid,))
        if gone:
            self.db.executemany("UPDATE screen_frames SET path = NULL WHERE id = ?", gone)
            log.info("[screen] pruned %d old frames", len(gone))
        # Remove day folders left empty.
        if config.SCREEN_DIR.exists():
            for folder in config.SCREEN_DIR.iterdir():
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()

