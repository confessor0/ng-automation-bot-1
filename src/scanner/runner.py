"""Runs a scan in the background and keeps it fresh while the Scanner page is open."""
import threading
import time
import traceback
from datetime import datetime, time as dtime

from src.config import TIMEZONE
from src.scanner import ai_review, early, fundamentals, history, signals, storage, universe

RESULT_FILE = "last_result.json"
REFRESH_SECONDS = 120
PAGE_IDLE_SECONDS = 90          # the page polls every few seconds; silence means it closed
SHOW_PER_MARKET = 40
WEIGHTS = {"technical": 0.45, "fundamental": 0.25, "history": 0.15, "ai": 0.15}
HOURS = {"NSE": (dtime(9, 15), dtime(15, 35)), "MCX": (dtime(9, 0), dtime(23, 55))}


def open_markets(now=None):
    now = now or datetime.now(TIMEZONE)
    if now.weekday() >= 5:
        return []
    return [m for m, (start, end) in HOURS.items() if start <= now.time() <= end]


def overall(candidate):
    """Weighted mean of whatever evidence exists; missing parts do not count as zero."""
    parts = {"technical": candidate["technical"]["score"],
             "fundamental": (candidate.get("fundamentals") or {}).get("score"),
             "history": candidate["history"]["score"],
             "ai": (candidate.get("ai") or {}).get("conviction")}
    have = {k: v for k, v in parts.items() if v is not None}
    return round(sum(WEIGHTS[k] * v for k, v in have.items()) / sum(WEIGHTS[k] for k in have), 1)


def rank(candidate):
    """Low-priced growth names first, then breakouts, each by overall score."""
    return candidate["status"] != "LOW", -candidate["overall"]


