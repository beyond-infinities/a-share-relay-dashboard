"""SQLite WAL connection manager and versioned table initialization for `data/market.db`."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator

from src.config import get_default_market_db_path
from src.migrations import (
    SQLITE_SCHEMA_VERSION,
    backup_sqlite_database,
    get_sqlite_current_version,
    run_sqlite_migrations,
)

DEFAULT_DB_PATH = get_default_market_db_path()


@contextmanager
def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    """Yield a WAL-enabled SQLite connection safe for background async sync + UI reads."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Create all database tables/indexes and run versioned idempotent schema migrations."""
    with get_connection(db_path) as conn:
        existing_tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        had_existing_tables = bool(existing_tables)
        cur_ver = get_sqlite_current_version(conn)

        # Take an atomic WAL-safe backup BEFORE modifying any existing legacy SQLite database
        if had_existing_tables and cur_ver < SQLITE_SCHEMA_VERSION:
            backup_sqlite_database(conn, db_path, old_version=cur_ver)

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS daily_summary (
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

            CREATE TABLE IF NOT EXISTS zt_pool (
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
                daily_attribution TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS prev_zt_pool (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                pct_chg REAL,
                close_price REAL,
                limit_up_price REAL,
                amount REAL,
                float_mv REAL,
                total_mv REAL,
                turnover_rate REAL,
                speed REAL,
                amplitude REAL,
                yesterday_seal_time TEXT,
                yesterday_lianban INTEGER NOT NULL DEFAULT 1,
                limit_stat TEXT,
                industry TEXT,
                today_promoted INTEGER NOT NULL DEFAULT 0,
                today_lianban INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS zb_pool (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                pct_chg REAL,
                close_price REAL,
                limit_up_price REAL,
                amount REAL,
                float_mv REAL,
                total_mv REAL,
                turnover_rate REAL,
                speed REAL,
                first_seal_time TEXT,
                bomb_count INTEGER NOT NULL DEFAULT 0,
                limit_stat TEXT,
                amplitude REAL,
                industry TEXT,
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS dt_pool (
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                pct_chg REAL,
                close_price REAL,
                amount REAL,
                float_mv REAL,
                total_mv REAL,
                pe_dynamic REAL,
                turnover_rate REAL,
                seal_amount REAL,
                last_seal_time TEXT,
                board_amount REAL,
                continuous_dt INTEGER NOT NULL DEFAULT 1,
                open_count INTEGER NOT NULL DEFAULT 0,
                industry TEXT,
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS tier_promotions (
                trade_date TEXT NOT NULL,
                from_tier INTEGER NOT NULL,
                tier_label TEXT NOT NULL,
                from_count INTEGER NOT NULL DEFAULT 0,
                promoted_count INTEGER NOT NULL DEFAULT 0,
                promotion_rate REAL NOT NULL DEFAULT 0.0,
                avg_pct REAL NOT NULL DEFAULT 0.0,
                win_rate REAL NOT NULL DEFAULT 0.0,
                promoted_stocks_json TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (trade_date, from_tier)
            );

            CREATE INDEX IF NOT EXISTS idx_zt_pool_date ON zt_pool(trade_date);
            CREATE INDEX IF NOT EXISTS idx_prev_zt_pool_date ON prev_zt_pool(trade_date);
            CREATE INDEX IF NOT EXISTS idx_zb_pool_date ON zb_pool(trade_date);
            CREATE INDEX IF NOT EXISTS idx_dt_pool_date ON dt_pool(trade_date);

            CREATE TABLE IF NOT EXISTS trade_executions (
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

            CREATE TABLE IF NOT EXISTS trade_round_trips (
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
                entry_amount_ratio REAL,
                entry_sector_rank INTEGER,
                entry_bs_diagnosis TEXT NOT NULL DEFAULT '',
                exit_bs_diagnosis TEXT NOT NULL DEFAULT '',
                post_exit_3d_max_pct REAL,
                strategy_tag TEXT NOT NULL DEFAULT '',
                mistake_tag TEXT NOT NULL DEFAULT '',
                review_note TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS strategy_runs (
                run_id TEXT PRIMARY KEY,
                strategy_name TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                total_return_pct REAL NOT NULL DEFAULT 0.0,
                win_rate REAL NOT NULL DEFAULT 0.0,
                profit_factor REAL,
                max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
                trade_count INTEGER NOT NULL DEFAULT 0,
                equity_curve_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS strategy_signals (
                trade_date TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                signal_type TEXT NOT NULL DEFAULT 'BUY',
                score REAL,
                reason TEXT NOT NULL DEFAULT '',
                notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                PRIMARY KEY (trade_date, strategy_name, code)
            );

            CREATE INDEX IF NOT EXISTS idx_trade_exec_date ON trade_executions(trade_date);
            CREATE INDEX IF NOT EXISTS idx_trade_exec_code ON trade_executions(code);
            CREATE INDEX IF NOT EXISTS idx_round_trips_entry ON trade_round_trips(entry_date);
            CREATE INDEX IF NOT EXISTS idx_round_trips_code ON trade_round_trips(code);

            CREATE TABLE IF NOT EXISTS ui_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_time TEXT NOT NULL,
                event_date TEXT NOT NULL,
                page_name TEXT NOT NULL,
                action_name TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_ui_usage_date ON ui_usage_events(event_date);
            CREATE INDEX IF NOT EXISTS idx_ui_usage_page ON ui_usage_events(page_name, action_name);

            CREATE TABLE IF NOT EXISTS sync_job_logs (
                job_id TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL DEFAULT 1,
                job_type TEXT NOT NULL DEFAULT 'pipeline',
                trigger_source TEXT NOT NULL DEFAULT 'ui',
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                elapsed_sec REAL NOT NULL DEFAULT 0.0,
                params_json TEXT NOT NULL DEFAULT '{}',
                steps_json TEXT NOT NULL DEFAULT '[]',
                updates_summary TEXT NOT NULL DEFAULT '',
                db_delta_json TEXT NOT NULL DEFAULT '{}',
                logs_json TEXT NOT NULL DEFAULT '[]',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                errors_json TEXT NOT NULL DEFAULT '[]',
                extra_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_sync_job_logs_started ON sync_job_logs(started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_sync_job_logs_type_status ON sync_job_logs(job_type, status);

            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT ''
            );
            """
        )
        run_sqlite_migrations(conn, db_path, had_existing_tables=False, create_backup=False)
