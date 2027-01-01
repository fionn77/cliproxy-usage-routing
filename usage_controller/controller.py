"""One control cycle: read accounts and usage, decide, publish priorities.

State (~/.local/state/cliproxy-usage/state.json) keeps the preferred account
per provider for anti-flapping, the accounts the controller disabled for their
limit (`stopped`), access-loss holds (`auth_disabled`), fetch backoff, and the
last decision table for `status --cached`. It never holds tokens or keys.

Only accounts listed in `stopped` are ever re-enabled: an account someone
disabled by hand stays disabled.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from dataclasses import asdict
from pathlib import Path

from . import health
from . import history as history_mod
from . import localtime
from . import policy as policy_mod
from . import banked as banked_mod
from . import reset_watch
from . import settings
from . import start_windows
from . import usage as usage_mod
from .mgmt import Management, ManagementError
from .scoring import Account, Usage, decide, only_holds, over_limit

STATE_DIR = Path(os.environ.get("CLIPROXY_USAGE_STATE", Path.home() / ".local/state/cliproxy-usage"))
STATE_PATH = STATE_DIR / "state.json"
# System units that replace or restart the proxy (an updater, say); scheduled
# cycles wait while one is active. Space-separated, from the settings file.
DEFER_UNITS = tuple(os.environ.get("CLIPROXY_DEFER_UNITS", "").split())
FIRST_BACKOFF = timedelta(minutes=5)
LIVE_POLL_SECONDS = 60   # provider checks in live mode; the page follows request headers in between
BANKED_USE_BEFORE = timedelta(minutes=1)   # use an expiring banked reset this long before it expires
# No provider poll starts this close to an expiring banked reset: a slow one
# (the service allows 150 seconds) would still be running at that minute.
BANKED_HOLD_POLLS = timedelta(minutes=4)
# A used-up window that resets by itself this soon is not worth a banked reset.
# A new week begins then anyway, so a week needs a longer wait ahead than 5 hours.
BANKED_MIN_WAIT = {"five_hour": timedelta(minutes=30), "weekly": timedelta(hours=12)}
BANKED_MIN_HISTORY = 72   # hours an account was seen before its pace counts
LOCAL = localtime.LOCAL


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def load_state(path: Path | None = None) -> dict:
    path = path or STATE_PATH
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state: dict, path: Path | None = None) -> None:
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, indent=2, default=str)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def run_lock(wait=False, name="lock"):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE_DIR / name, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def deferring_unit() -> str | None:
    # The updater units are oneshot: while they run they are "activating".
    for unit in DEFER_UNITS:
        result = subprocess.run(["systemctl", "is-active", unit], check=False,
                                capture_output=True, text=True)
        if result.stdout.strip() in {"active", "activating", "deactivating", "reloading"}:
            return unit
    return None


def _cooling(auth_file: dict) -> bool:
    if auth_file.get("unavailable"):
        return True
    # Model-scoped cooldowns (e.g. an unsupported model) do not block the account.
    return any(c.get("scope") != "model" for c in auth_file.get("cooldowns") or [])


def _priority(auth_file: dict) -> int:
    try:
        return int(auth_file.get("priority") or 0)
    except (TypeError, ValueError):
        return 0


def fetch_usage(api: Management, provider: str, auth_file: dict, policy: dict,
                fetch_state: dict, now: datetime, record: bool, state: dict | None = None,
                manual: bool = False):
    """Live usage when due, else the newer of fresh passive headers and the last reading.

    Live calls per account are spaced by `min_live_seconds` for the provider
    (a manual "Update usage now" waits only `manual_min_live_seconds`) and back
    off after failures. Updates that state when record.
    """
    name = auth_file["name"]
    entry = dict(fetch_state.get(name) or {})
    cfg = policy["fetch"]
    error = None
    spacing = (cfg.get("min_live_seconds") or {}).get(provider, 0)
    if manual:
        spacing = min(spacing, cfg.get("manual_min_live_seconds", 60))
    next_after, live_at = entry.get("next_after"), entry.get("live_at")
    if next_after and datetime.fromisoformat(next_after) > now:
        error = f"backing off until {_local(next_after)}"
    elif spacing and live_at and (now - datetime.fromisoformat(live_at)).total_seconds() < spacing:
        pass  # checked live recently enough; not an error
    else:
        call = usage_mod.usage_request(provider, auth_file)
        auth_failure = None
        try:
            if call is None:
                raise ValueError("no usage endpoint for this provider")
            status, body = api.api_call(call)
            if status == 429:
                raise ValueError("the provider rate-limited the usage check (HTTP 429)")
            auth_failure = health.usage_failure(provider, status, body)
            if status != 200:
                raise ValueError(f"usage endpoint HTTP {status}")
            result = usage_mod.parse_live(provider, body, now)
            if record:
                fetch_state[name] = {"live_at": now.isoformat()}
            return result, None
        except (ManagementError, ValueError) as exc:
            error = str(exc)
            if record:
                failures = int(entry.get("failures", 0)) + 1
                max_wait = timedelta(minutes=cfg["backoff_max_minutes"])
                wait = min(FIRST_BACKOFF, max_wait)
                # Stop doubling at the cap before a long failure streak can overflow.
                for _ in range(failures - 1):
                    if wait >= max_wait:
                        break
                    wait = min(wait * 2, max_wait)
                fetch_state[name] = {**({"live_at": live_at} if live_at else {}), "failures": failures,
                                     "next_after": (now + wait).isoformat(), "last_error": error,
                                     **({"auth_failure": auth_failure,
                                         "credential_stamp": health.credential_stamp(auth_file)}
                                        if auth_failure else {})}
    passive = usage_mod.parse_passive(provider, auth_file, now, cfg["passive_max_age_minutes"])
    cached = cached_usage(state or {}, name, now, cfg.get("cache_max_age_minutes", cfg["passive_max_age_minutes"]))
    usage = max((u for u in (passive, cached) if u), key=lambda u: u.observed_at, default=None)
    if error and usage:
        # Traffic headers often keep the reading current; only an old one needs a note.
        if now - usage.observed_at <= timedelta(minutes=5):
            error = None
        else:
            error = f"live usage: {error}; showing the reading from {_local(usage.observed_at)}"
    return usage, error


def _local(at) -> str:
    at = datetime.fromisoformat(at) if isinstance(at, str) else at
    return f"{at.astimezone(LOCAL):%H:%M}"


def cached_usage(state: dict, name: str, now: datetime, max_age_minutes: int):
    data = dict(state.get("usage_cache", {}).get(name) or {})
    if not data or not data.get("observed_at"):
        return None
    for key in ("observed_at", "five_reset", "week_reset"):
        if data.get(key):
            data[key] = datetime.fromisoformat(data[key])
    if now - data["observed_at"] > timedelta(minutes=max_age_minutes):
        return None
    return Usage(**data)


def poll_due(policy: dict, state: dict, now: datetime) -> bool:
    if policy["usage_refresh_request"] != state.get("usage_refresh_request", 0):
        return True
    interval = policy["usage_refresh_seconds"]
    if interval == 1:
        interval = LIVE_POLL_SECONDS
    last = state.get("usage_checked_at")
    return bool(interval and (not last or (now - datetime.fromisoformat(last)).total_seconds() >= interval - 1))


def collect(api: Management, policy: dict, state: dict, now: datetime, record: bool,
            cached_only=False, observations=None, manual=False):
    """Accounts for every configured provider plus fetch notes."""
    fetch_state = state.setdefault("fetch", {})
    stopped = state.setdefault("stopped", {})
    waived = state.get("access_ok") or {}
    accounts, notes = [], {}
    for auth_file in api.auth_files():
        provider = auth_file.get("provider") or auth_file.get("type")
        if provider not in policy["providers"] or auth_file.get("runtime_only"):
            continue
        name = auth_file["name"]
        disabled = bool(auth_file.get("disabled")) or auth_file.get("status") == "disabled"
        held = disabled and name in stopped
        if not disabled and record:
            stopped.pop(name, None)      # re-enabled by hand: no longer ours
        auth_holds = state.setdefault("auth_disabled", {})
        if not disabled and name in auth_holds:
            # Explicit re-enable after renewal: discard the old usage failure/backoff.
            fetch_state.pop(name, None)
            if record:
                auth_holds.pop(name, None)
        auth_failure = health.detect(auth_file, fetch_state.get(name, {}), waived.get(name))
        usage = None
        # Usage is still readable for a disabled credential; held accounts need it to resume.
        if (not disabled or held) and not auth_failure:
            if observations is not None:
                usage, error = observations.get(name, (None, "usage pending next poll"))
            elif cached_only:
                usage = cached_usage(state, name, now, policy["fetch"].get(
                    "cache_max_age_minutes", policy["fetch"]["passive_max_age_minutes"]))
                passive = usage_mod.parse_passive(provider, auth_file, now, policy["fetch"]["passive_max_age_minutes"])
                if passive and (not usage or passive.observed_at > usage.observed_at):
                    usage = passive
                error = None if usage else "usage unavailable; waiting for a fresh poll"
                if usage and now - usage.observed_at > timedelta(minutes=policy["fetch"]["passive_max_age_minutes"]):
                    error = f"showing the reading from {_local(usage.observed_at)}; waiting for a fresh poll"
            else:
                usage, error = fetch_usage(api, provider, auth_file, policy, fetch_state, now, record,
                                           state, manual)
            if record and usage:
                state.setdefault("usage_cache", {})[name] = {
                    key: value.isoformat() if isinstance(value, datetime) else value
                    for key, value in asdict(usage).items() if key != "banked"}
                if usage.banked is not None and usage.observed_at == now:
                    note_banked(api, provider, auth_file, usage.banked, state, now)
            if error:
                notes[name] = error
        auth_failure = health.detect(auth_file, fetch_state.get(name, {}), waived.get(name))
        held_reason = (auth_holds.get(name) or {}).get("reason")
        if auth_failure or (disabled and held_reason in health.REASONS):
            prefix = "access disabled: " if disabled else "access unavailable: "
            notes[name] = prefix + health.REASONS[auth_failure or held_reason]
        accounts.append(Account(name=name, provider=provider, alias=policy_mod.alias_of(policy, name),
                                disabled=disabled, held=held, cooling=_cooling(auth_file),
                                priority=_priority(auth_file), usage=usage, auth_failure=auth_failure))
    return accounts, notes


def note_banked(api: Management, provider: str, auth_file: dict, found: dict, state: dict, now: datetime) -> None:
    """Keep an account's banked resets from a live reading. Codex counts come
    without dates, so its credit list is read (at most every 30 minutes) while
    one is available."""
    store = state.setdefault("banked", {})
    old = store.get(auth_file["name"]) or {}
    entry = {**found, "observed_at": now.isoformat()}
    if provider == "codex" and found["available"]:
        checked = old.get("expires_checked_at")
        if old.get("available") == found["available"] and checked and \
                now - datetime.fromisoformat(checked) < timedelta(minutes=30):
            entry.update(expires=old.get("expires"), expires_checked_at=checked)
        else:
            call = usage_mod.usage_request(provider, auth_file)
            try:
                status, body = api.api_call({**call, "url": banked_mod.CODEX_CREDITS_URL,
                                             "header": {**call["header"], **banked_mod.CODEX_EXTRA_HEADERS}})
                entry["expires"] = banked_mod.codex_expiry(body) if status == 200 else old.get("expires")
            except ManagementError:
                entry["expires"] = old.get("expires")
            entry["expires_checked_at"] = now.isoformat()
    store[auth_file["name"]] = entry


def banked_of(state: dict, name: str, now: datetime) -> dict | None:
    """An account's banked resets as last seen (at most a day old), with the last use."""
    entry = (state.get("banked") or {}).get(name)
    if not entry or now - datetime.fromisoformat(entry["observed_at"]) > timedelta(days=1):
        entry = None
    result = (state.get("banked_results") or {}).get(name)
    if result and now - datetime.fromisoformat(result["at"]) > timedelta(minutes=30):
        result = None
    if not entry and not result:
        return None
    return {**(entry or {"available": 0, "usable": False}), "result": result}


