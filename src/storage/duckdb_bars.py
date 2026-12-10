"""DuckDB persistence helpers for stock_meta, daily_bars, checkpoints, benchmark indices, and QFQ cache."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from src.storage import duckdb_core
from src.storage.duckdb_core import DEFAULT_HISTORY_DB_PATH


def upsert_stock_meta(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert stock metadata rows into DuckDB."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    payload = df.copy()
    if "updated_at" not in payload.columns:
        payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cols = ["code", "bs_code", "name", "industry", "board", "limit_pct", "updated_at"]
    payload = payload[cols].drop_duplicates(subset=["code"], keep="last")
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.register("tmp_meta", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO stock_meta (code, bs_code, name, industry, board, limit_pct, updated_at)
            SELECT code, bs_code, name, industry, board, limit_pct, updated_at FROM tmp_meta
            """
        )
        conn.unregister("tmp_meta")
    return len(payload)


def upsert_daily_bars(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert normalized daily OHLCV bars into DuckDB."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    cols = [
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
    ]
    payload = df.copy()
    for col in cols:
        if col not in payload.columns:
            payload[col] = 0
    payload = payload[cols].drop_duplicates(subset=["trade_date", "code"], keep="last")
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.register("tmp_bars", payload)
        conn.execute(
            f"""
            INSERT OR REPLACE INTO daily_bars ({", ".join(cols)})
            SELECT {", ".join(cols)} FROM tmp_bars
            """
        )
        conn.unregister("tmp_bars")
    return len(payload)


def update_sync_checkpoints(
    checkpoints: list[tuple[str, str, int]],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> None:
    """Persist per-stock sync checkpoints (code, last_synced_date, row_count)."""
    if not checkpoints:
        return
    duckdb_core.init_history_db(db_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cp_df = pd.DataFrame(
        [(code, last_date, int(cnt), now_str) for code, last_date, cnt in checkpoints],
        columns=["code", "last_synced_date", "row_count", "updated_at"],
    )
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.register("tmp_cp", cp_df)
        conn.execute(
            """
            INSERT OR REPLACE INTO sync_checkpoint (code, last_synced_date, row_count, updated_at)
            SELECT code, last_synced_date, row_count, updated_at FROM tmp_cp
            """
        )
        conn.unregister("tmp_cp")


def load_sync_checkpoints(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, str]:
    """Return {code: last_synced_date} map for resumable incremental sync."""
    if not Path(db_path).exists():
        return {}
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path) as conn:
        rows = conn.execute("SELECT code, last_synced_date FROM sync_checkpoint").fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def get_history_stats(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, Any]:
    """Return high-level coverage stats for the local DuckDB history store."""
    path = Path(db_path)
    if not path.exists():
        return {
            "exists": False,
            "stock_count": 0,
            "bar_count": 0,
            "min_date": "",
            "max_date": "",
            "rebuilt_days": 0,
        }
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path) as conn:
        bar_row = conn.execute(
            "SELECT COUNT(DISTINCT code), COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bars"
        ).fetchone()
        mkt_row = conn.execute("SELECT COUNT(*) FROM hist_market_daily").fetchone()
    return {
        "exists": True,
        "stock_count": int(bar_row[0] or 0),
        "bar_count": int(bar_row[1] or 0),
        "min_date": str(bar_row[2] or ""),
        "max_date": str(bar_row[3] or ""),
        "rebuilt_days": int(mkt_row[0] or 0),
    }


