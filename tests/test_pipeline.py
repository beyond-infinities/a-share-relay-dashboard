"""Tests for unified frontend Sync Center pipeline orchestration."""

from unittest.mock import patch

import pandas as pd

from src.concept_sync import ConceptSyncReport
from src.db import insert_trade_executions, save_day_snapshot
from src.history_store import save_custom_theme, upsert_stock_meta
from src.history_sync import DailyTxSyncReport, HistorySyncReport, SmartGapSyncReport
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


def test_sync_job_manager_async_lifecycle_and_concurrency_guard(tmp_path):
    import threading
    import time

    from src.pipeline import PipelineReport, PipelineStepResult
    from src.sync_jobs import SyncJobManager

    mgr = SyncJobManager(max_history=5, db_path=tmp_path / "a.db", history_db_path=tmp_path / "b.duckdb", persist=False)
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
    progress, first_alert = mgr.poll_notification()
    assert progress.job_id == snap.job_id and progress.status == "running"
    assert not first_alert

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
    assert mgr.poll_notification() == (final, True)
    assert mgr.poll_notification() == (final, False)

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
    mgr.acknowledge_notification(final.job_id)
    assert mgr.poll_notification() == (err_snap, True)
    mgr.acknowledge_notification(err_snap.job_id)
    assert mgr.poll_notification() == (None, False)
    assert mgr.get_latest_snapshot() == err_snap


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


