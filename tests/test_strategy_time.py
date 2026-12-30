"""Offline causal checks for the registered EOD strategies and daily simulator."""

import pandas as pd
import pytest

from src import strategy_engine as engine
from src.research_events import unpack
from src.history_store import get_history_connection
from src.strategies import STRATEGY_REGISTRY
from src.theme_engine import build_theme_waves_and_dragons
from tests.test_research_baseline import DAYS, seed_wave


def test_failed_wave_survives_sliding_rebuild_and_incomplete_history_is_unknown(tmp_path):
    db = tmp_path / "waves.duckdb"
    model = STRATEGY_REGISTRY["dragon_initiative"]
    params = dict(model.default_params(), min_dragon_score=15, require_sustained_3d=False)
    seed_wave(db, "000002", [(11, 11, 10), (11, 11, 10), (11, 11, 10), (11, 11, 10)])
    before = engine.run_eod_probe(model, params, DAYS[1], history_db_path=db)[2]
    assert not before.empty
    build_theme_waves_and_dragons(lookback_days=2, db_path=db)
    _, market, after = engine.run_eod_probe(model, params, DAYS[1], history_db_path=db)
    assert market["sample_ready"]
    pd.testing.assert_frame_equal(before, after)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE theme_waves SET sustained_3d=1")
        conn.execute("DELETE FROM concept_daily WHERE trade_date=?", [DAYS[0]])
    _, market, confirmed = engine.run_eod_probe(model, model.default_params(), DAYS[1], history_db_path=db)
    assert not market["sample_ready"] and confirmed.empty


def test_orphan_and_missing_vwap_are_not_negative_signals(tmp_path):
    db = tmp_path / "missing.duckdb"
    model = STRATEGY_REGISTRY["dragon_initiative"]
    seed_wave(db, "000002", [(11, 10, 11), (12.1, 10, 11)])

    def probe(require):
        params = dict(model.default_params(), require_sustained_3d=False, require_vwap_hold=require)
        _, market, hits = engine.run_eod_probe(model, params, DAYS[1], history_db_path=db)
        return market["sample_ready"], len(hits)

    assert probe(False) == (True, 1)
    assert probe(True) == (False, 0)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE dragon_candidates SET close_above_vwap=0 WHERE code='000001'")
    assert probe(True) == (True, 0)
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM daily_bars WHERE code='000001' AND trade_date=?", [DAYS[1]])
        conn.execute("""UPDATE hist_market_daily SET zt_count=0,lianban_count=0,max_height=0,
                        up_count=0,total_amount=4e8 WHERE trade_date=?""", [DAYS[1]])
    assert probe(False) == (False, 0)


def test_missing_sentiment_does_not_move_auctions_or_supply_previous_score(tmp_path):
    from tests.test_strategy import _seed_mini_duckdb

    db = tmp_path / "gap.duckdb"
    _seed_mini_duckdb(db)
    model = STRATEGY_REGISTRY["relay_main_theme"]
    params = dict(model.default_params(), min_emotion=0, max_emotion=100, min_lianban=2)
    cfg = engine.BacktestConfig("20261009", "20261015", max_positions=2)
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM hist_market_daily WHERE trade_date='20261013'")
    result = engine.run_backtest(model, params, cfg, db)
    assert result.trades.code.tolist() == ["000001"]
    assert result.trades.entry_date.tolist() == ["20261013"] and result.skipped_signals >= 1
    assert pd.isna(result.equity_curve.set_index("trade_date").loc["20261013", "emotion_score"])
    freeze = STRATEGY_REGISTRY["freeze_reversal"]
    _, market, _ = engine.run_eod_probe(freeze, dict(freeze.default_params(), require_rebound=True),
                                        "20261014", history_db_path=db)
    assert not market["sample_ready"] and pd.isna(market["prev_emotion_score"])
    with get_history_connection(db) as conn:
        conn.execute("UPDATE hist_market_daily SET emotion_score='NaN'::DOUBLE WHERE trade_date='20261012'")
    assert engine.run_backtest(model, params, cfg, db).equity_curve.iloc[2].open_positions == 0


