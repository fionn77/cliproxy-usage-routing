"""Mirror the Usage routing status into Home Assistant over MQTT.

`cliproxy-usage-ha.path` runs this after every status.json write. It reads
only that display file (account short names, percentages, times, reasons),
never the proxy, so a broken Home Assistant link cannot affect routing.

- Retained MQTT discovery creates one Home Assistant device per account
  (5h/week left, the lower of the two, reset times, status) and one per
  provider (available accounts, routing account, summary, next account back).
- Retained states are sent when they change, and re-sent every HEARTBEAT so
  `expire_after` turns the sensors unavailable once the controller stops.
- Transitions worth a phone notification go to EVENT_TOPIC (QoS 1, not
  retained): an account paused at its limit or used up, an account back, and
  a provider with no usable account left or usable again, and reset watch
  news (an announced, reported or banked reset; trackers down or back), and
  an account's own banked reset (new, expiring within two days unused, or
  used automatically just before it expired), and
  every settings change an agent made through the MCP endpoint
  (agent_changes.py). A Home Assistant automation forwards them to the
  Companion app.

State (~/.local/state/cliproxy-usage/home-assistant.json) keeps what was sent
and the last snapshot events are compared with; it holds no credentials.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import agent_changes, controller, status_page
from .mqtt import Client, MQTTError

STATE_PATH = controller.STATE_DIR / "home-assistant.json"
DISCOVERY = "homeassistant"
BASE = "cliproxy/usage"
EVENT_TOPIC = f"{BASE}/event"
# Home Assistant publishes {"undo": id} here when the notification's Undo is tapped.
COMMAND_TOPIC = f"{BASE}/command"
HEARTBEAT = 600          # seconds between unchanged state re-sends
IMAGE_TOPIC = f"{BASE}/cards.png"
IMAGE_REFRESH = 1800     # re-render unchanged cards so "as of" stays roughly current
EXPIRE = 3600            # sensors go unavailable after an hour without data
FAIL_AFTER = 1800        # exit non-zero once publishing has failed this long
STATUSES = ["available", "cooling", "paused", "used_up", "off"]
# Login/subscription state, separate from status so an account that is off
# because it was signed out reads differently from one switched off by hand.
ACCESS = {"refresh-revoked": "signed_out", "access-ended": "access_ended"}
ACCESS_STATES = ["ok", "signed_out", "access_ended"]
ACCESS_TEXT = {"signed_out": "signed out", "access_ended": "no access"}
# Reset watch fields (status_page.watch_view): what notifications compare and
# what the card's reset line shows. Volatile text ("checked 2 min ago") stays out.
RESET_KEYS = ("pending_key", "pending_text", "expected_by", "pause_limits", "reset_key", "reset_text",
              "banked_key", "banked_text", "down",
              "state", "label", "at", "text", "url", "effect", "expected", "warning", "problems")
WATCH_STATES = ["announced", "quiet", "degraded", "down", "off"]
PROBLEMS = {"down": "is not answering", "stale": "has stopped updating", "behind": "is falling behind"}
BLOCKED = {"paused", "used_up"}
USABLE = ("available", "cooling")
# The Usage routing page as reachable from the phone (optional): the card's
# header link and the notification tap target.
STATUS_URL = os.environ.get("CLIPROXY_STATUS_URL", "")
ORIGIN = {"name": "cliproxy-usage", **({"support_url": STATUS_URL} if STATUS_URL else {})}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def minute(iso: str | None) -> str | None:
    """Reset times jitter by fractions of a second between polls; keep sensors steady."""
    if not iso:
        return None
    at = datetime.fromisoformat(iso)
    return (at + timedelta(seconds=30)).replace(second=0, microsecond=0).isoformat()


def account_status(a: dict) -> str:
    if a["stopped"]:
        return "paused"
    if not a["enabled"]:
        return "off"
    return {"exhausted": "used_up", "cooling": "cooling"}.get(a["class"], "available")


def lowest(a: dict) -> float | None:
    known = [v for v in (a.get("five_pct"), a.get("week_pct")) if v is not None]
    return min(known) if known else None


def spent(five: float | None, week: float | None) -> bool:
    """A window is known to be used up (0% left)."""
    return any(v is not None and v <= 0 for v in (five, week))


def waiting(a: dict) -> bool | None:
    """A model() account without room for new requests: True while it is blocked
    or a window is used up (the proxy may still call it cooling), False once it is
    usable with both windows known to have room, None while usage is unknown."""
    if a["status"] in BLOCKED or spent(a["five_left"], a["week_left"]):
        return True
    if a["status"] in USABLE and a["five_left"] is not None and a["week_left"] is not None:
        return False
    return None


def back_at(a: dict, status: str) -> str | None:
    """When an account without room is expected to be usable again: a paused one
    when its limit ends, otherwise once every used-up window has reset."""
    if status == "off":
        return None
    if status == "paused" and a.get("stopped_until"):
        return a["stopped_until"]
    windows = [(a.get("five_pct"), a.get("five_reset_iso")), (a.get("week_pct"), a.get("week_reset_iso"))]
    used_up = [at for pct, at in windows if at and pct is not None and pct <= 0]
    if used_up:
        return max(used_up)
    if status in BLOCKED:
        known = [at for _, at in windows if at]
        return min(known) if known else None
    return None


def limit_line(limit) -> int | None:
    """The account's stop-below percentage for one window, when switched on."""
    return limit.get("value") if isinstance(limit, dict) and limit.get("on") else None


