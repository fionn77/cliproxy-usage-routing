import copy
import unittest
from datetime import datetime, timedelta, timezone

from usage_controller.policy import DEFAULTS
from usage_controller.scoring import Account, Usage, decide, over_limit

NOW = datetime(2026, 10, 15, 0, 15, tzinfo=timezone.utc)
H = timedelta(hours=1)
M = timedelta(minutes=1)


def policy(**rules):
    p = copy.deepcopy(DEFAULTS)
    for name, settings in rules.items():
        p["rules"][name].update(settings)
    return p


def acct(name, five_used, five_in, week_used, week_in, **kw):
    usage = Usage(five_used, NOW + five_in, week_used, NOW + week_in, kw.pop("reached", False))
    return Account(name=name, provider=kw.pop("provider", "claude"), alias=kw.pop("alias", name), usage=usage, **kw)


def priorities(decision):
    return {r.account.name: r.new_priority for r in decision.ranked}


class ExpiringWeeklyFirst(unittest.TestCase):
    def test_prefers_capacity_that_expires_sooner(self):
        # Live data 2026-10-15: Work's week ends in ~16h with 75% left; Gmail's in ~52h.
        work = acct("work", 47, 4.75 * H, 25, 15.75 * H)
        gmail = acct("gmail", 30, 2.4 * H, 14, 51.75 * H)
        d = decide("claude", [gmail, work], policy(), {}, NOW)
        self.assertEqual(d.preferred, "work")
        self.assertEqual(priorities(d), {"work": 100, "gmail": 90})

    def test_off_prefers_most_weekly_capacity(self):
        work = acct("work", 47, 4.75 * H, 25, 15.75 * H)
        gmail = acct("gmail", 30, 2.4 * H, 14, 51.75 * H)
        d = decide("claude", [gmail, work], policy(expiring_weekly_first={"enabled": False}), {}, NOW)
        self.assertEqual(d.preferred, "gmail")

    def test_little_left_far_away_loses_to_much_left_soon(self):
        soon = acct("soon", 0, 5 * H, 60, 24 * H)       # 40% over 24h
        late = acct("late", 0, 5 * H, 0, 6 * 24 * H)    # 100% over 144h
        self.assertEqual(decide("claude", [late, soon], policy(), {}, NOW).preferred, "soon")


class FiveHourHeadroom(unittest.TestCase):
    def test_avoids_nearly_full_window(self):
        # Gmail has the more urgent weekly capacity but only 9% of its 5h window left.
        gmail = acct("gmail", 91, 2.4 * H, 14, 10 * H)
        work = acct("work", 47, 4.75 * H, 25, 100 * H)
        d = decide("claude", [gmail, work], policy(), {}, NOW)
        self.assertEqual(d.preferred, "work")
        self.assertEqual(next(r for r in d.ranked if r.account.name == "gmail").class_name, "low-5h")

    def test_window_resetting_within_grace_counts_as_fresh(self):
        gmail = acct("gmail", 91, 10 * M, 14, 10 * H)
        work = acct("work", 47, 4.75 * H, 25, 100 * H)
        self.assertEqual(decide("claude", [gmail, work], policy(), {}, NOW).preferred, "gmail")

    def test_off_ignores_headroom(self):
        gmail = acct("gmail", 91, 2.4 * H, 14, 10 * H)
        work = acct("work", 47, 4.75 * H, 25, 100 * H)
        d = decide("claude", [gmail, work], policy(five_hour_headroom={"enabled": False}), {}, NOW)
        self.assertEqual(d.preferred, "gmail")

    def test_used_up_window_is_exhausted_even_with_rule_off(self):
        gmail = acct("gmail", 100, 2 * H, 14, 10 * H)
        work = acct("work", 47, 4.75 * H, 25, 100 * H)
        d = decide("claude", [gmail, work], policy(five_hour_headroom={"enabled": False}), {}, NOW)
        self.assertEqual(d.preferred, "work")

    def test_all_low_still_picks_one(self):
        a = acct("a", 90, 2 * H, 10, 10 * H)
        b = acct("b", 95, 2 * H, 10, 20 * H)
        d = decide("claude", [a, b], policy(), {}, NOW)
        self.assertEqual(d.preferred, "a")
        self.assertEqual(priorities(d), {"a": 100, "b": 90})


