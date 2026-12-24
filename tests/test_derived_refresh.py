"""Offline regressions for incremental derived data and independent peer scoring."""
from unittest.mock import Mock

import pandas as pd
import pytest

from src import concept_sync, history_sync, theme_engine
from src.storage.derived_state import RefreshWindow
from src.storage.duckdb_core import init_history_db, get_history_connection


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "test.duckdb"
    init_history_db(path)
    days = pd.bdate_range("2024-01-01", periods=75).strftime("%Y%m%d").tolist()
    with get_history_connection(path) as conn:
        conn.executemany("INSERT INTO stock_meta(code,bs_code,name,industry,updated_at) VALUES (?,?,?,?,?)",
                         [(str(i).zfill(6), f"sz.{i:06d}", f"Stock{i}", "A", "t") for i in range(1, 4)])
        conn.execute("""
            INSERT INTO daily_bars(trade_date,code,close,low,preclose,amount,pct_chg,is_zt,lianban_count)
            SELECT td, code, 11, 9, 10, 100, 10, 1, 2
            FROM stock_meta CROSS JOIN UNNEST(?) AS d(td)
        """, [days])
        conn.execute("INSERT INTO concept_meta VALUES ('X','Theme X',2,0,'t'),('Y','Theme Y',2,0,'t')")
        conn.execute("""INSERT INTO stock_concepts VALUES
                     ('X','Theme X','000001'),('X','Theme X','000002'),
                     ('Y','Theme Y','000002'),('Y','Theme Y','000003')""")
        conn.execute("""
            INSERT INTO concept_daily(trade_date,concept_code,concept_name,member_count,zt_count,max_height,avg_pct,zb_rate)
            SELECT td,concept_code,concept_name,2,2,2,5,40
            FROM concept_meta CROSS JOIN UNNEST(?) AS d(td)
        """, [days[-4:]])
        conn.execute("""
            INSERT INTO bars_5m (trade_date,code,bar_time,open,high,low,close,volume,amount)
            SELECT ?,code,'10:00',10,11,10,11,0,0 FROM stock_meta
        """, [days[-1]])
    assert history_sync.rebuild_historical_emotion(path) == len(days)
    return path, days


def test_empty_intraday_frame_is_supported():
    assert theme_engine.compute_5m_vwap_metrics(pd.DataFrame(), {}, {}) == {}


def test_wave_clear_after_all_concepts_become_noise(db):
    path, _ = db
    assert theme_engine.build_theme_waves_and_dragons(db_path=path) == (2, 12)
    assert concept_sync.rebuild_concept_daily(path, min_members=5) == 0
    assert theme_engine.build_theme_waves_and_dragons(db_path=path, incremental_days=30) == (0, 0)
    assert _results(path)[2:] == [[], []]


def test_extending_a_wave_removes_pre_window_candidates(db):
    path, days = db
    with get_history_connection(path) as conn:
        conn.execute("CREATE TABLE tail AS SELECT * FROM concept_daily WHERE trade_date >= ?", [days[-2]])
        conn.execute("DELETE FROM concept_daily WHERE trade_date >= ?", [days[-2]])
    assert theme_engine.build_theme_waves_and_dragons(db_path=path) == (2, 4)
    with get_history_connection(path) as conn:
        conn.execute("INSERT INTO concept_daily SELECT * FROM tail")
        conn.execute("UPDATE daily_bars SET is_st=1 WHERE trade_date=? AND code='000001'", [days[-3]])
    for _ in range(2):
        assert theme_engine.build_theme_waves_and_dragons(db_path=path, incremental_days=2) == (2, 11)
    after = _results(path)
    assert theme_engine.build_theme_waves_and_dragons(db_path=path) == (2, 11)
    assert after == _results(path)


def _results(path):
    with get_history_connection(path, read_only=True) as conn:
        return [conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                for table in ("hist_market_daily", "hist_industry_daily", "theme_waves", "dragon_candidates")]


