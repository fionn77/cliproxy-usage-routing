import copy
import unittest
from datetime import datetime, timedelta, timezone

from usage_controller import history, planner, policy as policy_mod
from usage_controller.history import Forecast
from usage_controller.scoring import Account, Usage, decide

NOW = datetime(2026, 10, 20, 19, 0, tzinfo=timezone.utc)
H = timedelta(hours=1)


def acct(name, five_used, five_in, week_used, week_in):
    usage = Usage(five_used, NOW + five_in, week_used, NOW + week_in)
    return Account(name=name, provider="claude", alias=name, usage=usage)


def policy(mode="preferred", **plan):
    p = copy.deepcopy(policy_mod.DEFAULTS)
    p["aliases"] = {"gmail": "gmail", "home": "home"}
    p["first_choice"]["claude"] = "gmail,home"
    p["weekly_choice"]["claude"] = "gmail=home"
    p["order_mode"]["claude"] = mode
    p["preferred_order"].update(plan)
    return p


def flat(per_hour, seen=200):
    return Forecast(seen, [per_hour] * 24)


def accounts():
    # Live 2026-10-20: Home's week ends Thursday with 29% left, Gmail's Saturday with 23%.
    return [acct("gmail", 0, 5 * H, 77, 81 * H), acct("home", 0, 5 * H, 71, 45 * H)]


class PreferredOrder(unittest.TestCase):
    def test_light_use_moves_to_the_account_that_would_waste(self):
        d = decide("claude", accounts(), policy(), {}, NOW, flat(0.5))
        self.assertEqual(d.preferred, "home")
        self.assertIn("would expire unused", d.reason)
        # So little use that Home never gets through it: first until its week ends.
        self.assertIn("until its week ends Thu", d.reason)

    def test_says_when_the_rescue_account_gives_way(self):
        # 0.8%/h: Gmail alone cannot reach Home's 29% in time, so Home goes
        # first until the rest of it is forecast to be used, then Gmail.
        d = decide("claude", accounts(), policy(), {}, NOW, flat(0.8))
        self.assertEqual(d.preferred, "home")
        self.assertRegex(d.reason, r"^until about \w{3} \d\d:00, then gmail\. Otherwise about \d+% of home's")

    def test_heavy_use_keeps_your_order(self):
        # Everything gets used anyway: no reason to leave Gmail.
        d = decide("claude", accounts(), policy(), {}, NOW, flat(3.0))
        self.assertEqual(d.preferred, "gmail")

    def test_strict_mode_ignores_the_forecast(self):
        d = decide("claude", accounts(), policy("strict"), {}, NOW, flat(0.5))
        self.assertEqual(d.preferred, "gmail")

    def test_learns_before_it_departs_from_your_order(self):
        d = decide("claude", accounts(), policy(), {}, NOW, flat(0.5, seen=10))
        self.assertEqual(d.preferred, "gmail")
        self.assertIn("learning your usage (10 of 72 h)", d.reason)

    def test_keeps_the_rescue_account_until_under_keep_pct(self):
        p = policy(waste_pct=1000, keep_pct=0)
        self.assertEqual(decide("claude", accounts(), p, {}, NOW, flat(0.5)).preferred, "gmail")
        self.assertEqual(decide("claude", accounts(), p, {"preferred": "home"}, NOW, flat(0.5)).preferred, "home")

    def test_waits_for_a_sooner_ending_week_before_switching(self):
        # 2026-11-05 17:00: Home's week had just reset (100% left, ends in a
        # week); Gmail had 25% left ending in 36 h. Gmail first until its
        # reset, then Home, wastes nothing; Home at once wasted Gmail's 25%.
        fresh = [acct("gmail", 0, 5 * H, 75, 36 * H), acct("home", 0, 5 * H, 0, 168 * H)]
        d = decide("claude", fresh, policy(), {"preferred": "home"}, NOW, flat(1.1))
        self.assertEqual(d.preferred, "gmail")
        self.assertIn("home first from", d.reason)

    def test_switches_once_the_sooner_week_has_reset(self):
        # Saturday after Gmail's reset: Home's week now ends first.
        after = [acct("gmail", 0, 5 * H, 0, 168 * H), acct("home", 0, 5 * H, 10, 132 * H)]
        d = decide("claude", after, policy(), {"preferred": "gmail"}, NOW, flat(1.1))
        self.assertEqual(d.preferred, "home")
        self.assertIn("until about", d.reason)

    def test_waiting_works_for_any_number_of_accounts_and_names(self):
        # Three accounts with other names. Once work's week refills it would
        # take everything again, so home is at risk too: work, then home, then
        # spare, each waiting for the sooner week.
        p = policy()
        p["aliases"] = {n: n for n in ("work", "home", "spare")}
        p["first_choice"]["claude"] = "work,home,spare"
        p["weekly_choice"]["claude"] = ""
        trio = [Account(name=n, provider="claude", alias=n, usage=Usage(0, NOW + 5 * H, used, NOW + ends))
                for n, used, ends in (("work", 85, 20 * H), ("home", 80, 40 * H), ("spare", 0, 168 * H))]
        d = decide("claude", trio, p, {"preferred": "spare"}, NOW, flat(1.1))
        self.assertEqual(d.preferred, "work")
        self.assertIn("home first from", d.reason)
        self.assertIn("work's week resets", d.reason)
        later = [Account(name=n, provider="claude", alias=n, usage=Usage(0, NOW + 5 * H, used, NOW + ends))
                 for n, used, ends in (("work", 0, 168 * H), ("home", 82, 20 * H), ("spare", 10, 148 * H))]
        self.assertEqual(decide("claude", later, p, {"preferred": "work"}, NOW, flat(1.1)).preferred, "home")

    def test_never_picks_an_account_low_on_its_5_hour_window(self):
        low_home = [acct("gmail", 0, 5 * H, 77, 81 * H), acct("home", 90, 4 * H, 71, 45 * H)]
        self.assertEqual(decide("claude", low_home, policy(), {}, NOW, flat(0.5)).preferred, "gmail")


