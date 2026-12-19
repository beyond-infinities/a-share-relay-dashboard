"""Narrow market-only adapter for the optional topic comparison."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3

from src.review_report import _valid_date
from src.topic_study import analyze, closed_snapshot, exposures


def _outcomes(db, target):
    summary = db.execute("SELECT prev_zt_count, zt_count, synced_at FROM daily_summary WHERE trade_date=?", (target,)).fetchone()
    if not summary or not closed_snapshot(summary["synced_at"], target):
        return {}
    results = db.execute(
        "SELECT code, yesterday_lianban, amount, today_promoted, today_lianban, turnover_rate "
        "FROM prev_zt_pool WHERE trade_date=?", (target,)
    ).fetchall()
    zt = db.execute("SELECT code, lianban_count FROM zt_pool WHERE trade_date=?", (target,)).fetchall()
    tiers = dict(zt)
    complete = (len(tiers) == len(zt) == summary["zt_count"]
                and all(type(n) is int and n > 0 and re.fullmatch("[0-9]{6}", code) for code, n in tiers.items()))
    indexed = {r["code"]: dict(r, pool_tier=tiers.get(r["code"], 0) if complete else None) for r in results}
    return indexed if len(indexed) == len(results) == summary["prev_zt_count"] else {}


def load_study(day: str, mode: str, target: str, path: Path) -> dict:
    if (not _valid_date(day) or mode not in ("paired", "groups")
            or (target and (not _valid_date(target) or target <= day))):
        raise ValueError
    base = dict(schema_version=1, kind="topic_study", read_only=True, trade_date=day, mode=mode,
                next="", target=target, status="missing", rows=[], groups=[], pairs=[], missing=0)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            summary = db.execute("SELECT zt_count, synced_at FROM daily_summary WHERE trade_date=?", (day,)).fetchone()
            if not summary or not closed_snapshot(summary["synced_at"], day):
                return base | {"status": "unverified"}
            pool = db.execute("SELECT code, lianban_count, float_mv FROM zt_pool WHERE trade_date=?", (day,)).fetchall()
            if (summary["zt_count"] != len(pool) or len({p["code"] for p in pool}) != len(pool)
                    or any(not re.fullmatch("[0-9]{6}", p["code"]) for p in pool)):
                return base | {"status": "unverified"}
            if not pool:
                return base
            evidence = db.execute(
                "SELECT trade_date, code, topic, source_name, source_status, source_time, evidence_time, "
                "updated_at, corrected_at, correction_history_json, user_correction "
                "FROM zt_daily_attributions WHERE trade_date=?", (day,))
            rows = exposures(day, pool, map(dict, evidence))
            candidates = db.execute("SELECT trade_date FROM daily_summary WHERE trade_date > ? ORDER BY trade_date", (day,))
            base["next"] = next((d for d, in candidates if _valid_date(d)), "")
            if target and target != base["next"]:
                return base | {"status": "changed"}
            outcomes = _outcomes(db, target) if target else {}
            return base | analyze(rows, outcomes, mode) | {"status": "ready"}
    except (sqlite3.Error, OSError, TypeError, OverflowError, AttributeError):
        return base | {"status": "unavailable"}
