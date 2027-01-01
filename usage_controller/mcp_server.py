"""MCP server: let an agent read usage and change account settings by request.

Streamable HTTP transport (JSON responses, no server-initiated stream), stdlib
only. One POST endpoint on any path; JSON-RPC 2.0 requests, batches and
notifications. It exposes a few fixed tools that read the status file and
write the same settings the Usage routing page and CLI write (settings.py):
it never returns credentials, auth file names or e-mail addresses.

Run on loopback (`cliproxy-usage mcp`) and publish it to your own devices
only, for example with Tailscale Serve on a port your tailnet policy limits
to them. Requests carrying an Origin header (browsers) are refused.

POST .../limit is not MCP: it sets one account's fixed limit for a program the
user works in directly, such as a desktop panel (set_limit).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agent_changes
from . import localtime
from . import policy as policy_mod
from . import settings, status_page

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "cliproxy-usage", "version": "1.0.0"}
WRITE_LOCK = threading.Lock()
APPLY_WAIT_SECONDS = 20


def _zone() -> str:
    return localtime.LOCAL.key


def _load_policy() -> dict:
    from .cli import load_policy          # dashboard values overlaid, as the CLI uses
    return load_policy("limit")[0]


def _status() -> dict:
    return json.loads(status_page.STATUS_PATH.read_text())


def _wait_applied(before: str | None) -> bool:
    """Wait for the controller's next run (the settings save starts one)."""
    deadline = time.monotonic() + APPLY_WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            if _status().get("at") != before:
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return False


def _status_at() -> str | None:
    try:
        return _status().get("at")
    except (OSError, ValueError):
        return None


def _window_text(acct: dict, key: str, label: str) -> str:
    pct = acct.get(f"{key}_pct")
    if pct is None:
        return f"{label} no data"
    text = f"{label} {pct:.0f}% left"
    if acct.get(f"{key}_at"):
        text += f" (resets {acct[f'{key}_at']}{', ' + acct[f'{key}_in'] if acct.get(f'{key}_in') else ''})"
    pace = (acct.get(f"{key}_pace") or {}).get("label")
    if pace:
        text += f"; {pace.split(':')[0].lower()}"
    return text


def status_text(status: dict | None = None) -> str:
    status = status or _status()
    lines = [f"Usage checked {status.get('updated') or status.get('at')}; times are {_zone()}."]
    for prov in status.get("providers", []):
        only = prov.get("only") or {}
        head = f"\n{prov['name'].capitalize()}: new conversations start on {prov.get('preferred', '-')}"
        if only.get("account"):
            end = {"time": f"until {only.get('until_text')}", "used-up": "until it is used up"}.get(
                only.get("mode"), "until switched off")
            head += f"; use only {only['account']} {end}"
        lines.append(head + ".")
        for acct in prov.get("accounts", []):
            state = ("paused: " + "; ".join(acct.get("reasons") or ["at its limit"])) if acct.get("stopped") \
                else "off (" + (acct.get("access") or "turned off") + ")" if not acct.get("enabled") else "in use"
            parts = [_window_text(acct, "five", "5h"), _window_text(acct, "week", "week")]
            if acct.get("limit"):
                parts.append(f"limits: {acct['limit']}")
            lines.append(f"- {acct['account']} [{state}]: " + "; ".join(parts))
    try:
        restore = policy_mod.load().get("restore", [])
    except (OSError, ValueError):
        restore = []
    for item in sorted(restore, key=lambda e: e["until"]):
        at = policy_mod.parse_time(item["until"]).astimezone(localtime.LOCAL)
        if "provider" in item:
            lines.append(f"Temporary: {item['provider']} goes back to {settings.only_values_text(item['only'])} "
                         f"at {at:%a %H:%M}.")
        else:
            lines.append(f"Temporary: {item['account']} {item['window'].replace('_', '-')} goes back to "
                         f"{settings.window_values_text(item['values'])} at {at:%a %H:%M}.")
    return "\n".join(lines)


def _account_row(alias: str) -> dict | None:
    for prov in _status().get("providers", []):
        for acct in prov.get("accounts", []):
            if acct.get("account") == alias:
                return acct
    return None


