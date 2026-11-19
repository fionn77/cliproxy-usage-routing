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