def expiring_banked(policy: dict, state: dict, now: datetime, within: timedelta) -> list[tuple[str, str]]:
    """(auth file name, expiry) of every banked reset that expires within that
    time and has not had its automatic use yet (`banked_auto`: name -> expiry
    settled). Empty with the rule or the controller off. Reads the last known
    entry however old: using it checks with the provider first."""
    if not policy.get("enabled", True) or not policy["rules"]["banked_auto_use"]["enabled"]:
        return []
    settled = state.get("banked_auto") or {}
    out = []
    for name, entry in (state.get("banked") or {}).items():
        at = policy_mod.parse_time(entry.get("expires"))
        if entry.get("available") and at and now < at <= now + within and settled.get(name) != entry["expires"]:
            out.append((name, entry["expires"]))
    return out


def runs_out_again(window: str, usage: Usage, expires: datetime, pace: history_mod.Pace, now: datetime) -> bool:
    """Whether an account that is used up now is likely to be again before
    `expires` if it only waits for its own reset."""
    if window == "five_hour":
        # More likely than not, from how often that happened lately.
        return pace.five_outs_per_day * ((expires - now) / timedelta(days=1)) >= math.log(2)
    if expires <= usage.week_reset or not pace.week_per_day:
        return False
    lasts = timedelta(days=100 / pace.week_per_day)
    monthly = usage.five_reset == usage.week_reset       # one allowance a month, reported as both windows
    return lasts < timedelta(days=30 if monthly else 7) and usage.week_reset + lasts < expires


