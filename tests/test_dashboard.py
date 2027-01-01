from datetime import datetime, timezone
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from usage_controller import cli, controller, policy as policy_mod, status_page
from tests.fixtures import sample_policy
from tests.test_usage_and_controller import BODIES, NOW, FakeAPI, files


class DashboardFields(unittest.TestCase):
    def test_first_choice_validates_aliases_and_can_be_cleared(self):
        p = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(p, {'first_choice_claude': 'claude-work'}), [])
        self.assertEqual(p['first_choice']['claude'], 'claude-work')
        for invalid in ('unknown-account', True, 123, ['claude-work']):
            self.assertEqual(policy_mod.apply_dashboard(p, {'first_choice_claude': invalid}), ['first_choice_claude'])
            self.assertEqual(p['first_choice']['claude'], 'claude-work')
        self.assertEqual(policy_mod.apply_dashboard(p, {'first_choice_claude': 'claude-work, claude-gmail,claude-work'}), [])
        self.assertEqual(p['first_choice']['claude'], 'claude-work,claude-gmail')
        self.assertEqual(policy_mod.order_of(p, 'claude'), [['claude-work'], ['claude-gmail']])
        self.assertEqual(policy_mod.apply_dashboard(p, {'first_choice_claude': 'claude-work,nobody'}), ['first_choice_claude'])
        self.assertEqual(policy_mod.apply_dashboard(p, {'first_choice_claude': ''}), [])
        self.assertEqual(p['first_choice']['claude'], '')

    def test_weekly_order_keeps_shared_places(self):
        p = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(p, {'weekly_choice_claude': ' claude-gmail = claude-work ,claude-gmail'}), [])
        self.assertEqual(p['weekly_choice']['claude'], 'claude-gmail=claude-work')
        self.assertEqual(policy_mod.order_of(p, 'claude', 'weekly_choice'), [['claude-gmail', 'claude-work']])
        self.assertTrue(policy_mod.manual_order(p, 'claude'))
        self.assertEqual(policy_mod.apply_dashboard(p, {'weekly_choice_claude': 'claude-work=nobody'}), ['weekly_choice_claude'])
        self.assertEqual(policy_mod.dashboard_field('weekly_choice', 'claude', p), 'weekly_choice_claude')

    def test_headroom_grace_minutes_field(self):
        p = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(p, {'five_hour_reset_grace_minutes': 20,
                                                        'five_hour_min_remaining_pct': 30}), [])
        self.assertEqual(p['rules']['five_hour_headroom'], {'enabled': True, 'min_remaining_pct': 30, 'reset_grace_minutes': 20})
        for bad in (301, -1, 2.5, True, '20'):
            self.assertEqual(policy_mod.apply_dashboard(p, {'five_hour_reset_grace_minutes': bad}), ['five_hour_reset_grace_minutes'])
        self.assertEqual(policy_mod.dashboard_values(p)['five_hour_reset_grace_minutes'], 20)
        head = next(o for o in status_page.options(p) if o['field'] == 'five_hour_headroom')
        self.assertEqual([(i['field'], i['value']) for i in head['inputs']],
                         [('five_hour_min_remaining_pct', 30), ('five_hour_reset_grace_minutes', 20)])

    def test_anti_flapping_fields_and_defaults_for_reset(self):
        p = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(p, {'anti_flapping_margin_pct': 150,
                                                        'anti_flapping_min_interval_minutes': 0}), [])
        self.assertEqual(p['rules']['anti_flapping'], {'enabled': True, 'min_interval_minutes': 0, 'margin_pct': 150})
        self.assertEqual(policy_mod.apply_dashboard(p, {'anti_flapping_margin_pct': 201}), ['anti_flapping_margin_pct'])
        flap = next(o for o in status_page.options(p) if o['field'] == 'anti_flapping')
        self.assertEqual([(i['value'], i['default']) for i in flap['inputs']], [(150, 25), (0, 60)])
        head = next(o for o in status_page.options(p) if o['field'] == 'five_hour_headroom')
        self.assertEqual([i['default'] for i in head['inputs']], [30, 15])

    def test_overlay_valid_values_and_ignore_bad_ones(self):
        p = sample_policy()
        ignored = policy_mod.apply_dashboard(p, {
            "limit_claude_work": True, "limit_claude_work_pct": 20,
            "controller": "yes", "five_hour_min_remaining_pct": 150,
            "limit_codex_plus_pct": True, "anti_flapping": False,
            "enabled": True, "priority": 0,  # host-owned plugin fields, not ours
        })
        self.assertTrue(p["limits"]["claude-work"]["enabled"])
        self.assertEqual(p["limits"]["claude-work"]["min_remaining_pct"], 20)
        self.assertFalse(p["rules"]["anti_flapping"]["enabled"])
        self.assertTrue(p["enabled"])  # "yes" ignored, default kept
        self.assertEqual(p["rules"]["five_hour_headroom"]["min_remaining_pct"], 30)  # default kept
        self.assertEqual(sorted(ignored), ["controller", "five_hour_min_remaining_pct",
                                           "limit_codex_plus_pct"])
        policy_mod.validate(p)

    def test_whole_float_accepted_for_numbers(self):
        p = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(p, {"limit_claude_work_pct": 10.0}), [])
        self.assertEqual(p["limits"]["claude-work"]["min_remaining_pct"], 10)
        self.assertEqual(policy_mod.apply_dashboard(p, {"limit_claude_work_pct": 10.5}),
                         ["limit_claude_work_pct"])

    def test_values_round_trip(self):
        p = sample_policy()
        values = policy_mod.dashboard_values(p)
        self.assertEqual(set(values), set(policy_mod.dashboard_fields(p)))
        q = sample_policy()
        self.assertEqual(policy_mod.apply_dashboard(q, values), [])
        self.assertEqual(policy_mod.dashboard_values(q), values)
        for alias in p["limits"]:
            for window in policy_mod.WINDOWS:
                self.assertEqual(policy_mod.window_settings(p["limits"][alias], window),
                                 policy_mod.window_settings(q["limits"][alias], window))

    def test_independent_windows_override_legacy_values(self):
        p = sample_policy()
        policy_mod.apply_dashboard(p, {"limit_claude_work": True, "limit_claude_work_pct": 17,
                                      "limit_claude_work_weekly": False,
                                      "limit_claude_work_five_hour_pct": 25})
        limit = p["limits"]["claude-work"]
        self.assertEqual(policy_mod.window_settings(limit, "five_hour"), {"enabled": True, "min_remaining_pct": 25, "pace": False, "pace_until": "", "pace_tolerance_pct": 5})
        self.assertEqual(policy_mod.window_settings(limit, "weekly"), {"enabled": False, "min_remaining_pct": 17, "pace": False, "pace_until": "", "pace_tolerance_pct": 5})
        policy_mod.validate(p)
        limit["weekly"]["min_remaining_pct"] = 101
        with self.assertRaises(ValueError):
            policy_mod.validate(p)

    def test_cli_names_map_to_fields(self):
        sample = sample_policy()
        def f(option, setting=""):
            return policy_mod.dashboard_field(option, setting, sample)
        self.assertEqual(f("controller"), "controller")
        self.assertEqual(f("reset-overrides"), "reset_overrides")
        self.assertEqual(f("limits", "claude-work.enabled"), "limit_claude_work")
        self.assertEqual(f("limits", "claude-work.min_remaining_pct"), "limit_claude_work_pct")
        self.assertEqual(f("five-hour-headroom", "min_remaining_pct"), "five_hour_min_remaining_pct")
        self.assertEqual(f("anti-flapping", "margin_pct"), "anti_flapping_margin_pct")
        self.assertIsNone(f("expiring-weekly-first", "min_hours"))  # file-only setting
        self.assertEqual(f("session-hold"), "session_hold")
        self.assertEqual(f("session-hold", "minutes"), "session_hold_minutes")
        self.assertEqual(f("banked-auto-use"), "banked_auto_use")
        self.assertIsNone(f("teleport"))

    def test_conversation_hold_card_shows_the_proxy_value(self):
        policy = sample_policy()
        card = next(o for o in status_page.options(policy, {"affinity": True, "ttl": "1h"})
                    if o["field"] == "session_hold")
        self.assertFalse(card["on"])
        self.assertEqual(card["inputs"][0]["field"], "session_hold_minutes")
        self.assertEqual(card["inputs"][0]["default"], 10)
        self.assertIn("Proxy now: 1 h.", card["note"])
        policy["rules"]["session_hold"] = {"enabled": True, "minutes": 10}
        card = next(o for o in status_page.options(policy, {"affinity": True, "ttl": "10m"})
                    if o["field"] == "session_hold")
        self.assertIn("Proxy now: 10 min.", card["note"])
        card = next(o for o in status_page.options(policy, {"affinity": False, "ttl": "10m"})
                    if o["field"] == "session_hold")
        self.assertIn("affinity is off", card["note"])
        self.assertIsNone(policy_mod._coerce("session_hold_minutes", 0))
        self.assertEqual(policy_mod._coerce("session_hold_minutes", 10080), 10080)

    def test_plugin_declares_the_same_fields(self):
        source = (Path(__file__).resolve().parents[1] / "plugin/usage-routing/main.go").read_text()
        for field in policy_mod.DASHBOARD_FIELDS:
            if field == "usage_refresh_request":
                continue  # Internal nonce for Update usage now, not a form setting.
            self.assertIn(f'{{"{field}", ', source)


