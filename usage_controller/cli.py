"""cliproxy-usage: status, run and policy switches for usage-aware routing."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

from . import controller
from . import localtime
from . import policy as policy_mod
from . import banked, health, history, naming, reset_watch, settings, start_windows, status_page
from .settings import until_value
from . import usage as usage_mod
from .mgmt import Management, ManagementError

LOCAL = localtime.LOCAL
# Commands that talk to the proxy; the switches live in its config
# (Plugins page → usage-routing), so enable/disable/set need it too.
NEEDS_KEY = {"status", "run", "live", "reset-priorities", "enable", "disable", "set", "limit", "policy", "dashboard-init", "rename", "only", "mcp",
             "resets", "banked", "enable-account", "disable-account"}


def _when(iso: str | None, now: datetime) -> str:
    if not iso:
        return "-"
    at = datetime.fromisoformat(iso)
    delta = (at - now).total_seconds()
    span = "passed" if delta <= 0 else (f"{delta / 3600:.1f}h" if delta >= 3600 else f"{delta / 60:.0f}m")
    return f"{at.astimezone(LOCAL):%a %H:%M} ({span})"


def _pct(value) -> str:
    return "-" if value is None else f"{value:.0f}%"


def options_summary(policy: dict) -> list[str]:
    rules = policy["rules"]
    on = lambda flag: "on" if flag else "off"
    head, flap = rules["five_hour_headroom"], rules["anti_flapping"]
    limits = ", ".join(f"{alias} {status_page.limit_text(policy, alias) or 'off'}"
                       for alias in policy["limits"])
    return [
        f"controller            {on(policy['enabled'])}",
        f"expiring-weekly-first {on(rules['expiring_weekly_first']['enabled'])}",
        f"five-hour-headroom    {on(head['enabled'])}  (avoid accounts with < {head['min_remaining_pct']}% of 5h left"
        f" unless it resets within {head['reset_grace_minutes']}m)",
        f"anti-flapping         {on(flap['enabled'])}  (switch only on a {flap['margin_pct']}% score margin,"
        f" at most every {flap['min_interval_minutes']}m)",
        f"reset-overrides       {on(rules['reset_overrides']['enabled'])}  ({len(policy['overrides'])} entries)",
        f"session-hold          {on(rules['session_hold']['enabled'])}  (keep a conversation on its account until"
        f" idle {rules['session_hold']['minutes']}m; every provider)",
        f"banked-auto-use       {on(rules['banked_auto_use']['enabled'])}  (use a banked reset when an account runs out"
        f" and won't again before it expires, else one minute before)",
        f"start-windows         {on(rules['start_windows']['enabled'])}  (start 5-hour windows with a tiny message, "
        + (f"every day at {rules['start_windows']['time']})" if rules["start_windows"]["when"] == "daily"
           else "whenever none is running)"),
        f"account limits        {limits}  (disable below this % left in 5h or week)",
    ]


def print_report(report: dict, policy: dict, source: str = "dashboard") -> None:
    now = datetime.fromisoformat(report["at"])
    label = "dry run" if report.get("dry_run") else "cached" if report.get("cached") else "live"
    print(f"CLIProxyAPI usage routing — {now.astimezone(LOCAL):%Y-%m-%d %H:%M %Z} ({label})")
    print(f"Options (from the {source}):")
    for line in options_summary(policy):
        print("  " + line)
    names = {row["name"]: row["account"] for row in report["accounts"]}
    for provider, decision in report["decisions"].items():
        preferred = names.get(decision["preferred"], decision["preferred"]) or "-"
        print(f"\n{provider}: {decision['action']} — preferred {preferred}"
              f" ({decision['reason']}{', switched' if decision['switched'] else ''})")
        header = f"  {'account':<14}{'on':<4}{'prio':>5}{'new':>5}  {'class':<10}{'5h used':>7}  {'5h reset':<20}" \
                 f"{'wk used':>7}  {'week reset':<20}{'score':>7}  src"
        print(header)
        for row in (r for r in report["accounts"] if r["provider"] == provider):
            mark = "*" if row["preferred"] else " "
            new = "-" if row["new_priority"] is None else str(row["new_priority"])
            score = "-" if row["score"] is None else f"{row['score']:.2f}"
            print(f" {mark}{row['account']:<14}{'yes' if row['enabled'] else 'no':<4}{row['priority']:>5}{new:>5}  "
                  f"{row['class'] or '-':<10}{_pct(row['five_used']):>7}  {_when(row['five_reset'], now):<20}"
                  f"{_pct(row['week_used']):>7}  {_when(row['week_reset'], now):<20}{score:>7}  {row['source'] or '-'}")
            for reason in row["reasons"]:
                print(f"      {reason}")
            if row["note"]:
                print(f"      note: {row['note']}")
    for item in report.get("limits", []):
        print(f"\nLimit: {item['account']} {item['action']} ({item['reason']})")
    for item in report.get("auth_actions", []):
        print(f"\nAccess: {item['account']} {item['action']} ({item['reason']})")
    if report.get("writes"):
        print("\nPriority writes: " + ", ".join(f"{k}={v}" for k, v in report["writes"].items()))
    for error in report.get("errors", []):
        print(f"error: {error}")


def cmd_status(args, policy, source):
    if args.cached:
        report = controller.load_state().get("last_run")
        if not report:
            sys.exit("no cached run yet")
        report = dict(report, cached=True)
    else:
        report = controller.cycle(policy, dry_run=True)
        report["dry_run"] = False
    if args.json:
        print(json.dumps({"options": policy["rules"], "enabled": policy["enabled"],
                          "settings_source": source, **report}, indent=2))
    else:
        print_report(report, policy, source)


def name_new_accounts(api: Management | None = None) -> list[str]:
    """Give newly signed-in accounts a short name (see naming.py); never blocks a run."""
    try:
        api = api or Management()
        file_policy = policy_mod.load()
        added = []
        for f in api.auth_files():
            provider = f.get("provider") or f.get("type")
            if provider in file_policy["providers"] and not f.get("runtime_only") \
                    and not policy_mod.alias_of(file_policy, f["name"]):
                added.append(naming.add(file_policy, f["name"], provider, f.get("email")))
        if not added:
            return []
        policy_mod.save(file_policy)
        fields = {}
        for alias in added:
            limit = file_policy["limits"][alias]
            for window in (None, *policy_mod.WINDOWS):
                cfg = limit if window is None else limit[window]
                switch, pct = policy_mod.limit_fields(alias, window)
                fields.update({switch: cfg["enabled"], pct: cfg["min_remaining_pct"]})
                if window:
                    fields[policy_mod.pace_field(alias, window)] = cfg.get("pace", False)
                    fields[policy_mod.until_field(alias, window)] = cfg.get("pace_until", "")
                    fields[policy_mod.pace_pct_field(alias, window)] = cfg.get(
                        "pace_tolerance_pct", policy_mod.PACE_TOLERANCE_PCT)
        api.patch_plugin_config(policy_mod.PLUGIN_ID, fields)
        print(f"named new account(s): {', '.join(added)}")
        return added
    except (ManagementError, ValueError, OSError) as exc:
        print(f"warning: could not name new accounts: {exc}", file=sys.stderr)
        return []


def rename_everywhere(api: Management, old: str, new: str, values: dict | None = None) -> None:
    """Rename in the policy file and move the account's dashboard fields."""
    file_policy = policy_mod.load()
    naming.rename(file_policy, old, new)
    if values is None:
        values = api.plugin_config(policy_mod.PLUGIN_ID) or {}
    moved = naming.renamed_dashboard_values(values, old, new)
    if moved:
        api.patch_plugin_config(policy_mod.PLUGIN_ID, moved)
    policy_mod.save(file_policy)