def spend_budget(alias: str, until_iso: str, policy: dict) -> str:
    """How much of the week can be used before the target, from the last reading."""
    acct = _account_row(alias)
    if not acct or acct.get("week_pct") is None or not acct.get("week_reset_iso"):
        return ""
    target = datetime.fromisoformat(until_iso)
    reset = datetime.fromisoformat(acct["week_reset_iso"])
    tolerance = policy_mod.window_settings(policy["limits"][alias], "weekly")["pace_tolerance_pct"]
    if reset <= target:
        return f" Its week resets before then ({acct.get('week_at')}), so all {acct['week_pct']:.0f}% left can be used."
    floor = (reset - target).total_seconds() / policy_mod.WINDOW_SECONDS["weekly"] * 100 - tolerance
    budget = acct["week_pct"] - floor
    if budget <= 0:
        return (f" It is already past that point ({acct['week_pct']:.0f}% left, {floor:.0f}% must be left), "
                "so it stays paused until time catches up.")
    return f" About {budget:.0f}% of its week can be used before then ({acct['week_pct']:.0f}% left now, {floor:.0f}% kept)."


# --- tools -----------------------------------------------------------------

def _window(value) -> str:
    value = (value or "weekly").replace("-", "_").lower()
    value = {"week": "weekly", "5h": "five_hour", "five": "five_hour", "5_hour": "five_hour"}.get(value, value)
    if value not in policy_mod.WINDOWS:
        raise ValueError("window is weekly or five_hour")
    return value


def _local_text(iso: str) -> str:
    return f"{datetime.fromisoformat(iso).astimezone(localtime.LOCAL):%a %H:%M}"


def _temporary(args: dict) -> str:
    """The optional `until` of a limit change: "" (lasting) or an ISO time."""
    return settings.until_value(str(args.get("until") or ""))


def _replaced(old: str, new: str, what: str) -> str:
    """Say when a setting replaces a different time still ahead, so an
    unasked extension is visible to the user."""
    at = policy_mod.parse_time(old)
    if not at or at <= datetime.now(timezone.utc) or old == new:
        return ""
    return f" This replaces {what} {_local_text(old)}."


def tool_usage_status(args: dict) -> str:
    return status_text()


def full_budget(alias: str, at: datetime) -> str:
    """When 5-hour use has to stop for the window to be at 100% at `at`."""
    stop = at - timedelta(seconds=policy_mod.WINDOW_SECONDS["five_hour"])
    acct = _account_row(alias) or {}
    tail = ""
    if acct.get("five_reset_iso"):
        reset = datetime.fromisoformat(acct["five_reset_iso"])
        if datetime.now(timezone.utc) < reset <= at:
            tail = f" Its current 5-hour window (resets {acct.get('five_at')}) can still be used up."
        elif reset > at:
            tail = (f" Its current 5-hour window resets after that ({acct.get('five_at')}), so it is paused "
                    "now to keep what is left.")
    return (f" Its 5-hour floor and pace wait until then and apply again afterwards; it starts no new 5-hour "
            f"window after {stop.astimezone(localtime.LOCAL):%a %H:%M}, so the 5-hour allowance is at 100% at "
            f"{at:%H:%M}." + tail)


def tool_spend_freely_until(args: dict) -> str:
    full = bool(args.get("five_hour_full"))
    if args.get("window"):
        windows = [_window(args["window"])]
    elif full or str(args.get("time", "")).strip().lower() == "off":
        windows = ["weekly", "five_hour"]
    else:
        windows = ["weekly"]
    with WRITE_LOCK:
        policy = _load_policy()
        aliases = settings.targets(policy, args["account"])
        until = settings.until_value(str(args.get("time", "")))
        extend = _asked(policy, args) if until else False      # switching off is always fine
        before = _status_at()
        replaced = ""
        now = datetime.now(timezone.utc)
        for alias in aliases:
            for window in windows:
                settings.check_limit_change(policy, alias, window, {"pace_until": until}, "", now, extend)
        for alias in aliases:
            for window in windows:
                old = policy_mod.window_settings(policy["limits"][alias], window)["pace_until"]
                replaced = replaced or _replaced(old, until, f"{alias}'s spend-until time")
                settings.apply_limit(policy, alias, window, {"pace_until": until})
    late = "" if _wait_applied(before) else " (Saved; the controller has not run yet.)"
    if not until:
        label = " and ".join(w.replace("_", "-") for w in windows)
        return f"{', '.join(aliases)}: spend freely switched off ({label})." + late + replaced
    at = datetime.fromisoformat(until).astimezone(localtime.LOCAL)
    lines = []
    for alias in aliases:
        text = f"{alias} may use as much as it likes until {at:%a %H:%M} ({_zone()})."
        if "weekly" in windows:
            tolerance = policy_mod.window_settings(policy["limits"][alias], "weekly")["pace_tolerance_pct"]
            text += (f" At that time it is within {tolerance} points of even weekly pace; afterwards Keep to pace "
                     "applies as set." + spend_budget(alias, until, policy))
        if "five_hour" in windows:
            text += full_budget(alias, at)
        lines.append(text)
    return "\n".join(lines) + late + replaced