def spent_window(a: dict) -> str:
    if a.get("week_pct") is not None and a["week_pct"] <= 0:
        return "Weekly"
    return "5-hour"


def local_time(iso: str | None, now: datetime) -> str:
    if not iso:
        return "a window resets"
    at = datetime.fromisoformat(iso).astimezone(status_page.LOCAL)
    today = now.astimezone(status_page.LOCAL).date()
    return f"{at:%H:%M}" if at.date() == today else f"{at:%a %H:%M}"


def pct(value) -> str:
    return "?" if value is None else f"{value:.0f}%"


def model(status: dict) -> dict:
    """Per provider: account rows ready for Home Assistant, and the summary."""
    providers = {}
    for p in status.get("providers", []):
        accounts = {}
        for a in p["accounts"]:
            state = account_status(a)
            accounts[a["account"]] = {
                "status": state, "access": ACCESS.get(a.get("access") or "", "ok"), "five_left": a.get("five_pct"), "week_left": a.get("week_pct"),
                "left": lowest(a), "five_reset": minute(a.get("five_reset_iso")),
                "week_reset": minute(a.get("week_reset_iso")), "back_at": minute(back_at(a, state)),
                "routing": bool(a.get("preferred")) and state in USABLE
                           and not spent(a.get("five_pct"), a.get("week_pct")),
                "rank": a.get("rank"), "limit": a.get("limit") or "off",
                "reason": "; ".join(a.get("reasons") or []), "window": spent_window(a),
                "five_pace": (a.get("five_pace") or {}).get("label"),
                "week_pace": (a.get("week_pace") or {}).get("label"),
                # For the dashboard card: pace arrow, even-pace point and limit line.
                "five_pace_state": (a.get("five_pace") or {}).get("state"),
                "week_pace_state": (a.get("week_pace") or {}).get("state"),
                "five_even": (a.get("five_pace") or {}).get("time_left"),
                "week_even": (a.get("week_pace") or {}).get("time_left"),
                "five_limit": limit_line(a.get("five_limit")),
                "week_limit": limit_line(a.get("week_limit")),
                # Banked resets, for the reminders (not shown on the card).
                "banked": (a.get("banked") or {}).get("available", 0),
                "banked_expires": minute((a.get("banked") or {}).get("expires") or None),
                "banked_soon": _expires_soon(a.get("banked"), status.get("at")),
                "banked_auto_use": bool((a.get("banked") or {}).get("auto_use")),
                "banked_auto_result": _auto_result(a.get("banked")),
                "provider": p["name"], "account": a["account"], "position": a.get("position"),
                # Places in your 5-hour and weekly orders (None: automatic order).
                "five_place": a.get("five_place"), "week_place": a.get("week_place"),
                **({"status_url": STATUS_URL} if STATUS_URL else {}),
            }
        # Unknown usage counts as usable: a failed usage check is no outage.
        usable = [n for n, a in accounts.items() if a["status"] in USABLE and not spent(a["five_left"], a["week_left"])]
        backs = sorted((a["back_at"], n) for n, a in accounts.items() if a["back_at"])
        # Without a fresh decision (usage unknown) the proxy's first tier still routes.
        ranked = sorted((int(a["rank"]), n) for n, a in accounts.items()
                        if n in usable and str(a["rank"]).isdigit())
        routing = next((n for n, a in accounts.items() if a["routing"]), ranked[0][1] if ranked else None)
        providers[p["name"]] = {
            "accounts": accounts,
            "available": len(usable),
            "enabled": any(a["status"] != "off" for a in accounts.values()),
            "routing": routing,
            "next_back": backs[0][0] if backs else None,
            "next_back_account": backs[0][1] if backs else None,
            "summary": summary(accounts),
            "checked": status.get("usage_checked_at"),
            "reset_watch": {**{k: (p.get("reset_watch") or {}).get(k) for k in RESET_KEYS},
                            "sources": [{"name": src["name"], "state": src["state"]}
                                        for src in p["reset_watch"]["sources"]]} if p.get("reset_watch") else None,
        }
    return providers


