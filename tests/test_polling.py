"""Regression coverage for provider cadence and settings applied during a slow poll."""
import copy
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from usage_controller import cli, controller, policy, status_page
from tests.fixtures import sample_policy
from tests.test_usage_and_controller import NOW, BODIES, FakeAPI, files


class Polling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name, value in (("STATE_DIR", self.dir), ("STATE_PATH", self.dir / "state.json")):
            patch = mock.patch.object(controller, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(policy, "POLICY_PATH", self.dir / "policy.json")
        patch.start()
        self.addCleanup(patch.stop)
        policy.save(sample_policy())
        self.policy = sample_policy()
        self.policy['aliases'] = {'claude-work': 'claude-work.json'}
        self.api = FakeAPI(files(), BODIES)

    def test_cadence_and_manual_request(self):
        for seconds in (15, 30, 60, 120, 300):
            self.policy['usage_refresh_seconds'] = seconds
            state = {'usage_checked_at': NOW.isoformat()}
            self.assertFalse(controller.poll_due(self.policy, state, NOW + timedelta(seconds=seconds-2)))
            self.assertTrue(controller.poll_due(self.policy, state, NOW + timedelta(seconds=seconds)))
        self.policy['usage_refresh_seconds'] = 0
        self.assertFalse(controller.poll_due(self.policy, {}, NOW))
        self.policy['usage_refresh_request'] = 1234
        self.assertTrue(controller.poll_due(self.policy, {}, NOW))
        self.assertFalse(controller.poll_due(self.policy, {'usage_refresh_request': 1234}, NOW))

    def test_interval_validation(self):
        for value in (0, 1, 15, 30, 60, 120, 300):
            self.assertEqual(policy.apply_dashboard(self.policy, {'usage_refresh_seconds': value}), [])
        for value in (-1, 2, 16, True, 15.5):
            self.assertEqual(policy.apply_dashboard(self.policy, {'usage_refresh_seconds': value}), ['usage_refresh_seconds'])

    def seed(self):
        return controller.cycle(self.policy, False, NOW, self.api)

    def test_cached_limit_apply_and_release_never_poll_provider(self):
        self.seed()
        self.api.calls = 0
        policy.apply_dashboard(self.policy, {'limit_claude_work_five_hour': True,
                                           'limit_claude_work_five_hour_pct': 60})
        report = controller.cycle(self.policy, False, NOW + timedelta(seconds=1), self.api, cached_only=True)
        self.assertIn(('claude-work.json', 'off'), self.api.writes)
        self.assertEqual(report['limits'][0]['action'], 'stopped')
        policy.apply_dashboard(self.policy, {'limit_claude_work_five_hour': False})
        report = controller.cycle(self.policy, False, NOW + timedelta(seconds=2), self.api, cached_only=True)
        self.assertEqual(report['limits'][0]['action'], 'resumed')
        self.assertEqual(self.api.calls, 0)
        self.assertEqual(report['usage_checked_at'], NOW.isoformat())

    def test_stale_cache_above_the_floor_waits_for_fresh_usage(self):
        self.seed()
        self.api.calls = 0
        policy.apply_dashboard(self.policy, {'limit_claude_work_five_hour': True,
                                           'limit_claude_work_five_hour_pct': 40})
        report = controller.cycle(self.policy, False, NOW + timedelta(minutes=16), self.api, cached_only=True)
        self.assertEqual(report['limits'], [])
        self.assertEqual(report['pending_limits'], ['claude-work'])
        self.assertIn('limit_claude_work_five_hour_pct',
                      status_page.build(report, self.policy, 'dashboard')['pending_limit_fields'])
        self.assertEqual(self.api.calls, 0)
        self.assertTrue(any('waiting for a fresh poll' in (r['note'] or '') for r in report['accounts']))

    def test_stale_cache_below_the_floor_still_stops(self):
        # Usage only grows within a window: 53% left 16 minutes ago is at most 53% now.
        self.seed()
        policy.apply_dashboard(self.policy, {'limit_claude_work_five_hour': True,
                                           'limit_claude_work_five_hour_pct': 60})
        report = controller.cycle(self.policy, False, NOW + timedelta(minutes=16), self.api, cached_only=True)
        self.assertEqual([(a['account'], a['action']) for a in report['limits']], [('claude-work', 'stopped')])
        self.assertIn(('claude-work.json', 'off'), self.api.writes)

    def test_settings_apply_while_provider_poll_waits_and_poll_uses_latest_policy(self):
        self.seed()
        entered, release = threading.Event(), threading.Event()
        failures, reports = [], []
        real_call = self.api.api_call
        def slow(call):
            entered.set()
            if not release.wait(5):
                raise AssertionError('settings were blocked by the provider poll')
            return real_call(call)
        self.api.api_call = slow
        args = cli.build_parser().parse_args(['run', '--scheduled'])
        settings_args = cli.build_parser().parse_args(['run', '--settings-only'])
        def poll():
            try:
                reports.append(cli.run_cycle(args, copy.deepcopy(self.policy), 'dashboard'))
            except BaseException as exc:
                failures.append(exc)
        with mock.patch.object(cli, 'Management', return_value=self.api), \
             mock.patch.object(controller, 'Management', return_value=self.api), \
             mock.patch.object(cli, 'load_policy', side_effect=lambda cmd: (copy.deepcopy(self.policy), 'dashboard')), \
             mock.patch.object(controller, 'now_utc', return_value=NOW + timedelta(minutes=2)), \
             mock.patch.object(controller, 'deferring_unit', return_value=None), \
             mock.patch.object(status_page, 'write', return_value=True), \
             mock.patch('subprocess.run'):
            worker = threading.Thread(target=poll)
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                policy.apply_dashboard(self.policy, {'limit_claude_work_five_hour': True,
                                                    'limit_claude_work_five_hour_pct': 60})
                report, _, _ = cli.run_cycle(settings_args, self.policy, 'dashboard')
                self.assertEqual(report['limits'][0]['action'], 'stopped')
                self.assertTrue(next(f for f in self.api.files if 'work' in f['name'])['disabled'])
            finally:
                release.set()
                worker.join(6)
            self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertTrue(next(f for f in self.api.files if 'work' in f['name'])['disabled'])
        self.assertTrue(reports[0][1]['limits']['claude-work']['five_hour']['enabled'])

    def test_manual_poll_acknowledges_nonce_after_fetch(self):
        self.policy['usage_refresh_seconds'] = 0
        self.policy['usage_refresh_request'] = 123456
        args = cli.build_parser().parse_args(['run', '--scheduled'])
        with mock.patch.object(cli, 'Management', return_value=self.api), \
             mock.patch.object(controller, 'Management', return_value=self.api), \
             mock.patch.object(cli, 'load_policy', return_value=(self.policy, 'dashboard')), \
             mock.patch.object(controller, 'now_utc', return_value=NOW), \
             mock.patch.object(controller, 'deferring_unit', return_value=None), \
             mock.patch.object(status_page, 'write', return_value=True):
            report, _, _ = cli.run_cycle(args, self.policy, 'dashboard')
        self.assertGreater(self.api.calls, 0)
        self.assertEqual(report['usage_refresh_request'], 123456)
        self.assertFalse(controller.poll_due(self.policy, controller.load_state(), NOW))

    def test_pace_boundaries_and_unknown(self):
        reset = (NOW + timedelta(hours=2.5)).isoformat()
        for used, expected in ((44.9, 'under'), (45, 'on'), (55, 'on'), (55.1, 'ahead')):
            self.assertEqual(status_page.pace(used, reset, 18000, NOW)['state'], expected)
        self.assertEqual(status_page.pace(50, reset, 18000, NOW)['time_left'], 50)
        for seconds in (18000, 7 * 24 * 3600):
            for remaining in (1, 5 * 60, seconds * .05, seconds / 2):
                when = (NOW + timedelta(seconds=remaining)).isoformat()
                with self.subTest(window=seconds, remaining=remaining):
                    result = status_page.pace(100, when, seconds, NOW)
                    self.assertEqual(result['state'], 'exhausted')
                    self.assertIn('Limit reached', result['label'])
        for used, when in ((None, reset), (50, None), (50, NOW.isoformat()),
                           (50, (NOW + timedelta(hours=6)).isoformat())):
            self.assertEqual(status_page.pace(used, when, 18000, NOW)['state'], 'unknown')

    def test_ordinal_ranks_ties_and_disabled(self):
        rows = [dict(name=name, priority=prio, new_priority=new, enabled=enabled, stopped=stopped)
                for name, prio, new, enabled, stopped in
                [('a', 90, 100, True, False), ('b', 90, None, True, False),
                 ('c', 90, None, True, False), ('d', 100, None, False, False),
                 ('e', 100, None, True, True)]]
        original = copy.deepcopy(rows)
        self.assertEqual(status_page.routing_ranks(rows), {'a': '1', 'b': '2', 'c': '2'})
        self.assertEqual(rows, original)


class LiveMode(unittest.TestCase):
    def test_live_asks_providers_every_minute(self):
        from datetime import datetime, timedelta, timezone
        from usage_controller import controller, policy as policy_mod
        now = datetime(2026, 10, 20, 21, 0, tzinfo=timezone.utc)
        p = {**policy_mod.DEFAULTS, "usage_refresh_seconds": 1}
        state = {"usage_refresh_request": 0, "usage_checked_at": (now - timedelta(seconds=30)).isoformat()}
        self.assertFalse(controller.poll_due(p, state, now))
        state["usage_checked_at"] = (now - timedelta(seconds=60)).isoformat()
        self.assertTrue(controller.poll_due(p, state, now))

    def test_live_is_a_valid_setting(self):
        from usage_controller import policy as policy_mod
        self.assertEqual(policy_mod._coerce("usage_refresh_seconds", 1), 1)
        self.assertIsNone(policy_mod._coerce("usage_refresh_seconds", 2))

    def test_fingerprint_ignores_the_clock_and_reset_jitter(self):
        from usage_controller import cli
        row = {"name": "a", "five_used": 10.0, "five_reset": "2026-10-20T23:00:00.120+00:00"}
        report = {"at": "1", "accounts": [row], "decisions": {}, "errors": []}
        later = {**report, "at": "2", "accounts": [{**row, "five_reset": "2026-10-20T23:00:00.480+00:00"}]}
        used = {**report, "accounts": [{**row, "five_used": 11.0}]}
        self.assertEqual(cli._fingerprint(report), cli._fingerprint(later))
        self.assertNotEqual(cli._fingerprint(report), cli._fingerprint(used))

    def test_live_page_shows_a_saved_limit_at_once(self):
        from unittest import mock
        from usage_controller import cli, policy as policy_mod
        report = {"at": "1", "accounts": [], "decisions": {}, "errors": []}
        policies = [{"usage_refresh_seconds": 1, "limit": 11}, {"usage_refresh_seconds": 1, "limit": 10},
                    {"usage_refresh_seconds": 60, "limit": 10}]
        loads = iter([(p, "dashboard") for p in policies])
        with mock.patch.object(cli, "load_policy", lambda command, warned=None: next(loads)), \
                mock.patch.object(cli.controller, "deferring_unit", return_value=None), \
                mock.patch.object(cli.controller, "cycle", return_value=report), \
                mock.patch.object(policy_mod, "dashboard_values", lambda p: {"limit": p["limit"]}), \
                mock.patch.object(cli.status_page, "build", lambda r, p, s: p["limit"]), \
                mock.patch.object(cli.status_page, "write") as write, mock.patch.object(cli.time, "sleep"):
            cli.cmd_live(None, None, None)
        self.assertEqual([c.args[0] for c in write.call_args_list], [11, 10])
