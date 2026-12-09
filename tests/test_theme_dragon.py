"""Unit and integration tests for Phase 3 Concept Wave Engine, 20+10 Resonance, and Pruned 5m VWAP Initiative."""

import pandas as pd

from src.concept_sync import is_noise_concept_name, rebuild_concept_daily
from src.history_store import (
    get_dragon_stats,
    load_dragon_candidates_for_wave,
    load_theme_waves,
    upsert_bars_5m,
    upsert_concept_members,
    upsert_daily_bars,
    upsert_stock_meta,
)
from src.history_sync import annotate_bars_limit_and_lianban, rebuild_historical_emotion
from src.strategies import DragonInitiativeStrategy
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe
from src.theme_engine import build_theme_waves_and_dragons, compute_5m_vwap_metrics


def test_noise_concept_filter():
    assert is_noise_concept_name("融资融券") is True
    assert is_noise_concept_name("深股通") is True
    assert is_noise_concept_name("昨日涨停") is True
    assert is_noise_concept_name("低空经济") is False
    assert is_noise_concept_name("商业航天") is False
    assert is_noise_concept_name("绿电概念") is False


def test_theme_wave_resonance_pruning_and_5m_vwap(tmp_path):
    duck_file = tmp_path / "dragon.duckdb"

    # 5 stocks in concept "电力算力" (includes 1 ChiNext 300xxx 20cm + 4 Main-board 10cm)
    meta = pd.DataFrame(
        [
            {"code": "000001", "bs_code": "sz.000001", "name": "龙一主板", "industry": "电力", "board": "MAIN", "limit_pct": 10.0},
            {"code": "300001", "bs_code": "sz.300001", "name": "弹性20cm", "industry": "电力", "board": "CHINEXT", "limit_pct": 20.0},
            {"code": "000002", "bs_code": "sz.000002", "name": "龙二主板", "industry": "电力", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000003", "bs_code": "sz.000003", "name": "跟风三", "industry": "电力", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000004", "bs_code": "sz.000004", "name": "后排四", "industry": "电力", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_file)
    upsert_concept_members("BK9001", "电力算力", ["000001", "300001", "000002", "000003", "000004"], is_noise=0, db_path=duck_file)

    rows = [
        # Quiet day before launch (20261008)
        {"trade_date": "20261008", "code": "000001", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261008", "code": "300001", "open": 20.0, "high": 20.2, "low": 19.8, "close": 20.0, "preclose": 20.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261008", "code": "000002", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261008", "code": "000003", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261008", "code": "000004", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        # Launch day T0 (20261009): 000001 (10cm ZT) + 300001 (20cm ZT) + 000002 (10cm ZT) => 20cm+10cm RESONANCE!
        {"trade_date": "20261009", "code": "000001", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 2e6, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0},
        {"trade_date": "20261009", "code": "300001", "open": 20.2, "high": 24.0, "low": 20.0, "close": 24.0, "preclose": 20.0, "volume": 2e6, "amount": 4e8, "turnover": 10.0, "pct_chg": 20.0},
        {"trade_date": "20261009", "code": "000002", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 2e6, "amount": 3e8, "turnover": 7.0, "pct_chg": 10.0},
        {"trade_date": "20261009", "code": "000003", "open": 10.0, "high": 10.5, "low": 10.0, "close": 10.4, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": 4.0},
        {"trade_date": "20261009", "code": "000004", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": 1.0},
        # Day 2 (20261012): Fermentation (000001 2-board, 000002 2-board, 300001 +6%)
        {"trade_date": "20261012", "code": "000001", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 3e6, "amount": 4e8, "turnover": 10.0, "pct_chg": 10.0},
        {"trade_date": "20261012", "code": "300001", "open": 24.5, "high": 26.0, "low": 24.0, "close": 25.44, "preclose": 24.0, "volume": 3e6, "amount": 5e8, "turnover": 12.0, "pct_chg": 6.0},
        {"trade_date": "20261012", "code": "000002", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 3e6, "amount": 4e8, "turnover": 9.0, "pct_chg": 10.0},
        {"trade_date": "20261012", "code": "000003", "open": 10.5, "high": 10.8, "low": 10.3, "close": 10.5, "preclose": 10.4, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": 0.96},
        {"trade_date": "20261012", "code": "000004", "open": 10.1, "high": 10.2, "low": 9.9, "close": 10.0, "preclose": 10.1, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": -0.99},
        # Day 3 (20261013): DIVERGENCE DAY! Sector drops (000002/000003/000004 red->green), ONLY 000001 seals 3-board ZT!
        {"trade_date": "20261013", "code": "000001", "open": 12.0, "high": 13.31, "low": 11.8, "close": 13.31, "preclose": 12.1, "volume": 4e6, "amount": 5e8, "turnover": 12.0, "pct_chg": 10.0},
        {"trade_date": "20261013", "code": "300001", "open": 25.0, "high": 26.2, "low": 24.5, "close": 25.8, "preclose": 25.44, "volume": 3e6, "amount": 4e8, "turnover": 11.0, "pct_chg": 1.42},
        {"trade_date": "20261013", "code": "000002", "open": 11.8, "high": 12.2, "low": 11.4, "close": 11.5, "preclose": 12.1, "volume": 3e6, "amount": 3e8, "turnover": 10.0, "pct_chg": -4.96},
        {"trade_date": "20261013", "code": "000003", "open": 10.2, "high": 10.3, "low": 9.8, "close": 9.9, "preclose": 10.5, "volume": 1e6, "amount": 1e8, "turnover": 5.0, "pct_chg": -5.71},
        {"trade_date": "20261013", "code": "000004", "open": 9.8, "high": 9.9, "low": 9.4, "close": 9.5, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": -5.0},
        # Day 4 (20261014): Follow-through after buying dragon at next_open
        {"trade_date": "20261014", "code": "000001", "open": 13.5, "high": 14.64, "low": 13.4, "close": 14.64, "preclose": 13.31, "volume": 4e6, "amount": 6e8, "turnover": 12.0, "pct_chg": 10.0},
        {"trade_date": "20261014", "code": "300001", "open": 26.0, "high": 27.0, "low": 25.5, "close": 26.5, "preclose": 25.8, "volume": 3e6, "amount": 4e8, "turnover": 10.0, "pct_chg": 2.71},
        {"trade_date": "20261014", "code": "000002", "open": 11.6, "high": 11.8, "low": 11.2, "close": 11.4, "preclose": 11.5, "volume": 2e6, "amount": 2e8, "turnover": 8.0, "pct_chg": -0.87},
        {"trade_date": "20261014", "code": "000003", "open": 9.9, "high": 10.0, "low": 9.7, "close": 9.8, "preclose": 9.9, "volume": 1e6, "amount": 1e8, "turnover": 4.0, "pct_chg": -1.01},
        {"trade_date": "20261014", "code": "000004", "open": 9.5, "high": 9.6, "low": 9.3, "close": 9.4, "preclose": 9.5, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": -1.05},
        # Day 5 (20261015): 000001 exits
        {"trade_date": "20261015", "code": "000001", "open": 15.0, "high": 15.3, "low": 14.7, "close": 14.9, "preclose": 14.64, "volume": 4e6, "amount": 6e8, "turnover": 15.0, "pct_chg": 1.78},
        {"trade_date": "20261015", "code": "300001", "open": 26.4, "high": 26.8, "low": 25.9, "close": 26.0, "preclose": 26.5, "volume": 2e6, "amount": 3e8, "turnover": 9.0, "pct_chg": -1.89},
        {"trade_date": "20261015", "code": "000002", "open": 11.4, "high": 11.5, "low": 11.0, "close": 11.1, "preclose": 11.4, "volume": 2e6, "amount": 2e8, "turnover": 7.0, "pct_chg": -2.63},
        {"trade_date": "20261015", "code": "000003", "open": 9.8, "high": 9.9, "low": 9.6, "close": 9.7, "preclose": 9.8, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": -1.02},
        {"trade_date": "20261015", "code": "000004", "open": 9.4, "high": 9.5, "low": 9.2, "close": 9.3, "preclose": 9.4, "volume": 1e6, "amount": 1e8, "turnover": 3.0, "pct_chg": -1.06},
    ]
    for r in rows:
        r["is_st"] = 0
        r["tradestatus"] = 1

    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows)), db_path=duck_file)
    rebuild_historical_emotion(db_path=duck_file)
    cd_cnt = rebuild_concept_daily(db_path=duck_file, min_members=3, max_members=250)
    assert cd_cnt == 6

    # Add pruned 5-minute bars for Divergence Day 20261013 (000001 dips then seals ZT first at 10:00!)
    bars_5m = pd.DataFrame(
        [
            {"trade_date": "20261013", "bar_time": "09:35", "code": "000001", "open": 12.0, "high": 12.1, "low": 11.8, "close": 11.9, "volume": 1e6, "amount": 1.19e7},
            {"trade_date": "20261013", "bar_time": "09:40", "code": "000001", "open": 11.9, "high": 12.6, "low": 11.85, "close": 12.5, "volume": 1e6, "amount": 1.25e7},
            {"trade_date": "20261013", "bar_time": "10:00", "code": "000001", "open": 12.6, "high": 13.31, "low": 12.6, "close": 13.31, "volume": 2e6, "amount": 2.662e7},
            {"trade_date": "20261013", "bar_time": "15:00", "code": "000001", "open": 13.31, "high": 13.31, "low": 13.31, "close": 13.31, "volume": 1e6, "amount": 1.331e7},
            # 300001 stays slightly above VWAP but does NOT hit ZT
            {"trade_date": "20261013", "bar_time": "09:35", "code": "300001", "open": 25.0, "high": 25.5, "low": 24.8, "close": 25.4, "volume": 1e6, "amount": 2.54e7},
            {"trade_date": "20261013", "bar_time": "10:30", "code": "300001", "open": 25.4, "high": 26.2, "low": 25.3, "close": 25.8, "volume": 1e6, "amount": 2.58e7},
            {"trade_date": "20261013", "bar_time": "15:00", "code": "300001", "open": 25.8, "high": 25.9, "low": 25.7, "close": 25.8, "volume": 1e6, "amount": 2.58e7},
        ]
    )
    upsert_bars_5m(bars_5m, db_path=duck_file)

    w_cnt, c_cnt = build_theme_waves_and_dragons(db_path=duck_file)
    assert w_cnt == 1
    assert c_cnt > 0

    waves = load_theme_waves(sustained_only=True, db_path=duck_file)
    assert len(waves) == 1
    w = waves.iloc[0]
    assert w["concept_name"] == "电力算力"
    assert w["launch_date"] == "20261009"
    assert int(w["has_launch_resonance"]) == 1
    assert int(w["sustained_3d"]) == 1

    # Verify pruned candidates on Divergence Day 20261013 (000003 & 000004 pruned out!)
    div_cands = load_dragon_candidates_for_wave(w["wave_id"], trade_date="20261013", db_path=duck_file)
    assert len(div_cands) <= 3
    assert set(div_cands["code"]).issubset({"000001", "300001", "000002"})
    top_dragon = div_cands.iloc[0]
    assert top_dragon["code"] == "000001"
    assert int(top_dragon["is_divergence_day"]) == 1
    assert int(top_dragon["close_above_vwap"]) == 1
    assert int(top_dragon["intraday_div_to_zt"]) == 1
    assert int(top_dragon["first_mover_rank"]) == 1
    assert "日内分歧转一致上板" in top_dragon["evidence_tags"]
    assert "最先拉起带动#1" in top_dragon["evidence_tags"]

    # Verify DragonInitiativeStrategy backtest & EOD probe end-to-end
    strat = DragonInitiativeStrategy()
    params = strat.default_params()
    params["min_emotion"] = 0
    params["max_emotion"] = 100
    params["require_vwap_hold"] = True
    params["require_resonance"] = True

    td, mkt, probe_df = run_eod_probe(strat, params, trade_date="20261013", history_db_path=duck_file)
    assert td == "20261013"
    assert len(probe_df) == 1
    assert probe_df.iloc[0]["code"] == "000001"

    cfg = BacktestConfig(
        start_date="20261009",
        end_date="20261015",
        entry_mode="next_open",
        exit_mode="close",
        hold_days=1,
        keep_holding_if_zt=True,
    )
    res = run_backtest(strat, params, cfg, history_db_path=duck_file)
    assert res.metrics["trade_count"] == 1
    assert res.trades.iloc[0]["code"] == "000001"
    assert res.trades.iloc[0]["net_pnl"] > 0

    d_stats = get_dragon_stats(db_path=duck_file)
    assert d_stats["sustained_waves"] == 1
    assert d_stats["bars_5m_pairs"] == 2


def test_custom_theme_name_resolution_and_f10_upsert(tmp_path):
    from src.history_store import (
        delete_custom_theme,
        load_custom_themes,
        load_f10_tagged_codes,
        save_custom_theme,
        upsert_f10_stock_concepts,
    )

    duck_file = tmp_path / "custom_f10.duckdb"
    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "002261", "bs_code": "sz.002261", "name": "拓维信息", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_file)

    # Save custom Kaipanla theme by Chinese names + code mix
    cc, matched, unmatched = save_custom_theme("开盘啦·华为昇腾", ["华胜天成", "000158", "拓维信息", "不存在股票"], db_path=duck_file)
    assert cc.startswith("CUSTOM_")
    assert set(matched) == {"600410", "000158", "002261"}
    assert unmatched == ["不存在股票"]

    # Upsert F10 incremental tags and verify CUSTOM_ theme stays intact
    written = upsert_f10_stock_concepts(
        {
            "600410": [("995", "华为昇腾"), ("1134", "算力概念")],
            "000158": [("995", "华为昇腾")],
        },
        db_path=duck_file,
    )
    assert written == 3
    assert load_f10_tagged_codes(db_path=duck_file) == {"600410", "000158"}

    custom_df = load_custom_themes(db_path=duck_file)
    assert len(custom_df) == 1
    assert custom_df.iloc[0]["concept_name"] == "开盘啦·华为昇腾"

    delete_custom_theme(cc, db_path=duck_file)
    assert load_custom_themes(db_path=duck_file).empty


def test_overlapping_multilabel_tags_without_bar_duplication(tmp_path):
    """One stock may carry multiple overlapping concept tags while daily_bars stays stored once."""
    from src.history_store import (
        get_history_connection,
        load_f10_stats,
        load_recent_concept_heat,
        load_stock_concept_tags_map,
        save_custom_theme,
        upsert_f10_stock_concepts,
    )

    duck_file = tmp_path / "multilabel.duckdb"
    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "002261", "bs_code": "sz.002261", "name": "拓维信息", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "300339", "bs_code": "sz.300339", "name": "润和软件", "industry": "IT", "board": "CHINEXT", "limit_pct": 20.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_file)

    # 600410 belongs to BOTH custom theme and multiple overlapping F10 concepts (芯片概念 + 华为鸿蒙 + 华为昇腾)
    save_custom_theme("开盘啦·华为昇腾", ["华胜天成", "常山北明", "拓维信息", "润和软件"], db_path=duck_file)
    upsert_f10_stock_concepts(
        {
            "600410": [("1001", "芯片概念"), ("1002", "华为鸿蒙"), ("1003", "华为昇腾")],
            "000158": [("1002", "华为鸿蒙"), ("1003", "华为昇腾")],
            "002261": [("1001", "芯片概念"), ("1002", "华为鸿蒙"), ("1003", "华为昇腾")],
            "300339": [("1001", "芯片概念"), ("1002", "华为鸿蒙")],
        },
        db_path=duck_file,
    )

    # Insert 1 daily bar per stock on 20261207 (all ZT)
    bars = pd.DataFrame(
        [
            {"trade_date": "20261207", "code": "600410", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 2e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261207", "code": "000158", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 2e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261207", "code": "002261", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 2e8, "turnover": 8.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            {"trade_date": "20261207", "code": "300339", "open": 20.0, "high": 24.0, "low": 20.0, "close": 24.0, "preclose": 20.0, "volume": 1e6, "amount": 3e8, "turnover": 10.0, "pct_chg": 20.0, "is_st": 0, "tradestatus": 1},
        ]
    )
    upsert_daily_bars(annotate_bars_limit_and_lianban(bars), db_path=duck_file)
    rebuild_concept_daily(db_path=duck_file, min_members=2, max_members=250)

    # Underlying bar storage MUST stay exactly 1 row per stock (no duplication)
    with get_history_connection(duck_file, read_only=True) as conn:
        cnt_600410 = conn.execute("SELECT COUNT(*) FROM daily_bars WHERE code = '600410'").fetchone()[0]
    assert cnt_600410 == 1

    # Tag map returns ALL overlapping tags with CUSTOM_* prioritized first
    tag_map = load_stock_concept_tags_map(["600410", "000158"], db_path=duck_file)
    assert tag_map["600410"][0] == "开盘啦·华为昇腾"
    assert set(tag_map["600410"]) == {"开盘啦·华为昇腾", "芯片概念", "华为鸿蒙", "华为昇腾"}
    assert set(tag_map["000158"]) == {"开盘啦·华为昇腾", "华为鸿蒙", "华为昇腾"}

    # Recent concept heat reflects overlapping counts across every concept cleanly
    heat_df = load_recent_concept_heat("20261207", days=5, db_path=duck_file)
    heat_map = dict(zip(heat_df["concept_name"], heat_df["zt_count"]))
    assert heat_map["芯片概念"] == 3
    assert heat_map["华为鸿蒙"] == 4
    assert heat_map["开盘啦·华为昇腾"] == 4

    f10_stats = load_f10_stats(db_path=duck_file)
    assert f10_stats == {"f10_stocks": 4, "custom_themes": 1}


def test_multi_wave_flat_dragon_query_and_incremental_rebuild(tmp_path):
    """Multi-wave query keeps overlapping stock under each theme (no dedup) and incremental rebuild preserves older waves."""
    from src.history_store import load_dragon_candidates_for_waves

    duck_file = tmp_path / "multi_wave.duckdb"
    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "002261", "bs_code": "sz.002261", "name": "拓维信息", "industry": "IT", "board": "MAIN", "limit_pct": 10.0},
            {"code": "300339", "bs_code": "sz.300339", "name": "润和软件", "industry": "IT", "board": "CHINEXT", "limit_pct": 20.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_file)
    # Stock 600410 sits in BOTH Theme A (华为昇腾) and Theme B (华为鸿蒙)
    upsert_concept_members("CUSTOM_A", "华为昇腾", ["600410", "000158", "002261"], is_noise=0, db_path=duck_file)
    upsert_concept_members("CUSTOM_B", "华为鸿蒙", ["600410", "000158", "300339"], is_noise=0, db_path=duck_file)

    rows = [
        # Quiet day
        {"trade_date": "20261102", "code": "600410", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261102", "code": "000158", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261102", "code": "002261", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        {"trade_date": "20261102", "code": "300339", "open": 20.0, "high": 20.2, "low": 19.8, "close": 20.0, "preclose": 20.0, "volume": 1e6, "amount": 1e8, "turnover": 2.0, "pct_chg": 0.0},
        # Launch day
        {"trade_date": "20261103", "code": "600410", "open": 10.2, "high": 11.0, "low": 10.1, "close": 11.0, "preclose": 10.0, "volume": 2e6, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0},
        {"trade_date": "20261103", "code": "000158", "open": 10.2, "high": 11.0, "low": 10.1, "close": 11.0, "preclose": 10.0, "volume": 2e6, "amount": 3e8, "turnover": 8.0, "pct_chg": 10.0},
        {"trade_date": "20261103", "code": "002261", "open": 10.1, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 2e6, "amount": 2e8, "turnover": 7.0, "pct_chg": 10.0},
        {"trade_date": "20261103", "code": "300339", "open": 20.5, "high": 24.0, "low": 20.2, "close": 24.0, "preclose": 20.0, "volume": 2e6, "amount": 4e8, "turnover": 9.0, "pct_chg": 20.0},
        # Day 2
        {"trade_date": "20261104", "code": "600410", "open": 11.2, "high": 12.1, "low": 11.1, "close": 12.1, "preclose": 11.0, "volume": 3e6, "amount": 4e8, "turnover": 10.0, "pct_chg": 10.0},
        {"trade_date": "20261104", "code": "000158", "open": 11.1, "high": 11.6, "low": 11.0, "close": 11.5, "preclose": 11.0, "volume": 2e6, "amount": 3e8, "turnover": 8.0, "pct_chg": 4.55},
        {"trade_date": "20261104", "code": "002261", "open": 11.0, "high": 11.5, "low": 10.8, "close": 11.3, "preclose": 11.0, "volume": 2e6, "amount": 2e8, "turnover": 7.0, "pct_chg": 2.73},
        {"trade_date": "20261104", "code": "300339", "open": 24.2, "high": 25.5, "low": 23.8, "close": 25.0, "preclose": 24.0, "volume": 2e6, "amount": 4e8, "turnover": 10.0, "pct_chg": 4.17},
    ]
    for r in rows:
        r["is_st"] = 0
        r["tradestatus"] = 1

    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows)), db_path=duck_file)
    rebuild_historical_emotion(db_path=duck_file)
    rebuild_concept_daily(db_path=duck_file, min_members=2, max_members=250)
    w_cnt, c_cnt = build_theme_waves_and_dragons(db_path=duck_file)
    assert w_cnt == 2
    assert c_cnt > 0

    waves = load_theme_waves(sustained_only=False, db_path=duck_file)
    all_wids = waves["wave_id"].tolist()
    flat = load_dragon_candidates_for_waves(all_wids, trade_date="20261104", db_path=duck_file)
    # 600410 appears under BOTH 华为昇腾 and 华为鸿蒙 in flat multi-wave view
    h_rows = flat[flat["code"] == "600410"]
    assert set(h_rows["concept_name"]) == {"华为昇腾", "华为鸿蒙"}

    # Incremental 30-day rebuild produces the exact same wave/candidate totals
    w_inc, c_inc = build_theme_waves_and_dragons(incremental_days=30, db_path=duck_file)
    assert w_inc == w_cnt
    assert c_inc == c_cnt


