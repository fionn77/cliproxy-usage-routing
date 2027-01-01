"""Display-ready status for the dashboard's "Usage routing" page.

After each timer run the controller writes this file into the proxy's
usage-status directory, mounted read-only into the container, where the
usage-routing plugin renders it. Plugin pages are not authenticated, so it
holds only account short names, percentages, times and reasons: no auth file
names, e-mail addresses, tokens or keys.
"""
from __future__ import annotations

import json
import re
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import controller
from . import localtime
from . import policy as policy_mod
from . import reset_watch

# The plugin reads this file inside the proxy's data directory (CLIPROXY_DIR).
STATUS_PATH = Path(os.environ.get("CLIPROXY_USAGE_STATUS") or
                   Path(os.environ.get("CLIPROXY_DIR", "/srv/docker/cliproxy")) / "usage-status/status.json")
LOCAL = localtime.LOCAL


def when(iso: str | None, now: datetime) -> str:
    if not iso:
        return "-"
    at = datetime.fromisoformat(iso)
    delta = (at - now).total_seconds()
    if delta <= 0:
        return f"{at.astimezone(LOCAL):%a %H:%M} (passed)"
    span = f"{delta / 3600:.1f}h" if delta >= 3600 else f"{delta / 60:.0f}m"
    return f"{at.astimezone(LOCAL):%a %H:%M} (in {span})"


def left(used) -> str:
    return "-" if used is None else f"{max(0.0, 100 - used):.0f}%"


def left_pct(used) -> float | None:
    """Remaining share for the page's usage bars, 0-100, or None when unknown."""
    return None if used is None else round(min(100.0, max(0.0, 100 - used)), 1)


def reset_parts(iso: str | None, now: datetime) -> tuple[str, str]:
    """("Thu 17:49", "in 4.2h") for the cards; ("", "") when unknown."""
    if not iso:
        return "", ""
    at = datetime.fromisoformat(iso)
    delta = (at - now).total_seconds()
    if delta <= 0:
        return f"{at.astimezone(LOCAL):%a %H:%M}", "passed"
    span = f"{delta / 3600:.1f}h" if delta >= 3600 else f"{delta / 60:.0f}m"
    return f"{at.astimezone(LOCAL):%a %H:%M}", f"in {span}"


def pace(used, reset: str | None, seconds: int, now: datetime) -> dict:
    """Compare usage with elapsed time, unless the window is exhausted.

    Expired or missing observations cannot establish the current window's pace.
    The marker is the share of time left, matching bars that show quota left.
    """
    unknown = {"state": "unknown", "label": "Pace unavailable until usage and reset time are known", "time_left": None}
    if used is None or not reset:
        return unknown
    remaining = (datetime.fromisoformat(reset) - now).total_seconds()
    if remaining <= 0 or remaining > seconds:
        return unknown
    time_left = remaining / seconds * 100
    elapsed = 100 - time_left
    used = min(100, max(0, used))
    if used == 100:
        return {"state": "exhausted", "label": "Limit reached: no allowance left until this window resets",
                "time_left": round(time_left, 1)}
    gap, tolerance = used - elapsed, policy_mod.PACE_TOLERANCE_PCT
    state = "ahead" if gap > tolerance else "under" if gap < -tolerance else "on"
    label = {"ahead": "Over pace", "under": "Under pace", "on": "On pace"}[state]
    label += f": {used:.1f}% used, {elapsed:.1f}% of the window elapsed"
    if state == "on":
        label += f" (within {tolerance} percentage points)"
    return {"state": state, "label": label, "time_left": round(time_left, 1)}


def routing_ranks(rows: list[dict]) -> dict:
    """Ordinal display of proxy priority tiers; disabled accounts do not rank.

    Equal native priorities remain tied. Proxy routing values are unchanged.
    """
    def priority(row):
        return row["priority"] if row["new_priority"] is None else row["new_priority"]
    tiers = sorted({priority(r) for r in rows if r["enabled"] and not r.get("stopped")}, reverse=True)
    return {r["name"]: str(tiers.index(priority(r)) + 1)
            for r in rows if r["enabled"] and not r.get("stopped")}


