"""Explicit recent-session recovery. Only the worker may write, after a second plan."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time

from src.common.baostock_client import baostock_session
from src.daily_coverage import DailyWindow, trading_window
from src.fetcher import get_trade_calendar
from src.history_store import get_history_connection
from src.history_sync import ConfirmedWindow, sync_baostock_history, sync_stock_meta
from src.pipeline import PipelineReport, PipelineStepResult
from src.storage.store_locks import reserved_elsewhere
from src.sync import sync_trade_dates
from src.sync_target import valid_index_close
from src.workspace_contract import WorkspaceError, require, version


def sync_clock():
    now = datetime.now(timezone(timedelta(hours=8)))
    today = now.date()
    upper = today - timedelta(days=int(now.hour < 15))
    transition = (now.replace(hour=15, minute=0, second=0, microsecond=0) if now.hour < 15 else
                  now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    return dict(today=today.strftime("%Y%m%d"), upper=upper.strftime("%Y%m%d"),
                refresh_in=int((transition - now).total_seconds()) + 1,
                earliest=(today - timedelta(days=30)).strftime("%Y%m%d"),
                daily_ready=now.hour >= 15 and today.weekday() < 5)


def validate_range(start, end):
    for day in (start, end):
        require(isinstance(day, str) and re.fullmatch("[0-9]{8}", day), "backfill_range")
        try:
            datetime.strptime(day, "%Y%m%d")
        except ValueError:
            raise WorkspaceError("backfill_range") from None
    clock = sync_clock()
    require(clock["earliest"] <= start <= end <= clock["upper"], "backfill_range")


def _snapshots(market, days):
    """An orphan pool, an annotation or an invalid summary is never a blank date."""
    with closing(sqlite3.connect(market.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        span = days[0], days[-1]
        summaries = {d: (idx, *counts) for d, idx, *counts in conn.execute(
            "SELECT trade_date,sh_index_close,zt_count,dt_count,zb_count,prev_zt_count "
            "FROM daily_summary WHERE trade_date BETWEEN ? AND ?", span)}
        occupied = set()
        details = []
        for table in ("zt_pool", "dt_pool", "zb_pool", "prev_zt_pool", "tier_promotions", "zt_daily_attributions"):
            counts = dict(conn.execute(
                f"SELECT trade_date,count(*) FROM {table} WHERE trade_date BETWEEN ? AND ? GROUP BY 1", span))
            occupied.update(counts)
            details.append(counts)
    missing = [d for d in days if d not in summaries and d not in occupied]
    protected = [d for d in days if d not in missing and (
        d not in summaries or not valid_index_close(summaries[d][0])
        or summaries[d][1:] != tuple(rows.get(d, 0) for rows in details[:4]))]
    return missing, protected


def _rollup_gaps(history, days):
    with get_history_connection(history, read_only=True) as db:
        rows = db.execute("""
            WITH actual AS (SELECT trade_date, round(fsum(coalesce(amount, 0)), 2) amount
                FROM daily_bars WHERE tradestatus=1 AND trade_date BETWEEN ? AND ? GROUP BY 1),
            industry AS (SELECT trade_date, round(fsum(total_amount), 2) amount
                FROM hist_industry_daily WHERE trade_date BETWEEN ? AND ? GROUP BY 1)
            SELECT a.trade_date FROM actual a JOIN hist_market_daily m USING(trade_date)
            JOIN industry i USING(trade_date) WHERE a.amount=m.total_amount AND a.amount=i.amount
        """, [days[0], days[-1]] * 2).fetchall()
    present = {row[0] for row in rows}
    return [d for d in days if d not in present]


def plan(market, history, start, end, direct):
    """Only calendars and the end-session directory are fetched during preview."""
    validate_range(start, end)
    require(type(direct) is bool)
    require(market.is_file() and history.is_file(), "backfill_empty", 409)
    require(not reserved_elsewhere(market) and not reserved_elsewhere(history), "busy", 409)
    try:
        sessions = [d for d in get_trade_calendar(direct) if start <= d <= end]
        require(bool(sessions), "backfill_no_sessions", 409)
        with baostock_session(timeout=15) as bs:
            days = trading_window(bs, start, end, None, sessions)
            require(days == sessions, "backfill_calendar", 409)
            meta = sync_stock_meta(end_date=days[-1], db_path=history, bs_client=bs, persist=False)
            require(not meta.empty, "backfill_unavailable", 409)
            window = DailyWindow.prepare(bs, history, meta, days)
        gaps = window.gaps(history)
        missing, protected = _snapshots(market, days)
        rollups = _rollup_gaps(history, days)
        affected = set(rollups)
        with get_history_connection(history, read_only=True) as db:
            pending = {r[0] for r in db.execute(
                "SELECT inputs FROM derived_refresh_state WHERE stage='backfill:' || inputs "
                "AND inputs IN (SELECT unnest(?))", [days]).fetchall()}
            dirty = pending.union(window.missing_days(gaps))
            if dirty:
                first = min(dirty)
                affected.update(d for d in days if d >= first)
                affected.update(r[0] for r in db.execute(
                    "SELECT DISTINCT trade_date FROM daily_bars WHERE trade_date>? AND tradestatus=1",
                    [days[-1]]).fetchall())
    except WorkspaceError:
        raise
    except Exception:
        raise WorkspaceError("backfill_unavailable", 409) from None
    counts = dict.fromkeys(days, 0)
    for spans in gaps.values():
        for first, last in spans:
            for d in days:
                if first <= d <= last:
                    counts[d] += 1
    public = dict(start=start, end=end, direct=direct, dates=days, daily=counts,
                  snapshots=missing, protected=protected, rollups=sorted(affected))
    public["revision"] = version(public, sorted(window.starts.items()), sorted(gaps.items()), sorted(pending))
    return public, ConfirmedWindow(meta, window, gaps, public["rollups"])


def _failure(issue, message):
    return PipelineReport([PipelineStepResult("交易日历", False, message, metrics={"preflight_issue": issue})],
                          errors=[message])


def run(market, history, start, end, direct, revision, cb):
    """Called by SyncJobManager with exclusive reservations on both stores."""
    cb("交易日历", .02, "重新核对交易日和本地缺口")
    try:
        current, checked = plan(market, history, start, end, direct)
    except WorkspaceError as exc:
        return _failure(exc.code, "无法复核回补范围，请重新预览。")
    if current["revision"] != revision:
        return _failure("backfill_changed", "覆盖或日期已变化，请重新预览。")
    report = PipelineReport()
    days = current["dates"]
    if checked.holes or current["rollups"]:
        label = "2. 全市场日线与情绪"
        before = time.perf_counter()
        try:
            rep = sync_baostock_history(
                start_date=days[0], end_date=days[-1], requested_dates=days, expected_session=days[-1],
                db_path=history, market_db_path=market, confirmed=checked, repair_gaps=False,
                progress_cb=lambda n, total, _: cb(label, .05 + .70 * n / max(1, total), "回补日线"))
            missing = set(rep.missing_dates)
            if not rep.errors:
                missing.update(_rollup_gaps(history, checked.rollups))
            metrics = dict(history_mode="recent_n_days", missing_dates=sorted(missing),
                           bars_written=rep.bars_written, rebuilt_days=rep.rebuilt_days,
                           stopped_early=rep.stopped_early)
            ok = not rep.errors and not missing
        except Exception:
            ok, metrics = False, dict(history_mode="recent_n_days")
        report.steps.append(PipelineStepResult(label, ok, "日线与情绪核对", metrics=metrics,
                                               elapsed_sec=round(time.perf_counter() - before, 2)))
        if not ok:
            report.errors.append("日线或汇总未完成，暂停补录盘后行情。")
            return report
    pending = current["snapshots"]
    if pending or current["protected"]:
        label = "1. 盘后行情"
        before = time.perf_counter()
        saved, warnings = [], []
        if pending:
            try:
                result = sync_trade_dates(
                    pending, db_path=market, history_db_path=history, bypass_proxy=direct, refresh_trades=False,
                    missing_only=True, progress_cb=lambda n, total, d: cb(label, .76 + .23 * n / total, d))
                saved, warnings = result.synced_dates, result.warnings
            except Exception:
                warnings.append("盘后行情响应异常，已保留已完成的批次。")
        failed = sorted(set(pending).difference(saved).union(current["protected"]))
        report.steps.append(PipelineStepResult(label, not failed, "仅补缺失盘后快照", warnings,
                                               dict(synced_dates=saved, failed_dates=failed),
                                               round(time.perf_counter() - before, 2)))
        report.warnings.extend(warnings)
        if failed:
            report.errors.append("有未核实的盘后日期，已有记录未覆盖。")
    return report
