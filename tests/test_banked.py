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

    def test_soon_is_two_days(self):
        self.assertTrue(ha._expires_soon({"available": 1, "expires": "2026-10-20T10:00:00+00:00"}, NOW.isoformat()))
        self.assertFalse(ha._expires_soon({"available": 1, "expires": "2026-10-21T12:00:00+00:00"}, NOW.isoformat()))
        self.assertFalse(ha._expires_soon({"available": 0, "expires": "2026-10-19T10:00:00+00:00"}, NOW.isoformat()))


if __name__ == "__main__":
    unittest.main()
