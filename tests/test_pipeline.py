"""Tests for unified frontend Sync Center pipeline orchestration."""

from unittest.mock import patch

import pandas as pd

from src.concept_sync import ConceptSyncReport
from src.db import insert_trade_executions, save_day_snapshot
from src.history_store import save_custom_theme, upsert_stock_meta
from src.history_sync import HistorySyncReport
from src.pipeline import PipelineOptions, collect_recent_active_codes, run_unified_sync_pipeline
from src.sync import SyncResult
from src.theme_engine import Sync5mReport
from src.trade_importer import build_execution_record


def test_collect_recent_active_codes_merges_duckdb_and_sqlite_and_skips_etfs(tmp_path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"

    # Populate DuckDB stock_meta + custom theme
    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_db)
    save_custom_theme("开盘啦·测试", ["600410"], db_path=duck_db)

    # Populate SQLite market.db with today's ZT stock (002261) + 1 stock trade (300339) + 1 ETF trade (510300)
    save_day_snapshot(
        trade_date="20261208",
        summary={"zt_count": 1, "emotion_score": 55.0, "emotion_phase": "震荡分歧期"},
        zt_df=pd.DataFrame([{"code": "002261", "name": "拓维信息", "lianban_count": 2, "industry": "软件开发"}]),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame(),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )
    insert_trade_executions(
        [
            build_execution_record(
                trade_date="2026-12-08",
                trade_time="09:35:00",
                code="300339",
                name="润和软件",
                side="BUY",
                price=50.0,
                quantity=100,
            ),
            build_execution_record(
                trade_date="2026-12-08",
                trade_time="09:40:00",
                code="510300",
                name="沪深300ETF",
                side="BUY",
                price=4.0,
                quantity=1000,
            ),
        ],
        db_path=sql_db,
    )

    codes = collect_recent_active_codes(lookback_days=15, db_path=sql_db, history_db_path=duck_db)
    # 600410 (custom), 002261 (market.db ZT), 300339 (trade equity) included; 510300 (ETF) excluded
    assert codes == ["002261", "300339", "600410"]


