import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from usage_controller import controller, policy as policy_mod, usage
from tests.fixtures import sample_policy
from usage_controller.mgmt import ManagementError

NOW = datetime(2026, 10, 15, 0, 15, tzinfo=timezone.utc)

CLAUDE_BODY = {
    "five_hour": {"utilization": 47.0, "resets_at": "2026-10-15T05:00:00.443148+00:00"},
    "seven_day": {"utilization": 25.0, "resets_at": "2026-10-15T16:00:00.443169+00:00"},
    "seven_day_opus": None,
}
CODEX_BODY = {"rate_limit": {"allowed": True, "limit_reached": False,
              "primary_window": {"used_percent": 44, "limit_window_seconds": 18000,
                                 "reset_after_seconds": 4296, "reset_at": 1792027572},
              "secondary_window": {"used_percent": 95, "limit_window_seconds": 604800,
                                   "reset_after_seconds": 451091, "reset_at": 1792474367}}}


class Parsers(unittest.TestCase):
    def test_claude(self):
        u = usage.parse_claude(CLAUDE_BODY, NOW)
        self.assertEqual((u.five_used, u.week_used), (47.0, 25.0))
        self.assertEqual(u.week_reset, datetime(2026, 10, 15, 16, 0, 0, 443169, tzinfo=timezone.utc))

    def test_claude_missing_window_raises(self):
        with self.assertRaises(ValueError):
            usage.parse_claude({"five_hour": None, "seven_day": None}, NOW)

    def test_codex_classifies_by_window_length(self):
        swapped = copy.deepcopy(CODEX_BODY)
        rl = swapped["rate_limit"]
        rl["primary_window"], rl["secondary_window"] = rl["secondary_window"], rl["primary_window"]
        for body in (CODEX_BODY, swapped):
            u = usage.parse_codex(body, NOW)
            self.assertEqual((u.five_used, u.week_used), (44, 95))
            self.assertFalse(u.limit_reached)

    def test_codex_limit_reached(self):
        body = copy.deepcopy(CODEX_BODY)
        body["rate_limit"]["allowed"] = False
        self.assertTrue(usage.parse_codex(body, NOW).limit_reached)

    def test_codex_request_carries_account_id_not_token(self):
        call = usage.usage_request("codex", {"auth_index": "x", "id_token": {"chatgpt_account_id": "acct"}})
        self.assertEqual(call["header"]["Chatgpt-Account-Id"], "acct")
        self.assertEqual(call["header"]["Authorization"], "Bearer $TOKEN$")

    def test_passive_claude_fresh_and_stale(self):
        auth = {"quota": {"observed_at": (NOW - timedelta(minutes=3)).isoformat(), "signals": {
            "Anthropic-Ratelimit-Unified-5h-Utilization": "0.53", "Anthropic-Ratelimit-Unified-5h-Reset": "1792032000",
            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.1", "Anthropic-Ratelimit-Unified-7d-Reset": "1792209600",
            "Anthropic-Ratelimit-Unified-Status": "allowed"}}}
        u = usage.parse_passive("claude", auth, NOW, 15)
        self.assertAlmostEqual(u.five_used, 53.0)
        self.assertEqual(u.source, "passive")
        self.assertIsNone(usage.parse_passive("claude", auth, NOW + timedelta(hours=1), 15))

    def test_passive_codex(self):
        auth = {"quota": {"observed_at": NOW.isoformat(), "signals": {
            "X-Codex-Primary-Used-Percent": "42", "X-Codex-Primary-Window-Minutes": "300",
            "X-Codex-Primary-Reset-At": "1792027573", "X-Codex-Secondary-Used-Percent": "95",
            "X-Codex-Secondary-Window-Minutes": "10080", "X-Codex-Secondary-Reset-At": "1792474367"}}}
        u = usage.parse_passive("codex", auth, NOW, 15)
        self.assertEqual((u.five_used, u.week_used), (42.0, 95.0))


