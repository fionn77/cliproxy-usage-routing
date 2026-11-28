import unittest
from datetime import timedelta
from unittest import mock

from usage_controller import cli, controller, health, policy as policy_mod, status_page
from usage_controller.mgmt import ManagementError
from tests import test_usage_and_controller as cycle_tests
from tests.test_usage_and_controller import FakeAPI, files, BODIES, NOW


class AccountHealth(unittest.TestCase):
    setUp = cycle_tests.Cycle.setUp
    def broken(self, message="invalid grant (retrying)"):
        data = files()
        data[0].update(status="error", unavailable=True, status_message=message)
        return FakeAPI(data, BODIES)

    def run_cycle(self, api, **kw):
        return controller.cycle(self.policy, dry_run=False, now=NOW, api=api, **kw)

    def test_native_invalid_grant_disables_only_failed_account(self):
        api = self.broken()
        report = self.run_cycle(api)
        self.assertIn(("claude-gmail.json", "off"), api.writes)
        self.assertFalse(api.files[1]["disabled"])
        self.assertEqual(report["decisions"]["claude"]["preferred"], "claude-work.json")
        self.assertEqual(controller.load_state()["auth_disabled"]["claude-gmail.json"]["reason"], "refresh-revoked")
        self.assertNotIn("claude-gmail.json", controller.load_state()["stopped"])
        api.writes.clear()
        self.run_cycle(api, cached_only=True)
        self.assertNotIn(("claude-gmail.json", "off"), api.writes)

    def test_login_disabled_by_the_proxy_itself_is_reported_as_signed_out(self):
        # 2026-11-13: CLIProxyAPI disabled claude-gmail itself ("disabled (invalid grant)"),
        # so Home Assistant only showed "off", like an account switched off by hand.
        data = files()
        data[0].update(status="disabled", disabled=True, unavailable=True, status_message="disabled (invalid grant)")
        api = FakeAPI(data, BODIES)
        report = self.run_cycle(api)
        row = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual((row["enabled"], row["access"]), (False, "refresh-revoked"))
        self.assertEqual(api.writes, [w for w in api.writes if w[0] != "claude-gmail.json"])
        data = files()
        data[0].update(status="disabled", disabled=True)
        row = next(r for r in self.run_cycle(FakeAPI(data, BODIES))["accounts"] if r["name"] == "claude-gmail.json")
        self.assertIsNone(row["access"])  # switched off by hand

    def test_temporary_failures_never_permanently_disable(self):
        for message in ["HTTP 429 invalid grant", "access token expired", "unauthorized", "HTTP 503", "network timeout"]:
            if message == "HTTP 429 invalid grant":
                self.assertIsNone(health.usage_failure("claude", 429, {"error": message}))
                continue
            with self.subTest(message=message):
                api = self.broken(message)
                self.run_cycle(api)
                self.assertFalse(api.files[0]["disabled"])

    def test_inactive_or_stale_metadata_does_not_disable(self):
        api = self.broken()
        api.files[0].update(status="active", unavailable=False)
        self.run_cycle(api)
        self.assertFalse(api.files[0]["disabled"])

    def test_explicit_usage_access_denial_survives_poll_commit(self):
        api = FakeAPI(files(), BODIES)
        original = api.api_call
        def call(request):
            if request["auth_index"] == "1":
                return 403, {"error": {"message": "OAuth authentication is currently not allowed for this organization."}}
            return original(request)
        api.api_call = call
        state = controller.load_state()
        accounts, notes = controller.collect(api, self.policy, state, NOW, record=True)
        state.update(usage_checked_at=NOW.isoformat(), usage_refresh_request=0)
        report = self.run_cycle(api, observations={a.name: (a.usage, notes.get(a.name)) for a in accounts}, poll_state=state)
        self.assertTrue(api.files[0]["disabled"])
        self.assertEqual(report["auth_actions"][0]["reason"], health.REASONS["access-ended"])

    def test_generic_http_statuses_and_temporary_failures_do_not_disable(self):
        for status in [401, 403, 429, 503]:
            with self.subTest(status=status):
                self.assertIsNone(health.usage_failure("claude", status, {"error": {"message": "temporarily unavailable"}}))
                api = FakeAPI(files(), BODIES)
                api.api_call = lambda call: (status, {})
                self.run_cycle(api)
                self.assertFalse(any(f["disabled"] for f in api.files))

    def test_quota_hold_becomes_access_hold_and_never_resumes_on_reset(self):
        api = self.broken()
        api.files[0]["disabled"] = True
        controller.save_state({"stopped": {"claude-gmail.json": {"until": (NOW-timedelta(hours=1)).isoformat()}}})
        self.run_cycle(api)
        self.assertTrue(api.files[0]["disabled"])
        self.assertNotIn(("claude-gmail.json", "on"), api.writes)
        self.assertNotIn("claude-gmail.json", controller.load_state()["stopped"])
        self.policy["enabled"] = False
        self.run_cycle(api)
        self.assertTrue(api.files[0]["disabled"])

    def test_manual_disable_untouched_and_master_off_makes_no_new_auth_hold(self):
        api = self.broken()
        api.files[0]["disabled"] = True
        report = self.run_cycle(api)
        self.assertFalse(report["auth_actions"])
        self.assertNotIn("claude-gmail.json", controller.load_state().get("auth_disabled", {}))
        api = self.broken()
        self.policy["enabled"] = False
        report = self.run_cycle(api)
        self.assertFalse(api.files[0]["disabled"])
        self.assertFalse(report["auth_actions"])

    def test_dry_run_and_failed_write_do_not_record_auth_hold(self):
        api = self.broken()
        controller.cycle(self.policy, dry_run=True, now=NOW, api=api)
        self.assertFalse(api.writes)
        self.assertFalse(controller.STATE_PATH.exists())
        with mock.patch.object(api, "set_disabled", side_effect=ManagementError("sensitive upstream message")):
            report = self.run_cycle(api)
        self.assertTrue(report["errors"])
        self.assertNotIn("sensitive", str(report))
        self.assertNotIn("claude-gmail.json", controller.load_state().get("auth_disabled", {}))
        self.run_cycle(api)
        self.assertTrue(api.files[0]["disabled"])

    def test_manual_reenable_after_renewal_clears_old_failure(self):
        api = self.broken()
        self.run_cycle(api)
        state = controller.load_state()
        state["fetch"]["claude-gmail.json"] = {"auth_failure": "refresh-revoked", "credential_stamp": [None,None]}
        controller.save_state(state)
        api.files[0].update(disabled=False, status="active", unavailable=False, status_message="")
        report = self.run_cycle(api)
        self.assertFalse(api.files[0]["disabled"])
        self.assertFalse(report["auth_actions"])
        self.assertNotIn("claude-gmail.json", controller.load_state()["auth_disabled"])

    def test_refreshed_credential_invalidates_old_usage_failure(self):
        auth = {"provider": "claude", "last_refresh": "new"}
        cached = {"auth_failure": "refresh-revoked", "credential_stamp": ["old", None]}
        self.assertIsNone(health.detect(auth, cached))

    def test_provider_text_never_persisted(self):
        api = self.broken("invalid_grant private@example.com SECRET")
        report = self.run_cycle(api)
        self.assertNotIn("private@example.com", str(report))
        self.assertNotIn("SECRET", controller.STATE_PATH.read_text())


