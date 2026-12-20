"""Yesterday's cohorts, fixed before observing today's price feedback."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
from math import isfinite
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

import duckdb
import numpy as np

from src.common.price_limits import limit_prices
from src.history_store import get_history_connection
from src.relay_market_sample import _calendar_day, _previous_candidate


class Bar(NamedTuple):
    tradestatus: int
    is_st: int
    is_zt: int
    is_dt: int
    lianban_count: int
    preclose: float
    open: float
    high: float
    low: float
    close: float
    amount: float

    def usable(self):
        return (self.tradestatus == 1 and all(x is not None and isfinite(x) and x > 0
                for x in (self.preclose, self.open, self.high, self.low, self.close, self.amount))
                and self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high)


def _group(pool, today, *, first=False, known=True):
    matched = []
    suspended = 0
    for code, reference in pool.items():
        bar = today.get(code)
        if bar and bar.tradestatus == 0:
            suspended += 1
        elif (bar and bar.usable() and reference.usable() and bar.preclose == reference.close
              and bar.is_dt in (0, 1) and bar.is_zt in (0, 1) and bar.is_dt + bar.is_zt <= 1
              and (not first or bar.is_st == 0)):
            matched.append((bar, reference.high if first else reference.close))
    size = len(matched)
    result = dict(total=len(pool) if known else None, comparable=size, suspended=suspended,
                  missing=len(pool) - size - suspended, opening=None, tail=None, gap=None, intraday=None, locked_down=None,
                  closing=None, revisited=None, recovered=None, limit_down=None, failed=None)
    if size:
        def pct(values, q=0.5):
            return round(float(np.quantile(values, q)) * 100, 2)

        def rate(count):
            return round(100 * count / size, 2)

        openings = [b.open / anchor - 1 for b, anchor in matched]
        result.update(opening=pct(openings), tail=pct(openings, .10),
                      gap=pct([b.open / b.preclose - 1 for b, _ in matched]),
                      locked_down=sum(b.high == b.low and b.is_dt == 1 for b, _ in matched),
                      intraday=pct([b.close / b.open - 1 for b, _ in matched]),
                      closing=pct([b.close / anchor - 1 for b, anchor in matched]),
                      revisited=rate(sum(b.high >= anchor for b, anchor in matched)),
                      recovered=rate(sum(b.close >= anchor for b, anchor in matched)))
        if not first:
            result.update(limit_down=rate(sum(b.is_dt for b, _ in matched)),
                          failed=sum(b.is_zt == 0 for b, _ in matched))
    return result


def _snapshot_dates(db_path, day):
    if not db_path or not Path(db_path).is_file():
        return []
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT trade_date FROM daily_summary WHERE trade_date < ? ORDER BY trade_date DESC",
            (day,),
        ) if _previous_candidate(row[0])]


def _read_window(conn, day, dates):
    fields = {}
    for table, col in conn.execute("""
        SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='main'
        AND table_name IN ('daily_bars','hist_market_daily','index_daily_bars')
    """).fetchall():
        fields.setdefault(table, set()).add(col)
    def prior(date):
        hint = next((d for d in dates if d < date), None)
        return _calendar_day(conn, fields, _previous_candidate(date), date, hint)

    prev = prior(day)
    earlier = prior(prev)
    columns = ', '.join(Bar._fields)
    days = {earlier: {}, prev: {}, day: {}}
    for date, code, *values in conn.execute(
        f'SELECT trade_date, code, {columns} FROM daily_bars WHERE trade_date IN (?, ?, ?)',
        [earlier, prev, day],
    ).fetchall():
        if code and re.fullmatch('[0-9]{6}', str(code)):
            days[date][code] = Bar(*values)
    # Require evidence that the stock already traded at least five market sessions earlier.
    old = conn.execute("""
        WITH sessions AS (
            SELECT trade_date, code FROM daily_bars
            WHERE trade_date < ? AND tradestatus = 1 AND regexp_full_match(trade_date, '[0-9]{8}')
              AND isodow(try_strptime(trade_date, '%Y%m%d')) BETWEEN 1 AND 5
        )
        SELECT DISTINCT code FROM sessions WHERE trade_date <= (
            SELECT DISTINCT trade_date FROM sessions ORDER BY trade_date DESC LIMIT 1 OFFSET 4)
    """, [prev]).fetchall()
    return prev, days[earlier], days[prev], days[day], {row[0] for row in old}


def _cohorts(earlier, yesterday, old):
    attempts = {"sealed": {}, "broken": {}}
    excluded = dict(locked=0, resumed=0, unverified=0)
    candidates = [(code, b) for code, b in yesterday.items()
                  if code.startswith(("00", "60")) and b.is_st == 0 and b.usable()]
    caps, _ = limit_prices(np.array([b.preclose for _, b in candidates]), np.array(10))
    for (code, b), cap in zip(candidates, caps):
        if b.high < cap:
            continue
        prior = earlier.get(code)
        if code not in old or b.high != cap or not prior or prior.tradestatus not in (0, 1):
            excluded["unverified"] += 1
        elif prior.tradestatus == 0:
            excluded["resumed"] += 1
        elif not prior.usable() or prior.is_zt not in (0, 1):
            excluded["unverified"] += 1
        elif prior.is_zt == 1 or (b.lianban_count or 0) >= 2:
            continue
        elif b.low == b.high:
            excluded["locked"] += 1
        else:
            attempts["sealed" if b.close == cap else "broken"][code] = b
    return attempts, excluded


def load_short_feedback(trade_date: str, db_path, history_db_path) -> dict:
    """Read only the market sessions ending on the selected date. No ledger access."""
    if not isinstance(trade_date, str) or not re.fullmatch("[0-9]{8}", trade_date):
        raise ValueError("invalid feedback date")
    datetime.strptime(trade_date, "%Y%m%d")
    out = dict(kind="short_feedback", schema_version=1, read_only=True, trade_date=trade_date,
               previous_date=None, status="pending", groups={}, excluded=None)
    if not _previous_candidate(trade_date) or not history_db_path or not Path(history_db_path).is_file():
        return out
    try:
        with get_history_connection(history_db_path, read_only=True) as conn:
            conn.execute("BEGIN TRANSACTION")
            dates = _snapshot_dates(db_path, trade_date)
            prev, earlier, yesterday, today, old = _read_window(conn, trade_date, dates)
    except (duckdb.Error, sqlite3.Error, OSError, TypeError, ValueError):
        return out
    if not yesterday or not today:
        return out
    pool = {c: b for c, b in yesterday.items() if b.tradestatus == 1 and b.is_zt == 1
            and b.lianban_count is not None and b.lianban_count >= 2}
    attempts, excluded = _cohorts(earlier, yesterday, old)
    out["groups"] = {name: _group(rows, today, first=True, known=bool(earlier and old))
                     for name, rows in attempts.items()}
    out["groups"]["relay"] = _group(pool, today)
    out["previous_date"] = prev
    out["excluded"] = excluded
    if any(row["comparable"] for row in out["groups"].values()):
        out["status"] = "ready"
    return out
