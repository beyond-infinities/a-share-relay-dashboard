"""SQLite persistence helpers for broker trade executions and FIFO round-trip attribution."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from src.storage import sqlite_core
from src.storage.sqlite_core import DEFAULT_DB_PATH


def insert_trade_executions(
    records: list[dict[str, Any]], db_path: Path | str = DEFAULT_DB_PATH
) -> tuple[int, int]:
    """Insert normalized trade execution records, skipping duplicates by exec_hash.

    Returns (inserted_count, duplicate_count).
    """
    sqlite_core.init_db(db_path)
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
    with sqlite_core.get_connection(db_path) as conn:
        for rec in records:
            cur = conn.execute(sql, [rec.get(c) for c in cols])
            inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    duplicates = len(records) - inserted
    return inserted, duplicates


def load_trade_executions(db_path: Path | str = DEFAULT_DB_PATH) -> pd.DataFrame:
    """Load all stored trade executions ordered chronologically."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        return pd.read_sql_query(
            "SELECT * FROM trade_executions ORDER BY trade_date ASC, trade_time ASC, id ASC",
            conn,
        )


def delete_trade_execution(exec_id: int, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Delete a single execution record by its row ID."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute("DELETE FROM trade_executions WHERE id = ?", (exec_id,))


def clear_all_trades(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Delete all imported trade executions and round trips."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute("DELETE FROM trade_executions")
        conn.execute("DELETE FROM trade_round_trips")


def load_market_context_for_dates(
    dates: list[str], db_path: Path | str = DEFAULT_DB_PATH
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load daily_summary and zt_pool lookup maps for a set of trade dates."""
    sqlite_core.init_db(db_path)
    clean_dates = sorted({d for d in dates if d})
    if not clean_dates:
        return {}, {}
    placeholders = ", ".join(["?"] * len(clean_dates))
    with sqlite_core.get_connection(db_path) as conn:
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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE trade_round_trips
            SET strategy_tag = ?, mistake_tag = ?, review_note = ?
            WHERE id = ?
            """,
            (strategy_tag, mistake_tag, review_note, trip_id),
        )
