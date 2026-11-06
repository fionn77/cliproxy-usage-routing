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
"""
from __future__ import annotations

from datetime import datetime, timedelta

STEP = timedelta(hours=1)
HORIZON = timedelta(days=7)
WEEK = timedelta(days=7)
FIVE_HOURS = timedelta(hours=5)


def waste(order: list, forecast, headroom_pct: float, now: datetime, promote=None) -> dict:
    """{auth name: weekly % left unused at its current weekly reset}.

    order: objects with account.name, five_rem, week_rem, five_reset, week_reset
    and cooling (bool), best first. promote: optional (auth name, time) from
    which that account goes first. Accounts without a known weekly reset are
    left out of the result."""
    accounts = []
    for r in order:
        accounts.append({
            "name": r.account.name, "W": max(0.0, r.week_rem), "F": max(0.0, r.five_rem),
            "t5": r.five_reset if r.five_reset and r.five_reset > now else None,
            "tw": r.week_reset if r.week_reset and r.week_reset > now else None,
            "cost": forecast.cost(r.account.name),
            "from": now + STEP if r.account.cooling else now})
    ends = [a["tw"] for a in accounts if a["tw"]]
    if not ends:
        return {}
    end = min(now + HORIZON, max(ends))
    result, t = {}, now
    while t < end and len(result) < len(ends):
        for a in accounts:
            if a["tw"] and t >= a["tw"]:
                result.setdefault(a["name"], round(a["W"], 1))
                a["W"], a["tw"] = 100.0, a["tw"] + WEEK
            if a["t5"] and t >= a["t5"]:
                a["F"], a["t5"] = 100.0, None
        need = forecast.demand(t)
        turn = accounts
        if promote and t >= promote[1]:
            turn = sorted(accounts, key=lambda a: a["name"] != promote[0])   # stable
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
        t += STEP
    for a in accounts:
        if a["tw"] and a["name"] not in result and a["tw"] <= t:
            result[a["name"]] = round(a["W"], 1)
    return result
