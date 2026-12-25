"""What gets scanned: the Nifty Total Market stocks and the liquid MCX futures."""
import csv
import io
import os
import time
from datetime import datetime

import requests

from src.config import TIMEZONE
from src.scanner import storage

NSE_LIST_URL = "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv"
BUNDLED = os.path.join(os.path.dirname(__file__), "data", "nse_universe.csv")
REFRESH_SECONDS = 7 * 86400
MIN_EXPECTED = 300  # anything shorter is an error page or a truncated file

MCX_COMMODITIES = {
    "GOLD": "Gold", "GOLDM": "Gold Mini", "SILVER": "Silver", "SILVERM": "Silver Mini",
    "CRUDEOIL": "Crude Oil", "NATURALGAS": "Natural Gas", "NATGASMINI": "Natural Gas Mini",
    "COPPER": "Copper", "ZINC": "Zinc", "LEAD": "Lead", "ALUMINIUM": "Aluminium",
    "MENTHAOIL": "Mentha Oil",
}


def parse_nse_csv(text):
    stocks = []
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        row = {(k or "").strip(): (v or "").strip() for k, v in row.items() if isinstance(v, str)}
        symbol = row.get("Symbol", "")
        if not symbol or row.get("Series") != "EQ" or symbol.startswith("DUMMY"):
            continue
        stocks.append({"symbol": symbol, "name": row.get("Company Name") or symbol,
                       "industry": row.get("Industry") or "", "market": "NSE",
                       "fyers": f"NSE:{symbol}-EQ", "yahoo": f"{symbol}.NS"})
    return stocks


def nse_stocks():
    """Official NSE list, refreshed weekly, falling back to the last good copy."""
    cached = storage.path("nse_universe.csv")
    fresh = os.path.exists(cached) and time.time() - os.path.getmtime(cached) < REFRESH_SECONDS
    if not fresh:
        try:
            resp = requests.get(NSE_LIST_URL, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            if len(parse_nse_csv(resp.text)) >= MIN_EXPECTED:
                with open(cached, "w", encoding="utf-8") as fh:
                    fh.write(resp.text)
        except (requests.RequestException, OSError) as exc:
            print(f"Scanner: NSE list download failed, using saved copy: {exc}")
    for source in (cached, BUNDLED):
        try:
            with open(source, encoding="utf-8") as fh:
                stocks = parse_nse_csv(fh.read())
            if len(stocks) >= MIN_EXPECTED:
                return stocks
        except OSError:
            continue
    raise RuntimeError("The NSE stock list could not be loaded")


def _month_suffixes(now, count=4):
    year, month = now.year, now.month
    out = []
    for _ in range(count):
        out.append(datetime(year, month, 1).strftime("%y%b").upper())
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def mcx_futures(quote_fn, now=None):
    """Pick each commodity's most traded contract by asking for live quotes."""
    now = now or datetime.now(TIMEZONE)
    wanted = {f"MCX:{base}{suffix}FUT": base
              for base in MCX_COMMODITIES for suffix in _month_suffixes(now)}
    best = {}
    for symbol, quote in quote_fn(list(wanted)).items():
        base = wanted.get(symbol)
        if base and quote["volume"] > best.get(base, (None, 0))[1]:
            best[base] = (symbol, quote["volume"])
    return [{"symbol": base, "name": MCX_COMMODITIES[base], "industry": "Commodity futures",
             "market": "MCX", "fyers": best[base][0], "yahoo": None, "contract": best[base][0]}
            for base in MCX_COMMODITIES if base in best]
