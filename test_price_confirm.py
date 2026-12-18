"""2026-12-15: OGE's buy line was $48.85. FMP's 5-minute bars had one bad low of $48.72, while the real low
(Webull, and every other source) was $49.825. The bot bought. A met trigger must now be confirmed by Yahoo."""
import unittest
from unittest.mock import patch
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
import common
import check

_fa_page_patch = patch("fa_needed.write_page", return_value=([], [], []))


def setUpModule():
    _fa_page_patch.start()


def tearDownModule():
    _fa_page_patch.stop()


def _trigger():
    return {"id": "OGE-forensic-2026-11-07", "source": "forensic", "ticker": "OGE", "action": "BUY",
            "conditions": [{"type": "price", "op": "<=", "value": 48.85}],
            "exit_plan": {"stop": {"price": 45.92}, "target": {"price": 54.71}},
            "recommendation": "WATCH", "status": "active", "seen_low": 49.52}


def _run(fmp, yahoo):
    """fmp/yahoo: (high, low) each source gives. Returns (trigger, place mock, ntfy mock)."""
    # a fixed mid-day time: after 4 PM New York the bot expires unconfirmed triggers, which made this test fail late in the day
    fixed_now = common.now_ny().replace(hour=11, minute=0, second=0, microsecond=0)
    today = fixed_now.date().isoformat()
    tr = _trigger()
    ledger = {"cash": 10000.0, "positions": [], "closed_trades": [], "realized_pl": 0.0,
              "peak_equity": 10000.0, "day_start_equity": 10000.0, "day_start_date": today,
              "paused": False, "stats": {}, "sent_slots": {},
              "cpi_gap_watch_alerted": today, "macro_error_alerted": today}
    files = {"triggers.yml": {"triggers": [tr]}, "ledger.yml": ledger}

    def hls(ticker, since, yahoo_only=False):
        return yahoo if yahoo_only else fmp

    with patch("common.is_forced", return_value=True), \
         patch("common.now_ny", return_value=fixed_now), \
         patch("common.load_yaml", side_effect=lambda p: files.get(p, {})), \
         patch("common.save_yaml"), \
         patch("common.get_daily_bars", return_value=None), \
         patch("common.compute_refs", return_value={}), \
         patch("common.high_low_since", side_effect=hls), \
         patch("common.last_price", return_value=50.1), \
         patch("common.ntfy") as ntfy, \
         patch("check._earnings_soon", return_value=None), \
         patch("check._needs_refresh", return_value=False), \
         patch("check._ingest_inbox", return_value=False), \
         patch("check._refresh_triggers_page"), \
         patch("check._write_due"), \
         patch("check._cpi_gap_watch", return_value=False), \
         patch("confirm.place", return_value=True) as place, \
         patch("report.send_report"), \
         patch("report.write_pages"):
        check.main()
    return tr, place, ntfy


class TestPriceConfirm(unittest.TestCase):
    def test_bad_fmp_low_does_not_trade(self):
        tr, place, ntfy = _run(fmp=(50.17, 48.72), yahoo=(50.17, 49.825))
        place.assert_not_called()
        self.assertEqual(tr["status"], "active")
        self.assertEqual(tr["seen_low"], 49.52)  # the bad 48.72 is not remembered
        titles = [c[0][0] for c in ntfy.call_args_list]
        self.assertIn("OGE: trigger skipped, price not confirmed", titles)

    def test_both_sources_agree_buys(self):
        tr, place, ntfy = _run(fmp=(50.17, 48.72), yahoo=(50.17, 48.74))
        place.assert_called_once()
        self.assertEqual(tr["status"], "awaiting_confirm")

    def test_small_feed_difference_still_buys(self):
        # Yahoo's low 0.2% above the line (within the 0.5% slack) still confirms
        tr, place, ntfy = _run(fmp=(50.17, 48.85), yahoo=(50.17, 48.95))
        place.assert_called_once()

    def test_no_yahoo_data_buys_and_says_so(self):
        tr, place, ntfy = _run(fmp=(50.17, 48.72), yahoo=(None, None))
        place.assert_called_once()
        bodies = [c[0][1] for c in ntfy.call_args_list if c[0][0] == "OGE: trigger met"]
        self.assertEqual(len(bodies), 1)
        self.assertIn("Price not double-checked (Yahoo had no data).", bodies[0])


if __name__ == "__main__":
    unittest.main()
