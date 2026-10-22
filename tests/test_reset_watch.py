import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from usage_controller import controller, home_assistant as ha, policy as policy_mod, reset_watch as rw, status_page
from usage_controller.scoring import Account, Usage
from tests.fixtures import sample_policy
from tests.test_usage_and_controller import BODIES, FakeAPI, NOW, files

# Trimmed real responses (October 2026).
CODEX_RESET = {
    "fetched_at": "2026-10-17T16:22:17.000Z", "source": "x-api",
    "tweets": [
        {"id": "2111492738025959922", "url": "https://x.com/thsottiaux/status/2111492738025959922",
         "text": "Landing sometime today by EOD PST", "at": "2026-10-17T16:21:13.000Z", "kind": "signal"},
        {"id": "2111583927156760690", "url": "https://x.com/thsottiaux/status/2111583927156760690",
         "text": "Pot committed", "at": "2026-10-17T22:23:34.000Z", "kind": "other"},
    ],
    "events": [
        {"id": "2111492673890824348", "type": "reset", "preview": False, "url": "https://x.com/thsottiaux/status/2111492673890824348",
         "announced_at": "2026-10-17T16:20:57.000Z", "summary": "Day 13/ Le limit reset", "scope": "global",
         "official_window": None},
        {"id": "x1", "type": "reset", "preview": True, "url": "https://x.com/thsottiaux/status/2088000000000000001",
         "announced_at": "2026-08-13T01:01:37.000Z", "summary": "A reset landing within the hour", "scope": "global",
         "official_window": {"end_at": "2026-08-13T02:01:37.000Z", "target_at": "2026-08-13T02:01:37.000Z"}},
        {"id": "b1", "type": "credits", "preview": False, "url": "https://x.com/thsottiaux/status/2107975486798164736",
         "announced_at": "2026-10-07T23:24:55.000Z", "summary": "Banked reset landed", "scope": "global"},
    ],
}
RESETS_API = {"data": {"latest_reset": {"id": "2111566005684289735", "reset_type": "regular",
                                        "announced_at": "2026-10-17T21:12:21.000Z", "text": "Done",
                                        "source": {"url": "https://x.com/thsottiaux/status/2111566005684289735"}},
                       "scheduled_reset": None, "active_watch": None},
              "meta": {"api_version": "v1", "generated_at": "2026-10-17T21:13:00.000Z"}}
CLAUDERESETS = {"data": {
    "latest_reset": {"id": "2026-09-04-max-weekly", "kind": "usage_reset", "event_status": "confirmed",
                     "title": "Weekly limits reset for Max plans", "announced_at": "2026-09-04T20:08:45Z",
                     "audience": {"statement": "everyone on a Claude Max plan", "plans": ["max"]},
                     "sources": [{"url": "https://x.com/lydiahallie/status/2095967323412930677"}],
                     "effective_at": None},
    "announced_reset": {"id": "2026-10-18-all", "kind": "usage_reset", "event_status": "announced",
                        "title": "Limits reset tonight", "announced_at": "2026-10-18T08:00:00Z",
                        "effective_at": "2026-10-18T20:00:00Z", "audience": {"statement": "all users"},
                        "sources": [{"url": "https://x.com/ClaudeDevs/status/2111700000000000000"}]},
    "reset_offers": [{"id": "2026-09-22-opus", "kind": "credit", "event_status": "confirmed",
                      "title": "Opus 5.5: a reset you can save for later", "announced_at": "2026-09-22T16:44:06Z",
                      "sources": [{"url": "https://x.com/ClaudeDevs/status/2102438800836489554"}]}]},
    "meta": {"generated_at": "2026-10-18T09:00:00Z"}}
LIMITRESET = {"productId": "codex", "count": 1, "events": [
    {"id": "codex:external-2111492738025959922", "kind": "upcoming", "announcedAt": "2026-10-17T16:21:13.000Z",
     "sourceUrl": "https://x.com/thsottiaux/status/2111492738025959922", "sourceId": "2111492738025959922",
     "text": "Landing sometime today by EOD PST", "metadata": {"scheduledFor": "2026-10-18T07:00:00.000Z"}}]}
RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>Claude resets</title>
<item><title>Weekly limits reset for Max plans</title><link>https://example.org/r/1</link>
<description>Lydia Hallie announced that weekly limits had just been reset.</description>
<pubDate>Fri, 04 Sep 2026 20:08:45 GMT</pubDate><guid>r1</guid></item>
<item><title>Reset announced for tonight</title><link>https://example.org/r/2</link>
<pubDate>Sat, 17 Oct 2026 08:00:00 GMT</pubDate><guid>r2</guid></item>
<item><title>Opus 5.5: a reset you can save for later</title><link>https://example.org/r/3</link>
<pubDate>Tue, 22 Sep 2026 16:44:06 GMT</pubDate></item>
<item><title>New model released</title><link>https://example.org/r/4</link>
<pubDate>Tue, 22 Sep 2026 16:44:06 GMT</pubDate></item>
</channel></rss>"""
ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Codex Usage limit reset · 2026-10-17</title><id>tag:agentresets.com,2026:codex/2111492673890824348</id>
<link rel="alternate" href="https://agentresets.com/codex/x"/><updated>2026-10-17T16:20:57Z</updated>
<summary>Tibo announced a reset</summary></entry></feed>"""

T = datetime(2026, 10, 17, 17, 0, tzinfo=timezone.utc)   # after the announcement, before it landed


def cfg(**extra):
    out = copy.deepcopy(policy_mod.DEFAULTS["rules"]["reset_watch"])
    out.update(enabled=True, **extra)
    return out


def watch_policy(**extra):
    p = sample_policy()
    p["rules"]["reset_watch"] = cfg(**extra)
    return p


class Paths(unittest.TestCase):
    def test_values_first_and_has(self):
        data = {"a": {"b": [{"c": 1}, {"c": 2}], "n": None}, "x": ""}
        self.assertEqual(rw.values(data, "a.b[].c"), [1, 2])
        self.assertEqual(rw.values(data, "a.b[1].c"), [2])
        self.assertEqual(rw.first(data, "x|a.b[0].c"), 1)
        self.assertTrue(rw.has(data, "a.n"))
        self.assertFalse(rw.has(data, "a.m"))


class Formats(unittest.TestCase):
    def parse(self, payload, fmt=None):
        events, fresh, used = rw.parse(json.dumps(payload).encode(), {"name": "t", "format": fmt}, cfg())
        return sorted(events, key=lambda e: e["at"]), fresh, used

    def test_codex_reset_feed(self):
        events, fresh, used = self.parse(CODEX_RESET)
        self.assertEqual(used, "codex-reset")              # detected from the response's shape
        self.assertEqual(fresh, "2026-10-17T16:22:17.000Z")
        kinds = [(e["kind"], e["at"][:16]) for e in events]
        self.assertEqual(kinds, [("announced", "2026-08-13T01:01"), ("banked", "2026-10-07T23:24"),
                                 ("reset", "2026-10-17T16:20"), ("announced", "2026-10-17T16:21")])
        self.assertEqual(events[0]["expected_by"], "2026-08-13T02:01:37.000Z")

    def test_resets_api_clauderesets_and_limitreset(self):
        events, fresh, used = self.parse(RESETS_API)
        self.assertEqual((used, [e["kind"] for e in events], events[0]["text"]), ("resets-api", ["reset"], "Done"))
        events, _, used = self.parse(CLAUDERESETS)
        self.assertEqual(used, "clauderesets")
        self.assertEqual([e["kind"] for e in events], ["reset", "banked", "announced"])
        self.assertEqual(events[2]["expected_by"], "2026-10-18T20:00:00Z")
        events, _, used = self.parse(LIMITRESET)
        self.assertEqual((used, events[0]["kind"], events[0]["expected_by"]),
                         ("limitreset", "announced", "2026-10-18T07:00:00.000Z"))

    def test_unknown_json_is_an_error(self):
        with self.assertRaises(rw.SourceError):
            self.parse({"hello": "world"})

    def test_rss_reads_the_title_first(self):
        events, _, used = rw.parse(RSS.encode(), {"name": "f"}, cfg())
        self.assertEqual(used, "feed")
        self.assertEqual({e["id"]: e["kind"] for e in events},
                         {"r1": "reset", "r2": "announced", "https://example.org/r/3": "banked"})

    def test_atom_keys_by_the_trailing_post_id(self):
        events, _, _ = rw.parse(ATOM.encode(), {"name": "f"}, cfg())
        self.assertEqual(rw.event_key(events[0], "f"), "reset:x2111492673890824348")

    def test_custom_format_from_the_policy(self):
        c = cfg(formats={"mine": {"fields": {"at": "when", "text": "msg"},
                                  "items": [{"path": "posts[]", "when": {"type": ["soon", "later"]}, "kind": "announced"}]}})
        payload = {"posts": [{"when": "2026-10-17T10:00:00Z", "msg": "soon!", "type": "soon"},
                             {"when": "2026-10-17T11:00:00Z", "msg": "no", "type": "other"}]}
        events, _, used = rw.parse(json.dumps(payload).encode(), {"name": "m", "format": "mine"}, c)
        self.assertEqual((used, [e["text"] for e in events]), ("mine", ["soon!"]))


