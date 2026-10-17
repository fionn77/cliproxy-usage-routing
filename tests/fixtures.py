"""A small sample installation for tests (the defaults name no accounts)."""
import copy

from usage_controller import policy as policy_mod

ALIASES = {"claude-gmail": "claude-gmail.json", "claude-work": "claude-work.json",
           "codex-plus": "codex-plus.json"}


def sample_policy() -> dict:
    p = copy.deepcopy(policy_mod.DEFAULTS)
    p["aliases"] = dict(ALIASES)
    p["limits"] = {alias: {"enabled": False, "min_remaining_pct": 15} for alias in ALIASES}
    return p
