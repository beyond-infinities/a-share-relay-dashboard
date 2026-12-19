"""Read-only adapter for the market-wide anomaly scan. No schema setup or quote refresh."""

from __future__ import annotations

from contextlib import closing
from math import isfinite
from pathlib import Path
import sqlite3

import duckdb
import pandas as pd

from src.anomaly_monitor import (
    AnomalyScanResult, BENCHMARK_INDICES, _evaluate_candidates, _merge_overlay_bars, _scan_bars,
)
from src.experience_emotion import _valid_date
from src.common.stock_codes import get_benchmark_for_code
from src.experience_readonly import _json_value, concept_tags_for_codes
from src.history_store import get_history_connection


def _fingerprint(market, history):
    stamps = []
    for path in (market, Path(str(market) + "-wal"), history, Path(str(history) + ".wal")):
        try:
            stat = path.stat()
            # Opening a WAL database for reading can create a zero-byte sidecar.
            stamps.append((stat.st_size, stat.st_mtime_ns) if stat.st_size else None)
        except OSError:
            stamps.append(None)
    return stamps


def _pools(path, first, cutoff, date):
    frames, codes, calendar = [], set(), set()
    status = "missing"
    try:
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                pools = ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool")
                for table in (*pools, "daily_summary"):
                    if table in tables:
                        dates = conn.execute(f"SELECT DISTINCT trade_date FROM {table} WHERE trade_date BETWEEN ? AND ?",
                                             (first, date))
                        calendar.update(td for td, in dates if _valid_date(td))
                if "zt_pool" in tables:
                    codes = {str(r[0]).zfill(6) for r in conn.execute(
                        "SELECT code FROM zt_pool WHERE trade_date = ?", (date,))}
                    if codes:
                        status = "ready"
                if cutoff < date:
                    for table in pools:
                        if table not in tables:
                            status = "unavailable"
                            continue
                        frame = pd.read_sql_query(f"""
                            SELECT trade_date, code, name, close_price AS close, pct_chg FROM {table}
                            WHERE trade_date > ? AND trade_date <= ? AND close_price > 0
                        """, conn, params=(cutoff, date))
                        if not frame.empty:
                            frames.append(frame[frame.trade_date.map(_valid_date)])
    except (sqlite3.Error, pd.errors.DatabaseError, OSError):
        status = "unavailable"
    return codes, status, calendar, _merge_overlay_bars([f for f in frames if not f.empty])


def _coverage(conn, days, date, tables, market_days):
    first = days[0]
    idx = {code: {} for code in BENCHMARK_INDICES}
    for code, td, close in conn.execute("""
        SELECT index_code, trade_date, close FROM index_daily_bars
        WHERE trade_date BETWEEN ? AND ? AND isfinite(close) AND close > 0
    """, [first, date]).fetchall():
        if code in idx and _valid_date(td):
            idx[code][td] = close
    # Retain dates even when prices are missing in more than one source.
    sources = ["daily_bars", "index_daily_bars", "hist_market_daily", "recent_qfq_bars"]
    dates_sql = " UNION ALL ".join(f"SELECT trade_date FROM {t}" for t in sources if t in tables)
    dates = conn.execute(f"""
        SELECT DISTINCT trade_date FROM ({dates_sql}) WHERE trade_date BETWEEN ? AND ?
    """, [first, date]).fetchall()
    calendar = sorted(market_days.union(td for td, in dates if _valid_date(td)))
    window = set(calendar[-31:])
    coverage = dict(
        daily_date=days[-1], window_days=len(days[-31:]), qfq_date=None, blended_dates=[],
        missing_indices=[name for code, name in BENCHMARK_INDICES.items() if date not in idx[code]],
        incomplete_indices=[name for code, name in BENCHMARK_INDICES.items()
                            if date in idx[code] and not window.issubset(idx[code])],
        missing_daily_dates=sorted(window.difference(days)), pool_status="missing",
    )
    return idx, calendar, coverage


def _supplement(conn, days, date, calendar, overlay, min10, min30, tables):
    cache = pd.DataFrame()
    if "recent_qfq_bars" in tables:
        cache = conn.execute("""
            SELECT code, trade_date, close FROM recent_qfq_bars
            WHERE trade_date BETWEEN ? AND ? AND isfinite(close) AND close > 0
            ORDER BY code, trade_date
        """, [days[0], date]).df()
        cache = cache[cache["trade_date"].isin(calendar)]
    extra = set(cache["code"]) if not cache.empty else set()
    if not overlay.empty:
        extra.update(overlay["code"])
    bars = _scan_bars(conn, days[0], days[-1], min10, min30, sorted(extra))
    eligible = set(bars["code"])
    # Status rows beyond the last usable close still govern eligibility.
    statuses = conn.execute("""
        SELECT code, trade_date, is_st, tradestatus FROM daily_bars WHERE (tradestatus != 1 OR is_st != 0)
        AND trade_date BETWEEN ? AND ? AND code IN (SELECT unnest(?::VARCHAR[]))
    """, [days[0], date, sorted(eligible)]).fetchall()
    suspended = set()
    for code, td, st, traded in statuses:
        if not _valid_date(td):
            continue
        if st or (td == date and traded != 1):
            eligible.discard(code)
        elif traded == 0:
            suspended.add((code, td))
    bars = bars[bars.code.isin(eligible)]
    if not overlay.empty:
        overlay = overlay[overlay.code.isin(eligible)].copy()
        if suspended:
            overlay = overlay.loc[[(c, d) not in suspended for c, d in zip(overlay.code, overlay.trade_date)]]
        if not overlay.empty:
            industries = dict(zip(bars.code, bars.industry))
            overlay["industry"] = overlay.code.map(industries)
            overlay["lianban_count"] = 0
            bars = pd.concat([bars, overlay], ignore_index=True)
    qfq = {}
    if not cache.empty:
        for code, group in cache.groupby("code", sort=False):
            if code not in eligible:
                continue
            dates = set(group.trade_date)
            first, last = group.trade_date.iloc[0], group.trade_date.iloc[-1]
            if (any((code, td) in suspended for td in dates)
                    or any(first <= td <= last and td not in dates and (code, td) not in suspended for td in calendar)):
                continue
            qfq[code] = group
    return bars, qfq, suspended