def tool_keep_to_pace(args: dict) -> str:
    window = _window(args.get("window"))
    changes = {"pace": bool(args.get("on", True))}
    if args.get("points") is not None:
        points = args["points"]
        if isinstance(points, bool) or not isinstance(points, int) or not 0 <= points <= 100:
            raise ValueError("points is a whole number 0-100")
        changes["pace_tolerance_pct"] = points
    with WRITE_LOCK:
        policy = _load_policy()
        aliases = settings.targets(policy, args["account"])
        until = _temporary(args)
        _check(policy, aliases, window, changes, until, _asked(policy, args))
        before = _status_at()
        for alias in aliases:
            settings.apply_limit(policy, alias, window, changes, until=until)
    _wait_applied(before)
    lines = []
    for alias in aliases:
        cfg = policy_mod.window_settings(policy["limits"][alias], window)
        state = f"on, at most {cfg['pace_tolerance_pct']} points over even pace" if cfg["pace"] else "off"
        lines.append(f"{alias}: keep to pace ({window.replace('_', '-')}) {state}" + _until_text(policy, alias, window) + ".")
    return "\n".join(lines)


def _check(policy: dict, aliases: list, window: str, changes: dict, until: str, extend: bool) -> None:
    """Refuse the whole request when any account would keep a temporary setting too long."""
    now = datetime.now(timezone.utc)
    if not extend:                     # check all first, so a refusal writes nothing
        for alias in aliases:
            settings.check_limit_change(policy, alias, window, changes, until, now)
        return
    for alias in aliases:
        settings.check_limit_change(policy, alias, window, changes, until, now, True)


def _until_text(policy: dict, alias: str, window: str) -> str:
    items = sorted((e for e in policy.get("restore", []) if e.get("account") == alias and e.get("window") == window),
                   key=lambda e: e["until"])
    if not items:
        return ""
    return "".join(f"; at {_local_text(e['until'])} back to {settings.window_values_text(e['values'])}"
                   for e in items)


def tool_stop_below(args: dict) -> str:
    window = _window(args.get("window"))
    percent = args.get("percent")
    if percent is None:
        changes = {"enabled": False}
    elif isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
        raise ValueError("percent is a whole number 0-100, or null to switch the floor off")
    else:
        changes = {"enabled": True, "min_remaining_pct": percent}
    with WRITE_LOCK:
        policy = _load_policy()
        aliases = settings.targets(policy, args["account"])
        until = _temporary(args)
        _check(policy, aliases, window, changes, until, _asked(policy, args))
        before = _status_at()
        for alias in aliases:
            settings.apply_limit(policy, alias, window, changes, until=until)
    _wait_applied(before)
    return f"{', '.join(aliases)}: " + (f"stops below {percent}% left" if percent is not None else "no fixed floor") + \
        f" in the {window.replace('_', '-')} window" + _until_text(policy, aliases[0], window) + "."