class AnnouncedTimes(unittest.TestCase):
    """Announcements are read in San Francisco time, then shown in the local zone."""
    SF = rw.ZoneInfo("America/Los_Angeles")

    def expected(self, text, at):
        got = rw.expected_from_text(text, datetime.fromisoformat(at), self.SF)
        return got and got.isoformat()

    def test_real_posts(self):
        # Posted 18:21 in Berlin (09:21 in San Francisco): lands by midnight there, 09:00 in Berlin.
        self.assertEqual(self.expected("Landing sometime today by EOD PST", "2026-10-17T16:21:13+00:00"),
                         "2026-10-18T07:00:00+00:00")
        self.assertEqual(self.expected("Landing within the next 2 hours", "2026-10-15T04:56:07+00:00"),
                         "2026-10-15T06:56:07+00:00")
        self.assertEqual(self.expected("Full reset within the hour", "2026-06-29T23:39:41+00:00"),
                         "2026-06-30T00:39:41+00:00")
        self.assertIsNone(self.expected("Day 13/ Le limit reset", "2026-10-17T16:20:57+00:00"))

    def test_late_evening_and_winter_and_tomorrow(self):
        # 23:30 in San Francisco is already the next day in UTC; "today" is still that SF day.
        self.assertEqual(self.expected("Resetting tonight", "2026-10-18T06:30:00+00:00"), "2026-10-18T07:00:00+00:00")
        self.assertEqual(self.expected("reset today", "2026-12-01T20:00:00+00:00"), "2026-12-02T08:00:00+00:00")
        self.assertEqual(self.expected("Reset lands tomorrow", "2026-10-17T16:21:00+00:00"),
                         "2026-10-19T07:00:00+00:00")

    def test_clock_times(self):
        # Posted 23:55 in San Francisco: "tomorrow before 10am PST" is 10:00 Pacific (PDT) the next day.
        self.assertEqual(self.expected("Lands tomorrow before 10am PST.", "2026-10-22T06:55:54+00:00"),
                         "2026-10-22T17:00:00+00:00")
        self.assertEqual(self.expected("Resetting at 2:30pm ET today", "2026-10-22T12:00:00+00:00"),
                         "2026-10-22T18:30:00+00:00")
        # No day word and the time has passed there: the next one.
        self.assertEqual(self.expected("Reset by 9am", "2026-10-22T20:00:00+00:00"), "2026-10-23T16:00:00+00:00")
        self.assertEqual(self.expected("Lands at noon PT", "2026-12-01T10:00:00+00:00"), "2026-12-01T20:00:00+00:00")
        self.assertEqual(self.expected("Lands tomorrow at 17:00 UTC", "2026-10-22T10:00:00+00:00"),
                         "2026-10-23T17:00:00+00:00")

    def test_a_better_reading_corrects_a_stored_time(self):
        now = datetime(2026, 10, 22, 7, 0, tzinfo=timezone.utc)
        state = {"seeded": {"codex": ["s"]}}
        post = {"kind": "announced", "id": "x1", "at": "2026-10-22T06:55:54+00:00", "text": "t"}
        rw.merge(state, "codex", "s", [{**post, "expected_by": "2026-10-23T07:00:00+00:00"}], now)
        rw.merge(state, "codex", "s", [{**post, "expected_by": "2026-10-22T17:00:00+00:00"}], now)
        self.assertEqual(next(iter(state["events"]["codex"].values()))["expected_by"], "2026-10-22T17:00:00+00:00")

    def test_page_shows_local_time_and_countdown(self):
        now = datetime(2026, 10, 17, 17, 0, tzinfo=timezone.utc)
        w = {"enabled": True, "sources": [], "pause_limits": True, "announcer_timezone": "America/Los_Angeles",
             "pending": {"key": "announced:x1", "at": "2026-10-17T16:21:13+00:00", "text": "Landing today",
                         "url": "", "expected_by": "2026-10-18T07:00:00+00:00"}}
        view = status_page.watch_view(w, now)
        # The page shows the viewer's zone from the ISO times; the server text is Berlin time here.
        self.assertEqual((view["label"], view["at"], view["at_text"]),
                         ("Reset announced", "2026-10-17T16:21:13+00:00", "18:21"))
        self.assertEqual((view["effect"], view["expected_text"], view["countdown"]),
                         ("Limits paused until it lands", "Sun 09:00", "in 14 h"))
        self.assertNotIn("there", view)


