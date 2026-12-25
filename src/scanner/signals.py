"""Breakout signal, its 0-100 technical score, and how past signals turned out.

The same vectorised code scores today and every past day, so the track record shown
next to a candidate belongs to exactly the rule that picked it.
"""
import numpy as np
import pandas as pd

BASE_BARS = 120            # a breakout clears the highest high of the prior ~6 months
FRESH_BARS = 5             # still counts as a breakout for this many sessions
NEAR_PCT = 0.05            # "about to break out": within 5% below that high
MIN_SCORE = 60
HORIZON = 250              # outcomes are measured over the next ~12 months
COOLDOWN = 60              # one past signal per stock per ~3 months
MIN_TURNOVER = 2e7         # Rs 2 crore a day, so the position can actually be sold
MIN_PRICE = 20
MIN_BARS = 260
BANDS = ((60, 70), (70, 80), (80, 101))
MIN_SAMPLE = 30            # fewer past signals than this proves nothing


def momentum(frame):
    c = frame["close"]
    return 0.4 * c.pct_change(63) + 0.2 * (c.pct_change(126) + c.pct_change(189) + c.pct_change(250))


def features(frame, rs_rank):
    """rs_rank: 0-1 strength versus the peer group on each date."""
    o, h, l, c, v = (frame[k] for k in ("open", "high", "low", "close", "volume"))
    out = pd.DataFrame(index=frame.index)
    sma50, sma150, sma200 = (c.rolling(n).mean() for n in (50, 150, 200))
    prev_close = c.shift(1)
    true_range = pd.concat([h - l, (h - prev_close).abs(), (l - prev_close).abs()], axis=1).max(axis=1)
    out["close"] = c
    out["atr"] = true_range.rolling(20).mean()
    out["volume_ratio"] = v / v.shift(1).rolling(50).mean().replace(0, np.nan)
    out["high_52w"] = h.rolling(250, min_periods=200).max()
    out["low_20"] = l.rolling(20).min()
    out["turnover"] = (c * v).rolling(50).median()
    out["rs_rank"] = rs_rank.reindex(frame.index)

    ceiling = h.shift(1).rolling(BASE_BARS).max()
    crossed = (c > ceiling) & (prev_close <= ceiling.shift(1))
    out["crossed"] = crossed
    # After the cross the ceiling itself moves up, so remember the level that was broken.
    pivot = ceiling.where(crossed).ffill(limit=FRESH_BARS - 1)
    held = pivot.notna() & (c >= pivot * 0.98)
    out["pivot"] = pivot.where(held, ceiling)
    near = (c <= ceiling) & (c >= ceiling * (1 - NEAR_PCT))
    out["status"] = np.select([held, near], ["BREAKOUT", "NEAR"], default="NONE")
    out["breakout_volume"] = out["volume_ratio"].where(crossed).ffill(limit=FRESH_BARS - 1)

    out["trend_pts"] = 5.0 * ((c > sma50).astype(int) + (sma50 > sma150) + (sma150 > sma200)
                              + (sma200 > sma200.shift(20)) + (c > l.rolling(250, min_periods=200).min() * 1.3))
    gap = (out["pivot"] / c - 1).clip(lower=0)
    out["position_pts"] = np.where(held, 20.0, (20 * (1 - gap / 0.15)).clip(0, 20))
    volume = out["breakout_volume"].where(held, v.rolling(10).mean() / v.rolling(50).mean().replace(0, np.nan))
    out["volume_pts"] = (15 * (volume - 0.8) / 1.2).clip(0, 15)
    tightness = (h.rolling(20).max() / l.rolling(20).min() - 1).shift(1)
    wide = (h.rolling(100).max() / l.rolling(100).min() - 1).shift(1).replace(0, np.nan)
    out["tightness_pts"] = (15 * (0.75 - tightness / wide) / 0.5).clip(0, 15)
    out["strength_pts"] = 25 * out["rs_rank"]
    parts = ["trend_pts", "position_pts", "volume_pts", "tightness_pts", "strength_pts"]
    out["score"] = out[parts].fillna(0).sum(axis=1).where(sma200.notna() & out["pivot"].notna())
    return out


def band_of(score):
    return next((f"{lo}-{min(hi, 100)}" for lo, hi in BANDS if lo <= score < hi), None)


def outcomes(frame, positions):
    """Buy at the next open and hold up to HORIZON sessions."""
    o, h, l, c = (frame[k].to_numpy() for k in ("open", "high", "low", "close"))
    rows = []
    for i in positions:
        if i + 1 + HORIZON > len(c):
            continue
        entry, window = o[i + 1], slice(i + 1, i + 1 + HORIZON)
        rows.append({"position": i, "peak": h[window].max() / entry, "worst": l[window].min() / entry - 1,
                     "final": c[i + HORIZON] / entry - 1})
    return rows


