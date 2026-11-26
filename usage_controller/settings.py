"""Write account settings the way the page does: to the dashboard config (the
source of truth, which also starts a settings run) and to the policy file (its
fallback copy). Shared by the CLI and the MCP server."""
from __future__ import annotations

import copy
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


class Refused(ValueError):
    """A request the MCP endpoint does not carry out: it would keep a
    temporary setting in force past the time it was asked for."""


def note_restore(policy: dict, alias: str, window: str, before: dict, changes: dict, until: str) -> None:
    """Remember what a temporary change replaces (until: ISO time), so the
    controller can put it back; a lasting change ("") forgets those fields.
    One entry per end time: a change nested in an earlier one that ends later
    puts back that one's value, and the later end puts back the original.
    `set` keeps the temporary value, so a field changed by hand since (on the
    page) is left as it is at the end."""
    keys = [k for k in changes if k in policy_mod.RESTORABLE]
    if not keys:
        return
    entries = policy.setdefault("restore", [])
    mine = [e for e in entries if e.get("account") == alias and e.get("window") == window]
    if until:
        entry = next((e for e in mine if e["until"] == until), None)
        if entry is None:
            entry = {"account": alias, "window": window, "until": until, "values": {}}
            entries.append(entry)
        for key in keys:
            entry["values"].setdefault(key, before[key])
            entry.setdefault("set", {})[key] = changes[key]
        return
    for entry in mine:
        for key in keys:
            entry["values"].pop(key, None)
        if not entry["values"]:
            entries.remove(entry)


def _local(at: datetime) -> str:
    return f"{at.astimezone(localtime.LOCAL):%a %H:%M}"


def _later(until: str, end: datetime) -> bool:
    """A requested end ("" for none) is past `end`."""
    at = policy_mod.parse_time(until)
    return at is None or at > end


ASK_USER = ("A temporary setting is extended only when the user's own words ask to extend or continue the "
            "usage (or on the Usage routing page); ask the user.")


def check_limit_change(policy: dict, alias: str, window: str, changes: dict, until: str,
                       now: datetime, extend: bool = False) -> None:
    """Refuse a change that would outlast a temporary one still in force:
    a later spend-until, a lasting change, or a temporary one ending later.
    With `extend` (the user asked to extend) it is allowed, and the values to
    put back move to the new end."""
    cfg = policy_mod.window_settings(policy["limits"][alias], window)
    if "pace_until" in changes and changes["pace_until"] and not extend:
        at = policy_mod.parse_time(cfg["pace_until"])
        if at and at > now and _later(changes["pace_until"], at):
            raise Refused(f"{alias} already spends freely until {_local(at)} ({window.replace('_', '-')}). "
                          + ASK_USER)
    keys = {k for k in changes if k in policy_mod.RESTORABLE}
    mine = [e for e in policy.get("restore", []) if e.get("account") == alias and e.get("window") == window
            and keys & set(e["values"]) and (at := policy_mod.parse_time(e["until"])) and at > now]
    later = [e for e in mine if _later(until, policy_mod.parse_time(e["until"]))]
    if not later:
        return
    if not extend:
        end = min(policy_mod.parse_time(e["until"]) for e in mine)
        raise Refused(f"{alias} has a temporary {window.replace('_', '-')} setting that ends {_local(end)}; "
                      f"this change would {'outlast' if until else 'make it lasting beyond'} that. " + ASK_USER)
    if until:
        # The original values now come back at the new end (note_restore keeps them).
        target = next((e for e in policy["restore"] if e.get("account") == alias and e.get("window") == window
                       and e["until"] == until), None)
        for entry in later:
            if target is None:
                entry["until"], target = until, entry
            elif entry is not target:
                for key, value in entry["values"].items():
                    target["values"].setdefault(key, value)
                policy["restore"].remove(entry)


