"""Daily wave replay, asynchronous recovery and stable ties in leader pruning."""
from unittest.mock import Mock

import pandas as pd
import pytest

from src import theme_engine as engine
from src.storage.derived_state import RefreshWindow
from src.storage.duckdb_core import get_history_connection, init_history_db


@pytest.fixture
def market(tmp_path):
    db = tmp_path / "waves.duckdb"
    init_history_db(db)
    days = pd.bdate_range("2024-01-01", periods=90).strftime("%Y%m%d").tolist()
    with get_history_connection(db) as conn:
        conn.execute("""
            INSERT INTO stock_meta(code,bs_code,name,updated_at)
            SELECT code,'sz.'||code,code,'t' FROM UNNEST(?) t(code)
        """, [[f"{i:06d}" for i in range(1, 7)]])
        conn.execute("INSERT INTO concept_meta VALUES ('X','X',6,0,'t'),('Y','Y',6,0,'t')")
        conn.execute("""INSERT INTO stock_concepts
                        SELECT concept_code,concept_name,code FROM concept_meta CROSS JOIN stock_meta
                        ORDER BY concept_code,code""")

    def append(start, stop, counts, *, second=False):
        with get_history_connection(db) as conn:
            conn.execute("INSERT INTO hist_market_daily(trade_date,emotion_score) SELECT d,50 FROM UNNEST(?) t(d)",
                         [days[start:stop]])
            conn.execute("""
                INSERT INTO daily_bars(trade_date,code,close,low,preclose,amount,pct_chg,is_zt,lianban_count)
                SELECT td,code,11,9,10,100,10,1,2 FROM stock_meta CROSS JOIN UNNEST(?) AS d(td)
            """, [days[start:stop]])
            rows = [(days[i], c, c, counts[i], 2 if counts[i] >= 2 else 1)
                    for c in ("X", "Y") if c == "X" or second for i in range(start, stop)]
            conn.executemany("""
                INSERT INTO concept_daily(trade_date,concept_code,concept_name,member_count,zt_count,max_height,avg_pct)
                VALUES (?,?,?,6,?,2,?)
            """, rows)
    return db, days, append


def _stored(db):
    with get_history_connection(db, read_only=True) as conn:
        return tuple(conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                     for table in ("theme_waves", "dragon_candidates"))


def _compare(db, n):
    run = engine.build_theme_waves_and_dragons
    actual = run(db_path=db, incremental_days=n)
    results = _stored(db)
    assert actual == tuple(map(len, results))
    assert run(db_path=db, incremental_days=n) == actual
    assert _stored(db) == results
    run(db_path=db)
    assert _stored(db) == results
    return results


@pytest.mark.parametrize("n", [1, 30])
def test_do_not_restart_inside_an_older_wave(market, n):
    db, days, append = market
    counts = [2] + [1] * 22 + [2] + [1] * 66
    append(0, 30+n, counts)
    engine.build_theme_waves_and_dragons(db_path=db)
    append(30+n, 31+n, counts)
    _compare(db, n)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT launch_date,end_date FROM theme_waves").fetchall() == [(days[0], days[24])]


def test_shortening_across_boundary_keeps_waves_and_earlier_candidates(market):
    db, days, append = market
    append(0, 3, [2, 2, 2], second=True)
    engine.build_theme_waves_and_dragons(db_path=db)
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM concept_daily WHERE concept_code='X' AND trade_date=?", [days[2]])
    _compare(db, 1)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT end_date FROM theme_waves WHERE concept_code='X'").fetchone() == (days[1],)
        assert conn.execute("SELECT count(*) FROM dragon_candidates WHERE concept_code='X'").fetchone() == (5,)


def test_tie_order_is_independent_of_physical_member_order(market):
    db, _, append = market
    append(0, 3, [2, 2, 2], second=True)
    first = _compare(db, 2)
    with get_history_connection(db) as conn:
        conn.execute("CREATE TEMP TABLE reversed AS SELECT * FROM stock_concepts ORDER BY code DESC")
        conn.execute("DELETE FROM stock_concepts")
        conn.execute("INSERT INTO stock_concepts SELECT * FROM reversed")
    assert _compare(db, 2) == first


def test_rollback_then_next_session_closes_expired_wave(market, monkeypatch):
    db, _, append = market
    counts = [2, 0, 0, 0, 0]
    append(0, 3, counts)
    run = engine.build_theme_waves_and_dragons
    run(db_path=db)
    run(db_path=db, incremental_days=1)
    before = _stored(db)
    append(3, 4, counts)
    with monkeypatch.context() as patch:
        patch.setattr(RefreshWindow, "remember", Mock(side_effect=InterruptedError))
        with pytest.raises(InterruptedError):
            run(db_path=db, incremental_days=1)
    assert _stored(db) == before
    append(4, 5, counts)
    waves, candidates = _compare(db, 1)
    assert len(waves) == 1 and waves[0][5] == "ENDED" and not waves[0][7]
    assert before[1] and candidates == before[1]  # Days two and three remain observable.


def test_old_overlap_is_repaired_with_its_candidates_without_rescoring_unrelated_history(market):
    db, days, append = market
    counts = [2] + [1] * 22 + [2] + [1] * 66
    counts[59] = 2
    append(0, 63, counts, second=True)
    engine.build_theme_waves_and_dragons(db_path=db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE dragon_candidates SET evidence_tags='retained' WHERE concept_code='Y' AND trade_date=?",
                     [days[2]])
    baseline = _stored(db)
    with get_history_connection(db) as conn:
        conn.execute("""
            INSERT INTO theme_waves SELECT * REPLACE ('legacy' AS wave_id, ? AS launch_date, ? AS end_date)
            FROM theme_waves WHERE concept_code='X' ORDER BY launch_date LIMIT 1
        """, [days[23], days[47]])
        conn.execute("""INSERT INTO dragon_candidates SELECT * REPLACE ('legacy' AS wave_id)
                     FROM dragon_candidates WHERE concept_code='X' AND trade_date=?""", [days[24]])
    engine.build_theme_waves_and_dragons(db_path=db, incremental_days=1)
    assert baseline == _stored(db)


