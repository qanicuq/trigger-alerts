import os
import time
import yaml
import requests
import yfinance as yf
from datetime import datetime, date, timedelta, time as dtime
from zoneinfo import ZoneInfo

NTFY_URL = "https://ntfy.sh/" + os.environ.get("NTFY_TOPIC", "")
FORENSIC_PAGE = "https://claude.ai/artifact/5EbzJAVRmDf7fvZCbe7eDF"
OPTION_CALC_PAGE = "https://claude.ai/artifact/LmJchqjk1dftRCJD5RHyjW"
NY = ZoneInfo("America/New_York")

# Account and risk constants
STARTING_CASH = 10000.0
OPTION_STARTING_CASH = 5000.0  # separate paper money for option trades so they never compete with stocks (user, 2026-11-16)
KELLY_FRACTION = 0.25
PRIOR_ALPHA = 5
PRIOR_BETA = 5
BACKTEST_WEIGHT = 0.5
WARMUP_TRADES = 20
WARMUP_RISK = 0.01
MAX_RISK_PER_TRADE = 0.05
MAX_POSITION_STOCK = 0.25
MAX_POSITION_OPTION = 0.10
MAX_POSITION_COMBO = 0.25  # POSITION trades (short puts, covered calls, etc.); user chose 25% on 2026-10-31
MAX_OPTION_BUYING = 0.15  # bought calls/puts + debit spreads together: at most 15% of the whole paper account (McMillan; user, 2026-12-12)
MAX_OPEN_GAP = 0.15  # widest bid-ask gap (share of the middle price) an option leg may have to open a trade (2026-12-14: SMP put was bid 0 / ask 4.90)
MAX_OPEN_POSITIONS = None  # None = unlimited (user, 2026-10-30). Original setting was 4.
DAILY_LOSS_LIMIT = 0.03
RETRY_DAYS = 14  # no cash and still weaker than every holding after a fresh Forensic Analysis: wait this long, then try again (user, 2026-11-11)
THEME_CORRELATION = 0.6  # two stocks whose daily moves over the past year correlate at least this much are one theme (SKILL.md section 7, 2026-12-19a; the 0.6 is Claude's choice, no book gives a number)
THEME_MIN_DAYS = 120  # fewer shared trading days than this: the theme can't be verified, so no buy
LOSING_STREAK_HALVE = 3  # after this many losing trades in a row, new trades are half size until a winner (skill §7)
SKILL_MIN_TRADES = 30  # below this many closed trades the report says the record is too short to judge skill
MAX_DRAWDOWN = 0.10
OPTION_TARGET = 0.20
# No fixed option-price stop on bought options: they exit when the stock reaches stop_price, the reason
# for the trade is proven wrong (Sinclair; user, 2026-12-12). SPREAD_STOP is kept only for the odds math in confirm.py.
OPTION_TIME_EXIT_DAYS = 7
SPREAD_TARGET = 0.50
SPREAD_STOP = 0.50
OPTION_QUOTE_START = dtime(9, 45)  # Yahoo option prices are 15 min delayed
NO_QUOTE_ALERT_HOURS = 24

# Full-day NYSE holidays 2026-2027 (no early closes)
HOLIDAYS = {
    date(2026, 1, 1),   # New Year's Day
    date(2026, 1, 19),  # MLK Day
    date(2026, 2, 16),  # Presidents Day
    date(2026, 4, 3),   # Good Friday
    date(2026, 5, 25),  # Memorial Day
    date(2026, 6, 19),  # Juneteenth
    date(2026, 7, 3),   # Independence Day observed
    date(2026, 9, 7),   # Labor Day
    date(2026, 11, 26), # Thanksgiving
    date(2026, 12, 25), # Christmas
    date(2027, 1, 1),   # New Year's Day
    date(2027, 1, 18),  # MLK Day
    date(2027, 2, 15),  # Presidents Day
    date(2027, 3, 26),  # Good Friday
    date(2027, 5, 31),  # Memorial Day
    date(2027, 6, 18),  # Juneteenth observed
    date(2027, 7, 5),   # Independence Day observed
    date(2027, 9, 6),   # Labor Day
    date(2027, 11, 25), # Thanksgiving
    date(2027, 12, 24), # Christmas observed
}


FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
_fred_cache = {}
MACRO_ERRORS = []  # filled during a run; check.py sends one alert per day if non-empty


def fred_values(series, count):
    """Latest `count` valid observations for a FRED series, newest first: [(date_str, float), ...].
    Returns [] on any failure and records the error in MACRO_ERRORS."""
    if series in _fred_cache and len(_fred_cache[series]) >= count:
        return _fred_cache[series][:count]
    key = os.environ.get("FRED_API_KEY")
    if not key:
        MACRO_ERRORS.append("FRED_API_KEY secret is not set")
        return []
    obs = None
    for attempt in range(3):  # FRED has brief outages; retry before alerting
        try:
            r = requests.get(FRED_URL, params={
                "series_id": series, "api_key": key, "file_type": "json",
                "sort_order": "desc", "limit": count + 10,
            }, timeout=15)
            r.raise_for_status()
            obs = [(o["date"], float(o["value"])) for o in r.json().get("observations", []) if o.get("value") not in (None, ".", "")]
            break
        except Exception as e:
            err = type(e).__name__
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code:
                err += f" {code}"
            if attempt < 2:
                time.sleep(10)
    if obs is None:
        MACRO_ERRORS.append(f"FRED {series}: {err} (failed 3 tries)")
        return []
    _fred_cache[series] = obs
    return obs[:count]


def expectancy(closed_trades):
    """Average profit/loss per closed trade = (W/T x avg win) - (L/T x avg loss). Returns (dollars, count)."""
    pls = [float(c.get("pl") or 0) for c in closed_trades or []]
    if not pls:
        return None, 0
    return sum(pls) / len(pls), len(pls)


def losing_streak(closed_trades):
    """Losing closed trades in a row, counted back from the newest. Break-even trades are skipped; a winner ends the streak."""
    n = 0
    for c in reversed(closed_trades or []):
        pl = float(c.get("pl") or 0)
        if pl > 0:
            break
        if pl < 0:
            n += 1
    return n


def streak_factor(ledger):
    """0.5 while the losing streak is at least LOSING_STREAK_HALVE, else 1.0."""
    return 0.5 if losing_streak(ledger.get("closed_trades")) >= LOSING_STREAK_HALVE else 1.0


def load_yaml(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}


def save_yaml(path, data):
    with open(path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)


def ntfy(title, body, priority="default", click_url=None, action_label=None, action_url=None, tags=None):
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if click_url:
        headers["Click"] = click_url
    if action_label and action_url:
        headers["Actions"] = f"view, {action_label}, {action_url}"
    try:
        requests.post(NTFY_URL, data=body.encode(), headers=headers, timeout=10)
    except Exception as e:
        print(f"ntfy failed: {e}")


def cash_key(action):
    """Stock buys use "cash"; every option trade (single, spread, POSITION) uses "option_cash"."""
    return "cash" if (action or "BUY") == "BUY" else "option_cash"


def total_cash(ledger):
    return float(ledger.get("cash") or 0) + float(ledger.get("option_cash") or 0)


def ensure_option_cash(ledger):
    """One time: add the options account. Day-start and peak equity move up with it,
    so the new money doesn't show as profit. Returns True if it changed the ledger."""
    if "option_cash" in ledger:
        return False
    ledger["option_cash"] = OPTION_STARTING_CASH
    for k in ("day_start_equity", "peak_equity"):
        if ledger.get(k) is not None:
            ledger[k] = float(ledger[k]) + OPTION_STARTING_CASH
    return True


def now_ny():
    return datetime.now(NY)


def is_forced():
    """True only when FORCE env is exactly 'true' (case-insensitive)."""
    return os.environ.get("FORCE", "").lower() == "true"


