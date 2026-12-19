import os
import sys
import math
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo

import common

NY = common.NY


def _bucket(tr):
    source = tr.get("source", "forensic")
    action = tr.get("action")
    if action == "POSITION":
        return f"{source}-position"
    if action == "SPREAD":
        return f"{source}-spread"
    is_opt = str(action or "").startswith("BUY_")
    return f"{source}-{'option' if is_opt else 'stock'}"


def _compute_equity(ledger, account=None):
    """Whole paper account, or only "cash" (stocks) / "option_cash" (options) and its positions."""
    equity = common.total_cash(ledger) if account is None else float(ledger.get(account) or 0)
    for p in ledger.get("positions") or []:
        if account is not None and common.cash_key(p.get("action")) != account:
            continue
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
    return equity


def _bought_option_value(ledger):
    """Current value of open bought calls/puts and debit spreads (entry price above zero). Sold options don't count."""
    total = 0.0
    for p in ledger.get("positions") or []:
        qty = float(p.get("quantity") or 0)
        entry = float(p.get("entry_price") or 0)
        if p.get("action") == "SPREAD":
            if entry > 0:
                px = p.get("last_value")
                total += float(entry if px is None else px) * 100 * qty
        elif p.get("is_option"):
            px = p.get("last_bid")
            total += float(entry if px is None else px) * 100 * qty
    return total


def _kelly_size(tr, ledger, entry, stop, target, max_profit=None, max_loss=None):
    """Return (shares_or_contracts, risk_fraction, p, b, refused_reason) or None if refuse."""
    bucket = _bucket(tr)
    stats = ledger.get("stats") or {}
    bkt = stats.get(bucket) or {"wins": 0, "losses": 0}
    live_trades = bkt["wins"] + bkt["losses"]
    bt = tr.get("backtest") or {"wins": 0, "losses": 0}
    alpha = common.PRIOR_ALPHA + bkt["wins"] + common.BACKTEST_WEIGHT * bt["wins"]
    beta = common.PRIOR_BETA + bkt["losses"] + common.BACKTEST_WEIGHT * bt["losses"]
    p = alpha / (alpha + beta) if (alpha + beta) > 0 else 0.5
    action = tr.get("action")
    is_spread = action == "SPREAD"
    is_option = action != "BUY"
    if is_spread:
        b = (common.SPREAD_TARGET * max_profit) / (common.SPREAD_STOP * max_loss)
    elif is_option:
        b = 1.0  # 0.20 / 0.20
    else:
        if stop is None or target is None:
            return None, 0, p, 0, "no stop or target set"
        if entry <= stop:
            return None, 0, p, 0, f"price ${entry:.2f} is already at or below the ${stop:.2f} stop"
        b = (target - entry) / (entry - stop)
    k = p - (1 - p) / b if b > 0 else -1
    risk_fraction = common.KELLY_FRACTION * k
    risk_fraction = min(risk_fraction, common.MAX_RISK_PER_TRADE)
    if live_trades < common.WARMUP_TRADES:
        risk_fraction = max(risk_fraction, common.WARMUP_RISK)
    elif k <= 0:
        return None, risk_fraction, p, b, f"odds not good enough (p={p:.2f}, b={b:.2f})"
    risk_fraction *= common.streak_factor(ledger)
    equity = _compute_equity(ledger, common.cash_key(action))
    dollars_at_risk = risk_fraction * equity
    cash = float(ledger.get(common.cash_key(action)) or 0)
    if is_spread:
        # Options account: always 1 spread when option cash covers it, as Option Calc assumes (user, 2026-11-16)
        if cash < max_loss * 100:
            return None, risk_fraction, p, b, f"one spread risks ${max_loss*100:.0f}, more than the ${cash:.0f} option cash"
        return 1, risk_fraction, p, b, None
    if is_option:
        # need premium
        c = tr.get("contract") or {}
        q = common.option_quote(tr["ticker"], c.get("expiry"), c.get("strike"), c.get("right"))
        if not q:
            return None, risk_fraction, p, b, "no option quote"
        premium = q.get("ask") or q.get("last") or 0
        if premium <= 0:
            return None, risk_fraction, p, b, "bad premium"
        # Options account: always 1 contract when option cash covers it, as Option Calc assumes (user, 2026-11-16)
        if cash < premium * 100:
            return None, risk_fraction, p, b, f"one contract costs ${premium*100:.0f}, more than the ${cash:.0f} option cash"
        return 1, risk_fraction, p, b, None
    else:
        if entry <= stop:
            return None, risk_fraction, p, b, f"price ${entry:.2f} is already at or below the ${stop:.2f} stop"
        shares = dollars_at_risk / (entry - stop)
        max_by_pos = (common.MAX_POSITION_STOCK * equity) / entry
        max_by_cash = cash / entry
        full = min(shares, max_by_pos)
        min_dollars = full * entry / 3
        if cash < min_dollars:
            return None, risk_fraction, p, b, f"no cash: ${cash:.2f} is less than a third of a normal buy (${min_dollars:.0f})"
        shares = min(full, max_by_cash)
        shares = math.floor(shares * 10000) / 10000  # round down to 4 decimals
        if shares <= 0:
            return None, risk_fraction, p, b, "zero shares"
        return shares, risk_fraction, p, b, None


