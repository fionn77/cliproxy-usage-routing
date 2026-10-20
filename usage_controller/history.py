"""Usage history: how fast each provider's allowance is used, hour by hour.

Every controller cycle records the weekly allowance used since the last
reading (in % of one account's week) into the current hour's bucket of its
provider, and what a full 5-hour window costs each account in weekly terms.
Readings come as whole percentages and jitter by a point, so each window keeps
the lowest % left seen since its reset (`floor`); only a reading below it
counts as use, and a jump back up or a later reset time starts a new window.

File: ~/.local/state/cliproxy-usage/history.json, next to state.json. It holds
auth file names as keys, like state.json, and never tokens or keys. Buckets
older than KEEP_DAYS are dropped.

`forecast` turns the buckets into the expected use per local hour of day,
which the planner (planner.py) simulates forward.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import localtime

KEEP_DAYS = 28
NEW_WINDOW_JUMP = 15           # % left rising this much means the window reset
DEFAULT_FIVE_HOUR_COST = 11.0  # weekly % per full 5-hour window (Claude, 2026-10-20)
MIN_COST_SAMPLE = 20.0         # weekly % used before an account's own cost counts


def path() -> Path:
    from . import controller     # looked up at call time so tests can patch STATE_PATH
    return controller.STATE_PATH.parent / "history.json"


def load(at: Path | None = None) -> dict:
    try:
        return json.loads((at or path()).read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save(history: dict, at: Path | None = None) -> None:
    at = at or path()
    at.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=at.parent, prefix=".history-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(history, stream, separators=(",", ":"))
        os.replace(tmp, at)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def hour_key(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")


def _used(entry: dict, prefix: str, left: float, reset: datetime | None) -> float:
    """% used since the last reading of one window; updates its floor."""
    floor, seen_reset = entry.get(prefix + "_floor"), entry.get(prefix + "_reset")
    reset_iso = reset.isoformat() if reset else None
    moved = bool(reset and seen_reset and reset - datetime.fromisoformat(seen_reset) > timedelta(hours=1))
    if reset_iso:
        entry[prefix + "_reset"] = reset_iso
    if floor is None or moved or left > floor + NEW_WINDOW_JUMP:
        entry[prefix + "_floor"] = left
        return 0.0
    if left < floor:
        entry[prefix + "_floor"] = left
        return floor - left
    return 0.0


def record(history: dict, accounts: list, now: datetime) -> None:
    """Add the use since the last cycle; marks the hour observed for each provider."""
    hours = history.setdefault("hours", {})
    store = history.setdefault("accounts", {})
    key = hour_key(now)
    for account in accounts:
        usage = account.usage
        if usage is None or usage.week_used is None:
            continue
        bucket = hours.setdefault(account.provider, {})
        bucket.setdefault(key, 0.0)
        entry = store.setdefault(account.name, {"provider": account.provider})
        week = _used(entry, "week", 100 - usage.week_used, usage.week_reset)
        five = _used(entry, "five", 100 - usage.five_used, usage.five_reset) if usage.five_used is not None else 0.0
        if week:
            bucket[key] = round(bucket[key] + week, 2)
            entry["week_total"] = round(entry.get("week_total", 0.0) + week, 2)
        if five:
            entry["five_total"] = round(entry.get("five_total", 0.0) + five, 2)
    oldest = hour_key(now - timedelta(days=KEEP_DAYS))
    for bucket in hours.values():
        for stale in [k for k in bucket if k < oldest]:
            del bucket[stale]


@dataclass
class Forecast:
    """Expected weekly % used per local hour of day, and per-account 5-hour costs."""
    hours_seen: int = 0
    per_hour: list = field(default_factory=lambda: [0.0] * 24)
    five_hour_cost: dict = field(default_factory=dict)   # auth name -> weekly % per full 5-hour window

    def demand(self, at: datetime, hours: float = 1.0) -> float:
        return self.per_hour[at.astimezone(localtime.LOCAL).hour] * hours

    def cost(self, name: str) -> float:
        return self.five_hour_cost.get(name, DEFAULT_FIVE_HOUR_COST)


def forecast(history: dict, provider: str, now: datetime, days: int = 14) -> Forecast:
    """Average use per local hour of day over the last `days`, from observed hours only."""
    oldest = hour_key(now - timedelta(days=days))
    current = hour_key(now)
    sums, counts = [0.0] * 24, [0] * 24
    for key, used in (history.get("hours", {}).get(provider) or {}).items():
        if key < oldest or key >= current:      # the running hour is still incomplete
            continue
        at = datetime.strptime(key, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(localtime.LOCAL)
        sums[at.hour] += used
        counts[at.hour] += 1
    seen = sum(counts)
    overall = sum(sums) / seen if seen else 0.0
    per_hour = [sums[h] / counts[h] if counts[h] else overall for h in range(24)]
    costs = {}
    for name, entry in (history.get("accounts") or {}).items():
        week, five = entry.get("week_total", 0.0), entry.get("five_total", 0.0)
        if entry.get("provider") == provider and week >= MIN_COST_SAMPLE and five > 0:
            costs[name] = min(40.0, max(3.0, week / five * 100))
    return Forecast(seen, per_hour, costs)