def used_up_banked(policy: dict, state: dict, history: dict, now: datetime) -> list[tuple[str, str, str]]:
    """(auth file name, expiry, window) of every banked reset to use now: its
    account has used up its week or its 5 hours, and is unlikely to again
    before the reset expires, so waiting would only waste it. Same switch as
    expiring_banked, which stays the fallback. Nothing while a reset for
    everyone is announced, for an account that is off or paused, or before
    its pace is known."""
    last = state.get("last_run") or {}
    if not policy.get("enabled", True) or not policy["rules"]["banked_auto_use"]["enabled"] \
            or not last or now - datetime.fromisoformat(last["at"]) > timedelta(minutes=15):
        return []
    rows = {row["name"]: row for row in last.get("accounts", [])}
    out = []
    for name, entry in (state.get("banked") or {}).items():
        row, expires = rows.get(name), policy_mod.parse_time(entry.get("expires"))
        usage = cached_usage(state, name, now, policy["fetch"]["cache_max_age_minutes"])
        again = policy_mod.parse_time((state.get("banked_early") or {}).get(name))
        if not row or not row.get("enabled") or not entry.get("available") or not expires or expires <= now \
                or not usage or (again and again > now) \
                or ((last.get("reset_watch") or {}).get(row["provider"]) or {}).get("pending"):
            continue
        pace = history_mod.pace(history, name, now)
        if pace.hours_seen < BANKED_MIN_HISTORY:
            continue
        for window, used, reset, clears in (("weekly", usage.week_used, usage.week_reset, "seven_day"),
                                            ("five_hour", usage.five_used, usage.five_reset, "five_hour")):
            if used is None or 100 - used > history_mod.USED_UP or not reset or reset <= now:
                continue
            # The week decides when it is used up: a fresh 5-hour window is no use without it.
            soon = reset - now <= BANKED_MIN_WAIT[window] and expires > reset
            if (not entry.get("clears") or clears in entry["clears"]) and not soon \
                    and not runs_out_again(window, usage, expires, pace, now):
                out.append((name, entry["expires"], window))
            break
    return out


