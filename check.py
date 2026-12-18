import os
import glob
import math
import shutil
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo

import common
import confirm

NY = common.NY
ALLOWED_ACTIONS = {"BUY", "BUY_CALL", "BUY_PUT", "SPREAD", "POSITION"}


def _bucket(tr):
    source = tr.get("source", "forensic")
    action = tr.get("action")
    if action == "POSITION":
        return f"{source}-position"
    if action == "SPREAD":
        return f"{source}-spread"
    is_opt = str(action or "").startswith("BUY_")
    return f"{source}-{'option' if is_opt else 'stock'}"


MACRO_TYPES = {"macro", "manual"}
PRICE_CHECK_SLACK = 0.005  # Yahoo may be up to 0.5% off FMP and still confirm a trigger price


def _compare(x, op, val):
    if op == ">=":
        return x >= val
    if op == "<=":
        return x <= val
    return False


def _macro_ok(cond):
    """FRED condition. closes: N means the last N readings must all pass.
    transform: yoy turns a monthly index (e.g. CPIAUCNS) into a 12-month % change, rounded like BLS."""
    series = cond.get("series")
    op = cond.get("op")
    val = float(cond.get("value", 0))
    if cond.get("transform") == "yoy":
        # Find the reading from exactly 12 months earlier by date, since FRED skips missing
        # months (e.g. Oct 2025, never published due to the shutdown).
        obs = common.fred_values(series, 13)
        if not obs:
            return False
        prior = str(int(obs[0][0][:4]) - 1) + obs[0][0][4:]
        base = next((v for d, v in obs if d == prior), None)
        if base is None:
            return False
        yoy = round((obs[0][1] / base - 1) * 100, 1)
        return _compare(yoy, op, val)
    n = int(cond.get("closes", 1))
    obs = common.fred_values(series, n)
    return len(obs) == n and all(_compare(v, op, val) for _, v in obs)


def _manual_ok(cond):
    """Hand-entered number from manual.yml, e.g. the 30-year auction tail."""
    try:
        entry = (common.load_yaml("manual.yml") or {}).get(cond.get("key"))
        return entry is not None and _compare(float(entry["value"]), cond.get("op"), float(cond.get("value", 0)))
    except Exception:
        return False


def _cpi_gap_watch(today_d):
    """Nov 2026 only: Oct 2026 CPI has no y/y (Oct 2025 was never published), so give a
    heads-up when the other two TBF path 2 conditions are both close. Alert only, no trade."""
    if not (date(2026, 11, 1) <= today_d <= date(2026, 11, 30)):
        return False
    return (_manual_ok({"key": "auction_tail_30y_bp", "op": ">=", "value": 4})
            and _macro_ok({"series": "BAMLH0A0HYM2", "op": ">=", "value": 4.25}))


def _evaluate_conditions(tr, hist, high, low, refs, rsi, vol_ratio):
    """All conditions must be true. Returns True if all pass."""
    conditions = tr.get("conditions") or []
    if not conditions:
        return False
    for cond in conditions:
        ctype = cond.get("type")
        op = cond.get("op")
        if ctype == "price":
            val = float(cond.get("value", 0))
            if op == "<=":
                if low is None or low > val:
                    return False
            elif op == ">=":
                if high is None or high < val:
                    return False
            else:
                return False
        elif ctype == "price_vs":
            ref_name = cond.get("ref")
            ref_val = refs.get(ref_name)
            if ref_val is None:
                return False
            pct = float(cond.get("pct", 0))
            threshold = ref_val * (1 + pct / 100.0)
            if op == "<=":
                if low is None or low > threshold:
                    return False
            elif op == ">=":
                if high is None or high < threshold:
                    return False
            else:
                return False
        elif ctype == "rsi14":
            if rsi is None:
                return False
            val = float(cond.get("value", 0))
            if op == "<=" and rsi > val:
                return False
            elif op == ">=" and rsi < val:
                return False
            elif op not in ("<=", ">="):
                return False
        elif ctype == "volume_ratio":
            if vol_ratio is None:
                return False
            val = float(cond.get("value", 0))
            if op == ">=" and vol_ratio < val:
                return False
            elif op == "<=" and vol_ratio > val:
                return False
            elif op not in (">=", "<="):
                return False
        elif ctype == "touched":
            # Memory: has price been at/above (or at/below) this level in an earlier check since the trigger was added?
            val = float(cond.get("value", 0))
            if op == ">=":
                seen = tr.get("seen_high")
                if seen is None or seen < val:
                    return False
            elif op == "<=":
                seen = tr.get("seen_low")
                if seen is None or seen > val:
                    return False
            else:
                return False
        elif ctype == "macro":
            if not _macro_ok(cond):
                return False
        elif ctype == "manual":
            if not _manual_ok(cond):
                return False
        else:
            return False
    return True


def _backtest_trigger(tr):
    """Stock-only backtest. Returns {wins, losses, signals}."""
    if tr.get("action") != "BUY" or any(c.get("type") in MACRO_TYPES for c in tr.get("conditions") or []):
        return {"wins": 0, "losses": 0, "signals": 0}
    ticker = tr["ticker"]
    hist = common.get_daily_bars(ticker, period="2y")
    if hist is None or len(hist) < 50:
        return {"wins": 0, "losses": 0, "signals": 0}
    wins = losses = signals = 0
    i = 50  # enough for refs
    while i < len(hist) - 1:
        window = hist.iloc[: i + 1]
        refs = common.compute_refs(window)
        closes = window["Close"].tolist()
        rsi = common.wilder_rsi(closes)
        vol_ratio = common.volume_ratio(window)
        # Simulate day's high/low for price conditions
        day_high = float(hist.iloc[i]["High"])
        day_low = float(hist.iloc[i]["Low"])
        if _evaluate_conditions(tr, window, day_high, day_low, refs, rsi, vol_ratio):
            signals += 1
            entry = float(hist.iloc[i]["Close"])
            ep = tr.get("exit_plan") or {}
            stop = common.resolve_level(ep.get("stop"), refs, entry)
            target = common.resolve_level(ep.get("target"), refs, entry)
            max_hold = int(ep.get("max_hold_days") or 30)
            if stop is None or target is None:
                i += 1
                continue
            # Walk forward
            outcome = None
            for j in range(1, max_hold + 1):
                if i + j >= len(hist):
                    break
                day = hist.iloc[i + j]
                dlow = float(day["Low"])
                dhigh = float(day["High"])
                if dlow <= stop and dhigh >= target:
                    outcome = "loss"  # both same day
                    break
                if dlow <= stop:
                    outcome = "loss"
                    break
                if dhigh >= target:
                    outcome = "win"
                    break
            if outcome is None:
                # time out
                final_close = float(hist.iloc[min(i + max_hold, len(hist) - 1)]["Close"])
                outcome = "win" if final_close > entry else "loss"
            if outcome == "win":
                wins += 1
            else:
                losses += 1
            # skip overlapping
            i += max_hold
        else:
            i += 1
    return {"wins": wins, "losses": losses, "signals": signals}


_OPTION_EXIT_KEYS = {"target_premium", "stop_premium", "target_price", "stop_price", "exit_by"}
_POSITION_EXIT_KEYS = {"target_pl", "stop_pl", "target_price", "stop_price", "exit_by"}
_POSITION_STRATEGIES = (
    "cash_secured_put", "covered_call", "buy_write", "protective_put", "collar", "short_call",
)


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_option_exits(ox, allowed, expiry):
    """(ok, reason). ox is None when the trigger has no option_exits block."""
    if ox is None:
        return True, ""
    if not isinstance(ox, dict):
        return False, "option_exits must be a set of exit levels"
    extra = [k for k in ox if k not in allowed]
    if extra:
        return False, "option_exits has unknown key: " + ", ".join(sorted(str(k) for k in extra))
    for key in ("target_premium", "stop_premium", "target_price", "stop_price", "target_pl", "stop_pl"):
        if key in ox and not _is_number(ox.get(key)):
            return False, f"option_exits {key} must be a number"
    if "stop_pl" in ox and float(ox["stop_pl"]) >= 0:
        return False, "option_exits stop_pl must be negative"
    if "exit_by" in ox:
        exit_by = common._to_date(ox.get("exit_by"))
        if exit_by is None:
            return False, "option_exits exit_by is not a valid date"
        exp_d = common._to_date(expiry)
        if exp_d is not None and exit_by > exp_d:
            return False, "option_exits exit_by is after the contract expiry"
    return True, ""


