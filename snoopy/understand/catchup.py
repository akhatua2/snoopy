"""Read waiting slices quickly in the background, several at a time.

The daemon reads a few slices per pass; after a long gap (a fresh install, the
model down for a day) that can take hours. This reads today first, then past
days newest first, in short runs of consecutive slices so each slice still
sees the one before it. Safe to run beside the daemon: a slice read twice only
costs one extra call.

    python -m snoopy.understand.catchup [--threads 8] [--tier default|flex]
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import queue
import sqlite3
import threading
import time

from snoopy import config
from snoopy.db import connect
from snoopy.understand import slices
from snoopy.understand.provider import get_provider

log = logging.getLogger(__name__)
RUN = 12  # consecutive slices per job


def jobs(conn: sqlite3.Connection, now: float) -> list[list[float]]:
    slices.enqueue(conn, now)
    rows = [r[0] for r in conn.execute(
        "SELECT start FROM slices WHERE state = 'pending' ORDER BY start")]
    today = slices._midnight(dt.date.fromtimestamp(now))
    last = conn.execute("SELECT MAX(start) FROM slices WHERE state != 'pending' AND start >= ?",
                        (today,)).fetchone()[0] or today
    order = ([a for a in rows if a >= last] + [a for a in rows if today <= a < last])
    days: dict[float, list[float]] = {}
    for a in rows:
        if a < today:
            days.setdefault(slices._midnight(dt.date.fromtimestamp(a)), []).append(a)
    for d in sorted(days, reverse=True):
        order += days[d]
    out: list[list[float]] = []
    for a in order:
        if out and len(out[-1]) < RUN and a - out[-1][-1] == slices.SLICE_S:
            out[-1].append(a)
        else:
            out.append([a])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--tier", default="default",
                    help="default answers in seconds; flex is half price but queues")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    provider = get_provider()
    if provider is None:
        raise SystemExit("no summaries picked (choose Online or Local in the menu bar)")
    provider.tier = args.tier
    if args.tier == "default":
        provider.timeout_s = 60.0  # flex can queue for minutes; default answers in seconds
    from snoopy.screen.sck import jpeg_bytes
    lock = threading.Lock()  # PyObjC loads Quartz lazily; keep image work on one thread at a time

    def load(p):
        with lock:
            return jpeg_bytes(p, config.NOTE_IMAGE_QUALITY)
    conn = connect(config.DB_PATH, timeout=60)
    q: queue.Queue = queue.Queue()
    for j in jobs(conn, time.time()):
        q.put(j)
    log.info("%d runs waiting", q.qsize())

    def work() -> None:
        c = connect(config.DB_PATH, timeout=60)
        while True:
            try:
                run = q.get_nowait()
            except queue.Empty:
                return
            for a in run:
                state = c.execute("SELECT state FROM slices WHERE start = ?", (a,)).fetchone()
                if not state or state[0] != "pending":
                    continue
                for _ in range(5):
                    try:
                        r = slices.read_slice(c, provider, a, time.time(), load)
                        log.info("%s %s", time.strftime("%a %H:%M", time.localtime(a)), r)
                        break
                    except slices.WorldDown as e:
                        log.warning("model unreachable: %s", e)
                        time.sleep(30)
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s failed: %s", a, e)
                        break

    ts = [threading.Thread(target=work) for _ in range(args.threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    log.info("caught up")


if __name__ == "__main__":
    main()
