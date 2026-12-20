"""
Paper trading for NG Mini options.

Turns the confirmed trend into a suggested options structure and tracks
simulated positions against live quotes. Nothing here places broker orders.

    NEUTRAL  -> Short straddle (sell ATM CE + PE) with OTM hedges that are
                bought only when futures cross a trigger level.
    BULLISH  -> Bull call spread (buy ATM CE, sell OTM CE).
    BEARISH  -> Bear put spread (buy ATM PE, sell OTM PE).
"""

import json
import os
import threading
import uuid
from datetime import datetime

from src.config import TIMEZONE
from src.instrument_config import get_instrument_config, get_hedge_distance
from src.utils import construct_symbol

SYMBOL = "NATGASMINI"

# Fraction of the straddle premium that futures must move from ATM before the
# OTM hedge on that side is bought (1.0 = at breakeven).
DEFAULT_HEDGE_TRIGGER_FRACTION = 0.5

STRATEGY_LABELS = {
    "SHORT_STRADDLE_TRIGGER_HEDGE": "Short Straddle + Trigger OTM Hedges",
    "BULL_CALL_SPREAD": "Bull Call Spread",
    "BEAR_PUT_SPREAD": "Bear Put Spread",
}

_persistent_dir = os.environ.get("TRADING_DB_DIR") or ("/data" if os.path.isdir("/data") else None)
STORE_PATH = os.environ.get("PAPER_TRADES_FILE") or (
    os.path.join(_persistent_dir, "paper_trades.json") if _persistent_dir else "paper_trades.json"
)

_lock = threading.RLock()


def _now():
    return datetime.now(TIMEZONE).isoformat(timespec="seconds")


def _round_strike(value, interval):
    return int(round(value / interval) * interval)


def _opt(expiry, strike, opt_type):
    return construct_symbol(SYMBOL, "OPT", expiry, strike, opt_type)


# ---------------------------------------------------------------------------
# Suggestion
# ---------------------------------------------------------------------------

def plan_trade(trend, fut_ltp, atm, expiry):
    """Return the legs (without prices) for the trend. Pure function."""
    cfg = get_instrument_config(SYMBOL)
    interval = cfg["strike_interval"]
    width = get_hedge_distance(SYMBOL, fut_ltp or atm)

    if trend == "BULLISH":
        far = atm + width
        return {
            "strategy": "BULL_CALL_SPREAD",
            "legs": [
                {"side": "BUY", "opt_type": "CE", "strike": atm, "symbol": _opt(expiry, atm, "CE"), "role": "CORE"},
                {"side": "SELL", "opt_type": "CE", "strike": far, "symbol": _opt(expiry, far, "CE"), "role": "CORE"},
            ],
            "width": width,
        }
    if trend == "BEARISH":
        far = atm - width
        return {
            "strategy": "BEAR_PUT_SPREAD",
            "legs": [
                {"side": "BUY", "opt_type": "PE", "strike": atm, "symbol": _opt(expiry, atm, "PE"), "role": "CORE"},
                {"side": "SELL", "opt_type": "PE", "strike": far, "symbol": _opt(expiry, far, "PE"), "role": "CORE"},
            ],
            "width": width,
        }
    return {
        "strategy": "SHORT_STRADDLE_TRIGGER_HEDGE",
        "legs": [
            {"side": "SELL", "opt_type": "CE", "strike": atm, "symbol": _opt(expiry, atm, "CE"), "role": "CORE"},
            {"side": "SELL", "opt_type": "PE", "strike": atm, "symbol": _opt(expiry, atm, "PE"), "role": "CORE"},
        ],
        "width": width,
        "interval": interval,
    }


def _straddle_hedges(atm, premium, expiry, interval, trigger_fraction):
    """OTM hedge strikes at ATM ± premium; triggers at ATM ± premium × fraction."""
    dist = max(interval, _round_strike(premium, interval))
    move = premium * trigger_fraction
    up_strike, down_strike = atm + dist, atm - dist
    return [
        {"direction": "UP", "trigger_price": round(atm + move, 2), "side": "BUY", "opt_type": "CE",
         "strike": up_strike, "symbol": _opt(expiry, up_strike, "CE"), "triggered": False},
        {"direction": "DOWN", "trigger_price": round(atm - move, 2), "side": "BUY", "opt_type": "PE",
         "strike": down_strike, "symbol": _opt(expiry, down_strike, "PE"), "triggered": False},
    ]


