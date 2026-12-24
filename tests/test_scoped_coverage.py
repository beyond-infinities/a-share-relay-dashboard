"""Scoped history must prove continuity, even after a checkpoint reaches the end."""
from contextlib import nullcontext
from unittest.mock import Mock

import pandas as pd
import pytest

from src import history_sync as history, pipeline
from src.history_store import get_history_connection, load_sync_checkpoints
from tests.test_sync_integrity import Cursor, Source


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    db = tmp_path / "scoped.duckdb"
    source = Source(4)
    source.days = pd.bdate_range(end="2024-05-31", periods=22).strftime("%Y-%m-%d").tolist()
    monkeypatch.setattr(history, "baostock_session", lambda **kw: nullcontext(source))
    dates = [d.replace("-", "") for d in source.days]

    def run(**kw):
        return history.sync_baostock_history(lookback_days=3, end_date=dates[-1], db_path=db,
                                             market_db_path=tmp_path / "market.db", rebuild=False, **kw)

    return db, source, dates, run


def test_partial_scope_blocks_then_fills_only_middle(scoped, monkeypatch):
    db, source, days, run = scoped
    fetch = source.query_history_k_data_plus

    def partial(*a, **kw):
        reply = fetch(*a, **kw)
        reply.rows = [r for r in reply.rows if r[0] != source.days[-2]]
        return reply

    source.query_history_k_data_plus = partial
    result = run(codes=["000001"])
    assert result.errors and result.missing_dates == [days[-2]]
    assert load_sync_checkpoints(db) == {"000001": days[-1]}
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: ["000001"])
    source.query_history_k_data_plus = fetch
    source.requests.clear()
    retry = run(scope="active_core")
    assert not retry.errors and retry.fetched_rows == 1 and retry.overlap_rows == 0
    assert source.requests == [(source.codes[0], source.days[-2], source.days[-2])]
    assert run(codes=["000001"]).skipped_stocks == 1 and len(source.requests) == 1
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("select lianban_count from daily_bars order by trade_date").fetchall() == [(1,), (2,), (3,)]


def test_scoped_listing_bounds_and_suspension(scoped):
    db, source, days, run = scoped
    source.query_stock_basic = lambda code: Cursor("code,ipoDate,outDate", [
        [code, source.days[-2], "" if code == source.codes[0] else source.days[-1]]])
    result = run(codes=["000001", "000002"], repair_gaps=True)
    assert not result.errors and result.fetched_rows == 3
    assert source.requests == [(source.codes[0], source.days[-2], source.days[-1]),
                               (source.codes[1], source.days[-2], source.days[-2])]
    with get_history_connection(db) as conn:
        conn.execute("update daily_bars set tradestatus=0,amount=0 where code='000002'")
    assert run(codes=["000002"]).skipped_stocks == 1


@pytest.mark.parametrize("corruption", ["delete", "zero", "inf"])
@pytest.mark.parametrize("recover", [True, False])
def test_smart_rechecks_interior_active_gap_and_refreshes_from_that_day(scoped, monkeypatch, corruption, recover):
    db, source, dates, _ = scoped
    assert not history.sync_baostock_history(lookback_days=len(dates), end_date=dates[-1], db_path=db).errors
    gap = dates[4]
    with get_history_connection(db) as conn:
        conn.execute("delete from daily_bars where trade_date=? and code!='000001'", [gap])
        if corruption == "delete":
            conn.execute("delete from daily_bars where trade_date=?", [gap])
        else:
            conn.execute("update daily_bars set amount=? where trade_date=?", [0. if corruption == "zero" else float("inf"), gap])
        if recover:
            conn.execute("delete from hist_market_daily where trade_date=?", [dates[-1]])
        conn.execute("update daily_bars set lianban_count=1 where trade_date>? and code='000001'", [gap])
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: ["000001"])
    monkeypatch.setattr(history, "fetch_tx_spot_bars_batch", lambda *a, **kw: pytest.fail("target present"))
    source.requests.clear()

    def run():
        return history.sync_recent_gap_smart(target_date=dates[-1], recent_trade_dates=dates, db_path=db,
                                             market_db_path=db.with_suffix(".db"))

    result = run()
    assert not result.errors and result.bs_active_stocks_synced == 1
    assert source.requests == [(source.codes[0], source.days[4], source.days[4])]
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("select total_amount from hist_market_daily where trade_date=?", [gap]).fetchone() == (1000.,)
        assert conn.execute("select lianban_count from daily_bars where code='000001' and trade_date=?",
                            [dates[-1]]).fetchone() == (len(dates),)
    source.query_trade_dates = Mock(side_effect=AssertionError("no repeat network request"))
    assert run().strategy_tier == "up_to_date"
    assert len(source.requests) == 1


