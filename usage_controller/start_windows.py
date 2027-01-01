"""Start 5-hour windows: one tiny message per account, so the five hours are
already running when you begin to work (rules.start_windows).

A provider's 5-hour window starts with the first message after the last one
ended. `when`: "idle" starts one whenever an account has none running, "daily"
once a day at `time` (HH:MM in the controller's zone), or when the window still
running then has ended.

The message is the proxy's own account check (`POST /credentials/verify`, a
one-word prompt pinned to one account), with the provider's smallest model at
its lowest effort (`models`). It takes the same way as any conversation, and
its answer is never read, only whether it worked.

Runs after a usage poll, which says whether a window is running. An account is
left alone while it is off, paused, cooling down, used up for the week or kept
at 100% for a set time. A started window is not tried again before it ends, and
a failure waits 15 minutes, then twice as long each time, up to 5 hours.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from . import localtime
from . import policy as policy_mod
from .mgmt import Management, ManagementError
from .scoring import Account, over_limit

LENGTH = timedelta(hours=5)
SLACK = timedelta(minutes=2)
FIRST_RETRY = timedelta(minutes=15)


def running(provider: str, usage, now: datetime) -> bool | None:
    """Whether a 5-hour window is running; None when unknown or the plan has none."""
    reset = usage.five_reset
    if usage.five_used is None:
        return None
    if reset is None:
        return False if provider == "claude" and usage.five_used == 0 else None
    if reset <= now:
        return False
    if provider == "codex":
        # A monthly allowance is reported as both windows.
        if reset == usage.week_reset or reset - now > LENGTH + SLACK:
            return None
        # Before the first message Codex names a reset five hours ahead of every reading.
        if usage.five_used == 0 and usage.observed_at and reset - usage.observed_at >= LENGTH - SLACK:
            return False
    return True


def day_start(at: str, now: datetime) -> datetime:
    """The latest moment that it was `at` (HH:MM) here."""
    hour, minute = map(int, at.split(":"))
    local = now.astimezone(localtime.LOCAL)
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if start > local:
        start = (start.replace(tzinfo=None) - timedelta(days=1)).replace(tzinfo=localtime.LOCAL)
    return start


def _usable(account: Account, policy: dict, now: datetime) -> bool:
    usage = account.usage
    if account.disabled or account.held or account.cooling or account.auth_failure or not usage:
        return False
    if (usage.week_used or 0) >= 100 and not (usage.week_reset and usage.week_reset <= now):
        return False
    limit = policy_mod.limit_for(policy, account.alias)
    return not (limit and over_limit(account, limit, policy, now)[0])


def due(policy: dict, state: dict, accounts: list, now: datetime) -> list:
    """Accounts to start a window for now. Notes in `window_starts` what it sees."""
    rule = policy["rules"]["start_windows"]
    if not policy.get("enabled", True) or not rule["enabled"]:
        return []
    starts = state.setdefault("window_starts", {})
    day = day_start(rule["time"], now) if rule["when"] == "daily" else None
    out = []
    for account in accounts:
        if not _usable(account, policy, now):
            continue
        open_now = running(account.provider, account.usage, now)
        if open_now is None:
            continue
        last = starts.get(account.name) or {}
        if open_now:
            reset = account.usage.five_reset
            if last:
                starts[account.name] = last = {"at": last["at"], "ok": True, "until": reset.isoformat(),
                                               **({"day": last["day"]} if "day" in last else {})}
            # Most of this window lies after today's time: it is today's.
            if day and reset > day + timedelta(hours=4):
                starts[account.name] = {**(last or {"at": now.isoformat(), "ok": True, "until": reset.isoformat()}),
                                        "day": day.isoformat()}
            continue
        if last.get("until") and datetime.fromisoformat(last["until"]) > now:
            continue
        if day and (last.get("day") == day.isoformat() or now >= day + LENGTH):
            continue
        out.append(account)
    return out


def run(api: Management, policy: dict, state: dict, accounts: list, now: datetime) -> list[str]:
    """Start what is due; returns a line per account for the journal."""
    rule, lines = policy["rules"]["start_windows"], []
    for account in due(policy, state, accounts, now):
        name = account.alias or "an unnamed account"
        last = state["window_starts"].get(account.name) or {}
        entry = {"at": now.isoformat(), **({"day": last["day"]} if "day" in last else {})}
        try:
            api.send_tiny(account.name, rule["models"][account.provider])
            entry.update(ok=True, until=(now + LENGTH).isoformat())
            if rule["when"] == "daily":
                entry["day"] = day_start(rule["time"], now).isoformat()
            lines.append(f"{name}: 5-hour window started")
        except (ManagementError, KeyError) as exc:
            failures = int(last.get("failures", 0)) + 1
            wait = min(FIRST_RETRY * 2 ** min(failures - 1, 10), LENGTH)
            why = str(exc) if isinstance(exc, ManagementError) else "no model set for this provider"
            entry.update(ok=False, failures=failures, error=why, until=(now + wait).isoformat())
            lines.append(f"{name}: 5-hour window not started ({why}); next try {_clock(now + wait)}")
        state["window_starts"][account.name] = entry
    return lines


def _clock(at: datetime) -> str:
    return f"{at.astimezone(localtime.LOCAL):%H:%M}"


def problems(policy: dict, state: dict, names: dict, now: datetime) -> list[str]:
    """What the page says under the switch: accounts whose last try failed."""
    if not policy["rules"]["start_windows"]["enabled"]:
        return []
    return [f"{names[name]}: the message failed, next try {_clock(datetime.fromisoformat(entry['until']))}."
            for name, entry in (state.get("window_starts") or {}).items()
            if name in names and not entry.get("ok") and datetime.fromisoformat(entry["until"]) > now]