def apply_rename_request(api: Management | None = None) -> str | None:
    """Carry out a rename saved on the Usage routing page (`rename_account`: "old>new").

    The request is cleared whether or not it applied; the page checks for the
    new card name. Never blocks a run."""
    try:
        api = api or Management()
        values = api.plugin_config(policy_mod.PLUGIN_ID) or {}
        raw = values.get("rename_account")
        if not raw or not isinstance(raw, str):
            return None
        api.patch_plugin_config(policy_mod.PLUGIN_ID, {"rename_account": ""})
        old, _, new = raw.partition(">")
        rename_everywhere(api, old.strip(), new.strip(), values)
        print(f"renamed {old.strip()} to {new.strip()}")
        return new.strip()
    except (ManagementError, ValueError, OSError) as exc:
        print(f"warning: rename request not applied: {exc}", file=sys.stderr)
        return None


def use_banked(api: Management, policy: dict, alias: str, nonce: str = "", expires: str = "",
               used_up: str = "") -> dict:
    """Use one banked reset of an account (caller holds the run lock). Records
    the outcome for the page, clears the proxy's cooldown and asks for fresh
    usage when a reset was spent. `expires` marks the automatic use of the
    reset with that expiry: a clear answer settles it, an error is retried by
    the next run. With `used_up` (the window that ran out) it is used early:
    a refusal is only noted for a later try, so the use before expiry remains.
    Returns {spent, code, text}."""
    now = controller.now_utc()
    name = policy_mod.resolve_account(policy, alias)
    auth_file = next((f for f in api.auth_files() if f["name"] == name), None)
    provider = auth_file and (auth_file.get("provider") or auth_file.get("type"))
    state = controller.load_state()
    if not auth_file:
        outcome = {"spent": False, "code": "error", "text": f"Not used: no account {alias}."}
    else:
        try:
            # Expiry times may shift by fractions of a second between readings.
            expires_by = policy_mod.parse_time(expires) + timedelta(seconds=5) if expires else None
            outcome = banked.use(api, provider, auth_file, usage_mod.usage_request(provider, auth_file), state, now,
                                 expires_by, used_up)
        except (banked.BankedError, ManagementError) as exc:
            outcome = {"spent": False, "code": "error", "text": f"Not used: {exc}."}
    if used_up:
        outcome["auto"] = True
        if outcome["spent"]:
            what = "week" if used_up == "weekly" else "5-hour window"
            outcome["text"] = f"Used automatically, as the {what} was used up: limits reset."
        else:
            wait = timedelta(minutes=2) if outcome["code"] == "error" else timedelta(hours=6)
            state.setdefault("banked_early", {})[name] = (now + wait).isoformat()
            controller.save_state(state)
            print(f"banked reset {alias}: {outcome['text']}")
            return outcome
    elif expires:
        outcome["text"] = "Used automatically just before it expired: limits reset." if outcome["spent"] else \
            outcome["text"].replace("Not used:", "Expiring reset not used:", 1)
        outcome["auto"] = True
        if outcome["code"] != "error":
            state.setdefault("banked_auto", {})[name] = expires
    if outcome["spent"]:
        try:
            api.reset_cooldown(auth_file["auth_index"])
        except ManagementError as exc:
            outcome["text"] += f" (The proxy's cooldown was not cleared: {exc}.)"
        state.setdefault("banked", {}).pop(name, None)       # re-read with the fresh usage
    if auth_file:
        state.setdefault("banked_results", {})[name] = {**outcome, "nonce": nonce, "at": now.isoformat()}
    controller.save_state(state)
    if outcome["spent"]:
        api.patch_plugin_config(policy_mod.PLUGIN_ID, {"usage_refresh_request": int(now.timestamp() * 1000)})
    print(f"banked reset {alias}: {outcome['text']}")
    return outcome


