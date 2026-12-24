"""End-to-end dual-DB integration tests (SQLite + DuckDB) mocking only external network boundaries."""

from __future__ import annotations

import json
from pathlib import Path
import time
from unittest.mock import MagicMock, patch

import pandas as pd

from src.anomaly_monitor import scan_market_severe_anomalies
from src.db import (
    DEFAULT_DB_PATH,
    init_db,
    insert_trade_executions,
    load_day_data,
    load_round_trips,
    save_day_snapshot,
    update_daily_note,
    update_round_trip_tags,
)
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    load_custom_themes,
    load_dragon_candidates_for_waves,
    load_theme_waves,
    save_custom_theme,
    upsert_index_daily_bars,
    upsert_stock_meta,
)
from src.job_logger import load_persisted_job_logs
from src.kline_engine import load_stock_kline_bundle
from src.pipeline import PipelineOptions
from src.sync_jobs import SyncJobManager
from src.trade_analytics import refresh_trade_round_trips
from src.trade_importer import build_execution_record


class _FakeBSResult:
    def __init__(self, fields: list[str], rows: list[list[str]]) -> None:
        self.error_code = "0"
        self.error_msg = "success"
        self.fields = fields
        self._rows = rows
        self._idx = -1

    def next(self) -> bool:
        self._idx += 1
        return self._idx < len(self._rows)

    def get_row_data(self) -> list[str]:
        return self._rows[self._idx]


def _make_bs_kline_rows(bs_code: str, dates: list[str], closes: list[float]) -> list[list[str]]:
    rows: list[list[str]] = []
    for i, (td, cls) in enumerate(zip(dates, closes)):
        pre = closes[i - 1] if i > 0 else round(cls / 1.05, 2)
        pct = round((cls / pre - 1.0) * 100.0, 2)
        dash = f"{td[:4]}-{td[4:6]}-{td[6:]}"
        rows.append(
            [
                dash,
                bs_code,
                f"{pre:.2f}",
                f"{cls:.2f}",
                f"{min(pre, cls):.2f}",
                f"{cls:.2f}",
                f"{pre:.2f}",
                "500000",
                f"{cls * 500000:.2f}",
                "6.5",
                f"{pct:.2f}",
                "0",
                "1",
            ]
        )
    return rows


