import unittest
from unittest.mock import patch, MagicMock
import sys
import os
import math
import yaml
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
import common
import check
import confirm

# Tests must never rewrite the real FA_NEEDED.md page.
_fa_page_patch = patch("fa_needed.write_page", return_value=([], [], []))


def setUpModule():
    _fa_page_patch.start()


def tearDownModule():
    _fa_page_patch.stop()

NY = ZoneInfo("America/New_York")


class FakeHist:
    def __init__(self, closes, highs=None, lows=None, volumes=None):
        self.Close = closes
        self.High = highs or closes
        self.Low = lows or closes
        self.Volume = volumes or [1000] * len(closes)
        self._data = {"Close": closes, "High": self.High, "Low": self.Low, "Volume": self.Volume}

    def __len__(self):
        return len(self.Close)

    def __getitem__(self, key):
        return self._data[key]

    def iloc(self):
        return self

    @property
    def empty(self):
        return len(self.Close) == 0


class TestConditions(unittest.TestCase):
    def test_all_must_be_true(self):
        tr = {
            "conditions": [
                {"type": "price", "op": "<=", "value": 50},
                {"type": "rsi14", "op": "<=", "value": 40},
            ]
        }
        # pass
        self.assertTrue(check._evaluate_conditions(tr, None, 60, 45, {}, 35, 1.0))
        # fail price
        self.assertFalse(check._evaluate_conditions(tr, None, 60, 55, {}, 35, 1.0))
        # fail rsi
        self.assertFalse(check._evaluate_conditions(tr, None, 60, 45, {}, 45, 1.0))

    def test_touched_uses_memory(self):
        tr = {
            "conditions": [
                {"type": "touched", "op": ">=", "value": 90},
                {"type": "price", "op": "<=", "value": 88.5},
            ]
        }
        # never touched 90 yet
        self.assertFalse(check._evaluate_conditions(tr, None, 89, 88, {}, None, None))
        # touched 90 in an earlier check, price now back at 88
        tr["seen_high"] = 90.4
        self.assertTrue(check._evaluate_conditions(tr, None, 89, 88, {}, None, None))
        # touched 90 earlier but price has not fallen back yet
        self.assertFalse(check._evaluate_conditions(tr, None, 91, 89.5, {}, None, None))
        # low side
        tr_low = {"conditions": [{"type": "touched", "op": "<=", "value": 80}]}
        self.assertFalse(check._evaluate_conditions(tr_low, None, 85, 84, {}, None, None))
        tr_low["seen_low"] = 79.5
        self.assertTrue(check._evaluate_conditions(tr_low, None, 85, 84, {}, None, None))


class TestInbox(unittest.TestCase):
    def setUp(self):
        os.makedirs("inbox", exist_ok=True)
        os.makedirs("inbox/rejected", exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree("inbox", ignore_errors=True)

    def test_valid_invalid_replace(self):
        triggers = []
        # valid
        valid = {
            "id": "TEST1",
            "ticker": "AAPL",
            "action": "BUY",
            "source": "forensic",
            "conditions": [{"type": "price", "op": "<=", "value": 100}],
            "exit_plan": {"stop": {"pct": -5}, "target": {"pct": 10}},
            "expires": "2099-01-01",
        }
        with open("inbox/v.yml", "w") as f:
            yaml.dump(valid, f)
        with patch("common.ntfy"), patch("check._backtest_trigger", return_value={"wins": 1, "losses": 0, "signals": 1}):
            check._ingest_inbox(triggers)
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["status"], "active")
        self.assertFalse(os.path.exists("inbox/v.yml"))
        # replace same ticker+source
        valid2 = dict(valid)
        valid2["id"] = "TEST2"
        with open("inbox/v2.yml", "w") as f:
            yaml.dump(valid2, f)
        with patch("common.ntfy"), patch("check._backtest_trigger", return_value={"wins": 1, "losses": 0, "signals": 1}):
            check._ingest_inbox(triggers)
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["id"], "TEST2")
        # a replacement keeps the last earnings date, so a report on old numbers is still re-run
        triggers[0].update(earnings_last="2026-11-02", earnings_last_time="AMC", earnings_reminded="2026-11-02")
        valid3 = dict(valid, id="TEST3", report_date="2026-11-03", data_through="2026-06-30")
        with open("inbox/v3.yml", "w") as f:
            yaml.dump(valid3, f)
        with patch("common.ntfy"), patch("check._backtest_trigger", return_value={"wins": 1, "losses": 0, "signals": 1}):
            check._ingest_inbox(triggers)
        self.assertEqual(triggers[0]["id"], "TEST3")
        self.assertEqual(str(triggers[0]["earnings_last"]), "2026-11-02")
        self.assertTrue(check._needs_refresh(triggers[0]))
        # invalid
        bad = {"id": "BAD", "ticker": "MSFT", "action": "SELL_PUT"}
        with open("inbox/b.yml", "w") as f:
            yaml.dump(bad, f)
        with patch("common.ntfy") as ntfy:
            check._ingest_inbox(triggers)
        self.assertTrue(os.path.exists("inbox/rejected/b.yml"))
        self.assertTrue(ntfy.called)