class EnableAccount(unittest.TestCase):
    """The explicit way back: the page's Enable button and `enable-account`."""
    setUp = cycle_tests.Cycle.setUp

    def signed_out(self, refuse=True):
        # As live on 2026-11-19: the proxy had disabled claude-gmail itself; turning
        # it on leaves its "invalid grant" mark and the usage check answers 401.
        data = files()
        data[0].update(status="disabled", disabled=True, unavailable=True,
                       status_message="disabled (invalid grant)", updated_at="t1")
        api = FakeAPI(data, BODIES)
        plain = api.set_disabled
        def set_disabled(name, disabled):
            plain(name, disabled)
            for f in api.files:
                if f["name"] == name:
                    f["status"] = "disabled" if disabled else "error"
        api.set_disabled = set_disabled
        original = api.api_call
        api.api_call = lambda call: (401, {"error": {"message": "unauthorized"}}) \
            if refuse and call["auth_index"] == "1" else original(call)
        controller.save_state({"auth_disabled": {"claude-gmail.json": {"since": NOW.isoformat(), "reason": "refresh-revoked"}},
                               "fetch": {"claude-gmail.json": {"failures": 40, "next_after": NOW.isoformat()}}})
        return api

    def enable(self, api):
        with mock.patch.object(controller, "now_utc", return_value=NOW):
            return cli.enable_account(api, self.policy, "claude-gmail.json", "1700")

    def test_still_signed_out_is_turned_off_again_with_the_reason(self):
        api = self.signed_out()
        out = self.enable(api)
        self.assertEqual((out["ok"], out["code"]), (False, "refresh-revoked"))
        self.assertEqual([w for w in api.writes if w[0] == "claude-gmail.json"],
                         [("claude-gmail.json", "on"), ("claude-gmail.json", "off")])
        state = controller.load_state()
        self.assertEqual(state["auth_disabled"]["claude-gmail.json"]["reason"], "refresh-revoked")
        self.assertNotIn("claude-gmail.json", state["fetch"])      # old backoff gone
        self.assertEqual(state["enable_results"]["claude-gmail.json"]["nonce"], "1700")
        self.assertNotIn("usage_refresh_request", api.plugin or {})

    def test_restored_access_stays_on_despite_the_proxys_old_mark(self):
        api = self.signed_out(refuse=False)
        out = self.enable(api)
        self.assertEqual((out["ok"], out["code"]), (True, "enabled"))
        self.assertFalse(api.files[0]["disabled"])
        self.assertIn("usage_refresh_request", api.plugin)
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertFalse(api.files[0]["disabled"])
        self.assertFalse(report["auth_actions"])
        row = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual((row["enabled"], row["access"], row["enable"]["text"]), (True, None, "On again."))
        # A new mark from the proxy (the credential changed since) counts again.
        api.files[0]["updated_at"] = "t2"
        self.assertEqual(controller.cycle(self.policy, dry_run=False, now=NOW, api=api)["auth_actions"][0]["action"],
                         "disabled")

    def test_page_request_is_cleared_and_applied(self):
        api = self.signed_out(refuse=False)
        api.plugin = {"enable_account_request": "claude-gmail.json>1800"}
        with mock.patch.object(policy_mod, "load", return_value=self.policy), \
                mock.patch.object(controller, "now_utc", return_value=NOW):
            cli.apply_switch_requests(api)
        self.assertEqual(api.writes[0], ("plugin", {"enable_account_request": ""}))
        self.assertFalse(api.files[0]["disabled"])
        view = status_page.enable_view(controller.enable_result_of(controller.load_state(), "claude-gmail.json", NOW))
        self.assertEqual(view, {"result": "On again.", "ok": True, "nonce": "1800"})

    def test_an_account_already_on_is_left_alone(self):
        api = FakeAPI(files(), BODIES)
        out = self.enable(api)
        self.assertEqual(out["code"], "already")
        self.assertFalse(api.writes)