def _input(before: str, field: str, value: int, low: int, high: int, after: str) -> dict:
    """A number field inside a rule's sentence; `default` feeds Reset to default."""
    path = policy_mod.DASHBOARD_FIELDS[field]
    default = policy_mod.DEFAULTS
    for key in path:
        default = default[key]
    return {"before": before, "field": field, "value": value, "min": low, "max": high,
            "after": after, "default": default}


def _watch_sources(watch: dict) -> list[dict]:
    """The trackers checked, per provider: [{provider, off, sites: [{name, url}]}]."""
    known = ["codex", "claude"]
    providers = known + sorted(set(watch.get("sources") or {}) - set(known))
    out = []
    for provider in providers:
        sites = [{"name": s["name"], "url": "{0.scheme}://{0.netloc}/".format(urlsplit(s["url"]))}
                 for s in reset_watch.sources_for(watch, provider)]
        if sites:
            out.append({"provider": provider.capitalize(), "sites": sites,
                        "off": not (watch.get("check_minutes") or {}).get(provider)})
    return out


def _hold_note(hold: dict, proxy: dict | None) -> str:
    """What the Conversation hold card says about the proxy's live setting."""
    proxy = proxy or {}
    if proxy and not proxy.get("affinity"):
        return "Session affinity is off in the proxy, so conversations already switch freely."
    now = f" Proxy now: {_ttl_text(proxy['ttl'])}." if proxy.get("ttl") else ""
    if not hold["enabled"]:
        return "Off: the proxy keeps its own setting." + now
    return ("Every provider; each request restarts it. Keep it above the prompt cache (Claude: 5 min). "
            "Saving re-sorts open conversations once." + now)


def _ttl_text(ttl: str) -> str:
    minutes = controller.duration_minutes(ttl)
    if minutes is None:
        return ttl
    return f"{minutes / 60:g} h" if minutes >= 60 and minutes % 60 == 0 else f"{minutes:g} min"


def _start_detail(rule: dict) -> str:
    if not rule["enabled"]:
        return "A window starts with your first message."
    if rule["when"] == "daily":
        hour, minute = rule["time"].split(":")
        return (f"Sends one word to the smallest model, so the first window of the day ends around "
                f"{(int(hour) + 5) % 24:02d}:{minute}. If one is still running then, once it has ended.")
    return "Sends one word to the smallest model as soon as the last window has ended, day and night."


