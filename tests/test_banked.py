import argparse
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from usage_controller import banked, cli, controller, home_assistant as ha, policy as policy_mod, status_page, usage
from tests.fixtures import sample_policy

NOW = datetime(2026, 10, 18, 11, 0, tzinfo=timezone.utc)
ORG = "0a1b2c3d-1111-4222-8333-444455556666"
GRANT = {"id": "opus_5_5_launch", "label": "Claude Opus 5.5 launch: one usage-limit reset for Pro and Max",
         "resets_total": 1, "resets_left": 1, "starts_at": "2026-09-22T16:00:00+00:00",
         "ends_at": "2026-10-22T16:00:00+00:00", "clears": ["five_hour", "seven_day"], "paused": False,
         "usable_now": True, "use_requires_limit": False, "type": "full"}
CEDAR = {"eligible": True, "ineligible_reason": None, "at_limit": False, "grants": [GRANT],
         "next_grant_id": None, "weekly_resets_at": "2026-10-24T04:00:00+00:00", "cooldown_until": None}
CLAUDE_USAGE = {"five_hour": {"utilization": 97.0, "resets_at": "2026-10-18T13:50:00+00:00"},
                "seven_day": {"utilization": 40.0, "resets_at": "2026-10-24T04:00:00+00:00"},
                "cedar_ember": CEDAR}


class Reading(unittest.TestCase):
    def test_claude_grants_come_with_the_usage_check(self):
        self.assertIn("cedar_ember=1", usage.CLAUDE_USAGE_URL)
        u = usage.parse_claude(CLAUDE_USAGE, NOW)
        self.assertEqual(u.banked, {"available": 1, "usable": True, "why": None,
                                    "expires": "2026-10-22T16:00:00+00:00", "label": GRANT["label"]})

    def test_claude_reasons(self):
        cedar = copy.deepcopy(CEDAR)
        cedar["grants"][0]["use_requires_limit"] = True
        self.assertEqual(banked.claude_banked(cedar, NOW)["why"], "usable once this account is at its limit")
        cedar["at_limit"] = True
        self.assertTrue(banked.claude_banked(cedar, NOW)["usable"])
        cedar["cooldown_until"] = "2026-10-18T12:00:00+00:00"
        self.assertTrue(banked.claude_banked(cedar, NOW)["why"].startswith("cooldown until"))
        used = copy.deepcopy(CEDAR)
        used["grants"][0].update(resets_left=0, usable_now=False)
        self.assertEqual(banked.claude_banked(used, NOW)["available"], 0)
        expired = copy.deepcopy(CEDAR)
        self.assertEqual(banked.claude_banked(expired, NOW + timedelta(days=5))["available"], 0)

    def test_claude_picks_the_next_grant(self):
        cedar = copy.deepcopy(CEDAR)
        cedar["grants"].append({**GRANT, "id": "a_first"})
        self.assertEqual(banked.claude_grant(cedar, NOW)["id"], "a_first")
        cedar["next_grant_id"] = "opus_5_5_launch"
        self.assertEqual(banked.claude_grant(cedar, NOW)["id"], "opus_5_5_launch")

    def test_codex_counts_and_expiry(self):
        body = {"rate_limit_reset_credits": {"available_count": 1, "applicable_available_count": 0}}
        self.assertEqual(banked.codex_banked(body)["usable"], False)
        body["rate_limit_reset_credits"]["applicable_available_count"] = 1
        self.assertTrue(banked.codex_banked(body)["usable"])
        self.assertIsNone(banked.codex_banked({}))
        credits = {"credits": [
            {"id": "c2", "status": "available", "reset_type": "codex_rate_limits", "expires_at": "2026-11-10T00:00:00Z"},
            {"id": "c1", "status": "available", "reset_type": "codex_rate_limits", "expires_at": "2026-11-01T00:00:00Z"},
            {"id": "c0", "status": "redeemed", "reset_type": "codex_rate_limits", "expires_at": "2026-10-20T00:00:00Z"}]}
        self.assertEqual(banked.codex_expiry(credits), "2026-11-01T00:00:00Z")


class FakeAPI:
    def __init__(self, answers):
        self.answers, self.calls, self.cooldowns, self.patches = answers, [], [], []

    def api_call(self, call):
        self.calls.append(call)
        answer = self.answers[(call["method"], call["url"].split("?")[0])]
        return answer.pop(0) if isinstance(answer, list) else answer

    def auth_files(self):
        return [{"name": "claude-gmail.json", "provider": "claude", "auth_index": "1"},
                {"name": "codex-plus.json", "provider": "codex", "auth_index": "3", "id_token": {"chatgpt_account_id": "acct"}}]

    def reset_cooldown(self, index):
        self.cooldowns.append(index)

    def patch_plugin_config(self, plugin, values):
        self.patches.append(values)

    def plugin_config(self, plugin):
        return {"banked_reset_request": "claude-gmail>1700"}