def _has_daily_pair(conn, calendar, idx):
    """A flat market can have no SQL candidates. Verify comparability before reporting zero."""
    previous, latest = calendar[-2:]
    usable = {code for code, quotes in idx.items() if previous in quotes and latest in quotes}
    if not usable:
        return False
    stocks = conn.execute("""
        SELECT code FROM daily_bars
        WHERE trade_date IN (?, ?) AND is_st = 0 AND tradestatus = 1 AND isfinite(close) AND close > 0
        GROUP BY code HAVING count(DISTINCT trade_date) = 2
    """, [previous, latest]).fetchall()
    return any((rule := get_benchmark_for_code(code)) and rule[0] in usable for code, in stocks)


def _alert_rows(conn, alerts, pool):
    if alerts.empty:
        return []
    try:
        concepts = concept_tags_for_codes(conn, alerts.code.tolist())
    except duckdb.Error:
        concepts = {}
    fields = ("code", "name", "industry", "benchmark", "data_date", "limit_pct", "close", "observations",
              "dev_10d", "dev_10d_days", "dev_30d", "dev_30d_days", "triggered_10d", "triggered_30d",
              "zt_tomorrow_triggers")
    rows = []
    for row in alerts.to_dict("records"):
        code = row["code"]
        rows.append({**{field: row[field] for field in fields}, "concept_tags": concepts.get(code, []),
                     "in_pool": code in pool, "steps": [
                         {key: row[f"t{n}_{key}"] for key in ("price", "ratio", "pct", "rule")} for n in range(1, 6)
                     ]})
    return _json_value(rows)


def load_anomaly_readonly(trade_date: str, db_path: str | Path, history_db_path: str | Path,
                          min10: float = 65, min30: float = 150) -> dict:
    """Return unfiltered counts. The selected-day limit-up filter only changes the displayed list."""
    if not (_valid_date(trade_date) and isfinite(min10) and 40 <= min10 <= 100
            and isfinite(min30) and 80 <= min30 <= 200):
        raise ValueError("invalid_anomaly_query")
    market, history = Path(db_path), Path(history_db_path)
    base = dict(kind="anomaly_readonly", schema_version=1, read_only=True, trade_date=trade_date,
                min10=min10, min30=min30, status="missing", coverage=None, totals=None, rows=[])
    before = _fingerprint(market, history)
    try:
        if not history.is_file():
            return base
        with get_history_connection(history, read_only=True) as conn:
            days = [r[0] for r in conn.execute("""
                SELECT DISTINCT trade_date FROM daily_bars
                WHERE trade_date <= ? AND regexp_full_match(trade_date, '[0-9]{8}')
                  AND try_strptime(trade_date, '%Y%m%d') IS NOT NULL
                  AND tradestatus=1 AND close > 0 AND isfinite(close)
                ORDER BY trade_date DESC LIMIT 45
            """, [trade_date]).fetchall()][::-1]
            if not days:
                return base
            pool, pool_status, market_days, (overlay, blended) = _pools(market, days[0], days[-1], trade_date)
            tables = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
            idx, calendar, coverage = _coverage(conn, days, trade_date, tables, market_days)
            coverage.update(pool_status=pool_status, blended_dates=blended)
            if len(days) < 2 or not any(len(series) >= 2 for series in idx.values()):
                return base | dict(coverage=coverage)
            bars, qfq, suspended = _supplement(conn, days, trade_date, calendar, overlay, min10, min30, tables)
            coverage["qfq_date"] = max((g.trade_date.iloc[-1] for g in qfq.values()), default=None)
            scanned = conn.execute("""
                SELECT COUNT(DISTINCT code) FROM daily_bars
                WHERE trade_date = ? AND is_st = 0 AND tradestatus = 1 AND close > 0 AND isfinite(close)
            """, [days[-1]]).fetchone()[0]
            result = _evaluate_candidates(AnomalyScanResult(), bars, qfq, idx, min10, min30,
                                          calendar=calendar, suspended=suspended)
            if not result.scanned_stocks and not _has_daily_pair(conn, calendar, idx):
                return base | dict(coverage=coverage)
            rows = _alert_rows(conn, result.alerts_df, pool)
            totals = dict(scanned=scanned, near10=result.near_10d_count, near30=result.near_30d_count,
                          hit10=result.triggered_10d_count, hit30=result.triggered_30d_count,
                          next_limit=result.zt_tomorrow_trigger_count)
        coverage["changed"] = before != _fingerprint(market, history)
        return base | dict(status="ready", coverage=coverage, totals=totals, rows=rows)
    except (duckdb.Error, OSError):
        return base | {"status": "unavailable"}
