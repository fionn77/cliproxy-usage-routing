"""Write account settings the way the page does: to the dashboard config (the
source of truth, which also starts a settings run) and to the policy file (its
fallback copy). Shared by the CLI and the MCP server."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import localtime
from . import policy as policy_mod
from .mgmt import Management, ManagementError


def until_value(text: str, now: datetime | None = None) -> str:
    """A time argument -> stored ISO time: HH:MM is its next occurrence in the
    local zone, an ISO time is kept (local zone when it has none), off is ""."""
    text = (text or "").strip()
    if text in ("off", "none", ""):
        return ""
    now = now or datetime.now(localtime.LOCAL)
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        hour, minute = map(int, text.split(":"))
        if hour > 23 or minute > 59:
            raise ValueError(f"not a time of day: {text}")
        at = now.astimezone(localtime.LOCAL).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at = (at.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=localtime.LOCAL)
    else:
        try:
            at = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"a time is HH:MM, an ISO time or off, not {text}") from None
        at = at if at.tzinfo else at.replace(tzinfo=localtime.LOCAL)
    if at <= now:
        raise ValueError(f"{text} has already passed")
    return at.isoformat(timespec="minutes")


def check_account(policy: dict, alias: str) -> None:
    if alias not in policy["limits"]:
        raise ValueError(f"unknown account {alias}; choose from {', '.join(policy['limits'])}")


def targets(policy: dict, name: str) -> list[str]:
    """An account alias, or a provider name (claude, codex) for all its accounts."""
    name = (name or "").strip()
    if name.lower() in policy["providers"]:
        aliases = [a for a in policy_mod.provider_aliases(policy, name.lower()) if a in policy["limits"]]
        if not aliases:
            raise ValueError(f"no {name} accounts")
        return aliases
    check_account(policy, name)
    return [name]


def note_restore(policy: dict, alias: str, window: str, before: dict, changes: dict, until: str) -> None:
    """Remember what a temporary change replaces (until: ISO time), so the
    controller can put it back; a lasting change ("") forgets those fields.
    An earlier temporary change keeps its original values: the end restores
    the state from before the first one."""
    keys = [k for k in changes if k in policy_mod.RESTORABLE]
    if not keys:
        return
    entries = policy.setdefault("restore", [])
    entry = next((e for e in entries if e["account"] == alias and e["window"] == window), None)
    if until:
        if entry is None:
            entry = {"account": alias, "window": window, "until": until, "values": {}}
            entries.append(entry)
        entry["until"] = until
        for key in keys:
            entry["values"].setdefault(key, before[key])
    elif entry is not None:
        for key in keys:
            entry["values"].pop(key, None)
        if not entry["values"]:
            entries.remove(entry)


def apply_limit(policy: dict, alias: str, window: str | None, changes: dict,
                api: Management | None = None, until: str = "") -> None:
    """Change an account's limit settings: enabled, min_remaining_pct, pace,
    pace_tolerance_pct, pace_until. No window edits both (the shared fields too).
    `until` (ISO time) makes the change temporary: the previous values are put
    back then (end_temporary)."""
    check_account(policy, alias)
    limit = policy["limits"][alias]
    values = {}
    if window is None:
        shared = {k: v for k, v in changes.items() if k in ("enabled", "min_remaining_pct")}
        limit.update(shared)
        switch, pct = policy_mod.limit_fields(alias)
        values.update({(switch if k == "enabled" else pct): v for k, v in shared.items()})
    for w in ([window] if window else policy_mod.WINDOWS):
        cfg = policy_mod.window_settings(limit, w)
        note_restore(policy, alias, w, dict(cfg), changes, until)
        cfg.update(changes)
        if window or w in limit:
            limit[w] = cfg
        switch, pct = policy_mod.limit_fields(alias, w)
        names = {"enabled": switch, "min_remaining_pct": pct, "pace": policy_mod.pace_field(alias, w),
                 "pace_until": policy_mod.until_field(alias, w),
                 "pace_tolerance_pct": policy_mod.pace_pct_field(alias, w)}
        values.update({names[k]: v for k, v in changes.items()})
    policy_mod.validate(policy)
    (api or Management()).patch_plugin_config(policy_mod.PLUGIN_ID, values)
    policy_mod.save(policy)


def window_values_text(values: dict) -> str:
    """Restorable window fields in words, e.g. 'floor 15%, pace off'."""
    parts = []
    if "enabled" in values or "min_remaining_pct" in values:
        if values.get("enabled") is False:
            parts.append("no floor")
        else:
            parts.append(f"floor {values.get('min_remaining_pct', '?')}%" if "min_remaining_pct" in values
                         else "floor on")
    if "pace" in values:
        parts.append("keep to pace " + ("on" if values["pace"] else "off"))
    if "pace_tolerance_pct" in values:
        parts.append(f"pace points {values['pace_tolerance_pct']}")
    return ", ".join(parts)


def end_temporary(policy: dict, now: datetime, api: Management) -> tuple[list[str], list[str]]:
    """Put back what temporary changes replaced once their time has passed,
    and clear spend-until times that have passed. Returns (done, errors)."""
    done, errors = [], []
    for entry in [e for e in policy.get("restore", [])
                  if (at := policy_mod.parse_time(e.get("until"))) is None or at <= now]:
        policy["restore"].remove(entry)
        alias, window = entry["account"], entry["window"]
        try:
            if alias in policy["limits"] and entry["values"]:
                apply_limit(policy, alias, window, dict(entry["values"]), api)
            else:
                policy_mod.save(policy)
        except (ManagementError, OSError, ValueError) as exc:
            policy["restore"].append(entry)            # try again next run
            errors.append(f"put back {alias} {window}: {exc}")
            continue
        done.append(f"{alias} {window.replace('_', '-')}: back to {window_values_text(entry['values'])}")
    for alias in list(policy.get("limits", {})):
        for window in policy_mod.WINDOWS:
            at = policy_mod.parse_time(policy_mod.window_settings(policy["limits"][alias], window)["pace_until"])
            if not at or at > now:
                continue
            try:
                apply_limit(policy, alias, window, {"pace_until": ""}, api)
            except (ManagementError, OSError, ValueError) as exc:
                errors.append(f"clear {alias} {window} spend-until: {exc}")
                continue
            done.append(f"{alias} {window.replace('_', '-')}: spend freely ended")
    return done, errors


def provider_of(policy: dict, alias: str) -> str:
    for provider in policy["providers"]:
        if alias in policy_mod.provider_aliases(policy, provider) and alias.startswith(provider):
            return provider
    for provider in policy["providers"]:
        if alias in policy_mod.provider_aliases(policy, provider):
            return provider
    raise ValueError(f"cannot tell which provider {alias} belongs to")


def only_until(text: str, now: datetime | None = None) -> str:
    """Use only's end: "" (until switched off), used-up, or a time (HH:MM / ISO)."""
    text = (text or "").strip().lower().replace(" ", "-")
    if text in ("", "off", "none", "never", "stopped", "until-stopped"):
        return ""
    if text in ("used-up", "usedup", "used", "empty", "exhausted"):
        return policy_mod.ONLY_USED_UP
    return until_value(text, now)


