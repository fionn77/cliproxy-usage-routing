"""The policy file: every rule, its switch and its settings.

Live file: ~/.config/cliproxy-usage/policy.json (override with
CLIPROXY_USAGE_POLICY). Missing keys fall back to DEFAULTS, so a short file
only records what differs. The CLI edits it; hand edits are fine too.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

# None: CLIPROXY_USAGE_POLICY or the default, read when used, so tests that set
# the variable after this import still never touch the live file.
POLICY_PATH: Path | None = None


def policy_path() -> Path:
    return POLICY_PATH or Path(os.environ.get("CLIPROXY_USAGE_POLICY",
                                              Path.home() / ".config/cliproxy-usage/policy.json"))

DEFAULTS = {
    "version": 1,
    # Master switch. When false the controller reads usage but writes nothing.
    "enabled": True,
    # Seconds between usage checks; 0 is manual. 1 is live: the page follows
    # the proxy's request headers every second (cli.py `live`) and providers
    # are asked every LIVE_POLL_SECONDS.
    "usage_refresh_seconds": 60,
    "usage_refresh_request": 0,
    # Your order per provider, one list per usage window: aliases best first,
    # "," between places, "=" between accounts sharing a place. The 5-hour list
    # decides; the weekly list breaks its ties. Both empty: automatic order.
    "first_choice": {"claude": "", "codex": ""},
    "weekly_choice": {"claude": "", "codex": ""},
    # How your order is followed: "strict" (only an account that is low, used
    # up or cooling is skipped) or "preferred" (an account whose weekly
    # allowance would otherwise expire unused goes first; scoring.py).
    "order_mode": {"claude": "strict", "codex": "strict"},
    # Use only one account of a provider: the controller stops its other
    # accounts (and resumes them when this ends). until: "" (until switched
    # off), "used-up" (until that account is stopped by its limits or a window
    # is used up) or an ISO time. The controller clears it when it ends.
    "only": {"claude": {"account": "", "until": ""}, "codex": {"account": "", "until": ""}},
    # Preferred mode: switch when the forecast leaves waste_pct % of an
    # account's week unused, stay until under keep_pct; needs
    # min_history_hours of recorded use, averaged over history_days.
    "preferred_order": {"min_history_hours": 72, "waste_pct": 3, "keep_pct": 1, "history_days": 14},
    "providers": ["claude", "codex"],
    # Short names for auth files; rules and overrides may use either. New
    # accounts are named automatically (naming.py) and saved in the policy file.
    "aliases": {},
    # Preferred account gets `preferred`; the rest step down in rank order.
    "priorities": {"preferred": 100, "step": 10, "minimum": 10},
    "rules": {
        "expiring_weekly_first": {"enabled": True, "min_hours": 1},
        "five_hour_headroom": {"enabled": True, "min_remaining_pct": 30, "reset_grace_minutes": 15},
        "anti_flapping": {"enabled": True, "min_interval_minutes": 60, "margin_pct": 25},
        "reset_overrides": {"enabled": False},
        # Conversation hold: the proxy's session-affinity TTL in minutes. A
        # conversation stays on its account while it sends a request at least
        # this often; idle longer, it follows the current priorities. Off:
        # the proxy's own setting is left alone. Proxy-wide (every provider).
        "session_hold": {"enabled": False, "minutes": 10},
        # Use a banked reset by itself: when its account ran out and is unlikely
        # to again before the reset expires (controller.used_up_banked), else
        # one minute before it would expire unused (controller.expiring_banked).
        "banked_auto_use": {"enabled": True},
        # Start each account's 5-hour window with a tiny message
        # (start_windows.py). when: "idle" (whenever none is running) or
        # "daily" (once a day at `time`, HH:MM in the controller's zone).
        # models: the smallest one per provider, its effort in brackets.
        "start_windows": {"enabled": True, "when": "idle", "time": "07:00",
                          "models": {"claude": "claude-haiku-5-5(low)", "codex": "gpt-6-luna(low)"}},
        # Early resets announced on X, read from free community trackers
        # (reset_watch.py). sources: per provider, catalog names or URLs, the
        # first is the main one; every one is checked each check_minutes
        # (0 skips the provider). spend_reserve pauses the provider's account
        # limits while a reset is announced, until it lands or
        # announcement_hours pass. catalog/formats add your own sources.
        "reset_watch": {"enabled": False, "spend_reserve": True,
                        "sources": {"claude": "clauderesets.com, claude-reset.com",
                                    "codex": "codex-reset.com, codex-resets.com"},
                        "check_minutes": {"claude": 10, "codex": 2},
                        "announcement_hours": 24, "timeout_seconds": 10, "catalog": {}, "formats": {},
                        # "today" or "by EOD" in a post means this zone's day.
                        "announcer_timezone": "America/Los_Angeles"},
    },
    # Legacy shared limits seed independent five_hour / weekly settings.
    # A window can override enabled and min_remaining_pct; the controller
    # stops the account when any enabled window crosses its own floor. A
    # window's `pace` switch also stops it while it is more than
    # `pace_tolerance_pct` points (default PACE_TOLERANCE_PCT) over an even
    # pace (used vs. time elapsed).
    # `pace_until` (an ISO time, "" for none) lets it spend freely until then
    # while still arriving there within the pace tolerance: until that time
    # the window is held to the pace it must have then, with or without `pace`.
    # On the five_hour window it means 100% left at that time instead: its
    # floor and pace wait until then, and the account pauses whenever a
    # request could land in a 5-hour window still open at that time.
    "limits": {},
    # Temporary limit changes: {"account", "window", "until": ISO time,
    # "values": {field: value it replaced}}, or for a timed Use only that
    # replaced another: {"provider", "until", "only": {"account", "until"}}.
    # When `until` passes, the controller puts those values back and drops
    # the entry; a lasting change to the same field drops it (settings.py).
    "restore": [],
    # Reset overrides: {"account", "window": five_hour|weekly, "resets_at", "note"}.
    "overrides": [],
    # Anthropic's usage endpoint answers 429 when polled every minute or faster
    # (no published limit); between live calls the proxy's own response headers
    # (passive) and the last reading keep the values current.
    "fetch": {"timeout_seconds": 30, "backoff_max_minutes": 60, "passive_max_age_minutes": 15,
              "cache_max_age_minutes": 30, "min_live_seconds": {"claude": 300}, "manual_min_live_seconds": 60},
}

# CLI names for the switches.
OPTIONS = {
    "controller": None,
    "expiring-weekly-first": "expiring_weekly_first",
    "five-hour-headroom": "five_hour_headroom",
    "anti-flapping": "anti_flapping",
    "reset-overrides": "reset_overrides",
    "reset-watch": "reset_watch",
    "session-hold": "session_hold",
    "banked-auto-use": "banked_auto_use",
    "start-windows": "start_windows",
}


# Rule switches and key numbers shown on the Management Center's Plugins page
# (plugins.configs.usage-routing, declared by plugin/usage-routing). When
# present they override this file; the CLI writes them there too. Each
# account adds independent switch/percentage fields per window. Legacy shared
# fields remain readable for migration, but are no longer shown in the plugin.
PLUGIN_ID = "usage-routing"
DASHBOARD_FIELDS = {
    "controller": ("enabled",),
    "usage_refresh_seconds": ("usage_refresh_seconds",),
    "usage_refresh_request": ("usage_refresh_request",),
    "first_choice_claude": ("first_choice", "claude"),
    "first_choice_codex": ("first_choice", "codex"),
    "weekly_choice_claude": ("weekly_choice", "claude"),
    "weekly_choice_codex": ("weekly_choice", "codex"),
    "order_mode_claude": ("order_mode", "claude"),
    "order_mode_codex": ("order_mode", "codex"),
    "only_claude": ("only", "claude", "account"),
    "only_claude_until": ("only", "claude", "until"),
    "only_codex": ("only", "codex", "account"),
    "only_codex_until": ("only", "codex", "until"),
    "expiring_weekly_first": ("rules", "expiring_weekly_first", "enabled"),
    "five_hour_headroom": ("rules", "five_hour_headroom", "enabled"),
    "five_hour_min_remaining_pct": ("rules", "five_hour_headroom", "min_remaining_pct"),
    "five_hour_reset_grace_minutes": ("rules", "five_hour_headroom", "reset_grace_minutes"),
    "anti_flapping": ("rules", "anti_flapping", "enabled"),
    "anti_flapping_margin_pct": ("rules", "anti_flapping", "margin_pct"),
    "anti_flapping_min_interval_minutes": ("rules", "anti_flapping", "min_interval_minutes"),
    "reset_overrides": ("rules", "reset_overrides", "enabled"),
    "session_hold": ("rules", "session_hold", "enabled"),
    "session_hold_minutes": ("rules", "session_hold", "minutes"),
    "reset_watch": ("rules", "reset_watch", "enabled"),
    "reset_watch_spend_reserve": ("rules", "reset_watch", "spend_reserve"),
    "banked_auto_use": ("rules", "banked_auto_use", "enabled"),
    "start_windows": ("rules", "start_windows", "enabled"),
    "start_windows_when": ("rules", "start_windows", "when"),
    "start_windows_time": ("rules", "start_windows", "time"),
    "reset_sources_claude": ("rules", "reset_watch", "sources", "claude"),
    "reset_sources_codex": ("rules", "reset_watch", "sources", "codex"),
    "reset_watch_claude_minutes": ("rules", "reset_watch", "check_minutes", "claude"),
    "reset_watch_codex_minutes": ("rules", "reset_watch", "check_minutes", "codex"),
}
# Allowed range for each numeric dashboard field.
DASHBOARD_LIMITS = {"pct": (0, 100), "minutes": (0, 1440),
                    "five_hour_reset_grace_minutes": (0, 300),   # within one 5-hour window
                    "anti_flapping_margin_pct": (0, 200),        # a score may more than double
                    "session_hold_minutes": (1, 10080),          # up to a week (long-lived caches)
                    "reset_watch_claude_minutes": (0, 60), "reset_watch_codex_minutes": (0, 60)}


START_WHEN = ("idle", "daily")
WINDOWS = ("five_hour", "weekly")
WINDOW_SECONDS = {"five_hour": 5 * 3600, "weekly": 7 * 24 * 3600}
# How far over an even pace an account may be (percentage points of the
# window): the page's pace marks use this figure; each window's `pace` limit
# starts with it and can set its own (`pace_tolerance_pct`).
PACE_TOLERANCE_PCT = 5
# Window fields a temporary change can set and have put back afterwards.
RESTORABLE = ("enabled", "min_remaining_pct", "pace", "pace_tolerance_pct")


def window_settings(limit: dict | None, window: str) -> dict:
    """Effective window settings; old shared limits remain the fallback."""
    limit = limit or {}
    base = {"enabled": limit.get("enabled", False),
            "min_remaining_pct": limit.get("min_remaining_pct", 15), "pace": False, "pace_until": "",
            "pace_tolerance_pct": PACE_TOLERANCE_PCT}
    return {**base, **limit.get(window, {})}


def parse_time(value) -> datetime | None:
    """An ISO time with a zone (a trailing Z allowed), else None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