def test_missing_emotion_cannot_create_a_wave_divergence(tmp_path):
    db = tmp_path / "emotion.duckdb"
    seed_wave(db, "000002", [(11, 11, 10), (12.1, 12.1, 10), (13.31, 13.31, 10)])
    with get_history_connection(db) as conn:
        conn.execute("UPDATE hist_market_daily SET emotion_score=70 WHERE trade_date=?", [DAYS[0]])
        conn.execute("DELETE FROM hist_market_daily WHERE trade_date=?", [DAYS[1]])
    build_theme_waves_and_dragons(db_path=db)
    bars, market = engine.load_backtest_panel(DAYS[2], DAYS[2], db)
    assert pd.isna(market.iloc[0].prev_emotion_score)
    assert bars.dragon_score.max() > 0 and not bars.dragon_is_div.any()
    with get_history_connection(db) as conn:
        conn.execute("UPDATE concept_daily SET zb_rate=40 WHERE trade_date=?", [DAYS[2]])
    build_theme_waves_and_dragons(db_path=db, incremental_days=1)
    bars, _ = engine.load_backtest_panel(DAYS[2], DAYS[2], db)
    assert bars.dragon_is_div.all()


def test_missing_meta_follows_board_classification(tmp_path):
    db = tmp_path / "board.duckdb"
    seed_wave(db, "300002", [(10.5, 12, 11)])
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM stock_meta WHERE code='300002'")
    bars, _ = engine.load_backtest_panel(DAYS[0], DAYS[0], db)
    bar = bars[bars.code == "300002"].iloc[0].to_dict()
    assert (bar["board"], bar["limit_pct"]) == ("CHINEXT", 20)
    assert engine._opening_price(dict(bar, open=9), buy=False) == 9


def test_tied_themes_and_stocks_have_deterministic_reasons(tmp_path):
    db = tmp_path / "ties.duckdb"
    seed_wave(db, "000002", [(11, 11, 10), (11, 11, 10)])
    with get_history_connection(db) as conn:
        conn.execute("""INSERT INTO theme_waves SELECT * REPLACE
                     ('a' AS wave_id, 'A' AS concept_code, 'A' AS concept_name) FROM theme_waves""")
        conn.execute("""INSERT INTO concept_daily SELECT * REPLACE
                     ('A' AS concept_code, 'A' AS concept_name) FROM concept_daily""")
        conn.execute("""INSERT INTO dragon_candidates SELECT * REPLACE
                     ('a' AS wave_id, 'A' AS concept_code, 'A' AS concept_name,
                      '同分对照' AS evidence_tags) FROM dragon_candidates""")
        conn.execute("UPDATE dragon_candidates SET total_dragon_score=45, gain_rank_in_theme=1")
    bars, market = engine.load_backtest_panel(DAYS[1], DAYS[1], db)
    assert set(bars.dragon_all_concepts) == {"A、合成题材"}
    model = STRATEGY_REGISTRY["dragon_initiative"]
    params = dict(model.default_params(), require_sustained_3d=False)
    hits = model.select_candidates(DAYS[1], bars.iloc[::-1], market.iloc[0].to_dict(), params)
    assert hits.code.tolist() == ["000001", "000002", "000003"]
    assert set(hits.reason) == {"[A、合成题材] 同分对照"}