class Banked(unittest.TestCase):
    def test_banked_announcements_never_pause_limits(self):
        scheduled = copy.deepcopy(RESETS_API)
        scheduled["data"]["scheduled_reset"] = {"id": "2111700000000000002", "reset_type": "banked",
                                                "announced_at": "2026-10-17T16:00:00Z", "text": "A reset for later",
                                                "source": {"url": "https://x.com/thsottiaux/status/2111700000000000002"}}
        events, _, _ = rw.parse(json.dumps(scheduled).encode(), {"name": "t"}, cfg())
        self.assertEqual(sorted(e["kind"] for e in events), ["banked", "reset"])
        signal = {"kind": "announced", "text": "One banked reset loading into every account tonight",
                  "at": "2026-10-17T16:00:00Z"}
        self.assertEqual(rw.settle(signal, cfg())["kind"], "banked")
        state = state_with(("banked:x2", "banked", "2026-10-17T16:30:00+00:00", {}))
        w = rw.summarize(watch_policy(), state, {}, T)["codex"]
        self.assertEqual((w["pending"], w["pause_limits"], w["latest_banked"]["key"]), (None, False, "banked:x2"))


class Sources(unittest.TestCase):
    def test_names_urls_and_wrong_provider(self):
        c = cfg(sources={"codex": "codex-reset.com, limitreset.net, https://example.org/feed.xml, clauderesets.com, nope"})
        got = rw.sources_for(c, "codex")
        self.assertEqual([s["name"] for s in got],
                         ["codex-reset.com", "limitreset.net", "example.org", "clauderesets.com", "nope"])
        self.assertEqual(got[1]["url"], "https://limitreset.net/api/v1/codex/events")
        self.assertIsNone(got[2]["format"])
        self.assertIn("tracks claude", got[3]["error"])
        self.assertIn("unknown source", got[4]["error"])

    def test_a_catalog_url_keeps_its_format(self):
        got = rw.resolve(cfg(), "codex", "https://codex-resets.com/api/v1/status")
        self.assertEqual(got["format"], "resets-api")


