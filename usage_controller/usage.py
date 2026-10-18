"""Turn provider usage payloads into scoring.Usage.

Live data comes from the provider usage endpoints, called through the proxy's
Management API `api-call` with the stored credential. Passive data comes from
the rate-limit headers the proxy records on each auth file after real traffic
(`quota.signals`); it is only a fallback while it is fresh.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from .scoring import Usage
from . import banked

# cedar_ember=1 adds the banked reset grants (banked.py) to the same answer.
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
CLAUDE_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "anthropic-beta": "oauth-2025-04-20",
    "User-Agent": "claude-cli/2.1.280 (external, cli)",
}
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_HEADERS = {
    "Authorization": "Bearer $TOKEN$",
    "Content-Type": "application/json",
    "User-Agent": "codex-tui/0.149.1",
}
FIVE_HOUR_SECONDS = 5 * 3600
WEEK_SECONDS = 7 * 24 * 3600


def _time(value) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _num(value) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def usage_request(provider: str, auth_file: dict) -> Optional[dict]:
    """The api-call body for one account, or None for unsupported providers."""
    index = auth_file.get("auth_index")
    if not index:
        return None
    if provider == "claude":
        return {"auth_index": index, "method": "GET", "url": CLAUDE_USAGE_URL, "header": dict(CLAUDE_HEADERS)}
    if provider == "codex":
        header = dict(CODEX_HEADERS)
        account_id = (auth_file.get("id_token") or {}).get("chatgpt_account_id")
        if account_id:
            header["Chatgpt-Account-Id"] = account_id
        return {"auth_index": index, "method": "GET", "url": CODEX_USAGE_URL, "header": header}
    return None


def parse_claude(body: dict, now: datetime) -> Usage:
    five = body.get("five_hour") or {}
    week = body.get("seven_day") or {}
    if _num(five.get("utilization")) is None or _num(week.get("utilization")) is None:
        raise ValueError("Claude usage payload lacks five_hour/seven_day utilization")
    return Usage(_num(five.get("utilization")), _time(five.get("resets_at")),
                 _num(week.get("utilization")), _time(week.get("resets_at")),
                 False, "live", now, banked.claude_banked(body.get("cedar_ember"), now))


def _codex_window(window: dict, now: datetime):
    used = _num(window.get("used_percent"))
    reset = _time(window.get("reset_at"))
    if reset is None and _num(window.get("reset_after_seconds")) is not None:
        reset = now + timedelta(seconds=_num(window["reset_after_seconds"]))
    return used, reset


def parse_codex(body: dict, now: datetime) -> Usage:
    limit = body.get("rate_limit") or {}
    windows = [w for w in (limit.get("primary_window"), limit.get("secondary_window")) if w]
    five = week = None
    for window in windows:
        seconds = _num(window.get("limit_window_seconds"))
        if seconds == FIVE_HOUR_SECONDS and five is None:
            five = window
        elif seconds is not None and seconds >= WEEK_SECONDS and week is None:
            week = window
    # Older payloads omit the window length: primary is 5-hour, secondary weekly.
    five = five or limit.get("primary_window")
    week = week or limit.get("secondary_window")
    if not five or not week:
        raise ValueError("Codex usage payload lacks primary/secondary windows")
    five_used, five_reset = _codex_window(five, now)
    week_used, week_reset = _codex_window(week, now)
    if five_used is None or week_used is None:
        raise ValueError("Codex usage payload lacks used_percent")
    reached = bool(limit.get("limit_reached")) or limit.get("allowed") is False
    return Usage(five_used, five_reset, week_used, week_reset, reached, "live", now, banked.codex_banked(body))


def parse_live(provider: str, body: dict, now: datetime) -> Usage:
    if provider == "claude":
        return parse_claude(body, now)
    if provider == "codex":
        return parse_codex(body, now)
    raise ValueError(f"no usage parser for provider {provider}")


def parse_passive(provider: str, auth_file: dict, now: datetime, max_age_minutes: float) -> Optional[Usage]:
    """Usage from the proxy's recorded rate-limit headers, if fresh enough."""
    quota = auth_file.get("quota") or {}
    signals = {str(k).lower(): v for k, v in (quota.get("signals") or {}).items()}
    observed = _time(quota.get("observed_at"))
    if not signals or observed is None or now - observed > timedelta(minutes=max_age_minutes):
        return None
    if provider == "claude":
        p = "anthropic-ratelimit-unified-"
        five, week = _num(signals.get(p + "5h-utilization")), _num(signals.get(p + "7d-utilization"))
        if five is None or week is None:
            return None
        reached = str(signals.get(p + "status", "")).lower() == "rejected"
        return Usage(five * 100, _time(signals.get(p + "5h-reset")), week * 100,
                     _time(signals.get(p + "7d-reset")), reached, "passive", observed)
    if provider == "codex":
        p = "x-codex-"
        windows = {}
        for slot in ("primary", "secondary"):
            minutes = _num(signals.get(f"{p}{slot}-window-minutes"))
            windows[slot] = (minutes, _num(signals.get(f"{p}{slot}-used-percent")),
                             _time(signals.get(f"{p}{slot}-reset-at")))
        five = next((w for w in windows.values() if w[0] == 300), windows["primary"])
        week = next((w for w in windows.values() if w[0] and w[0] >= 7 * 24 * 60), windows["secondary"])
        if five[1] is None or week[1] is None:
            return None
        return Usage(five[1], five[2], week[1], week[2], False, "passive", observed)
    return None
