"""Read-only, market-day matched comparison of yesterday's consecutive limit-ups."""

from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path
from statistics import mean
from typing import NamedTuple

import duckdb

from src.history_store import get_history_connection


class _Bar(NamedTuple):
    tradestatus: float | None
    is_zt: float | None
    lianban_count: float | None
    close: float | None
    preclose: float | None
    pct_chg: float | None


def _previous_candidate(trade_date: str) -> str | None:
    # A weekday is only a candidate. Crossing a gap needs market calendar evidence.
    try:
        day = datetime.strptime(trade_date, "%Y%m%d")
        if len(trade_date) != 8 or day.weekday() >= 5:
            return None
        previous = day - timedelta(days=3 if day.weekday() == 0 else 1)
    except (ValueError, TypeError, OverflowError):
        return None
    return previous.strftime("%Y%m%d")


def _calendar_day(conn, columns, candidate, selected, hint):
    """Bridge a weekday closure only with the local benchmark calendar and no conflicting day."""
    if hint == candidate or not {"index_code", "trade_date", "close"} <= columns.get("index_daily_bars", set()):
        return candidate
    prior = conn.execute("""
        SELECT max(p.trade_date) FROM index_daily_bars p JOIN index_daily_bars t USING (index_code)
        WHERE t.trade_date = ? AND p.trade_date <= ? AND isfinite(t.close) AND t.close > 0
          AND isfinite(p.close) AND p.close > 0 AND regexp_full_match(p.trade_date, '[0-9]{8}')
          AND isodow(try_strptime(p.trade_date, '%Y%m%d')) BETWEEN 1 AND 5
    """, [selected, candidate]).fetchone()[0]
    if not prior or prior == candidate or (hint and prior < hint):
        return candidate
    for table in ("daily_bars", "hist_market_daily", "index_daily_bars"):
        if "trade_date" in columns.get(table, set()) and conn.execute(
            f"SELECT 1 FROM {table} WHERE trade_date > ? AND trade_date < ? LIMIT 1", [prior, selected],
        ).fetchone():
            return candidate
    return prior


def _read_pair(
    path: Path | str, previous: str, selected: str, hint: str | None,
) -> tuple[str, bool, dict[str, _Bar], dict[str, _Bar]]:
    if not path or not Path(path).is_file():
        return previous, False, {}, {}
    with get_history_connection(path, read_only=True) as conn:
        conn.execute("BEGIN TRANSACTION")
        columns: dict[str, set[str]] = {}
        for table, field in conn.execute("""
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'main'
              AND table_name IN ('daily_bars', 'index_daily_bars', 'hist_market_daily')
        """).fetchall():
            columns.setdefault(table, set()).add(field)

        previous = _calendar_day(conn, columns, previous, selected, hint)
        before, today = {}, {}
        fields = columns.get("daily_bars", set())
        if {"trade_date", "code"} <= fields:
            projection = ", ".join(
                f"TRY_CAST({name} AS DOUBLE)" if name in fields else "NULL"
                for name in _Bar._fields
            )
            for day, code, *values in conn.execute(
                f"SELECT trade_date, code, {projection} FROM daily_bars WHERE trade_date IN (?, ?)",
                [previous, selected],
            ).fetchall():
                if code:
                    rows = before if day == previous else today
                    rows[code] = _Bar(*values)

        # An index or rebuilt row can establish a date, never stock membership.
        confirmed = bool(before) or any(
            "trade_date" in columns.get(table, set())
            and conn.execute(f"SELECT 1 FROM {table} WHERE trade_date = ? LIMIT 1", [previous]).fetchone()
            for table in ("index_daily_bars", "hist_market_daily", "daily_bars")
        )
        return previous, confirmed, before, today


def _resumed(before: dict[str, _Bar], today: dict[str, _Bar]) -> int | None:
    # This count uses the whole observable market, independent of the board pool.
    paired = {
        code for code in before.keys() & today.keys()
        if before[code].tradestatus in (0, 1) and today[code].tradestatus in (0, 1)
    }
    resumed = sum(before[c].tradestatus == 0 and today[c].tradestatus == 1 for c in paired)
    if resumed:
        return resumed
    if not paired or any(bar.tradestatus == 0 and c not in paired for c, bar in before.items()):
        return None
    if any(bar.tradestatus == 1 and c not in paired for c, bar in today.items()):
        return None
    return 0


def _observed_pool(before: dict[str, _Bar]) -> set[str] | None:
    codes = set()
    unknown = False
    for code, bar in before.items():
        if bar.tradestatus == 0 or (bar.tradestatus == 1 and bar.is_zt == 0):
            continue
        if (bar.tradestatus != 1 or bar.is_zt != 1 or bar.lianban_count is None
                or not isfinite(bar.lianban_count) or not bar.lianban_count.is_integer()
                or bar.lianban_count < 1):
            unknown = True
        elif bar.lianban_count >= 2:
            codes.add(code)
    if not before or (unknown and not codes):
        return None
    return codes


def load_market_sample(
    trade_date: str,
    history_db_path: Path | str,
    previous_hint: str | None = None,
    previous_codes: list[str] | None = None,
) -> dict:
    """Use a verified prior snapshot pool or the observable pool from that day's bars.

    An empty list is evidence for a zero pool. None allows a daily-bar fallback.
    All three percentages require the same nonempty set of comparable rows.
    """
    result = {
        "previous_date": None, "source": "unknown", "status": "pending",
        "raw_count": None, "comparable": None, "suspended": None, "missing": None,
        "resumed": None, "avg_pct": None, "win_rate": None, "promo_rate": None,
    }
    previous = _previous_candidate(trade_date)
    if previous is None:
        return result
    try:
        previous, confirmed, before, today = _read_pair(history_db_path, previous, trade_date, previous_hint)
    except (duckdb.Error, OSError):
        confirmed, before, today = False, {}, {}
    if previous != previous_hint and not confirmed:
        return result
    result.update(previous_date=previous, resumed=_resumed(before, today))
    if previous == previous_hint and previous_codes is not None:
        pool = set(previous_codes)
        result["source"] = "snapshot"
    else:
        pool = _observed_pool(before)
        if pool is None:
            return result
        result["source"] = "daily_bars"

    suspended = promoted = 0
    changes = []
    for code in pool:
        bar = today.get(code)
        if bar is None:
            continue
        if bar.tradestatus == 0:
            suspended += 1
            continue
        if code in before and before[code].tradestatus == 0:
            continue  # a resumption conflicts with yesterday's snapshot membership
        if (bar.tradestatus == 1 and bar.is_zt in (0, 1)
                and bar.close is not None and isfinite(bar.close) and bar.close > 0
                and bar.preclose is not None and isfinite(bar.preclose) and bar.preclose > 0
                and bar.pct_chg is not None and isfinite(bar.pct_chg)):
            changes.append(bar.pct_chg)
            promoted += int(bar.is_zt)

    n = len(changes)
    missing = len(pool) - suspended - n
    result.update(raw_count=len(pool), comparable=n, suspended=suspended, missing=missing)
    if n:
        result.update(
            status="ready", avg_pct=round(mean(changes), 2),
            win_rate=round(100 * sum(pct > 0 for pct in changes) / n, 1),
            promo_rate=round(100 * promoted / n, 1),
        )
    elif not missing:
        result["status"] = "empty"
    return result