def _leg_side_right(leg):
    return (str(leg.get("side") or "").lower(), str(leg.get("right") or "").lower())


def _position_legs_ok(strategy, legs):
    """(ok, reason). Legs must match the strategy exactly."""
    keys = [_leg_side_right(leg) for leg in legs]

    def n(side, right):
        return keys.count((side, right))

    if strategy == "cash_secured_put":
        if len(legs) == 1 and n("sell", "put") == 1:
            return True, ""
        return False, "cash_secured_put needs one sell put"
    if strategy == "short_call":
        if len(legs) == 1 and n("sell", "call") == 1:
            return True, ""
        return False, "short_call needs one sell call"
    if strategy in ("covered_call", "buy_write"):
        if len(legs) == 2 and n("buy", "stock") == 1 and n("sell", "call") == 1:
            return True, ""
        return False, f"{strategy} needs buy stock and sell call"
    if strategy == "protective_put":
        if len(legs) == 2 and n("buy", "stock") == 1 and n("buy", "put") == 1:
            return True, ""
        return False, "protective_put needs buy stock and buy put"
    if strategy == "collar":
        if not (len(legs) == 3 and n("buy", "stock") == 1 and n("buy", "put") == 1 and n("sell", "call") == 1):
            return False, "collar needs buy stock, buy put, and sell call"
        put_k = float(next(leg["strike"] for leg in legs if _leg_side_right(leg) == ("buy", "put")))
        call_k = float(next(leg["strike"] for leg in legs if _leg_side_right(leg) == ("sell", "call")))
        if not put_k < call_k:
            return False, "collar put strike must be lower than the call strike"
        return True, ""
    return False, "unknown strategy"


def _validate_trigger(tr):
    """Return (ok, reason)."""
    if not tr.get("id") or not tr.get("ticker") or not tr.get("action"):
        return False, "missing id/ticker/action"
    if tr["action"] not in ALLOWED_ACTIONS:
        return False, f"action {tr['action']} not allowed"
    conds = tr.get("conditions") or []
    if not conds:
        return False, "no conditions"
    action = tr["action"]
    if action == "BUY":
        ep = tr.get("exit_plan") or {}
        if not ep.get("stop") or not ep.get("target"):
            return False, "stock needs stop and target"
    if action in ("BUY_CALL", "BUY_PUT"):
        c = tr.get("contract") or {}
        if not c.get("right") or c.get("strike") is None or not c.get("expiry"):
            return False, "option needs contract right/strike/expiry"
        try:
            exp_d = date.fromisoformat(str(c.get("expiry")))
            if (exp_d - date.today()).days <= common.OPTION_TIME_EXIT_DAYS:
                return False, "expiry is too soon"
        except Exception:
            return False, "bad contract expiry"
        ok_ex, ex_reason = _check_option_exits(tr.get("option_exits"), _OPTION_EXIT_KEYS, c.get("expiry"))
        if not ok_ex:
            return False, ex_reason
        if not isinstance(tr.get("option_exits"), dict) or tr["option_exits"].get("stop_price") is None:
            return False, "needs option_exits stop_price (the stock price that proves the trade wrong)"
    if action == "SPREAD":
        c = tr.get("contract") or {}
        legs = c.get("legs")
        if not c.get("expiry") or not legs:
            return False, "spread needs contract expiry and legs"
        if len(legs) != 2:
            return False, "spread needs exactly 2 legs"
        sides = [str(leg.get("side") or "").lower() for leg in legs]
        if sides.count("buy") != 1 or sides.count("sell") != 1:
            return False, "spread needs one buy leg and one sell leg"
        rights = [str(leg.get("right") or "").lower() for leg in legs]
        if rights[0] != rights[1] or rights[0] not in ("call", "put"):
            return False, "both legs must be the same right"
        try:
            strikes = [float(leg.get("strike")) for leg in legs]
        except (TypeError, ValueError):
            return False, "each leg needs a number strike"
        if strikes[0] == strikes[1]:
            return False, "legs need different strikes"
        try:
            exp_d = date.fromisoformat(str(c.get("expiry")))
            if (exp_d - date.today()).days <= common.OPTION_TIME_EXIT_DAYS:
                return False, "expiry is too soon"
        except Exception:
            return False, "bad contract expiry"
        ok_ex, ex_reason = _check_option_exits(tr.get("option_exits"), _OPTION_EXIT_KEYS, c.get("expiry"))
        if not ok_ex:
            return False, ex_reason
        if not isinstance(tr.get("option_exits"), dict) or tr["option_exits"].get("stop_price") is None:
            return False, "needs option_exits stop_price (the stock price that proves the trade wrong)"
    if action == "POSITION":
        strategy = tr.get("strategy")
        if strategy not in _POSITION_STRATEGIES:
            return False, (
                "strategy must be cash_secured_put, covered_call, buy_write, "
                "protective_put, collar, or short_call"
            )
        if not isinstance(tr.get("bullish"), bool):
            return False, "bullish must be true or false"
        c = tr.get("contract") or {}
        if not c.get("expiry"):
            return False, "POSITION needs contract expiry"
        try:
            exp_d = date.fromisoformat(str(c.get("expiry")))
            if (exp_d - date.today()).days <= common.OPTION_TIME_EXIT_DAYS:
                return False, "expiry is too soon"
        except Exception:
            return False, "bad contract expiry"
        legs = c.get("legs")
        if not isinstance(legs, list) or not (1 <= len(legs) <= 3):
            return False, "POSITION needs 1 to 3 legs"
        for leg in legs:
            if not isinstance(leg, dict):
                return False, "each leg needs side and right"
            side = str(leg.get("side") or "").lower()
            right = str(leg.get("right") or "").lower()
            if side not in ("buy", "sell"):
                return False, "each leg needs side buy or sell"
            if right not in ("call", "put", "stock"):
                return False, "each leg needs right call, put, or stock"
            if right == "stock":
                if leg.get("strike") is not None:
                    return False, "a stock leg has no strike"
            else:
                try:
                    float(leg.get("strike"))
                except (TypeError, ValueError):
                    return False, "each option leg needs a number strike"
        ok_legs, leg_reason = _position_legs_ok(strategy, legs)
        if not ok_legs:
            return False, leg_reason
        ok_ex, ex_reason = _check_option_exits(tr.get("option_exits"), _POSITION_EXIT_KEYS, c.get("expiry"))
        if not ok_ex:
            return False, ex_reason
        ox = tr.get("option_exits") or {}
        if ox.get("stop_pl") is None and ox.get("stop_price") is None:
            return False, "POSITION needs a stop: option_exits stop_pl or stop_price"
    if tr.get("earnings_date") is not None and common._to_date(tr.get("earnings_date")) is None:
        return False, "bad earnings_date (use YYYY-MM-DD)"
    expires = tr.get("expires")
    if expires:
        try:
            exp_d = date.fromisoformat(str(expires))
            if exp_d < date.today():
                return False, "expires in the past"
        except Exception:
            return False, "bad expires date"
    return True, ""


WHEN_WORDS = {"BMO": "before the open", "AMC": "after the close"}


def _when(timing):
    return WHEN_WORDS.get(timing, "release time not announced")


def _reminder_moment(ed, timing):
    """When the 'earnings are out' reminder may go out: 8 AM New York on the day for a
    before-the-open report, otherwise 8 AM on the next weekday (after the close, or time unknown)."""
    d = ed
    if timing != "BMO":
        d = ed + timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    return datetime.combine(d, dtime(8, 0), tzinfo=common.NY)


def _stale(rd, ed, timing):
    """True when a report dated rd was written before the earnings released on ed came out."""
    if rd is None:
        return True
    return rd < ed or (rd == ed and timing != "BMO")


# A quarter's results come out within about 90 days of its end, so a report whose newest quarter
# ended more than 100 days before a release can't contain that release.
DATA_LAG_DAYS = 100


def _covers(tr, ed, timing):
    """True when tr's report already has the results released on ed. A report that records its newest
    quarter (data_through) is judged on that, because a report written on or after the release day can
    still hold the old numbers if Webull hadn't loaded the new quarter yet. Older reports use their date."""
    dt = common._to_date(tr.get("data_through"))
    if dt:
        return (ed - dt).days <= DATA_LAG_DAYS
    return not _stale(common._to_date(tr.get("report_date")), ed, timing)