class AntiFlapping(unittest.TestCase):
    def setUp(self):
        self.a = acct("a", 10, 3 * H, 50, 20 * H)        # 2.5 %/h
        self.b = acct("b", 10, 3 * H, 40, 20 * H)        # 3.0 %/h: better, but < 25% margin

    def test_keeps_incumbent_without_clear_margin(self):
        state = {"preferred": "a", "since": (NOW - 5 * H).isoformat()}
        d = decide("claude", [self.a, self.b], policy(), state, NOW)
        self.assertEqual(d.preferred, "a")
        self.assertFalse(d.switched)
        self.assertIn("margin", d.reason)

    def test_switches_on_clear_margin_after_interval(self):
        b = acct("b", 10, 3 * H, 20, 20 * H)             # 4.0 %/h
        state = {"preferred": "a", "since": (NOW - 2 * H).isoformat()}
        d = decide("claude", [self.a, b], policy(), state, NOW)
        self.assertEqual(d.preferred, "b")
        self.assertTrue(d.switched)
        self.assertEqual(d.state["since"], NOW.isoformat())

    def test_waits_for_minimum_interval(self):
        b = acct("b", 10, 3 * H, 20, 20 * H)
        state = {"preferred": "a", "since": (NOW - 20 * M).isoformat()}
        d = decide("claude", [self.a, b], policy(), state, NOW)
        self.assertEqual(d.preferred, "a")
        self.assertIn("interval", d.reason)
        self.assertEqual(d.state["since"], state["since"])

    def test_class_drop_overrides_interval(self):
        a = acct("a", 85, 3 * H, 50, 20 * H)             # now low-5h
        state = {"preferred": "a", "since": (NOW - 5 * M).isoformat()}
        d = decide("claude", [a, self.b], policy(), state, NOW)
        self.assertEqual(d.preferred, "b")
        self.assertTrue(d.switched)

    def test_off_always_takes_best(self):
        state = {"preferred": "a", "since": (NOW - 5 * M).isoformat()}
        d = decide("claude", [self.a, self.b], policy(anti_flapping={"enabled": False}), state, NOW)
        self.assertEqual(d.preferred, "b")

    def test_no_writes_when_nothing_changes(self):
        a = Account("a", "claude", "a", priority=100, usage=self.a.usage)
        b = Account("b", "claude", "b", priority=90, usage=self.b.usage)
        state = {"preferred": "a", "since": (NOW - 5 * H).isoformat()}
        self.assertEqual(decide("claude", [a, b], policy(), state, NOW).changes(), {})


