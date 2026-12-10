"""Offline unit tests for forward-adjusted K-line engine, live top-up, B/S alignment & modal state."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import sys

import numpy as np
import pandas as pd
import pytest

from src.db import init_db, insert_trade_executions, save_day_snapshot
from src.history_store import (
    get_history_connection,
    init_history_db,
    load_stock_dragon_waves,
    load_stock_kline,
    load_stock_search_catalog,
    load_sync_checkpoints,
    save_custom_theme,
    upsert_daily_bars,
    upsert_index_daily_bars,
    upsert_stock_meta,
)
from src.kline_engine import (
    MA_WINDOWS,
    adjust_executions_to_qfq,
    clear_live_bar_cache,
    compute_qfq_bars_and_mas,
    detect_missing_trade_days,
    load_stock_kline_bundle,
    parse_tx_spot_quote_line,
    sync_single_stock_recent_bars,
)
from src.trade_analytics import refresh_trade_round_trips
from src.trade_importer import build_execution_record
from ui.stock_viewer import (
    build_qfq_kline_figure,
    resolve_dataframe_row_selection_trigger,
)


def _make_synthetic_bars(
    n_days: int = 270,
    *,
    code: str = "000158",
    start_date: str = "20250102",
    split_idx: int | None = 200,
    dividend_idx: int | None = 240,
) -> pd.DataFrame:
    """Create synthetic unadjusted OHLCV bars with optional 10-for-10 split and cash dividend."""
    dates = pd.bdate_range(start_date, periods=n_days).strftime("%Y%m%d").tolist()
    rows = []
    close = 20.0
    for i, td in enumerate(dates):
        if i == 0:
            preclose = 20.0
        elif split_idx is not None and i == split_idx:
            # 10-for-10 stock split: exchange reference preclose halves
            preclose = round(close / 2.0, 4)
        elif dividend_idx is not None and i == dividend_idx:
            # Cash dividend of 0.50 RMB per share
            preclose = round(close - 0.50, 4)
        else:
            preclose = close

        # Steady +0.2% daily drift with clean high/low envelope
        pct = 0.2 if (i % 7 != 0) else -0.3
        close = round(preclose * (1.0 + pct / 100.0), 4)
        open_p = round(preclose * 1.0005, 4)
        high_p = round(max(open_p, close) * 1.01, 4)
        low_p = round(min(open_p, close) * 0.99, 4)
        rows.append(
            {
                "trade_date": td,
                "code": code,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close,
                "preclose": preclose,
                "volume": 1_000_000.0,
                "amount": close * 1_000_000.0,
                "turnover": 3.5,
                "pct_chg": pct,
                "is_st": 0,
                "tradestatus": 1,
                "is_zt": 1 if i == n_days - 2 else 0,
                "is_dt": 0,
                "touched_zt": 1 if i == n_days - 3 else 0,
                "lianban_count": 1 if i == n_days - 2 else 0,
            }
        )
    return pd.DataFrame(rows)


def test_compute_qfq_bars_and_mas_across_split_and_dividend():
    raw = _make_synthetic_bars(270, split_idx=200, dividend_idx=240)
    qfq = compute_qfq_bars_and_mas(raw)

    assert len(qfq) == 270
    # Latest bar stays anchored at real unadjusted close (qfq_factor == 1.0)
    assert qfq["qfq_factor"].iloc[-1] == pytest.approx(1.0, abs=1e-9)
    assert qfq["qfq_close"].iloc[-1] == pytest.approx(raw["close"].iloc[-1], abs=1e-4)

    # Across the 10-for-10 split day (index 200), QFQ continuity must have NO -50% cliff
    split_day_return = (qfq["qfq_close"].iloc[200] / qfq["qfq_close"].iloc[199] - 1.0) * 100.0
    assert split_day_return == pytest.approx(raw["pct_chg"].iloc[200], abs=0.05)

    # Across the cash-dividend day (index 240), QFQ return matches official pct_chg
    div_day_return = (qfq["qfq_close"].iloc[240] / qfq["qfq_close"].iloc[239] - 1.0) * 100.0
    assert div_day_return == pytest.approx(raw["pct_chg"].iloc[240], abs=0.05)

    # Verify all 6 MAs exist and MA250 is populated on the tail (>= 250 bars)
    for w in MA_WINDOWS:
        col = f"MA{w}"
        assert col in qfq.columns
        assert pd.notna(qfq[col].iloc[-1])

    # Pre-split day (index 199) factor should be ~0.5 * dividend_factor
    assert qfq["qfq_factor"].iloc[199] < 0.51
    expected_ma250_last = round(float(qfq["qfq_close"].tail(250).mean()), 2)
    assert qfq["MA250"].iloc[-1] == pytest.approx(expected_ma250_last, abs=0.01)


def test_adjust_executions_to_qfq_aligns_pre_split_trades():
    raw = _make_synthetic_bars(260, split_idx=200, dividend_idx=None)
    qfq = compute_qfq_bars_and_mas(raw)

    pre_split_date = str(raw["trade_date"].iloc[150])
    pre_split_raw_px = float(raw["close"].iloc[150])
    post_split_date = str(raw["trade_date"].iloc[220])
    post_split_raw_px = float(raw["close"].iloc[220])

    exec_df = pd.DataFrame(
        [
            {"trade_date": pre_split_date, "side": "BUY", "price": pre_split_raw_px, "quantity": 1000},
            {"trade_date": post_split_date, "side": "SELL", "price": post_split_raw_px, "quantity": 2000},
        ]
    )
    adj = adjust_executions_to_qfq(exec_df, qfq)
    # Pre-split buy price is halved onto QFQ coordinate space while raw_price stays untouched
    assert adj["raw_price"].iloc[0] == pytest.approx(pre_split_raw_px, abs=1e-4)
    assert adj["plot_price"].iloc[0] == pytest.approx(pre_split_raw_px * 0.5, abs=0.02)
    # Post-split sell price stays at 1.0x
    assert adj["plot_price"].iloc[1] == pytest.approx(post_split_raw_px, abs=0.02)


def test_parse_tx_spot_quote_line_extracts_full_ohlcv():
    fields = [""] * 45
    fields[1] = "常山北明"
    fields[2] = "000158"
    fields[3] = "25.25"     # close
    fields[4] = "23.72"     # preclose
    fields[5] = "24.10"     # open
    fields[6] = "123456"    # volume (hands)
    fields[30] = "20261209150003"
    fields[32] = "6.45"     # pct_chg
    fields[33] = "25.80"    # high
    fields[34] = "23.90"    # low
    fields[35] = "25.25/123456/3085000000"
    fields[37] = "308500"   # amount in 万元 -> 3.085B
    fields[38] = "8.42"     # turnover %
    line = 'v_sz000158="' + "~".join(fields) + '";'

    parsed = parse_tx_spot_quote_line(line, expected_code="000158")
    assert parsed is not None
    assert parsed["trade_date"] == "20261209"
    assert parsed["open"] == pytest.approx(24.10)
    assert parsed["high"] == pytest.approx(25.80)
    assert parsed["low"] == pytest.approx(23.90)
    assert parsed["close"] == pytest.approx(25.25)
    assert parsed["preclose"] == pytest.approx(23.72)
    assert parsed["amount"] == pytest.approx(3.085e9)
    assert parsed["turnover"] == pytest.approx(8.42)
    assert parsed["is_live"] is True

    # Mismatched code is rejected
    assert parse_tx_spot_quote_line(line, expected_code="600410") is None


def test_detect_missing_trade_days_and_multiday_gap_protection(tmp_path: Path, monkeypatch):
    sqlite_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    init_db(sqlite_db)
    init_history_db(duck_db)

    raw = _make_synthetic_bars(60, code="000158", start_date="20260901", split_idx=None, dividend_idx=None)
    local_dates = raw["trade_date"].tolist()
    upsert_daily_bars(raw, db_path=duck_db)
    upsert_stock_meta(
        pd.DataFrame([{"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "计算机", "board": "MAIN", "limit_pct": 10.0}]),
        db_path=duck_db,
    )

    # Index has 2 newer trading days beyond daily_bars -> multi-day gap!
    last_dt = datetime.strptime(local_dates[-1], "%Y%m%d")
    d1 = (last_dt + timedelta(days=1)).strftime("%Y%m%d")
    d2 = (last_dt + timedelta(days=2)).strftime("%Y%m%d")
    idx_rows = [{"trade_date": td, "index_code": "sz399107", "close": 2000.0, "pct_chg": 0.0} for td in local_dates[-35:] + [d1, d2]]
    upsert_index_daily_bars(pd.DataFrame(idx_rows), db_path=duck_db)

    # Even if qt.gtimg.cn were available, a 2-day gap MUST NOT stitch a jump candle
    live_called = {"count": 0}

    def _fake_live(code: str, **kwargs):
        live_called["count"] += 1
        return {
            "trade_date": d2,
            "code": code,
            "name": "常山北明",
            "open": 25.0,
            "high": 26.0,
            "low": 24.5,
            "close": 25.5,
            "preclose": 24.0,
            "volume": 1e6,
            "amount": 2.5e7,
            "turnover": 5.0,
            "pct_chg": 6.25,
            "is_st": 0,
            "tradestatus": 1,
            "is_live": True,
        }

    monkeypatch.setattr("src.kline_engine.fetch_tx_live_bar", _fake_live)
    bundle_gap = load_stock_kline_bundle(
        "000158",
        as_of_date=d2,
        auto_fetch_live=True,
        db_path=sqlite_db,
        history_db_path=duck_db,
    )
    assert len(bundle_gap.missing_trade_days) == 2
    assert bundle_gap.live_bar_used is False
    assert live_called["count"] == 0
    assert bundle_gap.data_max_date == local_dates[-1]

    # When only 1 day is missing (as_of_date == d1), 1-day live top-up blends seamlessly
    def _fake_live_d1(code: str, **kwargs):
        bar = _fake_live(code, **kwargs)
        bar["trade_date"] = d1
        bar["preclose"] = float(raw["close"].iloc[-1])
        return bar

    monkeypatch.setattr("src.kline_engine.fetch_tx_live_bar", _fake_live_d1)
    bundle_live = load_stock_kline_bundle(
        "000158",
        as_of_date=d1,
        auto_fetch_live=True,
        db_path=sqlite_db,
        history_db_path=duck_db,
    )
    assert bundle_live.live_bar_used is True
    assert bundle_live.data_max_date == d1
    assert bundle_live.missing_trade_days == []
    assert len(bundle_live.bars) == len(raw) + 1


def test_sync_single_stock_recent_bars_mocked_baostock(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "history.duckdb"
    init_history_db(duck_db)
    clear_live_bar_cache()

    fake_rows = [
        ["2026-12-08", "sz.000158", "23.80", "24.50", "23.50", "24.20", "23.72", "5000000", "120000000", "4.2", "2.02", "0", "1"],
        ["2026-12-09", "sz.000158", "24.30", "26.62", "24.10", "26.62", "24.20", "8000000", "210000000", "6.8", "10.00", "0", "1"],
    ]
    fake_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]

    class _FakeRS:
        error_code = "0"
        error_msg = ""
        fields = fake_fields

        def __init__(self, rows):
            self._rows = rows
            self._idx = -1

        def next(self):
            self._idx += 1
            return self._idx < len(self._rows)

        def get_row_data(self):
            return self._rows[self._idx]

    fake_bs = SimpleNamespace(
        login=lambda: SimpleNamespace(error_code="0", error_msg=""),
        logout=lambda: None,
        query_history_k_data_plus=lambda *args, **kwargs: _FakeRS(fake_rows),
    )
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    written, max_td = sync_single_stock_recent_bars("000158", db_path=duck_db)
    assert written == 2
    assert max_td == "20261209"

    stored = load_stock_kline("000158", db_path=duck_db)
    assert len(stored) == 2
    assert int(stored.iloc[-1]["is_zt"]) == 1
    assert int(stored.iloc[-1]["lianban_count"]) == 1
    cps = load_sync_checkpoints(db_path=duck_db)
    assert cps["000158"] == "20261209"


def test_load_bundle_end_to_end_and_plotly_figure(tmp_path: Path):
    sqlite_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    init_db(sqlite_db)
    init_history_db(duck_db)

    # 270 days with a huge surge at the end to trigger severe anomaly T+1 line
    raw = _make_synthetic_bars(270, code="000158", start_date="20250102", split_idx=180, dividend_idx=None)
    # Ramp final 9 bars +10% daily so 10-day deviation crosses +100%
    for idx in range(261, 270):
        prev_c = float(raw.loc[idx - 1, "close"])
        new_c = round(prev_c * 1.10, 2)
        raw.loc[idx, "preclose"] = prev_c
        raw.loc[idx, "open"] = round(prev_c * 1.02, 2)
        raw.loc[idx, "high"] = new_c
        raw.loc[idx, "low"] = round(prev_c * 1.01, 2)
        raw.loc[idx, "close"] = new_c
        raw.loc[idx, "pct_chg"] = 10.0
        raw.loc[idx, "is_zt"] = 1
        raw.loc[idx, "lianban_count"] = idx - 260

    upsert_daily_bars(raw, db_path=duck_db)
    upsert_stock_meta(
        pd.DataFrame([{"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "计算机", "board": "MAIN", "limit_pct": 10.0}]),
        db_path=duck_db,
    )
    save_custom_theme("开盘啦·华为鸿蒙", ["000158"], db_path=duck_db)

    dates = raw["trade_date"].tolist()
    upsert_index_daily_bars(
        pd.DataFrame([{"trade_date": td, "index_code": "sz399107", "close": 2000.0, "pct_chg": 0.0} for td in dates[-50:]]),
        db_path=duck_db,
    )
    waves_df = pd.DataFrame(
        [
            {
                "wave_id": "CUSTOM_HM_W1",
                "concept_code": "CUSTOM_HM",
                "concept_name": "开盘啦·华为鸿蒙",
                "launch_date": dates[-15],
                "end_date": dates[-1],
                "status": "ACTIVE",
                "duration_days": 15,
                "sustained_3d": 1,
                "launch_score": 88.0,
                "has_launch_resonance": 1,
                "peak_zt_count": 12,
                "peak_max_height": 9,
                "divergence_dates_json": "[]",
            }
        ]
    )
    cands_df = pd.DataFrame(
        [
            {
                "wave_id": "CUSTOM_HM_W1",
                "trade_date": dates[-2],
                "code": "000158",
                "concept_code": "CUSTOM_HM",
                "concept_name": "开盘啦·华为鸿蒙",
                "name": "常山北明",
                "wave_day_num": 14,
                "cum_ret_since_launch": 95.0,
                "gain_rank_in_theme": 1,
                "lianban_count": 8,
                "is_divergence_day": 1,
                "daily_initiative_score": 55.0,
                "intraday_5m_score": 36.0,
                "total_dragon_score": 91.0,
                "evidence_tags": "波段涨幅第1",
            }
        ]
    )
    with get_history_connection(duck_db) as conn:
        conn.register("tmp_w", waves_df)
        conn.execute(
            """
            INSERT INTO theme_waves (
                wave_id, concept_code, concept_name, launch_date, end_date, status,
                duration_days, sustained_3d, launch_score, has_launch_resonance,
                peak_zt_count, peak_max_height, divergence_dates_json
            ) SELECT * FROM tmp_w
            """
        )
        conn.unregister("tmp_w")
        conn.register("tmp_c", cands_df)
        conn.execute(
            """
            INSERT INTO dragon_candidates (
                wave_id, trade_date, code, concept_code, concept_name, name,
                wave_day_num, cum_ret_since_launch, gain_rank_in_theme, lianban_count,
                is_divergence_day, daily_initiative_score, intraday_5m_score,
                total_dragon_score, evidence_tags
            ) SELECT * FROM tmp_c
            """
        )
        conn.unregister("tmp_c")

    # Add personal B/S trades in SQLite
    buy_rec = build_execution_record(
        trade_date=dates[-10],
        trade_time="09:40:00",
        code="000158",
        name="常山北明",
        side="BUY",
        price=float(raw["close"].iloc[-10]),
        quantity=1000,
        commission=5.0,
    )
    sell_rec = build_execution_record(
        trade_date=dates[-3],
        trade_time="14:15:00",
        code="000158",
        name="常山北明",
        side="SELL",
        price=float(raw["close"].iloc[-3]),
        quantity=1000,
        commission=10.0,
    )
    insert_trade_executions([buy_rec, sell_rec], db_path=sqlite_db)
    refresh_trade_round_trips(db_path=sqlite_db, history_db_path=duck_db)

    # Catalog & waves helper checks
    cat = load_stock_search_catalog(db_path=duck_db)
    assert list(cat["code"]) == ["000158"]
    sw = load_stock_dragon_waves("000158", db_path=duck_db)
    assert len(sw) == 1 and sw.iloc[0]["concept_name"] == "开盘啦·华为鸿蒙"

    bundle = load_stock_kline_bundle(
        "000158",
        as_of_date=dates[-1],
        auto_fetch_live=False,
        db_path=sqlite_db,
        history_db_path=duck_db,
    )
    assert bundle.name == "常山北明"
    assert "开盘啦·华为鸿蒙" in bundle.concept_tags
    assert bundle.anomaly_info is not None
    assert bundle.anomaly_info["should_draw_line"] is True
    assert len(bundle.executions) == 2
    assert len(bundle.round_trips) == 1

    # Build 60-day view figure and verify MA250 is still drawn cleanly from pre-computed full series!
    fig = build_qfq_kline_figure(bundle, window_bars=60)
    trace_names = [t.name for t in fig.data]
    assert "前复权日K" in trace_names
    for w in MA_WINDOWS:
        assert f"MA{w}" in trace_names
    assert "买入 (B)" in trace_names
    assert "卖出 (S)" in trace_names
    assert "成交额(亿)" in trace_names
    assert "换手率(%)" in trace_names
    assert fig.layout.xaxis.type == "category"
    assert fig.layout.xaxis2.type == "category"
    # Anomaly horizontal line + wave vertical band both live in layout.shapes
    assert len(fig.layout.shapes) >= 2


def test_dataframe_row_selection_trigger_debounce_state_machine():
    codes = ["000158", "600410", "300059"]

    # 1. First click on row 1 -> triggers dialog and remembers (1, "600410")
    trig, state = resolve_dataframe_row_selection_trigger([1], codes, None)
    assert trig == "600410"
    assert state == (1, "600410")

    # 2. Unrelated filter rerun with same row 1 still highlighted -> MUST NOT re-open
    trig2, state2 = resolve_dataframe_row_selection_trigger([1], codes, state)
    assert trig2 is None
    assert state2 == (1, "600410")

    # 3. Clicking a different row 0 -> opens new stock
    trig3, state3 = resolve_dataframe_row_selection_trigger([0], codes, state2)
    assert trig3 == "000158"
    assert state3 == (0, "000158")

    # 4. Unselecting row -> resets state to None without opening
    trig4, state4 = resolve_dataframe_row_selection_trigger([], codes, state3)
    assert trig4 is None
    assert state4 is None

    # 5. Re-clicking row 0 after clearing -> triggers again cleanly
    trig5, state5 = resolve_dataframe_row_selection_trigger([0], codes, state4)
    assert trig5 == "000158"
    assert state5 == (0, "000158")

    # 6. Out-of-range row index -> safely ignored
    trig6, state6 = resolve_dataframe_row_selection_trigger([99], codes, state5)
    assert trig6 is None
    assert state6 == (0, "000158")


def test_fresh_local_kline_makes_zero_live_network_calls(tmp_path: Path, monkeypatch):
    sqlite_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    init_db(sqlite_db)
    init_history_db(duck_db)

    raw = _make_synthetic_bars(40, code="000158", start_date="20261001", split_idx=None, dividend_idx=None)
    latest_td = str(raw["trade_date"].iloc[-1])
    upsert_daily_bars(raw, db_path=duck_db)
    upsert_stock_meta(
        pd.DataFrame([{"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "计算机", "board": "MAIN", "limit_pct": 10.0}]),
        db_path=duck_db,
    )
    upsert_index_daily_bars(
        pd.DataFrame([{"trade_date": td, "index_code": "sz399107", "close": 2000.0, "pct_chg": 0.0} for td in raw["trade_date"].tolist()]),
        db_path=duck_db,
    )

    called = {"n": 0}

    def _boom_live(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("fetch_tx_live_bar must NOT be called when local DB has 0 missing days!")

    monkeypatch.setattr("src.kline_engine.fetch_tx_live_bar", _boom_live)
    bundle = load_stock_kline_bundle(
        "000158",
        as_of_date=latest_td,
        auto_fetch_live=True,
        db_path=sqlite_db,
        history_db_path=duck_db,
    )
    assert called["n"] == 0
    assert bundle.live_bar_used is False
    assert bundle.missing_trade_days == []
    assert bundle.data_max_date == latest_td

