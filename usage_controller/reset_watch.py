"""Watch public trackers for early usage-limit resets.

Providers sometimes reset every subscriber's usage early and say so on X
(Codex: its lead, @thsottiaux; Claude: @ClaudeDevs and team members). Reading
X needs the paid API, so this reads free community trackers that follow those
accounts and publish what they find as JSON or feeds. Each provider has a
list of sources (rules.reset_watch.sources, first is the main one); every
source is checked at the provider's interval, their posts are merged into one
event list, and each source's health is kept.

A source is data, not code: a catalog name (CATALOG, or your own entries in
rules.reset_watch.catalog) or any URL. A catalog entry names a URL and a
format; a format (FORMATS, or rules.reset_watch.formats) says where events
sit in the response and which kind each is: `reset` (happened), `announced`
(coming, maybe with an expected time) or `banked` (a reset to apply
yourself). Announcements without an expected time get one from their text,
read in the announcer's time zone (announcer_timezone, San Francisco). A URL without a known format is matched to one by the shape of its
response; RSS, Atom and JSON Feed are read with keyword rules (FEED_RULES).

What the controller does with it (summarize(), controller.cycle):
- Only resets that apply by themselves act. A banked reset (one you apply
  yourself, when you choose) is only reported: it never pauses limits.
- A pending announcement can pause the provider's account limits
  (spend_reserve), so allowance that the reset would wipe is used first. It
  ends when the reset lands (the provider's own usage drops early, see
  landed()), a tracker reports the reset, the expected time passes, or after
  announcement_hours.
- A newly reported reset triggers an immediate live usage check.
- Home Assistant notifies on new announcements, resets, banked resets and
  when every source of a provider stops answering.

State: reset-watch.json next to the controller state (events, source health,
next check times). It holds only public posts and timestamps.
"""
from __future__ import annotations

import email.utils
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

STATE_DIR = Path(os.environ.get("CLIPROXY_USAGE_STATE", Path.home() / ".local/state/cliproxy-usage"))
STATE_PATH = STATE_DIR / "reset-watch.json"
USER_AGENT = "cliproxy-usage-routing reset watch (+https://github.com/fionn77/cliproxy-usage-routing)"
MAX_BYTES = 2_000_000
KINDS = ("reset", "announced", "banked")
KEEP_DAYS = 120
# A source is reported down after failing this long; one that has never
# answered counts from its first attempt.
DOWN_AFTER = timedelta(hours=1)
# A source is behind when another one has reported a reset this long ago that
# it lacks (nothing of its own within BEHIND_MATCH of it): still answering, but
# no longer kept up to date.
BEHIND_AFTER = timedelta(hours=24)
BEHIND_MATCH = timedelta(hours=6)
# An announcement whose expected time has passed stays pending this much longer.
EXPECTED_GRACE = timedelta(hours=2)
# A drop in a provider's own usage this long before an announcement still counts as its landing.
LANDED_SLACK = timedelta(minutes=10)
# Readings must drop by this many points before the window's own reset for a landing.
LANDED_DROP = 5

