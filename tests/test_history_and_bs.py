"""Unit and integration tests for DuckDB history store, emotion reconstruction, and BS diagnosis."""

import pandas as pd

from src import db
from src.history_store import (
    get_history_stats,
    load_stock_kline,
    upsert_daily_bars,
    upsert_stock_meta,
)
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.trade_analytics import refresh_trade_round_trips
from src.trade_importer import build_execution_record


def test_limit_annotation_and_emotion_reconstruction(tmp_path):
    duck_file = tmp_path / "history.duckdb"

    meta = pd.DataFrame(
        [
            {"code": "000001", "bs_code": "sz.000001", "name": "龙头A", "industry": "半导体", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000002", "bs_code": "sz.000002", "name": "助攻B", "industry": "半导体", "board": "MAIN", "limit_pct": 10.0},
            {"code": "300001", "bs_code": "sz.300001", "name": "创板C", "industry": "消费", "board": "CHINEXT", "limit_pct": 20.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_file)

    raw_bars = pd.DataFrame(
        [
            # Day 1: 000001 first ZT (10 -> 11), 000002 ZT (10 -> 11), 300001 normal
            {"trade_date": "20260910", "code": "000001", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20260910", "code": "000002", "open": 10.2, "high": 11.0, "low": 10.1, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20260910", "code": "300001", "open": 20.0, "high": 21.0, "low": 19.5, "close": 20.5, "preclose": 20.0, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": 2.5, "is_st": 0, "tradestatus": 1},
            # Day 2: 000001 2nd ZT (11 -> 12.1), 000002 broken board (touched 12.1, closed 11.5), 300001 low-open strong support (-3% open, +2% close)
            {"trade_date": "20260911", "code": "000001", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 2e6, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20260911", "code": "000002", "open": 11.3, "high": 12.1, "low": 11.2, "close": 11.5, "preclose": 11.0, "volume": 2e6, "amount": 2e8, "turnover": 9.0, "pct_chg": 4.55, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20260911", "code": "300001", "open": 19.8, "high": 21.0, "low": 19.7, "close": 20.9, "preclose": 20.5, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": 1.95, "is_st": 0, "tradestatus": 1},
            # Day 3: 000001 sold at 12.6
            {"trade_date": "20260914", "code": "000001", "open": 12.3, "high": 12.8, "low": 12.2, "close": 12.6, "preclose": 12.1, "volume": 2e6, "amount": 2e8, "turnover": 7.0, "pct_chg": 4.13, "is_st": 0, "tradestatus": 1},
            # Day 4 (post-exit surge: high = 14.5 -> >15% above 12.6 sell price -> 盈利卖飞)
            {"trade_date": "20260915", "code": "000001", "open": 12.8, "high": 14.5, "low": 12.7, "close": 13.86, "preclose": 12.6, "volume": 2e6, "amount": 2e8, "turnover": 7.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
        ]
    )

    annotated = annotate_bars_limit_and_lianban(raw_bars)
    row_d2_01 = annotated[(annotated["trade_date"] == "20260911") & (annotated["code"] == "000001")].iloc[0]
    row_d2_02 = annotated[(annotated["trade_date"] == "20260911") & (annotated["code"] == "000002")].iloc[0]
    assert row_d2_01["is_zt"] == 1
    assert row_d2_01["lianban_count"] == 2
    assert row_d2_02["is_zt"] == 0
    assert row_d2_02["touched_zt"] == 1

    upsert_daily_bars(annotated, db_path=duck_file)
    rebuilt_days = rebuild_historical_emotion(db_path=duck_file)
    assert rebuilt_days == 4

    stats = get_history_stats(db_path=duck_file)
    assert stats["stock_count"] == 3
    assert stats["bar_count"] == 8
    assert stats["rebuilt_days"] == 4

    # Verify older trade (NOT in market.db!) gets full emotion, sector rank, volume ratio, BS diagnosis, and post-exit 3D tracking
    sqlite_file = tmp_path / "market.db"
    db.insert_trade_executions(
        [
            build_execution_record(
                trade_date="20260911",
                trade_time="09:40:00",
                code="000001",
                name="龙头A",
                side="BUY",
                price=12.10,
                quantity=1000,
                commission=5.0,
                order_id="H1",
            ),
            build_execution_record(
                trade_date="20260914",
                trade_time="10:15:00",
                code="000001",
                name="龙头A",
                side="SELL",
                price=12.60,
                quantity=1000,
                commission=5.0,
                stamp_duty=6.3,
                order_id="H2",
            ),
        ],
        db_path=sqlite_file,
    )
    refresh_trade_round_trips(db_path=sqlite_file, history_db_path=duck_file)
    trips = db.load_round_trips(db_path=sqlite_file)
    assert len(trips) == 1
    t = trips.iloc[0]
    assert t["entry_emotion_phase"] != "未同步"
    assert t["entry_sector_rank"] == 1
    assert t["entry_is_zt"] == 1
    assert t["entry_lianban"] == 2
    assert "主线前排" in t["entry_bs_diagnosis"]
    assert "连板接力封板" in t["entry_bs_diagnosis"]
    assert t["post_exit_3d_max_pct"] > 12.0
    assert "盈利卖飞" in t["exit_bs_diagnosis"]

    kline = load_stock_kline("000001", db_path=duck_file)
    assert len(kline) == 4