def past_signals(frame, feats, min_turnover=MIN_TURNOVER):
    ok = (feats["status"] != "NONE") & (feats["score"] >= MIN_SCORE) & (feats["turnover"] >= min_turnover)
    picked, last = [], -COOLDOWN
    for i in np.flatnonzero(ok.to_numpy()):
        if i - last >= COOLDOWN:
            picked.append(i)
            last = i
    status, score = feats["status"].to_numpy(), feats["score"].to_numpy()
    return [dict(r, status=status[r["position"]], band=band_of(score[r["position"]]))
            for r in outcomes(frame, picked)]


def baseline(frame, feats, min_turnover=MIN_TURNOVER):
    """Every 20th day regardless of signal: what simply buying these stocks did."""
    ok = (feats["turnover"] >= min_turnover) & feats["score"].notna()
    return outcomes(frame, np.flatnonzero(ok.to_numpy())[::20])


def summarise(rows):
    if not rows:
        return None
    peak = np.array([r["peak"] for r in rows])
    worst = np.array([r["worst"] for r in rows])
    final = np.array([r["final"] for r in rows])
    pct = lambda x: round(float(x) * 100, 1)
    return {"count": len(rows), "hit_2x": pct((peak >= 2).mean()), "hit_3x": pct((peak >= 3).mean()),
            "median_return": pct(np.median(final)), "win_rate": pct((final > 0).mean()),
            "lost_20pct": pct((final <= -0.2).mean()), "median_worst_fall": pct(np.median(worst))}


def history_score(record, base):
    """50 = no better than buying at random; 100 = twice the chance of doubling."""
    if not record or not base or record["count"] < MIN_SAMPLE or not base["hit_2x"]:
        return None
    return round(float(np.clip(50 * record["hit_2x"] / base["hit_2x"], 0, 100)), 1)


def analyse_group(frames, min_turnover=MIN_TURNOVER, peers=True):
    """Score every instrument in one group and pool the group's track record."""
    frames = {k: f for k, f in frames.items() if len(f) >= MIN_BARS}
    if not frames:
        return {"candidates": [], "records": {}, "baseline": None, "analysed": 0}
    raw = pd.DataFrame({k: momentum(f) for k, f in frames.items()}).sort_index()
    # Commodities have no meaningful peer group, so compare each with its own past year.
    ranks = raw.rank(axis=1, pct=True) if peers else raw.rolling(250, min_periods=60).rank(pct=True)
    newest = max(f.index[-1] for f in frames.values())
    candidates, pooled, base_rows = [], {}, []
    for key, frame in frames.items():
        feats = features(frame, ranks[key])
        own = past_signals(frame, feats, min_turnover)
        base_rows.extend(baseline(frame, feats, min_turnover))
        for r in own:
            pooled.setdefault((r["status"], r["band"]), []).append(r)
        last = feats.iloc[-1]
        stale = (newest - frame.index[-1]).days > 7  # suspended or delisted
        if (stale or last["status"] == "NONE" or not last["score"] >= MIN_SCORE
                or not last["turnover"] >= min_turnover or last["close"] < MIN_PRICE):
            continue
        candidates.append((key, last, own, frame))
    records = {f"{s}|{b}": summarise(rows) for (s, b), rows in pooled.items()}
    base = summarise(base_rows)
    result = []
    for key, last, own, frame in candidates:
        band = band_of(last["score"])
        record = records.get(f"{last['status']}|{band}")
        close = frame["close"]
        pivot, atr = float(last["pivot"]), float(last["atr"])
        stop = max(float(last["low_20"]), pivot - 2.5 * atr)
        if stop >= last["close"]:
            stop = float(last["close"]) - 2 * atr
        num = lambda x, n=2: None if pd.isna(x) else round(float(x), n)
        result.append({
            "key": key, "status": last["status"], "price": num(last["close"]),
            "as_of": frame.index[-1].strftime("%Y-%m-%d"),
            "breakout_level": num(pivot), "stop_level": num(stop),
            "risk_pct": num((1 - stop / last["close"]) * 100, 1),
            "volume_ratio": num(last["breakout_volume"] if last["status"] == "BREAKOUT" else last["volume_ratio"]),
            "from_52w_high_pct": num((last["close"] / last["high_52w"] - 1) * 100, 1),
            "return_3m": num((close.iloc[-1] / close.iloc[-64] - 1) * 100, 1),
            "return_12m": num((close.iloc[-1] / close.iloc[-251] - 1) * 100, 1),
            "rs_rank": num(last["rs_rank"] * 100, 0),
            "turnover_cr": num(last["turnover"] / 1e7, 1),
            "technical": {"score": num(last["score"], 1), "trend": num(last["trend_pts"], 1),
                          "position": num(last["position_pts"], 1), "volume": num(last["volume_pts"], 1),
                          "tightness": num(last["tightness_pts"], 1), "strength": num(last["strength_pts"], 1)},
            "history": {"score": history_score(record, base), "band": band, "similar": record,
                        "own": summarise(own)},
            "spark": [round(float(x), 2) for x in close.iloc[-250::5]],
        })
    result.sort(key=lambda r: r["technical"]["score"], reverse=True)
    return {"candidates": result, "records": records, "baseline": base, "analysed": len(frames)}