class TurnOff(unittest.TestCase):
    """The card's on/off switch and `disable-account`: off by hand, and it stays off."""
    setUp = cycle_tests.Cycle.setUp

    def disable(self, api, alias="claude-gmail.json", nonce="1900"):
        with mock.patch.object(controller, "now_utc", return_value=NOW):
            return cli.disable_account(api, self.policy, alias, nonce)

    def test_turned_off_by_hand_stays_off_through_cycles(self):
        api = FakeAPI(files(), BODIES)
        out = self.disable(api)
        self.assertEqual((out["ok"], out["code"]), (True, "disabled"))
        self.assertEqual(api.writes, [("claude-gmail.json", "off")])
        self.assertEqual(controller.load_state()["enable_results"]["claude-gmail.json"]["nonce"], "1900")
        report = controller.cycle(self.policy, dry_run=False, now=NOW, api=api)
        self.assertTrue(api.files[0]["disabled"])
        self.assertNotEqual(report["decisions"]["claude"]["preferred"], "claude-gmail.json")
        row = next(r for r in report["accounts"] if r["name"] == "claude-gmail.json")
        self.assertEqual((row["enabled"], row["stopped"], row["enable"]["text"]),
                         (False, False, health.DISABLED_TEXT))

    def test_an_account_paused_at_its_limit_becomes_off_by_hand(self):
        data = files()
        data[0]["disabled"] = True
        api = FakeAPI(data, BODIES)
        controller.save_state({"stopped": {"claude-gmail.json": {"since": NOW.isoformat(), "reason": "5h", "until": None}}})
        out = self.disable(api)
        self.assertEqual(out["code"], "disabled")
        self.assertNotIn("claude-gmail.json", controller.load_state()["stopped"])

    def test_an_account_already_off_is_left_alone(self):
        data = files()
        data[0]["disabled"] = True
        api = FakeAPI(data, BODIES)
        self.assertEqual(self.disable(api)["code"], "already")
        self.assertFalse(api.writes)

    def test_page_request_is_cleared_and_applied(self):
        api = FakeAPI(files(), BODIES)
        api.plugin = {"disable_account_request": "claude-gmail.json>2000"}
        with mock.patch.object(policy_mod, "load", return_value=self.policy), \
                mock.patch.object(controller, "now_utc", return_value=NOW):
            cli.apply_switch_requests(api)
        self.assertEqual(api.writes[:2], [("plugin", {"disable_account_request": ""}), ("claude-gmail.json", "off")])
        view = status_page.enable_view(controller.enable_result_of(controller.load_state(), "claude-gmail.json", NOW))
        self.assertEqual(view, {"result": health.DISABLED_TEXT, "ok": True, "nonce": "2000"})