def market_open(force=False):
    if force:
        return True
    dt = now_ny()
    if dt.weekday() >= 5 or dt.date() in HOLIDAYS:
        return False
    t = dt.time()
    return dtime(9, 30) <= t <= dtime(16, 45)


def _yf_call(func, *args, **kwargs):
    for attempt in range(2):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            print(f"yfinance attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                time.sleep(1)
    return None


# ---------- FMP first, Yahoo only as the backup (Dec 2026) ----------
_FMP = "https://financialmodelingprep.com/stable/"
_fmp_quotes = {}  # one FMP quote per ticker per run (each check is its own short run)


def _fmp(path, **params):
    """FMP list reply, or None (no FMP_API_KEY, HTTP error, or empty). The key goes in a header, never the URL."""
    key = os.environ.get("FMP_API_KEY")
    if not key:
        return None
    try:
        r = requests.get(_FMP + path, params=params, headers={"apikey": key}, timeout=20)
        if r.status_code != 200:
            print(f"FMP {path}: HTTP {r.status_code}, using Yahoo")
            return None
        rows = r.json()
    except Exception as e:
        print(f"FMP {path} failed ({type(e).__name__}), using Yahoo")
        return None
    return rows if isinstance(rows, list) and rows else None


def _fmp_quote(ticker):
    """FMP's real-time quote dict (price, open, dayHigh, dayLow, volume, timestamp), or None."""
    if ticker not in _fmp_quotes:
        rows = _fmp("quote", symbol=ticker)
        q = rows[0] if rows else None
        try:
            ok = q is not None and float(q.get("price") or 0) > 0
        except (TypeError, ValueError):
            ok = False
        _fmp_quotes[ticker] = q if ok else None
    return _fmp_quotes[ticker]


def last_price(ticker):
    q = _fmp_quote(ticker)
    if q:
        return float(q["price"])
    t = _yf_call(yf.Ticker, ticker)
    if t is None:
        return None
    hist = _yf_call(lambda: t.history(period="1d", interval="1m"))
    if hist is not None and not hist.empty:
        return float(hist["Close"].iloc[-1])
    info = _yf_call(lambda: t.info)
    if info:
        return info.get("regularMarketPrice") or info.get("currentPrice")
    return None


def _fmp_5min_bars(ticker):
    """[(bar start time in New York, high, low)] for the newest trading day in FMP's 5-minute bars (like Yahoo's
    history(period="1d", interval="5m")), or None."""
    today = now_ny().date()
    rows = _fmp("historical-chart/5min", symbol=ticker,
                **{"from": (today - timedelta(days=7)).isoformat(), "to": today.isoformat()})
    if not rows:
        return None
    try:
        newest = max(str(r["date"])[:10] for r in rows)
        bars = [(datetime.fromisoformat(str(r["date"])).replace(tzinfo=NY), float(r["high"]), float(r["low"]))
                for r in rows if str(r["date"])[:10] == newest]
    except (KeyError, TypeError, ValueError):
        return None
    return bars or None


def high_low_since(ticker, since_iso, yahoo_only=False):
    """Highest high and lowest low in the 5-minute bars since the last check. FMP first, Yahoo as backup.
    yahoo_only=True skips FMP: used to double-check a met trigger against a second source."""
    bars = None if yahoo_only else _fmp_5min_bars(ticker)
    if bars is None:
        t = _yf_call(yf.Ticker, ticker)
        if t is None:
            return None, None
        hist = _yf_call(lambda: t.history(period="1d", interval="5m"))
        if hist is None or hist.empty:
            return None, None
        bars = [(idx.to_pydatetime(), float(row["High"]), float(row["Low"])) for idx, row in hist.iterrows()]
    since = None
    if since_iso:
        try:
            since = datetime.fromisoformat(since_iso)
            if since.tzinfo is None:
                since = since.replace(tzinfo=NY)
        except Exception:
            since = None
    highs = []
    lows = []
    for bar_time, high, low in bars:
        if bar_time.tzinfo is None:
            bar_time = bar_time.replace(tzinfo=NY)
        else:
            bar_time = bar_time.astimezone(NY)
        # A 5-minute bar is labeled by its start time. Use every bar still running after the last check, so the
        # rest of the bar that was in progress then is not skipped (Dec 14 2026: NFG went under its stop between
        # checks and was missed, because only bars STARTING after the last check were used).
        if since is None or bar_time + timedelta(minutes=5) > since:
            highs.append(high)
            lows.append(low)
    if not highs:
        return None, None
    return max(highs), min(lows)


def _to_date(v):
    """date from a date, datetime, pandas Timestamp or 'YYYY-MM-DD' string, else None."""
    try:
        if isinstance(v, datetime):
            return v.astimezone(NY).date() if v.tzinfo else v.date()
        if isinstance(v, date):
            return v
        if hasattr(v, "to_pydatetime"):
            return _to_date(v.to_pydatetime())
        return date.fromisoformat(str(v)[:10])
    except Exception:
        return None


def _release_time(ts):
    """'BMO' (before the open), 'AMC' (after the close) or None (unknown) from a Yahoo timestamp.
    Midnight means Yahoo has no time yet; a time during market hours is treated as unknown."""
    try:
        if hasattr(ts, "to_pydatetime"):
            ts = ts.to_pydatetime()
        if not isinstance(ts, datetime):
            return None
        t = (ts.astimezone(NY) if ts.tzinfo else ts).time()
    except Exception:
        return None
    if t == dtime(0, 0):
        return None
    if t < dtime(9, 30):
        return "BMO"
    if t >= dtime(16, 0):
        return "AMC"
    return None


def next_earnings_info(ticker, today=None):
    """(date, timing) of the next earnings on or after `today` (New York), or (None, None).
    timing is 'BMO' (before the open), 'AMC' (after the close) or None (not known yet).
    The date comes from FMP first (Dec 2026). FMP gives no release time, so timing is None (treated like after the
    close: the reminder comes the next weekday morning, never early). Yahoo is used only when FMP has nothing.
    When Yahoo only gives a window (two dates), the later one is used so a reminder never comes early."""
    today = today or now_ny().date()
    rows = _fmp("earnings", symbol=ticker, limit=8)
    if rows:
        dates = sorted(d for d in (_to_date(r.get("date")) for r in rows) if d and d >= today)
        if dates:
            return dates[0], None
    t = _yf_call(yf.Ticker, ticker)
    if t is None:
        return None, None
    rows = []  # (date, timing) from the dated list, which carries release times
    df = _yf_call(lambda: t.get_earnings_dates(limit=8))
    if df is not None and not getattr(df, "empty", True):
        rows = [(_to_date(ts), _release_time(ts)) for ts in df.index]
        rows = sorted((d, tm) for d, tm in rows if d and d >= today)
    cal = _yf_call(lambda: t.calendar)
    if isinstance(cal, dict):
        cal_dates = [d for d in (_to_date(x) for x in (cal.get("Earnings Date") or [])) if d]
        if cal_dates and max(cal_dates) >= today:
            d = max(cal_dates)
            return d, next((tm for rd, tm in rows if rd == d), None)
    if rows:
        return rows[0]
    return None, None


def next_earnings(ticker, today=None):
    """Next earnings date on or after `today`, or None. See next_earnings_info."""
    return next_earnings_info(ticker, today)[0]


def _fmp_daily_bars(ticker, period):
    """Daily bars like Yahoo's history(period, interval="1d"): split- and dividend-adjusted, New York dates,
    with today's unfinished bar from FMP's real-time quote during a trading day (Yahoo includes it too, and the
    volume ratio uses it). None when FMP fails or its newest day is over a week old."""
    import pandas as pd
    today = now_ny().date()
    days = {"1y": 366, "2y": 731}.get(period, 731)
    rows = _fmp("historical-price-eod/dividend-adjusted", symbol=ticker,
                **{"from": (today - timedelta(days=days)).isoformat()})
    if not rows:
        return None
    try:
        recs = sorted((str(r["date"])[:10], float(r["adjOpen"]), float(r["adjHigh"]), float(r["adjLow"]),
                       float(r["adjClose"]), float(r.get("volume") or 0)) for r in rows if r.get("adjClose"))
    except (KeyError, TypeError, ValueError):
        return None
    if not recs or (today - date.fromisoformat(recs[-1][0])).days > 7:
        return None
    if recs[-1][0] < today.isoformat():
        q = _fmp_quote(ticker)
        try:
            qd = datetime.fromtimestamp(int(q["timestamp"]), NY).date() if q else None
            bar = (today.isoformat(), float(q["open"]), float(q["dayHigh"]), float(q["dayLow"]),
                   float(q["price"]), float(q.get("volume") or 0)) if qd == today else None
        except (KeyError, TypeError, ValueError):
            bar = None
        if bar and min(bar[1:5]) > 0:
            recs.append(bar)
    idx = pd.DatetimeIndex([pd.Timestamp(r[0]) for r in recs]).tz_localize(NY)
    return pd.DataFrame({"Open": [r[1] for r in recs], "High": [r[2] for r in recs], "Low": [r[3] for r in recs],
                         "Close": [r[4] for r in recs], "Volume": [r[5] for r in recs]}, index=idx)


def get_daily_bars(ticker, period="2y"):
    hist = _fmp_daily_bars(ticker, period)
    if hist is not None:
        return hist
    t = _yf_call(yf.Ticker, ticker)
    if t is None:
        return None
    hist = _yf_call(lambda: t.history(period=period, interval="1d"))
    if hist is None or hist.empty:
        return None
    return hist


def daily_returns(ticker):
    """Past year of daily price moves (log returns of dividend-adjusted closes), indexed by date. None if no bars."""
    import pandas as pd
    import numpy as np
    hist = get_daily_bars(ticker, period="1y")
    if hist is None or hist.empty:
        return None
    closes = hist["Close"].dropna()
    s = pd.Series(closes.values, index=pd.Index(closes.index.date))
    s = s[~s.index.duplicated(keep="last")]
    s = s[s > 0]
    if len(s) < 2:
        return None
    return np.log(s).diff().dropna()


def correlation(a, b):
    """Correlation of two daily_returns series on their shared days. None if either is missing or too short."""
    import pandas as pd
    if a is None or b is None:
        return None
    both = pd.concat([a, b], axis=1, join="inner").dropna()
    if len(both) < THEME_MIN_DAYS:
        return None
    c = both.iloc[:, 0].corr(both.iloc[:, 1])
    return None if pd.isna(c) else float(c)


def compute_refs(hist):
    """Compute reference levels from daily bars DataFrame."""
    if hist is None or hist.empty:
        return {}
    closes = hist["Close"].dropna().tolist()
    highs = hist["High"].dropna().tolist()
    lows = hist["Low"].dropna().tolist()
    refs = {}
    if len(closes) >= 20:
        refs["sma20"] = sum(closes[-20:]) / 20
    if len(closes) >= 50:
        refs["sma50"] = sum(closes[-50:]) / 50
    if len(closes) >= 200:
        refs["sma200"] = sum(closes[-200:]) / 200
    # EMA20 seeded with first 20-day SMA
    if len(closes) >= 20:
        k = 2.0 / 21.0
        ema = sum(closes[:20]) / 20
        for c in closes[20:]:
            ema = c * k + ema * (1 - k)
        refs["ema20"] = ema
    if highs:
        refs["52w_high"] = max(highs)
    if lows:
        refs["52w_low"] = min(lows)
    if len(lows) >= 20:
        refs["support20"] = min(lows[-20:])
    if len(highs) >= 20:
        refs["resistance20"] = max(highs[-20:])
    return refs


def wilder_rsi(closes, period=14):
    """Wilder RSI on daily closes."""
    if len(closes) < period + 1:
        return None
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in deltas]
    losses = [-d if d < 0 else 0 for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1 + rs))