def load_stock_kline(
    code: str,
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load daily OHLCV bars for one stock ordered ascending by trade_date."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    clauses = ["code = ?"]
    params: list[Any] = [str(code).zfill(6)]
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(end_date)
    where_sql = " AND ".join(clauses)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        df = conn.execute(
            f"""
            SELECT trade_date, code, open, high, low, close, preclose, volume, amount,
                   turnover, pct_chg, is_st, tradestatus, is_zt, is_dt, touched_zt, lianban_count
            FROM daily_bars
            WHERE {where_sql}
            ORDER BY trade_date ASC
            """,
            params,
        ).df()
    return df


def load_hist_context_for_trades(
    codes: list[str],
    dates: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load reconstructed market summaries, stock daily bars, and sector heat ranks for trades."""
    if not Path(db_path).exists() or not dates:
        return {}, {}, {}
    duckdb_core.init_history_db(db_path)
    clean_dates = sorted({str(d) for d in dates if d})
    clean_codes = sorted({str(c).zfill(6) for c in codes if c})
    if not clean_dates:
        return {}, {}, {}

    d_ph = ", ".join(["?"] * len(clean_dates))
    with duckdb_core.get_history_connection(db_path) as conn:
        mkt_df = conn.execute(
            f"SELECT * FROM hist_market_daily WHERE trade_date IN ({d_ph})",
            clean_dates,
        ).df()

        if clean_codes:
            c_ph = ", ".join(["?"] * len(clean_codes))
            bar_df = conn.execute(
                f"""
                SELECT b.*, COALESCE(m.industry, '') AS industry, COALESCE(m.name, '') AS meta_name
                FROM daily_bars b
                LEFT JOIN stock_meta m ON b.code = m.code
                WHERE b.trade_date IN ({d_ph}) AND b.code IN ({c_ph})
                """,
                [*clean_dates, *clean_codes],
            ).df()
        else:
            bar_df = pd.DataFrame()

        ind_df = conn.execute(
            f"SELECT * FROM hist_industry_daily WHERE trade_date IN ({d_ph})",
            clean_dates,
        ).df()

    market_map = {str(r["trade_date"]): r.to_dict() for _, r in mkt_df.iterrows()}
    bar_map = {(str(r["trade_date"]), str(r["code"])): r.to_dict() for _, r in bar_df.iterrows()}
    ind_map = {(str(r["trade_date"]), str(r["industry"])): r.to_dict() for _, r in ind_df.iterrows()}
    return market_map, bar_map, ind_map


def load_post_exit_bars(
    code: str,
    exit_date: str,
    days_after: int = 3,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load up to `days_after` trading days of bars strictly after `exit_date` for one stock."""
    if not Path(db_path).exists() or not exit_date:
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path) as conn:
        return conn.execute(
            """
            SELECT trade_date, open, high, low, close, pct_chg, is_zt, is_dt
            FROM daily_bars
            WHERE code = ? AND trade_date > ?
            ORDER BY trade_date ASC
            LIMIT ?
            """,
            [str(code).zfill(6), str(exit_date), int(days_after)],
        ).df()


def upsert_index_daily_bars(
    df: pd.DataFrame,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Upsert benchmark index daily close bars (e.g., sh000002, sz399107, sz399102, sh000688) into DuckDB."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    payload = df[["trade_date", "index_code", "close", "pct_chg"]].copy()
    payload["trade_date"] = payload["trade_date"].astype(str)
    payload["index_code"] = payload["index_code"].astype(str)
    payload["close"] = pd.to_numeric(payload["close"], errors="coerce")
    payload["pct_chg"] = pd.to_numeric(payload["pct_chg"], errors="coerce")
    payload = payload.dropna(subset=["close"]).drop_duplicates(subset=["trade_date", "index_code"], keep="last")
    if payload.empty:
        return 0
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.register("tmp_idx", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO index_daily_bars (trade_date, index_code, close, pct_chg)
            SELECT trade_date, index_code, close, pct_chg FROM tmp_idx
            """
        )
        conn.unregister("tmp_idx")
    return len(payload)


def load_index_daily_bars(
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load cached benchmark index daily closes from DuckDB."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(str(start_date))
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(str(end_date))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT trade_date, index_code, close, pct_chg
            FROM index_daily_bars
            {where}
            ORDER BY index_code ASC, trade_date ASC
            """,
            params,
        ).df()


def upsert_recent_qfq_bars(
    df: pd.DataFrame,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Upsert recent forward-adjusted (前复权) daily closes for active anomaly candidate stocks."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    payload = df[["trade_date", "code", "close"]].copy()
    payload["trade_date"] = payload["trade_date"].astype(str)
    payload["code"] = payload["code"].astype(str).str.zfill(6)
    payload["close"] = pd.to_numeric(payload["close"], errors="coerce")
    payload = payload.dropna(subset=["close"]).drop_duplicates(subset=["trade_date", "code"], keep="last")
    if payload.empty:
        return 0
    with duckdb_core.get_history_connection(db_path) as conn:
        conn.register("tmp_rqfq", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO recent_qfq_bars (trade_date, code, close)
            SELECT trade_date, code, close FROM tmp_rqfq
            """
        )
        conn.unregister("tmp_rqfq")
    return len(payload)


def load_recent_qfq_bars(
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load cached forward-adjusted (前复权) recent daily closes."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(str(start_date))
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(str(end_date))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT trade_date, code, close
            FROM recent_qfq_bars
            {where}
            ORDER BY code ASC, trade_date ASC
            """,
            params,
        ).df()
