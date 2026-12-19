from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.db import load_day_data, save_day_snapshot
from src.fetcher import normalize_zt_pool


def _raw_zt_pool(*, with_reason: bool) -> pd.DataFrame:
    row = {
        "代码": "600001",
        "名称": "甲公司",
        "涨跌幅": 10.0,
        "最新价": 12.3,
        "成交额": 100000000,
        "流通市值": 2000000000,
        "总市值": 3000000000,
        "换手率": 4.2,
        "封板资金": 50000000,
        "首次封板时间": 93500,
        "最后封板时间": 140000,
        "炸板次数": 1,
        "涨停统计": "3/3",
        "连板数": 3,
        "所属行业": "软件",
    }
    if with_reason:
        row["涨停原因"] = "算力扩散、液冷服务器"
    return pd.DataFrame([row])


def test_normalize_zt_pool_keeps_optional_limit_up_reason():
    normalized = normalize_zt_pool(_raw_zt_pool(with_reason=True))
    assert normalized.loc[0, "daily_attribution"] == "算力扩散、液冷服务器"

    without_reason = normalize_zt_pool(_raw_zt_pool(with_reason=False))
    assert without_reason.loc[0, "daily_attribution"] == ""


def test_saved_limit_up_reason_round_trips_without_breaking_old_callers(tmp_path: Path):
    db = tmp_path / "market.db"
    save_day_snapshot(
        "20261219",
        {"zt_count": 1},
        pd.DataFrame([{
            "code": "600001",
            "name": "甲公司",
            "lianban_count": 3,
            "daily_attribution": "算力扩散、液冷服务器",
        }]),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        db_path=db,
    )
    loaded = load_day_data("20261219", db_path=db)
    assert loaded["zt_pool"].loc[0, "daily_attribution"] == "算力扩散、液冷服务器"

    save_day_snapshot(
        "20261220",
        {"zt_count": 1},
        pd.DataFrame([{"code": "600002", "name": "乙公司", "lianban_count": 1}]),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        db_path=db,
    )
    legacy_call = load_day_data("20261220", db_path=db)
    assert legacy_call["zt_pool"].loc[0, "daily_attribution"] == ""
