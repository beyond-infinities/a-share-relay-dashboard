"""DuckDB persistence helpers for stock_meta, daily_bars, checkpoints, benchmark indices, and QFQ cache."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from src.daily_coverage import bulk_threshold
from src.storage import availability, duckdb_core
from src.storage.derived_state import derived_transaction
from src.storage.duckdb_core import DEFAULT_HISTORY_DB_PATH


def upsert_stock_meta(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
                      *, roster_date: str | None = None, source: str = "directory") -> int:
    """Upsert stock metadata rows into DuckDB."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    payload = df.copy()
    if "updated_at" not in payload.columns:
        payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cols = ["code", "bs_code", "name", "industry", "board", "limit_pct", "updated_at"]
    payload = payload[cols].drop_duplicates(subset=["code"], keep="last")
    with derived_transaction(db_path) as conn:
        availability.start_tracking(conn)
        conn.register("tmp_meta", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO stock_meta (code, bs_code, name, industry, board, limit_pct, updated_at)
            SELECT t.code, t.bs_code, coalesce(nullif(t.name,''), m.name, ''),
                   coalesce(nullif(t.industry,''), m.industry, ''), t.board, t.limit_pct, t.updated_at
            FROM tmp_meta t LEFT JOIN stock_meta m ON m.code=t.code
            """
        )
        availability.record_stocks(conn, roster_date=roster_date, source=source)
        conn.unregister("tmp_meta")
    return len(payload)


def upsert_daily_bars(
    df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH, *,
    checkpoints: list[tuple[str, str, int]] | None = None,
    source: str = "daily",
    label_corrections: pd.DataFrame | None = None,
) -> int:
    """Commit a daily batch and its optional resume positions together."""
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
    with duckdb_core._initialized_writer(db_path) as conn:
        conn.register("tmp_bars", payload)
        conn.execute("BEGIN TRANSACTION")
        availability.start_tracking(conn)
        availability.record_bars(conn, source, cols[2:])
        # Closing the connection rolls back an uncommitted batch on any failure.
        conn.execute(
            f"""
            INSERT OR REPLACE INTO daily_bars ({", ".join(cols)})
            SELECT {", ".join(cols)} FROM tmp_bars
            """
        )
        if label_corrections is not None and not label_corrections.empty:
            write_bar_labels(conn, label_corrections)
        if checkpoints:
            _write_checkpoints(conn, checkpoints)
        conn.execute("COMMIT")
    return len(payload) + (len(label_corrections) if label_corrections is not None else 0)


def write_bar_labels(conn, corrections):
    """Update labels in the caller's transaction, without re-observing the cached prices."""
    conn.register("tmp_labels", corrections)
    availability.start_tracking(conn)
    availability.record_bars(conn, "relabel", ["is_zt", "is_dt", "touched_zt", "lianban_count"], labels_only=True)
    conn.execute("""
        UPDATE daily_bars AS b SET is_zt=t.is_zt, is_dt=t.is_dt,
            touched_zt=t.touched_zt, lianban_count=t.lianban_count
        FROM tmp_labels AS t WHERE b.code=t.code AND b.trade_date=t.trade_date
    """)
    conn.unregister("tmp_labels")


def update_sync_checkpoints(
    checkpoints: list[tuple[str, str, int]],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> None:
    """Persist per-stock sync checkpoints (code, last_synced_date, row_count)."""
    if not checkpoints:
        return
    duckdb_core.init_history_db(db_path)
    with duckdb_core._initialized_writer(db_path) as conn:
        _write_checkpoints(conn, checkpoints)


def _write_checkpoints(conn, checkpoints: list[tuple[str, str, int]]) -> None:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cp_df = pd.DataFrame(
        [(code, last_date, int(cnt), now_str) for code, last_date, cnt in checkpoints],
        columns=["code", "last_synced_date", "row_count", "updated_at"],
    )
    conn.register("tmp_cp", cp_df)
    conn.execute(
        """
        INSERT OR REPLACE INTO sync_checkpoint (code, last_synced_date, row_count, updated_at)
        SELECT code, last_synced_date, row_count, updated_at FROM tmp_cp
        """
    )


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
            availability.install_views(conn)
            c_ph = ", ".join(["?"] * len(clean_codes))
            bar_df = conn.execute(
                f"""
                SELECT b.*, COALESCE(m.industry, '') AS industry, COALESCE(m.name, '') AS meta_name
                FROM daily_bars b
                LEFT JOIN dated_stocks m ON b.code = m.code
                    AND b.trade_date >= m.valid_from AND b.trade_date < m.valid_to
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
    with duckdb_core._initialized_writer(db_path) as conn:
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
    with duckdb_core._initialized_writer(db_path) as conn:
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


def load_stock_meta_codes(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> list[str]:
    """Return sorted 6-digit stock codes stored in `stock_meta`."""
    if not Path(db_path).exists():
        return []
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute("SELECT code FROM stock_meta ORDER BY code ASC").fetchall()
    return [str(r[0]).zfill(6) for r in rows if r[0]]


def _is_consecutive_trading_cal_gap(prev_ymd: str, curr_ymd: str) -> bool:
    """Return True if `prev_ymd` is strictly the immediately preceding non-holiday weekday of `curr_ymd`."""
    try:
        prev_dt = datetime.strptime(prev_ymd, "%Y%m%d")
        curr_dt = datetime.strptime(curr_ymd, "%Y%m%d")
    except ValueError:
        return False
    diff = (curr_dt - prev_dt).days
    if diff <= 0:
        return False
    if curr_dt.weekday() == 0:
        return diff <= 3
    return diff == 1


def load_prev_lianban_map(
    before_date: str,
    *,
    prev_trade_date: str | None = None,
    strict_consecutive: bool = False,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, int]:
    """Return `{code: lianban_count}` for limit-up stocks on the trading day strictly before `before_date`.

    When `prev_trade_date` is provided (from an authoritative trading calendar), only reads that exact date
    so multi-day gaps never carry over stale streaks. Otherwise falls back to the latest date `< before_date`
    present in `daily_bars` (optionally guarded by `strict_consecutive=True` for non-holiday weekday adjacency).
    """
    if not Path(db_path).exists() or not before_date:
        return {}
    duckdb_core.init_history_db(db_path)
    before_ymd = str(before_date).replace("-", "")
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        if prev_trade_date:
            ref_td = str(prev_trade_date).replace("-", "")
            if ref_td >= before_ymd:
                return {}
        else:
            row = conn.execute(
                "SELECT MAX(trade_date) FROM daily_bars WHERE trade_date < ?",
                [before_ymd],
            ).fetchone()
            ref_td = str(row[0] or "") if row else ""
            if not ref_td:
                return {}
            if strict_consecutive and not _is_consecutive_trading_cal_gap(ref_td, before_ymd):
                return {}
        rows = conn.execute(
            """
            SELECT code, lianban_count
            FROM daily_bars
            WHERE trade_date = ? AND tradestatus = 1 AND is_zt = 1 AND lianban_count > 0
            """,
            [ref_td],
        ).fetchall()
    return {str(r[0]).zfill(6): int(r[1]) for r in rows if r[0] and int(r[1] or 0) > 0}


def load_daily_bars_coverage_summary(
    *,
    recent_limit: int = 60,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Single-connection DuckDB coverage summary for gap detection and readiness checks.

    Uses a single `GROUP BY trade_date` scan to derive min/max dates, bulk coverage bounds, and recent counts.
    """
    empty: dict[str, Any] = {
        "exists": False,
        "stock_meta_count": 0,
        "daily_bar_stock_count": 0,
        "bulk_threshold": 1,
        "duckdb_min_date": "",
        "duckdb_max_date": "",
        "bulk_min_date": "",
        "bulk_max_date": "",
        "day_counts": {},
        "recent_index_dates": [],
    }
    if not Path(db_path).exists():
        return empty
    duckdb_core.init_history_db(db_path)
    lim = max(10, int(recent_limit))
    cutoff = as_of or "99991231"
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
        meta_row = conn.execute("SELECT COUNT(*) FROM stock_meta").fetchone()
        bar_stock_row = conn.execute(
            "SELECT COUNT(DISTINCT code) FROM daily_bars WHERE trade_date <= ?", [cutoff]
        ).fetchone()
        all_day_rows = conn.execute(
            """
            SELECT trade_date, COUNT(*) AS cnt
            FROM daily_bars
            WHERE trade_date <= ?
            GROUP BY trade_date
            ORDER BY trade_date DESC
            """,
            [cutoff],
        ).fetchall()
        idx_rows = conn.execute(
            """
            SELECT DISTINCT trade_date
            FROM index_daily_bars
            WHERE trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [cutoff, lim],
        ).fetchall()

    meta_cnt = int(meta_row[0] or 0) if meta_row else 0
    bar_stock_cnt = int(bar_stock_row[0] or 0) if bar_stock_row else 0
    universe = max(bar_stock_cnt, meta_cnt)
    threshold = bulk_threshold(universe)

    clean_days = [(str(r[0]), int(r[1] or 0)) for r in all_day_rows if r[0]]
    duckdb_max = clean_days[0][0] if clean_days else ""
    duckdb_min = clean_days[-1][0] if clean_days else ""
    bulk_dates = [td for td, cnt in clean_days if cnt >= threshold]
    bulk_max = bulk_dates[0] if bulk_dates else ""
    bulk_min = bulk_dates[-1] if bulk_dates else ""
    recent_day_counts = {td: cnt for td, cnt in clean_days[:lim]}

    return {
        "exists": True,
        "stock_meta_count": meta_cnt,
        "daily_bar_stock_count": bar_stock_cnt,
        "bulk_threshold": threshold,
        "duckdb_min_date": duckdb_min,
        "duckdb_max_date": duckdb_max,
        "bulk_min_date": bulk_min,
        "bulk_max_date": bulk_max,
        "day_counts": recent_day_counts,
        "recent_index_dates": sorted(str(r[0]) for r in idx_rows if r[0]),
    }
