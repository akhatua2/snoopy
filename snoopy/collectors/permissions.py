"""Permissions macOS can refuse a collector.

A refused permission doesn't crash anything: the helper or script just gets
nothing back, so the collector would record nothing and look healthy. Code
that hits one calls ``note`` with whether the permission held, and the
collector's run loop (each collector runs on its own thread) keeps reporting
it as a failure until a later call finds it granted. The panel turns that into
a "Needs … access" line that opens the right System Settings pane.
"""

from __future__ import annotations

import threading

# Exit status our Swift helpers use when macOS refuses them (EX_NOPERM).
EXIT_NO_PERMISSION = 77

_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_"
SETTINGS_URLS = {
    "Full Disk Access": _PANE + "AllFiles",
    "Accessibility": _PANE + "Accessibility",
    "Automation": _PANE + "Automation",
    "Screen Recording": _PANE + "ScreenCapture",
    "Location Services": _PANE + "LocationServices",
    "Calendars": _PANE + "Calendars",
    "Reminders": _PANE + "Reminders",
    "Microphone": _PANE + "Microphone",
    "Camera": _PANE + "Camera",
}

_seen = threading.local()


def note(permission: str, subject: str, granted: bool) -> None:
    """Record that ``subject`` (an app or helper) did or didn't get
    ``permission`` (a key of SETTINGS_URLS) on this thread's collection."""
    if not hasattr(_seen, "notes"):
        _seen.notes = {}
    _seen.notes[(permission, subject)] = granted


def take() -> dict[tuple[str, str], bool]:
    """What this thread noted since the last call, and clear it."""
    notes = getattr(_seen, "notes", {})
    _seen.notes = {}
    return notes


def message(refused: set[tuple[str, str]]) -> str:
    """'Needs Accessibility access: Slack, WhatsApp' for the first permission
    refused (one fix at a time), or ''."""
    if not refused:
        return ""
    first = min(p for p, _s in refused)
    return f"Needs {first} access: " + ", ".join(sorted(s for p, s in refused if p == first))


def parse(error: str) -> tuple[str, str] | None:
    """(permission, subjects) from a ``message`` string, else None."""
    for perm in SETTINGS_URLS:
        head = f"Needs {perm} access: "
        if (error or "").startswith(head):
            return perm, error[len(head):]
    return None
