"""SQLite persistence helpers for daily EOD snapshots, limit-board pools, notes, and industry heat."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any

import pandas as pd

from src.storage import sqlite_core
from src.storage.sqlite_core import DEFAULT_DB_PATH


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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        existing_note_row = conn.execute(
            "SELECT notes FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        existing_notes = existing_note_row["notes"] if existing_note_row else ""

        zt_to_save = zt_df.copy()
        if "daily_attribution" not in zt_to_save.columns:
            zt_to_save["daily_attribution"] = ""
        else:
            zt_to_save["daily_attribution"] = zt_to_save["daily_attribution"].fillna("").astype(str)

        _replace_pool_rows(
            conn,
            "zt_pool",
            trade_date,
            zt_to_save,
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
                "daily_attribution",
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
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute(
            "UPDATE daily_summary SET notes = ? WHERE trade_date = ?",
            (notes, trade_date),
        )


def list_synced_dates(db_path: Path | str = DEFAULT_DB_PATH) -> list[str]:
    """Return synced trade dates ordered from newest to oldest."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC"
        ).fetchall()
    return [r["trade_date"] for r in rows]


def load_daily_summaries(
    limit: int = 60, db_path: Path | str = DEFAULT_DB_PATH
) -> pd.DataFrame:
    """Load recent daily summary rows ordered ascending by trade_date."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
