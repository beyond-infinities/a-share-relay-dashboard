"""SQLite persistence layer for post-close A-share relay analysis."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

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
        # Versioned, idempotent additive migrations (backup already created above if upgrading legacy DB)
        run_sqlite_migrations(conn, db_path, had_existing_tables=False, create_backup=False)


def _replace_pool_rows(
    conn: sqlite3.Connection,
    table: str,
    trade_date: str,
    df: pd.DataFrame,
    columns: list[str],
) -> None:
    """Replace all rows for a single trade_date in a pool table."""
    conn.execute(f"DELETE FROM {table} WHERE trade_date = ?", (trade_date,))
    if df.empty:
        return
    records = df.copy()
    records["trade_date"] = trade_date
    ordered_cols = ["trade_date", *columns]
    for col in ordered_cols:
        if col not in records.columns:
            records[col] = None
    placeholders = ", ".join(["?"] * len(ordered_cols))
    col_sql = ", ".join(ordered_cols)
    rows = records[ordered_cols].where(pd.notna(records[ordered_cols]), None).values.tolist()
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({col_sql}) VALUES ({placeholders})",
        rows,
    )


def save_day_snapshot(
    trade_date: str,
    summary: dict[str, Any],
    zt_df: pd.DataFrame,
    prev_zt_df: pd.DataFrame,
    zb_df: pd.DataFrame,
    dt_df: pd.DataFrame,
    promotions_df: pd.DataFrame,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Persist one trading day's pools, tier promotions, and summary while preserving user notes."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        existing_note_row = conn.execute(
            "SELECT notes FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        existing_notes = existing_note_row["notes"] if existing_note_row else ""

        _replace_pool_rows(
            conn,
            "zt_pool",
            trade_date,
            zt_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "seal_amount",
                "first_seal_time",
                "last_seal_time",
                "bomb_count",
                "limit_stat",
                "lianban_count",
                "industry",
            ],
        )
        _replace_pool_rows(
            conn,
            "prev_zt_pool",
            trade_date,
            prev_zt_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "limit_up_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "speed",
                "amplitude",
                "yesterday_seal_time",
                "yesterday_lianban",
                "limit_stat",
                "industry",
                "today_promoted",
                "today_lianban",
            ],
        )
        _replace_pool_rows(
            conn,
            "zb_pool",
            trade_date,
            zb_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "limit_up_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "speed",
                "first_seal_time",
                "bomb_count",
                "limit_stat",
                "amplitude",
                "industry",
            ],
        )
        _replace_pool_rows(
            conn,
            "dt_pool",
            trade_date,
            dt_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "amount",
                "float_mv",
                "total_mv",
                "pe_dynamic",
                "turnover_rate",
                "seal_amount",
                "last_seal_time",
                "board_amount",
                "continuous_dt",
                "open_count",
                "industry",
            ],
        )
        _replace_pool_rows(
            conn,
            "tier_promotions",
            trade_date,
            promotions_df,
            [
                "from_tier",
                "tier_label",
                "from_count",
                "promoted_count",
                "promotion_rate",
                "avg_pct",
                "win_rate",
                "promoted_stocks_json",
            ],
        )

        payload = dict(summary)
        payload["trade_date"] = trade_date
        payload["notes"] = existing_notes
        payload["synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cols = list(payload.keys())
        placeholders = ", ".join(["?"] * len(cols))
        conn.execute(
            f"INSERT OR REPLACE INTO daily_summary ({', '.join(cols)}) VALUES ({placeholders})",
            [payload[c] for c in cols],
        )


def update_daily_note(trade_date: str, notes: str, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Update the user's post-close review note for a synced trading day."""
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE daily_summary SET notes = ? WHERE trade_date = ?",
            (notes, trade_date),
        )


