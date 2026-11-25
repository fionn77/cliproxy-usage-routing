"""Deterministic account ranking for CLIProxyAPI credential priorities.

Pure functions only: no network, no files, no clock. The caller supplies the
accounts of one provider, the policy, the provider's previous state and `now`;
`decide` returns the ranking, the preferred account and the priority each
account should carry. The proxy then routes new (cold) sessions to the highest
priority tier; session affinity keeps running conversations where they are.

Classes, best first (a lower class always outranks a higher one):

  ok        enough usage left
  low-5h    5-hour window nearly full (five_hour_headroom rule)
  exhausted a window is used up or the provider reports the limit reached
  cooling   the proxy itself marks the credential unavailable

Without a manual order the score decides within a class: with
expiring_weekly_first on it is the weekly capacity left per hour until the
weekly reset (use-it-or-lose-it), otherwise the weekly capacity left; ties fall
to the larger 5-hour remainder, then the name. Anti-flapping then keeps the
incumbent unless the best account clears its score margin and interval.

Your order is two lists per provider, one per usage window (first_choice and
weekly_choice; accounts may share a place). Within each class the 5-hour list
decides and the weekly list breaks its ties (decided 2026-10-17): the first
account takes new conversations until it drops out of `ok` (5-hour headroom,
used up, cooling) or is disabled by a limit, then the next one, and back once
it recovers. Scores and anti-flapping do not override it; they only order
accounts that share a place in both lists, and unlisted accounts come after
listed ones. Running conversations keep their account either way.

That is the strict order mode. In the preferred mode (order_mode, per
provider) your order still picks the account, unless the planner
(planner.py), playing your usual use per hour (history.py) forward, finds that
following it would let another account's weekly allowance expire unused: that
account then takes new conversations until the forecast says the rest will be
used anyway (waste_pct to switch, keep_pct to stay). Accounts whose week ends
soonest go first: while another account's week ends before the rescued one's,
the switch waits until that week has reset, unless switching at once would
waste less in total (decided 2026-11-06). Until min_history_hours of use are recorded it behaves like
the strict mode.

Account limits are not a class: `over_limit` says whether an account is below
its own floor, and the controller then disables it, which removes it from
ranking altogether.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from . import localtime, planner
from .policy import PACE_TOLERANCE_PCT, WINDOW_SECONDS, limit_for, only_rule, order_of, pace_target, window_settings

CLASSES = ("ok", "low-5h", "exhausted", "cooling")
# Why an account that is first in your order is skipped, for the page.
SKIPPED = {"low-5h": "under the 5-hour headroom", "exhausted": "used up", "cooling": "cooling down"}
OK, LOW_5H, EXHAUSTED, COOLING = range(4)


@dataclass
class Usage:
    five_used: Optional[float]           # percent 0..100
    five_reset: Optional[datetime]
    week_used: Optional[float]
    week_reset: Optional[datetime]
    limit_reached: bool = False
    source: str = "live"                 # live | passive
    observed_at: Optional[datetime] = None
    banked: Optional[dict] = None        # banked resets from a live reading (banked.py); not scored


@dataclass
class Account:
    name: str                            # auth file name, the proxy's ID
    provider: str
    alias: str = ""
    disabled: bool = False
    held: bool = False                   # disabled by the controller for its limit
    cooling: bool = False
    priority: int = 0
    usage: Optional[Usage] = None
    auth_failure: Optional[str] = None   # fixed access-loss reason; never raw provider text


@dataclass
class Ranked:
    account: Account
    klass: int
    score: float
    five_rem: float
    week_rem: float
    five_reset: Optional[datetime]
    week_reset: Optional[datetime]
    reasons: list = field(default_factory=list)
    new_priority: Optional[int] = None

    @property
    def class_name(self) -> str:
        return CLASSES[self.klass]


@dataclass
class Decision:
    provider: str
    action: str                          # apply | hold | idle
    reason: str
    ranked: list = field(default_factory=list)
    preferred: Optional[str] = None
    switched: bool = False
    state: dict = field(default_factory=dict)

    def changes(self) -> dict:
        """Priority writes needed: {auth name: new priority}."""
        if self.action != "apply":
            return {}
        return {r.account.name: r.new_priority for r in self.ranked
                if r.new_priority is not None and r.new_priority != r.account.priority}


def _rule(policy: dict, name: str) -> dict:
    return policy.get("rules", {}).get(name, {})


def _on(policy: dict, name: str) -> bool:
    return bool(_rule(policy, name).get("enabled"))


def _parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def matches(account: Account, ref: str) -> bool:
    """An alias or auth name refers to this account."""
    return bool(ref) and ref in (account.alias, account.name)


def effective_resets(account: Account, policy: dict, now: datetime):
    """5-hour and weekly reset times after applying active reset overrides."""
    usage = account.usage
    five, week = usage.five_reset, usage.week_reset
    notes = []
    if _on(policy, "reset_overrides"):
        for item in policy.get("overrides", []):
            if not matches(account, item.get("account", "")):
                continue
            at = _parse_time(item.get("resets_at"))
            if at is None or at <= now:
                continue                 # expired overrides are ignored
            if item.get("window") == "five_hour" and (five is None or at < five):
                five = at
                notes.append(f"5h reset override {at.isoformat()}")
            elif item.get("window") == "weekly" and (week is None or at < week):
                week = at
                notes.append(f"weekly reset override {at.isoformat()}")
    return five, week, notes


def _remaining(used: Optional[float], reset: Optional[datetime], now: datetime) -> float:
    # A window whose reset time has passed has started again.
    if reset is not None and reset <= now:
        return 100.0
    return max(0.0, 100.0 - float(used or 0.0))


def _minutes_until(at: Optional[datetime], now: datetime) -> Optional[float]:
    return None if at is None else (at - now).total_seconds() / 60.0


def classify(account: Account, policy: dict, now: datetime) -> Ranked:
    usage = account.usage
    five_reset, week_reset, notes = effective_resets(account, policy, now)
    five_rem = _remaining(usage.five_used, five_reset, now)
    week_rem = _remaining(usage.week_used, week_reset, now)
    five_min = _minutes_until(five_reset, now)
    reasons = list(notes)

    head = _rule(policy, "five_hour_headroom")
    grace = float(head.get("reset_grace_minutes", 0) or 0)

    if account.cooling:
        klass = COOLING
        reasons.append("proxy marks it unavailable")
    elif (usage.limit_reached and not (five_reset is not None and five_reset <= now)) \
            or five_rem <= 0 or week_rem <= 0:
        klass = EXHAUSTED
        reasons.append("usage limit reached")
    elif head.get("enabled") and five_rem < float(head.get("min_remaining_pct", 20)) \
            and not (five_min is not None and 0 < five_min <= grace):
        klass = LOW_5H
        reasons.append(f"5h left {five_rem:.0f}% < {head.get('min_remaining_pct')}%")
    else:
        klass = OK

    if _on(policy, "expiring_weekly_first"):
        min_hours = float(_rule(policy, "expiring_weekly_first").get("min_hours", 1) or 1)
        if week_reset is None or week_reset <= now:
            hours = 7 * 24.0             # unknown or fresh window: a full week
        else:
            hours = max(min_hours, (week_reset - now).total_seconds() / 3600.0)
        score = week_rem / hours
    else:
        score = week_rem

    return Ranked(account, klass, score, five_rem, week_rem, five_reset, week_reset, reasons)


def pace_floor(reset: Optional[datetime], window: str, now: datetime,
               target: Optional[datetime] = None, tolerance: float = PACE_TOLERANCE_PCT) -> Optional[float]:
    """The least % left that keeps a window within `tolerance` points of an
    even pace: the share of its time still to run, minus the tolerance. None
    while the window's time is unknown (no reset, or one outside the window).

    With a later `target` (spend until), the floor is the one due at that
    time: whatever is used before then, the window is within the tolerance at
    the target. None when the window resets first (spend all of it)."""
    if reset is None:
        return None
    length = WINDOW_SECONDS[window]
    if not 0 < (reset - now).total_seconds() <= length:
        return None
    left = (reset - max(now, target or now)).total_seconds()
    if left <= 0:
        return None
    return left / length * 100 - tolerance


FULL_AT_MARGIN = timedelta(minutes=2)


def full_at_hold(reset: Optional[datetime], now: datetime, target: datetime) -> bool:
    """Whether to pause an account now so that its 5-hour window is at 100%
    at `target`. Use is free while it can only land in windows that end by
    then: the open window if it resets by the target, else a new one started
    at least 5 hours before it. A window about to reset counts as closed, as
    the next request would start a new one."""
    length = timedelta(seconds=WINDOW_SECONDS["five_hour"])
    if reset is not None and FULL_AT_MARGIN < reset - now <= length:
        return reset > target
    return now + length > target


def _pace_back(reset: datetime, window: str, left: float, tolerance: float = PACE_TOLERANCE_PCT) -> datetime:
    """When time has caught up with `left`: back within the pace tolerance."""
    return reset - timedelta(seconds=(left + tolerance) / 100 * WINDOW_SECONDS[window])


def over_limit(account: Account, limit: dict, policy: dict, now: datetime):
    """(below, reason, until) for an account with a limit switched on.

    below is None when usage is unknown. until is when every window under its
    floor is fine again: its reset for a fixed floor, the moment time catches
    up for a pace limit."""
    if account.usage is None:
        return None, "usage unknown", None
    # Usage only grows within a window, so an old reading still proves an
    # account is below its floor (until that window resets) or over pace
    # (the pace floor only falls); only "above the floor" needs a fresh reading.
    max_age = policy.get("fetch", {}).get("passive_max_age_minutes")
    observed = account.usage.observed_at
    stale = bool(max_age and observed and now - observed > timedelta(minutes=max_age))
    five_reset, week_reset, _ = effective_resets(account, policy, now)
    low, unknown = [], False     # (text, back at or None)
    for window, label, used, reset in (
        ("five_hour", "5h", account.usage.five_used, five_reset),
        ("weekly", "week", account.usage.week_used, week_reset)):
        cfg = window_settings(limit, window)
        target = pace_target(cfg, now)
        if not (cfg["enabled"] or cfg["pace"] or target):
            continue
        if window == "five_hour" and target:
            # 100% at the target: the 5-hour floor and pace wait until then.
            if full_at_hold(reset, now, target):
                low.append((label, f"kept at 100% for {target.astimezone(localtime.LOCAL):%a %H:%M}", None, target))
            continue
        if used is None and not (reset is not None and reset <= now):
            unknown = True
            continue
        if stale and reset is None:
            continue                     # cannot tell whether this window has reset since
        left = _remaining(used, reset, now)
        if cfg["enabled"] and left < cfg["min_remaining_pct"]:
            low.append((label, f"left {left:.0f}%", cfg["min_remaining_pct"], reset))
            continue
        tolerance = cfg["pace_tolerance_pct"]
        floor = pace_floor(reset, window, now, target, tolerance) if cfg["pace"] or target else None
        if floor is not None and left < floor:
            over = floor + tolerance - left
            due = f" for {target.astimezone(localtime.LOCAL):%a %H:%M}" if target else ""
            # The floor holds until the target, then falls: time catches up after it.
            low.append((label, f"{over:.0f} points over pace{due}", None, _pace_back(reset, window, left, tolerance)))
    if stale and not low:
        return None, "usage too old to apply a limit", None
    if not low:
        return (None, "usage unknown", None) if unknown else (False, "", None)
    floors = [floor for _, _, floor, _ in low]
    if len(set(floors)) == 1 and floors[0] is not None:
        reason = "limit: " + ", ".join(f"{label} {text}" for label, text, _, _ in low) + f" < {floors[0]:.0f}%"
    else:
        reason = "limit: " + ", ".join(f"{label} {text}" + (f" < {floor:.0f}%" if floor is not None else "")
                                       for label, text, floor, _ in low)
    backs = [back for _, _, _, back in low if back is not None]
    return True, reason, max(backs) if len(backs) == len(low) and not unknown else None


def used_up(account: Account, now: datetime) -> bool:
    """A window at 100% whose reset is still ahead (or unknown)."""
    u = account.usage
    return bool(u) and any(used is not None and used >= 100 and (reset is None or reset > now)
                           for used, reset in ((u.five_used, u.five_reset), (u.week_used, u.week_reset)))


def only_holds(accounts: list, policy: dict, now: datetime) -> tuple[dict, list]:
    """Use only, per provider: ({provider: rule} still in force, [providers
    whose setting has ended and should be cleared]).

    A rule ends when its time passes, or, for "used-up", once its account
    cannot serve: stopped by its own limits, a window used up, off by hand or
    after access loss. An account that is missing keeps the rule waiting."""
    holds, ended = {}, []
    for provider in policy.get("providers", []):
        cfg = (policy.get("only") or {}).get(provider) or {}
        if not cfg.get("account"):
            continue
        rule = only_rule(policy, provider, now)
        if rule is None:
            if policy.get("enabled", True):
                ended.append(provider)        # its time has passed
            continue
        mine = next((a for a in accounts if a.provider == provider and a.alias == rule["account"]), None)
        if mine is None:
            continue
        if rule["used_up"]:
            limit = limit_for(policy, mine.alias)
            own = over_limit(mine, limit, policy, now)[0] if limit else False
            if (mine.auth_failure or (mine.disabled and not mine.held) or own or used_up(mine, now)):
                ended.append(provider)
                continue
        holds[provider] = rule
    return holds, ended


def _sort_key(r: Ranked):
    return (r.klass, -r.score, -r.five_rem, r.account.name)


def _place(r: Ranked, tiers: list) -> int:
    """Place of an account in one order (0 is first); unlisted accounts come last."""
    return next((i for i, tier in enumerate(tiers) if any(matches(r.account, ref) for ref in tier)), len(tiers))


def _your_order(ranked: list, five: list, week: list):
    """(chosen, reason): the 5-hour list decides, the weekly list breaks ties."""
    places = {id(r): (_place(r, five), _place(r, week)) for r in ranked}
    ranked.sort(key=lambda r: (r.klass, places[id(r)]))   # stable: score order among equals
    chosen = ranked[0]
    first = min(ranked, key=lambda r: places[id(r)])
    if places[id(first)] != places[id(chosen)]:
        return chosen, f"your order: {first.account.alias or first.account.name} is {SKIPPED.get(first.class_name, first.class_name)}"
    same_five = [r for r in ranked if r.klass == chosen.klass and places[id(r)][0] == places[id(chosen)][0]]
    if len(same_five) == 1:
        return chosen, "your order"
    if any(places[id(r)] == places[id(chosen)] for r in same_five if r is not chosen):
        return chosen, "your order, equal places: most weekly allowance to use"
    return chosen, "your order, weekly list breaks the 5-hour tie"


def _preferred(ranked: list, chosen, why: str, five: list, week: list, policy: dict,
               incumbent, forecast, now: datetime):
    """(chosen, reason) for the preferred mode: your order's pick, or an account
    whose weekly allowance would otherwise expire unused."""
    cfg = policy["preferred_order"]
    seen = forecast.hours_seen if forecast else 0
    if seen < cfg["min_history_hours"]:
        return chosen, f"{why}; learning your usage ({seen} of {cfg['min_history_hours']} h)"
    head = _rule(policy, "five_hour_headroom")
    headroom = float(head.get("min_remaining_pct", 0)) if head.get("enabled") else 0.0
    order = sorted(ranked, key=lambda r: (_place(r, five), _place(r, week)))
    unused = planner.waste(order, forecast, headroom, now)

    def due(r):
        left = unused.get(r.account.name, 0.0)
        return left >= cfg["waste_pct"] or (r is incumbent and left >= cfg["keep_pct"])
    rescue = [r for r in ranked if r is not chosen and r.klass == OK and due(r)]
    if not rescue:
        return chosen, why
    pick = min(rescue, key=lambda r: r.week_reset)
    # Allowance that expires before the pick's should go first: defer the
    # switch until those weeks have reset, unless switching now wastes less.
    sooner = [r for r in ranked if r is not pick and r.klass == OK and r.week_rem > 0
              and r.week_reset and r.week_reset < pick.week_reset]
    if sooner:
        last = max(sooner, key=lambda r: r.week_reset)
        name = pick.account.name
        later = planner.waste(order, forecast, headroom, now, (name, last.week_reset))
        at_once = planner.waste(order, forecast, headroom, now, (name, now))
        if sum(later.values()) <= sum(at_once.values()):
            then = last.week_reset.astimezone(localtime.LOCAL)
            return chosen, (f"{why}; {pick.account.alias or name} first from {then:%a %H:%M}, when "
                            f"{last.account.alias or last.account.name}'s week resets")
    at = pick.week_reset.astimezone(localtime.LOCAL)
    name = pick.account.alias or pick.account.name
    back = planner.handback(order, forecast, headroom, now, pick.account.name, cfg["keep_pct"])
    if back is None:
        until = f"until its week ends {at:%a %H:%M}"
    else:
        back = (back + timedelta(minutes=30)).astimezone(localtime.LOCAL).replace(minute=0, second=0, microsecond=0)
        until = f"until about {back:%a %H:%M}, then {chosen.account.alias or chosen.account.name}"
    return pick, (f"{until}. Otherwise about {unused[pick.account.name]:.0f}% of {name}'s weekly "
                  f"allowance would expire unused {at:%a %H:%M}")


def _assign_priorities(order: list, policy: dict) -> None:
    pri = policy.get("priorities", {})
    top = int(pri.get("preferred", 100))
    step = int(pri.get("step", 10))
    low = int(pri.get("minimum", 10))
    for index, ranked in enumerate(order):
        ranked.new_priority = max(low, top - step * index) if index else top


def decide(provider: str, accounts: list, policy: dict, state: dict, now: datetime,
           forecast=None) -> Decision:
    """Rank one provider's accounts and choose the priorities to publish.
    forecast (history.Forecast) feeds the preferred order mode."""
    state = dict(state or {})
    candidates = [a for a in accounts if a.provider == provider and not a.disabled]
    if not policy.get("enabled", True):
        return Decision(provider, "idle", "controller disabled in policy", state=state)
    if not candidates:
        return Decision(provider, "idle", "no enabled accounts", state=state)
    missing = [a.alias or a.name for a in candidates if a.usage is None]
    if missing:
        # Never act on partial knowledge: keep whatever the proxy has now.
        return Decision(provider, "hold", "usage unavailable for " + ", ".join(missing), state=state)

    ranked = sorted((classify(a, policy, now) for a in candidates), key=_sort_key)
    incumbent_name = state.get("preferred")
    incumbent = next((r for r in ranked if r.account.name == incumbent_name), None)
    five, week = order_of(policy, provider), order_of(policy, provider, "weekly_choice")
    if five or week:
        chosen, why = _your_order(ranked, five, week)
        if policy.get("order_mode", {}).get(provider) == "preferred":
            chosen, why = _preferred(ranked, chosen, why, five, week, policy, incumbent, forecast, now)
        switched = incumbent is not chosen
        if not switched:
            why += ", unchanged"
    else:
        best = ranked[0]
        chosen, switched, why = best, incumbent is None or incumbent is not best, "best ranked"
        flap = _rule(policy, "anti_flapping")
        if flap.get("enabled") and incumbent is not None and incumbent is not best:
            since = _parse_time(state.get("since"))
            interval = timedelta(minutes=float(flap.get("min_interval_minutes", 60)))
            margin = float(flap.get("margin_pct", 25)) / 100.0
            clear_margin = best.score > incumbent.score * (1 + margin) + 1e-9
            if best.klass < incumbent.klass:
                why = f"incumbent dropped to {incumbent.class_name}"
            elif not clear_margin:
                chosen, switched, why = incumbent, False, "anti-flapping: margin not reached"
            elif since is not None and now - since < interval:
                chosen, switched, why = incumbent, False, "anti-flapping: minimum interval not reached"
            else:
                why = "clear score margin"
        elif incumbent is best:
            switched, why = False, "unchanged"

    order = [chosen] + [r for r in ranked if r is not chosen]
    _assign_priorities(order, policy)
    state["preferred"] = chosen.account.name
    if switched or not state.get("since"):
        state["since"] = now.isoformat()
    return Decision(provider, "apply", why, order, chosen.account.name, switched and incumbent is not None, state)