def main():
    trade_id = sys.argv[1] if len(sys.argv) > 1 else "latest"
    triggers_data = common.load_yaml("triggers.yml")
    triggers = triggers_data.get("triggers") or []
    ledger = common.load_yaml("ledger.yml")
    if not ledger:
        ledger = {"cash": common.STARTING_CASH, "positions": [], "closed_trades": [], "realized_pl": 0.0, "stats": {}, "paused": False}
    common.ensure_option_cash(ledger)

    pending = [t for t in triggers if t.get("status") == "awaiting_confirm"]
    if not pending:
        common.ntfy("Confirm refused", "None pending")
        print("None pending")
        return

    if trade_id == "latest":
        tr = max(pending, key=lambda t: t.get("alerted_at") or "")
    else:
        tr = next((t for t in pending if t.get("id") == trade_id), None)
    if not tr:
        common.ntfy("Confirm refused", f"ID {trade_id} not found")
        print("ID not found")
        return

    if place(tr, ledger, common.is_forced()):
        common.save_yaml("triggers.yml", {"triggers": triggers})
        common.save_yaml("ledger.yml", ledger)
        print("Filled")
    elif tr.get("status") == "active":  # put on hold by _delay_if_weaker: keep that
        common.save_yaml("triggers.yml", {"triggers": triggers})