def test_window_keeps_last_five_stored_rows_per_code_including_halts_and_nulls(tmp_path):
    from src.history_store import init_history_db

    db = tmp_path / "sparse.duckdb"
    init_history_db(db)
    days = ["20240102", "20240103", "20240104", "20240105", "20240108", "20240109",
            "20240110", "20240401", "20240402", "20240403"]
    rows = [
        (day, "000001", amount, 0 if i == 5 else 1, i + 1)
        for i, (day, amount) in enumerate(zip(days, [1000, 900, 2, None, 6, 0, 12, 20, 80, 1e10], strict=True))
    ]
    rows += [(day, "000002", 100, 1, 0) for day in pd.bdate_range("2024-02-01", "2024-03-28").strftime("%Y%m%d")]
    rows += [(days[0], "000003", 222, 1, 1), (days[7], "000003", 333, 1, 2), (days[8], "000004", 444, 1, 3)]
    with get_history_connection(db) as con:
        con.executemany("INSERT INTO daily_bars(trade_date,code,amount,tradestatus,pct_chg) VALUES (?,?,?,?,?)", rows)
    full, _ = engine.load_backtest_panel(days[0], days[-1], db)
    for first, last in [(days[7], days[7]), (days[7], days[8]), (days[0], days[0])]:
        sliced, _ = engine.load_backtest_panel(first, last, db)
        expected = full.loc[full.trade_date.between(first, last)].reset_index(drop=True)
        pd.testing.assert_frame_equal(sliced, expected, check_exact=True)
    day = full.loc[full.trade_date == days[7]].set_index("code")
    assert day.at["000001", "avg_amt_5d"] == 5 and day.at["000001", "prev_pct_chg"] == 7
    assert day.at["000003", "avg_amt_5d"] == 222


def test_sparse_lookback_and_zero_score_are_identical_in_probe_and_panel(tmp_path):
    db = tmp_path / "history.duckdb"
    seed_wave(db, "000002", [(11, 11, 10), (12.1, 12.1, 10), (12, 12, 10)], ranked=True)
    day = "20240401"
    with get_history_connection(db) as conn:
        for table in ("daily_bars", "hist_market_daily", "hist_industry_daily"):
            conn.execute(f"UPDATE {table} SET trade_date=? WHERE trade_date=?", [day, DAYS[2]])
        conn.execute("UPDATE hist_market_daily SET emotion_score=0 WHERE trade_date=?", [DAYS[1]])
    all_bars, _ = engine.load_backtest_panel(DAYS[0], day, db)
    bars, market = engine.load_backtest_panel(day, day, db)
    pd.testing.assert_frame_equal(all_bars[all_bars.trade_date == day].reset_index(drop=True), bars)
    assert market.iloc[0].prev_emotion_score == 0
    assert bars.iloc[0].prev_lianban == 2 and bars.iloc[0].avg_amt_5d == 4e8
    model = STRATEGY_REGISTRY["relay_main_theme"]
    _, meta, hits = engine.run_eod_probe(model, model.default_params(), DAYS[1], history_db_path=db)
    assert hits.empty and meta["emotion_score"] == 0 and meta["sample_ready"]
    assert not engine.run_eod_probe(model, dict(model.default_params(), min_emotion=0), DAYS[1],
                                    history_db_path=db)[2].empty


@pytest.mark.parametrize("entry", ["next_open", "signal_close"])
@pytest.mark.parametrize("exit_mode", ["open", "close"])
def test_all_strategies_keep_past_equity_and_executions(tmp_path, monkeypatch, entry, exit_mode):
    db = tmp_path / "prefix.duckdb"
    seed_wave(db, "000002", [(11, 11, 10), (12.1, 12.1, 10), (12, 12, 10), (12, 12, 10)], ranked=True)
    bars, market = engine.load_backtest_panel(DAYS[0], DAYS[-1], db)
    # Extend the execution window so even a signal on the penultimate day can close.
    for day in ("20240112", "20240115"):
        bars = pd.concat([bars, bars[bars.trade_date == DAYS[-1]].assign(trade_date=day)], ignore_index=True)
        market = pd.concat([market, market.tail(1).assign(trade_date=day)], ignore_index=True)
    monkeypatch.setattr(engine, "load_backtest_panel",
                        lambda start, end, **kw: (bars[bars.trade_date <= end], market[market.trade_date <= end]))
    for model in STRATEGY_REGISTRY.values():
        params = model.default_params()
        if model.name == "dragon_initiative":
            params.update(min_dragon_score=15, require_sustained_3d=False, require_divergence_day=False)

        def replay(end):
            cfg = engine.BacktestConfig(DAYS[0], end, entry_mode=entry, exit_mode=exit_mode, keep_holding_if_zt=False)
            return engine.run_backtest(model, params, cfg, db)

        full = replay(market.trade_date.iloc[-1])
        assert not full.trades.empty, model.name
        for day in market.trade_date.iloc[:-1]:
            partial = replay(day)
            pd.testing.assert_frame_equal(partial.equity_curve, full.equity_curve[full.equity_curve.trade_date <= day])
            assert partial.trades.to_dict("records") == full.trades[full.trades.exit_date <= day].to_dict("records")