class AccountLimit(unittest.TestCase):
    LIMIT = {"enabled": True, "min_remaining_pct": 15}

    def test_above_the_limit(self):
        work = acct("work", 80, 2 * H, 25, 15 * H)                  # 20% and 75% left
        self.assertEqual(over_limit(work, self.LIMIT, policy(), NOW), (False, "", None))

    def test_five_hour_window_below(self):
        work = acct("work", 90, 2 * H, 25, 15 * H)
        below, reason, until = over_limit(work, self.LIMIT, policy(), NOW)
        self.assertTrue(below)
        self.assertEqual(reason, "limit: 5h left 10% < 15%")
        self.assertEqual(until, NOW + 2 * H)

    def test_weekly_window_counts_too_and_until_is_the_later_reset(self):
        work = acct("work", 90, 2 * H, 88, 30 * H)
        below, reason, until = over_limit(work, self.LIMIT, policy(), NOW)
        self.assertEqual(reason, "limit: 5h left 10%, week left 12% < 15%")
        self.assertEqual(until, NOW + 30 * H)

    def test_passed_reset_counts_as_a_fresh_window(self):
        work = Account("work", "claude", "work", usage=Usage(95, NOW - 1 * M, 25, NOW + 15 * H))
        self.assertFalse(over_limit(work, self.LIMIT, policy(), NOW)[0])

    def test_unknown_usage_is_undecided(self):
        self.assertIsNone(over_limit(Account("work", "claude"), self.LIMIT, policy(), NOW)[0])

    def test_limit_is_a_setting(self):
        work = acct("work", 90, 2 * H, 25, 15 * H)
        self.assertFalse(over_limit(work, {"enabled": True, "min_remaining_pct": 5}, policy(), NOW)[0])

    def test_independent_thresholds_and_disabled_window(self):
        work = acct("work", 80, 2 * H, 95, 30 * H)
        limit = {"five_hour": {"enabled": True, "min_remaining_pct": 25},
                 "weekly": {"enabled": False, "min_remaining_pct": 90}}
        below, reason, until = over_limit(work, limit, policy(), NOW)
        self.assertTrue(below)
        self.assertEqual(reason, "limit: 5h left 20% < 25%")
        self.assertEqual(until, NOW + 2 * H)
        limit["five_hour"]["enabled"] = False
        self.assertFalse(over_limit(work, limit, policy(), NOW)[0])
        limit["weekly"] = {"enabled": True, "min_remaining_pct": 8}
        self.assertEqual(over_limit(work, limit, policy(), NOW)[1], "limit: week left 5% < 8%")

    def test_unknown_disabled_window_does_not_block_recovery(self):
        work = acct("work", 20, 2 * H, None, 30 * H)
        limit = {"five_hour": {"enabled": True, "min_remaining_pct": 15},
                 "weekly": {"enabled": False, "min_remaining_pct": 15}}
        self.assertFalse(over_limit(work, limit, policy(), NOW)[0])
        limit["weekly"]["enabled"] = True
        self.assertIsNone(over_limit(work, limit, policy(), NOW)[0])


class PaceLimit(unittest.TestCase):
    WEEK = 168 * H
    PACE = {"weekly": {"enabled": False, "min_remaining_pct": 15, "pace": True}}

    def test_up_to_five_points_over_pace_is_fine(self):
        # Half the week gone (84 h left): even pace leaves 50%, so 45% is the floor.
        self.assertFalse(over_limit(acct("work", 0, 2 * H, 55, 84 * H), self.PACE, policy(), NOW)[0])

    def test_more_than_five_points_over_pace_stops_until_time_catches_up(self):
        work = acct("work", 0, 2 * H, 60, 84 * H)              # 40% left, 10 points over pace
        below, reason, until = over_limit(work, self.PACE, policy(), NOW)
        self.assertTrue(below)
        self.assertEqual(reason, "limit: week 10 points over pace")
        # Back within pace once 45% of the week is left to run: 75.6 h before the reset.
        self.assertEqual(until, NOW + 84 * H - 0.45 * self.WEEK)

    def test_tolerance_is_a_setting(self):
        work = acct("work", 0, 2 * H, 60, 84 * H)              # 40% left, 10 points over pace
        strict = {"weekly": {**self.PACE["weekly"], "pace_tolerance_pct": 0}}
        loose = {"weekly": {**self.PACE["weekly"], "pace_tolerance_pct": 12}}
        self.assertFalse(over_limit(work, loose, policy(), NOW)[0])
        below, reason, until = over_limit(acct("work", 0, 2 * H, 52, 84 * H), strict, policy(), NOW)
        self.assertEqual((below, reason), (True, "limit: week 2 points over pace"))
        self.assertEqual(until, NOW + 84 * H - 0.48 * self.WEEK)

    def test_far_under_pace_can_be_used(self):
        self.assertFalse(over_limit(acct("work", 0, 2 * H, 5, 30 * H), self.PACE, policy(), NOW)[0])

    def test_five_hour_window_not_started_is_not_over_pace(self):
        limit = {"five_hour": {"enabled": False, "min_remaining_pct": 15, "pace": True}}
        fresh = Account("work", "claude", "work", usage=Usage(0, None, 0, NOW + 30 * H))
        self.assertFalse(over_limit(fresh, limit, policy(), NOW)[0])
        busy = acct("work", 40, 4 * H, 0, 30 * H)              # 1 h in: 20% even, 25% allowed
        self.assertEqual(over_limit(busy, limit, policy(), NOW)[1], "limit: 5h 20 points over pace")

    def test_fixed_floor_and_pace_together(self):
        limit = {"weekly": {"enabled": True, "min_remaining_pct": 15, "pace": True}}
        # Near the end of the week pace allows almost anything; the floor still holds.
        below, reason, until = over_limit(acct("work", 0, 2 * H, 90, 3 * H), limit, policy(), NOW)
        self.assertEqual((below, reason, until), (True, "limit: week left 10% < 15%", NOW + 3 * H))

    def test_limit_for_counts_a_pace_switch(self):
        from usage_controller import policy as policy_mod
        p = policy()
        p["limits"] = {"work": {"enabled": False, "min_remaining_pct": 15, **copy.deepcopy(self.PACE)}}
        self.assertIsNotNone(policy_mod.limit_for(p, "work"))
        p["limits"]["work"]["weekly"]["pace"] = False
        self.assertIsNone(policy_mod.limit_for(p, "work"))