def volume_ratio(hist):
    """Today's volume so far / average daily volume of previous 20 days."""
    if hist is None or len(hist) < 21:
        return None
    vols = hist["Volume"].dropna().tolist()
    if len(vols) < 21:
        return None
    today_vol = vols[-1]
    avg_prev = sum(vols[-21:-1]) / 20
    if avg_prev == 0:
        return None
    return today_vol / avg_prev


_TT_API = "https://api.tastyworks.com"
_tt_token = None  # access token, good for 15 minutes; one per run is enough


def _tasty_option_quote(ticker, expiry, strike, right):
    """Live quote from the user's tastytrade account (real-time; Yahoo is 15 min delayed).
    None if the secrets are missing or any call fails, so the caller uses Yahoo."""
    global _tt_token
    cid, sec, ref = (os.environ.get(k) for k in ("TT_CLIENT_ID", "TT_CLIENT_SECRET", "TT_REFRESH_TOKEN"))
    if not (cid and sec and ref):
        return None
    head = {"User-Agent": "trigger-alerts/1.0"}
    try:
        if _tt_token is None:
            r = requests.post(f"{_TT_API}/oauth/token", headers=head, timeout=10, json={
                "grant_type": "refresh_token", "refresh_token": ref,
                "client_id": cid, "client_secret": sec, "scope": "read"})  # read only: can never trade
            if r.status_code != 200:
                print(f"tastytrade sign-in: HTTP {r.status_code}, using Yahoo")
                return None
            _tt_token = r.json()["access_token"]
        exp = expiry if hasattr(expiry, "strftime") else date.fromisoformat(str(expiry))
        cp = "P" if str(right).lower() == "put" else "C"
        symbol = f"{ticker.upper():<6}{exp:%y%m%d}{cp}{round(float(strike) * 1000):08d}"  # OCC format
        r = requests.get(f"{_TT_API}/market-data/by-type", params={"equity-option": symbol},
                         headers={**head, "Authorization": f"Bearer {_tt_token}"}, timeout=10)
        items = r.json().get("data", {}).get("items", []) if r.status_code == 200 else []
        if not items:
            try:
                err = r.json().get("error", {})
                why = f" ({err.get('code')}: {err.get('message')})" if err else ""
            except Exception:
                why = ""
            print(f"tastytrade quote {symbol.replace(' ', '')}: HTTP {r.status_code}{why}, no quote, using Yahoo")
            return None
        row = items[0]
        print(f"option quote {symbol.replace(' ', '')}: tastytrade (live) bid {row.get('bid')} ask {row.get('ask')}")
        return {
            "bid": float(row.get("bid") or 0),
            "ask": float(row.get("ask") or 0),
            "last": float(row.get("last") or 0),
        }
    except Exception as e:
        print(f"tastytrade quote failed ({type(e).__name__}), using Yahoo")
        return None