def enable_result_of(state: dict, name: str, now: datetime) -> dict | None:
    """The outcome of the last Enable (page or `enable-account`), for 30 minutes."""
    result = (state.get("enable_results") or {}).get(name)
    if result and now - datetime.fromisoformat(result["at"]) <= timedelta(minutes=30):
        return result
    return None


def enforce_limits(api: Management, accounts: list, policy: dict, state: dict,
                   now: datetime, dry_run: bool, paused: dict | None = None) -> tuple[list, list]:
    """Disable accounts below their limit and re-enable held ones that recovered.

    Updates each Account in place so the ranking that follows sees the result.
    With the controller switched off it only releases the accounts it holds.
    `paused` ({provider: reason}) suspends a provider's limits, e.g. while an
    early reset is announced (reset_watch spend_reserve)."""
    stopped = state.setdefault("stopped", {})
    actions, errors = [], []
    only, _ = only_holds(accounts, policy, now)
    for account in accounts:
        if account.auth_failure and policy.get("enabled", True):
            continue  # access-loss holds must never resume at a quota reset
        if account.disabled and not account.held:
            continue                     # disabled by hand
        limit = policy_mod.limit_for(policy, account.alias) if policy.get("enabled", True) else None
        rule = only.get(account.provider)
        if rule and account.alias != rule["account"]:
            below, reason, until = True, f"use only {rule['account']}", rule["until"]
        elif limit is not None and account.provider in (paused or {}):
            below, reason, until = False, paused[account.provider], None
        elif limit is None:
            below, reason, until = False, "limit off", None
        else:
            below, reason, until = over_limit(account, limit, policy, now)
        if below is None and account.held:
            held_until = stopped.get(account.name, {}).get("until")
            if held_until and datetime.fromisoformat(held_until) <= now:
                below, reason = False, "window reset"
        if below and not account.held:
            action, disabled = "stopped", True
        elif below is False and account.held:
            action, disabled = "resumed", False
        else:
            if below and account.held:
                stopped[account.name] = {**stopped.get(account.name, {}), "reason": reason,
                                         "until": until.isoformat() if until else None}
            continue
        if not dry_run:
            try:
                api.set_disabled(account.name, disabled)
            except ManagementError as exc:
                errors.append(f"{account.alias or account.name}: {exc}")
                continue
        account.disabled = account.held = disabled
        if disabled:
            stopped[account.name] = {"since": now.isoformat(), "reason": reason,
                                     "until": until.isoformat() if until else None}
        else:
            stopped.pop(account.name, None)
        actions.append({"account": account.alias or account.name, "action": action, "reason": reason})
    return actions, errors