def _delay_if_weaker(tr, ledger, fill, target, stop=None, no_cash=False):
    """Forensic stock buy that was refused because there is no cash.
    Compare it with the weakest stock already held (lowest upside, target / price - 1).
    Upside per $1 of downside is (target - price) / (price - stop), or 0 if there is no stop.
    Clearly better means higher upside and higher upside per $1 of downside.
    If it is clearly better, and a swap check is not already done, hold the buy and ask for a
    fresh Forensic Analysis of that weakest holding (the daily re-run task queues it). That
    holding is sold only if the report says sell. If it is kept, or the swap check is already
    done and there is still no cash, shelve this buy for RETRY_DAYS.
    If it is not clearly better: hold the buy and ask for a fresh Forensic Analysis of this
    stock first. On that fresh report (fresh_fa), still not clearly better -> shelve RETRY_DAYS.
    Returns True if it handled the trigger."""
    if tr.get("action", "BUY") != "BUY" or tr.get("source", "forensic") != "forensic" or not target:
        return False
    if not no_cash:
        return False
    held = []
    for p in ledger.get("positions") or []:
        if p.get("target") and p.get("action", "BUY") == "BUY":
            px = common.last_price(p.get("ticker")) or float(p.get("entry_price") or 0)
            if px > 0:
                pos_stop = p.get("stop")
                if pos_stop is None or px <= float(pos_stop):
                    ratio = 0.0
                else:
                    ratio = (float(p["target"]) - px) / (px - float(pos_stop))
                held.append((float(p["target"]) / px - 1, ratio, p.get("ticker"), p.get("id")))
    if not held:
        return False
    w_upside, w_ratio, w_ticker, w_id = min(held)
    upside = target / fill - 1
    if stop is None or fill <= stop:
        new_ratio = 0.0
    else:
        new_ratio = (target - fill) / (fill - stop)
    if upside > w_upside and new_ratio > w_ratio and not tr.get("swap_done"):
        tr["status"] = "active"
        tr["swap_requested"] = common.now_ny().isoformat()
        tr["swap_holding_id"] = w_id
        tr["swap_holding_ticker"] = w_ticker
        common.ntfy(
            f"{tr['ticker']}: no cash, checking {w_ticker} first",
            f"{tr['ticker']} {upside:.0%} upside, {new_ratio:.2f} upside per $1 of downside. "
            f"{w_ticker} {w_upside:.0%} upside, {w_ratio:.2f} upside per $1 of downside.\n"
            f"A fresh Forensic Analysis of {w_ticker} runs at the next daily re-run (every day at about 12:47 PM). "
            f"{w_ticker} is sold only if that report says sell. If it is kept, {tr['ticker']} is shelved {common.RETRY_DAYS} days.",
        )
        return True
    if tr.pop("swap_done", None):
        tr["status"] = "active"
        retry = common.now_ny().date() + timedelta(days=common.RETRY_DAYS)
        tr["retry_after"] = retry.isoformat()
        common.ntfy(
            f"{tr['ticker']}: still no cash after the {w_ticker} check, trying again {retry.isoformat()}",
            f"The {w_ticker} check is done and there is still no cash for {tr['ticker']}. "
            f"The bot waits {common.RETRY_DAYS} days, then tries again.",
        )
        return True
    tr["status"] = "active"
    why = (
        f"Not clearly better than the weakest holding ({w_ticker}): needs higher upside AND higher upside per $1 of downside. "
        f"New {upside:.0%} / {new_ratio:.2f}, {w_ticker} {w_upside:.0%} / {w_ratio:.2f}. Nothing is sold to make room."
    )
    if not tr.pop("fresh_fa", None):
        tr["fa_requested"] = common.now_ny().isoformat()
        common.ntfy(
            f"{tr['ticker']}: no cash, fresh analysis first",
            f"{why}\nA fresh Forensic Analysis runs at the next daily re-run (every day at about 12:47 PM). "
            f"No buy until it is back. If it still comes out weaker, the trigger is shelved {common.RETRY_DAYS} days.",
        )
        return True
    retry = common.now_ny().date() + timedelta(days=common.RETRY_DAYS)
    tr["retry_after"] = retry.isoformat()
    common.ntfy(
        f"{tr['ticker']}: still weaker, trying again {retry.isoformat()}",
        f"The fresh Forensic Analysis confirms it. {why}\nThe bot waits {common.RETRY_DAYS} days, then buys if the "
        f"conditions are met and there is cash (or asks for another fresh analysis if it is still weaker).",
    )
    return True


