"""Validate adjusted snapshots without querying either market source."""
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from src import anomaly_monitor as m, pipeline
from src.experience_sync import _job, _step_issue
from src.storage.duckdb_core import init_history_db, get_history_connection
from src.sync import SyncResult
from tests.test_sync_integrity import Cursor


DAY = "20240112"
CODE = "600001"
PREV = ["2024-01-11", "sh.600001", "12", "1"]


@pytest.fixture
def run(tmp_path, monkeypatch):
    path = tmp_path / "prices.duckdb"
    init_history_db(path)
    with get_history_connection(path) as conn:
        conn.executemany("INSERT INTO daily_bars(trade_date,code,close) VALUES (?, '600001',?)",
                         [("20240111", 10), (DAY, 17)])

    def apply(rows, quote="150000", date=DAY, end="0", cached=None, halted=False, prior_halt=False):
        if prior_halt:
            with get_history_connection(path) as conn:
                conn.execute("INSERT INTO daily_bars(trade_date,code,tradestatus) VALUES ('20240110',?,0)", [CODE])
        if halted:
            with get_history_connection(path) as conn:
                conn.execute("UPDATE daily_bars SET tradestatus=0 WHERE trade_date=?", [DAY])
                conn.execute("INSERT INTO daily_bars(trade_date,code,close) VALUES ('20240110',?,6)", [CODE])
        if cached is not None:
            with get_history_connection(path) as conn:
                conn.execute("INSERT INTO recent_qfq_bars(trade_date,code,close) VALUES (?, ?, ?)",
                             [DAY, CODE, cached])
        source = Mock()
        source.query_history_k_data_plus.side_effect = lambda *a, **k: Cursor(
            "date,code,close,tradestatus", rows, end=end)
        monkeypatch.setattr(m, "baostock_session", lambda **kw: nullcontext(source))
        monkeypatch.setattr(m, "fetch_tx_spot_bars_batch", lambda *a, **k: [
            dict(trade_date=date, code=CODE, close=10., quote_hms=quote)])
        issues = []
        counts = m.sync_anomaly_candidates_qfq(as_of_date=DAY, history_db_path=path,
                                               db_path=tmp_path / "empty.db", issues=issues)
        with get_history_connection(path, read_only=True) as conn:
            stored = conn.execute("SELECT trade_date,close FROM recent_qfq_bars ORDER BY trade_date").fetchall()
        return counts, stored, issues

    return apply


@pytest.mark.parametrize("quote", ["145959", "150000"])
def test_confirmed_adjusted_close_wins(run, quote):
    assert run([PREV, ["2024-01-12", "sh.600001", "11", "1"]], quote) == (
        (1, 2), [("20240111", 12.), (DAY, 11.)], [])


@pytest.mark.parametrize("quote,date", [("145959", DAY), ("", DAY), ("159999", DAY), ("150001", "20240111")])
def test_reject_invalid_or_stale_quote(run, quote, date):
    counts, stored, issues = run([PREV], quote, date)
    assert counts == (1, 1) and stored == [("20240111", 12.)] and issues


def test_verified_spot_only_fills_missing_target(run):
    assert run([PREV]) == ((1, 2), [("20240111", 12.), (DAY, 10.)], [])


def test_lagging_primary_compares_spot_without_replacing_cached_close(run):
    counts, stored, issues = run([PREV], cached=13.)
    assert counts == (1, 1) and stored == [("20240111", 12.), (DAY, 13.)] and issues


def test_explicit_halt_not_filled_by_spot(run):
    assert run([PREV, ["2024-01-12", "sh.600001", "", "0"]]) == ((1, 1), [("20240111", 12.)], [])


def test_prior_conflict_cannot_disable_end_session_halt(run):
    counts, stored, issues = run([["2024-01-10", "sh.600001", "10", "1"], PREV,
                                 ["2024-01-12", "sh.600001", "", "0"]], prior_halt=True)
    assert counts == (0, 0) and not stored and issues


def test_missing_source_last_day_does_not_overwrite_local_halt(run):
    counts, stored, issues = run([PREV], halted=True)
    assert counts == (1, 1) and stored == [("20240111", 12.)] and issues


def test_safe_projection_keeps_simultaneous_issues():
    step = dict(stage="1. 盘后", ok=False, metrics={"failed_dates": [DAY], "qfq_incomplete": True})
    job = _job(dict(job_id="a"*10, job_type="pipeline", started_at="2026-01-01 12:00:00",
                    status="failed", elapsed_sec=1, db_delta={}, steps=[step], warnings=[], errors=[]))
    shown = job["steps"][0]
    assert shown["issue"] == "eod_incomplete" and shown["qfq_incomplete"] and shown["missing"] == [DAY]


@pytest.mark.parametrize("rows,end", [
    ([PREV], "10002007"), ([PREV, PREV], "0"), ([PREV, ["2024-01-12", "sh.600002", "11", "1"]], "0"),
    ([PREV, ["2024-01-12", "sh.600001", "inf", "1"]], "0"),
])
def test_reject_unconfirmed_primary_without_overwriting_cached_price(run, rows, end):
    counts, stored, issues = run(rows, end=end, cached=13.)
    assert counts == (0, 0) and stored == [(DAY, 13.)] and issues


def test_source_issue_reaches_pipeline_and_safe_projection(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "sync_latest_n_days", lambda **kw: SyncResult(skipped_dates=[DAY]))
    monkeypatch.setattr(pipeline, "sync_benchmark_indices", Mock(side_effect=RuntimeError("secret")))
    monkeypatch.setattr(pipeline, "sync_anomaly_candidates_qfq", Mock(side_effect=RuntimeError("secret")))
    result = pipeline.run_unified_sync_pipeline(pipeline.PipelineOptions(sync_concepts=False, refresh_trades=False),
                                                db_path=tmp_path / "m.db", history_db_path=tmp_path / "h.duckdb")
    assert "secret" not in str(result.warnings)
    assert result.steps[0].ok and len(result.warnings) == 2
    assert _step_issue(vars(result.steps[0]), result.steps[0].metrics) == ("qfq_incomplete", [])
