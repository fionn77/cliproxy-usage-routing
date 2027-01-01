import copy
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from usage_controller import agent_changes, home_assistant, mcp_server, settings
from usage_controller import policy as policy_mod
from tests.fixtures import sample_policy

STATUS = {
    "at": "2026-11-23T22:00:00+00:00", "updated": "Mon 23:00",
    "providers": [{
        "name": "claude", "preferred": "claude-work",
        "only": {"account": "", "mode": ""},
        "accounts": [
            {"account": "claude-work", "enabled": True, "stopped": False, "limit": "week pace +5",
             "five_pct": 80.0, "five_at": "Tue 01:00", "five_in": "in 2.0h",
             "week_pct": 60.0, "week_at": "Thu 22:00", "week_in": "in 72.0h",
             "week_reset_iso": "2026-11-26T22:00:00+00:00",
             "five_pace": {"state": "under", "label": "Under pace: 20.0% used"},
             "week_pace": {"state": "ahead", "label": "Over pace: 40.0% used"}, "reasons": []},
            {"account": "claude-gmail", "enabled": False, "stopped": True, "reasons": ["use only claude-work"],
             "five_pct": None, "week_pct": 30.0},
        ]}],
}


def call(name, arguments=None, id_=1):
    arguments = dict(arguments or {})
    if name in mcp_server.ASKED_TOOLS:
        arguments.setdefault("user_words", "set the usage for claude as asked")
    return mcp_server.handle({"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                              "params": {"name": name, "arguments": arguments or {}}})


class Protocol(unittest.TestCase):
    def test_initialize_and_list(self):
        reply = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                   "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", reply["result"]["capabilities"])
        odd = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                                 "params": {"protocolVersion": "1999-01-01"}})
        self.assertIn(odd["result"]["protocolVersion"], mcp_server.PROTOCOLS)
        self.assertIsNone(mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                 ["result"]["tools"]]
        self.assertEqual(names, ["usage_status", "spend_freely_until", "use_only", "use_all_accounts",
                                 "end_early", "keep_to_pace", "stop_below"])
        self.assertEqual(mcp_server.handle({"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"], -32601)
        self.assertEqual(call("nope")["error"]["code"], -32602)


class Tools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "status.json"
        path.write_text(json.dumps(STATUS))
        for patcher in (mock.patch.object(mcp_server.status_page, "STATUS_PATH", path),
                        mock.patch.object(mcp_server, "_wait_applied", lambda before: True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json", "claude-gmail": "claude-gmail.json"}
        self.policy["limits"]["claude-gmail"] = {"enabled": False, "min_remaining_pct": 15}
        p = mock.patch.object(mcp_server, "_load_policy", lambda: self.policy)
        p.start()
        self.addCleanup(p.stop)

    def text(self, reply):
        self.assertFalse(reply["result"]["isError"], reply)
        return reply["result"]["content"][0]["text"]

    def test_status_lists_accounts_without_file_names(self):
        text = self.text(call("usage_status"))
        self.assertIn("claude-work [in use]: 5h 80% left (resets Tue 01:00, in 2.0h); under pace", text)
        self.assertIn("claude-gmail [paused: use only claude-work]", text)
        self.assertNotIn(".json", text)

    def test_use_only_writes_the_dashboard(self):
        with mock.patch.object(settings, "Management") as mgmt:
            text = self.text(call("use_only", {"account": "claude-work", "until": "used-up"}))
        mgmt.return_value.patch_plugin_config.assert_called_once_with(
            "usage-routing", {"only_claude": "claude-work", "only_claude_until": "used-up"})
        self.assertIn("only claude-work, until it is used up", text)
        with mock.patch.object(settings, "Management") as mgmt:
            self.text(call("use_all_accounts"))
        mgmt.return_value.patch_plugin_config.assert_called_once_with(
            "usage-routing", {"only_claude": "", "only_claude_until": ""})

    def test_spend_freely_until_reports_a_budget(self):
        with mock.patch.object(settings, "Management") as mgmt, \
                mock.patch.object(settings, "until_value", lambda text: "2026-11-24T06:00+00:00"):
            text = self.text(call("spend_freely_until", {"account": "claude-work", "time": "07:00"}))
        values = mgmt.return_value.patch_plugin_config.call_args.args[1]
        self.assertEqual(values, {"limit_claude_work_weekly_pace_until": "2026-11-24T06:00+00:00"})
        # 64 h before the reset: 38.1% of the week to run, minus 5 = 33.1% kept; 60% left -> about 27%.
        self.assertIn("About 27% of its week can be used before then", text)

    def test_five_hour_full_sets_both_windows(self):
        with mock.patch.object(settings, "Management") as mgmt, \
                mock.patch.object(settings, "until_value", lambda text: "2026-11-24T06:00+00:00"):
            text = self.text(call("spend_freely_until", {"account": "claude-work", "time": "07:00",
                                                         "five_hour_full": True}))
        written = [c.args[1] for c in mgmt.return_value.patch_plugin_config.call_args_list]
        self.assertEqual(written, [{"limit_claude_work_weekly_pace_until": "2026-11-24T06:00+00:00"},
                                   {"limit_claude_work_five_hour_pace_until": "2026-11-24T06:00+00:00"}])
        self.assertIn("starts no new 5-hour window after Tue 02:00", text)
        self.assertIn("100% at 07:00", text)
        with mock.patch.object(settings, "Management") as mgmt:
            text = self.text(call("spend_freely_until", {"account": "claude-work", "time": "off"}))
        written = [c.args[1] for c in mgmt.return_value.patch_plugin_config.call_args_list]
        self.assertEqual(written, [{"limit_claude_work_weekly_pace_until": ""},
                                   {"limit_claude_work_five_hour_pace_until": ""}])

    def test_a_provider_sets_every_account(self):
        with mock.patch.object(settings, "Management") as mgmt, \
                mock.patch.object(settings, "until_value", lambda text: "2026-11-24T06:00+00:00"):
            text = self.text(call("spend_freely_until", {"account": "Claude", "time": "07:00"}))
        written = [c.args[1] for c in mgmt.return_value.patch_plugin_config.call_args_list]
        self.assertEqual(written, [{"limit_claude_work_weekly_pace_until": "2026-11-24T06:00+00:00"},
                                   {"limit_claude_gmail_weekly_pace_until": "2026-11-24T06:00+00:00"}])
        self.assertIn("claude-work may use", text)
        self.assertIn("claude-gmail may use", text)
        with mock.patch.object(settings, "Management"):
            self.assertIn("claude-work, claude-gmail: stops below 10%",
                          self.text(call("stop_below", {"account": "claude", "percent": 10})))
        self.assertTrue(call("keep_to_pace", {"account": "gemini"})["result"]["isError"])

    def test_a_temporary_floor_is_put_back(self):
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        with mock.patch.object(settings, "Management"), \
                mock.patch.object(settings, "until_value", lambda text: "2026-11-24T06:30+00:00" if text else ""):
            text = self.text(call("stop_below", {"account": "claude-work", "window": "five_hour",
                                                 "percent": 50, "until": "07:30"}))
            self.assertIn("stops below 50% left in the five-hour window; at Tue 07:30 back to floor 15%",
                          text)
            # A second temporary change keeps the original value to go back to.
            self.text(call("stop_below", {"account": "claude-work", "window": "five_hour",
                                          "percent": 60, "until": "07:30"}))
        self.assertEqual(self.policy["restore"], [{"account": "claude-work", "window": "five_hour",
                                                   "until": "2026-11-24T06:30+00:00",
                                                   "values": {"enabled": True, "min_remaining_pct": 15},
                                                   "set": {"enabled": True, "min_remaining_pct": 60}}])
        api = mock.Mock()
        before = datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc)
        self.assertEqual(settings.end_temporary(self.policy, before, api), ([], []))
        done, errors = settings.end_temporary(self.policy, datetime(2026, 11, 24, 6, 31, tzinfo=timezone.utc), api)
        self.assertEqual((done, errors), (["claude-work five-hour: back to floor 15%"], []))
        api.patch_plugin_config.assert_called_once_with(
            "usage-routing", {"limit_claude_work_five_hour": True, "limit_claude_work_five_hour_pct": 15})
        self.assertEqual(self.policy["restore"], [])
        self.assertEqual(self.policy["limits"]["claude-work"]["five_hour"]["min_remaining_pct"], 15)

    def test_a_lasting_change_drops_the_temporary_one(self):
        with mock.patch.object(settings, "Management"), \
                mock.patch.object(settings, "until_value", lambda text: "2026-11-24T06:30+00:00" if text else ""):
            self.text(call("keep_to_pace", {"account": "claude-work", "on": True, "until": "07:30"}))
            self.assertEqual(len(self.policy["restore"]), 1)
            self.text(call("keep_to_pace", {"account": "claude-work", "on": False}))
        self.assertEqual(self.policy["restore"], [])

    def test_expired_spend_until_is_cleared_and_replacements_named(self):
        self.policy["limits"]["claude-work"]["weekly"] = {"pace_until": "2026-11-24T06:30+00:00"}
        api = mock.Mock()
        done, _ = settings.end_temporary(self.policy, datetime(2026, 11, 24, 7, 0, tzinfo=timezone.utc), api)
        self.assertEqual(done, ["claude-work weekly: spend freely ended"])
        api.patch_plugin_config.assert_called_once_with("usage-routing", {"limit_claude_work_weekly_pace_until": ""})
        self.policy["limits"]["claude-work"]["weekly"]["pace_until"] = "2099-01-01T06:30+00:00"
        with mock.patch.object(settings, "Management"), \
                mock.patch.object(settings, "until_value", lambda text: "2099-01-01T05:00+00:00"):
            text = self.text(call("spend_freely_until", {"account": "claude-work", "time": "06:00"}))
        self.assertIn("This replaces claude-work's spend-until time Thu 07:30.", text)

    def test_spend_freely_cannot_be_extended(self):
        self.policy["limits"]["claude-work"]["weekly"] = {"pace_until": "2099-01-01T06:30+00:00"}
        with mock.patch.object(settings, "Management") as mgmt,                 mock.patch.object(settings, "until_value", lambda text: "2099-01-01T16:00+00:00"):
            reply = call("spend_freely_until", {"account": "claude", "time": "17:00"})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("claude-work already spends freely until Thu 07:30", reply["result"]["content"][0]["text"])
        mgmt.return_value.patch_plugin_config.assert_not_called()      # nothing written for any account
        with mock.patch.object(settings, "Management"):
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "off"}))

    def test_temporary_limits_cannot_outlast_their_time(self):
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        times = {"17:00": "2099-01-01T16:00+00:00", "12:00": "2099-01-01T11:00+00:00",
                 "18:00": "2099-01-01T17:00+00:00", "": ""}
        args = {"account": "claude-work", "window": "five_hour"}
        with mock.patch.object(settings, "Management"),                 mock.patch.object(settings, "until_value", lambda text, *_: times[text]):
            self.text(call("stop_below", {**args, "percent": 50, "until": "17:00"}))
            for extra in ({"percent": 40}, {"percent": 40, "until": "18:00"}, {"percent": None}):
                reply = call("stop_below", {**args, **extra})
                self.assertTrue(reply["result"]["isError"], extra)
                self.assertIn("ends Thu 17:00", reply["result"]["content"][0]["text"])
            # Pace is another field: a lasting change there is fine.
            self.text(call("keep_to_pace", {**args, "on": True}))
            # Nested inside it: allowed, and the ends unwind in order.
            self.text(call("stop_below", {**args, "percent": 60, "until": "12:00"}))
        api = mock.Mock()
        done, errors = settings.end_temporary(self.policy, datetime(2099, 1, 1, 18, tzinfo=timezone.utc), api)
        self.assertEqual(errors, [])
        self.assertEqual(done, ["claude-work five-hour: back to floor 50%", "claude-work five-hour: back to floor 15%"])
        self.assertEqual(self.policy["limits"]["claude-work"]["five_hour"]["min_remaining_pct"], 15)
        self.assertTrue(self.policy["limits"]["claude-work"]["five_hour"]["pace"])

    def test_timed_use_only_puts_back_what_it_replaced(self):
        self.policy["only"] = {"claude": {"account": "claude-gmail", "until": ""}}
        times = {"07:00": "2099-01-01T06:00+00:00", "09:00": "2099-01-01T08:00+00:00",
                 "06:00": "2099-01-01T05:00+00:00"}
        with mock.patch.object(settings, "Management"),                 mock.patch.object(settings, "until_value", lambda text, *_: times[text]):
            text = self.text(call("use_only", {"account": "claude-work", "until": "07:00"}))
            self.assertIn("At Thu 07:00 it goes back to use only claude-gmail until switched off.", text)
            for until in ("09:00", "", "used-up"):
                reply = call("use_only", {"account": "claude-work", "until": until})
                self.assertTrue(reply["result"]["isError"], until)
                self.assertIn("runs until Thu 07:00", reply["result"]["content"][0]["text"])
            self.text(call("use_only", {"account": "claude-work", "until": "06:00"}))   # shorter is fine
        self.assertEqual(len(self.policy["restore"]), 1)
        api = mock.Mock()
        self.assertEqual(self.policy["restore"][0]["until"], "2099-01-01T05:00+00:00")  # shortened with it
        done, _ = settings.end_temporary(self.policy, datetime(2099, 1, 1, 5, 1, tzinfo=timezone.utc), api)
        self.assertEqual(done, ["claude: back to use only claude-gmail until switched off"])
        self.assertEqual(self.policy["only"]["claude"], {"account": "claude-gmail", "until": ""})

    def test_end_early_puts_everything_back_now(self):
        self.policy["only"] = {"claude": {"account": "", "until": ""}}
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        with mock.patch.object(settings, "Management"),                 mock.patch.object(settings, "until_value", lambda text, *_: "2099-01-01T06:00+00:00"):
            self.text(call("use_only", {"account": "claude-work", "until": "07:00"}))
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "07:00"}))
            self.text(call("stop_below", {"account": "claude-work", "window": "five_hour", "percent": 50,
                                          "until": "07:00"}))
            text = self.text(call("end_early", {"account": "claude-work"}))
        self.assertIn("claude-work five-hour: back to floor 15%", text)
        self.assertIn("claude: use only ended", text)
        self.assertIn("claude-work weekly: spend freely ended", text)
        self.assertEqual(self.policy["restore"], [])
        self.assertEqual(self.policy["only"]["claude"], {"account": "", "until": ""})
        self.assertEqual(self.policy["limits"]["claude-work"]["weekly"]["pace_until"], "")

    def test_words_that_do_not_ask_for_usage_are_refused(self):
        with mock.patch.object(settings, "Management") as mgmt,                 mock.patch.object(settings, "until_value",
                                  lambda text, *_: "" if text == "off" else "2099-01-01T16:00+00:00"):
            for words in ("Continue where you left off now.", "go on", ""):
                reply = call("spend_freely_until", {"account": "claude-work", "time": "17:00", "user_words": words})
                self.assertTrue(reply["result"]["isError"], words)
                self.assertIn("do not ask for a usage change", reply["result"]["content"][0]["text"])
            self.assertTrue(call("use_only", {"account": "claude-work", "user_words": "continue"})["result"]["isError"])
            mgmt.return_value.patch_plugin_config.assert_not_called()
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "17:00",
                                                  "user_words": "continue the usage plan"}))
            # Switching off needs no words.
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "off", "user_words": ""}))

    def test_words_asking_to_extend_allow_it(self):
        self.policy["only"] = {"claude": {"account": "claude-gmail", "until": ""}}
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        times = {"07:00": "2099-01-01T06:00+00:00", "09:00": "2099-01-01T08:00+00:00"}
        args = {"account": "claude-work", "window": "five_hour"}
        extend = "extend the usage until 9"
        with mock.patch.object(settings, "Management"),                 mock.patch.object(settings, "until_value", lambda text, *_: times[text]):
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "07:00"}))
            self.text(call("use_only", {"account": "claude-work", "until": "07:00"}))
            self.text(call("stop_below", {**args, "percent": 50, "until": "07:00"}))
            self.assertTrue(call("spend_freely_until", {"account": "claude-work", "time": "09:00"})["result"]["isError"])
            self.text(call("spend_freely_until", {"account": "claude-work", "time": "09:00", "user_words": extend}))
            self.text(call("use_only", {"account": "claude-work", "until": "09:00", "user_words": extend}))
            self.text(call("stop_below", {**args, "percent": 50, "until": "09:00", "user_words": extend}))
        self.assertEqual(sorted(e["until"] for e in self.policy["restore"]),
                         ["2099-01-01T08:00+00:00", "2099-01-01T08:00+00:00"])
        api = mock.Mock()
        self.assertEqual(settings.end_temporary(self.policy, datetime(2099, 1, 1, 7, tzinfo=timezone.utc), api),
                         ([], []))
        done, _ = settings.end_temporary(self.policy, datetime(2099, 1, 1, 8, 1, tzinfo=timezone.utc), api)
        self.assertIn("claude: back to use only claude-gmail until switched off", done)
        self.assertIn("claude-work five-hour: back to floor 15%", done)
        self.assertEqual(self.policy["limits"]["claude-work"]["five_hour"]["min_remaining_pct"], 15)
        self.assertEqual(self.policy["only"]["claude"], {"account": "claude-gmail", "until": ""})

    def test_changes_are_queued_for_the_phone(self):
        agent_changes.take()
        agent_changes.sent()
        with mock.patch.object(settings, "Management"):
            self.text(call("stop_below", {"account": "claude-work", "percent": 10,
                                          "user_words": "floor 10% for claude-work"}))
            self.assertTrue(call("stop_below", {"account": "claude-work", "percent": 10,
                                                "user_words": "go on"})["result"]["isError"])
        self.text(call("usage_status"))
        items = agent_changes.take()
        self.assertEqual([(i["tool"], i["words"]) for i in items], [("stop_below", "floor 10% for claude-work")])
        self.assertEqual(agent_changes.take(), items)         # kept until sent
        agent_changes.sent()
        self.assertEqual(agent_changes.take(), [])
        event = home_assistant.agent_events(items)[0]
        self.assertEqual(event["kind"], "agent_change")
        self.assertIn("stops below 10% left", event["message"])
        self.assertIn("You said: “floor 10% for claude-work”.", event["message"])

    def test_changes_made_by_hand_meanwhile_are_kept(self):
        self.policy["only"] = {"claude": {"account": "claude-gmail", "until": ""}}
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        args = {"account": "claude-work", "window": "five_hour", "until": "07:00"}
        with mock.patch.object(settings, "Management"),                 mock.patch.object(settings, "until_value", lambda text, *_: "2099-01-01T06:00+00:00"):
            self.text(call("stop_below", {**args, "percent": 50}))
            self.text(call("keep_to_pace", {**args, "on": True}))
            self.text(call("use_only", {"account": "claude-work", "until": "07:00"}))
        # On the page meanwhile: floor to 30%, Use only switched off; pace left alone.
        self.policy["limits"]["claude-work"]["five_hour"]["min_remaining_pct"] = 30
        self.policy["only"]["claude"] = {"account": "", "until": ""}
        api = mock.Mock()
        done, errors = settings.end_temporary(self.policy, datetime(2099, 1, 1, 6, 1, tzinfo=timezone.utc), api)
        self.assertEqual(errors, [])
        self.assertIn("claude: kept the Use only setting changed since", done)
        self.assertIn("claude-work five-hour: back to floor on, keep to pace off; "
                      "claude-work five-hour: kept floor 30% (changed since)", done)
        five = self.policy["limits"]["claude-work"]["five_hour"]
        self.assertEqual((five["min_remaining_pct"], five["pace"]), (30, False))
        self.assertEqual(self.policy["only"]["claude"], {"account": "", "until": ""})
        self.assertEqual(self.policy["restore"], [])

    def test_undo_from_the_notification(self):
        agent_changes.take()
        agent_changes.sent()
        self.policy["only"] = {"claude": {"account": "", "until": ""}}
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        before = copy.deepcopy(self.policy["limits"]["claude-work"])
        with mock.patch.object(settings, "Management"), \
                mock.patch.object(settings, "until_value", lambda text, *_: "2099-01-01T06:00+00:00"):
            self.text(call("stop_below", {"account": "claude-work", "window": "five_hour", "percent": 50,
                                          "until": "07:00"}))
            self.text(call("use_only", {"account": "claude-work", "until": "07:00"}))
        first, second = agent_changes.take()
        agent_changes.sent()
        event = home_assistant.agent_events([first])[0]
        self.assertEqual(event["undo_id"], first["undo_id"])
        self.assertEqual(event["tag"], f"cliproxy-agent-{first['undo_id']}")
        self.assertIn("Tap Undo", event["message"])
        api = mock.Mock()
        # The floor change can be undone on its own; the Use only change stays.
        note = home_assistant.handle_command(json.dumps({"undo": first["undo_id"]}).encode(),
                                             lambda: self.policy, lambda: api)
        self.assertEqual(note["title"], "Agent change undone")
        self.assertEqual(note["tag"], event["tag"])
        self.assertEqual(policy_mod.window_settings(self.policy["limits"]["claude-work"], "five_hour"),
                         policy_mod.window_settings(before, "five_hour"))
        self.assertEqual([e.get("provider") for e in self.policy["restore"]], [])
        self.assertEqual(self.policy["only"]["claude"]["account"], "claude-work")
        # Only once.
        again = home_assistant.handle_command(json.dumps({"undo": first["undo_id"]}).encode(),
                                              lambda: self.policy, lambda: api)
        self.assertEqual(again["title"], "Undo not possible")
        # Changed by hand since: not undone.
        self.policy["only"]["claude"] = {"account": "claude-gmail", "until": ""}
        note = home_assistant.handle_command(json.dumps({"undo": second["undo_id"]}).encode(),
                                             lambda: self.policy, lambda: api)
        self.assertEqual(note["title"], "Undo not possible")
        self.assertIn("changed since", note["message"])
        self.assertEqual(self.policy["only"]["claude"]["account"], "claude-gmail")
        self.assertIsNone(home_assistant.handle_command(b"nonsense", lambda: self.policy, lambda: api))

    def test_bad_input_is_a_tool_error(self):
        reply = call("keep_to_pace", {"account": "claude-work", "points": 500})
        self.assertTrue(reply["result"]["isError"])
        reply = call("stop_below", {"account": "nobody", "percent": 10})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("unknown account", reply["result"]["content"][0]["text"])
        self.assertTrue(call("use_only", {})["result"]["isError"])


