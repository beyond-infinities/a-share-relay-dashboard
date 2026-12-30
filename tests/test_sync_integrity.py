"""Offline integration checks for the daily calendar, recovery, snapshots and transfer scope."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import socket
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src import history_sync as history, job_logger, pipeline
from src.common.baostock_client import LoginFailed, SourceUnavailable, checked_table, read_with_retry
from src.data_readiness import evaluate_data_readiness
from src.experience_sync import _job
from src.storage.duckdb_core import get_history_connection
from src.sync import SyncResult
from src.sync_meter import estimate_daily_mb, measure_history, monitor_baostock, transfer_label


class Cursor:
    def __init__(self, fields, rows, *, end="0"):
        self.fields = fields.split(",")
        self.rows = rows
        self.end = end
        self.error_code = "0"
        self.i = 0

    def next(self):
        if self.i < len(self.rows):
            return True
        self.error_code = self.end
        return False

    def get_row_data(self):
        self.i += 1
        return self.rows[self.i - 1]


@pytest.mark.parametrize("at,bound,last", [
    ("2026-12-21 08:00", "20261220", "20261218"),
    ("2026-12-21 14:59", "20261220", "20261218"),
    ("2026-12-21 15:00", "20261221", "20261221"),
    ("2026-12-20 17:00", "20261220", "20261218"),
    ("2026-12-22 10:00", "20261221", "20261221"),
])
def test_evening_uses_one_closed_session_even_across_midnight(tmp_path, monkeypatch, at, bound, last):
    clock = Mock(side_effect=[datetime.fromisoformat(at)])
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == timezone(timedelta(hours=8))
            return clock()

    monkeypatch.setattr(pipeline, "datetime", Frozen)
    days = pd.bdate_range(end=bound, periods=3).strftime("%Y%m%d").tolist()
    calendar = Mock(return_value=days)
    pools = Mock(return_value=SyncResult(skipped_dates=days))
    index = Mock(return_value=(4, []))
    adjusted = Mock(return_value=(1, 45))
    daily = Mock(return_value=history.HistorySyncReport())
    for name, fn in [
        ("get_recent_trade_dates", calendar), ("sync_trade_dates", pools),
        ("sync_benchmark_indices", index), ("sync_anomaly_candidates_qfq", adjusted),
        ("sync_baostock_history", daily),
    ]:
        monkeypatch.setattr(pipeline, name, fn)
    options = pipeline.PipelineOptions(eod_days=3, history_mode="recent_n_days",
                                       sync_concepts=False, refresh_trades=False)
    report = pipeline.run_unified_sync_pipeline(
        options, bypass_proxy=True, db_path=tmp_path / "m.db", history_db_path=tmp_path / "h.duckdb")
    assert report.all_ok and clock.call_count == 1
    calendar.assert_called_once_with(count=3, end_date=bound, bypass_proxy=True)
    assert pools.call_args.kwargs["dates"] == days
    assert index.call_args.kwargs["end_date"] == adjusted.call_args.kwargs["as_of_date"] == last
    assert daily.call_args.kwargs["end_date"] == bound
    assert daily.call_args.kwargs["expected_session"] == last
    assert daily.call_args.kwargs["requested_dates"] == days


class Source:
    days = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-17", "2026-12-18"]

    def __init__(self, n=2):
        self.codes = [f"sz.{i:06d}" for i in range(1, n + 1)]
        self.requests = []
        self.logout = Mock()
        self.login = Mock(return_value=SimpleNamespace(error_code="0"))

    def query_trade_dates(self, start_date, end_date):
        dates = pd.date_range(start_date, end_date).strftime("%Y-%m-%d")
        return Cursor("calendar_date,is_trading_day", [[d, str(int(d in self.days))] for d in dates])

    def query_stock_industry(self):
        return Cursor("code,industry", [[c, "示例"] for c in self.codes])

    def query_all_stock(self, day):
        assert day == self.days[-1]
        return Cursor("code,code_name", [[c, c] for c in self.codes])

    def query_stock_basic(self, code):
        return Cursor("code,ipoDate,outDate", [
            [c, self.days[2] if c == self.codes[1] else "2010-01-01", ""]
            for c in self.codes if not code or c == code
        ])

    def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
        assert (frequency, adjustflag) == ("d", "3")
        self.requests.append((code, start_date, end_date))
        rows = []
        for i, day in enumerate(self.days):
            if not start_date <= day <= end_date:
                continue
            status = "0" if code == self.codes[1] and i == 3 else "1"
            qty = 100 if status == "1" else 0
            rows.append([day, code, 10, 11, 10, 11, 10, qty, qty * 10, 1, 10, "0", status])
        return Cursor(fields, rows)


@pytest.fixture
def market(tmp_path, monkeypatch):
    source = Source()
    db = tmp_path / "trial.duckdb"
    monkeypatch.setattr(history, "baostock_session", lambda **kw: nullcontext(source))

    def run(**extra):
        return history.sync_baostock_history(
            lookback_days=5, end_date="20261218", db_path=db, market_db_path=tmp_path / "market.db",
            **extra,
        )

    return source, db, run


def test_bulk_rejects_unknown_st_before_overwriting_confirmed_labels(market):
    source, db, run = market
    original = source.query_history_k_data_plus
    flag = "1"

    def reply(*args, **kwargs):
        cursor = original(*args, **kwargs)
        if args[0] == source.codes[0]:
            cursor.rows[-1][11] = flag
            cursor.rows[-1][5] = 10.50
        return cursor

    source.query_history_k_data_plus = reply
    assert not run().errors

    def read():
        with get_history_connection(db, read_only=True) as conn:
            return conn.execute("""
                SELECT is_st, is_zt, price_revision, revision, last_synced_date
                FROM daily_bars JOIN daily_bar_availability USING (code,trade_date)
                JOIN sync_checkpoint USING (code)
                WHERE code='000001' AND trade_date='20261218'
            """).fetchone()

    before = read()
    assert before[:2] == (1, 1)
    flag = "?"
    assert run(repair_gaps=True).errors
    assert read() == before


def test_session_disagreement_stops_before_stock_queries(market):
    source, db, run = market
    with pytest.raises(ValueError, match="末日冲突"):
        run(expected_session="20261217", requested_dates=["20261217"])
    assert not source.requests


def test_evening_rejects_existing_newer_prices(market, tmp_path, monkeypatch):
    _, db, run = market
    assert not run().errors
    monkeypatch.setattr(pipeline, "_closed_day_bound", lambda: "20261217")
    monkeypatch.setattr(pipeline, "get_recent_trade_dates", lambda **kw: ["20261217"])
    monkeypatch.setattr(pipeline, "sync_trade_dates", lambda **kw: pytest.fail("unexpected write"))
    result = pipeline.run_unified_sync_pipeline(
        pipeline.PipelineOptions(history_mode="recent_n_days"), bypass_proxy=True,
        db_path=tmp_path / "market.db", history_db_path=db)
    assert not result.all_ok and "本地行情晚于" in result.errors[0]


def test_evening_calendar_failure_stops_before_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "_closed_day_bound", lambda: "20261218")
    monkeypatch.setattr(pipeline, "get_recent_trade_dates", lambda **kw: ["20261218", "20261219", "20261221"])
    monkeypatch.setattr(pipeline, "sync_trade_dates", lambda **kw: pytest.fail("unexpected write"))
    monkeypatch.setattr(pipeline, "sync_baostock_history", lambda **kw: pytest.fail("unexpected write"))
    result = pipeline.run_unified_sync_pipeline(
        pipeline.PipelineOptions(eod_days=3, history_mode="recent_n_days"), bypass_proxy=True, db_path=tmp_path / "m.db",
        history_db_path=tmp_path / "h.duckdb")
    assert not result.all_ok and "已收盘" in result.errors[0]


def test_disjoint_gaps_ipo_suspension_and_whole_day_loss(market):
    source, db, run = market
    days = source.days
    a, b = source.codes
    first = run()
    assert not first.errors and first.fetched_rows == first.bars_written == 8
    assert source.requests == [(a, days[0], days[4]), (b, days[2], days[4])]
    source.requests.clear()
    again = run()
    assert not again.errors and not source.requests and again.skipped_stocks == 2
    with get_history_connection(db) as conn:
        conn.execute("""DELETE FROM daily_bars WHERE trade_date = '20261217'
                     OR (code='000001' AND trade_date='20261214')""")
        conn.execute("UPDATE daily_bars SET lianban_count=0 WHERE code='000001' AND trade_date >= '20261215'")
    assert set(history.load_sync_checkpoints(db).values()) == {"20261218"}
    result = run()
    assert source.requests == [(a, days[1], days[1]), (a, days[3], days[3]), (b, days[3], days[3])]
    assert result.fetched_rows == 3 and result.overlap_rows == 0 and not result.errors
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT lianban_count FROM daily_bars WHERE code='000001' ORDER BY trade_date").fetchall() == [
            (1,), (2,), (3,), (4,), (5,),
        ]


@pytest.mark.parametrize("broken", ["industry", "roster", "silent_tail", "calendar", "wrong_day"])
def test_bad_directory_never_mutates_verified_rows(market, broken):
    source, db, run = market
    assert not run().errors
    source.requests.clear()
    source.query_stock_industry = lambda: Cursor("code,industry", [[source.codes[0], "不应写入"]],
                                                 end="10002007" if broken == "industry" else "0")

    def roster(day):
        cur = Cursor("code,code_name", [[source.codes[0], "不应写入"]], end="10002007" if broken == "roster" else "0")
        if broken == "silent_tail":
            cur.data, cur.per_page_count = cur.rows, "1"
        if broken == "wrong_day":
            cur.day = source.days[1]
        return cur

    source.query_all_stock = roster
    if broken == "calendar":
        source.query_trade_dates = lambda **kw: Cursor("calendar_date,is_trading_day", [[source.days[0], "1"]])
    with pytest.raises((SourceUnavailable, ValueError)):
        run(repair_gaps=True)
    assert not source.requests
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT DISTINCT industry FROM stock_meta").fetchall() == [("示例",)]
        assert conn.execute("SELECT count(*) FROM daily_bars").fetchone()[0] == 8


def test_unconfirmed_cursor_first_last_and_login():
    first = Cursor("a", [["old"]])
    first.error_code = "10002007"
    good = Cursor("a", [["x"], ["y"], ["z"]])
    good.data, good.per_page_count, good.cur_page_num = [["z"]], "2", "2"
    source = Source()
    query = Mock(side_effect=[first, good])
    assert read_with_retry(source, query).a.tolist() == ["x", "y", "z"]
    assert source.login.call_count == 1
    good.i, good.cur_page_num = 0, "3"
    with pytest.raises(SourceUnavailable):
        checked_table(good)
    source.login.return_value.error_code = "10002007"
    with pytest.raises(LoginFailed):
        read_with_retry(source, lambda: first)


@pytest.mark.parametrize("login_ok", [True, False])
def test_stop_outage_without_losing_first_batch(market, login_ok):
    source, db, run = market
    source.codes = Source(n=18).codes
    original = source.query_history_k_data_plus

    def read(code, *args, **kwargs):
        if code == source.codes[0]:
            return original(code, *args, **kwargs)
        raise TimeoutError()

    if not login_ok:
        source.login.return_value.error_code = "10002007"
    source.query_history_k_data_plus = Mock(side_effect=read)
    failure = run()
    assert failure.stopped_early and failure.errors and not failure.rebuilt_days
    assert source.query_history_k_data_plus.call_count == (7 if login_ok else 2)
    assert history.load_sync_checkpoints(db) == {"000001": "20261218"}
    source.requests.clear()
    source.query_history_k_data_plus = original
    source.login.return_value.error_code = "0"
    resume = run()
    assert not resume.errors and resume.skipped_stocks == 1
    assert not any(req[0] == source.codes[0] for req in source.requests)


def test_force_refresh_missing_and_malformed_rows_never_claim_success(market):
    source, db, run = market
    assert not run().errors
    original = source.query_history_k_data_plus

    def partial(*args, **kwargs):
        cursor = original(*args, **kwargs)
        if args[0] == source.codes[0]:
            cursor.rows[-1][5] = "NaN"
        else:
            cursor.rows.pop()
        return cursor

    source.query_history_k_data_plus = partial
    result = run(repair_gaps=True)
    assert len(result.errors) == 2 and result.rebuilt_days == 0
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT min(close),count(*) FROM daily_bars").fetchone() == (11, 8)


def test_explicit_repair_and_as_of_diagnostics(market):
    _, db, run = market
    assert not run().errors
    with get_history_connection(db) as conn:
        conn.execute("UPDATE daily_bars SET is_dt=1 WHERE trade_date='20261217' AND code='000001'")
        conn.execute("DELETE FROM hist_market_daily WHERE trade_date='20261218'")
        conn.execute("""INSERT INTO daily_bars (trade_date,code)
            SELECT strftime(date '2026-12-19' + cast(i AS integer), '%Y%m%d'), '000001' FROM range(80) t(i)""")
    ready = evaluate_data_readiness(db_path=db.with_suffix(".db"), history_db_path=db, target_date="20261218")
    assert ready.gap_status.today_covered and ready.gap_status.bulk_max_date == "20261218"
    assert ready.metrics.rebuilt_emotion_max_date == "20261217"
    with get_history_connection(db) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > '20261218'")
    history.rebuild_historical_emotion(db, incremental_days=2, reconcile_from="20261217")
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT sum(is_dt),count(*) FROM daily_bars").fetchone() == (0, 8)
        assert conn.execute("SELECT count(*) FROM hist_market_daily").fetchone()[0] == 5


def test_unreadable_counter_is_not_zero_but_real_zero_is_verified(tmp_path):
    sql, hist = tmp_path / "incomplete.db", tmp_path / "absent.duckdb"
    with sqlite3.connect(sql) as conn:
        conn.execute("CREATE TABLE daily_summary (trade_date TEXT)")
        conn.execute("CREATE TABLE trade_round_trips (n INTEGER)")
    conn.close()
    before = job_logger.capture_db_state_snapshot(sql, hist)
    assert before["market_days"] == 0 and before["trade_executions_count"] is None
    assert before["round_trips_count"] == 0 and before["daily_bars_count"] is None
    assert not hist.exists()
    after = dict(before, market_days=1, daily_bars_count=900, round_trips_count=None)
    delta, summary = job_logger.compute_db_delta(before, after)
    assert set(delta["changes"]) == {"market_days"} and "待核" in summary
    assert {"daily_bars_count", "round_trips_count"} <= set(delta["unavailable"])
    record = job_logger.JobLogRecord("abcdef1234", "title", "failed", "2026-01-01 11:12:13", db_delta=delta)
    assert _job(vars(record))["partial_write"]
    delta.pop("verified_changes")
    legacy = _job(vars(record))
    assert not legacy["partial_write"] and not legacy["delta"] and legacy["unavailable"]


def test_eod_skipped_is_only_success_for_existing_days(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "sync_benchmark_indices", lambda **kw: (0, []))
    monkeypatch.setattr(pipeline, "sync_anomaly_candidates_qfq", lambda **kw: 0)
    result = SyncResult(skipped_dates=["20261218"])
    monkeypatch.setattr(pipeline, "sync_latest_n_days", lambda **kw: result)
    options = pipeline.PipelineOptions(sync_concepts=False, refresh_trades=False)

    def execute():
        return pipeline.run_unified_sync_pipeline(options, db_path=tmp_path / "eod.db",
                                                  history_db_path=tmp_path / "test.duckdb")

    assert execute().all_ok
    result.failed_dates.append("20261218")
    assert not execute().all_ok
    result.failed_dates.clear()
    options.eod_force = True
    assert not execute().all_ok


def test_sdk_socket_timeout_scope_and_measurement(monkeypatch):
    from baostock.util import socketutil

    def fake_connect(self, address):
        return None

    packets = iter([b"response", b""])
    monkeypatch.setattr(socket.socket, "connect", fake_connect)
    monkeypatch.setattr(socket.socket, "sendall", lambda *args: None)
    monkeypatch.setattr(socket.socket, "recv", lambda *args: next(packets))
    previous = socket.getdefaulttimeout()
    with measure_history() as stats, monitor_baostock(3):
        with socketutil.socket.socket() as conn:
            assert conn.gettimeout() == 3 and socket.getdefaulttimeout() == previous
            conn.connect(("local", 0))
            assert conn.send(b"abc") == 3
            assert conn.recv(12) == b"response"
            with pytest.raises(ConnectionResetError):
                conn.recv(12)
            assert conn.fileno() == -1
        with socketutil.socket.socket() as timeout:
            def stall(*args):
                raise TimeoutError()

            monkeypatch.setattr(socket.socket, "recv", stall)
            with pytest.raises(TimeoutError):
                timeout.recv(16)
            assert timeout.fileno() == -1
        assert stats.timeouts == 1
    assert socketutil.socket is socket
    metrics = stats.metrics()
    assert metrics["received_bytes"] == 8 and metrics["sent_bytes"] == 3 and metrics["request_count"] == 1
    assert "50.0%" in transfer_label(dict(traffic=metrics, fetched_rows=2, overlap_rows=1))
    assert not transfer_label(dict(traffic=dict(metrics, sent_bytes="private")))
    assert estimate_daily_mb(5000, 30)[1] < estimate_daily_mb(5000, 250)[1]

@pytest.mark.parametrize("n", [0, 6])
def test_snapshot_errors_or_empty_result_block_pipeline(tmp_path, monkeypatch, n):
    from datetime import datetime
    from src.storage.duckdb_bars import upsert_stock_meta

    db = tmp_path / "quotes.duckdb"
    symbols = [f"{i:06}" for i in range(1, 11)]
    upsert_stock_meta(pd.DataFrame([
        dict(code=c, bs_code="sz." + c, name=c, industry="", board="main", limit_pct=10) for c in symbols
    ]), db)

    def fetch(codes, *, errors_out, **kwargs):
        if n:
            errors_out.append("batch failed")
        return [dict(code=c, trade_date="20261218", quote_hms="150002", open=10, high=11,
                     low=10, close=11, preclose=10, tradestatus=1, volume=100, amount=1100)
                for c in codes[:n]]

    rebuild = Mock()
    refresh = Mock()
    monkeypatch.setattr(history, "rebuild_historical_emotion", rebuild)
    monkeypatch.setattr(history, "fetch_tx_spot_bars_batch", fetch)
    monkeypatch.setattr(pipeline, "refresh_trade_round_trips", refresh)
    monkeypatch.setattr(pipeline, "sync_daily_bars_today_tx", lambda **kw: history.sync_daily_bars_today_tx(
        now_dt=datetime(2026, 12, 18, 17), **kw))
    options = pipeline.PipelineOptions(sync_eod=False, history_mode="today_tx", sync_concepts=False)
    report = pipeline.run_unified_sync_pipeline(options, history_db_path=db, db_path=tmp_path / "market.db")
    assert not report.all_ok and not report.steps[0].ok
    assert report.steps[0].metrics["bars_written"] == n
    assert report.steps[-1].metrics["blocked_by"] == "history"
    refresh.assert_not_called()
    rebuild.assert_not_called()


@pytest.mark.parametrize("arg", ["--smart-gap", "--today-tx", "--days", "success"])
def test_cli_preserves_failure_and_never_attributes_incomplete_history(monkeypatch, arg):
    import sys
    from src import trade_analytics

    refresh = Mock(return_value=0)
    monkeypatch.setattr(trade_analytics, "refresh_trade_round_trips", refresh)
    monkeypatch.setattr(history, "sync_daily_bars_today_tx",
                        lambda **kw: history.DailyTxSyncReport(skipped_reason="no_quotes_returned"))
    monkeypatch.setattr(history, "sync_recent_gap_smart",
                        lambda **kw: history.SmartGapSyncReport(errors=["offline"]))
    monkeypatch.setattr(history, "sync_baostock_history", lambda **kw: history.HistorySyncReport(
        bars_written=1, errors=[] if arg == "success" else ["offline"]))
    argv = [arg] if arg in ("--smart-gap", "--today-tx") else ["--days", "30"]
    monkeypatch.setattr(sys, "argv", ["history_sync", *argv])
    if arg == "success":
        history.main()
        refresh.assert_called_once()
    else:
        with pytest.raises(SystemExit) as err:
            history.main()
        assert err.value.code != 0
        refresh.assert_not_called()


def test_future_rows_do_not_reduce_market_threshold(tmp_path):
    db = tmp_path / "diagnose.duckdb"
    market_db = db.with_suffix(".db")
    history.init_history_db(db)
    with get_history_connection(db) as c:
        c.execute("""INSERT INTO stock_meta (code,bs_code,updated_at)
                     SELECT lpad(i::varchar,6,'0'), 'sz.' || lpad(i::varchar,6,'0'),'test' FROM range(1,11) t(i)""")
        c.execute("INSERT INTO daily_bars (trade_date,code) VALUES ('20261217','000001')")
    for add_future in (False, True):
        if add_future:
            with get_history_connection(db) as c:
                c.execute("INSERT INTO daily_bars (trade_date,code) SELECT '20261218',code FROM stock_meta")
        ready = evaluate_data_readiness(db_path=market_db, history_db_path=db, target_date="20261217")
        actual = history.detect_daily_bars_gap(db_path=db, market_db_path=market_db, target_date="20261217")
        assert not ready.gap_status.today_covered and not actual.today_covered
        assert ready.gap_status.stock_meta_count == actual.stock_meta_count == 10
        assert ready.gap_status.daily_bar_stock_count == actual.daily_bar_stock_count == 1