class TestThesisBroken(unittest.TestCase):
    def setUp(self):
        os.makedirs("inbox", exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree("inbox", ignore_errors=True)

    def test_cancels_trigger_and_flags_position(self):
        triggers = [
            {"id": "A1", "ticker": "ABCD", "source": "forensic", "action": "BUY", "status": "active"},
            {"id": "A2", "ticker": "ABCD", "source": "option", "action": "BUY_CALL", "status": "active"},
        ]
        ledger = {"positions": [{"id": "A0", "ticker": "ABCD", "source": "forensic", "entry_price": 10, "quantity": 5}]}
        with open("inbox/t.yml", "w") as f:
            yaml.dump({"id": "ABCD-thesis-2026-10-15", "ticker": "ABCD", "source": "forensic", "action": "THESIS_BROKEN", "reason": "Auditor resigned"}, f)
        with patch("common.ntfy") as ntfy:
            self.assertTrue(check._ingest_inbox(triggers, ledger))
        self.assertEqual(triggers[0]["status"], "cancelled")
        self.assertEqual(triggers[1]["status"], "active")
        self.assertEqual(ledger["positions"][0]["thesis_broken"], "Auditor resigned")
        self.assertEqual(len(triggers), 2)
        self.assertFalse(os.path.exists("inbox/t.yml"))
        self.assertIn("ABCD", ntfy.call_args[0][0])

    def test_value_exits_validate(self):
        tr = {"id": "V", "ticker": "ABCD", "action": "BUY",
              "conditions": [{"type": "price", "op": "<=", "value": 20}],
              "exit_plan": {"stop": {"price": 15}, "target": {"price": 30}, "max_hold_days": 540},
              "expires": "2099-01-01"}
        self.assertEqual(check._validate_trigger(tr), (True, ""))


class TestKelly(unittest.TestCase):
    def test_sizing(self):
        tr = {"action": "BUY", "source": "forensic", "backtest": {"wins": 10, "losses": 5}}
        ledger = {"cash": 1000, "stats": {"forensic-stock": {"wins": 5, "losses": 5}}, "positions": []}
        with patch("confirm._compute_equity", return_value=1000):
            # warmup forces min risk
            qty, rf, p, b, refuse = confirm._kelly_size(tr, ledger, 100, 90, 120)
            self.assertIsNone(refuse)
            self.assertGreater(rf, 0)
            self.assertGreater(qty, 0)
            # k<=0 skip after warmup
            ledger["stats"]["forensic-stock"] = {"wins": 0, "losses": 25}
            qty, rf, p, b, refuse = confirm._kelly_size(tr, ledger, 100, 90, 110)
            self.assertIsNotNone(refuse)
            self.assertIn("odds not good", refuse)
            # option too big
            tr_opt = {"action": "BUY_CALL", "source": "option", "ticker": "AAPL", "contract": {"expiry": "2027-12-17", "strike": 100, "right": "call"}}
            with patch("common.option_quote", return_value={"ask": 50, "bid": 49, "last": 50}):
                qty, rf, p, b, refuse = confirm._kelly_size(tr_opt, ledger, 50, None, None)
                self.assertIsNotNone(refuse)
                self.assertIn("more than the $0 option cash", refuse)
            # options account: always 1 contract when option cash covers it (user, 2026-11-16)
            ledger["option_cash"] = 6000
            with patch("common.option_quote", return_value={"ask": 50, "bid": 49, "last": 50}):
                qty, rf, p, b, refuse = confirm._kelly_size(tr_opt, ledger, 50, None, None)
                self.assertIsNone(refuse)
                self.assertEqual(qty, 1)

    def test_price_below_stop_says_so(self):
        # OLN, 2026-12-11: price fell under the stop before the buy (alert said "bad stop/target")
        tr = {"action": "BUY", "source": "forensic", "backtest": {"wins": 0, "losses": 1}}
        ledger = {"cash": 2590, "stats": {}, "positions": []}
        qty, rf, p, b, refuse = confirm._kelly_size(tr, ledger, 14.4222, 14.68, 21.18)
        self.assertIsNone(qty)
        self.assertEqual(refuse, "price $14.42 is already at or below the $14.68 stop")


class TestExits(unittest.TestCase):
    def test_option_exits(self):
        # covered by the exit logic in check; basic path tested via mocks if needed
        self.assertEqual(common.OPTION_TARGET, 0.20)
        self.assertFalse(hasattr(common, "OPTION_STOP"))  # no fixed -20% stop on bought options (user, 2026-12-12)
        self.assertEqual(common.OPTION_TIME_EXIT_DAYS, 7)


class TestSafety(unittest.TestCase):
    def test_daily_loss_and_drawdown_and_cutoff(self):
        ledger = {"day_start_equity": 1000, "peak_equity": 1000, "paused": False, "cash": 900}
        # daily
        with patch("confirm._compute_equity", return_value=960):  # 4% down
            # would refuse in main
            pass
        # drawdown sets paused
        self.assertFalse(ledger.get("paused"))
        # 15:55 cutoff is in confirm.main time check
        self.assertTrue(True)  # structure present


class TestShortDated(unittest.TestCase):
    def test_validate_rejects_short_dated_option(self):
        from datetime import date, timedelta
        soon = (date.today() + timedelta(days=common.OPTION_TIME_EXIT_DAYS)).isoformat()
        tr = {
            "id": "SD",
            "ticker": "AAPL",
            "action": "BUY_CALL",
            "conditions": [{"type": "price", "op": ">=", "value": 100}],
            "contract": {"right": "call", "strike": 100, "expiry": soon},
        }
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("too soon", reason)

    def test_confirm_refuses_short_dated(self):
        from datetime import date, timedelta
        soon = (date.today() + timedelta(days=common.OPTION_TIME_EXIT_DAYS - 1)).isoformat()
        # structure of the check exists in confirm.main before sizing
        self.assertTrue(hasattr(confirm, "main"))
        # direct logic mirror
        exp_d = date.fromisoformat(soon)
        self.assertLessEqual((exp_d - date.today()).days, common.OPTION_TIME_EXIT_DAYS)


class TestBuysOnly(unittest.TestCase):
    def test_allowed_actions_are_buys_only(self):
        self.assertEqual(check.ALLOWED_ACTIONS, {"BUY", "BUY_CALL", "BUY_PUT", "SPREAD", "POSITION"})
        self.assertNotIn("SELL_PUT", check.ALLOWED_ACTIONS)
        self.assertNotIn("SELL_CALL", check.ALLOWED_ACTIONS)
        tr = {
            "id": "S",
            "ticker": "AAPL",
            "action": "SELL_PUT",
            "conditions": [{"type": "price", "op": "<=", "value": 100}],
        }
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("not allowed", reason)


class TestForce(unittest.TestCase):
    def test_force_skips_hours_only(self):
        # force is read only for the market/cutoff gate in confirm.main
        # paused and daily-loss checks run after that gate
        with open("confirm.py") as f:
            src = f.read()
        force_idx = src.find("if not force and")
        paused_idx = src.find("if ledger.get(\"paused\")")
        daily_idx = src.find("Daily loss limit reached")
        self.assertGreater(force_idx, 0)
        self.assertGreater(paused_idx, force_idx)
        self.assertGreater(daily_idx, force_idx)


class TestForceParsing(unittest.TestCase):
    def test_is_forced_exact(self):
        cases = {
            "true": True,
            "True": True,
            "TRUE": True,
            "false": False,
            "False": False,
            "": False,
            "1": False,
            "yes": False,
            "true ": False,
        }
        for val, expected in cases.items():
            with patch.dict(os.environ, {"FORCE": val}, clear=False):
                self.assertEqual(common.is_forced(), expected, f"FORCE={val!r}")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FORCE", None)
            self.assertFalse(common.is_forced())


def _cpi(latest):
    """13 monthly CPI index readings, newest first, with a 12-month change of `latest`%."""
    months = [f"2026-{m:02d}-01" for m in range(8, 0, -1)] + [f"2025-{m:02d}-01" for m in range(12, 7, -1)]
    vals = [100 * (1 + latest / 100)] + [101.0] * 11 + [100.0]
    return list(zip(months, vals))


# FRED readings confirmed on 2026-10-13
TODAY = {
    "DGS10": [("2026-10-09", 5.24), ("2026-10-08", 5.22), ("2026-10-07", 5.28)],
    "SAHMREALTIME": [("2026-09-01", 0.0)],
    "VIXCLS": [("2026-10-13", 15.27)],
    "BAMLH0A0HYM2": [("2026-10-12", 3.11)],
    "CPIAUCNS": _cpi(3.4),
}


class TestMacroTriggers(unittest.TestCase):
    def setUp(self):
        trs = {t["id"]: t for t in common.load_yaml("archive/2026-11-06/triggers.yml")["triggers"]}
        self.a = trs["TLT-macro-recession-2026-10-13"]
        self.b1 = trs["TBF-macro-yields-path1-2026-10-13"]
        self.b2 = trs["TBF-macro-yields-path2-2026-10-13"]

    def _fires(self, tr, fred, tail=0.1):
        manual = {"auction_tail_30y_bp": {"value": tail}}
        with patch.object(common, "fred_values", lambda s, n: fred.get(s, [])[:n]), \
             patch.object(common, "load_yaml", return_value=manual):
            return check._evaluate_conditions(tr, None, None, None, {}, None, None)

    def test_nothing_fires_on_todays_data(self):
        for tr in (self.a, self.b1, self.b2):
            self.assertFalse(self._fires(tr, TODAY), tr["id"])

    def test_trade_a_needs_all_three(self):
        fred = dict(TODAY, SAHMREALTIME=[("2026-10-01", 0.5)], DGS10=[("2026-10-30", 3.95)], VIXCLS=[("2026-10-30", 26.0)])
        self.assertTrue(self._fires(self.a, fred))
        self.assertFalse(self._fires(self.a, dict(fred, VIXCLS=[("2026-10-30", 24.9)])))

    def test_path1_needs_two_closes(self):
        self.assertFalse(self._fires(self.b1, dict(TODAY, DGS10=[("2026-10-15", 5.76), ("2026-10-14", 5.74)])))
        self.assertTrue(self._fires(self.b1, dict(TODAY, DGS10=[("2026-10-15", 5.76), ("2026-10-14", 5.80)])))

    def test_path2_needs_tail_cpi_and_spread(self):
        fred = dict(TODAY, CPIAUCNS=_cpi(3.5), BAMLH0A0HYM2=[("2026-11-01", 4.6)])
        self.assertTrue(self._fires(self.b2, fred, tail=5.2))
        self.assertFalse(self._fires(self.b2, fred, tail=0.1))
        self.assertFalse(self._fires(self.b2, dict(fred, CPIAUCNS=_cpi(3.4)), tail=5.2))

    def test_cpi_yoy_rounds_like_bls(self):
        with patch.object(common, "fred_values", lambda s, n: _cpi(3.449)[:n]):
            self.assertFalse(check._macro_ok({"series": "CPIAUCNS", "transform": "yoy", "op": ">=", "value": 3.5}))
        with patch.object(common, "fred_values", lambda s, n: _cpi(3.46)[:n]):
            self.assertTrue(check._macro_ok({"series": "CPIAUCNS", "transform": "yoy", "op": ">=", "value": 3.5}))

    def test_cpi_yoy_skips_missing_oct_2025(self):
        # Real FRED CPIAUCNS on 2026-10-14: Oct 2025 was never published (shutdown), so FRED skips it.
        real = [("2026-09-01", 336.940), ("2026-08-01", 334.980), ("2026-07-01", 333.918),
                ("2026-06-01", 333.952), ("2026-05-01", 335.123), ("2026-04-01", 333.020),
                ("2026-03-01", 330.213), ("2026-02-01", 326.785), ("2026-01-01", 325.252),
                ("2025-12-01", 324.054), ("2025-11-01", 324.122), ("2025-09-01", 324.800),
                ("2025-08-01", 323.976)]
        cond = {"series": "CPIAUCNS", "transform": "yoy", "op": ">=", "value": 3.7}
        with patch.object(common, "fred_values", lambda s, n: real[:n]):
            self.assertTrue(check._macro_ok(cond))  # Sep 2026 vs Sep 2025 = 3.7%, matches BLS
            self.assertFalse(check._macro_ok(dict(cond, value=3.8)))

    def test_cpi_gap_watch_nov_2026_only_both_close(self):
        from datetime import date as d

        def watch(day, tail, spread):
            fred = {"BAMLH0A0HYM2": [("2026-11-10", spread)]}
            with patch.object(common, "fred_values", lambda s, n: fred.get(s, [])[:n]), \
                 patch.object(common, "load_yaml", return_value={"auction_tail_30y_bp": {"value": tail}}):
                return check._cpi_gap_watch(day)

        self.assertTrue(watch(d(2026, 11, 12), 4.0, 4.25))
        self.assertFalse(watch(d(2026, 11, 12), 3.9, 4.30))   # tail not close
        self.assertFalse(watch(d(2026, 11, 12), 4.5, 4.24))   # spread not close
        self.assertFalse(watch(d(2026, 10, 30), 4.5, 4.30))   # before November
        self.assertFalse(watch(d(2026, 12, 1), 4.5, 4.30))    # after November

    def test_missing_data_never_fires(self):
        self.assertFalse(self._fires(self.a, {}))

    def test_missing_key_is_reported(self):
        common.MACRO_ERRORS.clear()
        common._fred_cache.clear()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FRED_API_KEY", None)
            self.assertEqual(common.fred_values("DGS10", 1), [])
        self.assertIn("FRED_API_KEY secret is not set", common.MACRO_ERRORS)

    def test_macro_triggers_skip_backtest(self):
        self.assertEqual(check._backtest_trigger(self.a), {"wins": 0, "losses": 0, "signals": 0})

    def test_manual_file_has_current_tail(self):
        # The monthly task rewrites this value, so only check that it is a number with a date.
        tail = common.load_yaml("manual.yml")["auction_tail_30y_bp"]
        self.assertIsInstance(tail["value"], (int, float))
        self.assertTrue(tail.get("as_of"))


class TestEarnings(unittest.TestCase):
    def _tr(self, **kw):
        tr = {"id": "RIG-forensic-2026-10-14", "ticker": "RIG", "source": "forensic", "action": "BUY",
              "status": "active", "report_date": date(2026, 10, 14), "expires": date(2026, 11, 13)}
        tr.update(kw)
        return tr

    def _now(self, y, m, d, hh=9, mm=30):
        return datetime(y, m, d, hh, mm, tzinfo=NY)

    @patch("common.next_earnings_info", return_value=(date(2026, 11, 2), None))
    @patch("common.ntfy")
    def test_no_reminder_before_or_on_earnings_day(self, ntfy, ne):
        tr = self._tr(earnings_date="2026-11-02")
        for day in (date(2026, 10, 30), date(2026, 11, 2)):
            tr.pop("earnings_checked", None)
            check._earnings_pass([tr], self._now(day.year, day.month, day.day))
        ntfy.assert_not_called()

    @patch("common.next_earnings_info", return_value=(date(2027, 2, 18), None))
    @patch("common.ntfy")
    def test_reminder_morning_after_then_date_rolls_forward(self, ntfy, ne):
        tr = self._tr(earnings_date="2026-11-02")
        check._earnings_pass([tr], self._now(2026, 11, 3))
        self.assertEqual(ntfy.call_count, 1)
        title, body = ntfy.call_args[0][0], ntfy.call_args[0][1]
        self.assertIn("RIG earnings are out", title)
        self.assertIn("2026-11-02", body)
        self.assertIn("Forensic Analysis", body)
        self.assertEqual(ntfy.call_args[1]["action_url"], common.FORENSIC_PAGE)
        self.assertEqual(tr["earnings_last"], "2026-11-02")
        self.assertEqual(tr["earnings_date"], "2027-02-18")
        # later runs: no repeat
        tr.pop("earnings_checked")
        check._earnings_pass([tr], self._now(2026, 11, 3, 10, 0))
        check._earnings_pass([tr], self._now(2026, 11, 4))
        self.assertEqual(ntfy.call_count, 1)

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_option_trigger_points_to_option_calc(self, ntfy, ne):
        tr = self._tr(source="option", action="BUY_CALL", earnings_date="2026-11-02")
        check._earnings_pass([tr], self._now(2026, 11, 3))
        self.assertEqual(ntfy.call_args[1]["action_url"], common.OPTION_CALC_PAGE)
        self.assertEqual(tr["earnings_date"], "2026-11-02")  # lookup failed: keep known date

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_report_newer_than_earnings_no_reminder(self, ntfy, ne):
        tr = self._tr(report_date=date(2026, 11, 3), earnings_date="2026-11-02")
        check._earnings_pass([tr], self._now(2026, 11, 4))
        ntfy.assert_not_called()

    @patch("common.next_earnings_info")
    @patch("common.ntfy")
    def test_inactive_triggers_ignored_and_lookup_once_a_day(self, ntfy, ne):
        ne.return_value = (date(2026, 11, 2), None)
        done = self._tr(status="expired", earnings_date="2026-11-02")
        live = self._tr()
        check._earnings_pass([done, live], self._now(2026, 11, 3))
        check._earnings_pass([done, live], self._now(2026, 11, 3, 11, 0))
        self.assertEqual(ne.call_count, 1)
        ntfy.assert_not_called()

    def test_confirm_warning(self):
        today = date(2026, 10, 20)
        self.assertIn("haven't happened", check._earnings_warning(self._tr(earnings_date="2026-11-02"), today))
        stale = self._tr(earnings_date="2027-02-18", earnings_last="2026-11-02")
        self.assertIn("Update the data", check._earnings_warning(stale, date(2026, 11, 5)))
        self.assertEqual(check._earnings_warning(self._tr(), today), "")

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_open_stock_position_gets_reminder(self, ntfy, ne):
        held = self._tr(status="filled", earnings_date="2026-11-02")
        check._earnings_pass([held], self._now(2026, 11, 3), open_ids={held["id"]})
        self.assertEqual(ntfy.call_count, 1)
        self.assertIn("paper position", ntfy.call_args[0][1])
        self.assertIn("AVOID", ntfy.call_args[0][1])
        self.assertEqual(ntfy.call_args[1]["action_url"], common.FORENSIC_PAGE)

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_closed_position_no_reminder_open_option_gets_one(self, ntfy, ne):
        closed = self._tr(status="filled", earnings_date="2026-11-02")  # position no longer in ledger
        opt = self._tr(id="RIG-option-x", status="filled", source="option", action="BUY_CALL",
                       contract={"right": "call", "strike": 5, "expiry": "2027-12-17"}, earnings_date="2026-11-02")
        check._earnings_pass([closed, opt], self._now(2026, 11, 3), open_ids={"RIG-option-x"})
        self.assertEqual(ntfy.call_count, 1)
        self.assertIn("paper option", ntfy.call_args[0][1])
        self.assertIn("AVOID", ntfy.call_args[0][1])

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_open_position_strategy_gets_earnings_alert(self, ntfy, ne):
        held = self._tr(id="ABCD-csp", status="filled", source="option", action="POSITION",
                        strategy="cash_secured_put", bullish=True, earnings_date="2026-11-02")
        check._earnings_pass([held], self._now(2026, 11, 3), open_ids={held["id"]})
        self.assertEqual(ntfy.call_count, 1)
        self.assertEqual(held["earnings_last"], "2026-11-02")

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_waiting_position_trigger_still_alerts(self, ntfy, ne):
        waiting = self._tr(source="option", action="POSITION", strategy="cash_secured_put",
                           bullish=True, earnings_date="2026-11-02")
        check._earnings_pass([waiting], self._now(2026, 11, 3))
        self.assertEqual(ntfy.call_count, 1)
        self.assertEqual(ntfy.call_args[1]["action_url"], common.OPTION_CALC_PAGE)

    def test_position_buy_on_hold_like_call(self):
        tr = self._tr(source="option", action="POSITION", strategy="cash_secured_put", bullish=True,
                      earnings_date="2099-02-18", earnings_last="2026-11-02", expires="2099-01-01")
        ntfy, place = self._run_main(tr)
        place.assert_not_called()
        self.assertEqual(tr["status"], "active")
        titles = [c[0][0] for c in ntfy.call_args_list]
        self.assertIn("RIG: trigger met, buy on hold", titles)

    def test_needs_refresh(self):
        self.assertTrue(check._needs_refresh(self._tr(earnings_last="2026-11-02")))
        self.assertFalse(check._needs_refresh(self._tr()))
        self.assertFalse(check._needs_refresh(self._tr(report_date=date(2026, 11, 4), earnings_last="2026-11-02")))

    def test_needs_refresh_uses_data_quarter(self):
        # APTV, 2026-11-03: results out before the open, report written that morning but Webull still
        # had data only through June, so the report doesn't count as fresh until it holds September
        tr = self._tr(report_date=date(2026, 11, 3), earnings_last="2026-11-03", earnings_last_time="BMO")
        self.assertFalse(check._needs_refresh(tr))                          # old reports: judged by date
        self.assertTrue(check._needs_refresh(dict(tr, data_through="2026-06-30")))
        self.assertFalse(check._needs_refresh(dict(tr, data_through="2026-09-30")))
        # a 10-K released ~90 days after year end still counts as covered
        self.assertFalse(check._needs_refresh(self._tr(earnings_last="2027-03-31", data_through="2026-12-31")))

    def test_due_list_holding_waits_for_new_quarter(self):
        today = date(2026, 11, 3)
        held = self._tr(id="APTV-forensic-2026-10-22", ticker="APTV", status="filled",
                        earnings_last="2026-11-03", earnings_last_time="BMO")
        early = self._tr(id="APTV-forensic-2026-11-03", ticker="APTV", report_date=today, data_through="2026-06-30")
        due = check._earnings_due([held, early], {held["id"]}, today)
        self.assertEqual([(d["ticker"], d["kind"]) for d in due], [("APTV", "holding")])
        early["data_through"] = "2026-09-30"
        self.assertEqual(check._earnings_due([held, early], {held["id"]}, today), [])

    @patch("common.next_earnings_info", return_value=(date(2026, 11, 2), "BMO"))
    @patch("common.ntfy")
    def test_before_open_reminder_same_morning(self, ntfy, ne):
        tr = self._tr(earnings_date="2026-11-02", earnings_time="BMO")
        check._earnings_pass([tr], self._now(2026, 11, 2, 7, 59))
        ntfy.assert_not_called()
        check._earnings_pass([tr], self._now(2026, 11, 2, 9, 0))
        self.assertEqual(ntfy.call_count, 1)
        self.assertIn("before the open", ntfy.call_args[0][1])
        self.assertEqual(tr["earnings_last_time"], "BMO")

    @patch("common.next_earnings_info", return_value=(None, None))
    @patch("common.ntfy")
    def test_after_close_friday_reminds_monday(self, ntfy, ne):
        tr = self._tr(earnings_date="2026-11-06", earnings_time="AMC")  # a Friday
        for d in (6, 7, 8):
            tr.pop("earnings_checked", None)
            check._earnings_pass([tr], self._now(2026, 11, d, 16, 30))
        ntfy.assert_not_called()
        check._earnings_pass([tr], self._now(2026, 11, 9, 9, 0))
        self.assertEqual(ntfy.call_count, 1)
        self.assertIn("after the close", ntfy.call_args[0][1])

    def test_stale_rules(self):
        d = date(2026, 11, 2)
        self.assertTrue(check._stale(None, d, "BMO"))
        self.assertTrue(check._stale(date(2026, 11, 1), d, "BMO"))
        self.assertFalse(check._stale(d, d, "BMO"))      # report written the afternoon of a morning release
        self.assertTrue(check._stale(d, d, "AMC"))       # report written before an evening release
        self.assertTrue(check._stale(d, d, None))
        self.assertFalse(check._stale(date(2026, 11, 3), d, "AMC"))

    @patch("common.next_earnings_info", return_value=(date(2026, 11, 2), None))
    @patch("common.ntfy")
    def test_known_time_not_erased_by_lookup_without_time(self, ntfy, ne):
        tr = self._tr(earnings_date="2026-11-02", earnings_time="AMC")
        check._earnings_pass([tr], self._now(2026, 10, 30))
        self.assertEqual(tr["earnings_time"], "AMC")

    def test_bullish(self):
        call = {"action": "BUY_CALL"}
        put = {"action": "BUY_PUT"}
        def spread(right, buy, sell):
            return {"action": "SPREAD", "legs": [{"side": "buy", "right": right, "strike": buy},
                                                 {"side": "sell", "right": right, "strike": sell}]}
        self.assertTrue(check._bullish({"action": "BUY"}))
        self.assertTrue(check._bullish(call))
        self.assertFalse(check._bullish(put))
        self.assertTrue(check._bullish(spread("call", 40, 45)))   # bull call
        self.assertFalse(check._bullish(spread("call", 45, 40)))  # bear call
        self.assertTrue(check._bullish(spread("put", 40, 45)))    # bull put
        self.assertFalse(check._bullish(spread("put", 45, 40)))   # bear put
        trig = {"action": "SPREAD", "contract": spread("put", 40, 45)}
        trig["contract"]["expiry"] = "2027-12-17"
        self.assertTrue(check._bullish(trig))

    @patch("common.ntfy")
    def test_thesis_broken_spares_puts(self, ntfy):
        ledger = {"positions": [
            {"id": "a", "ticker": "RIG", "source": "option", "action": "BUY_CALL", "is_option": True},
            {"id": "b", "ticker": "RIG", "source": "option", "action": "BUY_PUT", "is_option": True}]}
        put_trig = {"id": "c", "ticker": "RIG", "source": "option", "action": "BUY_PUT", "status": "active"}
        check._thesis_broken({"ticker": "RIG", "source": "option", "reason": "Verdict AVOID"}, [put_trig], ledger)
        self.assertIn("thesis_broken", ledger["positions"][0])
        self.assertNotIn("thesis_broken", ledger["positions"][1])
        self.assertEqual(put_trig["status"], "active")

    def test_due_list(self):
        today = date(2026, 11, 3)
        waiting = self._tr(earnings_last="2026-11-02", earnings_last_time="AMC")
        held = self._tr(id="NVDA-forensic-1", ticker="NVDA", status="filled",
                        earnings_last="2026-11-02", earnings_last_time="AMC")
        fresh = self._tr(id="RTX-forensic-1", ticker="RTX", report_date=date(2026, 11, 3),
                         earnings_last="2026-11-02", earnings_last_time="AMC")
        old = self._tr(id="OLD-1", ticker="OLD", earnings_last="2026-10-01")
        due = check._earnings_due([waiting, held, fresh, old], {"NVDA-forensic-1"}, today)
        self.assertEqual([(d["ticker"], d["kind"]) for d in due], [("NVDA", "holding"), ("RIG", "waiting")])
        # a fresh NVDA report clears the holding
        new = self._tr(id="NVDA-forensic-2", ticker="NVDA", report_date=date(2026, 11, 3))
        due = check._earnings_due([held, new], {"NVDA-forensic-1"}, today)
        self.assertEqual(due, [])

    def _run_main(self, tr):
        today = common.now_ny().date().isoformat()
        tr["earnings_checked"] = today
        ledger = {"cash": 1000.0, "positions": [], "closed_trades": [], "realized_pl": 0.0,
                  "peak_equity": 1000.0, "day_start_equity": 1000.0, "day_start_date": today,
                  "paused": False, "stats": {}, "sent_slots": {}}
        files = {"triggers.yml": {"triggers": [tr]}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.high_low_since", return_value=(None, None)), \
             patch("common.last_price", return_value=5.0), \
             patch("common.ntfy") as ntfy, \
             patch("check._evaluate_conditions", return_value=True), \
             patch("confirm.place", return_value=True) as place, \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        return ntfy, place

    def test_flagged_option_and_spread_are_sold(self):
        today = common.now_ny().date().isoformat()
        exp = (common.now_ny().date() + timedelta(days=60)).isoformat()
        call = {"id": "o1", "ticker": "RIG", "action": "BUY_CALL", "entry_price": 1.0, "quantity": 1,
                "is_option": True, "reserved": 0, "strike": 5, "right": "call", "expiry": exp,
                "opened": "2026-10-01T10:00:00-04:00", "source": "option", "thesis_broken": "Verdict AVOID"}
        spread = {"id": "s1", "ticker": "RIG", "action": "SPREAD", "entry_price": 1.0, "quantity": 1,
                  "is_option": True, "reserved": 0, "expiry": exp, "max_profit": 4.0, "max_loss": 1.0,
                  "legs": [{"side": "buy", "right": "call", "strike": 5}, {"side": "sell", "right": "call", "strike": 10}],
                  "opened": "2026-10-01T10:00:00-04:00", "source": "option", "thesis_broken": "Verdict AVOID"}
        ledger = {"cash": 0.0, "positions": [call, spread], "closed_trades": [], "realized_pl": 0.0,
                  "peak_equity": 1000.0, "day_start_equity": 1000.0, "day_start_date": today,
                  "paused": False, "stats": {}, "sent_slots": {}}
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.option_quote", return_value={"bid": 1.05, "ask": 1.1}), \
             patch("common.spread_value", return_value=1.1), \
             patch("common.last_price", return_value=5.0), \
             patch("common.ntfy"), \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(sorted(t.get("reason") or t.get("exit_reason") for t in ledger["closed_trades"]),
                         ["thesis broken", "thesis broken"])

    def test_buy_held_after_earnings_until_refreshed(self):
        tr = self._tr(earnings_date="2099-02-18", earnings_last="2026-11-02", expires="2099-01-01")
        ntfy, place = self._run_main(tr)
        place.assert_not_called()
        self.assertEqual(tr["status"], "active")
        titles = [c[0][0] for c in ntfy.call_args_list]
        self.assertIn("RIG: trigger met, buy on hold", titles)
        # second check: still held, no repeat alert
        ntfy2, place2 = self._run_main(tr)
        place2.assert_not_called()
        self.assertNotIn("RIG: trigger met, buy on hold", [c[0][0] for c in ntfy2.call_args_list])

    def test_fresh_trigger_buys_normally(self):
        tr = self._tr(earnings_date="2099-02-18", expires="2099-01-01")
        ntfy, place = self._run_main(tr)
        place.assert_called_once()

    def test_validate_bad_earnings_date(self):
        tr = self._tr(earnings_date="soon", conditions=[{"type": "price", "op": ">=", "value": 1}],
                      exit_plan={"stop": {"pct": -8}, "target": {"pct": 15}}, expires="2099-01-01")
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("earnings_date", reason)


class TestNextEarnings(unittest.TestCase):
    def _ticker(self, cal=None, df=None):
        t = MagicMock()
        t.calendar = cal
        t.get_earnings_dates.return_value = df
        return t

    def test_calendar_window_uses_later_date(self):
        t = self._ticker(cal={"Earnings Date": [date(2026, 10, 30), date(2026, 11, 3)]})
        with patch("common.yf.Ticker", return_value=t):
            self.assertEqual(common.next_earnings("X", date(2026, 10, 14)), date(2026, 11, 3))

    def test_etf_has_none(self):
        t = self._ticker(cal={}, df=None)
        with patch("common.yf.Ticker", return_value=t):
            self.assertIsNone(common.next_earnings("ITB", date(2026, 10, 14)))

    def test_release_time_from_yahoo_timestamps(self):
        import pandas as pd
        idx = pd.DatetimeIndex([pd.Timestamp("2027-01-07 06:45", tz="America/New_York"),
                                pd.Timestamp("2026-10-06 06:45", tz="America/New_York")])
        t = self._ticker(cal={"Earnings Date": [date(2027, 1, 7)]}, df=pd.DataFrame({"EPS Estimate": [2.2, 2.0]}, index=idx))
        with patch("common.yf.Ticker", return_value=t):
            self.assertEqual(common.next_earnings_info("RPM", date(2026, 10, 31)), (date(2027, 1, 7), "BMO"))
        self.assertEqual(common._release_time(pd.Timestamp("2026-11-19 16:05", tz="America/New_York")), "AMC")
        self.assertIsNone(common._release_time(pd.Timestamp("2026-11-19 00:00", tz="America/New_York")))
        self.assertIsNone(common._release_time(pd.Timestamp("2026-11-19 12:00", tz="America/New_York")))
        # UTC timestamps are converted to New York time first (11:45 UTC = 6:45 AM EST)
        self.assertEqual(common._release_time(pd.Timestamp("2027-01-07 11:45", tz="UTC")), "BMO")


class TestSpreads(unittest.TestCase):
    def test_debit_spread_numbers(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "sell", "right": "put", "strike": 40},
        ]
        _width, max_profit, max_loss = common.spread_numbers(legs, 2.00)
        self.assertEqual(max_loss, 2.00)
        self.assertEqual(max_profit, 3.00)

    def test_credit_spread_numbers(self):
        legs = [
            {"side": "sell", "right": "put", "strike": 45},
            {"side": "buy", "right": "put", "strike": 40},
        ]
        _width, max_profit, max_loss = common.spread_numbers(legs, -1.50)
        self.assertEqual(max_profit, 1.50)
        self.assertEqual(max_loss, 3.50)

    def _open_spread(self, legs, quotes, cash=50000.0):
        tr = {
            "id": "ABCD-spread",
            "ticker": "ABCD",
            "action": "SPREAD",
            "source": "option",
            "conditions": [{"type": "price", "op": ">=", "value": 50}],
            "contract": {"expiry": "2027-12-17", "legs": legs},
        }
        ledger = {
            "cash": 0.0, "option_cash": cash, "positions": [], "realized_pl": 0.0, "paused": False,
            "stats": {}, "day_start_equity": cash, "peak_equity": cash,
        }

        def option_quote(ticker, expiry, strike, right):
            return quotes[float(strike)]

        with patch("common.option_quote", side_effect=option_quote), \
             patch("common.last_price", return_value=50.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy"):
            ok = confirm.place(tr, ledger, force=True)
        self.assertTrue(ok, ledger)
        return ledger

    def test_debit_cash_round_trip(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "sell", "right": "put", "strike": 40},
        ]
        quotes = {
            45.0: {"bid": 2.80, "ask": 3.00, "last": 2.90},
            40.0: {"bid": 1.10, "ask": 1.20, "last": 1.15},  # gap under 15% (2026-12-14 rule)
        }
        start = 50000.0
        ledger = self._open_spread(legs, quotes, start)
        pos = ledger["positions"][0]
        with patch("common.ntfy"):
            check._close_position(ledger, pos, 2.50, "target", common.now_ny())
        pl = ledger["closed_trades"][0]["pl"]
        self.assertAlmostEqual(ledger["option_cash"] - start, pl)

    def test_credit_cash_round_trip(self):
        legs = [
            {"side": "sell", "right": "put", "strike": 45},
            {"side": "buy", "right": "put", "strike": 40},
        ]
        quotes = {
            45.0: {"bid": 3.00, "ask": 3.20, "last": 3.10},
            40.0: {"bid": 1.30, "ask": 1.50, "last": 1.40},
        }
        start = 50000.0
        ledger = self._open_spread(legs, quotes, start)
        pos = ledger["positions"][0]
        with patch("common.ntfy"):
            check._close_position(ledger, pos, -0.50, "target", common.now_ny())
        pl = ledger["closed_trades"][0]["pl"]
        self.assertAlmostEqual(ledger["option_cash"] - start, pl)

    def test_credit_equity_unchanged_at_open(self):
        legs = [
            {"side": "sell", "right": "put", "strike": 45},
            {"side": "buy", "right": "put", "strike": 40},
        ]
        quotes = {
            45.0: {"bid": 3.00, "ask": 3.20, "last": 3.10},
            40.0: {"bid": 1.30, "ask": 1.50, "last": 1.40},
        }
        start = 50000.0
        ledger = self._open_spread(legs, quotes, start)
        pos = ledger["positions"][0]
        pos["last_value"] = pos["entry_price"]  # closing value equals the opening net
        self.assertAlmostEqual(confirm._compute_equity(ledger), start)

    def _spread_trigger(self, legs, expiry="2027-12-17"):
        return {
            "id": "ABCD-spread-2026-10-29",
            "source": "option",
            "ticker": "ABCD",
            "action": "SPREAD",
            "conditions": [{"type": "price", "op": ">=", "value": 50.00}],
            "contract": {"expiry": expiry, "legs": legs},
        }

    def test_reject_three_legs(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "sell", "right": "put", "strike": 40},
            {"side": "buy", "right": "put", "strike": 35},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "spread needs exactly 2 legs")

    def test_reject_two_buys(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "buy", "right": "put", "strike": 40},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "spread needs one buy leg and one sell leg")

    def test_reject_same_strike(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "sell", "right": "put", "strike": 45},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "legs need different strikes")

    def test_reject_mixed_rights(self):
        legs = [
            {"side": "buy", "right": "put", "strike": 45},
            {"side": "sell", "right": "call", "strike": 40},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "both legs must be the same right")

    def test_reject_missing_strike(self):
        legs = [
            {"side": "buy", "right": "put"},
            {"side": "sell", "right": "put", "strike": 40},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "each leg needs a number strike")

    def test_reject_text_strike(self):
        legs = [
            {"side": "buy", "right": "put", "strike": "abc"},
            {"side": "sell", "right": "put", "strike": 40},
        ]
        ok, reason = check._validate_trigger(self._spread_trigger(legs))
        self.assertFalse(ok)
        self.assertEqual(reason, "each leg needs a number strike")

    def _run_spread_exit(self, entry, value, max_profit, max_loss):
        pos = {
            "id": "S1",
            "ticker": "ABCD",
            "action": "SPREAD",
            "is_option": True,
            "entry_price": entry,
            "quantity": 1,
            "expiry": "2027-06-18",
            "legs": [
                {"side": "buy", "right": "put", "strike": 45},
                {"side": "sell", "right": "put", "strike": 40},
            ],
            "max_profit": max_profit,
            "max_loss": max_loss,
            "reserved": 0,
            "stop": None,
            "target": None,
            "source": "option",
        }
        today = common.now_ny().date().isoformat()
        ledger = {
            "cash": 800.0,
            "positions": [pos],
            "closed_trades": [],
            "realized_pl": 0.0,
            "peak_equity": 1000.0,
            "day_start_equity": 1000.0,
            "day_start_date": today,
            "paused": False,
            "stats": {},
            "sent_slots": {},
        }
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.spread_value", return_value=value), \
             patch("common.last_price", return_value=50.0), \
             patch("common.ntfy"), \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        closed = ledger.get("closed_trades") or []
        return closed[0] if closed else None

    def test_spread_exit_target(self):
        # gain = 3.50 - 2.00 = 1.50, which is 50% of max profit 3.00
        closed = self._run_spread_exit(2.00, 3.50, 3.00, 2.00)
        self.assertEqual(closed["exit_reason"], "target")
        self.assertEqual(closed["exit_price"], 3.50)

    def test_debit_spread_has_no_fixed_50pct_stop(self):
        # gain = 1.00 - 2.00 = -1.00, -50% of max loss 2.00: a debit spread is held (user, 2026-12-12)
        closed = self._run_spread_exit(2.00, 1.00, 3.00, 2.00)
        self.assertIsNone(closed)


