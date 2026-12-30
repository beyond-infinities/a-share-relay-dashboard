"""Unified sync orchestration pipeline for the frontend Sync Center and Sidebar quick sync."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable

from src.anomaly_monitor import sync_anomaly_candidates_qfq, sync_benchmark_indices
from src.common.baostock_client import SourceUnavailable
from src.common.stock_codes import is_a_share_bs_code, is_a_share_equity_code as _is_equity_code, to_bs_code
from src.concept_sync import rebuild_concept_daily, sync_f10_incremental_concepts
from src.db import DEFAULT_DB_PATH, get_connection, init_db, load_trade_executions
from src.fetcher import get_recent_trade_dates
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection, init_history_db
from src.history_sync import (
    sync_baostock_history,
    sync_daily_bars_today_tx,
    sync_recent_gap_smart,
)
from src.storage.duckdb_core import BUSY_MESSAGE, is_history_busy
from src.sync import sync_latest_n_days, sync_trade_dates
from src.sync_meter import measure_stages
from src.sync_target import check_target_date, read_target_evidence
from src.theme_engine import build_theme_waves_and_dragons, sync_pruned_5m_bars
from src.trade_analytics import refresh_trade_round_trips


VALID_HISTORY_MODES: tuple[str, ...] = (
    "none",
    "smart_gap",
    "today_tx",
    "recent_n_days",
    "active_core",
    "trades_only",
    "full_market",
)

CALENDAR_UNAVAILABLE = "交易日历不可用，未执行快同步"
TARGET_NOT_IN_CALENDAR = "交易日历缺少目标日，未执行快同步"


@dataclass
class PipelineOptions:
    """Configuration for which stages to run in the unified sync pipeline."""

    # Stage 1: EOD post-close pools & index (SQLite market.db)
    sync_eod: bool = True
    eod_days: int = 1
    eod_force: bool = False

    # Stage 2: Daily OHLCV history & emotion rebuild (DuckDB history.duckdb)
    # Valid values: "none" | "smart_gap" | "today_tx" | "recent_n_days" | "active_core" | "trades_only" | "full_market"
    history_mode: str = "none"
    history_years: int = 3
    history_lookback_days: int = 30
    history_repair_gaps: bool = False
    history_max_auto_gap_days: int = 7

    # Stage 3: Eastmoney F10 incremental modern multi-label concept tagging
    sync_concepts: bool = True
    concept_lookback_days: int = 15
    concept_force: bool = False
    concept_workers: int = 6

    # Stage 4: Theme wave rebuild (default fast 30-day incremental) & optional pruned 5-minute VWAP bars
    rebuild_waves: bool = False
    wave_mode: str = "incremental"  # "incremental" | "full"
    wave_incremental_days: int = 30
    sync_5m: bool = False
    days_5m: int = 30

    # Stage 5: Trade round-trip FIFO matching & emotion/sector/K-line attribution
    refresh_trades: bool = True


def quick_sync_options() -> PipelineOptions:
    """Return a fresh sidebar preset for each submission."""
    return PipelineOptions(
        sync_eod=True, eod_days=1, eod_force=True,
        history_mode="smart_gap", history_lookback_days=30, history_max_auto_gap_days=7,
        sync_concepts=True, concept_lookback_days=15,
        rebuild_waves=False, sync_5m=False, refresh_trades=True,
    )


@dataclass
class PipelineStepResult:
    stage: str
    ok: bool
    summary: str
    warnings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    elapsed_sec: float = 0.0


@dataclass
class PipelineReport:
    steps: list[PipelineStepResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def all_ok(self) -> bool:
        return len(self.errors) == 0 and all(s.ok for s in self.steps)


def collect_recent_active_codes(
    lookback_days: int = 15,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> list[str]:
    """Gather unique A-share stock codes across DuckDB recent ZT, custom themes, market.db ZT, and user trades."""
    codes: set[str] = set()

    # 1. Recent ZT stocks + CUSTOM_* theme stocks from history.duckdb
    if Path(history_db_path).exists():
        init_history_db(history_db_path)
        with get_history_connection(history_db_path, read_only=True) as conn:
            max_td = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0]
            if max_td:
                cutoff = (
                    datetime.strptime(str(max_td), "%Y%m%d") - timedelta(days=int(lookback_days))
                ).strftime("%Y%m%d")
                zt_rows = conn.execute(
                    "SELECT DISTINCT code FROM daily_bars WHERE is_zt = 1 AND is_st = 0 AND trade_date >= ?",
                    [cutoff],
                ).fetchall()
                codes.update(str(r[0]).zfill(6) for r in zt_rows if r[0])
            custom_rows = conn.execute(
                "SELECT DISTINCT code FROM stock_concepts WHERE concept_code LIKE 'CUSTOM_%'"
            ).fetchall()
            codes.update(str(r[0]).zfill(6) for r in custom_rows if r[0])

    # 2. Recent EOD ZT stocks + trade executions from SQLite market.db
    # Ensures newly limit-up stocks at 15:35 get tagged immediately even before Baostock closes at 17:30
    if Path(db_path).exists():
        init_db(db_path)
        with get_connection(db_path) as conn:
            date_rows = conn.execute(
                "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC LIMIT ?",
                [max(1, int(lookback_days))],
            ).fetchall()
            dates = [str(r["trade_date"]) for r in date_rows]
            if dates:
                ph = ", ".join(["?"] * len(dates))
                zt_m = conn.execute(
                    f"SELECT DISTINCT code FROM zt_pool WHERE trade_date IN ({ph})",
                    dates,
                ).fetchall()
                codes.update(str(r["code"]).zfill(6) for r in zt_m if r["code"])
            tr_m = conn.execute("SELECT DISTINCT code FROM trade_executions").fetchall()
            codes.update(str(r["code"]).zfill(6) for r in tr_m if r["code"])

    return sorted(c for c in codes if _is_equity_code(c))


def run_single_day_refresh(
    day: str,
    *,
    bypass_proxy: bool,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> PipelineReport:
    """Report a committed snapshot even if the subsequent local attribution fails."""
    report = PipelineReport()
    with measure_stages() as take_traffic:
        try:
            result = sync_trade_dates([day], db_path=db_path, history_db_path=history_db_path,
                                      force=True, bypass_proxy=bypass_proxy, refresh_trades=False)
        except Exception:
            result = None
        metrics = take_traffic()
    saved = result is not None and day in result.synced_dates
    metrics.update(synced_dates=[day] if saved else [], failed_dates=[] if saved else [day])
    summary = f"已刷新 {day}" if saved else "目标日未更新"
    warnings = list(result.warnings) if result else []
    report.steps.append(PipelineStepResult("1. 盘后行情", saved, summary, warnings, metrics))
    report.warnings.extend(warnings)
    if not saved:
        report.errors.append(summary)
        return report
    stage = "刷新交割单归因"
    try:
        count = refresh_trade_round_trips(db_path=db_path, history_db_path=history_db_path)
        step = PipelineStepResult(stage, True, f"刷新 {count} 笔交易回合", metrics={"trips_refreshed": count})
    except (Exception, SystemExit):
        step = PipelineStepResult(stage, False, "归因未完成")
        report.errors.append(step.summary)
    report.steps.append(step)
    return report


def run_unified_sync_pipeline(
    options: PipelineOptions,
    *,
    bypass_proxy: bool = True,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    status_cb: Callable[[str, float, str], None] | None = None,
    target_date: str | None = None,
) -> PipelineReport:
    """Execute selected post-close sync stages sequentially with unified progress callbacks."""
    with measure_stages() as take_traffic:
        return _run_pipeline(options, bypass_proxy, db_path, history_db_path, status_cb, target_date, take_traffic)


def _closed_day_bound() -> str:
    """Freeze the Shanghai date boundary once, even across 15:00 or midnight."""
    now = datetime.now(timezone(timedelta(hours=8)))
    return (now - timedelta(days=int(now.hour < 15))).strftime("%Y%m%d")


def _later_market_data(day, db_path, history_db_path) -> bool:
    """Check both tails without migrating either store before accepting the requested date."""
    if Path(history_db_path).exists():
        with get_history_connection(history_db_path, read_only=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema='main' AND table_name='daily_bars'"
            ).fetchone()
            if exists and conn.execute("SELECT 1 FROM daily_bars WHERE trade_date > ? LIMIT 1", [day]).fetchone():
                return True
    if Path(db_path).exists():
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_summary'"
            ).fetchone()
            if exists and conn.execute("SELECT 1 FROM daily_summary WHERE trade_date > ? LIMIT 1", (day,)).fetchone():
                return True
    return False


@dataclass(frozen=True)
class _PipelinePlan:
    stages: tuple[str, ...]
    target_date: str | None
    history_bound: str | None
    calendar: tuple[str, ...] | None
    closed_dates: tuple[str, ...]


def _prepare_plan(options, bypass_proxy, db_path, history_db_path, target_date, take_traffic) -> _PipelinePlan | PipelineReport:
    """Resolve the existing calendar checks before any market writes."""
    calendar = None
    history_bound = _closed_day_bound() if options.history_mode == "recent_n_days" else None
    closed_dates = []

    started = time.perf_counter()

    def calendar_error(reason, issue=""):
        metrics = take_traffic()
        if issue:
            metrics["preflight_issue"] = issue
        steps = [PipelineStepResult("交易日历", False, reason, metrics=metrics,
                                    elapsed_sec=round(time.perf_counter() - started, 2))] if metrics else []
        return PipelineReport(steps=steps, errors=[reason])

    if target_date is not None:
        if options != quick_sync_options():
            raise ValueError("指定交易日仅适用于盘后快同步预设")
        check_target_date(target_date)
        try:
            calendar = get_recent_trade_dates(count=40, end_date=target_date, bypass_proxy=bypass_proxy)
        except Exception:
            return calendar_error(CALENDAR_UNAVAILABLE)
        if target_date not in calendar:
            return calendar_error(TARGET_NOT_IN_CALENDAR)
    elif history_bound and options.sync_eod:
        count = max(1, int(options.eod_days))
        try:
            closed_dates = get_recent_trade_dates(count=count, end_date=history_bound, bypass_proxy=bypass_proxy)
            if (len(closed_dates) != count or sorted(set(closed_dates)) != closed_dates
                    or closed_dates[-1] > history_bound):
                return calendar_error("已收盘交易日覆盖不足，未执行回溯")
            for day in closed_dates:
                if datetime.strptime(day, "%Y%m%d").strftime("%Y%m%d") != day:
                    return calendar_error("交易日期格式异常，未执行回溯")
        except Exception:
            return calendar_error("已收盘交易日历不可用，未执行回溯")
        try:
            later = _later_market_data(closed_dates[-1], db_path, history_db_path)
        except Exception as exc:
            if is_history_busy(str(exc)):
                return calendar_error(BUSY_MESSAGE, "history_busy")
            return calendar_error("无法核对本地行情日期，未执行回溯", "preflight_failed")
        if later:
            return calendar_error("本地行情晚于已核实的收盘日，已暂停回溯，请检查日期", "later_data")

    stages = (
        ("eod", options.sync_eod),
        ("history", options.history_mode != "none"),
        ("concepts", options.sync_concepts),
        ("waves_5m", options.rebuild_waves or options.sync_5m),
        ("trades", options.refresh_trades),
    )
    return _PipelinePlan(tuple(key for key, enabled in stages if enabled), target_date, history_bound,
                         tuple(calendar) if calendar is not None else None, tuple(closed_dates))


class _StageState:
    """Bind each result once to its planned stage, independent of display labels."""

    def __init__(self, plan: _PipelinePlan, report: PipelineReport):
        self.plan = plan
        self.report = report
        self.finished: dict[str, PipelineStepResult] = {}
        self.progress = 0

    def percentage(self, fraction: float) -> float:
        return (self.progress + max(0.0, min(1.0, fraction))) / max(1, len(self.plan.stages))

    def finish(self, key: str, *, advance=True) -> None:
        index = len(self.finished)
        if index >= len(self.plan.stages) or self.plan.stages[index] != key or len(self.report.steps) != index + 1:
            raise RuntimeError("pipeline step does not match its plan")
        self.finished[key] = self.report.steps[index]
        if advance:
            self.progress += 1

    def failed(self, key: str) -> bool:
        return key in self.finished and not self.finished[key].ok

    def block(self, key: str, label: str, dependency: str) -> None:
        message = "日线未完成，未执行此步骤。" if dependency == "history" else "概念同步未完成，未执行波段评分。"
        self.report.steps.append(PipelineStepResult(label, False, message, metrics={"blocked_by": dependency}))
        self.finish(key, advance=dependency != "history")


def _run_pipeline(options, bypass_proxy, db_path, history_db_path, status_cb, target_date, take_traffic):
    # A callback or a reused options object cannot enable new stages during a run.
    options = replace(options)
    plan = _prepare_plan(options, bypass_proxy, db_path, history_db_path, target_date, take_traffic)
    if isinstance(plan, PipelineReport):
        return plan
    target_date, history_bound = plan.target_date, plan.history_bound
    closed_dates = list(plan.closed_dates)
    calendar = list(plan.calendar) if plan.calendar is not None else None
    report = PipelineReport()
    state = _StageState(plan, report)
    _stage_pct = state.percentage

    def _emit(stage: str, pct: float, msg: str) -> None:
        if status_cb:
            status_cb(stage, max(0.0, min(1.0, float(pct))), msg)

    # --- Stage 1: EOD post-close pools & index ---
    requested_dates: list[str] = []
    if "eod" in plan.stages:
        stage_name = "1. 盘后涨跌停池与大盘指数"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), f"准备拉取近 {options.eod_days} 个交易日收盘数据...")
        try:
            def _eod_cb(i: int, tot: int, td: str) -> None:
                _emit(stage_name, _stage_pct(i / max(tot, 1)), f"正在拉取 {td} ({i}/{tot})...")

            eod_args = dict(
                db_path=db_path,
                history_db_path=history_db_path,
                force=bool(options.eod_force),
                bypass_proxy=bypass_proxy,
                progress_cb=_eod_cb,
                refresh_trades=False,  # Stage 5 alone owns attribution and uses both job DB paths.
            )
            if closed_dates:
                res = sync_trade_dates(dates=closed_dates, **eod_args)
            elif target_date is None:
                res = sync_latest_n_days(days=max(1, int(options.eod_days)), **eod_args)
            else:
                res = sync_trade_dates(dates=[target_date], **eod_args)
            requested_dates = [*res.synced_dates, *res.skipped_dates]
            failed_dates = list(res.skipped_dates if options.eod_force else getattr(res, "failed_dates", []))
            failed_dates.extend(day for day in closed_dates if day not in requested_dates and day not in failed_dates)
            if target_date and target_date not in res.synced_dates and target_date not in failed_dates:
                failed_dates.append(target_date)
            eod_ok = bool(requested_dates) and not failed_dates
            idx_warns: list[str] = []
            idx_rows = 0
            qfq_stocks = 0
            qfq_issues: list[str] = []
            try:
                _emit(stage_name, _stage_pct(0.85), "顺手更新 4 条严重异动监管基准指数...")
                idx_rows, idx_warns = sync_benchmark_indices(
                    days=max(90, int(options.eod_days) + 45),
                    end_date=closed_dates[-1] if closed_dates else target_date,
                    bypass_proxy=bypass_proxy,
                    db_path=history_db_path,
                )
            except Exception:
                idx_warns.append("基准指数同步异常，请核对覆盖")
            try:
                _emit(stage_name, _stage_pct(0.92), "快速补齐异动候选股前复权收盘价...")
                qfq_stocks, _ = sync_anomaly_candidates_qfq(
                    as_of_date=closed_dates[-1] if closed_dates else target_date or max(requested_dates, default=None),
                    issues=qfq_issues,
                    bypass_proxy=bypass_proxy,
                    db_path=db_path,
                    history_db_path=history_db_path,
                )
            except Exception:
                qfq_issues.append("候选前复权同步异常，请核对覆盖")

            all_w = [*res.warnings, *idx_warns, *qfq_issues]
            summary = (
                f"更新 {len(res.synced_dates)} 天（{', '.join(res.synced_dates)}）"
                if res.synced_dates
                else f"跳过 {len(res.skipped_dates)} 天（暂无新日更新）"
            )
            if not eod_ok:
                summary = f"盘后更新 {len(res.synced_dates)} 天，部分日期未取得或未保存"
                report.errors.append(summary)
            if idx_rows > 0:
                summary += f" | 基准指数 {idx_rows} 条"
            if qfq_stocks > 0:
                summary += f" | 异动前复权候选 {qfq_stocks} 股"
            step_metrics = {
                "synced_dates": list(res.synced_dates),
                "skipped_dates": list(res.skipped_dates),
                "failed_dates": failed_dates,
                **({"closed_session": closed_dates[-1]} if closed_dates else {}),
                "index_rows": int(idx_rows),
                "index_incomplete": bool(idx_warns),
                "qfq_stocks": int(qfq_stocks),
                "qfq_incomplete": bool(qfq_issues),
                "updated_tables": ["daily_summary", "zt_pool", "prev_zt_pool", "zb_pool", "dt_pool", "tier_promotions", "index_daily_bars", "recent_qfq_bars"],
            }
            report.steps.append(
                PipelineStepResult(stage_name, eod_ok, summary, all_w, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
            )
            report.warnings.extend(all_w)
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        report.steps[-1].metrics.update(take_traffic())
        state.finish("eod")

    # --- Stage 2: Daily OHLCV incremental sync / N-day lookback / full history (DuckDB) ---
    if "history" in plan.stages:
        mode = str(options.history_mode)
        t_st = time.perf_counter()

        def _hist_cb(i: int, tot: int, msg: str) -> None:
            _emit(stage_name, _stage_pct(i / max(tot, 1)), f"{msg} ({i}/{tot})")

        observed = {}

        def _history_call(fn, **kwargs):
            observed["history_mode"] = mode
            try:
                result = fn(**kwargs)
                for key in ("fetched_rows", "overlap_rows", "stopped_early"):
                    if hasattr(result, key):
                        observed[key] = getattr(result, key)
                return result
            except SourceUnavailable:
                observed["stopped_early"] = True
                raise

        if mode == "smart_gap":
            stage_name = "2. 当日全市场增量日K与智能断档补齐"
            _emit(stage_name, _stage_pct(0.02), "检测 DuckDB 日线覆盖缺口并选择最少接口策略...")
            try:
                rep = _history_call(sync_recent_gap_smart,
                    target_date=target_date,
                    recent_trade_dates=calendar,
                    max_auto_gap_days=max(1, int(options.history_max_auto_gap_days)),
                    default_backfill_days=max(5, int(options.history_lookback_days)),
                    bypass_proxy=bypass_proxy,
                    db_path=history_db_path,
                    market_db_path=db_path,
                    rebuild_emotion=True,
                    progress_cb=_hist_cb,
                )
                total_bars = int(rep.tx_bars_written) + int(rep.bs_bars_written)
                warns = [*rep.warnings, *rep.errors[:5]]
                tier_labels = {
                    "up_to_date": "目标日已覆盖",
                    "skipped_intraday": "盘中未收盘跳过（15:00 后开放写入）",
                    "tx_only": "1日增量 · 腾讯批量全市场",
                    "tx_plus_active_bs": "短期断档 · 核心活跃股快补 + 当日快照核对",
                    "tx_only_warn_backfill": "长断档 · 仅补当日快照（需一键回溯）",
                    "empty_init": "冷启动 · 当日快照（建议一键回溯近 N 天）",
                }
                tier_desc = tier_labels.get(rep.strategy_tier, rep.strategy_tier)
                if rep.strategy_tier == "up_to_date":
                    summary = f"日线底座{tier_desc}（目标 {rep.target_date or '-'}）"
                elif rep.strategy_tier == "skipped_intraday":
                    summary = "缺少收盘报价，日线未完成" if rep.errors else tier_desc
                else:
                    parts = [tier_desc]
                    if rep.tx_bars_written > 0:
                        parts.append(f"腾讯当日写入 {rep.tx_bars_written:,} 股")
                    if rep.bs_active_stocks_synced > 0 or rep.bs_bars_written > 0:
                        parts.append(f"核心活跃股补齐 {rep.bs_active_stocks_synced} 股 / {rep.bs_bars_written:,} 条")
                    if rep.rebuilt_days > 0:
                        parts.append(f"增量情绪 {rep.rebuilt_days} 天")
                    if rep.needs_manual_backfill:
                        parts.append(f"仍缺 {rep.gap_after} 天（建议一键补近 {rep.suggested_backfill_days} 天）")
                    summary = " | ".join(parts)

                updated_tables: list[str] = []
                if total_bars > 0:
                    updated_tables.extend(["daily_bars", "sync_checkpoint"])
                if rep.rebuilt_days > 0:
                    updated_tables.extend(["hist_market_daily", "hist_industry_daily"])

                clock_skip = rep.strategy_tier == "skipped_intraday" and not rep.errors
                target_missing = not clock_skip and rep.target_date in rep.missing_dates_after
                step_ok = not (rep.errors or target_missing)
                if not step_ok:
                    reason = rep.errors[0] if rep.errors else "目标日日线覆盖不足"
                    report.errors.append(f"{stage_name}失败: {reason}")

                step_metrics = {
                    "history_mode": mode,
                    "history_target_date": rep.target_date,
                    "missing_dates": [rep.target_date] if target_missing else [],
                    "strategy_tier": rep.strategy_tier,
                    "gap_before": int(rep.gap_before),
                    "gap_after": int(rep.gap_after),
                    "tx_bars_written": int(rep.tx_bars_written),
                    "bs_active_stocks_synced": int(rep.bs_active_stocks_synced),
                    "bs_bars_written": int(rep.bs_bars_written),
                    "bars_written": total_bars,
                    "rebuilt_days": int(rep.rebuilt_days),
                    "needs_manual_backfill": bool(rep.needs_manual_backfill),
                    "suggested_backfill_days": int(rep.suggested_backfill_days),
                    "updated_tables": updated_tables,
                }
                report.steps.append(
                    PipelineStepResult(
                        stage_name,
                        step_ok,
                        summary,
                        warns,
                        metrics=step_metrics,
                        elapsed_sec=round(time.perf_counter() - t_st, 2),
                    )
                )
                report.warnings.extend(warns)
            except Exception as exc:
                err = f"{stage_name}失败: {exc}"
                report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
                report.errors.append(err)

        elif mode == "today_tx":
            stage_name = "2. 当日全市场日K快照 (腾讯批量)"
            _emit(stage_name, _stage_pct(0.02), "批量拉取 qt.gtimg.cn 全市场当日收盘日K...")
            try:
                rep = sync_daily_bars_today_tx(
                    bypass_proxy=bypass_proxy,
                    db_path=history_db_path,
                    rebuild_emotion=True,
                    progress_cb=_hist_cb,
                )
                warns = list(rep.errors[:5])
                step_ok = True
                # A guarded feed skip is not proof of a completed post-close stage.
                if rep.failed or rep.skipped_reason == "intraday_quote_timestamp":
                    step_ok = False
                    reason = rep.skipped_reason or (rep.errors[0] if rep.errors else "无可核报价")
                    summary = f"当日快照未完成（{reason}），写入 {rep.bars_written:,} 条，已暂停重算"
                    report.errors.append(f"{stage_name}: {summary}")
                elif rep.skipped_reason.startswith("intraday"):
                    msg = f"当前尚未收盘（{rep.skipped_reason}），已拒绝写入未收盘日K"
                    warns.insert(0, msg)
                    summary = msg
                else:
                    summary = (
                        f"写入 {rep.bars_written:,} 股（交易 {rep.active_written:,} / 停牌 {rep.suspended_written:,}）"
                        f" | 断点推进 {rep.checkpoints_advanced:,} / 断档暂留 {rep.checkpoints_held_due_to_gap:,}"
                        + (f" | 增量情绪 {rep.rebuilt_days} 天" if rep.rebuilt_days > 0 else "")
                    )
                updated_tables = []
                if rep.bars_written > 0:
                    updated_tables.extend(["daily_bars", "sync_checkpoint"])
                if rep.meta_bootstrapped > 0:
                    updated_tables.append("stock_meta")
                if rep.rebuilt_days > 0:
                    updated_tables.extend(["hist_market_daily", "hist_industry_daily"])
                step_metrics = {
                    "history_mode": mode,
                    "bars_written": int(rep.bars_written),
                    "active_written": int(rep.active_written),
                    "suspended_written": int(rep.suspended_written),
                    "checkpoints_advanced": int(rep.checkpoints_advanced),
                    "checkpoints_held_due_to_gap": int(rep.checkpoints_held_due_to_gap),
                    "rebuilt_days": int(rep.rebuilt_days),
                    "updated_tables": updated_tables,
                }
                report.steps.append(
                    PipelineStepResult(
                        stage_name,
                        step_ok,
                        summary,
                        warns,
                        metrics=step_metrics,
                        elapsed_sec=round(time.perf_counter() - t_st, 2),
                    )
                )
                report.warnings.extend(warns)
            except Exception as exc:
                err = f"{stage_name}失败: {exc}"
                report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
                report.errors.append(err)

        elif mode in ("recent_n_days", "active_core"):
            scope = "full_market" if mode == "recent_n_days" else "active_core"
            lb = max(1, int(options.history_lookback_days))
            stage_name = (
                f"2. Baostock 近{lb}天全市场日线回溯"
                if scope == "full_market"
                else f"2. Baostock 核心活跃股近{lb}天快补"
            )
            _emit(stage_name, _stage_pct(0.02), f"连接 Baostock 按近 {lb} 个交易日窗口增量同步...")
            try:
                should_rebuild = scope == "full_market"
                rep = _history_call(sync_baostock_history,
                    lookback_days=lb,
                    end_date=history_bound,
                    expected_session=closed_dates[-1] if closed_dates else None,
                    scope=scope,
                    repair_gaps=bool(options.history_repair_gaps),
                    db_path=history_db_path,
                    market_db_path=db_path,
                    rebuild=should_rebuild,
                    requested_dates=closed_dates or requested_dates,
                    progress_cb=_hist_cb,
                )
                step_ok = not rep.errors
                if not step_ok:
                    summary = f"{stage_name}失败: {rep.errors[0]}"
                    report.errors.append(summary)
                elif scope == "active_core" and rep.total_stocks == 0 and rep.synced_stocks == 0 and rep.skipped_stocks == 0:
                    summary = "当前暂无核心活跃股待补齐（请先同步盘后涨停池或导入交割单）"
                else:
                    summary = (
                        f"更新 {rep.synced_stocks} 只 / 跳过最新 {rep.skipped_stocks} 只 / "
                        f"写入 {rep.bars_written:,} 条日线"
                        + (f" / 增量情绪 {rep.rebuilt_days} 天" if rep.rebuilt_days > 0 else "")
                    )
                warns = rep.errors[:5]
                updated_tables: list[str] = []
                if rep.bars_written > 0:
                    updated_tables.extend(["stock_meta", "daily_bars", "sync_checkpoint"])
                if rep.rebuilt_days > 0:
                    updated_tables.extend(["hist_market_daily", "hist_industry_daily"])
                step_metrics = {
                    "history_mode": mode,
                    "scope": scope,
                    "lookback_days": lb,
                    "repair_gaps": bool(options.history_repair_gaps),
                    "missing_dates": rep.missing_dates,
                    "synced_stocks": int(rep.synced_stocks),
                    "skipped_stocks": int(rep.skipped_stocks),
                    "bars_written": int(rep.bars_written),
                    "rebuilt_days": int(rep.rebuilt_days),
                    "updated_tables": updated_tables,
                }
                report.steps.append(
                    PipelineStepResult(
                        stage_name,
                        step_ok,
                        summary,
                        warns,
                        metrics=step_metrics,
                        elapsed_sec=round(time.perf_counter() - t_st, 2),
                    )
                )
                report.warnings.extend(warns)
            except Exception as exc:
                err = f"{stage_name}失败: {exc}"
                report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
                report.errors.append(err)

        elif mode in ("trades_only", "full_market"):
            is_full = mode == "full_market"
            stage_name = "2. Baostock 全市场历史日线底座" if is_full else "2. Baostock 交割单个股日线补齐"
            _emit(stage_name, _stage_pct(0.02), "连接 Baostock 历史行情服务...")
            try:
                target_codes: list[str] | None = None
                skip_reason: str | None = None
                if not is_full:
                    exec_df = load_trade_executions(db_path=db_path)
                    if exec_df.empty:
                        skip_reason = "当前无交割单成交记录，已跳过个股日线补齐"
                    else:
                        target_codes = sorted({str(c).zfill(6) for c in exec_df["code"].dropna()
                                               if c and _is_equity_code(c) and is_a_share_bs_code(to_bs_code(c))})
                        if not target_codes:
                            skip_reason = "当前成交记录中没有可用此行情源补齐的沪深 A 股"

                if skip_reason:
                    report.steps.append(PipelineStepResult(stage_name, True, skip_reason, elapsed_sec=round(time.perf_counter() - t_st, 2)))
                else:
                    rep = _history_call(sync_baostock_history,
                        years=max(1, int(options.history_years)),
                        codes=target_codes,
                        repair_gaps=bool(options.history_repair_gaps),
                        db_path=history_db_path,
                        market_db_path=db_path,
                        rebuild=is_full,
                        requested_dates=requested_dates,
                        progress_cb=_hist_cb,
                    )
                    step_ok = not rep.errors
                    if not step_ok:
                        summary = f"{stage_name}失败: {rep.errors[0]}"
                        report.errors.append(summary)
                    else:
                        summary = (
                            f"更新 {rep.synced_stocks} 只 / 跳过最新 {rep.skipped_stocks} 只 / "
                            f"写入 {rep.bars_written:,} 条日线"
                            + (f" / 重建大盘情绪 {rep.rebuilt_days} 天" if is_full else "")
                        )
                    warns = rep.errors[:5]
                    updated_tables_hist: list[str] = []
                    if rep.bars_written > 0:
                        updated_tables_hist.extend(["stock_meta", "daily_bars", "sync_checkpoint"])
                    if rep.rebuilt_days > 0:
                        updated_tables_hist.extend(["hist_market_daily", "hist_industry_daily"])
                    step_metrics = {
                        "history_mode": mode,
                        "missing_dates": rep.missing_dates,
                        "synced_stocks": int(rep.synced_stocks),
                        "skipped_stocks": int(rep.skipped_stocks),
                        "bars_written": int(rep.bars_written),
                        "rebuilt_days": int(rep.rebuilt_days),
                        "updated_tables": updated_tables_hist,
                    }
                    report.steps.append(
                        PipelineStepResult(
                            stage_name,
                            step_ok,
                            summary,
                            warns,
                            metrics=step_metrics,
                            elapsed_sec=round(time.perf_counter() - t_st, 2),
                        )
                    )
                    report.warnings.extend(warns)
            except Exception as exc:
                err = f"{stage_name}失败: {exc}"
                report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
                report.errors.append(err)

        else:
            stage_name = "2. 历史日线同步"
            err = f"{stage_name}失败: 不支持的 history_mode={mode!r}（有效值: {', '.join(VALID_HISTORY_MODES)}）"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)

        report.steps[-1].metrics.update(observed)
        report.steps[-1].metrics.update(take_traffic())
        state.finish("history")

    # F10 also rebuilds concept_daily. Keep the fixed quick-sync report shape
    # even when the history stage fails and its dependants cannot run.
    history_failed = state.failed("history")
    if history_failed:
        for key, name in (
            ("concepts", "3. F10 现代概念多标签增量打标"),
            ("waves_5m", "4. 题材波段与龙头"),
            ("trades", "5. 刷新交割单大盘情绪与板块归因"),
        ):
            if key in plan.stages:
                state.block(key, name, "history")

    # --- Stage 3: Eastmoney F10 incremental modern multi-label concept tagging ---
    concept_daily_rebuilt = False
    if "concepts" in plan.stages and not history_failed:
        stage_name = "3. F10 现代概念多标签增量打标"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), "扫描近期涨停股、交割单股与自定义题材股票...")
        try:
            active_codes = collect_recent_active_codes(
                lookback_days=max(1, int(options.concept_lookback_days)),
                db_path=db_path,
                history_db_path=history_db_path,
            )
            if not active_codes:
                report.steps.append(
                    PipelineStepResult(stage_name, True, "暂无待打标股票（请先同步盘后涨停池或历史日线）", elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
            else:
                def _f10_cb(i: int, tot: int, msg: str) -> None:
                    _emit(stage_name, _stage_pct(i / max(tot, 1)), msg)

                rep = sync_f10_incremental_concepts(
                    lookback_days=max(1, int(options.concept_lookback_days)),
                    codes=active_codes,
                    force=bool(options.concept_force),
                    bypass_proxy=bypass_proxy,
                    max_workers=max(1, int(options.concept_workers)),
                    db_path=history_db_path,
                    progress_cb=_f10_cb,
                )
                concept_daily_rebuilt = not rep.errors
                summary = (
                    f"目标 {rep.total_boards} 只 | 新增打标 {rep.synced_boards} 只 | "
                    f"命中缓存跳过 {rep.skipped_cached} 只 | 写入多标签关联 {rep.total_links:,} 条"
                )
                warns = rep.errors[:5]
                if rep.errors:
                    summary += f" | {len(rep.errors)} 只 F10 查询失败，概念汇总未更新"
                    report.errors.append(f"{stage_name}未完成，{len(rep.errors)} 只股票待核")
                updated = ["concept_meta", "stock_concepts", "stock_f10_checkpoint"] if rep.synced_boards else []
                step_metrics = {
                    "target_stocks": int(rep.total_boards),
                    "f10_failed_stocks": len(rep.errors),
                    "f10_new_stocks": int(rep.synced_boards),
                    "skipped_cached": int(rep.skipped_cached),
                    "concept_links_written": int(rep.total_links),
                    "updated_tables": updated + (["concept_daily"] if concept_daily_rebuilt else []),
                }
                report.steps.append(
                    PipelineStepResult(stage_name, not rep.errors, summary, warns, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
                report.warnings.extend(warns)
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        report.steps[-1].metrics.update(take_traffic())
        state.finish("concepts")

    # --- Stage 4: Theme wave rebuild & optional pruned 5m VWAP sync ---
    if not history_failed and state.failed("concepts") and "waves_5m" in plan.stages:
        state.block("waves_5m", "4. 题材波段与龙头", "concepts")
    elif not history_failed and "waves_5m" in plan.stages:
        is_full_wave = options.wave_mode == "full"
        inc_days = None if is_full_wave else max(5, int(options.wave_incremental_days))
        mode_lbl = "全量3年" if is_full_wave else f"近{inc_days}天增量"
        stage_name = (
            f"4. 题材波段({mode_lbl})与剪枝5分钟VWAP"
            if options.sync_5m
            else f"4. 重算主线概念波段与龙头评分({mode_lbl})"
        )
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.05), f"正在执行{mode_lbl}概念热度与主线波段重算...")
        try:
            if not Path(history_db_path).exists():
                report.steps.append(
                    PipelineStepResult(stage_name, True, "DuckDB 历史底座尚未初始化，已跳过波段重算", elapsed_sec=round(time.perf_counter() - t_st, 2))
                )
            else:
                if not concept_daily_rebuilt:
                    rebuild_concept_daily(db_path=history_db_path, incremental_days=inc_days)
                w_cnt, c_cnt = build_theme_waves_and_dragons(
                    db_path=history_db_path,
                    incremental_days=inc_days,
                )
                if options.sync_5m:
                    def _5m_cb(i: int, tot: int, msg: str) -> None:
                        _emit(stage_name, _stage_pct(0.2 + 0.75 * (i / max(tot, 1))), msg)

                    rep_5m = sync_pruned_5m_bars(
                        lookback_days=max(5, int(options.days_5m)),
                        db_path=history_db_path,
                        progress_cb=_5m_cb,
                    )
                    summary = (
                        f"库内波段 {w_cnt} 个 | 剪枝5m命中 {rep_5m.target_pairs} 组分歧日（{rep_5m.unique_stocks} 只股） | "
                        f"写入 {rep_5m.bars_written:,} 条5m线 | 龙头记录总计 {rep_5m.rescored_rows:,} 条"
                    )
                    warns = rep_5m.errors[:5]
                    step_metrics = {
                        "waves_count": int(w_cnt),
                        "bars_5m_target_pairs": int(rep_5m.target_pairs),
                        "bars_5m_written": int(rep_5m.bars_written),
                        "dragon_candidates_count": int(rep_5m.rescored_rows),
                        "updated_tables": ["concept_daily", "theme_waves", "dragon_candidates", "bars_5m"],
                    }
                    report.steps.append(
                        PipelineStepResult(stage_name, True, summary, warns, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                    )
                    report.warnings.extend(warns)
                else:
                    summary = f"{mode_lbl}完成：库内共 {w_cnt} 个概念波段 / {c_cnt:,} 条剪枝龙头评分记录"
                    step_metrics = {
                        "waves_count": int(w_cnt),
                        "dragon_candidates_count": int(c_cnt),
                        "updated_tables": ["concept_daily", "theme_waves", "dragon_candidates"],
                    }
                    report.steps.append(
                        PipelineStepResult(stage_name, True, summary, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
                    )
        except Exception as exc:
            err = f"{stage_name}失败: {exc}"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        state.finish("waves_5m")

    # --- Stage 5: Refresh trade round-trip attribution ---
    if "trades" in plan.stages and not history_failed:
        stage_name = "5. 刷新交割单大盘情绪与板块归因"
        t_st = time.perf_counter()
        _emit(stage_name, _stage_pct(0.3), "重新撮合交割单并回填大盘情绪/板块热度/K线诊断...")
        try:
            trip_cnt = refresh_trade_round_trips(db_path=db_path, history_db_path=history_db_path)
            summary = f"已刷新 {trip_cnt} 笔交易回合归因" if trip_cnt > 0 else "暂无交割单记录（跳过）"
            step_metrics = {
                "trips_refreshed": int(trip_cnt),
                "updated_tables": ["trade_round_trips"] if trip_cnt > 0 else [],
            }
            report.steps.append(
                PipelineStepResult(stage_name, True, summary, metrics=step_metrics, elapsed_sec=round(time.perf_counter() - t_st, 2))
            )
        except (Exception, SystemExit):
            err = f"{stage_name}失败，已保留前序步骤回执"
            report.steps.append(PipelineStepResult(stage_name, False, err, elapsed_sec=round(time.perf_counter() - t_st, 2)))
            report.errors.append(err)
        state.finish("trades")

    if tuple(state.finished) != plan.stages:
        raise RuntimeError("incomplete pipeline report")
    if target_date is not None:
        # The quick preset always emits stages 1, 2, 3 and 5, including failed steps.
        # Capture exact-day evidence while the job still owns both store locks.
        eod, history, concepts = (state.finished[k] for k in ("eod", "history", "concepts"))
        evidence = read_target_evidence(target_date, db_path, history_db_path)
        eod.metrics["target_eod"] = evidence["eod"]
        history.metrics["target_history"] = evidence["history"]
        concepts.metrics["target_concepts"] = evidence["concepts"]

    if report.all_ok:
        _emit("完成", 1.0, "所有勾选同步步骤已执行完毕")
    else:
        _emit("未完成", _stage_pct(0.0), "日线未完成，依赖步骤已暂停。" if history_failed else "部分步骤未完成，请查看任务详情。")
    return report