def clear_only(api: Management, policy: dict, providers: list) -> list:
    """Switch Use only off for providers whose setting has ended: in the
    dashboard (the source of truth), the policy file and this run's policy."""
    errors = []
    for provider in providers:
        try:
            api.patch_plugin_config(policy_mod.PLUGIN_ID, {f"only_{provider}": "", f"only_{provider}_until": ""})
            saved = policy_mod.load()
            saved.setdefault("only", {})[provider] = {"account": "", "until": ""}
            policy_mod.save(saved)
        except (ManagementError, OSError, ValueError) as exc:
            errors.append(f"use only {provider}: {exc}")
            continue
        policy.setdefault("only", {})[provider] = {"account": "", "until": ""}
    return errors


GO_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
GO_UNIT_MINUTES = {"ns": 1 / 6e10, "us": 1 / 6e7, "µs": 1 / 6e7, "ms": 1 / 6e4, "s": 1 / 60, "m": 1, "h": 60}


def duration_minutes(text: str) -> float | None:
    """Minutes in a Go duration such as "1h", "10m" or "1h30m"; "" is the proxy default (1h)."""
    text = (text or "1h").strip()
    parts = GO_DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    return sum(float(n) * GO_UNIT_MINUTES[u] for n, u in parts)


def sync_session_hold(api: Management, policy: dict, state: dict, dry_run: bool) -> tuple[str | None, str | None]:
    """Keep the proxy's session-affinity TTL at the Conversation hold setting.
    Records what the proxy uses in state; returns (change made, error)."""
    if dry_run:
        return None, None
    hold = policy["rules"]["session_hold"]
    try:
        affinity, ttl = api.session_hold()
        change = None
        want = int(hold["minutes"])
        if policy.get("enabled", True) and hold["enabled"] and duration_minutes(ttl) != want:
            api.set_session_hold(f"{want}m")
            change = f"{ttl or '1h (default)'} -> {want}m"
            ttl = f"{want}m"
        state["session_hold"] = {"affinity": affinity, "ttl": ttl or "1h"}
        return change, None
    except ManagementError as exc:
        return None, f"conversation hold: {exc}"