def apply_banked_request(api: Management | None = None) -> None:
    """Carry out "Use banked reset" from the Usage routing page
    (`banked_reset_request`: "alias>nonce"). Cleared whether or not it applied;
    the page waits for the outcome with that nonce. Never blocks a run."""
    try:
        api = api or Management()
        raw = (api.plugin_config(policy_mod.PLUGIN_ID) or {}).get("banked_reset_request")
        if not raw or not isinstance(raw, str):
            return
        api.patch_plugin_config(policy_mod.PLUGIN_ID, {"banked_reset_request": ""})
        alias, _, nonce = raw.partition(">")
        use_banked(api, policy_mod.load(), alias.strip(), nonce.strip())
    except (ManagementError, ValueError, OSError) as exc:
        print(f"warning: banked reset request not applied: {exc}", file=sys.stderr)


def use_expiring_banked(policy: dict, api: Management | None = None) -> None:
    """Use banked resets that expire within a minute, so they are not lost, and
    those of accounts that ran out and won't again before the expiry
    (rules.banked_auto_use; caller holds the run lock). Never blocks a run."""
    state, now = controller.load_state(), controller.now_utc()
    due = [(name, expires, "") for name, expires in
           controller.expiring_banked(policy, state, now, controller.BANKED_USE_BEFORE)]
    expiring = {name for name, *_ in due}
    due += [item for item in controller.used_up_banked(policy, state, history.load(), now) if item[0] not in expiring]
    for name, expires, used_up in due:
        alias = policy_mod.alias_of(policy, name)
        if not alias:
            continue                     # no longer an account here
        try:
            # Short timeout: a hanging call must leave time for another try.
            use_banked(api or Management(timeout=10), policy, alias, expires=expires, used_up=used_up)
        except (ManagementError, ValueError, OSError) as exc:
            print(f"warning: banked reset of {alias} not used: {exc}", file=sys.stderr)


def enable_account(api: Management, policy: dict, alias: str, nonce: str = "") -> dict:
    """Turn an account back on (caller holds the run lock) and check its access
    at once; records the outcome for the page. Returns {ok, code, text}."""
    now = controller.now_utc()
    name = policy_mod.resolve_account(policy, alias)
    auth_file = next((f for f in api.auth_files() if f["name"] == name), None)
    state = controller.load_state()
    if not auth_file:
        outcome = {"ok": False, "code": "error", "text": f"Not enabled: no account {alias}."}
    else:
        try:
            outcome = health.enable(api, auth_file, state, now)
        except ManagementError as exc:
            outcome = {"ok": False, "code": "error", "text": f"Not enabled: {exc}."}
        state.setdefault("enable_results", {})[name] = {**outcome, "nonce": nonce, "at": now.isoformat()}
    controller.save_state(state)
    if outcome["code"] == "enabled":
        api.patch_plugin_config(policy_mod.PLUGIN_ID, {"usage_refresh_request": int(now.timestamp() * 1000)})
    print(f"enable {alias}: {outcome['text']}")
    return outcome


def disable_account(api: Management, policy: dict, alias: str, nonce: str = "") -> dict:
    """Turn an account off by hand (caller holds the run lock); records the
    outcome for the page next to Enable's. Returns {ok, code, text}."""
    now = controller.now_utc()
    name = policy_mod.resolve_account(policy, alias)
    auth_file = next((f for f in api.auth_files() if f["name"] == name), None)
    state = controller.load_state()
    if not auth_file:
        outcome = {"ok": False, "code": "error", "text": f"Not turned off: no account {alias}."}
    else:
        try:
            outcome = health.disable(api, auth_file, state, now)
        except ManagementError as exc:
            outcome = {"ok": False, "code": "error", "text": f"Not turned off: {exc}."}
        state.setdefault("enable_results", {})[name] = {**outcome, "nonce": nonce, "at": now.isoformat()}
    controller.save_state(state)
    print(f"disable {alias}: {outcome['text']}")
    return outcome


