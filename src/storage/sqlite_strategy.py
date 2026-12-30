"""SQLite persistence helpers for strategy backtest runs and EOD probe signals."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Any

import pandas as pd

from src.storage import sqlite_core
from src.storage.sqlite_core import DEFAULT_DB_PATH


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
    sqlite_core.init_db(db_path)
    eq_records = (
        equity_curve[["trade_date", "equity", "cum_return_pct", "drawdown_pct"]].to_dict("records")
        if not equity_curve.empty
        else []
    )
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO strategy_runs (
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


def load_strategy_runs(limit: int = 30, db_path: Path | str = DEFAULT_DB_PATH, *, include_curve: bool = False) -> pd.DataFrame:
    """Load saved strategy backtest runs ordered newest first."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        return pd.read_sql_query(
            f"""
            SELECT run_id, strategy_name, start_date, end_date, total_return_pct,
                   win_rate, profit_factor, max_drawdown_pct, trade_count, params_json, created_at
                   {", equity_curve_json" if include_curve else ""}
            FROM strategy_runs
            ORDER BY created_at DESC, rowid DESC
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
    return len(store_probe(trade_date, strategy_name, signals_df, notified, db_path))


def probe_snapshot(conn, trade_date: str, strategy_name: str) -> tuple:
    return tuple(map(tuple, conn.execute(
        "SELECT * FROM strategy_signals WHERE trade_date=? AND strategy_name=? ORDER BY code",
        (trade_date, strategy_name),
    )))


def store_probe(trade_date: str, strategy_name: str, signals_df: pd.DataFrame,
                notified: int = 0, db_path: Path | str = DEFAULT_DB_PATH) -> tuple:
    """Read the exact saved rows inside the replacement transaction."""
    sqlite_core.init_db(db_path)
    now_str = datetime.now().isoformat(sep=" ", timespec="microseconds")
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM strategy_signals WHERE trade_date = ? AND strategy_name = ?",
            (trade_date, strategy_name),
        )
        if signals_df.empty:
            return ()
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
        return probe_snapshot(conn, trade_date, strategy_name)


def probe_is_current(trade_date: str, strategy_name: str, snapshot: tuple, *,
                     mark: bool = False, db_path: Path | str = DEFAULT_DB_PATH) -> bool:
    path = Path(db_path)
    if not path.is_file():
        return False
    uri = path.resolve().as_uri() + ("?mode=rw" if mark else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as conn, conn:
        if mark:
            conn.execute("BEGIN IMMEDIATE")
        if probe_snapshot(conn, trade_date, strategy_name) != snapshot:
            return False
        if mark:
            conn.execute("UPDATE strategy_signals SET notified=1 WHERE trade_date=? AND strategy_name=?",
                         (trade_date, strategy_name))
        return True


def load_strategy_signals(
    trade_date: str | None = None,
    limit: int = 50,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> pd.DataFrame:
    """Load saved EOD probe signals."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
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