def _expires_soon(banked: dict | None, at: str | None) -> bool:
    """An unused banked reset that expires within two days."""
    if not banked or not banked.get("available") or not banked.get("expires") or not at:
        return False
    return datetime.fromisoformat(banked["expires"]) - datetime.fromisoformat(at) <= timedelta(days=2)


def _auto_result(banked: dict | None) -> dict | None:
    """The outcome of an automatic use just before expiry, while the page shows it."""
    if not banked or not banked.get("auto") or not banked.get("result"):
        return None
    return {"spent": bool(banked.get("spent")), "text": banked["result"]}


def summary(accounts: dict) -> str:
    """'work 72% · gmail 100%' (the lower of 5h/week left); short for widgets."""
    parts = []
    for name, a in accounts.items():
        short = name.split("-", 1)[-1]
        if a.get("access", "ok") != "ok":
            parts.append(f"{short} {ACCESS_TEXT[a['access']]}")
        elif a["status"] in BLOCKED:
            parts.append(f"{short} {'paused' if a['status'] == 'paused' else 'used up'}")
        elif a["status"] == "off":
            parts.append(f"{short} off")
        else:
            parts.append(f"{short} {pct(a['left'])}")
    return " · ".join(parts)


def _sensor(device: dict, uid: str, name: str, topic: str, template: str, **extra) -> dict:
    return {"name": name, "unique_id": uid, "state_topic": topic, "value_template": template,
            "expire_after": EXPIRE, "device": device, "origin": ORIGIN, **extra}