def check_only_change(policy: dict, provider: str, until: str, now: datetime, extend: bool = False) -> None:
    """Refuse a Use only request that would run past an active timed one,
    unless the user asked to extend: then what it replaced comes back at the
    new end, or never when the new setting has no end time."""
    rule = policy_mod.only_rule(policy, provider, now)
    if not (rule and rule["until"] and _later("" if until == policy_mod.ONLY_USED_UP else until, rule["until"])):
        return
    if not extend:
        raise Refused(f"{provider}: use only {rule['account']} runs until {_local(rule['until'])}. " + ASK_USER)
    old = (policy.get("only") or {}).get(provider, {}).get("until")
    for entry in [e for e in policy.get("restore", []) if e.get("provider") == provider and e["until"] == old]:
        if policy_mod.parse_time(until):
            entry["until"] = until
        else:
            policy["restore"].remove(entry)


def note_only_restore(policy: dict, provider: str, alias: str, until: str, now: datetime) -> None:
    """A timed Use only replacing another setting still in force puts that
    setting back when it ends (the same account at an earlier time only shortens)."""
    mine = {"account": alias, "until": until}
    current = (policy.get("only") or {}).get(provider) or {}
    if policy_mod.parse_time(until) and current.get("account") == alias and current.get("until") != until:
        for entry in policy.get("restore", []):  # the same account, sooner: its put-back comes sooner too
            if entry.get("provider") == provider and entry["until"] == current.get("until"):
                entry["until"] = until
    existing = [e for e in policy.get("restore", []) if e.get("provider") == provider and e["until"] == until]
    for entry in existing:                       # extended: it still brings back the original
        entry["set"] = dict(mine)
    rule = policy_mod.only_rule(policy, provider, now)
    if existing or not rule or not policy_mod.parse_time(until) or (rule["account"] == alias and rule["until"]):
        return
    previous = dict((policy.get("only") or {}).get(provider) or {})
    policy.setdefault("restore", []).append({"provider": provider, "until": until,
                                             "only": {"account": previous.get("account", ""),
                                                      "until": previous.get("until", "")},
                                             "set": mine})


def _changed_by_hand(entry: dict, current: dict) -> list[str]:
    """Fields of a restore entry whose value is no longer the temporary one it set."""
    return [k for k in entry.get("values", {}) if k in entry.get("set", {}) and current.get(k) != entry["set"][k]]


def apply_limit(policy: dict, alias: str, window: str | None, changes: dict,
                api: Management | None = None, until: str = "", note: bool = True) -> None:
    """Change an account's limit settings: enabled, min_remaining_pct, pace,
    pace_tolerance_pct, pace_until. No window edits both (the shared fields too).
    `until` (ISO time) makes the change temporary: the previous values are put
    back then (end_temporary), which puts them back with note=False."""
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
        if note:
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


def only_values_text(only: dict) -> str:
    if not only.get("account"):
        return "every account"
    end = {"": "until switched off", policy_mod.ONLY_USED_UP: "until it is used up"}.get(only.get("until", ""))
    return f"use only {only['account']} " + (end or f"until {_local(policy_mod.parse_time(only['until']))}")