def option_quote(ticker, expiry, strike, right):
    q = _tasty_option_quote(ticker, expiry, strike, right)
    if q is not None:
        return q
    t = _yf_call(yf.Ticker, ticker)
    if t is None:
        return None
    exp_str = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry)
    chain = _yf_call(lambda: t.option_chain(exp_str))
    if chain is None:
        return None
    df = chain.puts if str(right).lower() == "put" else chain.calls
    if df is None or df.empty:
        return None
    match = df[df["strike"] == float(strike)]
    if match.empty:
        return None
    row = match.iloc[0]
    return {
        "bid": float(row["bid"] or 0),
        "ask": float(row["ask"] or 0),
        "last": float(row["lastPrice"] or 0),
    }


def spread_value(ticker, expiry, legs, opening):
    """Net price of a two-leg spread. Opening uses the price we would pay; closing uses the price we would get."""
    bought = None
    sold = None
    for leg in legs:
        q = option_quote(ticker, expiry, leg.get("strike"), leg.get("right"))
        if q is None:
            return None
        side = str(leg.get("side") or "").lower()
        if opening:
            px = q["ask"] if side == "buy" else q["bid"]
        else:
            px = q["bid"] if side == "buy" else q["ask"]
        use_ask = (opening and side == "buy") or ((not opening) and side == "sell")
        if use_ask and px == 0:
            return None
        if side == "buy":
            bought = px
        elif side == "sell":
            sold = px
    if bought is None or sold is None:
        return None
    return bought - sold