def discovery(providers: dict) -> dict:
    """Discovery topic -> config for every entity."""
    out = {}
    for provider, p in providers.items():
        pid = f"cliproxy_{slug(provider)}"
        topic = f"{BASE}/provider/{slug(provider)}"
        device = {"identifiers": [pid], "name": f"CLIProxy {provider.capitalize()}",
                  "manufacturer": "CLIProxyAPI", "model": "Provider"}
        for key, name, template, extra in (
            ("available", "Available accounts", "{{ value_json.available }}",
             {"state_class": "measurement", "icon": "mdi:account-check"}),
            ("routing", "Routing to", "{{ value_json.routing or 'none' }}", {"icon": "mdi:swap-horizontal"}),
            ("summary", "Summary", "{{ value_json.summary }}", {"icon": "mdi:gauge"}),
            ("next_back", "Next account back", "{{ value_json.next_back }}",
             {"device_class": "timestamp", "json_attributes_topic": topic,
              "json_attributes_template": "{{ {'account': value_json.next_back_account} | tojson }}"}),
            ("checked", "Usage checked", "{{ value_json.checked }}",
             {"device_class": "timestamp", "entity_category": "diagnostic"}),
            # announced | quiet | down | off; attributes feed the card's reset line.
            ("reset_watch", "Reset watch", "{{ value_json.reset_watch.state if value_json.reset_watch else 'off' }}",
             {"device_class": "enum", "options": WATCH_STATES, "icon": "mdi:restore-alert",
              "json_attributes_topic": topic,
              "json_attributes_template": "{{ (value_json.reset_watch or {}) | tojson }}"}),
        ):
            out[f"{DISCOVERY}/sensor/{pid}/{key}/config"] = _sensor(device, f"{pid}_{key}", name, topic, template, **extra)
        for account in p["accounts"]:
            aid = f"cliproxy_{slug(account)}"
            topic = f"{BASE}/account/{slug(account)}"
            device = {"identifiers": [aid], "name": f"CLIProxy {account}", "manufacturer": "CLIProxyAPI",
                      "model": f"{provider.capitalize()} account", "via_device": pid}
            percent = {"unit_of_measurement": "%", "state_class": "measurement", "suggested_display_precision": 0}
            for key, name, template, extra in (
                ("five_left", "5h left", "{{ value_json.five_left }}", {**percent, "icon": "mdi:timer-sand"}),
                ("week_left", "Week left", "{{ value_json.week_left }}", {**percent, "icon": "mdi:calendar-week"}),
                ("left", "Left", "{{ value_json.left }}", {**percent, "icon": "mdi:gauge"}),
                ("five_reset", "5h reset", "{{ value_json.five_reset }}", {"device_class": "timestamp"}),
                ("week_reset", "Week reset", "{{ value_json.week_reset }}", {"device_class": "timestamp"}),
                ("status", "Status", "{{ value_json.status }}",
                 {"device_class": "enum", "options": STATUSES, "icon": "mdi:list-status",
                  "json_attributes_topic": topic,
                  # Every field, so the dashboard card needs only this entity per account.
                  "json_attributes_template": "{{ value_json | tojson }}"}),
                ("access", "Access", "{{ value_json.access }}",
                 {"device_class": "enum", "options": ACCESS_STATES, "icon": "mdi:account-key"}),
            ):
                out[f"{DISCOVERY}/sensor/{aid}/{key}/config"] = _sensor(device, f"{aid}_{key}", name, topic, template, **extra)
    return out


# The widget image's fonts (Debian and Ubuntu: fonts-dejavu-core).
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def can_draw() -> bool:
    """Whether the optional widget image can be drawn: Pillow and its fonts are there."""
    return importlib.util.find_spec("PIL") is not None and FONT.is_file() and BOLD.is_file()


def image_discovery() -> dict:
    """`image.cliproxy_usage_cards`: the cards as a PNG for the Android Picture widget."""
    if not can_draw():
        return {}
    return {f"{DISCOVERY}/image/cliproxy_usage/cards/config": {
        "name": "Cards", "unique_id": "cliproxy_usage_cards", "image_topic": IMAGE_TOPIC,
        "content_type": "image/png", "origin": ORIGIN,
        "device": {"identifiers": ["cliproxy_usage"], "name": "CLIProxy usage", "manufacturer": "CLIProxyAPI",
                   "model": "Usage routing"}}}