def _bullish(obj):
    """True for a position or trigger that profits when the stock rises (stock, call, bull spread)."""
    action = obj.get("action", "BUY")
    if action == "POSITION":
        return bool(obj.get("bullish"))
    if action == "BUY_PUT":
        return False
    if action != "SPREAD":
        return True
    legs = obj.get("legs") or (obj.get("contract") or {}).get("legs") or []
    buy = next((l for l in legs if l.get("side") == "buy"), None)
    sell = next((l for l in legs if l.get("side") == "sell"), None)
    if not buy or not sell:
        return False
    if buy.get("right") == "call":
        return float(buy["strike"]) < float(sell["strike"])   # bull call spread
    return float(sell["strike"]) > float(buy["strike"])        # bull put spread


def _rerun_words(tr):
    return ("Forensic Analysis and OPTION CALC" if tr.get("source") == "option" else "Forensic Analysis")


def _earnings_reminder_body(tr, ed, timing):
    t = tr.get("ticker", "?")
    rd = tr.get("report_date", "an earlier date")
    page = common.OPTION_CALC_PAGE if tr.get("source") == "option" else common.FORENSIC_PAGE
    body = (f"{t} reported earnings on {ed.isoformat()} ({_when(timing)}). Your {t} trigger is based on the "
            f"{rd} report, which didn't have these results, so the bot won't buy {t} on the old numbers.\n"
            f"A fresh {_rerun_words(tr)} runs automatically once Webull has the new quarter. "
            f"It replaces the trigger, and buying resumes if it still says buy.")
    return body, page


def _position_earnings_body(tr, ed, timing):
    t = tr.get("ticker", "?")
    rd = tr.get("report_date", "an earlier date")
    what = "option" if tr.get("source") == "option" else "position"
    body = (f"{t} reported earnings on {ed.isoformat()} ({_when(timing)}). You hold a {t} paper {what} "
            f"bought on the {rd} report, which didn't have these results.\n"
            f"A fresh Forensic Analysis runs automatically once Webull has the new quarter. ")
    if _bullish(tr):
        body += ("If the verdict is AVOID, the bot sells it at the next check. "
                 "Otherwise it moves the target and stop to the fresh report (the stop is never lowered), "
                 "or sells (trims 10% of the profit for a franchise) if value is no longer above the price; "
                 "a price drop alone doesn't sell it.")
    else:
        body += "This bets on the stock falling, so an AVOID verdict doesn't sell it; its normal exits still apply."
    return body, common.FORENSIC_PAGE


def _needs_refresh(tr):
    """True when earnings came out after the trigger's report was written (its numbers are out of date)."""
    last = common._to_date(tr.get("earnings_last"))
    return bool(last and not _covers(tr, last, tr.get("earnings_last_time")))


def _earnings_pass(triggers, now, open_ids=()):
    """'Earnings are out' reminders, then refresh each trigger's next earnings date and release time
    once a day. Covers triggers still waiting to buy and every open position (stocks, options, spreads);
    open_ids = ledger position ids. The reminder check runs first so a passed date is never
    overwritten before its reminder goes out."""
    changed = False
    today = now.date()
    for tr in triggers:
        holding = tr.get("status") == "filled" and tr.get("id") in open_ids
        if tr.get("status") not in ("active", "awaiting_confirm") and not holding:
            continue
        ed = common._to_date(tr.get("earnings_date"))
        timing = tr.get("earnings_time")
        if ed and now >= _reminder_moment(ed, timing) and str(tr.get("earnings_reminded")) != ed.isoformat():
            if not _covers(tr, ed, timing):
                body, page = (_position_earnings_body if holding else _earnings_reminder_body)(tr, ed, timing)
                common.ntfy(f"{tr.get('ticker')} earnings are out", body,
                            priority="high", click_url=page, action_label="Open the report", action_url=page)
                tr["earnings_last"] = ed.isoformat()
                tr["earnings_last_time"] = timing
            tr["earnings_reminded"] = ed.isoformat()
            changed = True
        if tr.get("earnings_checked") != today.isoformat():
            nd, nt = common.next_earnings_info(tr["ticker"], today)
            if nd and nd >= today and (nd != ed or nt != timing):
                if nd != ed or nt:  # never forget a known release time on a lookup that lacks one
                    tr["earnings_date"] = nd.isoformat()
                    tr["earnings_time"] = nt
            tr["earnings_checked"] = today.isoformat()
            changed = True
    return changed


def _earnings_due(triggers, open_ids, today):
    """Tickers whose earnings came out (in the last 10 days) and still need a fresh report:
    waiting triggers on old numbers, and open positions with no newer report for that ticker.
    The daily cloud task reads this list (earnings_due.json) and re-runs the analyses."""
    due = []
    for tr in triggers:
        if tr.get("status") == "active" and tr.get("swap_requested"):
            due.append({
                "ticker": tr.get("swap_holding_ticker"),
                "source": "forensic",
                "kind": "swap_check",
                "bullish": True,
                "earnings_date": None,
                "earnings_time": None,
                "requested_at": tr.get("swap_requested"),
                "trigger_id": tr.get("id"),
            })
            continue
        if tr.get("status") == "active" and tr.get("fa_requested"):
            # no cash and weaker than every holding: the fresh analysis comes first (confirm._delay_if_weaker)
            due.append({
                "ticker": tr.get("ticker"),
                "source": tr.get("source", "forensic"),
                "kind": "no_cash",
                "bullish": True,
                "earnings_date": None,
                "earnings_time": None,
                "requested_at": tr.get("fa_requested"),
                "trigger_id": tr.get("id"),
            })
            continue
        last = common._to_date(tr.get("earnings_last"))
        if not last or (today - last).days > 10:
            continue
        holding = tr.get("status") == "filled" and tr.get("id") in open_ids
        waiting = tr.get("status") in ("active", "awaiting_confirm")
        if not (holding or waiting) or not _needs_refresh(tr):
            continue
        if holding and any(
                o is not tr and o.get("ticker") == tr.get("ticker") and o.get("source") == tr.get("source")
                and _covers(o, last, tr.get("earnings_last_time"))
                for o in triggers):
            continue  # a fresh report for this ticker already came in
        due.append({
            "ticker": tr.get("ticker"),
            "source": tr.get("source", "forensic"),
            "kind": "holding" if holding else "waiting",
            "bullish": _bullish(tr),
            "earnings_date": last.isoformat(),
            "earnings_time": tr.get("earnings_last_time"),
            "trigger_id": tr.get("id"),
        })
    return sorted(due, key=lambda x: (x["ticker"], x["source"], x["trigger_id"] or ""))


def _write_due(due):
    """Write earnings_due.json only when it changed (no commit noise)."""
    import json
    text = json.dumps({"due": due}, indent=1) + "\n"
    try:
        if open("earnings_due.json").read() == text:
            return
    except FileNotFoundError:
        pass
    with open("earnings_due.json", "w") as f:
        f.write(text)


EARNINGS_WINDOW_DAYS = 14


def _earnings_soon(tr, today):
    """The trigger's next earnings date if it is within the next 14 days and its report doesn't
    have those results yet, else None. Inside that window a trigger never buys: the fresh analysis
    that runs after earnings replaces it."""
    ed = common._to_date(tr.get("earnings_date"))
    if ed and today <= ed <= today + timedelta(days=EARNINGS_WINDOW_DAYS) \
            and not _covers(tr, ed, tr.get("earnings_time")):
        return ed
    return None


def _earnings_soon_body(tr, ed):
    t = tr.get("ticker", "?")
    return (f"{t} reports earnings on {ed.isoformat()} ({_when(tr.get('earnings_time'))}), within 2 weeks, "
            f"so no buy trigger is set for {t}.\nAfter earnings you'll get a reminder and a fresh "
            f"{_rerun_words(tr)} runs automatically on the new numbers. Its trigger replaces this one.")


def _contract_words(c):
    """Contract in plain words, e.g. 'sell Jan 15, 2027 $40 put'."""
    exp = common._to_date(c.get("expiry"))
    when = f"{exp:%b} {exp.day}, {exp.year}" if exp else str(c.get("expiry"))
    words = []
    for leg in c.get("legs") or [c]:
        side = leg.get("side") or "buy"
        if str(leg.get("right") or "").lower() == "stock":
            words.append(f"{side} 100 shares")
        else:
            words.append(f"{side} {when} ${float(leg.get('strike')):g} {leg.get('right')}")
    return ", ".join(words)


