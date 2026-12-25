"""Daily candles: Yahoo in bulk for stocks, Fyers for MCX and for Yahoo's gaps."""
import os
import pickle
import threading
import time
from collections import deque
from datetime import datetime, timedelta

import pandas as pd

from src.config import TIMEZONE
from src.rate_limiter import throttle
from src.scanner import storage

COLUMNS = ["open", "high", "low", "close", "volume"]
YAHOO_YEARS = 7
FYERS_YEARS = 3
YAHOO_BATCH = 60
RETRY_EMPTY_SECONDS = 6 * 3600
RETRY_BEHIND_SECONDS = 3600

# The live bot shares this Fyers account and the app-wide limiter (150/min). The
# scanner holds itself to 60/min so it never makes an order wait for a free slot.
SCANNER_CALLS_PER_MINUTE = 60
_calls = deque()
_calls_lock = threading.Lock()


def scanner_throttle(caller):
    while True:
        with _calls_lock:
            now = time.time()
            while _calls and _calls[0] < now - 60:
                _calls.popleft()
            if len(_calls) < SCANNER_CALLS_PER_MINUTE:
                _calls.append(now)
                break
            wait = _calls[0] + 60 - now
        time.sleep(max(wait, 0.05))
    throttle(caller)


def last_session_cutoff(market, now=None):
    """Most recent weekday close; candles saved after it are complete."""
    now = now or datetime.now(TIMEZONE)
    cutoff = now.replace(hour=18, minute=0, second=0, microsecond=0)
    if market == "MCX":
        cutoff = cutoff.replace(hour=0) + timedelta(days=1)  # MCX trades until late evening
    while cutoff > now or (cutoff - timedelta(seconds=1)).weekday() >= 5:
        cutoff -= timedelta(days=1)
    return cutoff


def _file(inst):
    return storage.path("history", storage.safe_name(inst["market"] + "_" + inst["symbol"]) + ".pkl")


def load_cached(inst):
    try:
        with open(_file(inst), "rb") as fh:
            return pickle.load(fh)
    except Exception:  # a truncated cache file is just a cache miss
        return None


def save(inst, frame, source, behind=False):
    entry = {"frame": frame, "source": source, "saved_at": datetime.now(TIMEZONE),
             "contract": inst.get("contract"), "behind": behind}
    target = _file(inst)
    with open(target + ".tmp", "wb") as fh:
        pickle.dump(entry, fh)
    os.replace(target + ".tmp", target)
    return entry


def is_current(inst, entry, now=None):
    if not entry or entry.get("contract") != inst.get("contract"):
        return False
    now = now or datetime.now(TIMEZONE)
    if entry["frame"].empty:
        return (now - entry["saved_at"]).total_seconds() < RETRY_EMPTY_SECONDS
    if entry.get("behind") and (now - entry["saved_at"]).total_seconds() > RETRY_BEHIND_SECONDS:
        return False
    return entry["saved_at"] >= last_session_cutoff(inst["market"], now)


def clean(frame):
    if frame is None or frame.empty:
        return pd.DataFrame(columns=COLUMNS)
    frame = frame[COLUMNS].apply(pd.to_numeric, errors="coerce")
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    frame = frame[(frame[["open", "high", "low", "close"]] > 0).all(axis=1)]
    frame["volume"] = frame["volume"].fillna(0.0)
    index = pd.DatetimeIndex(frame.index)
    frame.index = (index.tz_localize(None) if index.tz is not None else index).normalize()
    return frame[~frame.index.duplicated(keep="last")].sort_index().astype(float)


def fetch_yahoo(instruments):
    """{symbol: frame} for the stocks Yahoo returned; missing ones are left out."""
    import yfinance as yf
    start = (datetime.now(TIMEZONE) - timedelta(days=365 * YAHOO_YEARS)).strftime("%Y-%m-%d")
    raw = yf.download([i["yahoo"] for i in instruments], start=start, interval="1d",
                      group_by="ticker", auto_adjust=True, progress=False, threads=4, timeout=30)
    out = {}
    if raw is None or raw.empty:
        return out
    for inst in instruments:
        if inst["yahoo"] not in raw.columns.get_level_values(0):
            continue
        frame = raw[inst["yahoo"]].rename(columns=str.lower)
        frame = clean(frame)
        if not frame.empty:
            out[inst["symbol"]] = frame
    return out


