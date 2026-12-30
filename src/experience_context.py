"""Shared market navigation and summary, independent of DuckDB and charts."""
from pathlib import Path
import sqlite3

from src.experience_readonly import _summary, day_from_reader, market_reader, selected_display
from src.review_report import _valid_date


def navigation(path: Path, selected: str) -> dict[str, str]:
    """Only navigate stored dates. Gaps do not imply non-trading days."""
    with market_reader(path) as db:
        return _navigation(db, selected)


def _navigation(db: sqlite3.Connection | None, selected: str) -> dict[str, str]:
    dates = []
    if db is not None and any(r["name"] == "trade_date" for r in db.execute("PRAGMA table_info(daily_summary)")):
        dates = [d for d, in db.execute("SELECT DISTINCT trade_date FROM daily_summary ORDER BY trade_date")
                 if _valid_date(d)]
    latest = dates[-1] if dates else ""
    day = selected or latest
    return {"latest": latest, "previous": next((d for d in reversed(dates) if d < day), ""),
            "next": next((d for d in dates if d > day), "")}


def pool_issues(data: dict, sample_count: int | None) -> list[str]:
    issues = []
    for key, label in (("zt", "涨停"), ("dt", "跌停"), ("zb", "炸板"), ("prev_zt", "昨涨")):
        total = data["summary"].get(key + "_count")
        rows = data.get(key + "_pool")
        if rows is None or "code" not in rows or type(total) is not int or total < 0:
            issues.append(f"{label}池条数待核")
        elif len(rows) != total:
            issues.append(f"{label}池汇总 {total} 家，明细 {len(rows)} 家")
    total = data["summary"].get("prev_lb_count")
    if sample_count is not None and total is not None and sample_count != total:
        issues.append(f"昨连汇总 {total} 家，明细 {sample_count} 家" if type(total) is int else "昨连汇总待核")
    return issues


def read_snapshot(path: Path, requested: str, *, context_only: bool = False) -> tuple[dict, dict | None]:
    """Return navigation and summary. Omit the full relay data for compact callers."""
    if requested and not _valid_date(requested):
        raise ValueError("invalid date")
    with market_reader(path) as conn:
        nav = _navigation(conn, requested)
        day = requested or nav["latest"]
        data = day_from_reader(conn, day, context_only=context_only) if day and conn is not None else None
    ready = bool(data and data["summary"].get("trade_date") == day)
    context = {"kind": "market_context_readonly", "schema_version": 1, "trade_date": day,
               "read_only": True, "status": "ready" if ready else "missing", "navigation": nav,
               "home": {}, "pool_issues": []}
    if ready:
        display = selected_display(data["summary"], data["prev_zt_pool"])
        # This request alone reuses the prepared values for relay and cycle.
        context["home"] = _summary(display)
        if not context_only:
            data["_selected_display"] = {"trade_date": day, **context["home"]}
        context["pool_issues"] = pool_issues(data, display["prev_lb_sample_count"])
    return context, None if context_only else data
