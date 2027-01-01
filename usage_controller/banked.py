"""Banked resets: one-off usage resets that you apply yourself, when you choose.

Providers sometimes grant every subscriber a reset to keep for later (Claude
"reset grants", Codex "rate-limit reset credits"); they expire after about a
month. CLIProxyAPI's Management Center redeems them on its Quota page; this
module does the same through the Management API's `api-call` (the stored
credential, never a token here), so the Usage routing page and the CLI can
show them and use them. It follows that page's flow:

- Claude: the regular usage check with `cedar_ember=1` returns the grants.
  Using one reads the organization (`/api/oauth/profile`), re-reads the grants,
  refuses when the page would (ineligible, paused, not usable now, none left,
  needs the account at its limit, cooldown) and posts
  `/api/organizations/<org>/reset_rate_limits` with the grant and a request id.
- Codex: `wham/usage` carries `rate_limit_reset_credits` (counts); the credit
  list (`wham/rate-limit-reset-credits`) adds expiry dates. Using one posts
  `.../consume` with a request id; OpenAI answers `nothing_to_reset` without
  spending it when the account is not limited.

With `expires_by` (the automatic use just before expiry, cli.py) only a reset
that expires by then is used, so one that lasts longer is never spent early.
With `used_up` (five_hour or weekly; the automatic use when an account ran out)
it is spent only if that window is still used up when asked again.

A request id is kept for ten minutes, so retrying an attempt whose answer was
lost cannot spend a second reset. After a reset the proxy's routing cooldown
for the account is cleared, as the Management Center does.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta

CLAUDE_API = "https://api.anthropic.com"
CLAUDE_PROGRAM = "cedar_ember"
CODEX_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CODEX_CONSUME_URL = CODEX_CREDITS_URL + "/consume"
CODEX_EXTRA_HEADERS = {"Accept": "application/json", "OpenAI-Beta": "codex-1", "Originator": "Codex Desktop"}
RETRY_WINDOW = timedelta(minutes=10)
ORG = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
GRANT = re.compile(r"^[a-z0-9_-]{1,40}$")

# Why a Claude grant cannot be used now (the Management Center's reasons).
BLOCKED = {
    "ineligible": "this account is not eligible",
    "paused": "the reset is paused",
    "not_usable": "not usable right now",
    "exhausted": "none left",
    "not_limited": "usable once this account is at its limit",
    "unknown_grant": "the reset is no longer offered",
}
# Answers to a use, and whether a reset was spent.
CLAUDE_RESULTS = {
    "reset": (True, "Limits reset."),
    "already_used": (True, "This reset was already used."),
    "not_limited": (False, "Not used: the account is not at its limit, so nothing was spent."),
    "cooldown": (False, "Not used: a cooldown is active; try again later."),
    "ineligible": (False, "Not used: the account is not eligible."),
    "unavailable": (False, "Not used: the reset is not available."),
}
CODEX_RESULTS = {
    "reset": (True, "Limits reset."),
    "already_redeemed": (True, "This reset was already used."),
    "nothing_to_reset": (False, "Not used: the account is not limited, so nothing was spent."),
    "no_credit": (False, "Not used: no banked reset is available."),
}


def _time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# --- reading -------------------------------------------------------------

def _claude_blocked(cedar: dict, grant: dict | None) -> str | None:
    if not cedar.get("eligible"):
        return "ineligible"
    if grant is None:
        return "unknown_grant"
    if grant.get("paused"):
        return "paused"
    if not grant.get("usable_now"):
        return "not_usable"
    if int(grant.get("resets_left") or 0) <= 0:
        return "exhausted"
    if grant.get("use_requires_limit") and not cedar.get("at_limit"):
        return "not_limited"
    return None


def claude_grant(cedar: dict, now: datetime, expires_by: datetime | None = None) -> dict | None:
    """The grant the Management Center would use: next_grant_id, else the
    first by id among those in their window and not blocked. With expires_by,
    only among those that end by then."""
    cooldown = _time(cedar.get("cooldown_until"))
    if cooldown and cooldown > now:
        return None
    live = [g for g in cedar.get("grants") or []
            if isinstance(g, dict) and not _claude_blocked(cedar, g)
            and not ((_time(g.get("starts_at")) or now) > now)
            and not ((_time(g.get("ends_at")) or now + timedelta(days=1)) <= now)
            and (not expires_by or ((_time(g.get("ends_at")) or expires_by + timedelta(days=1)) <= expires_by))]
    return next((g for g in live if g.get("id") == cedar.get("next_grant_id")), None) \
        or (sorted(live, key=lambda g: str(g.get("id")))[0] if live else None)


def claude_banked(cedar, now: datetime) -> dict | None:
    """{available, usable, why, expires} from a usage payload's `cedar_ember`."""
    if not isinstance(cedar, dict) or not isinstance(cedar.get("eligible"), bool):
        return None
    current = [g for g in cedar.get("grants") or [] if isinstance(g, dict)
               and int(g.get("resets_left") or 0) > 0
               and not ((_time(g.get("ends_at")) or now + timedelta(days=1)) <= now)]
    available = sum(int(g.get("resets_left") or 0) for g in current)
    usable = claude_grant(cedar, now)
    soonest = min(current, key=lambda g: g.get("ends_at") or "9999", default=None)
    why = None
    cooldown = _time(cedar.get("cooldown_until"))
    if available and not usable:
        why = f"cooldown until {cooldown.isoformat()}" if cooldown and cooldown > now else \
            BLOCKED.get(_claude_blocked(cedar, soonest) or "not_usable")
    return {"available": available, "usable": bool(usable), "why": why,
            "expires": (soonest or {}).get("ends_at"),
            # What it clears: five_hour, seven_day. None when Anthropic doesn't say.
            "clears": (soonest or {}).get("clears"),
            "label": str((soonest or {}).get("label") or "")[:120]}


