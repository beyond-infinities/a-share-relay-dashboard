"""Incremental market and industry aggregates must reproduce a fresh rebuild."""
import pandas as pd
import pytest

from src import history_sync as history
from src.storage.duckdb_core import init_history_db, get_history_connection
from tests.test_history_sync import _make_tx_bar


@pytest.fixture
def resume(tmp_path):
    path = tmp_path / "resume.duckdb"
    init_history_db(path)
    dates = pd.bdate_range("2024-01-02", periods=32).strftime("%Y%m%d").tolist()
    with get_history_connection(path) as conn:
        conn.execute("""INSERT INTO stock_meta(code,bs_code,industry,updated_at)
                        VALUES ('000001','sz.000001','A','t'),('000002','sz.000002','B','t')""")
        conn.execute("""
            INSERT INTO daily_bars(trade_date,code,tradestatus,close,preclose,pct_chg,amount,is_zt,lianban_count)
            SELECT td,code, CASE WHEN code='000001' AND td<>? THEN 0 ELSE 1 END,11,10,0,100,
                   (code='000001')::INT, 2*(code='000001')::INT
            FROM UNNEST(?) d(td) CROSS JOIN stock_meta
        """, [dates[0], dates[:-1]])
    history.rebuild_historical_emotion(path)
    with get_history_connection(path) as conn:
        conn.execute("""
            INSERT INTO daily_bars(trade_date,code,tradestatus,close,preclose,pct_chg,amount,is_zt,lianban_count)
            VALUES (?, '000001',1,10.5,10,5,100,0,0),(?, '000002',1,11,10,0,100,0,0)
        """, [dates[-1], dates[-1]])
    return path, dates


def _tables(path):
    with get_history_connection(path, read_only=True) as conn:
        return [conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                for table in ("hist_market_daily", "hist_industry_daily")]


def _same_as_full(path):
    incremental = _tables(path)
    history.rebuild_historical_emotion(path)
    assert _tables(path) == incremental


def test_long_suspension_keeps_the_last_valid_bar_and_checks_its_labels(resume):
    path, days = resume

    def run():
        return history.rebuild_historical_emotion(path, incremental_days=1)

    assert run() == 1 and run() == 0
    with get_history_connection(path) as conn:
        assert conn.execute("""
            SELECT prev_lb_avg_pct,promo_2_to_3_rate FROM hist_market_daily WHERE trade_date=?
        """, [days[-1]]).fetchone() == (5., 0.)
        conn.execute("UPDATE daily_bars SET lianban_count=1 WHERE trade_date=? AND code='000001'", [days[0]])
    assert run() == 1 and run() == 0
    with get_history_connection(path, read_only=True) as conn:
        assert conn.execute("""
            SELECT promo_1_to_2_rate,promo_2_to_3_rate FROM hist_market_daily WHERE trade_date=?
        """, [days[-1]]).fetchone() == (0., None)


@pytest.mark.parametrize("change", ["price", "industry_output", "market_output"])
def test_smart_same_amount_does_not_prove_same_inputs_or_results(resume, monkeypatch, change):
    path, dates = resume
    history.rebuild_historical_emotion(path, incremental_days=5)
    with get_history_connection(path) as conn:
        query = {
            "price": "UPDATE daily_bars SET pct_chg=-5,close=9.5 WHERE code='000001' AND trade_date=?",
            "industry_output": "UPDATE hist_industry_daily SET rank_by_zt=42 WHERE trade_date=?",
            "market_output": "UPDATE hist_market_daily SET prev_lb_avg_pct=42 WHERE trade_date=?",
        }[change]
        conn.execute(query, [dates[-1]])
    monkeypatch.setattr(history, "fetch_tx_spot_bars_batch", lambda *a, **kw: pytest.fail("extra network call"))
    monkeypatch.setattr(history, "baostock_session", lambda **kw: pytest.fail("extra network call"))

    def run():
        return history.sync_recent_gap_smart(target_date=dates[-1], recent_trade_dates=dates,
                                             db_path=path, market_db_path=path.with_suffix(".db"))

    result = run()
    assert not result.errors and result.rebuilt_days
    assert not run().rebuilt_days
    _same_as_full(path)