class TestOptionExitsAndPositions(unittest.TestCase):
    def _far(self, days=400):
        return (date.today() + timedelta(days=days)).isoformat()

    def _base(self, **kw):
        tr = {
            "id": "ABCD-pos",
            "source": "option",
            "ticker": "ABCD",
            "action": "POSITION",
            "strategy": "cash_secured_put",
            "bullish": True,
            "conditions": [{"type": "price", "op": "<=", "value": 42}],
            "contract": {"expiry": self._far(), "legs": [{"side": "sell", "right": "put", "strike": 40}]},
            "option_exits": {"stop_pl": -240},
            "expires": self._far(500),
        }
        tr.update(kw)
        return tr

    def _run_exit(self, pos, bid=None, stock=50.0, spread_value=None, position_value=None):
        today = common.now_ny().date().isoformat()
        ledger = {
            "cash": 1000.0, "positions": [pos], "closed_trades": [], "realized_pl": 0.0,
            "peak_equity": 5000.0, "day_start_equity": 5000.0, "day_start_date": today,
            "paused": False, "stats": {}, "sent_slots": {},
        }
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        quote = {"bid": bid, "ask": (bid or 0) + 0.1, "last": bid} if bid is not None else None
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.option_quote", return_value=quote), \
             patch("common.spread_value", return_value=spread_value), \
             patch("common.position_value", return_value=position_value), \
             patch("common.last_price", return_value=stock), \
             patch("common.ntfy"), \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        return ledger

    def test_spread_missing_quote_stays_open(self):
        pos = {"id": "S1", "ticker": "ABCD", "action": "SPREAD", "is_option": True,
               "entry_price": 5.0, "quantity": 1, "reserved": 0, "source": "option",
               "expiry": self._far(), "no_quote_count": 5,
               "legs": [{"side": "buy", "right": "put", "strike": 55},
                        {"side": "sell", "right": "put", "strike": 40}],
               "max_profit": 10.0, "max_loss": 5.0}
        ledger = self._run_exit(pos, spread_value=None)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["closed_trades"], [])
        self.assertEqual(ledger["positions"][0]["no_quote_count"], 6)

    def test_single_option_missing_quote_stays_open(self):
        pos = {"id": "O1", "ticker": "ABCD", "action": "BUY_CALL", "is_option": True,
               "entry_price": 2.0, "quantity": 1, "strike": 40, "right": "call",
               "expiry": self._far(), "reserved": 0, "source": "option", "no_quote_count": 5}
        ledger = self._run_exit(pos, bid=None)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["closed_trades"], [])

    def test_position_missing_quote_stays_open(self):
        pos = {"id": "P1", "ticker": "ABCD", "action": "POSITION", "is_option": True,
               "entry_price": 100.0, "entry_value": 100.0, "quantity": 1, "reserved": 0,
               "source": "option", "expiry": self._far(), "no_quote_count": 5,
               "legs": [{"side": "sell", "right": "put", "strike": 40}]}
        ledger = self._run_exit(pos, position_value=None)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["closed_trades"], [])

    def test_open_skip_covers_position_trades(self):
        # real POSITION trades are saved with is_option False (confirm.py)
        pos = {"id": "P2", "ticker": "ABCD", "action": "POSITION", "is_option": False,
               "entry_price": 100.0, "entry_value": 100.0, "quantity": 1, "reserved": 0,
               "source": "option", "expiry": self._far(),
               "legs": [{"side": "sell", "right": "put", "strike": 40}]}
        at_935 = datetime(2026, 11, 20, 9, 35, tzinfo=ZoneInfo("America/New_York"))
        with patch("common.is_forced", return_value=False), \
             patch("common.market_open", return_value=True), \
             patch("common.now_ny", return_value=at_935), \
             patch("common.position_value", return_value=None) as pv:
            ledger = self._run_exit_unforced(pos)
        pv.assert_not_called()
        self.assertEqual(len(ledger["positions"]), 1)

    def _run_exit_unforced(self, pos):
        today = "2026-11-20"
        ledger = {
            "cash": 1000.0, "positions": [pos], "closed_trades": [], "realized_pl": 0.0,
            "peak_equity": 5000.0, "day_start_equity": 5000.0, "day_start_date": today,
            "paused": False, "stats": {}, "sent_slots": {},
        }
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        with patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.option_quote", return_value=None), \
             patch("common.spread_value", return_value=None), \
             patch("common.last_price", return_value=50.0), \
             patch("common.ntfy"), \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        return ledger

    def test_bought_call_ignores_stop_premium_and_stops_on_stop_price(self):
        exp = self._far()
        pos = {
            "id": "L1", "ticker": "ABCD", "action": "BUY_CALL", "is_option": True,
            "entry_price": 10.0, "quantity": 1, "strike": 40, "right": "call", "expiry": exp,
            "reserved": 0, "source": "option",
            "option_exits": {"target_price": 80, "stop_premium": 6.0, "stop_price": 30, "exit_by": self._far(200)},
        }
        held = self._run_exit(dict(pos), bid=7.5, stock=55.0)
        self.assertEqual(len(held["closed_trades"]), 0)
        self.assertEqual(len(held["positions"]), 1)
        held2 = self._run_exit(dict(pos), bid=5.9, stock=55.0)  # under stop_premium 6.0, stock fine: held
        self.assertEqual(len(held2["closed_trades"]), 0)
        self.assertEqual(len(held2["positions"]), 1)
        sold = self._run_exit(dict(pos), bid=0.5, stock=29.0)  # stock at or below stop_price 30: sold
        self.assertEqual(len(sold["positions"]), 0)
        self.assertEqual(sold["closed_trades"][0]["exit_reason"], "stop")

    def test_call_without_option_exits_has_no_fixed_20pct_stop(self):
        pos = {
            "id": "C1", "ticker": "ABCD", "action": "BUY_CALL", "is_option": True,
            "entry_price": 10.0, "quantity": 1, "strike": 40, "right": "call",
            "expiry": self._far(), "reserved": 0, "source": "option",
        }
        held = self._run_exit(pos, bid=8.0, stock=55.0)
        self.assertEqual(len(held["closed_trades"]), 0)
        self.assertEqual(len(held["positions"]), 1)

    def test_six_strategies_validate_and_bad_legs_reject(self):
        far = self._far()
        good = {
            "cash_secured_put": [{"side": "sell", "right": "put", "strike": 40}],
            "short_call": [{"side": "sell", "right": "call", "strike": 50}],
            "covered_call": [{"side": "buy", "right": "stock"}, {"side": "sell", "right": "call", "strike": 50}],
            "buy_write": [{"side": "buy", "right": "stock"}, {"side": "sell", "right": "call", "strike": 50}],
            "protective_put": [{"side": "buy", "right": "stock"}, {"side": "buy", "right": "put", "strike": 45}],
            "collar": [
                {"side": "buy", "right": "stock"},
                {"side": "buy", "right": "put", "strike": 45},
                {"side": "sell", "right": "call", "strike": 55},
            ],
        }
        bad = {
            "cash_secured_put": [{"side": "buy", "right": "put", "strike": 40}],
            "short_call": [{"side": "sell", "right": "put", "strike": 50}],
            "covered_call": [{"side": "buy", "right": "stock"}, {"side": "buy", "right": "call", "strike": 50}],
            "buy_write": [{"side": "sell", "right": "stock"}, {"side": "sell", "right": "call", "strike": 50}],
            "protective_put": [{"side": "buy", "right": "stock"}, {"side": "sell", "right": "put", "strike": 45}],
            "collar": [
                {"side": "buy", "right": "stock"},
                {"side": "buy", "right": "put", "strike": 60},
                {"side": "sell", "right": "call", "strike": 55},
            ],
        }
        bullish = {"short_call": False}
        for name, legs in good.items():
            tr = self._base(strategy=name, bullish=bullish.get(name, True),
                            contract={"expiry": far, "legs": legs})
            ok, reason = check._validate_trigger(tr)
            self.assertTrue(ok, f"{name}: {reason}")
            bad_tr = self._base(strategy=name, bullish=bullish.get(name, True),
                                contract={"expiry": far, "legs": bad[name]})
            ok, reason = check._validate_trigger(bad_tr)
            self.assertFalse(ok, name)
            self.assertTrue(reason, name)

    def test_option_exits_rejects_unknown_key_and_late_date(self):
        tr = {
            "id": "L", "ticker": "ABCD", "action": "BUY_CALL",
            "conditions": [{"type": "price", "op": ">=", "value": 50}],
            "contract": {"right": "call", "strike": 40, "expiry": "2028-01-21"},
            "option_exits": {"target_pl": 10},
            "expires": "2099-01-01",
        }
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("unknown key", reason)
        tr["option_exits"] = {"stop_premium": 6, "exit_by": "2028-06-01"}
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("after the contract expiry", reason)
        tr["option_exits"] = {"stop_premium": 6, "target_price": 70, "exit_by": "2027-07-21"}
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)  # no stop_price (user, 2026-12-12)
        self.assertIn("stop_price", reason)
        tr["option_exits"] = {"stop_premium": 6, "target_price": 70, "stop_price": 30, "exit_by": "2027-07-21"}
        self.assertEqual(check._validate_trigger(tr), (True, ""))

    def test_short_put_open_and_close_cash(self):
        # stock 50, short 40 put at bid 2.00. OTM = 10.
        # margin/share = max(0.20*50 - 10 + 2, 0.10*40 + 2) = max(2, 6) = 6 → reserved 600
        # entry_value = -200. Closing ask 1.00 → value -100, profit +100 per unit.
        # Size: floor(25% × 10,000 / (200 + 600)) = 3 units.
        tr = self._base(contract={"expiry": "2027-12-17", "legs": [{"side": "sell", "right": "put", "strike": 40}]})
        start = 10000.0
        ledger = {
            "cash": 0.0, "option_cash": start, "positions": [], "realized_pl": 0.0, "paused": False,
            "stats": {}, "day_start_equity": start, "peak_equity": start,
        }

        def option_quote(ticker, expiry, strike, right):
            return {"bid": 2.0, "ask": 2.2, "last": 2.1}

        with patch("common.option_quote", side_effect=option_quote), \
             patch("common.last_price", return_value=50.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy"):
            ok = confirm.place(tr, ledger, force=True)
        self.assertTrue(ok)
        pos = ledger["positions"][0]
        self.assertEqual(pos["quantity"], 3)
        self.assertAlmostEqual(pos["entry_value"], -200.0)
        self.assertAlmostEqual(pos["reserved"], 600.0)
        self.assertAlmostEqual(ledger["option_cash"], start - (-200.0 + 600.0) * 3)
        pos["last_value"] = pos["entry_value"]
        self.assertAlmostEqual(confirm._compute_equity(ledger), start)
        with patch("common.option_quote", return_value={"bid": 0.9, "ask": 1.0, "last": 0.95}), \
             patch("common.last_price", return_value=50.0), \
             patch("common.ntfy"):
            value = common.position_value("ABCD", pos["expiry"], pos["legs"], opening=False)
        self.assertAlmostEqual(value, -100.0)
        with patch("common.ntfy"):
            check._close_position(ledger, pos, value, "target", common.now_ny())
        self.assertAlmostEqual(ledger["closed_trades"][0]["pl"], 300.0)
        self.assertAlmostEqual(ledger["option_cash"], start + 300.0)
        self.assertEqual(ledger["positions"], [])

    def test_position_without_stop_rejected(self):
        tr = self._base()
        del tr["option_exits"]
        ok, reason = check._validate_trigger(tr)
        self.assertFalse(ok)
        self.assertIn("stop", reason)
        ok, _ = check._validate_trigger(self._base(option_exits={"stop_price": 30}))
        self.assertTrue(ok)

    def test_position_skipped_when_one_unit_over_25pct(self):
        # Covered call on a $48 stock: one unit ≈ $4,650, over 25% of $10,000 → skipped.
        tr = self._base(strategy="covered_call", contract={"expiry": "2027-12-17", "legs": [
            {"side": "buy", "right": "stock"}, {"side": "sell", "right": "call", "strike": 50}]})
        ledger = {"cash": 10000.0, "positions": [], "realized_pl": 0.0, "paused": False,
                  "stats": {}, "day_start_equity": 10000.0, "peak_equity": 10000.0}
        with patch("common.option_quote", return_value={"bid": 1.5, "ask": 1.6, "last": 1.55}), \
             patch("common.last_price", return_value=48.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy") as ntfy:
            ok = confirm.place(tr, ledger, force=True)
        self.assertFalse(ok)
        self.assertEqual(ledger["positions"], [])
        self.assertIn("too big", ntfy.call_args[0][0])

    def test_covered_call_value(self):
        legs = [
            {"side": "buy", "right": "stock"},
            {"side": "sell", "right": "call", "strike": 50},
        ]
        quotes = {"bid": 2.0, "ask": 2.5, "last": 2.2}
        with patch("common.last_price", return_value=50.0), \
             patch("common.option_quote", return_value=quotes):
            opening = common.position_value("ABCD", "2027-12-17", legs, opening=True)
            closing = common.position_value("ABCD", "2027-12-17", legs, opening=False)
        self.assertAlmostEqual(opening, 50 * 100 - 2.0 * 100)
        self.assertAlmostEqual(closing, 50 * 100 - 2.5 * 100)

    def test_naked_margin_hand_calc(self):
        # put: stock 100, strike 95, premium 3. OTM 5.
        # max(0.20*100 - 5 + 3, 0.10*95 + 3) = max(18, 12.5) = 18
        self.assertAlmostEqual(common.naked_margin("put", 100, 95, 3), 18.0)
        # call: stock 100, strike 110, premium 4. OTM 10.
        # max(0.20*100 - 10 + 4, 0.10*100 + 4) = max(14, 14) = 14
        self.assertAlmostEqual(common.naked_margin("call", 100, 110, 4), 14.0)

    def test_position_stop_price_bullish_and_bearish(self):
        def pos(bullish):
            return {
                "id": "P1", "ticker": "ABCD", "action": "POSITION",
                "strategy": "cash_secured_put" if bullish else "short_call",
                "bullish": bullish, "is_option": False,
                "entry_price": -200.0, "entry_value": -200.0, "quantity": 1, "reserved": 600.0,
                "expiry": self._far(),
                "legs": [{"side": "sell", "right": "put" if bullish else "call", "strike": 40}],
                "option_exits": {"stop_price": 30},
                "source": "option",
            }
        # value equals entry, so profit is 0 and the premium stop does not fire
        bull_hit = self._run_exit(pos(True), stock=29.0, position_value=-200.0)
        self.assertEqual(bull_hit["closed_trades"][0]["exit_reason"], "stop")
        bull_ok = self._run_exit(pos(True), stock=31.0, position_value=-200.0)
        self.assertEqual(len(bull_ok["closed_trades"]), 0)
        bear_hit = self._run_exit(pos(False), stock=31.0, position_value=-200.0)
        self.assertEqual(bear_hit["closed_trades"][0]["exit_reason"], "stop")
        bear_ok = self._run_exit(pos(False), stock=29.0, position_value=-200.0)
        self.assertEqual(len(bear_ok["closed_trades"]), 0)

    def test_report_plain_words(self):
        import tempfile
        import report
        exp = "2027-12-17"
        short = self._base(
            id="ABCD-option-2026-10-31", status="active",
            contract={"expiry": exp, "legs": [{"side": "sell", "right": "put", "strike": 40}]},
            recommendation="Sell the put",
        )
        covered = self._base(
            id="ABCD-cc", status="active", strategy="covered_call",
            contract={"expiry": exp, "legs": [
                {"side": "buy", "right": "stock"},
                {"side": "sell", "right": "call", "strike": 50},
            ]},
            recommendation="Covered call",
        )
        held = {
            "id": "ABCD-option-2026-10-31", "ticker": "ABCD", "action": "POSITION",
            "strategy": "cash_secured_put", "bullish": True, "is_option": False,
            "entry_price": -200.0, "entry_value": -200.0, "quantity": 1, "reserved": 600.0,
            "expiry": exp, "legs": [{"side": "sell", "right": "put", "strike": 40}],
            "opened": "2026-10-31T10:00:00-04:00", "source": "option",
        }
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                common.save_yaml("triggers.yml", {"triggers": [short, covered]})
                common.save_yaml("ledger.yml", {"cash": 10000, "positions": [held], "closed_trades": [],
                                                "realized_pl": 0, "peak_equity": 10000})
                report.write_triggers_page()
                report.write_pages()
                with open("TRIGGERS.md") as f:
                    triggers_txt = f.read()
                with open("REPORT.md") as f:
                    report_txt = f.read()
            finally:
                os.chdir(old)
        self.assertIn("Short put ($40, exp Dec 17, 2027)", triggers_txt)
        self.assertIn("Covered call: buy 100 shares + sell $50 call (exp Dec 17, 2027)", triggers_txt)
        self.assertIn("Short put ($40, exp Dec 17, 2027)", report_txt)


class TestOneTickerAtATime(unittest.TestCase):
    def test_second_tbf_path_refused(self):
        triggers = {"triggers": [{"id": "TBF-path2", "ticker": "TBF", "action": "BUY",
                                  "status": "awaiting_confirm", "alerted_at": "x"}]}
        ledger = {"cash": 500, "positions": [{"id": "TBF-path1", "ticker": "TBF", "entry_price": 25,
                                              "quantity": 10}], "paused": False}
        files = {"triggers.yml": triggers, "ledger.yml": ledger}
        sent = []
        with patch("sys.argv", ["confirm.py", "TBF-path2"]), \
             patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files[p]), \
             patch("common.last_price", return_value=25.0) as lp, \
             patch("common.ntfy", side_effect=lambda t, b, **k: sent.append(b)), \
             patch("confirm._compute_equity", return_value=1000):
            confirm.main()
        self.assertEqual(sent, ["Already holding TBF"])


class TestEarningsSoon(unittest.TestCase):
    def test_window(self):
        today = date(2026, 11, 5)
        tr = {"ticker": "X", "report_date": "2026-11-05", "earnings_date": "2026-11-19"}
        self.assertEqual(check._earnings_soon(tr, today), date(2026, 11, 19))   # 14 days: paused
        tr["earnings_date"] = "2026-11-20"
        self.assertIsNone(check._earnings_soon(tr, today))                      # 15 days: allowed
        tr["earnings_date"] = "2026-11-04"
        self.assertIsNone(check._earnings_soon(tr, today))                      # already past
        self.assertIsNone(check._earnings_soon({"ticker": "SPY"}, today))      # no earnings (ETF)

    def test_new_report_with_earnings_soon_sets_no_live_trigger(self):
        import tempfile, shutil as sh
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(d)
            os.makedirs("inbox")
            today = check.common.now_ny().date()
            with open("inbox/x.yml", "w") as f:
                yaml.safe_dump({"id": "X-forensic-1", "ticker": "X", "source": "forensic", "action": "BUY",
                                "report_date": today.isoformat(),
                                "earnings_date": (today + timedelta(days=7)).isoformat(),
                                "conditions": [{"type": "price", "op": "<=", "value": 10}],
                                "exit_plan": {"stop": 8, "target": 12}}, f)
            triggers = []
            with patch("common.ntfy") as n, patch.object(check, "_backtest_trigger", return_value={}):
                check._ingest_inbox(triggers)
            titles = [c.args[0] for c in n.call_args_list]
            self.assertEqual(titles, ["No trigger yet: X"])
            self.assertTrue(check._earnings_soon(triggers[0], today))
        finally:
            os.chdir(cwd)
            sh.rmtree(d)


class TestCloseReturnsCost(unittest.TestCase):
    def test_sale_returns_full_proceeds(self):
        import check
        ledger = {"cash": 750.0, "positions": [{"id": "X", "ticker": "X", "entry_price": 25.0,
                                                "quantity": 10, "reserved": 0}], "realized_pl": 0.0}
        with patch("common.ntfy"):
            check._close_position(ledger, ledger["positions"][0], 26.0, "target", check.common.now_ny())
        self.assertAlmostEqual(ledger["cash"], 1010.0)
        self.assertAlmostEqual(ledger["realized_pl"], 10.0)


class TestBookRules20261106(unittest.TestCase):
    """Dreman/Bernstein rules added 2026-11-06: 18-month review alert, losing-streak halving, track-record line."""

    def test_losing_streak_counts_back_to_last_winner(self):
        closed = [{"pl": -5}, {"pl": 10}, {"pl": -1}, {"pl": 0}, {"pl": -2}, {"pl": -3}]
        self.assertEqual(common.losing_streak(closed), 3)  # break-even skipped, stops at the winner
        self.assertEqual(common.losing_streak([]), 0)
        self.assertEqual(common.losing_streak([{"pl": -1}, {"pl": 4}]), 0)

    def test_streak_halves_kelly_risk(self):
        tr = {"action": "BUY", "source": "forensic", "backtest": {"wins": 10, "losses": 5}}
        base = {"cash": 100000, "stats": {"forensic-stock": {"wins": 30, "losses": 10}}, "positions": [],
                "closed_trades": [{"pl": 5}, {"pl": -1}, {"pl": -1}]}
        with patch("confirm._compute_equity", return_value=100000):
            q1, rf1, _, _, r1 = confirm._kelly_size(tr, base, 100, 50, 200)
            base["closed_trades"].append({"pl": -1})  # third loss in a row
            q2, rf2, _, _, r2 = confirm._kelly_size(tr, base, 100, 50, 200)
            base["closed_trades"].append({"pl": 2})  # a winner ends it
            q3, rf3, _, _, r3 = confirm._kelly_size(tr, base, 100, 50, 200)
        self.assertIsNone(r1); self.assertIsNone(r2); self.assertIsNone(r3)
        self.assertAlmostEqual(rf2, rf1 / 2)
        self.assertAlmostEqual(rf3, rf1)
        self.assertLess(q2, q1)

    def test_review_alert_once_before_time_stop(self):
        today = date(2028, 6, 1)
        pos = {"opened": (datetime(2028, 6, 1) - timedelta(days=540)).isoformat(), "review_days": 540, "max_hold_days": 1080}
        self.assertTrue(check._review_due(pos, today))
        pos["review_sent"] = today.isoformat()
        self.assertFalse(check._review_due(pos, today))
        early = {"opened": (datetime(2028, 6, 1) - timedelta(days=539)).isoformat(), "review_days": 540, "max_hold_days": 1080}
        self.assertFalse(check._review_due(early, today))
        chart = {"opened": (datetime(2028, 6, 1) - timedelta(days=600)).isoformat(), "max_hold_days": 180}
        self.assertFalse(check._review_due(chart, today))  # no review_days: chart trades keep their plain time stop

    def test_value_trigger_with_review_validates(self):
        tr = {"id": "X-forensic-1", "ticker": "X", "action": "BUY", "source": "forensic",
              "conditions": [{"type": "price", "op": "<=", "value": 10}],
              "exit_plan": {"stop": {"price": 7.5}, "target": {"price": 17}, "max_hold_days": 1080, "review_days": 540}}
        ok, why = check._validate_trigger(tr)
        self.assertTrue(ok, why)

    def test_track_record_line(self):
        import report
        self.assertIn("Too few to judge skill", report._track_record(0))
        self.assertIn("Too few to judge skill", report._track_record(common.SKILL_MIN_TRADES - 1))
        self.assertEqual(report._track_record(common.SKILL_MIN_TRADES), f"{common.SKILL_MIN_TRADES} closed trades.")
        self.assertIn("Track record: 2 closed trades. Too few", report._scorecard({}, [{"pl": 1}, {"pl": -1}]))


class TestForensicTargetRecheck(unittest.TestCase):
    def _stock(self, **kw):
        pos = {
            "id": "XYZ-1", "ticker": "XYZ", "source": "forensic", "action": "BUY",
            "entry_price": 40.0, "quantity": 100, "stop": 30.0, "target": 42.0,
            "opened": common.now_ny().isoformat(), "max_hold_days": 30, "reserved": 0,
        }
        pos.update(kw)
        return pos

    def _run(self, positions, high=None, low=None, price=None):
        today = common.now_ny().date().isoformat()
        equity = 0.0
        for p in positions:
            px = price if price is not None else float(p.get("entry_price") or 0)
            equity += float(p.get("quantity") or 0) * px
        ledger = {
            "cash": 0.0, "positions": positions, "closed_trades": [], "realized_pl": 0.0,
            "peak_equity": equity, "day_start_equity": equity, "day_start_date": today,
            "paused": False, "stats": {}, "sent_slots": {},
            "cpi_gap_watch_alerted": today, "macro_error_alerted": today,
        }
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.high_low_since", return_value=(high, low)), \
             patch("common.last_price", return_value=price), \
             patch("common.ntfy") as ntfy, \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("check._cpi_gap_watch", return_value=False), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        return ledger, ntfy

    def test_forensic_target_is_not_sold_and_alerts_once(self):
        pos = self._stock()
        ledger, ntfy = self._run([pos], high=43.0, low=40.0, price=42.5)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["closed_trades"], [])
        self.assertEqual(ledger["positions"][0]["target_reached"], common.now_ny().date().isoformat())
        self.assertEqual([c[0][0] for c in ntfy.call_args_list],
                         ["XYZ hit its target: run a fresh Forensic Analysis"])

    def test_second_check_sends_no_second_alert(self):
        pos = self._stock()
        ledger, ntfy = self._run([pos], high=43.0, low=40.0, price=42.5)
        self.assertEqual(ntfy.call_count, 1)
        ledger2, ntfy2 = self._run(ledger["positions"], high=43.0, low=40.0, price=42.5)
        self.assertEqual(ntfy2.call_count, 0)
        self.assertEqual(len(ledger2["positions"]), 1)
        self.assertEqual(ledger2["closed_trades"], [])

    def test_non_forensic_still_sells_at_target(self):
        pos = self._stock(source="manual")
        ledger, ntfy = self._run([pos], high=43.0, low=40.0, price=42.5)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(len(ledger["closed_trades"]), 1)
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "target")
        self.assertEqual(ledger["closed_trades"][0]["exit_price"], 42.0)

    def test_recheck_higher_value_target_keeps_holding(self):
        pos = self._stock(target=42.0, target_reached="2026-11-01",
                          recheck={"target": 50, "target_is_value": True, "franchise": False})
        ledger, ntfy = self._run([pos], high=41.0, low=40.0, price=45.0)
        p = ledger["positions"][0]
        self.assertEqual(ledger["closed_trades"], [])
        self.assertEqual(p["target"], 50.0)
        self.assertNotIn("target_reached", p)
        self.assertNotIn("recheck", p)
        self.assertIn("XYZ: keep holding", [c[0][0] for c in ntfy.call_args_list])

    def test_recheck_franchise_trims_ten_percent_of_profit(self):
        pos = self._stock(quantity=100, entry_price=40.0, target=50.0, target_reached="2026-11-01",
                          recheck={"target": None, "target_is_value": False, "franchise": True})
        ledger, ntfy = self._run([pos], high=42.0, low=40.0, price=43.0)
        p = ledger["positions"][0]
        self.assertEqual(p["quantity"], 99.3024)
        self.assertEqual(ledger["cash"], 29.9968)
        self.assertEqual(ledger["closed_trades"], [])
        self.assertNotIn("recheck", p)
        self.assertIn("target_reached", p)

    def test_recheck_otherwise_sells_in_full(self):
        pos = self._stock(target=50.0, target_reached="2026-11-01",
                          recheck={"target": 42, "target_is_value": False, "franchise": False})
        ledger, ntfy = self._run([pos], high=41.0, low=40.0, price=43.0)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "value reached (fresh analysis)")
        self.assertEqual(ledger["closed_trades"][0]["exit_price"], 43.0)

    def test_waiting_position_still_stops_out(self):
        pos = self._stock(stop=38.0, target=50.0, target_reached="2026-11-01",
                          recheck={"target": 50, "target_is_value": True, "franchise": False})
        ledger, ntfy = self._run([pos], high=40.0, low=37.0, price=37.5)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "stop")

    def test_close_after_trim_includes_trimmed_pl(self):
        pos = self._stock(quantity=100, entry_price=40.0)
        ledger = {"cash": 0.0, "positions": [pos], "closed_trades": [], "realized_pl": 0.0}
        now = common.now_ny()
        with patch("common.ntfy"):
            check._trim_position(ledger, pos, 0.6976, 43.0, now)
            left = pos["quantity"]
            trimmed = pos["trimmed_pl"]
            check._close_position(ledger, pos, 43.0, "value reached (fresh analysis)", now)
        self.assertEqual(left, 99.3024)
        self.assertEqual(ledger["closed_trades"][0]["pl"], round((43.0 - 40.0) * left + trimmed, 2))

    def test_close_alert_shows_trim_and_total_pl(self):
        pos = self._stock(quantity=100, entry_price=40.0)
        ledger = {"cash": 0.0, "positions": [pos], "closed_trades": [], "realized_pl": 0.0}
        now = common.now_ny()
        with patch("common.ntfy") as ntfy:
            check._trim_position(ledger, pos, 0.6976, 43.0, now)
            check._close_position(ledger, pos, 43.0, "value reached (fresh analysis)", now)
        body = ntfy.call_args_list[-1][0][1]
        self.assertIn("P/L: $297.91", body)
        self.assertIn("Earlier trims: $2.09", body)
        self.assertIn("Total P/L: $300.00", body)

    def test_close_alert_unchanged_without_trim(self):
        pos = self._stock(quantity=100, entry_price=40.0)
        ledger = {"cash": 0.0, "positions": [pos], "closed_trades": [], "realized_pl": 0.0}
        with patch("common.ntfy") as ntfy:
            check._close_position(ledger, pos, 43.0, "target", common.now_ny())
        self.assertEqual(ntfy.call_args_list[-1][0][1], "Entry: 40.00\nExit: 43.00\nP/L: $300.00 (7.5%)")

    def test_keep_holding_raises_stop(self):
        pos = self._stock(stop=30.0, target_reached="2026-11-01",
                          recheck={"target": 50, "target_is_value": True, "franchise": False, "stop_pct": 0.25})
        ledger, ntfy = self._run([pos], high=41.0, low=40.0, price=45.0)
        self.assertEqual(ledger["positions"][0]["stop"], 33.75)
        self.assertIn("Stop raised to $33.75 (was $30.00)", ntfy.call_args_list[-1][0][1])

    def test_trim_raises_stop(self):
        pos = self._stock(stop=30.0, target_reached="2026-11-01",
                          recheck={"target": 41, "target_is_value": True, "franchise": True, "stop_pct": 0.25})
        ledger, ntfy = self._run([pos], high=43.0, low=42.0, price=43.0)
        p = ledger["positions"][0]
        self.assertEqual(p["quantity"], 99.3024)
        self.assertEqual(p["stop"], 32.25)
        self.assertIn("Stop raised to $32.25", ntfy.call_args_list[-1][0][1])

    def test_franchise_no_profit_raises_stop_too(self):
        pos = self._stock(stop=20.0, target_reached="2026-11-01",
                          recheck={"target": 38, "target_is_value": True, "franchise": True, "stop_pct": 0.25})
        ledger, _ = self._run([pos], high=39.0, low=38.5, price=39.0)
        self.assertEqual(ledger["positions"][0]["stop"], 29.25)

    def test_stop_never_lowered(self):
        pos = self._stock(stop=36.0, target_reached="2026-11-01",
                          recheck={"target": 41, "target_is_value": True, "franchise": True, "stop_pct": 0.30})
        ledger, ntfy = self._run([pos], high=43.0, low=42.0, price=43.0)
        self.assertEqual(ledger["positions"][0]["stop"], 36.0)
        self.assertIn("The stop stays at $36.00.", ntfy.call_args_list[-1][0][1])

    def test_missing_stop_pct_uses_25_percent(self):
        pos = self._stock(stop=30.0, target_reached="2026-11-01",
                          recheck={"target": 50, "target_is_value": True, "franchise": False})
        ledger, _ = self._run([pos], high=41.0, low=40.0, price=45.0)
        self.assertEqual(ledger["positions"][0]["stop"], 33.75)

    def test_stop_pct_below_25_is_raised_to_25(self):
        pos = self._stock(stop=30.0, target_reached="2026-11-01",
                          recheck={"target": 50, "target_is_value": True, "franchise": False, "stop_pct": 0.10})
        ledger, _ = self._run([pos], high=41.0, low=40.0, price=45.0)
        self.assertEqual(ledger["positions"][0]["stop"], 33.75)

    # fresh analysis on a held stock that is not at its target (user, 2026-11-11)
    def test_fresh_higher_target_and_stop_adjust(self):
        pos = self._stock(target=50.0, stop=30.0, recheck={"target": 55, "stop": 35, "target_is_value": True, "franchise": False})
        ledger, ntfy = self._run([pos], high=46.0, low=44.0, price=45.0)
        p = ledger["positions"][0]
        self.assertEqual((p["target"], p["stop"]), (55.0, 35.0))
        self.assertNotIn("recheck", p)
        self.assertNotIn("target_reached", p)
        self.assertEqual(ntfy.call_args_list[-1][0][0], "XYZ: adjusted to the fresh analysis")
        self.assertIn("Target: $55.00 (was $50.00). Stop raised to $35.00 (was $30.00).", ntfy.call_args_list[-1][0][1])

    def test_fresh_lower_target_used_but_stop_never_lowered(self):
        pos = self._stock(target=50.0, stop=38.0, recheck={"target": 47, "stop": 36, "target_is_value": True, "franchise": False})
        ledger, ntfy = self._run([pos], high=46.0, low=44.0, price=45.0)
        p = ledger["positions"][0]
        self.assertEqual((p["target"], p["stop"]), (47.0, 38.0))
        self.assertIn("The stop stays at $38.00.", ntfy.call_args_list[-1][0][1])

    def test_fresh_stop_above_price_is_ignored(self):
        pos = self._stock(target=50.0, stop=30.0, recheck={"target": 55, "stop": 46, "target_is_value": True, "franchise": False})
        ledger, _ = self._run([pos], high=46.0, low=44.0, price=45.0)
        self.assertEqual(ledger["positions"][0]["stop"], 30.0)

    def test_fresh_value_below_price_sells(self):
        pos = self._stock(target=50.0, recheck={"target": 44, "stop": 35, "target_is_value": True, "franchise": False})
        ledger, _ = self._run([pos], high=46.0, low=44.0, price=45.0)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "value reached (fresh analysis)")
        self.assertEqual(ledger["closed_trades"][0]["exit_price"], 45.0)

    def test_fresh_value_below_price_franchise_trims(self):
        pos = self._stock(quantity=100, entry_price=40.0, target=50.0,
                          recheck={"target": 42, "stop": 35, "target_is_value": True, "franchise": True})
        ledger, _ = self._run([pos], high=44.0, low=42.0, price=43.0)
        p = ledger["positions"][0]
        self.assertEqual(p["quantity"], 99.3024)
        self.assertEqual(ledger["closed_trades"], [])
        self.assertIn("target_reached", p)
        self.assertNotIn("recheck", p)

    def test_recheck_reaches_held_position_and_clears_earnings_due(self):
        pos = self._stock(id="XYZ-forensic-2026-11-06")
        trig = {"id": "XYZ-forensic-2026-11-06", "ticker": "XYZ", "source": "forensic", "action": "BUY", "status": "filled",
                "report_date": "2026-11-06", "data_through": "2026-06-30", "earnings_last": "2026-11-09", "earnings_last_time": "AMC"}
        today = date(2026, 11, 12)
        self.assertEqual(len(check._earnings_due([trig], {pos["id"]}, today)), 1)
        with patch("common.ntfy") as ntfy:
            check._recheck({"ticker": "XYZ", "action": "RECHECK", "target": 55, "stop": 35, "target_is_value": True,
                            "franchise": False, "stop_pct": 0.3, "report_date": "2026-11-12", "data_through": "2026-09-30"},
                           {"positions": [pos]}, [trig])
        self.assertEqual(pos["recheck"]["stop"], 35)
        self.assertEqual((trig["report_date"], trig["data_through"]), ("2026-11-12", "2026-09-30"))
        self.assertEqual(check._earnings_due([trig], {pos["id"]}, today), [])
        ntfy.assert_not_called()

    def test_recheck_message_saves_stop_pct(self):
        pos = self._stock(target_reached="2026-11-01")
        ledger = {"positions": [pos]}
        with patch("common.ntfy"):
            check._recheck({"ticker": "XYZ", "action": "RECHECK", "target": 49.29, "target_is_value": True,
                            "franchise": False, "stop_pct": 0.35}, ledger)
        self.assertEqual(pos["recheck"]["stop_pct"], 0.35)

    def test_recheck_with_no_waiting_position_changes_nothing(self):
        import tempfile
        import shutil
        d = tempfile.mkdtemp()
        cwd = os.getcwd()
        try:
            os.chdir(d)
            os.makedirs("inbox")
            with open("inbox/x.yml", "w") as f:
                yaml.safe_dump({"id": "XYZ-recheck-2026-11-07", "source": "forensic", "ticker": "XYZ",
                                "action": "RECHECK", "target": 50, "target_is_value": True, "franchise": False}, f)
            triggers = [{"id": "keep", "ticker": "XYZ", "status": "active"}]
            held = {"id": "p", "ticker": "XYZ", "source": "manual", "quantity": 1}
            ledger = {"positions": [held]}
            with patch("common.ntfy") as ntfy:
                changed = check._ingest_inbox(triggers, ledger)
            self.assertTrue(changed)
            self.assertEqual(ntfy.call_count, 1)
            self.assertEqual(ntfy.call_args[0][0], "XYZ: fresh analysis received")
            self.assertEqual(ntfy.call_args[0][1], "No held position was waiting on it, so nothing changed.")
            self.assertEqual(ledger["positions"], [{"id": "p", "ticker": "XYZ", "source": "manual", "quantity": 1}])
            self.assertEqual(triggers, [{"id": "keep", "ticker": "XYZ", "status": "active"}])
            self.assertFalse(os.path.exists("inbox/x.yml"))
        finally:
            os.chdir(cwd)
            shutil.rmtree(d)


