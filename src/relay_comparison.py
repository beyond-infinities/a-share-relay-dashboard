"""Read-only comparison of stored relay feedback and a market-day sample."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import math
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping

import pandas as pd

from src.analytics import prepare_prev_lianban_display


_METRICS = {
    "avg_pct": "prev_lb_avg_pct",
    "win_rate": "prev_lb_win_rate",
    "promo_rate": "promo_lb_rate",
}
_COUNTS = ("raw_count", "comparable", "suspended", "missing", "resumed")


def _valid_date(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def _number(value: Any) -> float | int | None:
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def _count(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 0 and number == int(number) else None


def _snapshot_codes(conn: sqlite3.Connection, day: str) -> list[str] | None:
    summary = conn.execute(
        "SELECT zt_count, lianban_count FROM daily_summary WHERE trade_date = ?", (day,)
    ).fetchone()
    rows = conn.execute(
        "SELECT code, lianban_count FROM zt_pool WHERE trade_date = ?", (day,)
    ).fetchall()
    if summary is None or _count(summary[0]) != len(rows):
        return None
    codes = set()
    relay = []
    for code, height in rows:
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or code in codes:
            return None
        codes.add(code)
        if not _count(height):
            return None
        if height >= 2:
            relay.append(code)
    return sorted(relay) if _count(summary[1]) == len(relay) else None


def _legacy_feedback(conn: sqlite3.Connection, day: str) -> dict[str, Any]:
    # Older summaries may lack one metric. Never substitute another pool's result.
    available = {row["name"] for row in conn.execute("PRAGMA table_info(daily_summary)")}
    permitted = ("trade_date", "prev_lb_count", *_METRICS.values())
    fields = ", ".join(field for field in permitted if field in available)
    summary = conn.execute(f"SELECT {fields} FROM daily_summary WHERE trade_date = ?", (day,)).fetchone()
    if summary is None:
        return dict.fromkeys(("count", *_METRICS))
    cursor = conn.execute(
        "SELECT yesterday_lianban, pct_chg, today_promoted FROM prev_zt_pool WHERE trade_date = ?",
        (day,),
    )
    previous = pd.DataFrame.from_records(cursor.fetchall(), columns=[c[0] for c in cursor.description])
    display = prepare_prev_lianban_display(dict(summary), previous)
    count = None if display["prev_lb_sample_status"] == "pending" else display["prev_lb_sample_count"]
    return {"count": count, **{k: _number(display.get(field)) for k, field in _METRICS.items()}}


def read_legacy(trade_date: str, db_path: Path | str) -> dict[str, Any]:
    """Read both days in one SQLite snapshot. Never walk past an incomplete pool."""
    if not _valid_date(trade_date):
        raise ValueError("invalid_relay_comparison_query")
    result: dict[str, Any] = {
        "previous_hint": None, "previous_codes": None, "legacy": dict.fromkeys(("count", *_METRICS)),
    }
    try:
        path = Path(db_path)
        if not path.is_file():
            return result
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            dates = conn.execute(
                "SELECT trade_date FROM daily_summary WHERE trade_date < ? ORDER BY trade_date DESC",
                (trade_date,),
            )
            day = next((row[0] for row in dates if _valid_date(row[0])), None)
            result["previous_hint"] = day
            if day is not None:
                try:
                    result["previous_codes"] = _snapshot_codes(conn, day)
                except sqlite3.Error:
                    # A missing prior pool does not invalidate the selected day's independent evidence.
                    pass
            result["legacy"] = _legacy_feedback(conn, trade_date)
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        return result
    return result


def build_comparison_payload(
    trade_date: str, legacy: Mapping[str, Any], sample: Mapping[str, Any],
) -> dict[str, Any]:
    """Expose only aggregate fields. Deltas are new minus stored, in percentage points."""
    if not _valid_date(trade_date):
        raise ValueError("invalid_relay_comparison_query")
    old: dict[str, Any] = {"count": _count(legacy.get("count"))}
    previous = sample.get("previous_date")
    source = sample.get("source")
    status = sample.get("status")
    new = {
        "previous_date": previous if _valid_date(previous) and previous < trade_date else None,
        "source": source if source in ("snapshot", "daily_bars") else "unknown",
        "status": status if status in ("ready", "empty") else "pending",
        **{field: _count(sample.get(field)) for field in _COUNTS},
    }
    ready = (
        new["status"] == "ready"
        and new["previous_date"] is not None
        and new["source"] != "unknown"
        and bool(new["comparable"])
    )
    delta = {}
    for field in _METRICS:
        before = _number(legacy.get(field)) if old["count"] else None
        after = _number(sample.get(field)) if ready else None
        old[field] = before
        new[field] = after
        difference = _number(after - before) if after is not None and before is not None else None
        delta[field] = round(difference, 2) if difference is not None else None
    return {
        "schema_version": 1, "kind": "relay_comparison", "read_only": True,
        "trade_date": trade_date, "legacy": old, "sample": new, "delta": delta,
    }