def options(policy: dict, proxy_hold: dict | None = None, start_problems: list | None = None) -> list[dict]:
    rules = policy["rules"]
    head, flap, watch = rules["five_hour_headroom"], rules["anti_flapping"], rules["reset_watch"]
    hold = rules["session_hold"]
    return [
        {"field": "controller", "label": "Controller", "on": policy["enabled"],
         "detail": "Polls usage at the selected interval; applies saved limits immediately."},
        {"field": "expiring_weekly_first", "label": "Expiring weekly first", "on": rules["expiring_weekly_first"]["enabled"],
         "detail": "Use weekly allowance that resets soonest first (automatic order only)."},
        {"field": "five_hour_headroom", "label": "5-hour headroom", "on": head["enabled"],
         "detail": f"Avoid accounts with under {head['min_remaining_pct']}% of 5h left "
                   f"unless it resets within {head['reset_grace_minutes']} min.",
         # Editable on the page: sentence parts around number fields.
         "inputs": [_input("Avoid accounts under", "five_hour_min_remaining_pct", head["min_remaining_pct"], 0, 100, "% of 5h left"),
                    _input("unless it resets within", "five_hour_reset_grace_minutes", head["reset_grace_minutes"], 0, 300, "min")]},
        {"field": "anti_flapping", "label": "Anti-flapping", "on": flap["enabled"],
         "detail": f"Switch only on a {flap['margin_pct']}% margin, at most every {flap['min_interval_minutes']}m "
                   "(automatic order only).",
         "inputs": [_input("Switch only to an account scoring", "anti_flapping_margin_pct", flap["margin_pct"], 0, 200, "% better"),
                    _input("at most every", "anti_flapping_min_interval_minutes", flap["min_interval_minutes"], 0, 1440, "min")],
         "note": "Automatic order only."},
        {"field": "session_hold", "label": "Conversation hold", "on": hold["enabled"],
         "detail": f"Keep a conversation on its account until it is idle for {hold['minutes']} min.",
         "inputs": [_input("Keep a conversation on its account until idle for", "session_hold_minutes",
                           hold["minutes"], 1, 10080, "min")],
         "note": _hold_note(hold, proxy_hold)},
        {"field": "reset_overrides", "label": "Reset overrides", "on": rules["reset_overrides"]["enabled"],
         "detail": f"{len(policy['overrides'])} announced reset time(s) entered."},
        {"field": "reset_watch", "label": "Reset watch", "on": watch["enabled"],
         "detail": "Checks public trackers for early resets announced on X.",
         "inputs": [_input("Check Codex every", "reset_watch_codex_minutes", watch["check_minutes"].get("codex", 0), 0, 60, "min"),
                    _input("Claude every", "reset_watch_claude_minutes", watch["check_minutes"].get("claude", 0), 0, 60, "min")],
         "sources": _watch_sources(watch),
         "note": "0 skips a provider. Change sites on Plugins page → usage-routing."},
        {"field": "reset_watch_spend_reserve", "label": "Spend held-back usage before a reset",
         "on": watch["spend_reserve"],
         "detail": f"When Codex or Claude announces a reset for everyone, your account limits pause until it "
                   f"lands (at most {watch['announcement_hours']:g} h), so the usage they hold back isn't wasted."},
        {"field": "banked_auto_use", "label": "Use banked resets before they expire",
         "on": rules["banked_auto_use"]["enabled"],
         "detail": "One minute before a banked reset would expire unused, it is used automatically. "
                   "Some only work while the account is at its limit."},
        {"field": "start_windows", "label": "Start 5-hour windows", "on": rules["start_windows"]["enabled"],
         "detail": _start_detail(rules["start_windows"]),
         "start": {"when": rules["start_windows"]["when"], "time": rules["start_windows"]["time"]},
         "note": " ".join(start_problems or [])},
    ]


def limit_fields(policy: dict) -> list[dict]:
    """Per-account limit fields the plugin declares on the Plugins page."""
    out = []
    for alias in policy["limits"]:
        for window in policy_mod.WINDOWS:
            switch, pct = policy_mod.limit_fields(alias, window)
            label = "5-hour" if window == "five_hour" else "weekly"
            out.append({"account": f"{alias} ({label})", "switch": switch, "pct": pct,
                        "pace": policy_mod.pace_field(alias, window),
                        "pace_pct": policy_mod.pace_pct_field(alias, window),
                        "until": policy_mod.until_field(alias, window)})
    return out


def _until(cfg: dict, now: datetime | None) -> datetime | None:
    return policy_mod.pace_target(cfg, now or datetime.now(localtime.LOCAL))