def test_missed_open_keeps_cash_and_slot_until_an_executable_open(monkeypatch):
    days = pd.bdate_range("2024-01-08", periods=8).strftime("%Y%m%d").tolist()

    class TwoSignals:
        name = title = "competing"

        def select_candidates(self, day, *args):
            if day not in days[:2]:
                return pd.DataFrame()
            return pd.DataFrame([dict(code="AB"[days.index(day)], score=50, reason=day)])

    def replay(first_open, end=7):
        rows = []
        for i, day in enumerate(days[:end+1]):
            for code in "AB":
                pre, price = (10, 10)
                if code == "A":
                    pre, price = {2: (10, first_open), 3: (9, 8.1), 4: (8.1, 8.2),
                                  5: (8.1, float("nan")), 6: (8.1, 0), 7: (8.1, 8.3)}.get(i, (10, 10))
                rows.append(dict(code=code, trade_date=day, open=price, preclose=pre, open_gap_pct=0,
                                 tradestatus=int(i != 4), close=price, high=11, low=8, is_dt=0, is_zt=0))
        monkeypatch.setattr(engine, "load_backtest_panel",
                            lambda *a, **k: (pd.DataFrame(rows), pd.DataFrame({"trade_date": days[:end+1]})))
        return engine.run_backtest(TwoSignals(), {}, engine.BacktestConfig(
            days[0], days[end], max_positions=1, exit_mode="open", slippage_bps=0))

    result = replay(9)
    log = unpack(result.replay)
    assert any(r[0] == days[4] and r[4] == "blocked" and r[5] == "停牌" for r in log)
    assert any(r[0] == days[2] and r[4] == "blocked" and "跌停开盘" in r[5] for r in log)
    assert any(r[0] == days[2] and r[2] == "B" and r[4] == "unused" and "仓位已满" in r[5] for r in log)
    assert any(r[0] == days[5] and r[4] == "value" and days[4] in r[5] for r in log)
    assert not any(r[0] == days[7] and r[4] == "value" for r in log)
    assert result.skipped_signals == 0
    trade, = result.trades.to_dict("records")
    assert (trade["code"], trade["exit_date"], trade["exit_price"]) == ("A", days[7], 8.3)
    held = result.equity_curve.iloc[1:7]
    assert held.cash.nunique() == 1 and set(held.open_positions) == {1}
    assert held.equity.notna().all()
    truncated = replay(9, end=6)
    assert truncated.trades.empty and truncated.metrics["trade_count"] == 0
    pd.testing.assert_frame_equal(truncated.equity_curve, result.equity_curve.iloc[:-1])
    assert replay(9.01).trades.code.tolist() == ["A", "B"]
    assert [r[4] for r in unpack(replay(9.01).replay) if r[0] == days[2] and r[1] == "open"] == ["sell", "buy"]


@pytest.mark.parametrize("pre,rate,st,lower", [(10, 10, 1, 9.5), (10, 20, 0, 8), (10.05, 10, 0, 9.05)])
def test_auction_references_include_st_and_half_cent(pre, rate, st, lower):
    bar = dict(open=lower, tradestatus=1, preclose=pre, limit_pct=rate, is_st=st)
    assert engine._opening_price(bar, buy=False) is None
    assert engine._opening_price(dict(bar, open=lower + 0.01), buy=False) == lower + 0.01
    for bad in (None, float("nan"), float("inf"), 0):
        for buy in (True, False):
            assert engine._opening_price(dict(bar, open=bad), buy=buy) is None
            assert engine._opening_price(dict(bar, preclose=bad), buy=buy) is None
