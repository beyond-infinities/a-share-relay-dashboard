"""Offline regression tests for interrupted market history jobs."""
from contextlib import nullcontext
from dataclasses import replace
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pandas as pd
import pytest

from src import history_sync as history, pipeline
from src.experience_sync import PRESETS
from src.storage import duckdb_bars, duckdb_connection, duckdb_core
from src.sync_jobs import _lock_stores


def test_sync_reservation_blocks_only_external_history_connections(tmp_path):
    path = tmp_path / "reserved.duckdb"
    other = tmp_path / "other.duckdb"
    for store in (path, other):
        duckdb_core.init_history_db(store)
    child = """
import sys
from src.storage.duckdb_core import get_history_connection, HistoryBusyError
for path in sys.argv[1:]:
    try:
        with get_history_connection(path, read_only=True) as db:
            print(db.execute('select 1').fetchone()[0])
    except HistoryBusyError:
        print('busy')
"""
    def probe():
        return subprocess.check_output(
            [sys.executable, "-B", "-c", child, str(path), str(other)], text=True, timeout=30
        ).splitlines()

    with _lock_stores(path):
        with duckdb_core.get_history_connection(path, read_only=True) as db:
            assert db.execute("select 2").fetchone()[0] == 2
        assert probe() == ["busy", "1"]
    assert probe() == ["1", "1"]
    assert not other.with_name(other.name + ".sync.lock").exists()
    with pytest.raises(duckdb.Error):
        with duckdb_core.get_history_connection(tmp_path / "absent" / "empty.duckdb", read_only=True):
            pytest.fail("must not open missing DB")
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("release", [True, False])
def test_prior_reader_short_and_persistent_conflict(tmp_path, monkeypatch, release):
    path = tmp_path / "live.duckdb"
    with duckdb_core.get_history_connection(path) as db:
        db.execute("create table marker as select 1 n")
    child = """
import duckdb, sys
with duckdb.connect(sys.argv[1], read_only=True) as db:
    print(db.execute('select n from marker').fetchone()[0], flush=True)
    sys.stdin.readline()
"""
    calls = []
    connect = duckdb.connect
    with subprocess.Popen([sys.executable, "-B", "-c", child, str(path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as reader:
        try:
            assert reader.stdout.readline().strip() == "1"

            def open_file(*args, **kwargs):
                calls.append(kwargs["read_only"])
                try:
                    return connect(*args, **kwargs)
                except duckdb.IOException:
                    if release:
                        reader.communicate("\n", timeout=10)
                    raise

            monkeypatch.setattr(duckdb_connection.duckdb, "connect", open_file)
            # Keep the file conflict real. Control only the backoff clock so a
            # slow first open under parallel CI cannot exhaust the test budget.
            delays = []
            monkeypatch.setattr(duckdb_connection, "time", SimpleNamespace(
                monotonic=lambda: sum(delays), sleep=delays.append,
            ))
            monkeypatch.setattr(duckdb_connection, "_WRITE_WAIT_SECONDS", 0.1)
            with _lock_stores(path):
                if release:
                    with duckdb_core.get_history_connection(path) as db:
                        db.execute("insert into marker values (2)")
                else:
                    with pytest.raises(duckdb_core.HistoryBusyError) as exc:
                        with duckdb_core.get_history_connection(path):
                            pytest.fail("conflicting writer")
                    assert str(path) not in str(exc.value)
                assert sum(delays) == pytest.approx(0.05 if release else 0.1)
                assert len(calls) == len(delays) + 1 and not any(calls)
        finally:
            if reader.poll() is None:
                reader.communicate("\n", timeout=10)
    with duckdb_core.get_history_connection(path, read_only=True) as db:
        assert db.execute("select count(*) from marker").fetchone()[0] == 1 + int(release)


def test_no_retry_on_invalid_file_or_after_sql_started(tmp_path, monkeypatch):
    path = tmp_path / "bad.duckdb"
    connect = Mock(side_effect=duckdb.IOException("Cannot open file: permission denied"))
    with monkeypatch.context() as m:
        m.setattr(duckdb_connection.duckdb, "connect", connect)
        with pytest.raises(duckdb.IOException, match="permission denied"):
            with duckdb_core.get_history_connection(path):
                pytest.fail("invalid")
    connect.assert_called_once()
    once = Mock(wraps=duckdb.connect)
    monkeypatch.setattr(duckdb_connection.duckdb, "connect", once)
    with pytest.raises(duckdb.IOException, match="held"):
        with duckdb_core.get_history_connection(path):
            raise duckdb.IOException("Conflicting lock is held")
    once.assert_called_once()


@pytest.fixture()
def market(tmp_path, monkeypatch):
    db = tmp_path / "batch.duckdb"
    codes = ["000001", "000002", "000003"]
    meta = pd.DataFrame(dict(code=codes, bs_code=["sz." + c for c in codes], name=codes))
    meta.attrs["market_date"] = "20261218"
    requested = []
    responses = {c: ["20261217", "20261218"] for c in codes}

    def query(bc, *args, **kw):
        code = bc.split(".")[1]
        requested.append(code)
        first, last = (kw[k].replace("-", "") for k in ("start_date", "end_date"))
        return SimpleNamespace(error_code="0", code=bc, days=[d for d in responses[code] if first <= d <= last])

    def table(reply):
        return pd.DataFrame([dict(date=d, code=reply.code, open=10, high=10, low=10, close=10, preclose=10,
                                  volume=100, amount=1000, turn=1, pctChg=0, isST=0, tradestatus=1)
                             for d in reply.days])

    monkeypatch.setattr(history, "baostock_session", lambda **kw: nullcontext(SimpleNamespace(query_history_k_data_plus=query)))
    monkeypatch.setattr(history, "_fetch_bs_table", table)
    monkeypatch.setattr(history, "trading_window", lambda *a: ["20261217", "20261218"])
    monkeypatch.setattr("src.daily_coverage._listing_dates", lambda *a: {})
    monkeypatch.setattr(history, "sync_stock_meta", lambda **kw: meta)
    real_rebuild = history.rebuild_historical_emotion
    rebuild = Mock(return_value=2)
    monkeypatch.setattr(history, "rebuild_historical_emotion", rebuild)

    def run(path=db):
        return history.sync_baostock_history(
            lookback_days=30, end_date="20261219", batch_size=1,
            db_path=path, market_db_path=tmp_path / "empty.db",
        )
    return SimpleNamespace(db=db, requested=requested, responses=responses, rebuild=rebuild, run=run,
                           real_rebuild=real_rebuild, codes=codes)


@pytest.mark.parametrize("after", [1, 2, 3])
def test_committed_batch_interruption_resumes_like_clean_replay(market, monkeypatch, after):
    """A lost acknowledgement is resolved by coverage, never a second download."""
    original = history._flush_baostock_batch
    committed = []

    def interrupt(*args, **kwargs):
        written = original(*args, **kwargs)
        committed.append(written)
        if len(committed) == after:
            raise RuntimeError("lost receipt")
        return written

    market.rebuild.side_effect = market.real_rebuild
    with monkeypatch.context() as patch:
        patch.setattr(history, "_flush_baostock_batch", interrupt)
        with pytest.raises(RuntimeError, match="lost receipt"):
            market.run()
    assert committed == [2] * after and market.requested == market.codes[:after]
    market.rebuild.assert_not_called()
    resumed = market.run()
    assert not resumed.errors and market.requested == market.codes
    assert resumed.skipped_stocks == after and resumed.bars_written == 2 * (3 - after)

    def facts(path):
        with duckdb_core.get_history_connection(path, read_only=True) as db:
            bars = db.execute("SELECT code,trade_date,close,preclose,tradestatus,is_zt,lianban_count "
                              "FROM daily_bars ORDER BY 1,2").fetchall()
            daily = db.execute("SELECT trade_date,total_amount,zt_count,emotion_score "
                               "FROM hist_market_daily ORDER BY 1").fetchall()
            industries = db.execute("SELECT trade_date,industry,total_amount,zt_count,rank_by_zt "
                                    "FROM hist_industry_daily ORDER BY 1,2").fetchall()
        return bars, daily, industries, history.load_sync_checkpoints(path)

    clean = market.db.with_name("clean.duckdb")
    market.requested.clear()
    replay = market.run(clean)
    assert not replay.errors and market.requested == market.codes
    left, right = facts(market.db), facts(clean)
    assert len(left[0]) == 6 and len(left[1]) == 2 and left[2] and left == right
    market.requested.clear()
    repeat = market.run()
    assert not repeat.errors and not repeat.bars_written and not market.requested
    assert facts(market.db) == left


def test_recheck_original_roster_even_if_only_one_candidate_needed_fetch(market, monkeypatch):
    market.responses["000003"] = ["20261217"]
    assert market.run().errors
    market.requested.clear()
    market.responses["000003"] = ["20261217", "20261218"]
    original = history._flush_baostock_batch

    def lose_previously_complete_row(*args, **kwargs):
        count = original(*args, **kwargs)
        with duckdb_core.get_history_connection(market.db) as db:
            db.execute("DELETE FROM daily_bars WHERE code='000001' AND trade_date='20261217'")
        return count

    with monkeypatch.context() as patch:
        patch.setattr(history, "_flush_baostock_batch", lose_previously_complete_row)
        report = market.run()
    assert market.requested == ["000003"] and report.errors and report.missing_dates == ["20261217"]
    market.rebuild.assert_not_called()
    market.requested.clear()
    assert not market.run().errors and market.requested == ["000001"]


def test_failed_batch_rolls_back_then_resumes_only_missing_stocks(market, monkeypatch):
    original = duckdb_bars._write_checkpoints

    def fail_second(conn, checkpoints):
        original(conn, checkpoints)
        if checkpoints[0][0] == market.codes[1]:
            raise RuntimeError("interrupted")

    with monkeypatch.context() as m:
        m.setattr(duckdb_bars, "_write_checkpoints", fail_second)
        with pytest.raises(RuntimeError, match="interrupted"):
            market.run()
    market.rebuild.assert_not_called()
    assert history.load_sync_checkpoints(market.db) == {"000001": "20261218"}
    with duckdb_core.get_history_connection(market.db, read_only=True) as db:
        assert db.execute("select distinct code from daily_bars").fetchall() == [("000001",)]
    market.requested.clear()
    report = market.run()
    assert not report.errors and report.skipped_stocks == 1 and report.bars_written == 4
    assert market.requested == market.codes[1:]
    market.rebuild.assert_called_once()


@pytest.mark.parametrize("received", [[], ["20261217"]])
def test_latest_session_must_cover_roster_even_above_bulk_threshold(market, received):
    market.responses["000003"] = received
    report = market.run()
    assert report.errors
    assert report.missing_dates == (["20261218"] if received else ["20261217", "20261218"])
    market.rebuild.assert_not_called()
    market.responses["000003"] = ["20261217", "20261218"]
    market.requested.clear()
    assert not market.run().errors
    assert market.requested == ["000003"]
    market.rebuild.assert_called_once()


def test_stale_source_for_every_stock_does_not_shift_target(market):
    for code in market.codes:
        market.responses[code] = ["20261217"]
    report = market.run()
    assert report.missing_dates == ["20261218"] and report.errors
    market.rebuild.assert_not_called()


@pytest.mark.parametrize("has_old_summary", [True, False])
def test_recover_after_final_batch_before_aggregate(market, has_old_summary):
    if has_old_summary:
        duckdb_core.init_history_db(market.db)
        with duckdb_core.get_history_connection(market.db) as db:
            db.execute("""insert into daily_bars (trade_date, code, amount)
                          values ('20261217', '000001', 7), ('20261218', '000001', 8)""")
        assert market.real_rebuild(db_path=market.db) == 2
    market.rebuild.side_effect = duckdb_core.HistoryBusyError("busy")
    with pytest.raises(duckdb_core.HistoryBusyError):
        market.run()
    market.requested.clear()
    market.rebuild.side_effect = market.real_rebuild
    report = market.run()
    assert not market.requested and report.skipped_stocks == len(market.codes)
    assert not report.errors and report.rebuilt_days == 2 and not report.bars_written
    assert market.rebuild.call_args.kwargs["incremental_days"] == 30
    with duckdb_core.get_history_connection(market.db, read_only=True) as db:
        for table in ("hist_market_daily", "hist_industry_daily"):
            assert db.execute(f"select trade_date, total_amount from {table} order by 1").fetchall() == [
                ("20261217", 3000.0), ("20261218", 3000.0),
            ]


def test_explicit_history_window_is_checked_before_recent_limit(market):
    assert not market.run().errors
    market.requested.clear()
    with duckdb_core.get_history_connection(market.db) as db:
        db.execute("""insert into daily_bars (trade_date, code)
                      select strftime(date '2026-12-19' + cast(i as integer), '%Y%m%d'), code
                      from range(1,81) t(i) cross join (select distinct code from daily_bars)""")
    report = market.run()
    assert not report.missing_dates and not report.errors and not market.requested
    assert market.rebuild.call_args.kwargs["incremental_days"] >= 82
    assert history.detect_daily_bars_gap(
        target_date="20261218", db_path=market.db, market_db_path=market.db.with_suffix(".db"),
    ).today_covered


@pytest.mark.parametrize("target_count", [0, 1, 2])
@pytest.mark.parametrize("reason", ["partial_batch_failure", "intraday_quote_timestamp"])
def test_partial_tx_after_active_backfill_never_triggers_aggregates(market, monkeypatch, target_count, reason):
    duckdb_core.init_history_db(market.db)
    with duckdb_core.get_history_connection(market.db) as db:
        db.executemany("insert into stock_meta (code, bs_code, updated_at) values (?, ?, 'test')",
                       [(c, "sz." + c) for c in market.codes])
    active = market.codes[:max(1, target_count)]
    if not target_count:
        market.responses["000001"] = ["20261217"]
    monkeypatch.setattr(history, "get_recent_trade_dates", lambda **kw: ["20261217", "20261218"])
    monkeypatch.setattr(history, "collect_active_core_codes", lambda **kw: active)
    errors = ["failed"] if reason == "partial_batch_failure" else []
    tx = Mock(return_value=history.DailyTxSyncReport(skipped_reason=reason, errors=errors))
    monkeypatch.setattr(history, "sync_daily_bars_today_tx", tx)
    for name in ("collect_recent_active_codes", "sync_f10_incremental_concepts", "rebuild_concept_daily",
                 "refresh_trade_round_trips"):
        monkeypatch.setattr(pipeline, name, lambda *a, **kw: pytest.fail("dependent stage ran"))
    result = pipeline.run_unified_sync_pipeline(
        replace(PRESETS["daily"], sync_eod=False), db_path=market.db.with_suffix(".db"), history_db_path=market.db,
    )
    assert not result.all_ok and result.errors and not result.steps[0].ok
    assert result.steps[0].metrics["bs_bars_written"] == (2 * target_count or 1)
    assert result.steps[0].metrics["missing_dates"] == ([] if target_count == 2 else ["20261218"])
    assert [s.metrics.get("blocked_by") for s in result.steps[1:]] == ["history", "history"]
    assert tx.call_args.kwargs["rebuild_emotion"] is False
    assert history.load_sync_checkpoints(market.db) == dict.fromkeys(active, "20261218" if target_count else "20261217")
    market.rebuild.assert_not_called()
    if target_count:
        market.requested.clear()
        retry = pipeline.run_unified_sync_pipeline(
            replace(PRESETS["daily"], sync_eod=False), db_path=market.db.with_suffix(".db"), history_db_path=market.db,
        )
        assert not retry.all_ok and [s.metrics.get("blocked_by") for s in retry.steps[1:]] == ["history", "history"]
        assert tx.call_count == 2 and tx.call_args.kwargs["codes"] == market.codes[target_count:]
        assert not market.requested
        market.rebuild.assert_not_called()


def test_smart_resume_restores_both_rollups_without_redownloading(market, monkeypatch):
    assert not market.run().errors
    with duckdb_core.get_history_connection(market.db) as db:
        db.executemany("insert into stock_meta (code, bs_code, updated_at) values (?, ?, 'test')",
                       [(c, "sz." + c) for c in market.codes])
    market.requested.clear()
    market.rebuild.reset_mock()
    tx = Mock(side_effect=AssertionError("snapshot already committed"))
    monkeypatch.setattr(history, "sync_daily_bars_today_tx", tx)

    def resume():
        return history.sync_recent_gap_smart(
            target_date="20261218", recent_trade_dates=["20261217", "20261218"],
            db_path=market.db, market_db_path=market.db.with_suffix(".db"), force_intraday=True,
        )

    # A count returned without replacing the tables must not report success.
    assert resume().errors
    market.rebuild.side_effect = market.real_rebuild
    assert resume().rebuilt_days == 2
    with duckdb_core.get_history_connection(market.db) as db:
        db.execute("update hist_industry_daily set total_amount=7 where trade_date='20261218'")
    recovered = resume()
    assert not recovered.errors and recovered.rebuilt_days == 2
    current = resume()
    assert not current.errors and not current.rebuilt_days and current.strategy_tier == "up_to_date"
    assert market.rebuild.call_count == 3 and not market.requested
    tx.assert_not_called()


@pytest.mark.parametrize("task", ["evening", "deep"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_daily_failure_blocks_all_dependants(tmp_path, monkeypatch, task, interrupted):
    rep = history.HistorySyncReport(total_stocks=3, synced_stocks=2, bars_written=4,
                                    errors=["incomplete"], missing_dates=["20261218"])
    failure = duckdb_core.HistoryBusyError(duckdb_core.BUSY_MESSAGE)
    monkeypatch.setattr(pipeline, "sync_baostock_history", Mock(return_value=rep, side_effect=failure if interrupted else None))
    for name in ("collect_recent_active_codes", "sync_f10_incremental_concepts", "rebuild_concept_daily",
                 "build_theme_waves_and_dragons", "sync_pruned_5m_bars", "refresh_trade_round_trips"):
        monkeypatch.setattr(pipeline, name, lambda *a, **kw: pytest.fail("dependent stage ran"))
    opts = replace(PRESETS[task], sync_eod=False, sync_5m=True)
    events = []
    result = pipeline.run_unified_sync_pipeline(
        opts, db_path=tmp_path / "market.db", history_db_path=tmp_path / "history.duckdb",
        status_cb=lambda stage, *rest: events.append(stage),
    )
    assert not result.all_ok and len(result.errors) == 1 and events[-1] == "未完成"
    assert not result.steps[0].ok
    assert [s.metrics.get("blocked_by") for s in result.steps[1:]] == ["history"] * 3
    if not interrupted:
        assert result.steps[0].metrics["missing_dates"] == ["20261218"]