def end_temporary(policy: dict, now: datetime, api: Management,
                  early: set | None = None) -> tuple[list[str], list[str]]:
    """Put back what temporary changes replaced once their time has passed,
    and clear spend-until times that have passed. `early` (aliases) ends
    those accounts' temporary settings now, and their provider's timed Use
    only. Returns (done, errors)."""
    done, errors = [], []
    early = early or set()
    early_providers = {provider_of(policy, a) for a in early}

    def due(entry) -> bool:
        if entry.get("account") in early or entry.get("provider") in early_providers:
            return True
        at = policy_mod.parse_time(entry.get("until"))
        return at is None or at <= now

    # Earliest end first: a nested change puts back the outer one's value,
    # then the outer one the original.
    for entry in sorted([e for e in policy.get("restore", []) if due(e)], key=lambda e: e["until"]):
        policy["restore"].remove(entry)
        try:
            if "provider" in entry:
                previous, provider = entry["only"], entry["provider"]
                early_providers.discard(provider)       # what it put back stays
                still = previous.get("account") and (previous.get("until") in ("", policy_mod.ONLY_USED_UP)
                                                     or _later(previous["until"], now))
                current = (policy.get("only") or {}).get(provider) or {}
                if "set" in entry and {"account": current.get("account", ""), "until": current.get("until", "")}                         != entry["set"]:
                    policy_mod.save(policy)             # changed by hand since: that stays
                    label = f"{provider}: kept the Use only setting changed since"
                elif still and previous["account"] in policy["limits"]:
                    set_only(policy, previous["account"], previous["until"], api)
                    label = f"{provider}: back to {only_values_text(previous)}"
                else:
                    clear_only(policy, provider, api)
                    label = f"{provider}: use only ended"
            elif entry["account"] in policy["limits"] and entry["values"]:
                current = policy_mod.window_settings(policy["limits"][entry["account"]], entry["window"])
                by_hand = _changed_by_hand(entry, current)
                back = {k: v for k, v in entry["values"].items() if k not in by_hand}
                name = f"{entry['account']} {entry['window'].replace('_', '-')}"
                if back:
                    apply_limit(policy, entry["account"], entry["window"], back, api, note=False)
                else:
                    policy_mod.save(policy)
                label = "; ".join(([f"{name}: back to {window_values_text(back)}"] if back else [])
                                  + ([f"{name}: kept {window_values_text({k: current[k] for k in by_hand})} "
                                      "(changed since)"] if by_hand else []))
            else:
                policy_mod.save(policy)
                continue
        except (ManagementError, OSError, ValueError) as exc:
            policy["restore"].append(entry)            # try again next run
            errors.append(f"put back {entry.get('account') or entry.get('provider')}: {exc}")
            continue
        done.append(label)
    for provider in sorted(early_providers):
        rule = policy_mod.only_rule(policy, provider, now)
        if rule and rule["until"]:
            try:
                clear_only(policy, provider, api)
                done.append(f"{provider}: use only ended")
            except (ManagementError, OSError, ValueError) as exc:
                errors.append(f"end use only {provider}: {exc}")
    for alias in list(policy.get("limits", {})):
        for window in policy_mod.WINDOWS:
            at = policy_mod.parse_time(policy_mod.window_settings(policy["limits"][alias], window)["pace_until"])
            if not at or (at > now and alias not in early):
                continue
            try:
                apply_limit(policy, alias, window, {"pace_until": ""}, api, note=False)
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


# --- Undo of one agent change --------------------------------------------------------

def snapshot(policy: dict, aliases: list, providers: list) -> dict:
    """The settings one change can touch: these accounts' window settings and
    put-backs, these providers' Use only and put-backs (normalized, comparable)."""
    return {"limits": {a: {w: policy_mod.window_settings(policy["limits"][a], w) for w in policy_mod.WINDOWS}
                       for a in aliases if a in policy["limits"]},
            "only": {p: {"account": ((policy.get("only") or {}).get(p) or {}).get("account", ""),
                         "until": ((policy.get("only") or {}).get(p) or {}).get("until", "")} for p in providers},
            "restore": [copy.deepcopy(e) for e in policy.get("restore", [])
                        if e.get("account") in aliases or e.get("provider") in providers]}


def undo(policy: dict, item: dict, api: Management) -> tuple[bool, str]:
    """Put the settings back to `before`, if they are still as the change left
    them (`after`). Returns (done, message)."""
    aliases, providers = item["aliases"], item["providers"]
    if snapshot(policy, aliases, providers) != item["after"]:
        return False, ("Not undone: these settings have changed since (another change, the page, or a time "
                       "limit that ended). Use the Usage routing page instead.")
    before = item["before"]
    for alias, windows in before["limits"].items():
        if alias not in policy["limits"]:
            continue
        for window, cfg in windows.items():
            current = policy_mod.window_settings(policy["limits"][alias], window)
            changes = {k: v for k, v in cfg.items() if current.get(k) != v}
            if changes:
                apply_limit(policy, alias, window, changes, api, note=False)
    for provider, only in before["only"].items():
        if only["account"] and only["account"] in policy["limits"]:
            set_only(policy, only["account"], only["until"], api)
        else:
            clear_only(policy, provider, api)
    policy["restore"] = [e for e in policy.get("restore", [])
                         if e.get("account") not in aliases and e.get("provider") not in providers] \
        + copy.deepcopy(before["restore"])
    policy_mod.save(policy)
    return True, "Undone: " + item.get("text", "the change")
