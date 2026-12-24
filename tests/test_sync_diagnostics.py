"""Run the real pipeline and project only safe, complete diagnostics to the UI."""

from contextlib import closing, nullcontext
from dataclasses import asdict
import json
import sqlite3
from unittest.mock import Mock

import duckdb
import pytest

from src import experience_sync, pipeline
from src.storage.duckdb_core import BUSY_MESSAGE
from src.sync import SyncResult


def _project(report):
    return experience_sync._job(dict(
        job_id="a" * 10, job_type="pipeline", started_at="2026-01-01 12:00:00",
        status="completed" if report.all_ok else "failed", elapsed_sec=1, db_delta={}, **asdict(report),
    ))


@pytest.mark.parametrize("error,issue", [
    (RuntimeError(BUSY_MESSAGE + " private"), "history_busy"),
    (sqlite3.OperationalError("bad database private"), "preflight_failed"),
    (None, "later_data"),
])
def test_calendar_traffic_survives_preflight_stop(tmp_path, monkeypatch, error, issue):
    traffic = {"http_traffic": dict(received_bytes=800, decoded_fallback_bytes=0, request_count=1, failures=0)}
    take = Mock(return_value=traffic)
    monkeypatch.setattr(pipeline, "measure_stages", lambda: nullcontext(take))
    monkeypatch.setattr(pipeline, "_closed_day_bound", lambda: "20260105")
    monkeypatch.setattr(pipeline, "get_recent_trade_dates", lambda **kw: ["20260105"])
    monkeypatch.setattr(pipeline, "_later_market_data", Mock(side_effect=error, return_value=True))
    for name in ("sync_trade_dates", "sync_baostock_history"):
        monkeypatch.setattr(pipeline, name, lambda **kw: pytest.fail("preflight must stop all later stages"))
    report = pipeline.run_unified_sync_pipeline(
        pipeline.PipelineOptions(history_mode="recent_n_days"),
        db_path=tmp_path / "a.db", history_db_path=tmp_path / "b.duckdb",
    )
    assert not report.all_ok and len(report.steps) == 1
    assert "private" not in repr(report)
    take.assert_called_once_with()
    job = _project(report)
    assert job["download"] == "已计下载 800 B"
    assert job["steps"][0]["issue"] == issue and not job["steps"][0]["ok"]
    assert not job["partial_write"]


def test_date_preflight_never_initializes_or_migrates_databases(tmp_path):
    market, history = tmp_path / "中文#1.db", tmp_path / "legacy.duckdb"
    assert not pipeline._later_market_data("20260105", market, history)
    assert not list(tmp_path.iterdir())
    with closing(sqlite3.connect(market)) as db, duckdb.connect(str(history)) as hist:
        db.execute("CREATE TABLE daily_summary (trade_date TEXT)")
        db.execute("INSERT INTO daily_summary VALUES ('20260106')")
        db.commit()
        hist.execute("CREATE TABLE legacy (v INTEGER)")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert pipeline._later_market_data("20260105", market, history)
    assert not pipeline._later_market_data("20260106", market, history)
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("both", [False, True])
def test_index_and_qfq_issues_survive_incomplete_eod(monkeypatch, tmp_path, both):
    days = ["20260105", "20260106"]
    result = SyncResult(skipped_dates=days, failed_dates=days,
                        warnings=["20260105: 东财接口返回的是 20260107 的数据 private"])
    monkeypatch.setattr(pipeline, "sync_latest_n_days", lambda **k: result)
    monkeypatch.setattr(pipeline, "sync_benchmark_indices", lambda **k: (3, ["private"]))
    monkeypatch.setattr(pipeline, "sync_anomaly_candidates_qfq",
                        Mock(side_effect=RuntimeError("private") if both else None, return_value=(0, 0)))
    opts = pipeline.PipelineOptions(sync_concepts=False, refresh_trades=False)
    report = pipeline.run_unified_sync_pipeline(opts, db_path=tmp_path / "a", history_db_path=tmp_path / "b")
    job = _project(report)
    step = job["steps"][0]
    assert "private" not in json.dumps(job)
    assert not step["ok"] and step["index_incomplete"] and step["qfq_incomplete"] == both
    assert step["mismatched_dates"] == days[:1] and step["missing"] == days
    assert step["issue"] == "date_mismatch"
    result.failed_dates, result.warnings = [], []
    report = pipeline.run_unified_sync_pipeline(opts, db_path=tmp_path / "a", history_db_path=tmp_path / "b")
    step = _project(report)["steps"][0]
    assert report.all_ok and step["issue"] == ("qfq_incomplete" if both else "index_incomplete")
    assert step["index_incomplete"]


def test_busy_beats_generic_stage_message_and_unknown_reasons_are_not_exported():
    steps = [pipeline.PipelineStepResult("3. 概念", False, BUSY_MESSAGE + " private"),
             pipeline.PipelineStepResult("交易日历", False, "", metrics={"preflight_issue": "private"})]
    job = _project(pipeline.PipelineReport(steps))
    assert "private" not in json.dumps(job)
    assert [s["issue"] for s in job["steps"]] == ["history_busy", ""]