def _left(usage) -> tuple:
    """Rounded (5-hour, weekly) % left of a Usage or its cached dict."""
    get = usage.get if isinstance(usage, dict) else lambda key: getattr(usage, key)
    return tuple(None if get(key) is None else round(100 - get(key)) for key in ("five_used", "week_used"))


def table(accounts, decisions, notes, now, stopped=None, state=None) -> list:
    """Sanitized rows for status output and the state file."""
    rows = []
    for account in accounts:
        decision = decisions.get(account.provider)
        ranked = next((r for r in (decision.ranked if decision else []) if r.account is account), None)
        usage = account.usage
        # Reset times after overrides when ranked, else as reported.
        five_reset = ranked.five_reset if ranked else (usage.five_reset if usage else None)
        week_reset = ranked.week_reset if ranked else (usage.week_reset if usage else None)
        held = (stopped or {}).get(account.name) if account.held else None
        rows.append({
            "provider": account.provider,
            "account": account.alias or account.name,
            "name": account.name,
            "enabled": not account.disabled,
            "stopped": bool(held),
            "until": held.get("until") if held else None,
            "cooling": account.cooling,
            "priority": account.priority,
            "new_priority": ranked.new_priority if ranked else None,
            "preferred": bool(decision and decision.preferred == account.name),
            "class": ranked.class_name if ranked else ("stopped" if held else None),
            "score": round(ranked.score, 3) if ranked else None,
            "five_used": usage.five_used if usage else None,
            "five_reset": five_reset.isoformat() if five_reset else None,
            "week_used": usage.week_used if usage else None,
            "week_reset": week_reset.isoformat() if week_reset else None,
            "source": usage.source if usage else None,
            "reasons": ranked.reasons if ranked else ([held["reason"]] if held and held.get("reason") else []),
            "note": notes.get(account.name),
            # Fixed access-loss code (health.REASONS) or None; never provider text.
            "access": account.auth_failure or (
                ((state or {}).get("auth_disabled", {}).get(account.name) or {}).get("reason")
                if account.disabled else None),
            "banked": banked_of(state or {}, account.name, now),
            "enable": enable_result_of(state or {}, account.name, now),
        })
    return rows


