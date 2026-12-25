"""Company fundamentals from Yahoo, scored 0-100. Cached for a week."""
import time

from src.scanner import storage

CACHE_FILE = "fundamentals.json"
CACHE_SECONDS = 7 * 86400
MIN_METRICS = 3
FIELDS = {
    "revenueGrowth": "revenue_growth", "earningsGrowth": "earnings_growth",
    "returnOnEquity": "roe", "profitMargins": "net_margin", "debtToEquity": "debt_to_equity",
    "trailingPE": "pe", "priceToBook": "pb", "marketCap": "market_cap",
    "sector": "sector", "industry": "industry",
}
# (metric, points for 100 / 75 / 50 / 25), best first
LADDERS = {
    "revenue_growth": (0.25, 0.15, 0.08, 0.0), "earnings_growth": (0.30, 0.18, 0.08, 0.0),
    "roe": (0.22, 0.16, 0.12, 0.06), "net_margin": (0.18, 0.12, 0.07, 0.03),
}


def score(facts):
    points = []
    for metric, ladder in LADDERS.items():
        value = facts.get(metric)
        if value is not None:
            points.append(next((p for p, floor in zip((100, 75, 50, 25), ladder) if value >= floor), 0))
    debt = facts.get("debt_to_equity")  # percent; lenders borrow by design, so skip them
    if debt is not None and "Financial" not in (facts.get("sector") or ""):
        points.append(next((p for p, cap in ((100, 30), (75, 60), (50, 100), (25, 200)) if debt <= cap), 0))
    pe = facts.get("pe")
    if pe is not None and pe > 0:
        points.append(next((p for p, cap in ((100, 20), (75, 35), (50, 55), (25, 90)) if pe <= cap), 0))
    return round(sum(points) / len(points), 1) if len(points) >= MIN_METRICS else None


def _fetch(yahoo_symbol):
    import yfinance as yf
    info = yf.Ticker(yahoo_symbol).info or {}
    facts = {}
    for source, name in FIELDS.items():
        value = info.get(source)
        if isinstance(value, (int, float)) and value == value and abs(value) != float("inf"):
            facts[name] = value
        elif isinstance(value, str) and name in ("sector", "industry"):
            facts[name] = value
    return facts


def load(candidates, cancelled=lambda: False):
    """{symbol: {facts..., score}}; a stock Yahoo has no data for is simply absent."""
    cache = storage.read_json(CACHE_FILE, {})
    out, failures, changed = {}, 0, False
    for inst in candidates:
        symbol = inst["symbol"]
        entry = cache.get(symbol)
        if not entry or time.time() - entry["at"] > CACHE_SECONDS:
            if failures >= 3 or cancelled():
                entry = entry or None  # old numbers beat none
            else:
                try:
                    facts = _fetch(inst["yahoo"])
                    failures = 0
                    if facts:
                        entry = cache[symbol] = {"at": time.time(), "facts": facts}
                        changed = True
                except Exception as exc:
                    failures += 1
                    print(f"Scanner: fundamentals failed for {symbol}: {exc}")
                time.sleep(0.4)
        if entry:
            out[symbol] = dict(entry["facts"], score=score(entry["facts"]))
    if changed:
        storage.write_json(CACHE_FILE, cache)
    return out