def codex_banked(body) -> dict | None:
    """Counts from `wham/usage`; expiry comes from the credit list (codex_expiry)."""
    credits = body.get("rate_limit_reset_credits") if isinstance(body, dict) else None
    if not isinstance(credits, dict) or "available_count" not in credits:
        return None
    available = int(credits.get("available_count") or 0)
    applicable = credits.get("applicable_available_count")
    usable = available > 0 and (applicable is None or int(applicable) > 0)
    return {"available": available, "usable": usable,
            "why": None if usable or not available else "OpenAI only applies it while the account is limited",
            "expires": None, "label": ""}


def codex_expiry(body) -> str | None:
    """Soonest expiry among available Codex rate-limit credits."""
    items = body.get("credits") if isinstance(body, dict) else None
    dates = [c.get("expires_at") or c.get("expiresAt") for c in items or [] if isinstance(c, dict)
             and str(c.get("reset_type") or c.get("resetType")) == "codex_rate_limits"
             and str(c.get("status")) == "available"]
    dates = [d for d in dates if _time(d)]
    return min(dates, key=lambda d: _time(d)) if dates else None


# --- using ---------------------------------------------------------------

class BankedError(Exception):
    pass


def _journal(state: dict, name: str, grant: str, now: datetime) -> dict:
    """The request to send: the unresolved one from the last ten minutes for
    the same grant, else a new one."""
    entry = state.setdefault("banked_requests", {}).get(name)
    started = _time((entry or {}).get("started_at"))
    if entry and not entry.get("code") and entry.get("grant") == grant and started and now - started < RETRY_WINDOW:
        return entry
    entry = {"request_id": str(uuid.uuid4()), "grant": grant, "started_at": now.isoformat(), "code": None}
    state["banked_requests"][name] = entry
    return entry


def _answer_lost(state: dict, name: str, now: datetime) -> str | None:
    """The grant of a request from the last ten minutes whose answer never came."""
    entry = (state.get("banked_requests") or {}).get(name) or {}
    started = _time(entry.get("started_at"))
    return entry.get("grant") if not entry.get("code") and started and now - started < RETRY_WINDOW else None


def use(api, provider: str, auth_file: dict, base_call: dict, state: dict, now: datetime,
        expires_by: datetime | None = None, used_up: str = "") -> dict:
    """Use one banked reset of an account. Returns {spent, code, text}.

    base_call is the account's usage api-call (auth index and headers);
    expires_by limits it to a reset that expires by then; used_up names the
    window that must still be used up (OpenAI checks that by itself)."""
    name = auth_file["name"]
    if provider == "claude":
        return _use_claude(api, name, base_call, state, now, expires_by, used_up)
    if provider == "codex":
        return _use_codex(api, name, base_call, state, now, expires_by)
    raise BankedError(f"no banked resets for {provider}")