def image_due(providers: dict, state: dict, now: datetime) -> tuple[str, bool]:
    """(content digest, whether to render and send the widget image)."""
    content = digest({k: {f: v for f, v in p.items() if f != "checked"} for k, p in providers.items()})
    old = state.get("image", {})
    stale = now.timestamp() - old.get("at", 0) >= IMAGE_REFRESH
    return content, old.get("digest") != content or stale


def states(providers: dict) -> dict:
    out = {}
    for provider, p in providers.items():
        out[f"{BASE}/provider/{slug(provider)}"] = {k: v for k, v in p.items() if k != "accounts"}
        for account, a in p["accounts"].items():
            out[f"{BASE}/account/{slug(account)}"] = a
    return out


def _event(kind: str, title: str, message: str, tag: str, high: bool = False, **extra) -> dict:
    return {"kind": kind, "title": title, "message": message, "tag": tag,
            "importance": "high" if high else "default",
            "channel": "CLIProxy alerts" if high else "CLIProxy usage", **extra}


def reset_events(provider: str, now: datetime, new: dict | None, old: dict | None) -> list[dict]:
    """Reset watch news: an announcement, a reset, a banked reset, sources down or back."""
    new, old, out = new or {}, old or {}, []
    label, tag = provider.capitalize(), f"cliproxy-reset-{slug(provider)}"
    if new.get("pending_key") and new["pending_key"] != old.get("pending_key"):
        expected = f" Expected by {local_time(new['expected_by'], now)}." if new.get("expected_by") else ""
        effect = " Account limits are paused until it lands." if new.get("pause_limits") else ""
        out.append(_event("reset_announced", f"{label} reset announced", f"“{new['pending_text']}”.{expected}{effect}",
                          tag, high=True, provider=provider))
    if new.get("reset_key") and new["reset_key"] != old.get("reset_key"):
        out.append(_event("reset_reported", f"{label} usage reset", f"“{new['reset_text']}”", tag, provider=provider))
    if new.get("banked_key") and new["banked_key"] != old.get("banked_key"):
        out.append(_event("reset_banked", f"{label} banked reset available", f"“{new['banked_text']}” Nothing "
                          "changes until you apply it in the provider's usage settings; apply it when you want it.",
                          tag, provider=provider))
    if new:
        was = {p["name"]: p["problem"] for p in old.get("problems") or []}
        now_ = {p["name"]: p for p in new.get("problems") or []}
        for name, p in now_.items():
            if was.get(name) != p["problem"]:
                out.append(_event("reset_source_problem", f"Reset watch: {name} {PROBLEMS.get(p['problem'], 'has a problem')}",
                                  f"{p['text']}. Replace it under Plugins → usage-routing if it does not recover.",
                                  f"{tag}-{slug(name)}", provider=provider))
        for name in was:
            if name not in now_:
                out.append(_event("reset_source_ok", f"Reset watch: {name} working again", "It answers and is up to date.",
                                  f"{tag}-{slug(name)}", provider=provider))
    if new.get("down") and not old.get("down"):
        out.append(_event("reset_watch_down", f"{label} reset watch: no source answering",
                          "No tracker has answered for over an hour; see the Usage routing page.", tag,
                          provider=provider))
    elif old.get("down") and new and not new.get("down"):
        out.append(_event("reset_watch_up", f"{label} reset watch working again", "A tracker answers again.", tag,
                          provider=provider))
    return out


def banked_auto_events(provider: str, name: str, a: dict, was: dict) -> list[dict]:
    """An expiring banked reset was used automatically, or could not be."""
    auto = a.get("banked_auto_result")
    if not auto or auto == was.get("banked_auto_result"):
        return []
    tag = f"cliproxy-banked-{slug(name)}"
    if auto["spent"]:
        return [_event("banked_auto_used", f"{name}: banked reset used", auto["text"], tag,
                       provider=provider, account=name)]
    return [_event("banked_auto_failed", f"{name}: expiring banked reset not used", auto["text"], tag, high=True,
                   provider=provider, account=name)]