def cycle(policy: dict, dry_run: bool, now: datetime | None = None, api: Management | None = None,
          cached_only=False, observations=None, poll_state=None) -> dict:
    """Run one decision cycle. Returns a sanitized report."""
    now = now or now_utc()
    state = load_state()
    seen = {name: _left(u) for name, u in state.get("usage_cache", {}).items()}
    old_cache = dict(state.get("usage_cache", {}))
    if poll_state is not None:
        state["fetch"] = poll_state.get("fetch", {})
        state["usage_cache"] = {**state.get("usage_cache", {}), **poll_state.get("usage_cache", {})}
        state["banked"] = {**state.get("banked", {}), **poll_state.get("banked", {})}
        state["window_starts"] = poll_state.get("window_starts", {})
        state["usage_checked_at"] = poll_state["usage_checked_at"]
        state["usage_refresh_request"] = poll_state["usage_refresh_request"]
    api = api or Management(timeout=policy["fetch"]["timeout_seconds"])
    ended, end_errors = [], []
    if not dry_run and policy.get("enabled", True):
        ended, end_errors = settings.end_temporary(policy, now, api)
    accounts, notes = collect(api, policy, state, now, record=not dry_run,
                              cached_only=cached_only, observations=observations)
    if not cached_only and observations is None:
        state["usage_checked_at"] = now.isoformat()
        state["usage_refresh_request"] = policy["usage_refresh_request"]
    watch = {}
    if policy["rules"]["reset_watch"].get("enabled"):
        landed_at = state.setdefault("reset_landed", {})
        for provider in reset_watch.landed(old_cache, accounts, now):
            if not dry_run:
                landed_at[provider] = now.isoformat()
        watch = reset_watch.summarize(policy, reset_watch.load_state(), landed_at, now)
    paused = {p: "limit paused: a reset is announced" for p, w in watch.items() if w["pause_limits"]}
    auth_actions, auth_errors = health.enforce(api, accounts, policy, state, now, dry_run)
    limit_actions, errors = enforce_limits(api, accounts, policy, state, now, dry_run, paused)
    only, only_ended = only_holds(accounts, policy, now)
    if only_ended and not dry_run:
        errors.extend(clear_only(api, policy, only_ended))
    errors.extend(auth_errors)
    errors.extend(end_errors)
    for account in accounts:
        if account.auth_failure:
            prefix = "access disabled: " if account.disabled else "access unavailable: "
            notes[account.name] = prefix + health.REASONS[account.auth_failure]
    history = history_mod.load()
    if not dry_run:
        history_mod.record(history, accounts, now)
        history_mod.save(history)
    days = policy["preferred_order"]["history_days"]
    providers_state = state.setdefault("providers", {})
    decisions, writes = {}, {}
    for provider in policy["providers"]:
        decision = decide(provider, accounts, policy, providers_state.get(provider, {}), now,
                          history_mod.forecast(history, provider, now, days))
        decisions[provider] = decision
        changes = decision.changes()
        if dry_run or not changes:
            if decision.action == "apply" and not dry_run:
                providers_state[provider] = decision.state
            continue
        # Raise the preferred account first, then lower the rest.
        ordered = sorted(changes.items(), key=lambda item: -item[1])
        try:
            for name, value in ordered:
                api.set_priority(name, value)
                writes[name] = value
            providers_state[provider] = decision.state
        except ManagementError as exc:
            errors.append(f"{provider}: {exc}")
    hold_change, hold_error = sync_session_hold(api, policy, state, dry_run)
    if hold_error:
        errors.append(hold_error)
    rows = table(accounts, decisions, notes, now, state.get("stopped"), state)
    report = {
        "at": now.isoformat(),
        "usage_checked_at": state.get("usage_checked_at"),
        "usage_refresh_request": state.get("usage_refresh_request", 0),
        "dry_run": dry_run,
        "decisions": {p: {"action": d.action, "reason": d.reason, "preferred": d.preferred,
                          "switched": d.switched} for p, d in decisions.items()},
        "writes": writes,
        "limits": limit_actions,
        "auth_actions": auth_actions,
        "pending_limits": [a.alias for a in accounts
                           if policy.get("enabled", True) and a.alias
                           and (not a.disabled or a.held)
                           and (limit := policy_mod.limit_for(policy, a.alias)) is not None
                           and over_limit(a, limit, policy, now)[0] is None],
        "errors": errors,
        "accounts": rows,
        "reset_watch": watch,
        "only": {p: {"account": r["account"], "until": r["until"].isoformat() if r["until"] else None,
                     "used_up": r["used_up"]} for p, r in only.items()},
        "only_ended": only_ended,
        "temporary_ended": ended,
        "start_windows": start_windows.problems(policy, state, {a.name: a.alias for a in accounts if a.alias}, now),
        "session_hold": {**state.get("session_hold", {}), "changed": hold_change},
        # Changed readings, so a late stop can be traced in the journal afterwards.
        "usage_changes": [f"{a.alias or a.name} 5h {left[0]}% left, week {left[1]}% left ({a.usage.source})"
                          for a in accounts if a.usage and (left := _left(a.usage)) != seen.get(a.name)],
    }
    if not dry_run:
        state["last_run"] = report
        save_state(state)
    return report