ONLY_USED_UP = "used-up"


def provider_aliases(policy: dict, provider: str) -> list[str]:
    """A provider's account aliases: those whose auth file name starts with the
    provider (the proxy names them so); every alias when none does."""
    aliases = policy.get("aliases", {})
    return [a for a, name in aliases.items() if str(name).startswith(provider + "-")] or list(aliases)


def only_rule(policy: dict, provider: str, now: datetime) -> dict | None:
    """The provider's active Use only setting: {"account", "until": datetime|None,
    "used_up": bool}; None when off or its time has passed."""
    cfg = (policy.get("only") or {}).get(provider) or {}
    alias, until = cfg.get("account") or "", cfg.get("until") or ""
    if not alias or not policy.get("enabled", True):
        return None
    if until == ONLY_USED_UP:
        return {"account": alias, "until": None, "used_up": True}
    at = parse_time(until) if until else None
    if until and (at is None or at <= now):
        return None
    return {"account": alias, "until": at, "used_up": False}


def pace_target(cfg: dict, now: datetime) -> datetime | None:
    """The time a window is paced towards while its `pace_until` lies ahead, else None."""
    at = parse_time(cfg.get("pace_until"))
    return at if at and at > now else None


def limit_fields(alias: str, window: str | None = None) -> tuple[str, str]:
    """Dashboard field names for an account limit: (switch, percent)."""
    slug = "limit_" + alias.replace("-", "_")
    if window:
        slug += "_" + window
    return slug, slug + "_pct"