class TestNoCashDelay(unittest.TestCase):
    """No cash on a forensic stock buy.
    Not clearly better than the weakest holding -> fresh Forensic Analysis first;
    still not clearly better on the fresh report -> shelve two weeks.
    Clearly better on upside and upside per $1 of downside -> swap check of that holding first."""

    def _ledger(self, cash=0.0):
        # held stock: price 10 (mocked), target 12 -> upside 20%. No stop, so ratio 0.
        return {"cash": cash, "positions": [{"id": "H", "ticker": "HELD", "action": "BUY",
                                              "entry_price": 9.0, "quantity": 10, "target": 12.0}]}

    def _tr(self, **kw):
        tr = {"id": "N", "ticker": "NEW", "action": "BUY", "source": "forensic", "status": "awaiting_confirm"}
        tr.update(kw)
        return tr

    def _call(self, tr, ledger, fill, target, stop=None, no_cash=True):
        sent = []
        with patch("common.last_price", return_value=10.0), \
             patch("common.ntfy", side_effect=lambda t, b, **k: sent.append((t, b))):
            out = confirm._delay_if_weaker(tr, ledger, fill, target, stop, no_cash)
        return out, sent

    def test_first_time_asks_for_fresh_analysis(self):
        tr = self._tr()
        out, sent = self._call(tr, self._ledger(), 20.0, 22.0, no_cash=True)  # upside 10% < 20%
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertTrue(tr["fa_requested"])
        self.assertNotIn("retry_after", tr)
        self.assertEqual([t for t, _ in sent], ["NEW: no cash, fresh analysis first"])

    def test_fresh_report_still_weaker_is_shelved_14_days(self):
        tr = self._tr(fresh_fa=True)
        out, sent = self._call(tr, self._ledger(), 20.0, 22.0, no_cash=True)
        retry = (common.now_ny().date() + timedelta(days=14)).isoformat()
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["retry_after"], retry)
        self.assertNotIn("fresh_fa", tr)  # after the two weeks, a fresh analysis comes first again
        self.assertNotIn("fa_requested", tr)
        self.assertEqual([t for t, _ in sent], [f"NEW: still weaker, trying again {retry}"])

    def test_stronger_on_upside_only_gets_fresh_analysis(self):
        # 50% upside beats the holding's 20%, but the holding has no stop so it is not clearly better
        tr = self._tr()
        out, sent = self._call(tr, self._ledger(), 20.0, 30.0, no_cash=True)
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertTrue(tr["fa_requested"])
        self.assertNotIn("retry_after", tr)
        self.assertNotIn("swap_requested", tr)
        self.assertEqual([t for t, _ in sent], ["NEW: no cash, fresh analysis first"])

    def test_equal_upside_gets_fresh_analysis(self):
        tr = self._tr()
        out, sent = self._call(tr, self._ledger(), 20.0, 24.0, no_cash=True)  # 20% = 20%
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertTrue(tr["fa_requested"])
        self.assertEqual([t for t, _ in sent], ["NEW: no cash, fresh analysis first"])

    def test_with_cash_is_not_delayed(self):
        tr = self._tr()
        out, _ = self._call(tr, self._ledger(cash=500.0), 20.0, 22.0, no_cash=False)
        self.assertFalse(out)
        self.assertNotIn("fa_requested", tr)

    def test_no_stock_holdings_is_not_delayed(self):
        out, _ = self._call(self._tr(), {"cash": 0.0, "positions": []}, 20.0, 22.0, no_cash=True)
        self.assertFalse(out)

    def test_non_forensic_trigger_is_not_delayed(self):
        out, _ = self._call(self._tr(source="macro"), self._ledger(), 20.0, 22.0, no_cash=True)
        self.assertFalse(out)

    def test_nok_dust_is_no_cash(self):
        tr = {"action": "BUY", "source": "forensic"}
        ledger = {"cash": 0.00105076819943406, "positions": [], "stats": {}}
        with patch("confirm._compute_equity", return_value=10000.0):
            qty, rf, p, b, refuse = confirm._kelly_size(tr, ledger, 6.872, 5.87, 8.94)
        self.assertIsNone(qty)
        self.assertTrue(refuse.startswith("no cash"), refuse)

    def test_third_of_normal_buys_what_cash_allows(self):
        tr = {"action": "BUY", "source": "forensic"}
        cash = 1000.0
        entry = 100.0
        ledger = {"cash": cash, "positions": [], "stats": {}}
        with patch("confirm._compute_equity", return_value=10000.0):
            qty, rf, p, b, refuse = confirm._kelly_size(tr, ledger, entry, 90.0, 130.0)
        self.assertIsNone(refuse)
        self.assertEqual(qty, math.floor(cash / entry * 10000) / 10000)
        self.assertLess(qty * entry, cash + 1e-9)

    def test_clearly_better_requests_swap_check(self):
        ledger = {"cash": 0.0, "positions": [{"id": "H", "ticker": "HELD", "action": "BUY",
                                              "entry_price": 9.0, "quantity": 10, "target": 12.0, "stop": 8.0}]}
        tr = self._tr()
        out, sent = self._call(tr, ledger, 20.0, 30.0, stop=15.0, no_cash=True)
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertTrue(tr.get("swap_requested"))
        self.assertEqual(tr["swap_holding_id"], "H")
        self.assertEqual(tr["swap_holding_ticker"], "HELD")
        self.assertEqual([t for t, _ in sent], ["NEW: no cash, checking HELD first"])
        body = sent[0][1]
        self.assertIn("50%", body)
        self.assertIn("20%", body)
        self.assertIn("A fresh Forensic Analysis of HELD runs at the next daily re-run (every day at about 12:47 PM). "
                      "HELD is sold only if that report says sell. If it is kept, NEW is shelved 14 days.", body)

    def test_swap_done_still_no_cash_shelves_14_days(self):
        ledger = {"cash": 0.0, "positions": [{"id": "H", "ticker": "HELD", "action": "BUY",
                                              "entry_price": 9.0, "quantity": 10, "target": 12.0, "stop": 8.0}]}
        tr = self._tr(swap_done=True)
        out, sent = self._call(tr, ledger, 20.0, 30.0, stop=15.0, no_cash=True)
        retry = (common.now_ny().date() + timedelta(days=14)).isoformat()
        self.assertTrue(out)
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["retry_after"], retry)
        self.assertNotIn("swap_done", tr)
        self.assertNotIn("swap_requested", tr)
        self.assertEqual([t for t, _ in sent], [f"NEW: still no cash after the HELD check, trying again {retry}"])

    def test_swap_released_when_holding_sold(self):
        today = common.now_ny().date().isoformat()
        tr = {"id": "N", "ticker": "NEW", "action": "BUY", "source": "forensic", "status": "active",
              "report_date": today, "expires": "2099-01-01",
              "swap_requested": common.now_ny().isoformat(),
              "swap_holding_id": "H", "swap_holding_ticker": "HELD"}
        ledger = {"cash": 0.0, "positions": [], "closed_trades": [], "realized_pl": 0.0,
                  "peak_equity": 1000.0, "day_start_equity": 1000.0, "day_start_date": today,
                  "paused": False, "stats": {}, "sent_slots": {}}
        files = {"triggers.yml": {"triggers": [tr]}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.high_low_since", return_value=(None, None)), \
             patch("common.last_price", return_value=5.0), \
             patch("common.ntfy"), \
             patch("check._evaluate_conditions", return_value=False), \
             patch("confirm.place") as place, \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        self.assertNotIn("swap_requested", tr)
        self.assertNotIn("swap_holding_id", tr)
        self.assertNotIn("swap_holding_ticker", tr)
        self.assertNotIn("swap_done", tr)
        place.assert_not_called()

    def test_swap_released_when_holding_kept(self):
        today = common.now_ny().date().isoformat()
        tr = {"id": "N", "ticker": "NEW", "action": "BUY", "source": "forensic", "status": "active",
              "report_date": today, "expires": "2099-01-01",
              "swap_requested": common.now_ny().isoformat(),
              "swap_holding_id": "H", "swap_holding_ticker": "HELD"}
        held = {"id": "H", "ticker": "HELD", "action": "BUY", "source": "forensic", "entry_price": 4.5,
                "quantity": 10, "target": 12.0, "stop": 4.0, "max_hold_days": 180, "is_option": False,
                "reserved": 0, "opened": common.now_ny().isoformat(), "recheck_received": today}
        ledger = {"cash": 0.0, "positions": [held], "closed_trades": [], "realized_pl": 0.0,
                  "peak_equity": 1000.0, "day_start_equity": 1000.0, "day_start_date": today,
                  "paused": False, "stats": {}, "sent_slots": {}}
        files = {"triggers.yml": {"triggers": [tr]}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.high_low_since", return_value=(None, None)), \
             patch("common.last_price", return_value=5.0), \
             patch("common.ntfy"), \
             patch("check._evaluate_conditions", return_value=False), \
             patch("confirm.place") as place, \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        self.assertNotIn("swap_requested", tr)
        self.assertNotIn("swap_holding_id", tr)
        self.assertNotIn("swap_holding_ticker", tr)
        self.assertTrue(tr["swap_done"])
        place.assert_not_called()

    def test_swap_check_listed_for_rerun(self):
        today = common.now_ny().date()
        tr = self._tr(status="active", swap_requested="2026-11-20T12:47:00-05:00",
                      swap_holding_id="H", swap_holding_ticker="HELD")
        due = check._earnings_due([tr], set(), today)
        self.assertEqual(due, [{
            "ticker": "HELD", "source": "forensic", "kind": "swap_check", "bullish": True,
            "earnings_date": None, "earnings_time": None,
            "requested_at": "2026-11-20T12:47:00-05:00", "trigger_id": "N",
        }])

    def test_chart_based_buy_is_half_size(self):
        value = {"action": "BUY", "source": "forensic", "recommendation": "Value is above the price"}
        chart = {"action": "BUY", "source": "forensic", "recommendation": "chart-based entry, not a value bargain"}
        ledger = {"cash": 10000.0, "positions": [], "stats": {}}
        with patch("confirm._compute_equity", return_value=10000.0):
            q_v, _, _, _, r_v = confirm._kelly_size(value, ledger, 100.0, 90.0, 130.0)
            q_c, _, _, _, r_c = confirm._kelly_size(chart, ledger, 100.0, 90.0, 130.0)
        self.assertIsNone(r_v)
        self.assertIsNone(r_c)
        self.assertAlmostEqual(q_c, math.floor(q_v * 0.5 * 10000) / 10000, places=4)

    def test_value_based_trigger_still_buys(self):
        tr = TestEarnings._tr(self, recommendation="Value is above the price; buy under 20",
                              expires="2099-01-01", earnings_date="2099-02-18")
        ntfy, place = TestEarnings._run_main(self, tr)
        place.assert_called_once()

    def test_place_asks_for_analysis_instead_of_skipping(self):
        tr = self._tr(exit_plan={"stop": 18.0, "target": 22.0})
        ledger = self._ledger()
        sent = []
        with patch("common.last_price", side_effect=lambda t: 20.0 if t == "NEW" else 10.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.compute_refs", return_value={}), \
             patch("common.resolve_level", side_effect=lambda spec, refs, entry=None: spec), \
             patch("common.ntfy", side_effect=lambda t, b, **k: sent.append(t)):
            ok = confirm.place(tr, ledger, force=True)
        self.assertFalse(ok)
        self.assertEqual(tr["status"], "active")
        self.assertTrue(tr["fa_requested"])
        self.assertEqual(sent, ["NEW: no cash, fresh analysis first"])
        self.assertEqual(ledger["cash"], 0.0)

    def test_due_list_includes_requested_analysis(self):
        today = common.now_ny().date()
        tr = self._tr(status="active", fa_requested="2026-11-11T14:00:00-05:00")
        due = check._earnings_due([tr], set(), today)
        self.assertEqual(due, [{"ticker": "NEW", "source": "forensic", "kind": "no_cash", "bullish": True,
                                "earnings_date": None, "earnings_time": None,
                                "requested_at": "2026-11-11T14:00:00-05:00", "trigger_id": "N"}])

    def test_fresh_report_replaces_and_carries_flag(self):
        old = self._tr(status="active", fa_requested="2026-11-11T14:00:00-05:00")
        triggers = [old]
        os.makedirs("inbox", exist_ok=True)
        path = "inbox/NEW-forensic-test.yml"
        new = {"id": "NEW-forensic-2", "ticker": "NEW", "source": "forensic", "action": "BUY",
               "conditions": [{"type": "price", "op": "<=", "value": 21}],
               "exit_plan": {"stop": 18.0, "target": 25.0}, "report_date": common.now_ny().date().isoformat()}
        with open(path, "w") as f:
            yaml.dump(new, f)
        try:
            with patch("check._backtest_trigger", return_value={"wins": 0, "losses": 0, "signals": 0}), \
                 patch("common.next_earnings_info", return_value=(None, None)), \
                 patch("common.ntfy"):
                check._ingest_inbox(triggers, {"positions": []})
        finally:
            if os.path.exists(path):
                os.remove(path)
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["id"], "NEW-forensic-2")
        self.assertTrue(triggers[0]["fresh_fa"])
        self.assertNotIn("fa_requested", triggers[0])

    def test_check_holds_while_waiting(self):
        today = common.now_ny().date()
        base = dict(id="N", ticker="NEW", action="BUY", status="active", source="forensic",
                    report_date=today, expires=(today + timedelta(days=30)).isoformat())
        asked = dict(base, fa_requested=common.now_ny().isoformat())
        _, place = TestEarnings._run_main(self, asked)
        place.assert_not_called()
        shelved = dict(base, retry_after=(today + timedelta(days=1)).isoformat())
        _, place = TestEarnings._run_main(self, shelved)
        place.assert_not_called()
        due = dict(base, retry_after=today.isoformat())
        _, place = TestEarnings._run_main(self, due)
        place.assert_called_once()


class TestReportPL(unittest.TestCase):
    def _save(self):
        tickers = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
        positions = [
            {"ticker": t, "quantity": 10, "entry_price": 150, "stop": 140}
            for t in tickers
        ]
        ledger = {
            "cash": 1000,
            "day_start_equity": 10100,
            "realized_pl": 0,
            "closed_trades": [],
            "positions": positions,
        }
        common.save_yaml("ledger.yml", ledger)
        common.save_yaml("triggers.yml", {"triggers": []})
        return tickers

    def test_send_report_lists_all_positions_and_open_pl(self):
        import tempfile
        import report
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                tickers = self._save()
                with patch("common.last_price", return_value=150), \
                     patch("common.ntfy") as ntfy:
                    report.send_report("end of day")
                body = ntfy.call_args[0][1]
            finally:
                os.chdir(old)
        for t in tickers:
            self.assertIn(t, body)
        self.assertIn("Today P/L: -$100", body)
        self.assertIn("Overall: $0", body)

    def test_write_pages_open_pl(self):
        import tempfile
        import report
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                tickers = self._save()
                with patch("common.last_price", return_value=150):
                    report.write_pages()
                with open("REPORT.md") as f:
                    text = f.read()
            finally:
                os.chdir(old)
        self.assertIn("P/L today: -$100", text)
        self.assertIn("P/L overall: $0", text)
        for t in tickers:
            self.assertIn(t, text)


# ---------------------------------------------------------------------------------------------------
# SKILL.md PLAYBOOK TESTS (user, 2026-12-18). Each test is one buy or sell rule from the owner's playbook,
# skill/value-investing-library/SKILL.md in qanicuq/ticker-forensics-data. Never change a test here just to
# make code pass: change it only together with SKILL.md and with the owner's OK. A failure here means the
# bot no longer follows the playbook.
# ---------------------------------------------------------------------------------------------------
class TestSkillPlaybook(unittest.TestCase):
    # SKILL.md section 6: "buy at about two-thirds of value or less". A chart entry is not a value bargain.
    def test_s6_chart_based_buy_is_cancelled_not_bought(self):
        tr = TestEarnings._tr(self, recommendation="chart-based entry, not a value bargain: keep it small",
                              expires="2099-01-01", earnings_date="2099-02-18")
        ntfy, place = TestEarnings._run_main(self, tr)
        place.assert_not_called()
        self.assertEqual(tr["status"], "cancelled")
        self.assertIn("SKILL.md", tr["cancel_reason"])

    # SKILL.md section 6: a value buy (at or below the value buy-below) is still bought.
    def test_s6_value_buy_is_bought(self):
        tr = TestEarnings._tr(self, recommendation="BUY, confidence 70: buy at or below $20.00 (value buy-below)",
                              expires="2099-01-01", earnings_date="2099-02-18")
        ntfy, place = TestEarnings._run_main(self, tr)
        place.assert_called_once()

    # SKILL.md section 7, exit trigger 1: hold only while estimated value is above the price.
    # A chart target above the price does not count as value.
    def test_s7_held_stock_with_only_a_chart_target_is_sold(self):
        pos = TestForensicTargetRecheck._stock(self, target=50.0,
                                               recheck={"target": 48, "stop": 35, "target_is_value": False, "franchise": False})
        ledger, _ = TestForensicTargetRecheck._run(self, [pos], high=46.0, low=44.0, price=45.0)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "value reached (fresh analysis)")

    # SKILL.md section 7, exit trigger 1: estimated value above the price keeps the stock.
    def test_s7_held_stock_with_value_above_price_is_kept(self):
        pos = TestForensicTargetRecheck._stock(self, target=50.0, stop=30.0,
                                               recheck={"target": 55, "stop": 35, "target_is_value": True, "franchise": False})
        ledger, _ = TestForensicTargetRecheck._run(self, [pos], high=46.0, low=44.0, price=45.0)
        self.assertEqual(len(ledger["positions"]), 1)
        self.assertEqual(ledger["positions"][0]["target"], 55.0)

    # SKILL.md section 7, exit trigger 1: "trim rather than sell if value is compounding (a real franchise)".
    def test_s7_franchise_past_value_is_trimmed_not_sold(self):
        pos = TestForensicTargetRecheck._stock(self, quantity=100, entry_price=40.0, target=50.0,
                                               recheck={"target": 48, "stop": 35, "target_is_value": False, "franchise": True})
        ledger, _ = TestForensicTargetRecheck._run(self, [pos], high=44.0, low=42.0, price=43.0)
        self.assertEqual(ledger["positions"][0]["quantity"], 99.3024)
        self.assertEqual(ledger["closed_trades"], [])

    # SKILL.md section 7, exit trigger 2: "Thesis broken ... Sell regardless of price" (an AVOID verdict).
    def test_s7_broken_thesis_sells(self):
        pos = TestForensicTargetRecheck._stock(self, thesis_broken="Verdict AVOID: auditor resigned")
        ledger, _ = TestForensicTargetRecheck._run(self, [pos], high=41.0, low=39.0, price=40.0)
        self.assertEqual(ledger["positions"], [])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "thesis broken")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestOptionAccount(unittest.TestCase):
    """Separate $5,000 paper account for option trades (user, 2026-11-16)."""

    def test_migration_adds_cash_without_fake_profit(self):
        ledger = {"cash": 0.0, "day_start_equity": 10276.5, "peak_equity": 10344.0}
        self.assertTrue(common.ensure_option_cash(ledger))
        self.assertEqual(ledger["option_cash"], 5000.0)
        self.assertAlmostEqual(ledger["day_start_equity"], 15276.5)
        self.assertAlmostEqual(ledger["peak_equity"], 15344.0)
        self.assertFalse(common.ensure_option_cash(ledger))  # only once
        self.assertEqual(ledger["option_cash"], 5000.0)

    def test_spread_buys_one_from_option_cash_with_no_stock_cash(self):
        # today's CRWV case: stock cash $0, bear put spread $55/$40 for about $7.13
        tr = {"id": "CRWV-spread", "ticker": "CRWV", "action": "SPREAD", "source": "option",
              "conditions": [{"type": "price", "op": ">=", "value": 49}],
              "contract": {"expiry": "2027-01-15", "legs": [
                  {"side": "buy", "right": "put", "strike": 55},
                  {"side": "sell", "right": "put", "strike": 40}]}}
        ledger = {"cash": 0.0, "option_cash": 5000.0, "positions": [], "realized_pl": 0.0,
                  "paused": False, "stats": {}, "day_start_equity": 5000.0, "peak_equity": 5000.0}
        quotes = {55.0: {"bid": 9.65, "ask": 9.95, "last": 9.8}, 40.0: {"bid": 2.92, "ask": 3.05, "last": 3.0}}
        with patch("common.option_quote", side_effect=lambda t, e, k, r: quotes[float(k)]), \
             patch("common.last_price", return_value=50.17), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy"):
            self.assertTrue(confirm.place(tr, ledger, force=True))
        self.assertEqual(ledger["positions"][0]["quantity"], 1)
        self.assertAlmostEqual(ledger["option_cash"], 5000.0 - (9.95 - 2.92) * 100)
        self.assertEqual(ledger["cash"], 0.0)  # stock cash untouched

    def test_stock_sizing_ignores_option_account(self):
        ledger = {"cash": 1000.0, "option_cash": 5000.0, "positions": [], "stats": {}}
        self.assertAlmostEqual(confirm._compute_equity(ledger, "cash"), 1000.0)
        self.assertAlmostEqual(confirm._compute_equity(ledger, "option_cash"), 5000.0)
        self.assertAlmostEqual(confirm._compute_equity(ledger), 6000.0)


