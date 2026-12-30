"""Date-bound daily chart for the local dashboard. Market bars only."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from src.config import get_default_history_db_path
from src.history_store import get_history_connection
from src.kline_engine import MA_WINDOWS, compute_qfq_bars_and_mas


def search_stocks(history: Path, args: dict) -> dict:
    """Current directory labels for navigation only. Never create, sync or backfill a store."""
    from src.workspace_contract import require

    require(set(args) == {"query"} and isinstance(args["query"], str))
    term = args["query"].strip()
    require(0 < len(term) <= 32 and "\0" not in term)
    if not history.is_file():
        return dict(rows=[], more=False, available=False)
    with get_history_connection(history, read_only=True) as conn:
        if not conn.execute("SELECT 1 FROM information_schema.tables WHERE table_name='stock_meta'").fetchone():
            return dict(rows=[], more=False, available=False)
        rows = conn.execute("""
            SELECT code, name FROM stock_meta
            WHERE regexp_full_match(code, '[0-9]{6}')
              AND (contains(code, ?) OR contains(lower(name), lower(?)))
            ORDER BY (code = ?) DESC, (lower(name) = lower(?)) DESC NULLS LAST, code LIMIT 21
        """, [term] * 4).fetchall()
        available = bool(rows or conn.execute("SELECT 1 FROM stock_meta LIMIT 1").fetchone())
    return dict(rows=[dict(code=code, name=name or code) for code, name in rows[:20]],
                more=len(rows) > 20, available=available)


def _market_bars(conn: duckdb.DuckDBPyConnection, code: str, date: str) -> pd.DataFrame:
    # A missing trading day must not silently turn into an ex-dividend event.
    # A known suspension, however, does not interrupt the price chain.
    calendar = ["SELECT trade_date FROM daily_bars"]
    tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
    for table in ("hist_market_daily", "index_daily_bars"):
        if table in tables:
            calendar.append(f"SELECT trade_date FROM {table}")
    return conn.execute(f"""
        WITH stock AS (
            SELECT trade_date, open, high, low, close, preclose, pct_chg, amount, turnover, tradestatus
            FROM daily_bars WHERE code = ? AND trade_date <= ?
              AND regexp_full_match(trade_date, '[0-9]{{8}}')
              AND try_strptime(trade_date, '%Y%m%d') IS NOT NULL
        ), days AS (
            SELECT DISTINCT trade_date FROM ({" UNION ALL ".join(calendar)})
            WHERE trade_date BETWEEN (SELECT min(trade_date) FROM stock)
                                 AND (SELECT max(trade_date) FROM stock)
        )
        SELECT days.trade_date, stock.* EXCLUDE (trade_date)
        FROM days LEFT JOIN stock USING (trade_date)
        WHERE regexp_full_match(days.trade_date, '[0-9]{{8}}')
          AND try_strptime(days.trade_date, '%Y%m%d') IS NOT NULL
        ORDER BY days.trade_date
    """, [code, date]).df()


def _continuous_bars(raw: pd.DataFrame) -> tuple[pd.DataFrame, bool]:
    stock = raw.loc[raw["tradestatus"].ne(0).fillna(True)].reset_index(drop=True)
    if stock.empty:
        return stock, False
    prices = stock[["open", "high", "low", "close"]]
    valid = (stock["tradestatus"].eq(1) & (np.isfinite(prices) & prices.gt(0)).all(axis=1)
             & stock["low"].le(prices[["open", "close"]].min(axis=1))
             & stock["high"].ge(prices[["open", "close"]].max(axis=1))).fillna(False)
    if not valid.any():
        return stock.iloc[:0], True
    end = valid[valid].index[-1]
    # Without a valid preclose the candle itself is usable, but cannot adjust earlier bars.
    refs = (np.isfinite(stock["preclose"]) & stock["preclose"].gt(0)).fillna(False)
    invalid = stock.index[(~valid) & (stock.index < end)]
    breaks = stock.index[(~refs) & (stock.index <= end)]
    start = max(int(invalid[-1]) + 1 if len(invalid) else 0, int(breaks[-1]) if len(breaks) else 0)
    return stock.loc[start:end].copy(), start > 0 or end != len(stock) - 1


def load_stock_chart_readonly(
    code: str, trade_date: str, history_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read one stock through the requested day. Never initialize, sync, or query an account."""
    if not re.fullmatch(r"[0-9]{6}", code) or not re.fullmatch(r"[0-9]{8}", trade_date):
        raise ValueError("invalid_chart_query")
    datetime.strptime(trade_date, "%Y%m%d")
    base = dict(schema_version=1, kind="stock_kline_readonly", read_only=True, code=code,
                trade_date=trade_date, data_date=None, status="missing", bars=[], truncated=False)
    path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    if not path.is_file():
        return base | {"reason": "history_missing"}
    try:
        with get_history_connection(path, read_only=True) as conn:
            raw = _market_bars(conn, code, trade_date)
    except (duckdb.Error, OSError):
        return base | {"reason": "history_unavailable"}
    bars, truncated = _continuous_bars(raw)
    if bars.empty:
        return base | {"reason": "no_valid_bars"}
    adjusted = compute_qfq_bars_and_mas(bars)
    adjusted["amount_yi"] = (adjusted["amount"] / 1e8).round(4)
    fields = ["trade_date", "qfq_open", "qfq_high", "qfq_low", "qfq_close",
              "pct_chg", "amount_yi", "turnover", *(f"MA{window}" for window in MA_WINDOWS)]
    data_date = adjusted.iloc[-1]["trade_date"]
    current = data_date == trade_date
    return base | {
        "status": "ready" if current else "partial",
        "reason": "" if current else "target_bar_missing",
        "data_date": data_date, "truncated": bool(truncated),
        "bars": json.loads(adjusted[fields].to_json(orient="records")),
    }