CLAUDE_ANSWERS = lambda result: {
    ("GET", banked.CLAUDE_API + "/api/oauth/profile"): (200, {"organization": {"uuid": ORG}}),
    ("GET", banked.CLAUDE_API + "/api/oauth/usage"): (200, CLAUDE_USAGE),
    ("POST", f"{banked.CLAUDE_API}/api/organizations/{ORG}/reset_rate_limits"): result}
BASE = {"auth_index": "1", "method": "GET", "url": usage.CLAUDE_USAGE_URL, "header": dict(usage.CLAUDE_HEADERS)}


class Using(unittest.TestCase):
    def test_claude_reset_sends_grant_and_request_id(self):
        api, state = FakeAPI(CLAUDE_ANSWERS((200, {"result": "reset"}))), {}
        out = banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, state, NOW)
        self.assertEqual(out, {"spent": True, "code": "reset", "text": "Limits reset."})
        body = json.loads(api.calls[-1]["data"])
        self.assertEqual((body["program"], body["grant_id"]), ("cedar_ember", "opus_5_5_launch"))
        self.assertEqual(body["request_id"], state["banked_requests"]["claude-gmail.json"]["request_id"])

    def test_an_unclear_answer_is_retried_with_the_same_request(self):
        answers = CLAUDE_ANSWERS([(502, {}), (200, {"result": "already_used"})])
        api, state = FakeAPI(answers), {}
        with self.assertRaises(banked.BankedError):
            banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, state, NOW)
        first = json.loads(api.calls[-1]["data"])["request_id"]
        out = banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, state, NOW + timedelta(minutes=2))
        self.assertEqual((json.loads(api.calls[-1]["data"])["request_id"], out["spent"]), (first, True))
        # After ten minutes a new attempt is a new request.
        state["banked_requests"]["claude-gmail.json"]["code"] = None
        banked._journal(state, "claude-gmail.json", "opus_5_5_launch", NOW + timedelta(minutes=12))
        self.assertNotEqual(state["banked_requests"]["claude-gmail.json"]["request_id"], first)

    def test_claude_refuses_like_the_management_center(self):
        answers = CLAUDE_ANSWERS((200, {"result": "reset"}))
        limited = copy.deepcopy(CLAUDE_USAGE)
        limited["cedar_ember"]["grants"][0]["use_requires_limit"] = True
        answers[("GET", banked.CLAUDE_API + "/api/oauth/usage")] = (200, limited)
        api = FakeAPI(answers)
        out = banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, {}, NOW)
        self.assertEqual(out["code"], "blocked")
        self.assertNotIn("POST", [c["method"] for c in api.calls])

    def test_codex_codes(self):
        for code, spent in (("reset", True), ("already_redeemed", True), ("nothing_to_reset", False)):
            api = FakeAPI({("POST", banked.CODEX_CONSUME_URL): (200, {"code": code})})
            out = banked.use(api, "codex", {"name": "codex-plus.json"}, {**BASE, "header": {"x": "y"}}, {}, NOW)
            self.assertEqual(out["spent"], spent)
            self.assertIn("redeem_request_id", json.loads(api.calls[-1]["data"]))
            self.assertEqual(api.calls[-1]["header"]["OpenAI-Beta"], "codex-1")