def apply_switch_requests(api: Management | None = None) -> None:
    """Carry out the card switch and Enable from the Usage routing page
    (`enable_account_request` / `disable_account_request`: "alias>nonce").
    Each is cleared whether or not it applied; the page waits for the outcome
    with that nonce. Never blocks a run."""
    try:
        api = api or Management()
        config = api.plugin_config(policy_mod.PLUGIN_ID) or {}
        for field, action in (("enable_account_request", enable_account),
                              ("disable_account_request", disable_account)):
            raw = config.get(field)
            if not raw or not isinstance(raw, str):
                continue
            api.patch_plugin_config(policy_mod.PLUGIN_ID, {field: ""})
            alias, _, nonce = raw.partition(">")
            action(api, policy_mod.load(), alias.strip(), nonce.strip())
    except (ManagementError, ValueError, OSError) as exc:
        print(f"warning: enable/disable request not applied: {exc}", file=sys.stderr)



def cmd_enable_account(args, policy):
    with controller.run_lock(wait=True) as _:
        outcome = enable_account(Management(), policy, args.account)
    sys.exit(0 if outcome["ok"] else 1)


def cmd_disable_account(args, policy):
    with controller.run_lock(wait=True) as _:
        outcome = disable_account(Management(), policy, args.account)
    sys.exit(0 if outcome["ok"] else 1)


