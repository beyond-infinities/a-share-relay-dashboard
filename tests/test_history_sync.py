"""Offline unit tests for Phase 3A daily TX incremental sync, smart gap backfill, checkpoint fixes, and incremental emotion rebuild."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pandas as pd

import pytest

from src.common.tx_quotes import parse_tx_spot_quote_line
from src.db import init_db, insert_trade_executions, save_day_snapshot
from src.history_store import (
    get_history_connection,
    load_stock_kline,
    load_sync_checkpoints,
    save_custom_theme,
    update_sync_checkpoints,
    upsert_daily_bars,
    upsert_recent_qfq_bars,
    upsert_stock_meta,
)
from src.history_sync import (
    annotate_bars_limit_and_lianban,
    collect_active_core_codes,
    detect_daily_bars_gap,
    rebuild_historical_emotion,
    sync_baostock_history,
    sync_daily_bars_today_tx,
    sync_recent_gap_smart,
)
from src.trade_importer import build_execution_record


class _FakeBSResult:
    def __init__(self, fields: list[str], rows: list[list[str]], error_code: str = "0", error_msg: str = "ok") -> None:
        self.error_code = error_code
        self.error_msg = error_msg
        self.fields = fields
        self._rows = rows
        self._idx = -1

    def next(self) -> bool:
        self._idx += 1
        return self._idx < len(self._rows)

    def get_row_data(self) -> list[str]:
        return self._rows[self._idx]


def _with_bs_calendar(fake_bs, ipo="2000-01-01"):
    def calendar(start_date, end_date):
        dates = pd.date_range(start_date, end_date)
        return _FakeBSResult(["calendar_date", "is_trading_day"],
                             [[d.strftime("%Y-%m-%d"), str(int(d.weekday() < 5))] for d in dates])

    fake_bs.query_trade_dates.side_effect = calendar
    fake_bs.query_stock_basic.side_effect = lambda code: _FakeBSResult(
        ["code", "ipoDate", "outDate"], [[code, ipo, ""]])


def _make_tx_bar(
    code: str,
    trade_date: str,
    *,
    close: float,
    preclose: float,
    open_p: float | None = None,
    high: float | None = None,
    low: float | None = None,
    volume: float = 1_000_000.0,
    amount: float = 10_000_000.0,
    turnover: float = 5.0,
    quote_hms: str = "150003",
    is_st: int = 0,
    tradestatus: int = 1,
    name: str = "测试股",
) -> dict:
    op = close if open_p is None else open_p
    hi = max(op, close) if high is None else high
    lo = min(op, close) if low is None else low
    pct = round((close / preclose - 1.0) * 100.0, 2) if preclose > 0 and tradestatus == 1 else 0.0
    return {
        "trade_date": trade_date,
        "quote_hms": quote_hms,
        "code": code,
        "name": name,
        "open": op,
        "high": hi,
        "low": lo,
        "close": close,
        "preclose": preclose,
        "volume": volume,
        "amount": amount,
        "turnover": turnover,
        "pct_chg": pct,
        "is_st": is_st,
        "tradestatus": tradestatus,
        "is_live": True,
    }


def _make_bs_kline_rows(bs_code: str, dates: list[str], closes: list[float], pre_init: float = 10.0) -> list[list[str]]:
    rows: list[list[str]] = []
    for i, (td, cl) in enumerate(zip(dates, closes)):
        pre = closes[i - 1] if i > 0 else pre_init
        pct = round((cl / pre - 1.0) * 100.0, 2) if pre > 0 else 0.0
        dash = f"{td[:4]}-{td[4:6]}-{td[6:]}"
        rows.append(
            [
                dash,
                bs_code,
                f"{pre:.2f}",
                f"{max(pre, cl):.2f}",
                f"{min(pre, cl):.2f}",
                f"{cl:.2f}",
                f"{pre:.2f}",
                "500000",
                f"{cl * 500000:.2f}",
                "5.5",
                f"{pct:.2f}",
                "0",
                "1",
            ]
        )
    return rows


def _seed_meta(duck_db: Path, codes: list[str]) -> None:
    rows = []
    for c in codes:
        prefix = "sh" if c.startswith(("6", "9")) else "sz"
        lim = 20.0 if c.startswith(("30", "68")) else 10.0
        board = "CHINEXT" if c.startswith("30") else ("STAR" if c.startswith("68") else "MAIN")
        rows.append(
            {
                "code": c,
                "bs_code": f"{prefix}.{c}",
                "name": f"股{c}",
                "industry": "软件开发" if int(c) % 2 == 0 else "半导体",
                "board": board,
                "limit_pct": lim,
            }
        )
    upsert_stock_meta(pd.DataFrame(rows), db_path=duck_db)


def test_tx_quotes_zero_volume_treated_as_suspended():
    parts = ["0"] * 45
    parts[1] = "零量停牌"
    parts[2] = "000888"
    parts[3] = "15.00"
    parts[4] = "15.00"
    parts[5] = "15.00"
    parts[6] = "0"  # zero volume hands
    parts[30] = "20261210150000"
    parts[32] = "0.00"
    parts[33] = "15.00"
    parts[34] = "15.00"
    parts[37] = "0"
    parts[38] = "0.00"
    line = 'v_sz="1~' + "~".join(parts[1:]) + '";'

    assert parse_tx_spot_quote_line(line, include_suspended=False) is None
    parsed = parse_tx_spot_quote_line(line, include_suspended=True)
    assert parsed is not None
    assert parsed["tradestatus"] == 0
    assert parsed["open"] == 15.0
    assert parsed["close"] == 15.0
    assert parsed["volume"] == 0.0


def test_tx_sync_rejects_intraday_clock_intraday_quotes_and_date_mismatch(tmp_path: Path):
    duck_db = tmp_path / "history.duckdb"
    _seed_meta(duck_db, ["000001", "000002"])

    # 1. Pre-close local clock (<15:00) must skip with 0 network calls
    with patch("src.history_sync.fetch_tx_spot_bars_batch") as mock_fetch:
        rep_early = sync_daily_bars_today_tx(
            target_date="20261210",
            db_path=duck_db,
            now_dt=datetime(2026, 12, 10, 14, 30, 0),
        )
    assert rep_early.skipped_reason == "intraday_before_close"
    assert not rep_early.failed
    assert rep_early.bars_written == 0
    assert not mock_fetch.called

    # 2. Local clock >= 15:00, but quote_hms is intraday (14:55:00) -> reject write
    intraday_quotes = [
        _make_tx_bar("000001", "20261210", close=11.0, preclose=10.0, quote_hms="145500"),
        _make_tx_bar("000002", "20261210", close=10.5, preclose=10.0, quote_hms="145501"),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=intraday_quotes):
        rep_hms = sync_daily_bars_today_tx(
            target_date="20261210",
            db_path=duck_db,
            now_dt=datetime(2026, 12, 10, 15, 35, 0),
        )
    assert rep_hms.skipped_reason == "intraday_quote_timestamp"
    assert not rep_hms.failed  # feed guard remains a skip; the pipeline checks close evidence
    assert rep_hms.bars_written == 0
    assert load_stock_kline("000001", db_path=duck_db).empty

    # 3. Stale quote date mismatch against explicit target_date -> reject write
    stale_quotes = [_make_tx_bar("000001", "20261209", close=11.0, preclose=10.0, quote_hms="150003")]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=stale_quotes):
        rep_stale = sync_daily_bars_today_tx(
            target_date="20261210",
            db_path=duck_db,
            now_dt=datetime(2026, 12, 10, 15, 35, 0),
        )
    assert rep_stale.skipped_reason.startswith("quote_date_mismatch:")
    assert rep_stale.bars_written == 0


def test_tx_sync_suspended_zero_price_guard_and_stale_date_isolation(tmp_path: Path):
    duck_db = tmp_path / "history.duckdb"
    _seed_meta(duck_db, ["000001", "000002", "000003", "000004", "000005"])

    # Seed historical bar on 20261115 for 000005 (long-suspended stock returning old quote date)
    seed_bar = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [
                {
                    "trade_date": "20261115",
                    "code": "000005",
                    "open": 20.0,
                    "high": 21.0,
                    "low": 19.5,
                    "close": 20.8,
                    "preclose": 20.0,
                    "volume": 900000.0,
                    "amount": 1.8e7,
                    "turnover": 4.2,
                    "pct_chg": 4.0,
                    "is_st": 0,
                    "tradestatus": 1,
                }
            ]
        )
    )
    upsert_daily_bars(seed_bar, db_path=duck_db)

    quotes = [
        _make_tx_bar("000001", "20261210", close=11.0, preclose=10.0),  # active ZT
        _make_tx_bar(
            "000002",
            "20261210",
            close=12.0,
            preclose=12.0,
            open_p=12.0,
            high=12.0,
            low=12.0,
            volume=0.0,
            amount=0.0,
            turnover=0.0,
            tradestatus=0,
        ),  # clean suspended
        _make_tx_bar("000003", "20261210", close=15.0, preclose=15.0, volume=0.0, amount=0.0, tradestatus=1),
        _make_tx_bar("000004", "20261210", close=0.0, preclose=0.0, open_p=0.0, high=0.0, low=0.0, volume=0.0, tradestatus=0),  # invalid zero price dropped
        _make_tx_bar("000005", "20261115", close=20.8, preclose=20.8, volume=0.0, tradestatus=0),  # old quote date must NOT overwrite 20261115!
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=quotes):
        rep = sync_daily_bars_today_tx(
            target_date="20261210",
            db_path=duck_db,
            rebuild_emotion=False,
            now_dt=datetime(2026, 12, 10, 15, 35, 0),
        )

    assert rep.bars_written == 3
    assert rep.active_written == 1
    assert rep.suspended_written == 2
    assert load_stock_kline("000004", db_path=duck_db).empty

    k2 = load_stock_kline("000002", db_path=duck_db).iloc[0]
    assert int(k2["tradestatus"]) == 0
    assert float(k2["open"]) == 12.0
    assert float(k2["close"]) == 12.0
    assert int(k2["is_zt"]) == 0

    k3 = load_stock_kline("000003", db_path=duck_db).iloc[0]
    assert int(k3["tradestatus"]) == 0
    assert float(k3["volume"]) == 0.0

    # Verify 000005's real active bar on 20261115 was NOT overwritten by stale suspended quote
    k5 = load_stock_kline("000005", db_path=duck_db)
    assert len(k5) == 1
    assert int(k5.iloc[0]["tradestatus"]) == 1
    assert float(k5.iloc[0]["volume"]) == 900000.0


def test_tx_sync_lianban_continuation_and_gap_aware_checkpoints(tmp_path: Path):
    duck_db = tmp_path / "history.duckdb"
    _seed_meta(duck_db, ["000001", "000002"])

    # 000001 has contiguous 2-board ZT up to 20261209; 000002 stopped on 20261204 (multi-day gap)
    bars = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [
                {"trade_date": "20261208", "code": "000001", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 1e7, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
                {"trade_date": "20261209", "code": "000001", "open": 11.0, "high": 12.1, "low": 11.0, "close": 12.1, "preclose": 11.0, "volume": 1e6, "amount": 1e7, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
                {"trade_date": "20261204", "code": "000002", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 1e7, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
            ]
        )
    )
    upsert_daily_bars(bars, db_path=duck_db)
    update_sync_checkpoints([("000001", "20261209", 2), ("000002", "20261204", 1)], db_path=duck_db)

    quotes = [
        _make_tx_bar("000001", "20261210", close=13.31, preclose=12.10),  # 3rd ZT!
        _make_tx_bar("000002", "20261210", close=12.10, preclose=11.00),  # gapped -> 1st ZT, checkpoint must stay 20261204
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=quotes):
        rep = sync_daily_bars_today_tx(
            target_date="20261210",
            prev_trade_date="20261209",
            db_path=duck_db,
            rebuild_emotion=True,
            now_dt=datetime(2026, 12, 10, 15, 40, 0),
        )

    assert rep.bars_written == 2
    assert rep.checkpoints_advanced == 1
    assert rep.checkpoints_held_due_to_gap == 1

    k1 = load_stock_kline("000001", db_path=duck_db)
    assert int(k1[k1["trade_date"] == "20261210"].iloc[0]["lianban_count"]) == 3

    k2 = load_stock_kline("000002", db_path=duck_db)
    assert int(k2[k2["trade_date"] == "20261210"].iloc[0]["lianban_count"]) == 1

    cps = load_sync_checkpoints(db_path=duck_db)
    assert cps["000001"] == "20261210"
    assert cps["000002"] == "20261204"


def test_tx_sync_cold_start_bootstraps_empty_stock_meta(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "cold.duckdb"
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    fake_bs.query_stock_industry.return_value = _FakeBSResult(
        ["updateDate", "code", "code_name", "industry", "industryClassification"],
        [["2026-12-10", "sh.600410", "华胜天成", "软件开发", "证监会行业"]],
    )
    fake_bs.query_all_stock.return_value = _FakeBSResult(
        ["code", "tradeStatus", "code_name"],
        [["sh.600410", "1", "华胜天成"], ["sz.000158", "1", "常山北明"], ["sh.000001", "1", "上证指数"]],
    )
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    quotes = [
        _make_tx_bar("600410", "20261210", close=11.0, preclose=10.0),
        _make_tx_bar("000158", "20261210", close=25.0, preclose=24.0),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=quotes):
        rep = sync_daily_bars_today_tx(
            target_date="20261210",
            db_path=duck_db,
            rebuild_emotion=False,
            now_dt=datetime(2026, 12, 10, 15, 35, 0),
        )

    assert rep.meta_bootstrapped == 2
    assert rep.bars_written == 2
    assert len(load_stock_kline("600410", db_path=duck_db)) == 1


def test_baostock_checkpoint_bug_fixes_empty_and_lagging_pre_1730(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "cp_fix.duckdb"
    _seed_meta(duck_db, ["000001", "000002"])
    update_sync_checkpoints([("000001", "20261209", 1), ("000002", "20261208", 1)], db_path=duck_db)

    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]

    # Round 1 (pre-17:30 on 20261210): 000001 returns EMPTY, 000002 only returns up to 20261209
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")

    def _k_round1(bs_code, fields, **kwargs):
        if bs_code == "sz.000001":
            return _FakeBSResult(k_fields, [])
        return _FakeBSResult(k_fields, _make_bs_kline_rows(bs_code, ["20261209"], [11.0], pre_init=10.0))

    _with_bs_calendar(fake_bs, "2026-12-09")
    fake_bs.query_history_k_data_plus.side_effect = _k_round1
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    rep1 = sync_baostock_history(
        lookback_days=5,
        end_date="20261210",
        codes=["000001", "000002"],
        db_path=duck_db,
        rebuild=False,
    )
    assert rep1.synced_stocks == 1
    cps1 = load_sync_checkpoints(db_path=duck_db)
    # CRITICAL: neither stock was falsely pushed to 20261210!
    assert cps1["000001"] == "20261209"
    assert cps1["000002"] == "20261209"

    # Round 2 (after 17:30 on 20261210): both stocks now have 20261210 -> NEITHER is skipped!
    def _k_round2(bs_code, fields, **kwargs):
        rows = _make_bs_kline_rows(bs_code, ["20261209", "20261210"], [11.0, 12.1], pre_init=10.0)
        return _FakeBSResult(k_fields, [r for r in rows if kwargs["start_date"] <= r[0] <= kwargs["end_date"]])

    fake_bs.query_history_k_data_plus.side_effect = _k_round2
    rep2 = sync_baostock_history(
        lookback_days=5,
        end_date="20261210",
        codes=["000001", "000002"],
        db_path=duck_db,
        rebuild=False,
    )
    assert rep2.synced_stocks == 2
    assert rep2.skipped_stocks == 0
    cps2 = load_sync_checkpoints(db_path=duck_db)
    assert cps2["000001"] == "20261210"
    assert cps2["000002"] == "20261210"


def test_baostock_scopes_repair_gaps_and_reconnect_retry(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "scopes.duckdb"
    sql_db = tmp_path / "market.db"
    _seed_meta(duck_db, ["000001", "000002", "000003", "000004", "000005", "600410"])

    # Seed diverse active_core sources:
    # - 000001: DuckDB ZT bar
    # - 000002: DuckDB recent_qfq_bars (anomaly candidate)
    # - 000003: DuckDB CUSTOM_* theme
    # - 000004: SQLite zb_pool (broken board)
    # - 600410: SQLite trade_executions (plus ETF 510300 which must be excluded)
    # - 000005: cold stock (must NOT appear in active_core)
    upsert_daily_bars(
        annotate_bars_limit_and_lianban(
            pd.DataFrame(
                [
                    {"trade_date": "20261208", "code": "000001", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 1e6, "amount": 1e7, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
                    {"trade_date": "20261208", "code": "000005", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "preclose": 10.0, "volume": 1e6, "amount": 1e7, "turnover": 1.0, "pct_chg": 0.0, "is_st": 0, "tradestatus": 1},
                ]
            )
        ),
        db_path=duck_db,
    )
    upsert_recent_qfq_bars(pd.DataFrame([{"trade_date": "20261209", "code": "000002", "close": 15.0}]), db_path=duck_db)
    save_custom_theme("开盘啦·测试", ["000003"], db_path=duck_db)

    init_db(sql_db)
    save_day_snapshot(
        trade_date="20261209",
        summary={"zt_count": 10, "emotion_score": 50.0, "emotion_phase": "震荡分歧期"},
        zt_df=pd.DataFrame(),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame([{"code": "000004", "name": "炸板股", "pct_chg": 3.0}]),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )
    insert_trade_executions(
        [
            build_execution_record(
                trade_date="2026-12-09",
                trade_time="10:00:00",
                code="600410",
                name="华胜天成",
                side="BUY",
                price=10.0,
                quantity=100,
            ),
            build_execution_record(
                trade_date="2026-12-09",
                trade_time="10:05:00",
                code="510300",
                name="沪深300ETF",
                side="BUY",
                price=4.0,
                quantity=100,
            ),
        ],
        db_path=sql_db,
    )

    active = collect_active_core_codes(lookback_days=15, db_path=sql_db, history_db_path=duck_db)
    assert active == ["000001", "000002", "000003", "000004", "600410"]
    assert "000005" not in active
    assert "510300" not in active

    # Verify trades_only scope + repair_gaps ignores old checkpoint + reconnect retry on first timeout
    update_sync_checkpoints([("600410", "20261210", 1)], db_path=duck_db)
    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]
    calls = {"n": 0}

    def _flaky_k(bs_code, fields, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("simulated socket timeout")
        return _FakeBSResult(k_fields, _make_bs_kline_rows(bs_code, ["20261209", "20261210"], [10.5, 11.55], pre_init=10.0))

    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    fake_bs.query_history_k_data_plus.side_effect = _flaky_k
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    # Coverage (not a checkpoint alone) can skip both existing bars.
    _with_bs_calendar(fake_bs, "2026-12-09")
    with get_history_connection(duck_db) as conn:
        conn.executemany("""
            INSERT INTO daily_bars(trade_date,code,open,high,low,close,volume,amount,tradestatus)
            VALUES (?, '600410',10,10,10,10,100,1000,1)""", [("20261209",), ("20261210",)])
    rep_skip = sync_baostock_history(
        lookback_days=7,
        end_date="20261210",
        scope="trades_only",
        repair_gaps=False,
        db_path=duck_db,
        market_db_path=sql_db,
        rebuild=False,
    )
    assert rep_skip.skipped_stocks == 1
    assert calls["n"] == 0

    # With repair_gaps=True, forces refetch, recovers from first timeout via reconnect_baostock
    rep_fix = sync_baostock_history(
        lookback_days=7,
        end_date="20261210",
        scope="trades_only",
        repair_gaps=True,
        db_path=duck_db,
        market_db_path=sql_db,
        rebuild=False,
    )
    assert rep_fix.synced_stocks == 1
    assert rep_fix.bars_written == 2
    assert len(rep_fix.errors) == 0
    assert calls["n"] == 2
    assert fake_bs.logout.call_count >= 2  # reconnect + final context exit


def test_incremental_emotion_rebuild_matches_full_rebuild_bit_for_bit(tmp_path: Path):
    duck_db = tmp_path / "emotion_inc.duckdb"
    codes = ["000001", "000002", "300001", "600001"]
    _seed_meta(duck_db, codes)

    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=25)]
    raw_rows = []
    for c_idx, c in enumerate(codes):
        px = 10.0 + c_idx * 5.0
        for d_idx, td in enumerate(dates):
            pre = px
            # Create realistic mix of ZT streaks, broken boards, DT, and normal bars
            if c == "000001" and d_idx in (18, 19, 20, 21, 22):
                cl = round(pre * 1.10, 2)
                hi = cl
            elif c == "000002" and d_idx in (20, 22):
                cl = round(pre * 1.04, 2)
                hi = round(pre * 1.10, 2)  # broken board
            elif c == "600001" and d_idx == 23:
                cl = round(pre * 0.90, 2)  # DT
                hi = pre
            else:
                chg = 1.0 + ((d_idx + c_idx) % 5 - 2) * 0.015
                cl = round(pre * chg, 2)
                hi = max(pre, cl)
            lo = min(pre, cl)
            pct = round((cl / pre - 1.0) * 100.0, 2)
            raw_rows.append(
                {
                    "trade_date": td,
                    "code": c,
                    "open": pre,
                    "high": hi,
                    "low": lo,
                    "close": cl,
                    "preclose": pre,
                    "volume": float((d_idx + 1) * 100_000 * (c_idx + 1)),
                    "amount": float((d_idx + 1) * 10_000_000 * (c_idx + 1)),
                    "turnover": 5.0,
                    "pct_chg": pct,
                    "is_st": 0,
                    "tradestatus": 1,
                }
            )
            px = cl

    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(raw_rows)), db_path=duck_db)

    # Full rebuild ground truth
    full_days = rebuild_historical_emotion(db_path=duck_db)
    assert full_days == 25
    with get_history_connection(duck_db, read_only=True) as conn:
        full_mkt = conn.execute("SELECT * FROM hist_market_daily ORDER BY trade_date ASC").df()
        full_ind = conn.execute("SELECT * FROM hist_industry_daily ORDER BY trade_date ASC, industry ASC").df()

    # Corrupt recent 5 days in hist_market_daily / hist_industry_daily to prove incremental rebuild rewrites them
    cutoff_td = dates[-5]
    with get_history_connection(duck_db) as conn:
        conn.execute("UPDATE hist_market_daily SET emotion_score = -99.0 WHERE trade_date >= ?", [cutoff_td])
        conn.execute("DELETE FROM hist_industry_daily WHERE trade_date >= ?", [cutoff_td])

    inc_days = rebuild_historical_emotion(db_path=duck_db, incremental_days=5)
    assert inc_days == 5

    with get_history_connection(duck_db, read_only=True) as conn:
        inc_mkt = conn.execute("SELECT * FROM hist_market_daily ORDER BY trade_date ASC").df()
        inc_ind = conn.execute("SELECT * FROM hist_industry_daily ORDER BY trade_date ASC, industry ASC").df()

    pd.testing.assert_frame_equal(inc_mkt, full_mkt, check_exact=False, rtol=1e-9, atol=1e-9)
    pd.testing.assert_frame_equal(inc_ind, full_ind, check_exact=False, rtol=1e-9, atol=1e-9)


def test_detect_gap_ignores_single_stock_spike_and_retains_interior_gap(tmp_path: Path):
    duck_db = tmp_path / "gap.duckdb"
    codes = [f"0000{i:02d}" for i in range(1, 11)]  # 10 stocks -> bulk threshold = 5
    _seed_meta(duck_db, codes)

    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=30)]
    # All 10 stocks covered up to dates[26] (missing dates[27], dates[28], dates[29] -> 3-day gap)
    # Plus 1 single stock synced up to dates[29] (simulating K-line viewer single-stock sync!)
    rows = []
    for c in codes:
        for td in dates[:27]:
            rows.append({"trade_date": td, "code": c, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1})
    for td in dates[27:]:
        rows.append({"trade_date": td, "code": "000001", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1})
    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows)), db_path=duck_db)

    status = detect_daily_bars_gap(target_date=dates[-1], recent_trade_dates=dates, db_path=duck_db)
    assert status.duckdb_max_date == dates[-1]
    assert status.bulk_max_date == dates[26]
    assert status.gap_trading_days == 3
    assert status.missing_dates == dates[27:]
    assert status.strategy_tier == "tx_plus_active_bs"
    assert status.needs_manual_backfill is False

    # Now simulate a long 10-day gap where ONLY today (dates[-1]) got a TX snapshot -> interior 9-day gap MUST stay flagged!
    duck_long = tmp_path / "gap_long.duckdb"
    _seed_meta(duck_long, codes)
    long_rows = []
    for c in codes:
        for td in dates[:20]:
            long_rows.append({"trade_date": td, "code": c, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1})
        # TX snapshot wrote ONLY dates[-1], leaving dates[20..28] (9 trading days) empty
        long_rows.append({"trade_date": dates[-1], "code": c, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1})
    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(long_rows)), db_path=duck_long)

    status_long = detect_daily_bars_gap(target_date=dates[-1], recent_trade_dates=dates, db_path=duck_long)
    assert status_long.today_covered is True
    assert status_long.gap_trading_days == 9
    assert status_long.missing_dates == dates[20:29]
    assert status_long.needs_manual_backfill is True
    assert status_long.suggested_backfill_days == 30


def test_sync_recent_gap_smart_layered_tiers_0_1_short_and_long(tmp_path: Path, monkeypatch):
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=30)]
    codes = ["000001", "000002", "000003", "000004"]  # 000001 active, 000002..000004 cold
    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]

    def _seed_until(db_file: Path, end_idx: int) -> None:
        _seed_meta(db_file, codes)
        rows = []
        for c in codes:
            for td in dates[:end_idx]:
                # Make 000001 ZT on end_idx - 1 so it enters active_core
                is_last_active = (c == "000001") and (td == dates[end_idx - 1])
                cl = 11.0 if is_last_active else 10.0
                rows.append(
                    {
                        "trade_date": td,
                        "code": c,
                        "open": 10.0,
                        "high": cl,
                        "low": 10.0,
                        "close": cl,
                        "preclose": 10.0,
                        "volume": 500_000.0,
                        "amount": 5_000_000.0,
                        "turnover": 5.0,
                        "pct_chg": 10.0 if is_last_active else 0.0,
                        "is_st": 0,
                        "tradestatus": 1,
                    }
                )
        upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows)), db_path=db_file)
        update_sync_checkpoints([(c, dates[end_idx - 1], end_idx) for c in codes], db_path=db_file)

    # --- Tier 0: gap == 0 -> 0 TX calls, 0 Baostock calls ---
    db0 = tmp_path / "t0.duckdb"
    _seed_until(db0, 30)
    with patch("src.history_sync.fetch_tx_spot_bars_batch") as m_tx, patch(
        "src.history_sync.sync_baostock_history"
    ) as m_bs:
        r0 = sync_recent_gap_smart(
            target_date=dates[-1],
            recent_trade_dates=dates,
            db_path=db0,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
    assert r0.strategy_tier == "up_to_date"
    assert r0.gap_before == 0
    assert not m_tx.called
    assert not m_bs.called

    # --- Tier 1: gap == 1 -> TX batch only, 0 Baostock calls ---
    db1 = tmp_path / "t1.duckdb"
    _seed_until(db1, 29)
    tx_quotes_t1 = [
        _make_tx_bar("000001", dates[-1], close=12.10, preclose=11.00),  # continues to 2板!
        _make_tx_bar("000002", dates[-1], close=10.10, preclose=10.00),
        _make_tx_bar("000003", dates[-1], close=10.20, preclose=10.00),
        _make_tx_bar("000004", dates[-1], close=9.90, preclose=10.00),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=tx_quotes_t1) as m_tx, patch(
        "src.history_sync.sync_baostock_history"
    ) as m_bs:
        r1 = sync_recent_gap_smart(
            target_date=dates[-1],
            recent_trade_dates=dates,
            db_path=db1,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
    assert r1.strategy_tier == "tx_only"
    assert r1.gap_before == 1
    assert r1.gap_after == 0
    assert r1.tx_bars_written == 4
    assert r1.bs_active_stocks_synced == 0
    assert m_tx.call_count == 1
    assert not m_bs.called
    k1_t1 = load_stock_kline("000001", db_path=db1)
    assert int(k1_t1[k1_t1["trade_date"] == dates[-1]].iloc[0]["lianban_count"]) == 2
    assert load_sync_checkpoints(db_path=db1)["000001"] == dates[-1]

    # --- Tier 2: gap == 3 (2..7) at 15:35 -> Active-core Baostock FIRST (D28, D29) + TX D30 (preserves 3板!) ---
    db2 = tmp_path / "t2.duckdb"
    _seed_until(db2, 27)  # D0..D26; missing D27, D28, D29
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    _with_bs_calendar(fake_bs)
    # D26 is cached. At 15:35 Baostock has D27(ZT=2), D28(ZT=3), NOT D29 yet!
    bs_called_codes: list[str] = []

    def _k_t2(bs_code, fields, **kwargs):
        bs_called_codes.append(bs_code)
        return _FakeBSResult(
            k_fields,
            _make_bs_kline_rows(bs_code, [dates[27], dates[28]], [12.10, 13.31], pre_init=11.0),
        )

    fake_bs.query_history_k_data_plus.side_effect = _k_t2
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    tx_quotes_t2 = [
        _make_tx_bar("000001", dates[29], close=14.64, preclose=13.31),  # 4th ZT!
        _make_tx_bar("000002", dates[29], close=10.10, preclose=10.00),
        _make_tx_bar("000003", dates[29], close=10.20, preclose=10.00),
        _make_tx_bar("000004", dates[29], close=9.90, preclose=10.00),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=tx_quotes_t2) as m_tx:
        r2 = sync_recent_gap_smart(
            target_date=dates[29],
            recent_trade_dates=dates,
            db_path=db2,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )

    assert r2.strategy_tier == "tx_plus_active_bs"
    assert r2.gap_before == 3
    assert bs_called_codes == ["sz.000001"]  # ONLY active_core hit Baostock!
    assert r2.bs_active_stocks_synced == 1
    assert r2.tx_bars_written == 4
    assert m_tx.call_count == 1
    assert r2.needs_manual_backfill is False

    # Active stock 000001 got exact 4-board streak on D29 AND checkpoint advanced to D29
    k1_t2 = load_stock_kline("000001", db_path=db2)
    assert int(k1_t2[k1_t2["trade_date"] == dates[29]].iloc[0]["lianban_count"]) == 4
    cps_t2 = load_sync_checkpoints(db_path=db2)
    assert cps_t2["000001"] == dates[29]
    # Cold stock 000002 has D29 bar, but its checkpoint stayed held at D26 because D27/D28 are missing!
    assert cps_t2["000002"] == dates[26]

    # Running a 2nd time right after on D29 must do 0 TX calls and 0 Baostock calls!
    bs_called_codes.clear()
    with patch("src.history_sync.fetch_tx_spot_bars_batch") as m_tx2:
        r2_again = sync_recent_gap_smart(
            target_date=dates[29],
            recent_trade_dates=dates,
            db_path=db2,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime(2026, 12, 11, 15, 40, 0),
        )
    assert r2_again.strategy_tier == "up_to_date"
    assert not m_tx2.called
    assert bs_called_codes == []

    # --- Tier 3: gap == 10 (> 7) -> TX today only, 0 Baostock calls, warns manual 30d backfill ---
    db3 = tmp_path / "t3.duckdb"
    _seed_until(db3, 20)  # missing dates[20..29] (10 days > 7)
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=tx_quotes_t2) as m_tx3, patch(
        "src.history_sync.sync_baostock_history"
    ) as m_bs3:
        r3 = sync_recent_gap_smart(
            target_date=dates[29],
            recent_trade_dates=dates,
            db_path=db3,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
    assert r3.strategy_tier == "tx_only_warn_backfill"
    assert r3.gap_before == 10
    assert r3.gap_after == 9  # dates[20..28] still missing -> yellow banner stays active!
    assert r3.tx_bars_written == 4
    assert m_tx3.call_count == 1
    assert not m_bs3.called
    assert r3.needs_manual_backfill is True
    assert r3.suggested_backfill_days == 30
    assert any("一键补充近 30 天缺口" in w for w in r3.warnings)
    # Checkpoints of gapped stocks must remain held at dates[19]
    assert load_sync_checkpoints(db_path=db3)["000001"] == dates[19]


def test_sync_recent_gap_smart_empty_cold_start_and_intraday_guard(tmp_path: Path, monkeypatch):
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=30)]
    duck_db = tmp_path / "empty_smart.duckdb"

    # 1. Pre-close local clock on empty DB -> skipped_intraday, 0 network calls
    with patch("src.history_sync.fetch_tx_spot_bars_batch") as m_tx:
        r_early = sync_recent_gap_smart(
            target_date=dates[-1],
            recent_trade_dates=dates,
            db_path=duck_db,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime.strptime(dates[-1], "%Y%m%d").replace(hour=14, minute=20),
        )
    assert r_early.strategy_tier == "skipped_intraday"
    assert not m_tx.called

    # 2. Post-close cold start on empty DB -> bootstraps stock_meta, writes today's TX bar, keeps needs_manual_backfill=True
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    fake_bs.query_stock_industry.return_value = _FakeBSResult(
        ["updateDate", "code", "code_name", "industry", "industryClassification"],
        [["2026-12-11", "sh.600410", "华胜天成", "软件开发", "证监会行业"]],
    )
    fake_bs.query_all_stock.return_value = _FakeBSResult(
        ["code", "tradeStatus", "code_name"],
        [["sh.600410", "1", "华胜天成"], ["sz.000158", "1", "常山北明"]],
    )
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    tx_quotes = [
        _make_tx_bar("600410", dates[-1], close=11.0, preclose=10.0),
        _make_tx_bar("000158", dates[-1], close=25.0, preclose=24.0),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=tx_quotes):
        r_cold = sync_recent_gap_smart(
            target_date=dates[-1],
            recent_trade_dates=dates,
            db_path=duck_db,
            market_db_path=tmp_path / "no_sql.db",
            now_dt=datetime.strptime(dates[-1], "%Y%m%d").replace(hour=15, minute=35),
        )
    assert r_cold.strategy_tier == "empty_init"
    assert r_cold.tx_bars_written == 2
    assert r_cold.needs_manual_backfill is True
    assert r_cold.gap_after == 29
    assert r_cold.suggested_backfill_days == 30


def test_detect_gap_offline_first_uses_local_index_and_sqlite_calendar(tmp_path: Path):
    duck_db = tmp_path / "offline_gap.duckdb"
    sql_db = tmp_path / "offline_market.db"
    _seed_meta(duck_db, ["000001", "000002"])

    bars = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [
                {"trade_date": "20261208", "code": "000001", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 2.0, "is_st": 0, "tradestatus": 1},
                {"trade_date": "20261208", "code": "000002", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 2.0, "is_st": 0, "tradestatus": 1},
            ]
        )
    )
    upsert_daily_bars(bars, db_path=duck_db)

    init_db(sql_db)
    for td in ("20261208", "20261209", "20261210"):
        save_day_snapshot(
            trade_date=td,
            summary={"zt_count": 30, "emotion_score": 50.0, "emotion_phase": "震荡分歧期"},
            zt_df=pd.DataFrame(),
            prev_zt_df=pd.DataFrame(),
            zb_df=pd.DataFrame(),
            dt_df=pd.DataFrame(),
            promotions_df=pd.DataFrame(),
            db_path=sql_db,
        )

    with patch("src.history_sync.get_recent_trade_dates", side_effect=AssertionError("Must stay 100% offline!")):
        st = detect_daily_bars_gap(db_path=duck_db, market_db_path=sql_db)
    assert st.target_date == "20261210"
    assert st.bulk_max_date == "20261208"
    assert st.gap_trading_days == 2
    assert st.missing_dates == ["20261209", "20261210"]
    assert st.strategy_tier == "tx_plus_active_bs"


def test_baostock_error_code_10002007_triggers_reconnect_and_retry(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "bs_10002007.duckdb"
    _seed_meta(duck_db, ["000001", "000002"])
    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]

    calls = {"000001": 0, "000002": 0}

    def _k_fn(bs_code, fields, **kwargs):
        short_c = bs_code.split(".", 1)[1]
        calls[short_c] += 1
        if short_c == "000001" and calls["000001"] == 1:
            return _FakeBSResult(k_fields, [], error_code="10002007", error_msg="网络接收错误")
        if short_c == "000002":
            return _FakeBSResult(k_fields, [], error_code="10002007", error_msg="持续超时")
        return _FakeBSResult(k_fields, _make_bs_kline_rows(bs_code, ["20261210"], [11.0], pre_init=10.0))

    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    _with_bs_calendar(fake_bs, "2026-12-10")
    fake_bs.query_history_k_data_plus.side_effect = _k_fn
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    rep = sync_baostock_history(
        lookback_days=5,
        end_date="20261210",
        codes=["000001", "000002"],
        db_path=duck_db,
        rebuild=False,
    )
    assert calls["000001"] == 2
    assert calls["000002"] == 2
    assert rep.synced_stocks == 1
    assert "10002007" in rep.errors[0] and rep.missing_dates == ["20261210"]
    assert fake_bs.logout.call_count >= 3  # 2 reconnects + final logout


def test_baostock_overlap_and_post_tx_tail_preserve_lianban_streak(tmp_path: Path, monkeypatch):
    duck_db = tmp_path / "streak_overlap.duckdb"
    _seed_meta(duck_db, ["000001"])

    # Existing DB has:
    # - 20261203 (ZT #1), 20261204 (ZT #2)
    # - gap on 20261207, 20261208
    # - 20261209 already written by TX earlier (ZT, stuck at lianban_count=1 before backfill)
    seed_rows = [
        {"trade_date": "20261203", "code": "000001", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "preclose": 10.0, "volume": 5e5, "amount": 5.5e6, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
        {"trade_date": "20261204", "code": "000001", "open": 11.0, "high": 12.1, "low": 11.0, "close": 12.1, "preclose": 11.0, "volume": 5e5, "amount": 6.0e6, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
        {"trade_date": "20261209", "code": "000001", "open": 14.64, "high": 16.10, "low": 14.64, "close": 16.10, "preclose": 14.64, "volume": 5e5, "amount": 8.0e6, "turnover": 5.0, "pct_chg": 10.0, "is_st": 0, "tradestatus": 1},
    ]
    seeded = annotate_bars_limit_and_lianban(pd.DataFrame(seed_rows))
    # Force TX day 20261209 to lianban=1 (as written before 1207/1208 were backfilled)
    seeded.loc[seeded["trade_date"] == "20261209", "lianban_count"] = 1
    upsert_daily_bars(seeded, db_path=duck_db)

    # Pre-17:30 Baostock returns only the requested gap. D4 seeds D7 and the TX tail is relabeled.
    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]
    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    _with_bs_calendar(fake_bs)
    fake_bs.query_history_k_data_plus.return_value = _FakeBSResult(
        k_fields,
        _make_bs_kline_rows("sz.000001", ["20261207", "20261208"], [13.31, 14.64], pre_init=12.10),
    )
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)

    sync_baostock_history(
        start_date="20261207",
        end_date="20261209",
        codes=["000001"],
        repair_gaps=False,
        db_path=duck_db,
        rebuild=False,
    )

    k = load_stock_kline("000001", db_path=duck_db).set_index("trade_date")
    # Overlap bar 20261204 preserves lianban=2 (seeded from 20261203=1), gap bars become 3 & 4, and existing TX tail 20261209 updates to 5!
    assert int(k.loc["20261204", "lianban_count"]) == 2
    assert int(k.loc["20261207", "lianban_count"]) == 3
    assert int(k.loc["20261208", "lianban_count"]) == 4
    assert int(k.loc["20261209", "lianban_count"]) == 5


def test_coverage_uses_max_meta_and_cold_start_persists_through_day2(tmp_path: Path):
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=30)]

    # 1. 10 stocks in stock_meta, only 2 synced in daily_bars -> must NOT report up_to_date!
    duck_partial = tmp_path / "partial_meta.duckdb"
    _seed_meta(duck_partial, [f"0000{i:02d}" for i in range(1, 11)])
    rows_2 = [
        {"trade_date": td, "code": c, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1}
        for c in ("000001", "000002")
        for td in dates
    ]
    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows_2)), db_path=duck_partial)
    st_partial = detect_daily_bars_gap(target_date=dates[-1], recent_trade_dates=dates, db_path=duck_partial)
    assert st_partial.strategy_tier == "empty_init"
    assert st_partial.needs_manual_backfill is True

    # 2. Cold-start Day 2: DB has ONLY dates[-2] and dates[-1] (2 days) while calendar has 30 days -> still needs_manual_backfill=True!
    duck_day2 = tmp_path / "cold_day2.duckdb"
    _seed_meta(duck_day2, ["000001", "000002"])
    rows_d2 = [
        {"trade_date": td, "code": c, "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 1.0, "is_st": 0, "tradestatus": 1}
        for c in ("000001", "000002")
        for td in dates[-2:]
    ]
    upsert_daily_bars(annotate_bars_limit_and_lianban(pd.DataFrame(rows_d2)), db_path=duck_day2)
    st_d2 = detect_daily_bars_gap(target_date=dates[-1], recent_trade_dates=dates, db_path=duck_day2)
    assert st_d2.today_covered is True
    assert st_d2.needs_manual_backfill is True
    assert st_d2.gap_trading_days == 28


def test_tx_standalone_strict_weekday_checkpoint_and_partial_failure_abort(tmp_path: Path):
    duck_db = tmp_path / "tx_strict.duckdb"
    _seed_meta(duck_db, ["000001", "000002", "000003", "000004"])

    # 2026-12-11 is Friday; 2026-12-07 is Monday (cal_diff=4 -> 3 missing weekdays Tue/Wed/Thu!)
    # 2026-12-10 is Thursday (cal_diff=1 -> strictly consecutive weekday)
    update_sync_checkpoints([("000001", "20261210", 1), ("000002", "20261207", 1)], db_path=duck_db)

    quotes_ok = [
        _make_tx_bar("000001", "20261211", close=11.0, preclose=10.0),
        _make_tx_bar("000002", "20261211", close=11.0, preclose=10.0),
        _make_tx_bar("000003", "20261211", close=10.5, preclose=10.0),
        _make_tx_bar("000004", "20261211", close=10.2, preclose=10.0),
    ]
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=quotes_ok):
        rep = sync_daily_bars_today_tx(
            target_date="20261211",
            prev_trade_date=None,
            db_path=duck_db,
            rebuild_emotion=False,
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
    assert rep.checkpoints_advanced == 1
    assert rep.checkpoints_held_due_to_gap == 3
    cps = load_sync_checkpoints(db_path=duck_db)
    assert cps["000001"] == "20261211"
    assert cps["000002"] == "20261207"

    # Partial transient batch failure (<50% coverage with errors) must abort without writing
    duck_fail = tmp_path / "tx_partial.duckdb"
    _seed_meta(duck_fail, ["000001", "000002", "000003", "000004"])

    def _partial_fetch(codes, **kwargs):
        errs = kwargs.get("errors_out")
        if errs is not None:
            errs.append("batch[1:4]: timeout")
        return [_make_tx_bar("000001", "20261211", close=11.0, preclose=10.0)]

    with patch("src.history_sync.fetch_tx_spot_bars_batch", side_effect=_partial_fetch):
        rep_fail = sync_daily_bars_today_tx(
            target_date="20261211",
            db_path=duck_fail,
            rebuild_emotion=True,
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
    assert rep_fail.skipped_reason == "partial_batch_failure"
    assert rep_fail.bars_written == 0
    assert load_stock_kline("000001", db_path=duck_fail).empty


def test_incremental_emotion_falls_back_to_full_when_prior_dates_missing(tmp_path: Path):
    duck_db = tmp_path / "inc_fallback.duckdb"
    _seed_meta(duck_db, ["000001"])
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-02", periods=15)]

    # Step 1: Cold start wrote only Day 15 and rebuilt 1 row in hist_market_daily
    day15 = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [{"trade_date": dates[-1], "code": "000001", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 2.0, "is_st": 0, "tradestatus": 1}]
        )
    )
    upsert_daily_bars(day15, db_path=duck_db)
    assert rebuild_historical_emotion(db_path=duck_db) == 1

    # Step 2: Backfill Days 1..14, then request incremental_days=5 -> must detect missing prior hist dates and do FULL rebuild (15 days)!
    earlier = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [
                {"trade_date": td, "code": "000001", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "preclose": 10.0, "volume": 1e5, "amount": 1e6, "turnover": 2.0, "pct_chg": 2.0, "is_st": 0, "tradestatus": 1}
                for td in dates[:-1]
            ]
        )
    )
    upsert_daily_bars(earlier, db_path=duck_db)
    rebuilt = rebuild_historical_emotion(db_path=duck_db, incremental_days=5)
    assert rebuilt == 15
    with get_history_connection(duck_db, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hist_market_daily").fetchone()[0] == 15


def test_empty_states_readonly_sqlite_and_invalid_scope_guard(tmp_path: Path):
    assert annotate_bars_limit_and_lianban(pd.DataFrame()).empty
    empty_duck = tmp_path / "empty_all.duckdb"
    assert rebuild_historical_emotion(db_path=empty_duck, incremental_days=5) == 0
    assert collect_active_core_codes(db_path=tmp_path / "missing.db", history_db_path=tmp_path / "missing.duckdb") == []

    # Empty quotes / empty universe in TX sync
    with patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=[]):
        rep_empty_u = sync_daily_bars_today_tx(
            target_date="20261211",
            codes=[],
            db_path=empty_duck,
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
        assert rep_empty_u.skipped_reason == "empty_universe"

        rep_no_q = sync_daily_bars_today_tx(
            target_date="20261211",
            codes=["000001"],
            db_path=empty_duck,
            now_dt=datetime(2026, 12, 11, 15, 35, 0),
        )
        assert rep_no_q.skipped_reason == "no_quotes_returned"

    # Invalid scope raises ValueError; empty trades_only returns cleanly with 0 Baostock login
    with pytest.raises(ValueError, match="Unsupported scope"):
        sync_baostock_history(scope="bad_scope", db_path=empty_duck, rebuild=False)

    rep_empty_tr = sync_baostock_history(
        scope="trades_only",
        db_path=empty_duck,
        market_db_path=tmp_path / "no_trades.db",
        rebuild=False,
    )
    assert rep_empty_tr.total_stocks == 0

    # Read-only detect_daily_bars_gap must NOT mutate market.db mtime/size
    sql_db = tmp_path / "ro_market.db"
    init_db(sql_db)
    sig_before = (sql_db.stat().st_mtime_ns, sql_db.stat().st_size)
    detect_daily_bars_gap(target_date="20261211", db_path=empty_duck, market_db_path=sql_db)
    sig_after = (sql_db.stat().st_mtime_ns, sql_db.stat().st_size)
    assert sig_after == sig_before


def test_windowed_sync_rechecks_orphan_checkpoint_without_rebuilding_on_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An orphaned checkpoint must not hide absent bars or trigger an empty rebuild."""
    duck_db = tmp_path / "noop_window.duckdb"
    monkeypatch.setattr("src.history_sync.trading_window", lambda *a: ["20261210"])
    monkeypatch.setattr("src.daily_coverage._listing_dates", lambda *a: {})
    _seed_meta(duck_db, ["000001"])
    update_sync_checkpoints([("000001", "20261210", 1)], db_path=duck_db)

    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    monkeypatch.setitem(sys.modules, "baostock", fake_bs)
    with (
        patch(
            "src.history_sync.sync_stock_meta",
            return_value=pd.DataFrame(
                [{"code": "000001", "bs_code": "sz.000001", "name": "股票000001", "industry": "测试行业", "board": "MAIN", "limit_pct": 10.0}]
            ),
        ),
        patch("src.history_sync.rebuild_historical_emotion", side_effect=AssertionError("Must not rebuild on 0 bars")),
    ):
        rep = sync_baostock_history(
            lookback_days=10,
            end_date="20261210",
            scope="full_market",
            repair_gaps=False,
            db_path=duck_db,
            rebuild=True,
        )
    assert rep.skipped_stocks == 0 and rep.missing_dates == ["20261210"] and rep.errors
    assert rep.bars_written == 0
    assert rep.rebuilt_days == 0