def list_synced_dates(db_path: Path | str = DEFAULT_DB_PATH) -> list[str]:
    """Return synced trade dates ordered from newest to oldest."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC"
        ).fetchall()
    return [r["trade_date"] for r in rows]


def load_daily_summaries(
    limit: int = 60, db_path: Path | str = DEFAULT_DB_PATH
) -> pd.DataFrame:
    """Load recent daily summary rows ordered ascending by trade_date."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT * FROM (
                SELECT * FROM daily_summary ORDER BY trade_date DESC LIMIT ?
            ) sub ORDER BY trade_date ASC
            """,
            conn,
            params=(limit,),
        )
    return df


def load_day_data(
    trade_date: str, db_path: Path | str = DEFAULT_DB_PATH
) -> dict[str, Any]:
    """Load summary and all four stock pools + promotion stats for a given trade date."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        summary_row = conn.execute(
            "SELECT * FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        summary = dict(summary_row) if summary_row else {}
        zt_df = pd.read_sql_query(
            "SELECT * FROM zt_pool WHERE trade_date = ? ORDER BY lianban_count DESC, first_seal_time ASC",
            conn,
            params=(trade_date,),
        )
        prev_zt_df = pd.read_sql_query(
            "SELECT * FROM prev_zt_pool WHERE trade_date = ? ORDER BY yesterday_lianban DESC, pct_chg DESC",
            conn,
            params=(trade_date,),
        )
        zb_df = pd.read_sql_query(
            "SELECT * FROM zb_pool WHERE trade_date = ? ORDER BY pct_chg DESC",
            conn,
            params=(trade_date,),
        )
        dt_df = pd.read_sql_query(
            "SELECT * FROM dt_pool WHERE trade_date = ? ORDER BY continuous_dt DESC, seal_amount DESC",
            conn,
            params=(trade_date,),
        )
        promo_df = pd.read_sql_query(
            "SELECT * FROM tier_promotions WHERE trade_date = ? ORDER BY from_tier ASC",
            conn,
            params=(trade_date,),
        )
    if not promo_df.empty and "promoted_stocks_json" in promo_df.columns:
        promo_df["promoted_stocks"] = promo_df["promoted_stocks_json"].apply(
            lambda x: json.loads(x) if isinstance(x, str) and x else []
        )
    return {
        "summary": summary,
        "zt_pool": zt_df,
        "prev_zt_pool": prev_zt_df,
        "zb_pool": zb_df,
        "dt_pool": dt_df,
        "tier_promotions": promo_df,
    }


def load_recent_zt_industries(
    end_date: str, days: int = 10, db_path: Path | str = DEFAULT_DB_PATH
) -> pd.DataFrame:
    """Load industry limit-up counts across the last N synced days ending at end_date."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        dates_rows = conn.execute(
            "SELECT trade_date FROM daily_summary WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
            (end_date, days),
        ).fetchall()
        dates = [r["trade_date"] for r in dates_rows]
        if not dates:
            return pd.DataFrame()
        placeholders = ", ".join(["?"] * len(dates))
        df = pd.read_sql_query(
            f"""
            SELECT trade_date, COALESCE(NULLIF(industry, ''), '未分类') AS industry,
                   COUNT(*) AS zt_count,
                   SUM(CASE WHEN lianban_count >= 2 THEN 1 ELSE 0 END) AS lianban_count,
                   MAX(lianban_count) AS max_height
            FROM zt_pool
            WHERE trade_date IN ({placeholders})
            GROUP BY trade_date, industry
            ORDER BY trade_date ASC, zt_count DESC
            """,
            conn,
            params=dates,
        )
    return df


def insert_trade_executions(
    records: list[dict[str, Any]], db_path: Path | str = DEFAULT_DB_PATH
) -> tuple[int, int]:
    """Insert normalized trade execution records, skipping duplicates by exec_hash.

    Returns (inserted_count, duplicate_count).
    """
    init_db(db_path)
    if not records:
        return 0, 0

    cols = [
        "exec_hash",
        "trade_date",
        "trade_time",
        "code",
        "name",
        "side",
        "price",
        "quantity",
        "amount",
        "commission",
        "stamp_duty",
        "transfer_fee",
        "net_cash_flow",
        "source",
        "order_id",
        "notes",
        "imported_at",
    ]
    placeholders = ", ".join(["?"] * len(cols))
    sql = f"INSERT OR IGNORE INTO trade_executions ({', '.join(cols)}) VALUES ({placeholders})"

    inserted = 0
    with get_connection(db_path) as conn:
        for rec in records:
            cur = conn.execute(sql, [rec.get(c) for c in cols])
            inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    duplicates = len(records) - inserted
    return inserted, duplicates


def load_trade_executions(db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    """Load all stored trade executions ordered chronologically."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        return pd.read_sql_query(
            "SELECT * FROM trade_executions ORDER BY trade_date ASC, trade_time ASC, id ASC",
            conn,
        )


def delete_trade_execution(exec_id: int, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Delete a single execution record by its row ID."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM trade_executions WHERE id = ?", (exec_id,))


def clear_all_trades(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Delete all imported trade executions and round trips."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM trade_executions")
        conn.execute("DELETE FROM trade_round_trips")


