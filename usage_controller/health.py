"""Conservative access-loss detection using native metadata and existing usage calls.

Only fixed reason codes/text leave this module. Never persist upstream bodies.
Authentication holds are separate from quota holds and never auto-resume;
`enable` is the explicit way back (the page's Enable button, `enable-account`).
"""
from __future__ import annotations

import re

from . import usage as usage_mod
from .mgmt import ManagementError

REASONS = {
    "refresh-revoked": "refresh credential revoked or invalid; sign in again before enabling",
    "access-ended": "account or subscription access ended; restore access before enabling",
}


def reason(message) -> str | None:
    if not isinstance(message, str):
        return None
    text = message.lower()
    if re.search(r"\binvalid[ _]grant\b|\brefresh_token_(?:revoked|reused|expired)\b", text):
        return "refresh-revoked"
    if any(part in text for part in (
        "oauth authentication is currently not allowed for this organization",
        "account has been deactivated", "account has been disabled",
        "subscription has expired", "subscription is inactive",
        "subscription is not active", "no active subscription",
    )):
        return "access-ended"
    return None


def usage_failure(provider: str, status: int, body: dict) -> str | None:
    if provider not in ("claude", "codex") or status not in (401, 403):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        fields = [error.get("code"), error.get("type"), error.get("message")]
    else:
        fields = [error]
    return next((found for field in [*fields, body.get("message")] if (found := reason(field))), None)


def credential_stamp(auth_file: dict) -> list:
    # A refresh/replacement invalidates a cached usage failure without reading tokens.
    return [auth_file.get(k) for k in ("last_refresh", "modtime")]


def native(auth_file: dict) -> str | None:
    """The proxy's own access-loss mark. CLIProxyAPI marks a lost login either as
    an unavailable error or, once it has given up on it, as disabled
    ("disabled (invalid grant)")."""
    status = auth_file.get("status")
    if (status == "error" and auth_file.get("unavailable")) or status == "disabled":
        return reason(auth_file.get("status_message"))
    return None


def waiver(auth_file: dict, code: str) -> dict:
    """Records that a usage check succeeded despite the proxy's mark `code`."""
    return {"reason": code, "updated_at": auth_file.get("updated_at")}


def detect(auth_file: dict, fetch: dict, waived: dict | None = None) -> str | None:
    if (auth_file.get("provider") or auth_file.get("type")) not in ("claude", "codex"):
        return None
    found = native(auth_file)
    # A mark left over from before an explicit, verified Enable is ignored until
    # the proxy updates the credential again.
    if found and waived != waiver(auth_file, found):
        return found
    cached = fetch.get("auth_failure")
    if cached in REASONS and fetch.get("credential_stamp") == credential_stamp(auth_file):
        return cached
    return None


def enforce(api, accounts, policy: dict, state: dict, now, dry_run: bool):
    """Called only by the serialized cycle commit, before quota-limit recovery."""
    actions, errors = [], []
    if not policy.get("enabled", True):
        return actions, errors
    for account in accounts:
        code = account.auth_failure
        if not code or (account.disabled and not account.held):
            continue  # preserve manual disables and existing auth holds
        if not dry_run and not account.disabled:
            try:
                api.set_disabled(account.name, True)
            except ManagementError:
                errors.append(f"{account.alias or account.provider}: could not disable account after access loss; will retry")
                continue
        account.disabled, account.held = True, False
        state.setdefault("stopped", {}).pop(account.name, None)
        state.setdefault("auth_disabled", {})[account.name] = {"since": now.isoformat(), "reason": code}
        actions.append({"account": account.alias or account.provider, "action": "disabled", "reason": REASONS[code]})
    return actions, errors


ENABLED_TEXT = "On again."
DISABLED_TEXT = "Turned off. It stays off until you switch it on."
STILL_OFF_TEXT = {
    "refresh-revoked": "Still signed out, so it is off again. Sign in again on the OAuth page, then press Enable.",
    "access-ended": "Still no access, so it is off again. Restore the subscription, then press Enable.",
}


def _find(api, name: str) -> dict | None:
    return next((f for f in api.auth_files() if f["name"] == name), None)


def enable(api, auth_file: dict, state: dict, now) -> dict:
    """Explicit Enable (caller holds the run lock and saves `state`).

    Turns the credential on, drops the controller's holds and backoff for it, and
    checks access at once with one usage call. If the provider still refuses the
    login, it is turned off again with the reason. Returns {ok, code, text}."""
    name = auth_file["name"]
    provider = auth_file.get("provider") or auth_file.get("type")
    if not (auth_file.get("disabled") or auth_file.get("status") == "disabled"):
        return {"ok": True, "code": "already", "text": "Already on."}
    api.set_disabled(name, False)
    for key in ("auth_disabled", "stopped", "fetch", "access_ok"):
        state.setdefault(key, {}).pop(name, None)
    fresh = _find(api, name) or auth_file
    call = usage_mod.usage_request(provider, fresh)
    status, body = None, {}
    if call is not None:
        try:
            status, body = api.api_call(call)
        except ManagementError:
            pass
    if status == 200:
        mark = native(fresh)
        if mark:
            state["access_ok"][name] = waiver(fresh, mark)
        return {"ok": True, "code": "enabled", "text": ENABLED_TEXT}
    code = (usage_failure(provider, status, body or {}) if status else None) or native(fresh)
    if code:
        api.set_disabled(name, True)
        state["auth_disabled"][name] = {"since": now.isoformat(), "reason": code}
        return {"ok": False, "code": code, "text": STILL_OFF_TEXT[code]}
    why = f"HTTP {status}" if status else "no answer"
    return {"ok": True, "code": "unchecked",
            "text": f"On. The access check got {why}; the controller keeps checking."}


def disable(api, auth_file: dict, state: dict, now) -> dict:
    """Explicit turn-off (the card's switch, `disable-account`; caller holds the
    run lock and saves `state`). The account becomes disabled by hand: limits,
    Use only and quota resets never turn it back on. Returns {ok, code, text}."""
    name = auth_file["name"]
    held = name in (state.get("stopped") or {})
    off = auth_file.get("disabled") or auth_file.get("status") == "disabled"
    if off and not held:
        return {"ok": True, "code": "already", "text": "Already off."}
    api.set_disabled(name, True)
    state.setdefault("stopped", {}).pop(name, None)
    return {"ok": True, "code": "disabled", "text": DISABLED_TEXT}