def _earnings_warning(tr, today):
    """Extra line for a 'confirm trade?' alert when earnings matter, else ''."""
    ed = common._to_date(tr.get("earnings_date"))
    rd = common._to_date(tr.get("report_date"))
    last = common._to_date(tr.get("earnings_last"))
    if last and _needs_refresh(tr):
        return f"Earnings came out {last.isoformat()}, after this report. Update the data before confirming."
    exp = common._to_date((tr.get("contract") or {}).get("expiry"))
    if ed and ed >= today and exp and ed > exp:
        return f"Earnings on {ed.isoformat()} come after this option expires ({exp.isoformat()}), so the trade won't be held through them."
    if ed and ed >= today:
        return f"Earnings on {ed.isoformat()} haven't happened yet; this trade would be held through them."
    return ""


def _thesis_broken(tr, triggers, ledger):
    """Value-based exit: cancel the ticker's open triggers from that source and flag its open
    positions so the next market-hours check sells them."""
    ticker = tr.get("ticker")
    source = tr.get("source", "forensic")
    reason = tr.get("reason") or "thesis broken"
    # A broken thesis only ends bets on the stock rising; puts and bear spreads keep their normal exits.
    for t in triggers:
        if (t.get("ticker") == ticker and t.get("source") == source and t.get("status") in ("active", "awaiting_confirm")
                and _bullish(t)):
            t["status"] = "cancelled"
            t["cancel_reason"] = f"Thesis broken: {reason}"
    held = False
    for pos in (ledger or {}).get("positions") or []:
        if pos.get("ticker") == ticker and pos.get("source") == source and _bullish(pos):
            pos["thesis_broken"] = reason
            held = True
    body = reason + ("\nThe paper position will be sold at the next check." if held else "\nNo open paper position; buy trigger cancelled.")
    common.ntfy(f"Thesis broken: {ticker}", body, priority="high")


def _recheck(tr, ledger, triggers=()):
    """A fresh Forensic Analysis for a held forensic stock. At its target: the Nov 7 target re-check.
    Otherwise (user, 2026-11-11): adjust the target and stop to the fresh report, or trim/sell (see main)."""
    matched = False
    for pos in (ledger or {}).get("positions") or []:
        if (pos.get("ticker") == tr.get("ticker") and pos.get("source") == "forensic"
                and not pos.get("is_option") and pos.get("action") not in ("SPREAD", "POSITION")):
            pos["recheck"] = {
                "target": tr.get("target"),
                "target_is_value": bool(tr.get("target_is_value")),
                "franchise": bool(tr.get("franchise")),
                "stop_pct": tr.get("stop_pct"),
                "stop": tr.get("stop"),
            }
            pos["recheck_received"] = common.now_ny().date().isoformat()
            pos.pop("fa_needed_since", None)
            # the held position's trigger now rests on this report, so the earnings re-run list drops it
            for t in triggers:
                if t.get("id") == pos.get("id"):
                    for k in ("report_date", "data_through"):
                        if tr.get(k):
                            t[k] = tr[k]
            matched = True
    if not matched:
        common.ntfy(f"{tr.get('ticker')}: fresh analysis received",
                    "No held position was waiting on it, so nothing changed.")


def _raise_stop(pos, cur, rc):
    """Kept after a fresh analysis: move the disaster stop up to stop_pct under today's price. Never lower it."""
    pct = max(0.25, float(rc.get("stop_pct") or 0.25))
    new = round(cur * (1 - pct), 2)
    old = float(pos["stop"]) if pos.get("stop") is not None else None
    if new > 0 and (old is None or new > old):
        pos["stop"] = new
        was = f" (was ${old:.2f})" if old is not None else ""
        return f" Stop raised to ${new:.2f}{was}, {pct * 100:.0f}% under today's price."
    return f" The stop stays at ${old:.2f}." if old is not None else ""


def _ingest_inbox(triggers, ledger=None):
    """Ingest inbox/*.yml. Returns True if any change."""
    os.makedirs("inbox", exist_ok=True)
    os.makedirs("inbox/rejected", exist_ok=True)
    changed = False
    for path in glob.glob("inbox/*.yml"):
        try:
            data = common.load_yaml(path)
            tr = data if isinstance(data, dict) and "ticker" in data else (data.get("triggers") or [None])[0]
            if not tr:
                shutil.move(path, f"inbox/rejected/{os.path.basename(path)}")
                common.ntfy("Trigger rejected: unknown", "empty or bad yaml")
                changed = True
                continue
            if tr.get("action") == "THESIS_BROKEN":
                _thesis_broken(tr, triggers, ledger)
                os.remove(path)
                changed = True
                continue
            if tr.get("action") == "RECHECK":
                _recheck(tr, ledger, triggers)
                os.remove(path)
                changed = True
                continue
            ok, reason = _validate_trigger(tr)
            if not ok:
                shutil.move(path, f"inbox/rejected/{os.path.basename(path)}")
                common.ntfy(f"Trigger rejected: {tr.get('ticker', '?')}", reason)
                changed = True
                continue
            # set defaults
            if not tr.get("expires") and tr.get("report_date"):
                try:
                    rd = date.fromisoformat(str(tr["report_date"]))
                    tr["expires"] = (rd + timedelta(days=30)).isoformat()
                except Exception:
                    pass
            tr["status"] = "active"
            # replace same ticker+source
            ticker = tr["ticker"]
            source = tr.get("source", "forensic")
            replaced = [t for t in triggers if t.get("ticker") == ticker and t.get("source") == source and t.get("status") in ("active", "awaiting_confirm")]
            triggers[:] = [t for t in triggers if t not in replaced]
            # keep the last earnings date, so a new report still on old numbers is re-run (see _needs_refresh)
            for old in replaced:
                if old.get("fa_requested"):
                    tr["fresh_fa"] = True  # the fresh report asked for after a no-cash buy (confirm._delay_if_weaker)
                if old.get("earnings_last") and not tr.get("earnings_last"):
                    for k in ("earnings_last", "earnings_last_time", "earnings_reminded"):
                        if old.get(k) is not None:
                            tr[k] = old[k]
            # backtest for stocks
            if tr["action"] == "BUY":
                tr["backtest"] = _backtest_trigger(tr)
            else:
                tr["backtest"] = {"wins": 0, "losses": 0, "signals": 0}
            triggers.append(tr)
            os.remove(path)
            # ntfy conditions in plain words
            lines = []
            for c in tr.get("conditions") or []:
                if c.get("type") == "price":
                    lines.append(f"price {c.get('op')} {c.get('value')}")
                elif c.get("type") == "price_vs":
                    lines.append(f"price {c.get('op')} {c.get('ref')} by {c.get('pct')}%")
                elif c.get("type") == "rsi14":
                    lines.append(f"RSI14 {c.get('op')} {c.get('value')}")
                elif c.get("type") == "volume_ratio":
                    lines.append(f"volume ratio {c.get('op')} {c.get('value')}")
                elif c.get("type") == "touched":
                    lines.append(f"price has touched {c.get('op')} {c.get('value')}")
                elif c.get("type") == "macro":
                    lines.append(f"{c.get('series')} {c.get('op')} {c.get('value')}")
                elif c.get("type") == "manual":
                    lines.append(f"{c.get('key')} {c.get('op')} {c.get('value')}")
            if not tr.get("earnings_date"):
                nd, nt = common.next_earnings_info(ticker)
                if nd:
                    tr["earnings_date"] = nd.isoformat()
                    tr["earnings_time"] = nt
            tr["earnings_checked"] = common.now_ny().date().isoformat()
            soon = _earnings_soon(tr, common.now_ny().date())
            if soon:
                tr["earnings_soon_noted"] = soon.isoformat()
                common.ntfy(f"No trigger yet: {ticker}", _earnings_soon_body(tr, soon))
                changed = True
                continue
            ed = common._to_date(tr.get("earnings_date"))
            exp = common._to_date(tr.get("expires"))
            if ed and (exp is None or ed <= exp):
                nt = tr.get("earnings_time")
                day = "that morning" if nt == "BMO" else "the next weekday morning"
                lines.append(f"Earnings {ed.isoformat()} ({_when(nt)}): you'll get a reminder {day}, "
                             f"and the analysis re-runs automatically once the new numbers are in.")
            tr["added_at"] = common.now_ny().strftime("%Y-%m-%d %H:%M")
            common.ntfy(f"New trigger: {ticker}", "\n".join(lines) or "conditions loaded")
            changed = True
        except Exception as e:
            print(f"inbox error {path}: {e}")
            common.ntfy(f"Trigger rejected: {os.path.basename(path)}", f"Could not read trigger: {e}")
            try:
                shutil.move(path, f"inbox/rejected/{os.path.basename(path)}")
            except Exception:
                pass
            changed = True
    return changed