def build_suggestion(trend, fut_ltp, atm, expiry, quote_fn, lots=1,
                     trigger_fraction=DEFAULT_HEDGE_TRIGGER_FRACTION):
    """Price the planned legs and compute the risk profile.

    quote_fn(list_of_symbols) -> {symbol: price}
    """
    cfg = get_instrument_config(SYMBOL)
    lot_size = cfg["lot_size"]
    plan = plan_trade(trend, fut_ltp, atm, expiry)
    symbols = [leg["symbol"] for leg in plan["legs"]]

    hedges = []
    if plan["strategy"] == "SHORT_STRADDLE_TRIGGER_HEDGE":
        prices = quote_fn(symbols)
        premium = sum(prices.get(s, 0.0) for s in symbols)
        hedges = _straddle_hedges(atm, premium, expiry, cfg["strike_interval"], trigger_fraction)
        hedge_prices = quote_fn([h["symbol"] for h in hedges])
        for h in hedges:
            h["ltp"] = hedge_prices.get(h["symbol"], 0.0)
        prices.update(hedge_prices)
    else:
        prices = quote_fn(symbols)

    legs = []
    for leg in plan["legs"]:
        legs.append({**leg, "ltp": prices.get(leg["symbol"], 0.0), "lots": lots})

    qty = lots * lot_size
    missing = [l["symbol"] for l in legs if not l["ltp"]]
    metrics = {}
    if plan["strategy"] == "SHORT_STRADDLE_TRIGGER_HEDGE":
        premium = sum(l["ltp"] for l in legs)
        metrics = {
            "net_credit": round(premium * qty, 2),
            "premium_points": round(premium, 2),
            "upper_breakeven": round(atm + premium, 2),
            "lower_breakeven": round(atm - premium, 2),
            "max_profit": round(premium * qty, 2),
            "max_loss": "Unlimited until a hedge triggers",
        }
    else:
        buy = next(l for l in legs if l["side"] == "BUY")
        sell = next(l for l in legs if l["side"] == "SELL")
        debit = buy["ltp"] - sell["ltp"]
        width = plan["width"]
        breakeven = atm + debit if plan["strategy"] == "BULL_CALL_SPREAD" else atm - debit
        metrics = {
            "net_debit": round(debit * qty, 2),
            "debit_points": round(debit, 2),
            "max_profit": round((width - debit) * qty, 2),
            "max_loss": round(debit * qty, 2),
            "breakeven": round(breakeven, 2),
            "width": width,
        }

    return {
        "trend": trend,
        "strategy": plan["strategy"],
        "strategy_label": STRATEGY_LABELS[plan["strategy"]],
        "underlying": fut_ltp,
        "atm": atm,
        "expiry": expiry,
        "lots": lots,
        "lot_size": lot_size,
        "legs": legs,
        "pending_hedges": hedges,
        "trigger_fraction": trigger_fraction,
        "metrics": metrics,
        "missing_quotes": missing,
        "generated_at": _now(),
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _load():
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(trades):
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(trades, f, indent=2)
    os.replace(tmp, STORE_PATH)


def list_trades():
    with _lock:
        return _load()


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def _leg_pnl(leg, lot_size):
    price = leg["exit_price"] if leg.get("status") == "CLOSED" else leg.get("ltp", leg["entry_price"])
    sign = 1 if leg["side"] == "BUY" else -1
    return (price - leg["entry_price"]) * sign * leg["lots"] * lot_size


def _recalc(trade):
    lot_size = trade["lot_size"]
    for leg in trade["legs"]:
        leg["pnl"] = round(_leg_pnl(leg, lot_size), 2)
    trade["pnl"] = round(sum(l["pnl"] for l in trade["legs"]), 2)


def start_trade(suggestion):
    """Open a paper trade from a priced suggestion."""
    if suggestion.get("missing_quotes"):
        raise ValueError("Missing quotes for: " + ", ".join(suggestion["missing_quotes"]))
    now = _now()
    trade = {
        "id": uuid.uuid4().hex[:10],
        "status": "OPEN",
        "strategy": suggestion["strategy"],
        "strategy_label": suggestion["strategy_label"],
        "trend_at_entry": suggestion["trend"],
        "underlying_entry": suggestion["underlying"],
        "underlying_ltp": suggestion["underlying"],
        "atm": suggestion["atm"],
        "expiry": suggestion["expiry"],
        "lots": suggestion["lots"],
        "lot_size": suggestion["lot_size"],
        "metrics": suggestion["metrics"],
        "opened_at": now,
        "closed_at": None,
        "legs": [
            {"symbol": l["symbol"], "side": l["side"], "opt_type": l["opt_type"], "strike": l["strike"],
             "lots": l["lots"], "role": l["role"], "entry_price": l["ltp"], "ltp": l["ltp"],
             "exit_price": None, "status": "OPEN", "added_at": now}
            for l in suggestion["legs"]
        ],
        "pending_hedges": [
            {k: h[k] for k in ("direction", "trigger_price", "side", "opt_type", "strike", "symbol", "triggered")}
            for h in suggestion.get("pending_hedges", [])
        ],
        "events": [{"at": now, "message": f"Opened {suggestion['strategy_label']} on {suggestion['trend']} trend"}],
    }
    _recalc(trade)
    with _lock:
        trades = _load()
        trades.insert(0, trade)
        _save(trades)
    return trade


def mark_to_market(trade, fut_ltp, prices):
    """Update LTPs, fire hedge triggers. Mutates and returns trade."""
    if trade["status"] != "OPEN":
        return trade
    now = _now()
    if fut_ltp:
        trade["underlying_ltp"] = fut_ltp
    for leg in trade["legs"]:
        if leg["status"] == "OPEN" and prices.get(leg["symbol"]):
            leg["ltp"] = prices[leg["symbol"]]
    for h in trade.get("pending_hedges", []):
        if h["triggered"] or not fut_ltp:
            continue
        crossed = fut_ltp >= h["trigger_price"] if h["direction"] == "UP" else fut_ltp <= h["trigger_price"]
        price = prices.get(h["symbol"])
        if crossed and price:
            h["triggered"] = True
            h["triggered_at"] = now
            trade["legs"].append({
                "symbol": h["symbol"], "side": h["side"], "opt_type": h["opt_type"], "strike": h["strike"],
                "lots": trade["lots"], "role": "HEDGE", "entry_price": price, "ltp": price,
                "exit_price": None, "status": "OPEN", "added_at": now,
            })
            trade["events"].append({"at": now, "message":
                f"Futures {fut_ltp} crossed {h['trigger_price']} → bought {h['symbol']} @ {price}"})
    trade["last_mtm_at"] = now
    _recalc(trade)
    return trade


def symbols_to_quote(trades):
    out = set()
    for t in trades:
        if t["status"] != "OPEN":
            continue
        out.update(l["symbol"] for l in t["legs"] if l["status"] == "OPEN")
        out.update(h["symbol"] for h in t.get("pending_hedges", []) if not h["triggered"])
    return sorted(out)


def refresh_open_trades(fut_ltp, quote_fn):
    with _lock:
        trades = _load()
        syms = symbols_to_quote(trades)
        prices = quote_fn(syms) if syms else {}
        for t in trades:
            mark_to_market(t, fut_ltp, prices)
        _save(trades)
        return trades


def close_trade(trade_id, fut_ltp=None, prices=None):
    with _lock:
        trades = _load()
        trade = next((t for t in trades if t["id"] == trade_id), None)
        if not trade:
            raise KeyError(trade_id)
        if trade["status"] != "OPEN":
            return trade
        if prices:
            mark_to_market(trade, fut_ltp, prices)
        now = _now()
        for leg in trade["legs"]:
            if leg["status"] == "OPEN":
                leg["exit_price"] = leg.get("ltp", leg["entry_price"])
                leg["status"] = "CLOSED"
        trade["status"] = "CLOSED"
        trade["closed_at"] = now
        _recalc(trade)
        trade["events"].append({"at": now, "message": f"Closed with P&L ₹{trade['pnl']:,.2f}"})
        _save(trades)
        return trade


def delete_trade(trade_id):
    with _lock:
        trades = [t for t in _load() if t["id"] != trade_id]
        _save(trades)