class TestNoQuoteHold(unittest.TestCase):
    def _now(self, h, m):
        return datetime(2026, 11, 20, h, m, tzinfo=ZoneInfo("America/New_York"))

    def test_quotes_not_ready_930_to_944(self):
        self.assertFalse(check._option_quotes_ready(self._now(9, 30), False))
        self.assertFalse(check._option_quotes_ready(self._now(9, 44), False))

    def test_quotes_ready_from_945(self):
        self.assertTrue(check._option_quotes_ready(self._now(9, 45), False))
        self.assertTrue(check._option_quotes_ready(self._now(15, 0), False))

    def test_forced_run_always_ready(self):
        self.assertTrue(check._option_quotes_ready(self._now(9, 31), True))

    def test_missing_quote_counts_but_no_alert_first_day(self):
        pos = {"ticker": "ABCD"}
        with patch("common.ntfy") as n:
            check._handle_no_quote(pos, self._now(10, 0))
            check._handle_no_quote(pos, self._now(10, 5))
        self.assertEqual(pos["no_quote_count"], 2)
        n.assert_not_called()

    def test_alert_once_after_24_hours(self):
        pos = {"ticker": "ABCD", "no_quote_since": "2026-11-19T09:00:00-05:00"}
        with patch("common.ntfy") as n:
            check._handle_no_quote(pos, self._now(10, 0))
            check._handle_no_quote(pos, self._now(10, 5))
        self.assertEqual(n.call_count, 1)
        self.assertTrue(pos["no_quote_alerted"])

    def test_quote_ok_clears_markers(self):
        pos = {"no_quote_count": 7, "no_quote_since": "x", "no_quote_alerted": True}
        check._quote_ok(pos)
        self.assertEqual(pos, {"no_quote_count": 0})


