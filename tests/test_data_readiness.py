"""Offline unit tests for src/data_readiness.py (read-only probes, 11-view hints, 3-tier packs)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sqlite3
from unittest.mock import patch

import duckdb
import pandas as pd
import pytest

from src.concept_sync import ConceptSyncReport
from src.data_readiness import (
    ALL_VIEW_IDS,
    STARTER_PACK_IDS,
    evaluate_data_readiness,
    get_starter_pack,
    get_starter_packs,
)
from src.db import DEFAULT_DB_PATH, get_connection, init_db
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection, init_history_db
from src.history_sync import (
    HistorySyncReport,
    SmartGapSyncReport,
    detect_daily_bars_gap,
)
from src.pipeline import VALID_HISTORY_MODES, run_unified_sync_pipeline
from src.sync import SyncResult
from src.theme_engine import Sync5mReport
from ui.common import VIEW_LABELS


def _weekdays(count: int, end: date = date(2026, 12, 10)) -> list[str]:
    out: list[str] = []
    cur = end
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur -= timedelta(days=1)
    return list(reversed(out))


def _file_sig(path: Path) -> tuple[int, int] | None:
    if not path.exists():
        return None
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _seed_eod_days(sql_db: Path, dates: list[str]) -> None:
    init_db(sql_db)
    with get_connection(sql_db) as conn:
        for td in dates:
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_summary (
                    trade_date, zt_count, lianban_count, dt_count, zb_count, zb_rate,
                    max_height, emotion_score, emotion_phase, synced_at
                ) VALUES (?, 50, 12, 5, 15, 23.0, 4, 58.0, '震荡分歧期', '2026-12-10 15:35:00')
                """,
                (td,),
            )