def limit_controls(policy: dict, alias: str, window: str, now: datetime | None = None) -> dict:
    """Independent inline editor for a single window. `until` is the
    spend-until time while it lies ahead (ISO), else empty."""
    limit = policy.get("limits", {}).get(alias)
    if not limit:
        return {"field": "", "pct_field": "", "on": False, "value": 15, "pace_field": "", "pace": False,
                "pace_pct_field": "", "pace_pct": policy_mod.PACE_TOLERANCE_PCT,
                "until_field": "", "until": "", "until_text": "", "full": window == "five_hour"}
    switch, pct = policy_mod.limit_fields(alias, window)
    cfg = policy_mod.window_settings(limit, window)
    until = _until(cfg, now)
    return {"field": switch, "pct_field": pct, "on": cfg["enabled"], "value": cfg["min_remaining_pct"],
            "pace_field": policy_mod.pace_field(alias, window), "pace": cfg["pace"],
            "pace_pct_field": policy_mod.pace_pct_field(alias, window), "pace_pct": cfg["pace_tolerance_pct"],
            "until_field": policy_mod.until_field(alias, window),
            "until": until.isoformat(timespec="minutes") if until else "",
            "until_text": f"{until.astimezone(localtime.LOCAL):%a %H:%M}" if until else "",
            "full": window == "five_hour"}


def limit_text(policy: dict, alias: str, now: datetime | None = None) -> str:
    limit = policy_mod.limit_for(policy, alias)
    if not limit:
        return ""
    def text(cfg, label):
        until = _until(cfg, now)
        free = "100% at" if label == "5h" else "free until"
        parts = (([f"{cfg['min_remaining_pct']}%"] if cfg["enabled"] else [])
                 + ([f"{free} {until.astimezone(localtime.LOCAL):%a %H:%M}"] if until else [])
                 + ([f"pace +{cfg['pace_tolerance_pct']}"] if cfg["pace"] else []))
        return f"{label} {' + '.join(parts) or 'off'}"
    return " · ".join(text(policy_mod.window_settings(limit, w), label)
                      for w, label in (("five_hour", "5h"), ("weekly", "week")))


def only_view(policy: dict, provider: str, now: datetime) -> dict:
    """A provider's Use only setting for the page: account (empty when off),
    mode (open | used-up | time), the end time and the dashboard fields."""
    rule = policy_mod.only_rule(policy, provider, now)
    view = {"field": f"only_{provider}", "until_field": f"only_{provider}_until",
            "account": "", "mode": "", "until": "", "until_text": ""}
    if rule:
        view["account"] = rule["account"]
        view["mode"] = "used-up" if rule["used_up"] else "time" if rule["until"] else "open"
        if rule["until"]:
            view["until"] = rule["until"].isoformat(timespec="minutes")
            view["until_text"] = f"{rule['until'].astimezone(localtime.LOCAL):%a %H:%M}"
    return view


def display_name(row: dict) -> str:
    """Short name only; auth file names carry e-mail addresses."""
    return row["account"] if row["account"] != row["name"] else "(unnamed account)"


EMAIL = re.compile(r"[^\s/:]+@[^\s/:]+")


def scrub(text: str, names: dict) -> str:
    """Swap auth file names for short names; hide any other e-mail address.
    Reasons, notes and errors can quote file names, and the page is public on the tailnet."""
    for name in sorted(names, key=len, reverse=True):
        text = text.replace(name, names[name])
    return EMAIL.sub("(hidden)", text)


ORDER_LISTS = (("first_choice", "5-hour window"), ("weekly_choice", "Weekly"))


def list_state(card: dict) -> str:
    """Short availability note beside an account in the order lists."""
    if card["stopped"]:
        return "paused at limit"
    if not card["enabled"]:
        return "off"
    return {"low-5h": "low 5h", "exhausted": "used up", "cooling": "cooling down"}.get(card["class"], "")


def order_lists(policy: dict, provider: str, cards: list[dict]) -> list[dict]:
    """Both order lists as places of accounts, for the page's drag editors.
    Accounts missing from a list share the place after the listed ones."""
    out = []
    for key, label in ORDER_LISTS:
        tiers = [[a for a in tier if any(c["account"] == a for c in cards)] for tier in policy_mod.order_of(policy, provider, key)]
        tiers = [tier for tier in tiers if tier]
        listed = {a for tier in tiers for a in tier}
        rest = [c["account"] for c in cards if c["account"] not in listed]
        if rest:
            tiers.append(rest)
        by_name = {c["account"]: c for c in cards}
        out.append({"label": label, "field": f"{key}_{provider}",
                    "tiers": [[{"account": a, "chosen": by_name[a]["preferred"], "state": list_state(by_name[a])}
                               for a in tier] for tier in tiers]})
    return out


