import unittest
from datetime import datetime, timedelta, timezone

from usage_controller import status_page

NOW = datetime(2026, 11, 19, 16, 0, tzinfo=timezone.utc)        # 17:00 in Berlin


def row(**kw):
    base = {"enabled": True, "stopped": False, "until": None, "five_used": 40.0, "week_used": 30.0,
            "five_reset": (NOW + timedelta(hours=3)).isoformat(), "week_reset": (NOW + timedelta(days=4)).isoformat()}
    return {**base, **kw}


def stopped(hours, **kw):
    until = (NOW + timedelta(hours=hours)).isoformat()
    return row(enabled=False, stopped=True, until=until, five_used=91.0, five_reset=until, **kw)


class LimitBlock(unittest.TestCase):
    def test_every_account_at_its_limit_blocks_until_the_first_returns(self):
        block = status_page.limit_block([stopped(3), stopped(2)], NOW)
        until = NOW + timedelta(hours=2)
        self.assertEqual((block["until_unix"], block["until_text"], block["window"]),
                         (int(until.timestamp()), "19:00", "five_hour"))
        self.assertEqual((block["five_used"], block["week_used"]), (100.0, 30.0))
        self.assertEqual(block["five_reset_unix"], int(until.timestamp()))

    def test_accounts_off_by_hand_count_as_unusable_but_never_cause_a_block(self):
        off = row(enabled=False)
        self.assertIsNotNone(status_page.limit_block([stopped(2), off], NOW))
        self.assertIsNone(status_page.limit_block([off, off], NOW))

    def test_a_usable_account_means_no_block(self):
        self.assertIsNone(status_page.limit_block([stopped(2), row()], NOW))

    def test_weekly_stop_and_other_day(self):
        until = NOW + timedelta(days=2)
        weekly = row(enabled=False, stopped=True, until=until.isoformat(), week_reset=until.isoformat(), week_used=95.0)
        block = status_page.limit_block([weekly], NOW)
        self.assertEqual((block["window"], block["week_used"], block["five_used"]), ("weekly", 100.0, 40.0))
        self.assertEqual(block["until_text"], "Sat 17:00")

    def test_no_reset_time_or_a_passed_one_leaves_the_proxy_answer(self):
        self.assertIsNone(status_page.limit_block([row(enabled=False, stopped=True)], NOW))
        self.assertIsNone(status_page.limit_block([stopped(-1)], NOW))


class UsedUp(unittest.TestCase):
    """Real exhaustion: a window at 100% while the proxy cools the account down."""

    def used_up(self, hours=3, **kw):
        reset = (NOW + timedelta(hours=hours)).isoformat()
        return row(cooling=True, five_used=100.0, five_reset=reset, **kw)

    def test_used_up_and_cooling_blocks_until_its_reset(self):
        block = status_page.limit_block([self.used_up(3)], NOW)
        self.assertEqual((block["reason"], block["window"], block["until_text"]), ("used_up", "five_hour", "20:00"))

    def test_mixed_with_a_stopped_account_takes_the_first_back(self):
        block = status_page.limit_block([self.used_up(3), stopped(1)], NOW)
        self.assertEqual((block["reason"], block["until_unix"]),
                         ("mixed", int((NOW + timedelta(hours=1)).timestamp())))
        self.assertEqual(status_page.limit_block([stopped(1)], NOW)["reason"], "account_limit")

    def test_weekly_used_up_waits_for_the_later_window(self):
        week = (NOW + timedelta(days=2)).isoformat()
        block = status_page.limit_block([self.used_up(3, week_used=100.0, week_reset=week)], NOW)
        self.assertEqual((block["window"], block["until"]), ("weekly", week))

    def test_no_block_without_both_signals_or_with_a_usable_account(self):
        self.assertIsNone(status_page.limit_block([row(cooling=True)], NOW))           # transient cooldown
        self.assertIsNone(status_page.limit_block([row(five_used=100.0)], NOW))        # proxy still tries
        self.assertIsNone(status_page.limit_block([self.used_up(-1)], NOW))           # window already reset
        self.assertIsNone(status_page.limit_block([self.used_up(), row()], NOW))