def test_last_active_prices_removed_clear_aggregates(resume):
    path, _ = resume
    history.rebuild_historical_emotion(path, incremental_days=5)
    with get_history_connection(path) as conn:
        conn.execute("UPDATE daily_bars SET tradestatus=0")
    assert history.rebuild_historical_emotion(path, incremental_days=5) == 0
    assert _tables(path) == [[], []]
    with get_history_connection(path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0] == 64


@pytest.mark.parametrize("table", ["hist_industry_daily", "daily_bars"])
def test_prior_date_sets_must_agree_before_reusing_the_tail(resume, table):
    path, days = resume
    assert history.rebuild_historical_emotion(path, incremental_days=2) == 2
    with get_history_connection(path) as conn:
        conn.execute(f"DELETE FROM {table} WHERE trade_date=?", [days[4]])
    assert history.rebuild_historical_emotion(path, incremental_days=2) >= 31
    _same_as_full(path)


def test_smart_recovery_requires_verified_replacement(resume, monkeypatch):
    path, dates = resume
    history.rebuild_historical_emotion(path, incremental_days=5)
    with get_history_connection(path) as conn:
        conn.execute("UPDATE hist_market_daily SET prev_lb_avg_pct=42 WHERE trade_date=?", [dates[-1]])
    monkeypatch.setattr(history, "rebuild_historical_emotion", lambda **kw: 5)
    result = history.sync_recent_gap_smart(target_date=dates[-1], recent_trade_dates=dates,
                                           db_path=path, market_db_path=path.with_suffix(".db"))
    assert result.errors


def test_check_the_previous_window_before_appending_a_new_session(resume, monkeypatch):
    path, dates = resume
    with get_history_connection(path) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date=?", [dates[-1]])
    assert history.rebuild_historical_emotion(path, incremental_days=5) == 5
    with get_history_connection(path) as conn:
        conn.execute("UPDATE hist_industry_daily SET rank_by_zt=42 WHERE trade_date=?", [dates[-6]])
    quotes = [_make_tx_bar(code, dates[-1], close=10.5, preclose=10.) for code in ("000001", "000002")]
    monkeypatch.setattr(history, "fetch_tx_spot_bars_batch", lambda *a, **kw: quotes)
    result = history.sync_recent_gap_smart(target_date=dates[-1], recent_trade_dates=dates,
                                           db_path=path, market_db_path=path.with_suffix(".db"))
    assert not result.errors and result.tx_bars_written == 2
    _same_as_full(path)


@pytest.mark.parametrize("correction", ["close", "seed", "suspended"])
def test_reconcile_does_not_publish_labels_from_an_outdated_snapshot(resume, monkeypatch, correction):
    path, days = resume
    before = _tables(path)
    original = history.compute_emotion_score_and_phase
    touched = []

    def change_once(metrics):
        if not touched:
            with get_history_connection(path) as conn:
                if correction == "close":
                    conn.execute("UPDATE daily_bars SET close=10 WHERE trade_date=? AND code='000002'", [days[-1]])
                elif correction == "seed":
                    conn.execute("UPDATE daily_bars SET lianban_count=3 WHERE trade_date=? AND code='000001'", [days[-3]])
                else:
                    conn.execute("UPDATE daily_bars SET high=13 WHERE trade_date=? AND code='000001'", [days[-2]])
            touched.append(True)
        return original(metrics)

    monkeypatch.setattr(history, "compute_emotion_score_and_phase", change_once)
    with pytest.raises(RuntimeError, match="重算期间"):
        history.rebuild_historical_emotion(path, incremental_days=2, reconcile_from=days[-2])
    assert touched and _tables(path) == before
    with get_history_connection(path, read_only=True) as conn:
        assert conn.execute("SELECT is_zt FROM daily_bars WHERE trade_date=? AND code='000002'",
                            [days[-1]]).fetchone() == (0,)
    assert history.rebuild_historical_emotion(path, incremental_days=2, reconcile_from=days[-2]) == 2
    _same_as_full(path)
