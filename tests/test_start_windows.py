"""Starting 5-hour windows with a tiny message (start_windows.py)."""
import argparse
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from tests.fixtures import sample_policy
from usage_controller import cli, controller, localtime, start_windows, status_page
from usage_controller import policy as policy_mod
from usage_controller.mgmt import ManagementError
from usage_controller.scoring import Account, Usage

NOW = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)      # Monday 10:00 in Berlin
H = timedelta(hours=1)


class API:
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def send_tiny(self, name, model):
        self.sent.append((name, model))
        if self.fail:
            raise ManagementError(self.fail)


def account(five=0.0, reset=None, week=20.0, week_reset=NOW + 72 * H, provider="claude", at=NOW, **more):
    alias = more.pop("alias", "claude-work" if provider == "claude" else "codex-plus")
    return Account(name=alias + ".json", provider=provider, alias=alias, priority=10, **{
        "disabled": False, "held": False, "cooling": False, "auth_failure": None, **more},
        usage=Usage(five, reset, week, week_reset, False, "live", at, None))


class Base(unittest.TestCase):
    def setUp(self):
        self.policy, self.state, self.api = sample_policy(), {}, API()
        patcher = mock.patch.object(localtime, "LOCAL", ZoneInfo("Europe/Berlin"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_at(self, now, *accounts):
        before = len(self.api.sent)
        start_windows.run(self.api, self.policy, self.state, list(accounts), now)
        return len(self.api.sent) - before


class WheneverNoneIsRunning(Base):
    def test_on_by_default_with_the_smallest_model_at_low_effort(self):
        self.assertEqual(self.run_at(NOW, account()), 1)
        self.assertEqual(self.api.sent, [("claude-work.json", "claude-haiku-5-5(low)")])

    def test_one_message_per_window(self):
        self.assertEqual(self.run_at(NOW, account(20, NOW + H)), 0)
        self.assertEqual(self.run_at(NOW + H, account(20, NOW + H)), 1)            # the moment it ended
        # An older reading still says none is running, for as long as it likes.
        for minutes in (1, 30, 299):
            self.assertEqual(self.run_at(NOW + H + timedelta(minutes=minutes), account()), 0)
        # Claude's windows end on the hour, sooner than five hours after the message.
        seen = account(0, NOW + 5 * H)
        self.assertEqual(self.run_at(NOW + 2 * H, seen), 0)
        self.assertEqual(self.run_at(NOW + 5 * H, seen), 1)

    def test_accounts_that_cannot_use_it_are_left_alone(self):
        for more in ({"disabled": True}, {"disabled": True, "held": True}, {"cooling": True}, {"auth_failure": "x"},
                     {"week": 100.0}, {"five": None}):
            with self.subTest(more):
                self.assertEqual(self.run_at(NOW, account(**more)), 0)
        nothing = account()
        nothing.usage = None
        self.assertEqual(self.run_at(NOW, nothing), 0)
        self.assertEqual(self.run_at(NOW, account(week=100.0, week_reset=NOW)), 1)  # a new week began

    def test_a_full_allowance_kept_for_later_is_not_spoiled(self):
        limit = self.policy["limits"]["claude-work"]
        limit["five_hour"] = {**policy_mod.window_settings(limit, "five_hour"), "pace_until": (NOW + 4 * H).isoformat()}
        self.assertEqual(self.run_at(NOW, account()), 0)
        limit["five_hour"]["pace_until"] = (NOW + 6 * H).isoformat()
        self.assertEqual(self.run_at(NOW, account()), 1)

    def test_off_switches(self):
        for option in ("start-windows", "controller"):
            policy = self.policy = sample_policy()
            policy_mod.set_switch(policy, option, False)
            self.assertEqual(self.run_at(NOW, account()), 0)

    def test_failures_wait_longer_each_time_and_are_said(self):
        self.api.fail = "POST /credentials/verify: HTTP 429"
        names = {"claude-work.json": "claude-work"}
        now = NOW
        for minutes in (15, 30, 60, 120, 240, 300, 300):
            self.assertEqual(self.run_at(now, account()), 1)
            self.assertEqual(self.run_at(now + timedelta(minutes=minutes - 1), account()), 0)
            self.assertIn("next try", start_windows.problems(self.policy, self.state, names, now)[0])
            now += timedelta(minutes=minutes)
        self.api.fail = None
        self.assertEqual(self.run_at(now, account()), 1)
        self.assertEqual(start_windows.problems(self.policy, self.state, names, now), [])
        self.assertNotIn("failures", self.state["window_starts"]["claude-work.json"])


class Codex(Base):
    def test_an_unstarted_window_names_a_reset_five_hours_ahead(self):
        self.assertEqual(self.run_at(NOW, account(0, NOW + 5 * H, provider="codex")), 1)
        self.assertEqual(self.api.sent, [("codex-plus.json", "gpt-6-luna(low)")])
        self.assertEqual(self.run_at(NOW + H, account(0, NOW + 6 * H, provider="codex", at=NOW + H)), 0)
        self.state = {}
        self.assertEqual(self.run_at(NOW, account(1, NOW + 5 * H, provider="codex")), 0)
        self.assertEqual(self.run_at(NOW, account(0, NOW + 4 * H, provider="codex")), 0)

    def test_a_monthly_plan_has_no_five_hour_window(self):
        month = NOW + 600 * H
        self.assertEqual(self.run_at(NOW, account(0, month, 0, month, provider="codex")), 0)
        self.assertEqual(self.run_at(NOW, account(0, None, 0, None, provider="codex")), 0)


class OnceADay(Base):
    def setUp(self):
        super().setUp()
        self.policy["rules"]["start_windows"].update(when="daily", time="07:00")
        self.seven = datetime(2027, 1, 4, 6, 0, tzinfo=timezone.utc)

    def test_starts_at_the_time_and_only_once(self):
        self.assertEqual(self.run_at(self.seven - timedelta(minutes=1), account()), 0)
        self.assertEqual(self.run_at(self.seven, account()), 1)
        opened = account(3, self.seven + 5 * H)
        self.assertEqual(self.run_at(self.seven + H, opened), 0)
        for hours in (5, 9, 23):                                   # nothing running later that day
            self.assertEqual(self.run_at(self.seven + hours * H, opened), 0)
        self.assertEqual(self.run_at(self.seven + 24 * H, opened), 1)

    def test_waits_for_a_window_still_running(self):
        night = account(40, self.seven + 2 * H)
        self.assertEqual(self.run_at(self.seven, night), 0)
        self.assertEqual(self.run_at(self.seven + 2 * H, night), 1)

    def test_a_window_you_just_began_is_todays(self):
        own = account(1, self.seven + 5 * H)
        self.assertEqual(self.run_at(self.seven + timedelta(minutes=1), own), 0)
        self.assertEqual(self.run_at(self.seven + 5 * H - timedelta(minutes=1), account()), 0)

    def test_a_missed_time_is_made_up_for_five_hours_only(self):
        self.assertEqual(self.run_at(self.seven + 6 * H, account()), 0)
        self.assertEqual(self.run_at(self.seven + 4 * H, account()), 1)

    def test_the_day_starts_at_local_time_also_across_the_clock_change(self):
        zone = localtime.LOCAL
        for now, want in (((2027, 3, 28, 12), (2027, 3, 28, 7)), ((2027, 3, 28, 1), (2027, 3, 27, 7))):
            got = start_windows.day_start("07:00", datetime(*now, tzinfo=zone))
            self.assertEqual(got, datetime(*want, tzinfo=zone))


class Settings(unittest.TestCase):
    def test_dashboard_values(self):
        policy = sample_policy()
        bad = {"start_windows_when": "always", "start_windows_time": "7:00", "start_windows": "yes"}
        self.assertEqual(sorted(policy_mod.apply_dashboard(policy, bad)), sorted(bad))
        for time in ("24:00", "07:60", "", 7, "07:00\n"):
            self.assertIsNone(policy_mod._coerce("start_windows_time", time), time)
        good = {"start_windows_when": "daily", "start_windows_time": "23:59", "start_windows": False}
        self.assertEqual(policy_mod.apply_dashboard(policy, good), [])
        self.assertEqual({k: policy_mod.dashboard_values(policy)[k] for k in good}, good)
        self.assertEqual(policy_mod.dashboard_field("start-windows", "time"), "start_windows_time")
        policy_mod.set_value(policy, "start-windows.time", "06:30")
        policy_mod.validate(policy)
        policy_mod.set_value(policy, "start-windows.when", "never")
        with self.assertRaises(ValueError):
            policy_mod.validate(policy)

    def test_card(self):
        policy = sample_policy()
        card = lambda *a: status_page.options(policy, None, *a)[-1]
        self.assertIn("day and night", card()["detail"])
        self.assertEqual(card(["claude-work: the message failed."])["note"], "claude-work: the message failed.")
        policy["rules"]["start_windows"].update(when="daily", time="21:30")
        self.assertIn("around 02:30", card()["detail"])
        policy_mod.set_switch(policy, "start-windows", False)
        self.assertIn("your first message", card()["detail"])


class InARun(unittest.TestCase):
    def test_only_after_a_poll_and_its_record_is_kept(self):
        policy, api = sample_policy(), API()
        policy["usage_refresh_seconds"] = 60
        controller.save_state({})
        seen = {}
        def cycle(policy, dry_run, observations=None, poll_state=None, **_):
            seen.update(poll_state or {})
            return {}
        for due in (True, False):
            args = argparse.Namespace(dry_run=False, settings_only=False, scheduled=True)
            with mock.patch.object(controller, "deferring_unit", return_value=None), \
                    mock.patch.object(controller, "now_utc", return_value=NOW), \
                    mock.patch.object(controller, "poll_due", return_value=due), \
                    mock.patch.object(controller, "collect", return_value=([account()], {})), \
                    mock.patch.object(controller, "cycle", cycle), \
                    mock.patch.object(cli, "Management", return_value=api), \
                    mock.patch.object(cli, "load_policy", return_value=(policy, "dashboard")), \
                    mock.patch.object(cli.reset_watch, "run_due", return_value={}), \
                    mock.patch.multiple(cli, apply_rename_request=mock.DEFAULT, apply_banked_request=mock.DEFAULT,
                                        apply_switch_requests=mock.DEFAULT, name_new_accounts=mock.DEFAULT,
                                        use_expiring_banked=mock.DEFAULT), \
                    mock.patch.object(status_page, "build", return_value={}), \
                    mock.patch.object(status_page, "write"):
                cli.run_cycle(args, policy, "dashboard")
            self.assertEqual(len(api.sent), 1)
        self.assertTrue(seen["window_starts"]["claude-work.json"]["ok"])


if __name__ == "__main__":
    unittest.main()