class PolicyFile(unittest.TestCase):
    def test_switches_settings_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            policy_mod.save(sample_policy(), path)
            p = policy_mod.load(path)
            self.assertTrue(p["rules"]["expiring_weekly_first"]["enabled"])
            self.assertFalse(p["limits"]["claude-work"]["enabled"])
            self.assertFalse(p["rules"]["reset_overrides"]["enabled"])
            policy_mod.set_switch(p, "reset-overrides", True)
            policy_mod.set_value(p, "five-hour-headroom.min_remaining_pct", "25")
            policy_mod.set_value(p, "limits.claude-work.enabled", "true")
            policy_mod.save(p, path)
            again = policy_mod.load(path)
            self.assertTrue(again["rules"]["reset_overrides"]["enabled"])
            self.assertEqual(again["rules"]["five_hour_headroom"]["min_remaining_pct"], 25)
            self.assertTrue(again["limits"]["claude-work"]["enabled"])
            with self.assertRaises(ValueError):
                policy_mod.set_value(p, "five-hour-headroom.min_remaining_pct", "lots")
            with self.assertRaises(ValueError):
                policy_mod.set_value(p, "five-hour-headroom.nonsense", "1")
            p["limits"]["claude-work"]["min_remaining_pct"] = 150
            with self.assertRaises(ValueError):
                policy_mod.save(p, path)
            p["limits"]["claude-work"]["min_remaining_pct"] = 15
            with self.assertRaises(ValueError):
                policy_mod.set_switch(p, "teleport", True)
            p["overrides"] = [{"account": "a", "window": "daily", "resets_at": NOW.isoformat()}]
            with self.assertRaises(ValueError):
                policy_mod.save(p, path)


class FakeAPI:
    def __init__(self, files, bodies, fail=()):
        self.files, self.bodies, self.fail = files, bodies, set(fail)
        self.writes, self.calls = [], 0

    def auth_files(self):
        return copy.deepcopy(self.files)

    def api_call(self, call):
        self.calls += 1
        name = next(f["name"] for f in self.files if f["auth_index"] == call["auth_index"])
        if name in self.fail:
            return 429, {}
        return 200, self.bodies[name]

    def set_priority(self, name, value):
        self.writes.append((name, value))
        for f in self.files:
            if f["name"] == name:
                f["priority"] = value

    plugin = None

    def plugin_config(self, plugin_id):
        return dict(self.plugin or {})

    def patch_plugin_config(self, plugin_id, values):
        self.plugin = {**(self.plugin or {}), **values}
        self.writes.append(("plugin", dict(values)))

    affinity, ttl, ttl_writes = True, "1h", None

    def session_hold(self):
        return self.affinity, self.ttl

    def set_session_hold(self, ttl):
        self.ttl_writes = (self.ttl_writes or []) + [ttl]
        self.ttl = ttl

    def set_disabled(self, name, disabled):
        self.writes.append((name, "off" if disabled else "on"))
        for f in self.files:
            if f["name"] == name:
                f["disabled"] = disabled


def files():
    return [
        {"name": "claude-gmail.json", "provider": "claude", "auth_index": "1", "disabled": False},
        {"name": "claude-work.json", "provider": "claude", "auth_index": "2", "disabled": False},
        {"name": "codex-plus.json", "provider": "codex", "auth_index": "3", "disabled": False,
         "cooldowns": [{"scope": "model", "model_key": "gpt-5.5"}]},
    ]


GMAIL = {"five_hour": {"utilization": 91.0, "resets_at": "2026-10-15T02:40:00+00:00"},
         "seven_day": {"utilization": 14.0, "resets_at": "2026-10-17T04:00:00+00:00"}}
BODIES = {"claude-gmail.json": GMAIL, "claude-work.json": CLAUDE_BODY, "codex-plus.json": CODEX_BODY}


class Cycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(controller, "STATE_PATH", Path(self.tmp.name) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json"}

    def test_live_decision_and_idempotent_writes(self):
        api = FakeAPI(files(), BODIES)
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertEqual(report["decisions"]["claude"]["preferred"], "claude-work.json")
        self.assertEqual(api.writes, [("claude-work.json", 100), ("claude-gmail.json", 90),
                                      ("codex-plus.json", 100)])
        api.writes.clear()
        controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=5), api=api)
        self.assertEqual(api.writes, [])
        self.assertNotIn("codex", [r["provider"] for r in report["accounts"] if r["cooling"]])

    def test_changed_readings_are_reported_once(self):
        api = FakeAPI(files(), BODIES)
        first = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertIn("claude-work 5h 53% left, week 75% left (live)", first["usage_changes"])
        again = controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=5), api=api)
        self.assertEqual(again["usage_changes"], [])

    def test_dry_run_writes_nothing(self):
        api = FakeAPI(files(), BODIES)
        report = controller.cycle(self.policy, dry_run=True, now=NOW, api=api)
        self.assertEqual(api.writes, [])
        self.assertFalse(controller.STATE_PATH.exists())
        self.assertEqual(report["writes"], {})

    def test_conversation_hold_off_leaves_the_proxy_alone(self):
        api = FakeAPI(files(), BODIES)
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertIsNone(api.ttl_writes)
        self.assertEqual(report["session_hold"], {"affinity": True, "ttl": "1h", "changed": None})

    def test_conversation_hold_sets_the_proxy_once(self):
        self.policy["rules"]["session_hold"] = {"enabled": True, "minutes": 10}
        api = FakeAPI(files(), BODIES)
        api.ttl = ""                                        # proxy default (1h)
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertEqual(api.ttl_writes, ["10m"])
        self.assertEqual(report["session_hold"]["changed"], "1h (default) -> 10m")
        api.ttl = "0h10m0s"                                 # same duration, other spelling
        report = controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=1), api=api)
        self.assertEqual(api.ttl_writes, ["10m"])
        self.assertIsNone(report["session_hold"]["changed"])
        controller.cycle(self.policy, dry_run=True, now=NOW + timedelta(minutes=2), api=api)
        self.policy["enabled"] = False                      # master switch off: no writes
        self.policy["rules"]["session_hold"]["minutes"] = 20
        controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=3), api=api)
        self.assertEqual(api.ttl_writes, ["10m"])

    def test_go_durations(self):
        self.assertEqual(controller.duration_minutes("1h30m"), 90)
        self.assertEqual(controller.duration_minutes(""), 60)
        self.assertEqual(controller.duration_minutes("90s"), 1.5)
        self.assertIsNone(controller.duration_minutes("ten minutes"))

    def test_failed_usage_holds_and_backs_off(self):
        api = FakeAPI(files(), BODIES, fail={"claude-gmail.json"})
        for f in api.files:
            f["priority"] = 50
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertEqual(report["decisions"]["claude"]["action"], "hold")
        self.assertNotIn("claude-gmail.json", [w[0] for w in api.writes])
        self.assertNotIn("claude-work.json", [w[0] for w in api.writes])
        state = json.loads(controller.STATE_PATH.read_text())
        self.assertEqual(state["fetch"]["claude-gmail.json"]["failures"], 1)
        # Within the backoff window the account is not polled again.
        calls = api.calls
        controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=2), api=api)
        self.assertEqual(api.calls, calls + 1)            # codex only: work was checked live 2 min ago

    def test_long_failure_streak_keeps_backoff_bounded(self):
        self.policy["fetch"]["backoff_max_minutes"] = 60
        name = "claude-gmail.json"
        for prior_failures, expected_minutes in ((0, 5), (1, 10), (2, 20), (3, 40), (50, 60), (100000, 60)):
            with self.subTest(prior_failures=prior_failures):
                api = FakeAPI(files(), BODIES, fail={name})
                account = next(f for f in api.files if f["name"] == name)
                fetch_state = {name: {"failures": prior_failures}}
                result, error = controller.fetch_usage(
                    api, "claude", account, self.policy, fetch_state, NOW, record=True)
                self.assertIsNone(result)
                self.assertIn("HTTP 429", error)
                self.assertEqual(fetch_state[name]["failures"], prior_failures + 1)
                self.assertEqual(datetime.fromisoformat(fetch_state[name]["next_after"]),
                                 NOW + timedelta(minutes=expected_minutes))

    def test_claude_live_calls_are_spaced_and_the_last_reading_bridges_a_429(self):
        api = FakeAPI(files(), BODIES)
        controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertEqual(api.calls, 3)
        # One minute later only Codex is asked live; Claude keeps its reading.
        report = controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=1), api=api)
        self.assertEqual(api.calls, 4)
        gmail = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual((gmail["five_used"], gmail["note"]), (91.0, None))
        self.assertEqual(report["decisions"]["claude"]["action"], "apply")
        # Due again after five minutes; a 429 then shows the last reading with a note.
        api.fail = {"claude-gmail.json"}
        report = controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=6), api=api)
        gmail = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual(gmail["five_used"], 91.0)
        self.assertIn("rate-limited the usage check (HTTP 429)", gmail["note"])
        self.assertIn("showing the reading from", gmail["note"])
        self.assertEqual(report["decisions"]["claude"]["action"], "apply")
        state = json.loads(controller.STATE_PATH.read_text())
        self.assertEqual(state["fetch"]["claude-gmail.json"]["failures"], 1)
        # Beyond the cache age the account has no usage again.
        report = controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=40), api=api)
        gmail = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertIsNone(gmail["five_used"])

    def test_manual_refresh_shortens_the_spacing(self):
        api = FakeAPI(files(), BODIES)
        state = {}
        controller.collect(api, self.policy, state, NOW, record=True)
        calls = api.calls
        controller.collect(api, self.policy, state, NOW + timedelta(seconds=90), record=True)
        self.assertEqual(api.calls, calls + 1)              # codex only
        controller.collect(api, self.policy, state, NOW + timedelta(seconds=90), record=True, manual=True)
        self.assertEqual(api.calls, calls + 1 + 3)          # both Claude accounts too
        controller.collect(api, self.policy, state, NOW + timedelta(seconds=120), record=True, manual=True)
        self.assertEqual(api.calls, calls + 1 + 3 + 1)      # within a minute of the manual check

    def test_fresh_passive_headers_bridge_a_failed_poll(self):
        api = FakeAPI(files(), BODIES, fail={"claude-gmail.json"})
        api.files[0]["quota"] = {"observed_at": NOW.isoformat(), "signals": {
            "Anthropic-Ratelimit-Unified-5h-Utilization": "0.91", "Anthropic-Ratelimit-Unified-5h-Reset": "1792032000",
            "Anthropic-Ratelimit-Unified-7d-Utilization": "0.14", "Anthropic-Ratelimit-Unified-7d-Reset": "1792209600"}}
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertEqual(report["decisions"]["claude"]["action"], "apply")
        gmail = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual(gmail["source"], "passive")

    def test_write_failure_keeps_state(self):
        api = FakeAPI(files(), BODIES)

        def broken(name, value):
            raise ManagementError("PATCH /credentials/fields: HTTP 500")
        api.set_priority = broken
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertTrue(report["errors"])
        state = json.loads(controller.STATE_PATH.read_text())
        self.assertNotIn("claude", state.get("providers", {}))

    def test_report_contains_no_credentials(self):
        api = FakeAPI(files(), BODIES)
        api.files[2]["id_token"] = {"chatgpt_account_id": "acct-secretish"}
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        text = json.dumps(report) + controller.STATE_PATH.read_text()
        self.assertNotIn("acct-secretish", text)
        self.assertNotIn("$TOKEN$", text)