class Checking(unittest.TestCase):
    def setUp(self):
        self.policy = watch_policy(sources={"codex": "codex-reset.com, codex-resets.com", "claude": ""})
        self.answers = {"https://codex-reset.com/api/feed": CODEX_RESET, "https://codex-resets.com/api/v1/status": RESETS_API}
        self.calls = []

    def fetch(self, url, timeout):
        self.calls.append(url)
        answer = self.answers[url]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer).encode()

    def test_first_answer_seeds_then_new_posts_are_news_and_merge_by_post(self):
        state = {}
        self.assertEqual(rw.check(self.policy, state, T, fetcher=self.fetch), {})
        self.assertEqual(len(self.calls), 2)
        # Not due again for two minutes.
        rw.check(self.policy, state, T + timedelta(minutes=1), fetcher=self.fetch)
        self.assertEqual(len(self.calls), 2)
        later = copy.deepcopy(RESETS_API)
        later["data"]["scheduled_reset"] = {"id": "2111700000000000001", "announced_at": "2026-10-17T18:00:00Z",
                                            "scheduled_for": "2026-10-17T19:00:00Z", "text": "Reset in an hour",
                                            "source": {"url": "https://x.com/thsottiaux/status/2111700000000000001"}}
        self.answers["https://codex-resets.com/api/v1/status"] = later
        found = rw.check(self.policy, state, T + timedelta(minutes=2), fetcher=self.fetch)
        self.assertEqual(found, {"codex": ["announced:x2111700000000000001"]})
        event = state["events"]["codex"]["announced:x2111700000000000001"]
        self.assertEqual((event["expected_by"], event["news"]), ("2026-10-17T19:00:00+00:00", True))
        self.assertFalse(state["events"]["codex"]["reset:x2111566005684289735"]["news"])

    def test_failures_are_recorded_and_down_after_an_hour(self):
        self.answers["https://codex-reset.com/api/feed"] = rw.SourceError("HTTP 503")
        state = {}
        rw.check(self.policy, state, T, fetcher=self.fetch)
        health = state["sources"]["codex"]["codex-reset.com"]
        self.assertEqual((health["error"], health["failing_since"]), ("HTTP 503", T.isoformat()))
        self.answers["https://codex-resets.com/api/v1/status"] = rw.SourceError("unreachable")
        rw.check(self.policy, state, T + timedelta(minutes=61), fetcher=self.fetch)
        summary = rw.summarize(self.policy, state, {}, T + timedelta(minutes=61))["codex"]
        self.assertEqual([s["down"] for s in summary["sources"]], [True, False])
        self.assertFalse(summary["down"])                  # one source still within the hour
        rw.check(self.policy, state, T + timedelta(minutes=125), fetcher=self.fetch)
        self.assertTrue(rw.summarize(self.policy, state, {}, T + timedelta(minutes=125))["codex"]["down"])

    def test_a_crashing_parser_never_stops_the_check(self):
        self.answers["https://codex-reset.com/api/feed"] = {"events": "not a list", "tweets": None, "fetched_at": 1}
        state = {}
        rw.check(self.policy, state, T, fetcher=self.fetch)
        self.assertIsNone(state["sources"]["codex"]["codex-resets.com"]["error"])

    def test_removed_sources_leave_the_table(self):
        state = {}
        rw.check(self.policy, state, T, fetcher=self.fetch)
        self.policy["rules"]["reset_watch"]["sources"]["codex"] = "codex-resets.com"
        rw.check(self.policy, state, T + timedelta(minutes=5), fetcher=self.fetch)
        self.assertEqual(list(state["sources"]["codex"]), ["codex-resets.com"])


def state_with(*events):
    store = {}
    for key, kind, at, extra in events:
        store[key] = {"kind": kind, "at": at, "text": key, "url": "", "scope": "", "expected_by": None,
                      "sources": ["s"], "first_seen": at, "news": True, **extra}
    return {"events": {"codex": store}, "sources": {}}


ANNOUNCED = ("announced:x1", "announced", "2026-10-17T16:21:00+00:00", {})


