"""Unit and integration tests for Severe Abnormal Fluctuation (严重异动监管) engine & T+1..T+5 forecasts."""

import numpy as np
import pandas as pd

from src.anomaly_monitor import (
    compute_stock_anomaly_metrics,
    get_benchmark_for_code,
    scan_market_severe_anomalies,
)
from src.db import save_day_snapshot
from src.history_store import upsert_daily_bars, upsert_index_daily_bars, upsert_stock_meta
from src.history_sync import annotate_bars_limit_and_lianban


def test_benchmark_mapping_per_exchange_board():
    assert get_benchmark_for_code("600410") == ("sh000002", "上证A指", 10.0)
    assert get_benchmark_for_code("000158") == ("sz399107", "深证A指", 10.0)
    assert get_benchmark_for_code("300339") == ("sz399102", "创业板综", 20.0)
    assert get_benchmark_for_code("688256") == ("sh000688", "科创50", 20.0)
    assert get_benchmark_for_code("510300") is None


def test_compute_stock_anomaly_10d_and_window_release():
    """Verify exact 10d benchmark-adjusted deviation and T+1 -> T+2 '压异动' base-drop release."""
    # 11 chronological trading days (index 0..10, where 10 is today T):
    # Day 0: close=10.0, Day 1: close=11.0 (+10%), Days 2..9 stay flat at 11.0, Day 10 (T): close=19.0
    # Index rises +5% from Day 0 (1000 -> 1050) and stays at 1050 from Day 1..10.
    dates = [f"202611{i:02d}" for i in range(1, 12)]
    closes = np.array([10.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 19.0])
    precloses = np.array([10.0, 10.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0, 11.0])
    pct_chgs = np.round((closes / precloses - 1.0) * 100.0, 2)
    idx_closes = np.array([1000.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0, 1050.0])

    m = compute_stock_anomaly_metrics(
        dates=dates,
        closes=closes,
        precloses=precloses,
        pct_chgs=pct_chgs,
        index_closes=idx_closes,
        limit_pct=10.0,
    )
    assert m is not None
    # On T (index 10):
    # vs base s=0 (10-day window): stock +90%, index +5% => deviation = +85.0%
    # vs base s=1 (9-day window): stock (19/11 - 1)=+72.73%, index 0% => +72.73%
    assert abs(m["dev_10d"] - 85.0) < 0.05
    assert m["dev_10d_days"] == 10
    assert m["triggered_10d"] is False

    # On T+1: 10-day window covers bases s in [10+1-10, 10] = [1, 10]!
    # Base s=0 (10.0) has ALREADY fallen out on T+1! Tightest base is s=1 (11.0, index flat) => P_trig = 11.0 * 2.0 = 22.0
    assert abs(m["t1_price"] - 22.0) < 0.05
    assert abs(m["t1_ratio"] - round(22.0 / 19.0, 3)) < 0.002
    assert m["t1_rule"] == "10日"
    assert m["zt_tomorrow_triggers"] is False  # next ZT = 20.90 < 22.00

    # Now test when base s=1 (9 days ago) IS the low (10.0): T+1 must still guard s=1, while T+2 releases it!
    closes2 = np.array([12.0, 10.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 19.0])
    pre2 = np.array([12.0, 12.0, 10.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0, 12.0])
    pct2 = np.round((closes2 / pre2 - 1.0) * 100.0, 2)
    idx2 = np.full(11, 1000.0)
    m2 = compute_stock_anomaly_metrics(
        dates=dates,
        closes=closes2,
        precloses=pre2,
        pct_chgs=pct2,
        index_closes=idx2,
        limit_pct=10.0,
    )
    assert m2 is not None
    # On T+1: base s=1 (10.0) is STILL inside [1, 10] => P_trig(T+1) = 20.0 (+5.26%), ZT tomorrow (+10%) triggers!
    assert abs(m2["t1_price"] - 20.0) < 0.05
    assert m2["zt_tomorrow_triggers"] is True
    # On T+2: base s=1 drops out ([2, 10] starts at 12.0) => P_trig(T+2) jumps to 24.0 (+26.32%)!
    assert abs(m2["t2_price"] - 24.0) < 0.05
    assert m2["t2_pct"] > 25.0


