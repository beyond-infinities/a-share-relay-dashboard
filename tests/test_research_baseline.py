"""Synthetic prefix, opening execution and adjusted anomaly regressions."""

import pandas as pd
import pytest

from src import anomaly_monitor, experience_anomaly
from src.concept_sync import rebuild_concept_daily
from src.history_store import (
    get_history_connection, init_history_db, upsert_concept_members,
    upsert_daily_bars, upsert_stock_meta,
)
from src.history_sync import annotate_bars_limit_and_lianban
from src.strategies import DragonInitiativeStrategy, STRATEGY_REGISTRY
from src.strategy_engine import load_backtest_panel, run_eod_probe
from src.theme_engine import build_theme_waves_and_dragons


DAYS = ("20240108", "20240109", "20240110", "20240111")


def seed_wave(history, middle, prices, *, ranked=False):
    """Rebuild every derived wave and candidate from the supplied prefix only."""
    codes = ("000001", middle, "000003")
    meta = pd.DataFrame([
        dict(code=code, bs_code="sz." + code, name=code, industry=code if ranked else "示例",
             board="CHINEXT" if code.startswith("3") else "MAIN",
             limit_pct=20.0 if code.startswith("3") else 10.0)
        for code in codes
    ])
    upsert_stock_meta(meta, db_path=history)
    upsert_concept_members("X", "合成题材", list(codes), is_noise=0, db_path=history)
    rows = []
    previous = (10, 10, 10)
    for day, closes in zip(DAYS, prices):
        for code, close, pre in zip(codes, closes, previous, strict=True):
            rows.append(dict(trade_date=day, code=code, preclose=pre, close=close, open=pre,
                             high=max(close, pre), low=min(close, pre), volume=1e6, amount=4e8 if ranked else 2e8,
                             turnover=5.0, pct_chg=round(100 * (close / pre - 1), 2), is_st=0, tradestatus=1))
        previous = closes
    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows)), db_path=history)
    with get_history_connection(history) as conn:
        conn.execute("""INSERT INTO hist_market_daily(trade_date,emotion_score,zt_count,dt_count,zb_count,
                            lianban_count,max_height,up_count,down_count,total_amount)
                        SELECT trade_date,50,sum(is_zt),sum(is_dt),sum(touched_zt),
                            countif(lianban_count>=2),max(lianban_count),countif(pct_chg>0),
                            countif(pct_chg<0),sum(amount) FROM daily_bars GROUP BY trade_date""")
        if ranked:
            conn.execute("UPDATE hist_market_daily SET emotion_score=20 WHERE trade_date=?", [DAYS[0]])
            conn.executemany("INSERT INTO hist_industry_daily(trade_date,industry,rank_by_zt) VALUES (?,?,?)",
                             [(d, code, i) for d in DAYS[:len(prices)] for i, code in enumerate(codes, 1)])
    rebuild_concept_daily(min_members=3, max_members=250, db_path=history)
    build_theme_waves_and_dragons(db_path=history)


@pytest.mark.parametrize("middle,prices,score", [
    ("000002", [(11, 10, 11), (12.1, 10, 11), (12.1, 10, 12.1)], 50),
    ("300002", [(10.5, 12, 11), (11.55, 11.4, 11), (11.55, 11.4, 12.1),
                (11.55, 11.4, 13.31)], 43),
])
def test_later_wave_confirmation_cannot_change_day_two(tmp_path, middle, prices, score):
    day, strategy = DAYS[1], DragonInitiativeStrategy()
    first_seen = {}

    def signals(frame):
        return list(frame[["code", "score", "reason"]].itertuples(index=False, name=None)) if not frame.empty else []

    for stop in range(1, len(prices) + 1):
        history = tmp_path / f"prefix-{stop}.duckdb"
        seed_wave(history, middle, prices[:stop])
        all_bars, all_days = load_backtest_panel(DAYS[0], DAYS[stop - 1], history)
        assert all_days.trade_date.tolist() == list(DAYS[:stop])
        for row in all_days.to_dict("records"):
            current = row["trade_date"]
            bars = all_bars[all_bars.trade_date == current]
            for name, impl in STRATEGY_REGISTRY.items():
                actual = signals(impl.select_candidates(current, bars, row, impl.default_params()))
                key = (name, current)
                assert actual == first_seen.setdefault(key, actual)
            if current != DAYS[0]:
                assert set(bars.dragon_sustained_3d) == {int(current == DAYS[len(prices)-1])}
        if stop == 1:
            continue
        panel, market = load_backtest_panel(day, day, history)
        assert set(panel.trade_date) == set(market.trade_date) == {day}
        leader = panel.set_index("code").loc["000001"]
        assert (leader.dragon_score, leader.dragon_gain_rank, leader.dragon_is_div) == (score, 1, 1)
        params = strategy.default_params()
        control = strategy.select_candidates(day, panel, market.iloc[0].to_dict(),
                                             dict(params, require_sustained_3d=False))
        assert control.code.tolist() == ["000001"]
        assert signals(control) == first_seen.setdefault(("control", day), signals(control))
        assert signals(control)[0][1] == score and signals(control)[0][2]
        probe_day, _, hits = run_eod_probe(strategy, params, trade_date=day, history_db_path=history)
        assert probe_day == day
        assert hits.empty
        # Relax the other gates only for this positive confirmation control.
        _, _, confirmed = run_eod_probe(strategy, dict(params, min_dragon_score=15, require_divergence_day=False),
                                        trade_date=DAYS[stop-1], history_db_path=history)
        assert confirmed.empty == (stop < len(prices))