class Summary(unittest.TestCase):
    def setUp(self):
        self.policy = watch_policy()

    def codex(self, state, now=T, landed=None):
        return rw.summarize(self.policy, state, landed or {}, now)["codex"]

    def test_announcement_pauses_limits_until_a_reset_is_reported(self):
        w = self.codex(state_with(ANNOUNCED))
        self.assertEqual((w["pending"]["key"], w["pause_limits"]), ("announced:x1", True))
        self.assertEqual(w["pause_until"], "2026-10-18T16:21:00+00:00")
        w = self.codex(state_with(ANNOUNCED, ("reset:x2", "reset", "2026-10-17T20:41:00+00:00", {})),
                       now=T + timedelta(hours=4))
        self.assertEqual((w["pending"], w["ended"]), (None, "reported"))

    def test_an_earlier_reset_post_does_not_end_it(self):
        w = self.codex(state_with(ANNOUNCED, ("reset:x0", "reset", "2026-10-17T16:20:57+00:00", {})))
        self.assertIsNotNone(w["pending"])

    def test_own_usage_drop_ends_it(self):
        w = self.codex(state_with(ANNOUNCED), landed={"codex": "2026-10-17T16:50:00+00:00"})
        self.assertEqual(w["ended"], "landed")
        # A drop from before the announcement is a different reset.
        w = self.codex(state_with(ANNOUNCED), landed={"codex": "2026-10-17T12:00:00+00:00"})
        self.assertIsNotNone(w["pending"])

    def test_expected_time_and_age_end_it(self):
        expected = (*ANNOUNCED[:3], {"expected_by": "2026-10-17T17:00:00+00:00"})
        self.assertIsNotNone(self.codex(state_with(expected), now=T + timedelta(hours=1, minutes=59))["pending"])
        self.assertEqual(self.codex(state_with(expected), now=T + timedelta(hours=2, minutes=1))["ended"],
                         "expected time passed")
        self.assertIsNone(self.codex(state_with(ANNOUNCED), now=T + timedelta(hours=24))["pending"])

    def test_spend_reserve_off_keeps_limits(self):
        self.policy["rules"]["reset_watch"]["spend_reserve"] = False
        w = self.codex(state_with(ANNOUNCED))
        self.assertTrue(w["pending"] and not w["pause_limits"])


class Landing(unittest.TestCase):
    def account(self, week, five=10.0):
        return Account(name="codex-plus.json", provider="codex",
                       usage=Usage(five, None, week, None, observed_at=T))

    def test_early_drop_lands_and_natural_rollover_does_not(self):
        old = {"codex-plus.json": {"week_used": 80.0, "week_reset": "2026-10-20T00:00:00+00:00",
                                   "five_used": 10.0, "five_reset": "2026-10-17T17:10:00+00:00"}}
        self.assertEqual(rw.landed(old, [self.account(0.0)], T), {"codex"})
        self.assertEqual(rw.landed(old, [self.account(78.0)], T), set())      # noise, not a reset
        old["codex-plus.json"]["week_reset"] = "2026-10-17T17:10:00+00:00"   # due anyway
        self.assertEqual(rw.landed(old, [self.account(0.0)], T), set())