# Response formats. `detect`: paths that must exist (null is fine) for a URL
# without a declared format to match. `fresh`: when the source last refreshed
# its own data. `fields`: event fields, "a|b" for the first non-empty path,
# "x[]" iterates a list, "x[0]" indexes one. `items`: where events sit; the
# first rule that matches an object decides its kind; a rule's `when` compares
# fields with a value or a list of allowed values.
FORMATS = {
    # codex-reset.com: Tibo's timeline (classified posts) plus a curated event log.
    "codex-reset": {
        "detect": ["events", "tweets", "fetched_at"],
        "fresh": "fetched_at",
        "fields": {"id": "id", "at": "announced_at|at", "text": "summary|text", "url": "url", "scope": "scope"},
        "items": [
            {"path": "events[]", "when": {"type": "reset", "preview": True}, "kind": "announced",
             "fields": {"expected_by": "official_window.target_at|official_window.end_at"}},
            {"path": "events[]", "when": {"type": "reset"}, "kind": "reset"},
            {"path": "events[]", "when": {"type": "credits"}, "kind": "banked"},
            {"path": "tweets[]", "when": {"kind": "signal"}, "kind": "announced"},
        ],
    },
    # codex-resets.com and claude-reset.com share this API (/api/v1/status).
    "resets-api": {
        "detect": ["data.latest_reset", "meta.api_version"],
        "fresh": "meta.generated_at",
        "fields": {"id": "id", "at": "announced_at", "text": "text", "url": "source.url", "scope": "scope"},
        "items": [
            {"path": "data.scheduled_reset", "when": {"reset_type": "banked"}, "kind": "banked"},
            {"path": "data.scheduled_reset", "kind": "announced", "fields": {"expected_by": "scheduled_for"}},
            {"path": "data.latest_reset", "when": {"reset_type": "banked"}, "kind": "banked"},
            {"path": "data.latest_reset", "kind": "reset"},
        ],
    },
    # clauderesets.com /api/v1/status: curated, with announced resets and plans.
    "clauderesets": {
        "detect": ["data.announced_reset", "data.reset_offers"],
        "fresh": "meta.generated_at",
        "fields": {"id": "id", "at": "announced_at|first_published_at", "text": "title", "url": "sources[0].url|url",
                   "scope": "audience.statement", "expected_by": "effective_at"},
        "items": [
            {"path": "data.announced_reset", "when": {"kind": "credit"}, "kind": "banked"},
            {"path": "data.announced_reset", "when": {"event_status": "announced"}, "kind": "announced"},
            {"path": "data.latest_reset", "when": {"event_status": "confirmed", "kind": "usage_reset"}, "kind": "reset"},
            {"path": "data.reset_offers[]", "when": {"event_status": "confirmed"}, "kind": "banked"},
        ],
    },
    # limitreset.net /api/v1/<product>/events.
    "limitreset": {
        "detect": ["productId", "events"],
        "fields": {"id": "sourceId|id", "at": "announcedAt", "text": "text|title", "url": "sourceUrl",
                   "expected_by": "metadata.scheduledFor"},
        "items": [
            {"path": "events[]", "when": {"metadata.resetType": "banked"}, "kind": "banked"},
            {"path": "events[]", "when": {"kind": "upcoming"}, "kind": "announced"},
            {"path": "events[]", "when": {"kind": "reset"}, "kind": "reset"},
            {"path": "events[]", "when": {"kind": "banked"}, "kind": "banked"},
        ],
    },
}

# Built-in sources. `provider` "*" fills {provider} in the URL.
CATALOG = {
    # stale_minutes: the source's own refresh time (format "fresh") may lag this
    # long before it counts as stale; only for sources that refresh on their own.
    "codex-reset.com": {"provider": "codex", "url": "https://codex-reset.com/api/feed", "format": "codex-reset",
                        "stale_minutes": 60},
    "codex-resets.com": {"provider": "codex", "url": "https://codex-resets.com/api/v1/status", "format": "resets-api"},
    "clauderesets.com": {"provider": "claude", "url": "https://clauderesets.com/api/v1/status", "format": "clauderesets"},
    "claude-reset.com": {"provider": "claude", "url": "https://claude-reset.com/api/v1/status", "format": "resets-api"},
    "limitreset.net": {"provider": "*", "url": "https://limitreset.net/api/v1/{provider}/events", "format": "limitreset"},
    "agentresets.com": {"provider": "*", "url": "https://agentresets.com/{provider}/feed.xml", "format": "feed"},
}

# Kinds for feed items, first match on title and text wins; anything else is ignored.
FEED_RULES = [
    ("banked", r"\bbank(ed)?\b|\bsave\w* (it )?for later\b"),
    ("announced", r"\b(announc\w*|upcoming|scheduled|landing|coming|later today|tomorrow|will (be )?reset"
                  r"|within (the )?(next )?(\d+|an?|a few) ?(min\w*|hours?)|by (eod|end of day))\b"),
    ("reset", r"\b(resets?|refresh(ed)?)\b"),
]


class SourceError(Exception):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            at = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


# --- paths --------------------------------------------------------------

_STEP = re.compile(r"^([^\[\]]*)(?:\[(\d*)\])?$")