def fetch_fyers(broker, inst, years=FYERS_YEARS):
    today = datetime.now(TIMEZONE).date()
    rows = []
    for chunk in range(years):
        end = today - timedelta(days=365 * chunk)
        for attempt in range(3):
            scanner_throttle("scanner_history")
            resp = broker.fyers.history(data={
                "symbol": inst["fyers"], "resolution": "1D", "date_format": "1",
                "range_from": (end - timedelta(days=364)).isoformat(),
                "range_to": end.isoformat(), "cont_flag": "1"})
            limited = resp.get("code") == 429 or "limit" in str(resp.get("message", "")).lower()
            if not limited:
                break
            time.sleep(10 * (attempt + 1))
        candles = resp.get("candles") or []
        if resp.get("s") != "ok" or not candles:
            break  # nothing older than this
        rows.extend(candles)
    if not rows:
        return clean(None)
    frame = pd.DataFrame([r[:6] for r in rows], columns=["epoch"] + COLUMNS)
    frame.index = pd.to_datetime(frame.pop("epoch"), unit="s", utc=True).dt.tz_convert(TIMEZONE)
    return clean(frame)


def load_all(instruments, broker, progress=lambda done, total: None, cancelled=lambda: False):
    """Return {(market, symbol): cache entry}, downloading whatever is out of date."""
    entries, stale = {}, []
    for inst in instruments:
        entry = load_cached(inst)
        if is_current(inst, entry):
            entries[inst["market"], inst["symbol"]] = entry
        else:
            stale.append((inst, entry))
    total = len(instruments)
    progress(len(entries), total)

    remaining = []
    yahoo = [(i, e) for i, e in stale if i["yahoo"]]
    failed_batches = 0
    for start in range(0, len(yahoo), YAHOO_BATCH):
        if cancelled():
            return entries
        batch = yahoo[start:start + YAHOO_BATCH]
        frames = {}
        if failed_batches < 2:  # Yahoo is refusing this server: stop asking
            try:
                frames = fetch_yahoo([i for i, _ in batch])
            except Exception as exc:
                print(f"Scanner: Yahoo batch failed: {exc}")
            failed_batches = 0 if frames else failed_batches + 1
        for inst, old in batch:
            if inst["symbol"] in frames:
                entries[inst["market"], inst["symbol"]] = save(inst, frames[inst["symbol"]], "yahoo")
            else:
                remaining.append((inst, old))
        progress(len(entries), total)

    # Yahoo posts the latest session for some stocks hours after others. Mark those so they
    # are asked for again soon; a gap of over a week is a suspended stock, not a late one.
    latest = [e["frame"].index[-1] for k, e in entries.items() if k[0] == "NSE" and not e["frame"].empty]
    for inst, _ in yahoo:
        entry = entries.get((inst["market"], inst["symbol"]))
        if entry and not entry["frame"].empty and 0 < (max(latest) - entry["frame"].index[-1]).days <= 7:
            entries[inst["market"], inst["symbol"]] = save(inst, entry["frame"], entry["source"], behind=True)

    remaining = [(i, e) for i, e in stale if not i["yahoo"]] + remaining
    for inst, old in remaining:
        if cancelled():
            return entries
        frame = clean(None)
        if broker:
            try:
                frame = fetch_fyers(broker, inst)
            except Exception as exc:
                print(f"Scanner: Fyers history failed for {inst['symbol']}: {exc}")
        if not frame.empty:
            entries[inst["market"], inst["symbol"]] = save(inst, frame, "fyers")
        elif broker:
            entries[inst["market"], inst["symbol"]] = save(inst, frame, "none")
        progress(len(entries), total)
    return entries


def fetch_quotes(broker, symbols):
    """Live OHLCV by Fyers symbol. Unknown symbols are skipped."""
    out = {}
    for start in range(0, len(symbols), 50):
        scanner_throttle("scanner_quotes")
        try:
            resp = broker.fyers.quotes(data={"symbols": ",".join(symbols[start:start + 50])})
        except Exception as exc:
            print(f"Scanner: quotes failed: {exc}")
            continue
        for item in resp.get("d") or []:
            v = item.get("v") or {}
            if not isinstance(v, dict) or not v.get("lp"):
                continue
            lp = float(v["lp"])
            out[item.get("n")] = {
                "open": float(v.get("open_price") or lp), "high": float(v.get("high_price") or lp),
                "low": float(v.get("low_price") or lp), "close": lp,
                "volume": float(v.get("volume") or 0)}
    return out


def quote_day(frames, quotes, today):
    """The session these quotes belong to.

    When the market is shut (night, weekend, holiday) quotes repeat the last session, so if most
    up-to-date instruments' quotes match their last candle, that is the day the quotes describe.
    """
    newest = max((f.index[-1] for f in frames.values()), default=pd.Timestamp(today))
    checks = []
    for key, frame in frames.items():
        quote = quotes.get(key)
        if quote and frame.index[-1] == newest:
            last = frame.iloc[-1]
            checks.append(all(abs(quote[k] / last[k] - 1) < 0.001 for k in ("high", "low", "close")))
    repeats = bool(checks) and sum(checks) > len(checks) / 2
    return newest if repeats else pd.Timestamp(today)


def with_quote(frame, quote, day):
    """Add or replace the candle for `day` with the quote."""
    if frame.empty or not quote or frame.index[-1] > day:
        return frame
    frame = frame.copy()
    frame.loc[day] = [quote[c] for c in COLUMNS]
    return frame
