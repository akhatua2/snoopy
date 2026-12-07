"""When a screenshot is worth keeping.

Pure logic with an injected clock, so every scenario can be tested without a
screen. The collector calls it every couple of seconds; it answers two
questions: is a capture due now, and should the frame just captured be kept?

Rules, per window (a "key" is a window id, or a whole non-focused display):

- After you switch to a window and stay `dwell_s`, take one shot.
- While you stay, check every `check_s`. A window that changed since its last
  kept frame is kept once it *settles* (two checks in a row look the same):
  the end of typing a message, a finished stream, a page you stopped on.
- Changes you cause (keyboard or trackpad input since the previous check) are
  work: also kept every `progress_s` while they keep going, and never treated
  as video.
- A window that keeps changing *without* your input (video, calls, a stream,
  a scrolling log) is "restless": one frame per `restless_s` at most,
  including when you switch back to it.
- At most one kept frame per window per `window_gap_s`, or per `big_gap_s`
  when most of the screen changed (a new page or tab).
- No input for `present_s`: checks back off exponentially (check_s, 2x, 4x,
  ... up to `idle_max_s`), and any change since the last kept frame is kept.
  A movie left playing overnight gets a frame every ~20 min; a still screen
  gets none. Any input resets the backoff.
- Globally: at least `min_gap_s` between kept frames, at most `hourly_cap`.
- When you leave a window, its last unkept check can be kept as the "leave"
  frame: what it looked like when you switched away.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass, field

# A grayscale cell counts as changed when it moves by more than this (0-255).
_CELL_DELTA = 24


def changed_fraction(a: bytes | None, b: bytes | None,
                     ignore: frozenset[int] = frozenset()) -> float:
    """Share of signature cells that differ between two frames (0..1).
    Cells in `ignore` (e.g. under a notification banner) are skipped."""
    if a is None or b is None or len(a) != len(b) or not a:
        return 1.0
    total = changed = 0
    for i, (x, y) in enumerate(zip(a, b)):
        if i in ignore:
            continue
        total += 1
        if abs(x - y) > _CELL_DELTA:
            changed += 1
    return changed / total if total else 0.0


@dataclass
class _Window:
    kept_sig: bytes | None = None
    kept_at: float = float("-inf")
    last_sig: bytes | None = None
    changing_since: float | None = None
    restless: bool = False
    checked_at: float = float("-inf")


@dataclass
class Policy:
    dwell_s: float = 4.0
    check_s: float = 15.0
    changed: float = 0.01      # share of cells that must change to count
    big: float = 0.30          # share that makes it a new page, not an edit
    window_gap_s: float = 60.0
    big_gap_s: float = 10.0
    restless_s: float = 300.0
    progress_s: float = 120.0  # snapshot of work that keeps changing
    min_gap_s: float = 5.0
    hourly_cap: int = 120
    present_s: float = 120.0   # no input for this long = idle, back off
    idle_max_s: float = 1200.0
    max_windows: int = 200     # forget the least recently seen beyond this

    _windows: dict[Hashable, _Window] = field(default_factory=dict, repr=False)
    _focus: Hashable | None = field(default=None, repr=False)
    _focus_at: float = field(default=0.0, repr=False)
    _arrival_pending: bool = field(default=False, repr=False)
    _last_check: float = field(default=float("-inf"), repr=False)
    _idle_checks: int = field(default=0, repr=False)
    last_reason: str = field(default="", repr=False)  # why the last decide() said so
    _kept: deque = field(default_factory=deque, repr=False)

    @property
    def focus_key(self) -> Hashable | None:
        return self._focus

    # ── focus and timing ───────────────────────────────────────────────
    def focus(self, key: Hashable, now: float) -> None:
        """The frontmost window is `key`. Starts the dwell timer on a change."""
        if key != self._focus:
            self._focus, self._focus_at, self._arrival_pending = key, now, True

    def away(self) -> None:
        """Nothing is visible (locked, display asleep): drop the pending
        arrival shot."""
        self._arrival_pending = False

    def check_interval(self, idle_s: float) -> float:
        if idle_s < self.present_s:
            return self.check_s
        return min(self.check_s * 2 ** self._idle_checks, self.idle_max_s)

    def due(self, now: float, idle_s: float = 0.0) -> str | None:
        """'switch' once the dwell after a switch has passed; 'check' (or
        'idle' when there's been no input for a while) when the periodic check
        is due; else None."""
        if idle_s < self.present_s:
            self._idle_checks = 0
        if self._focus is None:
            return None
        if self._arrival_pending:
            return "switch" if now - self._focus_at >= self.dwell_s else None
        if now - self._last_check >= self.check_interval(idle_s):
            return "idle" if idle_s >= self.present_s else "check"
        return None

    def skip(self, now: float) -> None:
        """A due capture was not taken (e.g. the window is private)."""
        self._arrival_pending = False
        self._last_check = now

    # ── decisions ──────────────────────────────────────────────────────
    def decide(self, key: Hashable, sig: bytes, now: float, trigger: str,
               ignore: frozenset[int] = frozenset(),
               input_age: float = float("inf")) -> bool:
        """Record a captured frame for `key`; True if it should be kept.
        `input_age` is seconds since your last keyboard or trackpad input."""
        if key == self._focus:
            self._last_check = now
            if trigger == "switch":
                self._arrival_pending = False
            elif trigger == "idle":
                self._idle_checks += 1
        w = self._window(key)
        prev, w.last_sig = w.last_sig, sig
        since = now - w.checked_at if w.checked_at > float("-inf") else self.check_s
        active = input_age < since  # you did something since the previous check
        w.checked_at = now

        from_kept = changed_fraction(w.kept_sig, sig, ignore)
        if from_kept < self.changed:
            w.changing_since = None
            w.restless = False
            self.last_reason = f"same as kept ({from_kept:.1%} changed)"
            return False

        settled = prev is not None and changed_fraction(prev, sig, ignore) < self.changed
        if trigger == "check":
            # Restless = changing at two checks in a row with no input from you.
            w.restless = not active and not settled and w.changing_since is not None
        if w.changing_since is None:
            w.changing_since = now

        if trigger == "idle":
            keep = True  # checks are already sparse; any change is news
        elif w.restless:
            keep = now - w.kept_at >= self.restless_s
        elif trigger == "switch":
            keep = True  # you just arrived and stayed: that's what you're looking at
        elif active:
            keep = settled or now - w.kept_at >= self.progress_s
        else:
            keep = settled or now - w.changing_since >= self.restless_s

        gap = self.big_gap_s if from_kept >= self.big else self.window_gap_s
        state = (f"{from_kept:.1%} vs kept, "
                 f"{'restless' if w.restless else 'settled' if settled else 'changing'}, "
                 f"{'you' if active else 'no input'}")
        if not keep:
            self.last_reason = f"waiting ({state})"
        elif now - w.kept_at < gap:
            keep, self.last_reason = False, f"window gap {gap:.0f}s ({state})"
        elif not self._global_ok(now):
            keep, self.last_reason = False, f"global limit ({state})"
        else:
            self.last_reason = f"kept ({state})"
            self._mark_kept(w, sig, now)
        return keep

    def leave(self, key: Hashable, now: float) -> bool:
        """You switched away from `key`: keep its last checked frame?"""
        w = self._windows.get(key)
        if w is None or w.last_sig is None or w.restless:
            return False
        if changed_fraction(w.kept_sig, w.last_sig) < self.changed:
            return False
        if now - w.kept_at < self.big_gap_s or not self._global_ok(now):
            return False
        self._mark_kept(w, w.last_sig, now)
        return True

    # ── internals ──────────────────────────────────────────────────────
    def _window(self, key: Hashable) -> _Window:
        w = self._windows.pop(key, None) or _Window()
        self._windows[key] = w  # most recently used last
        while len(self._windows) > self.max_windows:
            self._windows.pop(next(iter(self._windows)))
        return w

    def _global_ok(self, now: float) -> bool:
        while self._kept and now - self._kept[0] >= 3600:
            self._kept.popleft()
        if self._kept and now - self._kept[-1] < self.min_gap_s:
            return False
        return len(self._kept) < self.hourly_cap

    def _mark_kept(self, w: _Window, sig: bytes, now: float) -> None:
        w.kept_sig, w.kept_at, w.changing_since = sig, now, None
        self._kept.append(now)