def pace_field(alias: str, window: str) -> str:
    """Dashboard field name for one window's keep-to-pace switch."""
    return limit_fields(alias, window)[0] + "_pace"


def pace_pct_field(alias: str, window: str) -> str:
    """Dashboard field name for one window's pace tolerance (points over even pace)."""
    return limit_fields(alias, window)[0] + "_pace_pct"


def until_field(alias: str, window: str) -> str:
    """Dashboard field name for one window's spend-until time."""
    return limit_fields(alias, window)[0] + "_pace_until"


def dashboard_fields(policy: dict) -> dict:
    """Every dashboard field -> policy path, rule fields first, then account limits."""
    fields = dict(DASHBOARD_FIELDS)
    for alias in policy.get("limits", {}):
        switch, pct = limit_fields(alias)
        fields[switch] = ("limits", alias, "enabled")
        fields[pct] = ("limits", alias, "min_remaining_pct")
        for window in WINDOWS:
            switch, pct = limit_fields(alias, window)
            fields[switch] = ("limits", alias, window, "enabled")
            fields[pct] = ("limits", alias, window, "min_remaining_pct")
            fields[pace_field(alias, window)] = ("limits", alias, window, "pace")
            fields[pace_pct_field(alias, window)] = ("limits", alias, window, "pace_tolerance_pct")
            fields[until_field(alias, window)] = ("limits", alias, window, "pace_until")
    return fields