@pytest.mark.parametrize("raw", ["", ",", "bad", "000001,", "60000x", "000001,510300"])
def test_explicit_malformed_codes_never_start_a_market_run(monkeypatch, raw):
    monkeypatch.setattr(history, "sync_baostock_history", lambda **kw: pytest.fail("unexpected call"))
    monkeypatch.setattr("sys.argv", ["history_sync", "--codes", raw])
    with pytest.raises(SystemExit, match="2"):
        history.main()


def test_smart_cannot_hide_missing_active_close_behind_bulk_threshold(scoped, monkeypatch):
    db, source, dates, _ = scoped
    source.days = source.days[-4:]
    assert not history.sync_baostock_history(lookback_days=2, end_date=dates[-3], db_path=db,
                                           codes=["000001", "000003", "000004"], rebuild=False).errors
    fetch = source.query_history_k_data_plus

    def lagging(*a, **kw):
        reply = fetch(*a, **kw)
        reply.rows = reply.rows[:-1]
        return reply

    source.query_history_k_data_plus = lagging
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: ["000001"])
    monkeypatch.setattr(history, "rebuild_historical_emotion", lambda **kw: pytest.fail("stale rollups"))

    def partial(**kw):
        assert "000001" in kw["codes"]
        with get_history_connection(db) as conn:
            conn.executemany("""
                INSERT INTO daily_bars(trade_date,code,open,high,low,close,volume,amount,tradestatus)
                VALUES (?, ?,10,10,10,10,100,1000,1)""", [(dates[-1], c) for c in ["000003", "000004"]])
        return history.DailyTxSyncReport(bars_written=2)

    monkeypatch.setattr(history, "sync_daily_bars_today_tx", partial)
    result = history.sync_recent_gap_smart(target_date=dates[-1], recent_trade_dates=dates[-4:], db_path=db,
                                            market_db_path=db.with_suffix(".db"))
    assert result.errors and dates[-1] in result.missing_dates_after
    assert result.bs_bars_written == 1 and result.tx_bars_written == 2


@pytest.mark.parametrize("symbols,expected", [(["510300"], []), (["510300", "000001"], ["000001"])])
def test_trade_scope_never_falls_back_to_market(scoped, monkeypatch, symbols, expected):
    db, _, _, _ = scoped
    monkeypatch.setattr(pipeline, "load_trade_executions", lambda **kw: pd.DataFrame({"code": symbols}))
    backfill = Mock(return_value=history.HistorySyncReport())
    monkeypatch.setattr(pipeline, "sync_baostock_history", backfill)
    options = pipeline.PipelineOptions(sync_eod=False, history_mode="trades_only", sync_concepts=False,
                                       refresh_trades=False)
    report = pipeline.run_unified_sync_pipeline(options, db_path=db.with_suffix(".db"), history_db_path=db)
    assert report.all_ok
    assert (backfill.call_args.kwargs["codes"] if backfill.called else []) == expected


@pytest.mark.parametrize("mode", ["--smart-gap", "--today-tx", "--trades-only", "--rebuild-only"])
@pytest.mark.parametrize("codes", ["", "000001"])
def test_code_argument_cannot_be_ignored_by_other_modes(monkeypatch, mode, codes):
    for name in ("sync_baostock_history", "sync_recent_gap_smart", "sync_daily_bars_today_tx",
                 "rebuild_historical_emotion"):
        monkeypatch.setattr(history, name, lambda **kw: pytest.fail("scope was ignored"))
    monkeypatch.setattr("sys.argv", ["history_sync", "--codes", codes, mode])
    with pytest.raises(SystemExit, match="2"):
        history.main()


