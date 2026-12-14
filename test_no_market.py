"""2026-12-14: SMP's $40 put was sold at a $0 bid (ask $4.90), then stopped out 5 minutes later
at the $4.90 ask for a fake -$2,940. The bot must not open a trade on an option with no real market."""
import unittest
from unittest.mock import patch
import sys
import os
from datetime import date

sys.path.insert(0, os.path.dirname(__file__))
import common
import check
import confirm

_fa_page_patch = patch("fa_needed.write_page", return_value=([], [], []))


def setUpModule():
    _fa_page_patch.start()


def tearDownModule():
    _fa_page_patch.stop()


def _ledger():
    return {"cash": 0.0, "option_cash": 10000.0, "positions": [], "realized_pl": 0.0, "paused": False,
            "stats": {}, "day_start_equity": 10000.0, "peak_equity": 10000.0}


def _short_put():
    return {"id": "SMP-option-2026-12-11", "source": "option", "ticker": "SMP", "action": "POSITION",
            "strategy": "cash_secured_put", "bullish": True,
            "contract": {"expiry": "2027-12-17", "legs": [{"side": "sell", "right": "put", "strike": 40}]},
            "option_exits": {"stop_pl": -57}}


def _place(tr, quote, ledger):
    with patch("common.option_quote", return_value=quote), \
         patch("common.last_price", return_value=43.27), \
         patch("common.get_daily_bars", return_value=None), \
         patch("common.ntfy") as ntfy:
        ok = confirm.place(tr, ledger, force=True)
    return ok, ntfy


class TestNoMarket(unittest.TestCase):
    def setUp(self):
        self.ledger = _ledger()

    def test_smp_zero_bid_not_traded(self):
        ok, ntfy = _place(_short_put(), {"bid": 0.0, "ask": 4.9, "last": 0.0}, self.ledger)
        self.assertFalse(ok)
        self.assertEqual(self.ledger["positions"], [])
        self.assertEqual(self.ledger["option_cash"], 10000.0)
        title, body = ntfy.call_args[0][0], ntfy.call_args[0][1]
        self.assertEqual(title, "Skipped SMP: no real market in the $40 put")
        self.assertIn("bid 0.00 / ask 4.90", body)
        self.assertIn("Trade ID: SMP-option-2026-12-11", body)

    def test_wide_gap_not_traded(self):
        ok, ntfy = _place(_short_put(), {"bid": 1.0, "ask": 1.5, "last": 1.2}, self.ledger)  # gap 40% of 1.25
        self.assertFalse(ok)
        self.assertIn("gap 40% of the middle price", ntfy.call_args[0][1])

    def test_normal_quote_still_trades(self):
        ok, _ = _place(_short_put(), {"bid": 2.0, "ask": 2.2, "last": 2.1}, self.ledger)  # gap 9.5%
        self.assertTrue(ok)
        self.assertEqual(len(self.ledger["positions"]), 1)

    def test_spread_with_one_bad_leg_not_traded(self):
        tr = {"id": "IBIT-x", "source": "option", "ticker": "IBIT", "action": "SPREAD",
              "contract": {"expiry": "2027-12-17", "legs": [{"side": "buy", "right": "put", "strike": 27},
                                                            {"side": "sell", "right": "put", "strike": 20}]},
              "option_exits": {"stop_price": 29.68}}

        def quote(ticker, expiry, strike, right):
            return {"bid": 2.88, "ask": 3.0, "last": 2.9} if strike == 27 else {"bid": 0.0, "ask": 0.73, "last": 0.7}

        with patch("common.option_quote", side_effect=quote), \
             patch("common.last_price", return_value=26.41), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy") as ntfy:
            ok = confirm.place(tr, self.ledger, force=True)
        self.assertFalse(ok)
        self.assertEqual(ntfy.call_args[0][0], "Skipped IBIT: no real market in the $20 put")

    def test_reason_edges(self):
        self.assertIsNone(common.no_market_reason({"bid": 0.93, "ask": 1.08}))  # gap 14.9%
        self.assertIsNotNone(common.no_market_reason({"bid": 0.92, "ask": 1.09}))  # gap 16.9%
        self.assertIsNotNone(common.no_market_reason({"bid": 1.0, "ask": 0.0}))


class TestAlertWords(unittest.TestCase):
    def test_contract_words(self):
        self.assertEqual(check._contract_words(
            {"expiry": date(2027, 1, 15), "legs": [{"side": "sell", "right": "put", "strike": 40}]}),
            "sell Jan 15, 2027 $40 put")
        self.assertEqual(check._contract_words(
            {"expiry": date(2027, 2, 19), "legs": [{"side": "buy", "right": "put", "strike": 27},
                                                   {"side": "sell", "right": "put", "strike": 20}]}),
            "buy Feb 19, 2027 $27 put, sell Feb 19, 2027 $20 put")
        self.assertEqual(check._contract_words({"right": "call", "strike": 45, "expiry": "2026-12-18"}),
                         "buy Dec 18, 2026 $45 call")
        self.assertEqual(check._contract_words(
            {"expiry": "2027-12-17", "legs": [{"side": "buy", "right": "stock"},
                                              {"side": "sell", "right": "call", "strike": 52.5}]}),
            "buy 100 shares, sell Dec 17, 2027 $52.5 call")

    def test_earnings_after_expiry_not_held_through(self):
        tr = _short_put()
        tr["contract"]["expiry"] = date(2027, 1, 15)
        tr["earnings_date"] = "2027-02-25"
        w = check._earnings_warning(tr, date(2026, 12, 14))
        self.assertEqual(w, "Earnings on 2027-02-25 come after this option expires (2027-01-15), "
                            "so the trade won't be held through them.")
        tr["earnings_date"] = "2027-01-05"
        self.assertIn("would be held through them", check._earnings_warning(tr, date(2026, 12, 14)))


if __name__ == "__main__":
    unittest.main()