def test_pipeline_stage2_smart_gap_tiers_and_intraday_guard(tmp_path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    opts = PipelineOptions(
        sync_eod=False,
        history_mode="smart_gap",
        history_lookback_days=30,
        history_max_auto_gap_days=7,
        sync_concepts=False,
        rebuild_waves=False,
        sync_5m=False,
        refresh_trades=False,
    )

    # 1. Up-to-date -> 0 calls, ok=True, no updated tables
    with patch(
        "src.pipeline.sync_recent_gap_smart",
        return_value=SmartGapSyncReport(target_date="20261210", strategy_tier="up_to_date"),
    ) as m_smart:
        rep = run_unified_sync_pipeline(opts, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep.all_ok is True
    assert len(rep.steps) == 1
    assert rep.steps[0].metrics["strategy_tier"] == "up_to_date"
    assert rep.steps[0].metrics["updated_tables"] == []
    assert m_smart.call_args.kwargs["max_auto_gap_days"] == 7
    assert m_smart.call_args.kwargs["default_backfill_days"] == 30

    # 2. Pre-15:00 intraday skip -> non-fatal ok=True with surfaced warning
    with patch(
        "src.pipeline.sync_recent_gap_smart",
        return_value=SmartGapSyncReport(
            target_date="20261211",
            strategy_tier="skipped_intraday",
            warnings=["当前时间 11:05 尚未收盘，已跳过当日日K同步。"],
        ),
    ):
        rep_intra = run_unified_sync_pipeline(opts, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_intra.all_ok is True
    assert rep_intra.steps[0].ok is True
    assert any("尚未收盘" in w for w in rep_intra.warnings)

    # 3. 2..7d gap -> tx_plus_active_bs metrics and summary
    with patch(
        "src.pipeline.sync_recent_gap_smart",
        return_value=SmartGapSyncReport(
            target_date="20261210",
            strategy_tier="tx_plus_active_bs",
            gap_before=3,
            gap_after=0,
            tx_bars_written=4800,
            bs_active_stocks_synced=320,
            bs_bars_written=960,
            rebuilt_days=10,
        ),
    ):
        rep_tier2 = run_unified_sync_pipeline(opts, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_tier2.all_ok is True
    assert rep_tier2.steps[0].metrics["bars_written"] == 5760
    assert "hist_market_daily" in rep_tier2.steps[0].metrics["updated_tables"]
    assert "核心活跃股补齐 320 股" in rep_tier2.steps[0].summary

    # 4. >7d long gap -> tx_only_warn_backfill sets needs_manual_backfill + warning
    with patch(
        "src.pipeline.sync_recent_gap_smart",
        return_value=SmartGapSyncReport(
            target_date="20261210",
            strategy_tier="tx_only_warn_backfill",
            gap_before=12,
            gap_after=11,
            tx_bars_written=5200,
            rebuilt_days=5,
            needs_manual_backfill=True,
            suggested_backfill_days=30,
            warnings=["历史日线底座存在 11 个交易日断档"],
        ),
    ):
        rep_long = run_unified_sync_pipeline(opts, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_long.all_ok is True
    assert rep_long.steps[0].metrics["needs_manual_backfill"] is True
    assert "建议一键补近 30 天" in rep_long.steps[0].summary

    # 5. Total batch failure with 0 bars written -> ok=False
    with patch(
        "src.pipeline.sync_recent_gap_smart",
        return_value=SmartGapSyncReport(
            target_date="20261210",
            strategy_tier="tx_only",
            tx_bars_written=0,
            bs_bars_written=0,
            errors=["qt.gtimg.cn timeout"],
        ),
    ):
        rep_fail = run_unified_sync_pipeline(opts, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_fail.all_ok is False
    assert rep_fail.steps[0].ok is False
    assert any("timeout" in e for e in rep_fail.errors)


def test_pipeline_stage2_today_tx_recent_n_days_active_core_and_invalid_mode(tmp_path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"

    # today_tx: normal, intraday skip, partial_batch_failure
    opts_tx = PipelineOptions(
        sync_eod=False, history_mode="today_tx", sync_concepts=False, rebuild_waves=False, sync_5m=False, refresh_trades=False
    )
    with patch(
        "src.pipeline.sync_daily_bars_today_tx",
        return_value=DailyTxSyncReport(
            target_date="20261210",
            quote_date="20261210",
            active_written=5100,
            suspended_written=123,
            bars_written=5223,
            checkpoints_advanced=5000,
            checkpoints_held_due_to_gap=223,
            rebuilt_days=5,
        ),
    ):
        rep_tx = run_unified_sync_pipeline(opts_tx, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_tx.all_ok is True
    assert rep_tx.steps[0].metrics["bars_written"] == 5223
    assert "停牌 123" in rep_tx.steps[0].summary

    with patch(
        "src.pipeline.sync_daily_bars_today_tx",
        return_value=DailyTxSyncReport(target_date="20261211", skipped_reason="intraday_clock_before_15:00"),
    ):
        rep_tx_intra = run_unified_sync_pipeline(opts_tx, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_tx_intra.all_ok is True
    assert any("尚未收盘" in w for w in rep_tx_intra.warnings)

    with patch("src.pipeline.sync_daily_bars_today_tx",
               return_value=DailyTxSyncReport(target_date="20261211", skipped_reason="intraday_quote_timestamp")):
        stale = run_unified_sync_pipeline(opts_tx, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert not stale.all_ok and not stale.steps[0].ok

    with patch(
        "src.pipeline.sync_daily_bars_today_tx",
        return_value=DailyTxSyncReport(target_date="20261210", skipped_reason="partial_batch_failure", errors=["batch 1 failed"]),
    ):
        rep_tx_fail = run_unified_sync_pipeline(opts_tx, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_tx_fail.all_ok is False
    assert rep_tx_fail.steps[0].ok is False

    # recent_n_days & active_core pass exact lookback_days / scope / repair_gaps / market_db_path
    opts_n = PipelineOptions(
        sync_eod=False,
        history_mode="recent_n_days",
        history_lookback_days=30,
        history_repair_gaps=True,
        sync_concepts=False,
        rebuild_waves=False,
        sync_5m=False,
        refresh_trades=False,
    )
    with patch(
        "src.pipeline.sync_baostock_history",
        return_value=HistorySyncReport(total_stocks=100, synced_stocks=40, skipped_stocks=60, bars_written=1200, rebuilt_days=31),
    ) as m_bs:
        rep_n = run_unified_sync_pipeline(opts_n, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_n.all_ok is True
    assert m_bs.call_args.kwargs["lookback_days"] == 30
    assert m_bs.call_args.kwargs["scope"] == "full_market"
    assert m_bs.call_args.kwargs["repair_gaps"] is True
    assert m_bs.call_args.kwargs["market_db_path"] == sql_db
    assert m_bs.call_args.kwargs["rebuild"] is True

    opts_core = PipelineOptions(
        sync_eod=False,
        history_mode="active_core",
        history_lookback_days=15,
        history_repair_gaps=False,
        sync_concepts=False,
        rebuild_waves=False,
        sync_5m=False,
        refresh_trades=False,
    )
    with patch(
        "src.pipeline.sync_baostock_history",
        return_value=HistorySyncReport(total_stocks=250, synced_stocks=200, skipped_stocks=50, bars_written=3000, rebuilt_days=0),
    ) as m_core:
        rep_core = run_unified_sync_pipeline(opts_core, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_core.all_ok is True
    assert m_core.call_args.kwargs["lookback_days"] == 15
    assert m_core.call_args.kwargs["scope"] == "active_core"
    assert m_core.call_args.kwargs["repair_gaps"] is False
    # active_core must NOT overwrite full-market hist_market_daily from a partial stock subset
    assert m_core.call_args.kwargs["rebuild"] is False
    assert "hist_market_daily" not in rep_core.steps[0].metrics["updated_tables"]

    # Zero bars written -> updated_tables stays empty (no false delta)
    with patch(
        "src.pipeline.sync_baostock_history",
        return_value=HistorySyncReport(total_stocks=100, synced_stocks=0, skipped_stocks=100, bars_written=0, rebuilt_days=0),
    ):
        rep_noop = run_unified_sync_pipeline(opts_n, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_noop.all_ok is True
    assert rep_noop.steps[0].metrics["updated_tables"] == []

    # Total Baostock failure (0 synced, 0 bars written, non-empty errors) -> ok=False & error recorded
    with patch(
        "src.pipeline.sync_baostock_history",
        return_value=HistorySyncReport(total_stocks=10, synced_stocks=0, skipped_stocks=0, bars_written=0, errors=["bs timeout"]),
    ):
        rep_bs_fail = run_unified_sync_pipeline(opts_n, bypass_proxy=True, db_path=sql_db, history_db_path=duck_db)
    assert rep_bs_fail.all_ok is False
    assert rep_bs_fail.steps[0].ok is False
    assert any("bs timeout" in e for e in rep_bs_fail.errors)
    assert rep_bs_fail.steps[0].metrics["updated_tables"] == []

    # Invalid history_mode fails gracefully without crashing
    opts_bad = PipelineOptions(
        sync_eod=False, history_mode="invalid_mode", sync_concepts=False, rebuild_waves=False, sync_5m=False, refresh_trades=False
    )
    rep_bad = run_unified_sync_pipeline(opts_bad, db_path=sql_db, history_db_path=duck_db)
    assert rep_bad.all_ok is False
    assert rep_bad.steps[0].ok is False
    assert "invalid_mode" in rep_bad.steps[0].summary