def test_offline_calendar_includes_interior_covered_dates(scoped, monkeypatch):
    db, source, dates, _ = scoped
    assert not history.sync_baostock_history(lookback_days=4, end_date=dates[-1], db_path=db).errors
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date=? AND code!='000001'", [dates[-3]])
        conn.execute("DELETE FROM daily_bars WHERE trade_date=? AND code='000001'", [dates[-2]])
    history.rebuild_historical_emotion(db)
    monkeypatch.setattr(history, "get_recent_trade_dates", Mock(side_effect=OSError))
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: ["000001"])
    source.requests.clear()
    result = history.sync_recent_gap_smart(target_date=dates[-1], db_path=db, market_db_path=db.with_suffix(".db"))
    assert not result.errors and source.requests == [("sz.000001", source.days[-2], source.days[-2])]


@pytest.mark.parametrize("interrupted", [False, True])
def test_interrupted_active_run_survives_bulk_coverage(scoped, monkeypatch, interrupted):
    db, source, dates, _ = scoped
    days = dates[-4:]
    assert not history.sync_baostock_history(lookback_days=2, end_date=days[1], db_path=db,
                                           codes=[c[3:] for c in source.codes]).errors
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: [c[3:] for c in source.codes])
    monkeypatch.setattr(history, "fetch_tx_spot_bars_batch", lambda *a, **kw: pytest.fail("no holes today"))
    fetch = source.query_history_k_data_plus

    def partial(*a, **kw):
        reply = fetch(*a, **kw)
        if a[0] == source.codes[-1]:
            reply.rows = reply.rows[1:]
        return reply

    def run():
        return history.sync_recent_gap_smart(target_date=days[-1], recent_trade_dates=days,
                                             db_path=db, market_db_path=db.with_suffix(".db"))

    source.query_history_k_data_plus = partial
    if interrupted:
        flush = history._flush_baostock_batch

        def power_cut(*a, **kw):
            flush(*a, **kw)
            raise InterruptedError

        monkeypatch.setattr(history, "_flush_baostock_batch", power_cut)
        with pytest.raises(InterruptedError):
            run()
        monkeypatch.setattr(history, "_flush_baostock_batch", flush)
    else:
        failed = run()
        assert failed.errors and failed.missing_dates_after == [days[-2]]
    source.requests.clear()
    source.query_history_k_data_plus = fetch
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: [])
    result = run()
    assert not result.errors and result.bs_active_stocks_synced == 1 and result.rebuilt_days
    assert source.requests == [(source.codes[-1], source.days[-2], source.days[-2])]
    assert run().strategy_tier == "up_to_date" and len(source.requests) == 1
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM smart_gap_pending").fetchone()[0] == 0


@pytest.mark.parametrize("dates_arg", ["start_date", "lookback_days"])
def test_scoped_requested_rollup_resumes_after_bars_already_committed(scoped, monkeypatch, dates_arg):
    db, source, days, _ = scoped
    options = {dates_arg: days[-3] if dates_arg == "start_date" else 3}

    def run():
        return history.sync_baostock_history(**options, codes=["000001"], end_date=days[-1], db_path=db,
                                             market_db_path=db.with_suffix(".db"), rebuild=True)

    with monkeypatch.context() as patch:
        patch.setattr(history, "rebuild_historical_emotion", Mock(side_effect=InterruptedError))
        with pytest.raises(InterruptedError):
            run()
    source.requests.clear()
    result = run()
    assert result.rebuilt_days == 3 and not result.errors and not result.bars_written and not source.requests
    with get_history_connection(db, read_only=True) as conn:
        for table in ("hist_market_daily", "hist_industry_daily"):
            assert conn.execute(f"SELECT COUNT(DISTINCT trade_date) FROM {table}").fetchone()[0] == 3
    assert run().rebuilt_days == 0
    assert not source.requests