def _review_due(pos, today):
    """True once, when a position with review_days has been held that long (value trades: 18-month review)."""
    rd = pos.get("review_days")
    if not rd or pos.get("review_sent") or not pos.get("opened"):
        return False
    held = (today - datetime.fromisoformat(pos["opened"]).date()).days
    return int(rd) <= held < int(pos.get("max_hold_days") or 30)


def _option_quotes_ready(now, forced):
    """Yahoo option prices are 15 min delayed, so 9:30-9:44 New York still shows pre-open prices (often $0)."""
    if forced:
        return True
    return not (dtime(9, 30) <= now.time() < common.OPTION_QUOTE_START)


def _handle_no_quote(pos, now):
    """A missing option price never closes a trade. Count it, and send one alert after NO_QUOTE_ALERT_HOURS."""
    pos["no_quote_count"] = pos.get("no_quote_count", 0) + 1
    if not pos.get("no_quote_since"):
        pos["no_quote_since"] = now.isoformat()
    try:
        since = datetime.fromisoformat(str(pos["no_quote_since"]))
    except Exception:
        since = now
    hours = (now - since).total_seconds() / 3600
    if hours >= common.NO_QUOTE_ALERT_HOURS and not pos.get("no_quote_alerted"):
        common.ntfy(f"{pos.get('ticker')}: no option price for {int(hours)} hours",
                    "The paper trade is still open. The bot keeps trying every check.",
                    priority="high")
        pos["no_quote_alerted"] = True


def _quote_ok(pos):
    """Clear the missing-price markers once a price comes back."""
    pos["no_quote_count"] = 0
    pos.pop("no_quote_since", None)
    pos.pop("no_quote_alerted", None)


def _close_position(ledger, pos, exit_price, reason, now):
    if pos.get("action") == "POSITION":
        entry = pos.get("entry_value")
        if entry is None:
            entry = pos.get("entry_price") or 0
        entry = float(entry)
        qty = float(pos.get("quantity") or 1)
        reserved = float(pos.get("reserved") or 0)
        pl = (float(exit_price) - entry) * qty
        ledger["option_cash"] = float(ledger.get("option_cash") or 0) + (float(exit_price) + reserved) * qty
        ledger["realized_pl"] = float(ledger.get("realized_pl") or 0) + pl
        closed = dict(pos)
        closed["exit_price"] = exit_price
        closed["exit_reason"] = reason
        closed["pl"] = round(pl, 2)
        closed["closed"] = now.isoformat()
        ledger.setdefault("closed_trades", []).append(closed)
        ledger["positions"] = [p for p in ledger.get("positions", []) if p.get("id") != pos.get("id")]
        bucket = _bucket(pos)
        stats = ledger.setdefault("stats", {})
        b = stats.setdefault(bucket, {"wins": 0, "losses": 0})
        if pl > 0:
            b["wins"] += 1
        else:
            b["losses"] += 1
        denom = abs(entry) + reserved
        pct = (pl / denom / qty * 100) if denom and qty else 0
        body = f"Entry: {entry:.2f}\nExit: {float(exit_price):.2f}\nP/L: ${pl:.2f} ({pct:.1f}%)"
        common.ntfy(f"{pos.get('ticker')} paper trade closed: {reason}", body)
        return True
    entry = float(pos.get("entry_price") or 0)
    qty = float(pos.get("quantity") or 1)
    is_option = bool(pos.get("is_option"))
    mult = 100 if is_option else 1
    pl = (exit_price - entry) * qty * mult
    key = common.cash_key(pos.get("action"))
    ledger[key] = float(ledger.get(key) or 0) + exit_price * qty * mult + float(pos.get("reserved") or 0)
    ledger["realized_pl"] = float(ledger.get("realized_pl") or 0) + pl
    closed = dict(pos)
    closed["exit_price"] = exit_price
    closed["exit_reason"] = reason
    closed["pl"] = round(pl + float(pos.get("trimmed_pl") or 0), 2)
    closed["closed"] = now.isoformat()
    ledger.setdefault("closed_trades", []).append(closed)
    ledger["positions"] = [p for p in ledger.get("positions", []) if p.get("id") != pos.get("id")]
    # update stats
    bucket = _bucket(pos)
    stats = ledger.setdefault("stats", {})
    b = stats.setdefault(bucket, {"wins": 0, "losses": 0})
    if pl + float(pos.get("trimmed_pl") or 0) > 0:
        b["wins"] += 1
    else:
        b["losses"] += 1
    if pos.get("action") == "SPREAD":
        max_loss = float(pos.get("max_loss") or 0)
        pct = (pl / (max_loss * qty * 100) * 100) if max_loss and qty else 0
    else:
        pct = (pl / (entry * qty * mult) * 100) if entry and qty else 0
    body = f"Entry: {entry:.2f}\nExit: {exit_price:.2f}\nP/L: ${pl:.2f} ({pct:.1f}%)"
    trimmed = float(pos.get("trimmed_pl") or 0)
    if trimmed:
        body += f"\nEarlier trims: ${trimmed:.2f}\nTotal P/L: ${pl + trimmed:.2f}"
    common.ntfy(f"{pos.get('ticker')} paper trade closed: {reason}", body)
    return True


def _trim_position(ledger, pos, sell_qty, price, now, stop_note=""):
    entry = float(pos.get("entry_price") or 0)
    pl = (price - entry) * sell_qty
    ledger["cash"] = float(ledger.get("cash") or 0) + sell_qty * price
    ledger["realized_pl"] = float(ledger.get("realized_pl") or 0) + pl
    pos["quantity"] = round(pos["quantity"] - sell_qty, 4)
    pos["trimmed_pl"] = round(float(pos.get("trimmed_pl") or 0) + pl, 2)
    ledger.setdefault("trims", []).append({
        "id": pos.get("id"),
        "ticker": pos.get("ticker"),
        "quantity": sell_qty,
        "price": price,
        "pl": round(pl, 2),
        "date": now.isoformat(),
    })
    common.ntfy(
        f"{pos.get('ticker')}: trimmed 10% of the profit",
        f"Sold {sell_qty} shares at {price:.2f} for ${sell_qty * price:.2f} (profit ${pl:.2f}). Kept {pos['quantity']} shares.{stop_note} The next fresh Forensic Analysis decides again.",
    )


def _refresh_triggers_page():
    """Rewrite TRIGGERS.md from the saved files. Never let a page problem stop the bot."""
    try:
        import report
        report.write_triggers_page()
    except Exception as e:
        print(f"write_triggers_page failed: {e}")