def test_daily_reuse_checks_inputs_warmup_and_both_outputs(db):
    path, days = db

    def refresh():
        return history_sync.rebuild_historical_emotion(path, incremental_days=10)

    baseline = _results(path)
    assert refresh() == 10 and refresh() == 0
    assert _results(path) == baseline
    for query in [
        "UPDATE hist_industry_daily SET rank_by_zt=99",
        "DELETE FROM hist_market_daily",
        "UPDATE daily_bars SET lianban_count=1",
        "UPDATE daily_bars SET amount=200",
    ]:
        with get_history_connection(path) as conn:
            if "amount" in query:
                # The pre-window day affects the first moving average.
                conn.execute(query + " WHERE trade_date=?", [days[-11]])
            else:
                conn.execute(query + " WHERE trade_date=?", [days[-1]])
        assert refresh() == 10
        assert refresh() == 0
    with get_history_connection(path) as conn:
        conn.execute("UPDATE stock_meta SET industry='B' WHERE code='000001'")
    assert refresh() == 10
    with get_history_connection(path) as conn:
        assert conn.execute("SELECT count(*) FROM hist_industry_daily WHERE trade_date=?", [days[-1]]).fetchone() == (2,)
    assert history_sync.rebuild_historical_emotion(path, incremental_days=10, reconcile_from=days[-1]) == 10


def test_wave_reuse_recomputes_ranks_per_theme_and_matches_full(db, monkeypatch):
    path, days = db
    called = Mock(wraps=theme_engine._stock_intraday)
    monkeypatch.setattr(theme_engine, "_stock_intraday", called)

    def refresh(n=2):
        return theme_engine.build_theme_waves_and_dragons(db_path=path, incremental_days=n)

    assert refresh(None) == (2, 12)
    baseline = _results(path)
    assert called.call_count == 3
    assert refresh() == refresh() == (2, 12)
    assert called.call_count == 6  # one incremental computation followed by a verified hit
    assert baseline == _results(path)
    with get_history_connection(path) as conn:
        assert conn.execute("""SELECT concept_code,first_mover_rank FROM dragon_candidates
                               WHERE code='000002' AND trade_date=? ORDER BY 1""", [days[-1]]).fetchall() == [
                                   ("X", 2), ("Y", 1)]
        conn.execute("DELETE FROM dragon_candidates WHERE code='000002'")
    assert refresh() == (2, 12) and baseline == _results(path)
    with get_history_connection(path) as conn:
        conn.execute("UPDATE bars_5m SET close=9 WHERE code='000001'")
    refresh()
    revised = _results(path)
    assert revised != baseline
    refresh(None)
    assert _results(path) == revised
    with get_history_connection(path) as conn:
        conn.execute("UPDATE concept_daily SET zt_count=0")
    assert refresh() == (0, 0)
    assert _results(path)[2:] == [[], []]


@pytest.mark.parametrize("stage", ["daily", "waves"])
def test_result_and_fingerprint_are_atomic(db, monkeypatch, stage):
    path, _ = db
    theme_engine.build_theme_waves_and_dragons(db_path=path)

    def perform():
        if stage == "daily":
            return history_sync.rebuild_historical_emotion(path, incremental_days=10)
        return theme_engine.build_theme_waves_and_dragons(db_path=path, incremental_days=2)

    perform()
    with get_history_connection(path) as conn:
        conn.execute("UPDATE daily_bars SET close=7,amount=222")
        before = conn.execute("SELECT * FROM derived_refresh_state ORDER BY stage").fetchall()
    previous = _results(path)
    with monkeypatch.context() as scoped:
        scoped.setattr(RefreshWindow, "remember", Mock(side_effect=RuntimeError("simulated interruption")))
        with pytest.raises(RuntimeError, match="simulated interruption"):
            perform()
    with get_history_connection(path) as conn:
        assert conn.execute("SELECT * FROM derived_refresh_state ORDER BY stage").fetchall() == before
    assert _results(path) == previous
    perform()
    assert _results(path) != previous
