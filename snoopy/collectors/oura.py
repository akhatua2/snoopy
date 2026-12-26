"""Oura Ring collector — pulls daily sleep, readiness, and activity from the Oura API v2.

Checks every few hours. Fetches from two days before the last stored day
(so late ring syncs and timezone edges get filled in), or the last 30 days on a
first run, so any gap backfills by itself. Upserts into oura_daily keyed on day.
A request that fails leaves what's saved alone, and is asked for again from the
same day until it works.
"""

import json
import logging
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import snoopy.config as config
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

_BASE_URL = "https://api.ouraring.com/v2/usercollection"

_ENDPOINTS = [
    "daily_sleep",
    "sleep",
    "daily_readiness",
    "daily_activity",
    "daily_stress",
    "daily_spo2",
]


def _api_get(endpoint: str, params: dict, token: str) -> dict:
    """GET request to Oura API v2. Returns parsed JSON."""
    query = "&".join(f"{k}={v}" for k, v in params.items())
    url = f"{_BASE_URL}/{endpoint}?{query}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _fetch_all(token: str, starts: dict[str, str], end_date: str) -> dict[str, list]:
    """Fetch each endpoint from its own start day. Returns {endpoint: data_list},
    without the ones that failed: "no answer" isn't the same as "no data"."""
    results = {}
    for ep, start_date in starts.items():
        try:
            params = {"start_date": start_date, "end_date": end_date}
            items: list = []
            for _ in range(50):  # long ranges come back in pages
                resp = _api_get(ep, params, token)
                items += resp.get("data", [])
                if not resp.get("next_token"):
                    break
                params = {**params, "next_token": resp["next_token"]}
            results[ep] = items
        except Exception:
            log.exception("[oura] failed to fetch %s", ep)
    return results


def _merge_by_day(raw: dict[str, list]) -> dict[str, dict]:
    """Merge data from all endpoints into per-day dicts."""
    days = {}

    for item in raw.get("daily_sleep", []):
        day = item.get("day")
        if not day:
            continue
        days.setdefault(day, {})["sleep_score"] = item.get("score")

    # Detailed sleep — use the "long_sleep" period (main sleep, not naps)
    for item in raw.get("sleep", []):
        day = item.get("day")
        if not day or item.get("type") != "long_sleep":
            continue
        d = days.setdefault(day, {})
        d["total_sleep_s"] = item.get("total_sleep_duration")
        d["deep_sleep_s"] = item.get("deep_sleep_duration")
        d["rem_sleep_s"] = item.get("rem_sleep_duration")
        d["light_sleep_s"] = item.get("light_sleep_duration")
        d["awake_time_s"] = item.get("awake_time")
        d["bedtime_start"] = item.get("bedtime_start")
        d["bedtime_end"] = item.get("bedtime_end")
        d["avg_heart_rate"] = item.get("average_heart_rate")
        d["avg_hrv"] = item.get("average_hrv")
        d["lowest_heart_rate"] = item.get("lowest_heart_rate")
        d["avg_breath"] = item.get("average_breath")
        d["sleep_efficiency"] = item.get("efficiency")

    for item in raw.get("daily_readiness", []):
        day = item.get("day")
        if not day:
            continue
        d = days.setdefault(day, {})
        d["readiness_score"] = item.get("score")
        d["temperature_deviation"] = item.get("temperature_deviation")

    for item in raw.get("daily_activity", []):
        day = item.get("day")
        if not day:
            continue
        d = days.setdefault(day, {})
        d["activity_score"] = item.get("score")
        d["steps"] = item.get("steps")
        d["active_calories"] = item.get("active_calories")

    for item in raw.get("daily_stress", []):
        day = item.get("day")
        if not day:
            continue
        d = days.setdefault(day, {})
        d["stress_high"] = item.get("stress_high")
        d["recovery_high"] = item.get("recovery_high")

    for item in raw.get("daily_spo2", []):
        day = item.get("day")
        if not day:
            continue
        d = days.setdefault(day, {})
        spo2 = item.get("spo2_percentage")
        if isinstance(spo2, dict):
            d["spo2_percentage"] = spo2.get("average")
        else:
            d["spo2_percentage"] = spo2

    return days


def _start_day(db, today):
    """Two days before the newest stored day, or 30 days back if there's none."""
    row = db._ensure_conn().execute("SELECT max(day) FROM oura_daily").fetchone()
    if row and row[0]:
        last = datetime.strptime(row[0], "%Y-%m-%d").date()
        return min(last, today) - timedelta(days=2)
    return today - timedelta(days=30)


class OuraCollector(BaseCollector):
    name = "oura"
    interval = config.OURA_INTERVAL

    def setup(self) -> None:
        self._token = config.OURA_PAT
        if not self._token:
            log.warning("[oura] OURA_PAT not set — collector will be inactive")

    def collect(self) -> None:
        if not self._token:
            return

        now = time.time()
        today = datetime.now(timezone.utc).date()
        start = _start_day(self.db, today).isoformat()
        end = (today + timedelta(days=1)).isoformat()

        # {endpoint: day} for requests that failed and haven't worked since
        owed: dict[str, str] = json.loads(self.get_watermark() or "{}")
        starts = {ep: min(start, owed.get(ep, start)) for ep in _ENDPOINTS}
        raw = _fetch_all(self._token, starts, end)
        failed = {ep: day for ep, day in starts.items() if ep not in raw}
        if failed:
            # Noted before saving the rest, which moves the start day on.
            self.set_watermark(json.dumps({**owed, **failed}))
            self.soft_error(f"couldn't fetch {', '.join(failed)}, will ask again")

        self._save(_merge_by_day(raw), now)
        if owed.keys() - failed.keys():
            self.set_watermark(json.dumps(failed))

    def _save(self, merged: dict[str, dict], now: float) -> None:
        """Save each day, changing only what Oura answered about it."""
        if not merged:
            return

        upserted = 0

        with self.db.transaction() as conn:
            for day, data in merged.items():
                # Check if row exists
                existing = conn.execute(
                    "SELECT id FROM oura_daily WHERE day = ?", (day,)
                ).fetchone()

                if existing:
                    set_clause = ", ".join(f"{col} = ?" for col in (*data, "last_seen"))
                    conn.execute(
                        f"UPDATE oura_daily SET {set_clause} WHERE day = ?",
                        (*data.values(), now, day),
                    )
                else:
                    row = {"timestamp": now, "day": day, **data,
                           "first_seen": now, "last_seen": now}
                    conn.execute(
                        f"INSERT INTO oura_daily ({', '.join(row)})"
                        f" VALUES ({', '.join('?' for _ in row)})",
                        tuple(row.values()),
                    )
                upserted += 1

        if upserted:
            log.info("[%s] upserted %d day(s)", self.name, upserted)
