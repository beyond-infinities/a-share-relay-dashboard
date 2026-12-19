"""Shared market navigation and summary, independent of DuckDB and charts."""
from contextlib import closing
from pathlib import Path
import sqlite3

from src.analytics import prepare_prev_lianban_display
from src.experience_readonly import _summary, load_day_data_readonly
from src.review_report import _valid_date


def navigation(path: Path, selected: str) -> dict[str, str]:
    """Only navigate stored dates. Gaps do not imply non-trading days."""
    dates = []
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_summary'").fetchone():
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


def read_snapshot(path: Path, requested: str) -> tuple[dict, dict | None]:
    if requested and not _valid_date(requested):
        raise ValueError("invalid date")
    nav = navigation(path, requested)
    day = requested or nav["latest"]
    data = load_day_data_readonly(day, path) if day else None
    ready = bool(data and data["summary"].get("trade_date") == day)
    context = {"kind": "market_context_readonly", "schema_version": 1, "trade_date": day,
               "read_only": True, "status": "ready" if ready else "missing", "navigation": nav,
               "home": {}, "pool_issues": []}
    if ready:
        display = prepare_prev_lianban_display(data["summary"], data["prev_zt_pool"])
        context["home"] = _summary(display)
        context["pool_issues"] = pool_issues(data, display["prev_lb_sample_count"])
    return context, data