class UseOnly(unittest.TestCase):
    """Use only claude-gmail: claude-work is stopped while it lasts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(controller, "STATE_PATH", Path(self.tmp.name) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json", "claude-gmail": "claude-gmail.json"}
        self.policy["limits"]["claude-work"] = {"enabled": False, "min_remaining_pct": 15}
        self.api = FakeAPI(files(), copy.deepcopy(BODIES))

    def only(self, until=""):
        self.policy["only"]["claude"] = {"account": "claude-gmail", "until": until}

    def run_cycle(self, minutes=0):
        return controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=minutes), api=self.api)

    def row(self, report, name):
        return next(r for r in report["accounts"] if r["name"] == name)

    def test_stops_the_other_accounts_until_switched_off(self):
        self.only()
        report = self.run_cycle()
        self.assertIn(("claude-work.json", "off"), self.api.writes)
        self.assertEqual(report["limits"], [{"account": "claude-work", "action": "stopped",
                                             "reason": "use only claude-gmail"}])
        self.assertEqual(report["decisions"]["claude"]["preferred"], "claude-gmail.json")
        self.assertEqual(report["only"]["claude"], {"account": "claude-gmail", "until": None, "used_up": False})
        self.assertNotIn(("codex-plus.json", "off"), self.api.writes)      # other providers untouched
        self.policy["only"]["claude"] = {"account": "", "until": ""}
        report = self.run_cycle(5)
        self.assertEqual(report["limits"][0]["action"], "resumed")
        self.assertFalse(self.row(report, "claude-work.json")["stopped"])

    def test_a_time_ends_it_and_clears_the_setting(self):
        self.only((NOW + timedelta(hours=1)).isoformat())
        report = self.run_cycle()
        self.assertEqual(self.row(report, "claude-work.json")["until"], (NOW + timedelta(hours=1)).isoformat())
        self.api.writes.clear()
        report = self.run_cycle(61)
        self.assertIn(("claude-work.json", "on"), self.api.writes)
        self.assertIn(("plugin", {"only_claude": "", "only_claude_until": ""}), self.api.writes)
        self.assertEqual(report["only_ended"], ["claude"])
        self.assertEqual(self.policy["only"]["claude"]["account"], "")

    def test_used_up_hands_back_once_the_account_cannot_serve(self):
        self.only("used-up")
        self.run_cycle()
        self.api.bodies["claude-gmail.json"]["five_hour"]["utilization"] = 100.0
        self.api.writes.clear()
        report = self.run_cycle(5)
        self.assertIn(("claude-work.json", "on"), self.api.writes)
        self.assertEqual(report["only_ended"], ["claude"])

    def test_used_up_also_ends_at_the_accounts_own_limit(self):
        self.only("used-up")
        self.policy["limits"]["claude-gmail"] = {"enabled": True, "min_remaining_pct": 15}  # 9% left
        report = self.run_cycle()
        self.assertNotIn(("claude-work.json", "off"), self.api.writes)
        self.assertIn(("claude-gmail.json", "off"), self.api.writes)
        self.assertEqual(report["only_ended"], ["claude"])

    def test_controller_off_releases_and_keeps_the_setting(self):
        self.only()
        self.run_cycle()
        self.policy["enabled"] = False
        report = self.run_cycle(5)
        self.assertEqual(report["limits"][0]["action"], "resumed")
        self.assertEqual(report["only_ended"], [])


class Limits(unittest.TestCase):
    """Work's limit on: 5h 47% used, so a 60% limit (53% left) stops him."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(controller, "STATE_PATH", Path(self.tmp.name) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json", "claude-gmail": "claude-gmail.json"}
        self.policy["limits"]["claude-work"] = {"enabled": True, "min_remaining_pct": 60}
        self.api = FakeAPI(files(), copy.deepcopy(BODIES))

    def run_cycle(self, minutes=0, dry_run=False):
        return controller.cycle(self.policy, dry_run=dry_run, now=NOW + timedelta(minutes=minutes), api=self.api)

    def work(self, report):
        return next(r for r in report["accounts"] if r["name"] == "claude-work.json")

    def test_stops_account_below_its_limit_and_routes_to_the_other(self):
        report = self.run_cycle()
        self.assertIn(("claude-work.json", "off"), self.api.writes)
        self.assertEqual(report["limits"], [{"account": "claude-work", "action": "stopped",
                                             "reason": "limit: 5h left 53% < 60%"}])
        self.assertEqual(report["decisions"]["claude"]["preferred"], "claude-gmail.json")
        self.assertTrue(self.work(report)["stopped"])
        self.assertEqual(self.work(report)["class"], "stopped")
        # Next run: still below, nothing more to write for Work.
        self.api.writes.clear()
        report = self.run_cycle(5)
        self.assertNotIn("claude-work.json", [w[0] for w in self.api.writes])
        self.assertEqual(report["limits"], [])

    def test_resumes_after_the_window_recovers(self):
        self.run_cycle()
        self.api.bodies["claude-work.json"]["five_hour"]["utilization"] = 5.0
        self.api.writes.clear()
        report = self.run_cycle(5)
        self.assertIn(("claude-work.json", "on"), self.api.writes)
        self.assertEqual(report["limits"][0]["action"], "resumed")
        self.assertFalse(self.work(report)["stopped"])

    def test_resumes_after_reset_time_when_usage_is_unreadable(self):
        self.run_cycle()                                   # until = 5h reset, 05:00
        self.api.fail.add("claude-work.json")
        self.assertEqual(self.run_cycle(5)["limits"], [])  # unknown, before reset: stays off
        report = self.run_cycle(5 * 60)                    # 05:15, reset passed
        self.assertEqual(report["limits"][0]["action"], "resumed")

    def test_every_account_at_its_limit_stops_the_provider(self):
        self.policy["limits"]["claude-gmail"] = {"enabled": True, "min_remaining_pct": 60}
        report = self.run_cycle()
        self.assertEqual({w for w in self.api.writes if w[1] == "off"},
                         {("claude-work.json", "off"), ("claude-gmail.json", "off")})
        self.assertEqual(report["decisions"]["claude"]["action"], "idle")

    def test_turning_the_limit_off_releases_the_account(self):
        self.run_cycle()
        self.policy["limits"]["claude-work"]["enabled"] = False
        self.assertEqual(self.run_cycle(5)["limits"][0]["action"], "resumed")

    def test_controller_off_releases_held_accounts_only(self):
        self.api.files[0]["disabled"] = True               # gmail disabled by hand
        self.run_cycle()
        self.policy["enabled"] = False
        self.api.writes.clear()
        self.run_cycle(5)
        self.assertEqual(self.api.writes, [("claude-work.json", "on")])

    def test_hand_disabled_account_is_never_touched(self):
        self.api.files[1]["disabled"] = True
        report = self.run_cycle()
        self.assertNotIn("claude-work.json", [w[0] for w in self.api.writes])
        self.assertEqual(report["limits"], [])

    def test_hand_reenabled_account_is_forgotten_then_stopped_again(self):
        self.run_cycle()
        self.api.files[1]["disabled"] = False              # the owner turned it back on
        self.api.writes.clear()
        report = self.run_cycle(5)
        self.assertEqual(report["limits"][0]["action"], "stopped")

    def test_dry_run_changes_nothing(self):
        report = self.run_cycle(dry_run=True)
        self.assertEqual(self.api.writes, [])
        self.assertEqual(report["limits"][0]["action"], "stopped")
        self.assertFalse(controller.STATE_PATH.exists())

    def test_releases_when_only_breached_window_is_turned_off(self):
        self.run_cycle()
        self.api.writes.clear()
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": False, "min_remaining_pct": 60}
        self.policy["limits"]["claude-work"]["weekly"] = {"enabled": True, "min_remaining_pct": 5}
        report = self.run_cycle(5)
        self.assertEqual(report["limits"][0]["action"], "resumed")
        self.assertIn(("claude-work.json", "on"), self.api.writes)


class Deferral(unittest.TestCase):
    def test_running_oneshot_updater_defers(self):
        def fake(cmd, **kw):
            state = "activating" if cmd[-1] == "updater-apply.service" else "inactive"
            return mock.Mock(stdout=state + "\n", returncode=3)
        with mock.patch.object(controller, "DEFER_UNITS", ("updater-restart.service", "updater-apply.service")), \
             mock.patch.object(controller.subprocess, "run", side_effect=fake):
            self.assertEqual(controller.deferring_unit(), "updater-apply.service")

    def test_idle_updater_does_not_defer(self):
        with mock.patch.object(controller, "DEFER_UNITS", ("updater-apply.service",)), \
             mock.patch.object(controller.subprocess, "run", return_value=mock.Mock(stdout="inactive\n")):
            self.assertIsNone(controller.deferring_unit())


if __name__ == "__main__":
    unittest.main()