class SpendUntil(unittest.TestCase):
    """Spend freely until a time, but be within the pace tolerance by then."""
    WEEK = 168 * H

    def limit(self, at, pace=False):
        return {"weekly": {"enabled": False, "min_remaining_pct": 15, "pace": pace,
                           "pace_until": at.isoformat()}}

    def test_may_go_over_pace_now_if_on_pace_at_the_target(self):
        # 84 h left now; at the target (10 h on) 74 h are left: 44% even, 39% the floor.
        work = acct("work", 0, 2 * H, 60, 84 * H)                # 40% left: over pace now
        self.assertFalse(over_limit(work, self.limit(NOW + 10 * H), policy(), NOW)[0])
        self.assertTrue(over_limit(work, PaceLimit.PACE, policy(), NOW)[0])

    def test_stops_once_the_target_pace_is_used_up(self):
        work = acct("work", 0, 2 * H, 62, 84 * H)                # 38% left < 39%
        below, reason, until = over_limit(work, self.limit(NOW + 10 * H), policy(), NOW)
        self.assertTrue(below)
        self.assertTrue(reason.startswith("limit: week 6 points over pace for "), reason)
        # Back when 43% of the week is left to run, after the target.
        self.assertEqual(until, NOW + 84 * H - 0.43 * self.WEEK)
        self.assertGreater(until, NOW + 10 * H)

    def test_target_uses_the_window_tolerance(self):
        work = acct("work", 0, 2 * H, 62, 84 * H)                # 38% left; 44% even at the target
        limit = self.limit(NOW + 10 * H)
        limit["weekly"]["pace_tolerance_pct"] = 10
        self.assertFalse(over_limit(work, limit, policy(), NOW)[0])
        limit["weekly"]["pace_tolerance_pct"] = 0
        self.assertTrue(over_limit(work, limit, policy(), NOW)[0])

    def test_a_window_that_resets_first_is_free(self):
        work = acct("work", 0, 2 * H, 99, 5 * H)
        self.assertFalse(over_limit(work, self.limit(NOW + 10 * H), policy(), NOW)[0])

    def test_a_passed_target_hands_back_to_the_pace_switch(self):
        work = acct("work", 0, 2 * H, 60, 84 * H)
        self.assertFalse(over_limit(work, self.limit(NOW - H), policy(), NOW)[0])
        self.assertTrue(over_limit(work, self.limit(NOW - H, pace=True), policy(), NOW)[0])

    def test_fixed_floor_still_applies(self):
        limit = self.limit(NOW + 10 * H)
        limit["weekly"]["enabled"] = True
        below, reason, _ = over_limit(acct("work", 0, 2 * H, 90, 3 * H), limit, policy(), NOW)
        self.assertEqual((below, reason), (True, "limit: week left 10% < 15%"))

    def test_limit_for_counts_a_target(self):
        from usage_controller import policy as policy_mod
        p = policy()
        p["limits"] = {"work": {"enabled": False, "min_remaining_pct": 15, **self.limit(NOW + H)}}
        self.assertIsNotNone(policy_mod.limit_for(p, "work"))

    def test_pace_floor_with_target(self):
        from usage_controller.scoring import pace_floor
        self.assertAlmostEqual(pace_floor(NOW + 84 * H, "weekly", NOW, NOW + 10 * H), 74 / 168 * 100 - 5)
        self.assertAlmostEqual(pace_floor(NOW + 84 * H, "weekly", NOW), 45)
        self.assertIsNone(pace_floor(NOW + 5 * H, "weekly", NOW, NOW + 10 * H))