def _seed_trade_execution(sql_db: Path, td: str = "20261210", code: str = "000158") -> None:
    init_db(sql_db)
    with get_connection(sql_db) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO trade_executions (
                exec_hash, trade_date, trade_time, code, name, side, price, quantity, amount,
                commission, stamp_duty, transfer_fee, net_cash_flow, source, imported_at
            ) VALUES ('hash_test_1', ?, '09:35:00', ?, '常山北明', 'BUY', 25.0, 100, 2500.0,
                      5.0, 0.0, 0.0, -2505.0, 'test', '2026-12-10 16:00:00')
            """,
            (td, code),
        )


def _seed_duckdb(
    duck_db: Path,
    *,
    bar_dates: list[str] | None = None,
    codes: list[str] | None = None,
    emotion_days: list[str] | None = None,
    f10_codes: list[str] | None = None,
    custom_themes: int = 0,
    concept_daily_dates: list[str] | None = None,
    waves_count: int = 0,
    index_dates: list[str] | None = None,
    index_codes: list[str] | None = None,
    qfq_codes: list[str] | None = None,
    bars_5m_pairs: int = 0,
) -> None:
    init_history_db(duck_db)
    stock_codes = codes or ["000158", "600410", "300339", "000721"]
    with get_history_connection(duck_db) as conn:
        for c in stock_codes:
            conn.execute(
                """
                INSERT OR REPLACE INTO stock_meta
                (code, bs_code, name, industry, board, limit_pct, updated_at)
                VALUES (?, ?, ?, '软件', 'MAIN', 10.0, '2026-12-10 15:35:00')
                """,
                [c, f"sz.{c}" if c.startswith(("0", "3")) else f"sh.{c}", f"样本{c}"],
            )

        if bar_dates:
            rows = [
                (td, c, 10.0, 10.5, 9.8, 10.2, 10.0, 10000.0, 100000.0, 3.0, 2.0, 0, 1, 0, 0, 0, 0)
                for td in bar_dates
                for c in stock_codes
            ]
            bars_df = pd.DataFrame(
                rows,
                columns=[
                    "trade_date",
                    "code",
                    "open",
                    "high",
                    "low",
                    "close",
                    "preclose",
                    "volume",
                    "amount",
                    "turnover",
                    "pct_chg",
                    "is_st",
                    "tradestatus",
                    "is_zt",
                    "is_dt",
                    "touched_zt",
                    "lianban_count",
                ],
            )
            conn.register("tmp_bars_seed", bars_df)
            conn.execute("INSERT OR REPLACE INTO daily_bars SELECT * FROM tmp_bars_seed")
            conn.unregister("tmp_bars_seed")

        if emotion_days:
            emo_df = pd.DataFrame(
                [(td, 50, 12, 5, 10, 16.0, 4, 2500, 2000, 1e12, 1e12, 1.0, 1.2, 2.0, 60.0, 25.0, 30.0, 35.0, 60.0, "震荡分歧期", "[]") for td in emotion_days],
                columns=[
                    "trade_date",
                    "zt_count",
                    "lianban_count",
                    "dt_count",
                    "zb_count",
                    "zb_rate",
                    "max_height",
                    "up_count",
                    "down_count",
                    "total_amount",
                    "amount_ma5",
                    "amount_ratio_ma5",
                    "prev_zt_avg_pct",
                    "prev_lb_avg_pct",
                    "prev_zt_win_rate",
                    "promo_1_to_2_rate",
                    "promo_2_to_3_rate",
                    "promo_lb_rate",
                    "emotion_score",
                    "emotion_phase",
                    "top_industries_json",
                ],
            )
            conn.register("tmp_emo_seed", emo_df)
            conn.execute("INSERT OR REPLACE INTO hist_market_daily SELECT * FROM tmp_emo_seed")
            conn.unregister("tmp_emo_seed")

        if f10_codes:
            for c in f10_codes:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_f10_checkpoint VALUES (?, 2, '2026-12-10 15:40:00')",
                    [c],
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO concept_meta
                (concept_code, concept_name, member_count, is_noise, updated_at)
                VALUES ('EM_AI', '算力概念', ?, 0, '2026-12-10 15:40:00')
                """,
                [len(f10_codes)],
            )

        for i in range(custom_themes):
            conn.execute(
                """
                INSERT OR REPLACE INTO concept_meta
                (concept_code, concept_name, member_count, is_noise, updated_at)
                VALUES (?, ?, 10, 0, '2026-12-10 15:40:00')
                """,
                [f"CUSTOM_T{i}", f"精选{i}"],
            )

        if concept_daily_dates:
            for td in concept_daily_dates:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO concept_daily
                    VALUES (?, 'EM_AI', '算力概念', 10, 3, 1, 2, 1, 1, 3, 0, 0.0, 5.0, 0.8, 1e9, 1)
                    """,
                    [td],
                )

        for i in range(waves_count):
            conn.execute(
                """
                INSERT OR REPLACE INTO theme_waves
                VALUES (?, 'EM_AI', '算力概念', '20261201', '20261210', 'ACTIVE', 5, 1, 80.0, 1, 6, 4, '[]')
                """,
                [f"W{i}"],
            )

        if index_dates:
            idx_list = index_codes or ["sh000002", "sz399107", "sz399102", "sh000688"]
            idx_rows = [(td, ic, 3200.0, 0.5) for td in index_dates for ic in idx_list]
            idx_df = pd.DataFrame(idx_rows, columns=["trade_date", "index_code", "close", "pct_chg"])
            conn.register("tmp_idx_seed", idx_df)
            conn.execute("INSERT OR REPLACE INTO index_daily_bars SELECT * FROM tmp_idx_seed")
            conn.unregister("tmp_idx_seed")

        if qfq_codes:
            for c in qfq_codes:
                conn.execute(
                    "INSERT OR REPLACE INTO recent_qfq_bars VALUES ('20261210', ?, 10.2)",
                    [c],
                )

        for i in range(bars_5m_pairs):
            conn.execute(
                "INSERT OR REPLACE INTO bars_5m VALUES (?, '09:35', '000158', 10.0, 10.2, 9.9, 10.1, 1000, 10000)",
                [f"202612{10 - (i % 9):02d}"],
            )


def test_missing_db_files_return_empty_without_creating_files(tmp_path: Path):
    """Probing non-existent DB files must not create empty files or directories on disk."""
    missing_sql = tmp_path / "nested_sql" / "market.db"
    missing_duck = tmp_path / "nested_duck" / "history.duckdb"

    report = evaluate_data_readiness(db_path=missing_sql, history_db_path=missing_duck)

    assert not missing_sql.exists()
    assert not missing_sql.parent.exists()
    assert not missing_duck.exists()
    assert not missing_duck.parent.exists()

    assert report.overall_stage == "empty"
    assert report.is_cold_start is True
    assert report.recommended_pack_id == "quick_start"
    assert report.total_view_count == 11
    assert set(report.view_hints.keys()) == set(ALL_VIEW_IDS) == set(VIEW_LABELS.keys())

    assert report.get_hint("usage_settings").status == "ready"
    assert report.get_hint("trades").status == "ready"
    for vid in (
        "relay",
        "anomaly",
        "emotion",
        "journal",
        "dragon_radar",
        "theme_rotation",
        "custom_themes",
        "strategy",
        "sync_center",
    ):
        hint = report.get_hint(vid)
        assert hint is not None
        assert hint.status == "missing", f"Expected {vid} to be missing on empty DB"
        assert hint.action is not None


def test_empty_initialized_dbs_are_strictly_readonly_zero_wal_mutation(tmp_path: Path):
    """Readiness probe must write 0 bytes to SQLite/DuckDB/WAL and match detect_daily_bars_gap."""
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    init_db(sql_db)
    init_history_db(duck_db)

    sql_wal = Path(f"{sql_db}-wal")
    duck_wal = Path(f"{duck_db}.wal")
    sql_before = _file_sig(sql_db)
    duck_before = _file_sig(duck_db)
    duck_wal_before = _file_sig(duck_wal)

    report = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db, target_date="20261210")

    assert _file_sig(sql_db) == sql_before
    assert _file_sig(duck_db) == duck_before
    assert _file_sig(duck_wal) == duck_wal_before
    # SQLite `?mode=ro` on a WAL-mode DB may materialize an empty 0-byte -wal placeholder on first open,
    # never writing frames; subsequent probes must leave every file signature byte-for-byte identical.
    assert (not sql_wal.exists()) or sql_wal.stat().st_size == 0

    sig_mid = {p: _file_sig(p) for p in (sql_db, sql_wal, duck_db, duck_wal)}
    report2 = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db, target_date="20261210")
    assert {p: _file_sig(p) for p in (sql_db, sql_wal, duck_db, duck_wal)} == sig_mid
    assert report2 == report

    expected_gap = detect_daily_bars_gap(
        target_date="20261210",
        db_path=duck_db,
        market_db_path=sql_db,
        allow_network_calendar=False,
    )
    assert report.gap_status == expected_gap
    assert report.overall_stage == "empty"
    assert report.is_cold_start is True


def test_partial_and_corrupted_db_files_degrade_gracefully(tmp_path: Path):
    """Zero-byte files and legacy partial schemas must never raise exceptions."""
    zero_sql = tmp_path / "zero.db"
    zero_duck = tmp_path / "zero.duckdb"
    zero_sql.write_bytes(b"")
    zero_duck.write_bytes(b"")

    rep_zero = evaluate_data_readiness(db_path=zero_sql, history_db_path=zero_duck)
    assert rep_zero.overall_stage == "empty"
    assert rep_zero.is_cold_start is True

    # Legacy SQLite with only daily_summary (no trade_executions / trade_round_trips)
    legacy_sql = tmp_path / "legacy_market.db"
    conn = sqlite3.connect(str(legacy_sql))
    try:
        conn.execute("CREATE TABLE daily_summary (trade_date TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO daily_summary VALUES ('20261210')")
        conn.commit()
    finally:
        conn.close()

    # Legacy v1.5 DuckDB with stock_meta + concept_meta lacking `is_noise` + theme_waves lacking `sustained_3d`
    legacy_duck = tmp_path / "legacy_history.duckdb"
    dconn = duckdb.connect(str(legacy_duck))
    try:
        dconn.execute("CREATE TABLE stock_meta (code VARCHAR PRIMARY KEY)")
        dconn.execute("INSERT INTO stock_meta VALUES ('000158')")
        dconn.execute(
            """
            CREATE TABLE concept_meta (
                concept_code VARCHAR PRIMARY KEY,
                concept_name VARCHAR NOT NULL,
                member_count INTEGER NOT NULL DEFAULT 0,
                updated_at VARCHAR NOT NULL
            )
            """
        )
        dconn.execute("INSERT INTO concept_meta VALUES ('EM_AI', '算力', 12, '2026-12-10')")
        dconn.execute("INSERT INTO concept_meta VALUES ('CUSTOM_HW', '开盘啦·华为', 8, '2026-12-10')")
        dconn.execute("CREATE TABLE theme_waves (wave_id VARCHAR PRIMARY KEY)")
        dconn.execute("INSERT INTO theme_waves VALUES ('W1')")
    finally:
        dconn.close()

    rep_legacy = evaluate_data_readiness(db_path=legacy_sql, history_db_path=legacy_duck)
    assert rep_legacy.metrics.eod_days == 1
    assert rep_legacy.metrics.stock_meta_count == 1
    assert rep_legacy.metrics.daily_bars_count == 0
    assert rep_legacy.metrics.active_concepts == 2
    assert rep_legacy.metrics.custom_themes == 1
    assert rep_legacy.metrics.theme_waves_count == 1
    assert rep_legacy.metrics.sustained_waves_count == 0
    assert rep_legacy.get_hint("custom_themes").status == "partial"
    assert rep_legacy.overall_stage == "bootstrap"
    assert rep_legacy.is_cold_start is True


def test_bootstrap_eod_under_5_days_and_theme_under_10_days(tmp_path: Path):
    """With 2 EOD days, Emotion Cycle explains <5d single-dot issue and Theme Rotation explains <10d gap."""
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    dates = _weekdays(2)
    _seed_eod_days(sql_db, dates)
    _seed_duckdb(duck_db, f10_codes=["000158", "600410"])

    report = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    assert report.overall_stage == "bootstrap"
    assert report.is_cold_start is True

    emo = report.get_hint("emotion")
    assert emo is not None and emo.status == "partial"
    assert "2 天" in emo.title
    assert emo.action is not None
    assert emo.action.options.sync_eod is True
    assert emo.action.options.eod_days == 15

    theme = report.get_hint("theme_rotation")
    assert theme is not None and theme.status == "partial"
    assert "10" in theme.title
    assert theme.action is not None
    assert theme.action.options.sync_eod is True
    assert theme.action.options.eod_days == 10
    assert theme.action.options.history_mode == "recent_n_days"
    assert theme.action.options.history_lookback_days == 15
    assert theme.action.options.sync_concepts is True


def test_dragon_radar_3_step_dependency_progression(tmp_path: Path):
    """Dragon Radar 3-step checklist must accurately pinpoint step 1 -> step 2 -> step 3 -> ready."""
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"
    dates_35 = _weekdays(35)
    _seed_eod_days(sql_db, dates_35[-15:])

    # Step 1 blocked: only 10 days of daily bars
    _seed_duckdb(duck_db, bar_dates=dates_35[-10:], index_dates=dates_35)
    r1 = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    h1 = r1.get_hint("dragon_radar")
    assert h1 is not None and h1.status == "missing"
    assert [s.done for s in h1.steps] == [False, False, False]
    assert h1.action is not None
    assert h1.action.options.history_mode == "recent_n_days"
    assert h1.action.options.history_lookback_days == 60
    assert h1.action.options.history_repair_gaps is True
    assert h1.action.options.sync_concepts is True
    assert h1.action.options.rebuild_waves is True

    # Step 2 blocked: 35 days of bars OK, F10 missing
    _seed_duckdb(duck_db, bar_dates=dates_35, index_dates=dates_35)
    r2 = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    h2 = r2.get_hint("dragon_radar")
    assert h2 is not None and h2.status == "missing"
    assert [s.done for s in h2.steps] == [True, False, False]
    assert h2.action is not None
    assert h2.action.options.history_mode == "none"
    assert h2.action.options.sync_concepts is True
    assert h2.action.options.rebuild_waves is True

    # Step 3 blocked: bars + F10 OK, waves missing
    _seed_duckdb(duck_db, bar_dates=dates_35, f10_codes=["000158", "600410"], index_dates=dates_35)
    r3 = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    h3 = r3.get_hint("dragon_radar")
    assert h3 is not None and h3.status == "missing"
    assert [s.done for s in h3.steps] == [True, True, False]
    assert h3.action is not None
    assert h3.action.options.history_mode == "none"
    assert h3.action.options.sync_concepts is False
    assert h3.action.options.rebuild_waves is True

    # All 3 steps complete -> ready
    _seed_duckdb(
        duck_db,
        bar_dates=dates_35,
        f10_codes=["000158", "600410"],
        waves_count=5,
        index_dates=dates_35,
    )
    r4 = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    h4 = r4.get_hint("dragon_radar")
    assert h4 is not None and h4.status == "ready"
    assert [s.done for s in h4.steps] == [True, True, True]


def test_starter_short_term_and_quant_ready_auto_collapse_transitions(tmp_path: Path):
    """Verify overall_stage progression and auto-collapse across Tier 1 -> Tier 2 -> Tier 3."""
    dates_250 = _weekdays(250)

    # 1. Post-Tier-1 (starter_ready): 15d EOD + 4 indices (60d) + today's 1d bars + F10
    sql1, duck1 = tmp_path / "t1.db", tmp_path / "t1.duckdb"
    _seed_eod_days(sql1, dates_250[-15:])
    _seed_duckdb(
        duck1,
        bar_dates=dates_250[-1:],
        f10_codes=["000158", "600410"],
        index_dates=dates_250[-60:],
    )
    rep1 = evaluate_data_readiness(db_path=sql1, history_db_path=duck1)
    assert rep1.overall_stage == "starter_ready"
    assert rep1.is_cold_start is False
    assert rep1.recommended_pack_id == "short_term_standard"
    for vid in ("relay", "emotion", "journal", "custom_themes", "trades", "usage_settings"):
        assert rep1.get_hint(vid).status == "ready", f"Expected {vid} ready after Tier 1"
    # Post-Tier-1 should explain shallow depth rather than scaring user with stale gap text
    anom1 = rep1.get_hint("anomaly")
    assert anom1 is not None and anom1.status == "partial" and "仅有 1 天" in anom1.title
    assert anom1.action is not None and anom1.action.options.history_repair_gaps is True
    # Theme rotation requires >=10d DuckDB concept_daily for default concept_multi 10-day heatmap
    theme1 = rep1.get_hint("theme_rotation")
    assert theme1 is not None and theme1.status == "partial"
    assert theme1.action is not None and theme1.action.options.history_mode == "recent_n_days"
    assert theme1.action.options.history_repair_gaps is True
    # Strategy Lab hard gate (<5 rebuilt emotion days) reports missing + warning
    strat1 = rep1.get_hint("strategy")
    assert strat1 is not None and strat1.status == "missing" and strat1.severity == "warning"
    assert strat1.action is not None and strat1.action.options.history_repair_gaps is True
    assert "极速上手" in rep1.get_hint("sync_center").title

    # 2. Post-Tier-2 (short_term_ready): 20d EOD + 60d bars + 60d emotion + F10 + waves + 4 indices
    sql2, duck2 = tmp_path / "t2.db", tmp_path / "t2.duckdb"
    _seed_eod_days(sql2, dates_250[-20:])
    _seed_duckdb(
        duck2,
        bar_dates=dates_250[-60:],
        emotion_days=dates_250[-60:],
        f10_codes=["000158", "600410"],
        concept_daily_dates=dates_250[-20:],
        waves_count=12,
        index_dates=dates_250[-60:],
    )
    rep2 = evaluate_data_readiness(db_path=sql2, history_db_path=duck2)
    assert rep2.overall_stage == "short_term_ready"
    assert rep2.is_cold_start is False
    assert rep2.recommended_pack_id == "full_quant_3y"
    assert rep2.ready_view_count == 11

    # 3. Post-Tier-3 (quant_ready): 20d EOD + 250d bars + 250d emotion + F10 + waves + 5m + 4 indices
    sql3, duck3 = tmp_path / "t3.db", tmp_path / "t3.duckdb"
    _seed_eod_days(sql3, dates_250[-20:])
    _seed_duckdb(
        duck3,
        bar_dates=dates_250,
        emotion_days=dates_250,
        f10_codes=["000158", "600410"],
        concept_daily_dates=dates_250[-30:],
        waves_count=40,
        index_dates=dates_250[-90:],
        bars_5m_pairs=8,
    )
    rep3 = evaluate_data_readiness(db_path=sql3, history_db_path=duck3)
    assert rep3.overall_stage == "quant_ready"
    assert rep3.is_cold_start is False
    assert rep3.recommended_pack_id == ""
    assert rep3.ready_view_count == 11
    assert rep3.metrics.bars_5m_pairs == 8


def test_stale_daily_bars_gap_triggers_warning_hints_and_matches_detect_gap(tmp_path: Path):
    """Veteran DB lagging by >7 trading days must emit gap backfill hints and match detect_daily_bars_gap."""
    sql_db = tmp_path / "stale.db"
    duck_db = tmp_path / "stale.duckdb"
    all_dates = _weekdays(55)
    bar_dates = all_dates[:-12]  # 43 bulk days, lagging 12 trading days behind latest EOD/index

    _seed_eod_days(sql_db, all_dates[-20:])
    _seed_duckdb(
        duck_db,
        bar_dates=bar_dates,
        emotion_days=bar_dates,
        f10_codes=["000158", "600410"],
        waves_count=10,
        index_dates=all_dates[-45:],
    )

    report = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    expected_gap = detect_daily_bars_gap(
        db_path=duck_db,
        market_db_path=sql_db,
        allow_network_calendar=False,
    )
    assert report.gap_status == expected_gap
    assert report.gap_status.needs_manual_backfill is True
    assert report.gap_status.gap_trading_days == 12
    assert report.is_cold_start is False

    for vid in ("anomaly", "dragon_radar", "strategy", "sync_center"):
        hint = report.get_hint(vid)
        assert hint is not None and hint.status == "partial", f"Expected {vid} partial on 12d gap"
        assert hint.action is not None
        assert hint.action.adjustable_days_default == expected_gap.suggested_backfill_days
        assert hint.action.options.history_mode == "recent_n_days"


def test_trades_hint_stays_quiet_when_empty_and_guides_when_trades_exist(tmp_path: Path):
    """Trades view stays ready with 0 executions, and suggests fast trades_only sync when bars are missing."""
    sql_db = tmp_path / "tr.db"
    duck_db = tmp_path / "tr.duckdb"
    _seed_eod_days(sql_db, _weekdays(10))

    r_no_trades = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    assert r_no_trades.get_hint("trades").status == "ready"

    _seed_trade_execution(sql_db)
    r_with_trades = evaluate_data_readiness(db_path=sql_db, history_db_path=duck_db)
    h = r_with_trades.get_hint("trades")
    assert h is not None and h.status == "partial"
    assert h.action is not None
    assert h.action.options.history_mode == "trades_only"
    assert h.action.options.refresh_trades is True


def test_starter_packs_contract_and_mocked_pipeline_execution(tmp_path: Path):
    """All 3 starter packs must have valid PipelineOptions and execute cleanly through run_unified_sync_pipeline."""
    real_sql_before = _file_sig(Path(DEFAULT_DB_PATH))
    real_duck_before = _file_sig(Path(DEFAULT_HISTORY_DB_PATH))

    packs = get_starter_packs()
    assert tuple(p.pack_id for p in packs) == STARTER_PACK_IDS
    assert [p.tier_num for p in packs] == [1, 2, 3]

    # Mutating a returned options object must not affect subsequent calls
    p1_first = get_starter_pack("quick_start")
    p1_first.options.eod_days = 99
    assert get_starter_pack("quick_start").options.eod_days == 15

    with pytest.raises(ValueError):
        get_starter_pack("nonexistent_tier")

    # Verify exact tier specs from docs/NEXT_STAGE_PLAN.md
    p1, p2, p3 = get_starter_packs()
    assert p1.options.eod_days == 15 and p1.options.history_mode == "smart_gap" and p1.options.sync_concepts is True
    assert p1.options.rebuild_waves is False and p1.options.sync_5m is False
    assert p2.options.eod_days == 20 and p2.options.history_mode == "recent_n_days" and p2.options.history_lookback_days == 60
    assert p2.options.history_repair_gaps is True
    assert p2.options.sync_concepts is True and p2.options.rebuild_waves is True and p2.options.wave_mode == "incremental"
    assert p3.options.eod_days == 20 and p3.options.history_mode == "full_market" and p3.options.history_years == 3
    assert p3.options.history_repair_gaps is True
    assert p3.options.rebuild_waves is True and p3.options.wave_mode == "full" and p3.options.sync_5m is False

    for p in (p1, p2, p3):
        assert p.options.history_mode in VALID_HISTORY_MODES

    sql_db = tmp_path / "wiz.db"
    duck_db = tmp_path / "wiz.duckdb"
    init_db(sql_db)
    init_history_db(duck_db)

    with (
        patch("src.pipeline.sync_latest_n_days", return_value=SyncResult(synced_dates=["20261210"])),
        patch("src.pipeline.get_recent_trade_dates",
              side_effect=lambda count, **kw: pd.bdate_range(end="20241210", periods=count).strftime("%Y%m%d").tolist()),
        patch("src.pipeline.sync_trade_dates", side_effect=lambda dates, **kw: SyncResult(synced_dates=dates)),
        patch("src.pipeline.sync_benchmark_indices", return_value=(120, [])),
        patch("src.pipeline.sync_anomaly_candidates_qfq", return_value=(10, [])),
        patch(
            "src.pipeline.sync_recent_gap_smart",
            return_value=SmartGapSyncReport(target_date="20261210", strategy_tier="empty_init", tx_bars_written=5000),
        ),
        patch(
            "src.pipeline.sync_baostock_history",
            return_value=HistorySyncReport(total_stocks=100, synced_stocks=100, bars_written=6000, rebuilt_days=60),
        ),
        patch("src.pipeline.collect_recent_active_codes", return_value=["000158"]),
        patch(
            "src.pipeline.sync_f10_incremental_concepts",
            return_value=ConceptSyncReport(total_boards=1, synced_boards=1, total_links=3),
        ),
        patch("src.pipeline.rebuild_concept_daily", return_value=10),
        patch("src.pipeline.build_theme_waves_and_dragons", return_value=(5, 20)),
        patch(
            "src.pipeline.sync_pruned_5m_bars",
            return_value=Sync5mReport(target_pairs=3, unique_stocks=2, bars_written=144, rescored_rows=20),
        ),
        patch("src.pipeline.refresh_trade_round_trips", return_value=0),
    ):
        for pack in (p1, p2, p3):
            rep = run_unified_sync_pipeline(
                pack.options,
                bypass_proxy=True,
                db_path=sql_db,
                history_db_path=duck_db,
            )
            assert rep.all_ok, f"Starter pack {pack.pack_id} failed: {rep.errors}"

    assert _file_sig(Path(DEFAULT_DB_PATH)) == real_sql_before
    assert _file_sig(Path(DEFAULT_HISTORY_DB_PATH)) == real_duck_before


def test_review_edge_guards_single_stock_noise_concepts_31d_anomaly_and_strategy_gate(tmp_path: Path):
    """Cover subtle guardrails: single-stock K-line wizard lock, noise-only F10, 31d anomaly window, strategy <5d emotion, long wave gap."""
    dates_80 = _weekdays(80)

    # 1. Single-stock K-line fetch (1/4 stocks -> bulk_days=0) must NOT auto-collapse cold-start wizard
    sql1, duck1 = tmp_path / "single.db", tmp_path / "single.duckdb"
    _seed_eod_days(sql1, dates_80[-10:])
    _seed_duckdb(duck1, codes=["000158", "600410", "300339", "000721"], f10_codes=["000158"], index_dates=dates_80[-40:])
    with get_history_connection(duck1) as conn:
        conn.execute(
            "INSERT INTO daily_bars VALUES (?, '000158', 10, 10.5, 9.8, 10.2, 10, 1000, 10000, 2.0, 2.0, 0, 1, 0, 0, 0, 0)",
            [dates_80[-1]],
        )
    r_single = evaluate_data_readiness(db_path=sql1, history_db_path=duck1)
    assert r_single.metrics.daily_bar_stock_count == 1
    assert r_single.metrics.daily_bars_bulk_days == 0
    assert r_single.overall_stage == "bootstrap"
    assert r_single.is_cold_start is True

    # 2. Noise-only F10 concepts (f10_stocks>0, active_concepts==0) keep Dragon Radar Step 2 incomplete
    sql2, duck2 = tmp_path / "noise.db", tmp_path / "noise.duckdb"
    _seed_eod_days(sql2, dates_80[-15:])
    _seed_duckdb(duck2, bar_dates=dates_80[-35:], index_dates=dates_80[-40:])
    with get_history_connection(duck2) as conn:
        conn.execute("INSERT INTO stock_f10_checkpoint VALUES ('000158', 1, '2026-12-10 15:40:00')")
        conn.execute("INSERT INTO concept_meta VALUES ('EM_NOISE', '融资融券', 100, 1, '2026-12-10 15:40:00')")
    r_noise = evaluate_data_readiness(db_path=sql2, history_db_path=duck2)
    assert r_noise.metrics.f10_stocks == 1
    assert r_noise.metrics.active_concepts == 0
    dh = r_noise.get_hint("dragon_radar")
    assert dh is not None and [s.done for s in dh.steps] == [True, False, False]

    # 3. Anomaly 30-day rolling deviation strictly requires 31 trading days (30 -> partial, 31 -> ready)
    sql3, duck3 = tmp_path / "anom30.db", tmp_path / "anom30.duckdb"
    _seed_eod_days(sql3, dates_80[-15:])
    _seed_duckdb(duck3, bar_dates=dates_80[-30:], index_dates=dates_80[-31:])
    r_30 = evaluate_data_readiness(db_path=sql3, history_db_path=duck3)
    assert r_30.get_hint("anomaly").status == "partial"
    assert r_30.get_hint("anomaly").action.options.history_repair_gaps is True

    _seed_duckdb(duck3, bar_dates=dates_80[-31:], index_dates=dates_80[-31:])
    r_31 = evaluate_data_readiness(db_path=sql3, history_db_path=duck3)
    assert r_31.get_hint("anomaly").status == "ready"

    # 4. Strategy Lab with 60d bars but 0 rebuilt emotion days reports missing + warning
    sql4, duck4 = tmp_path / "noemo.db", tmp_path / "noemo.duckdb"
    _seed_eod_days(sql4, dates_80[-15:])
    _seed_duckdb(duck4, bar_dates=dates_80[-60:], index_dates=dates_80[-60:])
    r_noemo = evaluate_data_readiness(db_path=sql4, history_db_path=duck4)
    sh = r_noemo.get_hint("strategy")
    assert sh is not None and sh.status == "missing" and sh.severity == "warning"

    # 5. Dragon Radar >60d gap scales wave_incremental_days to max(30, suggested_backfill_days)
    sql5, duck5 = tmp_path / "longgap.db", tmp_path / "longgap.duckdb"
    dates_120 = _weekdays(120)
    _seed_eod_days(sql5, dates_120[-20:])
    _seed_duckdb(
        duck5,
        bar_dates=dates_120[:40],
        emotion_days=dates_120[:40],
        f10_codes=["000158", "600410"],
        waves_count=5,
        index_dates=dates_120,
    )
    r_long = evaluate_data_readiness(
        db_path=sql5,
        history_db_path=duck5,
        lookback_window=80,
    )
    dh_long = r_long.get_hint("dragon_radar")
    assert dh_long is not None and dh_long.status == "partial" and dh_long.action is not None
    assert dh_long.action.options.rebuild_waves is True
    assert dh_long.action.options.wave_incremental_days >= dh_long.action.options.history_lookback_days
    assert dh_long.action.options.wave_incremental_days >= 60