def test_ranked_nonempty_strategy_prefixes_keep_scores_order_and_reasons(tmp_path):
    prices = [(11, 11, 10), (12.1, 12.1, 10), (12, 12, 10), (12, 12, 10)]
    baseline = {}
    for stop in range(1, len(prices) + 1):
        history = tmp_path / f"ranked-{stop}.duckdb"
        seed_wave(history, "000002", prices[:stop], ranked=True)
        panel, market = load_backtest_panel(DAYS[0], DAYS[stop - 1], history)
        for strategy in STRATEGY_REGISTRY.values():
            if isinstance(strategy, DragonInitiativeStrategy):
                continue  # Separately characterized with its wave confirmation above.
            for row in market.to_dict("records"):
                day = row["trade_date"]
                hits = strategy.select_candidates(day, panel[panel.trade_date == day], row, strategy.default_params())
                signals = [] if hits.empty else list(hits[["code", "score", "reason"]].itertuples(index=False, name=None))
                assert baseline.setdefault((strategy.name, day), signals) == signals
    for strategy in STRATEGY_REGISTRY.values():
        if not isinstance(strategy, DragonInitiativeStrategy):
            assert any([s[0] for s in signals] == ["000001", "000002"]
                       and signals[0][1] > signals[1][1] and all(s[2] for s in signals)
                       for (name, _), signals in baseline.items() if name == strategy.name)


def seed_anomaly(history, split):
    days = pd.bdate_range("2024-01-08", periods=11).strftime("%Y%m%d").tolist()
    prices = [10, 10.8, 11.6, 12.5, 13.3, 14, 10.5, 11.2, 11.9, 12.5, 13]
    if not split:
        # Same returns without changing share units at session seven.
        prices[6:] = [round(px * 1.4, 2) for px in prices[6:]]
    init_history_db(history)
    rows = []
    for i, (day, close) in enumerate(zip(days, prices, strict=True)):
        pre = 10 if i == 0 or (split and i == 6) else prices[i - 1]
        rows.append((day, "600001", close, pre, (close / pre - 1) * 100, 0))
        # An eligible control and an excluded ST with the same price path.
        for code, st in (("600002", 0), ("600003", 1)):
            px = 10 + 0.8 * i
            ref = px - 0.8 if i else px
            rows.append((day, code, px, ref, (px / ref - 1) * 100, st))
    with get_history_connection(history) as conn:
        conn.executemany("""INSERT INTO daily_bars(trade_date,code,close,preclose,pct_chg,is_st)
                            VALUES (?,?,?,?,?,?)""", rows)
        conn.executemany("INSERT INTO index_daily_bars VALUES (?, 'sh000002', 100, 0)", [(d,) for d in days])
    return days[-1]


def exhaustive(conn, start, end):
    """Independent fixture oracle without SQL candidate selection or production helper."""
    rows = conn.execute("""
        SELECT trade_date, code, '' AS name, '' AS industry, close, preclose, pct_chg, lianban_count, is_st
        FROM daily_bars WHERE trade_date BETWEEN ? AND ? AND tradestatus=1 ORDER BY code, trade_date
    """, [start, end]).df()
    eligible = rows.groupby("code").filter(lambda group: not group.is_st.any() and group.close.min() > 0)
    return eligible.drop(columns="is_st")


