"""Regression tests for versioned SQLite & DuckDB schema migrations and legacy DB upgrades."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import duckdb
import pandas as pd
import pytest

from src.db import (
    get_connection,
    init_db,
    load_day_data,
    load_round_trips,
    load_trade_executions,
)
from src.history_store import (
    get_history_connection,
    init_history_db,
    load_custom_themes,
    load_stock_kline,
    reset_history_db_init_cache,
)
from src.migrations import (
    DUCKDB_MIGRATIONS,
    DUCKDB_SCHEMA_VERSION,
    SQLITE_MIGRATIONS,
    SQLITE_SCHEMA_VERSION,
    MigrationStep,
    backup_sqlite_database,
    ensure_duckdb_columns,
    ensure_sqlite_columns,
    get_duckdb_schema_status,
    get_sqlite_schema_status,
    run_duckdb_migrations,
    run_sqlite_migrations,
)


def test_history_init_rechecks_in_place_restore_and_repeated_replacements(tmp_path):
    import os
    import shutil
    from src.storage import duckdb_core

    db, restored = tmp_path / "history.duckdb", tmp_path / "import.duckdb"
    init_history_db(db)
    with duckdb.connect(str(restored)) as conn:
        conn.execute("CREATE TABLE sentinel AS SELECT 123 AS value")
    for i in range(3):
        if i:
            replica = tmp_path / f"restore-{i}.duckdb"
            shutil.copyfile(restored, replica)
            replica.replace(db)
        else:
            # An in-place copy may preserve the Windows creation timestamp and file ID.
            shutil.copyfile(restored, db)
        os.utime(db, (1700000000+i, 1700000000+i))
        init_history_db(db)
        with get_history_connection(db, read_only=True) as conn:
            assert conn.execute("SELECT * FROM sentinel").fetchall() == [(123,)]
            assert conn.execute("SELECT count(*) FROM daily_bars").fetchone() == (0,)
    assert str(db.resolve()) in duckdb_core._INITIALIZED_DB_KEYS
    reset_history_db_init_cache(db)
    assert str(db.resolve()) not in duckdb_core._INITIALIZED_DB_KEYS


def test_history_init_does_not_reuse_main_file_stamp_while_wal_is_live(tmp_path):
    from src.history_store import update_sync_checkpoints

    db = tmp_path / "history.duckdb"
    init_history_db(db)
    with get_history_connection(db) as writer:
        writer.execute("UPDATE schema_migrations SET name='wrong' WHERE version=5")
        # Commit is visible to the next connection before the last handle closes.
        with pytest.raises(ValueError, match="迁移记录"):
            update_sync_checkpoints([("000001", "20260105", 1)], db)
        assert writer.execute("SELECT count(*) FROM sync_checkpoint").fetchone() == (0,)


def test_history_init_rejects_modified_migration_until_repaired(tmp_path):
    db = tmp_path / "history.duckdb"
    init_history_db(db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE schema_migrations SET name='wrong' WHERE version=5")
    for _ in range(2):
        with pytest.raises(ValueError, match="迁移记录"):
            init_history_db(db)
    with get_history_connection(db) as conn:
        conn.execute("UPDATE schema_migrations SET name='research_observations' WHERE version=5")
    init_history_db(db)


def test_history_init_only_reuses_validated_daily_batches(tmp_path, monkeypatch):
    from src.history_store import upsert_daily_bars
    from src.storage import duckdb_core

    db = tmp_path / "history.duckdb"
    calls = []
    original = duckdb_core.run_duckdb_migrations

    def observed(conn):
        calls.append(1)
        return original(conn)

    monkeypatch.setattr(duckdb_core, "run_duckdb_migrations", observed)
    for i in (1, 2):
        assert upsert_daily_bars(pd.DataFrame([dict(code="000001", trade_date=f"2026010{i}", close=10.0)]), db) == 1
        init_history_db(db)
    assert len(calls) == 1
    reset_history_db_init_cache(db)
    init_history_db(db)
    assert len(calls) == 2


def test_interrupted_data_batch_does_not_publish_a_validated_state(tmp_path, monkeypatch):
    from src.storage import duckdb_bars, duckdb_core

    db = tmp_path / "history.duckdb"
    init_history_db(db)

    def interrupt(*args):
        raise RuntimeError("interrupt")

    monkeypatch.setattr(duckdb_bars, "_write_checkpoints", interrupt)
    row = pd.DataFrame([dict(code="000001", trade_date="20260105", close=10.0)])
    with pytest.raises(RuntimeError, match="interrupt"):
        duckdb_bars.upsert_daily_bars(row, db, checkpoints=[("000001", "20260105", 1)])
    assert str(db.resolve()) not in duckdb_core._INITIALIZED_DB_KEYS
    init_history_db(db)
    with get_history_connection(db, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM daily_bars").fetchone() == (0,)


def test_fresh_sqlite_and_duckdb_initialize_at_v1_without_spurious_backup(tmp_path: Path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"

    init_db(sql_db)
    init_history_db(duck_db)

    sql_st = get_sqlite_schema_status(sql_db)
    duck_st = get_duckdb_schema_status(duck_db)

    assert sql_st.exists is True
    assert sql_st.current_version == SQLITE_SCHEMA_VERSION == 4
    assert sql_st.is_up_to_date is True
    assert sql_st.table_count >= 13
    assert len(sql_st.migrations_applied) == len(SQLITE_MIGRATIONS) == 4

    assert duck_st.exists is True
    assert duck_st.current_version == DUCKDB_SCHEMA_VERSION == 5
    assert duck_st.is_up_to_date is True
    assert duck_st.table_count >= 15
    assert len(duck_st.migrations_applied) == len(DUCKDB_MIGRATIONS)

    # Brand new database must not create spurious pre-upgrade backups
    backup_dir = tmp_path / "backups"
    assert not backup_dir.exists() or list(backup_dir.glob("*.db")) == []


def test_smart_pending_additive_upgrade_from_v2(tmp_path):
    with duckdb.connect(str(tmp_path / "upgrade.duckdb")) as conn:
        assert run_duckdb_migrations(conn, migrations=DUCKDB_MIGRATIONS[:2]) == [1, 2]
        conn.execute("INSERT INTO derived_refresh_state VALUES ('daily', 'source', 'result')")
        assert run_duckdb_migrations(conn, migrations=DUCKDB_MIGRATIONS[:3]) == [3]
        conn.execute("INSERT INTO smart_gap_pending VALUES ('20240305','20240304','000001')")
        assert run_duckdb_migrations(conn) == [4, 5]
        assert conn.execute("SELECT * FROM wave_refresh_progress").fetchall() == []
        assert run_duckdb_migrations(conn) == []
        assert conn.execute("SELECT * FROM derived_refresh_state").fetchall() == [("daily", "source", "result")]
        assert conn.execute("SELECT * FROM smart_gap_pending").fetchall() == [("20240305", "20240304", "000001")]


def test_observation_table_conflict_does_not_advance_ledger(tmp_path):
    with duckdb.connect(str(tmp_path / "conflict.duckdb")) as conn:
        run_duckdb_migrations(conn, migrations=DUCKDB_MIGRATIONS[:4])
        conn.execute("CREATE TABLE concept_versions AS SELECT 123 AS keep")
        with pytest.raises(duckdb.Error):
            run_duckdb_migrations(conn)
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone() == (4,)
        assert conn.execute("SELECT * FROM concept_versions").fetchall() == [(123,)]
        assert ("observation_batches",) not in conn.execute("SHOW TABLES").fetchall()


def test_legacy_v1_0_sqlite_upgrades_safely_with_backup_and_preserves_notes(tmp_path: Path):
    """Simulate a real v1.0.0 market.db (only original 6 EOD tables, user_version=0, with personal notes)."""
    sql_db = tmp_path / "market.db"
    conn = sqlite3.connect(str(sql_db))
    try:
        conn.executescript(
            """
            CREATE TABLE daily_summary (
                trade_date TEXT PRIMARY KEY,
                zt_count INTEGER NOT NULL DEFAULT 0,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                dt_count INTEGER NOT NULL DEFAULT 0,
                zb_count INTEGER NOT NULL DEFAULT 0,
                zb_rate REAL NOT NULL DEFAULT 0.0,
                max_height INTEGER NOT NULL DEFAULT 0,
                prev_zt_count INTEGER NOT NULL DEFAULT 0,
                prev_zt_avg_pct REAL NOT NULL DEFAULT 0.0,
                prev_zt_win_rate REAL NOT NULL DEFAULT 0.0,
                prev_lb_count INTEGER NOT NULL DEFAULT 0,
                prev_lb_avg_pct REAL NOT NULL DEFAULT 0.0,
                prev_lb_win_rate REAL NOT NULL DEFAULT 0.0,
                promo_1_to_2_rate REAL,
                promo_2_to_3_rate REAL,
                promo_lb_rate REAL,
                sh_index_close REAL,
                sh_index_pct REAL,
                total_amount REAL,
                emotion_score REAL NOT NULL DEFAULT 50.0,
                emotion_phase TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL
            );
            CREATE TABLE zt_pool (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                pct_chg REAL,
                close_price REAL,
                amount REAL,
                float_mv REAL,
                total_mv REAL,
                turnover_rate REAL,
                seal_amount REAL,
                first_seal_time TEXT,
                last_seal_time TEXT,
                bomb_count INTEGER NOT NULL DEFAULT 0,
                limit_stat TEXT,
                lianban_count INTEGER NOT NULL DEFAULT 1,
                industry TEXT,
                PRIMARY KEY (trade_date, code)
            );
            """
        )
        conn.execute(
            """
            INSERT INTO daily_summary (trade_date, zt_count, max_height, emotion_score, emotion_phase, notes, synced_at)
            VALUES ('20261201', 68, 5, 66.5, '主升发酵期', '核心复盘笔记：聚焦前排换手龙头', '2026-12-01 15:40:00')
            """
        )
        conn.execute(
            """
            INSERT INTO zt_pool (trade_date, code, name, pct_chg, close_price, lianban_count, industry)
            VALUES ('20261201', '000158', '常山北明', 10.0, 22.0, 3, '软件开发')
            """
        )
        conn.commit()
    finally:
        conn.close()

    pre_status = get_sqlite_schema_status(sql_db)
    assert pre_status.current_version == 0
    assert pre_status.is_up_to_date is False

    # Upgrade in-place
    init_db(sql_db)

    post_status = get_sqlite_schema_status(sql_db)
    assert post_status.current_version == SQLITE_SCHEMA_VERSION
    assert post_status.is_up_to_date is True
    assert post_status.table_count >= 13

    # Atomic backup created before upgrading legacy DB
    backups = list((tmp_path / "backups").glob("market_v0_*.db"))
    assert len(backups) == 1

    # User notes and legacy pool rows 100% preserved
    day = load_day_data("20261201", db_path=sql_db)
    assert day["summary"]["notes"] == "核心复盘笔记：聚焦前排换手龙头"
    assert len(day["zt_pool"]) == 1
    assert day["zt_pool"]["code"].iloc[0] == "000158"
    assert day["zt_pool"]["daily_attribution"].iloc[0] == ""


def test_legacy_v1_1_sqlite_adds_missing_round_trip_columns_and_preserves_subjective_tags(tmp_path: Path):
    """Simulate a v1.1.0 market.db whose trade_round_trips lacks 5 v1.2+ attribution columns."""
    sql_db = tmp_path / "market.db"
    conn = sqlite3.connect(str(sql_db))
    try:
        conn.executescript(
            """
            CREATE TABLE trade_executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exec_hash TEXT NOT NULL UNIQUE,
                trade_date TEXT NOT NULL,
                trade_time TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                side TEXT NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL,
                amount REAL NOT NULL,
                commission REAL NOT NULL DEFAULT 0.0,
                stamp_duty REAL NOT NULL DEFAULT 0.0,
                transfer_fee REAL NOT NULL DEFAULT 0.0,
                net_cash_flow REAL NOT NULL DEFAULT 0.0,
                source TEXT NOT NULL DEFAULT 'csv',
                order_id TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                imported_at TEXT NOT NULL
            );
            CREATE TABLE trade_round_trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_key TEXT NOT NULL UNIQUE,
                code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                entry_date TEXT NOT NULL,
                exit_date TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                buy_qty INTEGER NOT NULL,
                sell_qty INTEGER NOT NULL DEFAULT 0,
                avg_buy_price REAL NOT NULL,
                avg_sell_price REAL,
                buy_amount REAL NOT NULL,
                sell_amount REAL NOT NULL DEFAULT 0.0,
                total_fees REAL NOT NULL DEFAULT 0.0,
                net_pnl REAL NOT NULL DEFAULT 0.0,
                return_pct REAL NOT NULL DEFAULT 0.0,
                holding_days INTEGER NOT NULL DEFAULT 0,
                entry_emotion_score REAL,
                entry_emotion_phase TEXT NOT NULL DEFAULT '未同步',
                entry_max_height INTEGER,
                entry_is_zt INTEGER NOT NULL DEFAULT 0,
                entry_lianban INTEGER NOT NULL DEFAULT 0,
                entry_tier_label TEXT NOT NULL DEFAULT '非涨停买入',
                entry_industry TEXT NOT NULL DEFAULT '',
                exit_emotion_phase TEXT NOT NULL DEFAULT '',
                strategy_tag TEXT NOT NULL DEFAULT '',
                mistake_tag TEXT NOT NULL DEFAULT '',
                review_note TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.execute(
            """
            INSERT INTO trade_executions (exec_hash, trade_date, code, name, side, price, quantity, amount, imported_at)
            VALUES ('hash_legacy_1', '20261202', '600410', '华胜天成', 'BUY', 10.0, 1000, 10000.0, '2026-12-02 16:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO trade_round_trips (
                trip_key, code, name, entry_date, exit_date, status, buy_qty, sell_qty,
                avg_buy_price, avg_sell_price, buy_amount, sell_amount, net_pnl, return_pct,
                strategy_tag, mistake_tag, review_note
            ) VALUES (
                '600410_20261202_1', '600410', '华胜天成', '20261202', '20261203', 'CLOSED', 1000, 1000,
                10.0, 11.0, 10000.0, 11000.0, 985.0, 9.85,
                '主线龙头首阴', '卖飞', '次日冲高过早兑现'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    init_db(sql_db)

    trips = load_round_trips(db_path=sql_db)
    execs = load_trade_executions(db_path=sql_db)
    assert len(execs) == 1
    assert len(trips) == 1
    for col in (
        "entry_amount_ratio",
        "entry_sector_rank",
        "entry_bs_diagnosis",
        "exit_bs_diagnosis",
        "post_exit_3d_max_pct",
    ):
        assert col in trips.columns
    assert trips.iloc[0]["strategy_tag"] == "主线龙头首阴"
    assert trips.iloc[0]["mistake_tag"] == "卖飞"
    assert trips.iloc[0]["review_note"] == "次日冲高过早兑现"


def test_legacy_v1_5_duckdb_upgrades_safely_and_preserves_bars_and_custom_themes(tmp_path: Path):
    """Simulate a v1.5.0 history.duckdb lacking index_daily_bars, recent_qfq_bars, tradestatus, and VWAP columns."""
    duck_db = tmp_path / "history.duckdb"
    conn = duckdb.connect(str(duck_db))
    try:
        conn.execute(
            """
            CREATE TABLE daily_bars (
                trade_date VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                preclose DOUBLE,
                volume DOUBLE,
                amount DOUBLE,
                turnover DOUBLE,
                pct_chg DOUBLE,
                is_st INTEGER NOT NULL DEFAULT 0,
                is_zt INTEGER NOT NULL DEFAULT 0,
                is_dt INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (trade_date, code)
            );
            CREATE TABLE concept_meta (
                concept_code VARCHAR PRIMARY KEY,
                concept_name VARCHAR NOT NULL,
                member_count INTEGER NOT NULL DEFAULT 0,
                updated_at VARCHAR NOT NULL
            );
            CREATE TABLE stock_concepts (
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                PRIMARY KEY (concept_code, code)
            );
            CREATE TABLE dragon_candidates (
                wave_id VARCHAR NOT NULL,
                trade_date VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                name VARCHAR NOT NULL DEFAULT '',
                wave_day_num INTEGER NOT NULL DEFAULT 1,
                cum_ret_since_launch DOUBLE NOT NULL DEFAULT 0.0,
                gain_rank_in_theme INTEGER NOT NULL DEFAULT 999,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                is_divergence_day INTEGER NOT NULL DEFAULT 0,
                daily_initiative_score DOUBLE NOT NULL DEFAULT 0.0,
                intraday_5m_score DOUBLE,
                total_dragon_score DOUBLE NOT NULL DEFAULT 0.0,
                evidence_tags VARCHAR NOT NULL DEFAULT '',
                PRIMARY KEY (wave_id, trade_date, code)
            );
            """
        )
        conn.execute(
            """
            INSERT INTO daily_bars VALUES
            ('20261205', '600410', 10.0, 11.0, 9.9, 11.0, 10.0, 100000, 1080000, 5.2, 10.0, 0, 1, 0)
            """
        )
        conn.execute(
            """
            INSERT INTO concept_meta VALUES ('CUSTOM_ASCEND', '开盘啦·华为昇腾', 1, '2026-12-05 16:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO stock_concepts VALUES ('CUSTOM_ASCEND', '开盘啦·华为昇腾', '600410')
            """
        )
    finally:
        conn.close()

    reset_history_db_init_cache(duck_db)
    assert get_duckdb_schema_status(duck_db).current_version == 0

    init_history_db(duck_db)

    st = get_duckdb_schema_status(duck_db)
    assert st.current_version == DUCKDB_SCHEMA_VERSION
    assert st.is_up_to_date is True
    assert st.table_count >= 15

    # Existing bar is preserved AND gained default tradestatus=1 + lianban_count=0
    kline = load_stock_kline("600410", db_path=duck_db)
    assert len(kline) == 1
    assert float(kline.iloc[0]["close"]) == 11.0
    assert int(kline.iloc[0]["tradestatus"]) == 1

    # CUSTOM_* curated theme is 100% preserved
    custom_df = load_custom_themes(db_path=duck_db)
    assert len(custom_df) == 1
    assert custom_df.iloc[0]["concept_code"] == "CUSTOM_ASCEND"

    # New VWAP columns exist on legacy dragon_candidates table
    with get_history_connection(duck_db, read_only=True) as rconn:
        cols = {
            str(r[0])
            for r in rconn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='main' AND table_name='dragon_candidates'"
            ).fetchall()
        }
    assert {"close_above_vwap", "above_vwap_ratio", "intraday_div_to_zt", "first_mover_rank"}.issubset(cols)


def test_sqlite_initialization_only_repairs_lagging_user_version(tmp_path: Path):
    sql_db = tmp_path / "market.db"
    init_db(sql_db)
    with get_connection(sql_db) as conn:
        # Keep an observer open to detect commits even before WAL checkpointing.
        before = conn.execute("PRAGMA data_version").fetchone()
        init_db(sql_db)
        assert conn.execute("PRAGMA data_version").fetchone() == before

        for version in (0, SQLITE_SCHEMA_VERSION + 1):
            conn.execute(f"PRAGMA user_version = {version}")
            init_db(sql_db)
            assert conn.execute("PRAGMA user_version").fetchone()[0] == max(SQLITE_SCHEMA_VERSION, version)
    assert len(get_sqlite_schema_status(sql_db).migrations_applied) == len(SQLITE_MIGRATIONS)
    assert not (tmp_path / "backups").exists()


def test_migration_idempotency_backup_rotation_and_future_v3_class_a_step(tmp_path: Path):
    sql_db = tmp_path / "market.db"
    duck_db = tmp_path / "history.duckdb"

    init_db(sql_db)
    init_db(sql_db)  # second run must be a no-op
    init_history_db(duck_db)
    init_history_db(duck_db)

    assert len(get_sqlite_schema_status(sql_db).migrations_applied) == len(SQLITE_MIGRATIONS)
    assert len(get_duckdb_schema_status(duck_db).migrations_applied) == len(DUCKDB_MIGRATIONS)

    # Test backup rotation keeps only newest 3 backups
    with get_connection(sql_db) as conn:
        for i in range(5):
            backup_sqlite_database(conn, sql_db, old_version=i, keep=3)
    backups = list((tmp_path / "backups").glob("market_v*_*.db"))
    assert len(backups) == 3

    # Test synthetic future V3 Class-A migration on both engines
    v2_sql = (
        *SQLITE_MIGRATIONS,
        MigrationStep(
            version=SQLITE_SCHEMA_VERSION + 1,
            name="test_v3_add_optional_tag",
            compat_class="A",
            notes="Test additive column",
            apply_fn=lambda c: ensure_sqlite_columns(c, "daily_summary", {"market_regime": "TEXT NOT NULL DEFAULT ''"}),
        ),
    )
    with get_connection(sql_db) as conn:
        applied, bkp = run_sqlite_migrations(conn, sql_db, had_existing_tables=True, create_backup=True, migrations=v2_sql)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SQLITE_SCHEMA_VERSION + 1
    assert applied == [SQLITE_SCHEMA_VERSION + 1]
    assert bkp is not None and bkp.exists()
    assert get_sqlite_schema_status(sql_db).current_version == SQLITE_SCHEMA_VERSION + 1

    v2_duck = (
        *DUCKDB_MIGRATIONS,
        MigrationStep(
            version=DUCKDB_SCHEMA_VERSION + 1,
            name="test_future_duck_add_source",
            compat_class="A",
            notes="Test additive DuckDB column",
            apply_fn=lambda c: ensure_duckdb_columns(c, "daily_bars", {"data_source": "VARCHAR DEFAULT 'baostock'"}),
        ),
    )
    with get_history_connection(duck_db) as conn:
        applied_d = run_duckdb_migrations(conn, migrations=v2_duck)
    assert applied_d == [DUCKDB_SCHEMA_VERSION + 1]
    assert get_duckdb_schema_status(duck_db).current_version == DUCKDB_SCHEMA_VERSION + 1
