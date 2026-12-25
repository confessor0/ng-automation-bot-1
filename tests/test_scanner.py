"""Scanner tests on synthetic prices. No network, broker or API key needed."""
import os
import sys
import time
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.config import TIMEZONE
from src.scanner import ai_review, early, fundamentals, history, runner, signals, storage, universe


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(history, "scanner_throttle", lambda caller: None)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def frame_from(close, volume=1e6, end="2026-12-24"):
    close = np.asarray(close, dtype=float)
    index = pd.bdate_range(end=end, periods=len(close))
    volume = np.full(len(close), volume) if np.isscalar(volume) else volume
    return pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99,
                         "close": close, "volume": volume}, index=index)


def breakout_frame():
    rise = np.linspace(100, 200, 300)
    base = 200 + 4 * np.sin(np.arange(130) / 4)
    volume = np.full(431, 1e6)
    volume[-1] = 4e6
    return frame_from(np.concatenate([rise, base, [215]]), volume)


def walk(seed, bars=1500, drift=0.0006):
    rng = np.random.default_rng(seed)
    return frame_from(100 * np.exp(np.cumsum(rng.normal(drift, 0.02, bars))))


def test_breakout_detected_with_level_and_volume():
    f = breakout_frame()
    out = signals.features(f, pd.Series(0.9, index=f.index))
    last = out.iloc[-1]
    assert last["status"] == "BREAKOUT"
    assert last["pivot"] == pytest.approx(f["high"].iloc[-121:-1].max())
    assert last["breakout_volume"] == pytest.approx(4)
    assert last["score"] > 80


def test_failed_breakout_is_dropped():
    f = breakout_frame()
    f = pd.concat([f, frame_from([185], end="2026-12-25")])
    assert signals.features(f, pd.Series(0.9, index=f.index))["status"].iloc[-1] == "NONE"


def test_scores_never_use_future_prices():
    f = walk(1)
    rank = pd.Series(0.5, index=f.index)
    full = signals.features(f, rank)
    for cut in (600, 900, 1300):
        pd.testing.assert_frame_equal(full.iloc[:cut], signals.features(f.iloc[:cut], rank.iloc[:cut]))


def test_outcomes_buy_next_open_and_need_a_full_year():
    f = frame_from(np.full(300, 100.0))
    f.iloc[11:, :4] = 50.0
    f.iloc[100, 1] = 160.0
    rows = signals.outcomes(f, [10, 290])
    assert len(rows) == 1
    assert rows[0]["peak"] == pytest.approx(3.2)
    assert rows[0]["final"] == pytest.approx(0)


def test_history_score_needs_a_sample_and_compares_with_baseline():
    base = {"hit_2x": 10.0, "count": 1000}
    assert signals.history_score({"hit_2x": 30.0, "count": 5}, base) is None
    assert signals.history_score({"hit_2x": 10.0, "count": 50}, base) == 50
    assert signals.history_score({"hit_2x": 5.0, "count": 50}, base) == 25


def test_group_excludes_illiquid_and_suspended():
    frames = {f"S{i}": walk(i) for i in range(12)}
    frames["GOOD"] = breakout_frame()
    frames["THIN"] = breakout_frame().assign(volume=10.0)
    old = breakout_frame()
    old.index = old.index - pd.Timedelta(days=30)
    frames["HALTED"] = old
    keys = [c["key"] for c in signals.analyse_group(frames)["candidates"]]
    assert "GOOD" in keys and "THIN" not in keys and "HALTED" not in keys


def test_fundamentals_score():
    strong = dict(revenue_growth=.3, earnings_growth=.4, roe=.25, net_margin=.2, debt_to_equity=10, pe=18)
    assert fundamentals.score(strong) == 100
    assert fundamentals.score({"roe": .2, "pe": 10}) is None
    bank = dict(revenue_growth=.3, earnings_growth=.4, roe=.25, debt_to_equity=900, sector="Financial Services")
    assert fundamentals.score(bank) == 100


def quote_from(frame, factor=1.0):
    last = frame.iloc[-1]
    return {k: last[k] * (1 if k == "volume" else factor) for k in history.COLUMNS}


