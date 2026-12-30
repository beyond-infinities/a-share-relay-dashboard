"""Integration tests for SQLite persistence and sync orchestration."""

from unittest.mock import Mock

import pandas as pd

from src import db, pipeline, sync


def test_sync_and_preserve_user_notes(tmp_path, monkeypatch):
    db_file = tmp_path / "test_market.db"

    zt_sample = pd.DataFrame(
        [
            {
                "code": "000158",
                "name": "常山北明",
                "pct_chg": 10.0,
                "close_price": 18.48,
                "amount": 12e8,
                "float_mv": 180e8,
                "total_mv": 200e8,
                "turnover_rate": 6.5,
                "seal_amount": 3e8,
                "first_seal_time": "09:25:00",
                "last_seal_time": "09:25:00",
                "bomb_count": 0,
                "limit_stat": "10/5",
                "lianban_count": 4,
                "industry": "IT服务Ⅱ",
            }
        ]
    )
    prev_sample = pd.DataFrame(
        [
            {
                "code": "000158",
                "name": "常山北明",
                "pct_chg": 10.0,
                "close_price": 18.48,
                "limit_up_price": 18.48,
                "amount": 12e8,
                "float_mv": 180e8,
                "total_mv": 200e8,
                "turnover_rate": 6.5,
                "speed": 0.0,
                "amplitude": 0.0,
                "yesterday_seal_time": "09:31:00",
                "yesterday_lianban": 3,
                "limit_stat": "9/4",
                "industry": "IT服务Ⅱ",
            }
        ]
    )

    monkeypatch.setattr(
        sync,
        "fetch_index_series",
        lambda start_date, end_date, bypass_proxy=False: {
            "20261201": {"sh_index_close": 3350.0, "sh_index_pct": 0.8, "total_amount": 1.6e12}
        },
    )
    monkeypatch.setattr(
        sync,
        "fetch_day_pools",
        lambda td, bypass_proxy=False: (
            {
                "zt_pool": zt_sample,
                "prev_zt_pool": prev_sample,
                "zb_pool": pd.DataFrame(),
                "dt_pool": pd.DataFrame(),
            },
            [],
            False,
        ),
    )

    res1 = sync.sync_trade_dates(["20261201"], db_path=db_file)
    assert res1.synced_dates == ["20261201"]
    assert db.list_synced_dates(db_file) == ["20261201"]

    db.update_daily_note("20261201", "明日重点观察常山北明是否放量换手。", db_path=db_file)

    # Re-syncing with force=True must preserve existing user notes.
    res2 = sync.sync_trade_dates(["20261201"], db_path=db_file, force=True)
    assert res2.synced_dates == ["20261201"]

    loaded = db.load_day_data("20261201", db_path=db_file)
    assert loaded["summary"]["max_height"] == 4
    assert loaded["summary"]["notes"] == "明日重点观察常山北明是否放量换手。"
    assert len(loaded["zt_pool"]) == 1
    assert len(loaded["tier_promotions"]) == 4

    ind_df = db.load_recent_zt_industries("20261201", days=5, db_path=db_file)
    assert ind_df.iloc[0]["industry"] == "IT服务Ⅱ"
    assert int(ind_df.iloc[0]["zt_count"]) == 1