def tool_use_only(args: dict) -> str:
    alias = args["account"]
    with WRITE_LOCK:
        policy = _load_policy()
        until = settings.only_until(str(args.get("until") or ""))
        extend = _asked(policy, args)
        before = _status_at()
        settings.check_account(policy, alias)
        provider = settings.provider_of(policy, alias)
        now = datetime.now(timezone.utc)
        settings.check_only_change(policy, provider, until, now, extend)
        old = (policy.get("only") or {}).get(provider, {}).get("until") or ""
        replaced = _replaced(old, until, "the Use only end time")
        settings.note_only_restore(policy, provider, alias, until, now)
        settings.set_only(policy, alias, until)
    applied = _wait_applied(before)
    text = settings.only_text(policy, provider) + "; the other accounts of that provider are paused."
    back = [e for e in policy.get("restore", []) if e.get("provider") == provider and e["until"] == until]
    if back:
        text += f" At {_local_text(until)} it goes back to {settings.only_values_text(back[0]['only'])}."
    acct = _account_row(alias)
    if acct and (acct.get("stopped") or not acct.get("enabled")):
        text += f" Note: {alias} itself is paused right now ({'; '.join(acct.get('reasons') or ['off'])})."
    return text + replaced + ("" if applied else " (Saved; the controller has not run yet.)")


def tool_use_all_accounts(args: dict) -> str:
    target = args.get("provider") or ""
    with WRITE_LOCK:
        policy = _load_policy()
        targets = [target] if target else [p for p in policy["providers"]
                                            if (policy.get("only") or {}).get(p, {}).get("account")]
        before = _status_at()
        for item in targets:
            provider = item if item in policy["providers"] else settings.provider_of(policy, item)
            policy["restore"] = [e for e in policy.get("restore", []) if e.get("provider") != provider]
            settings.clear_only(policy, item)
    if not targets:
        return "Use only was already off: every account is in use."
    _wait_applied(before)
    return f"Use only switched off for {', '.join(targets)}: every account is in use again."


def tool_end_early(args: dict) -> str:
    with WRITE_LOCK:
        policy = _load_policy()
        aliases = settings.targets(policy, args["account"])
        before = _status_at()
        done, errors = settings.end_temporary(policy, datetime.now(timezone.utc), early=set(aliases), api=settings.Management())
    _wait_applied(before)
    if errors:
        raise ValueError("; ".join(errors))
    return ("Ended now: " + "; ".join(done) + ".") if done else \
        f"{', '.join(aliases)}: no temporary setting was in force."


ACCOUNT = {"type": "string", "description": "Account alias as shown by usage_status, e.g. claude-home."}
ACCOUNTS = {"type": "string", "description": "Account alias as shown by usage_status (e.g. claude-home), or a "
                                            "provider (claude, codex) to set every account of it."}
WINDOW = {"type": "string", "enum": ["weekly", "five_hour"], "default": "weekly",
          "description": "Usage window; weekly unless the user means the 5-hour window."}
# Agents once moved a "until 7" to 17:00 and later set an ended request again.
EXACT_TIME = (" Use exactly the time the user gave; if it is unclear, ask instead of guessing. A temporary setting "
              "can be shortened or ended early (end_early); a request that would keep one in force past its time "
              "is refused unless user_words ask to extend or continue the usage. Never set something again after "
              "its time has passed unless the user's latest message asks for it.")
TEMPORARY = {"type": "string",
             "description": "HH:MM or ISO time: make this change temporary; at that time the previous value is "
                            "put back automatically. Give it whenever the change serves a request that has an end "
                            "time ('until 7', 'for tonight'), with that same time. Leave it out only for a lasting "
                            "change."}


