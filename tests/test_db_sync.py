"""Integration tests for SQLite persistence and sync orchestration."""

import pandas as pd

from src import db, sync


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


def test_sync_skips_partial_transient_failure(tmp_path, monkeypatch):
    db_file = tmp_path / "fail_guard.db"
    monkeypatch.setattr(sync, "fetch_index_series", lambda start_date, end_date, bypass_proxy=False: {})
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