class FullAt(unittest.TestCase):
    """The 5-hour window at 100% at a time: free before, its limits wait."""

    def limit(self, at, **five):
        return {"five_hour": {"enabled": True, "min_remaining_pct": 15, "pace": True,
                              "pace_until": at.isoformat(), **five},
                "weekly": {"enabled": False, "min_remaining_pct": 15}}

    def test_floor_and_pace_wait_while_windows_end_in_time(self):
        work = acct("work", 95, 2 * H, 10, 84 * H)            # 5% left, resets 2 h before the target
        self.assertFalse(over_limit(work, self.limit(NOW + 4 * H), policy(), NOW)[0])

    def test_a_window_open_past_the_target_pauses_until_then(self):
        work = acct("work", 20, 3 * H, 10, 84 * H)
        below, reason, until = over_limit(work, self.limit(NOW + 2 * H), policy(), NOW)
        self.assertTrue(below)
        self.assertTrue(reason.startswith("limit: 5h kept at 100% for "), reason)
        self.assertEqual(until, NOW + 2 * H)

    def test_no_new_window_in_the_last_five_hours(self):
        closed = acct("work", 40, -H, 10, 84 * H)              # its window has reset
        self.assertTrue(over_limit(closed, self.limit(NOW + 4 * H), policy(), NOW)[0])
        self.assertFalse(over_limit(closed, self.limit(NOW + 6 * H), policy(), NOW)[0])
        ending = acct("work", 40, M, 10, 84 * H)               # resets within the margin
        self.assertTrue(over_limit(ending, self.limit(NOW + 4 * H), policy(), NOW)[0])

    def test_limits_apply_again_after_the_target(self):
        work = acct("work", 95, 2 * H, 10, 84 * H)
        below, reason, _ = over_limit(work, self.limit(NOW - M), policy(), NOW)
        self.assertEqual((below, reason), (True, "limit: 5h left 5% < 15%"))

    def test_week_keeps_its_own_rule(self):
        work = acct("work", 0, 2 * H, 62, 84 * H)              # 38% left < 39% due at the target
        limit = self.limit(NOW + 10 * H)                       # 5h resets first: free
        limit["weekly"]["pace_until"] = (NOW + 10 * H).isoformat()
        below, reason, _ = over_limit(work, limit, policy(), NOW)
        self.assertTrue(below)
        self.assertTrue(reason.startswith("limit: week 6 points over pace"), reason)
        self.assertNotIn("5h", reason)


class MissingData(unittest.TestCase):
    def test_holds_when_any_account_lacks_usage(self):
        work = acct("work", 47, 4 * H, 25, 15 * H)
        blind = Account("gmail", "claude", "gmail", priority=100, usage=None)
        d = decide("claude", [work, blind], policy(), {"preferred": "gmail"}, NOW)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.changes(), {})
        self.assertEqual(d.state, {"preferred": "gmail"})

    def test_disabled_controller_writes_nothing(self):
        p = policy()
        p["enabled"] = False
        d = decide("claude", [acct("work", 47, 4 * H, 25, 15 * H)], p, {}, NOW)
        self.assertEqual(d.action, "idle")
        self.assertEqual(d.changes(), {})

    def test_other_provider_untouched(self):
        codex = acct("codex", 40, 2 * H, 95, 100 * H, provider="codex")
        d = decide("claude", [codex], policy(), {}, NOW)
        self.assertEqual(d.action, "idle")