def tools() -> list[dict]:
    zone = _zone()
    found = [
        {"name": "usage_status", "handler": tool_usage_status,
         "description": "Show every account's usage left (5-hour and weekly), reset times, pace, limits, which "
                        "account new conversations start on, and any Use only setting. Read this before changing "
                        "settings when the account or the effect is unclear.",
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
         "annotations": {"readOnlyHint": True}},
        {"name": "spend_freely_until", "handler": tool_spend_freely_until,
         "description": "Let an account use as much as it likes until a time, as long as it is back on even "
                        "weekly pace (within its pace points, 5 by default) when that time comes; after it, Keep to "
                        "pace applies as set. Use for 'use claude-home as much as you like until 7'. When the user "
                        "names a provider and not an account ('use Claude freely until 7'), pass the provider "
                        "(claude): every account of it is set, so none runs free when another pauses. Set "
                        "five_hour_full when they also want the 5-hour allowance at 100% at that time ('100% at 7', "
                        "'fresh at 7'): the 5-hour floor and pace are suspended until then and apply again after, "
                        "and the account starts no new 5-hour window in the last 5 hours before it. "
                        f"Times are {zone}: HH:MM means its next occurrence; an ISO time with offset is also "
                        "accepted; 'off' removes it." + EXACT_TIME,
         "inputSchema": {"type": "object", "required": ["account", "time"], "additionalProperties": False,
                         "properties": {"account": ACCOUNTS,
                                        "time": {"type": "string", "description": "HH:MM, ISO time, or off."},
                                        "five_hour_full": {"type": "boolean", "default": False,
                                                           "description": "Also have the 5-hour allowance at 100% "
                                                                          "at that time."},
                                        "window": {**WINDOW, "description": "Only this window; normally left out "
                                                                            "(weekly, plus five_hour when "
                                                                            "five_hour_full)."}}}},
        {"name": "use_only", "handler": tool_use_only,
         "description": "Use only this account for its provider: its other accounts are paused and resumed when "
                        f"this ends. until: empty (until switched off), 'used-up' (until this account is used up "
                        f"or stopped by its own limits, then the others take over), or a time (HH:MM in {zone}, "
                        "or ISO). Combine with spend_freely_until for 'use only work freely until 7'." + EXACT_TIME,
         "inputSchema": {"type": "object", "required": ["account"], "additionalProperties": False,
                         "properties": {"account": ACCOUNT,
                                        "until": {"type": "string", "description": "'', 'used-up', HH:MM or ISO time."}}}},
        {"name": "use_all_accounts", "handler": tool_use_all_accounts,
         "description": "Switch Use only off so every account is used again; for one provider (claude, codex) "
                        "or, without one, for all.",
         "inputSchema": {"type": "object", "additionalProperties": False,
                         "properties": {"provider": {"type": "string", "description": "claude or codex; optional."}}}},
        {"name": "end_early", "handler": tool_end_early,
         "description": "End an account's temporary settings now, as if their time had come: spend freely ends, "
                        "temporary floors and pace go back to what they were before, and a timed Use only of its "
                        "provider ends (or goes back to the Use only it replaced). A provider (claude, codex) ends "
                        "them for every account of it. Use only when the user asks to stop or undo them early.",
         "inputSchema": {"type": "object", "required": ["account"], "additionalProperties": False,
                         "properties": {"account": ACCOUNTS}}},
        {"name": "keep_to_pace", "handler": tool_keep_to_pace,
         "description": "Switch Keep to pace on or off for an account's window: while on, the account is paused "
                        "whenever it has used more than `points` (default 5) more of the window than the time gone "
                        "by, and resumed as soon as time catches up. `points` also sets how far over pace "
                        "spend_freely_until may end. A provider (claude, codex) sets every account of it. With `until` "
                        "the change is temporary and undone at that time." + EXACT_TIME,
         "inputSchema": {"type": "object", "required": ["account"], "additionalProperties": False,
                         "properties": {"account": ACCOUNTS, "window": WINDOW, "until": TEMPORARY,
                                        "on": {"type": "boolean", "default": True},
                                        "points": {"type": "integer", "minimum": 0, "maximum": 100}}}},
        {"name": "stop_below", "handler": tool_stop_below,
         "description": "Set a fixed floor: pause an account while less than `percent` of the window is left "
                        "(resumed after the reset). percent null switches the floor off. A provider (claude, codex) "
                        "sets every account of it. With `until` the change is temporary and the previous floor "
                        "comes back at that time." + EXACT_TIME,
         "inputSchema": {"type": "object", "required": ["account"], "additionalProperties": False,
                         "properties": {"account": ACCOUNTS, "window": WINDOW, "until": TEMPORARY,
                                        "percent": {"type": ["integer", "null"], "minimum": 0, "maximum": 100}}}},
    ]
    for tool in found:
        if tool["name"] in ASKED_TOOLS:
            tool["description"] += USER_WORDS_RULE
            schema = tool["inputSchema"]
            schema["properties"]["user_words"] = USER_WORDS
            schema["required"] = [*schema["required"], "user_words"]
    return found