def limit_for(policy: dict, alias: str) -> dict | None:
    """The account limit when either window is switched on (a floor, pace or a
    spend-until time; an expired one is ignored when applied), else None."""
    limit = policy.get("limits", {}).get(alias) if alias else None
    return limit if limit and any(cfg["enabled"] or cfg["pace"] or cfg["pace_until"]
                                  for cfg in (window_settings(limit, w) for w in WINDOWS)) else None


def _node(policy: dict, path: tuple) -> tuple[dict, str]:
    node = policy
    for key in path[:-1]:
        node = node[key]
    return node, path[-1]


ORDERS = ("first_choice", "weekly_choice")     # 5-hour list, weekly list
ORDER_MODES = ("strict", "preferred")


def split_tiers(value) -> list[list[str]]:
    """An order: "a, b=c" -> [["a"], ["b", "c"]] (b and c share second place);
    duplicates and empty places dropped."""
    out, seen = [], set()
    for place in (value or "").split(","):
        tier = []
        for part in place.split("="):
            part = part.strip()
            if part and part not in seen:
                seen.add(part)
                tier.append(part)
        if tier:
            out.append(tier)
    return out


def join_tiers(tiers: list[list[str]]) -> str:
    return ",".join("=".join(tier) for tier in tiers if tier)


def split_order(value) -> list[str]:
    """Every alias in an order, best first: "a, b=c" -> ["a", "b", "c"]."""
    return [alias for tier in split_tiers(value) for alias in tier]


def order_of(policy: dict, provider: str, key: str = "first_choice") -> list[list[str]]:
    """One of a provider's orders as places; empty means no order saved."""
    return split_tiers(policy.get(key, {}).get(provider, ""))


def manual_order(policy: dict, provider: str) -> bool:
    """Your order applies when either list is saved, else the automatic order."""
    return any(order_of(policy, provider, key) for key in ORDERS)