def _theme_limit(tr, ledger, ticker, qty, fill, stop, risk_frac):
    """SKILL.md section 7 (2026-12-19a): stocks whose prices move closely together are one idea, so their
    combined dollars at risk stay within the one-idea limit, here this buy's own risk budget (risk_frac of the
    stock account). Dollars at risk = shares x (price - stop). Only new stock buys are limited; nothing is sold.
    Returns the shares to buy (maybe fewer), or 0 if not bought."""
    today = common.now_ny().date()
    new_ret = common.daily_returns(ticker)
    used = 0.0
    members = []
    for p in ledger.get("positions") or []:
        if p.get("is_option") or p.get("action", "BUY") != "BUY":
            continue
        other = p.get("ticker")
        c = common.correlation(new_ret, common.daily_returns(other))
        if c is None:
            tr["status"] = "active"
            tr["retry_after"] = (today + timedelta(days=1)).isoformat()
            common.ntfy(f"{ticker} can not verify theme",
                        f"Not enough shared price history for {ticker} and {other} to tell whether they move together. "
                        f"Not bought; the bot tries again on the next trading day.\nTrade ID: {tr.get('id')}")
            return 0
        if c >= common.THEME_CORRELATION:
            px = common.last_price(other) or float(p.get("entry_price") or 0)
            pos_stop = p.get("stop")
            risk = float(p.get("quantity") or 0) * (px - float(pos_stop) if pos_stop is not None else px)
            used += max(0.0, risk)
            members.append(f"{other} ({c:.2f})")
    if not members:
        return qty
    allowed = risk_frac * _compute_equity(ledger, "cash")
    room = allowed - used
    shares = math.floor(room / (fill - stop) * 10000) / 10000 if room > 0 else 0
    if shares >= qty:
        return qty
    names = ", ".join(members)
    if shares < qty / 3:
        retry = today + timedelta(days=common.RETRY_DAYS)
        tr["status"] = "active"
        tr["retry_after"] = retry.isoformat()
        common.ntfy(f"{ticker}: theme limit, trying again {retry.isoformat()}",
                    f"{ticker} moves with {names} (correlation of daily moves, past year). SKILL.md counts them as one idea: "
                    f"they already have ${used:.0f} at risk (price down to the stop) of the ${allowed:.0f} one-idea limit. "
                    f"Not bought; nothing is sold.\nTrade ID: {tr.get('id')}")
        return 0
    common.ntfy(f"{ticker}: smaller buy, theme limit",
                f"{ticker} moves with {names}. SKILL.md counts them as one idea, so the buy is {shares:g} shares "
                f"instead of {qty:g} to keep their combined risk within ${allowed:.0f}.\nTrade ID: {tr.get('id')}")
    return shares