def banked_events(provider: str, name: str, a: dict, was: dict, now: datetime) -> list[dict]:
    """An account got a banked reset, or one expires within two days unused."""
    tag, where = f"cliproxy-banked-{slug(name)}", "Use it on the Usage routing page when the account is at its limit."
    if a.get("banked_auto_use"):
        where += (" Otherwise it is used automatically: when the account runs out and probably won't again "
                  "before the reset expires, or one minute before it expires.")
    expires = f", expires {local_time(a['banked_expires'], now)}" if a.get("banked_expires") else ""
    if a.get("banked", 0) > was.get("banked", 0):
        return [_event("banked_available", f"{name}: banked reset available",
                       f"{a['banked']} banked reset{'s' if a['banked'] > 1 else ''}{expires}. {where}", tag,
                       provider=provider, account=name)]
    if a.get("banked_soon") and not was.get("banked_soon"):
        return [_event("banked_expiring", f"{name}: banked reset expires soon",
                       f"Unused{expires}. {where}", tag, high=True, provider=provider, account=name)]
    return []


def carry_waiting(before: dict, after: dict) -> None:
    """Record each account's `waiting` on `after`; while usage is unknown it keeps
    the previous snapshot's answer, so a failed usage check sends nothing."""
    for provider, p in after.items():
        old = (before.get(provider) or {}).get("accounts", {})
        for name, a in p["accounts"].items():
            was, now_waiting = old.get(name), waiting(a)
            if now_waiting is None:
                now_waiting = bool(was) and was.get("waiting", waiting(was) or False)
            a["waiting"] = now_waiting


def events(before: dict, after: dict, now: datetime) -> list[dict]:
    """Notifications for transitions between two snapshots (model() output).

    An account is back only once both of its windows have room: a reset 5-hour
    window does not help while the week is used up."""
    carry_waiting(before, after)
    out = []
    for provider, p in after.items():
        old = before.get(provider)
        if old is None:
            continue
        out += reset_events(provider, now, p.get("reset_watch"), old.get("reset_watch"))
        # Before the provider checks: the reset may be what brings a provider back.
        for name, a in p["accounts"].items():
            if name in old["accounts"]:
                out += banked_auto_events(provider, name, a, old["accounts"][name])
        label = provider.capitalize()
        if p["enabled"] and old["available"] and not p["available"]:
            back = local_time(p["next_back"], now)
            who = f" ({p['next_back_account']})" if p["next_back_account"] else ""
            out.append(_event("provider_down", f"{label}: no account available",
                              f"Requests stop until {back}{who}.", f"cliproxy-{slug(provider)}",
                              high=True, provider=provider))
            continue
        if p["available"] and not old["available"] and old["enabled"]:
            a = p["accounts"].get(p["routing"], {})
            out.append(_event("provider_up", f"{label} available again",
                              f"Routing to {p['routing']}: {pct(a.get('left'))} left.",
                              f"cliproxy-{slug(provider)}", high=True, provider=provider))
            continue
        for name, a in p["accounts"].items():
            was = old["accounts"].get(name)
            if was is None:
                continue
            out += banked_events(provider, name, a, was, now)
            was_waiting = was.get("waiting", waiting(was) or False)
            tag = f"cliproxy-{slug(name)}"
            back = local_time(a["back_at"], now)
            if a["status"] == "paused" and was["status"] != "paused":
                detail = a["reason"].removeprefix("limit: ") or "limit reached"
                out.append(_event("account_paused", f"{name} paused at its limit",
                                  f"{detail}. Back {back}.", tag, provider=provider, account=name))
            elif a["status"] == "used_up" and was["status"] != "used_up" and not was_waiting:
                out.append(_event("account_used_up", f"{name} used up",
                                  f"{a['window']} allowance used up. Resets {back}.", tag,
                                  provider=provider, account=name))
            elif was_waiting and not a["waiting"]:
                out.append(_event("account_back", f"{name} available again",
                                  f"5h {pct(a['five_left'])} left, week {pct(a['week_left'])} left.", tag,
                                  provider=provider, account=name))
    return out