def _moment(iso: str | None, now: datetime) -> str:
    """"16:21" today, "Fri 16:21" within a week, else "10 Oct"."""
    if not iso:
        return ""
    at = datetime.fromisoformat(iso).astimezone(LOCAL)
    today = now.astimezone(LOCAL)
    if at.date() == today.date():
        return f"{at:%H:%M}"
    return f"{at:%a %H:%M}" if abs((today - at).days) < 6 else f"{at.day} {at:%b}"


def countdown(iso: str, now: datetime) -> str:
    """Time left until a moment: "in 9 h 12 min", "in 12 min", "in 2 d 3 h"."""
    minutes = int((datetime.fromisoformat(iso) - now).total_seconds() // 60)
    if minutes <= 0:
        return "due now"
    days, hours, mins = minutes // 1440, minutes // 60 % 24, minutes % 60
    if days:
        return f"in {days} d {hours} h" if hours else f"in {days} d"
    if hours:
        return f"in {hours} h {mins} min" if mins else f"in {hours} h"
    return f"in {mins} min"


def _ago(iso: str | None, now: datetime) -> str:
    if not iso:
        return "never"
    minutes = max(0, (now - datetime.fromisoformat(iso)).total_seconds() / 60)
    if minutes < 1.5:
        return "just now"
    return f"{minutes:.0f} min ago" if minutes < 90 else f"{minutes / 60:.0f} h ago" if minutes < 2880 \
        else f"{minutes / 1440:.0f} days ago"


def watch_view(w: dict | None, now: datetime) -> dict | None:
    """A provider's reset watch, or None when it is off.

    The page and the card show a line only for what is still to come or needs
    fixing: a pending announcement (`announced`), every source down (`down`) or
    one source down, stale or behind (`degraded`); `quiet` shows nothing. Times come as ISO (`at`,
    `expected`) for the viewer's zone, with server-zone text as the fallback.
    The *_key/*_text fields drive Home Assistant notifications."""
    if not w or not w.get("enabled"):
        return None
    pending, last, banked = w.get("pending"), w.get("latest_reset"), w.get("latest_banked")
    down = bool(w.get("down"))

    def fresh_news(event):
        # First seen after the sources were seeded, and recently: worth a notification.
        return bool(event and event.get("news") and event.get("first_seen")
                    and now - datetime.fromisoformat(event["first_seen"]) <= timedelta(hours=6))

    expected = (pending or {}).get("expected_by") or ""
    problems = [{"name": src["name"], "problem": src["problem"], "text": src["problem_text"]}
                for src in w["sources"] if src.get("problem")]
    view = {"state": "announced" if pending else "down" if down else "degraded" if problems else "quiet",
            "label": "Reset announced" if pending else "Reset watch: no source has answered for over an hour"
            if down else ("Reset watch: " + "; ".join(p["text"] for p in problems)) if problems else "",
            "at": pending["at"] if pending else "", "at_text": _moment(pending["at"], now) if pending else "",
            "text": pending["text"] if pending else "", "url": (pending or {}).get("url") or "",
            "effect": ("Limits paused until it lands" if w.get("pause_limits") else "Limits unchanged") if pending else "",
            "expected": expected, "expected_text": _moment(expected, now) if expected else "",
            "countdown": countdown(expected, now) if expected else "",
            "warning": "No reset source has answered for over an hour." if down and pending else "",
            # Source dots only when they explain a problem.
            "sources": [{"name": src["name"],
                         "state": "down" if src["down"] else "failing" if src["error"] or src.get("problem") else "ok",
                         "title": src.get("problem_text") or src["error"] or "answering"}
                        for src in w["sources"]] if down or problems else [],
            # Per-source problems, for notifications.
            "problems": problems,
            # For Home Assistant notifications.
            "down": down, "pause_limits": bool(w.get("pause_limits")),
            "pending_key": pending["key"] if pending else "", "pending_text": pending["text"] if pending else "",
            "expected_by": expected,
            "reset_key": last["key"] if fresh_news(last) else "", "reset_text": last["text"] if last else "",
            "banked_key": banked["key"] if fresh_news(banked) else "", "banked_text": banked["text"] if banked else ""}
    return view


def banked_view(entry: dict | None, now: datetime, auto_use: bool = False) -> dict | None:
    """An account's banked resets for its card: count, expiry, whether "Use"
    works now (else why not), and the last use's outcome (30 minutes). For the
    notifications: whether an expiring one is used by itself (`auto_use`) and
    whether the outcome comes from that (`auto`)."""
    if not entry:
        return None
    result = entry.get("result") or {}
    if not entry.get("available") and not result:
        return None
    expires = (entry.get("expires") or "").replace("Z", "+00:00")
    return {"available": int(entry.get("available") or 0), "usable": bool(entry.get("usable")),
            "why": entry.get("why") or "", "expires": expires,
            "expires_text": _moment(expires, now) if expires else "",
            "result": result.get("text") or "", "spent": bool(result.get("spent")), "nonce": result.get("nonce") or "",
            "auto_use": auto_use, "auto": bool(result.get("auto"))}


def _back_at(row: dict, now: datetime) -> datetime | None:
    """When an account held back by a limit is due back: its own limit's stop
    time, or the reset of a window it has really used up (100% used and the
    proxy cooling it down, so the proxy would answer "no auth available"
    itself). None for an account that is usable or off for another reason."""
    if row.get("stopped") and row.get("until"):
        return datetime.fromisoformat(row["until"])
    if not row["enabled"] or not row.get("cooling"):
        return None
    times = [datetime.fromisoformat(reset) for used, reset in ((row.get("five_used"), row.get("five_reset")),
                                                                 (row.get("week_used"), row.get("week_reset")))
             if used is not None and used >= 100 and reset and datetime.fromisoformat(reset) > now]
    return max(times) if times else None


def limit_block(rows: list[dict], now: datetime) -> dict | None:
    """What the plugin answers while no account of a provider can serve because
    of usage limits: a provider-style "usage limit reached" (HTTP 429) instead
    of the proxy's generic "no auth available" (503), which clients retry and
    then show as a server fault.

    Only when at least one account is held back by a limit (stopped by its
    account limit, or really used up as above) and none is usable; a provider
    whose accounts are all off by hand or after access loss keeps the proxy's
    own answer. The block lasts until the first held account is due back; the
    plugin also ignores a stale status file."""
    back = {id(r): _back_at(r, now) for r in rows}
    held = [r for r in rows if back[id(r)]]
    usable = [r for r in rows if r["enabled"] and not r.get("stopped") and not back[id(r)]]
    if not held or usable:
        return None
    first = min(held, key=lambda r: back[id(r)])
    until = back[id(first)]
    if until <= now:
        return None
    week = first.get("week_reset")
    weekly = bool(week) and abs((datetime.fromisoformat(week) - until).total_seconds()) < 120 \
        and first.get("five_reset") != week
    local = until.astimezone(LOCAL)
    text = f"{local:%H:%M}" if local.date() == now.astimezone(LOCAL).date() else f"{local:%a %H:%M}"
    stops = {bool(r.get("stopped")) for r in held}
    reason = "account_limit" if stops == {True} else "used_up" if stops == {False} else "mixed"

    def unix(iso):
        return int(datetime.fromisoformat(iso).timestamp()) if iso else 0

    def used(value, blocked):
        return 100.0 if blocked else (round(float(value), 1) if value is not None else 0.0)
    return {"until": until.isoformat(), "until_unix": int(until.timestamp()), "until_text": text,
            "window": "weekly" if weekly else "five_hour", "reason": reason,
            "five_used": used(first.get("five_used"), not weekly),
            "five_reset_unix": unix(first.get("five_reset")) or (0 if weekly else int(until.timestamp())),
            "week_used": used(first.get("week_used"), weekly),
            "week_reset_unix": unix(week) or (int(until.timestamp()) if weekly else 0)}


def enable_view(result: dict | None) -> dict | None:
    """The last Enable's outcome for an account card (30 minutes)."""
    if not result:
        return None
    return {"result": result.get("text") or "", "ok": bool(result.get("ok")), "nonce": result.get("nonce") or ""}


def limits_url(value: str) -> str:
    """Where other programs may set limits (mcp_server.set_limit): a path on the proxy's
    own address or a web address, "" when they may only read."""
    value = value.strip().rstrip("/")
    return value if value.startswith(("/", "http://", "https://")) and not value.startswith("//") else ""


def build(report: dict, policy: dict, settings_source: str) -> dict:
    now = datetime.fromisoformat(report["at"])
    names = {row["name"]: display_name(row) for row in report["accounts"]}
    providers = []
    for provider, decision in report["decisions"].items():
        accounts = []
        rows = [r for r in report["accounts"] if r["provider"] == provider]
        ranks = routing_ranks(rows)
        for row in rows:
            priority = row["priority"] if row["new_priority"] is None else row["new_priority"]
            accounts.append({
                "account": display_name(row),
                "preferred": row["preferred"],
                "enabled": row["enabled"],
                "stopped": row.get("stopped", False),
                "only_held": bool(row.get("stopped")) and any(str(r).startswith("use only ")
                                                              for r in row.get("reasons") or []),
                "limit": limit_text(policy, row["account"], now),
                "five_limit": limit_controls(policy, row["account"], "five_hour", now),
                "week_limit": limit_controls(policy, row["account"], "weekly", now),
                "priority": str(priority),
                "rank": ranks.get(row["name"], "—"),
                "class": row["class"] or "-",
                "five_left": left(row["five_used"]),
                "five_reset": when(row["five_reset"], now),
                "week_left": left(row["week_used"]),
                "week_reset": when(row["week_reset"], now),
                "five_pct": left_pct(row["five_used"]),
                "week_pct": left_pct(row["week_used"]),
                "five_at": reset_parts(row["five_reset"], now)[0],
                "five_in": reset_parts(row["five_reset"], now)[1],
                "week_at": reset_parts(row["week_reset"], now)[0],
                "week_in": reset_parts(row["week_reset"], now)[1],
                # Machine-readable times for the Home Assistant publisher.
                "five_reset_iso": row["five_reset"] or "",
                "week_reset_iso": row["week_reset"] or "",
                "stopped_until": row.get("until") or "",
                "five_pace": pace(row["five_used"], row["five_reset"], 5 * 3600, now),
                "week_pace": pace(row["week_used"], row["week_reset"], 7 * 24 * 3600, now),
                "score": "-" if row["score"] is None else f"{row['score']:.2f}",
                "reasons": [scrub(r, names) for r in row["reasons"]],
                "note": scrub(row["note"] or "", names),
                "access": row.get("access") or "",
                "banked": banked_view(row.get("banked"), now, policy["enabled"]
                                      and policy["rules"]["banked_auto_use"]["enabled"]),
                "enable": enable_view(row.get("enable")),
            })
        # Cards follow your order (5-hour list, then weekly) when one is saved,
        # else the routing order.
        manual = policy_mod.manual_order(policy, provider)
        seen = list(accounts)
        if manual:
            five, week = (policy_mod.order_of(policy, provider, key) for key, _ in ORDER_LISTS)
            def place(tiers, alias):
                return next((i for i, tier in enumerate(tiers) if alias in tier), len(tiers))
            accounts.sort(key=lambda a: (place(five, a["account"]), place(week, a["account"]), seen.index(a)))
        else:
            accounts.sort(key=lambda a: (int(a["rank"]) if str(a["rank"]).isdigit() else 10**6, seen.index(a)))
        for index, item in enumerate(accounts, 1):
            item["position"] = index
        summary = scrub(decision["reason"], names) + (", switched this run" if decision["switched"] else "")
        if accounts and all(a["stopped"] or not a["enabled"] for a in accounts) \
                and any(a["stopped"] for a in accounts):
            summary = "every account is at its limit or off: requests stop until a window resets"
        # Each account's place in your two orders (Home Assistant card); unlisted
        # accounts share the last place, as in the lists.
        orders = order_lists(policy, provider, [a for a in accounts if a["account"] in policy["aliases"]])
        for item in accounts:
            item["five_place"] = item["week_place"] = None
            if manual:
                for key, order in (("five_place", orders[0]), ("week_place", orders[1])):
                    item[key] = next((i + 1 for i, tier in enumerate(order["tiers"])
                                      if any(c["account"] == item["account"] for c in tier)), None)
        # Real names for the Strict/Preferred examples on hover.
        listed = [c["account"] for tier in orders[0]["tiers"] for c in tier] if orders else []
        providers.append({"name": provider, "preferred": names.get(decision["preferred"], "-") or "-",
                          "example_first": listed[0] if listed else "the first account",
                          "example_other": listed[1] if len(listed) > 1 else "another account",
                          "summary": summary, "accounts": accounts,
                          "only": only_view(policy, provider, now),
                          "first_choice_field": f"first_choice_{provider}",
                          "first_choice": policy.get("first_choice", {}).get(provider, ""),
                          "weekly_choice_field": f"weekly_choice_{provider}",
                          "manual_order": manual,
                          "order_mode": policy.get("order_mode", {}).get(provider, "strict"),
                          "order_mode_field": f"order_mode_{provider}",
                          "reset_watch": watch_view(report.get("reset_watch", {}).get(provider), now),
                          "limit_block": limit_block(rows, now),
                          "orders": orders,
                          "choices": [r["account"] for r in rows if r["account"] in policy["aliases"]]})
    return {
        "at": report["at"],
        "updated": (f"{datetime.fromisoformat(report['usage_checked_at']).astimezone(LOCAL):%a %d %b %H:%M:%S}"
                    if report.get("usage_checked_at") else "not yet"),
        "usage_checked_at": report.get("usage_checked_at") or report["at"],
        "usage_refresh_request": report.get("usage_refresh_request", 0),
        "refresh_seconds": policy["usage_refresh_seconds"],
        "config_json": json.dumps(policy_mod.dashboard_values(policy), separators=(",", ":")),
        "pending_limit_fields": json.dumps([field for alias in report.get("pending_limits", [])
                                            for window in policy_mod.WINDOWS
                                            for field in (*policy_mod.limit_fields(alias, window),
                                                          policy_mod.pace_field(alias, window),
                                                          policy_mod.pace_pct_field(alias, window),
                                                          policy_mod.until_field(alias, window))]),
        "settings_source": settings_source,
        "options": options(policy, report.get("session_hold"), report.get("start_windows")),
        "limits_url": limits_url(os.environ.get("CLIPROXY_LIMITS_URL", "")),
        "limit_fields": limit_fields(policy),
        "providers": providers,
        "errors": [scrub(e, names) for e in report.get("errors", [])],
    }


def write(data: dict, path: Path | None = None) -> bool:
    """Atomic write; False (and nothing written) when the directory is missing."""
    path = path or STATUS_PATH
    if not path.parent.is_dir():
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".status-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, indent=1)
            stream.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True