def place(tr, ledger, force=False):
    """Paper-buy one triggered trade in memory (caller saves files). Returns True if filled.
    Used by the manual Confirm workflow and automatically by check.py when a trigger is met."""
    now = common.now_ny()
    if not force and (not common.market_open() or now.time() > dtime(15, 55)):
        common.ntfy("Confirm refused", "Market closed or after 15:55")
        print("Market closed or after cutoff")
        return False

    if ledger.get("paused"):
        common.ntfy("Confirm refused", "Bot is paused")
        return False

    # daily loss
    equity = _compute_equity(ledger)
    day_start = float(ledger.get("day_start_equity") or equity)
    if equity < day_start * (1 - common.DAILY_LOSS_LIMIT):
        common.ntfy("Confirm refused", "Daily loss limit reached")
        return False

    if common.MAX_OPEN_POSITIONS is not None and len(ledger.get("positions") or []) >= common.MAX_OPEN_POSITIONS:
        common.ntfy("Confirm refused", f"Max open positions {common.MAX_OPEN_POSITIONS}")
        return False

    ticker = tr["ticker"]
    # Playbook: correlated bets are one bet (e.g. TBF path 1 and path 2), so one position per ticker
    if any(p.get("ticker") == ticker for p in ledger.get("positions") or []):
        common.ntfy("Confirm refused", f"Already holding {ticker}")
        return False
    price = common.last_price(ticker)
    if price is None:
        common.ntfy("Confirm refused", f"No price for {ticker}")
        return False

    action = tr.get("action", "BUY")
    is_position = action == "POSITION"
    is_spread = action == "SPREAD"
    is_single = action in ("BUY_CALL", "BUY_PUT")
    # Spreads stay "is_option" so close/equity math is unchanged. POSITION is not.
    is_option = is_single or is_spread
    contract = tr.get("contract")

    # No real market in an option leg: don't open (2026-12-14: SMP put was sold at a $0 bid)
    if is_option or is_position:
        c = contract or {}
        for leg in c.get("legs") or [c]:
            if str(leg.get("right") or "").lower() == "stock":
                continue
            q = common.option_quote(ticker, c.get("expiry"), leg.get("strike"), leg.get("right"))
            why = common.no_market_reason(q) if q else None
            if why:
                common.ntfy(
                    f"Skipped {ticker}: no real market in the ${float(leg.get('strike')):g} {leg.get('right')}",
                    f"{why}. Not traded.\nTrade ID: {tr.get('id')}",
                )
                return False

    # Fill price
    max_profit = None
    max_loss = None
    reserved_per = 0.0
    if is_position:
        c = contract or {}
        legs = c.get("legs") or []
        fill = common.position_value(ticker, c.get("expiry"), legs, opening=True)
        if fill is None:
            common.ntfy("Confirm refused", "No position quote")
            return False
        strategy = tr.get("strategy")
        if strategy in ("cash_secured_put", "short_call"):
            opt = next(leg for leg in legs if str(leg.get("right") or "").lower() != "stock")
            q = common.option_quote(ticker, c.get("expiry"), opt.get("strike"), opt.get("right"))
            if not q:
                common.ntfy("Confirm refused", "No position quote")
                return False
            side = str(opt.get("side") or "").lower()
            premium = q["ask"] if side == "buy" else q["bid"]
            reserved_per = common.naked_margin(opt.get("right"), price, opt.get("strike"), premium) * 100
        else:
            reserved_per = 0.0
    elif is_spread:
        c = contract or {}
        fill = common.spread_value(ticker, c.get("expiry"), c.get("legs"), opening=True)
        if fill is None:
            common.ntfy("Confirm refused", "No spread quote")
            return False
        _width, max_profit, max_loss = common.spread_numbers(c.get("legs"), fill)
        if max_profit <= 0 or max_loss <= 0:
            common.ntfy("Confirm refused", "Spread quotes make no sense")
            return False
    elif is_single:
        q = common.option_quote(ticker, contract.get("expiry"), contract.get("strike"), contract.get("right"))
        if not q:
            common.ntfy("Confirm refused", "No option quote")
            return False
        fill = q.get("ask") or q.get("last") or 0
    else:
        fill = price * 1.0005  # slight slippage

    # Resolve stop/target for stocks (freeze them)
    hist = common.get_daily_bars(ticker, period="1y")
    refs = common.compute_refs(hist) or {}
    ep = tr.get("exit_plan") or {}
    if is_option or is_position:
        stop = None
        target = None
        if contract:
            try:
                exp_d = date.fromisoformat(str(contract.get("expiry")))
                if (exp_d - now.date()).days <= common.OPTION_TIME_EXIT_DAYS:
                    common.ntfy("Confirm refused", "expiry is too soon")
                    return False
            except Exception:
                common.ntfy("Confirm refused", "bad contract expiry")
                return False
    else:
        stop = common.resolve_level(ep.get("stop"), refs, fill)
        target = common.resolve_level(ep.get("target"), refs, fill)
        if stop is None or target is None:
            common.ntfy("Confirm refused", "Could not resolve stop/target")
            return False

    risk_frac = 0.0
    p = 0.0
    if is_position:
        denom = abs(fill) + reserved_per
        if denom <= 0:
            common.ntfy(f"Skipped {ticker}: one position costs $0, too big for the account", "position cap")
            return False
        qty = math.floor(common.MAX_POSITION_COMBO * common.streak_factor(ledger) * equity / denom)
        if qty < 1:
            common.ntfy(
                f"Skipped {ticker}: one position costs ${denom:.0f}, too big for the account",
                "position cap",
            )
            return False
    else:
        qty, risk_frac, p, b, refuse = _kelly_size(tr, ledger, fill, stop, target, max_profit, max_loss)
        if refuse:
            if _delay_if_weaker(tr, ledger, fill, target, stop, refuse.startswith("no cash")):
                return False
            common.ntfy(f"Skipped {ticker}: {refuse}", f"Not bought.\nTrade ID: {tr.get('id')}")
            return False
        if action == "BUY":
            qty = _theme_limit(tr, ledger, ticker, qty, fill, stop, risk_frac)
            if not qty:
                return False

    if is_single or (is_spread and fill > 0):
        # Bought options + debit spreads together: at most 15% of the whole paper account (McMillan; user, 2026-12-12).
        # Uses today's values, so after gains no new option buys until it is back under the limit.
        new_cost = fill * 100 * qty
        held = _bought_option_value(ledger)
        limit = common.MAX_OPTION_BUYING * equity
        if held + new_cost > limit:
            common.ntfy(
                f"Skipped {ticker}: option buying limit",
                f"Bought options would be ${held + new_cost:.0f}, over {common.MAX_OPTION_BUYING:.0%} "
                f"of the ${equity:.0f} account (${limit:.0f}).\nNot bought.\nTrade ID: {tr.get('id')}",
            )
            return False

    # Cash check already in sizing
    if is_spread:
        cost = max_loss * 100 * qty
        reserved = (max_loss - fill) * 100 * qty
    elif is_position:
        cost = (fill + reserved_per) * qty
        reserved = reserved_per  # per unit; equity and close multiply by quantity
    else:
        cost = fill * qty * (100 if is_single else 1)
        reserved = 0
    key = common.cash_key(action)
    if float(ledger.get(key) or 0) < cost:
        common.ntfy("Confirm refused", f"Not enough {'option ' if key == 'option_cash' else ''}cash (need ${cost:.0f})")
        return False

    ledger[key] = float(ledger.get(key) or 0) - cost

    pos = {
        "id": tr.get("id"),
        "ticker": ticker,
        "action": action,
        "entry_price": round(fill, 4),
        "quantity": qty,
        "stop": stop,
        "target": target,
        "max_hold_days": int(ep.get("max_hold_days") or 30),
        "review_days": int(ep["review_days"]) if ep.get("review_days") else None,
        "is_option": is_option,
        "reserved": reserved,
        "opened": common.now_ny().isoformat(),
        "source": tr.get("source"),
    }
    if is_position:
        pos["entry_value"] = fill
        pos["strategy"] = tr.get("strategy")
        pos["bullish"] = bool(tr.get("bullish"))
        pos["legs"] = (contract or {}).get("legs")
        pos["expiry"] = (contract or {}).get("expiry")
        pos["is_option"] = False
        pos["stop"] = None
        pos["target"] = None
    elif is_spread:
        pos["expiry"] = contract.get("expiry")
        pos["legs"] = contract.get("legs")
        pos["max_profit"] = max_profit
        pos["max_loss"] = max_loss
        pos["stop"] = None
        pos["target"] = None
    elif contract:
        pos["strike"] = contract.get("strike")
        pos["right"] = contract.get("right")
        pos["expiry"] = contract.get("expiry")
    if tr.get("option_exits") and (is_single or is_spread or is_position):
        pos["option_exits"] = dict(tr["option_exits"])
    # freeze
    tr["frozen"] = True
    tr["status"] = "filled"

    if is_spread:
        kind = "Credit" if fill < 0 else "Debit"
        common.ntfy(
            f"{ticker} paper trade placed",
            f"{kind}\nNet: {fill:.2f} per share\nQty: {qty}\n"
            f"Max loss: ${max_loss * 100 * qty:.2f}\nMax profit: ${max_profit * 100 * qty:.2f}",
        )
    elif is_position:
        common.ntfy(
            f"{ticker} paper trade placed",
            f"{tr.get('strategy')}\nValue: {fill:.2f}\nQty: {qty}\nReserved per unit: {reserved_per:.2f}",
        )
    else:
        common.ntfy(
            f"{ticker} paper trade placed",
            f"Fill: {fill:.2f}\nQty: {qty}\nStop: {stop}\nTarget: {target}\nRisk: {risk_frac*100:.1f}% (win chance {p*100:.0f}%)",
        )

    streak = common.losing_streak(ledger.get("closed_trades"))
    if streak >= common.LOSING_STREAK_HALVE:
        common.ntfy(f"{ticker}: half size", f"{streak} losing trades in a row, so this trade was sized at half until a winner.")
    ledger.setdefault("positions", []).append(pos)
    return True


if __name__ == "__main__":
    main()