def test_empty_calendar_cannot_report_zero_over_stored_waves(market):
    db, _, append = market
    append(0, 3, [2, 2, 2])
    engine.build_theme_waves_and_dragons(db_path=db)
    before = _stored(db)
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM hist_market_daily")
    with pytest.raises(ValueError, match="日历"):
        engine.build_theme_waves_and_dragons(db_path=db, incremental_days=1)
    assert before == _stored(db)


def test_rollback_market_calendar_excludes_later_evidence(market):
    db, days, append = market
    append(0, 5, [2, 1, 2, 1, 1])
    engine.build_theme_waves_and_dragons(db_path=db)
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM hist_market_daily WHERE trade_date>?", [days[2]])
    _compare(db, 1)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT max(end_date) FROM theme_waves").fetchone() == (days[2],)
        assert conn.execute("SELECT max(trade_date) FROM dragon_candidates").fetchone() == (days[2],)


def test_sliding_horizon_keeps_completed_waves_started_before_it(market):
    db, _, append = market
    counts = [2, 1, 0, 0, 0, 0, 0]
    append(0, 6, counts)
    engine.build_theme_waves_and_dragons(db_path=db, lookback_days=6)
    baseline = _stored(db)
    assert len(baseline[1]) == 20
    append(6, 7, counts)
    engine.build_theme_waves_and_dragons(db_path=db, incremental_days=1, lookback_days=6)
    assert baseline == _stored(db)


@pytest.mark.parametrize("retry_days", [1, 3])
def test_interrupted_correction_outside_next_window_still_replaces_prior_wave(market, monkeypatch, retry_days):
    db, days, append = market
    counts = [2, 1, 0, 0, 0, 0, 0, 0]
    append(0, 6, counts, second=True)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE concept_daily SET zt_count=1 WHERE trade_date=? AND concept_code='Y'", [days[2]])
    run = engine.build_theme_waves_and_dragons
    run(db_path=db)
    append(6, 7, counts, second=True)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE daily_bars SET is_st=1 WHERE trade_date=? AND code='000001'", [days[4]])
    with monkeypatch.context() as patch:
        patch.setattr(RefreshWindow, "remember", Mock(side_effect=InterruptedError))
        with pytest.raises(InterruptedError):
            run(db_path=db, incremental_days=3)
    append(7, 8, counts, second=True)
    _compare(db, retry_days)


def test_stale_writer_cannot_clear_a_newer_pending_window(market, monkeypatch):
    db, days, append = market
    append(0, 3, [2, 2, 2])
    engine.build_theme_waves_and_dragons(db_path=db)
    before = _stored(db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE daily_bars SET close=9")
    real_transaction = engine.derived_transaction

    def supersede(path):
        with get_history_connection(path) as conn:
            conn.execute("UPDATE wave_refresh_progress SET run_id='later', pending_cutoff=?", [days[0]])
        return real_transaction(path)

    monkeypatch.setattr(engine, "derived_transaction", supersede)
    with pytest.raises(RuntimeError, match="更新任务"):
        engine.build_theme_waves_and_dragons(db_path=db, incremental_days=1)
    assert before == _stored(db)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT run_id, pending_cutoff FROM wave_refresh_progress").fetchall() == [
            ("later", days[0])]


def test_failed_first_run_replays_the_original_start_with_no_prior_rows(market, monkeypatch):
    db, days, append = market
    counts = [2, 1, 1, 1, 1, 1, 1]
    append(0, 6, counts)
    run = engine.build_theme_waves_and_dragons
    with monkeypatch.context() as patch:
        patch.setattr(engine.WaveRefresh, "finish", Mock(side_effect=InterruptedError))
        with pytest.raises(InterruptedError):
            run(db_path=db, lookback_days=6, incremental_days=1)
    assert _stored(db) == ([], [])
    append(6, 7, counts)
    assert run(db_path=db, lookback_days=6, incremental_days=1) == (1, 30)
    recovered = _stored(db)
    assert run(db_path=db, lookback_days=6, incremental_days=1) == (1, 30)
    assert run(db_path=db, lookback_days=7) == (1, 30)
    assert _stored(db) == recovered


@pytest.mark.parametrize("keep_other", [True, False])
@pytest.mark.parametrize("interrupt", [True, False])
def test_yesterdays_active_wave_disappears_before_cutoff(market, monkeypatch, keep_other, interrupt):
    db, _, append = market
    run = engine.build_theme_waves_and_dragons
    append(0, 2, [2, 2], second=keep_other)
    run(db_path=db)
    before = _stored(db)
    assert before[0] and before[1]
    append(2, 3, [2, 2, 2], second=keep_other)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE concept_meta SET is_noise=1 WHERE concept_code='X'")
        conn.execute("DELETE FROM concept_daily WHERE concept_code='X'")
    if interrupt:
        with monkeypatch.context() as patch:
            patch.setattr(RefreshWindow, "remember", Mock(side_effect=InterruptedError))
            with pytest.raises(InterruptedError):
                run(db_path=db, incremental_days=1)
        assert _stored(db) == before
    waves, candidates = _compare(db, 1)
    assert bool(waves) == bool(candidates) == keep_other
    with get_history_connection(db, read_only=True) as conn:
        for table in ("theme_waves", "dragon_candidates"):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE concept_code='X'").fetchone()