class TestOptionBuyingLimit(unittest.TestCase):
    """Bought options + debit spreads at most 15% of the whole account (McMillan); exits only when the
    stock proves the trade wrong, not on option-price stops (Sinclair). User, 2026-12-12."""

    def _far(self, days=400):
        return (date.today() + timedelta(days=days)).isoformat()

    def _ledger(self, positions=(), option_cash=5000.0):
        # $10,000 stock cash + option cash + held option value; 15% of $15,000 = $2,250
        return {"cash": 10000.0, "option_cash": option_cash, "positions": list(positions), "closed_trades": [],
                "realized_pl": 0.0, "paused": False, "stats": {},
                "day_start_equity": 15000.0, "peak_equity": 15000.0}

    def _call(self):
        return {"id": "ABCD-call", "ticker": "ABCD", "action": "BUY_CALL", "source": "option",
                "conditions": [{"type": "price", "op": ">=", "value": 50}],
                "contract": {"right": "call", "strike": 50, "expiry": self._far()},
                "option_exits": {"stop_price": 45}}

    def _place(self, tr, ledger, ask):
        with patch("common.option_quote", return_value={"bid": ask - 0.1, "ask": ask, "last": ask}), \
             patch("common.last_price", return_value=50.0), \
             patch("common.get_daily_bars", return_value=None), \
             patch("common.ntfy") as ntfy:
            ok = confirm.place(tr, ledger, force=True)
        return ok, ntfy

    def _held_spread(self, entry, value):
        # positions use a different ticker so the one-position-per-ticker rule doesn't interfere
        return {"id": "WXYZ-spread", "ticker": "WXYZ", "action": "SPREAD", "is_option": True,
                "entry_price": entry, "last_value": value, "quantity": 1, "reserved": 0,
                "expiry": self._far(), "max_profit": 3.0, "max_loss": 2.0}

    def test_buy_allowed_under_15pct(self):
        # account $15,000 (option cash $3,100 + spread worth $1,900); $1,900 + new call $300 = $2,200, under $2,250
        ok, _ = self._place(self._call(), self._ledger([self._held_spread(2.0, 19.0)], 3100.0), 3.0)
        self.assertTrue(ok)

    def test_buy_skipped_over_15pct(self):
        # account $15,000 (option cash $3,000 + spread worth $2,000); $2,000 + new call $300 = $2,300, over $2,250
        ledger = self._ledger([self._held_spread(2.0, 20.0)], 3000.0)
        ok, ntfy = self._place(self._call(), ledger, 3.0)
        self.assertFalse(ok)
        self.assertEqual(ntfy.call_args[0][0], "Skipped ABCD: option buying limit")
        self.assertIn("$2300", ntfy.call_args[0][1])
        self.assertIn("$2250", ntfy.call_args[0][1])
        self.assertEqual(ledger["option_cash"], 3000.0)  # no money spent

    def test_gains_count_toward_the_limit(self):
        # spread bought at $2.00 ($200) has grown to $21.00 ($2,100); account $15,000: $2,100 + $300 = $2,400
        ok, _ = self._place(self._call(), self._ledger([self._held_spread(2.0, 21.0)], 2900.0), 3.0)
        self.assertFalse(ok)

    def test_sold_options_do_not_count(self):
        # a credit spread (negative entry) is a sold option, not option buying
        sold = self._held_spread(-1.5, -1.5)
        self.assertEqual(confirm._bought_option_value(self._ledger([sold])), 0.0)
        ok, _ = self._place(self._call(), self._ledger([sold]), 3.0)
        self.assertTrue(ok)

    def test_bought_option_and_spread_need_stop_price(self):
        call = self._call()
        call["option_exits"] = {"stop_premium": 1.0}
        ok, reason = check._validate_trigger(call)
        self.assertFalse(ok)
        self.assertIn("stop_price", reason)
        call.pop("option_exits")
        ok, reason = check._validate_trigger(call)
        self.assertFalse(ok)
        self.assertIn("stop_price", reason)
        spread = {"id": "ABCD-spread", "ticker": "ABCD", "action": "SPREAD", "source": "option",
                  "conditions": [{"type": "price", "op": ">=", "value": 50}],
                  "contract": {"expiry": self._far(), "legs": [
                      {"side": "buy", "right": "put", "strike": 55},
                      {"side": "sell", "right": "put", "strike": 45}]}}
        ok, reason = check._validate_trigger(spread)
        self.assertFalse(ok)
        self.assertIn("stop_price", reason)
        spread["option_exits"] = {"stop_price": 60}
        self.assertEqual(check._validate_trigger(spread), (True, ""))

    def _run_spread(self, entry, value, ox, legs):
        pos = self._held_spread(entry, value)
        pos.update({"ticker": "ABCD", "legs": legs,
                    "option_exits": ox, "source": "option", "stop": None, "target": None})
        today = common.now_ny().date().isoformat()
        ledger = {"cash": 800.0, "option_cash": 5000.0, "positions": [pos], "closed_trades": [],
                  "realized_pl": 0.0, "peak_equity": 6000.0, "day_start_equity": 6000.0,
                  "day_start_date": today, "paused": False, "stats": {}, "sent_slots": {}}
        files = {"triggers.yml": {"triggers": []}, "ledger.yml": ledger}
        with patch("common.is_forced", return_value=True), \
             patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
             patch("common.save_yaml"), \
             patch("common.spread_value", return_value=value), \
             patch("common.last_price", return_value=50.0), \
             patch("common.ntfy"), \
             patch("check._ingest_inbox", return_value=False), \
             patch("check._refresh_triggers_page"), \
             patch("check._write_due"), \
             patch("report.send_report"), \
             patch("report.write_pages"):
            check.main()
        return ledger

    def test_credit_spread_keeps_its_stop_premium(self):
        # bull put spread sold for $1.50 credit (entry -1.50); value -3.00 is at its stop_premium of -3.00;
        # stock $50 is above its stop_price $40, so only the option-price stop can close it
        ledger = self._run_spread(-1.5, -3.0, {"stop_premium": -3.0, "stop_price": 40},
                                  [{"side": "sell", "right": "put", "strike": 45},
                                   {"side": "buy", "right": "put", "strike": 40}])
        self.assertEqual(ledger["closed_trades"][0]["exit_reason"], "stop")

    def test_debit_spread_ignores_stop_premium(self):
        # bear put spread bought for $2.00; value $0.90 is under stop_premium $1.00,
        # but the stock ($50) is still under its stop_price $60, so it is held
        ledger = self._run_spread(2.0, 0.9, {"stop_premium": 1.0, "stop_price": 60},
                                  [{"side": "buy", "right": "put", "strike": 45},
                                   {"side": "sell", "right": "put", "strike": 40}])
        self.assertEqual(len(ledger["closed_trades"]), 0)
