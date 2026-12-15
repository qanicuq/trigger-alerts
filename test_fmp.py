"""Checks for the FMP-first price and earnings lookups in common.py (Dec 2026), with fake FMP replies.
Run: python -m pytest -q test_fmp.py"""
from datetime import date, datetime, timedelta
from unittest.mock import patch

import common

NOW = datetime(2027, 1, 6, 11, 0, tzinfo=common.NY)  # a Wednesday, market open
TODAY = NOW.date()


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


def fake_get(replies, seen=None):
    def get(url, params=None, headers=None, timeout=0):
        if seen is not None:
            seen.append((url, params, headers))
        for end, body in replies.items():
            if url.endswith(end):
                return Resp(body)
        return Resp([], 404)
    return get


def setup(monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", "K")
    monkeypatch.setattr(common, "now_ny", lambda: NOW)
    common._fmp_quotes.clear()


def eod(n, newest=TODAY - timedelta(days=1)):
    return [{"date": str(newest - timedelta(days=i)), "adjOpen": 10.0, "adjHigh": 11.0, "adjLow": 9.0,
             "adjClose": 10.5 - i * 0.01, "volume": 1000} for i in range(n)]


QUOTE = [{"price": 12.0, "open": 10.6, "dayHigh": 12.2, "dayLow": 10.4, "volume": 400,
          "timestamp": NOW.timestamp()}]


def test_last_price_from_fmp_key_in_header_only(monkeypatch):
    setup(monkeypatch)
    seen = []
    with patch.object(common.requests, "get", fake_get({"quote": QUOTE}, seen)):
        assert common.last_price("SMP") == 12.0
        assert common.last_price("SMP") == 12.0  # second call uses the same quote (one FMP call per run)
    assert len(seen) == 1 and seen[0][2] == {"apikey": "K"} and "K" not in seen[0][0]


def test_last_price_falls_back_to_yahoo_without_key(monkeypatch):
    setup(monkeypatch)
    monkeypatch.delenv("FMP_API_KEY")
    with patch.object(common.yf, "Ticker", side_effect=RuntimeError("yahoo used")):
        assert common.last_price("SMP") is None  # reached the Yahoo path (which failed here)


def test_daily_bars_add_todays_unfinished_bar(monkeypatch):
    setup(monkeypatch)
    with patch.object(common.requests, "get", fake_get({"dividend-adjusted": eod(60), "quote": QUOTE})):
        h = common.get_daily_bars("SMP", period="1y")
    assert list(h.columns) == ["Open", "High", "Low", "Close", "Volume"] and len(h) == 61
    assert str(h.index.tz) == "America/New_York" and h.index[0] < h.index[-1]
    assert h.index[-1].date() == TODAY and h["Close"].iloc[-1] == 12.0 and h["Volume"].iloc[-1] == 400
    assert common.volume_ratio(h) == 0.4  # today's volume so far vs the 20 days before


def test_daily_bars_no_today_bar_before_the_open_or_when_stale(monkeypatch):
    setup(monkeypatch)
    old_quote = [dict(QUOTE[0], timestamp=(NOW - timedelta(days=1)).timestamp())]
    with patch.object(common.requests, "get", fake_get({"dividend-adjusted": eod(60), "quote": old_quote})):
        h = common.get_daily_bars("SMP", period="1y")
    assert len(h) == 60 and h.index[-1].date() == TODAY - timedelta(days=1)
    common._fmp_quotes.clear()
    with patch.object(common.requests, "get", fake_get({"dividend-adjusted": eod(60, newest=TODAY - timedelta(days=12))})), \
            patch.object(common.yf, "Ticker", side_effect=RuntimeError("yahoo used")):
        assert common.get_daily_bars("SMP", period="1y") is None  # FMP over a week old -> Yahoo (failed here)


def test_high_low_since_uses_newest_day_5min_bars(monkeypatch):
    setup(monkeypatch)
    bars = [{"date": f"{TODAY} 10:{m:02d}:00", "high": 20 + m, "low": 10 - m / 10} for m in (0, 5, 10, 15)] + \
           [{"date": f"{TODAY - timedelta(days=1)} 15:55:00", "high": 99, "low": 1}]
    with patch.object(common.requests, "get", fake_get({"5min": bars})):
        assert common.high_low_since("SMP", f"{TODAY}T10:05:00") == (35, 8.5)  # bars after 10:05 only
        assert common.high_low_since("SMP", None) == (35, 8.5)  # yesterday's bar is never used


def test_next_earnings_from_fmp_without_time(monkeypatch):
    setup(monkeypatch)
    rows = [{"date": "2027-04-29"}, {"date": "2027-02-25"}, {"date": "2026-10-30"}]
    with patch.object(common.requests, "get", fake_get({"earnings": rows})):
        assert common.next_earnings_info("SMP", TODAY) == (date(2027, 2, 25), None)
    with patch.object(common.requests, "get", fake_get({"earnings": [{"date": "2026-10-30"}]})), \
            patch.object(common.yf, "Ticker", side_effect=RuntimeError("yahoo used")):
        assert common.next_earnings_info("SMP", TODAY) == (None, None)  # no future FMP date -> Yahoo (failed here)


def test_high_low_since_keeps_the_bar_running_at_the_last_check(monkeypatch):
    """Dec 14 2026 NFG: stop 68.97; the 3:50 PM bar went to 68.9525 and the 3:55 PM bar to 68.85. Checks ran at
    3:50:27, 3:55:36 and 4:00:34. Before the fix, each check only used bars starting after the last check, so the
    rest of each bar was never looked at and the stop never fired."""
    setup(monkeypatch)
    day = str(TODAY)
    done_by_355 = [{"date": f"{day} 15:45:00", "high": 69.4, "low": 69.07},
                   {"date": f"{day} 15:50:00", "high": 69.14, "low": 68.9525}]
    with patch.object(common.requests, "get", fake_get({"5min": done_by_355})):
        assert common.high_low_since("NFG", f"{day}T15:50:27-05:00") == (69.14, 68.9525)  # under the 68.97 stop
    done_by_400 = done_by_355 + [{"date": f"{day} 15:55:00", "high": 69.07, "low": 68.85}]
    with patch.object(common.requests, "get", fake_get({"5min": done_by_400})):
        assert common.high_low_since("NFG", f"{day}T15:55:36-05:00") == (69.07, 68.85)