class ResetOverrides(unittest.TestCase):
    def setUp(self):
        self.a = acct("a", 10, 3 * H, 40, 100 * H)      # 0.6 %/h
        self.b = acct("b", 10, 3 * H, 50, 60 * H)       # 0.83 %/h
        self.override = [{"account": "a", "window": "weekly", "resets_at": (NOW + 10 * H).isoformat()}]

    def test_off_by_default(self):
        p = policy()
        p["overrides"] = self.override
        self.assertEqual(decide("claude", [self.a, self.b], p, {}, NOW).preferred, "b")

    def test_on_treats_override_as_reset(self):
        p = policy(reset_overrides={"enabled": True})
        p["overrides"] = self.override
        d = decide("claude", [self.a, self.b], p, {}, NOW)
        self.assertEqual(d.preferred, "a")
        self.assertTrue(any("override" in reason for reason in d.ranked[0].reasons))

    def test_expired_or_later_override_ignored(self):
        p = policy(reset_overrides={"enabled": True})
        p["overrides"] = [{"account": "a", "window": "weekly", "resets_at": (NOW - 1 * H).isoformat()},
                          {"account": "a", "window": "weekly", "resets_at": (NOW + 200 * H).isoformat()}]
        self.assertEqual(decide("claude", [self.a, self.b], p, {}, NOW).preferred, "b")

    def test_five_hour_override_enables_grace(self):
        a = acct("a", 95, 3 * H, 0, 10 * H)              # low-5h, otherwise best
        p = policy(reset_overrides={"enabled": True})
        p["overrides"] = [{"account": "a", "window": "five_hour", "resets_at": (NOW + 5 * M).isoformat()}]
        self.assertEqual(decide("claude", [a, self.b], p, {}, NOW).preferred, "a")


