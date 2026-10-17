import copy
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from usage_controller import cli, naming, policy as policy_mod
from tests.fixtures import sample_policy
from tests.test_usage_and_controller import BODIES, FakeAPI, files


def base_policy():
    p = sample_policy()
    p["aliases"] = {"claude-gmail": "claude-a1-x@gmail.com.json", "codex-plus": "codex-f0-x@gmail.com-plus.json"}
    p["limits"] = {a: naming._limit() for a in p["aliases"]}
    p["first_choice"] = {"claude": "claude-gmail", "codex": "codex-plus"}
    return p


class Names(unittest.TestCase):
    def test_suggest_uses_provider_and_mail_domain_only(self):
        self.assertEqual(naming.suggest("codex", "someone.private@outlook.com", set()), "codex-outlook")
        self.assertEqual(naming.suggest("claude", "a@gmail.com", {"claude-gmail"}), "claude-gmail-2")
        self.assertEqual(naming.suggest("claude", "a@gmail.com", {"claude-gmail", "claude-gmail-2"}), "claude-gmail-3")
        self.assertEqual(naming.suggest("codex", None, set()), "codex")
        self.assertEqual(naming.suggest("codex", None, {"codex"}), "codex-2")
        self.assertNotIn("private", naming.suggest("codex", "private@outlook.com", set()))

    def test_add_is_idempotent_and_creates_an_off_limit(self):
        p = base_policy()
        alias = naming.add(p, "codex-9-x@outlook.com.json", "codex", "x@outlook.com")
        self.assertEqual(alias, "codex-outlook")
        self.assertEqual(naming.add(p, "codex-9-x@outlook.com.json", "codex", "x@outlook.com"), "codex-outlook")
        self.assertEqual(p["limits"]["codex-outlook"]["five_hour"], {"enabled": False, "min_remaining_pct": 15})
        policy_mod.validate(p)

    def test_rename_moves_limits_order_and_overrides(self):
        p = base_policy()
        p["limits"]["claude-gmail"]["five_hour"] = {"enabled": True, "min_remaining_pct": 12}
        p["overrides"] = [{"account": "claude-gmail", "window": "weekly", "resets_at": "2026-10-20T00:00:00+00:00"}]
        naming.rename(p, "claude-gmail", "claude-main")
        self.assertEqual(p["aliases"]["claude-main"], "claude-a1-x@gmail.com.json")
        self.assertNotIn("claude-gmail", p["aliases"])
        self.assertEqual(p["limits"]["claude-main"]["five_hour"]["min_remaining_pct"], 12)
        self.assertEqual((p["first_choice"]["claude"], p["overrides"][0]["account"]), ("claude-main", "claude-main"))
        p["weekly_choice"]["claude"] = "claude-main"
        naming.rename(p, "claude-main", "claude-gmail")
        self.assertEqual(p["weekly_choice"]["claude"], "claude-gmail")
        for bad in ("codex-plus", "Has Caps", "-x", ""):
            with self.assertRaises(ValueError):
                naming.rename(p, "claude-main", bad)
        with self.assertRaises(ValueError):
            naming.rename(p, "nobody", "x")

    def test_renamed_dashboard_values(self):
        values = {"limit_claude_gmail_five_hour": True, "limit_claude_gmail_five_hour_pct": 12,
                  "limit_claude_gmail": False, "first_choice_claude": "claude-work,claude-gmail", "first_choice_codex": "",
                  "weekly_choice_claude": "claude-gmail=claude-work"}
        self.assertEqual(naming.renamed_dashboard_values(values, "claude-gmail", "claude-main"),
                         {"limit_claude_main_five_hour": True, "limit_claude_main_five_hour_pct": 12,
                          "limit_claude_main": False, "first_choice_claude": "claude-work,claude-main",
                          "weekly_choice_claude": "claude-main=claude-work"})


class NewAccounts(unittest.TestCase):
    def test_run_names_unnamed_accounts_once_and_seeds_their_limit_fields(self):
        policy_mod.save(base_policy())
        api = FakeAPI(files(), BODIES)
        api.files[0]["email"] = "someone@gmail.com"          # claude-gmail.json: unnamed here
        api.files[1]["email"] = "other@gmail.com"
        api.files[2]["email"] = "x@outlook.com"
        with redirect_stdout(io.StringIO()):
            added = cli.name_new_accounts(api)
        self.assertEqual(added, ["claude-gmail-2", "claude-gmail-3", "codex-outlook"])
        saved = policy_mod.load()
        self.assertEqual(saved["aliases"]["codex-outlook"], "codex-plus.json")
        plugin = [w[1] for w in api.writes if w[0] == "plugin"][0]
        self.assertEqual(plugin["limit_codex_outlook_five_hour"], False)
        self.assertEqual(plugin["limit_codex_outlook_weekly_pct"], 15)
        self.assertEqual(cli.name_new_accounts(api), [])        # nothing new the second time

    def test_naming_failure_never_blocks_a_run(self):
        api = FakeAPI(files(), BODIES)
        api.auth_files = mock.Mock(side_effect=OSError("proxy down"))
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(cli.name_new_accounts(api), [])


class PageRename(unittest.TestCase):
    def setUp(self):
        policy_mod.save(base_policy())
        self.api = FakeAPI(files(), BODIES)
        self.api.plugin = {"first_choice_claude": "claude-gmail", "limit_claude_gmail_five_hour": True,
                           "limit_claude_gmail_five_hour_pct": 12}

    def run_request(self, value):
        self.api.plugin["rename_account"] = value
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", new=io.StringIO()):
            return cli.apply_rename_request(self.api)

    def test_page_request_renames_everywhere_and_clears_itself(self):
        self.assertEqual(self.run_request("claude-gmail>claude-main"), "claude-main")
        saved = policy_mod.load()
        self.assertIn("claude-main", saved["aliases"])
        self.assertEqual(saved["first_choice"]["claude"], "claude-main")
        self.assertEqual(self.api.plugin["rename_account"], "")
        self.assertEqual(self.api.plugin["first_choice_claude"], "claude-main")
        self.assertEqual(self.api.plugin["limit_claude_main_five_hour_pct"], 12)
        self.assertIsNone(cli.apply_rename_request(self.api))   # nothing pending any more

    def test_bad_request_is_cleared_and_changes_nothing(self):
        for bad in ("claude-gmail>codex-plus", "nobody>x", "claude-gmail>Bad Name", "garbage"):
            with self.subTest(bad=bad):
                self.assertIsNone(self.run_request(bad))
                self.assertEqual(self.api.plugin["rename_account"], "")
                self.assertIn("claude-gmail", policy_mod.load()["aliases"])


if __name__ == "__main__":
    unittest.main()