def _call(api, base_call: dict, method: str, url: str, body=None, extra=None) -> tuple[int, dict]:
    call = {**base_call, "method": method, "url": url, "header": {**base_call["header"], **(extra or {})}}
    if body is not None:
        import json
        call["data"] = json.dumps(body)
    return api.api_call(call)


def _use_claude(api, name: str, base: dict, state: dict, now: datetime, expires_by: datetime | None,
                used_up: str = "") -> dict:
    status, profile = _call(api, base, "GET", CLAUDE_API + "/api/oauth/profile")
    org = ((profile or {}).get("organization") or {}).get("uuid") if status == 200 else None
    if not isinstance(org, str) or not ORG.match(org):
        raise BankedError(f"could not read the Claude organization (HTTP {status})")
    status, usage = _call(api, base, "GET", CLAUDE_API + "/api/oauth/usage?cedar_ember=1&skip_spend=1")
    cedar = (usage or {}).get("cedar_ember") if status == 200 else None
    if not isinstance(cedar, dict):
        raise BankedError(f"could not read the reset grants (HTTP {status})")
    if used_up and not _answer_lost(state, name, now):
        window = usage.get("five_hour" if used_up == "five_hour" else "seven_day") or {}
        if not float(window.get("utilization") or 0) >= 99.5:
            return {"spent": False, "code": "blocked", "text": "Not used: the account has usage again."}
    grant = claude_grant(cedar, now, expires_by)
    if grant is None:
        lost = _answer_lost(state, name, now)
        if lost and any(g.get("id") == lost and int(g.get("resets_left") or 0) <= 0
                        for g in cedar.get("grants") or [] if isinstance(g, dict)):
            # The earlier request did go through; only its answer was lost.
            state["banked_requests"][name]["code"] = "reset"
            return {"spent": True, "code": "reset", "text": CLAUDE_RESULTS["reset"][1]}
        why = (claude_banked(cedar, now) or {}).get("why") or "no banked reset is available"
        return {"spent": False, "code": "blocked", "text": f"Not used: {why}."}
    if not GRANT.match(str(grant.get("id"))):
        raise BankedError("unexpected grant id")
    entry = _journal(state, name, grant["id"], now)
    status, body = _call(api, base, "POST", f"{CLAUDE_API}/api/organizations/{org.lower()}/reset_rate_limits",
                         {"program": CLAUDE_PROGRAM, "grant_id": grant["id"], "request_id": entry["request_id"]})
    if status == 429:
        raise BankedError("Anthropic rate-limited the request; try again in a minute (same request, nothing spent twice)")
    if status in (401, 403):
        raise BankedError(f"Anthropic refused the credential (HTTP {status})")
    code = (body or {}).get("result") if 200 <= status < 300 else None
    if code not in CLAUDE_RESULTS:
        raise BankedError(f"no clear answer (HTTP {status}); retrying within ten minutes reuses the same request")
    entry["code"] = code
    spent, text = CLAUDE_RESULTS[code]
    return {"spent": spent, "code": code, "text": text}


def _use_codex(api, name: str, base: dict, state: dict, now: datetime, expires_by: datetime | None) -> dict:
    if expires_by and not _answer_lost(state, name, now):
        # Consuming names no credit, so first make sure one is still there that expires by then.
        status, body = _call(api, base, "GET", CODEX_CREDITS_URL, extra=CODEX_EXTRA_HEADERS)
        if status != 200:
            raise BankedError(f"could not read the reset credits (HTTP {status})")
        soonest = _time(codex_expiry(body))
        if not soonest or soonest > expires_by:
            return {"spent": False, "code": "blocked", "text": "Not used: the expiring reset is no longer there."}
    entry = _journal(state, name, "codex", now)
    status, body = _call(api, base, "POST", CODEX_CONSUME_URL, {"redeem_request_id": entry["request_id"]},
                         CODEX_EXTRA_HEADERS)
    code = (body or {}).get("code") if 200 <= status < 300 else None
    if code not in CODEX_RESULTS:
        raise BankedError(f"no clear answer (HTTP {status}); retrying within ten minutes reuses the same request")
    entry["code"] = code
    spent, text = CODEX_RESULTS[code]
    return {"spent": spent, "code": code, "text": text}
