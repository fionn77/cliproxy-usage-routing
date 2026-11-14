"""Conservative access-loss detection using native metadata and existing usage calls.

Only fixed reason codes/text leave this module. Never persist upstream bodies.
Authentication holds are separate from quota holds and never auto-resume.
"""
from __future__ import annotations

import re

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


def detect(auth_file: dict, fetch: dict) -> str | None:
    if (auth_file.get("provider") or auth_file.get("type")) not in ("claude", "codex"):
        return None
    # CLIProxyAPI marks a lost login either as an unavailable error or, once it has
    # given up on the credential itself, as disabled ("disabled (invalid grant)").
    status = auth_file.get("status")
    if (status == "error" and auth_file.get("unavailable")) or status == "disabled":
        found = reason(auth_file.get("status_message"))
        if found:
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