def test_ex_dividend_continuity_and_30d_rule():
    """A 2-for-1 stock split (preclose halved) must NOT distort deviation; 30d 200% triggers properly."""
    # 20 trading days: flat index, stock rises steadily from 10 to 32 (split 2:1 on day 10 so real price is 16)
    n = 20
    dates = [f"202610{i:02d}" for i in range(1, n + 1)]
    closes = []
    precloses = []
    px = 10.0
    for i in range(n):
        if i == 0:
            closes.append(px)
            precloses.append(px)
        elif i == 10:
            # 2-for-1 split: ex-div reference preclose is px/2, then +6%
            pre_s = px / 2.0
            px = round(pre_s * 1.06, 4)
            precloses.append(pre_s)
            closes.append(px)
        else:
            pre_s = px
            px = round(pre_s * 1.065, 4)
            precloses.append(pre_s)
            closes.append(px)
    closes_arr = np.array(closes)
    pre_arr = np.array(precloses)
    pct_arr = (closes_arr / pre_arr - 1.0) * 100.0
    idx_arr = np.full(n, 1000.0)

    m = compute_stock_anomaly_metrics(
        dates=dates,
        closes=closes_arr,
        precloses=pre_arr,
        pct_chgs=pct_arr,
        index_closes=idx_arr,
        limit_pct=10.0,
    )
    assert m is not None
    # True 19-day compound return = (1.065^18 * 1.06) - 1 = ~229% > 200% => 30d severe anomaly triggered!
    assert m["dev_30d"] > 220.0
    assert m["triggered_30d"] is True
    assert m["t1_rule"] == "30日" or m["t1_pct"] < 0


def test_scan_market_severe_anomalies_with_overlay_and_st_filter(tmp_path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"

    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "600999", "bs_code": "sh.600999", "name": "ST测试", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_db)

    # 8 trading days in DuckDB (20261201..20261208): 600410 hits 6 boards from 10.0 -> 17.72 (+77.2%)
    # Plus 1 newer day (20261209) only in market.db where 600410 hits 7th board -> 19.49 (+94.9%)!
    dates_duck = [f"2026120{i}" for i in range(1, 9)]
    bar_rows = []
    idx_rows = []
    px = 10.0
    for idx_i, td in enumerate(dates_duck):
        idx_rows.append({"trade_date": td, "index_code": "sh000002", "close": 3000.0, "pct_chg": 0.0})
        pre = px
        px = round(px * 1.10, 2) if idx_i >= 2 else 10.0
        bar_rows.append(
            {
                "trade_date": td,
                "code": "600410",
                "open": px,
                "high": px,
                "low": px,
                "close": px,
                "preclose": pre,
                "volume": 1e6,
                "amount": 2e8,
                "turnover": 5.0,
                "pct_chg": round((px / pre - 1.0) * 100.0, 2),
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        # ST stock with huge move should be excluded
        bar_rows.append(
            {
                "trade_date": td,
                "code": "600999",
                "open": px,
                "high": px,
                "low": px,
                "close": px,
                "preclose": pre,
                "volume": 1e6,
                "amount": 2e8,
                "turnover": 5.0,
                "pct_chg": round((px / pre - 1.0) * 100.0, 2),
                "is_st": 1,
                "tradestatus": 1,
            }
        )
    idx_rows.append({"trade_date": "20261209", "index_code": "sh000002", "close": 3000.0, "pct_chg": 0.0})

    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(bar_rows)), db_path=duck_db)
    upsert_index_daily_bars(pd.DataFrame(idx_rows), db_path=duck_db)

    # Newer day 20261209 in market.db (blended live!)
    px_next = round(px * 1.10, 2)
    save_day_snapshot(
        trade_date="20261209",
        summary={"zt_count": 1, "emotion_score": 60.0, "emotion_phase": "主升发酵期"},
        zt_df=pd.DataFrame(
            [{"code": "600410", "name": "华胜天成", "close_price": px_next, "pct_chg": 10.0, "lianban_count": 7, "industry": "IT"}]
        ),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame(),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )

    scan = scan_market_severe_anomalies(
        as_of_date="20261209",
        min_10d_dev=65.0,
        min_30d_dev=150.0,
        db_path=sql_db,
        history_db_path=duck_db,
    )
    assert scan.has_index_data is True
    assert scan.blended_dates == ["20261209"]
    assert scan.near_10d_count == 1
    assert scan.zt_tomorrow_trigger_count == 1
    assert list(scan.alerts_df["code"]) == ["600410"]  # 600999 ST excluded
    assert "600410" in scan.badge_map
    assert scan.alerts_df.iloc[0]["dev_10d"] > 90.0
    assert scan.alerts_df.iloc[0]["t1_ratio"] < 1.05