class Controller(unittest.TestCase):
    """claude-work: 53% of 5h left under a 60% limit, so it is stopped unless paused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        for module, name in ((controller, "state.json"), (rw, "reset-watch.json")):
            patcher = mock.patch.object(module, "STATE_PATH", Path(self.tmp.name) / name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.policy = sample_policy()
        self.policy["aliases"] = {"claude-work": "claude-work.json", "claude-gmail": "claude-gmail.json"}
        self.policy["limits"]["claude-work"] = {"enabled": True, "min_remaining_pct": 60}
        self.policy["rules"]["reset_watch"] = cfg()
        self.api = FakeAPI(files(), copy.deepcopy(BODIES))

    def announce(self, at):
        state = state_with(("announced:x1", "announced", at.isoformat(), {}))
        rw.save_state({"events": {"claude": state["events"]["codex"]}})

    def run_cycle(self, minutes=0):
        return controller.cycle(self.policy, dry_run=False, now=NOW + timedelta(minutes=minutes), api=self.api)

    def test_announced_reset_pauses_limits_and_releases_held_accounts(self):
        self.run_cycle()
        self.assertIn(("claude-work.json", "off"), self.api.writes)
        self.announce(NOW)
        report = self.run_cycle(5)
        self.assertEqual(report["limits"], [{"account": "claude-work", "action": "resumed",
                                             "reason": "limit paused: a reset is announced"}])
        self.assertTrue(report["reset_watch"]["claude"]["pause_limits"])
        page = status_page.build(report, self.policy, "dashboard")
        claude = next(p for p in page["providers"] if p["name"] == "claude")
        self.assertEqual(claude["reset_watch"]["state"], "announced")
        self.assertEqual(claude["reset_watch"]["effect"], "Limits paused until it lands")

    def test_landing_ends_the_pause(self):
        self.announce(NOW)
        self.assertEqual(self.run_cycle()["limits"], [])   # paused from the start
        self.api.bodies["claude-work.json"]["seven_day"]["utilization"] = 0.0   # 25% -> 0% days early
        report = self.run_cycle(5)
        self.assertIn("claude", controller.load_state()["reset_landed"])
        self.assertFalse(report["reset_watch"]["claude"]["pause_limits"])
        self.assertEqual(report["limits"][0]["action"], "stopped")   # 5h still under the limit

    def test_watch_off_changes_nothing(self):
        self.policy["rules"]["reset_watch"]["enabled"] = False
        self.announce(NOW)
        report = self.run_cycle()
        self.assertEqual((report["reset_watch"], report["limits"][0]["action"]), ({}, "stopped"))


class Settings(unittest.TestCase):
    def test_dashboard_fields(self):
        p = sample_policy()
        ignored = policy_mod.apply_dashboard(p, {"reset_watch": True, "reset_watch_codex_minutes": 5,
                                                 "reset_sources_codex": " codex-reset.com ,https://e.org/f.xml",
                                                 "reset_watch_claude_minutes": 61, "reset_sources_claude": "bad name"})
        self.assertEqual(sorted(ignored), ["reset_sources_claude", "reset_watch_claude_minutes"])
        watch = p["rules"]["reset_watch"]
        self.assertEqual((watch["enabled"], watch["check_minutes"]["codex"], watch["sources"]["codex"]),
                         (True, 5, "codex-reset.com, https://e.org/f.xml"))
        self.assertEqual(policy_mod.dashboard_field("reset-watch", "sources.claude"), "reset_sources_claude")
        policy_mod.validate(p)


class Notifications(unittest.TestCase):
    def test_announcement_reset_banked_and_down(self):
        new = {"pending_key": "announced:x1", "pending_text": "Landing today", "expected_by": "", "pause_limits": True,
               "reset_key": "", "reset_text": "", "banked_key": "banked:x3", "banked_text": "Saved reset", "down": False}
        kinds = [e["kind"] for e in ha.reset_events("codex", T, new, {})]
        self.assertEqual(kinds, ["reset_announced", "reset_banked"])
        notes = ha.reset_events("codex", T, new, {})
        self.assertIn("Account limits are paused", notes[0]["message"])
        self.assertEqual(ha.reset_events("codex", T, new, new), [])
        later = {**new, "pending_key": "", "reset_key": "reset:x2", "reset_text": "Done", "down": True}
        self.assertEqual([e["kind"] for e in ha.reset_events("codex", T, later, new)],
                         ["reset_reported", "reset_watch_down"])
        self.assertEqual([e["kind"] for e in ha.reset_events("codex", T, {**later, "down": False}, later)],
                         ["reset_watch_up"])


if __name__ == "__main__":
    unittest.main()


class HomeAssistantSensor(unittest.TestCase):
    def test_reset_watch_sensor_and_card_attributes(self):
        view = status_page.watch_view(
            {"enabled": True, "pause_limits": True, "announcer_timezone": "America/Los_Angeles",
             "sources": [{"name": "codex-reset.com", "ok": True, "down": False, "error": None,
                          "ok_at": T.isoformat(), "fresh_at": None}],
             "pending": {"key": "announced:x1", "at": "2026-10-17T16:21:13+00:00", "text": "Landing today",
                         "url": "https://x.com/thsottiaux/status/1", "expected_by": "2026-10-18T07:00:00+00:00"}}, T)
        status = {"providers": [{"name": "codex", "accounts": [], "reset_watch": view}]}
        p = ha.model(status)["codex"]
        self.assertEqual((p["reset_watch"]["state"], p["reset_watch"]["expected"], p["reset_watch"]["sources"]),
                         ("announced", "2026-10-18T07:00:00+00:00", []))   # the card counts down itself   # dots only when sources are down
        config = ha.discovery(ha.model(status))["homeassistant/sensor/cliproxy_codex/reset_watch/config"]
        self.assertEqual((config["options"], config["json_attributes_topic"]),
                         (ha.WATCH_STATES, "cliproxy/usage/provider/codex"))
        self.assertIsNone(ha.model({"providers": [{"name": "codex", "accounts": []}]})["codex"]["reset_watch"])

    def test_quiet_shows_nothing_but_still_notifies(self):
        last = {"key": "reset:x2", "kind": "reset", "at": T.isoformat(), "text": "Done", "url": "",
                "news": True, "first_seen": T.isoformat()}
        w = {"enabled": True, "sources": [], "latest_reset": last, "down": False}
        view = status_page.watch_view(w, T)
        self.assertEqual((view["state"], view["label"], view["reset_key"]), ("quiet", "", "reset:x2"))
        down = status_page.watch_view({**w, "down": True, "sources": [
            {"name": "a", "down": True, "error": "HTTP 503", "ok_at": None, "fresh_at": None}]}, T)
        self.assertEqual((down["state"], down["sources"]), ("down", [{"name": "a", "state": "down", "title": "HTTP 503"}]))


class SourceHealth(unittest.TestCase):
    """Each source on its own: down, stale (own refresh time stopped) or behind."""

    def setUp(self):
        self.policy = watch_policy(sources={"codex": "codex-reset.com, codex-resets.com", "claude": ""})

    def summary(self, table, now):
        return rw.summarize(self.policy, {"sources": {"codex": table}}, {}, now)["codex"]

    def ok(self, **extra):
        return {"ok_at": T.isoformat(), "error": None, "failing_since": None, **extra}

    def test_down_stale_behind_and_fine(self):
        fine = self.summary({"codex-reset.com": self.ok(fresh_at=T.isoformat(), newest_reset="2026-10-17T20:41:00+00:00"),
                             "codex-resets.com": self.ok(newest_reset="2026-10-17T21:12:00+00:00")}, T)
        self.assertEqual([s["problem"] for s in fine["sources"]], [None, None])
        stale = self.summary({"codex-reset.com": self.ok(fresh_at=(T - timedelta(minutes=61)).isoformat()),
                              "codex-resets.com": self.ok(fresh_at=(T - timedelta(days=3)).isoformat())}, T)
        self.assertEqual([s["problem"] for s in stale["sources"]], ["stale", None])   # only where it refreshes itself
        behind = self.summary({"codex-reset.com": self.ok(newest_reset="2026-10-20T10:00:00+00:00"),
                               "codex-resets.com": self.ok(newest_reset="2026-10-17T21:12:00+00:00")},
                              datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc))
        self.assertEqual([s["problem"] for s in behind["sources"]], [None, "behind"])
        self.assertIn("may no longer be maintained", behind["sources"][1]["problem_text"])
        down = self.summary({"codex-reset.com": {"error": "HTTP 503", "failing_since": (T - timedelta(minutes=61)).isoformat()},
                             "codex-resets.com": self.ok()}, T)
        self.assertEqual((down["sources"][0]["problem"], down["down"]), ("down", False))

    def test_a_fresh_reset_does_not_count_as_behind_yet(self):
        recent = self.summary({"codex-reset.com": self.ok(newest_reset=(T - timedelta(hours=2)).isoformat()),
                               "codex-resets.com": self.ok(newest_reset="2026-10-15T06:28:00+00:00")}, T)
        self.assertEqual([s["problem"] for s in recent["sources"]], [None, None])

    def test_page_line_and_notifications(self):
        w = self.summary({"codex-reset.com": {"error": "HTTP 503", "failing_since": (T - timedelta(hours=2)).isoformat()},
                          "codex-resets.com": self.ok()}, T)
        view = status_page.watch_view(w, T)
        self.assertEqual(view["state"], "degraded")
        self.assertTrue(view["label"].startswith("Reset watch: codex-reset.com has not answered since"))
        self.assertEqual([s["state"] for s in view["sources"]], ["down", "ok"])
        notes = ha.reset_events("codex", T, view, {"problems": []})
        self.assertEqual([(n["kind"], n["title"]) for n in notes],
                         [("reset_source_problem", "Reset watch: codex-reset.com is not answering")])
        back = ha.reset_events("codex", T, {**view, "problems": [], "state": "quiet"}, view)
        self.assertEqual([n["kind"] for n in back], ["reset_source_ok"])
        self.assertEqual(ha.reset_events("codex", T, view, view), [])
