"""Offline unit tests for extensible dual-persistence job logging (SQLite + JSONL) and SyncJobManager hydration."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pandas as pd

from src.db import init_db, save_day_snapshot
from src.history_store import init_history_db, upsert_daily_bars, upsert_stock_meta
from src.job_logger import (
    LOG_SCHEMA_VERSION,
    JobLogRecord,
    capture_db_state_snapshot,
    compute_db_delta,
    load_persisted_job_logs,
    persist_job_log,
    record_standalone_job_log,
    sanitize_log_payload,
)
from src.pipeline import PipelineReport, PipelineStepResult
from src.sync_jobs import SyncJobManager


def test_job_log_record_serialization_masking_and_markdown():
    rec = JobLogRecord(
        job_id="job12345",
        title="⚡ 每日盘后快同步",
        status="completed",
        started_at="2026-12-10 15:36:00",
        finished_at="2026-12-10 15:36:12",
        elapsed_sec=12.0,
        job_type="pipeline",
        trigger_source="sidebar_quick_sync",
        params={"eod_days": 1, "webhook_url": "https://open.feishu.cn/secret-token", "git_push_proxy": "http://127.0.0.1:7890"},
        steps=[{"stage": "1. 盘后池", "ok": True, "summary": "更新 1 天", "elapsed_sec": 3.2}],
        updates_summary="盘后库交易日数 +1 | 盘后库最新日 20261209→20261210",
        db_delta={
            "changes": {
                "market_days": {"label": "盘后库交易日数", "before": 16, "after": 17, "delta": 1},
                "market_max_date": {"label": "盘后库最新日", "before": "20261209", "after": "20261210"},
            }
        },
        logs=["[15:36:00] 启动", "[15:36:12] 完成"],
        extra={"custom_tag": "extensible_ok", "api_key": "should_mask"},
    )
    payload = rec.to_dict()
    assert payload["schema_version"] == LOG_SCHEMA_VERSION
    assert payload["params"]["webhook_url"] == "<masked>"
    assert payload["params"]["git_push_proxy"] == "<masked>"
    assert payload["extra"]["api_key"] == "<masked>"
    assert payload["extra"]["custom_tag"] == "extensible_ok"

    restored = JobLogRecord.from_dict(payload)
    assert restored.job_id == "job12345"
    assert restored.extra["custom_tag"] == "extensible_ok"

    md = restored.to_markdown()
    assert "盘后库交易日数" in md
    assert "20261209" in md and "20261210" in md
    assert "secret-token" not in md


def test_db_snapshot_delta_and_dual_persistence_sqlite_plus_jsonl(tmp_path: Path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    before = capture_db_state_snapshot(sql_db, duck_db)
    assert before["market_days"] == 0
    assert before["daily_bars_count"] == 0

    # Simulate a write to both SQLite and DuckDB
    save_day_snapshot(
        trade_date="20261210",
        summary={"zt_count": 50, "emotion_score": 62.0, "emotion_phase": "主升发酵期"},
        zt_df=pd.DataFrame([{"code": "000158", "name": "常山北明", "lianban_count": 3, "industry": "计算机"}]),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame(),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )
    upsert_stock_meta(
        pd.DataFrame([{"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "计算机", "board": "MAIN", "limit_pct": 10.0}]),
        db_path=duck_db,
    )
    upsert_daily_bars(
        pd.DataFrame(
            [
                {
                    "trade_date": "20261210",
                    "code": "000158",
                    "open": 24.0,
                    "high": 26.0,
                    "low": 23.8,
                    "close": 25.9,
                    "preclose": 23.6,
                    "volume": 1e6,
                    "amount": 2.5e7,
                    "turnover": 5.0,
                    "pct_chg": 9.75,
                    "is_st": 0,
                    "tradestatus": 1,
                    "is_zt": 1,
                    "is_dt": 0,
                    "touched_zt": 0,
                    "lianban_count": 1,
                }
            ]
        ),
        db_path=duck_db,
    )

    after = capture_db_state_snapshot(sql_db, duck_db)
    delta, summary = compute_db_delta(
        before,
        after,
        step_metrics={"synced_dates": ["20261210"], "updated_codes": ["000158"], "updated_tables": ["daily_summary", "daily_bars"]},
    )
    assert delta["changes"]["market_days"]["delta"] == 1
    assert delta["changes"]["market_max_date"]["after"] == "20261210"
    assert delta["changes"]["daily_bars_count"]["delta"] == 1
    assert "盘后库交易日数 +1" in summary
    assert delta["updated_entities"]["synced_dates"] == ["20261210"]

    rec = record_standalone_job_log(
        title="⚡ 单股日线补齐 (000158)",
        job_type="single_stock_kline",
        trigger_source="kline_viewer",
        status="completed",
        started_at="2026-12-10 15:40:00",
        elapsed_sec=0.6,
        params={"code": "000158"},
        before_snap=before,
        after_snap=after,
        step_metrics={"updated_codes": ["000158"]},
        db_path=sql_db,
        log_dir=log_dir,
    )

    # Verify JSONL flat file written to monthly file
    jsonl_file = log_dir / "sync_jobs_202612.jsonl"
    assert jsonl_file.is_file()
    lines = [json.loads(line) for line in jsonl_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["job_id"] == rec.job_id
    assert lines[0]["schema_version"] == LOG_SCHEMA_VERSION
    assert lines[0]["db_delta"]["changes"]["daily_bars_count"]["delta"] == 1

    # Verify SQLite index & filtering
    loaded_all = load_persisted_job_logs(limit=10, db_path=sql_db)
    assert len(loaded_all) == 1
    assert loaded_all[0].job_type == "single_stock_kline"
    assert load_persisted_job_logs(limit=10, job_type="pipeline", db_path=sql_db) == []
    assert len(load_persisted_job_logs(limit=10, job_type="single_stock_kline", status="completed", db_path=sql_db)) == 1


def test_sync_job_manager_persists_delta_and_hydrates_on_restart(tmp_path: Path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    log_dir = tmp_path / "logs"
    init_db(sql_db)
    init_history_db(duck_db)

    mgr1 = SyncJobManager(
        max_history=10,
        db_path=sql_db,
        history_db_path=duck_db,
        log_dir=log_dir,
        persist=True,
    )

    def _runner(cb):
        cb("写库测试", 0.5, "写入一日复盘快照...")
        save_day_snapshot(
            trade_date="20261210",
            summary={"zt_count": 30, "emotion_score": 55.0, "emotion_phase": "震荡分歧期"},
            zt_df=pd.DataFrame(),
            prev_zt_df=pd.DataFrame(),
            zb_df=pd.DataFrame(),
            dt_df=pd.DataFrame(),
            promotions_df=pd.DataFrame(),
            db_path=sql_db,
        )
        return PipelineReport(
            steps=[
                PipelineStepResult(
                    "1. 测试盘后写入",
                    True,
                    "更新 1 天",
                    metrics={"synced_dates": ["20261210"], "updated_tables": ["daily_summary"]},
                    elapsed_sec=0.1,
                )
            ]
        )

    ok, _ = mgr1.submit_task(
        "测试持久化同步",
        _runner,
        job_type="pipeline",
        trigger_source="unit_test",
        params={"eod_days": 1},
    )
    assert ok is True
    for _ in range(60):
        cur = mgr1.get_latest_snapshot()
        if cur and cur.status != "running":
            break
        time.sleep(0.05)

    done = mgr1.get_latest_snapshot()
    assert done is not None and done.status == "completed"
    assert "盘后库交易日数 +1" in done.updates_summary

    # Simulate a brand-new process/app restart -> history must hydrate automatically from SQLite!
    mgr2 = SyncJobManager(
        max_history=10,
        db_path=sql_db,
        history_db_path=duck_db,
        log_dir=log_dir,
        persist=True,
    )
    hydrated = mgr2.get_history()
    assert len(hydrated) == 1
    assert hydrated[0].job_id == done.job_id
    assert hydrated[0].job_type == "pipeline"
    assert hydrated[0].trigger_source == "unit_test"
    assert "盘后库交易日数 +1" in hydrated[0].updates_summary

    # JSONL file also exists with valid JSON
    jsonl_files = list(log_dir.glob("sync_jobs_*.jsonl"))
    assert len(jsonl_files) == 1
    assert sanitize_log_payload({"token": "abc", "safe": 1}) == {"token": "<masked>", "safe": 1}