def values(obj, path: str) -> list:
    """Every value at a path: "a.b[].c" iterates b, "a.b[0]" indexes it."""
    current = [obj]
    for step in path.split("."):
        match = _STEP.match(step)
        if not match:
            return []
        key, index = match.groups()
        found = []
        for item in current:
            item = item.get(key) if key and isinstance(item, dict) else (item if not key else None)
            if index is None:
                found.append(item)
            elif isinstance(item, list):
                found.extend(item if index == "" else item[int(index):int(index) + 1])
        current = found
    return [v for v in current if v is not None]


def first(obj, paths: str):
    """First non-empty value of "a|b"."""
    for path in paths.split("|"):
        for value in values(obj, path.strip()):
            if value not in ("", [], {}):
                return value
    return None


def has(obj, path: str) -> bool:
    """The path's last key exists (a null value counts)."""
    parent, _, leaf = path.rpartition(".")
    holders = values(obj, parent) if parent else [obj]
    return any(isinstance(h, dict) and leaf in h for h in holders)


def _matches(obj: dict, when: dict) -> bool:
    for path, wanted in (when or {}).items():
        got = first(obj, path)
        if got != wanted and not (isinstance(wanted, list) and got in wanted):
            return False
    return True


# --- sources ------------------------------------------------------------

def formats(cfg: dict) -> dict:
    return {**FORMATS, **(cfg.get("formats") or {})}


def catalog(cfg: dict) -> dict:
    return {**CATALOG, **(cfg.get("catalog") or {})}


def split_sources(value) -> list[str]:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def resolve(cfg: dict, provider: str, spec: str) -> dict:
    """A source spec (catalog name or URL) -> {name, url, format, filter}."""
    entry = catalog(cfg).get(spec)
    if entry is None:
        if not re.match(r"^https?://", spec):
            return {"name": spec, "error": "unknown source: not in the catalog and not a URL"}
        entry = next((e for e in catalog(cfg).values()
                      if e["url"].replace("{provider}", provider) == spec), {"url": spec})
        name = re.sub(r"^https?://(www\.)?", "", spec).split("/")[0]
    else:
        name = spec
        if entry.get("provider") not in (provider, "*", None):
            return {"name": spec, "error": f"{spec} tracks {entry['provider']}, not {provider}"}
    return {"name": name, "url": entry["url"].replace("{provider}", provider),
            "format": entry.get("format"), "filter": entry.get("filter"), "stale_minutes": entry.get("stale_minutes")}


def sources_for(cfg: dict, provider: str) -> list[dict]:
    out, names = [], set()
    for spec in split_sources((cfg.get("sources") or {}).get(provider)):
        source = resolve(cfg, provider, spec)
        while source["name"] in names:      # two URLs on one host
            source["name"] += "'"
        names.add(source["name"])
        out.append(source)
    return out


