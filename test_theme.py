"""SKILL.md section 7 (2026-12-19a): stocks whose prices move closely together are one idea,
so their combined dollars at risk stay within the one-idea limit (this buy's own risk budget)."""
import unittest
from unittest.mock import patch
import os
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import common
import confirm

_fa_page_patch = patch("fa_needed.write_page", return_value=([], [], []))


def setUpModule():
    _fa_page_patch.start()


def tearDownModule():
    _fa_page_patch.stop()


DAYS = [date(2026, 1, 2) + timedelta(days=i) for i in range(250)]
_rng = np.random.default_rng(7)
BASE = pd.Series(_rng.normal(0, 0.02, 250), index=pd.Index(DAYS))
SAME = BASE * 1.5  # correlation 1.0 with BASE
OTHER = pd.Series(np.random.default_rng(99).normal(0, 0.02, 250), index=pd.Index(DAYS))  # about 0


def _pos(ticker, qty, entry, stop, **kw):
    p = {"id": ticker, "ticker": ticker, "action": "BUY", "entry_price": entry, "quantity": qty,
         "stop": stop, "target": entry * 2, "is_option": False}
    p.update(kw)
    return p


class TestSkillPlaybookTheme(unittest.TestCase):
    def _run(self, positions, returns, prices, qty=10.0, fill=50.0, stop=40.0, risk_frac=0.01, equity=10000.0):
        tr = {"id": "NEW-1", "ticker": "NEW", "action": "BUY", "source": "forensic", "status": "awaiting_confirm"}
        ledger = {"cash": 5000.0, "positions": positions}
        sent = []
        with patch("common.daily_returns", side_effect=lambda t: returns.get(t)), \
             patch("common.last_price", side_effect=lambda t: prices.get(t)), \
             patch("confirm._compute_equity", return_value=equity), \
             patch("common.ntfy", side_effect=lambda t, b, **k: sent.append((t, b))):
            out = confirm._theme_limit(tr, ledger, "NEW", qty, fill, stop, risk_frac)
        return out, tr, sent

    # SKILL.md section 7: a stock that moves with nothing held is bought at full size.
    def test_s7_unrelated_holding_full_size(self):
        out, tr, sent = self._run([_pos("A", 20, 30.0, 20.0)], {"NEW": BASE, "A": OTHER}, {"A": 30.0})
        self.assertEqual(out, 10.0)
        self.assertEqual(sent, [])
        self.assertEqual(tr["status"], "awaiting_confirm")

    # SKILL.md section 7: a theme already using the whole one-idea limit blocks the buy; nothing is sold.
    def test_s7_theme_full_is_shelved_14_days(self):
        # held A: 20 sh x (30 - 20) = $200 at risk; limit 1% of $10,000 = $100
        positions = [_pos("A", 20, 30.0, 20.0)]
        out, tr, sent = self._run(positions, {"NEW": BASE, "A": SAME}, {"A": 30.0})
        retry = (common.now_ny().date() + timedelta(days=common.RETRY_DAYS)).isoformat()
        self.assertEqual(out, 0)
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["retry_after"], retry)
        self.assertEqual(sent[0][0], f"NEW: theme limit, trying again {retry}")
        self.assertIn("A (1.00)", sent[0][1])
        self.assertEqual(len(positions), 1)

    # SKILL.md section 7: room left in the theme -> the buy shrinks to fit.
    def test_s7_partial_room_buys_smaller(self):
        # held A: 6 sh x (30 - 20) = $60; limit $100 -> $40 room; $40 / (50 - 40) = 4 shares (>= 10/3)
        out, tr, sent = self._run([_pos("A", 6, 30.0, 20.0)], {"NEW": BASE, "A": SAME}, {"A": 30.0})
        self.assertEqual(out, 4.0)
        self.assertEqual(sent[0][0], "NEW: smaller buy, theme limit")

    # Under a third of the normal buy is dust: shelved instead.
    def test_dust_room_is_shelved(self):
        # held A: 8 sh x 10 = $80; room $20 -> 2 shares < 10/3
        out, tr, sent = self._run([_pos("A", 8, 30.0, 20.0)], {"NEW": BASE, "A": SAME}, {"A": 30.0})
        self.assertEqual(out, 0)
        self.assertIn("retry_after", tr)

    # Risk uses today's price: a holding far above its stop has more at risk.
    def test_risk_uses_current_price(self):
        # 6 sh x (35 - 20) = $90 at today's price -> $10 room -> 1 share -> shelved
        out, tr, sent = self._run([_pos("A", 6, 30.0, 20.0)], {"NEW": BASE, "A": SAME}, {"A": 35.0})
        self.assertEqual(out, 0)

    # Options and POSITION trades are not counted.
    def test_options_not_counted(self):
        positions = [_pos("A", 20, 30.0, 20.0, is_option=True, action="SPREAD"),
                     _pos("B", 20, 30.0, 20.0, action="POSITION", is_option=False)]
        out, tr, sent = self._run(positions, {"NEW": BASE, "A": SAME, "B": SAME}, {"A": 30.0, "B": 30.0})
        self.assertEqual(out, 10.0)

    # Can't tell whether they move together -> no buy, try again next trading day.
    def test_missing_history_can_not_verify(self):
        out, tr, sent = self._run([_pos("A", 1, 30.0, 20.0)], {"NEW": BASE, "A": None}, {"A": 30.0})
        self.assertEqual(out, 0)
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["retry_after"], (common.now_ny().date() + timedelta(days=1)).isoformat())
        self.assertEqual(sent[0][0], "NEW can not verify theme")

    def test_no_holdings_full_size(self):
        out, tr, sent = self._run([], {"NEW": BASE}, {})
        self.assertEqual(out, 10.0)