def test_eod_pipeline_refreshes_trades_only_in_stage_five(tmp_path, monkeypatch):
    sql, duck = tmp_path / "market.db", tmp_path / "history.duckdb"
    dates = list(pd.bdate_range(end="2026-12-10", periods=15).strftime("%Y%m%d"))
    pools = {name: pd.DataFrame() for name in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool")}
    monkeypatch.setattr(sync, "get_recent_trade_dates", lambda count, **kw: dates[-count:])
    monkeypatch.setattr(sync, "fetch_index_series", lambda **kw: {td: {"sh_index_close": 3300.0} for td in dates})
    monkeypatch.setattr(sync, "fetch_day_pools", lambda td, **kw: (pools, [], False))
    monkeypatch.setattr(pipeline, "sync_benchmark_indices", Mock(return_value=(0, [])))
    monkeypatch.setattr(pipeline, "sync_anomaly_candidates_qfq", Mock(return_value=(0, 0)))
    refresh = Mock(return_value=0)
    for module in (sync, pipeline):
        monkeypatch.setattr(module, "refresh_trade_round_trips", refresh)

    # Both shortcuts must actually write new snapshots, not pass via a skipped day.
    for days in (1, 15):
        opts = pipeline.PipelineOptions(eod_days=days, sync_concepts=False, refresh_trades=False)
        report = pipeline.run_unified_sync_pipeline(opts, db_path=sql, history_db_path=duck)
        assert report.all_ok and report.steps[0].metrics["synced_dates"]
        assert db.list_synced_dates(sql) == dates[-days:][::-1]
        refresh.assert_not_called()

    opts = pipeline.PipelineOptions(eod_force=True, sync_concepts=False, refresh_trades=True)
    report = pipeline.run_unified_sync_pipeline(opts, db_path=sql, history_db_path=duck)
    assert report.all_ok and report.steps[0].metrics["synced_dates"] == dates[-1:]
    refresh.assert_called_once_with(db_path=sql, history_db_path=duck)
    refresh.reset_mock()
    sync.sync_latest_n_days(db_path=sql, force=True)
    refresh.assert_called_once_with(db_path=sql)


def test_missing_close_does_not_complete_a_new_day(tmp_path, monkeypatch):
    day, sql = "20261210", tmp_path / "market.db"
    pools = {name: pd.DataFrame() for name in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool")}
    monkeypatch.setattr(sync, "fetch_index_series", lambda **kw: {day: {"sh_index_close": float("nan")}})
    monkeypatch.setattr(sync, "fetch_day_pools", lambda td, **kw: (pools, [], False))
    result = sync.sync_trade_dates([day], db_path=sql, refresh_trades=False)
    assert result.failed_dates == [day] and not result.synced_dates and not db.list_synced_dates(sql)


def test_sync_skips_partial_transient_failure(tmp_path, monkeypatch):
    db_file = tmp_path / "fail_guard.db"
    monkeypatch.setattr(sync, "fetch_index_series", lambda **kw: {"20261207": {"sh_index_close": 3300.0}})
    monkeypatch.setattr(
        sync,
        "fetch_day_pools",
        lambda td, bypass_proxy=False: (
            {
                "zt_pool": pd.DataFrame(),
                "prev_zt_pool": pd.DataFrame(),
                "zb_pool": pd.DataFrame(),
                "dt_pool": pd.DataFrame(),
            },
            ["20261207 跌停股池 获取失败: timeout"],
            True,
        ),
    )
    res = sync.sync_trade_dates(["20261207"], db_path=db_file)
    assert res.synced_dates == []
    assert "20261207" in res.skipped_dates
    assert db.list_synced_dates(db_file) == []


def test_local_usage_telemetry_roundtrip(tmp_path):
    db_file = tmp_path / "usage.db"
    db.record_usage_event("🔥 连板梯队与接力台", "page_view", db_path=db_file)
    db.record_usage_event("🐉 主线题材与龙头雷达", "page_view", db_path=db_file)
    db.record_usage_event("🐉 主线题材与龙头雷达", "save_custom_theme", "开盘啦·华为昇腾", db_path=db_file)

    summary = db.load_usage_summary(days=30, db_path=db_file)
    assert summary["total_events"] == 3
    assert summary["active_days"] == 1
    assert len(summary["by_page"]) == 2
    assert len(summary["by_action"]) == 1
    assert summary["by_action"].iloc[0]["动作"] == "save_custom_theme"

    db.clear_usage_events(db_path=db_file)
    cleared = db.load_usage_summary(days=30, db_path=db_file)
    assert cleared["total_events"] == 0