@pytest.mark.parametrize("split", [False, True])
def test_raw_gain_cannot_exclude_adjusted_deviation(tmp_path, monkeypatch, split):
    market, history = tmp_path / "empty.db", tmp_path / "sample.duckdb"
    day = seed_anomaly(history, split)
    standard = experience_anomaly.load_anomaly_readonly(day, market, history)
    legacy = anomaly_monitor.scan_market_severe_anomalies(as_of_date=day, db_path=market, history_db_path=history)

    monkeypatch.setattr(experience_anomaly, "_scan_bars", exhaustive)
    exact = experience_anomaly.load_anomaly_readonly(day, market, history)
    assert standard["status"] == exact["status"] == "ready"
    assert standard["totals"]["scanned"] == exact["totals"]["scanned"] == 2
    assert standard["totals"]["hit10"] == exact["totals"]["hit10"] == legacy.triggered_10d_count == 0
    observed = {r["code"]: r for r in standard["rows"]}
    assert set(observed) == set(legacy.alerts_df.code) == {"600001", "600002"}
    assert standard["totals"]["near10"] == legacy.near_10d_count == len(observed)
    assert exact["totals"]["near10"] == 2
    by_code = {row["code"]: row for row in exact["rows"]}
    assert set(by_code) == {"600001", "600002"}
    assert by_code["600002"] == observed["600002"]
    # The adjusted factor is 14/10 * 13/10 = 1.82 in both cases.
    assert by_code["600001"]["dev_10d"] == pytest.approx(82)
    assert exact == standard


@pytest.mark.parametrize("entry_mode", ["next_open", "signal_close"])
def test_open_exit_is_independent_of_later_range(monkeypatch, entry_mode):
    """Hold the opening auction fixed. A later high must not decide an opening fill."""
    from src import strategy_engine as engine

    class OneSignal:
        name = title = "synthetic"

        def select_candidates(self, day, panel, market, params):
            return pd.DataFrame([dict(code="600001", score=50, reason="固定信号")]) if day == DAYS[0] else pd.DataFrame()

    entry = 1 if entry_mode == "next_open" else 0
    exit_index = entry + 1

    def replay(high, *, suspended=False):
        bars = pd.DataFrame([
            dict(trade_date=day, code="600001", name="样本", open=10., high=10., low=10., close=10.,
                 preclose=10., tradestatus=1, is_zt=0, is_dt=0, limit_pct=10, open_gap_pct=0)
            for day in DAYS
        ])
        bars.loc[exit_index, ["open", "high", "low", "close", "is_dt"]] = [9, high, 9, 9, 1]
        bars.loc[exit_index + 1, ["preclose", "open", "high", "low", "close"]] = [9, 9.5, 9.5, 9.5, 9.5]
        if suspended:
            bars.loc[entry, "tradestatus"] = 0
        monkeypatch.setattr(engine, "load_backtest_panel",
                            lambda *a, **k: (bars, pd.DataFrame({"trade_date": DAYS})))
        config = engine.BacktestConfig(DAYS[0], DAYS[-1], entry_mode=entry_mode, exit_mode="open",
                                      slippage_bps=0)
        return engine.run_backtest(OneSignal(), {}, config)

    locked, unlocked = replay(9), replay(9.25)
    for result in (locked, unlocked):
        trade, = result.trades.to_dict("records")
        assert (trade["signal_date"], trade["entry_date"], trade["reason"]) == (DAYS[0], DAYS[entry], "固定信号")
        assert (trade["exit_date"], trade["exit_price"]) == (DAYS[exit_index + 1], 9.5)
        assert trade["holding_days"] >= 1
    pd.testing.assert_frame_equal(locked.equity_curve, unlocked.equity_curve)
    assert locked.metrics == unlocked.metrics
    assert ("仅供事后对照" in locked.research_basis) == (entry_mode == "signal_close")
    skipped = replay(9, suspended=True)
    assert skipped.skipped_signals == 1 and skipped.trades.empty and not skipped.equity_curve.open_positions.any()


