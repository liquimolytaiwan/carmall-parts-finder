"""How old each finder's price/stock is, for when CarMall can't be reached.

A build that can't reach CarMall keeps its previous data.json byte-for-byte (see
carmall.Unreachable and finder_build.keep_previous). Here the fetch IS the build, so a
data.json's `generated` time is exactly when its prices were last fetched — no separate
status file is needed (carmall-ngk-finder keeps one because its data.json is also rebuilt
from other sources while prices are stale).

Stale prices must not go unnoticed: once a kept finder's data is older than
STALE_MAX_HOURS, the workflow's last step fails the run so the failure email goes out.

CLI (run by the workflow after the builds): `python tools/freshness.py [finder ...]`, given
the finders whose build kept the previous data this run, prints GITHUB_OUTPUT lines with
the same names carmall-ngk-finder uses: stale, too_old, last_success, stale_hours,
max_hours — plus too_old_detail, one "<finder>（<when>，<hours> 小時前）" per finder over
the limit, since kept finders can each have a different last success.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Two scheduled runs a day: 48h is about four refreshes in a row without fresh prices.
STALE_MAX_HOURS = float(os.environ.get("CARMALL_STALE_MAX_HOURS", "48"))
LABELS = {"filters": "空氣芯", "pads": "來令片", "tires": "輪胎"}
TW = dt.timezone(dt.timedelta(hours=8))


def last_success(data: dict | None) -> dt.datetime | None:
    """`generated` as an aware UTC datetime, or None if missing or unparsable."""
    try:
        t = dt.datetime.fromisoformat(str(data["generated"]).replace("Z", "+00:00"))
    except (TypeError, KeyError, ValueError):
        return None
    return t if t.tzinfo is not None else None    # can't tell how old it is: unknown


def age(data: dict | None, now: dt.datetime | None = None) -> dict:
    """-> {"when": Taiwan time or "不明", "hours": float or None, "too_old": bool}.
    An unknown age counts as too old."""
    last = last_success(data)
    now = now or dt.datetime.now(dt.timezone.utc)
    hours = (now - last).total_seconds() / 3600 if last else None
    return {
        "when": last.astimezone(TW).strftime("%Y-%m-%d %H:%M") + "（台灣）" if last else "不明",
        "hours": hours,
        "too_old": hours is None or hours > STALE_MAX_HOURS,
    }


def load(finder: str) -> dict | None:
    try:
        with open(os.path.join(ROOT, finder, "data.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def outputs(stale_finders: list[str], now: dt.datetime | None = None) -> dict[str, str]:
    if not stale_finders:
        return {"stale": "false", "too_old": "false"}
    ages = {f: age(load(f), now) for f in stale_finders}
    oldest = max(ages.values(), key=lambda a: float("inf") if a["hours"] is None else a["hours"])
    too_old = [f for f, a in ages.items() if a["too_old"]]
    return {
        "stale": "true",
        "too_old": "true" if too_old else "false",
        # The oldest of the kept finders, which is the one that decides too_old.
        "last_success": oldest["when"],
        "stale_hours": f"{oldest['hours']:.1f}" if oldest["hours"] is not None else "unknown",
        "max_hours": f"{STALE_MAX_HOURS:g}",
        "too_old_detail": "、".join(
            f"{LABELS.get(f, f)}（{ages[f]['when']}，"
            + (f"{ages[f]['hours']:.0f} 小時前）" if ages[f]["hours"] is not None else "時間不明）")
            for f in too_old),
    }


if __name__ == "__main__":
    for k, v in outputs(sys.argv[1:]).items():
        print(f"{k}={v}")