def agent_events(items: list[dict]) -> list[dict]:
    """One notification per change an agent made, with the user's words it quoted."""
    out = []
    for item in items:
        words = f" You said: “{item['words']}”." if item.get("words") else ""
        stamp = re.sub(r"[^0-9]", "", item.get("at", ""))[:14]
        undo = item.get("undo_id", "")
        hint = " Tap Undo to put it back." if undo else " To undo: the Usage routing page."
        out.append(_event("agent_change", "Agent changed usage settings", f"{item.get('text', '')}{words}{hint}",
                          f"cliproxy-agent-{undo or stamp}", **({"undo_id": undo} if undo else {})))
    return out


def digest(payload) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def plan(status: dict, state: dict, now: datetime) -> tuple[list, list, dict]:
    """(retained messages, events, snapshot) still to send for this status."""
    providers = model(status)
    before = state.get("snapshot")
    carry_waiting(before or {}, providers)
    wanted = {**discovery(providers), **image_discovery(), **states(providers)}
    sent = state.get("sent", {})
    stamp = now.timestamp()
    messages = []
    for topic, payload in wanted.items():
        old = sent.get(topic)
        stale = topic.startswith(BASE) and (not old or stamp - old["at"] >= HEARTBEAT)
        if not old or old["digest"] != digest(payload) or stale:
            messages.append((topic, payload))
    # Entities of a removed account: an empty retained message deletes them.
    messages += [(topic, None) for topic in sent if topic not in wanted]
    return messages, (events(before, providers, now) if before is not None else []), providers


def run(status: dict, state: dict, now: datetime, client: Client | None, credentials: tuple,
        agent: list | None = None) -> dict:
    """Send what plan() asks for, plus agent changes; returns the new state. Raises MQTTError/OSError."""
    messages, notes, snapshot = plan(status, state, now)
    notes = notes + agent_events(agent or [])
    image_digest, image_wanted = image_due(snapshot, state, now)
    png = None
    if image_wanted and can_draw():
        from . import widget_image  # Pillow only when an image is due
        png = widget_image.render(snapshot, now)
    if messages or notes or png:
        client.connect("cliproxy-usage", *credentials)
        try:
            # Discovery first, so Home Assistant subscribes before the states land.
            for topic, payload in sorted(messages, key=lambda m: not m[0].startswith(DISCOVERY)):
                client.publish(topic, "" if payload is None else json.dumps(payload), retain=True)
            if png:
                client.publish(IMAGE_TOPIC, png, retain=True)
            for note in notes:
                client.publish(EVENT_TOPIC, json.dumps(note), qos=1)
        finally:
            client.close()
    sent = dict(state.get("sent", {}))
    for topic, payload in messages:
        if payload is None:
            sent.pop(topic, None)
        else:
            sent[topic] = {"digest": digest(payload), "at": now.timestamp()}
    image = {"digest": image_digest, "at": now.timestamp()} if png else state.get("image", {})
    return {"sent": sent, "snapshot": snapshot, "image": image, "ok_at": now.isoformat(), "notified": len(notes)}


def handle_command(payload: bytes, policy_loader, api_factory) -> dict | None:
    """A command from Home Assistant -> the notification to send back (None: ignored)."""
    from . import settings
    try:
        key = str(json.loads(payload)["undo"])
    except (ValueError, KeyError, TypeError):
        return None
    tag = f"cliproxy-agent-{key}"                 # replaces the change's own notification
    item = agent_changes.pop_undo(key)
    if item is None:
        return _event("agent_undo", "Undo not possible", "That change is older than "
                      f"{agent_changes.UNDO_HOURS} hours or was already undone.", tag)
    try:
        done, text = settings.undo(policy_loader(), item, api_factory())
    except Exception as exc:                      # Management API down and the like
        done, text = False, f"Not undone: {type(exc).__name__}: {exc}"
    return _event("agent_undo", "Agent change undone" if done else "Undo not possible", text, tag)


