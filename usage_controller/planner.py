"""Forward simulation for the preferred order: what would expire unused?

Pure functions only. `waste` plays the next days hour by hour: each hour's
expected use (history.Forecast) goes to the first account in `order` that is
above the 5-hour headroom, then to any account with 5-hour allowance left. A
5-hour window holds `Forecast.cost(name)` weekly % and starts on first use
after its reset; weekly windows refill at their reset. The result is the
weekly % each account still has when its current week ends, i.e. what that
order would let expire. Hours with no use (asleep) simply add nothing, so a
5-hour window that resets overnight costs nothing. `promote` moves one account
to the front of the order from a given time: "your order until then, that
account after".
`handback` plays that rescue forward to the hour the account would give way
again, for the page.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta

STEP = timedelta(hours=1)
HORIZON = timedelta(days=7)
WEEK = timedelta(days=7)
FIVE_HOURS = timedelta(hours=5)


def _accounts(order: list, forecast, now: datetime) -> list:
    return [{"name": r.account.name, "W": max(0.0, r.week_rem), "F": max(0.0, r.five_rem),
             "t5": r.five_reset if r.five_reset and r.five_reset > now else None,
             "tw": r.week_reset if r.week_reset and r.week_reset > now else None,
             "cost": forecast.cost(r.account.name),
             "from": now + STEP if r.account.cooling else now} for r in order]


def _hour(accounts: list, t: datetime, need: float, headroom_pct: float, turn: list, result: dict) -> None:
    """One simulated hour: refill windows that reset (recording a week's
    leftover in result), then hand `need` out in `turn` order."""
    for a in accounts:
        if a["tw"] and t >= a["tw"]:
            result.setdefault(a["name"], round(a["W"], 1))
            a["W"], a["tw"] = 100.0, a["tw"] + WEEK
        if a["t5"] and t >= a["t5"]:
            a["F"], a["t5"] = 100.0, None
    for floor in (headroom_pct, 0.0):
        for a in turn:
            if need <= 0:
                break
            if t < a["from"] or a["F"] <= floor:
                continue
            take = min(need, a["W"], (a["F"] - floor) * a["cost"] / 100)
            if take <= 0:
                continue
            a["W"] -= take
            a["F"] -= take * 100 / a["cost"]
            if a["t5"] is None:
                a["t5"] = t + FIVE_HOURS
            need -= take


def _promoted(accounts: list, name: str) -> list:
    return sorted(accounts, key=lambda a: a["name"] != name)   # stable


def _play(accounts: list, forecast, headroom_pct: float, now: datetime, promote=None) -> dict:
    ends = [a["tw"] for a in accounts if a["tw"]]
    if not ends:
        return {}
    end = min(now + HORIZON, max(ends))
    result, t = {}, now
    while t < end and len(result) < len(ends):
        turn = _promoted(accounts, promote[0]) if promote and t >= promote[1] else accounts
        _hour(accounts, t, forecast.demand(t), headroom_pct, turn, result)
        t += STEP
    for a in accounts:
        if a["tw"] and a["name"] not in result and a["tw"] <= t:
            result[a["name"]] = round(a["W"], 1)
    return result


def waste(order: list, forecast, headroom_pct: float, now: datetime, promote=None) -> dict:
    """{auth name: weekly % left unused at its current weekly reset}.

    order: objects with account.name, five_rem, week_rem, five_reset, week_reset
    and cooling (bool), best first. promote: optional (auth name, time) from
    which that account goes first. Accounts without a known weekly reset are
    left out of the result."""
    return _play(_accounts(order, forecast, now), forecast, headroom_pct, now, promote)


def handback(order: list, forecast, headroom_pct: float, now: datetime, name: str, keep_pct: float):
    """When an account put first to rescue its weekly allowance is forecast to
    give way again: the first hour from which following `order` would leave
    less than keep_pct of its week unused. None if it stays first until its
    week ends (or beyond the horizon)."""
    accounts = _accounts(order, forecast, now)
    mine = next((a for a in accounts if a["name"] == name), None)
    if mine is None or mine["tw"] is None:
        return None
    end, t = min(now + HORIZON, mine["tw"]), now
    while t < end:
        if _play(copy.deepcopy(accounts), forecast, headroom_pct, t).get(name, 0.0) < keep_pct:
            return t
        _hour(accounts, t, forecast.demand(t), headroom_pct, _promoted(accounts, name), {})
        t += STEP
    return None
