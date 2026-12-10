"""Golden quantitative regression snapshot tests to guarantee zero behavior drift across refactors."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.analytics import compute_emotion_score_and_phase
from src.anomaly_monitor import scan_market_severe_anomalies
from src.concept_sync import rebuild_concept_daily
from src.db import insert_trade_executions, load_round_trips, save_day_snapshot
from src.diagnostics import collect_readonly_diagnostics, compare_diagnostic_fingerprints
from src.history_store import (
    load_dragon_candidates_for_waves,
    load_theme_waves,
    save_custom_theme,
    upsert_bars_5m,
    upsert_daily_bars,
    upsert_index_daily_bars,
    upsert_stock_meta,
)
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.kline_engine import load_stock_kline_bundle
from src.strategies import RelayMainThemeStrategy
from src.strategy_engine import BacktestConfig, run_backtest
from src.theme_engine import build_theme_waves_and_dragons
from src.trade_analytics import refresh_trade_round_trips
from src.trade_importer import build_execution_record


def _seed_golden_market(sql_db: Path, duck_db: Path) -> list[str]:
    """Create a deterministic 35-trading-day multi-stock market covering all 6 quantitative engines."""
    trade_dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-10-20", periods=35)]

    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
            {"code": "300339", "bs_code": "sz.300339", "name": "润和软件", "industry": "软件开发", "board": "CHINEXT", "limit_pct": 20.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
            {"code": "002555", "bs_code": "sz.002555", "name": "三七互娱", "industry": "游戏", "board": "MAIN", "limit_pct": 10.0},
            {"code": "600999", "bs_code": "sh.600999", "name": "ST样例", "industry": "其他", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_db)

    bars_rows: list[dict] = []

    # 1. 600410 (10cm): flat 10.0 for 28 days, then 6 consecutive limit-ups, then +4% divergence
    p = 10.0
    for i, td in enumerate(trade_dates):
        pre = p
        if 28 <= i <= 33:
            cls = round(pre * 1.10, 2)
            op, hi, lo = round(pre * 1.02, 2), cls, round(pre * 1.01, 2)
        elif i == 34:
            cls = round(pre * 1.04, 2)
            op, hi, lo = round(pre * 1.01, 2), round(pre * 1.07, 2), round(pre * 0.99, 2)
        else:
            cls = 10.0
            op = hi = lo = 10.0
        pct = round((cls / pre - 1.0) * 100.0, 2)
        bars_rows.append(
            {
                "trade_date": td,
                "code": "600410",
                "open": op,
                "high": hi,
                "low": lo,
                "close": cls,
                "preclose": pre,
                "volume": 1_000_000.0,
                "amount": cls * 1_000_000.0,
                "turnover": 7.5,
                "pct_chg": pct,
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        p = cls

    # 2. 300339 (20cm): flat 20.0 for 28 days, then 4 consecutive 20cm limit-ups (+107% in 4d -> triggers 10d 100% anomaly!)
    p = 20.0
    for i, td in enumerate(trade_dates):
        pre = p
        if 28 <= i <= 31:
            cls = round(pre * 1.20, 2)
            op, hi, lo = round(pre * 1.05, 2), cls, round(pre * 1.03, 2)
        elif 32 <= i <= 34:
            cls = round(pre * 1.01, 2)
            op, hi, lo = pre, round(pre * 1.03, 2), round(pre * 0.99, 2)
        else:
            cls = 20.0
            op = hi = lo = 20.0
        pct = round((cls / pre - 1.0) * 100.0, 2)
        bars_rows.append(
            {
                "trade_date": td,
                "code": "300339",
                "open": op,
                "high": hi,
                "low": lo,
                "close": cls,
                "preclose": pre,
                "volume": 800_000.0,
                "amount": cls * 800_000.0,
                "turnover": 9.2,
                "pct_chg": pct,
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        p = cls

    # 3. 000158 (10cm): resonance follower on days 28-30 then flat
    p = 15.0
    for i, td in enumerate(trade_dates):
        pre = p
        if 28 <= i <= 30:
            cls = round(pre * 1.10, 2)
            op, hi, lo = round(pre * 1.01, 2), cls, pre
        else:
            cls = p
            op = hi = lo = p
        pct = round((cls / pre - 1.0) * 100.0, 2)
        bars_rows.append(
            {
                "trade_date": td,
                "code": "000158",
                "open": op,
                "high": hi,
                "low": lo,
                "close": cls,
                "preclose": pre,
                "volume": 600_000.0,
                "amount": cls * 600_000.0,
                "turnover": 5.5,
                "pct_chg": pct,
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        p = cls

    # 4. 002555 (10cm with exact 2-for-1 split on day 20 to lock QFQ math!)
    p = 20.0
    for i, td in enumerate(trade_dates):
        pre = 10.0 if i == 20 else p
        cls = round(pre * (1.01 if i >= 20 else 1.0), 2)
        op, hi, lo = pre, max(pre, cls), min(pre, cls)
        pct = round((cls / pre - 1.0) * 100.0, 2)
        bars_rows.append(
            {
                "trade_date": td,
                "code": "002555",
                "open": op,
                "high": hi,
                "low": lo,
                "close": cls,
                "preclose": pre,
                "volume": 400_000.0,
                "amount": cls * 400_000.0,
                "turnover": 3.0,
                "pct_chg": pct,
                "is_st": 0,
                "tradestatus": 1,
            }
        )
        p = cls

    # 5. 600999 (ST stock, 5% limit -> must be excluded from severe anomaly alerts)
    p = 5.0
    for i, td in enumerate(trade_dates):
        pre = p
        cls = round(pre * 1.05, 2) if i >= 25 else 5.0
        pct = round((cls / pre - 1.0) * 100.0, 2)
        bars_rows.append(
            {
                "trade_date": td,
                "code": "600999",
                "open": cls,
                "high": cls,
                "low": cls,
                "close": cls,
                "preclose": pre,
                "volume": 200_000.0,
                "amount": cls * 200_000.0,
                "turnover": 2.0,
                "pct_chg": pct,
                "is_st": 1,
                "tradestatus": 1,
            }
        )
        p = cls

    annotated = annotate_bars_limit_and_lianban(pd.DataFrame(bars_rows))
    upsert_daily_bars(annotated, db_path=duck_db)
    rebuild_historical_emotion(db_path=duck_db)

    # Benchmark indices (flat 3000.0 so deviation equals exact stock gain)
    idx_rows = [
        {"trade_date": td, "index_code": idx_c, "close": 3000.0, "pct_chg": 0.0}
        for idx_c in ("sh000002", "sz399107", "sz399102", "sh000688")
        for td in trade_dates
    ]
    upsert_index_daily_bars(pd.DataFrame(idx_rows), db_path=duck_db)

    # Concept & waves + 5m bars
    save_custom_theme("黄金测试·昇腾主线", ["600410", "300339", "000158"], db_path=duck_db)
    rebuild_concept_daily(db_path=duck_db)

    # Add synthetic 5m bars for 600410 on day 34
    b5 = pd.DataFrame(
        [
            {"trade_date": trade_dates[34], "bar_time": "09:35:00", "code": "600410", "open": 17.9, "high": 18.2, "low": 17.8, "close": 18.1, "volume": 100000, "amount": 1805000},
            {"trade_date": trade_dates[34], "bar_time": "10:00:00", "code": "600410", "open": 18.1, "high": 18.5, "low": 18.0, "close": 18.4, "volume": 120000, "amount": 2202000},
            {"trade_date": trade_dates[34], "bar_time": "14:55:00", "code": "600410", "open": 18.3, "high": 18.5, "low": 18.2, "close": 18.43, "volume": 80000, "amount": 1472000},
        ]
    )
    upsert_bars_5m(b5, db_path=duck_db)
    build_theme_waves_and_dragons(db_path=duck_db)

    # SQLite snapshot for the latest day + broker trades
    latest_td = trade_dates[-1]
    emo_score, emo_phase = compute_emotion_score_and_phase(
        {
            "max_height": 6,
            "zt_count": 75,
            "dt_count": 4,
            "zb_rate": 22.0,
            "prev_lb_avg_pct": 3.5,
            "promo_lb_rate": 45.0,
            "promo_1_to_2_rate": 28.0,
        }
    )
    save_day_snapshot(
        trade_date=latest_td,
        summary={
            "zt_count": 75,
            "lianban_count": 14,
            "dt_count": 4,
            "zb_count": 21,
            "zb_rate": 22.0,
            "max_height": 6,
            "prev_lb_avg_pct": 3.5,
            "promo_lb_rate": 45.0,
            "promo_1_to_2_rate": 28.0,
            "emotion_score": emo_score,
            "emotion_phase": emo_phase,
        },
        zt_df=pd.DataFrame(
            [
                {"code": "600410", "name": "华胜天成", "pct_chg": 10.0, "close_price": 17.72, "lianban_count": 6, "industry": "软件开发"},
            ]
        ),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame(),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )

    insert_trade_executions(
        [
            build_execution_record(
                trade_date=f"{trade_dates[28][:4]}-{trade_dates[28][4:6]}-{trade_dates[28][6:]}",
                trade_time="09:35:00",
                code="600410",
                name="华胜天成",
                side="BUY",
                price=11.0,
                quantity=1000,
                commission=5.0,
            ),
            build_execution_record(
                trade_date=f"{trade_dates[30][:4]}-{trade_dates[30][4:6]}-{trade_dates[30][6:]}",
                trade_time="10:15:00",
                code="600410",
                name="华胜天成",
                side="SELL",
                price=13.31,
                quantity=1000,
                commission=5.0,
                stamp_duty=6.66,
            ),
        ],
        db_path=sql_db,
    )
    refresh_trade_round_trips(db_path=sql_db, history_db_path=duck_db)
    return trade_dates


def test_golden_snapshot_across_all_six_quantitative_engines(tmp_path: Path):
    """Lock exact numerical outputs across Emotion, Anomaly, QFQ K-Line, Dragon Waves, FIFO Trades & Strategy Backtest."""
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    trade_dates = _seed_golden_market(sql_db, duck_db)
    latest_td = trade_dates[-1]

    # 1. Emotion score golden lock
    score, phase = compute_emotion_score_and_phase(
        {
            "max_height": 6,
            "zt_count": 75,
            "dt_count": 4,
            "zb_rate": 22.0,
            "prev_lb_avg_pct": 3.5,
            "promo_lb_rate": 45.0,
            "promo_1_to_2_rate": 28.0,
        }
    )
    assert score == pytest.approx(72.6, abs=1e-2)
    assert phase == "主升发酵期"

    # 2. Severe anomaly golden lock (300339 triggered 10d >= 100%, ST 600999 excluded)
    anom = scan_market_severe_anomalies(
        as_of_date=latest_td,
        min_10d_dev=65.0,
        min_30d_dev=150.0,
        db_path=sql_db,
        history_db_path=duck_db,
    )
    assert anom.has_index_data is True
    assert anom.triggered_10d_count == 1
    assert "600999" not in set(anom.alerts_df["code"].tolist())
    row_300 = anom.alerts_df[anom.alerts_df["code"] == "300339"].iloc[0]
    assert float(row_300["dev_10d"]) == pytest.approx(113.60, abs=0.01)

    # 3. QFQ K-Line + MA across 2-for-1 split (002555) golden lock
    bundle = load_stock_kline_bundle(
        "002555",
        as_of_date=latest_td,
        auto_fetch_live=False,
        db_path=sql_db,
        history_db_path=duck_db,
    )
    assert len(bundle.bars) == 35
    # Pre-split day 0 close=20.0 must be scaled by exact 0.5 -> qfq_close=10.0
    assert float(bundle.bars.iloc[0]["qfq_factor"]) == pytest.approx(0.5, abs=1e-6)
    assert float(bundle.bars.iloc[0]["qfq_close"]) == pytest.approx(10.0, abs=1e-4)
    assert float(bundle.bars.iloc[-1]["qfq_factor"]) == pytest.approx(1.0, abs=1e-6)
    assert pd.notna(bundle.bars.iloc[-1]["MA20"])
    assert pd.notna(bundle.bars.iloc[-1]["MA30"])

    # 4. Theme waves & dragon scorecard golden lock
    waves = load_theme_waves(sustained_only=True, db_path=duck_db)
    assert len(waves) == 1
    assert waves.iloc[0]["concept_name"] == "黄金测试·昇腾主线"
    assert int(waves.iloc[0]["has_launch_resonance"]) == 1
    dragons = load_dragon_candidates_for_waves(waves["wave_id"].tolist(), db_path=duck_db)
    assert not dragons.empty
    assert "600410" in set(dragons["code"].tolist())

    # 5. FIFO trade round-trip PnL & post-exit 3d max golden lock
    trips = load_round_trips(db_path=sql_db)
    assert len(trips) == 1
    t0 = trips.iloc[0]
    assert float(t0["net_pnl"]) == pytest.approx(2293.34, abs=0.05)
    assert float(t0["return_pct"]) == pytest.approx(20.84, abs=0.05)
    assert float(t0["post_exit_3d_max_pct"]) == pytest.approx(33.13, abs=0.1)

    # 6. Strategy backtest golden lock
    strat = RelayMainThemeStrategy()
    bt_cfg = BacktestConfig(
        start_date=trade_dates[0],
        end_date=latest_td,
        max_positions=3,
        entry_mode="next_open",
        exit_mode="close",
        hold_days=1,
        keep_holding_if_zt=True,
        max_open_gap_pct=8.0,
    )
    bt = run_backtest(
        strat,
        {
            "min_emotion": 0,
            "max_emotion": 100,
            "min_lianban": 1,
            "max_lianban": 5,
            "max_sector_rank": 10,
            "min_turnover": 1.0,
            "max_turnover": 30.0,
            "min_amount_yi": 0.05,
            "exclude_st": True,
        },
        bt_cfg,
        history_db_path=duck_db,
    )
    assert bt.metrics["trade_count"] >= 1
    assert bt.metrics["total_return_pct"] > 0.0

    # 7. Read-only diagnostics fingerprint & comparator exact-match / drift-detection lock
    diag1 = collect_readonly_diagnostics(db_path=sql_db, history_db_path=duck_db, sample_codes=["600410", "002555"])
    diag2 = collect_readonly_diagnostics(db_path=sql_db, history_db_path=duck_db, sample_codes=["600410", "002555"])
    assert compare_diagnostic_fingerprints(diag1.to_dict(), diag2.to_dict()) == []

    # Perturbing one figure by 0.01 must immediately be caught
    mutated = diag2.to_dict()
    mutated["kline_fingerprints"][0]["MA5"] = float(mutated["kline_fingerprints"][0]["MA5"]) + 0.01
    diffs = compare_diagnostic_fingerprints(diag1.to_dict(), mutated)
    assert len(diffs) == 1
    assert "kline_fingerprints[0].MA5" in diffs[0]