def load_market_context_for_dates(
    dates: list[str], db_path: Path | str = DEFAULT_DB_PATH
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load daily_summary and zt_pool lookup maps for a set of trade dates."""
    init_db(db_path)
    clean_dates = sorted({d for d in dates if d})
    if not clean_dates:
        return {}, {}
    placeholders = ", ".join(["?"] * len(clean_dates))
    with get_connection(db_path) as conn:
        summary_rows = conn.execute(
            f"SELECT trade_date, emotion_score, emotion_phase, max_height, zt_count, zb_rate "
            f"FROM daily_summary WHERE trade_date IN ({placeholders})",
            clean_dates,
        ).fetchall()
        zt_rows = conn.execute(
            f"SELECT trade_date, code, lianban_count, first_seal_time, bomb_count, industry "
            f"FROM zt_pool WHERE trade_date IN ({placeholders})",
            clean_dates,
        ).fetchall()

    summary_map = {r["trade_date"]: dict(r) for r in summary_rows}
    zt_map = {(r["trade_date"], r["code"]): dict(r) for r in zt_rows}
    return summary_map, zt_map


def replace_round_trips(
    trips: list[dict[str, Any]], db_path: Path | str = DEFAULT_DB_PATH
) -> None:
    """Replace computed round trips while preserving user tags/notes keyed by trip_key."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        existing_rows = conn.execute(
            "SELECT trip_key, strategy_tag, mistake_tag, review_note FROM trade_round_trips"
        ).fetchall()
        preserved = {
            r["trip_key"]: (r["strategy_tag"], r["mistake_tag"], r["review_note"])
            for r in existing_rows
        }
        conn.execute("DELETE FROM trade_round_trips")
        if not trips:
            return

        cols = [
            "trip_key",
            "code",
            "name",
            "entry_date",
            "exit_date",
            "status",
            "buy_qty",
            "sell_qty",
            "avg_buy_price",
            "avg_sell_price",
            "buy_amount",
            "sell_amount",
            "total_fees",
            "net_pnl",
            "return_pct",
            "holding_days",
            "entry_emotion_score",
            "entry_emotion_phase",
            "entry_max_height",
            "entry_is_zt",
            "entry_lianban",
            "entry_tier_label",
            "entry_industry",
            "exit_emotion_phase",
            "entry_amount_ratio",
            "entry_sector_rank",
            "entry_bs_diagnosis",
            "exit_bs_diagnosis",
            "post_exit_3d_max_pct",
            "strategy_tag",
            "mistake_tag",
            "review_note",
        ]
        placeholders = ", ".join(["?"] * len(cols))
        sql = f"INSERT INTO trade_round_trips ({', '.join(cols)}) VALUES ({placeholders})"

        rows_to_insert = []
        for trip in trips:
            item = dict(trip)
            key = item["trip_key"]
            if key in preserved:
                s_tag, m_tag, r_note = preserved[key]
                item["strategy_tag"] = item.get("strategy_tag") or s_tag or ""
                item["mistake_tag"] = item.get("mistake_tag") or m_tag or ""
                item["review_note"] = item.get("review_note") or r_note or ""
            rows_to_insert.append([item.get(c) for c in cols])
        conn.executemany(sql, rows_to_insert)


def load_round_trips(db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    """Load matched trade round trips ordered newest entry first."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        return pd.read_sql_query(
            "SELECT * FROM trade_round_trips ORDER BY entry_date DESC, id DESC",
            conn,
        )


def update_round_trip_tags(
    trip_id: int,
    strategy_tag: str,
    mistake_tag: str,
    review_note: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Update subjective review tags and notes for a trade round trip."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE trade_round_trips
            SET strategy_tag = ?, mistake_tag = ?, review_note = ?
            WHERE id = ?
            """,
            (strategy_tag, mistake_tag, review_note, trip_id),
        )


def save_strategy_run(
    *,
    run_id: str,
    strategy_name: str,
    params: dict[str, Any],
    start_date: str,
    end_date: str,
    metrics: dict[str, Any],
    equity_curve: pd.DataFrame,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Persist a backtest run summary and compact equity curve into SQLite."""
    init_db(db_path)
    eq_records = (
        equity_curve[["trade_date", "equity", "cum_return_pct", "drawdown_pct"]].to_dict("records")
        if not equity_curve.empty
        else []
    )
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO strategy_runs (
                run_id, strategy_name, params_json, start_date, end_date,
                total_return_pct, win_rate, profit_factor, max_drawdown_pct,
                trade_count, equity_curve_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                strategy_name,
                json.dumps(params, ensure_ascii=False),
                start_date,
                end_date,
                float(metrics.get("total_return_pct", 0.0)),
                float(metrics.get("win_rate", 0.0)),
                float(metrics.get("profit_factor", 0.0)),
                float(metrics.get("max_drawdown_pct", 0.0)),
                int(metrics.get("trade_count", 0)),
                json.dumps(eq_records, ensure_ascii=False),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )


def load_strategy_runs(limit: int = 30, db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    """Load saved strategy backtest runs ordered newest first."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        return pd.read_sql_query(
            """
            SELECT run_id, strategy_name, start_date, end_date, total_return_pct,
                   win_rate, profit_factor, max_drawdown_pct, trade_count, params_json, created_at
            FROM strategy_runs
            ORDER BY created_at DESC
            LIMIT ?
            """,
            conn,
            params=(limit,),
        )


