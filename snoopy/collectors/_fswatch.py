"""Files changed under a folder, reported by FSEvents instead of walking it.

The stream runs on its own thread, which sleeps in CFRunLoopRun until macOS
has something to report: no timer, so no wakeups while nothing changes.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import FSEvents
from CoreFoundation import CFRunLoopGetCurrent, CFRunLoopRun, CFRunLoopStop, kCFRunLoopDefaultMode

log = logging.getLogger(__name__)

# The stream dropped events, or the folder itself moved: only walking the
# folder again tells what changed.
_RESCAN = (FSEvents.kFSEventStreamEventFlagMustScanSubDirs
           | FSEvents.kFSEventStreamEventFlagUserDropped
           | FSEvents.kFSEventStreamEventFlagKernelDropped
           | FSEvents.kFSEventStreamEventFlagRootChanged)


class Watcher:
    """Collects the paths ending in ``suffix`` that changed under ``root``.

    ``take()`` hands them over, with whether the caller must walk the folder
    again because the stream lost track."""

    def __init__(self, root: Path, suffix: str, latency: float):
        self.root = root
        self._suffix = suffix
        self._latency = latency
        # FSEvents reports real paths (symlinks resolved); callers know the
        # folder by the path they gave, so map one back to the other.
        self._real = os.path.realpath(root)
        self._lock = threading.Lock()
        self._changed: set[str] = set()
        self._rescan = False
        self._stopping = False
        self._ready = threading.Event()
        self._started = False
        self._loop = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """Start watching. False if macOS wouldn't start the stream."""
        stream = FSEvents.FSEventStreamCreate(
            None, self._callback, None, [str(self.root)],
            FSEvents.kFSEventStreamEventIdSinceNow, self._latency,
            FSEvents.kFSEventStreamCreateFlagFileEvents
            | FSEvents.kFSEventStreamCreateFlagWatchRoot,
        )
        if stream is None:
            return False
        self._thread = threading.Thread(target=self._run, args=(stream,),
                                        name=f"fswatch-{self.root.name}", daemon=True)
        self._thread.start()
        self._ready.wait()
        return self._started

    def take(self) -> tuple[set[str], bool]:
        """The paths changed since the last call, and whether to walk instead."""
        with self._lock:
            changed, rescan = self._changed, self._rescan
            self._changed, self._rescan = set(), False
        return changed, rescan

    def stop(self) -> None:
        self._stopping = True
        while self._thread is not None and self._thread.is_alive():
            if self._loop is not None:
                CFRunLoopStop(self._loop)
            self._thread.join(0.05)

    def _run(self, stream) -> None:
        try:
            self._loop = CFRunLoopGetCurrent()
            FSEvents.FSEventStreamScheduleWithRunLoop(stream, self._loop, kCFRunLoopDefaultMode)
            self._started = bool(FSEvents.FSEventStreamStart(stream))
        finally:
            self._ready.set()
        if self._started:
            while not self._stopping:
                CFRunLoopRun()  # returns only when stop() stops the loop
            FSEvents.FSEventStreamStop(stream)
        FSEvents.FSEventStreamInvalidate(stream)
        FSEvents.FSEventStreamRelease(stream)

    def _callback(self, stream_ref, info, num_events, paths, flags, ids) -> None:
        changed, rescan = set(), False
        for i in range(num_events):
            if flags[i] & _RESCAN:
                rescan = True
            path = paths[i]
            path = path.decode("utf-8", "replace") if isinstance(path, bytes) else str(path)
            if not path.endswith(self._suffix):
                continue
            if path.startswith(self._real + "/") and self._real != str(self.root):
                path = str(self.root) + path[len(self._real):]
            changed.add(path)
        with self._lock:
            self._changed |= changed
            self._rescan = self._rescan or rescan
