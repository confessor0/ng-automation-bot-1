"""Claude's second opinion on the shortlist. Needs ANTHROPIC_API_KEY."""
import json
import os
from datetime import datetime
from typing import List, Literal

from pydantic import BaseModel

from src.config import TIMEZONE
from src.scanner import storage

MODEL = "claude-opus-5-6"
MAX_REVIEWS = 12           # names reviewed per scan
MAX_CALLS_PER_DAY = 8      # cost ceiling, however often Scan is pressed
CACHE_FILE = "ai_reviews.json"

SYSTEM = """You are a sceptical Indian-markets analyst reviewing candidates that a rules-based \
scanner picked from NSE stocks and MCX futures. The reader is deciding what deserves their own research \
for a holding period of up to 12 months and hopes to find moves of 2x or more.

Candidates with status LOW are what the reader wants most: stocks at least 30% under their 52-week high \
that have stopped making new lows while yearly sales and profit grew. For these the key question is whether the \
price is wrong or the fall is deserved. Look for a value trap: one-off profit, slowing recent growth, debt, a \
fading theme, still-high valuation. Do not mark them down merely because the price has not turned up yet. \
The other statuses (BREAKOUT, NEAR) are names already rising.

Judge each candidate on the supplied data: quality of the base and breakout, volume, relative strength, \
whether the business is growing profitably, valuation, and what the historical record of the same setup says. \
You may use general knowledge of the company or commodity, but say so when a point rests on it, because it may \
be out of date. Never invent a figure, a news item or an event. If data is missing, say that it limits the view.

Conviction is 0-100: how strongly this candidate stands out as a possible large winner after weighing the risk. \
Most breakouts fail to double, so 50 is an ordinary candidate and above 75 should be rare. \
BUY_CANDIDATE means it deserves research now, WATCH means wait for a specific thing, AVOID means the \
evidence argues against it. For MCX futures, remember that price rarely doubles in a year, that large returns \
there come from leverage, and that leverage magnifies losses equally.

Write plainly, one or two short sentences per field. Return one review per candidate, using its key exactly."""


class Review(BaseModel):
    key: str
    verdict: Literal["BUY_CANDIDATE", "WATCH", "AVOID"]
    conviction: int
    view: str
    upside_case: str
    main_risk: str
    what_would_change_my_mind: str


class Reviews(BaseModel):
    reviews: List[Review]


def configured():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _payload(candidate):
    keep = ("key", "name", "industry", "market", "status", "price", "as_of", "breakout_level", "stop_level",
            "volume_ratio", "from_52w_high_pct", "return_3m", "return_12m", "rs_rank", "turnover_cr",
            "technical", "high_52w", "from_52w_low_pct", "above_50d", "sales_growth_year_pct",
            "profit_growth_year_pct", "fundamentals", "history")
    return {k: candidate.get(k) for k in keep}


def _cache_key(candidate):
    return f"{candidate['key']}|{candidate['as_of']}|{candidate['status']}"


def _call(candidates, baseline):
    import anthropic
    client = anthropic.Anthropic(timeout=300.0)
    response = client.beta.messages.parse(
        model=MODEL, max_tokens=16000, system=SYSTEM,
        output_config={"effort": "medium"}, output_format=Reviews,
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        messages=[{"role": "user", "content": json.dumps({
            "today": datetime.now(TIMEZONE).strftime("%Y-%m-%d"),
            "field_notes": "Percent fields are in percent. fundamentals growth, roe and margin are fractions; "
                           "debt_to_equity is percent; market_cap is rupees. history.similar is how past signals "
                           "with the same status (and score band, for breakouts) did over 12 months; "
                           "baseline is what stocks bought on ordinary days did, with LOW as its own period. "
                           "sales_growth_year_pct and profit_growth_year_pct are the last full financial year; "
                           "fundamentals growth is the latest reported quarter against a year earlier. The stock list is today's, so past results are "
                           "flattered by survivorship.",
            "baseline": baseline,
            "candidates": [_payload(c) for c in candidates]}, ensure_ascii=False)}])
    if response.stop_reason != "end_turn" or response.parsed_output is None:
        raise RuntimeError(f"no usable answer ({response.stop_reason})")
    wanted = {c["key"] for c in candidates}
    return {r.key: dict(r.model_dump(exclude={"key"}), conviction=max(0, min(100, r.conviction)))
            for r in response.parsed_output.reviews if r.key in wanted}


def review(candidates, baselines):
    """Return ({key: review}, message). Reuses a review until the candle or status changes."""
    if not configured():
        return {}, "AI view is off: add ANTHROPIC_API_KEY to the service variables to switch it on."
    today = datetime.now(TIMEZONE).strftime("%Y-%m-%d")
    cache = storage.read_json(CACHE_FILE, {})
    if cache.get("day") != today:
        cache = {"day": today, "calls": 0, "reviews": cache.get("reviews", {})}
    live = {_cache_key(c): c for c in candidates[:MAX_REVIEWS]}
    missing = [c for k, c in live.items() if k not in cache["reviews"]]
    message = None
    if missing and cache["calls"] >= MAX_CALLS_PER_DAY:
        message = f"AI view reached its limit of {MAX_CALLS_PER_DAY} runs for today; new names have no AI view."
    elif missing:
        cache["calls"] += 1
        try:
            fresh = _call(missing, baselines)
            for candidate in missing:
                if candidate["key"] in fresh:
                    cache["reviews"][_cache_key(candidate)] = fresh[candidate["key"]]
        except Exception as exc:
            print(f"Scanner: AI review failed: {type(exc).__name__}: {exc}")
            message = f"AI view failed this time ({type(exc).__name__}). The rest of the scan is unaffected."
        cache["reviews"] = dict(list(cache["reviews"].items())[-300:])
        storage.write_json(CACHE_FILE, cache)
    return {c["key"]: cache["reviews"][k] for k, c in live.items() if k in cache["reviews"]}, message
