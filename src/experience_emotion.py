"""Selected-day market breadth and the legacy 60-session emotion history."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from itertools import islice
import math
from pathlib import Path
import re
import sqlite3
from typing import Any

import duckdb
import pandas as pd

from src.analytics import prepare_prev_lianban_display
from src.market_breadth import MarketBreadth, load_market_breadth


_METRICS = (
    "emotion_score", "sh_index_close", "sh_index_pct", "zt_count", "dt_count", "lianban_count",
    "max_height", "zb_rate", "prev_lb_avg_pct", "promo_1_to_2_rate", "promo_2_to_3_rate",
)
_HISTORY_FIELDS = ("trade_date", "emotion_phase", "prev_lb_count", *_METRICS)


def _valid_date(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def _breadth(date: str, path: Path) -> dict[str, Any]:
    try:
        day = load_market_breadth(date, db_path=path)
        samples = [*day.declines, *day.zeros, *day.advances]
        if any(not isinstance(code, str) or type(value) not in (int, float) for code, value in samples):
            raise ValueError("invalid_breadth_sample")
    except (duckdb.Error, OSError, TypeError, ValueError, OverflowError):
        day = MarketBreadth(date)
        samples = []
        status = "unavailable"
    else:
        status = "ready" if day.sample_count else "empty" if day.row_count else "missing"
    rebuilt = day.rebuilt_counts
    if rebuilt and not all(isinstance(count, int) and count >= 0 for count in rebuilt):
        rebuilt = None
    return {
        "status": status, "trade_date": date, "row_count": day.row_count,
        "excluded_status_count": day.excluded_status_count, "invalid_pct_count": day.invalid_pct_count,
        "sample_count": day.sample_count, "declines": len(day.declines), "zeros": len(day.zeros),
        "advances": len(day.advances), "samples": samples,
        "rebuilt_counts": rebuilt, "summary_matches": day.summary_matches if rebuilt else None,
    }


def _history_row(conn: sqlite3.Connection, row: dict[str, Any], date: str) -> dict[str, Any]:
    # Only the selected day has a detail pool in the legacy emotion view.
    previous = None
    if row["trade_date"] == date:
        try:
            cursor = conn.execute(
                "SELECT yesterday_lianban, pct_chg, today_promoted FROM prev_zt_pool WHERE trade_date = ?",
                (date,),
            )
            previous = pd.DataFrame.from_records(cursor.fetchall(), columns=[c[0] for c in cursor.description])
        except sqlite3.Error:
            # A failed query is not a verified empty pool or a reason to trust an old count.
            row["prev_lb_sample_status"] = "pending"
            row["prev_lb_count"] = None
    display = prepare_prev_lianban_display(row, previous)
    metrics = {}
    for name in _METRICS:
        value = display.get(name)
        metrics[name] = value if isinstance(value, (int, float)) and math.isfinite(value) else None
    phase = row.get("emotion_phase")
    return {
        **metrics, "trade_date": row["trade_date"], "emotion_phase": phase if isinstance(phase, str) else "",
        "prev_lb_sample_status": display["prev_lb_sample_status"],
        "prev_lb_sample_count": display["prev_lb_sample_count"],
    }


def _history(date: str, path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {"status": "missing", "rows": []}
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            available = {column["name"] for column in conn.execute("PRAGMA table_info(daily_summary)")}
            if "trade_date" not in available:
                return {"status": "missing", "rows": []}
            fields = ", ".join(field for field in _HISTORY_FIELDS if field in available)
            cursor = conn.execute(f"SELECT {fields} FROM daily_summary ORDER BY trade_date DESC")
            valid_rows = (dict(row) for row in cursor if _valid_date(row["trade_date"]))
            recent = list(islice(valid_rows, 60))
            rows = [_history_row(conn, row, date) for row in reversed(recent)]
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        return {"status": "unavailable", "rows": []}
    return {"status": "ready" if rows else "missing", "rows": rows}


def load_emotion_readonly(
    trade_date: str, db_path: Path | str, history_db_path: Path | str,
) -> dict[str, Any]:
    """Keep the review date distinct from the latest stored sessions."""
    if not _valid_date(trade_date):
        raise ValueError("invalid_emotion_query")
    return {
        "schema_version": 1, "kind": "emotion_readonly", "read_only": True, "trade_date": trade_date,
        "breadth": _breadth(trade_date, Path(history_db_path)),
        "history": _history(trade_date, Path(db_path)),
    }