def spread_numbers(legs, net):
    """Width and max profit/loss per share for a two-leg spread. net > 0 is a debit."""
    width = abs(float(legs[0]["strike"]) - float(legs[1]["strike"]))
    if net >= 0:
        max_loss = net
        max_profit = width - net
    else:
        credit = -net
        max_profit = credit
        max_loss = width - credit
    return (width, max_profit, max_loss)


def position_value(ticker, expiry, legs, opening):
    """Value of ONE unit in dollars. Bought legs add, sold legs subtract.
    A stock leg is the last price × 100. An option leg is the quote × 100.
    Opening: buy at the ask, sell at the bid.
    Closing: a bought leg sells at the bid, a sold leg is bought back at the ask.
    None if any quote is missing, or if an ask that is needed is 0."""
    total = 0.0
    for leg in legs or []:
        side = str(leg.get("side") or "").lower()
        right = str(leg.get("right") or "").lower()
        if side not in ("buy", "sell"):
            return None
        if right == "stock":
            px = last_price(ticker)
            if px is None:
                return None
        else:
            q = option_quote(ticker, expiry, leg.get("strike"), right)
            if q is None:
                return None
            if opening:
                px = q["ask"] if side == "buy" else q["bid"]
            else:
                px = q["bid"] if side == "buy" else q["ask"]
            use_ask = (opening and side == "buy") or ((not opening) and side == "sell")
            if use_ask and px == 0:
                return None
        signed = float(px) * 100.0
        total += signed if side == "buy" else -signed
    return total