class Priorities(unittest.TestCase):
    def test_manual_order_wins_over_score_and_anti_flapping(self):
        p = policy()
        p['first_choice'] = {'claude': 'gmail,work'}
        gmail = acct('a', 0, 5 * H, 0, 160 * H, alias='gmail')
        work = acct('b', 65, 3 * H, 31, 128 * H, alias='work')    # less left, but the incumbent
        state = {'preferred': 'b', 'since': NOW.isoformat()}
        d = decide('claude', [gmail, work], p, state, NOW)
        self.assertEqual((d.preferred, d.reason), ('a', 'your order'))
        self.assertEqual(priorities(d), {'a': 100, 'b': 90})
        # Also when the first choice has less left than the second.
        d = decide('claude', [acct('a', 60, 3 * H, 50, 160 * H, alias='gmail'), acct('b', 0, 5 * H, 0, 20 * H, alias='work')],
                   p, {}, NOW)
        self.assertEqual(d.preferred, 'a')

    def test_manual_order_ranks_every_position(self):
        p = policy()
        p['first_choice'] = {'claude': 'c, b, a'}
        accounts = [acct('a', 0, 5 * H, 0, 168 * H), acct('b', 50, 5 * H, 40, 100 * H), acct('c', 20, 5 * H, 70, 168 * H)]
        d = decide('claude', accounts, p, {}, NOW)
        self.assertEqual(d.preferred, 'c')
        self.assertEqual(priorities(d), {'c': 100, 'b': 90, 'a': 80})

    def test_next_account_takes_over_below_headroom_and_hands_back_after_reset(self):
        p = policy()
        p['first_choice'] = {'claude': 'a,b'}
        p['rules']['five_hour_headroom']['min_remaining_pct'] = 30
        low = acct('a', 72, 2 * H, 10, 100 * H)                 # 28% of 5h left
        b = acct('b', 10, 4 * H, 50, 100 * H)
        d = decide('claude', [low, b], p, {'preferred': 'a'}, NOW)
        self.assertEqual(d.preferred, 'b')
        self.assertIn('your order: a is under the 5-hour headroom', d.reason)
        self.assertTrue(d.switched)
        fresh = acct('a', 0, 5 * H, 10, 100 * H)                # after its 5-hour reset
        d = decide('claude', [fresh, b], p, d.state, NOW + 2 * H)
        self.assertEqual(d.preferred, 'a')

    def test_manual_order_never_bypasses_availability(self):
        p = policy()
        p['first_choice'] = {'claude': 'b'}
        a = acct('a', 0, 5 * H, 0, 100 * H)
        alternatives = [
            acct('b', 0, 5 * H, 0, 100 * H, disabled=True),
            acct('b', 0, 5 * H, 0, 100 * H, cooling=True),
            acct('b', 90, 5 * H, 0, 100 * H),                   # below the 5-hour headroom
            acct('b', 100, 5 * H, 0, 100 * H),                  # used up
            acct('b', 0, 5 * H, 100, 100 * H),
        ]
        for b in alternatives:
            with self.subTest(account=b):
                self.assertEqual(decide('claude', [a, b], p, {}, NOW).preferred, 'a')
        self.assertEqual(decide('claude', [a, acct('b', 10, 5 * H, 20, 150 * H)], p, {}, NOW).preferred, 'b')

    def test_unlisted_accounts_follow_listed_ones_by_score(self):
        p = policy()
        p['first_choice'] = {'claude': 'c'}
        accounts = [acct('a', 0, 5 * H, 50, 100 * H), acct('b', 0, 5 * H, 0, 100 * H), acct('c', 50, 5 * H, 60, 100 * H)]
        self.assertEqual([r.account.name for r in decide('claude', accounts, p, {}, NOW).ranked], ['c', 'b', 'a'])

    def test_five_hour_list_decides_and_weekly_list_breaks_ties(self):
        p = policy()
        a, b, c = (acct(n, 10, 4 * H, 10, 100 * H) for n in 'abc')
        p['first_choice'] = {'claude': 'a,b=c'}
        p['weekly_choice'] = {'claude': 'c,b,a'}
        d = decide('claude', [a, b, c], p, {}, NOW)
        self.assertEqual(([r.account.name for r in d.ranked], d.reason), (['a', 'c', 'b'], 'your order'))
        a.usage.five_used = 90                                   # under the 5-hour headroom
        d = decide('claude', [a, b, c], p, {}, NOW)
        self.assertEqual((d.preferred, d.reason), ('c', 'your order: a is under the 5-hour headroom'))
        p['first_choice'] = {'claude': 'b=c'}
        self.assertEqual(decide('claude', [a, b, c], p, {}, NOW).reason, 'your order, weekly list breaks the 5-hour tie')

    def test_weekly_list_alone_orders_accounts(self):
        p = policy()
        p['weekly_choice'] = {'claude': 'b'}
        d = decide('claude', [acct('a', 0, 5 * H, 0, 160 * H), acct('b', 50, 5 * H, 60, 100 * H)], p, {}, NOW)
        self.assertEqual((d.preferred, d.reason), ('b', 'your order, weekly list breaks the 5-hour tie'))

    def test_equal_places_fall_back_to_weekly_allowance(self):
        p = policy()
        p['first_choice'] = {'claude': 'a=b'}
        p['weekly_choice'] = {'claude': 'a=b'}
        d = decide('claude', [acct('a', 0, 5 * H, 60, 100 * H), acct('b', 0, 5 * H, 10, 100 * H)], p, {}, NOW)
        self.assertEqual((d.preferred, d.reason), ('b', 'your order, equal places: most weekly allowance to use'))

    def test_steps_and_minimum(self):
        accounts = [acct(f"a{i}", 0, 3 * H, 10 * i, 50 * H) for i in range(12)]
        d = decide("claude", accounts, policy(), {}, NOW)
        values = [r.new_priority for r in d.ranked]
        self.assertEqual(values[:3], [100, 90, 80])
        self.assertEqual(min(values), 10)


if __name__ == "__main__":
    unittest.main()