class FakeMgmt:
    def __init__(self, values):
        self.values, self.patches = values, []

    def plugin_config(self, plugin_id):
        return copy.deepcopy(self.values)

    def patch_plugin_config(self, plugin_id, values):
        self.patches.append((plugin_id, values))


class LoadPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "policy.json"
        patcher = mock.patch.object(policy_mod, "POLICY_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        policy_mod.save(sample_policy(), self.path)

    def run_with(self, values, command="run"):
        fake = FakeMgmt(values)
        with mock.patch.object(cli, "Management", lambda **kw: fake), \
             mock.patch.object(policy_mod, "load", lambda path=None: sample_policy()):
            return cli.load_policy(command), fake

    def test_dashboard_wins(self):
        (policy, source), _ = self.run_with({"limit_claude_work": True})
        self.assertEqual(source, "dashboard")
        self.assertTrue(policy["limits"]["claude-work"]["enabled"])

    def test_missing_dashboard_config_falls_back(self):
        (policy, source), _ = self.run_with(None)
        self.assertEqual(source, "policy file")
        self.assertFalse(policy["limits"]["claude-work"]["enabled"])

    def test_switch_writes_dashboard_and_file(self):
        fake = FakeMgmt({})
        with mock.patch.object(cli, "Management", lambda **kw: fake):
            p = policy_mod.load(self.path)
            cli.cmd_switch(mock.Mock(option="reset-overrides"), p, True)
            cli.cmd_set(mock.Mock(key="five-hour-headroom.min_remaining_pct", value="12"), p)
            cli.cmd_limit(mock.Mock(account="claude-work", setting=["on", "20"]), p)
            cli.cmd_set(mock.Mock(key="first_choice.claude", value="claude-work"), p)
        self.assertEqual(fake.patches, [("usage-routing", {"reset_overrides": True}),
                                        ("usage-routing", {"five_hour_min_remaining_pct": 12}),
                                        ("usage-routing", {"limit_claude_work": True, "limit_claude_work_pct": 20,
                                            "limit_claude_work_five_hour": True, "limit_claude_work_five_hour_pct": 20,
                                            "limit_claude_work_weekly": True, "limit_claude_work_weekly_pct": 20}),
                                        ('usage-routing', {'first_choice_claude': 'claude-work'})])
        saved = json.loads(self.path.read_text())
        self.assertTrue(saved["rules"]["reset_overrides"]["enabled"])
        self.assertEqual(saved["limits"]["claude-work"], {"enabled": True, "min_remaining_pct": 20})
        with mock.patch.object(cli, "Management", lambda **kw: fake), self.assertRaises(ValueError):
            cli.cmd_set(mock.Mock(key="five-hour-headroom.min_remaining_pct", value="140"), p)
        with mock.patch.object(cli, "Management", lambda **kw: fake), self.assertRaises(ValueError):
            cli.cmd_limit(mock.Mock(account="claude-work", setting=["140"]), p)
        with mock.patch.object(cli, "Management", lambda **kw: fake), self.assertRaises(ValueError):
            cli.cmd_limit(mock.Mock(account="nobody", setting=["on"]), p)

    def test_cli_window_edit_leaves_other_window_unchanged(self):
        p = policy_mod.load(self.path)
        policy_mod.apply_dashboard(p, {"limit_claude_work_weekly": True, "limit_claude_work_weekly_pct": 9})
        fake = FakeMgmt({})
        with mock.patch.object(cli, "Management", lambda **kw: fake):
            cli.cmd_limit(cli.build_parser().parse_args(["limit", "claude-work", "on", "24", "--window", "five_hour"]), p)
        self.assertEqual(fake.patches, [("usage-routing", {"limit_claude_work_five_hour": True,
                                                          "limit_claude_work_five_hour_pct": 24})])
        self.assertEqual(policy_mod.window_settings(p["limits"]["claude-work"], "weekly"),
                         {"enabled": True, "min_remaining_pct": 9, "pace": False, "pace_until": "", "pace_tolerance_pct": 5})

    def test_limit_until_sets_the_weekly_window_by_default(self):
        p = sample_policy()
        fake = FakeMgmt({})
        with mock.patch.object(cli, "Management", lambda **kw: fake), \
                mock.patch.object(cli, "until_value", lambda text: "2030-01-02T07:00+01:00"):
            cli.cmd_limit(cli.build_parser().parse_args(["limit", "claude-work", "until", "07:00"]), p)
        self.assertEqual(fake.patches, [("usage-routing", {"limit_claude_work_weekly_pace_until": "2030-01-02T07:00+01:00"})])
        self.assertEqual(p["limits"]["claude-work"]["weekly"]["pace_until"], "2030-01-02T07:00+01:00")
        self.assertEqual(policy_mod.window_settings(p["limits"]["claude-work"], "five_hour")["pace_until"], "")
        policy_mod.validate(p)

    def test_limit_until_full_sets_both_windows(self):
        p = sample_policy()
        fake = FakeMgmt({})
        at = "2030-01-02T07:00+01:00"
        with mock.patch.object(cli, "Management", lambda **kw: fake), \
                mock.patch.object(cli, "until_value", lambda text: at):
            cli.cmd_limit(cli.build_parser().parse_args(["limit", "claude-work", "until", "07:00", "full"]), p)
            with self.assertRaises(ValueError):
                cli.cmd_limit(cli.build_parser().parse_args(["limit", "claude-work", "pace", "full"]), p)
        self.assertEqual(fake.patches, [("usage-routing", {"limit_claude_work_weekly_pace_until": at}),
                                        ("usage-routing", {"limit_claude_work_five_hour_pace_until": at})])
        now = datetime(2030, 1, 1, 20, 0, tzinfo=timezone.utc)
        text = status_page.limit_text(p, "claude-work", now)
        self.assertIn("5h", text)
        self.assertIn("100% at Wed 07:00", text)
        self.assertIn("week", text)
        self.assertIn("free until Wed 07:00", text)
        self.assertTrue(status_page.limit_controls(p, "claude-work", "five_hour", now)["full"])
        self.assertFalse(status_page.limit_controls(p, "claude-work", "weekly", now)["full"])

    def test_limit_points_sets_the_pace_tolerance(self):
        p = sample_policy()
        fake = FakeMgmt({})
        with mock.patch.object(cli, "Management", lambda **kw: fake):
            cli.cmd_limit(cli.build_parser().parse_args(
                ["limit", "claude-work", "--window", "weekly", "pace", "points", "12"]), p)
        self.assertEqual(fake.patches, [("usage-routing", {"limit_claude_work_weekly_pace": True,
                                                          "limit_claude_work_weekly_pace_pct": 12})])
        self.assertIn("week pace +12", status_page.limit_text(p, "claude-work"))
        for bad in (["points", "101"], ["points"], ["points", "x"]):
            with self.assertRaises(ValueError):
                cli.cmd_limit(cli.build_parser().parse_args(["limit", "claude-work", *bad]), p)
        policy_mod.apply_dashboard(p, {"limit_claude_work_weekly_pace_pct": 150})
        self.assertEqual(p["limits"]["claude-work"]["weekly"]["pace_tolerance_pct"], 12)
        policy_mod.validate(p)

    def test_only_command_and_dashboard_fields(self):
        p = sample_policy()
        p["aliases"] = {"claude-work": "claude-work.json", "codex-plus": "codex-plus.json"}
        fake = FakeMgmt({})
        with mock.patch.object(cli, "Management", lambda **kw: fake):
            cli.cmd_only(cli.build_parser().parse_args(["only", "claude-work", "until", "used", "up"]), p)
            self.assertEqual(fake.patches[-1], ("usage-routing", {"only_claude": "claude-work",
                                                                 "only_claude_until": "used-up"}))
            cli.cmd_only(cli.build_parser().parse_args(["only", "off"]), p)
            self.assertEqual(fake.patches[-1], ("usage-routing", {"only_claude": "", "only_claude_until": ""}))
            with self.assertRaises(ValueError):
                cli.cmd_only(cli.build_parser().parse_args(["only", "nobody"]), p)
        ignored = policy_mod.apply_dashboard(p, {"only_codex": "claude-work", "only_claude": "claude-work",
                                                 "only_claude_until": "2030-01-01T07:00:00Z"})
        self.assertEqual(ignored, ["only_codex"])                   # not a Codex account
        self.assertEqual(p["only"]["claude"], {"account": "claude-work", "until": "2030-01-01T07:00+00:00"})
        policy_mod.validate(p)

    def test_until_value(self):
        from datetime import datetime, timezone
        from usage_controller import localtime
        with mock.patch.object(localtime, "LOCAL", timezone.utc):
            now = datetime(2030, 1, 1, 22, 30, tzinfo=timezone.utc)
            self.assertEqual(cli.until_value("07:00", now), "2030-01-02T07:00+00:00")
            self.assertEqual(cli.until_value("23:15", now), "2030-01-01T23:15+00:00")
            self.assertEqual(cli.until_value("2030-01-03T06:00", now), "2030-01-03T06:00+00:00")
            self.assertEqual(cli.until_value("off", now), "")
            for bad in ("25:00", "tomorrow", "2029-12-31T07:00"):
                with self.assertRaises(ValueError):
                    cli.until_value(bad, now)

    def test_dashboard_until_field_is_normalised_or_ignored(self):
        p = sample_policy()
        ignored = policy_mod.apply_dashboard(p, {"limit_claude_work_weekly_pace_until": "2030-01-02T06:00:00.000Z",
                                                 "limit_claude_work_five_hour_pace_until": "07:00"})
        self.assertEqual(p["limits"]["claude-work"]["weekly"]["pace_until"], "2030-01-02T06:00+00:00")
        self.assertEqual(ignored, ["limit_claude_work_five_hour_pace_until"])
        policy_mod.apply_dashboard(p, {"limit_claude_work_weekly_pace_until": ""})
        self.assertEqual(p["limits"]["claude-work"]["weekly"]["pace_until"], "")

    def test_init_migrates_live_shared_limit_instead_of_file_defaults(self):
        fake = FakeMgmt({"limit_claude_work": True, "limit_claude_work_pct": 17})
        with mock.patch.object(cli, "Management", lambda **kw: fake):
            cli.cmd_dashboard_init(None, policy_mod.load(self.path))
        added = fake.patches[0][1]
        self.assertNotIn("limit_claude_work", added)
        for window in policy_mod.WINDOWS:
            switch, pct = policy_mod.limit_fields("claude-work", window)
            self.assertTrue(added[switch])
            self.assertEqual(added[pct], 17)


class StatusPage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        patcher = mock.patch.object(controller, "STATE_PATH", self.dir / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json"}

    def build(self):
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=FakeAPI(files(), BODIES))
        return status_page.build(report, self.policy, "dashboard")

    def test_shows_left_not_used_and_hides_file_names(self):
        data = self.build()
        claude = next(p for p in data["providers"] if p["name"] == "claude")
        self.assertEqual(claude["preferred"], "claude-work")
        work = next(a for a in claude["accounts"] if a["account"] == "claude-work")
        self.assertEqual(work["five_left"], "53%")  # 47% used
        self.assertEqual(work["five_pct"], 53.0)
        self.assertTrue(work["five_in"].startswith("in ") or work["five_in"] in ("passed", ""))
        text = json.dumps(data)
        for name in ("claude-work.json", "claude-gmail.json", "codex-plus.json", "@"):
            self.assertNotIn(name, text)
        self.assertIn("(unnamed account)", text)
        self.assertEqual([o["field"] for o in data["options"]],
                         ["controller", "expiring_weekly_first", "five_hour_headroom", "anti_flapping", "session_hold", "reset_overrides",
                          "reset_watch", "reset_watch_spend_reserve", "banked_auto_use", "start_windows"])
        self.assertEqual(work["five_limit"], {"field": "limit_claude_work_five_hour",
                         "pct_field": "limit_claude_work_five_hour_pct", "on": False, "value": 15,
                          "pace_field": "limit_claude_work_five_hour_pace", "pace": False,
                          "pace_pct_field": "limit_claude_work_five_hour_pace_pct", "pace_pct": 5,
                          "until_field": "limit_claude_work_five_hour_pace_until", "until": "", "until_text": "", "full": True})
        self.assertEqual(work["week_limit"]["field"], "limit_claude_work_weekly")
        self.assertIn({"account": "claude-work (weekly)", "switch": "limit_claude_work_weekly",
                       "pct": "limit_claude_work_weekly_pct",
                       "pace": "limit_claude_work_weekly_pace", "pace_pct": "limit_claude_work_weekly_pace_pct",
                       "until": "limit_claude_work_weekly_pace_until"}, data["limit_fields"])

    def test_scrub_hides_file_names_and_addresses(self):
        names = {"claude-work@example.com.json": "claude-work"}
        text = status_page.scrub("usage unavailable for claude-work@example.com.json; ask x@y.org", names)
        self.assertEqual(text, "usage unavailable for claude-work; ask (hidden)")

    def test_cards_follow_manual_order(self):
        self.policy["first_choice"]["claude"] = "claude-work"
        data = self.build()
        claude = next(p for p in data["providers"] if p["name"] == "claude")
        self.assertEqual(claude["accounts"][0]["account"], "claude-work")
        self.assertTrue(claude["manual_order"])
        self.assertEqual(claude["example_first"], claude["accounts"][0]["account"])
        self.assertEqual([a["position"] for a in claude["accounts"]], list(range(1, len(claude["accounts"]) + 1)))

    def test_order_lists_show_places_and_unlisted_accounts_last(self):
        self.policy["aliases"]["claude-gmail"] = "claude-gmail.json"
        self.policy["weekly_choice"]["claude"] = "claude-gmail"
        claude = next(p for p in self.build()["providers"] if p["name"] == "claude")
        five, week = claude["orders"]
        self.assertEqual((five["field"], week["field"]), ("first_choice_claude", "weekly_choice_claude"))
        self.assertEqual([[i["account"] for i in tier] for tier in five["tiers"]], [["claude-gmail", "claude-work"]])
        self.assertEqual([[i["account"] for i in tier] for tier in week["tiers"]], [["claude-gmail"], ["claude-work"]])
        self.assertEqual(claude["accounts"][0]["account"], "claude-gmail")
        chosen = [i["account"] for tier in five["tiers"] for i in tier if i["chosen"]]
        self.assertEqual(chosen, [claude["preferred"]])

    def test_write_atomic_and_skips_missing_dir(self):
        data = self.build()
        target = self.dir / "status" / "status.json"
        self.assertFalse(status_page.write(data, target))
        target.parent.mkdir()
        self.assertTrue(status_page.write(data, target))
        self.assertEqual(json.loads(target.read_text())["at"], data["at"])
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["status.json"])


class Isolation(unittest.TestCase):
    def test_tests_never_touch_the_running_controller(self):
        """install.sh runs these beside a live one: its state says which accounts it paused."""
        for path in (controller.STATE_DIR, controller.STATE_PATH, status_page.STATUS_PATH, policy_mod.policy_path()):
            self.assertIn("cliproxy-usage-tests-", str(path))


if __name__ == "__main__":
    unittest.main()
