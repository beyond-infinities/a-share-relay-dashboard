"""DuckDB single-connection batch readers for global stock search, preclose lookup, and K-line viewer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from src.storage import duckdb_core
from src.storage.duckdb_core import DEFAULT_HISTORY_DB_PATH


def load_stock_search_catalog(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load stock metadata catalog for global code/name fuzzy search."""
    if not Path(db_path).exists():
        return pd.DataFrame(columns=["code", "name", "industry", "board", "limit_pct"])
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT code, name, industry, board, limit_pct
            FROM stock_meta
            ORDER BY code ASC
            """
        ).df()


def load_stock_meta_one(
    code: str,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any] | None:
    """Load stock_meta record for a single 6-digit stock code."""
    if not Path(db_path).exists():
        return None
    duckdb_core.init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        row = conn.execute(
            """
            SELECT code, bs_code, name, industry, board, limit_pct
            FROM stock_meta
            WHERE code = ?
            """,
            [c],
        ).fetchone()
    if not row:
        return None
    return {
        "code": str(row[0]),
        "bs_code": str(row[1]),
        "name": str(row[2] or ""),
        "industry": str(row[3] or ""),
        "board": str(row[4] or "MAIN"),
        "limit_pct": float(row[5] or 10.0),
    }


def load_stock_dragon_waves(
    code: str,
    *,
    limit: int = 8,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load recent theme waves in which the given stock appeared as a pruned dragon candidate."""
    cols = [
        "wave_id",
        "concept_code",
        "concept_name",
        "launch_date",
        "end_date",
        "status",
        "peak_max_height",
        "sustained_3d",
        "max_dragon_score",
        "best_gain_rank",
        "appearance_days",
    ]
    if not Path(db_path).exists():
        return pd.DataFrame(columns=cols)
    duckdb_core.init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT
                w.wave_id,
                w.concept_code,
                w.concept_name,
                w.launch_date,
                w.end_date,
                w.status,
                w.peak_max_height,
                w.sustained_3d,
                MAX(d.total_dragon_score) AS max_dragon_score,
                MIN(d.gain_rank_in_theme) AS best_gain_rank,
                COUNT(*) AS appearance_days
            FROM dragon_candidates d
            JOIN theme_waves w ON d.wave_id = w.wave_id
            WHERE d.code = ?
            GROUP BY
                w.wave_id, w.concept_code, w.concept_name,
                w.launch_date, w.end_date, w.status,
                w.peak_max_height, w.sustained_3d
            ORDER BY
                CASE WHEN w.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END ASC,
                w.end_date DESC,
                MAX(d.total_dragon_score) DESC
            LIMIT ?
            """,
            [c, int(limit)],
        ).df()


def load_recent_market_trade_dates(
    limit: int = 40,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> list[str]:
    """Return recent known A-share trade dates (ascending) from index_daily_bars (fast) or daily_bars."""
    if not Path(db_path).exists():
        return []
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT trade_date
            FROM index_daily_bars
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [int(limit)],
        ).fetchall()
        if not rows:
            rows = conn.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                [int(limit)],
            ).fetchall()
    return sorted(str(r[0]) for r in rows if r and r[0])


def load_stocks_preclose_on_date(
    codes: list[str],
    trade_date: str,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, float]:
    """Batch-load `preclose` for multiple stocks on one trading date in a single DuckDB connection."""
    clean = sorted({str(c).strip().zfill(6) for c in codes if c})
    if not clean or not trade_date or not Path(db_path).exists():
        return {}
    duckdb_core.init_history_db(db_path)
    ph = ", ".join(["?"] * len(clean))
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute(
            f"""
            SELECT code, preclose
            FROM daily_bars
            WHERE trade_date = ? AND code IN ({ph}) AND preclose IS NOT NULL AND preclose > 0
            """,
            [str(trade_date), *clean],
        ).fetchall()
    return {str(r[0]).zfill(6): float(r[1]) for r in rows}


def load_stock_kline_duckdb_payload(
    code: str,
    *,
    benchmark_index: str | None = None,
    wave_limit: int = 8,
    trade_date_limit: int = 60,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any]:
    """Fetch all DuckDB data needed by the K-line viewer in ONE single read-only connection (~35ms)."""
    wave_cols = [
        "wave_id",
        "concept_code",
        "concept_name",
        "launch_date",
        "end_date",
        "status",
        "peak_max_height",
        "sustained_3d",
        "max_dragon_score",
        "best_gain_rank",
        "appearance_days",
    ]
    empty_payload: dict[str, Any] = {
        "meta": None,
        "bars": pd.DataFrame(),
        "recent_trade_dates": [],
        "concept_tags": [],
        "waves": pd.DataFrame(columns=wave_cols),
        "index_bars": pd.DataFrame(columns=["trade_date", "index_code", "close", "pct_chg"]),
    }
    if not Path(db_path).exists():
        return empty_payload

    duckdb_core.init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        meta_row = conn.execute(
            """
            SELECT code, bs_code, name, industry, board, limit_pct
            FROM stock_meta
            WHERE code = ?
            """,
            [c],
        ).fetchone()
        meta = (
            {
                "code": str(meta_row[0]),
                "bs_code": str(meta_row[1]),
                "name": str(meta_row[2] or ""),
                "industry": str(meta_row[3] or ""),
                "board": str(meta_row[4] or "MAIN"),
                "limit_pct": float(meta_row[5] or 10.0),
            }
            if meta_row
            else None
        )

        bars = conn.execute(
            """
            SELECT trade_date, code, open, high, low, close, preclose, volume, amount,
                   turnover, pct_chg, is_st, tradestatus, is_zt, is_dt, touched_zt, lianban_count
            FROM daily_bars
            WHERE code = ?
            ORDER BY trade_date ASC
            """,
            [c],
        ).df()

        td_rows = conn.execute(
            """
            SELECT DISTINCT trade_date
            FROM index_daily_bars
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [int(trade_date_limit)],
        ).fetchall()
        if not td_rows:
            td_rows = conn.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                [int(trade_date_limit)],
            ).fetchall()
        recent_dates = sorted(str(r[0]) for r in td_rows if r and r[0])

        tag_rows = conn.execute(
            """
            SELECT cm.concept_name,
                   CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                   cm.member_count
            FROM stock_concepts sc
            INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
            WHERE sc.code = ?
            ORDER BY prio ASC, cm.member_count ASC, cm.concept_name ASC
            """,
            [c],
        ).fetchall()
        concept_tags: list[str] = []
        seen_tags: set[str] = set()
        for r in tag_rows:
            nm = str(r[0])
            if nm and nm not in seen_tags:
                seen_tags.add(nm)
                concept_tags.append(nm)

        waves = conn.execute(
            """
            SELECT
                w.wave_id,
                w.concept_code,
                w.concept_name,
                w.launch_date,
                w.end_date,
                w.status,
                w.peak_max_height,
                w.sustained_3d,
                MAX(d.total_dragon_score) AS max_dragon_score,
                MIN(d.gain_rank_in_theme) AS best_gain_rank,
                COUNT(*) AS appearance_days
            FROM dragon_candidates d
            JOIN theme_waves w ON d.wave_id = w.wave_id
            WHERE d.code = ?
            GROUP BY
                w.wave_id, w.concept_code, w.concept_name,
                w.launch_date, w.end_date, w.status,
                w.peak_max_height, w.sustained_3d
            ORDER BY
                CASE WHEN w.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END ASC,
                w.end_date DESC,
                MAX(d.total_dragon_score) DESC
            LIMIT ?
            """,
            [c, int(wave_limit)],
        ).df()

        if benchmark_index:
            index_bars = conn.execute(
                """
                SELECT trade_date, index_code, close, pct_chg
                FROM index_daily_bars
                WHERE index_code = ?
                ORDER BY trade_date ASC
                """,
                [str(benchmark_index)],
            ).df()
        else:
            index_bars = empty_payload["index_bars"]

    return {
        "meta": meta,
        "bars": bars,
        "recent_trade_dates": recent_dates,
        "concept_tags": concept_tags,
        "waves": waves,
        "index_bars": index_bars,
    }