# Setting changes need the user's own words asking for a usage change: "continue where you left off" once made
# an agent set an ended request again. Extending a temporary setting also needs words asking to extend.
def _undo_scope(name: str, args: dict):
    """(aliases, providers, settings before) a change can touch, for its Undo; None if unclear."""
    try:
        policy = _load_policy()
        if name == "use_only":
            aliases, providers = [], [settings.provider_of(policy, args["account"])]
        elif name == "use_all_accounts":
            target = args.get("provider") or ""
            providers = [target if target in policy["providers"] else settings.provider_of(policy, target)] \
                if target else list(policy["providers"])
            aliases = []
        else:
            aliases = settings.targets(policy, args["account"])
            providers = sorted({settings.provider_of(policy, a) for a in aliases}) if name == "end_early" else []
        return aliases, providers, settings.snapshot(policy, aliases, providers)
    except Exception:
        return None


# Every change an agent makes is sent to the phone (agent_changes.py, home_assistant.py).
NOTIFY_TOOLS = ("spend_freely_until", "use_only", "use_all_accounts", "end_early", "keep_to_pace", "stop_below")
ASKED_TOOLS = ("spend_freely_until", "use_only", "keep_to_pace", "stop_below")
USAGE_WORDS = ("usage", "use only", "freely", "limit", "account", "allowance", "quota", "pace", "floor", "percent",
               "%", "window", "claude", "codex", "nutzung", "kontingent", "frei")
EXTEND_WORDS = ("extend", "continue", "longer", "prolong", "keep going", "keep using", "carry on", "verlänger",
                "weiter", "länger")
USER_WORDS = {"type": "string",
              "description": "The user's own words from their latest message that ask for this, quoted exactly."}
USER_WORDS_RULE = (" user_words must quote the user's latest message. A request whose words do not ask for a usage "
                   "change ('continue where you left off', 'go on') is refused: ask the user instead. Extending a "
                   "temporary setting also needs words asking to extend or continue the usage.")


def _words(policy: dict, text: str) -> tuple[bool, bool]:
    """(asks for a usage change, asks to extend or continue one) in the user's words."""
    text = " ".join(str(text or "").lower().split())
    names = set(policy.get("limits", {})) | {part for alias in policy.get("limits", {})
                                             for part in alias.split("-") if len(part) > 2}
    usage = any(w in text for w in USAGE_WORDS) or any(n in text for n in names)
    return usage, usage and any(w in text for w in EXTEND_WORDS)


def _asked(policy: dict, args: dict) -> bool:
    """Refuse unless the user's words ask for a usage change; returns whether they ask to extend."""
    usage, extend = _words(policy, args.get("user_words", ""))
    if not usage:
        raise settings.Refused("The user's words do not ask for a usage change, so nothing was changed. Only "
                               "change or continue usage settings when the user's latest message says so (for "
                               "example 'continue the usage plan', 'use work freely until 7'); ask the user.")
    return extend


# --- A limit set by hand in another program -----------------------------------

def _limit_shown(alias: str, window: str, percent: int | None) -> bool:
    """The status file already has this limit, so the controller applied it."""
    row = _account_row(alias) or {}
    limit = row.get("five_limit" if window == "five_hour" else "week_limit") or {}
    return bool(limit.get("on")) == (percent is not None) and (percent is None or limit.get("value") == percent)


def set_limit(args: dict) -> dict:
    """{"account", "window", "percent"}: stop that account below percent left, null for no limit.
    The user's own change, like one on the page: no quoted words and no phone notice, and a
    temporary setting running meanwhile leaves it alone at its end (end_temporary)."""
    if not isinstance(args, dict) or set(args) != {"account", "window", "percent"}:
        raise ValueError("send account, window and percent")
    alias, window, percent = args["account"], args["window"], args["percent"]
    if window not in policy_mod.WINDOWS:
        raise ValueError("window is five_hour or weekly")
    if percent is not None and (isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100):
        raise ValueError("percent is a whole number 0-100, or null for no limit")
    changes = {"enabled": False} if percent is None else {"enabled": True, "min_remaining_pct": percent}
    with WRITE_LOCK:
        policy = _load_policy()
        if not isinstance(alias, str) or alias not in policy["limits"]:
            raise ValueError("unknown account")
        settings.apply_limit(policy, alias, window, changes, note=False)
    deadline = time.monotonic() + APPLY_WAIT_SECONDS
    applied = False
    while not applied and time.monotonic() < deadline:
        try:
            applied = _limit_shown(alias, window, percent)
        except (OSError, ValueError):
            pass
        if not applied:
            time.sleep(0.25)
    return {"saved": True, "applied": applied}