def cmd_banked(args, policy):
    """banked: list | use ALIAS [--yes]"""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    if args.action == "use":
        if not args.account:
            sys.exit("usage: cliproxy-usage banked use ACCOUNT [--yes]")
        if not args.yes:
            answer = input(f"Use one banked reset of {args.account}? It clears its usage windows and cannot be undone. [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                sys.exit("not used")
        with controller.run_lock(wait=True) as _:
            outcome = use_banked(Management(), policy, args.account)
        sys.exit(0 if outcome["spent"] else 1)
    state = controller.load_state()
    names = {target: alias for alias, target in policy["aliases"].items()}
    shown = False
    for name, alias in sorted(names.items(), key=lambda item: item[1]):
        entry = controller.banked_of(state, name, now)
        if not entry:
            continue
        shown = True
        expires = entry.get("expires")
        when = f", expires {_when(expires.replace('Z', '+00:00'), now)}" if expires else ""
        state_text = "usable now" if entry.get("usable") else (entry.get("why") or "not usable now")
        print(f"{alias:<16}{entry['available']} banked reset(s){when}; {state_text}" if entry["available"]
              else f"{alias:<16}none")
        if entry.get("result"):
            print(f"{'':<16}last use: {entry['result']['text']}")
    if not shown:
        print("no banked reset information yet (it comes with the next live usage check)")


LIVE_UNIT = "cliproxy-usage-live.service"


def _fingerprint(report: dict) -> str:
    """What the page shows from a report, minus the clock: reset times to the
    minute (they jitter by fractions of a second)."""
    rows = [{k: (v[:16] if k.endswith("_reset") and v else v) for k, v in row.items()}
            for row in report["accounts"]]
    return json.dumps([rows, report["decisions"], report["errors"], report.get("usage_checked_at"),
                       report.get("reset_watch"), report.get("pending_limits")], sort_keys=True, default=str)


def cmd_live(args, policy, source):
    """Live mode: rewrite the status page whenever the proxy's request headers
    change, checked every second, while usage updates are set to live.

    Read-only: a dry-run cycle from the latest readings, so it neither calls
    providers nor writes priorities, state or history; the 15-second timer
    keeps doing that. It stops when the setting changes or an updater runs.

    Settings are read every second and are part of the fingerprint, so a
    write from here never shows an older limit than the one just saved.
    """
    last, warned = None, set()
    while True:
        try:
            policy, source = load_policy("run", warned)
            if policy["usage_refresh_seconds"] != 1 or controller.deferring_unit():
                return
            report = controller.cycle(policy, dry_run=True, cached_only=True)
            mark = _fingerprint(report) + json.dumps(policy_mod.dashboard_values(policy), sort_keys=True)
            if mark != last:
                status_page.write(status_page.build(report, policy, source))
                last = mark
        except ManagementError:
            time.sleep(5)                # proxy restarting
        time.sleep(1)


def cmd_rename(args, policy):
    """Rename an account everywhere: policy file, dashboard fields, order."""
    rename_everywhere(Management(), args.old, args.new)
    print(f"{args.old} is now {args.new}. Home Assistant gets new entities for it after the next run; "
          "a proxy restart shows its limit fields on the Plugins page.")


def run_cycle(args, policy, source):
    """Poll outside the commit lock so settings saves never wait on providers."""
    if args.dry_run:
        return controller.cycle(policy, dry_run=True), policy, source
    unit = controller.deferring_unit()
    if unit:
        print(f"deferred: {unit} is active")
        return None, policy, source
    settings_only = args.settings_only

    def commit(observations=None, poll_state=None):
        with controller.run_lock(wait=True) as locked:
            if controller.deferring_unit():
                return None, policy, source
            apply_rename_request()
            apply_banked_request()
            apply_switch_requests()
            name_new_accounts()
            latest, latest_source = load_policy("run")
            use_expiring_banked(latest)
            report = controller.cycle(latest, dry_run=False, cached_only=observations is None,
                                      observations=observations, poll_state=poll_state)
            status_page.write(status_page.build(report, latest, latest_source))
            return report, latest, latest_source

    if settings_only:
        result = commit()
        # A changed interval or explicit Update usage now request is considered
        # by the separate poller; this never delays the settings acknowledgement.
        import subprocess
        subprocess.run(["systemctl", "--user", "start", "--no-block", "cliproxy-usage.service"],
                       check=False, capture_output=True)
        return result
    with controller.run_lock(name="poll-lock") as locked:
        if not locked:
            print("another usage poll is active; skipped")
            return None, policy, source
        now = controller.now_utc()
        # A newly reported reset asks for live usage now, so the page and the
        # limits catch up without waiting for the next poll.
        found = reset_watch.run_due(policy, now)
        for provider, keys in found.items():
            print(f"reset watch: {provider}: {len(keys)} new post(s)")
        reset_now = any(key.startswith("reset:") for keys in found.values() for key in keys)
        state = controller.load_state()
        poll = reset_now or controller.poll_due(policy, state, now)
        if args.scheduled and (not poll or controller.expiring_banked(policy, state, now,
                                                                      controller.BANKED_HOLD_POLLS)):
            return commit()
        api = Management(timeout=policy["fetch"]["timeout_seconds"])
        manual = reset_now or policy["usage_refresh_request"] != state.get("usage_refresh_request", 0)
        accounts, notes = controller.collect(api, policy, state, now, record=True, manual=manual)
        for line in start_windows.run(api, policy, state, accounts, now):
            print(f"start windows: {line}")
        observations = {a.name: (a.usage, notes.get(a.name)) for a in accounts}
        state["usage_checked_at"] = now.isoformat()
        state["usage_refresh_request"] = policy["usage_refresh_request"]
        return commit(observations, state)


def cmd_run(args, policy, source):
    try:
        report, policy, source = run_cycle(args, policy, source)
    except ManagementError as exc:
        print(f"skipped: management API unavailable ({exc})")
        return
    if report is None:
        return
    if policy["usage_refresh_seconds"] == 1 and not args.dry_run:
        # Live mode: make sure the one-second loop runs (a no-op when it does).
        subprocess.run(["systemctl", "--user", "start", "--no-block", LIVE_UNIT], check=False, capture_output=True)
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.quiet:
        # Aliases only: auth file names carry e-mail addresses.
        alias = lambda name: policy_mod.alias_of(policy, name) or name
        for line in report.get("usage_changes", []):
            print(f"usage: {line}")
        for provider, d in report["decisions"].items():
            print(f"{provider}: {d['action']} preferred={d['preferred'] and alias(d['preferred'])} ({d['reason']})"
                  f"{' switched' if d['switched'] else ''}")
        for item in report.get("limits", []):
            print(f"limit: {item['account']} {item['action']} ({item['reason']})")
        for item in report.get("auth_actions", []):
            print(f"access: {item['account']} {item['action']} ({item['reason']})")
        if (report.get("session_hold") or {}).get("changed"):
            print(f"conversation hold: {report['session_hold']['changed']}")
        if report["writes"]:
            print("writes: " + ", ".join(f"{alias(k)}={v}" for k, v in report["writes"].items()))
        for error in report["errors"]:
            print(f"error: {error}")
    else:
        print_report(report, policy, source)
    if report["errors"]:
        sys.exit(1)


def _to_dashboard(field: str | None, value) -> None:
    """Write a switch or number to the dashboard config, the source of truth."""
    if field:
        Management().patch_plugin_config(policy_mod.PLUGIN_ID, {field: value})


def cmd_switch(args, policy, value: bool):
    policy_mod.set_switch(policy, args.option, value)
    _to_dashboard(policy_mod.dashboard_field(args.option), value)
    policy_mod.save(policy)  # fallback copy if the dashboard config is ever lost
    print(f"{args.option}: {'on' if value else 'off'} (saved; applies immediately from the latest known usage)")


def cmd_set(args, policy):
    parts = args.key.split(".")
    if len(parts) == 3 and parts[0] == "limits" and parts[2] in ("enabled", "min_remaining_pct"):
        raw = json.loads(args.value)
        field = policy_mod.limit_fields(parts[1])[0 if parts[2] == "enabled" else 1]
        value = policy_mod._coerce(field, raw)
        if value is None:
            raise ValueError(f"invalid value for {args.key}")
        word = ("on" if value else "off") if parts[2] == "enabled" else str(value)
        return cmd_limit(argparse.Namespace(account=parts[1], setting=[word], window=None), policy)
    policy_mod.set_value(policy, args.key, args.value)
    policy_mod.validate(policy)
    option, _, setting = args.key.partition(".")
    field = policy_mod.dashboard_field(option, setting, policy) if setting else None
    if field:
        value = policy_mod._coerce(field, policy_mod.dashboard_values(policy)[field])
        if value is None:
            raise ValueError(f"invalid value for {args.key}")
        _to_dashboard(field, value)
    policy_mod.save(policy)
    print(f"{args.key} = {args.value}")


LIMIT_USAGE = ("usage: limit ACCOUNT [--window five_hour|weekly] on [PCT] | off | PCT | pace | no-pace "
               "| points N (pace tolerance) | until HH:MM|ISO-TIME|off [full] (full: 5-hour at 100% then)")


def cmd_limit(args, policy):
    """limit ACCOUNT|PROVIDER on [PCT] | off | PCT | pace | no-pace | until HH:MM|off [full]"""
    aliases = settings.targets(policy, args.account)
    changes = {}
    full = False
    words = iter(args.setting)
    for word in words:
        if word == "full":
            full = True
        elif word in ("on", "off"):
            changes["enabled"] = word == "on"
        elif word in ("pace", "no-pace"):
            changes["pace"] = word == "pace"
        elif word == "points":
            points = next(words, "")
            if not (points.isdigit() and int(points) <= 100):
                raise ValueError("points takes a whole number 0-100: how far over even pace is allowed")
            changes["pace_tolerance_pct"] = int(points)
        elif word == "until":
            changes["pace_until"] = until_value(next(words, ""))
        elif word.isdigit() and 0 <= int(word) <= 100:
            changes["min_remaining_pct"] = int(word)
        else:
            raise ValueError(LIMIT_USAGE)
    if not changes or (full and set(changes) != {"pace_until"}):
        raise ValueError(LIMIT_USAGE)
    window = getattr(args, "window", None)
    windows = [window]
    if window not in policy_mod.WINDOWS:
        # A spend-until time is meant for the week: without --window it sets
        # only that, and with `full` the 5-hour window too (100% at that time).
        windows = (["weekly", "five_hour"] if full else ["weekly"]) if "pace_until" in changes else [None]
    api = Management()
    for alias in aliases:
        for window in windows:
            settings.apply_limit(policy, alias, window, changes, api)
        print(f"{alias} limit: {status_page.limit_text(policy, alias) or 'off'} (applies after settings save)")


def cmd_only(args, policy):
    """only ACCOUNT [until TIME|used-up] | only off [PROVIDER|ACCOUNT]"""
    words = list(args.setting)
    if args.account == "off":
        targets = words or [p for p in policy["providers"] if (policy.get("only") or {}).get(p, {}).get("account")]
        for target in targets:
            settings.clear_only(policy, target, Management())
            print(f"{target}: use only off; every account in use again")
        if not targets:
            print("use only is off for every provider")
        return
    until = ""
    if words:
        if words[0] != "until" or len(words) < 2:
            raise ValueError("usage: only ACCOUNT [until HH:MM|ISO-TIME|used-up] | only off [PROVIDER]")
        until = settings.only_until(" ".join(words[1:]))
    provider = settings.set_only(policy, args.account, until, Management())
    print(settings.only_text(policy, provider) + " (applies after settings save)")


def cmd_dashboard_init(args, policy):
    """Add missing switches to the dashboard config from the policy file; existing values stay."""
    api = Management()
    current = api.plugin_config(policy_mod.PLUGIN_ID) or {}
    file_policy = policy_mod.load()
    policy_mod.apply_dashboard(file_policy, current)
    missing = {k: v for k, v in policy_mod.dashboard_values(file_policy).items() if k not in current}
    if "enabled" not in current:
        missing["enabled"] = True
    if missing:
        api.patch_plugin_config(policy_mod.PLUGIN_ID, missing)
    print(f"dashboard config: {len(missing)} field(s) added" if missing else "dashboard config: complete")


def cmd_override(args, policy):
    overrides = policy["overrides"]
    if args.action == "add":
        if not args.rest or len(args.rest) < 3:
            sys.exit("usage: override add ACCOUNT five_hour|weekly TIME [NOTE...]")
        account, window, when = args.rest[:3]
        at = datetime.fromisoformat(when.replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=LOCAL)
        overrides.append({"account": account, "window": window, "resets_at": at.isoformat(),
                          "note": " ".join(args.rest[3:])})
    elif args.action == "remove":
        if not args.rest:
            sys.exit("usage: override remove INDEX")
        overrides.pop(int(args.rest[0]))
    elif args.action == "prune":
        now = datetime.now(timezone.utc)
        policy["overrides"] = overrides = [o for o in overrides
                                           if datetime.fromisoformat(o["resets_at"]) > now]
    if args.action != "list":
        policy_mod.save(policy)
    state = "on" if policy["rules"]["reset_overrides"]["enabled"] else "off (enable with: enable reset-overrides)"
    print(f"reset-overrides {state}")
    for index, item in enumerate(overrides):
        print(f"  [{index}] {item['account']} {item['window']} resets at {item['resets_at']} {item.get('note', '')}")


def _ago(iso: str | None, now: datetime) -> str:
    if not iso:
        return "never"
    minutes = max(0.0, (now - datetime.fromisoformat(iso)).total_seconds() / 60)
    return f"{minutes:.0f} min ago" if minutes < 120 else f"{minutes / 60:.1f} h ago"


def _event_line(event: dict | None, now: datetime) -> str:
    if not event:
        return "none recorded"
    at = datetime.fromisoformat(event["at"]).astimezone(LOCAL)
    return f"{at:%a %d %b %H:%M} \"{event['text']}\" {event['url']}".rstrip()


def cmd_resets(args, policy):
    """Reset watch: sources, announcements; `check` checks now, `test URL` tries a source."""
    cfg = policy["rules"]["reset_watch"]
    now = controller.now_utc()
    if args.action == "test":
        if not args.rest:
            sys.exit("usage: resets test URL|NAME [PROVIDER]")
        provider = args.rest[1] if len(args.rest) > 1 else "codex"
        source = reset_watch.resolve(cfg, provider, args.rest[0])
        if source.get("error"):
            sys.exit(source["error"])
        try:
            events, fresh, fmt = reset_watch.parse(reset_watch.fetch(source["url"], cfg["timeout_seconds"]), source, cfg)
        except reset_watch.SourceError as exc:
            sys.exit(f"{source['url']}: {exc}")
        print(f"{source['url']}\n  format {fmt}; {len(events)} post(s); own refresh {fresh or 'not published'}")
        for event in sorted(events, key=lambda e: e.get("at") or "", reverse=True)[:10]:
            expected = f" (expected by {event['expected_by']})" if event.get("expected_by") else ""
            print(f"  {event['kind']:<9} {event.get('at')}{expected} {str(event.get('text') or '')[:70]!r}")
        return
    if not cfg["enabled"]:
        print("reset watch is off (turn on: cliproxy-usage enable reset-watch)")
    if args.action == "check":
        found = reset_watch.run_due(policy, now, force=True)
        print("checked every source" + (f"; new: {found}" if found else ""))
    state = reset_watch.load_state()
    summary = reset_watch.summarize(policy, state, controller.load_state().get("reset_landed", {}), now)
    for provider, w in summary.items():
        minutes = cfg["check_minutes"].get(provider, 0)
        print(f"\n{provider}: checked every {minutes} min" if minutes else f"\n{provider}: not watched")
        for src in w["sources"]:
            mark = (src.get("problem") or "").upper() or ("ok" if src["ok"] else "failing" if src["error"] else "waiting")
            detail = f"answered {_ago(src['ok_at'], now)}" + (f", its data from {_ago(src['fresh_at'], now)}"
                                                                if src["fresh_at"] else "")
            print(f"  {mark:<8}{src['name']:<22}{detail}{'; ' + src['error'] if src['error'] else ''}")
            if src.get("problem_text"):
                print(f"          {src['problem_text']}")
        if w["pending"]:
            print(f"  announced: {_event_line(w['pending'], now)}")
            print(f"    limits {'paused' if w['pause_limits'] else 'unchanged'} until it lands"
                  f" (at the latest {datetime.fromisoformat(w['pause_until']).astimezone(LOCAL):%a %H:%M})")
        print(f"  last reset: {_event_line(w['latest_reset'], now)}")
        if w["latest_banked"]:
            print(f"  last banked reset: {_event_line(w['latest_banked'], now)}")


def cmd_reset_priorities(args, policy):
    api = Management()
    for auth_file in api.auth_files():
        provider = auth_file.get("provider") or auth_file.get("type")
        if provider in policy["providers"] and int(auth_file.get("priority") or 0) != 0:
            api.set_priority(auth_file["name"], 0)
            print(f"{auth_file['name']}: priority 0")
    if policy["enabled"]:
        print("note: the controller is still on and will set priorities again; run `disable controller` first")


def build_parser():
    parser = argparse.ArgumentParser(prog="cliproxy-usage", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("status", help="usage, resets, priorities and options (fetches live; no writes)")
    p.add_argument("--cached", action="store_true", help="show the last timer run instead of fetching")
    p.add_argument("--json", action="store_true")
    sub.add_parser("live", help="live usage updates: refresh the page every second while set to live "
                                "(cliproxy-usage-live.service runs this)")
    p = sub.add_parser("run", help="one control cycle (the timer runs this)")
    p.add_argument("--dry-run", action="store_true", help="decide and print, write nothing")
    p.add_argument("--scheduled", action="store_true", help="fetch providers only when the saved interval is due")
    p.add_argument("--settings-only", action="store_true", help="apply saved settings immediately from cached/passive usage")
    p.add_argument("--json", action="store_true")
    p.add_argument("--quiet", action="store_true", help="one line per provider (journal)")
    for name in ("enable", "disable"):
        p = sub.add_parser(name, help=f"{name} an option: {', '.join(policy_mod.OPTIONS)}")
        p.add_argument("option", choices=list(policy_mod.OPTIONS))
    p = sub.add_parser("limit", help="account limit: `limit claude-work on 15`, `limit claude-work off`, "
                       "`limit claude-work --window weekly pace` (stop while more than 5 points over pace; `no-pace` ends it; "
                       "`points 10` allows 10), "
                       "`limit claude-work until 07:00` (spend freely, but be on weekly pace at 07:00; `until off` ends it)")
    p.add_argument("account")
    p.add_argument("setting", nargs="+")
    p.add_argument("--window", choices=policy_mod.WINDOWS, help="edit just this window; omitted edits both")
    p = sub.add_parser("set", help="change a setting, e.g. `set five-hour-headroom.min_remaining_pct 20`")
    p.add_argument("key")
    p.add_argument("value")
    sub.add_parser("policy", help="print the effective policy")
    p = sub.add_parser("override", help="reset overrides: list | add ACCOUNT WINDOW TIME [NOTE] | remove N | prune")
    p.add_argument("action", choices=["list", "add", "remove", "prune"])
    p.add_argument("rest", nargs="*")
    p = sub.add_parser("banked", help="banked resets: list | use ACCOUNT [--yes]")
    p.add_argument("action", nargs="?", default="list", choices=["list", "use"])
    p.add_argument("account", nargs="?")
    p.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    p = sub.add_parser("resets", help="reset watch: show | check (now) | test URL|NAME [PROVIDER]")
    p.add_argument("action", nargs="?", default="show", choices=["show", "check", "test"])
    p.add_argument("rest", nargs="*")
    p = sub.add_parser("enable-account", help="turn an account back on after signing in again or restoring "
                                               "its subscription, e.g. `enable-account claude-gmail`; "
                                               "checks access at once and turns it off again if still refused")
    p.add_argument("account")
    p = sub.add_parser("disable-account", help="turn an account off by hand, e.g. `disable-account claude-home`; "
                                                "it stays off until `enable-account` (limits never turn it back on)")
    p.add_argument("account")
    sub.add_parser("reset-priorities", help="set every managed account back to priority 0 (plain round-robin)")
    p = sub.add_parser("rename", help="rename an account everywhere, e.g. `rename codex-outlook codex-free`")
    p.add_argument("old")
    p.add_argument("new")
    p = sub.add_parser("only", help="use only one account of its provider: `only claude-home`, "
                       "`only claude-home until 07:00`, `only claude-home until used-up`; `only off [claude]` ends it")
    p.add_argument("account")
    p.add_argument("setting", nargs="*")
    p = sub.add_parser("mcp", help="serve the MCP endpoint for agents (loopback; CLIPROXY_MCP_HOST/PORT, default 127.0.0.1:8318)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    sub.add_parser("dashboard-init", help="add missing switches and account limits to the dashboard's plugin config")
    sub.add_parser("ha-listen", help="run Home Assistant's commands: the Undo button on agent-change notifications "
                                     "(cliproxy-usage-ha-listen.service runs this)")
    p = sub.add_parser("ha-publish", help="mirror status.json to Home Assistant over MQTT (cliproxy-usage-ha.path runs this)")
    p.add_argument("--test-event", action="store_true", help="send one test phone notification instead")
    return parser


def load_policy(command: str, warned: set | None = None) -> tuple[dict, str]:
    """Policy file overlaid with the dashboard switches (Plugins page → usage-routing)."""
    policy = policy_mod.load()
    if command not in NEEDS_KEY or command == "dashboard-init":
        return policy, "policy file"
    values = Management(timeout=policy["fetch"]["timeout_seconds"]).plugin_config(policy_mod.PLUGIN_ID)
    if values is None:
        return policy, "policy file"
    for field in policy_mod.apply_dashboard(policy, values):
        if warned is not None:
            if field in warned:
                continue                 # live mode reloads every second; say it once
            warned.add(field)
        print(f"warning: dashboard value for {field} is invalid; using the policy file", file=sys.stderr)
    return policy, "dashboard"


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "ha-publish":
        from . import home_assistant
        sys.exit(home_assistant.main(test_event=args.test_event))
    if args.command == "ha-listen":
        from . import home_assistant
        sys.exit(home_assistant.listen())
    if args.command == "mcp":
        from . import mcp_server
        mcp_server.serve(args.host, args.port)
        return
    try:
        try:
            policy, source = load_policy(args.command)
        except ManagementError as exc:
            if args.command == "run":
                # Proxy down or restarting: leave priorities as they are.
                print(f"skipped: management API unavailable ({exc})")
                return
            raise
        if args.command == "status":
            cmd_status(args, policy, source)
        elif args.command == "run":
            cmd_run(args, policy, source)
        elif args.command == "live":
            cmd_live(args, policy, source)
        elif args.command in ("enable", "disable"):
            cmd_switch(args, policy, args.command == "enable")
        elif args.command == "set":
            cmd_set(args, policy)
        elif args.command == "limit":
            cmd_limit(args, policy)
        elif args.command == "only":
            cmd_only(args, policy)
        elif args.command == "policy":
            print(json.dumps(policy, indent=2))
        elif args.command == "override":
            cmd_override(args, policy)
        elif args.command == "banked":
            cmd_banked(args, policy)
        elif args.command == "resets":
            cmd_resets(args, policy)
        elif args.command == "reset-priorities":
            cmd_reset_priorities(args, policy)
        elif args.command == "dashboard-init":
            cmd_dashboard_init(args, policy)
        elif args.command == "rename":
            cmd_rename(args, policy)
        elif args.command == "enable-account":
            cmd_enable_account(args, policy)
        elif args.command == "disable-account":
            cmd_disable_account(args, policy)
    except (ValueError, ManagementError) as exc:
        sys.exit(f"cliproxy-usage: {exc}")