class TestCorrelation(unittest.TestCase):
    def test_same_moves_is_one(self):
        self.assertAlmostEqual(common.correlation(BASE, SAME), 1.0, places=6)

    def test_unrelated_is_low(self):
        self.assertLess(abs(common.correlation(BASE, OTHER)), 0.3)

    def test_too_few_shared_days_is_none(self):
        self.assertIsNone(common.correlation(BASE, SAME.iloc[:common.THEME_MIN_DAYS - 1]))

    def test_missing_is_none(self):
        self.assertIsNone(common.correlation(BASE, None))

    def test_daily_returns_from_bars(self):
        idx = pd.DatetimeIndex([pd.Timestamp(d) for d in DAYS[:5]]).tz_localize("America/New_York")
        hist = pd.DataFrame({"Close": [10.0, 11.0, 11.0, 12.1, 0.0]}, index=idx)
        with patch("common.get_daily_bars", return_value=hist):
            r = common.daily_returns("X")
        self.assertEqual(len(r), 3)  # zero close dropped
        self.assertAlmostEqual(r.iloc[0], np.log(1.1))


class TestPlaceUsesThemeLimit(unittest.TestCase):
    """confirm.place runs the theme limit on a real stock buy."""

    def _place(self, held_returns):
        tr = {"id": "NEW-1", "ticker": "NEW", "action": "BUY", "source": "forensic", "status": "awaiting_confirm",
              "exit_plan": {"stop": 40.0, "target": 80.0}}
        ledger = {"cash": 5000.0, "option_cash": 0.0, "stats": {}, "closed_trades": [],
                  "positions": [_pos("A", 20, 30.0, 20.0)]}  # $200 at risk at $30
        sent = []
        with patch("common.last_price", side_effect=lambda t: 50.0 if t == "NEW" else 30.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.resolve_level", side_effect=lambda spec, refs, entry=None: spec), \
             patch("common.daily_returns", side_effect=lambda t: BASE if t == "NEW" else held_returns), \
             patch("common.ntfy", side_effect=lambda t, b, **k: sent.append(t)):
            ok = confirm.place(tr, ledger, force=True)
        return ok, tr, ledger, sent

    def test_correlated_theme_full_not_bought(self):
        ok, tr, ledger, sent = self._place(SAME)
        self.assertFalse(ok)
        self.assertEqual(tr["status"], "active")
        self.assertIn("retry_after", tr)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["cash"], 5000.0)
        self.assertTrue(sent[-1].startswith("NEW: theme limit"))

    def test_unrelated_is_bought(self):
        ok, tr, ledger, sent = self._place(OTHER)
        self.assertTrue(ok)
        self.assertEqual(tr["status"], "filled")
        self.assertEqual([p["ticker"] for p in ledger["positions"]], ["A", "NEW"])


if __name__ == "__main__":
    unittest.main()