class Scanner:
    def __init__(self, get_broker):
        self.get_broker = get_broker
        self.lock = threading.Lock()
        self.thread = None
        self.stop_flag = threading.Event()
        self.last_seen = 0.0
        self.state = {"running": False, "phase": "idle", "message": "", "done": 0, "total": 0, "error": None}
        self.result = storage.read_json(RESULT_FILE, None)

    # -- called by the web routes ------------------------------------------
    def start(self):
        with self.lock:
            self.last_seen = time.time()
            if self.thread and self.thread.is_alive() and not self.stop_flag.is_set():
                return False
            # Each run owns its flag, so a stopped run that is still winding down stays stopped.
            self.stop_flag = threading.Event()
            self.state = {"running": True, "phase": "starting", "message": "Loading the stock list",
                          "done": 0, "total": 0, "error": None}
            self.thread = threading.Thread(target=self._run, args=(self.stop_flag, self.thread),
                                           daemon=True, name="scanner")
            self.thread.start()
            return True

    def stop(self):
        self.stop_flag.set()
        self.state = dict(self.state, running=False, phase="stopped", message="Scan stopped")

    def status(self):
        self.last_seen = time.time()
        return {"state": self.state, "result": self.result, "ai_configured": ai_review.configured()}

    # -- background --------------------------------------------------------
    def _set(self, flag, **changes):
        if not flag.is_set():
            self.state = dict(self.state, **changes)

    def _run(self, flag, previous):
        if previous:
            previous.join(timeout=120)
        try:
            broker = self.get_broker()
            data = self._load(flag, broker)
            while not flag.is_set():
                self._scan(flag, broker, *data)
                if not self._wait(flag):
                    break
                broker = self.get_broker()
                if any(not history.is_current(i, data[1].get((i["market"], i["symbol"]))) for i in data[0]):
                    data = self._load(flag, broker)
            self._set(flag, running=False, phase="idle", message="Paused because the Scanner page was closed")
        except Exception as exc:
            traceback.print_exc()
            self._set(flag, running=False, phase="error", error=str(exc), message="Scan failed")

    def _wait(self, flag):
        """Sleep until the next refresh. False once nobody is looking."""
        self._set(flag, phase="live" if open_markets() else "closed",
                  message="Refreshing every 2 minutes while this page is open" if open_markets()
                  else "Markets are closed. Results use the last close and refresh when trading opens.")
        due = time.time() + REFRESH_SECONDS
        while time.time() < due or not open_markets():
            if flag.wait(3) or time.time() - self.last_seen > PAGE_IDLE_SECONDS:
                return False
        return not flag.is_set()

    def _load(self, flag, broker):
        instruments, notes = [], []
        if not broker:
            notes.append("Fyers is not connected, so MCX and live prices are missing.")
        instruments += universe.nse_stocks()
        if broker:
            mcx = universe.mcx_futures(lambda s: history.fetch_quotes(broker, s))
            if not mcx:
                notes.append("Fyers returned no MCX quotes, so commodities are missing.")
            instruments += mcx
        self._set(flag, phase="history", message="Loading price history", total=len(instruments), done=0)
        entries = history.load_all(instruments, broker,
                                   lambda done, total: self._set(flag, done=done, total=total), flag.is_set)
        return instruments, entries, notes

    def _scan(self, flag, broker, instruments, entries, notes):
        notes = list(notes)
        markets = open_markets()
        self._set(flag, phase="scoring", message="Checking live prices and scoring")
        quotes = {}
        if broker:  # also when shut: they fill in the last session where Yahoo has not posted it yet
            quotes = history.fetch_quotes(broker, [i["fyers"] for i in instruments])
            if not quotes:
                notes.append("Live prices were unavailable, so this uses the last saved candles.")
        today = datetime.now(TIMEZONE).date()
        frames = {"NSE": {}, "MCX": {}}
        by_key = {}
        for inst in instruments:
            entry = entries.get((inst["market"], inst["symbol"]))
            if not entry or entry["frame"].empty:
                continue
            key = f"{inst['market']}:{inst['symbol']}"
            by_key[key] = inst
            frames[inst["market"]][key] = entry["frame"]
        live = set()
        for market, group in frames.items():
            group_quotes = {k: quotes[by_key[k]["fyers"]] for k in group if by_key[k]["fyers"] in quotes}
            if not group_quotes:
                continue
            day = history.quote_day(group, group_quotes, today)
            for key, quote in group_quotes.items():
                group[key] = history.with_quote(group[key], quote, day)
            if market in markets and day.date() == today:
                live.update(group_quotes)
        if flag.is_set():
            return
        if not frames["NSE"] and not frames["MCX"]:
            raise RuntimeError("No price history could be loaded. Check the Fyers connection and try again.")
        self._set(flag, message="Reading yearly sales and profit for every stock")
        results = fundamentals.load_annual([i for i in instruments if i["market"] == "NSE"], flag.is_set)
        if flag.is_set():
            return
        self._set(flag, message="Scoring")
        low = early.analyse(frames["NSE"], {f"NSE:{s}": years for s, years in results.items()})
        if not low["analysed"]:
            notes.append("Yearly company results could not be loaded, so the low-priced growth list is empty.")
        groups = {"NSE": signals.analyse_group(frames["NSE"]),
                  "MCX": signals.analyse_group(frames["MCX"], min_turnover=0, peers=False)}

        candidates = []
        low_keys = {c["key"] for c in low["candidates"]}
        shown = [("NSE", low["candidates"][:SHOW_PER_MARKET])] + [
            (market, [c for c in group["candidates"] if c["key"] not in low_keys][:SHOW_PER_MARKET])
            for market, group in groups.items()]
        for market, found in shown:
            for c in found:
                inst = by_key[c["key"]]
                candidates.append(dict(c, symbol=inst["symbol"], name=inst["name"], market=market,
                                       industry=inst["industry"], contract=inst.get("contract"),
                                       live=c["key"] in live))
        stocks = [c for c in candidates if c["market"] == "NSE"]
        self._set(flag, phase="fundamentals", message=f"Reading fundamentals for {len(stocks)} shortlisted stocks")
        facts = fundamentals.load([by_key[c["key"]] for c in stocks], flag.is_set)
        for c in candidates:
            c["fundamentals"] = facts.get(c["symbol"]) if c["market"] == "NSE" else None
            c["overall"] = overall(c)
        if stocks and not facts:
            notes.append("Fundamentals could not be loaded, so stocks are ranked without them.")
        candidates.sort(key=rank)
        self._publish(flag, candidates, groups, low, instruments, notes)  # show results before the slower AI step

        if candidates and ai_review.configured():
            self._set(flag, phase="ai", message="Claude is reviewing the strongest names")
        if flag.is_set():
            return
        baselines = dict({m: g["baseline"] for m, g in groups.items()}, LOW=low["baseline"])
        reviews, message = ai_review.review(candidates, baselines) if candidates else ({}, None)
        if message:
            notes.append(message)
        for c in candidates:
            c["ai"] = reviews.get(c["key"])
            c["overall"] = overall(c)
        candidates.sort(key=rank)
        self._publish(flag, candidates, groups, low, instruments, notes)

    def _publish(self, flag, candidates, groups, low, instruments, notes):
        if flag.is_set():
            return
        self.result = {
            "scanned_at": datetime.now(TIMEZONE).isoformat(timespec="seconds"),
            "markets": {m: {"listed": sum(i["market"] == m for i in instruments), "analysed": g["analysed"],
                            "matches": len(g["candidates"]), "baseline": g["baseline"], "records": g["records"]}
                        for m, g in groups.items()},
            "low": {"analysed": low["analysed"], "matches": len(low["candidates"]),
                    "record": low["record"], "baseline": low["baseline"]},
            "notes": notes, "candidates": [dict(c) for c in candidates]}
        try:
            storage.write_json(RESULT_FILE, self.result)
        except OSError as exc:
            print(f"Scanner: could not save the result: {exc}")


_scanner = None
_scanner_lock = threading.Lock()


def get_scanner(get_broker):
    global _scanner
    with _scanner_lock:
        if _scanner is None:
            _scanner = Scanner(get_broker)
        return _scanner