def main():
    force = common.is_forced()
    ingest_only = os.environ.get("INGEST_ONLY", "").lower() == "true"
    if not force and not common.market_open() and not ingest_only:
        print("Market closed")
        return

    triggers_data = common.load_yaml("triggers.yml")
    triggers = triggers_data.get("triggers") or []
    ledger = common.load_yaml("ledger.yml")
    if not ledger or "cash" not in ledger:
        ledger = {
            "cash": common.STARTING_CASH,
            "option_cash": common.OPTION_STARTING_CASH,
            "peak_equity": common.STARTING_CASH + common.OPTION_STARTING_CASH,
            "day_start_equity": common.STARTING_CASH + common.OPTION_STARTING_CASH,
            "positions": [],
            "closed_trades": [],
            "realized_pl": 0.0,
            "last_checked": None,
            "sent_slots": {},
            "usage_checked_date": None,
            "usage_alerted_month": None,
            "paused": False,
            "stats": {},
        }

    now = common.now_ny()
    changed = common.ensure_option_cash(ledger)

    # Inbox ingest always
    if _ingest_inbox(triggers, ledger):
        changed = True

    if ingest_only:
        common.save_yaml("triggers.yml", {"triggers": triggers})
        common.save_yaml("ledger.yml", ledger)
        _refresh_triggers_page()
        print("Ingest only complete")
        return

    last_checked = ledger.get("last_checked")

    # Daily equity start
    today = now.date().isoformat()
    if ledger.get("day_start_date") != today:
        # compute current equity roughly
        equity = common.total_cash(ledger)
        for p in ledger.get("positions") or []:
            qty = float(p.get("quantity") or 0)
            entry = float(p.get("entry_price") or 0)
            if p.get("action") == "POSITION":
                px = p.get("last_value")
                if px is None:
                    px = p.get("entry_value")
                    if px is None:
                        px = entry
                equity += (float(px) + float(p.get("reserved") or 0)) * qty
            elif p.get("action") == "SPREAD":
                px = p.get("last_value")
                if px is None:
                    px = entry
                equity += float(px) * 100 * qty + float(p.get("reserved") or 0)
            elif p.get("is_option"):
                px = p.get("last_bid")
                if px is None:
                    px = entry
                equity += float(px) * 100 * qty
            else:
                px = common.last_price(p.get("ticker")) or entry
                equity += px * qty
        ledger["day_start_equity"] = equity
        ledger["day_start_date"] = today
        changed = True

    # Peak tracking
    equity = common.total_cash(ledger)
    for p in ledger.get("positions") or []:
        qty = float(p.get("quantity") or 0)
        entry = float(p.get("entry_price") or 0)
        if p.get("action") == "POSITION":
            px = p.get("last_value")
            if px is None:
                px = p.get("entry_value")
                if px is None:
                    px = entry
            equity += (float(px) + float(p.get("reserved") or 0)) * qty
        elif p.get("action") == "SPREAD":
            px = p.get("last_value")
            if px is None:
                px = entry
            equity += float(px) * 100 * qty + float(p.get("reserved") or 0)
        elif p.get("is_option"):
            px = p.get("last_bid")
            if px is None:
                px = entry
            equity += float(px) * 100 * qty
        else:
            px = common.last_price(p.get("ticker")) or entry
            equity += px * qty
    peak = float(ledger.get("peak_equity") or equity)
    if equity > peak:
        ledger["peak_equity"] = equity
        changed = True
    dd_now = (peak - equity) / peak * 100 if peak and equity < peak else 0.0
    if dd_now > float(ledger.get("max_drawdown_pct") or 0):
        ledger["max_drawdown_pct"] = round(dd_now, 2)
        changed = True

    # Safety: daily loss / drawdown
    day_start = float(ledger.get("day_start_equity") or equity)
    if equity < day_start * (1 - common.DAILY_LOSS_LIMIT):
        if not ledger.get("daily_loss_alerted"):
            common.ntfy("Daily loss limit hit", "New confirms refused for rest of day", priority="high")
            ledger["daily_loss_alerted"] = today
            changed = True
    if equity < peak * (1 - common.MAX_DRAWDOWN):
        if not ledger.get("paused"):
            ledger["paused"] = True
            common.ntfy(
                f"Bot paused: down {common.MAX_DRAWDOWN:.0%} from peak. Open trades still managed. Set paused: false in ledger.yml to resume.",
                f"Equity {equity:.0f} vs peak {peak:.0f}",
                priority="high",
            )
            changed = True

    # Update resolved levels on triggers
    for tr in triggers:
        if tr.get("status") not in ("active", "awaiting_confirm"):
            continue
        hist = common.get_daily_bars(tr["ticker"], period="1y")
        refs = common.compute_refs(hist)
        rsi_now = common.wilder_rsi(hist["Close"].dropna().tolist()) if hist is not None else None
        if rsi_now is not None:
            refs["rsi14"] = round(rsi_now, 1)
        tr["resolved"] = refs
        # resolve stop/target if ref-based (for display; freeze after entry)
        ep = tr.get("exit_plan") or {}
        if not tr.get("frozen"):
            tr["resolved_stop"] = common.resolve_level(ep.get("stop"), refs)
            tr["resolved_target"] = common.resolve_level(ep.get("target"), refs)
        changed = True

    # Earnings: morning-after reminders, daily date refresh
    open_ids = {p.get("id") for p in ledger.get("positions") or []}
    if _earnings_pass(triggers, now, open_ids):
        changed = True

    # Release a swap check once the holding is sold, or its fresh analysis is in and applied
    for tr in triggers:
        if tr.get("status") != "active" or not tr.get("swap_requested"):
            continue
        pos = next((p for p in (ledger.get("positions") or []) if p.get("id") == tr.get("swap_holding_id")), None)
        requested_day = str(tr.get("swap_requested"))[:10]
        finished = pos is None or (
            str(pos.get("recheck_received") or "") >= requested_day and "recheck" not in pos
        )
        if finished:
            tr.pop("swap_requested", None)
            tr.pop("swap_holding_id", None)
            tr.pop("swap_holding_ticker", None)
            if pos is not None:
                tr["swap_done"] = True  # holding kept: a still-no-cash buy is shelved 14 days
            changed = True

    # Check conditions for active triggers
    filled_now = set()
    for tr in triggers:
        if tr.get("status") != "active":
            continue
        expires = tr.get("expires")
        if expires:
            try:
                if now.date() > date.fromisoformat(str(expires)):
                    tr["status"] = "expired"
                    changed = True
                    continue
            except Exception:
                pass
        if common.is_chart_based(tr):
            # SKILL.md section 6: buy only at about two-thirds of estimated value or less; a chart entry is not a value bargain (user 2026-12-18)
            tr["status"] = "cancelled"
            tr["cancel_reason"] = "Chart-based entry, not a value bargain: SKILL.md buys only at about two-thirds of estimated value or less"
            changed = True
            continue
        ticker = tr["ticker"]
        soon = _earnings_soon(tr, now.date())
        if soon:
            # Earnings within 2 weeks: no buying. One notice per earnings date for a trigger
            # that was set earlier and has now come inside the window.
            if tr.get("earnings_soon_noted") != soon.isoformat():
                common.ntfy(f"{ticker}: trigger paused for earnings", _earnings_soon_body(tr, soon))
                tr["earnings_soon_noted"] = soon.isoformat()
                changed = True
            continue
        high, low = common.high_low_since(ticker, last_checked)
        hist = common.get_daily_bars(ticker, period="1y")
        refs = common.compute_refs(hist) or tr.get("resolved") or {}
        closes = hist["Close"].tolist() if hist is not None else []
        rsi = common.wilder_rsi(closes) if closes else None
        vol_ratio = common.volume_ratio(hist) if hist is not None else None
        met = _evaluate_conditions(tr, hist, high, low, refs, rsi, vol_ratio)
        price_note = ""
        if met:
            # Double-check with a second source (Dec 15 2026: one bad FMP low of 48.72 fired OGE's 48.85 buy line;
            # every other source had 49.825 as the day's low). Yahoo gets a little slack for small feed differences.
            y_high, y_low = common.high_low_since(ticker, last_checked, yahoo_only=True)
            if y_high is None or y_low is None:
                price_note = "Price not double-checked (Yahoo had no data)."
            elif not _evaluate_conditions(tr, hist, y_high * (1 + PRICE_CHECK_SLACK), y_low * (1 - PRICE_CHECK_SLACK),
                                          refs, rsi, vol_ratio):
                met = False
                common.ntfy(f"{ticker}: trigger skipped, price not confirmed",
                            f"FMP: high {high}, low {low}. Yahoo: high {y_high}, low {y_low}.\n"
                            f"Only FMP shows the trigger price, so it was probably a bad price. Trigger stays active.")
                high, low = y_high, y_low  # don't remember the bad price in seen_high/seen_low
                changed = True
        retry_after = common._to_date(tr.get("retry_after"))
        if (retry_after and now.date() < retry_after) or tr.get("fa_requested") or tr.get("swap_requested"):
            met = False  # no cash: waiting on a fresh analysis, a swap check, or out the two weeks
        if met and _needs_refresh(tr):
            # Earnings came out after this trigger's report: don't buy on old numbers.
            # The trigger stays active; a fresh report replaces it and buying resumes.
            last = str(tr.get("earnings_last"))
            if tr.get("hold_alerted") != last:
                page = common.OPTION_CALC_PAGE if tr.get("source") == "option" else common.FORENSIC_PAGE
                common.ntfy(
                    f"{ticker}: trigger met, buy on hold",
                    f"Earnings came out {last}, after this trigger's {tr.get('report_date')} report, "
                    f"so the bot won't buy on the old numbers.\nA fresh {_rerun_words(tr)} runs automatically "
                    f"once Webull has the new quarter: if it still says buy, the bot buys when its conditions are met.",
                    priority="high", click_url=page, action_label="Open the report", action_url=page)
                tr["hold_alerted"] = last
                changed = True
        elif met:
            tr["status"] = "awaiting_confirm"
            tr["alerted_at"] = now.isoformat()
            price = common.last_price(ticker) or 0
            body = (
                f"Price: {price:.2f}\n"
                f"Rec: {tr.get('recommendation', '')}\n"
                f"Conditions met. Trying to paper-trade now."
            )
            if tr.get("contract"):
                body += f"\nContract: {_contract_words(tr['contract'])}"
            if price_note:
                body += f"\n{price_note}"
            warn = _earnings_warning(tr, now.date())
            if warn:
                body += f"\n{warn}"
            body += f"\nTrade ID: {tr['id']}"
            common.ntfy(f"{ticker}: trigger met", body, priority="high")
            # Auto paper-buy (no confirm needed). If refused, confirm.place sends the reason;
            # the trigger stays awaiting_confirm so the Confirm workflow can still retry it today.
            if confirm.place(tr, ledger, force):
                filled_now.add(tr.get("id"))
            changed = True
        # Remember highest/lowest price seen, after evaluating, so "touched" only counts earlier checks
        if high is not None:
            tr["seen_high"] = max(high, tr.get("seen_high", high))
        if low is not None:
            tr["seen_low"] = min(low, tr.get("seen_low", low))

    # One alert per day if macro data could not be read (otherwise macro triggers silently never fire)
    if common.MACRO_ERRORS and ledger.get("macro_error_alerted") != today:
        common.ntfy("Macro data unavailable", "\n".join(sorted(set(common.MACRO_ERRORS))), priority="high")
        ledger["macro_error_alerted"] = today
        changed = True

    # One-time heads-up in Nov 2026 (see _cpi_gap_watch)
    if not ledger.get("cpi_gap_watch_alerted") and _cpi_gap_watch(now.date()):
        common.ntfy("TBF path 2: re-examine",
                    "30-year auction tail >= 4bp and junk-bond spread >= 4.25%.\n"
                    "Oct CPI has no y/y number, so the bot can't confirm the CPI part. Re-examine before trading.",
                    priority="high")
        ledger["cpi_gap_watch_alerted"] = today
        changed = True

    # Expire awaiting at end of day
    for tr in triggers:
        if tr.get("status") != "awaiting_confirm":
            continue
        alerted = tr.get("alerted_at")
        if alerted:
            try:
                alert_dt = datetime.fromisoformat(alerted)
                if alert_dt.tzinfo is None:
                    alert_dt = alert_dt.replace(tzinfo=NY)
                if alert_dt.date() == now.date() and now.time() >= dtime(16, 0):
                    tr["status"] = "expired"
                    changed = True
            except Exception:
                pass

    # Manage open positions (exits)
    positions = list(ledger.get("positions") or [])
    for pos in positions:
        ticker = pos.get("ticker")
        if not ticker or pos.get("id") in filled_now:  # bought this run: price range so far predates the buy
            continue
        is_option = bool(pos.get("is_option"))
        # POSITION trades are stored with is_option False but are priced from option quotes too
        if (is_option or pos.get("action") == "POSITION") and not _option_quotes_ready(now, force):
            continue
        entry = float(pos.get("entry_price") or 0)
        exit_reason = None
        exit_price = None
        if pos.get("action") == "POSITION":
            value = common.position_value(ticker, pos.get("expiry"), pos.get("legs"), opening=False)
            if value is None:
                _handle_no_quote(pos, now)
                changed = True
            else:
                _quote_ok(pos)
                pos["last_value"] = value
                ev = pos.get("entry_value")
                if ev is None:
                    ev = entry
                profit = value - float(ev)
                ox = pos.get("option_exits") or {}
                bullish = _bullish(pos)
                stock = None
                if ox.get("target_price") is not None or ox.get("stop_price") is not None:
                    stock = common.last_price(ticker)
                if ox.get("target_pl") is not None and profit >= float(ox["target_pl"]):
                    exit_reason = "target"
                    exit_price = value
                elif stock is not None and ox.get("target_price") is not None and (
                    (bullish and stock >= float(ox["target_price"])) or
                    ((not bullish) and stock <= float(ox["target_price"]))
                ):
                    exit_reason = "target"
                    exit_price = value
                elif ox.get("stop_pl") is not None and profit <= float(ox["stop_pl"]):
                    exit_reason = "stop"
                    exit_price = value
                elif stock is not None and ox.get("stop_price") is not None and (
                    (bullish and stock <= float(ox["stop_price"])) or
                    ((not bullish) and stock >= float(ox["stop_price"]))
                ):
                    exit_reason = "stop"
                    exit_price = value
                elif pos.get("thesis_broken"):
                    exit_reason = "thesis broken"
                    exit_price = value
                else:
                    eb = common._to_date(ox.get("exit_by")) if ox.get("exit_by") else None
                    if eb and now.date() >= eb:
                        exit_reason = "time"
                        exit_price = value
                try:
                    exp = date.fromisoformat(str(pos.get("expiry")))
                    if (exp - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                        exit_reason = "time"
                        exit_price = value
                except Exception:
                    pass
                changed = True
        elif pos.get("action") == "SPREAD":
            value = common.spread_value(ticker, pos.get("expiry"), pos.get("legs"), opening=False)
            if value is None:
                _handle_no_quote(pos, now)
                changed = True
            else:
                _quote_ok(pos)
                pos["last_value"] = value
                ox = pos.get("option_exits")
                if ox:
                    bullish = _bullish(pos)
                    stock = None
                    if ox.get("target_price") is not None or ox.get("stop_price") is not None:
                        stock = common.last_price(ticker)
                    if ox.get("target_premium") is not None and value >= float(ox["target_premium"]):
                        exit_reason = "target"
                        exit_price = value
                    elif stock is not None and ox.get("target_price") is not None and (
                        (bullish and stock >= float(ox["target_price"])) or
                        ((not bullish) and stock <= float(ox["target_price"]))
                    ):
                        exit_reason = "target"
                        exit_price = value
                    elif entry < 0 and ox.get("stop_premium") is not None and value <= float(ox["stop_premium"]):
                        # option-price stop only on a credit (sold) spread; debit spreads exit on stop_price (user, 2026-12-12)
                        exit_reason = "stop"
                        exit_price = value
                    elif stock is not None and ox.get("stop_price") is not None and (
                        (bullish and stock <= float(ox["stop_price"])) or
                        ((not bullish) and stock >= float(ox["stop_price"]))
                    ):
                        exit_reason = "stop"
                        exit_price = value
                    elif pos.get("thesis_broken"):
                        exit_reason = "thesis broken"
                        exit_price = value
                    else:
                        eb = common._to_date(ox.get("exit_by")) if ox.get("exit_by") else None
                        if eb and now.date() >= eb:
                            exit_reason = "time"
                            exit_price = value
                    try:
                        exp = date.fromisoformat(str(pos.get("expiry")))
                        if (exp - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                            exit_reason = "time"
                            exit_price = value
                    except Exception:
                        pass
                else:
                    gain = value - entry
                    max_profit = float(pos.get("max_profit") or 0)
                    max_loss = float(pos.get("max_loss") or 0)
                    if gain >= common.SPREAD_TARGET * max_profit:
                        exit_reason = "target"
                        exit_price = value
                    elif entry < 0 and gain <= -common.SPREAD_STOP * max_loss:
                        # -50% stop only on a credit (sold) spread (user, 2026-12-12)
                        exit_reason = "stop"
                        exit_price = value
                    elif pos.get("thesis_broken"):
                        exit_reason = "thesis broken"
                        exit_price = value
                    try:
                        exp = date.fromisoformat(str(pos.get("expiry")))
                        if (exp - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                            exit_reason = "time"
                            exit_price = value
                    except Exception:
                        pass
                changed = True
        elif is_option:
            q = common.option_quote(ticker, pos.get("expiry"), pos.get("strike"), pos.get("right"))
            bid = q.get("bid") if q else None
            # no quote 2 runs
            if bid is None:
                _handle_no_quote(pos, now)
                changed = True
            else:
                _quote_ok(pos)
                pos["last_bid"] = bid
                ox = pos.get("option_exits")
                if ox:
                    bullish = _bullish(pos)
                    stock = None
                    if ox.get("target_price") is not None or ox.get("stop_price") is not None:
                        stock = common.last_price(ticker)
                    if ox.get("target_premium") is not None and bid >= float(ox["target_premium"]):
                        exit_reason = "target"
                        exit_price = bid
                    elif stock is not None and ox.get("target_price") is not None and (
                        (bullish and stock >= float(ox["target_price"])) or
                        ((not bullish) and stock <= float(ox["target_price"]))
                    ):
                        exit_reason = "target"
                        exit_price = bid
                    elif stock is not None and ox.get("stop_price") is not None and (
                        (bullish and stock <= float(ox["stop_price"])) or
                        ((not bullish) and stock >= float(ox["stop_price"]))
                    ):
                        exit_reason = "stop"
                        exit_price = bid
                    elif pos.get("thesis_broken"):
                        exit_reason = "thesis broken"
                        exit_price = bid
                    else:
                        eb = common._to_date(ox.get("exit_by")) if ox.get("exit_by") else None
                        if eb and now.date() >= eb:
                            exit_reason = "time"
                            exit_price = bid
                    try:
                        exp = date.fromisoformat(str(pos.get("expiry")))
                        if (exp - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                            exit_reason = "time"
                            exit_price = bid
                    except Exception:
                        pass
                else:
                    if bid >= entry * (1 + common.OPTION_TARGET):
                        exit_reason = "target"
                        exit_price = bid
                    elif pos.get("thesis_broken"):
                        exit_reason = "thesis broken"
                        exit_price = bid
                    # time exit
                    try:
                        exp = date.fromisoformat(str(pos.get("expiry")))
                        if (exp - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                            exit_reason = "time"
                            exit_price = bid
                    except Exception:
                        pass
        else:
            # stock
            high, low = common.high_low_since(ticker, last_checked)
            stop = pos.get("stop")
            target = pos.get("target")
            if stop is not None and low is not None and low <= float(stop):
                exit_reason = "stop"
                cur = common.last_price(ticker)
                exit_price = min(float(stop), cur) if cur is not None else float(stop)
            elif target is not None and high is not None and high >= float(target) and pos.get("source") == "forensic":
                if not pos.get("target_reached"):
                    pos["target_reached"] = now.date().isoformat()
                    pos["fa_needed_since"] = now.date().isoformat()
                    changed = True
                    common.ntfy(
                        f"{ticker} hit its target: run a fresh Forensic Analysis",
                        f"{ticker} reached its target of ${float(target):.2f}. It is NOT sold yet. Run a fresh Full analysis on Forensic Analysis. Then the bot follows your playbook: a higher value target means keep holding; otherwise it sells, or trims 10% of the profit if the stock is a franchise. The stop still applies while you wait.",
                        priority="high", click_url=common.FORENSIC_PAGE)
            elif target is not None and high is not None and high >= float(target):
                exit_reason = "target"
                exit_price = float(target)
            if exit_reason is None and pos.get("thesis_broken"):
                exit_reason = "thesis broken"
                exit_price = common.last_price(ticker) or entry
            if exit_reason is None and pos.get("recheck") and "target_reached" not in pos:
                # fresh analysis on a held stock not at its target (user, 2026-11-11)
                rc = pos["recheck"]
                cur = common.last_price(ticker)
                if cur is not None:
                    if rc.get("target") is None:
                        pos.pop("recheck", None)
                        common.ntfy(f"{ticker}: fresh analysis, no change",
                                    "The fresh Forensic Analysis has no target, so the target and stop stay as they were.")
                    elif rc.get("target_is_value") and float(rc["target"]) > cur:
                        # hold only while estimated value is above the price; a chart target doesn't count (SKILL.md exit trigger 1, user 2026-12-18)
                        old_t = pos.get("target")
                        pos["target"] = float(rc["target"])
                        old_s = float(pos["stop"]) if pos.get("stop") is not None else None
                        new_s = float(rc["stop"]) if rc.get("stop") is not None else None
                        if new_s is not None and new_s < cur and (old_s is None or new_s > old_s):
                            pos["stop"] = new_s
                            stop_note = f"Stop raised to ${new_s:.2f}" + (f" (was ${old_s:.2f})." if old_s is not None else ".")
                        else:
                            stop_note = f"The stop stays at ${old_s:.2f}." if old_s is not None else ""
                        was = f" (was ${float(old_t):.2f})" if old_t is not None else ""
                        pos.pop("recheck", None)
                        common.ntfy(f"{ticker}: adjusted to the fresh analysis",
                                    f"Value is still above the price (${cur:.2f}). Target: ${float(rc['target']):.2f}{was}. {stop_note}".strip())
                    elif rc.get("franchise"):
                        entry_px = float(pos.get("entry_price") or 0)
                        qty = float(pos.get("quantity") or 0)
                        profit = (cur - entry_px) * qty
                        sell_qty = math.floor(0.10 * profit / cur * 10000) / 10000 if profit > 0 else 0
                        pos["target_reached"] = now.date().isoformat()  # quiet hold after the trim, as at a target
                        if sell_qty > 0:
                            _trim_position(ledger, pos, sell_qty, cur, now)
                        else:
                            common.ntfy(f"{ticker}: nothing to trim",
                                        f"The fresh Forensic Analysis no longer puts estimated value clearly above the price, but the stock is a franchise and there is no profit at ${cur:.2f}, so nothing was sold. Still holding.")
                        pos.pop("recheck", None)
                    else:
                        exit_reason = "value reached (fresh analysis)"
                        exit_price = cur
                    changed = True
            if exit_reason is None and pos.get("recheck"):
                rc = pos["recheck"]
                cur = common.last_price(ticker)
                if cur is not None:
                    if rc.get("target") is not None and rc.get("target_is_value") and float(rc["target"]) > cur:
                        pos["target"] = float(rc["target"])
                        pos.pop("target_reached", None)
                        pos.pop("recheck", None)
                        stop_note = _raise_stop(pos, cur, rc)
                        common.ntfy(
                            f"{ticker}: keep holding",
                            f"The fresh Forensic Analysis puts value above the price (${cur:.2f}). New target: ${float(rc['target']):.2f}.{stop_note}")
                    elif rc.get("franchise"):
                        entry_px = float(pos.get("entry_price") or 0)
                        qty = float(pos.get("quantity") or 0)
                        profit = (cur - entry_px) * qty
                        sell_qty = math.floor(0.10 * profit / cur * 10000) / 10000 if profit > 0 else 0
                        stop_note = _raise_stop(pos, cur, rc)
                        if sell_qty > 0:
                            _trim_position(ledger, pos, sell_qty, cur, now, stop_note)
                        else:
                            common.ntfy(
                                f"{ticker}: nothing to trim",
                                f"The fresh Forensic Analysis says franchise, but there is no profit at ${cur:.2f}, so nothing was sold. Still holding.{stop_note}")
                        pos.pop("recheck", None)
                    else:
                        exit_reason = "value reached (fresh analysis)"
                        exit_price = cur
                    changed = True
            # max hold
            opened = pos.get("opened")
            max_hold = int(pos.get("max_hold_days") or 30)
            if opened and exit_reason is None:
                try:
                    opend = datetime.fromisoformat(opened).date()
                    if _review_due(pos, now.date()):
                        pos["review_sent"] = now.date().isoformat()
                        changed = True
                        common.ntfy(f"{ticker}: review this trade",
                                    f"Held {(now.date() - opend).days} days. If nothing has improved and no catalyst is in sight, "
                                    f"re-check the value or trim. It sells automatically on day {max_hold} if it still hasn't worked.")
                    if (now.date() - opend).days >= max_hold:
                        exit_reason = "time"
                        exit_price = common.last_price(ticker) or entry
                except Exception:
                    pass
        if exit_reason and exit_price is not None:
            _close_position(ledger, pos, exit_price, exit_reason, now)
            changed = True

    # Reports: first run at or after slot time, before 16:45
    slots = [
        ("morning", dtime(9, 30)),
        ("midday", dtime(12, 30)),
        ("end of day", dtime(15, 55)),
    ]
    sent = ledger.setdefault("sent_slots", {})
    for name, start in slots:
        key = f"{today}:{name}"
        if now.time() >= start and now.time() <= dtime(16, 45) and sent.get(key) is not True:
            try:
                import report
                report.send_report(name)
            except Exception as e:
                print(f"report send failed: {e}")
            sent[key] = True
            changed = True

    if changed:
        try:
            import report
            report.write_pages()
        except Exception as e:
            print(f"write_pages failed: {e}")

    ledger["last_checked"] = now.isoformat()
    _write_due(_earnings_due(triggers, {p.get("id") for p in ledger.get("positions") or []}, now.date()))
    import fa_needed
    fa_needed.write_page(triggers, ledger, now)
    common.save_yaml("triggers.yml", {"triggers": triggers})
    common.save_yaml("ledger.yml", ledger)
    _refresh_triggers_page()
    print("Check complete")


if __name__ == "__main__":
    main()