def test_real_dual_db_e2e_pipeline_preserves_user_assets_and_feeds_downstream_views(tmp_path: Path):
    """Run all 5 pipeline stages against REAL SQLite + REAL DuckDB, mocking only external API responses."""
    real_sql_sig = (Path(DEFAULT_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_DB_PATH).stat().st_size) if Path(DEFAULT_DB_PATH).exists() else None
    real_duck_sig = (Path(DEFAULT_HISTORY_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_HISTORY_DB_PATH).stat().st_size) if Path(DEFAULT_HISTORY_DB_PATH).exists() else None

    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    log_dir = tmp_path / "logs"

    # 1. Seed existing user assets BEFORE pipeline runs (must be 100% preserved!)
    init_db(sql_db)
    save_day_snapshot(
        trade_date="20261208",
        summary={"zt_count": 40, "emotion_score": 55.0, "emotion_phase": "震荡分歧期"},
        zt_df=pd.DataFrame(),
        prev_zt_df=pd.DataFrame(),
        zb_df=pd.DataFrame(),
        dt_df=pd.DataFrame(),
        promotions_df=pd.DataFrame(),
        db_path=sql_db,
    )
    update_daily_note("20261208", "老笔记：不可被重抓覆盖", db_path=sql_db)

    # Seed user trades + subjective tags
    insert_trade_executions(
        [
            build_execution_record(
                trade_date="2026-12-08",
                trade_time="09:35:00",
                code="600410",
                name="华胜天成",
                side="BUY",
                price=11.0,
                quantity=1000,
            ),
            build_execution_record(
                trade_date="2026-12-10",
                trade_time="10:15:00",
                code="600410",
                name="华胜天成",
                side="SELL",
                price=13.31,
                quantity=1000,
            ),
        ],
        db_path=sql_db,
    )
    refresh_trade_round_trips(db_path=sql_db, history_db_path=duck_db)
    init_trips = load_round_trips(db_path=sql_db)
    assert len(init_trips) == 1
    update_round_trip_tags(
        int(init_trips.iloc[0]["id"]),
        strategy_tag="共振主升",
        mistake_tag="",
        review_note="严格按计划持仓",
        db_path=sql_db,
    )

    # Seed custom curated theme in DuckDB (4 stocks so EM_* F10 boards meet min_members=4)
    upsert_stock_meta(
        pd.DataFrame(
            [
                {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
                {"code": "300339", "bs_code": "sz.300339", "name": "润和软件", "industry": "软件开发", "board": "CHINEXT", "limit_pct": 20.0},
                {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
                {"code": "002261", "bs_code": "sz.002261", "name": "拓维信息", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
            ]
        ),
        db_path=duck_db,
    )
    save_custom_theme("开盘啦·昇腾核心", ["600410", "300339", "000158", "002261"], db_path=duck_db)

    # Generate 15 trading days ending 20261210
    trade_dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2026-11-20", "2026-12-10")][-15:]
    assert trade_dates[-1] == "20261210"

    # Seed benchmark indices in DuckDB so anomaly scan works offline
    idx_rows = []
    for idx_code in ("sh000002", "sz399107", "sz399102", "sh000688"):
        for td in trade_dates:
            idx_rows.append({"trade_date": td, "index_code": idx_code, "close": 3200.0, "pct_chg": 0.0})
    upsert_index_daily_bars(pd.DataFrame(idx_rows), db_path=duck_db)

    # Price series: last 3 days (12-08, 12-09, 12-10) all 3 stocks limit up (10cm + 20cm resonance!)
    closes_10cm = [10.0] * 12 + [11.0, 12.1, 13.31]
    closes_20cm = [20.0] * 12 + [24.0, 28.8, 34.56]

    fake_bs = MagicMock()
    fake_bs.login.return_value = MagicMock(error_code="0", error_msg="ok")
    fake_bs.query_stock_industry.return_value = _FakeBSResult(
        ["updateDate", "code", "code_name", "industry", "industryClassification"],
        [
            ["2026-12-10", "sh.600410", "华胜天成", "软件开发", "证监会行业"],
            ["2026-12-10", "sz.300339", "润和软件", "软件开发", "证监会行业"],
            ["2026-12-10", "sz.000158", "常山北明", "软件开发", "证监会行业"],
            ["2026-12-10", "sz.002261", "拓维信息", "软件开发", "证监会行业"],
        ],
    )
    fake_bs.query_all_stock.return_value = _FakeBSResult(
        ["code", "tradeStatus", "code_name"],
        [
            ["sh.600410", "1", "华胜天成"],
            ["sz.300339", "1", "润和软件"],
            ["sz.000158", "1", "常山北明"],
            ["sz.002261", "1", "拓维信息"],
        ],
    )

    k_fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume", "amount", "turn", "pctChg", "isST", "tradestatus"]

    def _fake_k_data(bs_code, fields, **kwargs):
        if bs_code == "sz.300339":
            return _FakeBSResult(k_fields, _make_bs_kline_rows(bs_code, trade_dates, closes_20cm))
        return _FakeBSResult(k_fields, _make_bs_kline_rows(bs_code, trade_dates, closes_10cm))

    fake_bs.query_history_k_data_plus.side_effect = _fake_k_data

    # Fake Stage 1 EOD pools for 20261208 & 20261210
    def _fake_fetch_pools(td, bypass_proxy=False, *, backfill=None):
        zt = pd.DataFrame(
            [
                {
                    "code": "600410",
                    "name": "华胜天成",
                    "pct_chg": 10.0,
                    "close_price": 13.31 if td == "20261210" else 11.0,
                    "amount": 1.2e9,
                    "float_mv": 1.5e10,
                    "total_mv": 1.5e10,
                    "turnover_rate": 8.2,
                    "seal_amount": 2.5e8,
                    "first_seal_time": "09:40:00",
                    "last_seal_time": "09:40:00",
                    "bomb_count": 0,
                    "limit_stat": "3/3",
                    "lianban_count": 3 if td == "20261210" else 1,
                    "industry": "软件开发",
                },
                {
                    "code": "300339",
                    "name": "润和软件",
                    "pct_chg": 20.0,
                    "close_price": 34.56 if td == "20261210" else 24.0,
                    "amount": 2.1e9,
                    "float_mv": 2.0e10,
                    "total_mv": 2.0e10,
                    "turnover_rate": 10.5,
                    "seal_amount": 3.1e8,
                    "first_seal_time": "09:45:00",
                    "last_seal_time": "09:45:00",
                    "bomb_count": 0,
                    "limit_stat": "3/3",
                    "lianban_count": 3 if td == "20261210" else 1,
                    "industry": "软件开发",
                },
            ]
        )
        return (
            {
                "zt_pool": zt,
                "prev_zt_pool": pd.DataFrame(),
                "zb_pool": pd.DataFrame(),
                "dt_pool": pd.DataFrame(),
            },
            [],
            False,
        )

    # Fake Eastmoney F10 concept response (via thread-safe http_session)
    fake_f10_resp = MagicMock(status_code=200)
    fake_f10_resp.json.return_value = {
        "ssbk": [
            {"BOARD_CODE": "BK0888", "BOARD_NAME": "华为昇腾", "IS_PRECISE": "1"},
            {"BOARD_CODE": "BK0889", "BOARD_NAME": "算力租赁", "IS_PRECISE": "1"},
        ]
    }
    fake_http_sess = MagicMock()
    fake_http_sess.get.return_value = fake_f10_resp

    mgr = SyncJobManager(max_history=5, db_path=sql_db, history_db_path=duck_db, log_dir=log_dir, persist=True)
    opts = PipelineOptions(
        sync_eod=True,
        eod_days=2,
        eod_force=True,
        history_mode="full_market",
        history_years=1,
        sync_concepts=True,
        concept_lookback_days=15,
        concept_workers=1,
        rebuild_waves=True,
        wave_mode="incremental",
        wave_incremental_days=30,
        sync_5m=False,
        refresh_trades=True,
    )

    with (
        patch("src.sync.get_recent_trade_dates", return_value=["20261208", "20261210"]),
        patch("src.history_sync.trading_window", return_value=trade_dates),
        patch("src.daily_coverage._listing_dates", return_value={}),
        patch("src.sync.fetch_day_pools", side_effect=_fake_fetch_pools),
        patch("src.sync.refresh_trade_round_trips", return_value=0),
        patch(
            "src.sync.fetch_index_series",
            return_value={
                "20261208": {"sh_index_close": 3200.0, "sh_index_pct": 0.5, "total_amount": 1.2e12},
                "20261210": {"sh_index_close": 3210.0, "sh_index_pct": 0.3, "total_amount": 1.3e12},
            },
        ),
        patch("src.pipeline.sync_benchmark_indices", return_value=(0, [])),
        patch("src.pipeline.sync_anomaly_candidates_qfq", return_value=(0, 0)),
        patch.dict("sys.modules", {"baostock": fake_bs}),
        patch("src.common.http_client.requests.Session", return_value=fake_http_sess),
    ):
        ok, snap = mgr.submit_pipeline("端到端集成测试", opts, bypass_proxy=True, trigger_source="e2e_test")
        assert ok is True
        for _ in range(500):
            cur = mgr.get_latest_snapshot()
            if cur and cur.status != "running":
                break
            time.sleep(0.05)

    final = mgr.get_latest_snapshot()
    assert final is not None
    assert final.status == "completed", f"E2E pipeline failed: {final.error} | logs={final.logs}"
    assert final.report is not None and final.report.all_ok is True
    assert len(final.report.steps) == 5

    # Verify Stage 1 preserved old notes even with eod_force=True
    day08 = load_day_data("20261208", db_path=sql_db)
    assert day08["summary"]["notes"] == "老笔记：不可被重抓覆盖"

    # Verify Stage 3 & 4 preserved CUSTOM_* theme AND built real resonance waves & dragon candidates
    custom_df = load_custom_themes(db_path=duck_db)
    assert len(custom_df) == 1
    assert custom_df.iloc[0]["concept_name"] == "开盘啦·昇腾核心"
    waves = load_theme_waves(sustained_only=False, db_path=duck_db)
    assert not waves.empty
    dragons = load_dragon_candidates_for_waves(waves["wave_id"].tolist(), db_path=duck_db)
    assert not dragons.empty

    # Verify Stage 5 refreshed round-trip attribution while preserving subjective tags
    trips = load_round_trips(db_path=sql_db)
    assert len(trips) == 1
    assert trips.iloc[0]["strategy_tag"] == "共振主升"
    assert trips.iloc[0]["review_note"] == "严格按计划持仓"
    assert trips.iloc[0]["entry_emotion_phase"] != "未同步"

    # Verify downstream K-line bundle & anomaly scan work directly on E2E output
    bundle = load_stock_kline_bundle(
        "600410",
        as_of_date="20261210",
        auto_fetch_live=False,
        db_path=sql_db,
        history_db_path=duck_db,
    )
    assert len(bundle.bars) == 15
    assert bundle.data_max_date == "20261210"
    assert "开盘啦·昇腾核心" in bundle.concept_tags
    assert "华为昇腾" in bundle.concept_tags

    anom = scan_market_severe_anomalies(
        as_of_date="20261210",
        min_10d_dev=50.0,
        db_path=sql_db,
        history_db_path=duck_db,
    )
    assert anom.has_index_data is True
    assert not anom.alerts_df.empty
    assert "300339" in set(anom.alerts_df["code"].tolist())

    # Verify dual-persisted job audit log (SQLite + JSONL)
    persisted = load_persisted_job_logs(limit=5, db_path=sql_db)
    assert len(persisted) == 1
    assert persisted[0].status == "completed"
    jsonl_files = list(log_dir.glob("sync_jobs_*.jsonl"))
    assert len(jsonl_files) == 1
    row_obj = json.loads(jsonl_files[0].read_text(encoding="utf-8").strip().splitlines()[0])
    assert row_obj["schema_version"] == 1
    assert row_obj["status"] == "completed"

    # Guardrail: SyncJobManager(tmp_path).submit_pipeline MUST NEVER touch real user databases
    if real_sql_sig is not None:
        assert (Path(DEFAULT_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_DB_PATH).stat().st_size) == real_sql_sig
    if real_duck_sig is not None:
        assert (Path(DEFAULT_HISTORY_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_HISTORY_DB_PATH).stat().st_size) == real_duck_sig


def test_e2e_daily_fast_sync_smart_gap_writes_tx_bars_and_job_log(tmp_path: Path):
    """End-to-end daily fast sync with history_mode='smart_gap' (1-day trailing gap -> TX batch, 0 Baostock)."""
    from datetime import datetime as _dt

    from src.history_store import (
        get_history_connection,
        load_sync_checkpoints,
        update_sync_checkpoints,
        upsert_daily_bars,
        upsert_stock_meta,
    )
    from src.history_sync import annotate_bars_limit_and_lianban

    real_sql_sig = (
        (Path(DEFAULT_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_DB_PATH).stat().st_size)
        if Path(DEFAULT_DB_PATH).exists()
        else None
    )
    real_duck_sig = (
        (Path(DEFAULT_HISTORY_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_HISTORY_DB_PATH).stat().st_size)
        if Path(DEFAULT_HISTORY_DB_PATH).exists()
        else None
    )

    sql_db = tmp_path / "e2e_smart_market.db"
    duck_db = tmp_path / "e2e_smart_history.duckdb"
    log_dir = tmp_path / "logs"

    # Seed DuckDB up to 20261209 with 600410 on a 1-board limit-up streak
    meta = pd.DataFrame(
        [
            {"code": "600410", "bs_code": "sh.600410", "name": "华胜天成", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
            {"code": "000158", "bs_code": "sz.000158", "name": "常山北明", "industry": "软件开发", "board": "MAIN", "limit_pct": 10.0},
        ]
    )
    upsert_stock_meta(meta, db_path=duck_db)
    prior_bars = annotate_bars_limit_and_lianban(
        pd.DataFrame(
            [
                {
                    "trade_date": "20261209",
                    "code": "600410",
                    "open": 10.2,
                    "high": 11.0,
                    "low": 10.1,
                    "close": 11.0,
                    "preclose": 10.0,
                    "volume": 1000000.0,
                    "amount": 10500000.0,
                    "turnover": 3.0,
                    "pct_chg": 10.0,
                    "is_st": 0,
                    "tradestatus": 1,
                },
                {
                    "trade_date": "20261209",
                    "code": "000158",
                    "open": 20.0,
                    "high": 20.5,
                    "low": 19.8,
                    "close": 20.0,
                    "preclose": 20.0,
                    "volume": 800000.0,
                    "amount": 16000000.0,
                    "turnover": 2.0,
                    "pct_chg": 0.0,
                    "is_st": 0,
                    "tradestatus": 1,
                },
            ]
        )
    )
    upsert_daily_bars(prior_bars, db_path=duck_db)
    update_sync_checkpoints([("600410", "20261209", 1), ("000158", "20261209", 1)], db_path=duck_db)

    # Mock qt.gtimg.cn batch response on 20261210 post-close (600410 hits 2nd ZT, 000158 suspended)
    fake_tx_rows = [
        {
            "code": "600410",
            "trade_date": "20261210",
            "quote_hms": "150003",
            "open": 11.10,
            "high": 12.10,
            "low": 11.00,
            "close": 12.10,
            "preclose": 11.00,
            "volume": 1200000.0,
            "amount": 14000000.0,
            "turnover": 4.2,
            "pct_chg": 10.0,
            "is_st": 0,
            "tradestatus": 1,
        },
        {
            "code": "000158",
            "trade_date": "20261210",
            "quote_hms": "150003",
            "open": 20.00,
            "high": 20.00,
            "low": 20.00,
            "close": 20.00,
            "preclose": 20.00,
            "volume": 0.0,
            "amount": 0.0,
            "turnover": 0.0,
            "pct_chg": 0.0,
            "is_st": 0,
            "tradestatus": 0,
        },
    ]

    class _PostCloseDatetime(_dt):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 10, 15, 36, 0)

    mgr = SyncJobManager(max_history=5, db_path=sql_db, history_db_path=duck_db, log_dir=log_dir, persist=True)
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

    with (
        patch("src.history_sync.datetime", _PostCloseDatetime),
        patch("src.history_sync.get_recent_trade_dates", return_value=["20261209", "20261210"]),
        patch("src.history_sync.fetch_tx_spot_bars_batch", return_value=fake_tx_rows),
        patch("src.history_sync.sync_baostock_history", side_effect=AssertionError("Must not call Baostock on 1d gap")),
    ):
        ok, _ = mgr.submit_pipeline("⚡ 盘后快同步E2E", opts, bypass_proxy=True, trigger_source="e2e_smart_gap")
        assert ok is True
        for _ in range(300):
            cur = mgr.get_latest_snapshot()
            if cur and cur.status != "running":
                break
            time.sleep(0.02)

    final = mgr.get_latest_snapshot()
    assert final is not None and final.status == "completed", f"failed: {final.error if final else None}"
    assert final.report is not None and final.report.all_ok is True
    assert final.report.steps[0].metrics["strategy_tier"] == "tx_only"
    assert final.report.steps[0].metrics["tx_bars_written"] == 2

    # Verify lianban continuation (1 -> 2), suspended tradestatus=0, and checkpoints advanced to 20261210
    with get_history_connection(duck_db, read_only=True) as conn:
        rows = conn.execute(
            "SELECT code, close, lianban_count, is_zt, tradestatus FROM daily_bars WHERE trade_date = '20261210' ORDER BY code"
        ).fetchall()
    by_code = {r[0]: r for r in rows}
    assert by_code["600410"] == ("600410", 12.10, 2, 1, 1)
    assert by_code["000158"] == ("000158", 20.00, 0, 0, 0)
    cps = load_sync_checkpoints(db_path=duck_db)
    assert cps["600410"] == "20261210"
    assert cps["000158"] == "20261210"

    # Verify persisted job log recorded daily_bars delta and step metrics
    persisted = load_persisted_job_logs(limit=5, db_path=sql_db)
    assert len(persisted) == 1
    assert persisted[0].db_delta["changes"]["daily_bars_count"]["after"] == 4
    assert persisted[0].db_delta["changes"]["daily_bars_max_date"]["after"] == "20261210"
    assert persisted[0].db_delta["step_metrics"]["strategy_tier"] == "tx_only"

    if real_sql_sig is not None:
        assert (Path(DEFAULT_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_DB_PATH).stat().st_size) == real_sql_sig
    if real_duck_sig is not None:
        assert (Path(DEFAULT_HISTORY_DB_PATH).stat().st_mtime_ns, Path(DEFAULT_HISTORY_DB_PATH).stat().st_size) == real_duck_sig