def test_adjusted_near_and_trigger_sets_in_both_windows(tmp_path, monkeypatch):
    """Compare all four sets against exhaustive input and hand-derived factors."""
    market, history = tmp_path / "missing.db", tmp_path / "matrix.duckdb"
    days = pd.bdate_range("2024-01-08", periods=31).strftime("%Y%m%d").tolist()
    # Single-window returns adjusted for changes of units every four sessions.
    paths = {
        "600001": (10, 1.06), "600002": (10, 1.08),
        "600003": (30, 1.034), "600004": (30, 1.04),
        "600005": (10, 1.08), "600006": (30, 1.04),
        "600007": (30, 1.00), "600008": (10, 1.08), "600009": (10, 1.08),
        "600010": (10, 1.08),
    }
    rows = []
    for code, (window, factor) in paths.items():
        price = 10
        for i, day in enumerate(days):
            step = i - (30 - window)
            pre = price
            if step > 0 and step % 4 == 1 and code not in {"600005", "600006", "600007"}:
                pre = 10
            if code == "600007" and step == 20:
                pre = 20  # Raw price doubles, adjusted return stays flat.
            price = pre * factor if step > 0 else pre
            if code == "600010" and i == 29:
                continue  # Unexplained gap before the target date, not an explicit suspension.
            rows.append((day, code, price, pre, 100 * (price / pre - 1),
                         int(code == "600008"), int(not (code == "600009" and i == 30))))
    init_history_db(history)
    with get_history_connection(history) as conn:
        conn.executemany("""INSERT INTO daily_bars(trade_date,code,close,preclose,pct_chg,is_st,tradestatus)
                            VALUES (?,?,?,?,?,?,?)""", rows)
        conn.executemany("INSERT INTO index_daily_bars VALUES (?, 'sh000002', 100, 0)", [(d,) for d in days])

    def scan():
        return experience_anomaly.load_anomaly_readonly(days[-1], market, history)

    standard = scan()
    legacy = anomaly_monitor.scan_market_severe_anomalies(
        as_of_date=days[-1], db_path=market, history_db_path=history)
    monkeypatch.setattr(anomaly_monitor, "_scan_bars", exhaustive)
    legacy_ref = anomaly_monitor.scan_market_severe_anomalies(
        as_of_date=days[-1], db_path=market, history_db_path=history)
    pd.testing.assert_frame_equal(legacy.alerts_df, legacy_ref.alerts_df)
    assert {"600001", "600002", "600003", "600004", "600005", "600006"} <= set(legacy.alerts_df.code)
    monkeypatch.setattr(experience_anomaly, "_scan_bars", exhaustive)
    exact = scan()
    expected = {"near10": {"600001", "600002", "600005"}, "hit10": {"600002", "600005"},
                "near30": {"600003", "600004", "600006"}, "hit30": {"600004", "600006"}}

    def groups(report):
        assert report["status"] == "ready" and report["trade_date"] == days[-1]
        actual = {}
        for n in (10, 30):
            actual[f"near{n}"] = {r["code"] for r in report["rows"] if r[f"dev_{n}d"] >= report[f"min{n}"]}
            actual[f"hit{n}"] = {r["code"] for r in report["rows"] if r[f"triggered_{n}d"]}
        assert all(len(codes) == report["totals"][k] for k, codes in actual.items())
        return actual

    observed, reference = groups(standard), groups(exact)
    assert observed == reference == expected
    by_code = {r["code"]: r for r in exact["rows"]}
    assert set(by_code) == set.union(*expected.values())
    assert {r["code"]: r for r in standard["rows"]} == by_code
    for code, row in by_code.items():
        assert row["data_date"] == days[-1]
        n, factor = paths[code]
        assert row[f"dev_{n}d"] == pytest.approx(100 * (factor ** n - 1), abs=0.02)


def test_index_drop_thresholds_and_missing_evidence(tmp_path):
    market, history = tmp_path / "missing.db", tmp_path / "thresholds.duckdb"
    init_history_db(history)
    with get_history_connection(history) as conn:
        conn.executemany("INSERT INTO index_daily_bars VALUES (?, 'sh000002', ?, 0)", zip(DAYS, [100, 100, 100, 69]))
        for i, gain in enumerate((33.99, 34, 69, 119, 169), 1):
            conn.executemany("""INSERT INTO daily_bars(trade_date, code, close, preclose)
                                VALUES (?, ?, ?, 100)""",
                             [(d, f"60000{i}", 100 + (gain if d == DAYS[-1] else 0)) for d in DAYS])
    result = experience_anomaly.load_anomaly_readonly(DAYS[-1], market, history)
    assert [result["totals"][key] for key in ("scanned", "near10", "hit10", "near30", "hit30")] == [5, 4, 3, 2, 1]
    assert {r["code"]: r["dev_10d"] for r in result["rows"]} == {
        "600002": 65, "600003": 100, "600004": 150, "600005": 200}
    with get_history_connection(history) as conn:
        # The last two days alone look usable, but the window contains ST.
        conn.execute("UPDATE daily_bars SET is_st=1 WHERE trade_date=?", [DAYS[0]])
    missing = experience_anomaly.load_anomaly_readonly(DAYS[-1], market, history)
    assert missing["status"] == "missing" and missing["totals"] is None


def test_benchmark_fixtures_exercise_populated_reads(tmp_path):
    from tests.benchmark_baseline import scenarios

    actions = scenarios(tmp_path)
    assert set(actions) == {"home", "scan", "panel"}
    for action in actions.values():
        action()