class PageRequest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(controller, "STATE_PATH", Path(self.tmp.name) / "state.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_request_is_cleared_used_recorded_and_refreshes(self):
        api = FakeAPI(CLAUDE_ANSWERS((200, {"result": "reset"})))
        policy = sample_policy()
        policy["aliases"] = {"claude-gmail": "claude-gmail.json"}
        with mock.patch.object(policy_mod, "load", return_value=policy), \
                mock.patch.object(controller, "now_utc", return_value=NOW):
            cli.apply_banked_request(api)
        self.assertEqual(api.patches[0], {"banked_reset_request": ""})
        self.assertIn("usage_refresh_request", api.patches[1])
        self.assertEqual(api.cooldowns, ["1"])
        result = controller.load_state()["banked_results"]["claude-gmail.json"]
        self.assertEqual((result["nonce"], result["spent"]), ("1700", True))
        view = status_page.banked_view(controller.banked_of(controller.load_state(), "claude-gmail.json",
                                                            datetime.fromisoformat(result["at"])), NOW)
        self.assertEqual((view["result"], view["nonce"], view["available"]), ("Limits reset.", "1700", 0))


EXPIRES = GRANT["ends_at"]
EXPIRY = datetime.fromisoformat(EXPIRES)


class ExpiringGrant(unittest.TestCase):
    """expires_by: only a reset that is about to expire is spent."""

    def test_claude_skips_a_grant_that_lasts_longer(self):
        cedar = copy.deepcopy(CEDAR)
        cedar["grants"].append({**GRANT, "id": "a_later", "ends_at": "2026-11-20T16:00:00+00:00"})
        cedar["next_grant_id"] = "a_later"
        now = EXPIRY - timedelta(minutes=1)
        self.assertEqual(banked.claude_grant(cedar, now)["id"], "a_later")
        self.assertEqual(banked.claude_grant(cedar, now, EXPIRY)["id"], "opus_5_5_launch")
        self.assertIsNone(banked.claude_grant(cedar, now, EXPIRY - timedelta(hours=1)))

    def test_codex_checks_the_credit_list_first(self):
        credit = {"id": "c1", "status": "available", "reset_type": "codex_rate_limits", "expires_at": "2026-11-20T00:00:00Z"}
        answers = {("GET", banked.CODEX_CREDITS_URL): (200, {"credits": [credit]}),
                   ("POST", banked.CODEX_CONSUME_URL): (200, {"code": "reset"})}
        base, name = {**BASE, "header": {"x": "y"}}, {"name": "codex-plus.json"}
        api = FakeAPI(answers)
        self.assertEqual(banked.use(api, "codex", name, base, {}, NOW, EXPIRY)["code"], "blocked")
        self.assertEqual([c["method"] for c in api.calls], ["GET"])
        credit["expires_at"] = "2026-10-22T16:00:00Z"
        self.assertTrue(banked.use(FakeAPI(answers), "codex", name, base, {}, NOW, EXPIRY)["spent"])

    def test_claude_lost_answer_counts_once_the_grant_is_gone(self):
        used = copy.deepcopy(CLAUDE_USAGE)
        used["cedar_ember"]["grants"][0].update(resets_left=0, usable_now=False)
        answers = CLAUDE_ANSWERS((502, {}))
        answers[("GET", banked.CLAUDE_API + "/api/oauth/usage")] = [(200, CLAUDE_USAGE), (200, used)]
        api, state = FakeAPI(answers), {}
        with self.assertRaises(banked.BankedError):
            banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, state, NOW, EXPIRY)
        out = banked.use(api, "claude", {"name": "claude-gmail.json"}, BASE, state, NOW, EXPIRY)
        self.assertEqual((out["spent"], [c["method"] for c in api.calls].count("POST")), (True, 1))