def save_strategy_signals(
    trade_date: str,
    strategy_name: str,
    signals_df: pd.DataFrame,
    notified: int = 0,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> int:
    """Replace EOD probe signals for (trade_date, strategy_name) in SQLite."""
    init_db(db_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM strategy_signals WHERE trade_date = ? AND strategy_name = ?",
            (trade_date, strategy_name),
        )
        if signals_df.empty:
            return 0
        rows = [
            (
                trade_date,
                strategy_name,
                str(r["code"]),
                str(r.get("name") or ""),
                "BUY",
                float(r.get("score") or 0.0),
                str(r.get("reason") or ""),
                int(notified),
                now_str,
            )
            for _, r in signals_df.iterrows()
        ]
        conn.executemany(
            """
            INSERT OR REPLACE INTO strategy_signals (
                trade_date, strategy_name, code, name, signal_type, score, reason, notified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def load_strategy_signals(
    trade_date: str | None = None,
    limit: int = 50,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> pd.DataFrame:
    """Load saved EOD probe signals."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        if trade_date:
            return pd.read_sql_query(
                "SELECT * FROM strategy_signals WHERE trade_date = ? ORDER BY score DESC LIMIT ?",
                conn,
                params=(trade_date, limit),
            )
        return pd.read_sql_query(
            "SELECT * FROM strategy_signals ORDER BY trade_date DESC, score DESC LIMIT ?",
            conn,
            params=(limit,),
        )


def record_usage_event(
    page_name: str,
    action_name: str = "page_view",
    detail: str = "",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Record a lightweight local-only UI usage event for frequency-driven optimization."""
    try:
        init_db(db_path)
        now = datetime.now()
        with get_connection(db_path) as conn:
            conn.execute(
                """
                INSERT INTO ui_usage_events (event_time, event_date, page_name, action_name, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now.strftime("%Y-%m-%d %H:%M:%S"),
                    now.strftime("%Y-%m-%d"),
                    str(page_name),
                    str(action_name),
                    str(detail)[:200],
                ),
            )
    except Exception:
        # Telemetry must never disrupt UI workflows
        pass


def load_usage_summary(
    days: int = 30,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Summarize local UI page views and key feature clicks over the last N calendar days."""
    init_db(db_path)
    cutoff = (datetime.now() - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    with get_connection(db_path) as conn:
        tot_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COUNT(DISTINCT event_date) AS active_days
            FROM ui_usage_events
            WHERE event_date >= ?
            """,
            (cutoff,),
        ).fetchone()
        by_page = pd.read_sql_query(
            """
            SELECT page_name AS 页面,
                   SUM(CASE WHEN action_name = 'page_view' THEN 1 ELSE 0 END) AS 切页次数,
                   SUM(CASE WHEN action_name != 'page_view' THEN 1 ELSE 0 END) AS 功能操作次数,
                   COUNT(DISTINCT event_date) AS 活跃天数,
                   MAX(event_time) AS 最近使用
            FROM ui_usage_events
            WHERE event_date >= ?
            GROUP BY page_name
            ORDER BY (切页次数 + 功能操作次数) DESC, 最近使用 DESC
            """,
            conn,
            params=(cutoff,),
        )
        by_action = pd.read_sql_query(
            """
            SELECT page_name AS 页面,
                   action_name AS 动作,
                   COUNT(*) AS 次数,
                   MAX(event_time) AS 最近触发
            FROM ui_usage_events
            WHERE event_date >= ? AND action_name != 'page_view'
            GROUP BY page_name, action_name
            ORDER BY 次数 DESC, 最近触发 DESC
            LIMIT 25
            """,
            conn,
            params=(cutoff,),
        )
        daily_trend = pd.read_sql_query(
            """
            SELECT event_date AS 日期, COUNT(*) AS 交互次数
            FROM ui_usage_events
            WHERE event_date >= ?
            GROUP BY event_date
            ORDER BY event_date ASC
            """,
            conn,
            params=(cutoff,),
        )
    return {
        "total_events": int(tot_row["cnt"] or 0),
        "active_days": int(tot_row["active_days"] or 0),
        "by_page": by_page,
        "by_action": by_action,
        "daily_trend": daily_trend,
    }


def clear_usage_events(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Clear all local UI usage telemetry events."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM ui_usage_events")