class Planner(unittest.TestCase):
    def ranked(self, week_left, week_in, five_left=100):
        from usage_controller.scoring import classify
        return [classify(acct("a", 100 - five_left, 5 * H, 100 - week_left, week_in), policy_mod.DEFAULTS, NOW)]

    def test_leftover_is_what_demand_does_not_reach(self):
        self.assertAlmostEqual(planner.waste(self.ranked(50, 24 * H), flat(1.0), 30, NOW)["a"], 26.0, delta=0.5)
        self.assertEqual(planner.waste(self.ranked(10, 24 * H), flat(1.0), 30, NOW)["a"], 0.0)

    def test_no_use_wastes_everything(self):
        self.assertEqual(planner.waste(self.ranked(40, 24 * H), flat(0.0), 30, NOW)["a"], 40.0)

    def test_five_hour_windows_cap_how_fast_a_week_can_be_used(self):
        # 10%/h of demand, but a 5-hour window holds only 11% of the week.
        left = planner.waste(self.ranked(100, 24 * H), flat(10.0), 0, NOW)["a"]
        self.assertGreater(left, 40)


    def test_handback_is_the_hour_the_rescue_ends(self):
        from usage_controller.scoring import classify
        p = policy()
        gmail, home = (classify(a, p, NOW) for a in accounts())
        f = flat(0.8)
        back = planner.handback([gmail, home], f, 30, NOW, "home", 1)
        self.assertIsNotNone(back)
        self.assertTrue(NOW < back < home.week_reset)
        self.assertGreaterEqual(planner.waste([gmail, home], f, 30, NOW)["home"], 1)
        self.assertIsNone(planner.handback([gmail, home], flat(0.1), 30, NOW, "home", 1))


class History(unittest.TestCase):
    def read(self, h, week_used, five_used=0, at=NOW, week_in=48 * H):
        account = Account(name="a.json", provider="claude",
                          usage=Usage(five_used, at + 3 * H, week_used, NOW + week_in))
        history.record(h, [account], at)

    def test_counts_use_below_the_lowest_reading_only(self):
        h = {}
        self.read(h, 20)                                 # first reading: nothing used yet
        self.read(h, 23, at=NOW + 10 * timedelta(minutes=1))
        self.read(h, 22, at=NOW + 20 * timedelta(minutes=1))   # jitter back up: ignored
        self.read(h, 25, at=NOW + 30 * timedelta(minutes=1))
        self.assertEqual(h["hours"]["claude"], {"2026-10-20T19": 5.0})

    def test_a_reset_starts_a_new_window_without_counting(self):
        h = {}
        self.read(h, 90)
        self.read(h, 2, at=NOW + H, week_in=7 * 24 * H)
        self.read(h, 4, at=NOW + 2 * H, week_in=7 * 24 * H)
        self.assertEqual(sum(h["hours"]["claude"].values()), 2.0)

    def test_forecast_averages_observed_hours(self):
        h = {"hours": {"claude": {"2026-10-18T19": 4.0, "2026-10-19T19": 2.0, "2026-10-19T03": 0.0,
                                  "2026-10-20T19": 9.0}}}            # the running hour is left out
        f = history.forecast(h, "claude", NOW)
        self.assertEqual(f.hours_seen, 3)
        self.assertEqual(f.demand(datetime(2026, 10, 21, 19, 30, tzinfo=timezone.utc)), 3.0)
        self.assertEqual(f.demand(datetime(2026, 10, 21, 3, 30, tzinfo=timezone.utc)), 0.0)
        self.assertEqual(f.demand(datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)), 2.0)  # unseen: overall mean

    def test_five_hour_cost_from_recorded_use(self):
        h = {"accounts": {"a.json": {"provider": "claude", "week_total": 22.0, "five_total": 200.0},
                          "b.json": {"provider": "claude", "week_total": 5.0, "five_total": 50.0}}}
        f = history.forecast(h, "claude", NOW)
        self.assertEqual(f.cost("a.json"), 11.0)
        self.assertEqual(f.cost("b.json"), history.DEFAULT_FIVE_HOUR_COST)   # too little use to tell


class OrderModeSetting(unittest.TestCase):
    def test_dashboard_value_is_strict_or_preferred(self):
        p = copy.deepcopy(policy_mod.DEFAULTS)
        ignored = policy_mod.apply_dashboard(p, {"order_mode_claude": "preferred", "order_mode_codex": "loose"})
        self.assertEqual(p["order_mode"], {"claude": "preferred", "codex": "strict"})
        self.assertEqual(ignored, ["order_mode_codex"])

    def test_validation(self):
        p = copy.deepcopy(policy_mod.DEFAULTS)
        p["order_mode"]["claude"] = "sometimes"
        with self.assertRaises(ValueError):
            policy_mod.validate(p)


if __name__ == "__main__":
    unittest.main()