class AutoUse(unittest.TestCase):
    setUp = PageRequest.setUp

    def run_at(self, api, before, policy=None):
        """One run's automatic step, that long before the expiry."""
        if policy is None:
            policy = sample_policy()
        with mock.patch.object(controller, "now_utc", return_value=EXPIRY - before):
            cli.use_expiring_banked(policy, api)
        return controller.load_state()

    def bank(self, **entry):
        controller.save_state({"banked": {"claude-gmail.json": {
            "available": 1, "usable": True, "expires": EXPIRES,
            "observed_at": (EXPIRY - timedelta(minutes=5)).isoformat(), **entry}}})

    def test_used_one_minute_before_expiry_and_only_once(self):
        self.bank()
        api = FakeAPI(CLAUDE_ANSWERS((200, {"result": "reset"})))
        self.run_at(api, timedelta(seconds=61))
        self.assertEqual(api.calls, [])
        state = self.run_at(api, timedelta(seconds=60))
        result = state["banked_results"]["claude-gmail.json"]
        self.assertEqual((result["spent"], result["auto"]), (True, True))
        self.assertIn("automatically", result["text"])
        self.assertEqual((api.cooldowns, len(api.calls)), (["1"], 3))
        self.assertIn("usage_refresh_request", api.patches[-1])
        self.bank()                      # an older reading comes back: still settled
        controller.save_state({**controller.load_state(), "banked_auto": state["banked_auto"]})
        self.run_at(api, timedelta(seconds=30))
        self.assertEqual(len(api.calls), 3)

    def test_an_error_is_retried_and_a_refusal_is_not(self):
        self.bank()
        api = FakeAPI(CLAUDE_ANSWERS([(429, {}), (200, {"result": "not_limited"})]))
        self.assertNotIn("banked_auto", self.run_at(api, timedelta(seconds=60)))
        result = self.run_at(api, timedelta(seconds=45))["banked_results"]["claude-gmail.json"]
        self.assertTrue(result["text"].startswith("Expiring reset not used:"))
        calls = len(api.calls)
        self.run_at(api, timedelta(seconds=30))
        self.assertEqual(len(api.calls), calls)

    def test_never_after_expiry_without_a_reset_or_switched_off(self):
        api = FakeAPI({})
        self.bank()
        self.run_at(api, timedelta(0))
        for change in (lambda p: policy_mod.set_switch(p, "banked-auto-use", False),
                       lambda p: policy_mod.set_switch(p, "controller", False)):
            policy = sample_policy()
            change(policy)
            self.run_at(api, timedelta(seconds=30), policy)
        for entry in ({"available": 0}, {"expires": None}):
            self.bank(**entry)
            self.run_at(api, timedelta(seconds=30))
        self.assertEqual(api.calls, [])

    def test_no_scheduled_poll_starts_shortly_before(self):
        self.bank()
        policy = sample_policy()
        args = argparse.Namespace(dry_run=False, settings_only=False, scheduled=True)
        for before, polls in ((timedelta(minutes=5), 1), (timedelta(minutes=3), 0)):
            with mock.patch.object(controller, "now_utc", return_value=EXPIRY - before), \
                    mock.patch.object(controller, "deferring_unit", return_value=None), \
                    mock.patch.object(controller, "collect", return_value=([], {})) as collect, \
                    mock.patch.object(controller, "cycle", return_value={}), \
                    mock.patch.object(cli, "Management"), \
                    mock.patch.object(cli, "load_policy", return_value=(policy, "dashboard")), \
                    mock.patch.object(cli.reset_watch, "run_due", return_value={}), \
                    mock.patch.multiple(cli, apply_rename_request=mock.DEFAULT, apply_banked_request=mock.DEFAULT,
                                        apply_switch_requests=mock.DEFAULT, name_new_accounts=mock.DEFAULT), \
                    mock.patch.object(status_page, "build", return_value={}), \
                    mock.patch.object(status_page, "write"):
                cli.run_cycle(args, policy, "dashboard")
            self.assertEqual(collect.call_count, polls)


class Reminders(unittest.TestCase):
    def account(self, available, expires=None, soon=False):
        return {"banked": available, "banked_expires": expires, "banked_soon": soon}

    def test_new_and_expiring(self):
        notes = ha.banked_events("claude", "claude-gmail", self.account(1, "2026-10-22T16:00:00+00:00"),
                                 self.account(0), NOW)
        self.assertEqual([n["kind"] for n in notes], ["banked_available"])
        self.assertIn("expires Thu 18:00", notes[0]["message"])
        soon = ha.banked_events("claude", "claude-gmail", self.account(1, "2026-10-19T16:00:00+00:00", True),
                                self.account(1, "2026-10-19T16:00:00+00:00", False), NOW)
        self.assertEqual([n["kind"] for n in soon], ["banked_expiring"])
        self.assertEqual(ha.banked_events("claude", "claude-gmail", self.account(0), self.account(1), NOW), [])

    def test_automatic_use_is_announced_and_reported(self):
        a = {**self.account(1, "2026-10-19T16:00:00+00:00", True), "banked_auto_use": True}
        self.assertIn("used automatically", ha.banked_events("claude", "claude-gmail", a, self.account(0), NOW)[0]["message"])
        done = {"banked_auto_result": {"spent": True, "text": "Used."}}
        self.assertEqual([n["kind"] for n in ha.banked_auto_events("claude", "claude-gmail", done, {})], ["banked_auto_used"])
        self.assertEqual(ha.banked_auto_events("claude", "claude-gmail", done, done), [])
        failed = {"banked_auto_result": {"spent": False, "text": "Not used."}}
        self.assertEqual([n["kind"] for n in ha.banked_auto_events("claude", "claude-gmail", failed, {})], ["banked_auto_failed"])

    def test_soon_is_two_days(self):
        self.assertTrue(ha._expires_soon({"available": 1, "expires": "2026-10-20T10:00:00+00:00"}, NOW.isoformat()))
        self.assertFalse(ha._expires_soon({"available": 1, "expires": "2026-10-21T12:00:00+00:00"}, NOW.isoformat()))
        self.assertFalse(ha._expires_soon({"available": 0, "expires": "2026-10-19T10:00:00+00:00"}, NOW.isoformat()))


if __name__ == "__main__":
    unittest.main()
