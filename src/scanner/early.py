"""Stocks that are still low while the business is growing: beaten down, no longer falling, not yet up.

Chosen by testing on past data. Being low is not a signal by itself. Low plus growing sales and
profit plus a low that has held for about three months doubled more often than the average stock,
but the typical pick still lost money, so the record is always shown beside the names.
"""
import numpy as np
import pandas as pd

from src.scanner import signals

BELOW_HIGH = 0.30          # at least 30% under the 52-week high
ABOVE_LOW = 0.40           # at most 40% above the 52-week low
MAX_RISE_3M = 0.30         # has not already run
LOW_HELD_BARS = 60         # no new 52-week low for ~3 months
MIN_SALES_GROWTH = 0.15
MIN_PROFIT_GROWTH = 0.20
RESULTS_DELAY_DAYS = 90    # yearly results count only from when they could have been read


def growth_table(annual):
    """[(date known, sales growth, profit growth)] from {year end: [sales, profit]}."""
    years = sorted((pd.Timestamp(day), sales, profit) for day, (sales, profit) in annual.items())
    rows = []
    for (d0, s0, p0), (d1, s1, p1) in zip(years, years[1:]):
        if (d1 - d0).days > 400 or not s0 or s0 <= 0:
            continue
        rows.append((d1 + pd.Timedelta(days=RESULTS_DELAY_DAYS), s1 / s0 - 1,
                     p1 / p0 - 1 if p0 > 0 else np.nan))
    return rows


def features(frame, annual):
    h, l, c, v = (frame[k] for k in ("high", "low", "close", "volume"))
    out = pd.DataFrame(index=frame.index)
    high, low = h.rolling(250).max(), l.rolling(250).min()
    out["close"] = c
    out["low_52w"], out["high_52w"] = low, high
    out["below_high"], out["above_low"] = 1 - c / high, c / low - 1
    out["rise_3m"] = c.pct_change(63)
    out["low_held"] = l.rolling(LOW_HELD_BARS).min() > low
    out["turnover"] = (c * v).rolling(50).median()
    out["volume_ratio"] = v / v.shift(1).rolling(50).mean().replace(0, np.nan)
    out["above_50d"] = c > c.rolling(50).mean()
    up = c.diff() > 0
    out["buying"] = (v * up).rolling(50).sum() / (v * ~up).rolling(50).sum().replace(0, np.nan)
    out["sales_growth"] = out["profit_growth"] = np.nan
    for known, sales, profit in growth_table(annual):
        # A year without a comparable profit replaces, rather than inherits, the older figure.
        out.loc[out.index >= known, ["sales_growth", "profit_growth"]] = [sales, profit]
    out["is_low"] = ((out["below_high"] >= BELOW_HIGH) & (out["above_low"] <= ABOVE_LOW)
                     & (out["rise_3m"] < MAX_RISE_3M) & out["low_held"])
    out["growing"] = (out["sales_growth"] >= MIN_SALES_GROWTH) & (out["profit_growth"] >= MIN_PROFIT_GROWTH)

    out["growth_pts"] = (20 * (out["sales_growth"] / 0.40).clip(0, 1) + 25 * (out["profit_growth"] / 0.80).clip(0, 1))
    out["low_pts"] = 25 * ((out["below_high"] - 0.2) / 0.4).clip(0, 1)
    out["turning_pts"] = 10.0 * out["above_50d"] + 10 * ((out["buying"] - 0.8) / 0.8).clip(0, 1)
    out["room_pts"] = 10 * (1 - np.log10((out["turnover"] / 2e7).clip(lower=1)) / 2).clip(0, 1)
    out["score"] = out[["growth_pts", "low_pts", "turning_pts", "room_pts"]].fillna(0).sum(axis=1)
    return out


def analyse(frames, annuals):
    """Today's low-but-growing stocks plus how the same rule has turned out."""
    frames = {k: f for k, f in frames.items() if len(f) >= signals.MIN_BARS and annuals.get(k)}
    if not frames:
        return {"candidates": [], "record": None, "baseline": None, "analysed": 0}
    newest = max(f.index[-1] for f in frames.values())
    past, base, result = [], [], []
    for key, frame in frames.items():
        feats = features(frame, annuals[key])
        tradable = feats["turnover"] >= signals.MIN_TURNOVER
        hits, last_hit = [], -signals.COOLDOWN
        for i in np.flatnonzero((feats["is_low"] & feats["growing"] & tradable).to_numpy()):
            if i - last_hit >= signals.COOLDOWN:
                hits.append(i)
                last_hit = i
        own = signals.outcomes(frame, hits)
        past.extend(own)
        # Compare with every stock over the same period, i.e. once its results were known.
        comparable = (tradable & feats["sales_growth"].notna() & feats["high_52w"].notna()).to_numpy()
        base.extend(signals.outcomes(frame, np.flatnonzero(comparable)[::20]))

        last = feats.iloc[-1]
        if not (last["is_low"] and last["growing"] and tradable.iloc[-1]) or \
                last["close"] < signals.MIN_PRICE or (newest - frame.index[-1]).days > 7:
            continue
        close, price = frame["close"], float(last["close"])
        num = lambda x, n=2: None if pd.isna(x) else round(float(x), n)
        pts = lambda name, top: num(100 * last[name] / top, 0)
        result.append({
            "key": key, "status": "LOW", "price": num(price), "as_of": frame.index[-1].strftime("%Y-%m-%d"),
            "stop_level": num(last["low_52w"]), "risk_pct": num((1 - last["low_52w"] / price) * 100, 1),
            "high_52w": num(last["high_52w"]), "from_52w_high_pct": num(-100 * last["below_high"], 1),
            "from_52w_low_pct": num(100 * last["above_low"], 1),
            "volume_ratio": num(last["volume_ratio"]), "return_3m": num(100 * last["rise_3m"], 1),
            "return_12m": num((price / close.iloc[-251] - 1) * 100, 1),
            "turnover_cr": num(last["turnover"] / 1e7, 1), "above_50d": bool(last["above_50d"]),
            "sales_growth_year_pct": num(100 * last["sales_growth"], 1),
            "profit_growth_year_pct": num(100 * last["profit_growth"], 1),
            "technical": {"score": num(last["score"], 1), "growth": pts("growth_pts", 45), "low": pts("low_pts", 25),
                          "turning": pts("turning_pts", 20), "room": pts("room_pts", 10)},
            "history": {"score": None, "own": signals.summarise(own)},
            "spark": [round(float(x), 2) for x in close.iloc[-250::5]],
        })
    record = signals.summarise(past)
    for r in result:
        r["history"]["similar"] = record
    result.sort(key=lambda r: r["technical"]["score"], reverse=True)
    return {"candidates": result, "record": record, "baseline": signals.summarise(base), "analysed": len(frames)}