# --- JSON-RPC ----------------------------------------------------------------

def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def handle(message: dict) -> dict | None:
    """One JSON-RPC message -> its response (None for a notification)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or "method" not in message:
        return _error(message.get("id") if isinstance(message, dict) else None, -32600, "invalid request")
    method, id_, params = message["method"], message.get("id"), message.get("params") or {}
    if "id" not in message:
        return None                              # notifications/initialized and the like
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(id_, {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[1],
                             "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER,
                             "instructions": "Account usage routing for the CLIProxyAPI subscription pool. Use "
                                             "usage_status to see accounts, then the setting tools to do what the "
                                             f"user asks. Times are {_zone()}. Use exactly the time the user gives. "
                                             "Requests with an end time are put back to the previous state "
                                             "automatically at that time; give every limit changed for such a "
                                             "request the same `until`. Every setting change quotes the user's "
                                             "words (user_words); words that do not ask for a usage change, such "
                                             "as 'continue where you left off', are refused, and extending a "
                                             "temporary setting needs words asking to extend or continue the "
                                             "usage."})
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": [{k: v for k, v in t.items() if k != "handler"} for t in tools()]})
    if method == "tools/call":
        tool = next((t for t in tools() if t["name"] == params.get("name")), None)
        if tool is None:
            return _error(id_, -32602, f"unknown tool {params.get('name')}")
        args = params.get("arguments") or {}
        scope = _undo_scope(tool["name"], args) if tool["name"] in NOTIFY_TOOLS else None
        try:
            text, failed = tool["handler"](args), False
        except KeyError as exc:
            text, failed = f"missing argument {exc.args[0]}", True
        except (ValueError, OSError) as exc:
            text, failed = str(exc), True
        except Exception as exc:                 # Management API errors and the like
            text, failed = f"{type(exc).__name__}: {exc}", True
        if not failed and tool["name"] in NOTIFY_TOOLS:
            try:
                undo_id = ""
                if scope:
                    aliases, providers, before = scope
                    after = settings.snapshot(_load_policy(), aliases, providers)
                    if after != before:
                        undo_id = agent_changes.save_undo({"tool": tool["name"], "text": text[:300],
                                                           "aliases": aliases, "providers": providers,
                                                           "before": before, "after": after})
                agent_changes.record(tool["name"], text, str(args.get("user_words") or ""), undo_id=undo_id)
            except Exception:                    # the change stands; only its notice or undo is lost
                pass
        return _result(id_, {"content": [{"type": "text", "text": text}], "isError": failed})
    return _error(id_, -32601, f"method not found: {method}")


class Handler(BaseHTTPRequestHandler):
    server_version = "cliproxy-usage-mcp"

    def _send(self, code: int, body: bytes = b"", kind: str = "application/json") -> None:
        self.send_response(code)
        if body:
            self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self):
        if self.headers.get("Origin"):
            return self._send(403, b'{"error":"browser requests are not accepted"}')
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 1_000_000:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return self._send(400, json.dumps(_error(None, -32700, "parse error")).encode())
        if self.path.partition("?")[0].endswith("/limit"):
            return self._limit(payload)
        if isinstance(payload, list):
            replies = [r for r in (handle(m) for m in payload) if r is not None]
            out = replies or None
        else:
            out = handle(payload)
        if out is None:
            return self._send(202)
        self._send(200, json.dumps(out).encode())

    def _limit(self, payload) -> None:
        try:
            code, out = 200, set_limit(payload)
        except ValueError as exc:
            code, out = 400, {"error": str(exc)}
        except Exception as exc:                 # the proxy is away or refuses; its text may hold details
            print(f"limit not saved: {type(exc).__name__}", flush=True)
            code, out = 502, {"error": "the proxy did not save the limit"}
        self._send(code, json.dumps(out).encode())

    def do_GET(self):
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):
        self._send(405)

    def log_message(self, fmt, *args):          # journal: method and status only
        pass


def serve(host: str | None = None, port: int | None = None) -> None:
    host = host or os.environ.get("CLIPROXY_MCP_HOST", "127.0.0.1")
    port = port or int(os.environ.get("CLIPROXY_MCP_PORT", "8318"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"cliproxy-usage MCP on http://{host}:{port}/ ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)", flush=True)
    httpd.serve_forever()
