"""Exact-day checks for a dated quick sync. Never substitute a store's latest date."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
import re
import sqlite3

import duckdb

from src.common.stock_codes import BENCHMARK_INDICES
from src.daily_coverage import bulk_threshold
from src.history_store import get_history_connection


def valid_index_close(value: object) -> bool:
    return type(value) in (int, float) and isfinite(value) and value > 0


def check_target_date(value: str) -> None:
    now = datetime.now(timezone(timedelta(hours=8)))
    if not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("日期格式应为 YYYYMMDD")
    day = datetime.strptime(value, "%Y%m%d").date()
    if day > now.date() or (day == now.date() and now.hour < 15):
        raise ValueError("目标日尚未收盘")


def read_target_evidence(day: str, db_path: Path | str, history_db_path: Path | str) -> dict:
    """Report presence separately from this run's stage results. None means unverified."""
    eod = dict(date=day, snapshot=None, sh_index=None, missing_benchmarks=None, qfq_rows=None)
    history = dict(date=day, bar_count=None, bulk_threshold=None, covered=None)
    concepts = dict(date=day, daily_rows=None)
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute(
                "SELECT sh_index_close FROM daily_summary WHERE trade_date = ?", (day,)
            ).fetchone()
            eod.update(snapshot=row is not None, sh_index=bool(row and valid_index_close(row[0])))
    except (OSError, sqlite3.Error):
        pass

    try:
        if Path(history_db_path).is_file():
            with get_history_connection(history_db_path, read_only=True) as conn:
                # Same 50% universe rule as load_daily_bars_coverage_summary, without
                # truncating older targets to its recent-day window.
                bars, universe = conn.execute(
                    """SELECT count(*) FILTER (WHERE trade_date = ?),
                              greatest(count(DISTINCT code), (SELECT count(*) FROM stock_meta))
                       FROM daily_bars WHERE trade_date <= ?""", [day, day],
                ).fetchone()
                threshold = bulk_threshold(universe)
                history.update(bar_count=bars, bulk_threshold=threshold, covered=bars >= threshold)
                indices = conn.execute(
                    "SELECT index_code FROM index_daily_bars WHERE trade_date = ? AND isfinite(close) AND close > 0", [day],
                ).fetchall()
                eod["missing_benchmarks"] = sorted(set(BENCHMARK_INDICES) - {row[0] for row in indices})
                eod["qfq_rows"] = conn.execute(
                    "SELECT count(*) FROM recent_qfq_bars WHERE trade_date = ?", [day],
                ).fetchone()[0]
                concepts["daily_rows"] = conn.execute(
                    "SELECT count(*) FROM concept_daily WHERE trade_date = ?", [day],
                ).fetchone()[0]
    except (OSError, duckdb.Error):
        pass
    return dict(eod=eod, history=history, concepts=concepts)