def test_run_unified_sync_pipeline_orchestration_and_error_isolation(tmp_path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    # Create duck_db file so Stage 4 executes
    upsert_stock_meta(
        pd.DataFrame([{"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0}]),
        db_path=duck_db,
    )
    save_custom_theme("开盘啦·测试", ["600410"], db_path=duck_db)

    progress_events: list[tuple[str, float, str]] = []
    opts = PipelineOptions(
        sync_eod=True,
        eod_days=2,
        history_mode="full_market",
        history_years=3,
        sync_concepts=True,
        concept_lookback_days=15,
        rebuild_waves=True,
        sync_5m=True,
        days_5m=30,
        refresh_trades=True,
    )

    with (
        patch("src.pipeline.sync_latest_n_days", return_value=SyncResult(synced_dates=["20261208"])) as m_eod,
        patch("src.pipeline.sync_benchmark_indices", return_value=(400, [])),
        patch("src.pipeline.sync_anomaly_candidates_qfq", return_value=(50, 1500)),
        patch(
            "src.pipeline.sync_baostock_history",
            return_value=HistorySyncReport(total_stocks=10, synced_stocks=2, skipped_stocks=8, bars_written=20, rebuilt_days=50),
        ) as m_hist,
        patch(
            "src.pipeline.sync_f10_incremental_concepts",
            return_value=ConceptSyncReport(total_boards=1, synced_boards=1, skipped_cached=0, total_links=5),
        ) as m_f10,
        patch("src.pipeline.build_theme_waves_and_dragons", return_value=(12, 340)) as m_waves,
        patch(
            "src.pipeline.sync_pruned_5m_bars",
            return_value=Sync5mReport(target_pairs=4, unique_stocks=2, bars_written=192, rescored_rows=340),
        ) as m_5m,
        patch("src.pipeline.refresh_trade_round_trips", return_value=15) as m_trades,
    ):
        rep = run_unified_sync_pipeline(
            opts,
            bypass_proxy=True,
            db_path=sql_db,
            history_db_path=duck_db,
            status_cb=lambda s, p, msg: progress_events.append((s, p, msg)),
        )

    assert rep.all_ok is True
    assert len(rep.steps) == 5
    assert m_eod.called and m_hist.called and m_f10.called and m_waves.called and m_5m.called and m_trades.called
    assert progress_events[-1][1] == 1.0

    # Verify error isolation: if Stage 1 fails, subsequent independent stages still complete
    opts_err = PipelineOptions(sync_eod=True, history_mode="none", sync_concepts=False, rebuild_waves=False, sync_5m=False, refresh_trades=True)
    with (
        patch("src.pipeline.sync_latest_n_days", side_effect=RuntimeError("network down")),
        patch("src.pipeline.refresh_trade_round_trips", return_value=8),
    ):
        rep_err = run_unified_sync_pipeline(opts_err, db_path=sql_db, history_db_path=duck_db)

    assert rep_err.all_ok is False
    assert len(rep_err.errors) == 1
    assert rep_err.steps[0].ok is False
    assert rep_err.steps[1].ok is True
    assert "8 笔" in rep_err.steps[1].summary


def test_sync_job_manager_async_lifecycle_and_concurrency_guard():
    import threading
    import time

    from src.pipeline import PipelineReport, PipelineStepResult
    from src.sync_jobs import SyncJobManager

    mgr = SyncJobManager(max_history=5)
    gate = threading.Event()
    started = threading.Event()

    def _slow_runner(cb):
        started.set()
        cb("阶段1", 0.4, "执行中...")
        gate.wait(timeout=3.0)
        cb("阶段2", 0.9, "收尾中...")
        return PipelineReport(steps=[PipelineStepResult("测试任务", True, "完成")])

    ok, snap = mgr.submit_task("异步测试任务", _slow_runner)
    assert ok is True
    assert snap.status == "running"
    assert started.wait(timeout=2.0)

    # Concurrent submission must be rejected cleanly while running
    ok2, msg2 = mgr.submit_task("重复任务", lambda cb: PipelineReport())
    assert ok2 is False
    assert "正在运行" in str(msg2)

    gate.set()
    for _ in range(50):
        cur = mgr.get_latest_snapshot()
        if cur and cur.status != "running":
            break
        time.sleep(0.05)

    final = mgr.get_latest_snapshot()
    assert final is not None
    assert final.status == "completed"
    assert final.progress == 1.0
    assert final.report is not None and final.report.all_ok is True
    assert len(mgr.get_history()) == 1

    # Verify exception handling marks job as failed cleanly
    def _boom(_cb):
        raise RuntimeError("boom")

    ok3, _ = mgr.submit_task("失败测试任务", _boom)
    assert ok3 is True
    for _ in range(50):
        cur = mgr.get_latest_snapshot()
        if cur and cur.status != "running":
            break
        time.sleep(0.05)
    err_snap = mgr.get_latest_snapshot()
    assert err_snap is not None
    assert err_snap.status == "failed"
    assert "boom" in (err_snap.error or "")


def test_sync_job_manager_submit_pipeline_uses_instance_db_paths(tmp_path):
    """Ensure submit_pipeline defaults to the manager's configured db_path/history_db_path, not global defaults."""
    import time

    from src.pipeline import PipelineReport, PipelineStepResult
    from src.sync_jobs import SyncJobManager

    sql_db = tmp_path / "isolated_market.db"
    duck_db = tmp_path / "isolated_history.duckdb"
    captured: dict = {}

    def _fake_pipeline(opts, *, bypass_proxy=True, db_path=None, history_db_path=None, status_cb=None):
        captured["db_path"] = db_path
        captured["history_db_path"] = history_db_path
        return PipelineReport(steps=[PipelineStepResult("stub", True, "ok")])

    mgr = SyncJobManager(max_history=3, db_path=sql_db, history_db_path=duck_db, persist=False)
    with patch("src.sync_jobs.run_unified_sync_pipeline", side_effect=_fake_pipeline):
        ok, _ = mgr.submit_pipeline("隔离测试", PipelineOptions(sync_eod=False, sync_concepts=False, refresh_trades=False))
        assert ok is True
        for _ in range(100):
            cur = mgr.get_latest_snapshot()
            if cur and cur.status != "running":
                break
            time.sleep(0.02)

    assert captured["db_path"] == sql_db
    assert captured["history_db_path"] == duck_db

