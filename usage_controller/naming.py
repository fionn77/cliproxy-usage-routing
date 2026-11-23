"""Short account names (aliases) for the page, limits, order and Home Assistant.

The proxy only knows an account by its auth file name and label, both built
from the e-mail address, which must never appear on the unauthenticated page.
A newly signed-in account therefore gets `<provider>-<mail domain>` (for
example `codex-outlook`, then `codex-outlook-2`), saved in the policy file so
it never shifts. `cliproxy-usage rename OLD NEW` changes it everywhere.
"""
from __future__ import annotations

import re

from . import policy as policy_mod

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def suggest(provider: str, email: str | None, taken) -> str:
    """`claude-gmail`, `codex-outlook`, ... unique among `taken`; no mailbox part."""
    domain = slug(email.rsplit("@", 1)[1].split(".")[0]) if email and "@" in email else ""
    base = f"{slug(provider)}-{domain}" if domain else slug(provider)
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def _limit() -> dict:
    off = {"enabled": False, "min_remaining_pct": 15}
    return {**off, "five_hour": dict(off), "weekly": dict(off)}


def add(policy: dict, name: str, provider: str, email: str | None) -> str:
    """Give the auth file `name` an alias and an (off) limit entry; returns the alias."""
    existing = policy_mod.alias_of(policy, name)
    if existing:
        return existing
    alias = suggest(provider, email, set(policy.get("aliases", {})) | set(policy.get("limits", {})))
    policy.setdefault("aliases", {})[alias] = name
    policy.setdefault("limits", {}).setdefault(alias, _limit())
    return alias


def rename(policy: dict, old: str, new: str) -> None:
    """Rename an alias in aliases, limits, manual order and overrides (in place)."""
    if old not in policy.get("aliases", {}):
        raise ValueError(f"unknown account name {old!r}")
    if not NAME.match(new):
        raise ValueError("a name is lowercase letters, digits and dashes, starting with a letter or digit")
    if new in policy["aliases"] or new in policy.get("limits", {}):
        raise ValueError(f"{new!r} is already in use")
    policy["aliases"] = {(new if k == old else k): v for k, v in policy["aliases"].items()}
    if old in policy.get("limits", {}):
        policy["limits"] = {(new if k == old else k): v for k, v in policy["limits"].items()}
    for key in policy_mod.ORDERS:
        for provider, order in policy.get(key, {}).items():
            policy[key][provider] = renamed_order(order, old, new)
    for item in policy.get("overrides", []):
        if item.get("account") == old:
            item["account"] = new


def renamed_order(order: str, old: str, new: str) -> str:
    return policy_mod.join_tiers([[new if a == old else a for a in tier] for tier in policy_mod.split_tiers(order)])


def renamed_dashboard_values(values: dict, old: str, new: str) -> dict:
    """Dashboard fields to write after a rename: limit fields and orders under the new name."""
    out = {}
    for window in (None, *policy_mod.WINDOWS):
        pairs = list(zip(policy_mod.limit_fields(old, window), policy_mod.limit_fields(new, window)))
        if window:
            pairs += [(name(old, window), name(new, window))
                      for name in (policy_mod.pace_field, policy_mod.pace_pct_field, policy_mod.until_field)]
        for before, after in pairs:
            if before in values:
                out[after] = values[before]
    for field, value in values.items():
        if field.startswith(("first_choice_", "weekly_choice_")) and isinstance(value, str):
            if old in policy_mod.split_order(value):
                out[field] = renamed_order(value, old, new)
    return out