def test_quotes_on_a_holiday_fill_the_last_session_only():
    full, late = breakout_frame(), breakout_frame().iloc[:-1]
    frames = {"A": full, "B": full, "LATE": late}
    quotes = {k: quote_from(full) for k in frames}
    day = history.quote_day(frames, quotes, datetime(2026, 12, 25).date())
    assert day == full.index[-1]
    filled = history.with_quote(late, quotes["LATE"], day)
    pd.testing.assert_frame_equal(filled, full, check_freq=False)
    assert len(late) == len(full) - 1  # the cached frame is untouched


def test_live_quotes_add_todays_candle():
    full = breakout_frame()
    frames = {"A": full, "B": full, "C": full}
    quotes = {"A": quote_from(full, 1.02), "B": quote_from(full, 0.97), "C": quote_from(full)}
    day = history.quote_day(frames, quotes, datetime(2026, 12, 25).date())
    assert day == pd.Timestamp("2026-12-25")
    assert history.with_quote(full, quotes["A"], day)["close"].iloc[-1] == pytest.approx(215 * 1.02)


@pytest.mark.parametrize("market,now,expected", [
    ("NSE", (2026, 12, 21, 10), (2026, 12, 18, 18)),   # Monday morning -> Friday close
    ("NSE", (2026, 12, 22, 19), (2026, 12, 22, 18)),
    ("NSE", (2026, 12, 20, 12), (2026, 12, 18, 18)),
    ("MCX", (2026, 12, 21, 10), (2026, 12, 19, 0)),    # Friday's evening session
    ("MCX", (2026, 12, 22, 10), (2026, 12, 22, 0)),
])
def test_last_session_cutoff(market, now, expected):
    got = history.last_session_cutoff(market, TIMEZONE.localize(datetime(*now)))
    assert got == TIMEZONE.localize(datetime(*expected))


def test_stock_missing_the_latest_session_is_asked_for_again(monkeypatch):
    late = breakout_frame().iloc[:-1]
    monkeypatch.setattr(history, "fetch_yahoo", lambda insts: {"GOOD": breakout_frame(), "FLAT": late})
    entries = history.load_all(stocks(), None)
    good, flat = entries["NSE", "GOOD"], entries["NSE", "FLAT"]
    assert flat["behind"] and not good["behind"]
    assert history.is_current(stocks()[1], flat)
    flat["saved_at"] -= pd.Timedelta(hours=2)
    assert not history.is_current(stocks()[1], flat)


def test_mcx_picks_the_most_traded_contract():
    def quotes(symbols):
        assert "MCX:GOLD27JANFUT" in symbols
        return {"MCX:GOLD26DECFUT": {"volume": 5}, "MCX:GOLD27FEBFUT": {"volume": 900}}
    got = universe.mcx_futures(quotes, datetime(2026, 12, 25))
    assert [i["fyers"] for i in got] == ["MCX:GOLD27FEBFUT"]


class FakeFyers:
    def history(self, data):
        f = breakout_frame()
        f = f[(f.index >= data["range_from"]) & (f.index <= data["range_to"])]
        epochs = f.index.tz_localize(TIMEZONE).tz_convert("UTC")
        epochs = [int(t.timestamp()) for t in epochs]
        return {"s": "ok" if len(f) else "no_data",
                "candles": [[e, *row] for e, row in zip(epochs, f[history.COLUMNS].values.tolist())]}

    def quotes(self, data):
        rows = []
        for s in data["symbols"].split(","):
            rows.append({"n": s, "v": {"lp": 215, "volume": 100}} if s == "MCX:GOLD27FEBFUT"
                        else {"n": s, "s": "error", "v": {"errmsg": "invalid"}})
        return {"s": "ok", "d": rows}


class FakeBroker:
    fyers = FakeFyers()


