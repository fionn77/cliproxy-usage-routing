import unittest
from datetime import timedelta
from unittest import mock

from usage_controller import controller, health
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