def set_only(policy: dict, alias: str, until: str, api: Management | None = None) -> str:
    """Use only `alias` for its provider until `until` (stored form). Returns the provider."""
    check_account(policy, alias)
    provider = provider_of(policy, alias)
    policy.setdefault("only", {})[provider] = {"account": alias, "until": until}
    policy_mod.validate(policy)
    (api or Management()).patch_plugin_config(policy_mod.PLUGIN_ID, {f"only_{provider}": alias,
                                                                   f"only_{provider}_until": until})
    policy_mod.save(policy)
    return provider


def clear_only(policy: dict, provider: str, api: Management | None = None) -> None:
    if provider not in policy["providers"]:
        provider = provider_of(policy, provider)       # an account name also works
    policy.setdefault("only", {})[provider] = {"account": "", "until": ""}
    (api or Management()).patch_plugin_config(policy_mod.PLUGIN_ID, {f"only_{provider}": "",
                                                                   f"only_{provider}_until": ""})
    policy_mod.save(policy)


def only_text(policy: dict, provider: str, now: datetime | None = None) -> str:
    """How Use only stands for a provider, for messages."""
    rule = policy_mod.only_rule(policy, provider, now or datetime.now(localtime.LOCAL))
    if not rule:
        return f"{provider}: every account in use"
    if rule["used_up"]:
        end = "until it is used up or stopped by its limits"
    elif rule["until"]:
        end = f"until {rule['until'].astimezone(localtime.LOCAL):%a %H:%M}"
    else:
        end = "until switched off"
    return f"{provider}: only {rule['account']}, {end}"