class Served(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), mcp_server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"

    def post(self, body, headers=None):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Accept": "application/json, text/event-stream", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()


class Http(Served):
    def test_post_ping_notification_and_origin(self):
        status, body = self.post({"jsonrpc": "2.0", "id": 7, "method": "ping"})
        self.assertEqual((status, json.loads(body)), (200, {"jsonrpc": "2.0", "id": 7, "result": {}}))
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(self.post({"jsonrpc": "2.0", "id": 8, "method": "ping"},
                                   {"Origin": "https://evil.example"})[0], 403)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.url, timeout=5)
        self.assertEqual(ctx.exception.code, 405)


class SetLimit(Served):
    """POST /limit, the way a desktop panel sets a limit."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.status = Path(tmp.name) / "status.json"
        self.policy, self.api = sample_policy(), mock.Mock()
        self.policy["limits"]["claude-work"]["five_hour"] = {"enabled": True, "min_remaining_pct": 15}
        self.show(True, 30)
        for patcher in (mock.patch.object(mcp_server.status_page, "STATUS_PATH", self.status),
                        mock.patch.object(mcp_server, "_load_policy", lambda: self.policy),
                        mock.patch.object(mcp_server, "APPLY_WAIT_SECONDS", 0.3),
                        mock.patch.object(settings, "Management", lambda: self.api),
                        mock.patch.object(settings.policy_mod, "save")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = self.url.replace("/mcp", "/limit")

    def show(self, on, value):
        self.status.write_text(json.dumps({"providers": [{"accounts": [
            {"account": "claude-work", "five_limit": {"on": on, "value": value}}]}]}))

    def ask(self, percent, headers=None, **more):
        code, body = self.post({"account": "claude-work", "window": "five_hour", "percent": percent, **more}, headers)
        return code, json.loads(body)

    def test_sets_and_removes_one_fixed_limit(self):
        self.assertEqual(self.ask(30), (200, {"saved": True, "applied": True}))
        five = self.policy["limits"]["claude-work"]["five_hour"]
        self.assertEqual((five["enabled"], five["min_remaining_pct"]), (True, 30))
        self.assertEqual(self.api.patch_plugin_config.call_args.args[1],
                         {"limit_claude_work_five_hour": True, "limit_claude_work_five_hour_pct": 30})
        self.assertEqual(self.ask(None), (200, {"saved": True, "applied": False}))  # still shown as 30%
        self.show(False, 30)
        self.assertEqual(self.ask(None), (200, {"saved": True, "applied": True}))
        self.assertEqual(self.api.patch_plugin_config.call_args.args[1], {"limit_claude_work_five_hour": False})

    def test_wrong_requests_change_nothing(self):
        for more in ({"percent": 101}, {"percent": -1}, {"percent": True}, {"percent": "30"}, {"percent": 1.5},
                     {"account": "nobody"}, {"account": "claude"}, {"account": ["claude-work"]},
                     {"window": "monthly"}, {"window": None}, {"pace": True}):
            with self.subTest(more):
                code, body = self.ask(**{"percent": 30, **more}) if "percent" not in more else self.ask(**more)
                self.assertEqual(code, 400, body)
        self.assertEqual(self.post([1])[0], 400)
        self.assertEqual(self.ask(30, {"Origin": "https://evil.example"})[0], 403)
        self.api.patch_plugin_config.assert_not_called()

    def test_a_refusing_proxy_is_said_without_details(self):
        self.api.patch_plugin_config.side_effect = RuntimeError("secret detail")
        code, body = self.ask(30)
        self.assertEqual((code, body), (502, {"error": "the proxy did not save the limit"}))

    def test_a_temporary_setting_keeps_it_at_its_end(self):
        until = "2099-01-01T06:00+00:00"
        settings.apply_limit(self.policy, "claude-work", "five_hour", {"min_remaining_pct": 50}, self.api, until=until)
        self.ask(30)
        settings.end_temporary(self.policy, datetime(2099, 1, 1, 6, 1, tzinfo=timezone.utc), self.api)
        self.assertEqual(self.policy["limits"]["claude-work"]["five_hour"]["min_remaining_pct"], 30)

    def test_only_usable_addresses_are_offered(self):
        for value, want in (("/usage-mcp/", "/usage-mcp"), ("http://127.0.0.1:8318", "http://127.0.0.1:8318"),
                            ("", ""), ("//evil.example", ""), ("javascript:1", "")):
            self.assertEqual(mcp_server.status_page.limits_url(value), want)