def listen() -> int:
    """Run Home Assistant's commands (the Undo button) until the connection ends."""
    host = os.environ.get("CLIPROXY_MQTT_HOST")
    password = os.environ.get("CLIPROXY_MQTT_PASSWORD")
    if not host or not password:
        print("CLIPROXY_MQTT_HOST and CLIPROXY_MQTT_PASSWORD are needed (see docs/REFERENCE.md, Home Assistant)",
              file=sys.stderr)
        return 2
    port = int(os.environ.get("CLIPROXY_MQTT_PORT", "1883"))
    credentials = (os.environ.get("CLIPROXY_MQTT_USER", "cliproxy-usage"), password)
    from .cli import load_policy
    from .mgmt import Management
    client = Client(host, port)
    client.connect("cliproxy-usage-commands", *credentials)
    client.subscribe(COMMAND_TOPIC)
    print(f"listening on {COMMAND_TOPIC}", flush=True)
    try:
        for _topic, payload in client.messages():
            note = handle_command(payload, lambda: load_policy("limit")[0], Management)
            if note is None:
                continue
            print(f"{note['title']}: {note['message'][:120]}", flush=True)
            sender = Client(host, port)
            sender.connect("cliproxy-usage-undo", *credentials)
            try:
                sender.publish(EVENT_TOPIC, json.dumps(note), qos=1)
            finally:
                sender.close()
    except (MQTTError, OSError) as exc:
        print(f"connection ended: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


def main(test_event: bool = False) -> int:
    host = os.environ.get("CLIPROXY_MQTT_HOST")
    if not host:
        print("CLIPROXY_MQTT_HOST is not set (the Home Assistant MQTT broker; see docs/REFERENCE.md)", file=sys.stderr)
        return 2
    client = Client(host, int(os.environ.get("CLIPROXY_MQTT_PORT", "1883")))
    credentials = (os.environ.get("CLIPROXY_MQTT_USER", "cliproxy-usage"), os.environ.get("CLIPROXY_MQTT_PASSWORD"))
    if not credentials[1]:
        print("CLIPROXY_MQTT_PASSWORD is not set (see docs/REFERENCE.md, Home Assistant)", file=sys.stderr)
        return 2
    now = controller.now_utc()
    if test_event:
        client.connect("cliproxy-usage", *credentials)
        try:
            client.publish(EVENT_TOPIC, json.dumps(_event(
                "test", "CLIProxy test notification", "Usage notifications reach this phone.", "cliproxy-test")), qos=1)
        finally:
            client.close()
        print("test notification sent")
        return 0
    try:
        status = json.loads(status_page.STATUS_PATH.read_text())
    except (FileNotFoundError, ValueError) as exc:
        print(f"no usable status file: {exc}", file=sys.stderr)
        return 0
    state = controller.load_state(STATE_PATH)
    agent = agent_changes.take()
    try:
        new = run(status, state, now, client, credentials, agent)
    except (MQTTError, OSError) as exc:
        failing = state.get("failing_since") or now.isoformat()
        controller.save_state({**state, "failing_since": failing, "error": str(exc)}, STATE_PATH)
        down = (now - datetime.fromisoformat(failing)).total_seconds()
        print(f"Home Assistant publish failed for {down / 60:.0f} min: {exc}", file=sys.stderr)
        return 1 if down >= FAIL_AFTER else 0
    agent_changes.sent()
    controller.save_state(new, STATE_PATH)
    if new["notified"]:
        print(f"sent {new['notified']} notification(s)")
    return 0