def fetch(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json, application/feed+json, application/atom+xml, application/rss+xml, */*;q=0.5"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise SourceError(f"HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise SourceError(f"unreachable ({reason})") from None
    if len(body) > MAX_BYTES:
        raise SourceError("response too large")
    return body


def detect(data, cfg: dict) -> str | None:
    """The format whose detect paths a JSON response has; "feed" for JSON Feed."""
    if isinstance(data, dict) and "jsonfeed" in str(data.get("version", "")):
        return "feed"
    for name, spec in formats(cfg).items():
        if spec.get("detect") and all(has(data, p) for p in spec["detect"]):
            return name
    return None


def parse(body: bytes, source: dict, cfg: dict) -> tuple[list[dict], str | None, str]:
    """(events, the source's own refresh time, format used) from a response."""
    text = body.decode("utf-8", errors="replace").lstrip("﻿ \t\r\n")
    if text.startswith("<"):
        return [settle(e, cfg) for e in parse_feed_xml(text, source)], None, "feed"
    try:
        data = json.loads(text)
    except ValueError:
        raise SourceError("not JSON, RSS or Atom") from None
    name = source.get("format") or detect(data, cfg)
    if name == "feed":
        return [settle(e, cfg) for e in parse_json_feed(data, source)], None, "feed"
    spec = formats(cfg).get(name)
    if not spec:
        raise SourceError("unrecognised JSON: add a format for it (rules.reset_watch.formats)")
    events, claimed = [], set()
    for rule in spec["items"]:
        for obj in values(data, rule["path"]):
            if not isinstance(obj, dict) or id(obj) in claimed or not _matches(obj, rule.get("when")):
                continue
            claimed.add(id(obj))
            fields = {**spec.get("fields", {}), **rule.get("fields", {})}
            event = {key: first(obj, path) for key, path in fields.items()}
            event["kind"] = rule["kind"]
            events.append(event)
    fresh = first(data, spec["fresh"]) if spec.get("fresh") else None
    return [settle(e, cfg) for e in events], fresh if isinstance(fresh, str) else None, name


def settle(event: dict, cfg: dict) -> dict:
    """An announcement that is really a banked reset becomes `banked` (it waits
    for you to apply it); one without an expected time gets it from its text."""
    if event.get("kind") == "announced":
        text = str(event.get("text") or "")
        if feed_kind(text, FEED_RULES[:1]):
            event["kind"] = "banked"
        elif not event.get("expected_by"):
            at = parse_time(event.get("at"))
            expected = expected_from_text(text, at, announcer_zone(cfg)) if at else None
            if expected:
                event["expected_by"] = expected.isoformat()
    return event


def announcer_zone(cfg: dict) -> ZoneInfo:
    try:
        return ZoneInfo(cfg.get("announcer_timezone") or "America/Los_Angeles")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/Los_Angeles")


_WITHIN = re.compile(r"\bwithin (?:the )?(?:next )?(?:(an?|one|a few|few|\d+(?:\.\d+)?) ?)?(min\w*|hours?|hrs?)\b", re.I)
_DAY_END = re.compile(r"\b(today|tonight|eod|end of (?:the )?day|this (?:afternoon|evening))\b", re.I)
# A clock time: "10am", "10:30 pm", "17:00", "noon", with an optional zone ("before 10am PST").
_CLOCK = re.compile(r"\b(?:(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b\.?|(\d{1,2}):(\d{2})\b|(noon|midday))"
                    r"(?:\s*\(?\s*(p[sd]?t|pacific|e[sd]?t|eastern|utc|gmt)\b)?", re.I)
_CLOCK_ZONES = {"pacific": "America/Los_Angeles", "eastern": "America/New_York", "utc": "UTC", "gmt": "UTC"}


def _clock_zone(name: str | None, default: ZoneInfo) -> ZoneInfo:
    """"PST" in October still means Pacific time (PDT): zones, not offsets."""
    name = (name or "").lower()
    if name.startswith("p"):
        name = "pacific"
    elif name.startswith("e"):
        name = "eastern"
    return ZoneInfo(_CLOCK_ZONES[name]) if name in _CLOCK_ZONES else default


def expected_from_text(text: str, at: datetime, zone: ZoneInfo) -> datetime | None:
    """When an announcement says it lands, read in the announcer's time zone
    (OpenAI and Anthropic post from San Francisco): "within the hour" -> at + 1h,
    "tomorrow before 10am PST" -> 10:00 Pacific the next day, "today"/"by EOD
    PST" -> end of that day there, "tomorrow" -> end of the next."""
    match = _WITHIN.search(text)
    if match:
        word = (match.group(1) or "a").lower()          # "within the hour"
        count = {"a": 1, "an": 1, "one": 1, "a few": 3, "few": 3}.get(word)
        count = count if count is not None else float(word)
        unit = timedelta(minutes=1) if match.group(2).lower().startswith("min") else timedelta(hours=1)
        return at + count * unit
    tomorrow = bool(re.search(r"\btomorrow\b", text, re.I))
    clock = _CLOCK.search(text)
    if clock:
        hour, minute, half, hour24, minute24, noon, named = clock.groups()
        if noon:
            hour, minute = 12, 0
        elif half:
            hour, minute = int(hour) % 12 + (12 if half.lower() == "p" else 0), int(minute or 0)
        else:
            hour, minute = int(hour24), int(minute24)
        if hour < 24 and minute < 60:
            there = _clock_zone(named, zone)
            day = at.astimezone(there).date() + timedelta(days=1 if tomorrow else 0)
            landing = datetime.combine(day, datetime.min.time(), tzinfo=there).replace(hour=hour, minute=minute)
            if landing <= at and not tomorrow:
                landing += timedelta(days=1)            # "at 9am" posted in the evening
            return landing.astimezone(timezone.utc)
    local = at.astimezone(zone)
    if tomorrow:
        local += timedelta(days=1)
    elif not _DAY_END.search(text):
        return None
    end = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    return end.astimezone(timezone.utc)


def feed_kind(text: str, rules=None) -> str | None:
    for kind, pattern in rules or FEED_RULES:
        if re.search(pattern, text, re.I):
            return kind
    return None


def _feed_event(source: dict, title, text, url, at, ident) -> dict | None:
    body = " ".join(x for x in (title, text) if x)
    if source.get("filter") and not re.search(source["filter"], body, re.I):
        return None
    # The title decides; descriptions often retell a past reset as "announced that ...".
    kind = feed_kind(title or "") or feed_kind(text or "")
    if not kind:
        return None
    return {"id": ident or url, "at": at, "text": (title or text or "").strip(), "url": url, "kind": kind}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_feed_xml(text: str, source: dict) -> list[dict]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise SourceError("not valid RSS or Atom") from None
    out = []
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        child = {}
        for c in node:
            name = _local(c.tag)
            if name == "link" and c.get("href") and c.get("rel", "alternate") == "alternate":
                child["link"] = c.get("href")
            elif name not in child:
                child[name] = (c.text or "").strip()
        at = parse_time(child.get("pubDate") or child.get("published") or child.get("updated") or child.get("date"))
        text_ = re.sub(r"<[^>]+>", " ", child.get("description") or child.get("summary") or child.get("content") or "")
        event = _feed_event(source, child.get("title"), text_, child.get("link"),
                            at.isoformat() if at else None, child.get("guid") or child.get("id"))
        if event:
            out.append(event)
    return out


def parse_json_feed(data: dict, source: dict) -> list[dict]:
    out = []
    for item in data.get("items") or []:
        event = _feed_event(source, item.get("title"), item.get("content_text") or item.get("summary"),
                            item.get("url"), item.get("date_published") or item.get("date_modified"), item.get("id"))
        if event:
            out.append(event)
    return out


def event_key(event: dict, source: str) -> str:
    """X posts are keyed by post id, so sources reporting the same post merge.
    A post id is the status number in an X link, or a 17-20 digit number at the
    end of an id (the trackers reuse X's ids)."""
    for value in (event.get("url"), event.get("id")):
        match = re.search(r"(?:x|twitter)\.com/[^/]+/status/(\d+)", str(value or "")) \
            or re.search(r"(?<![\d.])(\d{17,20})$", str(value or ""))
        if match:
            return f"{event['kind']}:x{match.group(1)}"
    ident = event.get("id") or event.get("url") or f"{event.get('at')}|{event.get('text')}"
    return f"{event['kind']}:{source}:{ident}"


# --- state --------------------------------------------------------------

def load_state(path: Path | None = None) -> dict:
    try:
        return json.loads((path or STATE_PATH).read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state: dict, path: Path | None = None) -> None:
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".reset-watch-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, indent=1)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _clip(text, size=200) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def merge(state: dict, provider: str, source: str, events: list[dict], now: datetime) -> list[str]:
    """Record a source's events; returns keys that are news for this provider.

    A source's first successful answer only records what it already had, so
    old posts never count as news; posts older than KEEP_DAYS are skipped."""
    store = state.setdefault("events", {}).setdefault(provider, {})
    known = state.setdefault("seeded", {}).setdefault(provider, [])
    seeding = source not in known
    new = []
    for event in events:
        at = parse_time(event.get("at"))
        if event.get("kind") not in KINDS or at is None or now - at > timedelta(days=KEEP_DAYS):
            continue
        key = event_key(event, source)
        expected = parse_time(event.get("expected_by"))
        old = store.get(key)
        if old is None:
            store[key] = {"kind": event["kind"], "at": at.isoformat(), "text": _clip(event.get("text")),
                          "url": event.get("url") if re.match(r"^https?://", str(event.get("url") or "")) else "",
                          "scope": _clip(event.get("scope"), 80), "expected_by": expected.isoformat() if expected else None,
                          "sources": [source], "first_seen": now.isoformat(),
                          # A tracker adding an old post later is not news.
                          "news": not seeding and now - at <= timedelta(days=1)}
            if store[key]["news"]:
                new.append(key)
        else:
            if source not in old["sources"]:
                old["sources"].append(source)
            if at < parse_time(old["at"]):
                old["at"] = at.isoformat()
            # The earliest reading wins (a tracker's own time, or a better reading of the text).
            if expected and (not old.get("expected_by") or expected < parse_time(old["expected_by"])):
                old["expected_by"] = expected.isoformat()
    if seeding:
        known.append(source)
    return new


def prune(state: dict, now: datetime) -> None:
    cutoff = now - timedelta(days=KEEP_DAYS)
    for provider, store in state.get("events", {}).items():
        for key in [k for k, e in store.items() if parse_time(e["at"]) < cutoff]:
            del store[key]


def check(policy: dict, state: dict, now: datetime, force: bool = False, fetcher=fetch) -> dict:
    """Check every due source; returns {provider: [new event keys]}. Updates state."""
    cfg = policy["rules"]["reset_watch"]
    due = []
    for provider in policy["providers"]:
        minutes = (cfg.get("check_minutes") or {}).get(provider, 0)
        if not minutes:
            continue
        for source in sources_for(cfg, provider):
            health = state.setdefault("sources", {}).setdefault(provider, {}).setdefault(source["name"], {})
            nxt = parse_time(health.get("next_at"))
            if force or nxt is None or nxt <= now:
                health["next_at"] = (now + timedelta(minutes=minutes, seconds=-5)).isoformat()
                due.append((provider, source))
    timeout = cfg.get("timeout_seconds", 10)

    def one(item):
        provider, source = item
        if source.get("error"):
            return item, None, SourceError(source["error"])
        try:
            return item, parse(fetcher(source["url"], timeout), source, cfg), None
        except SourceError as exc:
            return item, None, exc
        except Exception as exc:   # a malformed response must never stop the controller
            return item, None, SourceError(f"could not read the response ({type(exc).__name__})")

    found = {}
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(due)))) as pool:
        results = list(pool.map(one, due))
    for (provider, source), parsed, error in results:
        health = state["sources"][provider][source["name"]]
        health.update({"checked_at": now.isoformat(), "url": source["url"]})
        if error:
            health["error"] = str(error)
            health["failing_since"] = health.get("failing_since") or now.isoformat()
            continue
        events, fresh, fmt = parsed
        resets = [t for t in (parse_time(e.get("at")) for e in events if e.get("kind") == "reset") if t]
        health.update({"ok_at": now.isoformat(), "error": None, "failing_since": None,
                       "fresh_at": fresh, "format": fmt, "events": len(events),
                       "newest_reset": max(resets).isoformat() if resets else None})
        new = merge(state, provider, source["name"], events, now)
        if new:
            found.setdefault(provider, []).extend(new)
    # Sources no longer listed drop out of the health table.
    for provider, table in state.get("sources", {}).items():
        listed = {s["name"] for s in sources_for(cfg, provider)} if provider in policy["providers"] else set()
        for name in [n for n in table if n not in listed]:
            del table[name]
    prune(state, now)
    return found


def run_due(policy: dict, now: datetime | None = None, force: bool = False, fetcher=fetch) -> dict:
    """Check due sources and save the watch state; {provider: [new keys]}. Never raises."""
    if not policy["rules"]["reset_watch"].get("enabled"):
        return {}
    from .controller import run_lock
    now = now or now_utc()
    try:
        with run_lock(wait=True, name="reset-watch-lock"):
            state = load_state()
            try:
                found = check(policy, state, now, force, fetcher)
            except Exception as exc:   # never block routing on the watcher
                state["error"] = f"{type(exc).__name__}: {exc}"
                found = {}
            else:
                state["error"] = None
            state["checked_at"] = now.isoformat()
            save_state(state)
    except OSError as exc:
        print(f"warning: reset watch state not saved: {exc}")
        return {}
    return found


# --- what it means ------------------------------------------------------

def landed(old_cache: dict, accounts, now: datetime) -> set[str]:
    """Providers whose usage dropped well before a window's own reset: an early reset landed."""
    out = set()
    for account in accounts:
        old, usage = old_cache.get(account.name), account.usage
        if not old or usage is None:
            continue
        for used, reset in (("week_used", "week_reset"), ("five_used", "five_reset")):
            before, after, due = old.get(used), getattr(usage, used), parse_time(old.get(reset))
            if before is None or after is None or before - after < LANDED_DROP:
                continue
            if due is None or due - now > timedelta(minutes=30):
                out.add(account.provider)
    return out


def source_problem(entry: dict, source: dict, health: dict, table: dict, now: datetime) -> tuple:
    """(problem, text) for one source: down (no usable answer for DOWN_AFTER;
    a changed format counts), stale (its own refresh time stopped moving) or
    behind (misses a reset another source reported over a day ago); else (None, "")."""
    if entry["down"]:
        since = parse_time(health.get("failing_since"))
        return "down", f"{entry['name']} has not answered since {since:%Y-%m-%d %H:%M} UTC ({entry['error']})"
    fresh, limit = parse_time(health.get("fresh_at")), source.get("stale_minutes")
    if entry["ok"] and limit and fresh and now - fresh > timedelta(minutes=limit):
        return "stale", f"{entry['name']} answers but its data has not updated since {fresh:%Y-%m-%d %H:%M} UTC"
    mine = parse_time(health.get("newest_reset"))
    if entry["ok"] and mine:
        for name, other in table.items():
            theirs = parse_time(other.get("newest_reset"))
            if name != entry["name"] and theirs and now - theirs > BEHIND_AFTER and theirs - mine > BEHIND_MATCH:
                return "behind", (f"{entry['name']} still lacks the reset {name} reported on "
                                  f"{theirs:%Y-%m-%d %H:%M} UTC; it may no longer be maintained")
    return None, ""


def summarize(policy: dict, state: dict, landed_at: dict, now: datetime) -> dict:
    """Per provider: pending announcement, latest reset and banked offer, source health."""
    cfg = policy["rules"]["reset_watch"]
    hours = timedelta(hours=cfg.get("announcement_hours", 24))
    out = {}
    for provider in policy["providers"]:
        store = state.get("events", {}).get(provider, {})
        events = sorted(({**e, "key": k} for k, e in store.items()), key=lambda e: e["at"], reverse=True)
        resets = [e for e in events if e["kind"] == "reset"]
        banked = [e for e in events if e["kind"] == "banked"]
        pending, ended = None, None
        for event in (e for e in events if e["kind"] == "announced"):
            at = parse_time(event["at"])
            if now - at > hours:
                break
            land = parse_time(landed_at.get(provider))
            expected = parse_time(event.get("expected_by"))
            if land and land >= at - LANDED_SLACK:
                ended = "landed"
            elif any(parse_time(r["at"]) > at for r in resets):
                ended = "reported"
            elif expected and now > expected + EXPECTED_GRACE:
                ended = "expected time passed"
            else:
                pending = event
            break
        table = state.get("sources", {}).get(provider, {})
        sources = []
        for source in sources_for(cfg, provider):
            health = table.get(source["name"], {})
            failing = parse_time(health.get("failing_since"))
            entry = {"name": source["name"], "url": source.get("url", ""),
                     "ok": bool(health.get("ok_at")) and not health.get("error"),
                     "checked_at": health.get("checked_at"), "ok_at": health.get("ok_at"),
                     "fresh_at": health.get("fresh_at"), "error": health.get("error") or source.get("error"),
                     "down": bool(failing and now - failing >= DOWN_AFTER)}
            entry["problem"], entry["problem_text"] = source_problem(entry, source, health, table, now)
            sources.append(entry)
        enabled = bool(cfg.get("enabled")) and bool((cfg.get("check_minutes") or {}).get(provider)) and bool(sources)
        out[provider] = {
            "enabled": enabled,
            "pending": pending,
            "ended": ended,
            "pause_limits": bool(enabled and pending and cfg.get("spend_reserve")),
            "pause_until": (max(parse_time(pending["at"]) + hours,
                                (parse_time(pending.get("expected_by")) or now) + EXPECTED_GRACE).isoformat()
                            if pending else None),
            "latest_reset": resets[0] if resets else None,
            "latest_banked": banked[0] if banked else None,
            "sources": sources,
            "down": enabled and all(s["down"] for s in sources),
            "checked_at": state.get("checked_at"),
            "announcer_timezone": cfg.get("announcer_timezone"),
        }
    return out