def test_fyers_history_joins_chunks_on_the_right_dates(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return TIMEZONE.localize(datetime(2026, 12, 25, 10))
    monkeypatch.setattr(history, "datetime", Clock)
    got = history.fetch_fyers(FakeBroker(), {"fyers": "X"})
    pd.testing.assert_frame_equal(got, breakout_frame(), check_freq=False, check_names=False)


def stocks():
    return [{"symbol": s, "name": s, "industry": "", "market": "NSE", "fyers": f"NSE:{s}-EQ", "yahoo": s + ".NS"}
            for s in ("GOOD", "FLAT")]


def wait_for(check):
    for _ in range(200):
        if check():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture
def scanner(monkeypatch):
    monkeypatch.setattr(universe, "nse_stocks", stocks)
    monkeypatch.setattr(universe, "mcx_futures", lambda q: [])
    monkeypatch.setattr(history, "fetch_yahoo", lambda insts: {
        "GOOD": breakout_frame(), "FLAT": frame_from(np.linspace(200, 100, 431))})
    monkeypatch.setattr(runner, "open_markets", lambda now=None: [])
    monkeypatch.setattr(fundamentals, "load", lambda c, cancelled: {"GOOD": {"score": 80.0}})
    monkeypatch.setattr(fundamentals, "load_annual", lambda insts, cancelled: {})
    made = runner.Scanner(lambda: None)
    yield made
    made.stop()


def test_scan_end_to_end_without_fyers_or_ai(scanner):
    assert scanner.start() and not scanner.start()
    wait_for(lambda: scanner.status()["state"]["phase"] == "closed")
    result = scanner.status()["result"]
    assert [c["symbol"] for c in result["candidates"]] == ["GOOD"]
    assert any("Fyers" in n for n in result["notes"])
    assert any("ANTHROPIC_API_KEY" in n for n in result["notes"])
    assert runner.Scanner(lambda: None).result == result  # survives a restart
    scanner.stop()
    assert not scanner.status()["state"]["running"]


def test_scan_with_fyers_connected(scanner, monkeypatch):
    monkeypatch.setattr(history, "fetch_quotes", lambda b, syms: {"NSE:GOOD-EQ": quote_from(breakout_frame(), 1.03)})
    monkeypatch.setattr(runner, "open_markets", lambda now=None: ["NSE", "MCX"])
    scanner.get_broker = FakeBroker
    scanner.start()
    wait_for(lambda: scanner.status()["state"]["phase"] == "live")
    good = scanner.status()["result"]["candidates"][0]
    assert good["live"] and good["price"] == pytest.approx(215 * 1.03, abs=0.01)


def test_scan_can_restart_right_after_stop(scanner):
    scanner.start()
    scanner.stop()
    assert scanner.start()
    wait_for(lambda: scanner.status()["state"]["phase"] == "closed")


def test_scan_pauses_when_page_closes(scanner, monkeypatch):
    monkeypatch.setattr(runner, "PAGE_IDLE_SECONDS", -1)
    scanner.start()
    scanner.thread.join(10)
    assert scanner.state["phase"] == "idle" and scanner.result["candidates"]


def test_ai_reviews_are_reused_and_capped(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    calls = []

    def fake(cands, baseline):
        calls.append([c["key"] for c in cands])
        return {c["key"]: {"verdict": "WATCH", "conviction": 40} for c in cands}
    monkeypatch.setattr(ai_review, "_call", fake)
    a = {"key": "NSE:A", "as_of": "2026-12-24", "status": "NEAR"}
    assert ai_review.review([a], {})[0]["NSE:A"]["conviction"] == 40
    ai_review.review([a], {})
    ai_review.review([a, dict(a, key="NSE:B")], {})
    assert calls == [["NSE:A"], ["NSE:B"]]
    for n in range(20):
        _, message = ai_review.review([dict(a, key=f"NSE:X{n}")], {})
    assert len(calls) == ai_review.MAX_CALLS_PER_DAY and "limit" in message


def test_ai_failure_does_not_break_the_scan(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(ai_review, "_call", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    reviews, message = ai_review.review([{"key": "NSE:A", "as_of": "d", "status": "NEAR"}], {})
    assert reviews == {} and "failed" in message


def test_scanner_code_cannot_place_orders():
    folder = os.path.dirname(runner.__file__)
    text = "".join(open(os.path.join(folder, f), encoding="utf-8").read()
                   for f in os.listdir(folder) if f.endswith(".py"))
    assert "place_order" not in text and "order_executor" not in text


def test_scanner_only_mode_refuses_every_order(monkeypatch):
    from src.broker import FyersConnector
    sent = []

    class Fyers:
        def place_order(self, data):
            sent.append(data)
            return {"s": "ok", "id": "1"}

        def positions(self):
            return {"s": "ok", "netPositions": [{"symbol": "X", "netQty": 1}]}
    broker = FyersConnector()
    broker.fyers = Fyers()
    monkeypatch.setenv("ORDERS_DISABLED", "true")
    assert broker.place_order("X", "BUY", 1)["s"] == "error"
    assert broker.close_position("X", 1)["s"] == "error"
    assert sent == []
    monkeypatch.setenv("ORDERS_DISABLED", "false")
    assert broker.place_order("X", "BUY", 1)["s"] == "ok" and len(sent) == 1


def test_only_the_broker_sends_orders():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    calls = []
    for folder in (root, os.path.join(root, "src")):
        for name in os.listdir(folder):
            if name.endswith(".py"):
                text = open(os.path.join(folder, name), encoding="utf-8").read()
                calls += [name] * text.count("fyers.place_order(")
                assert "place_basket_orders" not in text and "exit_positions(" not in text
    assert calls == ["broker.py"]


def test_failed_logins_back_off(monkeypatch):
    monkeypatch.setenv("ORDERS_DISABLED", "")
    import scanner_app
    waits = []

    class Stop(Exception):
        pass

    class Tokens:
        is_token_valid = staticmethod(lambda: False)
        ensure_valid_token = staticmethod(lambda: None)

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 5:
            raise Stop
    with pytest.raises(Stop):
        scanner_app.keep_signed_in(Tokens(), sleep)
    assert waits == [1800, 3600, 7200, 14400, 21600]


GROWING = {"2025-03-31": [100.0, 10.0], "2026-03-31": [130.0, 15.0]}


def low_frame():
    """More than halved, bottomed about five months ago, and quiet since."""
    fall = np.linspace(200, 80, 300)
    base = 88 + 3 * np.sin(np.arange(110) / 5)
    return frame_from(np.concatenate([fall, base]))


def test_low_and_growing_is_found_and_already_up_is_not():
    frames = {"LOW": low_frame(), "UP": breakout_frame(), "FALLING": frame_from(np.linspace(200, 100, 410)),
              "SHRINKING": low_frame(), "UNKNOWN": low_frame()}
    annuals = {k: GROWING for k in ("LOW", "UP", "FALLING")}
    annuals["SHRINKING"] = {"2025-03-31": [100.0, 10.0], "2026-03-31": [90.0, 5.0]}
    got = early.analyse(frames, annuals)
    assert [c["key"] for c in got["candidates"]] == ["LOW"]
    c = got["candidates"][0]
    assert c["from_52w_high_pct"] < -30 and c["profit_growth_year_pct"] == 50


def test_results_count_only_after_they_were_published():
    feats = early.features(low_frame(), GROWING)
    known = pd.Timestamp("2026-03-31") + pd.Timedelta(days=90)
    assert not feats["growing"][feats.index < known].any()
    assert feats["growing"][feats.index >= known].all()


def test_early_scores_never_use_future_prices():
    f = walk(3)
    full = early.features(f, GROWING)
    pd.testing.assert_frame_equal(full.iloc[:1000], early.features(f.iloc[:1000], GROWING))


def test_growth_skips_gaps_and_losses():
    assert early.growth_table({"2023-03-31": [100, 5], "2026-03-31": [200, 9]}) == []
    _, sales, profit = early.growth_table({"2025-03-31": [100, -5], "2026-03-31": [150, 9]})[0]
    assert sales == pytest.approx(0.5) and np.isnan(profit)


def test_scan_lists_low_growth_names_before_breakouts(scanner, monkeypatch):
    monkeypatch.setattr(history, "fetch_yahoo", lambda insts: {"GOOD": breakout_frame(), "FLAT": low_frame()})
    monkeypatch.setattr(fundamentals, "load_annual", lambda insts, cancelled: {"FLAT": GROWING, "GOOD": GROWING})
    scanner.start()
    wait_for(lambda: scanner.status()["state"]["phase"] == "closed")
    result = scanner.status()["result"]
    assert [(c["symbol"], c["status"]) for c in result["candidates"]] == [("FLAT", "LOW"), ("GOOD", "BREAKOUT")]
    assert result["low"]["matches"] == 1