def no_market_reason(q):
    """Why an option quote is too thin to open a trade on (bid or ask is 0, or the gap is
    over MAX_OPEN_GAP of the middle price), or None if it is fine."""
    bid = float(q["bid"])
    ask = float(q["ask"])
    if bid <= 0 or ask <= 0:
        return f"bid {bid:.2f} / ask {ask:.2f}"
    gap = (ask - bid) / ((ask + bid) / 2)
    if gap > MAX_OPEN_GAP:
        return f"bid {bid:.2f} / ask {ask:.2f}, gap {gap:.0%} of the middle price"
    return None


def naked_margin(right, stock_price, strike, premium):
    """Buying power per share for one naked short option.
    max(0.20 × stock − out-of-the-money amount + premium,
        0.10 × (strike for a put, stock price for a call) + premium).
    Out-of-the-money: put = max(stock − strike, 0); call = max(strike − stock, 0)."""
    right = str(right or "").lower()
    stock_price = float(stock_price)
    strike = float(strike)
    premium = float(premium)
    if right == "put":
        otm = max(stock_price - strike, 0.0)
        floor = 0.10 * strike + premium
    else:
        otm = max(strike - stock_price, 0.0)
        floor = 0.10 * stock_price + premium
    return max(0.20 * stock_price - otm + premium, floor)


def resolve_level(level_spec, refs, entry=None):
    """Resolve stop/target or condition value from spec to a number."""
    if not isinstance(level_spec, dict):
        return level_spec
    if "price" in level_spec:
        return float(level_spec["price"])
    if "pct" in level_spec:
        if entry is None:
            return None
        return entry * (1 + float(level_spec["pct"]) / 100.0)
    if "ref" in level_spec:
        ref_name = level_spec["ref"]
        ref_val = refs.get(ref_name)
        if ref_val is None:
            return None
        pct = float(level_spec.get("pct", 0))
        return ref_val * (1 + pct / 100.0)
    return None


def is_chart_based(tr):
    """True only for a forensic BUY whose recommendation says "chart-based entry"."""
    if tr.get("source", "forensic") != "forensic":
        return False
    if tr.get("action", "BUY") != "BUY":
        return False
    if "chart-based entry" not in (tr.get("recommendation") or ""):
        return False
    return True
