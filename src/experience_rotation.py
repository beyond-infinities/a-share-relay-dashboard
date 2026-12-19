"""Read the original rotation view without initializing either database."""

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3

import duckdb
import pandas as pd

from src.analytics import enrich_zt_pool
from src.experience_emotion import _valid_date
from src.experience_readonly import _records, concept_tags_for_codes
from src.history_store import get_history_connection


_FIELDS = ("code", "name", "industry", "lianban_count", "board_shape", "limit_stat", "first_seal_time",
           "last_seal_time", "bomb_count", "turnover_rate", "amount_yi", "seal_yi", "float_mv_yi", "seal_ratio_pct")


def _rotation(stocks: list[dict], dimension: str, history: list, day: str) -> dict:
    grouped = defaultdict(list)
    for stock in stocks:
        names = stock["concept_tags"] if dimension == "concept" else [stock["industry"]]
        for name in names:
            grouped[name].append(stock)
    groups = []
    for name, members in grouped.items():
        heights = [r["lianban_count"] for r in members]
        amounts = [r["seal_yi"] for r in members if r["seal_yi"] is not None]
        subtotal = round(sum(amounts), 2)
        groups.append(dict(name=name, codes=[r["code"] for r in members], count=len(members),
                           boards=sum(h >= 2 for h in heights), height=max(heights),
                           seal_yi=subtotal if len(amounts) == len(members) else None,
                           _subtotal=subtotal))
    groups.sort(key=lambda r: (-r["count"], -r["boards"], -r["height"],
                               -r["_subtotal"] if dimension == "concept" else 0, r["name"]))
    for group in groups:
        del group["_subtotal"]
    counts = defaultdict(dict)
    for date, label, value in history:
        if label and value is not None and _valid_date(date) and date <= day:
            counts[date][label] = max(counts[date].get(label, 0), int(value))
    if day not in counts and groups:
        counts[day] = {r["name"]: r["count"] for r in groups}
    dates = sorted(counts)[-10:]
    names = {name for date in dates for name, count in counts[date].items() if count > 0}
    heat = [dict(name=name, values=[counts[date].get(name, 0) for date in dates]) for name in names]
    heat.sort(key=lambda r: (-sum(r["values"]), r["name"]))
    return dict(groups=groups, dates=dates, heat=heat[:15])


def _concepts(history: Path, codes: list[str], day: str) -> tuple[dict, list]:
    tags, heat = {}, []
    try:
        if history.is_file():
            with get_history_connection(history, read_only=True) as conn:
                tags = concept_tags_for_codes(conn, codes)
                heat = conn.execute("""
                    WITH dates AS (
                        SELECT DISTINCT trade_date FROM concept_daily
                        WHERE trade_date <= ? AND regexp_full_match(trade_date,'[0-9]{8}')
                          AND try_strptime(trade_date, '%Y%m%d') IS NOT NULL
                        ORDER BY trade_date DESC LIMIT 10
                    )
                    SELECT trade_date, concept_name, zt_count FROM concept_daily
                    JOIN dates USING (trade_date)
                """, [day]).fetchall()
    except (OSError, duckdb.Error):
        pass  # Missing heat history should not hide labels or industry data.
    return tags, heat


def load_rotation_readonly(trade_date: str, db_path: Path | str, history_db_path: Path | str) -> dict:
    if not _valid_date(trade_date):
        raise ValueError("invalid_rotation_query")
    path = Path(db_path)
    empty = dict(groups=[], dates=[], heat=[])
    base = dict(kind="rotation_readonly", schema_version=1, read_only=True, trade_date=trade_date,
                status="missing", stocks=[], tagged_count=0, concept=empty, industry=empty)
    try:
        if not path.is_file():
            return base
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            pool = pd.read_sql_query("""
                SELECT code, name, COALESCE(NULLIF(industry, ''), '未分类') industry, lianban_count,
                       amount, float_mv, seal_amount, limit_stat, first_seal_time, last_seal_time,
                       bomb_count, turnover_rate
                FROM zt_pool WHERE trade_date = ? AND trade_date IN (SELECT trade_date FROM daily_summary)
                ORDER BY lianban_count DESC, first_seal_time, code
            """, conn, params=(trade_date,))
            if pool.empty:
                return base
            industries = conn.execute("""
                SELECT trade_date, COALESCE(NULLIF(industry, ''), '未分类'), COUNT(*) FROM zt_pool
                WHERE trade_date IN (
                    SELECT trade_date FROM daily_summary WHERE trade_date <= ? AND length(trade_date)=8
                    AND EXISTS (SELECT 1 FROM zt_pool z WHERE z.trade_date = daily_summary.trade_date)
                    AND strftime('%Y%m%d',substr(trade_date,1,4)||'-'||substr(trade_date,5,2)||'-'||
                        substr(trade_date,7,2),'+0 days')=trade_date ORDER BY trade_date DESC LIMIT 10
                ) GROUP BY 1, 2
            """, (trade_date,)).fetchall()
    except (OSError, sqlite3.Error, pd.errors.DatabaseError):
        return base | {"status": "unavailable"}
    stocks = _records(enrich_zt_pool(pool), _FIELDS)
    tags, history = _concepts(Path(history_db_path), pool["code"].tolist(), trade_date)
    for stock in stocks:
        stock["concept_tags"] = tags.get(stock["code"], [])
    return base | {
        "status": "ready", "stocks": stocks, "tagged_count": sum(bool(s["concept_tags"]) for s in stocks),
        "concept": _rotation(stocks, "concept", history, trade_date),
        "industry": _rotation(stocks, "industry", industries, trade_date),
    }
