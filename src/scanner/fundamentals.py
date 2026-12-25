"""Company fundamentals from Yahoo, scored 0-100. Cached for a week."""
import time
from concurrent.futures import ThreadPoolExecutor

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


ANNUAL_FILE = "annual_results.json"
ANNUAL_SECONDS = 14 * 86400
ANNUAL_RETRY_SECONDS = 86400
ANNUAL_MAX_FAILURES = 40


def _fetch_annual(yahoo_symbol):
    import yfinance as yf
    table = yf.Ticker(yahoo_symbol).income_stmt
    if table is None or table.empty or not {"Total Revenue", "Net Income"} <= set(table.index):
        return {}
    out = {}
    for day in table.columns:
        sales, profit = table.at["Total Revenue", day], table.at["Net Income", day]
        if sales == sales and profit == profit:
            out[day.strftime("%Y-%m-%d")] = [float(sales), float(profit)]
    return out


def load_annual(instruments, cancelled=lambda: False):
    """{symbol: {year end: [sales, profit]}} for the last few years of every stock."""
    cache = storage.read_json(ANNUAL_FILE, {})
    now = time.time()

    def stale(inst):
        entry = cache.get(inst["symbol"])
        return not entry or now - entry["at"] > (ANNUAL_SECONDS if entry["years"] else ANNUAL_RETRY_SECONDS)

    failures = []

    def fetch(inst):
        if cancelled() or len(failures) >= ANNUAL_MAX_FAILURES:  # Yahoo is refusing: stop asking
            return None
        try:
            return inst["symbol"], _fetch_annual(inst["yahoo"])
        except Exception as exc:
            failures.append(exc)
            return None

    todo = [i for i in instruments if stale(i)]
    if todo:
        with ThreadPoolExecutor(5) as pool:
            for got in pool.map(fetch, todo):
                if got and (got[1] or got[0] not in cache):
                    cache[got[0]] = {"at": now, "years": got[1]}
        if failures:
            print(f"Scanner: yearly results failed for {len(failures)} stocks, e.g. {failures[0]}")
        storage.write_json(ANNUAL_FILE, cache)
    wanted = {i["symbol"] for i in instruments}
    return {s: e["years"] for s, e in cache.items() if s in wanted and e["years"]}