def _coerce(field: str, value):
    """Validated dashboard value, or None when unusable."""
    if field.startswith(("first_choice_", "weekly_choice_")):
        return join_tiers(split_tiers(value)) if isinstance(value, str) else None
    if field.startswith("order_mode_"):
        return value if value in ORDER_MODES else None
    if field == "start_windows_when":
        return value if value in START_WHEN else None
    if field == "start_windows_time":
        return value if isinstance(value, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) else None
    if field.startswith("reset_sources_"):
        if not isinstance(value, str):
            return None
        specs = [part.strip() for part in value.split(",") if part.strip()]
        valid = all(re.fullmatch(r"https?://\S+|[\w.-]+", spec) for spec in specs)
        return ", ".join(specs) if valid else None
    if field in ("usage_refresh_seconds", "usage_refresh_request"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
            return None
        if field == "usage_refresh_seconds":
            return int(value) if value in (0, 1, 15, 30, 60, 120, 300) else None
        return int(value) if 0 <= value <= 9_000_000_000_000_000 else None
    if field.startswith("only_"):
        if field.endswith("_until"):
            if value in ("", ONLY_USED_UP):
                return value
            at = parse_time(value)
            return at.isoformat(timespec="minutes") if at else None
        return value.strip() if isinstance(value, str) else None
    if field.endswith("_pace_until"):
        if value == "":
            return ""
        at = parse_time(value)
        return at.isoformat(timespec="minutes") if at else None
    if field.endswith(("_pct", "_minutes")):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
            return None
        low, high = DASHBOARD_LIMITS.get(field) or DASHBOARD_LIMITS["pct" if field.endswith("_pct") else "minutes"]
        return int(value) if low <= value <= high else None
    return value if isinstance(value, bool) else None


def apply_dashboard(policy: dict, values: dict | None) -> list[str]:
    """Overlay dashboard values onto policy; returns the fields it ignored."""
    ignored = []
    for field, path in dashboard_fields(policy).items():
        if not values or field not in values:
            continue
        value = _coerce(field, values[field])
        if path[0] in ORDERS and value and any(a not in policy["aliases"] for a in split_order(value)):
            value = None
        if path[0] == "only" and path[2] == "account" and value and value not in provider_aliases(policy, path[1]):
            value = None
        if value is None:
            ignored.append(field)
            continue
        if len(path) == 4 and path[0] == "limits":
            limit = policy["limits"][path[1]]
            limit.setdefault(path[2], window_settings(limit, path[2]))
        node, leaf = _node(policy, path)
        node[leaf] = value
    return ignored


def dashboard_values(policy: dict) -> dict:
    """Current policy values in dashboard form (used to seed the plugin config)."""
    out = {}
    for field, path in dashboard_fields(policy).items():
        if len(path) == 4 and path[0] == "limits":
            out[field] = window_settings(policy["limits"][path[1]], path[2])[path[3]]
        else:
            node, leaf = _node(policy, path)
            out[field] = node[leaf]
    return out


def dashboard_field(option: str, setting: str = "", policy: dict | None = None) -> str | None:
    """CLI option (and optional setting) -> dashboard field name, if there is one.
    `limits.ALIAS.enabled` style keys map to the account limit fields."""
    if option == "controller" and not setting:
        return "controller"
    rule = OPTIONS.get(option)
    if rule:
        path = ("rules", rule, *(setting or "enabled").split("."))
    elif option == "limits" and setting:
        path = ("limits", *setting.split("."))
    elif option in (*ORDERS, "order_mode") and setting:
        path = (option, setting)
    else:
        return None
    for field, field_path in dashboard_fields(policy or DEFAULTS).items():
        if field_path == path:
            return field
    return None


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load(path: Path | None = None) -> dict:
    path = path or policy_path()
    data = json.loads(path.read_text()) if path.exists() else {}
    policy = _merge(DEFAULTS, data)
    validate(policy)
    return policy


def save(policy: dict, path: Path | None = None) -> None:
    path = path or policy_path()
    validate(policy)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".policy-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(policy, stream, indent=2)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def validate(policy: dict) -> None:
    for key in ORDERS:
        for provider, order in policy.get(key, {}).items():
            if provider not in policy["providers"] or not isinstance(order, str) \
                    or any(a not in policy["aliases"] for a in split_order(order)):
                raise ValueError(f"{key}.{provider} must be account aliases in order "
                                 "(comma-separated, = for a shared place), or empty")
    for provider, mode in policy.get("order_mode", {}).items():
        if provider not in policy["providers"] or mode not in ORDER_MODES:
            raise ValueError(f"order_mode.{provider} must be strict or preferred")
    for provider, cfg in policy.get("only", {}).items():
        if not isinstance(cfg, dict) or not isinstance(cfg.get("account"), str) \
                or (cfg["account"] and cfg["account"] not in policy["aliases"]):
            raise ValueError(f"only.{provider}.account must be an account alias, or empty")
        until = cfg.get("until")
        if until not in ("", ONLY_USED_UP) and parse_time(until) is None:
            raise ValueError(f"only.{provider}.until must be empty, used-up or an ISO time with a zone")
    plan = policy.get("preferred_order", {})
    for key in ("min_history_hours", "waste_pct", "keep_pct", "history_days"):
        if isinstance(plan.get(key), bool) or not isinstance(plan.get(key), (int, float)) or plan[key] < 0:
            raise ValueError(f"preferred_order.{key} must be a number of at least 0")
    for key in ("usage_refresh_seconds", "usage_refresh_request"):
        if _coerce(key, policy.get(key)) is None:
            raise ValueError(f"invalid {key}")
    rules = policy.get("rules", {})
    for name in OPTIONS.values():
        if name and not isinstance(rules.get(name, {}).get("enabled"), bool):
            raise ValueError(f"rules.{name}.enabled must be true or false")
    start = rules["start_windows"]
    if _coerce("start_windows_when", start.get("when")) is None:
        raise ValueError("rules.start_windows.when must be idle or daily")
    if _coerce("start_windows_time", start.get("time")) is None:
        raise ValueError("rules.start_windows.time must be a time of day, HH:MM")
    if not isinstance(start.get("models"), dict) or not all(isinstance(m, str) and m for m in start["models"].values()):
        raise ValueError("rules.start_windows.models must name a model per provider")
    for key in ("preferred", "step", "minimum"):
        if not isinstance(policy["priorities"].get(key), int):
            raise ValueError(f"priorities.{key} must be an integer")
    if policy["priorities"]["minimum"] > policy["priorities"]["preferred"]:
        raise ValueError("priorities.minimum must not exceed priorities.preferred")
    watch = rules.get("reset_watch", {})
    if not isinstance(watch.get("spend_reserve"), bool):
        raise ValueError("rules.reset_watch.spend_reserve must be true or false")
    for provider in policy["providers"]:
        if _coerce("reset_sources_" + provider, (watch.get("sources") or {}).get(provider, "")) is None:
            raise ValueError(f"rules.reset_watch.sources.{provider} must be source names or URLs, comma-separated")
        minutes = (watch.get("check_minutes") or {}).get(provider, 0)
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= 60:
            raise ValueError(f"rules.reset_watch.check_minutes.{provider} must be a whole number 0-60")
    for key in ("announcement_hours", "timeout_seconds"):
        if isinstance(watch.get(key), bool) or not isinstance(watch.get(key), (int, float)) or watch[key] <= 0:
            raise ValueError(f"rules.reset_watch.{key} must be a positive number")
    if not isinstance(watch.get("announcer_timezone"), str):
        raise ValueError("rules.reset_watch.announcer_timezone must be a time zone name, e.g. America/Los_Angeles")
    for key in ("catalog", "formats"):
        if not isinstance(watch.get(key), dict):
            raise ValueError(f"rules.reset_watch.{key} must be an object")
    for alias, limit in policy.get("limits", {}).items():
        for window in WINDOWS:
            cfg = window_settings(limit, window)
            if not isinstance(cfg["enabled"], bool):
                raise ValueError(f"limits.{alias}.{window}.enabled must be true or false")
            if not isinstance(cfg["pace"], bool):
                raise ValueError(f"limits.{alias}.{window}.pace must be true or false")
            tol = cfg["pace_tolerance_pct"]
            if isinstance(tol, bool) or not isinstance(tol, int) or not 0 <= tol <= 100:
                raise ValueError(f"limits.{alias}.{window}.pace_tolerance_pct must be a whole number 0-100")
            if cfg["pace_until"] != "" and parse_time(cfg["pace_until"]) is None:
                raise ValueError(f"limits.{alias}.{window}.pace_until must be an ISO time with a zone, or empty")
            pct = cfg["min_remaining_pct"]
            if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
                raise ValueError(f"limits.{alias}.{window}.min_remaining_pct must be a whole number 0-100")
        if not isinstance(limit.get("enabled"), bool):
            raise ValueError(f"limits.{alias}.enabled must be true or false")
        pct = limit.get("min_remaining_pct")
        if isinstance(pct, bool) or not isinstance(pct, int) or not 0 <= pct <= 100:
            raise ValueError(f"limits.{alias}.min_remaining_pct must be a whole number 0-100")
    restore = policy.get("restore", [])
    if not isinstance(restore, list):
        raise ValueError("restore must be a list")
    for item in restore:
        if not isinstance(item, dict) or parse_time(item.get("until")) is None:
            raise ValueError("restore entries need until: an ISO time with a zone")
        if "provider" in item:
            only = item.get("only")
            if item["provider"] not in policy["providers"] or not isinstance(only, dict) \
                    or not isinstance(only.get("account"), str) or not isinstance(only.get("until"), str):
                raise ValueError("restore entries for Use only are {provider, until, only: {account, until}}")
        elif item.get("window") not in WINDOWS or not isinstance(item.get("account"), str) \
                or not isinstance(item.get("values"), dict) or any(k not in RESTORABLE for k in item["values"]):
            raise ValueError("restore entries are {account, window, until: ISO time, values: {field: value}}")
    for item in policy.get("overrides", []):
        if item.get("window") not in ("five_hour", "weekly"):
            raise ValueError("override window must be five_hour or weekly")
        datetime.fromisoformat(str(item.get("resets_at", "")).replace("Z", "+00:00"))


def set_switch(policy: dict, option: str, value: bool) -> None:
    if option not in OPTIONS:
        raise ValueError(f"unknown option {option}; choose from {', '.join(OPTIONS)}")
    if OPTIONS[option] is None:
        policy["enabled"] = value
    else:
        policy["rules"][OPTIONS[option]]["enabled"] = value


def set_value(policy: dict, dotted: str, raw: str) -> None:
    """Set e.g. `five-hour-headroom.min_remaining_pct 20` or `priorities.step 5`."""
    head, _, rest = dotted.partition(".")
    if head in OPTIONS and OPTIONS[head]:
        node, keys = policy["rules"][OPTIONS[head]], rest.split(".")
    else:
        node, keys = policy, dotted.split(".")
    for key in keys[:-1]:
        if not isinstance(node.get(key), dict):
            raise ValueError(f"unknown setting {dotted}")
        node = node[key]
    leaf = keys[-1]
    if leaf not in node:
        raise ValueError(f"unknown setting {dotted}")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = raw
    old = node[leaf]
    if isinstance(old, bool) != isinstance(value, bool) or \
            (isinstance(old, (int, float)) and not isinstance(value, (int, float))) or \
            (isinstance(old, list) and not isinstance(value, list)):
        raise ValueError(f"{dotted} expects a value like {json.dumps(old)}")
    node[leaf] = value


def resolve_account(policy: dict, ref: str) -> str:
    """Alias or auth name -> auth name."""
    return policy.get("aliases", {}).get(ref, ref)


def alias_of(policy: dict, name: str) -> str:
    for alias, target in policy.get("aliases", {}).items():
        if target == name:
            return alias
    return ""
